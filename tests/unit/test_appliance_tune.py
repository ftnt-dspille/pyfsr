"""Unit tests for ``pyfsr appliance tune``: state parsing, risk flags, the profile plan,
apply ordering (backup before edit, restarts only for affected units), rollback, and the
diagnose upload path. Everything runs against :class:`_tune_fakes.FakeBox`.
"""

from __future__ import annotations

import argparse

import pytest
from _tune_fakes import STOCK_FILES, TOMCAT_UNIT, FakeBox

from pyfsr.cli import __main__ as cli
from pyfsr.cli.appliance import diagnose as diagnose_cmds
from pyfsr.cli.appliance import tune
from pyfsr.cli.appliance.transport import TransportError
from pyfsr.cli.appliance.tune_profiles import PROFILES, SETTINGS, SETTINGS_BY_KEY


def _no_sleep(_: float) -> None:
    return None


# --- state -----------------------------------------------------------------------------
def test_read_state_parses_every_setting_from_stock_files():
    state = tune.read_state(FakeBox())
    assert state.settings["celery.autoscale"] == "18,14"
    assert state.settings["php.max_children"] == "20"
    assert state.settings["tomcat.gc"] == "ParallelGC"  # read from the unit file via FragmentPath
    assert state.settings["tomcat.xmx"] == "4096M"
    assert state.settings["pg.shared_buffers"] == "1GB"
    assert state.settings["uwsgi.sealab.processes"] == "14"
    assert set(state.settings) == set(SETTINGS_BY_KEY)
    assert state.resolved["systemd:cyops-tomcat.service"] == TOMCAT_UNIT
    assert state.services["celeryd"].state == "active"
    assert state.swap_mb == 8191 and state.mem_avail_mb == 20000


def test_missing_file_reads_as_not_found_not_as_zero():
    files = dict(STOCK_FILES)
    del files["/etc/php-fpm.d/cyops-api.conf"]
    state = tune.read_state(FakeBox(files))
    assert state.settings["php.max_children"] is None


def test_flags_warn_on_php_hits_unlabeled_etc_no_swap_and_masked_es():
    box = FakeBox(php_hits=4, swap_mb=0, avail_mb=900, unlabeled=["/etc/hosts"], es_enabled="masked")
    flags = tune.read_state(box).flags()
    text = " | ".join(f["what"] for f in flags)
    assert "pm.max_children 4 time(s)" in text
    assert "unlabeled_t" in text and "/etc/hosts" in text
    assert "no swap and only 900 MB" in text
    assert "elasticsearch is masked" in text


def test_clean_box_has_no_flags():
    assert tune.read_state(FakeBox()).flags() == []


def test_swap_zero_with_plenty_of_memory_is_not_flagged():
    assert all("swap" not in f["what"] for f in tune.read_state(FakeBox(swap_mb=0, avail_mb=9000)).flags())


# --- plan ------------------------------------------------------------------------------
def test_small_plan_from_stock_changes_every_setting_and_restarts_in_order():
    plan = tune.build_plan(tune.read_state(FakeBox()), "small")
    assert not plan.errors
    same = {k for k in PROFILES["small"] if PROFILES["small"][k][0] == PROFILES["full"][k][0]}
    assert len(plan.changes) == len(PROFILES["small"]) - len(same)
    assert plan.units == [
        "postgresql-16",
        "php-fpm",
        "uwsgi",
        "celeryd",
        "fsr-workflow",
        "cyops-tomcat",
        "fsr-ai-celery",
    ]
    assert plan.daemon_reload  # tomcat's collector lives in the unit file
    assert TOMCAT_UNIT in plan.new_files
    new_unit = plan.new_files[TOMCAT_UNIT][1]
    assert "-XX:+UseSerialGC" in new_unit and "ParallelGC" not in new_unit


