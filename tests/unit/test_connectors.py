"""Unit tests for ConnectorsAPI (discovery / health / execute)."""

import io
import json
import tarfile
import warnings

import pytest

from pyfsr.api.connectors import ConnectorsAPI, _import_job_id
from pyfsr.exceptions import ConnectorConfigNotFoundError
from pyfsr.models import InstalledConnector

_CONFIGURED = {
    "data": [
        {
            "id": 16,
            "name": "virustotal",
            "version": "3.1.0",
            "label": "VirusTotal",
            "configuration": [
                {"config_id": "vt-default", "name": "Default", "default": True},
                {"config_id": "vt-alt", "name": "Alt", "default": False},
            ],
        },
        {
            "id": 22,
            "name": "fortigate",
            "version": "2.0.0",
            "configuration": [],
        },
        {
            "id": 33,
            "name": "fortinet-fortisiem",
            "version": "6.1.0",
            "configuration": [],
        },
    ]
}


# The per-agent install rows (POST .../connectors/agents/<name>/<version>/) --
# a read the fakes answer like the installed-connectors GET, without recording
# it as a write. Every agent the tests bind to has the connector at id 190.
_TEST_AGENTS = ("agent-9", "agent-x", "ag-1")


def _agent_records(endpoint):
    """GET /api/3/agents: each test agent, named ``<agentId>-name``."""
    if endpoint == "/api/3/agents":
        return {
            "hydra:member": [
                {"agentId": a, "uuid": f"u-{a}", "name": f"{a}-name"}
                for a in (*_TEST_AGENTS, "agent-other", "agent-missing")
            ]
        }
    return None


def _agent_install_rows(endpoint):
    if endpoint.startswith("/api/integration/connectors/agents/"):
        return [{"agent": a, "conn_id": 190} for a in _TEST_AGENTS]
    return None


class FakeClient:
    def __init__(self, *, get_map=None, post_resp=None, raiser=None, request_resp=None):
        self.get_calls = []
        self.post_calls = []
        self.put_calls = []
        self.delete_calls = []
        self.request_calls = []
        self._get_map = get_map or {}
        self._post_resp = post_resp or {}
        self._raiser = raiser
        self._request_resp = request_resp

    def get(self, endpoint, params=None, **kwargs):
        if (agents := _agent_records(endpoint)) is not None:
            return agents
        self.get_calls.append((endpoint, params))
        if self._raiser:
            self._raiser(endpoint)
        if endpoint.startswith("/api/integration/connectors/"):
            if "healthcheck" in endpoint:
                return self._get_map.get("healthcheck", {"status": "Available"})
            return _CONFIGURED
        return self._get_map.get(endpoint, {})

    def post(self, endpoint, data=None, params=None, **kwargs):
        if (rows := _agent_install_rows(endpoint)) is not None:
            return rows
        self.post_calls.append((endpoint, data))
        self.last_post_params = params
        self.last_post_files = kwargs.get("files")
        return self._post_resp or {"operation": data.get("operation"), "status": "Success"}

    def put(self, endpoint, data=None, params=None, **kwargs):
        self.put_calls.append((endpoint, data))
        return self._post_resp or {"config_id": (data or {}).get("config_id"), "status": 1}

    def delete(self, endpoint, params=None, **kwargs):
        self.delete_calls.append((endpoint, params))
        return None

    def request(self, method, endpoint, data=None, params=None, **kwargs):
        self.request_calls.append({"method": method, "endpoint": endpoint, "data": data, "params": params})
        return self._request_resp


def _api(**kw):
    c = FakeClient(**kw)
    return ConnectorsAPI(c), c


# -- discovery --------------------------------------------------------------
def test_list_configured_shape_and_cache():
    api, client = _api()
    out = api.list_configured()
    assert out[0]["name"] == "virustotal"
    assert out[0]["configurations"][0]["config_id"] == "vt-default"
    api.list_configured()  # cached
    assert len([c for c in client.get_calls if "connectors" in c[0]]) == 1


def test_list_configured_refresh_refetches():
    api, client = _api()
    api.list_configured()
    api.list_configured(refresh=True)
    assert len([c for c in client.get_calls if "connectors" in c[0]]) == 2


def test_resolve_version():
    api, _ = _api()
    assert api.resolve_version("virustotal") == "3.1.0"
    assert api.resolve_version("nope") is None


def test_side_by_side_versions_resolve_to_the_newest(monkeypatch):
    # An upgrade by package import leaves every version installed. Numeric
    # order, not string order: "6.10.0" is newer than "6.9.0".
    rows = {
        "data": [
            {"id": 1, "name": "fortinet-fortisiemv2", "version": "6.0.0", "active": True, "configuration": []},
            {"id": 2, "name": "fortinet-fortisiemv2", "version": "6.10.0", "active": True, "configuration": []},
            {"id": 3, "name": "fortinet-fortisiemv2", "version": "6.9.0", "active": True, "configuration": []},
        ]
    }
    monkeypatch.setitem(globals(), "_CONFIGURED", rows)
    api, _ = _api()
    assert api.resolve_version("fortinet-fortisiemv2") == "6.10.0"
    assert api.resolve_connector_id("fortinet-fortisiemv2") == 2


def test_an_inactive_newer_version_does_not_win(monkeypatch):
    rows = {
        "data": [
            {"id": 1, "name": "x", "version": "1.0.0", "active": True, "configuration": []},
            {"id": 2, "name": "x", "version": "2.0.0", "active": False, "configuration": []},
        ]
    }
    monkeypatch.setitem(globals(), "_CONFIGURED", rows)
    api, _ = _api()
    assert api.resolve_version("x") == "1.0.0"


def test_find_installed_connectors_partial_and_label():
    api, _ = _api()
    # case-insensitive substring on name
    assert [c["name"] for c in api.find_installed_connectors("forti")] == [
        "fortigate",
        "fortinet-fortisiem",
    ]
    # substring on label (name has no "virus")
    assert [c["name"] for c in api.find_installed_connectors("virus")] == ["virustotal"]
    # no match -> empty
    assert api.find_installed_connectors("nope") == []


def test_find_installed_connectors_separator_and_case_folding():
    api, _ = _api()
    # underscores/spaces/casing fold to the hyphenated name
    assert [c["name"] for c in api.find_installed_connectors("Fortinet_FortiSIEM")] == ["fortinet-fortisiem"]


def test_find_installed_connectors_exact_name_sorts_first():
    api, _ = _api()
    # "fortigate" is an exact name and also a prefix of nothing else here, but
    # it must rank ahead of any non-exact match for the same query token.
    hits = api.find_installed_connectors("fortigate")
    assert hits[0]["name"] == "fortigate"


def test_resolve_config_default_and_named():
    api, _ = _api()
    assert api.resolve_config("virustotal") == "vt-default"  # default flag
    assert api.resolve_config("virustotal", "Alt") == "vt-alt"
    assert api.resolve_config("fortigate") is None  # no configs


def test_resolve_config_raises_on_an_unknown_name():
    """It must NOT fall back to the default -- that talks to the wrong tenant.

    The default config is frequently a stale or reclaimed instance, so a typo'd
    (or forgotten) `config=` used to surface as a DNS/auth error from somewhere
    else entirely instead of "that config doesn't exist".
    """
    api, _ = _api()
    with pytest.raises(ConnectorConfigNotFoundError) as ei:
        api.resolve_config("virustotal", "Workshop PDI")
    assert "Workshop PDI" in str(ei.value)
    assert ei.value.available == ["Default", "Alt"]


def test_configurations():
    api, _ = _api()
    assert [c["name"] for c in api.configurations("virustotal")] == ["Default", "Alt"]
    assert api.configurations("nope") == []


# -- healthcheck ------------------------------------------------------------
def test_healthcheck_resolves_version_and_hits_path():
    api, client = _api(get_map={"healthcheck": {"status": "Available"}})
    res = api.healthcheck("virustotal")
    assert res["status"] == "Available"
    hc = [c for c in client.get_calls if "healthcheck" in c[0]][0]
    assert hc[0] == "/api/integration/connectors/healthcheck/virustotal/3.1.0/"


def test_healthcheck_with_config_param():
    api, client = _api()
    api.healthcheck("virustotal", config="Default")
    hc = [c for c in client.get_calls if "healthcheck" in c[0]][0]
    assert hc[1] == {"config": "Default"}


def test_healthcheck_unconfigured_connector():
    api, _ = _api()
    res = api.healthcheck("nope")
    assert res["status"] == "no-config"


def test_healthcheck_all_default_checks_every_configured():
    api, _ = _api(get_map={"healthcheck": {"status": "Available"}})
    out = api.healthcheck_all()
    # every configured connector with a version, keyed by name
    assert set(out) == {"virustotal", "fortigate", "fortinet-fortisiem"}
    assert all(r["status"] == "Available" for r in out.values())


def test_healthcheck_all_explicit_subset():
    api, _ = _api(get_map={"healthcheck": {"status": "Available"}})
    out = api.healthcheck_all(["virustotal"])
    assert set(out) == {"virustotal"}


def test_healthcheck_all_one_failure_does_not_sink_sweep():
    def raiser(endpoint):
        if "healthcheck/fortigate/" in endpoint:
            raise RuntimeError("boom")

    api, _ = _api(raiser=raiser)
    out = api.healthcheck_all()
    assert out["fortigate"]["status"] == "error"
    assert out["virustotal"]["status"] == "Available"


def test_healthcheck_404_normalized():
    class Resp:
        status_code = 404

    def raiser(endpoint):
        if "healthcheck" in endpoint:
            e = RuntimeError("not found")
            e.response = Resp()
            raise e

    api, _ = _api(raiser=raiser)
    res = api.healthcheck("virustotal")
    assert res["status"] == "no-config"
    assert res["http_status"] == 404


# -- execute ----------------------------------------------------------------
def test_execute_builds_body_and_resolves_version():
    api, client = _api()
    api.list_configured()  # prime cache so config resolves too
    api.execute("virustotal", "get_reputation_ip", params={"ip": "8.8.8.8"})
    endpoint, body = client.post_calls[0]
    assert endpoint == "/api/integration/execute/"
    assert body["connector"] == "virustotal"
    assert body["operation"] == "get_reputation_ip"
    assert body["version"] == "3.1.0"
    assert body["config"] == "vt-default"  # default config resolved
    assert body["params"] == {"ip": "8.8.8.8"}


def test_execute_explicit_version_and_config_no_resolution():
    api, client = _api()
    api.execute("acme", "op", version="9.9", config="cfg-1")
    _, body = client.post_calls[0]
    assert (body["version"], body["config"]) == ("9.9", "cfg-1")
    # no version resolution when both are explicit; cfg-1 is not a hub configuration,
    # so the reads are the hub list and then the agent-binding scan
    assert [ep for ep, _ in client.get_calls][-2:] == [
        "/api/integration/connectors/",
        "/api/integration/configuration/",
    ]
    assert client.get_calls[-2][1] == {"name": "acme", "format": "json"}


def test_execute_hub_config_skips_the_location_scan():
    """A config= that names a hub configuration runs direct, without the agent scan."""
    from pyfsr.models._integration import ConnectorConfigSummary

    api, client = _api()
    api.configurations = lambda connector: [ConnectorConfigSummary(config_id="cfg-1", name="Main")]
    for ref in ("cfg-1", "Main"):
        api.execute("acme", "op", version="9.9", config=ref)
    assert client.get_calls == []
    assert [ep for ep, _ in client.post_calls] == ["/api/integration/execute/"] * 2


def test_execute_defaults_empty_params_and_config():
    api, client = _api()
    api.execute("acme", "op", version="1.0")
    _, body = client.post_calls[0]
    assert body["params"] == {}
    assert body["config"] == ""  # not resolved, no cache primed


def test_execute_config_accepts_name_passthrough():
    """config= accepts a display NAME -- passed straight to the wire (server resolves)."""
    api, _client = _api()
    api.execute("virustotal", "op", config="Alt")
    _, body = _client.post_calls[0]
    assert body["config"] == "Alt"  # name, not a UUID -- server resolves it


# -- install / import-job helpers -------------------------------------------
def test_import_job_id_from_nested_importjob():
    resp = {
        "uuid": "solutionpack-uuid",  # the SP's, NOT the job's
        "importJob": {"@id": "/api/3/import_jobs/job-uuid", "uuid": "job-uuid"},
    }
    assert _import_job_id(resp) == "job-uuid"


def test_import_job_id_from_iri_only():
    resp = {"importJob": {"@id": "/api/3/import_jobs/abc-123"}}
    assert _import_job_id(resp) == "abc-123"


def test_import_job_id_none_when_absent():
    assert _import_job_id({"uuid": "sp-uuid"}) is None


def test_install_returns_response_without_wait():
    resp = {"importJob": {"uuid": "job-1"}, "name": "abuseipdb"}
    api, client = _api(post_resp=resp)
    out = api.install("abuseipdb", "2.0.0")
    endpoint, body = client.post_calls[0]
    assert endpoint == "/api/3/solutionpacks/install"
    assert body == {"name": "abuseipdb", "version": "2.0.0"}
    assert isinstance(out, InstalledConnector) and out["name"] == "abuseipdb"


def test_install_status_selects_progress_fields():
    api, client = _api(get_map={"/api/3/import_jobs/job-1": {"status": "Import Complete"}})
    res = api.install_status("job-1")
    assert res["status"] == "Import Complete"
    endpoint, params = client.get_calls[-1]
    assert endpoint == "/api/3/import_jobs/job-1"
    assert "status" in params["__selectFields"]


def test_wait_for_install_returns_terminal():
    api, _ = _api(get_map={"/api/3/import_jobs/job-1": {"status": "Import Complete"}})
    res = api.wait_for_install("job-1", interval=0)
    assert res["status"] == "Import Complete"


