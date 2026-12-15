"""Unit tests for ``appliance.php_fpm`` and the built-in ``diagnose.checks``."""

from __future__ import annotations

import pytest

from pyfsr.cli.appliance import diagnose, php_fpm
from pyfsr.cli.appliance.transport import CommandResult, Transport

CONF = "[www]\npm = dynamic\npm.max_children = 24\npm.start_servers = 8\n"
LOG = (
    "[15-Dec-2026 17:34:48] WARNING: [pool www] server reached pm.max_children setting (24), consider raising it\n"
    "[15-Dec-2026 17:35:03] WARNING: [pool www] server reached pm.max_children setting (24), consider raising it\n"
)


class FakeBox(Transport):
    target = "fake"

    def __init__(self, conf: str = CONF, log: str = LOG, php_ok: bool = True) -> None:
        self.conf, self.log, self.php_ok = conf, log, php_ok
        self.commands: list[str] = []

    def _res(self, argv, rc=0, out="", err=""):
        return CommandResult(argv=argv, returncode=rc, stdout=out, stderr=err)

    def run(self, argv, *, input_text=None, env=None, timeout=60.0, sudo=False):
        joined = " ".join(argv)
        self.commands.append(joined)
        if argv[:2] == ["sh", "-c"] and "@@WORKERS" in argv[2]:
            return self._res(argv, out=f"{self.conf}@@WORKERS\n12\n@@LOG\n{self.log}")
        if argv[:2] == ["sh", "-c"] and "sed -i" in argv[2]:
            if not self.php_ok:
                return self._res(argv, rc=3, err="php-fpm -t rejected the change; restored")
            new = argv[2].split("pm.max_children = ")[1].split("/")[0]
            self.conf = self.conf.replace("pm.max_children = 24", f"pm.max_children = {new}")
            return self._res(argv)
        if argv[0] == "free":
            return self._res(
                argv,
                out=(
                    "              total        used        free      shared  buff/cache   available\n"
                    "Mem:          31000       18000       11000           0        2000       13000\n"
                    "Swap:          8000           0        8000\n"
                ),
            )
        if argv == ["cat", "/proc/loadavg"]:
            return self._res(argv, out="0.45 0.45 0.50 1/900 1234\n")
        if argv == ["nproc"]:
            return self._res(argv, out="8\n")
        raise AssertionError(f"unexpected command: {joined}")


def test_status_reads_cap_workers_and_saturation():
    st = php_fpm.status(FakeBox())
    assert (st.max_children, st.workers, st.saturation_events) == (24, 12, 2)
    assert st.last_saturation == "15-Dec-2026 17:35:03"
    assert st.saturated


def test_status_clean_log_is_not_saturated():
    assert not php_fpm.status(FakeBox(log="")).saturated


def test_set_max_children_refuses_without_yes():
    box = FakeBox()
    with pytest.raises(PermissionError):
        php_fpm.set_max_children(box, 48)
    assert not any("sed -i" in c for c in box.commands)


def test_set_max_children_edits_tests_and_reloads():
    box = FakeBox()
    st = php_fpm.set_max_children(box, 48, yes=True)
    assert st.max_children == 48
    edit = next(c for c in box.commands if "sed -i" in c)
    assert ".pyfsr-bak" in edit and "php-fpm -t" in edit and "systemctl reload php-fpm" in edit
    assert "restart" not in edit


def test_set_max_children_surfaces_rejected_config():
    with pytest.raises(Exception):
        php_fpm.set_max_children(FakeBox(php_ok=False), 48, yes=True)


def test_suggested_cap_doubles_within_available_memory():
    assert php_fpm.suggested_max_children(24, 13000) == 48
    assert php_fpm.suggested_max_children(24, 1000) == 29


def test_checks_flags_saturated_pool_with_fix():
    findings = {f.check: f for f in diagnose.checks(FakeBox())}
    pool = findings["php-fpm pool"]
    assert pool.status == "fail" and "set_max_children(48" in pool.fix
    assert findings["load"].status == "ok"


def test_checks_ok_when_pool_never_saturated():
    findings = {f.check: f for f in diagnose.checks(FakeBox(log=""))}
    assert findings["php-fpm pool"].status == "ok"


def test_warnings_from_an_older_cap_do_not_count():
    box = FakeBox(conf=CONF.replace("= 24", "= 48"))
    assert php_fpm.status(box).saturation_events == 0


REPORT = (
    "==[ Fixes ]==\n"
    "  \x1b[36mfix\x1b[0m   [pg-idle-in-tx] end postgres sessions idle in a transaction (impact: service)\n"
    '          $ fsr_psql postgres "select 1"\n'
    "  fix   [pg-pw-recover] recover the password (impact: manual)\n"
    "          $ manual step\n"
    "  fix   [pg-idle-in-tx] end postgres sessions idle in a transaction (impact: service)\n"
    '          $ fsr_psql postgres "select 1"\n'
)


def test_parse_fixes_reads_ids_impact_and_command_once_each():
    fixes = diagnose.parse_fixes(REPORT)
    assert [(f.id, f.impact) for f in fixes] == [("pg-idle-in-tx", "service"), ("pg-pw-recover", "manual")]
    assert fixes[0].command == 'fsr_psql postgres "select 1"'


class ScriptBox(FakeBox):
    def run(self, argv, *, input_text=None, env=None, timeout=60.0, sudo=False):
        self.commands.append(" ".join(argv))
        if argv[0] == "bash":
            return self._res(argv, rc=2, out="report\n")
        return self._res(argv)


def test_apply_fixes_passes_only_approved_ids_and_keeps_report_on_nonzero_exit():
    box = ScriptBox()
    out = diagnose.apply_fixes(box, ["pg-idle-in-tx", "logrotate-dup"], path="/tmp/d.sh")
    assert out == "report\n"
    assert box.commands[-1] == "bash /tmp/d.sh --fix=pg-idle-in-tx,logrotate-dup --yes"


def test_apply_fixes_with_nothing_approved_runs_nothing():
    box = ScriptBox()
    assert diagnose.apply_fixes(box, [], path="/tmp/d.sh") == ""
    assert box.commands == []
