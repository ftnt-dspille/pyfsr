"""Unit tests for ``pyfsr appliance tune bench``: the pure helpers, a read-only run, a load run
against a fake client (cleanup touches only its own records), the UI gate, and the CLI gate.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import random

import pytest
from _tune_fakes import FakeBox

from pyfsr.cli import __main__ as cli
from pyfsr.cli.appliance import tune_bench as bench
from pyfsr.cli.appliance import tune_ui


class FakeClient:
    """Alerts live in a dict; indicators and workflow runs are empty unless seeded."""

    def __init__(self, indicators: list[dict] | None = None) -> None:
        self.alerts: dict[str, dict] = {}
        self.indicators = list(indicators or [])
        self.deleted: list[str] = []
        self.n = 0
        self.workflow_collections = self
        self.playbooks = self

    def post(self, path, body):
        self.n += 1
        iri = f"/api/3/alerts/{self.n}"
        self.alerts[iri] = {**body, "@id": iri, "state": {"itemValue": "Indicator Extracted"}}
        return {"@id": iri}

    def get(self, path, *a, **k):
        if path.startswith("/api/3/alerts/"):
            return self.alerts.get(path.split("?")[0], {})
        if path.startswith("/api/3/indicators"):
            wanted = path.split("%25")[1] if "%25" in path else None  # value$like=%25<value>%25
            return {"hydra:member": [r for r in self.indicators if wanted in (None, r["value"])]}
        if path.startswith("/api/wf/"):
            return {"hydra:member": []}
        return {"hydra:member": []}

    def delete(self, path):
        self.deleted.append(path)
        self.alerts.pop(path.split("?")[0], None)

    def import_from_yaml(self, path):
        text = path.read_text(encoding="utf-8")
        assert "collection: tune-" in text  # the probe is tagged
        return [{"uuid": "c1"}]

    def trigger(self, name, **k):
        return type("R", (), {"status": "finished"})()

    # collections delete takes a uuid
    def __getattr__(self, name):  # pragma: no cover - only used by the probe
        raise AttributeError(name)


# --- pure helpers ----------------------------------------------------------------------
def test_pct_and_empty():
    assert bench.pct([1, 2, 3, 4], 0.5) == 3
    assert bench.pct([], 0.5) is None


def test_to_epoch_handles_iso_and_epoch_and_junk():
    assert bench.to_epoch(1000) == 1000.0
    assert bench.to_epoch("2026-12-11T08:00:00Z") == dt.datetime(2026, 12, 11, 8, tzinfo=dt.timezone.utc).timestamp()
    assert bench.to_epoch("2026-12-11T08:00:00") is not None  # naive is taken as UTC
    assert bench.to_epoch("not a date") is None
    assert bench.to_epoch(None) is None


def test_own_indicator_needs_pool_value_and_creation_after_start():
    start = 1_000.0
    assert bench.is_own_indicator({"value": "8.8.8.8", "createDate": 2_000}, start)
    assert not bench.is_own_indicator({"value": "8.8.8.8", "createDate": 500}, start)  # older
    assert not bench.is_own_indicator({"value": "203.0.113.9", "createDate": 2_000}, start)  # not ours
    assert not bench.is_own_indicator({"value": "8.8.8.8"}, start)  # no date, not ours


def test_alert_body_uses_only_public_pool_values():
    body = bench.alert_body("tune-x", "b1", random.Random(3))
    assert body["destinationIp"] in bench.POOL_IPS
    assert "example" not in json.dumps(body) and ".test" not in json.dumps(body)


def test_backlog_drained_waits_for_a_sample_after_the_window():
    base = 3
    assert not bench.backlog_drained([(100.0, 3)], base, load_end=100.0)  # too soon
    assert bench.backlog_drained([(140.0, 4)], base, load_end=100.0)
    assert not bench.backlog_drained([(140.0, 9)], base, load_end=100.0)


def test_parse_sample_reads_every_field():
    out = "used 9000 avail 3000\nload 1.25\nqueued 4\noom 0\nfailed 1\nsvc celeryd 812\n"
    s = bench.parse_sample(out)
    assert s == {
        "svc_mb": {"celeryd": 812},
        "used_mb": 9000,
        "avail_mb": 3000,
        "load1": 1.25,
        "queued": 4,
        "oom": 0,
        "failed_units": 1,
    }


def test_state_counts():
    assert bench.state_counts(["a", "a", "b"]) == {"a": 2, "b": 1}


# --- run -------------------------------------------------------------------------------
def test_read_only_run_writes_results_with_settings_at_start_and_end(tmp_path):
    path = bench.run(
        transport=FakeBox(),
        env_file=None,
        label="ro",
        rate_per_hour=600,
        minutes=1,
        burst=1,
        ui_repeats=0,
        load=False,
        out_dir=str(tmp_path),
        client=FakeClient(),
    )
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["kind"] == "bench" and data["load_enabled"] is False
    assert "load" not in data and "ui" not in data
    assert data["settings_start"]["settings"]["celery.autoscale"] == "18,14"
    assert set(data["api_ms"]) == set(bench.API_CHECKS)
    assert data["settings_end"]["settings"]["celery.autoscale"] == "18,14"


def test_load_run_proves_on_alert_state_and_deletes_only_its_own_records(tmp_path, monkeypatch):
    monkeypatch.setattr(bench, "backlog_drained", lambda *a, **k: True)
    monkeypatch.setattr(bench.time, "sleep", lambda s: None)
    client = FakeClient(
        indicators=[
            {"@id": "/api/3/indicators/9", "value": "8.8.8.8", "createDate": 9e12},  # future: ours
            {"@id": "/api/3/indicators/1", "value": "8.8.8.8", "createDate": 1.0},  # old: not ours
        ]
    )
    path = bench.run(
        transport=FakeBox(),
        env_file=None,
        label="ld",
        rate_per_hour=3600,
        minutes=0,
        burst=3,
        ui_repeats=0,
        load=True,
        out_dir=str(tmp_path),
        client=client,
    )
    data = json.loads(path.read_text(encoding="utf-8"))
    load = data["load"]
    assert load["alerts"] == 3 and load["processed"] == 3
    assert load["alert_states"] == {"Indicator Extracted": 3}
    assert load["cleanup"]["alerts_deleted"] == 3
    assert load["cleanup"]["indicators_deleted"] == 1
    assert "/api/3/indicators/1?$hardDelete=true" not in client.deleted  # the old one survives
    assert "/api/3/indicators/9?$hardDelete=true" in client.deleted
    assert [status for _, status in load["probe"]["sequential"]] == ["finished"] * 3
    assert [status for _, status in load["probe"]["concurrent6"]] == ["finished"] * 6
    assert load["tag"].startswith("tune-ld-")


def test_ui_audit_without_playwright_fails_before_any_load(tmp_path, monkeypatch):
    monkeypatch.setattr(tune_ui, "available", lambda: False)
    client = FakeClient()
    with pytest.raises(RuntimeError, match="pyfsr\\[tune\\]"):
        bench.run(
            transport=FakeBox(),
            env_file=None,
            label="ui",
            rate_per_hour=600,
            minutes=0,
            burst=1,
            ui_repeats=2,
            load=True,
            out_dir=str(tmp_path),
            client=client,
        )
    assert client.alerts == {}  # nothing was created


def test_ui_audit_with_an_api_key_is_skipped_with_a_note(tmp_path, monkeypatch):
    monkeypatch.setattr(tune_ui, "available", lambda: True)
    path = bench.run(
        transport=FakeBox(),
        env_file=None,
        label="ui",
        rate_per_hour=600,
        minutes=0,
        burst=1,
        ui_repeats=1,
        load=False,
        out_dir=str(tmp_path),
        client=FakeClient(),
    )
    data = json.loads(path.read_text(encoding="utf-8"))
    assert "UI audit skipped" in data["errors"][0]


def test_cli_bench_refuses_to_create_alerts_without_yes(capsys, tmp_path):
    args = argparse.Namespace(
        no_load=False,
        yes=False,
        env_file=None,
        label="x",
        rate=600,
        minutes=1.0,
        burst=1,
        ui_audit=0,
        out_dir=str(tmp_path),
    )
    assert cli.cmd_tune_bench(args) == 2
    assert "--yes" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())


def test_cli_rollback_refuses_without_yes(capsys):
    args = argparse.Namespace(yes=False, ts=None, diagnose_script=None)
    assert cli.cmd_tune_rollback(args) == 2
    assert "--yes" in capsys.readouterr().err


def test_cli_parser_knows_the_tune_verbs():
    parser = cli.build_parser()
    ns = parser.parse_args(["appliance", "tune", "profile", "small", "--apply", "--no-es"])
    assert ns.tune_command == "profile" and ns.apply and ns.no_es and ns.name == "small"
    ns = parser.parse_args(["appliance", "tune", "bench", "--no-load", "--ui-audit", "2"])
    assert ns.ui_audit == 2 and ns.no_load
    ns = parser.parse_args(["appliance", "tune", "report", "-o", "x.html", "dir"])
    assert ns.output == "x.html" and ns.dir == "dir"
    ns = parser.parse_args(["appliance", "diagnose", "--local-script", "/x/diag.sh"])
    assert ns.local_script == "/x/diag.sh"
    with pytest.raises(SystemExit):
        parser.parse_args(["appliance", "tune", "profile", "huge"])


# --- sampler, php window, browser channel, defaults --------------------------------------
def test_parse_sample_reads_cpu_php_and_process_counts():
    out = "used 9000 avail 3000\ncpu 37 2\nload 1.25\nphp_hits 45\nprocs php 12 celery 5 integ 3\nsvc celeryd 812\n"
    s = bench.parse_sample(out)
    assert (s["cpu_busy"], s["iowait"]) == (37.0, 2.0)
    assert s["php_hits_total"] == 45
    assert (s["php_procs"], s["celery_procs"], s["integ_procs"]) == (12, 5, 3)
    assert s["svc_mb"] == {"celeryd": 812}


def test_load_samples_carry_the_guest_series(tmp_path, monkeypatch):
    monkeypatch.setattr(bench, "backlog_drained", lambda *a, **k: True)
    monkeypatch.setattr(bench.time, "sleep", lambda s: None)
    path = bench.run(
        transport=FakeBox(),
        env_file=None,
        label="smp",
        rate_per_hour=3600,
        minutes=0,
        burst=1,
        ui_repeats=0,
        load=True,
        out_dir=str(tmp_path),
        client=FakeClient(),
    )
    samples = json.loads(path.read_text(encoding="utf-8"))["load"]["samples"]
    assert samples and {"t", "used_mb", "avail_mb", "queued", "svc_mb"} <= set(samples[0])


def test_php_window_is_the_delta_between_start_and_end():
    start = {"php_max_children_hits": 45}
    end = {"php_max_children_hits": 47}
    assert bench._php_window(start, end) == {"start_total": 45, "end_total": 47, "since_start": 2}
    assert bench._php_window({}, {})["since_start"] is None


def test_bench_defaults_are_burst_10_and_rate_100():
    args = cli.build_parser().parse_args(["appliance", "tune", "bench", "--no-load"])
    assert args.burst == 10 and args.rate == 100 and args.browser_channel is None


def test_verbose_flag_is_accepted_by_the_tune_verbs():
    parser = cli.build_parser()
    for verb in (["show"], ["profile", "small"], ["rollback"], ["bench", "--no-load"]):
        assert parser.parse_args(["appliance", "tune", *verb, "-v"]).verbose is True