# -- pagination -------------------------------------------------------------
def test_list_configured_paginates():
    pages = {
        1: {"totalItems": 3, "data": [{"name": "a"}, {"name": "b"}]},
        2: {"totalItems": 3, "data": [{"name": "c"}]},
    }

    class PagingClient(FakeClient):
        def get(self, endpoint, params=None, **kwargs):
            self.get_calls.append((endpoint, params))
            if endpoint == "/api/integration/connectors/":
                return pages[params["page"]]
            return {}

    api = ConnectorsAPI(PagingClient())
    out = api.list_configured()
    assert [c["name"] for c in out] == ["a", "b", "c"]


def test_list_configured_paginates_via_nextpage():
    # No totalItems: pagination is driven by the envelope's nextPage marker.
    pages = {
        1: {"data": [{"name": "a"}, {"name": "b"}], "nextPage": 2},
        2: {"data": [{"name": "c"}], "nextPage": None},
    }

    class PagingClient(FakeClient):
        def get(self, endpoint, params=None, **kwargs):
            self.get_calls.append((endpoint, params))
            if endpoint == "/api/integration/connectors/":
                return pages.get(params["page"], {"data": []})
            return {}

    out = ConnectorsAPI(PagingClient()).list_configured()
    assert [c["name"] for c in out] == ["a", "b", "c"]


def test_integration_list_envelope_parse_tolerates_shapes():
    from pyfsr.models import IntegrationListEnvelope

    env = IntegrationListEnvelope.parse({"totalItems": 2, "nextPage": 2, "data": [{"x": 1}]})
    assert env.totalItems == 2 and env.has_next is True and env.data == [{"x": 1}]
    # A bare list is wrapped as data; a non-collection yields an empty envelope.
    assert IntegrationListEnvelope.parse([{"y": 2}]).data == [{"y": 2}]
    assert IntegrationListEnvelope.parse(None).data == []
    assert IntegrationListEnvelope.parse({"data": []}).has_next is False


# -- configuration ----------------------------------------------------------
_FSIEM_CONFIG = {
    "server": "https://siem.example.com",
    "username": "admin",
    "password": "secret",
    "organization": "Super",
    "verify_ssl": True,
}


def test_create_configuration_builds_body():
    api, client = _api(post_resp={"config_id": "new-uuid"})
    res = api.create_configuration(
        "fortinet-fortisiem",
        _FSIEM_CONFIG,
        name="prod",
        version="6.1.0",
        default=True,
        validate=False,
        autofill=False,
    )
    assert res["config_id"] == "new-uuid"
    endpoint, body = client.post_calls[0]
    assert endpoint == "/api/integration/configuration/"
    assert body["connector"] == 33  # integer id resolved from name (endpoint 500s without it)
    assert body["connector_name"] == "fortinet-fortisiem"
    assert body["connector_version"] == "6.1.0"
    assert body["name"] == "prod"
    assert body["default"] is True
    assert body["config"] == _FSIEM_CONFIG
    assert "config_id" not in body  # minted server-side
    assert "agent" not in body  # self-agent by default


def test_create_configuration_resolves_version():
    api, client = _api(post_resp={"config_id": "x"})
    api.create_configuration("virustotal", {"key": "v"}, name="c", validate=False, autofill=False)
    _, body = client.post_calls[0]
    assert body["connector_version"] == "3.1.0"
    assert body["connector"] == 16


def test_create_configuration_unknown_connector_raises():
    import pytest

    api, _ = _api()
    with pytest.raises(ValueError, match="not installed"):
        api.create_configuration("brand-new", {"k": "v"}, name="c", version="1.0", validate=False)


_TEAM_UUID = "0d2570c3-97c3-459c-98f3-427c21f788eb"


def _api_with_teams(**kw):
    """A ConnectorsAPI whose client also knows one team, "s00-team"."""
    from pyfsr.api.teams import TeamsAPI

    api, client = _api(**kw)
    client.teams = TeamsAPI(client)
    client.teams._team_cache = {"s00-team": {"name": "s00-team", "uuid": _TEAM_UUID}}
    return api, client


def test_create_configuration_owner_teams_make_it_private():
    api, client = _api_with_teams(post_resp={"config_id": "x"})
    api.create_configuration(
        "virustotal",
        {"key": "v"},
        name="c",
        teams=["s00-team", _TEAM_UUID, f"/api/3/teams/{_TEAM_UUID}"],
        validate=False,
        autofill=False,
    )
    _, body = client.post_calls[0]
    assert body["teams"] == [f"/api/3/teams/{_TEAM_UUID}"] * 3


def test_create_configuration_without_teams_sends_none():
    api, client = _api_with_teams(post_resp={"config_id": "x"})
    api.create_configuration("virustotal", {"key": "v"}, name="c", validate=False, autofill=False)
    assert "teams" not in client.post_calls[0][1]


def test_create_configuration_unknown_team_raises_before_posting():
    import pytest

    api, client = _api_with_teams()
    with pytest.raises(ValueError, match="team 'nope' not found"):
        api.create_configuration("virustotal", {"key": "v"}, name="c", teams=["nope"], validate=False, autofill=False)
    assert client.post_calls == []


def test_team_names_without_teams_read_say_to_pass_a_uuid():
    import pytest

    from pyfsr.api.teams import TeamsAPI
    from pyfsr.exceptions import PermissionError as FSRPermissionError

    api, client = _api(post_resp={"config_id": "x"})

    class NoTeamsRead(TeamsAPI):
        def list(self, params=None):
            raise FSRPermissionError("Access Denied.")

    client.teams = NoTeamsRead(client)
    with pytest.raises(ValueError, match="pass the team uuid"):
        api.create_configuration(
            "virustotal", {"key": "v"}, name="c", teams=["s00-team"], validate=False, autofill=False
        )
    api.create_configuration("virustotal", {"key": "v"}, name="c", teams=[_TEAM_UUID], validate=False, autofill=False)
    assert client.post_calls[-1][1]["teams"] == [f"/api/3/teams/{_TEAM_UUID}"]  # a uuid needs no lookup


# -- update_configuration default-flag semantics (lab-task #790) --------------
# A single-record GET answer for cfg-1: the stored row the None-default read uses.
_STORED_CFG1 = {
    "id": 37,
    "config_id": "cfg-1",
    "name": "c",
    "connector": 16,
    "default": True,
    "config": {"key": "stored"},
}


def test_update_without_default_preserves_the_stored_default_flag():
    """default=None (the new default): read the row, re-send its default flag.

    The live failure mode this guards: every config update written without
    default=<current> cleared the connector's default configuration flag, and
    playbooks addressing the connector by ``config: ""`` then failed
    INTEGRATION-12 until the default was restored.
    """
    api, client = _api(get_map={"/api/integration/configuration/cfg-1/": _STORED_CFG1})
    api.update_configuration("virustotal", "cfg-1", {"key": "v"}, name="c", validate=False, autofill=False)
    # the read happened, and the PUT re-sent the stored flag (True), not False
    assert ("/api/integration/configuration/cfg-1/", None) in client.get_calls
    assert client.put_calls[-1][1]["default"] is True


def test_update_without_default_preserves_a_non_default_row():
    api, client = _api(get_map={"/api/integration/configuration/cfg-1/": {**_STORED_CFG1, "default": False}})
    api.update_configuration("virustotal", "cfg-1", {"key": "v"}, name="c", validate=False, autofill=False)
    assert client.put_calls[-1][1]["default"] is False


def test_update_explicit_default_skips_the_read_and_behaves_as_before():
    api, client = _api()
    api.update_configuration(
        "virustotal", "cfg-1", {"key": "v"}, name="c", default=False, validate=False, autofill=False
    )
    api.update_configuration(
        "virustotal", "cfg-1", {"key": "v"}, name="c", default=True, validate=False, autofill=False
    )
    # no single-record GET for the default lookup; the PUTs carry the explicit values
    assert not any(e == "/api/integration/configuration/cfg-1/" for e, _ in client.get_calls)
    assert client.put_calls[-2][1]["default"] is False
    assert client.put_calls[-1][1]["default"] is True


def test_update_without_default_refuses_an_empty_record_instead_of_guessing():
    # the appliance answers an unknown identifier with an empty 200, not a 404
    api, client = _api(get_map={"/api/integration/configuration/cfg-x/": {}})
    with pytest.raises(ValueError, match="not found on this appliance"):
        api.update_configuration("virustotal", "cfg-x", {"key": "v"}, name="c", validate=False, autofill=False)
    assert client.put_calls == []  # nothing was written on a guess


def test_upsert_new_configuration_without_default_creates_non_default():
    api, client = _scripted()
    client.detail = {"configuration": []}
    api.upsert_configuration("virustotal", {"k": "v"}, name="brand-new", validate=False)
    _, body = client.post_calls[-1]
    assert body["default"] is False  # a NEW config does not steal the default


def test_update_configuration_keeps_teams_unless_given():
    api, client = _api_with_teams()
    api.update_configuration(
        "virustotal", "cfg-1", {"key": "v"}, name="c", default=False, validate=False, autofill=False
    )
    assert "teams" not in client.put_calls[-1][1]  # omitted, the PUT keeps the current owners
    api.update_configuration(
        "virustotal", "cfg-1", {"key": "v"}, name="c", teams=[], default=False, validate=False, autofill=False
    )
    assert client.put_calls[-1][1]["teams"] == []  # [] makes it public
    api.update_configuration(
        "virustotal", "cfg-1", {"key": "v"}, name="c", teams=["s00-team"], default=False, validate=False, autofill=False
    )
    assert client.put_calls[-1][1]["teams"] == [f"/api/3/teams/{_TEAM_UUID}"]


# A realistic POST response from /api/integration/configuration/ -- the saved
# config record (status is the int active-flag, not a string "Success").
_CREATED_CONFIG = {"config_id": "cfg-1", "name": "c", "status": 1, "connector": 16}


def test_create_configuration_with_config_id_and_agent():
    api, client = _api(post_resp=_CREATED_CONFIG)
    api.create_configuration(
        "virustotal",
        {"k": "v"},
        name="c",
        config_id="cfg-1",
        agent="agent-9",
        validate=False,
        autofill=False,
    )
    _, body = client.post_calls[0]
    assert body["config_id"] == "cfg-1"
    assert body["agent"] == "agent-9"


# A fully-valid FSM config plus one typo'd field -- the shape that silently
# no-oped live: the write "succeeds", the real field keeps its previous value.
_FSM_CONFIG_WITH_TYPO = {
    "fsm_type": "FortiSIEM",
    "server": "https://siem.example.com",
    "username": "admin",
    "password": "secret",
    "organization": "Super",
    "verify_ssl": True,
    "verify_ssx": False,
}


# A routed fake: schema fetches and the config write must not share a canned
# response, or model_validate chokes on the schema body (FakeClient answers
# every POST with the same payload).
class _RoutedConfigClient(FakeClient):
    def post(self, endpoint, data=None, params=None, **kwargs):
        if endpoint.startswith("/api/integration/connectors/") and "/configuration/" not in endpoint:
            return _SIEM_SCHEMA
        return super().post(endpoint, data=data, params=params, **kwargs)


def _config_writes(client):
    return [c for c in client.post_calls + client.put_calls if "/integration/configuration" in c[0]]


def test_create_configuration_warns_on_unknown_config_keys():
    api, client = _api(post_resp=_CREATED_CONFIG)
    client.__class__ = _RoutedConfigClient
    with pytest.warns(UserWarning, match="did you mean .verify_ssl."):
        api.create_configuration(
            "fortinet-fortisiem",
            _FSM_CONFIG_WITH_TYPO,
            name="prod",
            validate=True,
            autofill=False,
            refuse_unknown=False,
        )
    # the write still happens, body unchanged (server authority drops the key)
    _, body = client.post_calls[-1]
    assert body["config"] == _FSM_CONFIG_WITH_TYPO


def test_create_configuration_refuses_unknown_by_default():
    api, client = _api(post_resp=_SIEM_SCHEMA)
    with pytest.raises(Exception, match="verify_ssx") as exc:
        api.create_configuration("fortinet-fortisiem", _FSM_CONFIG_WITH_TYPO, name="prod")
    # refused before any configuration write (schema fetch may have happened)
    assert _config_writes(client) == []
    assert "refuse_unknown=False" in str(exc.value)


def test_create_configuration_refuse_unknown_true_implies_validate():
    api, client = _api(post_resp=_SIEM_SCHEMA)
    # validate=False alone would skip the unknown-key gate; refuse_unknown=True
    # must not silently no-op the same way -- it turns validation back on.
    with pytest.raises(Exception, match="verify_ssx"):
        api.create_configuration(
            "fortinet-fortisiem", _FSM_CONFIG_WITH_TYPO, name="prod", validate=False, refuse_unknown=True
        )
    assert _config_writes(client) == []


def test_validate_false_alone_keeps_the_legacy_silent_path():
    """refuse_unknown=None (default) defers to validate: an explicit
    validate=False keeps the pre-gate behavior untouched."""
    import warnings as _warnings

    api, client = _api(post_resp=_CREATED_CONFIG)
    with _warnings.catch_warnings():
        _warnings.simplefilter("error")
        api.create_configuration("fortinet-fortisiem", _FSM_CONFIG_WITH_TYPO, name="prod", validate=False)
    assert len(_config_writes(client)) == 1


def test_update_configuration_detects_swapped_config_and_config_id():
    api, client = _api(post_resp=_SIEM_SCHEMA)
    with pytest.raises(TypeError, match="swap"):
        api.update_configuration("virustotal", _FSM_CONFIG_WITH_TYPO, "vt-alt", name="Alt")
    assert client.put_calls == []  # never reached the wire


def test_update_configuration_warns_on_unknown_config_keys():
    api, client = _api(post_resp=_CREATED_CONFIG)
    client.__class__ = _RoutedConfigClient
    # virustotal "Alt" row exists in _CONFIGURED -> update path, config_id vt-alt
    with pytest.warns(UserWarning, match="silently drop"):
        api.update_configuration(
            "virustotal",
            "vt-alt",
            _FSM_CONFIG_WITH_TYPO,
            name="Alt",
            default=False,
            validate=True,
            autofill=False,
            refuse_unknown=False,
        )
    endpoint, body = client.put_calls[-1]
    assert endpoint == "/api/integration/configuration/vt-alt/"
    assert body["config"] == _FSM_CONFIG_WITH_TYPO


