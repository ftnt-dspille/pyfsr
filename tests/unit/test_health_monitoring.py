"""Unit tests for HealthMonitoringAPI (client.health_monitoring): HA read/write, no-op, validation."""

from types import SimpleNamespace

import pytest

from pyfsr.api.health_monitoring import SECTION, HealthMonitoringAPI

_HA = {
    "heartbeat_interval": 5,
    "missed_heartbeat_count": 3,
    "email": None,
    "enabled": False,
    "memory_threshold": 80,
    "service": "smtp",
    "swap_memory_threshold": 50,
    "cpu_threshold": 80,
    "disk_threshold": 80,
    "workflow_threshold": 100,
    "wal_threshold": 20,
    "pg_replication_lag_threshold": 3,
}


class _AuthConfig:
    """Stands in for AuthConfigAPI: get_raw returns rows, set_section replaces a whole section."""

    def __init__(self, section):
        self.store = {SECTION: dict(section)}
        self.writes = []

    def get_raw(self, section):
        return [SimpleNamespace(key=k, value=v) for k, v in self.store[section].items()]

    def set_section(self, section, value):
        self.writes.append((section, dict(value)))
        self.store[section] = dict(value)
        return SimpleNamespace(response="Success")


class _Client:
    def __init__(self, section=_HA):
        self.auth_config = _AuthConfig(section)


def _api(section=_HA):
    client = _Client(section)
    return HealthMonitoringAPI(client), client.auth_config


def test_get_maps_the_ha_section_to_typed_fields():
    api, _ = _api()
    hm = api.get()
    assert hm.notifications_enabled is False and hm.email is None and hm.service == "smtp"
    assert hm.monitoring_interval_minutes == 5 and hm.memory_threshold == 80
    assert hm.cpu_threshold == 80 and hm.disk_threshold == 80
    assert hm.workflow_threshold == 100 and hm.wal_threshold_gb == 20


def test_enable_writes_the_whole_section_once_and_reads_back():
    api, auth = _api()
    hm = api.update(notifications_enabled=True, email="ops@example.com")
    assert len(auth.writes) == 1
    section, value = auth.writes[0]
    assert section == SECTION
    # every key the page sends is in the body, including the three it does not show
    assert set(value) == set(_HA)
    assert value["enabled"] is True and value["email"] == "ops@example.com"
    assert value["missed_heartbeat_count"] == 3 and value["swap_memory_threshold"] == 50
    assert value["pg_replication_lag_threshold"] == 3
    assert hm.notifications_enabled is True and hm.email == "ops@example.com"


def test_enabling_without_an_email_raises_before_writing():
    api, auth = _api()
    with pytest.raises(ValueError, match="email address is required"):
        api.update(notifications_enabled=True)
    assert auth.writes == []


def test_set_notifications_enabled_passes_the_email_through():
    api, auth = _api()
    hm = api.set_notifications_enabled(True, email="ops@example.com")
    assert hm.notifications_enabled is True and auth.writes[0][1]["email"] == "ops@example.com"


def test_clearing_the_email_stores_null_like_the_page():
    on = {**_HA, "enabled": True, "email": "ops@example.com"}
    api, auth = _api(on)
    api.set_notifications_enabled(False, email="")
    assert auth.writes[0][1]["email"] is None and auth.writes[0][1]["enabled"] is False


def test_threshold_change_keeps_the_other_keys():
    api, auth = _api()
    hm = api.update(memory_threshold=85)
    value = auth.writes[0][1]
    assert value["memory_threshold"] == 85 and value["cpu_threshold"] == 80
    assert hm.memory_threshold == 85


def test_no_op_when_the_values_already_hold():
    api, auth = _api()
    hm = api.update(notifications_enabled=False, memory_threshold=80, monitoring_interval_minutes=5)
    assert auth.writes == []
    assert hm.memory_threshold == 80


def test_thresholds_are_range_checked_and_typed():
    api, auth = _api()
    with pytest.raises(ValueError, match="memory_threshold must be 10-100"):
        api.update(memory_threshold=101)
    with pytest.raises(ValueError, match="wal_threshold_gb must be 10-1000"):
        api.update(wal_threshold_gb=5)
    with pytest.raises(ValueError, match="monitoring_interval_minutes must be 5-120"):
        api.update(monitoring_interval_minutes=4)
    with pytest.raises(ValueError, match="monitoring_interval_minutes must be 5-120"):
        api.update(monitoring_interval_minutes=121)
    with pytest.raises(TypeError, match="must be an int"):
        api.update(cpu_threshold=True)
    with pytest.raises(TypeError, match="notifications_enabled must be a bool"):
        api.update(notifications_enabled=1)
    with pytest.raises(ValueError, match="at least one setting"):
        api.update()
    assert auth.writes == []


def test_read_back_mismatch_raises():
    class _Stuck(_AuthConfig):
        def set_section(self, section, value):
            self.writes.append((section, dict(value)))  # accepted, not stored

    client = _Client()
    client.auth_config = _Stuck(_HA)
    with pytest.raises(RuntimeError, match="did not stick"):
        HealthMonitoringAPI(client).update(memory_threshold=90)


def test_service_is_read_from_the_section():
    api, _ = _api({**_HA, "service": "exchange"})
    assert api.get().service == "exchange"


def test_service_switch_to_exchange_writes_the_section_and_reads_back():
    api, auth = _api()
    hm = api.update(service="exchange")
    assert len(auth.writes) == 1
    value = auth.writes[0][1]
    assert value["service"] == "exchange"
    # the other keys, including the three the page does not show, are sent as read
    assert value["enabled"] is False and value["email"] is None and value["missed_heartbeat_count"] == 3
    assert hm.service == "exchange"


def test_service_back_to_smtp_is_a_write_and_a_no_op_when_already_set():
    api, auth = _api({**_HA, "service": "exchange"})
    api.update(service="smtp")
    assert auth.writes[0][1]["service"] == "smtp"
    api.update(service="smtp")  # now stored as smtp already
    assert len(auth.writes) == 1


def test_service_with_notifications_goes_in_one_write():
    api, auth = _api()
    hm = api.update(notifications_enabled=True, email="ops@example.com", service="exchange")
    assert len(auth.writes) == 1
    assert auth.writes[0][1]["service"] == "exchange" and auth.writes[0][1]["enabled"] is True
    assert hm.service == "exchange" and hm.notifications_enabled is True


def test_service_must_be_smtp_or_exchange_and_a_string():
    api, auth = _api()
    with pytest.raises(ValueError, match="service must be one of smtp, exchange, got 'sms'"):
        api.update(service="sms")
    with pytest.raises(ValueError, match="got 'SMTP'"):
        api.update(service="SMTP")  # the stored values are lower case
    with pytest.raises(TypeError, match="service must be a str"):
        api.update(service=1)
    assert auth.writes == []
