"""Unit tests for RetentionAPI (client.retention): read-back, no-op, validation, schedule pairing, restore."""

from types import SimpleNamespace

import pytest

from pyfsr.api.retention import RECLAIM_SCHEDULE, RECYCLE_BIN_SCHEDULE, RetentionAPI

_BOX_PUBLIC_VALUES = {
    "workflow_ttl_config": {"enabled": True, "ttl": 15},
    "historical_workflow_config": {"completed_wf_transfer_interval": 15, "failed_wf_transfer_interval": 60},
    "workflow_vacuum_config": {"enabled": True, "ttl": "7"},
    "auditlog_ttl_config": {"enabled": False, "ttl": 0},
    "ai_agent_ttl_config": {"enabled": True, "ttl": 15},
    "bin_ttl_config": {"enabled": False, "ttl": 15, "restrictHardDelete": False},
    "workflow_log_config": {"allow_pb_to_override": False, "debug": False, "failed_workflow": True},
}


class _Settings:
    """Stands in for SystemSettingsAPI: a deep-merge store with get/update."""

    def __init__(self, public_values):
        self.pv = public_values
        self.patches = []

    def get_public_values(self):
        return self.pv

    def update(self, patch):
        self.patches.append(patch)
        for section, values in patch.items():
            self.pv[section] = {**self.pv.get(section, {}), **values}


class _Schedules:
    """Stands in for SchedulesAPI: typed-looking rows with get/configure."""

    def __init__(self, rows):
        self.rows = rows
        self.configures = []

    def get(self, name):
        row = self.rows.get(name)
        if row is None:
            return None
        return SimpleNamespace(
            id=row["id"],
            enabled=row["enabled"],
            crontab=SimpleNamespace(day_of_week=row["day_of_week"]),
        )

    def configure(self, name, *, enabled=None, crontab=None):
        self.configures.append((name, enabled, crontab))
        row = self.rows[name]
        if enabled is not None:
            row["enabled"] = enabled
        if crontab and "day_of_week" in crontab:
            row["day_of_week"] = crontab["day_of_week"]
        row["id"] = row["id"] + "-rotated"  # the wf API issues a new token on every PUT
        return self.get(name)


class _Client:
    def __init__(self, public_values, rows=None):
        self.system_settings = _Settings(public_values)
        self.schedules = _Schedules(
            rows
            if rows is not None
            else {
                RECLAIM_SCHEDULE: {"id": "tok-reclaim", "enabled": True, "day_of_week": "0"},
                RECYCLE_BIN_SCHEDULE: {"id": "tok-bin", "enabled": False, "day_of_week": "*"},
            }
        )


def _api(public_values=None, rows=None):
    client = _Client({k: dict(v) for k, v in (public_values or _BOX_PUBLIC_VALUES).items()}, rows)
    return RetentionAPI(client), client


def test_get_reads_every_mapped_setting():
    api, _ = _api()
    s = api.get()
    assert s.playbook_log_purge_enabled is True and s.playbook_log_purge_days == 15
    assert s.playbook_log_reclaim_enabled is True and s.playbook_log_reclaim_frequency == "7"
    assert s.completed_log_move_minutes == 15 and s.failed_log_move_minutes == 60
    assert s.audit_log_purge_enabled is False and s.audit_log_purge_days == 0
    assert s.ai_agent_purge_enabled is True and s.ai_agent_purge_days == 15
    assert s.recycle_bin_purge_enabled is False and s.recycle_bin_purge_days == 15
    assert s.recycle_bin_restrict_hard_delete is False
    assert s.playbook_debug_logging is False and s.debug_failed_playbooks is True
    assert s.allow_playbook_log_override is False


def test_update_writes_only_changed_sections_and_reads_back():
    api, client = _api()
    s = api.update(playbook_log_purge_days=30, failed_log_move_minutes=120)
    assert s.playbook_log_purge_days == 30 and s.failed_log_move_minutes == 120
    assert client.system_settings.patches == [
        {"workflow_ttl_config": {"ttl": 30}, "historical_workflow_config": {"failed_wf_transfer_interval": 120}}
    ]
    assert client.system_settings.pv["workflow_ttl_config"] == {"enabled": True, "ttl": 30}  # sibling key kept
    assert client.schedules.configures == []


def test_update_is_a_no_op_when_values_already_hold():
    api, client = _api()
    api.update(playbook_log_purge_days=15, playbook_debug_logging=False, playbook_log_reclaim_enabled=True)
    assert client.system_settings.patches == []
    assert client.schedules.configures == []


def test_reclaim_daily_writes_setting_then_schedule_like_the_page():
    api, client = _api()
    s = api.update(playbook_log_reclaim_frequency="1")
    assert client.system_settings.patches == [
        {"workflow_vacuum_config": {"ttl": "1", "enabled": True, "scheduleId": "tok-reclaim"}}
    ]
    assert client.schedules.configures == [(RECLAIM_SCHEDULE, True, {"day_of_week": "*"})]
    assert s.playbook_log_reclaim_frequency == "1"


