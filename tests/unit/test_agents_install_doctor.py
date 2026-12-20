"""agents.get by name or agentId, install_connector's stale-row check, clear errors for an offline agent, doctor()."""

from types import SimpleNamespace

import pytest

from pyfsr.api import agents as agents_mod
from pyfsr.api.agents import AgentsAPI
from pyfsr.exceptions import APIError, FortiSOARException
from pyfsr.models._agents import AgentConnectorStatus

UUID = "6f5e4d3c-2b1a-4c9d-8e7f-1a2b3c4d5e6f"
HEX = "0123456789abcdef0123456789abcdef"
MEMBERS = [
    {"uuid": UUID, "agentId": HEX, "name": "edge-1", "active": True},
    {"uuid": "11111111-2222-4333-8444-555555555555", "agentId": "a" * 32, "name": "edge-2", "active": True},
]


class FakeClient:
    """Serves the agent list, one record by uuid, and records every call."""

    def __init__(self, *, record=None, put_error=None):
        self.calls = []
        self.record = record or {"uuid": UUID, "agentId": HEX, "name": "edge-1", "active": True}
        self.put_error = put_error
        self.connectors = SimpleNamespace()
        self.system = SimpleNamespace(version=lambda: SimpleNamespace(version="8.0.1-6095"))

    def get(self, endpoint, params=None, **kw):
        self.calls.append(("GET", endpoint, params))
        if endpoint == "/api/3/agents":
            return {"hydra:member": MEMBERS}
        if endpoint == f"/api/3/agents/{UUID}":
            return dict(self.record)
        raise AssertionError(f"unexpected GET {endpoint}")

    def put(self, endpoint, data=None, **kw):
        self.calls.append(("PUT", endpoint, data))
        if self.put_error is not None:
            raise self.put_error
        return {"result": "Success"}


def _stub_resolution(monkeypatch):
    monkeypatch.setattr(agents_mod, "resolve_agent_id", lambda client, ref: HEX)
    monkeypatch.setattr(agents_mod, "resolve_installed_connector_version", lambda client, name, version=None: "3.7.3")


# ---- get(): name, agentId or uuid ------------------------------------------------------------


@pytest.mark.parametrize("ref", ["edge-1", HEX])
def test_get_resolves_a_name_or_agent_id_to_the_record_uuid(ref):
    client = FakeClient()
    out = AgentsAPI(client).get(ref)
    assert out.uuid == UUID
    # The record route takes the uuid, never the 32-hex agentId (that answers 400).
    assert client.calls[-1] == ("GET", f"/api/3/agents/{UUID}", None)


def test_get_by_uuid_skips_the_list():
    client = FakeClient()
    AgentsAPI(client).get(UUID)
    assert [c[1] for c in client.calls] == [f"/api/3/agents/{UUID}"]


def test_get_unknown_name_is_a_clear_error():
    with pytest.raises(ValueError, match="no agent 'nope'"):
        AgentsAPI(FakeClient()).get("nope")


# ---- install_connector(): a stale Completed row --------------------------------------------


class _InstallClient(FakeClient):
    def __init__(self):
        super().__init__()
        self.posts = []

    def post(self, endpoint, data=None, **kw):
        self.posts.append((endpoint, data))
        return {"remote_status": {"status": "awaiting"}}


def _api_with_rows(monkeypatch, rows, alive, client=None):
    _stub_resolution(monkeypatch)
    api = AgentsAPI(client or _InstallClient())
    api.connector_install_status = lambda name, version, agent_id=None, active=True: rows
    api.is_alive = lambda agent, timeout=60.0, interval=3.0: alive
    return api


def test_install_queues_even_over_a_completed_row(monkeypatch):
    """A Completed row is often stale (files never landed), so a live agent always gets the install."""
    client = _InstallClient()
    api = _api_with_rows(monkeypatch, [AgentConnectorStatus(status="Completed")], alive=True, client=client)
    api.install_connector("edge-1", name="cyops_utilities")
    assert client.posts and client.posts[0][1]["agent"] == [HEX]


def test_install_refuses_an_agent_that_is_down(monkeypatch):
    client = _InstallClient()
    api = _api_with_rows(monkeypatch, [], alive=False, client=client)
    with pytest.raises(APIError, match="heartbeat.*force=True"):
        api.install_connector("edge-1", name="cyops_utilities")
    assert client.posts == []


def test_install_force_queues_for_an_agent_that_is_down(monkeypatch):
    client = _InstallClient()
    api = _api_with_rows(monkeypatch, [], alive=False, client=client)
    out = api.install_connector("edge-1", name="cyops_utilities", force=True)
    assert out == {"remote_status": {"status": "awaiting"}}


# ---- upgrade / uninstall on an offline agent ----------------------------------------------


def _fsr_error(status, message):
    return FortiSOARException(message, SimpleNamespace(status_code=status, json=lambda: {}, text=message))


def test_upgrade_on_an_offline_agent_names_the_cause(monkeypatch):
    _stub_resolution(monkeypatch)
    html = "<!DOCTYPE html><html><body>Internal Server Error</body></html>"
    client = FakeClient(put_error=_fsr_error(500, html))
    with pytest.raises(APIError) as err:
        AgentsAPI(client).upgrade_connector("edge-1", name="cyops_utilities", version="3.7.3")
    message = str(err.value)
    assert "HTTP 500" in message
    assert "<html" not in message.lower()  # the bare HTML page is not passed on
    assert "agent is offline" in message and "agents.doctor" in message


