"""Unit tests for the expanded agents lifecycle/installer + routers wrappers."""

import pytest

from pyfsr.api.agents import AgentsAPI
from pyfsr.api.routers import RoutersAPI
from pyfsr.models import AgentHeartbeat


class _Resp:
    def __init__(self, content=b"", payload=None):
        self.content = content
        self._payload = payload

    def json(self):
        return self._payload


class RecordingClient:
    def __init__(self, *, members=None, post_payload=None, get_payload=None, raw=b""):
        self.calls = []
        self._members = members or []
        self._post_payload = post_payload
        self._get_payload = get_payload
        self._raw = raw

    def get(self, endpoint, params=None, **kw):
        self.calls.append(("GET", endpoint, params))
        if endpoint == "/api/integration/connectors/":  # catalog lookup before agent installs
            name = (params or {}).get("name")
            return {"data": [r for r in CATALOG if r["name"] == name]}
        if self._get_payload is not None:
            return self._get_payload
        return {"hydra:member": self._members}

    def post(self, endpoint, data=None, params=None, **kw):
        self.calls.append(("POST", endpoint, data))
        if self._post_payload is not None:
            return self._post_payload
        return {"uuid": "ag-1", **(data or {})}

    def put(self, endpoint, data=None, params=None, **kw):
        self.calls.append(("PUT", endpoint, data))
        if self._post_payload is not None:
            return self._post_payload
        return {**(data or {})}

    def delete(self, endpoint, params=None, **kw):
        self.calls.append(("DELETE", endpoint, params))

    def request(self, method, endpoint, data=None, **kw):
        self.calls.append((method, endpoint, data))
        return _Resp(content=self._raw, payload=self._post_payload)


CATALOG = [
    {"name": "cyops_utilities", "version": "3.7.1"},
    {"name": "hello-world", "version": "1.0.4"},
]


# --------------------------------------------------------------------- agents
def test_agents_get_by_uuid():
    uuid = "6f5e4d3c-2b1a-4c9d-8e7f-1a2b3c4d5e6f"
    c = RecordingClient(get_payload={"uuid": uuid, "agentId": "a1"})
    out = AgentsAPI(c).get(uuid)
    assert out["agentId"] == "a1"
    assert c.calls[-1] == ("GET", f"/api/3/agents/{uuid}", None)


def test_agents_list_passes_limit():
    c = RecordingClient(members=[{"agentId": "a1", "active": True}])
    AgentsAPI(c).list()
    assert c.calls[-1][2] == {"$limit": 2147483647}


def test_agents_create_normalizes_router_and_installer():
    c = RecordingClient()
    AgentsAPI(c).create("edge-1", router="r-uuid", installer_type="docker", description="x")
    method, endpoint, data = c.calls[-1]
    assert method == "POST" and endpoint == "/api/3/agents"
    assert data["name"] == "edge-1" and data["description"] == "x"
    assert data["router"] == "/api/3/routers/r-uuid"
    assert data["installerType"] == "/api/3/picklists/d9f874be-3068-4282-9aed-100eba51e61b"


def test_agents_create_accepts_router_record_and_iri():
    c = RecordingClient()
    api = AgentsAPI(c)
    api.create("a", router={"@id": "/api/3/routers/abc", "uuid": "abc"})
    assert c.calls[-1][2]["router"] == "/api/3/routers/abc"
    api.create("b", router="/api/3/routers/xyz", installer_type="bash")
    data = c.calls[-1][2]
    assert data["router"] == "/api/3/routers/xyz"
    assert data["installerType"] == "/api/3/picklists/a8181039-30a0-4807-b470-50de69d37561"


def test_agents_create_requires_name_and_router():
    c = RecordingClient()
    with pytest.raises(ValueError):
        AgentsAPI(c).create("", router="r")
    with pytest.raises(ValueError):
        AgentsAPI(c).create("ok", router="")


def test_agents_delete_uses_no_body():
    c = RecordingClient()
    AgentsAPI(c).delete("ag-1")
    assert c.calls[-1] == ("DELETE", "/api/3/agents/ag-1", None)


def test_agents_installer_returns_bytes(monkeypatch):
    from pyfsr.api import agents as agents_mod

    monkeypatch.setattr(agents_mod, "resolve_agent_id", lambda client, a: a)
    c = RecordingClient(raw=b"MZ\x00binary-bundle")
    api = AgentsAPI(c)
    api._wait_for_certificate = lambda agent_id, timeout, interval=3.0: True
    out = api.installer("a1", connectors=["cyops_utilities"])
    assert out == b"MZ\x00binary-bundle"
    method, endpoint, data = c.calls[-1]
    assert method == "POST" and endpoint == "/api/integration/agent-installer/?format=json"
    assert data == {
        "agent": "a1",
        "connectors": ["cyops_utilities"],
        "include_last_known_configurations": False,
    }


