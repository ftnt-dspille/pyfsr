"""Sizing calculator: workload in, box and settings out."""

import pytest
from _tune_fakes import FakeBox

from pyfsr.cli.appliance import tune_size
from pyfsr.cli.appliance.tune import build_plan, read_state
from pyfsr.cli.appliance.tune_profiles import PROFILES, SETTINGS_BY_KEY


def test_small_workload_is_held_at_the_guide_minimum_and_keeps_the_need():
    s = tune_size.size(tune_size.Workload(alerts_per_hour=100, playbooks_per_alert=4, users=5))
    assert (s.vcpu.value, s.ram_gb.value) == ("8", "32")  # guide minimum for a standard install
    assert "needed" in s.vcpu.reason and "guide minimum" in s.vcpu.reason
    small = PROFILES["small"]
    for key in ("celery.autoscale", "uwsgi.integrations.processes", "php.max_children"):
        assert s.settings[key].value == small[key][0], key


def test_every_sized_setting_is_a_managed_setting():
    s = tune_size.size(tune_size.Workload())
    assert set(s.settings) <= set(SETTINGS_BY_KEY)


def test_more_users_and_load_grow_the_box_and_flag_extrapolation():
    small = tune_size.size(tune_size.Workload())
    big = tune_size.size(tune_size.Workload(alerts_per_hour=600, users=25, playbooks_per_alert=4, playbook_seconds=30))
    assert int(big.vcpu.value) > int(small.vcpu.value)
    # RAM only grows past the guide floor (32 GB) when the computed need is above it.
    assert int(big.ram_gb.value) > int(small.ram_gb.value)
    assert int(big.settings["php.max_children"].value) >= 29
    assert big.vcpu.basis == "extrapolated"
    assert any("10 users" in w for w in big.warnings)


def test_guide_tier_and_ha_warning():
    s = tune_size.size(tune_size.Workload(alerts_per_hour=2000, playbooks_per_alert=4))
    assert any("HA cluster" in w for w in s.warnings)
    low = tune_size.size(tune_size.Workload(alerts_per_hour=10, playbooks_per_alert=2))
    assert low.fortinet_tier.value == "8 vCPU, 32 GB, 1,298 GB minimum"
    # The disk figure is the guide partition table total, and the reason names the text/table split.
    assert "partition table total 1298 GB" in low.fortinet_tier.reason
    assert "500 GB minimum / 1 TB recommended" in low.fortinet_tier.reason


def test_elasticsearch_adds_memory():
    # Use a load whose computed RAM need is above the guide floor, so the ES memory shows up.
    off = tune_size.size(tune_size.Workload(alerts_per_hour=600, users=25, playbooks_per_alert=4, playbook_seconds=30))
    on = tune_size.size(
        tune_size.Workload(
            alerts_per_hour=600, users=25, playbooks_per_alert=4, playbook_seconds=30, elasticsearch=True
        )
    )
    assert float(on.ram_gb.reason.split(" GB")[0]) > float(off.ram_gb.reason.split(" GB")[0])


def test_disk_follows_retention():
    # Small retention sits under the guide floor (the partition table total, 1,298 GB), so use a
    # workload that needs the disk.
    a = tune_size.size(tune_size.Workload(alerts_per_hour=2000, alert_days=30))
    b = tune_size.size(tune_size.Workload(alerts_per_hour=2000, alert_days=180))
    assert int(b.disk_gb.value) > int(a.disk_gb.value)


def test_disk_never_below_the_guide_minimum():
    from pyfsr.cli.appliance import tune_size_data as D

    s = tune_size.size(tune_size.Workload(alerts_per_hour=1, alert_days=1))
    assert int(s.disk_gb.value) == D.GUIDE_MIN_DISK_GB == 1298


def test_bad_input_rejected():
    with pytest.raises(ValueError):
        tune_size.size(tune_size.Workload(playbook_seconds=0))


def test_profile_table_feeds_build_plan():
    s = tune_size.size(tune_size.Workload(users=20))
    plan = build_plan(read_state(FakeBox()), "sized", table=s.profile_table())
    assert not plan.errors
    assert any(c.key == "php.max_children" for c in plan.changes)
