"""execute() on an agent-bound configuration runs through a temporary one-step playbook.

The direct execute call is fire-and-forget for agents, so these tests fake the
whole path: configurations by location, the agent list, the playbook and
collection store, and the run. Nothing touches an appliance.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import yaml

from pyfsr.api.connectors import ConnectorsAPI

A1, A2 = "a" * 32, "b" * 32
HUB_CFG = "hub-cfg-uuid"
AGENT_CFG = "9f1c2d3e-0000-4000-8000-000000000001"
OTHER_AGENT_CFG = "9f1c2d3e-0000-4000-8000-000000000002"


class Store:
    """The playbook and collection store the fake box keeps."""

    def __init__(self):
        self.playbooks: dict[str, SimpleNamespace] = {}
        self.collections: dict[str, SimpleNamespace] = {}
        self.imported: list[str] = []
        self.deleted: list[str] = []
        self.run_step_result: dict | None = {"data": {"result": [{"name": "banned"}]}, "status": "Success"}
        self.run_raises: Exception | None = None
        self.run_status = "finished"


class FakePlaybooks:
    def __init__(self, store: Store):
        self.s = store

    def find(self, *, name=None, **_):
        return [p for p in self.s.playbooks.values() if name is None or p.name == name]

    def delete(self, uuid, *, hard=True):
        self.s.deleted.append(f"playbook:{uuid}")
        self.s.playbooks.pop(uuid, None)

    def run_and_wait(self, playbook, *, env=None, timeout=120, **_):
        assert env == {"force_debug": True}, "the run must carry force_debug so the step result is recorded"
        if self.s.run_raises is not None:
            raise self.s.run_raises
        return SimpleNamespace(pk="run-7", status=self.s.run_status, failure=None)

    def run_env(self, pk):
        steps = {}
        if self.s.run_step_result is not None:
            steps["Run On Agent"] = SimpleNamespace(result=self.s.run_step_result, status="finished")
        return SimpleNamespace(steps=steps, status="finished")


class FakeCollections:
    def __init__(self, store: Store):
        self.s = store

    def import_from_yaml(self, text):
        self.s.imported.append(text)
        doc = yaml.safe_load(text)
        coll_name = doc["collection"]
        coll_uuid = f"coll-{len(self.s.collections) + 1}"
        self.s.collections[coll_uuid] = SimpleNamespace(name=coll_name, uuid=coll_uuid)
        for pb in doc["playbooks"]:
            uuid = f"pb-{len(self.s.playbooks) + 1}"
            self.s.playbooks[uuid] = SimpleNamespace(name=pb["name"], uuid=uuid, collection=coll_uuid)
        return [self.s.collections[coll_uuid]]

    def list(self, **_):
        return list(self.s.collections.values())

    def delete(self, uuid, *, hard=True):
        self.s.deleted.append(f"collection:{uuid}")
        self.s.collections.pop(uuid, None)


class FakeAgents:
    def list(self, **_):
        return [
            SimpleNamespace(agentId=A1, name="edge-1", uuid="u1"),
            SimpleNamespace(agentId=A2, name="edge-2", uuid="u2"),
        ]


class FakeClient:
    def __init__(self, store: Store | None = None, rows=None):
        self.s = store or Store()
        self.rows = rows if rows is not None else _default_rows()
        self.post_calls: list[tuple[str, dict]] = []
        self.playbooks = FakePlaybooks(self.s)
        self.workflow_collections = FakeCollections(self.s)
        self.agents = FakeAgents()

    def get(self, endpoint, params=None, **_):
        if endpoint == "/api/3/agents":
            return {
                "hydra:member": [
                    {"agentId": A1, "uuid": "u1", "name": "edge-1"},
                    {"agentId": A2, "uuid": "u2", "name": "edge-2"},
                ]
            }
        if endpoint == "/api/integration/connectors/":
            return {"data": [{"name": "fortigate-firewall", "id": 30, "version": "5.4.0"}]}
        if endpoint.startswith("/api/integration/configuration/"):
            return {"data": self.rows, "nextPage": None}
        raise AssertionError(f"unexpected GET {endpoint}")

    def post(self, endpoint, data=None, **_):
        if endpoint.startswith("/api/integration/connectors/agents/fortigate-firewall/5.4.0/"):
            return {"data": [{"agent": A1, "conn_id": 613}, {"agent": A2, "conn_id": 626}]}
        self.post_calls.append((endpoint, data))
        return {"status": "Success", "data": {}}


def _default_rows():
    return [
        {"name": "FGT_Hub", "config_id": HUB_CFG, "default": True, "connector": 30, "agent": None},
        {"name": "FGT_DunderMifflin", "config_id": AGENT_CFG, "default": True, "connector": 613, "agent": A1},
        {"name": "FGT_Lab", "config_id": OTHER_AGENT_CFG, "default": False, "connector": 626, "agent": A2},
    ]


def _api(**kw):
    client = FakeClient(**kw)
    return ConnectorsAPI(client), client


PARAMS = {"vdom": "", "method": "Quarantine Based", "note": 'quote " and {braces} and \\ slash'}


def test_config_uuid_on_an_agent_runs_through_a_playbook_not_the_direct_call():
    api, client = _api()
    res = api.execute("fortigate-firewall", "get_blocked_ip", config=AGENT_CFG, params=PARAMS)

    assert client.post_calls == [], "the direct execute call must not be made for an agent-bound configuration"
    assert res.status == "Success"
    assert res.data == {"result": [{"name": "banned"}]}
    assert res.agent == "edge-1"
    assert res.agent_id == A1
    assert res.run_pk == "run-7"
    assert res.via_playbook.startswith("pyfsr-agent-exec-")
    assert res.playbook_removed is True


def test_generated_playbook_binds_the_connector_step_to_the_agent_configuration():
    api, client = _api()
    api.execute("fortigate-firewall", "get_blocked_ip", config=AGENT_CFG, params=PARAMS)

    doc = yaml.safe_load(client.s.imported[0])
    steps = {s["name"]: s for s in doc["playbooks"][0]["steps"]}
    assert steps["Start"]["type"] == "start"
    run = steps["Run On Agent"]
    assert run["type"] == "connector"
    assert run["connector"] == "fortigate-firewall"
    assert run["operation"] == "get_blocked_ip"
    assert run["config"] == AGENT_CFG
    assert run["params"] == PARAMS, "params must survive the YAML round trip unchanged"
    assert doc["collection"] == doc["playbooks"][0]["name"], "the playbook gets a collection of its own"


def test_temp_playbook_and_collection_are_removed_after_success():
    api, client = _api()
    api.execute("fortigate-firewall", "get_blocked_ip", config=AGENT_CFG, params={})
    assert client.s.playbooks == {}
    assert client.s.collections == {}
    assert {d.split(":")[0] for d in client.s.deleted} == {"playbook", "collection"}


def test_agent_name_without_config_picks_the_default_configuration_on_that_agent():
    api, client = _api()
    res = api.execute("fortigate-firewall", "get_blocked_ip", agent="edge-2", params={})
    doc = yaml.safe_load(client.s.imported[0])
    assert doc["playbooks"][0]["steps"][1]["config"] == OTHER_AGENT_CFG
    assert res.agent == "edge-2"
    assert res.agent_id == A2


def test_agent_name_with_config_name_selects_that_agents_configuration():
    api, client = _api()
    res = api.execute("fortigate-firewall", "get_blocked_ip", agent="edge-1", config="FGT_DunderMifflin", params={})
    assert res.agent == "edge-1"
    assert yaml.safe_load(client.s.imported[0])["playbooks"][0]["steps"][1]["config"] == AGENT_CFG


def test_hub_configuration_keeps_the_direct_call_and_no_playbook():
    api, client = _api()
    api.execute("fortigate-firewall", "get_blocked_ip", config=HUB_CFG, params={})
    assert client.s.imported == []
    assert client.post_calls[0][0] == "/api/integration/execute/"
    assert client.post_calls[0][1]["config"] == HUB_CFG


def test_hub_default_without_agent_or_config_keeps_the_direct_call():
    api, client = _api()
    api.execute("fortigate-firewall", "get_blocked_ip", params={})
    assert client.s.imported == []
    assert client.post_calls[0][0] == "/api/integration/execute/"


def test_agent_config_not_on_that_agent_is_refused_before_anything_is_created():
    api, client = _api()
    with pytest.raises(ValueError, match="no configuration on agent 'edge-2' named 'FGT_DunderMifflin'"):
        api.execute("fortigate-firewall", "get_blocked_ip", agent="edge-2", config="FGT_DunderMifflin", params={})
    assert client.s.imported == []
    assert client.post_calls == []


def test_name_shared_by_two_agent_configurations_asks_for_the_uuid():
    rows = _default_rows() + [
        {"name": "FGT_DunderMifflin", "config_id": OTHER_AGENT_CFG, "default": False, "connector": 626, "agent": A2}
    ]
    api, client = _api(rows=rows)
    with pytest.raises(ValueError, match="pass agent= or the configuration's UUID"):
        api.execute("fortigate-firewall", "get_blocked_ip", config="FGT_DunderMifflin", params={})
    assert client.s.imported == []


def test_agent_with_several_configs_and_no_default_asks_for_config():
    rows = [
        {"name": "A", "config_id": "c1", "default": False, "connector": 613, "agent": A1},
        {"name": "B", "config_id": "c2", "default": False, "connector": 613, "agent": A1},
    ]
    api, client = _api(rows=rows)
    with pytest.raises(ValueError, match="pass config="):
        api.execute("fortigate-firewall", "get_blocked_ip", agent="edge-1", params={})


def test_failed_run_still_removes_the_temp_playbook_and_raises():
    api, client = _api()
    client.s.run_step_result = None  # the connector step never produced a result
    with pytest.raises(RuntimeError, match="gave no step result"):
        api.execute("fortigate-firewall", "get_blocked_ip", config=AGENT_CFG, params={})
    assert client.s.playbooks == {}
    assert client.s.collections == {}


def test_timeout_still_removes_the_temp_playbook_and_propagates():
    api, client = _api()
    client.s.run_raises = TimeoutError("no terminal state")
    with pytest.raises(TimeoutError):
        api.execute("fortigate-firewall", "get_blocked_ip", config=AGENT_CFG, params={}, timeout=5)
    assert client.s.playbooks == {}
    assert client.s.collections == {}


def test_import_failure_still_sweeps_anything_left_by_name():
    api, client = _api()

    def broken_import(text):
        name = yaml.safe_load(text)["collection"]
        client.s.collections["half"] = SimpleNamespace(name=name, uuid="half")
        raise ValueError("import broke half way")

    client.workflow_collections.import_from_yaml = broken_import
    with pytest.raises(ValueError, match="import broke"):
        api.execute("fortigate-firewall", "get_blocked_ip", config=AGENT_CFG, params={})
    assert client.s.collections == {}
