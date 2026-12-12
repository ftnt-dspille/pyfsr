"""Sizing calculator: workload in, box and settings out."""

import pytest
from _tune_fakes import FakeBox

from pyfsr.cli.appliance import tune_size
from pyfsr.cli.appliance.tune import build_plan, read_state
from pyfsr.cli.appliance.tune_profiles import PROFILES, SETTINGS_BY_KEY


def test_measured_workload_reproduces_small_profile():
    s = tune_size.size(tune_size.Workload(alerts_per_hour=100, playbooks_per_alert=4, users=5))
    assert (s.vcpu.value, s.ram_gb.value) == ("6", "12")
    small = PROFILES["small"]
    for key in (
        "celery.autoscale",
        "uwsgi.integrations.processes",
        "php.max_children",
        "pg.shared_buffers",
        "tomcat.xmx",
    ):
        assert s.settings[key].value == small[key][0], key
    assert s.vcpu.basis == "measured"


def test_every_sized_setting_is_a_managed_setting():
    s = tune_size.size(tune_size.Workload())
    assert set(s.settings) <= set(SETTINGS_BY_KEY)


def test_more_users_and_load_grow_the_box_and_flag_extrapolation():
    small = tune_size.size(tune_size.Workload())
    big = tune_size.size(tune_size.Workload(alerts_per_hour=300, users=25))
    assert int(big.vcpu.value) > int(small.vcpu.value)
    assert int(big.ram_gb.value) > int(small.ram_gb.value)
    assert int(big.settings["php.max_children"].value) >= 29
    assert big.vcpu.basis == "extrapolated"
    assert any("10 users" in w for w in big.warnings)


def test_fortinet_tier_and_ha_warning():
    s = tune_size.size(tune_size.Workload(alerts_per_hour=2000, playbooks_per_alert=4))
    assert s.fortinet_tier.value == "active/active HA"
    low = tune_size.size(tune_size.Workload(alerts_per_hour=10, playbooks_per_alert=2))
    assert low.fortinet_tier.value == "4 cores, 16 GB"


def test_elasticsearch_adds_memory():
    off = tune_size.size(tune_size.Workload())
    on = tune_size.size(tune_size.Workload(elasticsearch=True))
    assert int(on.ram_gb.value) > int(off.ram_gb.value)


def test_disk_follows_retention():
    a = tune_size.size(tune_size.Workload(alert_days=30))
    b = tune_size.size(tune_size.Workload(alert_days=180))
    assert int(b.disk_gb.value) > int(a.disk_gb.value)


def test_bad_input_rejected():
    with pytest.raises(ValueError):
        tune_size.size(tune_size.Workload(playbook_seconds=0))


def test_profile_table_feeds_build_plan():
    s = tune_size.size(tune_size.Workload(users=20))
    plan = build_plan(read_state(FakeBox()), "sized", table=s.profile_table())
    assert not plan.errors
    assert any(c.key == "php.max_children" for c in plan.changes)
