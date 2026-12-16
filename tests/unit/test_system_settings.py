"""Unit tests for SystemSettingsAPI -- focused on the dev-mode toggles."""

import pytest

from pyfsr.api.system_settings import SystemSettingsAPI

_DEV_RECORD = {
    "uuid": "dev-uuid",
    "name": "Advanced Development Settings",
    "privateValues": {
        "values": [
            {
                "allowCustomConnector": False,
                "allowCustomWidget": False,
                "allow_ai_agent": True,
                "lastModifiedBy": {"id": 3},
            }
        ]
    },
}


class FakeClient:
    def __init__(self):
        self.put_calls = []

    def get(self, endpoint, params=None, **kw):
        return {"hydra:member": [{"name": "root", "parent": None}, _DEV_RECORD]}

    def put(self, endpoint, data=None, params=None, **kw):
        self.put_calls.append((endpoint, data, params))
        return {"uuid": "dev-uuid", **data}


def _api():
    c = FakeClient()
    return SystemSettingsAPI(c), c


def test_get_named_finds_record():
    api, _ = _api()
    assert api.get_named("Advanced Development Settings")["uuid"] == "dev-uuid"


def test_get_named_missing_raises():
    api, _ = _api()
    with pytest.raises(ValueError, match="No system_settings record named"):
        api.get_named("Nope")


def test_get_development_mode_maps_flags():
    api, _ = _api()
    modes = api.get_development_mode()
    assert modes.connectors is False
    assert modes.widgets is False
    assert modes.agents is True
    assert modes["agents"] is True  # dict-compatible


def test_set_development_mode_flips_only_given_flags():
    api, client = _api()
    api.set_development_mode(connectors=True, widgets=True)
    endpoint, body, params = client.put_calls[0]
    assert endpoint == "/api/3/system_settings/dev-uuid"
    assert params == {"$relationships": "true"}
    entry = body["privateValues"]["values"][0]
    assert entry["allowCustomConnector"] is True
    assert entry["allowCustomWidget"] is True
    assert entry["allow_ai_agent"] is True  # untouched (agents not passed)
    assert entry["lastModifiedBy"] == {"id": 3}  # preserved


def test_set_development_mode_requires_a_flag():
    api, _ = _api()
    with pytest.raises(ValueError, match="at least one flag"):
        api.set_development_mode()


# --- custom-code execution + create-if-missing (8.0 section-as-child record) --


class FakeClientNoDevRecord:
    """Root exists, but the Advanced Development Settings record does not yet."""

    def __init__(self):
        self.posted = []
        self.put_calls = []

    def get(self, endpoint, params=None, **kw):
        # Only the root record is present; get_named won't find the dev record.
        return {"hydra:member": [{"name": "root", "parent": None, "uuid": "root-uuid"}]}

    def post(self, endpoint, data=None, **kw):
        self.posted.append((endpoint, data))
        return {"uuid": "new-dev-uuid", **(data or {})}

    def put(self, endpoint, data=None, params=None, **kw):
        self.put_calls.append((endpoint, data, params))
        return {"uuid": "new-dev-uuid", **data}


def test_set_custom_code_execution_maps_to_connectors():
    api, client = _api()
    api.set_custom_code_execution(True)
    _endpoint, body, _params = client.put_calls[0]
    assert body["privateValues"]["values"][0]["allowCustomConnector"] is True


def test_allow_agent_upload_maps_to_agents_flag():
    api, client = _api()
    assert api.agent_upload_allowed() is True
    api.allow_agent_upload(False)
    entry = client.put_calls[0][1]["privateValues"]["values"][0]
    assert entry["allow_ai_agent"] is False
    assert entry["allowCustomConnector"] is False  # untouched


def test_set_development_mode_creates_record_when_missing():
    client = FakeClientNoDevRecord()
    api = SystemSettingsAPI(client)
    api.set_custom_code_execution(True)
    # create-if-missing: POSTed a new dev record parented to root, then PUT the flag.
    assert client.posted, "expected a POST to create the dev-settings record"
    post_endpoint, post_body = client.posted[0]
    assert post_endpoint == "/api/3/system_settings"
    assert post_body["name"] == "Advanced Development Settings"
    assert post_body["parent"] == "/api/3/system_settings/root-uuid"
    assert client.put_calls[0][1]["privateValues"]["values"][0]["allowCustomConnector"] is True


