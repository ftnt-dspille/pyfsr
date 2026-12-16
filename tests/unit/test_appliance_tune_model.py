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
        assert set(r.partitions) == {"fixed (guide table)", "/var/lib/pgsql", "/var/lib/elasticsearch"}
        assert r.binding.split(" (")[0] in {"CPU", "RAM", "UI users", "run latency"}
        assert r.growth.value.endswith("at steady state)")


def test_unknown_preset_rejected():
    with pytest.raises(ValueError):
        M.preset("huge")


def test_lab_preset_is_the_measured_box():
    r = M.preset("lab")
    assert (r.inputs.vcpu, r.inputs.ram_gb, r.inputs.users) == (D.LAB_VCPU, D.LAB_RAM_GB, 3)
    assert r.p50_ui.basis == "model"  # 3 users is below the fitted 10-25 range
    assert r.partitions["/var/lib/elasticsearch"].value.startswith("0")
    assert r.inputs.disk_floor_gb == D.LAB_DISK_GB  # below the guide minimum, labelled


def test_ui_fit_reproduces_the_6_vcpu_bench_p50():
    r = M.advanced(M.Advanced(users=10, vcpu=6))
    assert _seconds(r.p50_ui.value) == pytest.approx((D.UI_P50_BASE_MS + D.UI_P50_PER_USER_MS * 10) / 1000, abs=0.05)
    assert r.p50_ui.basis == "measured"


# p50 (s) per vCPU and users, the 12 level means of the vCPU-scaling runs (bench:vcpu-scaling-*).
VCPU_SCALING_P50 = {
    (4, 10): 3.98,
    (4, 15): 6.15,
    (4, 20): 7.25,
    (6, 10): 2.85,
    (6, 15): 4.34,
    (6, 20): 4.07,
    (8, 10): 4.28,
    (8, 15): 3.09,
    (8, 20): 4.54,
    (12, 10): 2.31,
    (12, 15): 3.09,
    (12, 20): 4.35,
}


def test_vcpu_fit_tracks_the_scaling_runs_within_the_stated_rmse():
    errs = []
    for (vcpu, users), bench_s in VCPU_SCALING_P50.items():
        if vcpu >= D.STANDARD_MIN_VCPU:
            continue  # standard boxes use the measured standard-install levels
        fitted = _seconds(M.advanced(M.Advanced(users=users, vcpu=vcpu)).p50_ui.value)
        errs.append((fitted - bench_s) ** 2)
    rmse = (sum(errs) / len(errs)) ** 0.5
    assert rmse < D.UI_P50_RMSE_MS / 1000 + 0.05


def test_more_vcpu_gives_lower_page_latency():
    slow = _seconds(M.advanced(M.Advanced(users=15, vcpu=4)).p50_ui.value)
    fast = _seconds(M.advanced(M.Advanced(users=15, vcpu=12)).p50_ui.value)
    assert fast < slow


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
    # The guide floor (the partition table total, 1,298 GB) masks small retention changes, so use a
    # workload that needs the disk.
    short = M.advanced(M.Advanced(alert_days=30, alerts_per_day=24000))
    long = M.advanced(M.Advanced(alert_days=180, alerts_per_day=24000))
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
    text = M.render(M.preset("recommended"))
    for part in ("CPU demand", "p95 playbook run", "Partitions:", "Headroom:", "Binding constraint:", "Settings"):
        assert part in text


def test_disk_totals_are_the_guide_partition_table_sum():
    # The guide text says 500 GB minimum / 1 TB recommended; the partition rows sum to 1,298 GB,
    # and the table is the sizing basis (decision 2026-12-15, lab-task #51).
    total = int(sum(D.GUIDE_FIXED_PARTITIONS_GB.values())) + D.GUIDE_ES_PARTITION_GB + D.GUIDE_PGSQL_PARTITION_GB
    assert total == 1298
    assert D.GUIDE_TABLE_TOTAL_GB == total
    assert D.GUIDE_MIN_DISK_GB == total
    assert D.GUIDE_REC_DISK_GB == total


def test_standard_preset_is_the_guide_minimum():
    r = M.preset("standard")
    assert (r.inputs.vcpu, r.inputs.ram_gb, r.inputs.disk_floor_gb) == (8, 32, D.GUIDE_MIN_DISK_GB)
    assert r.inputs.disk_floor_gb == 1298
    assert int(r.disk.value.split()[0]) >= D.GUIDE_MIN_DISK_GB
    assert not any("guide minimum" in w for w in r.warnings)  # meets the minimum: no warning
    assert not any(w.startswith("RAM 12 GB") for w in r.warnings)