def test_agents_install_connector_builds_body():
    c = RecordingClient(members=[{"agentId": "a1", "uuid": "uuid-a1", "name": "a1"}], post_payload={"ok": True})
    api = AgentsAPI(c)
    api.is_alive = lambda *a, **k: True
    api.install_connector("a1", name="cyops_utilities", version="3.7.1")
    method, endpoint, data = c.calls[-1]
    assert method == "POST" and endpoint == "/api/integration/install-connector/?format=json"
    assert data["agent"] == ["a1"]
    assert data["name"] == "cyops_utilities" and data["version"] == "3.7.1"
    assert data["label"] == "cyops_utilities" and data["publisher"] == "Fortinet"


def test_connector_install_status_filters_by_agent():
    rows = [
        {"agent": "a1", "status": "Completed"},
        {"agent": "a2", "status": "awaiting"},
    ]
    c = RecordingClient(members=[{"agentId": "a1", "uuid": "uuid-a1", "name": "a1"}], post_payload=rows)
    out = AgentsAPI(c).connector_install_status("cyops_utilities", "3.7.1", agent_id="a1")
    assert len(out) == 1
    assert out[0].agent == "a1"
    assert out[0].status == "Completed"
    endpoint = [k[1] for k in c.calls if k[0] == "POST"][-1]
    assert endpoint == ("/api/integration/connectors/agents/cyops_utilities/3.7.1/?format=json&active=true")


def test_connector_install_status_unwraps_dict_payload():
    c = RecordingClient(post_payload={"data": [{"agent": "a1"}]})
    out = AgentsAPI(c).connector_install_status("c", "1.0", active=False)
    assert len(out) == 1
    assert out[0].agent == "a1"
    assert c.calls[-1][1].endswith("/c/1.0/?format=json")


# -------------------------------------------------------------------- routers
def test_routers_list():
    c = RecordingClient(members=[{"uuid": "r1", "name": "broker"}])
    out = RoutersAPI(c).list()
    assert [r["name"] for r in out] == ["broker"] and out[0].name == "broker"
    assert c.calls[-1] == ("GET", "/api/3/routers", {"$limit": 2147483647})


def test_routers_first_orders_by_name():
    c = RecordingClient(members=[{"uuid": "r1", "name": "broker"}])
    out = RoutersAPI(c).first()
    assert out.name == "broker"  # uuid rides in extra ("uuid": "r1")
    assert c.calls[-1][2] == {"$limit": 1, "$orderby": "+name"}


def test_routers_first_none_when_empty():
    c = RecordingClient(members=[])
    assert RoutersAPI(c).first() is None


# ------------------------------------------- connector upgrade/uninstall/heartbeat
def test_upgrade_connector_puts_spec_body():
    c = RecordingClient(members=[{"agentId": "hash-1", "uuid": "u1", "name": "hash-1"}], post_payload={"status": "ok"})
    AgentsAPI(c).upgrade_connector("hash-1", name="hello-world", version="1.0.4")
    # 8.0.0 rejects the route without an rpm name (400 "No connector rpm name
    # or rpm_full_name was provided"), so the default carries {name}-{version}.rpm.
    assert c.calls[-1] == (
        "PUT",
        "/api/integration/install-connector/?format=json",
        {"name": "hello-world", "version": "1.0.4", "agent_id": "hash-1", "rpm_full_name": "hello-world-1.0.4.rpm"},
    )


def test_upgrade_connector_passes_explicit_rpm_name():
    c = RecordingClient(members=[{"agentId": "hash-1", "uuid": "u1", "name": "hash-1"}], post_payload={"status": "ok"})
    AgentsAPI(c).upgrade_connector(
        "hash-1", name="hello-world", version="1.0.4", rpm_full_name="hello_world-1.0.4-x86_64.rpm"
    )
    assert c.calls[-1][2]["rpm_full_name"] == "hello_world-1.0.4-x86_64.rpm"


def test_uninstall_connector_deletes_with_body():
    c = RecordingClient(members=[{"agentId": "hash-1", "uuid": "u1", "name": "hash-1"}], post_payload={"status": "ok"})
    AgentsAPI(c).uninstall_connector("hash-1", name="hello-world", version="1.0.4")
    # Same 8.0.0 validation as the PUT ("No connector rpm name was provided").
    assert c.calls[-1] == (
        "DELETE",
        "/api/integration/install-connector/?format=json",
        {"name": "hello-world", "version": "1.0.4", "agent_id": "hash-1", "rpm_full_name": "hello-world-1.0.4.rpm"},
    )


