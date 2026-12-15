"""Unit tests for AppSettingsAPI (client.app_settings): autosave interval, comment soft delete, read-back."""

import pytest

from pyfsr.api.app_settings import AppSettingsAPI

_BOX = {
    "playbook": {"autosave": True, "autosaveTime": 15, "logs": {"tags": [{"uuid": "system"}]}},
    "commentModification": {"enabled": True, "softDelete": True, "timeWindow": 300},
}


class _Settings:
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
    client = _Client({k: dict(v) for k, v in (public_values or _BOX).items()})
    return AppSettingsAPI(client), client.system_settings


def test_get_reads_the_three_settings():
    api, _ = _api()
    s = api.get()
    assert s.playbook_autosave_enabled is True
    assert s.playbook_autosave_seconds == 15
    assert s.comment_soft_delete is True


def test_update_writes_only_the_changed_key_and_keeps_siblings():
    api, store = _api()
    s = api.update(playbook_autosave_seconds=30)
    assert store.patches == [{"playbook": {"autosaveTime": 30}}]
    assert store.pv["playbook"]["logs"] == {"tags": [{"uuid": "system"}]}  # sibling kept
    assert s.playbook_autosave_seconds == 30


def test_soft_delete_goes_to_comment_modification():
    api, store = _api()
    s = api.update(comment_soft_delete=False)
    assert store.patches == [{"commentModification": {"softDelete": False}}]
    assert store.pv["commentModification"]["enabled"] is True
    assert s.comment_soft_delete is False


def test_no_op_when_values_already_hold():
    api, store = _api()
    api.update(playbook_autosave_seconds=15, comment_soft_delete=True, playbook_autosave_enabled=True)
    assert store.patches == []


def test_validation():
    api, _ = _api()
    with pytest.raises(ValueError, match="at least one setting"):
        api.update()
    with pytest.raises(ValueError, match=">= 1"):
        api.update(playbook_autosave_seconds=0)
    with pytest.raises(TypeError):
        api.update(playbook_autosave_seconds=True)
    with pytest.raises(TypeError):
        api.update(comment_soft_delete=1)


def test_read_back_mismatch_raises():
    class _Stuck(_Settings):
        def update(self, patch):
            self.patches.append(patch)

    client = _Client({k: dict(v) for k, v in _BOX.items()})
    client.system_settings = _Stuck(client.system_settings.pv)
    with pytest.raises(RuntimeError, match="did not stick"):
        AppSettingsAPI(client).update(playbook_autosave_seconds=20)