def test_recommended_preset_is_the_guide_recommendation():
    r = M.preset("recommended")
    assert (r.inputs.vcpu, r.inputs.ram_gb, r.inputs.disk_floor_gb) == (12, 48, D.GUIDE_REC_DISK_GB)
    assert int(r.disk.value.split()[0]) >= D.GUIDE_REC_DISK_GB


def test_preset_descriptions_state_the_table_total_not_the_text():
    for name in ("standard", "recommended", "large-ha"):
        desc = M.PRESETS[name][0]
        assert "1,298 GB" in desc and "table" in desc, name
    assert "500 GB" in M.PRESETS["standard"][0]
    assert "1 TB" in M.PRESETS["recommended"][0]


def test_disk_never_below_the_guide_minimum_for_a_standard_install():
    r = M.advanced(M.Advanced(vcpu=8, ram_gb=32, elasticsearch=True, alerts_per_day=10))
    assert int(r.disk.value.split()[0]) >= D.GUIDE_MIN_DISK_GB


def test_guide_partition_layout_holds_at_the_floor():
    r = M.advanced(M.Advanced(vcpu=8, ram_gb=32, elasticsearch=True, alerts_per_day=10))
    total = int(r.disk.value.split()[0])
    pg = int(r.partitions["/var/lib/pgsql"].value.split()[0])
    es = int(r.partitions["/var/lib/elasticsearch"].value.split()[0])
    fixed = sum(D.GUIDE_FIXED_PARTITIONS_GB.values())
    assert es == D.GUIDE_ES_PARTITION_GB
    assert total == pytest.approx(fixed + es + pg, abs=1)


def test_partitions_grow_when_the_workload_needs_more():
    small = M.advanced(M.Advanced(alert_days=30))
    big = M.advanced(M.Advanced(alert_days=720, alerts_per_day=50000))
    assert int(big.disk.value.split()[0]) > int(small.disk.value.split()[0])
    assert "grown" in big.disk.reason


def test_guide_minimum_warning_only_below_the_minimum():
    below = M.advanced(M.Advanced(vcpu=6, ram_gb=12)).warnings
    assert any("guide minimum" in w for w in below)
    # The warning names the partition table total, not the text's 500 GB / 1 TB.
    assert any("1298 GB disk, the partition table total" in w for w in below)
    assert not any("guide minimum" in w for w in M.advanced(M.Advanced(vcpu=8, ram_gb=32)).warnings)


def test_warnings_are_not_repeated():
    r = M.advanced(M.Advanced(elasticsearch=False, vcpu=8, ram_gb=32))
    assert sum(w.startswith("Elasticsearch off") for w in r.warnings) == 1


def test_step_mix_uses_per_type_costs_and_predicts_the_measured_mix():
    # The realistic 12-step triage playbook: one of each type, a 10-iteration loop and a create + delete.
    mix = (
        ("set_variable", 1),
        ("find_record", 1),
        ("aggregate_query", 1),
        ("decision", 1),
        ("connector_utility", 1),
        ("code_snippet", 1),
        ("child_playbook", 1),
        ("loop_iteration", 10),
        ("create_record", 1),
        ("delete_record", 1),
        ("delay", 1),
        ("update_record", 1),
    )
    a = M.Advanced(vcpu=16, ram_gb=64, step_mix=mix)
    per_run = M._isolated_run_vcpu_seconds(a) + D.VCPU_SECONDS_PER_ALERT  # the bench run included its alert
    assert 0.85 * 23.8 <= per_run <= 1.15 * 23.8  # measured 23.0 to 24.3 at 16 to 32 vCPU
    assert "step type" in M._run_cpu_basis(a)


def test_step_mix_is_ignored_on_the_small_profile():
    a = M.Advanced(vcpu=6, ram_gb=12, steps_per_playbook=4, step_mix=(("create_record", 4),))
    assert M._run_vcpu_seconds(a) == 4 * D.VCPU_SECONDS_PER_STEP