def test_upgrade_passes_the_server_message_through(monkeypatch):
    _stub_resolution(monkeypatch)
    client = FakeClient(put_error=_fsr_error(400, "No connector rpm name was provided"))
    with pytest.raises(APIError, match="No connector rpm name was provided"):
        AgentsAPI(client).upgrade_connector("edge-1", name="cyops_utilities", version="3.7.3")


# ---- doctor() ---------------------------------------------------------------------------------


def _doctor_api(monkeypatch, *, alive, rows, bound_configs):
    _stub_resolution(monkeypatch)
    client = FakeClient()
    client.connectors.list_configured = lambda: [SimpleNamespace(name="cyops_utilities", version="3.7.3")]
    client.connectors.list_configurations = lambda page=1, page_size=100, **kw: bound_configs if page == 1 else []
    api = AgentsAPI(client)
    api._find_record = lambda ref: dict(client.record, uuid=UUID, agentId=HEX)
    api.is_alive = lambda agent, timeout=60.0, interval=3.0: alive
    api.connector_install_status = lambda name, version, agent_id=None, active=True: rows
    return api


def _by_check(report):
    return {f.check: f for f in report.findings}


def test_doctor_healthy_agent_is_ok(monkeypatch):
    cfg = SimpleNamespace(name="Lab", connector=190, agent=HEX)
    api = _doctor_api(
        monkeypatch,
        alive=True,
        rows=[AgentConnectorStatus(status="Completed")],
        bound_configs=[cfg],
    )
    report = api.doctor("edge-1")
    assert report.ok
    checks = _by_check(report)
    assert checks["heartbeat"].status == "ok"
    assert checks["install_rows"].status == "ok"
    assert "Lab" in checks["configurations"].detail
    assert report.host_checklist == list(agents_mod.HOST_CHECKLIST)


def test_doctor_flags_a_stale_row_on_a_silent_agent(monkeypatch):
    api = _doctor_api(
        monkeypatch,
        alive=False,
        rows=[AgentConnectorStatus(status="Completed")],
        bound_configs=[],
    )
    report = api.doctor("edge-1")
    assert not report.ok
    checks = _by_check(report)
    assert checks["heartbeat"].status == "fail"
    assert checks["install_rows"].status == "fail"
    assert "stale" not in checks["configurations"].detail


def test_doctor_reports_failed_and_pending_install_rows(monkeypatch):
    rows = [AgentConnectorStatus(status="in-progress"), AgentConnectorStatus(status="failed", errorMessage="rpm")]
    api = _doctor_api(monkeypatch, alive=True, rows=rows, bound_configs=[])
    checks = _by_check(api.doctor("edge-1"))
    assert checks["install_failures"].status == "fail" and "rpm" in checks["install_failures"].detail
    assert checks["install_pending"].status == "warn"


def test_host_checklist_covers_the_three_host_side_checks():
    text = " ".join(agents_mod.HOST_CHECKLIST)
    assert "db_config.yml" in text and "verification_key" in text
    assert "write_secret_key" in text
    assert "PASSWORD_ENCRYPTION_KEY" in text


# ---- in-place upgrade on an agent (Mantis 1381266) ---------------------------------------


def test_install_refuses_a_different_version_over_an_installed_one(monkeypatch):
    """Installing another version over one the agent holds drops its configuration and breaks its actions."""
    client = _InstallClient()
    row = AgentConnectorStatus.model_validate({"status": "Completed", "conn_version": "3.7.0"})
    api = _api_with_rows(monkeypatch, [row], alive=True, client=client)
    with pytest.raises(
        APIError, match=r"already has cyops_utilities 3\.7\.0.*1381266.*deleteconnector cyops_utilities 3\.7\.0"
    ):
        api.install_connector("edge-1", name="cyops_utilities", version="3.7.1")
    assert client.posts == []


def test_install_of_the_held_version_still_queues(monkeypatch):
    client = _InstallClient()
    row = AgentConnectorStatus.model_validate(
        {"status": "Completed", "conn_version": "3.7.3"}
    )  # what the stub resolves to
    api = _api_with_rows(monkeypatch, [row], alive=True, client=client)
    api.install_connector("edge-1", name="cyops_utilities")
    assert client.posts


def test_upgrade_connector_refuses_an_agent_holding_another_version(monkeypatch):
    client = _InstallClient()
    row = AgentConnectorStatus.model_validate({"status": "Completed", "conn_version": "3.7.0"})
    api = _api_with_rows(monkeypatch, [row], alive=True, client=client)
    with pytest.raises(APIError, match="1381266"):
        api.upgrade_connector("edge-1", name="cyops_utilities", version="3.7.1")


def test_uninstall_500_points_at_the_agent_side_delete(monkeypatch):
    """Mantis 1381267: the tenant cannot uninstall an uploaded connector even from a live agent."""
    _stub_resolution(monkeypatch)

    class _Client:
        def request(self, *a, **k):
            raise _fsr_error(500, "<html>Server Error</html>")

        delete = request

    with pytest.raises(APIError, match=r"1381267.*deleteconnector cyops_utilities 3\.7\.1"):
        AgentsAPI(_Client()).uninstall_connector("edge-1", name="cyops_utilities", version="3.7.1")