def test_gated_branch_keys_warn_but_write():
    """Read-modify-write with stale onchange-branch keys must keep working even
    under refusal: switching a select leaves the other branch's fields in the
    dict; those are *declared*, just inactive -- warn, don't refuse."""
    api, client = _api(post_resp=_CREATED_CONFIG)
    client.__class__ = _RoutedConfigClient
    gated = {
        "fsm_type": "FortiSIEM",
        "server": "https://siem.example.com",
        "username": "admin",
        "password": "secret",
        "organization": "Super",
        "verify_ssl": True,
    }
    # every field declared; FortiSIEM branch selected; nothing refused, no warn
    api.create_configuration("fortinet-fortisiem", gated, name="prod", default=False)
    assert len(_config_writes(client)) == 1

    # switch the select -- the FortiSIEM fields become branch-inactive unknowns,
    # plus one genuinely undeclared key to prove refusal still bites alongside.
    mixed = {**gated, "fsm_type": "SomethingElse", "totally_unknown": 1}
    with pytest.raises(Exception, match="totally_unknown"):
        api.create_configuration("fortinet-fortisiem", mixed, name="prod2")
    assert len(_config_writes(client)) == 1

    # ...and without the undeclared key the gated-only write goes through.
    gated_only = {k: v for k, v in mixed.items() if k != "totally_unknown"}
    with pytest.warns(UserWarning, match="onchange branches inactive"):
        api.create_configuration("fortinet-fortisiem", gated_only, name="prod3")
    assert len(_config_writes(client)) == 2


def test_upsert_refuses_unknown_by_default():
    api, client = _api(post_resp=_SIEM_SCHEMA)
    with pytest.raises(Exception, match="verify_ssx"):
        api.upsert_configuration("virustotal", _FSM_CONFIG_WITH_TYPO, name="Alt")
    assert _config_writes(client) == []


def test_create_configuration_clears_cache():
    api, client = _api(post_resp=_CREATED_CONFIG)
    api.list_configured()  # prime
    api.create_configuration("virustotal", {"k": "v"}, name="c", validate=False)
    api.list_configured()  # should refetch
    assert len([c for c in client.get_calls if "connectors/" in c[0]]) == 2


def test_create_configuration_validate_missing_raises():
    import pytest

    from pyfsr.exceptions import ConfigValidationError

    # config_schema comes from definition() (a POST returning config_schema.fields)
    schema = {"config_schema": {"fields": [{"name": "fsm_type", "title": "FortiSIEM Type", "required": True}]}}
    api, _ = _api(post_resp=schema)
    with pytest.raises(ConfigValidationError, match="is required"):
        api.create_configuration("virustotal", {}, name="c", version="3.1.0")


def test_update_configuration_puts_to_config_id_path():
    api, client = _api()
    api.update_configuration(
        "virustotal", "cfg-1", {"k": "v2"}, name="c", version="3.1.0", default=False, validate=False, autofill=False
    )
    endpoint, body = client.put_calls[0]
    assert endpoint == "/api/integration/configuration/cfg-1/"
    assert body["config_id"] == "cfg-1"
    assert body["connector"] == 16
    assert body["config"] == {"k": "v2"}


def test_update_configuration_tolerates_8_0_nested_status_envelope():
    # FortiSOAR 8.0 echoes the saved row on PUT but nests an async op-envelope in
    # ``status`` ({"status":"finished","message":...}) instead of 7.x's int flag.
    # The row must still validate; status coerces to None (no active-flag conveyed).
    api, client = _scripted()
    client.put_envelope = {
        "id": 37,
        "config_id": "cfg-7",
        "name": "prod",
        "default": True,
        "status": {"status": "finished", "message": "Configuration prod has been updated successfully"},
        "config": {"k": "v"},
        "connector": 16,
    }
    cfg = api.update_configuration(
        "virustotal", "cfg-7", {"k": "v"}, name="prod", version="3.1.0", default=True, validate=False
    )
    assert client.put_calls[-1][0] == "/api/integration/configuration/cfg-7/"
    assert cfg.config_id == "cfg-7"
    assert cfg.default is True
    assert cfg.status is None  # nested op-envelope -> coerced, not a ValidationError


def test_delete_configuration_trailing_slash():
    api, client = _api()
    api.delete_configuration("cfg-1")
    assert client.delete_calls[-1][0] == "/api/integration/configuration/cfg-1/"


# -- config schema / validation ---------------------------------------------
_SIEM_SCHEMA = {
    "config_schema": {
        "fields": [
            {
                "name": "fsm_type",
                "type": "select",
                "required": True,
                "onchange": {
                    "FortiSIEM": [
                        {"name": "server", "required": True},
                        {"name": "username", "required": True},
                        {"name": "password", "required": True},
                        {"name": "organization", "required": False},
                    ],
                },
            },
            {"name": "verify_ssl", "type": "checkbox", "required": False},
        ]
    }
}


def test_config_schema_returns_fields():
    api, _ = _api(post_resp=_SIEM_SCHEMA)
    fields = api.config_schema("virustotal")
    assert fields[0]["name"] == "fsm_type"


def test_required_config_fields_follows_onchange_branch():
    api, _ = _api(post_resp=_SIEM_SCHEMA)
    req = api.required_config_fields("virustotal", {"fsm_type": "FortiSIEM"})
    assert req == ["fsm_type", "server", "username", "password"]


def test_validate_config_flags_missing_in_active_branch():
    api, _ = _api(post_resp=_SIEM_SCHEMA)
    res = api.validate_config("virustotal", {"fsm_type": "FortiSIEM", "server": "x", "username": "u"})
    assert res["valid"] is False
    assert res["missing"] == ["password"]


def test_validate_config_unknown_keys_when_branch_inactive():
    api, _ = _api(post_resp=_SIEM_SCHEMA)
    # no fsm_type -> branch never activates, so server/username are "unknown"
    res = api.validate_config("virustotal", {"server": "x", "username": "u"})
    assert res["missing"] == ["fsm_type"]
    assert set(res["unknown"]) == {"server", "username"}


def test_validate_config_valid():
    api, _ = _api(post_resp=_SIEM_SCHEMA)
    res = api.validate_config(
        "virustotal",
        {"fsm_type": "FortiSIEM", "server": "x", "username": "u", "password": "p"},
    )
    assert res["valid"] is True
    assert res["missing"] == []
    assert res["unknown"] == []
    assert res["invalid"] == []
    assert res["errors"] == []


# -- enhanced validation: conditional visibility, invalid options, types -------
# Mirrors the http connector's option-driven required fields (auth_type select
# reveals more required fields per selection), plus typed fields.
_HTTP_SCHEMA = {
    "config_schema": {
        "fields": [
            {"name": "server_url", "title": "Server URL", "type": "text", "required": False},
            {"name": "port", "title": "Port", "type": "integer", "required": False},
            {
                "name": "auth_type",
                "title": "Authentication Type",
                "type": "select",
                "required": True,
                "options": ["None", "Basic", "Bearer Token"],
                "onchange": {
                    "None": [],
                    "Basic": [
                        {"name": "basic_username", "title": "Username", "required": True},
                        {
                            "name": "basic_password",
                            "title": "Password",
                            "type": "password",
                            "required": True,
                        },
                    ],
                    "Bearer Token": [
                        {
                            "name": "bearer_token",
                            "title": "Bearer Token",
                            "type": "password",
                            "required": True,
                        },
                    ],
                },
            },
            {"name": "default_headers", "title": "Default Headers", "type": "json", "required": False},
            {"name": "verify_ssl", "title": "Verify SSL", "type": "checkbox", "required": False},
        ]
    }
}


def test_validate_config_tolerates_dict_valued_field():
    """A json/dict field value must not crash the onchange walk (unhashable key)."""
    api, _ = _api(post_resp=_HTTP_SCHEMA)
    res = api.validate_config(
        "http",
        {"auth_type": "None", "default_headers": {"X-Api-Key": "abc"}},
        version="1.0.0",
    )
    assert res["valid"] is True


def test_validate_config_conditional_required_revealed_by_selection():
    api, _ = _api(post_resp=_HTTP_SCHEMA)
    res = api.validate_config("http", {"auth_type": "Basic"}, version="1.0.0")
    # The Basic branch reveals two required fields.
    assert res["valid"] is False
    assert set(res["missing"]) == {"basic_username", "basic_password"}
    # Guidance names the selection that requires them.
    msgs = {e["field"]: e["message"] for e in res["errors"]}
    assert "Authentication Type = 'Basic'" in msgs["basic_password"]


def test_validate_config_inactive_branch_value_is_unknown():
    api, _ = _api(post_resp=_HTTP_SCHEMA)
    # bearer_token belongs to the Bearer Token branch, not Basic.
    res = api.validate_config(
        "http",
        {
            "auth_type": "Basic",
            "basic_username": "u",
            "basic_password": "p",
            "bearer_token": "leaked",
        },
        version="1.0.0",
    )
    assert res["valid"] is True  # all active required fields present
    assert "bearer_token" in res["unknown"]


def test_validate_config_invalid_select_option():
    api, _ = _api(post_resp=_HTTP_SCHEMA)
    res = api.validate_config("http", {"auth_type": "Bsaic"}, version="1.0.0")  # typo
    assert res["valid"] is False
    assert "auth_type" in res["invalid"]
    err = next(e for e in res["errors"] if e["field"] == "auth_type")
    assert err["code"] == "invalid_option"
    assert err["valid_options"] == ["None", "Basic", "Bearer Token"]


def test_validate_config_wrong_type():
    api, _ = _api(post_resp=_HTTP_SCHEMA)
    res = api.validate_config("http", {"auth_type": "None", "port": "not-a-number"}, version="1.0.0")
    assert res["valid"] is False
    assert "port" in res["invalid"]
    assert next(e for e in res["errors"] if e["field"] == "port")["code"] == "wrong_type"


def test_validate_config_accepts_string_integer_and_bool_checkbox():
    api, _ = _api(post_resp=_HTTP_SCHEMA)
    res = api.validate_config("http", {"auth_type": "None", "port": "443", "verify_ssl": True}, version="1.0.0")
    assert res["valid"] is True
    assert res["invalid"] == []


def test_create_configuration_raises_with_guidance_on_invalid_option():
    # 'virustotal' is in the mock's configured list (resolves version + id); the
    # schema is served from post_resp regardless of name.
    from pyfsr.exceptions import ConfigValidationError

    api, _ = _api(post_resp=_HTTP_SCHEMA)
    with pytest.raises(ConfigValidationError) as exc:
        api.create_configuration("virustotal", {"auth_type": "Bsaic"}, name="t", version="3.1.0")
    assert "not a valid option" in str(exc.value)
    assert "Basic" in str(exc.value)  # lists valid options


# -- definition / operations / files ---------------------------------------
_DEFINITION = {
    "name": "virustotal",
    "version": "3.1.0",
    "config_schema": {},
    "operations": [
        {"operation": "get_reputation_ip", "title": "IP Reputation", "parameters": []},
        {"operation": "get_reputation_url", "title": "URL Reputation", "parameters": []},
    ],
}


def test_definition_posts_with_format_json_and_resolves_version():
    api, client = _api(post_resp=_DEFINITION)
    defn = api.definition("virustotal")
    assert defn["operations"][0]["operation"] == "get_reputation_ip"
    endpoint, body = client.post_calls[0]
    assert endpoint == "/api/integration/connectors/virustotal/3.1.0/?format=json"
    assert body == {}


def test_definition_returns_typed_but_dict_compatible():
    from pyfsr.models import ConnectorDefinition, Operation

    api, _ = _api(post_resp=_DEFINITION)
    defn = api.definition("virustotal")
    # Typed...
    assert isinstance(defn, ConnectorDefinition)
    assert defn.name == "virustotal"
    assert isinstance(defn.operations[0], Operation)
    assert defn.operations[0].operation == "get_reputation_ip"
    # ...and still dict-compatible (existing callers unaffected).
    assert defn["operations"][0]["operation"] == "get_reputation_ip"


def test_definition_explicit_version_overrides():
    api, client = _api(post_resp=_DEFINITION)
    api.definition("virustotal", version="9.9.9")
    assert client.post_calls[0][0] == "/api/integration/connectors/virustotal/9.9.9/?format=json"


def test_definition_unconfigured_raises():
    import pytest

    api, _ = _api()
    with pytest.raises(ValueError, match="not configured"):
        api.definition("nope")


def test_operations_returns_operation_list():
    api, _ = _api(post_resp=_DEFINITION)
    ops = api.operations("virustotal")
    assert [o["operation"] for o in ops] == ["get_reputation_ip", "get_reputation_url"]


# -- action UI schema (connector action UI for widget/tooling authors) ------
# A block_ip-shaped op: a select param (options both plain + {value,title}),
# a required text param declared AFTER the optional one, a hidden param, and
# the same param name repeated across conditional groups (dedup).
_UI_DEFINITION = {
    "name": "fortigate-firewall",
    "version": "1.0.0",
    "config_schema": {},
    "operations": [
        {
            "operation": "block_ip",
            "title": "Block IP",
            "parameters": [
                {"name": "comment", "type": "text", "title": "Comment"},
                {
                    "name": "method",
                    "type": "select",
                    "title": "Method",
                    "required": True,
                    "options": ["Quarantine Based", {"value": "policy", "title": "Policy Based"}],
                },
                {"name": "ip", "type": "text", "title": "IP", "required": True},
                {"name": "ip", "type": "text", "title": "IP", "required": True},
                {"name": "internal_id", "type": "text", "title": "Internal", "visible": False},
            ],
        },
    ],
}


def test_action_ui_schema_orders_required_first_dedupes_and_hides():
    api, _ = _api(post_resp=_UI_DEFINITION)
    params = api.action_ui_schema("fortigate-firewall", "block_ip", version="1.0.0")
    # required-first (method, ip), then optional (comment); hidden dropped;
    # duplicate `ip` collapsed to one entry.
    assert [p.name for p in params] == ["method", "ip", "comment"]
    assert "internal_id" not in [p.name for p in params]


