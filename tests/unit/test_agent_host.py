"""AgentHost + the agent-side stopgap for connector upgrade / uninstall / hot-patch (Mantis 1381266 / 1381267)."""

import base64
import io
import json
import tarfile
from types import SimpleNamespace

import pytest

from pyfsr.api import agents as agents_mod
from pyfsr.api.agent_host import AgentHost, AgentHostError
from pyfsr.api.agents import AgentsAPI
from pyfsr.cli.appliance.transport import CommandResult, Transport
from pyfsr.exceptions import APIError

HEX = "0123456789abcdef0123456789abcdef"


class FakeTransport(Transport):
    """Records every command; ``replies`` maps a substring of the command to its stdout."""

    target = "root@agent"

    def __init__(self, replies=None, fail=()):
        self.calls = []
        self.replies = replies or {}
        self.fail = fail

    def run(self, argv, *, input_text=None, env=None, timeout=300.0, sudo=False):
        self.calls.append({"argv": list(argv), "input": input_text, "sudo": sudo})
        text = " ".join(argv)
        rc = 1 if any(f in text for f in self.fail) else 0
        out = next((v for k, v in self.replies.items() if k in text), "")
        return CommandResult(argv=list(argv), returncode=rc, stdout=out, stderr="boom" if rc else "")


def _text(call):
    return " ".join(call["argv"])


# ---- command building ---------------------------------------------------------------------


def test_docker_agent_commands_go_through_docker_exec_as_fortisoar():
    t = FakeTransport({"deleteconnector": "Successfully deleted connector."})
    host = AgentHost(t, container="edge_agent", sudo=True)
    assert host.delete_connector("fortinet-socaas", "1.1.10").startswith("Successfully deleted")
    call = t.calls[-1]
    assert call["argv"][:8] == ["docker", "exec", "-u", "fortisoar", "-w", host.install_dir, "edge_agent", "sh"]
    assert "../.env/bin/python manage.py deleteconnector fortinet-socaas 1.1.10" in _text(call)
    assert call["sudo"] is True


def test_bash_agent_commands_run_as_fortisoar_in_the_integrations_dir():
    t = FakeTransport({"deleteconnector": "Successfully deleted connector."})
    host = AgentHost(t, sudo=False)
    host.delete_connector("fortinet-socaas", "1.1.10")
    argv = t.calls[-1]["argv"]
    assert argv[:5] == ["su", "fortisoar", "-s", "/bin/sh", "-c"]
    assert argv[5].startswith(f"cd {host.install_dir} && ")
    assert t.calls[-1]["sudo"] is False


def test_sudo_defaults_to_on_unless_the_transport_logs_in_as_root():
    assert AgentHost(FakeTransport())._use_sudo is True
    t = FakeTransport()
    t.user = "root"
    assert AgentHost(t)._use_sudo is False


def test_delete_connector_raises_unless_the_agent_confirms():
    host = AgentHost(FakeTransport({"deleteconnector": "Traceback ..."}), sudo=False)
    with pytest.raises(AgentHostError, match="did not succeed"):
        host.delete_connector("x", "1.0.0")


def test_put_files_sends_a_base64_tarball_on_stdin():
    t = FakeTransport()
    host = AgentHost(t, container="edge_agent", sudo=False)
    host.put_files("repro", "1.0.1", {"operations.py": b"x = 1\n", "sub/util.py": b"y = 2\n"})
    call = t.calls[-1]
    assert "docker" in call["argv"] and "-i" in call["argv"]
    assert "tar xzf - -C /opt/cyops/configs/integrations/connectors/repro_1_0_1" in _text(call)
    names = tarfile.open(fileobj=io.BytesIO(base64.b64decode(call["input"])), mode="r:gz").getnames()
    assert names == ["operations.py", "sub/util.py"]


# ---- the agents API on top of it ----------------------------------------------------------


class _Connectors:
    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.recreated = []
        self.log = []

    def _snapshot_configurations(self, name):
        return self.snapshot

    def _recreate_snapshot_configuration(self, name, version, cfg):
        self.log.append(("recreate", cfg["config_id"], version))
        self.recreated.append(cfg["config_id"])

    def clear_cache(self):
        pass

    def connector_detail(self, conn_id):
        return {"operations": [{"operation": "echo"}]}