def test_heartbeat_hits_agent_path():
    c = RecordingClient(get_payload={"status": "alive"})
    out = AgentsAPI(c).heartbeat("hash-1")
    assert isinstance(out, AgentHeartbeat) and out["status"] == "alive"  # payload rides through
    assert c.calls[-1] == ("GET", "/api/integration/agent-heartbeat/hash-1/", None)


def test_connector_lifecycle_requires_agent_id():
    c = RecordingClient()
    for fn in ("upgrade_connector", "uninstall_connector", "heartbeat"):
        with pytest.raises(ValueError):
            if fn == "heartbeat":
                getattr(AgentsAPI(c), fn)("")
            else:
                getattr(AgentsAPI(c), fn)("", name="x", version="1")


class _Picklists:
    def __init__(self, iri="/api/3/picklists/ext-1"):
        self.iri = iri
        self.calls = []

    def resolve(self, value, picklist=None, **kw):
        self.calls.append((value, picklist))
        return self.iri if value == "External" else None


def test_routers_create_posts_form_fields_and_resolves_type():
    c = RecordingClient()
    c.picklists = _Picklists()
    r = RoutersAPI(c).create(
        "sme-cluster",
        address="sme.example.com",
        username="admin",
        password="pw",
        certificate="CA",
        client_cert="C",
        client_key="K",
    )
    method, endpoint, body = c.calls[-1]
    assert (method, endpoint) == ("POST", "/api/3/routers")
    assert body["sni"] == "sme.example.com"
    assert (body["apiPort"], body["tcpPort"], body["intraTCPPort"]) == (15671, 5671, 5671)
    assert body["type"] == "/api/3/picklists/ext-1"
    assert (body["clientCert"], body["clientKey"]) == ("C", "K")
    assert c.picklists.calls == [("External", "Secure Message Exchange Type")]
    assert r.address == "sme.example.com"


def test_routers_create_rejects_missing_fields_and_unknown_type():
    c = RecordingClient()
    c.picklists = _Picklists()
    api = RoutersAPI(c)
    with pytest.raises(ValueError):
        api.create("x", address="", username="admin", password="pw", certificate="CA")
    with pytest.raises(ValueError):
        api.create("x", address="a", username="admin", password="pw", certificate="CA", router_type="Nope")
    assert not [call for call in c.calls if call[0] == "POST"]


def test_routers_delete_accepts_iri_uuid_and_record():
    c = RecordingClient()
    iri = "/api/3/" + "routers/abc"
    RoutersAPI(c).delete(iri)
    RoutersAPI(c).delete("def")
    RoutersAPI(c).delete({"uuid": "ghi"})
    assert [call[1].rsplit("/", 1)[-1] for call in c.calls] == ["abc", "def", "ghi"]
    with pytest.raises(ValueError):
        RoutersAPI(c).delete("")


def test_installer_waits_for_the_client_certificate_before_downloading(monkeypatch):
    """Mantis 1381380: a bundle fetched before the certificate exists carries the CA only and never connects."""
    from types import SimpleNamespace

    from pyfsr.api import agents as agents_mod

    monkeypatch.setattr(agents_mod, "resolve_agent_id", lambda client, a: a)
    monkeypatch.setattr(agents_mod.time, "sleep", lambda s: None)
    c = RecordingClient(raw=b"bundle")
    api = AgentsAPI(c)
    records = iter([SimpleNamespace(model_dump=lambda: {}), SimpleNamespace(model_dump=lambda: {"clientCert": "PEM"})])
    reads = []
    api.get = lambda ref: reads.append(ref) or next(records)
    assert api.installer("edge-1") == b"bundle"
    assert len(reads) == 2  # first read had no certificate, so it polled again before the download
    assert c.calls[-1][0] == "POST"


def test_installer_warns_but_still_downloads_when_no_certificate_appears(monkeypatch, caplog):
    from types import SimpleNamespace

    from pyfsr.api import agents as agents_mod

    monkeypatch.setattr(agents_mod, "resolve_agent_id", lambda client, a: a)
    monkeypatch.setattr(agents_mod.time, "sleep", lambda s: None)
    c = RecordingClient(raw=b"bundle")
    api = AgentsAPI(c)
    api.get = lambda ref: SimpleNamespace(model_dump=lambda: {})
    with caplog.at_level("WARNING"):
        assert api.installer("edge-1", certificate_timeout=0.0) == b"bundle"
    assert "1381380" in caplog.text