def test_plan_for_already_matching_box_has_no_changes():
    box = FakeBox()
    applied = tune.build_plan(tune.read_state(box), "small")
    tune.apply_plan(box, applied, sleep=_no_sleep, ts="20260101-000000")
    again = tune.build_plan(tune.read_state(box), "small")
    assert again.changes == [] and again.units == [] and not again.new_files
    assert len(again.unchanged) == len(PROFILES["small"])


def test_full_profile_restores_stock_values():
    box = FakeBox()
    tune.apply_plan(box, tune.build_plan(tune.read_state(box), "small"), sleep=_no_sleep, ts="20260101-000000")
    back = tune.build_plan(tune.read_state(box), "full")
    same = {k for k in PROFILES["small"] if PROFILES["small"][k][0] == PROFILES["full"][k][0]}
    assert not back.errors and len(back.changes) == len(PROFILES["full"]) - len(same)


def test_no_es_is_small_only():
    with pytest.raises(ValueError, match="only for the small profile"):
        tune.build_plan(tune.read_state(FakeBox()), "full", no_es=True)


def test_no_es_marks_elasticsearch_for_stop_and_mask():
    plan = tune.build_plan(tune.read_state(FakeBox()), "small", no_es=True)
    assert plan.es_disable is True
    assert "elasticsearch" not in plan.units


def test_unknown_profile_is_rejected():
    with pytest.raises(ValueError, match="unknown profile"):
        tune.build_plan(tune.read_state(FakeBox()), "medium")


def test_plan_with_unreadable_file_refuses_to_apply():
    files = dict(STOCK_FILES)
    del files["/etc/celery/celeryd.conf"]
    plan = tune.build_plan(tune.read_state(FakeBox(files)), "small")
    assert any("celery.autoscale" in e for e in plan.errors)
    with pytest.raises(TransportError, match="nothing changed"):
        tune.apply_plan(FakeBox(files), plan, sleep=_no_sleep)


def test_diff_text_shows_only_changed_lines():
    plan = tune.build_plan(tune.read_state(FakeBox()), "small")
    diff = plan.diff_text()
    assert '-CELERYD_OPTS="--autoscale=18,14"' in diff
    assert '+CELERYD_OPTS="--autoscale=10,4"' in diff
    assert "harakiri" not in diff  # untouched lines are not shown


# --- apply -----------------------------------------------------------------------------
def test_apply_backs_up_before_any_edit_and_writes_manifest_first():
    box = FakeBox()
    plan = tune.build_plan(tune.read_state(box), "small")
    tune.apply_plan(box, plan, sleep=_no_sleep, ts="20260102-101112")
    edits = [i for i, c in enumerate(box.calls) if c[0] == "tee" and not c[-1].endswith("manifest.json")]
    backups = [i for i, c in enumerate(box.calls) if c[0] == "cp" and c[-1].startswith("/root/pyfsr-tune/")]
    assert backups and edits
    assert max(backups) < min(edits)
    assert box.fs["/root/pyfsr-tune/20260102-101112/etc/celery/celeryd.conf"] == STOCK_FILES["/etc/celery/celeryd.conf"]
    assert box.fs["/etc/celery/celeryd.conf"].count("--autoscale=10,4") == 1


def test_apply_restarts_only_affected_units_and_restorecons_edited_files():
    box = FakeBox()
    plan = tune.build_plan(tune.read_state(box), "small")
    result = tune.apply_plan(box, plan, sleep=_no_sleep, ts="20260102-101112")
    assert box.restarts() == plan.units
    assert "celeryd" in box.restarts() and "elasticsearch" not in box.restarts()
    restorecon = [c for c in box.calls if c[0] == "restorecon"]
    assert restorecon and set(restorecon[0][2:]) == set(plan.new_files)
    assert result.verify.units_active and all(v == "active" for v in result.verify.units_active.values())


def test_apply_with_only_a_php_change_restarts_only_php_fpm():
    files = dict(STOCK_FILES)
    box = FakeBox(files)
    state = tune.read_state(box)
    plan = tune.build_plan(state, "small")
    plan.changes = [c for c in plan.changes if c.key.startswith("php.")]
    plan.new_files = {p: v for p, v in plan.new_files.items() if p.endswith("cyops-api.conf")}
    plan.units = ["php-fpm"]
    plan.daemon_reload = False
    tune.apply_plan(box, plan, sleep=_no_sleep, ts="20260102-101113")
    assert box.restarts() == ["php-fpm"]


