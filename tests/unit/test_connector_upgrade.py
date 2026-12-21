"""install_from_dir() with agents involved: the safe order, refusals before any change, playbook import, ingestion."""

import io
import json
import tarfile

import pytest

from pyfsr.api import connectors as mod
from pyfsr.api.connectors import ConnectorPackageError, ConnectorsAPI

AGENT = "0123456789abcdef0123456789abcdef"
OTHER = "fedcba9876543210fedcba9876543210"
HUB_CFG = {"config_id": "h1", "name": "hub", "default": True, "agent": None, "teams": [], "config": {}}
AGENT_CFG = {"config_id": "a1", "name": "on-agent", "default": False, "agent": AGENT, "teams": [], "config": {}}


def _bundle(path, version, playbooks=True):
    info = {"name": "demo", "version": version}
    files = {"demo/info.json": json.dumps(info).encode()}
    if playbooks:
        doc = {
            "data": [
                {
                    "@type": "WorkflowCollection",
                    "name": f"Sample - Demo - {version}",
                    "workflows": [{"steps": [{"arguments": {"connector": "demo", "version": version}}]}],
                }
            ]
        }
        files["demo/playbooks/playbooks.json"] = json.dumps(doc).encode()
    with tarfile.open(path, "w:gz") as tar:
        for member, data in files.items():
            ti = tarfile.TarInfo(member)
            ti.size = len(data)
            tar.addfile(ti, io.BytesIO(data))
    return str(path)


class Agents:
    def __init__(self, calls):
        self.calls = calls

    def resolve(self, ref):
        return {"edge-1": AGENT, "edge-2": OTHER}.get(ref, ref)

    def upgrade_connector(self, agent, **kw):
        self.calls.append(("agent_upgrade", agent, kw["version"], kw["host"]))

    def install_connector(self, agent, **kw):
        self.calls.append(("agent_install", agent, kw["version"], False))

    def _install_beside(self, agent, name, version):
        self.calls.append(("agent_install", agent, version, True))

    def _wait_stored(self, agent, name, version, **kw):
        self.calls.append(("agent_stored", agent, version))


class Client:
    def __init__(self, calls):
        self.agents = Agents(calls)


@pytest.fixture
def box(monkeypatch, tmp_path):
    """A ConnectorsAPI whose server calls are recorded in order; ``state`` is what the box holds."""
    calls = []
    state = {"installed": ["1.0.0"], "configs": [HUB_CFG, AGENT_CFG], "ingestion": {"a1": {"schedule": None}}}
    api = ConnectorsAPI.__new__(ConnectorsAPI)
    api.client = Client(calls)
    api.resolve_version = lambda name: state["installed"][-1] if state["installed"] else None
    api.list_configured = lambda refresh=False: [
        type("C", (), {"name": "demo", "version": v, "id": v})() for v in state["installed"]
    ]
    api._snapshot_configurations = lambda name: list(state["configs"])
    api._snapshot_ingestion = lambda name, cid: state["ingestion"].get(cid)

    def once(path, *, replace, on_existing_version, **kw):
        with tarfile.open(path, "r:gz") as tar:
            version = json.loads(tar.extractfile("demo/info.json").read())["version"]
        calls.append(("install", version, replace, on_existing_version))
        if version not in state["installed"]:
            state["installed"].append(version)
        return {}, None

    api._install_bundle_once = once
    api._install_bundle = lambda *a, **kw: calls.append(("plain_install",)) or ({}, None)
    api._uninstall_record = lambda cid, refresh: (calls.append(("uninstall", cid)), state["installed"].remove(cid))
    api.delete_configuration = lambda cid, **kw: calls.append(("delete_config", cid))
    api._restore_missing_configurations = lambda name, v, snap, **kw: calls.append(("restore_configs", v)) or []
    api._restore_ingestion = lambda name, v, snap: calls.append(("rebuild_ingestion", sorted(snap))) or sorted(snap)
    api.healthcheck = lambda name, config=None: type("H", (), {"status": "Available"})()
    api.clear_cache = lambda: None
    monkeypatch.setattr(mod, "pack_connector", lambda src, output: _bundle(output, mod._source_version(src)))
    src = tmp_path / "demo"
    src.mkdir()

    def folder(version):
        (src / "info.json").write_text(json.dumps({"name": "demo", "version": version}, indent=2))
        return str(src)

    return api, calls, state, folder


