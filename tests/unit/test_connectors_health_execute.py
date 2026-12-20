"""healthcheck fails fast on an unknown config name and answers a 5xx as data; execute routes an agent-bound default;
configurations_by_location places a hub configuration on the hub even though its own record names the self-agent."""

from types import SimpleNamespace

import pytest

from pyfsr.api.connectors import ConnectorsAPI
from pyfsr.exceptions import ConnectorConfigNotFoundError
from pyfsr.models._integration import ConfigurationLocation, ConnectorConfig, ConnectorConfigSummary


class Recorder:
    def __init__(self, get=None, post=None):
        self.gets = []
        self.posts = []
        self._get = get
        self._post = post

    def get(self, endpoint, params=None, **kw):
        self.gets.append((endpoint, params))
        if callable(self._get):
            return self._get(endpoint, params)
        return self._get

    def post(self, endpoint, data=None, params=None, **kw):
        self.posts.append((endpoint, data))
        if callable(self._post):
            return self._post(endpoint, data)
        return self._post


def _api(client, configs=()):
    api = ConnectorsAPI.__new__(ConnectorsAPI)
    api.client = client
    api._configured = None
    api.resolve_version = lambda name: "3.1.0"
    api.clear_cache = lambda: None
    api._find_configuration_by_name = lambda connector, name, **kw: None
    api.configurations = lambda connector: list(configs)
    api._configurations_anywhere = lambda connector: list(configs)
    return api


def _http_error(status, body=None, text=""):
    resp = SimpleNamespace(status_code=status, json=lambda: body if body is not None else {}, text=text)
    err = Exception(f"HTTP {status}")
    err.response = resp
    return err


# ---- healthcheck --------------------------------------------------------------------------------


def test_unknown_config_name_fails_fast_without_calling_the_server():
    client = Recorder(get={"status": "Available"})
    api = _api(client, configs=[ConnectorConfigSummary(config_id="c1", name="Default", default=True)])
    with pytest.raises(ConnectorConfigNotFoundError) as err:
        api.healthcheck("virustotal", config="vt-default")
    assert "Default" in str(err.value)
    assert client.gets == []  # no healthcheck request was sent


def test_a_server_5xx_comes_back_as_an_error_result():
    def boom(endpoint, params):
        raise _http_error(500, body={"message": "Connector healthcheck failed"})

    client = Recorder(get=boom)
    api = _api(client, configs=[ConnectorConfigSummary(config_id="c1", name="Default", default=True)])
    res = api.healthcheck("virustotal")
    assert res.status == "error"
    assert res.http_status == 500
    assert "Connector healthcheck failed" in res.message


def test_a_5xx_with_an_html_page_gives_a_readable_message():
    def boom(endpoint, params):
        raise _http_error(500, text="<html><body>Internal Server Error</body></html>")

    client = Recorder(get=boom)
    api = _api(client, configs=[ConnectorConfigSummary(config_id="c1", name="Default", default=True)])
    res = api.healthcheck("virustotal")
    assert res.status == "error" and "<html" not in res.message


def test_a_non_server_error_still_raises():
    def boom(endpoint, params):
        raise _http_error(403, body={"message": "denied"})

    client = Recorder(get=boom)
    api = _api(client, configs=[ConnectorConfigSummary(config_id="c1", name="Default", default=True)])
    with pytest.raises(Exception, match="HTTP 403"):
        api.healthcheck("virustotal")


# ---- execute: an agent-bound default goes through the agent path ----------------------------


def test_execute_with_an_agent_bound_default_uses_the_agent_path(monkeypatch):
    client = Recorder(post={"status": "Success"})
    api = _api(client, configs=[])  # the hub has no configuration of its own
    api.configurations_by_location = lambda connector: [
        ConfigurationLocation(name="Lab", config_id="c-agent", default=True, agent="ag-1")
    ]
    routed = []
    api._execute_on_agent = lambda connector, operation, target, params, timeout: routed.append(target) or "agent-run"
    assert api.execute("virustotal", "lookup") == "agent-run"
    assert routed and routed[0].config_id == "c-agent"
    assert all("/api/integration/execute/" not in endpoint for endpoint, _ in client.posts)


def test_execute_with_a_hub_default_keeps_the_direct_call(monkeypatch):
    client = Recorder(post={"status": "Success", "data": {}})
    api = _api(client, configs=[ConnectorConfigSummary(config_id="c1", name="Default", default=True)])
    api.configurations_by_location = lambda connector: pytest.fail("no location lookup when the hub has a default")
    api._execute_on_agent = lambda *a, **k: pytest.fail("a hub default never takes the agent path")
    api.execute("virustotal", "lookup")
    assert client.posts[-1][0] == "/api/integration/execute/"


# ---- configurations_by_location: the record's own agent field must not move a hub config ---------


def test_hub_configuration_is_not_placed_on_an_agent_by_its_self_agent_field(monkeypatch):
    def get(endpoint, params):
        return {"data": [{"id": 165, "name": "virustotal", "version": "3.1.0"}]}

    def post(endpoint, data):
        return {"data": [{"agent": "ag-1", "conn_id": 190}]}

    client = Recorder(get=get, post=post)
    api = _api(client)
    api.list_configurations = lambda page_size=100, **kw: [
        ConnectorConfig(config_id="hub-cfg", connector=165, agent="self-agent-id", name="Default", default=True),
        ConnectorConfig(config_id="agent-cfg", connector=190, agent=None, name="Lab", default=False),
    ]
    locs = {loc.config_id: loc.agent for loc in api.configurations_by_location("virustotal")}
    assert locs == {"hub-cfg": "", "agent-cfg": "ag-1"}
