"""connectors.upgrade(): the safe order, refusals before any change, the playbook refresh and the ingestion rebuild."""

import json

import pytest

from pyfsr.api.connectors import ConnectorPackageError, ConnectorsAPI

AGENT = "0123456789abcdef0123456789abcdef"
HUB_CFG = {"config_id": "h1", "name": "hub", "default": True, "agent": None, "teams": [], "config": {}}
AGENT_CFG = {"config_id": "a1", "name": "on-agent", "default": False, "agent": AGENT, "teams": [], "config": {}}


class Agents:
    def __init__(self, calls):
        self.calls = calls

    def resolve(self, ref):
        return AGENT if ref in ("edge-1", AGENT) else ref

    def upgrade_connector(self, agent, **kw):
        self.calls.append(("agent_upgrade", agent, kw["version"], kw["host"]))


class Client:
    def __init__(self, calls):
        self.agents = Agents(calls)


def _folder(tmp_path, version, playbooks=True):
    d = tmp_path / "demo"
    d.mkdir(exist_ok=True)
    (d / "info.json").write_text(json.dumps({"name": "demo", "version": version}))
    if playbooks:
        (d / "playbooks").mkdir(exist_ok=True)
        (d / "playbooks" / "playbooks.json").write_text("{}")
    return d


@pytest.fixture
def box(monkeypatch):
    """A ConnectorsAPI whose server calls are recorded in order."""
    calls = []
    api = ConnectorsAPI.__new__(ConnectorsAPI)
    api.client = Client(calls)
    state = {"installed": ["1.0.0"], "configs": [HUB_CFG, AGENT_CFG], "ingestion": {"a1": {"schedule": None}}}
    api.list_configured = lambda refresh=False: [
        type("C", (), {"name": "demo", "version": v})() for v in state["installed"]
    ]
    api._snapshot_configurations = lambda name: list(state["configs"])
    api._snapshot_ingestion = lambda name, cid: state["ingestion"].get(cid)

    def install_from_dir(src, **kw):
        calls.append(("install", kw["replace"], kw["on_existing_version"]))

    api.install_from_dir = install_from_dir
    api.uninstall = lambda name, version=None: calls.append(("uninstall", version))
    api._restore_missing_configurations = lambda name, v, snap, **kw: calls.append(("restore_configs", v)) or ["h1"]
    api._restore_ingestion = lambda name, v, snap: calls.append(("rebuild_ingestion", sorted(snap))) or sorted(snap)
    api.healthcheck = lambda name, config=None: type("H", (), {"status": "Available"})()
    return api, calls, state


def test_upgrade_runs_the_safe_order(box, tmp_path):
    api, calls, _ = box
    out = api.upgrade(_folder(tmp_path, "1.0.1"), hosts={"edge-1": "HOST"})
    assert [c[0] for c in calls] == [
        "install",
        "agent_upgrade",
        "uninstall",
        "restore_configs",
        "install",
        "rebuild_ingestion",
    ]
    assert calls[0] == ("install", False, "error")  # beside the old version, never a replace of it
    assert calls[1] == ("agent_upgrade", AGENT, "1.0.1", "HOST")
    assert calls[2] == ("uninstall", "1.0.0")
    assert calls[4] == ("install", True, "allow")  # playbook import: same version over itself
    assert out.upgraded and out.health == {"hub": "Available", "on-agent": "Available"}


def test_upgrade_without_a_host_for_an_agent_changes_nothing(box, tmp_path):
    api, calls, _ = box
    with pytest.raises(ConnectorPackageError, match="SSH access"):
        api.upgrade(_folder(tmp_path, "1.0.1"))
    assert calls == []


def test_dry_run_changes_nothing_and_reports_the_plan(box, tmp_path):
    api, calls, _ = box
    out = api.upgrade(_folder(tmp_path, "1.0.1"), hosts={AGENT: "HOST"}, dry_run=True)
    assert calls == [] and out.dry_run and out.from_versions == ["1.0.0"] and out.agents == [AGENT]
    assert out.ingestion == ["a1"]


def test_same_version_only_refreshes_playbooks_and_ingestion(box, tmp_path):
    api, calls, _ = box
    api.upgrade(_folder(tmp_path, "1.0.0"))  # no hosts needed: no agent is touched
    assert [c[0] for c in calls] == ["restore_configs", "install", "rebuild_ingestion"]
    assert calls[1] == ("install", True, "allow")


def test_a_connector_without_playbooks_is_not_replaced(box, tmp_path):
    api, calls, _ = box
    api.upgrade(_folder(tmp_path, "1.0.1", playbooks=False), hosts={"edge-1": "HOST"})
    assert ("install", True, "allow") not in calls


def test_first_install_is_beside_nothing(box, tmp_path):
    api, calls, state = box
    state["installed"], state["configs"], state["ingestion"] = [], [], {}
    api.upgrade(_folder(tmp_path, "1.0.0"))
    assert calls[0] == ("install", False, "error") and ("uninstall", "1.0.0") not in calls