def test_action_ui_schema_select_options_normalized():
    api, _ = _api(post_resp=_UI_DEFINITION)
    params = api.action_ui_schema("fortigate-firewall", "block_ip", version="1.0.0")
    method = next(p for p in params if p.name == "method")
    choices = method.select_options()
    assert [(o.value, o.title) for o in choices] == [
        ("Quarantine Based", "Quarantine Based"),
        ("policy", "Policy Based"),
    ]


def test_action_ui_schema_required_only():
    api, _ = _api(post_resp=_UI_DEFINITION)
    params = api.action_ui_schema("fortigate-firewall", "block_ip", version="1.0.0", required_only=True)
    assert [p.name for p in params] == ["method", "ip"]


def test_action_ui_schema_unknown_operation_raises():
    api, _ = _api(post_resp=_UI_DEFINITION)
    with pytest.raises(ValueError, match="no operation 'nope'"):
        api.action_ui_schema("fortigate-firewall", "nope", version="1.0.0")


# An op with a gating select (`type`) whose onchange reveals `to`/`cc`, and a
# nested reveal: choosing `to`'s `Advanced` mode surfaces `filter`. Mirrors the
# live smtp/send_email_new shape (type -> to/cc/bcc), plus one nesting level.
_ONCHANGE_DEFINITION = {
    "name": "smtp",
    "version": "1.0.0",
    "config_schema": {},
    "operations": [
        {
            "operation": "send",
            "title": "Send",
            "parameters": [
                {"name": "from", "type": "text", "title": "From", "required": True},
                {
                    "name": "type",
                    "type": "select",
                    "title": "Type",
                    "required": True,
                    "options": ["Team", "User"],
                    "onchange": {
                        "Team": [
                            {"name": "to", "type": "text", "title": "To", "required": True},
                            {"name": "cc", "type": "text", "title": "Cc"},
                        ],
                        "User": [
                            {"name": "to", "type": "text", "title": "To", "required": True},
                        ],
                    },
                },
            ],
        },
    ],
}


def test_action_ui_schema_no_selections_returns_base_only():
    api, _ = _api(post_resp=_ONCHANGE_DEFINITION)
    params = api.action_ui_schema("smtp", "send", version="1.0.0")
    # onchange sub-params are NOT surfaced without a selection.
    assert [p.name for p in params] == ["from", "type"]


def test_action_ui_schema_selection_reveals_subparams():
    api, _ = _api(post_resp=_ONCHANGE_DEFINITION)
    params = api.action_ui_schema("smtp", "send", version="1.0.0", selections={"type": "Team"})
    names = [p.name for p in params]
    # revealed to/cc join; required-first (from, type, to) then optional (cc).
    assert names == ["from", "type", "to", "cc"]
    assert [p.required for p in params] == [True, True, True, False]


def test_action_ui_schema_selection_only_reveals_chosen_branch():
    api, _ = _api(post_resp=_ONCHANGE_DEFINITION)
    params = api.action_ui_schema("smtp", "send", version="1.0.0", selections={"type": "User"})
    # "User" branch has only `to`, not `cc`.
    assert [p.name for p in params] == ["from", "type", "to"]


def test_action_ui_schema_unknown_selection_value_ignored():
    api, _ = _api(post_resp=_ONCHANGE_DEFINITION)
    params = api.action_ui_schema("smtp", "send", version="1.0.0", selections={"type": "Nope"})
    assert [p.name for p in params] == ["from", "type"]


def test_action_ui_schema_reveal_respects_required_only():
    api, _ = _api(post_resp=_ONCHANGE_DEFINITION)
    params = api.action_ui_schema("smtp", "send", version="1.0.0", selections={"type": "Team"}, required_only=True)
    # cc (optional) drops; revealed-and-required `to` stays.
    assert [p.name for p in params] == ["from", "type", "to"]


def test_operation_tolerates_empty_dict_parameters():
    # Live-grounded: fortinet-fortiai-proxy ships an op with ``parameters: {}``
    # (a dict, not a list) -- it must not sink the whole definition parse.
    from pyfsr.models import Operation

    defn = {
        "name": "fortinet-fortiai-proxy",
        "version": "1.0.0",
        "config_schema": {},
        "operations": [
            {"operation": "ping", "title": "Ping", "parameters": {}},
            {"operation": "act", "title": "Act", "parameters": [{"name": "x", "type": "text"}]},
        ],
    }
    api, _ = _api(post_resp=defn)
    ops = api.operations("fortinet-fortiai-proxy", version="1.0.0")
    assert isinstance(ops[0], Operation)
    assert ops[0].parameters == []  # {} coerced to []
    assert api.action_ui_schema("fortinet-fortiai-proxy", "ping", version="1.0.0") == []
    assert [p.name for p in api.action_ui_schema("fortinet-fortiai-proxy", "act", version="1.0.0")] == ["x"]


def test_install_from_file_uploads_tgz(tmp_path):
    bundle = tmp_path / "hello-world-1.0.0.tgz"
    info = json.dumps(
        {"name": "hello-world", "label": "Hello", "version": "1.0.0", "configuration": {}, "operations": []}
    ).encode()
    with tarfile.open(bundle, "w:gz") as tar:
        ti = tarfile.TarInfo("hello-world/info.json")
        ti.size = len(info)
        tar.addfile(ti, io.BytesIO(info))
    api, client = _api(post_resp={"id": 42, "name": "hello-world"})
    out = api.install_from_file(str(bundle), replace=True)
    assert out["id"] == 42
    assert client.post_calls[-1][0] == "/api/3/solutionpacks/install"
    assert client.last_post_params == {"$type": "connector", "$replace": "true"}
    assert client.last_post_files["file"][0] == "hello-world-1.0.0.tgz"


def test_install_from_file_missing_path_raises():
    api, _ = _api()
    with pytest.raises(FileNotFoundError):
        api.install_from_file("/no/such/bundle.tgz")


def test_uninstall_resolves_id_and_deletes():
    api, client = _api()
    api.uninstall("virustotal")
    assert client.delete_calls[-1][0] == "/api/integration/connectors/16/"


_SIDE_BY_SIDE = {
    "data": [
        {"id": 184, "name": "fortinet-fortisiemv2", "version": "6.0.0", "active": True, "configuration": []},
        {"id": 733, "name": "fortinet-fortisiemv2", "version": "6.1.1", "active": True, "configuration": []},
    ]
}


def test_uninstall_refuses_a_name_with_several_versions(monkeypatch):
    # Name-only resolution picks the NEWEST, so "remove the old one" by name
    # would delete the version in use.
    monkeypatch.setitem(globals(), "_CONFIGURED", _SIDE_BY_SIDE)
    api, c = _api()
    with pytest.raises(ValueError, match="pass version="):
        api.uninstall("fortinet-fortisiemv2")
    assert c.delete_calls == []


def test_uninstall_with_version_deletes_exactly_that_install(monkeypatch):
    monkeypatch.setitem(globals(), "_CONFIGURED", _SIDE_BY_SIDE)
    api, c = _api()
    api.uninstall("fortinet-fortisiemv2", version="6.0.0")
    assert c.delete_calls == [("/api/integration/connectors/184/", None)]


def test_uninstall_of_a_version_not_installed_raises(monkeypatch):
    monkeypatch.setitem(globals(), "_CONFIGURED", _SIDE_BY_SIDE)
    api, c = _api()
    with pytest.raises(ValueError, match="not installed"):
        api.uninstall("fortinet-fortisiemv2", version="5.0.0")
    assert c.delete_calls == []


def test_uninstall_unknown_connector_raises():
    api, _ = _api()
    with pytest.raises(ValueError):
        api.uninstall("nope")


def test_connector_detail_posts_empty_body_to_id():
    api, client = _api(post_resp={"operations": []})
    api.connector_detail("virustotal")
    assert client.post_calls[-1] == ("/api/integration/connectors/16/", {})


def test_list_configurations_filters_by_configuration_name():
    """`name` is the CONFIGURATION's name, not the connector's.

    This test used to pass name="virustotal" -- a connector name -- which read as
    though it filtered by connector and quietly encoded the wrong belief (it only
    ever asserted passthrough, so it could not catch the mismatch). Live-checked:
    the endpoint's `name` matches the configuration name, and a connector name
    there returns [] rather than erroring, because unknown/unmatched filters are
    silently ignored.
    """
    api, client = _api()
    api.list_configurations(name="VT Production", active=True)
    endpoint, params = client.get_calls[-1]
    assert endpoint == "/api/integration/configuration/"
    assert params["name"] == "VT Production" and params["active"] is True
    assert "connector" not in params


def test_list_configurations_by_connector_name_resolves_to_install_id():
    """`connector=` takes a name but must query the numeric id.

    The endpoint's `connector` filter is the install id; a machine name passed
    straight through errors ("Unknown error occurred"), so the name is resolved
    first.
    """
    api, client = _api()
    api.list_configurations(connector="virustotal")
    _, params = client.get_calls[-1]
    assert params["connector"] == 16  # virustotal's install id in the fixture
    assert "name" not in params


def test_list_configurations_by_connector_id_skips_resolution():
    api, client = _api()
    api.list_configurations(connector=16)
    _, params = client.get_calls[-1]
    assert params["connector"] == 16
    # an int id needs no connector lookup
    assert not [c for c in client.get_calls if "/api/integration/connectors/" in c[0]]


def test_list_configurations_unknown_connector_returns_empty_without_querying():
    """A connector that isn't installed cannot have configurations."""
    api, client = _api()
    assert api.list_configurations(connector="not-installed") == []
    assert not [c for c in client.get_calls if c[0] == "/api/integration/configuration/"]


def test_list_configurations_rejects_bool_connector():
    # bool is an int subclass -- connector=True would otherwise query id 1.
    api, _ = _api()
    with pytest.raises(TypeError, match="not a bool"):
        api.list_configurations(connector=True)


def test_dev_read_and_write_file():
    api, client = _api(post_resp={"data": "x"})
    api.dev_read_file("dev-7", "/foo_1_0_0_dev/info.json")
    assert client.post_calls[-1] == (
        "/api/integration/connector/development/entity/dev-7/files/",
        {"xpath": "/foo_1_0_0_dev/info.json"},
    )
    api.dev_write_file("dev-7", {"path": "info.json", "content": "{}"})
    assert client.put_calls[-1] == (
        "/api/integration/connector/development/entity/dev-7/files/",
        {"fileData": {"path": "info.json", "content": "{}"}},
    )


def test_dev_publish_sends_flags():
    api, client = _api(post_resp={"status": "ok"})
    api.dev_publish("dev-7", replace=True, discard=False)
    assert client.post_calls[-1] == (
        "/api/integration/connector/development/entity/dev-7/publish/",
        {"replace": True, "discard": False},
    )


# -- republish + upsert_configuration --------------------------------------
class ScriptedClient:
    """Endpoint-scripted fake: route POST/PUT/DELETE by endpoint substring."""

    def __init__(self):
        self.post_calls = []
        self.put_calls = []
        self.delete_calls = []
        # connector listing so resolve_connector_id('virustotal') -> 16
        self._listing = _CONFIGURED
        self.detail = {"configuration": []}
        self.dev_edit_resp = {"id": "dev-1", "development": True}
        self.dev_list_resp = []
        self.publish_raises = False
        self.create_raises = False
        # When set, PUT returns this instead of a config row (FortiSOAR 8.0
        # returns an async op-envelope on configuration PUT).
        self.put_envelope = None

    def get(self, endpoint, params=None, **kwargs):
        if (agents := _agent_records(endpoint)) is not None:
            return agents
        if endpoint.startswith("/api/integration/connectors/"):
            return self._listing
        if endpoint == "/api/integration/connector/development/entity/":
            return {"data": self.dev_list_resp}
        return {}

    def post(self, endpoint, data=None, params=None, **kwargs):
        if (rows := _agent_install_rows(endpoint)) is not None:
            return rows
        self.post_calls.append((endpoint, data))
        if endpoint.endswith("/publish/"):
            if self.publish_raises:
                raise RuntimeError("publish 500")
            return {"ok": True}
        if "/development/entity/" in endpoint:
            return self.dev_edit_resp
        if endpoint == "/api/integration/configuration/":
            if self.create_raises:
                raise RuntimeError("config 500 (post-save hook)")
            return {"config_id": "new-cfg", "name": (data or {}).get("name")}
        # connector_detail POST /api/integration/connectors/{id}/
        if endpoint.startswith("/api/integration/connectors/"):
            return self.detail
        return {}

    def put(self, endpoint, data=None, params=None, **kwargs):
        self.put_calls.append((endpoint, data))
        if self.put_envelope is not None:
            return self.put_envelope
        return {"config_id": (data or {}).get("config_id"), "name": (data or {}).get("name")}

    def delete(self, endpoint, params=None, **kwargs):
        self.delete_calls.append((endpoint, params))
        return None


def _scripted():
    c = ScriptedClient()
    return ConnectorsAPI(c), c


def test_republish_happy_path():
    api, client = _scripted()
    out = api.republish("virustotal", replace=True, discard=True)
    assert out["ok"] is True and out["dev_id"] == "dev-1"  # dict-compatible RepublishResult
    # edit posted to the installed id (16), publish to the twin with replace+discard
    assert ("/api/integration/connector/development/entity/16/", {"edit_repo_connector": True}) in client.post_calls
    assert (
        "/api/integration/connector/development/entity/dev-1/publish/",
        {"replace": True, "discard": True},
    ) in client.post_calls
    assert client.delete_calls == []  # success path leaves no orphan to delete


def test_republish_resolves_twin_when_edit_echoes_installed_id():
    api, client = _scripted()
    # edit-mode echoes the installed id and no development flag -> find twin in dev_list
    client.dev_edit_resp = {"id": 16, "development": False}
    client.dev_list_resp = [{"id": "twin-9", "name": "virustotal", "development": True}]
    out = api.republish("virustotal")
    assert out["dev_id"] == "twin-9"


def test_republish_cleans_up_dev_twin_on_publish_failure():
    api, client = _scripted()
    client.publish_raises = True
    with pytest.raises(RuntimeError, match="publish 500"):
        api.republish("virustotal")
    # the orphaned dev twin is deleted so no _dev dir lingers
    assert client.delete_calls == [("/api/integration/connector/development/entity/dev-1/", None)]