def test_update_unset_removes_a_publicvalues_path_after_the_merge():
    class _Root(FakeClient):
        def get(self, endpoint, params=None, **kw):
            return {
                "hydra:member": [
                    {
                        "uuid": "root-uuid",
                        "name": None,
                        "parent": None,
                        "publicValues": {"workflow_ttl_config": {"ttl": 15, "scheduleId": "x"}, "keep": 1},
                    }
                ]
            }

    c = _Root()
    api = SystemSettingsAPI(c)
    api.update({"workflow_ttl_config": {"ttl": 30}}, unset=["workflow_ttl_config.scheduleId", "missing.key"])
    ((_, data, _),) = c.put_calls
    assert data["publicValues"] == {"workflow_ttl_config": {"ttl": 30}, "keep": 1}


def test_update_needs_a_patch_or_unset():
    api, _ = _api()
    with pytest.raises(ValueError):
        api.update(unset=())


class _RootClient:
    """A stateful root ``system_settings`` record: GET reads it, PUT deep-merges what it is sent."""

    def __init__(self, workflow_log_config):
        self.public_values = {
            "workflow_log_config": workflow_log_config,
            "playbook": {"logs": {"tags": [], "filterOpration": "exclude"}},
        }
        self.put_calls = []

    def get(self, endpoint, params=None, **kw):
        return {
            "hydra:member": [{"uuid": "root-uuid", "name": None, "parent": None, "publicValues": self.public_values}]
        }

    def put(self, endpoint, data=None, params=None, **kw):
        self.put_calls.append(data)
        if data and "publicValues" in data:
            self.public_values = data["publicValues"]
        return {"uuid": "root-uuid", "name": None, "parent": None, "publicValues": self.public_values}


_BAD_STATE = {"debug": False, "failed_workflow": False, "allow_pb_to_override": False}


def test_get_playbook_log_config_is_typed():
    api = SystemSettingsAPI(_RootClient({"debug": False, "failed_workflow": True, "allow_pb_to_override": True}))
    cfg = api.get_playbook_log_config()
    assert cfg.failed_workflow is True and cfg.debug is False and cfg.allow_pb_to_override is True
    assert cfg["failed_workflow"] is True  # dict-compatible


def test_get_playbook_log_config_defaults_when_absent():
    client = _RootClient(None)
    client.public_values = {}
    cfg = SystemSettingsAPI(client).get_playbook_log_config()
    assert (cfg.debug, cfg.failed_workflow, cfg.allow_pb_to_override) == (False, False, False)


def test_set_failed_runs_keeps_the_other_keys():
    client = _RootClient(dict(_BAD_STATE))
    cfg = SystemSettingsAPI(client).set_playbook_log_config(failed_runs=True)
    assert client.put_calls[-1]["publicValues"]["workflow_log_config"] == {
        "debug": False,
        "failed_workflow": True,
        "allow_pb_to_override": False,
    }
    assert cfg.failed_workflow is True and cfg.debug is False
    # the unrelated settings in the same record are sent back untouched
    assert client.put_calls[-1]["publicValues"]["playbook"]["logs"]["filterOpration"] == "exclude"


def test_set_only_writes_the_given_keys():
    client = _RootClient({"debug": False, "failed_workflow": True, "allow_pb_to_override": False})
    SystemSettingsAPI(client).set_playbook_log_config(allow_playbook_override=True)
    assert client.public_values["workflow_log_config"] == {
        "debug": False,
        "failed_workflow": True,
        "allow_pb_to_override": True,
    }


def test_set_with_nothing_to_change_does_not_put():
    client = _RootClient({"debug": False, "failed_workflow": True, "allow_pb_to_override": True})
    cfg = SystemSettingsAPI(client).set_playbook_log_config(failed_runs=True, allow_playbook_override=True)
    assert client.put_calls == []
    assert cfg.allow_pb_to_override is True


def test_set_debug_is_independent_of_failed_runs():
    client = _RootClient(dict(_BAD_STATE))
    cfg = SystemSettingsAPI(client).set_playbook_log_config(debug=True)
    assert cfg.debug is True and cfg.failed_workflow is False


def test_set_playbook_log_config_needs_a_setting():
    with pytest.raises(ValueError, match="at least one setting"):
        SystemSettingsAPI(_RootClient(dict(_BAD_STATE))).set_playbook_log_config()


def test_set_playbook_log_config_rejects_non_bool():
    with pytest.raises(TypeError, match="failed_runs must be a bool"):
        SystemSettingsAPI(_RootClient(dict(_BAD_STATE))).set_playbook_log_config(failed_runs="yes")