def test_new_version_with_an_agent_runs_the_safe_order(box):
    api, calls, _, folder = box
    out = api.install_from_dir(folder("1.0.1"), agent_host="HOST")
    assert [c[0] for c in calls] == [
        "install",
        "agent_upgrade",
        "uninstall",
        "restore_configs",
        "install",
        "rebuild_ingestion",
    ]
    assert calls[0] == ("install", "1.0.1", False, "error")  # beside the old version, never a replace of it
    assert calls[1] == ("agent_upgrade", AGENT, "1.0.1", "HOST")
    assert calls[2] == ("uninstall", "1.0.0")
    assert calls[4] == ("install", "1.0.1", True, "allow")  # playbook import: the same version over itself
    assert out.version == "1.0.1"


def test_an_agent_without_ssh_is_moved_over_the_api(box):
    """No SSH: its configuration is removed, the new version goes on beside the old one, the configuration returns."""
    api, calls, _, folder = box
    out = api.install_from_dir(folder("1.0.1"))
    assert [c[0] for c in calls] == [
        "delete_config",
        "install",
        "agent_install",
        "agent_stored",
        "uninstall",
        "restore_configs",
        "install",
        "rebuild_ingestion",
    ]
    assert calls[0] == ("delete_config", "a1")  # only the agent's configuration; the hub's stays put
    assert calls[2] == ("agent_install", AGENT, "1.0.1", True)  # a fresh install beside the old version, not an upgrade
    assert not any(c[0] == "agent_upgrade" for c in calls)
    assert out.version == "1.0.1"


def test_a_failed_install_puts_the_removed_configuration_back(box):
    api, calls, state, folder = box

    def boom(agent, **kw):
        raise RuntimeError("agent down")

    api.client.agents._install_beside = lambda agent, name, version: boom(agent)
    with pytest.raises(RuntimeError, match="agent down"):
        api.install_from_dir(folder("1.0.1"))
    assert ("delete_config", "a1") in calls and calls[-1] == ("restore_configs", "1.0.0")


def test_the_installed_version_is_bumped_and_written_back(box):
    api, calls, state, folder = box
    src = folder("1.0.0")
    api.install_from_dir(src, agent_host="HOST")
    assert calls[0] == ("install", "1.0.1", False, "error")
    assert json.load(open(f"{src}/info.json"))["version"] == "1.0.1"


def test_a_bump_repins_the_packaged_playbooks(box, tmp_path):
    bundle = _bundle(tmp_path / "b.tgz", "1.0.0")
    out = mod._rebundle_with_version(bundle, "1.0.1")
    with tarfile.open(out, "r:gz") as tar:
        doc = json.loads(tar.extractfile("demo/playbooks/playbooks.json").read())
    assert doc["data"][0]["name"] == "Sample - Demo - 1.0.1"
    assert doc["data"][0]["workflows"][0]["steps"][0]["arguments"]["version"] == "1.0.1"


def test_a_first_install_on_an_agent_needs_no_ssh(box):
    api, calls, state, folder = box
    state["installed"], state["configs"], state["ingestion"] = [], [], {}
    api.install_from_dir(folder("1.0.0"), agent="edge-1")
    steps = [c[0] for c in calls]
    assert steps[:3] == ["install", "agent_install", "agent_stored"] and "uninstall" not in steps
    assert calls[0] == ("install", "1.0.0", False, "error") and calls[1] == ("agent_install", AGENT, "1.0.0", False)


