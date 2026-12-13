"""Sizing presets and the advanced model (``tune size --preset`` / ``--advanced``)."""

import re

import pytest

from pyfsr.cli.appliance import tune_model as M
from pyfsr.cli.appliance import tune_size_data as D


def _seconds(text: str) -> float:
    return float(re.match(r"([\d.]+)", text).group(1))


def test_every_preset_reports_all_figures():
    for name in M.PRESETS:
        r = M.preset(name)
        assert set(r.partitions) == {"root", "/var/lib/pgsql", "Elasticsearch", "/opt"}
        assert r.binding.split(" (")[0] in {"CPU", "RAM", "UI users (5% error rule)", "run latency (p95 vs SLA)"}
        assert r.growth.value.endswith("at steady state)")


def test_unknown_preset_rejected():
    with pytest.raises(ValueError):
        M.preset("huge")


def test_lab_preset_is_the_measured_box():
    r = M.preset("lab")
    assert (r.inputs.vcpu, r.inputs.ram_gb, r.inputs.users) == (6, 12, 3)
    assert r.p50_ui.basis == "model"  # 3 users is below the fitted 10-25 range
    assert r.partitions["Elasticsearch"].value.startswith("0")


def test_ui_fit_reproduces_the_bench_p50():
    r = M.advanced(M.Advanced(users=10, vcpu=6))
    assert _seconds(r.p50_ui.value) == pytest.approx(
        D.UI_P50_BASE_MS / 1000 + D.UI_P50_PER_USER_MS * 10 / 1000, abs=0.05
    )
    assert r.p50_ui.basis == "measured"
    # The fit tracks the four bench p50 points within about 0.3 s.
    for users, bench_ms in ((10, 3282), (15, 3575), (20, 4526), (25, 5684)):
        fitted = D.UI_P50_BASE_MS + D.UI_P50_PER_USER_MS * users
        assert abs(fitted - bench_ms) < 320


def test_ha_round_trip_cost_is_linear_in_rtt():
    base = M.advanced(M.Advanced(ha="ha2", rtt_ms=0.0001, steps_per_playbook=20))
    at30 = M.advanced(M.Advanced(ha="ha2", rtt_ms=30, steps_per_playbook=20))
    at60 = M.advanced(M.Advanced(ha="ha2", rtt_ms=60, steps_per_playbook=20))
    d30 = _seconds(at30.p95_run.value) - _seconds(base.p95_run.value)
    d60 = _seconds(at60.p95_run.value) - _seconds(base.p95_run.value)
    assert d60 == pytest.approx(2 * d30, rel=0.02)
    assert d60 == pytest.approx(20 * D.ROUND_TRIPS_PER_STEP * 0.06, rel=0.02)


def test_rtt_without_a_far_node_is_flagged_and_ignored():
    r = M.advanced(M.Advanced(ha="single", rtt_ms=60))
    assert any("single-node" in w for w in r.warnings)
    assert "far" not in r.p95_run.value


def test_more_load_needs_more_cpu_and_more_retention_more_disk():
    light = M.advanced(M.Advanced(users=3, alerts_per_day=2400))
    heavy = M.advanced(M.Advanced(users=20, alerts_per_day=24000, ai_per_day=200))

    def demand(r):
        return float(re.search(r"([\d.]+) of", r.cpu.value).group(1))

    assert demand(heavy) > demand(light)
    short = M.advanced(M.Advanced(alert_days=30))
    long = M.advanced(M.Advanced(alert_days=180))
    assert int(long.disk.value.split()[0]) > int(short.disk.value.split()[0])


def test_invalid_inputs_rejected():
    with pytest.raises(ValueError):
        M.advanced(M.Advanced(ha="ha9"))
    with pytest.raises(ValueError):
        M.advanced(M.Advanced(users=-1))


def test_binding_constraint_names_the_tightest_limit():
    r = M.advanced(M.Advanced(users=40, vcpu=4))
    assert r.binding.startswith("UI users") or r.binding.startswith("CPU")


def test_render_has_every_section():
    text = M.render(M.preset("enterprise"))
    for part in ("CPU demand", "p95 playbook run", "Partitions:", "Headroom:", "Binding constraint:", "Settings"):
        assert part in text