def test_every_step_type_cost_is_positive():
    assert D.VCPU_SECONDS_PER_STEP_TYPE and all(v > 0 for v in D.VCPU_SECONDS_PER_STEP_TYPE.values())


def test_typical_playbook_size_is_the_measured_triage_playbook():
    a = M.Advanced(vcpu=16, ram_gb=64, steps_per_playbook=D.PLAYBOOK_SIZE_STEPS["typical"])
    per_run = M._isolated_run_vcpu_seconds(a) + D.VCPU_SECONDS_PER_ALERT
    assert abs(per_run - 23.8) <= 0.1 * 23.8  # measured 23.0 to 24.3 vCPU-s per run
    sizes = [D.PLAYBOOK_SIZE_STEPS[k] for k in ("simple", "typical", "heavy")]
    assert sizes == sorted(sizes)


def test_runs_per_alert_sets_the_daily_runs_unless_runs_per_day_is_given():
    assert M.Advanced(alerts_per_day=1000, playbooks_per_alert=2).runs_per_day() == 2000
    assert M.Advanced(alerts_per_day=1000, playbooks_per_alert=2, playbooks_per_day=50).runs_per_day() == 50


def test_alerts_cost_cpu_on_their_own_on_the_standard_install():
    quiet = M.advanced(M.Advanced(vcpu=16, ram_gb=64, alerts_per_day=0, playbooks_per_day=0, connectors=0, users=0))
    busy = M.advanced(M.Advanced(vcpu=16, ram_gb=64, alerts_per_day=86400, playbooks_per_day=0, connectors=0, users=0))
    gained = float(busy.cpu.value.split()[0]) - float(quiet.cpu.value.split()[0])
    # one alert a second at the measured margin, plus the active box's fixed work (the quiet box has none)
    assert gained == pytest.approx(D.VCPU_SECONDS_PER_ALERT_STANDARD + D.VCPU_ACTIVE_STANDARD, abs=0.06)


def test_cpu_names_the_load_that_dominates():
    pb = M.advanced(M.Advanced(vcpu=16, ram_gb=64, alerts_per_day=20000, users=5))
    assert "mostly playbooks" in pb.cpu.value
    # Analysts carry their measured CPU on both installs; on the standard install it stops growing at the
    # 40-analyst page-throughput limit.
    ui = M.advanced(M.Advanced(vcpu=6, ram_gb=24, alerts_per_day=10, users=20, connectors=0))
    assert "mostly analysts" in ui.cpu.value
    std = M.advanced(M.Advanced(vcpu=8, ram_gb=32, alerts_per_day=10, users=40, connectors=0))
    assert "mostly analysts" in std.cpu.value
    more = M.advanced(M.Advanced(vcpu=8, ram_gb=32, alerts_per_day=10, users=80, connectors=0))
    assert more.cpu.value == std.cpu.value


def test_more_than_40_analysts_warns_that_cores_do_not_help():
    r = M.advanced(M.Advanced(vcpu=32, ram_gb=128, users=60))
    assert any("does not help" in w for w in r.warnings)


def test_standard_page_time_comes_from_the_measured_levels():
    r = M.advanced(M.Advanced(users=3, vcpu=8))
    assert r.p50_ui.basis == "measured"
    assert _seconds(r.p50_ui.value) == 5.3  # held at the 20-analyst median, never extrapolated down
    at40 = M.advanced(M.Advanced(users=40, vcpu=16))
    assert _seconds(at40.p50_ui.value) == 6.4 and _seconds(at40.p95_ui.value) == 14.8
    assert M.advanced(M.Advanced(users=40, vcpu=32)).p50_ui.value == at40.p50_ui.value  # flat across vCPU


def _box(d, u, p=4, st=12):
    L = M.PRESETS["large-ha"][1]
    a = M.Advanced(alerts_per_day=d, users=u, playbooks_per_alert=p, steps_per_playbook=st, connectors=2)
    return M.choose_box(a, M.page_floor("prod"), {"vcpu": L.vcpu, "ram_gb": L.ram_gb, "disk_gb": L.disk_floor_gb}), a


@pytest.mark.parametrize(
    "alerts,users,pb,want",
    # The last row is the measured combined run: 20 analysts + 1,200 alerts/hour, one 12-step playbook, 8 vCPU.
    [
        (2400, 26, 4, (8, 32)),
        (2400, 40, 4, (8, 32)),
        (2400, 41, 4, (8, 32)),
        (2400, 80, 4, (8, 32)),
    ],
)
def test_standard_unless_a_measured_limit_binds(alerts, users, pb, want):
    b, _ = _box(alerts, users, pb)
    assert (b["vcpu"], b["ram_gb"]) == want and b["why"] == []