class _State:
    """The tenant's per-agent rows: ``rows`` is what connector_install_status returns."""

    def __init__(self, rows):
        self.rows = rows
        self.log = []


def _row(version, status="Completed", conn_id=7):
    return SimpleNamespace(conn_version=version, status=status, conn_id=conn_id)


def _api(monkeypatch, *, held, snapshot=None, host_dirs="", fail_install=False):
    state = _State([_row(v) for v in held])
    conns = _Connectors(snapshot or [])
    api = AgentsAPI(SimpleNamespace(connectors=conns))
    monkeypatch.setattr(agents_mod, "resolve_agent_id", lambda client, a: HEX)
    monkeypatch.setattr(agents_mod, "resolve_installed_connector_version", lambda c, n, v=None: v or "2.0.0")
    api.is_alive = lambda agent, timeout=60.0, interval=3.0: True
    api.connector_install_status = lambda name, version, agent_id=None, active=True: list(state.rows)

    def install(agent_id, *, name, version=None, **kw):
        state.log.append(("install", version))
        if fail_install:
            raise APIError("install exploded")
        state.rows = [_row(version)]
        return {"message": "queued"}

    api.install_connector = install
    transport = FakeTransport({"ls /opt/cyops": host_dirs, "deleteconnector": "Successfully deleted connector."})
    host = AgentHost(transport, sudo=False)
    orig_delete = host.delete_connector

    def delete(name, version):
        state.log.append(("delete", version))
        state.rows = [r for r in state.rows if r.conn_version != version]
        return orig_delete(name, version)

    host.delete_connector = delete
    return api, host, state, conns, transport


_CFG = {"config_id": "cfg-1", "name": "prod", "default": True, "agent": HEX, "teams": [], "config": {"k": "v"}}


def test_upgrade_via_host_deletes_installs_then_restores_the_same_config_id(monkeypatch):
    api, host, state, conns, _ = _api(monkeypatch, held=["1.0.0"], snapshot=[_CFG])
    out = api.upgrade_connector("edge-1", name="repro", version="1.1.0", host=host, interval=0)
    assert state.log == [("delete", "1.0.0"), ("install", "1.1.0")]
    assert conns.recreated == ["cfg-1"] and out["restored_configurations"] == ["cfg-1"]
    assert out["upgraded"] is True and out["removed"] == ["1.0.0"] and out["operations"] == 1


def test_upgrade_dry_run_changes_nothing(monkeypatch):
    api, host, state, conns, transport = _api(monkeypatch, held=["1.0.0"], snapshot=[_CFG])
    out = api.upgrade_connector("edge-1", name="repro", version="1.1.0", host=host, dry_run=True)
    assert out["dry_run"] is True and out["from"] == ["1.0.0"] and out["configurations"] == ["prod"]
    assert state.log == [] and conns.recreated == []
    assert not any("deleteconnector" in _text(c) for c in transport.calls)


def test_upgrade_finds_versions_the_tenant_forgot_by_listing_the_agent_disk(monkeypatch):
    api, host, state, _, _ = _api(monkeypatch, held=[], host_dirs="repro_1_0_0 other_2_0_0 repro_1_0_5")
    api.upgrade_connector("edge-1", name="repro", version="1.1.0", host=host, interval=0)
    assert state.log[:2] == [("delete", "1.0.0"), ("delete", "1.0.5")]


def test_upgrade_to_the_held_version_is_a_noop_unless_reinstall(monkeypatch):
    api, host, state, _, _ = _api(monkeypatch, held=["1.1.0"])
    assert api.upgrade_connector("edge-1", name="repro", version="1.1.0", host=host)["upgraded"] is False
    assert state.log == []
    out = api.upgrade_connector("edge-1", name="repro", version="1.1.0", host=host, reinstall=True, interval=0)
    assert out["upgraded"] is True and state.log == [("delete", "1.1.0"), ("install", "1.1.0")]


def test_reinstall_restarts_the_agent_so_the_new_files_are_imported(monkeypatch):
    api, host, _, _, transport = _api(monkeypatch, held=["1.1.0"])
    api.upgrade_connector("edge-1", name="repro", version="1.1.0", host=host, reinstall=True, interval=0)
    assert any("systemctl restart cyops-integrations-agent" in _text(c) for c in transport.calls)


