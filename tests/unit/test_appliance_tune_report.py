"""Unit tests for ``pyfsr appliance tune report``: the HTML is built from result fixtures only."""

from __future__ import annotations

import json

from pyfsr.cli.appliance import tune_report


def _run(label: str, started: str, php: str, processed: int, ui_ms: int | None) -> dict:
    settings = {"celery.autoscale": php, "pg.max_connections": "200"}
    run = {
        "label": label,
        "kind": "bench",
        "started": started,
        "load_enabled": True,
        "errors": [],
        "settings_start": {"settings": settings},
        "settings_end": {"settings": settings, "php_max_children_hits": 0},
        "api_ms": {"alerts_list": {"p50": 120, "p95": 150}},
        "load": {
            "alerts": 10,
            "processed": processed,
            "backlog_max": 7,
            "drain_s": 90,
            "backlog": [[1000, 0], [1030, 4], [1060, 2]],
            "samples": [{"svc_mb": {"celeryd": 800}}, {"svc_mb": {"celeryd": 950}}],
            "probe": {"sequential": [[4.7, "finished"]]},
            "errors": 0,
        },
    }
    if ui_ms is not None:
        run["ui"] = {
            "runs": 2,
            "phases": [{"phase": "alert_open", "wall_ms": ui_ms, "total_requests": 40, "cache_hit_ratio": 0.5}],
        }
    return run


def test_load_runs_keeps_only_bench_results_oldest_first(tmp_path):
    (tmp_path / "b.json").write_text(json.dumps(_run("second", "2026-12-11T09:00:00Z", "10,4", 9, None)))
    (tmp_path / "a.json").write_text(json.dumps(_run("first", "2026-12-11T08:00:00Z", "18,14", 10, 900)))
    (tmp_path / "other.json").write_text(json.dumps({"kind": "something-else"}))
    (tmp_path / "broken.json").write_text("{not json")
    runs = tune_report.load_runs(tmp_path)
    assert [r["label"] for r in runs] == ["first", "second"]


def test_report_shows_settings_diffs_changes_memory_backlog_and_ui(tmp_path):
    (tmp_path / "a.json").write_text(json.dumps(_run("full", "2026-12-11T08:00:00Z", "18,14", 10, 900)))
    (tmp_path / "b.json").write_text(json.dumps(_run("small", "2026-12-11T09:00:00Z", "10,4", 9, 700)))
    out = tune_report.write(tmp_path, tmp_path / "report.html")
    page = out.read_text(encoding="utf-8")
    assert "Settings per run" in page and "class='diff'" in page  # celery differs
    assert "Settings changed: " in page and "celery" in page.lower()
    assert "<svg" in page and "polyline" in page  # backlog chart
    assert "celeryd" in page and "950" in page  # peak memory
    assert "UI cache audit" in page and "alert_open" in page and "900 ms" in page
    assert "processed" in page


def test_report_with_no_results_says_so(tmp_path):
    out = tune_report.write(tmp_path, tmp_path / "empty.html")
    assert "No bench results found" in out.read_text(encoding="utf-8")


def test_labels_are_escaped(tmp_path):
    (tmp_path / "x.json").write_text(json.dumps(_run("<script>x</script>", "2026-12-11T08:00:00Z", "18,14", 1, None)))
    page = tune_report.write(tmp_path, tmp_path / "r.html").read_text(encoding="utf-8")
    assert "<script>x</script>" not in page
    assert "&lt;script&gt;" in page