def test_reclaim_weekly_keeps_the_string_type_and_the_schedule_day():
    api, client = _api(rows={RECLAIM_SCHEDULE: {"id": "t", "enabled": True, "day_of_week": "*"}})
    s = api.update(playbook_log_reclaim_frequency="0")
    assert client.system_settings.patches == [
        {"workflow_vacuum_config": {"ttl": "0", "enabled": True, "scheduleId": "t"}}
    ]
    assert client.schedules.configures == [(RECLAIM_SCHEDULE, True, {"day_of_week": "0"})]
    assert s.playbook_log_reclaim_frequency == "0"


def test_reclaim_frequency_already_matching_the_schedule_writes_only_the_setting():
    api, client = _api(public_values={**_BOX_PUBLIC_VALUES, "workflow_vacuum_config": {"enabled": True, "ttl": "0"}})
    api.update(playbook_log_reclaim_frequency="0")
    assert client.system_settings.patches == []  # already stored and scheduled: nothing written
    assert client.schedules.configures == []


def test_reclaim_disable_switches_the_setting_and_the_schedule_off():
    api, client = _api()
    s = api.update(playbook_log_reclaim_enabled=False)
    assert client.system_settings.patches == [
        {"workflow_vacuum_config": {"ttl": "7", "enabled": False, "scheduleId": "tok-reclaim"}}
    ]
    assert client.schedules.configures == [(RECLAIM_SCHEDULE, False, None)]
    assert s.playbook_log_reclaim_enabled is False


def test_reclaim_enable_with_a_stored_seven_keeps_seven_and_the_schedule_day():
    off = {**_BOX_PUBLIC_VALUES, "workflow_vacuum_config": {"enabled": False, "ttl": "7"}}
    api, client = _api(public_values=off, rows={RECLAIM_SCHEDULE: {"id": "t", "enabled": False, "day_of_week": "0"}})
    api.update(playbook_log_reclaim_enabled=True)
    assert client.system_settings.patches == [
        {"workflow_vacuum_config": {"ttl": "7", "enabled": True, "scheduleId": "t"}}
    ]
    assert client.schedules.configures == [(RECLAIM_SCHEDULE, True, None)]


def test_reclaim_frequency_rejects_values_the_page_cannot_write():
    api, _ = _api()
    with pytest.raises(ValueError, match="'0' \\(Weekly\\) or '1' \\(Daily\\)"):
        api.update(playbook_log_reclaim_frequency="7")
    with pytest.raises(ValueError):
        api.update(playbook_log_reclaim_frequency="2")
    with pytest.raises(TypeError, match="must be"):
        api.update(playbook_log_reclaim_frequency=1)


def test_reclaim_without_its_schedule_raises_before_writing():
    api, client = _api(rows={})
    with pytest.raises(LookupError, match="Reclaim Disk Space"):
        api.update(playbook_log_reclaim_frequency="1")
    assert client.system_settings.patches == []


def test_reclaim_read_back_mismatch_raises():
    class _StuckSchedules(_Schedules):
        def configure(self, name, *, enabled=None, crontab=None):
            self.configures.append((name, enabled, crontab))  # accepted, not stored

    api, client = _api()
    client.schedules = _StuckSchedules(client.schedules.rows)
    with pytest.raises(RuntimeError, match="reclaim settings did not stick"):
        api.update(playbook_log_reclaim_frequency="1")


def test_recycle_bin_days_do_not_touch_the_schedule():
    api, client = _api()
    s = api.update(recycle_bin_purge_days=16)
    assert client.system_settings.patches == [{"bin_ttl_config": {"ttl": 16}}]
    assert client.schedules.configures == []
    assert s.recycle_bin_purge_days == 16


def test_recycle_bin_enabled_also_sets_the_cleanup_schedule():
    api, client = _api()
    s = api.update(recycle_bin_purge_enabled=True)
    assert client.system_settings.patches == [{"bin_ttl_config": {"enabled": True}}]
    assert client.schedules.configures == [(RECYCLE_BIN_SCHEDULE, True, None)]
    assert s.recycle_bin_purge_enabled is True


def test_bool_and_int_fields_are_type_checked():
    api, _ = _api()
    with pytest.raises(TypeError):
        api.update(playbook_log_purge_enabled=1)
    with pytest.raises(TypeError):
        api.update(playbook_log_purge_days=True)
    with pytest.raises(ValueError):
        api.update(playbook_log_purge_days=-1)


def test_update_needs_a_setting():
    api, _ = _api()
    with pytest.raises(ValueError, match="at least one setting"):
        api.update()


def test_read_back_mismatch_raises():
    class _Stuck(_Settings):
        def update(self, patch):
            self.patches.append(patch)  # accepted but not stored

    client = _Client({k: dict(v) for k, v in _BOX_PUBLIC_VALUES.items()})
    client.system_settings = _Stuck(client.system_settings.pv)
    with pytest.raises(RuntimeError, match="did not stick"):
        RetentionAPI(client).update(playbook_log_purge_days=30)