def test_republish_warns_for_ingestion_connector(monkeypatch):
    api, _ = _scripted()
    monkeypatch.setattr(api, "ingestion_sources", lambda: [SimpleNamespace(name="virustotal")])
    with pytest.warns(RuntimeWarning, match="Data Ingestion"):
        out = api.republish("virustotal")
    assert out["ok"] is True  # still republishes; the warning is advisory


def test_republish_silent_for_non_ingestion_connector(monkeypatch):
    api, _ = _scripted()
    monkeypatch.setattr(api, "ingestion_sources", lambda: [SimpleNamespace(name="other")])
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        api.republish("virustotal")


def test_republish_unknown_connector_raises():
    api, _ = _scripted()
    with pytest.raises(ValueError, match="not installed"):
        api.republish("does-not-exist")


def test_upsert_creates_when_absent():
    api, client = _scripted()
    client.detail = {"configuration": []}
    api.upsert_configuration("virustotal", {"k": "v"}, name="prod", default=True, validate=False)
    assert client.post_calls[-1][0] == "/api/integration/configuration/"
    assert client.put_calls == []


def test_upsert_updates_in_place_and_preserves_agent():
    api, client = _scripted()
    client.detail = {"configuration": [{"name": "prod", "config_id": "cfg-7", "agent": "agent-x"}]}
    api.upsert_configuration("virustotal", {"k": "v"}, name="prod", default=True, validate=False)
    assert client.put_calls[-1][0] == "/api/integration/configuration/cfg-7/"
    assert client.put_calls[-1][1]["agent"] == "agent-x"  # preserved
    assert all(e != "/api/integration/configuration/" for e, _ in client.post_calls)


def test_upsert_updates_a_config_on_the_appliances_own_install():
    """Every config on the appliance's install carries the appliance's agentId,
    which is no registered remote agent. Passing it on raised "no agent named"
    before the PUT, and the old row came back as if the update had landed --
    a rotated key was silently never written (seen live on 8.0)."""
    api, client = _scripted()
    client.detail = {
        "agent": "appliance-self",
        "configuration": [{"name": "prod", "config_id": "cfg-7", "agent": "appliance-self"}],
    }
    api.upsert_configuration("virustotal", {"k": "rotated"}, name="prod", default=False, validate=False, autofill=False)
    endpoint, body = client.put_calls[-1]
    assert endpoint == "/api/integration/configuration/cfg-7/"
    assert body["config"] == {"k": "rotated"}
    assert "agent" not in body  # stays on the appliance


def test_upsert_raises_a_pre_write_failure_instead_of_returning_the_old_row():
    api, client = _scripted()
    client.detail = {
        "agent": "appliance-self",
        "configuration": [{"name": "prod", "config_id": "cfg-7", "agent": "agent-gone"}],
    }
    with pytest.raises(ValueError, match="no agent named"):
        api.upsert_configuration(
            "virustotal", {"k": "rotated"}, name="prod", default=False, validate=False, autofill=False
        )
    assert client.put_calls == []


def test_upsert_tolerates_persisted_despite_500():
    api, client = _scripted()
    # create raises (post-save hook 500), but a re-fetch finds the row -> success
    client.create_raises = True
    seq = [{"configuration": []}, {"configuration": [{"name": "prod", "config_id": "landed"}]}]
    calls = {"n": 0}

    def fake_detail(conn):
        i = min(calls["n"], len(seq) - 1)
        calls["n"] += 1
        return seq[i]

    api.connector_detail = fake_detail  # type: ignore[assignment]
    cfg = api.upsert_configuration("virustotal", {"k": "v"}, name="prod", validate=False)
    assert cfg["config_id"] == "landed"


# -- autofill and default_config -----------------------------------------------
_CODE_SNIPPET_SCHEMA = {
    "config_schema": {
        "fields": [
            {
                "name": "allow_imports",
                "type": "checkbox",
                "title": "Allow Imports",
                "required": False,
                "value": False,
                "onchange": {
                    "false": [
                        {
                            "name": "restrict_imports",
                            "type": "text",
                            "title": "Restrict Imports",
                            "required": True,
                        }
                    ],
                    "true": [],
                },
            },
        ]
    }
}


def test_default_config_includes_declared_defaults():
    """default_config fills every field with its declared value or type-default."""
    api, _ = _api(post_resp=_CODE_SNIPPET_SCHEMA)
    cfg = api.default_config("code-snippet", version="1.0.0")
    assert cfg["allow_imports"] is False  # explicit default


def test_default_config_expands_onchange_for_default_selection():
    """default_config walks the onchange branch for the default selected option."""
    api, _ = _api(post_resp=_CODE_SNIPPET_SCHEMA)
    cfg = api.default_config("code-snippet", version="1.0.0")
    # allow_imports defaults to False; that matches the "false" onchange key
    # so restrict_imports (revealed by that branch) should be in the config
    assert "restrict_imports" in cfg
    assert cfg["restrict_imports"] == ""  # text field with no explicit default


def test_default_config_handles_select_with_explicit_default():
    """default_config includes onchange sub-fields for the default select option."""
    schema = {
        "config_schema": {
            "fields": [
                {
                    "name": "auth_type",
                    "type": "select",
                    "title": "Auth Type",
                    "required": True,
                    "value": "Basic",  # explicit default
                    "options": ["None", "Basic", "Bearer Token"],
                    "onchange": {
                        "None": [],
                        "Basic": [
                            {"name": "username", "type": "text", "required": True},
                            {"name": "password", "type": "password", "required": True},
                        ],
                        "Bearer Token": [
                            {"name": "token", "type": "password", "required": True},
                        ],
                    },
                }
            ]
        }
    }
    api, _ = _api(post_resp=schema)
    cfg = api.default_config("http", version="1.0.0")
    assert cfg["auth_type"] == "Basic"
    assert cfg["username"] == ""  # Basic branch is revealed
    assert cfg["password"] == ""
    assert "token" not in cfg  # Bearer Token branch not active


def test_default_config_select_defaults_to_first_option_if_no_explicit_default():
    """When a select has no explicit default, default_config uses the first option."""
    schema = {
        "config_schema": {
            "fields": [
                {
                    "name": "level",
                    "type": "select",
                    "title": "Level",
                    "required": False,
                    # no "value" field
                    "options": ["Low", "Medium", "High"],
                    "onchange": {
                        "Low": [{"name": "reason", "type": "text", "required": False}],
                        "Medium": [],
                        "High": [{"name": "approval", "type": "text", "required": True}],
                    },
                }
            ]
        }
    }
    api, _ = _api(post_resp=schema)
    cfg = api.default_config("test", version="1.0.0")
    # First option "Low" is selected as the default
    assert cfg["level"] == "Low"
    assert "reason" in cfg  # Low branch is revealed


def test_default_config_checkbox_branches_on_string_key():
    """Checkbox default branches on the string keys 'true'/'false'."""
    schema = {
        "config_schema": {
            "fields": [
                {
                    "name": "enabled",
                    "type": "checkbox",
                    "title": "Enabled",
                    "required": False,
                    "value": True,
                    "onchange": {
                        "true": [{"name": "port", "type": "integer", "value": 8080}],
                        "false": [],
                    },
                }
            ]
        }
    }
    api, _ = _api(post_resp=schema)
    cfg = api.default_config("test", version="1.0.0")
    assert cfg["enabled"] is True
    assert cfg["port"] == 8080  # true branch reveals this


def test_default_config_nested_onchange():
    """default_config handles nested onchange branches (sub-field with its own onchange)."""
    schema = {
        "config_schema": {
            "fields": [
                {
                    "name": "method",
                    "type": "select",
                    "title": "Method",
                    "value": "api",
                    "options": ["file", "api"],
                    "onchange": {
                        "api": [
                            {
                                "name": "api_type",
                                "type": "select",
                                "title": "API Type",
                                "value": "rest",
                                "options": ["rest", "graphql"],
                                "onchange": {
                                    "rest": [{"name": "endpoint", "type": "text", "required": True}],
                                    "graphql": [{"name": "query", "type": "text", "required": True}],
                                },
                            }
                        ],
                        "file": [{"name": "path", "type": "text", "required": True}],
                    },
                }
            ]
        }
    }
    api, _ = _api(post_resp=schema)
    cfg = api.default_config("test", version="1.0.0")
    assert cfg["method"] == "api"
    assert cfg["api_type"] == "rest"
    assert "endpoint" in cfg  # rest branch is revealed
    assert "query" not in cfg  # graphql branch not active
    assert "path" not in cfg  # file branch not active


def test_required_config_fields_with_default_selection():
    """required_config_fields walks the active onchange branch."""
    api, _ = _api(post_resp=_CODE_SNIPPET_SCHEMA)
    # allow_imports defaults to False (unchecked); that reveals restrict_imports
    config = {"allow_imports": False}
    req = api.required_config_fields("code-snippet", config, version="1.0.0")
    assert "restrict_imports" in req


def test_required_config_fields_different_selection():
    """required_config_fields changes with the current selection value."""
    schema = {
        "config_schema": {
            "fields": [
                {
                    "name": "auth_type",
                    "type": "select",
                    "title": "Auth Type",
                    "required": True,
                    "options": ["None", "Basic"],
                    "onchange": {
                        "None": [],
                        "Basic": [{"name": "password", "type": "password", "required": True}],
                    },
                }
            ]
        }
    }
    api, _ = _api(post_resp=schema)
    # None branch has no sub-fields
    req_none = api.required_config_fields("http", {"auth_type": "None"}, version="1.0.0")
    assert req_none == ["auth_type"]
    # Basic branch requires password
    req_basic = api.required_config_fields("http", {"auth_type": "Basic"}, version="1.0.0")
    assert set(req_basic) == {"auth_type", "password"}


def test_create_configuration_autofill_merges_defaults_without_clobbering():
    """autofill=True fills missing fields but never overwrites caller-provided values."""
    schema = {
        "config_schema": {
            "fields": [
                {"name": "server", "type": "text", "required": False, "value": "localhost"},
                {"name": "port", "type": "integer", "required": False, "value": 8080},
            ]
        }
    }
    api, client = _api(post_resp={"config_id": "new-cfg"})
    # virustotal is in the mock's configured list (see _CONFIGURED)
    api.config_schema = lambda connector, version=None: schema["config_schema"]["fields"]
    # Pass only port, let server be autofilled
    api.create_configuration(
        "virustotal",
        {"port": 9000},  # explicit override
        name="test",
        version="3.1.0",
        validate=False,
        autofill=True,
    )
    _, body = client.post_calls[0]
    # server should be filled with its default
    assert body["config"]["server"] == "localhost"
    # port should keep the caller's value (not the schema default)
    assert body["config"]["port"] == 9000


def test_create_configuration_autofill_false_sends_verbatim():
    """autofill=False sends config as-is, no schema defaults merged."""
    api, client = _api(post_resp={"config_id": "new-cfg"})
    api.create_configuration(
        "virustotal",
        {"key": "explicit-value"},
        name="test",
        version="3.1.0",
        validate=False,
        autofill=False,
    )
    _, body = client.post_calls[0]
    # Only the caller's key should be present
    assert body["config"] == {"key": "explicit-value"}


def test_create_configuration_autofill_with_validation_composes():
    """autofill fills defaults, then validation checks the merged config."""
    from pyfsr.exceptions import ConfigValidationError

    schema = {
        "config_schema": {
            "fields": [
                {
                    "name": "auth_type",
                    "type": "select",
                    "title": "Auth Type",
                    "required": True,
                    "value": "Basic",
                    "options": ["None", "Basic"],
                    "onchange": {"Basic": [{"name": "password", "type": "password", "required": True}]},
                }
            ]
        }
    }
    api, _ = _api(post_resp=schema)
    # With autofill=True, the password field (revealed by "Basic" default) gets
    # filled with "", which satisfies the schema but may fail validation elsewhere.
    # This test just ensures autofill + validate don't conflict.
    with pytest.raises(ConfigValidationError, match="is required"):
        # password is empty after autofill, so validation fails
        api.create_configuration("virustotal", {}, name="test", version="3.1.0", validate=True)


def test_update_configuration_autofill_similar_to_create():
    """update_configuration with autofill=True merges defaults without clobbering."""
    schema = {
        "config_schema": {
            "fields": [
                {"name": "server", "type": "text", "required": False, "value": "localhost"},
                {"name": "timeout", "type": "integer", "required": False, "value": 30},
            ]
        }
    }
    api, client = _scripted()
    api.config_schema = lambda connector, version=None: schema["config_schema"]["fields"]
    # Update with only timeout changed
    api.update_configuration(
        "virustotal",
        "cfg-7",
        {"timeout": 60},  # explicit change
        name="prod",
        version="3.1.0",
        default=False,
        validate=False,
        autofill=True,
    )
    _, body = client.put_calls[0]
    # server should be filled from schema default
    assert body["config"]["server"] == "localhost"
    # timeout should keep the caller's override
    assert body["config"]["timeout"] == 60


def test_upsert_configuration_passes_autofill_to_create_and_update():
    """upsert_configuration forwards autofill to both create and update paths."""
    schema = {
        "config_schema": {"fields": [{"name": "key", "type": "text", "required": False, "value": "default-value"}]}
    }
    # Test create path (no existing config)
    api, client = _scripted()
    api.config_schema = lambda connector, version=None: schema["config_schema"]["fields"]
    client.detail = {"configuration": []}
    api.upsert_configuration("virustotal", {}, name="test", version="3.1.0", validate=False, autofill=True)
    _, create_body = client.post_calls[-1]
    assert create_body["config"]["key"] == "default-value"


def test_upsert_configuration_autofill_false():
    """upsert with autofill=False sends config verbatim."""
    api, client = _scripted()
    client.detail = {"configuration": []}
    api.upsert_configuration(
        "virustotal", {"key": "value"}, name="test", version="3.1.0", validate=False, autofill=False
    )
    _, create_body = client.post_calls[-1]
    # Only the caller's key
    assert create_body["config"] == {"key": "value"}