def test_over_40_analysts_stays_standard_and_says_add_nodes():
    b, a = _box(2400, 41)
    r = M.advanced(M.Advanced(**{**a.__dict__, "vcpu": 8, "ram_gb": 32}))
    assert (b["vcpu"], b["ram_gb"]) == (8, 32)
    assert any("add nodes, not cores" in w for w in r.warnings)


def test_heavy_alerts_go_up_with_the_binding_number():
    b, _ = _box(20000, 26)
    assert (b["vcpu"], b["ram_gb"]) in D_LADDER and b["vcpu"] > 8
    assert b["why"] and b["why"][0].startswith("CPU: the workload needs") and "gives 6.4" in b["why"][0]


def test_boxes_are_always_ladder_sizes():
    for d in (100, 2400, 10000, 20000, 40000, 60000):
        for u in (5, 26, 60):
            b, _ = _box(d, u)
            assert (b["vcpu"], b["ram_gb"]) in D_LADDER


def test_no_small_profile_range_warning_on_standard():
    r = M.advanced(M.Advanced(vcpu=8, ram_gb=32, alerts_per_day=2400, users=26, connectors=2))
    assert not any("outside the measured range" in w for w in r.warnings)


D_LADDER = set(__import__("pyfsr.cli.appliance.tune_size_data", fromlist=["x"]).BOX_LADDER)


def test_measured_combined_run_is_the_edge_of_standard():
    # 20 analysts + 1,200 alerts/hour with the 12-step playbook gave 5.0% and 5.7% errors at 8 vCPU, just past
    # the 5% rule. The summed per-load CPU puts it just past the 80% target too: the next size, for CPU.
    b, _ = _box(28800, 20, 1)
    assert (b["vcpu"], b["ram_gb"]) == (12, 48)
    assert b["why"] and b["why"][0].startswith("CPU: the workload needs")
    # Half the runs fits Standard.
    b, _ = _box(14400, 20, 1)
    assert (b["vcpu"], b["ram_gb"]) == (8, 32) and b["why"] == []


def _cpu_vcpu(users, alerts_per_hour, vcpu=8):
    a = M.Advanced(
        vcpu=vcpu,
        ram_gb=4 * vcpu,
        users=users,
        alerts_per_day=alerts_per_hour * 24,
        playbooks_per_alert=1 if alerts_per_hour else 0,
        steps_per_playbook=12,
        connectors=0,
    )
    return float(M.advanced(a).cpu.value.split()[0])


@pytest.mark.parametrize(
    "users,per_hour,measured_pct",
    # Average busy % measured at 8 vCPU (bench:e92-8v-*); the model sums single-load figures only.
    # Single loads: analysts alone, the playbook alone at two rates. Combinations: never fitted.
    [
        (20, 0, 37.4),
        (40, 0, 57.0),
        (0, 600, 41.2),
        (0, 1200, 63.8),
        (20, 1200, 74.1),
        (20, 1200, 86.7),
        (20, 600, 61.8),
        (20, 0, 38.4),
    ],
)
def test_summed_single_loads_predict_the_measured_cpu(users, per_hour, measured_pct):
    predicted = _cpu_vcpu(users, per_hour) / 8 * 100
    assert abs(predicted - measured_pct) <= 0.15 * measured_pct + 2


def test_the_overloaded_runs_are_predicted_over_the_box():
    # 20 analysts + 2,400/hour asked: 7.0% errors, 95% busy, only ~1,820/hour delivered; the playbook alone at
    # 2,400/hour: 92.5% busy.
    assert _cpu_vcpu(20, 2400) > 8 and _cpu_vcpu(0, 2400) > 8


def test_run_cost_is_the_measured_margin_of_the_playbook_alone():
    a = M.Advanced(vcpu=8, ram_gb=32, steps_per_playbook=12)
    with_alert = M._run_vcpu_seconds(a) + D.VCPU_SECONDS_PER_ALERT_STANDARD
    assert abs(with_alert - 10.9) < 0.2  # slope of the 600 and 1,200 an hour runs, alert included
