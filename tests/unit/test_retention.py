"""Unit tests for RetentionAPI (client.retention): read-back, no-op, validation, restore."""

import pytest

from pyfsr.api.retention import RetentionAPI

_BOX_PUBLIC_VALUES = {
    "workflow_ttl_config": {"enabled": True, "ttl": 15},
    "historical_workflow_config": {"completed_wf_transfer_interval": 15, "failed_wf_transfer_interval": 60},
    "workflow_vacuum_config": {"enabled": True, "ttl": "7"},
    "auditlog_ttl_config": {"enabled": False, "ttl": 0},
    "ai_agent_ttl_config": {"enabled": True, "ttl": 15},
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


class _Client:
    def __init__(self, public_values):
        self.system_settings = _Settings(public_values)


def _api(public_values=None):
    client = _Client({k: dict(v) for k, v in (public_values or _BOX_PUBLIC_VALUES).items()})
    return RetentionAPI(client), client.system_settings


def test_get_reads_every_mapped_setting():
    api, _ = _api()
    s = api.get()
    assert s.playbook_log_purge_enabled is True and s.playbook_log_purge_days == 15
    assert s.playbook_log_reclaim_enabled is True and s.playbook_log_reclaim_frequency == "7"
    assert s.completed_log_move_minutes == 15 and s.failed_log_move_minutes == 60
    assert s.audit_log_purge_enabled is False and s.audit_log_purge_days == 0
    assert s.ai_agent_purge_enabled is True and s.ai_agent_purge_days == 15
    assert s.playbook_debug_logging is False and s.debug_failed_playbooks is True
    assert s.allow_playbook_log_override is False


def test_update_writes_only_changed_sections_and_reads_back():
    api, store = _api()
    s = api.update(playbook_log_purge_days=30, failed_log_move_minutes=120)
    assert s.playbook_log_purge_days == 30 and s.failed_log_move_minutes == 120
    assert store.patches == [
        {"workflow_ttl_config": {"ttl": 30}, "historical_workflow_config": {"failed_wf_transfer_interval": 120}}
    ]
    assert store.pv["workflow_ttl_config"] == {"enabled": True, "ttl": 30}  # sibling key kept


def test_update_is_a_no_op_when_values_already_hold():
    api, store = _api()
    api.update(playbook_log_purge_days=15, playbook_debug_logging=False)
    assert store.patches == []


def test_reclaim_frequency_keeps_the_string_type():
    api, store = _api()
    s = api.update(playbook_log_reclaim_frequency="0")
    assert store.patches == [{"workflow_vacuum_config": {"ttl": "0"}}]
    assert s.playbook_log_reclaim_frequency == "0"


def test_reclaim_frequency_rejects_an_int():
    api, _ = _api()
    with pytest.raises(ValueError, match="digit string"):
        api.update(playbook_log_reclaim_frequency=7)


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