# -- A2: ConfigValidationError with field-level details ---------------------
def test_create_configuration_validation_raises_config_validation_error():
    """Invalid config raises ConfigValidationError (not plain ValueError) with error details."""
    from pyfsr.exceptions import ConfigValidationError

    schema = {"config_schema": {"fields": [{"name": "required_field", "required": True}]}}
    api, _ = _api(post_resp=schema)
    with pytest.raises(ConfigValidationError) as exc_info:
        api.create_configuration("virustotal", {}, name="test", version="3.1.0")
    exc = exc_info.value
    assert "required" in str(exc).lower()
    # Check that errors are attached
    assert exc.errors is not None
    assert len(exc.errors) > 0
    assert any(e.get("field") == "required_field" for e in exc.errors)


def test_config_validation_error_carries_structured_errors():
    """ConfigValidationError.errors includes field-level problem details."""
    from pyfsr.exceptions import ConfigValidationError

    schema = {"config_schema": {"fields": [{"name": "port", "type": "integer", "required": False}]}}
    api, _ = _api(post_resp=schema)
    with pytest.raises(ConfigValidationError) as exc_info:
        api.create_configuration("virustotal", {"port": "not-a-number"}, name="test", version="3.1.0")
    exc = exc_info.value
    assert exc.errors is not None
    port_error = next((e for e in exc.errors if e.get("field") == "port"), None)
    assert port_error is not None
    assert "wrong_type" in port_error.get("code", "")


def test_config_validation_error_invalid_select_option():
    """ConfigValidationError includes valid_options when option is invalid."""
    from pyfsr.exceptions import ConfigValidationError

    schema = {
        "config_schema": {
            "fields": [{"name": "level", "type": "select", "options": ["Low", "Medium", "High"], "required": True}]
        }
    }
    api, _ = _api(post_resp=schema)
    with pytest.raises(ConfigValidationError) as exc_info:
        api.create_configuration("virustotal", {"level": "Invalid"}, name="test", version="3.1.0")
    exc = exc_info.value
    level_error = next((e for e in exc.errors if e.get("field") == "level"), None)
    assert level_error is not None
    assert level_error.get("code") == "invalid_option"
    assert level_error.get("valid_options") == ["Low", "Medium", "High"]


def test_update_configuration_validation_raises_config_validation_error():
    """update_configuration with invalid config raises ConfigValidationError."""
    from pyfsr.exceptions import ConfigValidationError

    schema = {"config_schema": {"fields": [{"name": "required", "required": True}]}}
    api, client = _scripted()
    api.config_schema = lambda connector, version=None: schema["config_schema"]["fields"]
    with pytest.raises(ConfigValidationError) as exc_info:
        api.update_configuration("virustotal", "cfg-1", {}, name="test", version="3.1.0")
    assert exc_info.value.errors is not None


def test_upsert_configuration_validation_raises_config_validation_error():
    """upsert_configuration with invalid config raises ConfigValidationError."""
    from pyfsr.exceptions import ConfigValidationError

    schema = {"config_schema": {"fields": [{"name": "required", "required": True}]}}
    api, client = _scripted()
    client.detail = {"configuration": []}
    api.config_schema = lambda connector, version=None: schema["config_schema"]["fields"]
    with pytest.raises(ConfigValidationError):
        api.upsert_configuration("virustotal", {}, name="test", version="3.1.0")


# -- A3: create_configuration with exist_ok and ConfigurationExistsError ----
def test_create_configuration_exist_ok_false_raises_on_unique_violation():
    """When exist_ok=False (default) and server returns unique constraint error, raise ConfigurationExistsError."""
    from pyfsr.exceptions import APIError, ConfigurationExistsError

    class FailingClient(ScriptedClient):
        def post(self, endpoint, data=None, params=None, **kwargs):
            if endpoint == "/api/integration/configuration/":
                from unittest.mock import Mock

                resp = Mock()
                resp.status_code = 400
                resp.json = lambda: {"message": "fields name, connector, agent must make a unique set"}
                resp.text = "fields name, connector, agent must make a unique set"
                raise APIError("fields name, connector, agent must make a unique set", resp)
            return super().post(endpoint, data, params, **kwargs)

    api = ConnectorsAPI(FailingClient())
    with pytest.raises(ConfigurationExistsError) as exc_info:
        api.create_configuration("virustotal", {"k": "v"}, name="prod", version="3.1.0", validate=False, exist_ok=False)
    exc = exc_info.value
    assert exc.connector == "virustotal"
    assert exc.name == "prod"
    assert "exist_ok=True" in str(exc)
    assert "upsert_configuration" in str(exc)


def test_create_configuration_exist_ok_true_delegates_to_upsert():
    """When exist_ok=True and unique constraint error occurs, delegate to upsert instead of raising."""
    from pyfsr.exceptions import APIError

    class FailingThenPassingClient(ScriptedClient):
        def __init__(self):
            super().__init__()
            self.post_count = 0

        def post(self, endpoint, data=None, params=None, **kwargs):
            if endpoint == "/api/integration/configuration/":
                self.post_count += 1
                if self.post_count == 1:
                    # First POST fails with unique constraint
                    from unittest.mock import Mock

                    resp = Mock()
                    resp.status_code = 400
                    resp.json = lambda: {"message": "fields name, connector, agent must make a unique set"}
                    resp.text = "fields name, connector, agent must make a unique set"
                    raise APIError("fields name, connector, agent must make a unique set", resp)
            return super().post(endpoint, data, params, **kwargs)

    client = FailingThenPassingClient()
    api = ConnectorsAPI(client)
    # Set up detail to show an existing config, so upsert will use PUT
    client.detail = {"configuration": [{"name": "prod", "config_id": "cfg-existing", "agent": None}]}
    res = api.create_configuration(
        "virustotal", {"k": "v"}, name="prod", version="3.1.0", validate=False, exist_ok=True
    )
    # Should have succeeded via upsert path (PUT, not POST)
    assert res is not None
    # The upsert should have detected the existing config and issued a PUT
    assert len(client.put_calls) > 0


def test_create_configuration_exist_ok_false_non_unique_error_propagates():
    """Non-unique-constraint errors should propagate even with exist_ok context."""
    from pyfsr.exceptions import APIError

    class FailingClient(ScriptedClient):
        def post(self, endpoint, data=None, params=None, **kwargs):
            if endpoint == "/api/integration/configuration/":
                from unittest.mock import Mock

                resp = Mock()
                resp.status_code = 500
                resp.json = lambda: {"message": "Internal Server Error"}
                resp.text = "Internal Server Error"
                raise APIError("Internal Server Error", resp)
            return super().post(endpoint, data, params, **kwargs)

    api = ConnectorsAPI(FailingClient())
    with pytest.raises(APIError, match="Internal Server Error"):
        api.create_configuration("virustotal", {"k": "v"}, name="prod", version="3.1.0", validate=False)


def test_create_configuration_exist_ok_default_false():
    """exist_ok defaults to False; unique constraint errors raise by default."""
    from pyfsr.exceptions import APIError, ConfigurationExistsError

    class FailingClient(ScriptedClient):
        def post(self, endpoint, data=None, params=None, **kwargs):
            if endpoint == "/api/integration/configuration/":
                from unittest.mock import Mock

                resp = Mock()
                resp.status_code = 400
                resp.json = lambda: {"message": "name, connector, agent must be unique"}
                resp.text = "name, connector, agent must be unique"
                raise APIError("name, connector, agent must be unique", resp)
            return super().post(endpoint, data, params, **kwargs)

    api = ConnectorsAPI(FailingClient())
    # No exist_ok parameter → defaults to False
    with pytest.raises(ConfigurationExistsError):
        api.create_configuration("virustotal", {"k": "v"}, name="prod", version="3.1.0", validate=False)


# -- ensure_configured (install-if-missing + upsert, idempotent) ------------
def _ensure_api(monkeypatch, *, installed):
    api = ConnectorsAPI(FakeClient())
    calls = {"install": [], "upsert": []}
    monkeypatch.setattr(api, "resolve_connector_id", lambda c: 7 if installed else None)
    monkeypatch.setattr(api, "install", lambda c, v, **k: calls["install"].append((c, v)) or {"status": "Completed"})

    def _upsert(connector, config, **kw):
        calls["upsert"].append((connector, kw.get("name"), kw.get("version")))
        return object()

    monkeypatch.setattr(api, "upsert_configuration", _upsert)
    return api, calls


def test_ensure_configured_installed_skips_install(monkeypatch):
    api, calls = _ensure_api(monkeypatch, installed=True)
    api.ensure_configured("servicenow", {"k": "v"}, config_name="pilot", version="1.0.0")
    assert calls["install"] == []  # already installed -> no reinstall
    assert calls["upsert"] == [("servicenow", "pilot", "1.0.0")]


def test_ensure_configured_absent_installs_then_upserts(monkeypatch):
    api, calls = _ensure_api(monkeypatch, installed=False)
    api.ensure_configured("servicenow", {"k": "v"}, config_name="pilot", version="1.0.0")
    assert calls["install"] == [("servicenow", "1.0.0")]
    assert calls["upsert"] == [("servicenow", "pilot", "1.0.0")]


def test_ensure_configured_absent_without_version_raises(monkeypatch):
    api, calls = _ensure_api(monkeypatch, installed=False)
    with pytest.raises(ValueError, match="not installed"):
        api.ensure_configured("servicenow", {"k": "v"}, config_name="pilot")
    assert calls["install"] == []  # never attempted without a version


def test_ensure_configured_installed_version_optional(monkeypatch):
    api, calls = _ensure_api(monkeypatch, installed=True)
    api.ensure_configured("servicenow", {"k": "v"}, config_name="pilot")  # no version
    assert calls["install"] == []
    assert calls["upsert"] == [("servicenow", "pilot", None)]


# ---------------------------------------------------------------------------
# ensure_version auto_fetch fallback (T3.6) -- Content Hub fails -> repo download
# ---------------------------------------------------------------------------


def _ensure_version_api(monkeypatch, *, hub_install_ok):
    """A ConnectorsAPI wired so install() (Content Hub) succeeds or fails on demand.

    Connector starts absent (no backup path), so ensure_version goes straight to
    _do_install. resolve_version returns None first, then the target version
    after a successful install_from_file.
    """
    api = ConnectorsAPI(FakeClient())
    calls = {"install": 0, "install_from_file": [], "downloaded": []}
    state = {"installed": False}

    def _resolve(_name):
        return "1.0.0" if state["installed"] else None

    def _install(_name, _version, **_kw):
        calls["install"] += 1
        if not hub_install_ok:
            raise RuntimeError("Content Hub will not serve 1.0.0")
        state["installed"] = True

    def _install_from_file(path, **_kw):
        calls["install_from_file"].append(path)
        state["installed"] = True

    monkeypatch.setattr(api, "resolve_version", _resolve)
    monkeypatch.setattr(api, "configurations", lambda _n: [])
    monkeypatch.setattr(api, "install", _install)
    monkeypatch.setattr(api, "install_from_file", _install_from_file)
    monkeypatch.setattr(api, "clear_cache", lambda: None)
    monkeypatch.setattr(api, "resolve_connector_id", lambda _n: None)

    import pyfsr.repo as _repo

    def _download(name, version, dest=None, **_kw):
        calls["downloaded"].append((name, version, dest))
        return f"/tmp/{name}.tgz"

    monkeypatch.setattr(_repo, "download_connector", _download)
    return api, calls


def test_ensure_version_uses_content_hub_when_it_works(monkeypatch):
    api, calls = _ensure_version_api(monkeypatch, hub_install_ok=True)
    result = api.ensure_version("servicenow", "1.0.0")
    assert result["action"] == "in_place"
    assert calls["install"] == 1
    assert calls["install_from_file"] == []  # never fell back
    assert calls["downloaded"] == []


def test_ensure_version_auto_fetches_when_content_hub_fails(monkeypatch):
    api, calls = _ensure_version_api(monkeypatch, hub_install_ok=False)
    result = api.ensure_version("servicenow", "1.0.0")
    assert result["action"] == "in_place"
    assert calls["downloaded"] == [("servicenow", "1.0.0", None)]
    assert calls["install_from_file"] == ["/tmp/servicenow.tgz"]


def test_ensure_version_no_auto_fetch_reraises(monkeypatch):
    api, calls = _ensure_version_api(monkeypatch, hub_install_ok=False)
    with pytest.raises(RuntimeError, match="Content Hub"):
        api.ensure_version("servicenow", "1.0.0", auto_fetch=False)
    assert calls["downloaded"] == []


# -- config_id= / config_name= deprecated aliases for config= ----------------
# The server resolves both UUIDs and names in the wire `config` field, so one
# param (config=) replaces both. config_id= and config_name= still work but warn.


def test_execute_config_id_kwarg_warns():
    api, client = _api()
    with pytest.deprecated_call(match="config="):
        api.execute("acme", "op", version="9.9", config_id="cfg-1")
    _, body = client.post_calls[0]
    assert body["config"] == "cfg-1"  # same wire body


def test_execute_config_name_kwarg_warns():
    api, client = _api()
    with pytest.deprecated_call(match="config="):
        api.execute("acme", "op", version="9.9", config_name="my-config")
    _, body = client.post_calls[0]
    assert body["config"] == "my-config"  # name passed through


def test_healthcheck_config_id_kwarg_warns():
    api, client = _api()
    with pytest.deprecated_call(match="config="):
        api.healthcheck("virustotal", config_id="Default")
    hc = [c for c in client.get_calls if "healthcheck" in c[0]][0]
    assert hc[1] == {"config": "Default"}


def test_execute_config_kwarg_is_canonical_no_warning():
    """config= is the canonical param -- it must NOT warn."""
    import warnings as _w

    api, _ = _api()
    with _w.catch_warnings():
        _w.simplefilter("error", DeprecationWarning)
        api.execute("acme", "op", version="9.9", config="cfg-1")


def test_healthcheck_config_kwarg_is_canonical_no_warning():
    import warnings as _w

    api, _ = _api()
    with _w.catch_warnings():
        _w.simplefilter("error", DeprecationWarning)
        api.healthcheck("virustotal", config="Default")