def test_apply_es_disable_stops_then_masks_and_is_recorded_for_rollback():
    box = FakeBox()
    plan = tune.build_plan(tune.read_state(box), "small", no_es=True)
    tune.apply_plan(box, plan, sleep=_no_sleep, ts="20260102-101114")
    sysctl = [c[1:] for c in box.calls if c[0] == "systemctl" and c[1] in ("stop", "mask")]
    assert sysctl == [["stop", "elasticsearch"], ["mask", "elasticsearch"]]
    assert box.manifest("20260102-101114")["es_disabled"] is True


def test_apply_reports_units_that_do_not_come_back_active():
    class Stuck(FakeBox):
        def _systemctl(self, args):  # type: ignore[override]
            if args[0] == "restart":  # the unit never reaches active
                return 0, "", ""
            return super()._systemctl(args)

    box = Stuck(active=set())
    plan = tune.build_plan(tune.read_state(box), "small")
    result = tune.apply_plan(box, plan, sleep=_no_sleep, ts="20260102-101115")
    assert any("is inactive after restart" in w for w in result.verify.warnings)


def test_apply_runs_the_uploaded_diagnoser_and_reports_its_output(tmp_path):
    script = tmp_path / "diag.sh"
    script.write_text("echo ok\n", encoding="utf-8")
    box = FakeBox(diagnose_output="DIAGNOSE REPORT\n")
    plan = tune.build_plan(tune.read_state(box), "small")
    result = tune.apply_plan(box, plan, sleep=_no_sleep, ts="20260102-101116", diagnose_script=str(script))
    assert result.verify.diagnose_output == "DIAGNOSE REPORT\n"
    assert result.verify.diagnose_skipped is None
    # uploaded to a temp path and removed again
    assert not [p for p in box.fs if p.startswith("/tmp/fsr-diagnose.")]


def test_apply_without_any_diagnoser_skips_with_a_warning_and_still_succeeds():
    box = FakeBox(diagnose_present=False)
    plan = tune.build_plan(tune.read_state(box), "small")
    result = tune.apply_plan(box, plan, sleep=_no_sleep, ts="20260102-101117")
    assert result.verify.diagnose_output is None
    assert "fsr_diagnose.sh not available" in " ".join(result.verify.warnings)
    assert box.restarts()  # the change itself went through


def test_a_failing_diagnoser_does_not_fail_the_apply():
    class Broken(FakeBox):
        def _dispatch(self, argv, text):  # type: ignore[override]
            if argv[:1] == ["bash"] and len(argv) == 2 and argv[1].startswith("/tmp/"):
                return 3, "", "boom"
            return super()._dispatch(argv, text)

    box = Broken()
    plan = tune.build_plan(tune.read_state(box), "small")
    result = tune.apply_plan(box, plan, sleep=_no_sleep, ts="20260102-101118", diagnose_script=__file__)
    assert result.verify.diagnose_output is None
    assert any("fsr_diagnose.sh failed" in w for w in result.verify.warnings)


# --- rollback --------------------------------------------------------------------------
def test_rollback_restores_the_backup_and_restarts_the_same_units():
    box = FakeBox()
    tune.apply_plan(box, tune.build_plan(tune.read_state(box), "small"), sleep=_no_sleep, ts="20260102-101119")
    box.calls.clear()
    tune.rollback(box, "20260102-101119", sleep=_no_sleep)
    assert box.fs["/etc/celery/celeryd.conf"] == STOCK_FILES["/etc/celery/celeryd.conf"]
    assert box.fs[TOMCAT_UNIT] == STOCK_FILES[TOMCAT_UNIT]
    assert set(box.restarts()) == set(box.manifest("20260102-101119")["units"])
    assert ["daemon-reload"] == [c[1:] for c in box.calls if c[:2] == ["systemctl", "daemon-reload"]][0]