def test_upgrade_failure_after_the_delete_saves_the_configurations(monkeypatch, tmp_path):
    saved = {}
    monkeypatch.setattr(
        "pyfsr.api.connectors._save_config_snapshot",
        lambda name, snap: saved.update(name=name, snap=snap) or str(tmp_path / "backup.json"),
    )
    api, host, _, _, _ = _api(monkeypatch, held=["1.0.0"], snapshot=[_CFG], fail_install=True)
    with pytest.raises(APIError, match=r"stopped after removing \['1.0.0'\].*backup.json"):
        api.upgrade_connector("edge-1", name="repro", version="1.1.0", host=host, interval=0)
    assert saved["snap"] == [_CFG]


def test_upgrade_refuses_a_host_that_is_not_an_agent(monkeypatch):
    api, _, state, _, _ = _api(monkeypatch, held=["1.0.0"])
    not_agent = AgentHost(FakeTransport(fail=("test -x",)), sudo=False)
    with pytest.raises(APIError, match="does not look like an agent"):
        api.upgrade_connector("edge-1", name="repro", version="1.1.0", host=not_agent)
    assert state.log == []


def test_uninstall_via_host_runs_the_agent_side_delete_and_restarts(monkeypatch):
    api, host, state, _, transport = _api(monkeypatch, held=["1.0.0"])
    out = api.uninstall_connector("edge-1", name="repro", version="1.0.0", host=host, interval=0)
    assert out["via"] == "agent" and state.log == [("delete", "1.0.0")]
    assert any("systemctl restart" in _text(c) for c in transport.calls)


# ---- hot-patch ----------------------------------------------------------------------------


def _connector_dir(tmp_path, *, version="1.0.0", ops=None):
    (tmp_path / "info.json").write_text(
        json.dumps(
            {"name": "repro", "version": version, "operations": ops or [{"operation": "echo"}], "configuration": {}}
        )
    )
    (tmp_path / "connector.py").write_text("x = 1\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text("assert True\n")
    return tmp_path


def _hotpatch_api(monkeypatch, agent_ops):
    api, host, state, _, transport = _api(monkeypatch, held=["1.0.0"])
    host.has_connector = lambda n, v: True
    host.read_info = lambda n, v: {"operations": agent_ops, "configuration": {}}
    return api, host, transport


def test_hotpatch_copies_only_the_code_and_restarts(monkeypatch, tmp_path):
    api, host, transport = _hotpatch_api(monkeypatch, [{"operation": "echo"}])
    out = api.hotpatch_connector("edge-1", name="repro", version="1.0.0", source=_connector_dir(tmp_path), host=host)
    assert out.files == ["connector.py"] and out.restarted is True
    assert any("systemctl restart" in _text(c) for c in transport.calls)


def test_hotpatch_refuses_a_different_version_number(monkeypatch, tmp_path):
    api, host, _ = _hotpatch_api(monkeypatch, [{"operation": "echo"}])
    with pytest.raises(ValueError, match="keeps the installed version number"):
        api.hotpatch_connector(
            "edge-1", name="repro", version="1.0.0", source=_connector_dir(tmp_path, version="1.0.1"), host=host
        )


def test_hotpatch_refuses_info_json_changes(monkeypatch, tmp_path):
    api, host, transport = _hotpatch_api(monkeypatch, [{"operation": "other"}])
    with pytest.raises(ValueError, match="cannot be hot-patched"):
        api.hotpatch_connector("edge-1", name="repro", version="1.0.0", source=_connector_dir(tmp_path), host=host)
    assert not any("tar xzf" in _text(c) for c in transport.calls)


def test_hotpatch_refuses_a_version_the_agent_does_not_hold(monkeypatch, tmp_path):
    api, host, _ = _hotpatch_api(monkeypatch, [{"operation": "echo"}])
    host.has_connector = lambda n, v: False
    with pytest.raises(ValueError, match="does not hold"):
        api.hotpatch_connector("edge-1", name="repro", version="1.0.0", source=_connector_dir(tmp_path), host=host)