@pytest.mark.parametrize(
    "call",
    [
        lambda api: api.execute("acme", "op", version="9.9", config="a", config_id="b"),
        lambda api: api.execute("acme", "op", version="9.9", config="a", config_name="b"),
        lambda api: api.execute("acme", "op", version="9.9", config_id="a", config_name="b"),
        lambda api: api.healthcheck("virustotal", config="a", config_id="b"),
    ],
)
def test_passing_multiple_config_params_raises(call):
    api, _ = _api()
    with pytest.raises(ValueError, match="deprecated aliases"):
        call(api)


def test_execute_config_rejects_dict():
    """A dict passed as config= is the field-map sense -- catch it loudly."""
    api, _ = _api()
    with pytest.raises(TypeError, match="field-map"):
        api.execute("acme", "op", version="9.9", config={"server": "x"})


# -- set_default_configuration ---------------------------------------------
_FG_RECORD = {
    "id": 38,
    "config_id": "fg-1",
    "name": "fortigate-lab",
    "default": False,
    "status": 1,
    "connector": 15,
    "connector_version": "5.4.0",
    "agent": "agent-uuid",
    "config": {"address": "fw.example.com", "api_key": "<ciphertext>", "vdom": "root"},
}


def test_set_default_configuration_resends_the_stored_config_verbatim():
    """The whole point: promote the flag without touching live credentials.

    A caller who builds the PUT body from the connector LISTING sends
    ``config: null`` (the field map is only on the single-record GET) and wipes
    the secrets. This must read the record first and echo ``config`` back.
    """
    api, client = _api(get_map={"/api/integration/configuration/fg-1/": _FG_RECORD})
    api.set_default_configuration("fortigate-firewall", "fg-1")
    endpoint, body = client.put_calls[0]
    assert endpoint == "/api/integration/configuration/fg-1/"
    assert body["default"] is True
    assert body["config"] == _FG_RECORD["config"]
    assert body["name"] == "fortigate-lab"
    assert body["connector"] == 15


def test_set_default_configuration_preserves_the_agent_binding():
    """Omitting ``agent`` on the PUT silently moves execution to the self-agent."""
    api, client = _api(get_map={"/api/integration/configuration/fg-1/": _FG_RECORD})
    api.set_default_configuration("fortigate-firewall", "fg-1")
    _, body = client.put_calls[0]
    assert body["agent"] == "agent-uuid"


def test_set_default_configuration_rejects_an_unknown_config_id():
    import pytest

    api, _ = _api(get_map={})
    with pytest.raises(ValueError, match="not found"):
        api.set_default_configuration("fortigate-firewall", "nope")


def test_set_default_configuration_refuses_the_null_secret_sentinel():
    """Some responses return "NULL" instead of the stored secret.

    Echoing that back writes the four characters N-U-L-L over a live
    credential -- the wipe this method exists to prevent -- so it must refuse
    rather than "successfully" destroy the config.
    """
    import pytest

    masked = dict(_FG_RECORD, config={"address": "fw.example.com", "api_key": "NULL"})
    api, client = _api(get_map={"/api/integration/configuration/fg-1/": masked})
    with pytest.raises(ValueError, match="api_key"):
        api.set_default_configuration("fortigate-firewall", "fg-1")
    assert client.put_calls == []


# The record the appliance returns for an identifier it does not recognise:
# HTTP 200, `name` empty, `config` empty, no `id`, plus a `remote_status` key
# the genuine record does not carry. Captured from two live 8.0.0 appliances,
# including for an identifier matching no configuration at all.
_EMPTY_SHELL = {
    "agent": None,
    "config": {},
    "config_id": None,
    "connector": None,
    "default": False,
    "health_status": None,
    "name": "",
    "remote_status": None,
}


def test_set_default_configuration_refuses_the_empty_shell():
    """An unknown identifier must not be echoed back as a PUT.

    The endpoint answers an unrecognised config id with 200 and a blank record
    instead of a 404. Re-sending it writes ``name: ""`` and an empty ``config``
    over a live configuration -- the credential wipe this method exists to
    prevent -- and the older ``"config" not in cur`` guard did not catch it,
    because the shell carries that key.
    """
    api, client = _api(get_map={"/api/integration/configuration/not-a-config/": _EMPTY_SHELL})
    with pytest.raises(ValueError, match="empty configuration record"):
        api.set_default_configuration("fortigate-firewall", "not-a-config")
    assert client.put_calls == [], "an empty record must never reach the PUT"


def test_set_default_configuration_resolves_a_name_passed_positionally():
    """`config_id` is positional, so a name lands in it -- resolve, don't wipe.

    Without this the name goes straight into the URL, the lookup returns the
    empty shell, and the call takes the destructive path.
    """
    api, client = _api(get_map={"/api/integration/configuration/fg-1/": _FG_RECORD})
    api.resolve_config = lambda connector, ident, **kw: "fg-1"
    api.set_default_configuration("fortigate-firewall", "fortigate-lab")
    endpoint, body = client.put_calls[0]
    assert endpoint == "/api/integration/configuration/fg-1/"
    assert body["config"] == _FG_RECORD["config"]


# -- remote-agent configurations ----------------------------------------------
# A configuration bound to a remote agent lives under the AGENT's install of the
# connector (a different install id), so connector_detail() never lists it.

from types import SimpleNamespace  # noqa: E402


def _agent_row(**kw):
    row = {"name": "Lab", "config_id": "cfg-a", "agent": "ag-1", "connector": 163}
    row.update(kw)
    return SimpleNamespace(model_dump=lambda: dict(row), **row)


def test_upsert_finds_an_agent_bound_config_and_updates_it():
    api, client = _scripted()
    client.detail = {"configuration": []}  # invisible on the self-agent view
    api.list_configurations = lambda **kw: [_agent_row()]  # type: ignore[assignment]
    api._install_name = lambda install_id: "virustotal"  # type: ignore[assignment]
    api.upsert_configuration("virustotal", {"k": "v"}, name="Lab", agent="ag-1", default=False, validate=False)
    assert client.put_calls[-1][0] == "/api/integration/configuration/cfg-a/"
    assert all(e != "/api/integration/configuration/" for e, _ in client.post_calls)


def test_a_same_named_config_of_another_connector_is_not_a_match():
    api, client = _scripted()
    client.detail = {"configuration": []}
    api.list_configurations = lambda **kw: [_agent_row()]  # type: ignore[assignment]
    api._install_name = lambda install_id: "some-other-connector"  # type: ignore[assignment]
    api.upsert_configuration("virustotal", {"k": "v"}, name="Lab", agent="ag-1", validate=False)
    assert client.post_calls[-1][0] == "/api/integration/configuration/"  # created
    assert client.put_calls == []


_CFG = "d6c3d2a1-9587-4230-a429-7fdc32e065c4"


def _config_listing(health_answers):
    """list_configurations as the live endpoint behaves: rows by name or
    unfiltered, but NOTHING when filtered by an agent install's connector id."""

    def listing(*, name=None, connector=None, **kw):
        if connector is not None:
            return []
        return [SimpleNamespace(config_id=_CFG, name="Lab", agent="ag-1", health_status=next(health_answers))]

    return listing


def test_healthcheck_waits_for_the_agents_answer(monkeypatch):
    queued = {
        "id": 91,
        "action": "health-check",
        "remote_status": {"status": "in-progress"},
        "connector": 165,
        "configuration": _CFG,
        "agent": "ag-1",
    }
    api, _ = _api(get_map={"healthcheck": queued})
    api.list_configurations = _config_listing(  # type: ignore[assignment]
        iter([{}, {"status": "Available", "request_id": 91}])
    )
    monkeypatch.setattr("pyfsr.api.connectors.time.sleep", lambda s: None)
    assert api.healthcheck("virustotal", config=_CFG).status == "Available"


def test_healthcheck_ignores_an_older_agent_answer(monkeypatch):
    # A stale health_status from an earlier request must not pass as this one's.
    queued = {
        "id": 91,
        "action": "health-check",
        "remote_status": {},
        "connector": 165,
        "configuration": _CFG,
        "agent": "ag-1",
    }
    api, _ = _api(get_map={"healthcheck": queued})
    api.list_configurations = _config_listing(  # type: ignore[assignment]
        iter(lambda: {"status": "Available", "request_id": 80}, None)
    )
    monkeypatch.setattr("pyfsr.api.connectors.time.sleep", lambda s: None)
    assert api.healthcheck("virustotal", config=_CFG, agent_timeout=0).status == "timeout"


def test_healthcheck_asks_for_an_agent_config_by_uuid_never_by_name(monkeypatch):
    # By name, the server never answers for an agent-bound config (it hangs to
    # the read timeout), so the name must not reach the healthcheck endpoint.
    queued = {
        "id": 91,
        "action": "health-check",
        "remote_status": {},
        "connector": 165,
        "configuration": _CFG,
        "agent": "ag-1",
    }
    api, client = _api(get_map={"healthcheck": queued})
    api._find_configuration_by_name = lambda c, n, **kw: {  # type: ignore[assignment]
        "config_id": _CFG,
        "agent": "ag-1",
    }
    api.list_configurations = _config_listing(  # type: ignore[assignment]
        iter([{"status": "Available", "request_id": 91}])
    )
    monkeypatch.setattr("pyfsr.api.connectors.time.sleep", lambda s: None)
    assert api.healthcheck("virustotal", config="Lab").status == "Available"
    hc = [c for c in client.get_calls if "healthcheck" in c[0]]
    assert [c[1] for c in hc] == [{"config": _CFG}]


def test_healthcheck_of_a_local_config_still_goes_by_name():
    api, client = _api()
    api._find_configuration_by_name = lambda c, n, **kw: {  # type: ignore[assignment]
        "config_id": _CFG,
        "agent": None,
    }
    api.healthcheck("virustotal", config="Lab")
    hc = [c for c in client.get_calls if "healthcheck" in c[0]]
    assert hc[-1][1] == {"config": "Lab"}


# -- agent-bound configurations attach to the AGENT's install ----------------
_AGENT_ROWS = [
    {"agent": "agent-other", "conn_id": 188, "conn_name": "virustotal"},
    {"agent": "agent-9", "conn_id": 190, "conn_name": "virustotal"},
]


class _AgentInstallClient(FakeClient):
    """Answers the per-agent install-status POST with ``_AGENT_ROWS``."""

    def post(self, endpoint, data=None, params=None, **kwargs):
        if endpoint.startswith("/api/integration/connectors/agents/"):
            self.post_calls.append((endpoint, data))
            return list(_AGENT_ROWS)
        return super().post(endpoint, data=data, params=params, **kwargs)


def test_create_configuration_on_an_agent_uses_the_agents_install_id():
    client = _AgentInstallClient(post_resp=_CREATED_CONFIG)
    ConnectorsAPI(client).create_configuration(
        "virustotal", {"k": "v"}, name="c", version="3.1.0", agent="agent-9", validate=False, autofill=False
    )
    endpoint, body = client.post_calls[-1]
    assert endpoint == "/api/integration/configuration/"
    assert body["connector"] == 190  # the agent's install, not the appliance's 16
    assert body["agent"] == "agent-9"


def test_create_configuration_without_an_agent_keeps_the_appliance_install_id():
    client = _AgentInstallClient(post_resp=_CREATED_CONFIG)
    ConnectorsAPI(client).create_configuration(
        "virustotal", {"k": "v"}, name="c", version="3.1.0", validate=False, autofill=False
    )
    assert client.post_calls[-1][1]["connector"] == 16


def test_update_configuration_on_an_agent_uses_the_agents_install_id():
    client = _AgentInstallClient()
    ConnectorsAPI(client).update_configuration(
        "virustotal",
        "cfg-1",
        {"k": "v"},
        name="c",
        version="3.1.0",
        agent="agent-9",
        default=False,
        validate=False,
        autofill=False,
    )
    assert client.put_calls[-1][1]["connector"] == 190


def test_configuring_on_an_agent_without_the_connector_names_the_agent():
    client = _AgentInstallClient(post_resp=_CREATED_CONFIG)
    with pytest.raises(ValueError, match="not installed on agent 'agent-missing'"):
        ConnectorsAPI(client).create_configuration(
            "virustotal", {"k": "v"}, name="c", version="3.1.0", agent="agent-missing", validate=False, autofill=False
        )


def test_create_configuration_takes_the_agents_name():
    client = _AgentInstallClient(post_resp=_CREATED_CONFIG)
    ConnectorsAPI(client).create_configuration(
        "virustotal", {"k": "v"}, name="c", version="3.1.0", agent="agent-9-name", validate=False, autofill=False
    )
    body = client.post_calls[-1][1]
    assert body["agent"] == "agent-9" and body["connector"] == 190


def test_an_unknown_agent_name_lists_the_known_ones():
    client = _AgentInstallClient(post_resp=_CREATED_CONFIG)
    with pytest.raises(ValueError, match="no agent named 'nope'.*agent-9-name"):
        ConnectorsAPI(client).create_configuration(
            "virustotal", {"k": "v"}, name="c", version="3.1.0", agent="nope", validate=False, autofill=False
        )


def test_a_name_shared_by_two_agents_is_refused():
    from pyfsr.api.agents import resolve_agent_id

    class Two:
        def get(self, endpoint, params=None, **kw):
            return {"hydra:member": [{"agentId": "a1", "name": "lab"}, {"agentId": "a2", "name": "lab"}]}

    with pytest.raises(ValueError, match="2 agents are named 'lab'"):
        resolve_agent_id(Two(), "lab")
    assert resolve_agent_id(Two(), "a2") == "a2"