def test_rollback_undoes_es_stop_and_mask():
    box = FakeBox()
    tune.apply_plan(
        box, tune.build_plan(tune.read_state(box), "small", no_es=True), sleep=_no_sleep, ts="20260102-101120"
    )
    tune.rollback(box, "20260102-101120", sleep=_no_sleep)
    cmds = [c[1:] for c in box.calls if c[0] == "systemctl"]
    assert ["unmask", "elasticsearch"] in cmds and ["start", "elasticsearch"] in cmds


def test_rollback_defaults_to_the_newest_backup():
    box = FakeBox()
    tune.apply_plan(box, tune.build_plan(tune.read_state(box), "small"), sleep=_no_sleep, ts="20260102-101121")
    assert tune.latest_backup(box) == "20260102-101121"


def test_rollback_rejects_a_malformed_backup_name():
    with pytest.raises(ValueError, match="not a backup name"):
        tune.rollback(FakeBox(), "../etc", sleep=_no_sleep)


def test_latest_backup_with_none_is_an_error():
    box = FakeBox(files={})
    with pytest.raises(TransportError, match="no tune backups"):
        tune.latest_backup(box)


# --- diagnose --local-script ------------------------------------------------------------
def test_diagnose_local_script_uploads_runs_and_removes(tmp_path):
    script = tmp_path / "fsr_diagnose.sh"
    script.write_text("#!/bin/bash\necho hi\n", encoding="utf-8")
    box = FakeBox(diagnose_present=False, diagnose_output="HI\n")
    out = diagnose_cmds.run(box, local_script=str(script))
    assert out == "HI\n"
    assert not [p for p in box.fs if p.startswith("/tmp/fsr-diagnose.")]


def test_diagnose_missing_everywhere_says_which_flag_to_use():
    with pytest.raises(FileNotFoundError, match="--local-script"):
        diagnose_cmds.run(FakeBox(diagnose_present=False))


def test_diagnose_missing_local_file_is_an_error(tmp_path):
    with pytest.raises(FileNotFoundError, match="local diagnose script not found"):
        diagnose_cmds.run(FakeBox(), local_script=str(tmp_path / "nope.sh"))


def test_settings_view_is_json_serialisable():
    import json

    view = tune.settings_view(tune.read_state(FakeBox()))
    json.dumps(view)
    assert view["settings"]["celery.autoscale"] == "18,14"
    assert {s.key for s in SETTINGS} == set(view["settings"])


@pytest.mark.parametrize("content", ["a=1\n", "a=1", "", "x\n\n", "last line no newline"])
def test_parse_files_returns_content_byte_for_byte(content):
    # the real script prints the marker after a newline of its own; the fake does the same
    script = tune._file_script(["/etc/x.conf"])
    assert "printf '\\n@@END\\n'" in script
    out = f"@@FILE /etc/x.conf\n{content}\n@@END\n"
    assert tune._parse_files(out) == {"/etc/x.conf": content}


def test_file_without_trailing_newline_still_finds_its_setting():
    files = dict(STOCK_FILES)
    files["/etc/fsr-workflow/fsr-workflow.conf.py"] = "loglevel = 'warn'\nworkers = 2"  # no final newline
    state = tune.read_state(FakeBox(files))
    assert state.settings["fsr_workflow.workers"] == "2"


def test_diagnose_exit_2_is_a_report_with_findings_not_an_error(tmp_path):
    class Findings(FakeBox):
        def _dispatch(self, argv, text):  # type: ignore[override]
            if argv[:1] == ["bash"] and len(argv) == 2 and argv[1].startswith("/tmp/"):
                return 2, "==[ Summary ]==\n  failures: 3\n", ""
            return super()._dispatch(argv, text)

    script = tmp_path / "diag.sh"
    script.write_text("exit 2\n", encoding="utf-8")
    out = diagnose_cmds.run(Findings(), local_script=str(script))
    assert "failures: 3" in out