def test_without_an_agent_the_plain_path_is_used(box):
    api, calls, state, folder = box
    state["configs"] = [HUB_CFG]
    api.install_from_dir(folder("1.0.1"))
    assert calls == [("plain_install",)]


def test_a_connector_without_playbooks_is_not_replaced(box, monkeypatch):
    api, calls, _, folder = box
    monkeypatch.setattr(mod, "pack_connector", lambda src, output: _bundle(output, mod._source_version(src), False))
    api.install_from_dir(folder("1.0.1"), agent_host="HOST")
    assert ("install", "1.0.1", True, "allow") not in calls


def test_each_agent_takes_its_own_route(box):
    """An agent with a host is upgraded over SSH; one without is moved over the API."""
    api, calls, state, folder = box
    state["configs"] = [AGENT_CFG, {**AGENT_CFG, "config_id": "a2", "agent": OTHER}]
    api.install_from_dir(folder("1.0.1"), agent_host={"edge-1": "H1"})
    assert ("agent_upgrade", AGENT, "1.0.1", "H1") in calls
    assert ("agent_install", OTHER, "1.0.1", True) in calls
    assert [c for c in calls if c[0] == "delete_config"] == [("delete_config", "a2")]


def test_install_from_file_takes_the_same_route(box, tmp_path):
    """The file form is not a second, weaker path: a bundle for a connector with agents is upgraded the same way."""
    api, calls, _, _ = box
    api.install_from_file(_bundle(tmp_path / "demo.tgz", "1.0.1"), agent_host="HOST")
    assert [c[0] for c in calls][:3] == ["install", "agent_upgrade", "uninstall"]
    calls.clear()
    api.install_from_file(_bundle(tmp_path / "demo2.tgz", "1.0.2"))
    assert [c[0] for c in calls][:3] == ["delete_config", "install", "agent_install"]


def test_a_tenant_uninstall_is_refused_while_an_access_node_holds_the_version():
    """Mantis 1382323: the tenant would forget the connector, the node would keep it and the record would stay."""
    from types import SimpleNamespace

    api = ConnectorsAPI.__new__(ConnectorsAPI)
    row = SimpleNamespace(agent=AGENT, agent_name="edge-1", conn_version="1.0.0", version="1.0.0")
    api.client = SimpleNamespace(agents=SimpleNamespace(connector_install_status=lambda name, version, **kw: [row]))
    api.list_configured = lambda refresh=False: [SimpleNamespace(name="demo", version="1.0.0", id=7)]
    api._uninstall_record = lambda *a: pytest.fail("the record must not be removed")
    with pytest.raises(ConnectorPackageError, match="1382323"):
        api.uninstall("demo", version="1.0.0")


def test_a_tenant_uninstall_goes_ahead_when_no_node_holds_it_or_status_is_unreadable():
    from types import SimpleNamespace

    removed = []
    api = ConnectorsAPI.__new__(ConnectorsAPI)
    api.list_configured = lambda refresh=False: [SimpleNamespace(name="demo", version="1.0.0", id=7)]
    api._uninstall_record = lambda cid, refresh: removed.append(cid)

    def unreadable(name, version, **kw):
        raise RuntimeError("no agents on this box")

    for status in (lambda name, version, **kw: [], unreadable):
        api.client = SimpleNamespace(agents=SimpleNamespace(connector_install_status=status))
        api.uninstall("demo", version="1.0.0")
    assert removed == [7, 7]


def test_nothing_public_can_install_another_version_beside_one_an_agent_holds():
    """The safe order lives in install_from_dir only; install_connector has no switch to skip its refusal."""
    import inspect

    from pyfsr.api.agents import AgentsAPI

    assert "allow_other_version" not in inspect.signature(AgentsAPI.install_connector).parameters
    assert not hasattr(AgentsAPI, "install_beside") and hasattr(AgentsAPI, "_install_beside")