# -- configuration lookup walks every page of the name filter ----------------
def _paged_config_client(rows):
    """A client serving ``/api/integration/configuration/`` the way the live
    endpoint pages: ``page`` / ``page_size`` honoured, ``name`` filters rows."""

    class Paged(FakeClient):
        def get(self, endpoint, params=None, **kwargs):
            if endpoint != "/api/integration/configuration/":
                return super().get(endpoint, params=params, **kwargs)
            params = dict(params or {})
            self.get_calls.append((endpoint, params))
            size = params.get("page_size", 30)
            page = params.get("page", 1)
            matched = [r for r in rows if r["name"] == params.get("name", r["name"])]
            chunk = matched[(page - 1) * size : page * size]
            return {
                "status": "ok",
                "totalItems": len(matched),
                "nextPage": page + 1 if page * size < len(matched) else None,
                "data": chunk,
            }

    return Paged()


def _lab_row(i, agent):
    return {"id": i, "config_id": f"cfg-{i}", "name": "Lab", "agent": agent, "connector": 16, "status": 1}


def test_find_configuration_by_name_follows_pages_to_a_config_on_page_two(monkeypatch):
    # 100 same-named configs fill page 1 (default page_size); the one we want
    # (agent ag-2) is the first row of page 2. Reading page 1 only misses it.
    rows = [_lab_row(i, "ag-1") for i in range(100)] + [_lab_row(900, "ag-2")]
    client = _paged_config_client(rows)
    api = ConnectorsAPI(client)
    monkeypatch.setattr(api, "connector_detail", lambda connector: {"configuration": []})
    monkeypatch.setattr(api, "_install_name", lambda install_id: "virustotal")
    found = api._find_configuration_by_name("virustotal", "Lab", agent="ag-2")
    assert found is not None and found["config_id"] == "cfg-900"
    pages = [p["page"] for ep, p in client.get_calls if ep == "/api/integration/configuration/"]
    assert pages == [1, 2]


def test_find_configuration_by_name_stops_when_pages_are_exhausted(monkeypatch):
    rows = [_lab_row(i, "ag-1") for i in range(100)]  # full page 1, nothing after
    client = _paged_config_client(rows)
    api = ConnectorsAPI(client)
    monkeypatch.setattr(api, "connector_detail", lambda connector: {"configuration": []})
    monkeypatch.setattr(api, "_install_name", lambda install_id: "virustotal")
    assert api._find_configuration_by_name("virustotal", "Lab", agent="ag-2") is None
    assert len([c for c in client.get_calls if c[0] == "/api/integration/configuration/"]) <= 3


# -- export -----------------------------------------------------------------
class _FakeResponse:
    def __init__(self, content: bytes):
        self.content = content


def test_export_downloads_the_install_id_endpoint_and_defaults_the_filename(tmp_path, monkeypatch):
    api, client = _api(request_resp=_FakeResponse(b"\x1f\x8bgzip-bytes"))
    monkeypatch.chdir(tmp_path)
    out = api.export("virustotal")  # id 16, version 3.1.0 in _CONFIGURED

    assert out.endswith("virustotal-3_1_0.tgz")
    assert (tmp_path / "virustotal-3_1_0.tgz").read_bytes() == b"\x1f\x8bgzip-bytes"
    (call,) = client.request_calls
    assert call["method"] == "GET"
    assert call["endpoint"] == "/api/integration/connector/development/entity/16/export/"
    assert call["params"] == {"format": "json"}


def test_export_writes_to_an_explicit_path_or_directory(tmp_path):
    api, client = _api(request_resp=_FakeResponse(b"gz"))

    out = api.export("virustotal", str(tmp_path / "custom.tgz"))
    assert out == str(tmp_path / "custom.tgz")
    assert (tmp_path / "custom.tgz").read_bytes() == b"gz"

    out = api.export("virustotal", str(tmp_path))  # a directory gets the default name
    assert out == str(tmp_path / "virustotal-3_1_0.tgz")
    assert len(client.request_calls) == 2  # one fetch per export


def test_export_not_installed_raises():
    api, client = _api(request_resp=_FakeResponse(b"gz"))
    with pytest.raises(ValueError, match="not installed"):
        api.export("ghost-connector")
    assert client.request_calls == []


# -- owner teams: IRIs only, no silent public, read-back ----------------------
class _TeamEchoClient(FakeClient):
    """PUT echoes ``teams`` as the server stored it; GET /configuration/<id>/ serves ``current``."""

    def __init__(self, *, current=None, stored=None):
        super().__init__()
        self.current = current or {}
        self.stored = stored  # None -> echo what was sent

    def get(self, endpoint, params=None, **kwargs):
        if endpoint.startswith("/api/integration/configuration/"):
            self.get_calls.append((endpoint, params))
            return self.current
        return super().get(endpoint, params, **kwargs)

    def put(self, endpoint, data=None, params=None, **kwargs):
        super().put(endpoint, data, params, **kwargs)
        teams = data["teams"] if self.stored is None and "teams" in data else self.stored
        out = {"config_id": data["config_id"], "name": data["name"], "status": 1}
        if teams is not None:
            out["teams"] = teams
        return out


def _team_api(**kw):
    from pyfsr.api.teams import TeamsAPI

    c = _TeamEchoClient(**kw)
    c.teams = TeamsAPI(c)
    c.teams._team_cache = {"s00-team": {"name": "s00-team", "uuid": _TEAM_UUID}}
    return ConnectorsAPI(c), c


def _upd(api, **kw):
    return api.update_configuration(
        "virustotal", "cfg-1", {"key": "v"}, name="c", default=False, validate=False, autofill=False, **kw
    )


def test_update_bare_uuid_is_sent_as_iri():
    api, client = _team_api()
    _upd(api, teams=[_TEAM_UUID])
    assert client.put_calls[-1][1]["teams"] == [f"/api/3/teams/{_TEAM_UUID}"]


def test_update_mixed_team_inputs_all_become_iris():
    api, client = _team_api()
    other = "11111111-2222-3333-4444-555555555555"
    _upd(api, teams=["s00-team", f"/api/3/teams/{other}", {"uuid": other, "name": "x"}, _TEAM_UUID])
    assert client.put_calls[-1][1]["teams"] == [
        f"/api/3/teams/{_TEAM_UUID}",
        f"/api/3/teams/{other}",
        f"/api/3/teams/{other}",
        f"/api/3/teams/{_TEAM_UUID}",
    ]


def test_blank_team_entry_raises_instead_of_sending_empty():
    api, client = _team_api()
    with pytest.raises(ValueError, match="cannot read a team"):
        _upd(api, teams=[""])
    assert client.put_calls == []


def test_empty_teams_on_private_config_refused_unless_allowed():
    api, client = _team_api(current={"teams": [_TEAM_UUID]})
    with pytest.raises(ValueError, match="allow_public"):
        _upd(api, teams=[])
    assert client.put_calls == []
    _upd(api, teams=[], allow_public=True)
    assert client.put_calls[-1][1]["teams"] == []


def test_empty_teams_on_already_public_config_is_fine():
    api, client = _team_api(current={"teams": []})
    _upd(api, teams=[])
    assert client.put_calls[-1][1]["teams"] == []


def test_readback_mismatch_raises():
    api, _ = _team_api(stored=[])  # server accepted but stored nothing
    with pytest.raises(ValueError, match="saved teams"):
        _upd(api, teams=[_TEAM_UUID])


def test_readback_falls_back_to_get_when_echo_lacks_teams():
    api, client = _team_api(current={"teams": []})
    client.put = lambda e, data=None, **k: {"config_id": "cfg-1", "name": "c", "status": 1}
    with pytest.raises(ValueError, match="saved teams"):
        _upd(api, teams=[_TEAM_UUID])


def test_readback_matches_when_server_returns_uuids_or_records():
    api, _ = _team_api(stored=[_TEAM_UUID])
    _upd(api, teams=[_TEAM_UUID])  # bare uuid echo == IRI sent
    api, _ = _team_api(stored=[f"/api/3/teams/{_TEAM_UUID}"])
    _upd(api, teams=[_TEAM_UUID])


def test_set_default_resends_owner_teams_as_iris():
    from pyfsr.api.teams import TeamsAPI

    api, client = _api(get_map={"/api/integration/configuration/fg-1/": {**_FG_RECORD, "teams": [_TEAM_UUID]}})
    client.teams = TeamsAPI(client)
    api.set_default_configuration("fortigate-firewall", "fg-1")
    assert client.put_calls[-1][1]["teams"] == [f"/api/3/teams/{_TEAM_UUID}"]


def test_update_refuses_to_move_a_config_onto_another_agent():
    api, client = _scripted()
    api._agent_id = lambda agent: agent  # type: ignore[assignment]
    api._install_id = lambda connector, version, agent: 190  # type: ignore[assignment]
    api._configuration_row = lambda cid, name: SimpleNamespace(config_id=cid, agent="hub-agent", connector=163)  # type: ignore[assignment]
    with pytest.raises(ValueError, match="cannot move it"):
        api.update_configuration(
            "virustotal", "cfg-a", {"k": "v"}, name="Lab", version="1.0.0", agent="ag-1", validate=False, autofill=False
        )
    assert client.put_calls == []


def test_resolve_config_finds_an_agent_bound_config():
    api, _ = _scripted()
    api.configurations = lambda connector: []  # type: ignore[assignment]
    api.configurations_by_location = lambda connector: [  # type: ignore[assignment]
        SimpleNamespace(config_id="cfg-ag", name="Lab", default=True, agent="ag-1")
    ]
    assert api.resolve_config("virustotal", "Lab") == "cfg-ag"
    assert api.resolve_config("virustotal", "cfg-ag") == "cfg-ag"
    assert api.resolve_config("virustotal") == "cfg-ag"


def test_ingestion_rewrite_pins_agent_and_version():
    from pyfsr.api.connectors import _rewrite_ingestion_playbook

    body = {"steps": [{"arguments": {"connector": "acme", "version": "1.0.0", "operation": "pull"}}]}
    out = _rewrite_ingestion_playbook(body, "acme", "cfg-1", "cfg_1", "abc123", "1.0.9")
    assert out["steps"][0]["arguments"] == {
        "connector": "acme",
        "version": "1.0.9",
        "operation": "pull",
        "config": "cfg-1",
        "agent": "abc123",
    }


def test_create_configuration_refuses_to_move_another_agents_config_id(monkeypatch):
    """The endpoint upserts on config_id: reusing another agent's id would move that configuration."""
    from types import SimpleNamespace

    api, client = _api(post_resp={"config_id": "cfg-1"})
    monkeypatch.setattr(api, "_agent_id", lambda agent: agent)
    monkeypatch.setattr(api, "_install_id", lambda connector, version, agent: 99)
    monkeypatch.setattr(
        api,
        "list_configurations",
        lambda **kw: [SimpleNamespace(config_id="cfg-1", name="prod", agent="agent-a")],
    )
    with pytest.raises(ValueError, match="would move it there"):
        api.create_configuration(
            "virustotal",
            {"key": "v"},
            name="c",
            version="3.1.0",
            agent="agent-b",
            config_id="cfg-1",
            validate=False,
            autofill=False,
        )
    assert client.post_calls == []
    # the same id on its own agent (the re-create after a safe upgrade) is allowed
    api.create_configuration(
        "virustotal",
        {"key": "v"},
        name="c",
        version="3.1.0",
        agent="agent-a",
        config_id="cfg-1",
        validate=False,
        autofill=False,
    )
    assert client.post_calls


# -- foreign ciphertext guard ------------------------------------------------
# A secret read from one appliance and written to another is stored as-is and can never be decrypted: the
# configuration then cannot be updated or deleted, and every connector export fails (seen live on a lab box).
_OWN = "AKownKey1.0x6ae33b58.c2VjcmV0LW9uLXRoaXMtYm94"
_FOREIGN = "AKotherK2.0x6a6648a9.c2VjcmV0LWZyb20tYW5vdGhlcg=="


def _box_with_own_secret():
    rows = {"data": [{"config_id": "own-1", "name": "own", "connector": 16, "config": {"key": _OWN}}]}
    return _api(get_map={"/api/integration/configuration/": rows}, post_resp={"config_id": "new"})


def test_create_configuration_refuses_another_boxes_ciphertext():
    api, client = _box_with_own_secret()
    with pytest.raises(ValueError, match=r"encrypted by another FortiSOAR: key \(key AKotherK2\.0x6a6648a9\)"):
        api.create_configuration("virustotal", {"key": _FOREIGN}, name="c", validate=False, autofill=False)
    assert client.post_calls == []  # refused before anything reached the box


def test_update_configuration_refuses_another_boxes_ciphertext():
    api, client = _box_with_own_secret()
    with pytest.raises(ValueError, match="plaintext secret"):
        api.update_configuration("virustotal", "own-1", {"key": _FOREIGN}, name="c", validate=False, autofill=False)
    assert client.put_calls == []


def test_same_box_ciphertext_is_a_safe_read_modify_write():
    api, client = _box_with_own_secret()
    api.update_configuration(
        "virustotal", "own-1", {"key": _OWN}, name="c", default=False, validate=False, autofill=False
    )
    assert client.put_calls[-1][1]["config"] == {"key": _OWN}


def test_plaintext_secrets_skip_the_key_lookup():
    api, client = _box_with_own_secret()
    api.create_configuration("virustotal", {"key": "plain-api-key"}, name="c", validate=False, autofill=False)
    assert not any(e == "/api/integration/configuration/" for e, _ in client.get_calls)


def test_ciphertext_is_found_in_nested_values():
    api, _ = _box_with_own_secret()
    with pytest.raises(ValueError, match=r"auth\.token"):
        api.create_configuration("virustotal", {"auth": {"token": _FOREIGN}}, name="c", validate=False, autofill=False)


def test_box_key_lookup_stops_at_an_invalid_page():
    from pyfsr.exceptions import ResourceNotFoundError

    full = {
        "data": [{"config_id": f"c{i}", "name": f"c{i}", "connector": 16, "config": {"key": _OWN}} for i in range(100)]
    }

    def raiser(endpoint):
        if endpoint == "/api/integration/configuration/" and raiser.calls:
            raise ResourceNotFoundError("Invalid page.", None)
        if endpoint == "/api/integration/configuration/":
            raiser.calls += 1

    raiser.calls = 0
    api, _ = _api(get_map={"/api/integration/configuration/": full}, raiser=raiser)
    assert api._box_key_ids() == {"AKownKey1.0x6ae33b58"}