def test_diagnose_other_exit_status_is_an_error(tmp_path):
    class Broken(FakeBox):
        def _dispatch(self, argv, text):  # type: ignore[override]
            if argv[:1] == ["bash"] and len(argv) == 2 and argv[1].startswith("/tmp/"):
                return 3, "", "cannot create stage dir"
            return super()._dispatch(argv, text)

    script = tmp_path / "diag.sh"
    script.write_text("exit 3\n", encoding="utf-8")
    with pytest.raises(TransportError, match="command failed \\(3\\)"):
        diagnose_cmds.run(Broken(), local_script=str(script))


def test_tune_transport_is_quiet_even_with_the_debug_env_var(monkeypatch):
    monkeypatch.setenv("PYFSR_SSH_DEBUG", "1")
    args = argparse.Namespace(
        instance=None,
        host="appliance.example.com",
        user="admin",
        password=None,
        sudo_password=None,
        port=22,
        key_path=None,
        insecure_skip_host_key_check=False,
        debug=None,
        verbose=False,
        ssh_jump=None,
    )
    assert cli._tune_transport(args).debug is False
    args.verbose = True
    assert cli._tune_transport(args).debug is True
    args.verbose, args.debug = False, True
    assert cli._tune_transport(args).debug is True


def test_apply_reports_php_hits_since_the_apply_as_well_as_the_total():
    box = FakeBox(php_hits=4)
    plan = tune.build_plan(tune.read_state(box), "small")
    result = tune.apply_plan(box, plan, sleep=_no_sleep, ts="20260102-101130")
    assert result.verify.php_max_children_hits == 4
    assert result.verify.php_hits_since == 0  # nothing new was logged during the apply
    assert "4 all time, 0 since this apply" in tune.render_result(result, verb="apply")


def test_show_flag_says_the_php_count_is_all_time():
    flags = tune.read_state(FakeBox(php_hits=45)).flags()
    assert any("45 time(s) in total, all time" in f["what"] for f in flags)


def test_profile_diagnose_script_comes_from_the_environment_when_no_profile(monkeypatch):
    monkeypatch.setenv("PYFSR_APPLIANCE_DIAGNOSE_SCRIPT", "/opt/copies/fsr_diagnose.sh")
    assert cli._profile_diagnose_script(argparse.Namespace(instance=None)) == "/opt/copies/fsr_diagnose.sh"
    monkeypatch.delenv("PYFSR_APPLIANCE_DIAGNOSE_SCRIPT")
    assert cli._profile_diagnose_script(argparse.Namespace(instance=None)) is None


def test_postgres_auto_conf_wins_and_is_the_file_edited():
    auto = "/var/lib/pgsql/16/data/postgresql.auto.conf"
    files = dict(STOCK_FILES)
    files["/var/lib/pgsql/16/data/postgresql.conf"] = "shared_buffers = 512MB\nmax_connections = 100\n"
    files[auto] = "max_connections = '300'\nshared_buffers = '2GB'\nwork_mem = '8MB'\n"
    state = tune.read_state(FakeBox(files))
    assert state.settings["pg.shared_buffers"] == "2GB"
    assert state.settings["pg.max_connections"] == "300"
    plan = tune.build_plan(state, "small")
    pg = {c.key: c for c in plan.changes if c.key.startswith("pg.")}
    assert pg["pg.shared_buffers"].path == auto and pg["pg.shared_buffers"].old == "2GB"
    assert "shared_buffers = '1024MB'" in plan.new_files[auto][1]
    assert "/var/lib/pgsql/16/data/postgresql.conf" not in plan.new_files


def test_postgres_without_auto_conf_uses_postgresql_conf():
    state = tune.read_state(FakeBox())
    assert state.settings["pg.shared_buffers"] == "1GB"
    plan = tune.build_plan(state, "small")
    assert any(c.path.endswith("postgresql.conf") for c in plan.changes if c.key == "pg.shared_buffers")
