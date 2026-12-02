"""Unit tests for the FortiAI investigation / LLM / MCP API (``client.ai``)."""

import re
from types import SimpleNamespace

import pytest

from pyfsr.api.ai import TERMINAL_STATUSES, AIApi
from pyfsr.exceptions import APIError


class FakeSystemSettings:
    def __init__(self):
        self.public = {"ai_feature": {"enable": False}}
        self.patches = []

    def get_public_values(self):
        return self.public

    def update(self, patch):
        self.patches.append(patch)
        # mimic deep-merge of the ai_feature flag
        self.public.setdefault("ai_feature", {}).update(patch.get("ai_feature", {}))
        return {"publicValues": self.public}


class FakeAlerts:
    def __init__(self, records=None):
        self.records = records or {}
        self.updates = []

    def get(self, uuid):
        return self.records.get(uuid, {"uuid": uuid, "name": "alert", "@id": f"/api/3/alerts/{uuid}"})

    def update(self, uuid, data):
        self.updates.append((uuid, data))
        return {"uuid": uuid, **data}


class FakeConnectors:
    """Minimal stand-in for ``client.connectors`` used by the connector->MCP flow."""

    def __init__(self, definition=None, configurations=None):
        self._definition = definition
        self._configurations = configurations or []

    def definition(self, name, *, version=None):
        return self._definition

    def configurations(self, name):
        return self._configurations


class RecordingClient:
    """Records HTTP calls and returns scripted responses keyed by endpoint."""

    def __init__(self, responses=None, alerts=None, connectors=None):
        self.calls = []
        self.responses = responses or {}
        self.system_settings = FakeSystemSettings()
        self.alerts = alerts or FakeAlerts()
        self.connectors = connectors

    def get(self, endpoint, params=None, **kw):
        self.calls.append(("GET", endpoint))
        return self.responses.get(("GET", endpoint), {})

    def post(self, endpoint, data=None, params=None, **kw):
        self.calls.append(("POST", endpoint, data))
        return self.responses.get(("POST", endpoint), {"task_id": "t-1", "status": "pending"})

    def put(self, endpoint, data=None, params=None, **kw):
        self.calls.append(("PUT", endpoint, data))
        return self.responses.get(("PUT", endpoint), data)

    def delete(self, endpoint, params=None, **kw):
        self.calls.append(("DELETE", endpoint))

    def request(self, method, endpoint, data=None, **kw):
        self.calls.append((method, endpoint, data))
        return self.responses.get((method, endpoint), {})


def test_enable_features_writes_ai_feature_flag():
    c = RecordingClient()
    ai = AIApi(c)
    assert ai.features_enabled() is False
    ai.enable_features(modified_by="CS Admin")
    assert c.system_settings.patches[0]["ai_feature"]["enable"] is True
    assert c.system_settings.patches[0]["ai_feature"]["lastModifiedBy"] == "CS Admin"
    # the UI's acknowledgement banner needs the date too, in DEFAULT_DATE_FORMAT.DATE
    stamped = c.system_settings.patches[0]["ai_feature"]["lastModifiedDate"]
    assert re.fullmatch(r"\d{2}/\d{2}/\d{4}", stamped)
    assert ai.features_enabled() is True


def test_start_investigation_from_ref_fetches_alert_then_posts():
    c = RecordingClient()
    ai = AIApi(c)
    started = ai.start_alert_investigation("alerts:abc-123")
    # posted the resolved full alert JSON, not the bare ref
    post = [call for call in c.calls if call[0] == "POST"][0]
    assert post[1] == "/api/ai/triage/alert"
    assert post[2]["uuid"] == "abc-123"
    assert started["task_id"] == "t-1"


def test_start_investigation_links_task_id_back_to_alert():
    c = RecordingClient()
    ai = AIApi(c)
    ai.start_alert_investigation("alerts:abc-123")
    # the returned task_id is written back to the alert's triagetaskid field
    assert c.alerts.updates == [("abc-123", {"triagetaskid": "t-1"})]


def test_start_investigation_link_false_skips_writeback():
    c = RecordingClient()
    ai = AIApi(c)
    ai.start_alert_investigation("alerts:abc-123", link=False)
    assert c.alerts.updates == []


def test_start_investigation_link_skipped_when_uuid_unknown():
    c = RecordingClient()
    ai = AIApi(c)
    # an alert dict with no uuid/@id/id can't be linked -- best-effort, no error
    ai.start_alert_investigation({"name": "no-id alert"})
    assert c.alerts.updates == []


def test_get_investigation_for_alert_reads_field():
    alerts = FakeAlerts({"abc-123": {"uuid": "abc-123", "triagetaskid": "t-9"}})
    c = RecordingClient(alerts=alerts)
    ai = AIApi(c)
    assert ai.get_investigation_for_alert("alerts:abc-123") == "t-9"
    # accepts a record dict directly too
    assert ai.get_investigation_for_alert({"triagetaskid": "t-9"}) == "t-9"


def test_get_investigation_for_alert_none_when_unset():
    alerts = FakeAlerts({"abc-123": {"uuid": "abc-123"}})
    c = RecordingClient(alerts=alerts)
    ai = AIApi(c)
    assert ai.get_investigation_for_alert("abc-123") is None


def test_get_alert_investigation_status_combines_field_and_status():
    alerts = FakeAlerts({"abc-123": {"uuid": "abc-123", "triagetaskid": "t-9"}})
    c = RecordingClient(
        responses={("GET", "/api/ai/agents/t-9/status"): {"status": "inprogress"}},
        alerts=alerts,
    )
    ai = AIApi(c)
    status = ai.get_alert_investigation_status("abc-123")
    assert status.task_id == "t-9"
    assert status.status == "inprogress"


def test_get_alert_investigation_status_none_when_no_investigation():
    alerts = FakeAlerts({"abc-123": {"uuid": "abc-123"}})
    c = RecordingClient(alerts=alerts)
    ai = AIApi(c)
    assert ai.get_alert_investigation_status("abc-123") is None


def test_get_status_and_result_use_agents_prefix():
    c = RecordingClient(
        responses={
            ("GET", "/api/ai/agents/t-1/status"): {"task_id": "t-1", "status": "completed"},
            ("GET", "/api/ai/agents/t-1/result"): {"phases": [], "status": "completed"},
        }
    )
    ai = AIApi(c)
    assert ai.get_status("t-1") == "completed"
    assert ai.get_result("t-1")["status"] == "completed"


def test_wait_for_result_returns_immediately_on_terminal_status():
    c = RecordingClient(
        responses={
            ("GET", "/api/ai/agents/t-1/status"): {"status": "failed"},
            ("GET", "/api/ai/agents/t-1/result"): {"error": "boom"},
        }
    )
    ai = AIApi(c)
    result = ai.wait_for_result("t-1", interval=0, timeout=1)
    assert result["status"] == "failed"
    assert "failed" in TERMINAL_STATUSES


def test_list_helpers_coerce_bare_list_and_hydra():
    c = RecordingClient(
        responses={
            ("GET", "/api/ai/mcp"): [{"id": "1", "name": "SOC"}],
            ("GET", "/api/ai/llm/config"): [{"name": "Low Reasoning"}],
            ("GET", "/api/ai/llm/allowed-providers"): {"hydra:member": [{"label": "FortiAI"}]},
        }
    )
    ai = AIApi(c)
    assert ai.list_mcp_servers()[0]["name"] == "SOC"
    assert ai.list_llm_configs()[0]["name"] == "Low Reasoning"
    assert ai.list_providers()[0]["label"] == "FortiAI"


def test_register_and_delete_mcp_server():
    c = RecordingClient(responses={("POST", "/api/3/mcp_configurations"): {"uuid": "m-1"}})
    ai = AIApi(c)
    assert ai.register_mcp_server({"name": "FortiManager"})["uuid"] == "m-1"
    ai.delete_mcp_server("m-1")
    assert ("DELETE", "/api/3/mcp_configurations/m-1") in c.calls


def test_register_mcp_server_json_encodes_dict_authentication():
    # The persistence layer stores authentication as a JSON *string*; passing a
    # dict makes the backend store the literal "Array" and breaks mcp/status.
    c = RecordingClient(responses={("POST", "/api/3/mcp_configurations"): {"uuid": "m-2"}})
    ai = AIApi(c)
    ai.register_mcp_server({"name": "W", "authentication": {"type": "none"}})
    sent = [call for call in c.calls if call[0] == "POST"][0][2]
    assert sent["authentication"] == '{"type": "none"}'


def test_register_mcp_server_defaults_type_external():
    # 8.0.1 rejects a create without type ("type: This value should not be blank.").
    c = RecordingClient(responses={("POST", "/api/3/mcp_configurations"): {"uuid": "m-3"}})
    ai = AIApi(c)
    ai.register_mcp_server({"name": "W"})
    ai.register_mcp_server({"name": "C", "type": "connector"})
    posts = [call[2] for call in c.calls if call[0] == "POST"]
    assert posts[0]["type"] == "external"
    assert posts[1]["type"] == "connector"


def test_update_default_agent_config_warns_it_is_never_read():
    c = RecordingClient()
    ai = AIApi(c)
    with pytest.warns(UserWarning, match="allow_mcp_server_for_agent"):
        ai.update_default_agent_config({"mcp_server": ["m-1"]})
    assert ("POST", "/api/ai/agent/config/default") in [call[:2] for call in c.calls]


def test_update_mcp_server_puts_and_json_encodes_auth():
    c = RecordingClient()
    ai = AIApi(c)
    ai.update_mcp_server("m-9", {"name": "FortiSIEM", "authentication": {"type": "bearer", "value": "tok"}})
    put = [call for call in c.calls if call[0] == "PUT"][0]
    assert put[1] == "/api/3/mcp_configurations/m-9"
    assert put[2]["authentication"] == '{"type": "bearer", "value": "tok"}'


def test_update_mcp_server_strips_uuid_from_body():
    # The UI puts uuid in the URL and deletes it from the body on PUT.
    c = RecordingClient()
    ai = AIApi(c)
    ai.update_mcp_server("m-9", {"uuid": "m-9", "name": "FortiSIEM"})
    put = [call for call in c.calls if call[0] == "PUT"][0]
    assert "uuid" not in put[2]


def test_save_mcp_server_validates_then_creates_when_new():
    c = RecordingClient(
        responses={
            ("POST", "/api/ai/mcp/validate"): {"valid": True, "tools": [{"name": "x"}]},
            ("POST", "/api/3/mcp_configurations"): {"uuid": "new-1"},
        }
    )
    ai = AIApi(c)
    out = ai.save_mcp_server({"name": "FortiSIEM", "authentication": {"type": "bearer", "value": "t"}})
    assert out["uuid"] == "new-1"
    methods = [call[0:2] for call in c.calls]
    # validated first, then POSTed to create
    assert methods[0] == ("POST", "/api/ai/mcp/validate")
    assert ("POST", "/api/3/mcp_configurations") in methods


def test_save_mcp_server_updates_when_uuid_present():
    c = RecordingClient(
        responses={("POST", "/api/ai/mcp/validate"): {"valid": True}},
    )
    ai = AIApi(c)
    ai.save_mcp_server({"uuid": "u-7", "name": "FortiSIEM"})
    assert any(call[0] == "PUT" and call[1] == "/api/3/mcp_configurations/u-7" for call in c.calls)


def test_save_mcp_server_refuses_on_invalid():
    c = RecordingClient(responses={("POST", "/api/ai/mcp/validate"): {"valid": False, "message": "no"}})
    ai = AIApi(c)
    try:
        ai.save_mcp_server({"name": "bad"})
        raise AssertionError("expected ValueError")
    except ValueError as e:
        assert "did not validate" in str(e)
    # nothing was persisted
    assert not any(call[1] == "/api/3/mcp_configurations" for call in c.calls if len(call) > 1)


def test_list_agent_mcp_servers_reads_allowlist():
    c = RecordingClient(
        responses={
            ("GET", "/api/ai/agent/config/siem/1_0_0"): {
                "agent_name": "siem",
                "config": {"config_type": "siem", "mcp_server": ["a", "b"]},
                "config_id": "cfg-1",
            }
        }
    )
    ai = AIApi(c)
    assert ai.list_agent_mcp_servers("siem", "1_0_0") == ["a", "b"]


def test_list_agent_mcp_servers_friendly_resolves_names():
    c = RecordingClient(
        responses={
            ("GET", "/api/ai/agent/config/siem/1_0_0"): {
                "config": {"mcp_server": ["a", "b", "ghost"]},
            },
            ("GET", "/api/ai/mcp"): [
                {"id": "a", "name": "SOC Framework"},
                {"id": "b", "name": "FortiSIEM"},
            ],
        }
    )
    ai = AIApi(c)
    # unknown uuid ("ghost") falls back to the raw uuid
    assert ai.list_agent_mcp_servers("siem", "1_0_0", friendly=True) == [
        "SOC Framework",
        "FortiSIEM",
        "ghost",
    ]
    row = ai.describe_agent_mcp_servers("siem", "1_0_0")[1]
    assert (row.uuid, row.name) == ("b", "FortiSIEM")


def test_allow_mcp_server_appends_and_dedupes():
    c = RecordingClient(
        responses={
            ("GET", "/api/ai/agent/config/siem/1_0_0"): {
                "agent_name": "siem",
                "name": "siem cfg",
                "config": {"config_type": "siem", "mcp_server": ["a"]},
                "config_id": "cfg-1",
            }
        }
    )
    ai = AIApi(c)
    ai.allow_mcp_server_for_agent("siem", "1_0_0", "fsiem")
    # the gateway authorizes POST (not PUT) for ^agent/config$
    post = [call for call in c.calls if call[0] == "POST" and call[1] == "/api/ai/agent/config"][0]
    assert post[2]["config"]["mcp_server"] == ["a", "fsiem"]
    assert post[2]["agent_name"] == "siem"
    assert post[2]["config_id"] == "cfg-1"
    # idempotent: re-adding does not duplicate
    c.calls.clear()
    ai.allow_mcp_server_for_agent("siem", "1_0_0", "a")
    post = [call for call in c.calls if call[0] == "POST" and call[1] == "/api/ai/agent/config"][0]
    assert post[2]["config"]["mcp_server"] == ["a"]


def test_allow_mcp_server_forks_default_config():
    c = RecordingClient(
        responses={
            ("GET", "/api/ai/agent/config/ioc-enrichment/1_0_0"): {
                "agent_name": "ioc-enrichment",
                "config": {"config_type": "default"},
                "config_id": None,
            },
            ("GET", "/api/ai/agent/config/default"): {
                "config": {"config_type": "default", "llm_provider": "p1", "mcp_server": ["x"]}
            },
        }
    )
    ai = AIApi(c)
    ai.allow_mcp_server_for_agent("ioc-enrichment", "1_0_0", "fsiem")
    post = [call for call in c.calls if call[0] == "POST" and call[1] == "/api/ai/agent/config"][0]
    # seeded from default (llm_provider carried over) + new uuid, as the UI's
    # "Custom Configuration" with a minted config_id (NOT NULL on create)
    assert post[2]["config"]["mcp_server"] == ["x", "fsiem"]
    assert post[2]["config"]["llm_provider"] == "p1"
    assert post[2]["config"]["config_type"] == "custom"
    assert post[2]["name"] == "Custom Configuration" and post[2]["config_id"]


def test_disallow_mcp_server_removes_uuid():
    c = RecordingClient(
        responses={
            ("GET", "/api/ai/agent/config/siem/1_0_0"): {
                "agent_name": "siem",
                "config": {"config_type": "siem", "mcp_server": ["a", "fsiem"]},
                "config_id": "cfg-1",
            }
        }
    )
    ai = AIApi(c)
    ai.disallow_mcp_server_for_agent("siem", "1_0_0", "fsiem")
    post = [call for call in c.calls if call[0] == "POST" and call[1] == "/api/ai/agent/config"][0]
    assert post[2]["config"]["mcp_server"] == ["a"]


def test_activate_agent_posts_uuids_with_active_param():
    c = RecordingClient()
    ai = AIApi(c)
    ai.activate_agent(["u1", "u2"], active=True)
    assert ("POST", "/api/ai/agent/activate", {"uuids": ["u1", "u2"]}) in c.calls


# -- MCP tool surface -------------------------------------------------------
def test_list_mcp_tools_extracts_names_from_validate():
    c = RecordingClient(
        responses={
            ("POST", "/api/ai/mcp/validate"): {
                "valid": True,
                "tools": [{"name": "hunt_ioc_siem"}, {"name": "get_incidents_by_entity"}],
            }
        }
    )
    ai = AIApi(c)
    assert ai.list_mcp_tools({"url": "x"}) == ["hunt_ioc_siem", "get_incidents_by_entity"]


def test_mcp_tool_catalog_maps_tools_to_servers():
    # validate returns a different tool set per server (keyed off posted url),
    # and the stored authentication is a JSON *string* that must be decoded.
    class CatalogClient(RecordingClient):
        def post(self, endpoint, data=None, params=None, **kw):
            self.calls.append(("POST", endpoint, data))
            if endpoint == "/api/ai/mcp/validate":
                assert isinstance(data.get("authentication"), dict)  # decoded
                tools = {
                    "https://siem": [{"name": "get_incident_by_id"}],
                    "https://soc": [{"name": "hunt_ioc_siem", "description": "hunt"}],
                }.get(data.get("url"), [])
                return {"valid": True, "tools": tools}
            return {}

    c = CatalogClient(
        responses={
            ("GET", "/api/3/mcp_configurations"): {
                "hydra:member": [
                    {
                        "uuid": "s1",
                        "name": "FortiSIEM",
                        "url": "https://siem",
                        "authentication": '{"type":"BEARER","value":"t"}',
                    },
                    {
                        "uuid": "s2",
                        "name": "SOC Framework",
                        "url": "https://soc",
                        "authentication": '{"type":"FSR"}',
                    },
                ]
            }
        }
    )
    cat = AIApi(c).mcp_tool_catalog()
    assert cat["get_incident_by_id"]["server"] == "FortiSIEM"
    entry = cat["hunt_ioc_siem"]
    assert (entry.server, entry.server_uuid, entry.description) == ("SOC Framework", "s2", "hunt")


def test_mcp_tool_catalog_skips_unreachable_server():
    class FlakyClient(RecordingClient):
        def post(self, endpoint, data=None, params=None, **kw):
            if endpoint == "/api/ai/mcp/validate" and data.get("url") == "https://dead":
                raise RuntimeError("connection refused")
            if endpoint == "/api/ai/mcp/validate":
                return {"valid": True, "tools": [{"name": "get_weather"}]}
            return {}

    c = FlakyClient(
        responses={
            ("GET", "/api/3/mcp_configurations"): {
                "hydra:member": [
                    {"uuid": "d", "name": "Dead", "url": "https://dead", "authentication": "{}"},
                    {"uuid": "w", "name": "Weather", "url": "https://ok", "authentication": "{}"},
                ]
            }
        }
    )
    cat = AIApi(c).mcp_tool_catalog()
    assert set(cat) == {"get_weather"}  # dead server skipped, not fatal


def test_attribute_tool_calls_tags_each_call_with_server():
    c = RecordingClient(responses={("GET", "/api/3/llm_activity_logs"): _LOGS})
    ai = AIApi(c)
    catalog = {"hunt_ioc_siem": {"server": "SOC Framework", "server_uuid": "s2"}}
    out = ai.attribute_tool_calls("task-1", catalog=catalog)
    assert out[0]["tool_name"] == "hunt_ioc_siem"
    assert out[0]["server"] == "SOC Framework"
    # a tool with no registered owner reports server=None (e.g. built-in action)
    assert out[1]["tool_name"] == "get_reputation_by_entity"
    assert out[1]["server"] is None


# -- investigation questions / weighting ------------------------------------
_RESULT = {
    "summary": {"classification": "Malicious", "key_findings": [{"id": "F1"}]},
    "hypotheses": [
        {"id": 1, "name": "Routine activity", "intentStatus": "RULED_OUT", "attentionNeeded": "No"},
        {"id": 4, "name": "Brute force", "intentStatus": "CONFIRMED", "attentionNeeded": "Yes"},
    ],
    "logs": [
        {
            "index": 2,
            "question": "IP reputation?",
            "agent_label": "Threat Intelligence Provider",
            "agent_hint": "TI",
            "params": {"ioc": [{"value": "1.2.3.4"}]},
            "result": "No",
            "evidence": "No reputation available.",
            "status": "success",
            "supports": [4],
            "weakens": ["1"],
            "primary_information_type": ["Threat Intelligence"],
        },
        {
            "index": 3,
            "question": "Asset critical?",
            "agent_label": "Asset Context Provider",
            "params": {"asset": "host1"},
            "result": "Normal",
            "evidence": "Not critical.",
            "status": "success",
            "supports": ["1"],
            "weakens": [4],
        },
    ],
}


def test_investigation_questions_shapes_logs():
    c = RecordingClient(responses={("GET", "/api/ai/agents/t-1/result"): _RESULT})
    qs = AIApi(c).investigation_questions("t-1")
    assert [q["index"] for q in qs] == [2, 3]
    q0 = qs[0]
    assert q0["agent"] == "Threat Intelligence Provider"
    assert q0["input"] == {"ioc": [{"value": "1.2.3.4"}]}
    assert q0["response"] == "No"
    assert q0["evidence"] == "No reputation available."
    # hypothesis ids normalized to strings
    assert q0["supports"] == ["4"] and q0["weakens"] == ["1"]


def test_hypothesis_evidence_links_questions_to_verdict():
    c = RecordingClient(responses={("GET", "/api/ai/agents/t-1/result"): _RESULT})
    ev = AIApi(c).hypothesis_evidence("t-1")
    assert ev["classification"] == "Malicious"
    by_id = {h["id"]: h for h in ev["hypotheses"]}
    # H1 ruled out: supported by Q3, weakened by Q2
    assert by_id["1"]["status"] == "RULED_OUT"
    assert by_id["1"]["support_count"] == 1 and by_id["1"]["weaken_count"] == 1
    assert by_id["1"]["supported_by"][0]["index"] == 3
    assert by_id["1"]["weakened_by"][0]["index"] == 2
    # H4 confirmed: supported by Q2 (the TI evidence), weakened by Q3
    assert by_id["4"]["status"] == "CONFIRMED"
    assert by_id["4"]["supported_by"][0]["agent"] == "Threat Intelligence Provider"
    assert by_id["4"]["supported_by"][0]["evidence"] == "No reputation available."


# -- tool-usage evidence ----------------------------------------------------
_LOGS = {
    "hydra:member": [
        {
            "correlationID": "task-1",
            "title": "ioc-enrichment",
            "modelName": "gpt-4o-mini",
            "response": {
                "content": "calling",
                "tool_name": "hunt_ioc_siem",
                "tool_args": {"ip": "1.1.1.1"},
            },
        },
        # response delivered as a JSON string is parsed too
        {
            "correlationID": "task-1",
            "title": "siem",
            "response": '{"content": "x", "tool_name": "get_reputation_by_entity"}',
        },
        # no tool selected -> skipped
        {
            "correlationID": "task-1",
            "title": "normalization",
            "response": {"content": "no tool", "tool_name": None},
        },
    ]
}


def test_tool_usage_returns_only_tool_selecting_records():
    c = RecordingClient(responses={("GET", "/api/3/llm_activity_logs"): _LOGS})
    ai = AIApi(c)
    calls = ai.tool_usage(correlation_id="task-1")
    assert [x["tool_name"] for x in calls] == ["hunt_ioc_siem", "get_reputation_by_entity"]
    assert calls[0]["tool_args"] == {"ip": "1.1.1.1"}
    assert calls[0]["correlation_id"] == "task-1"


def test_investigation_tool_calls_delegates_to_tool_usage():
    c = RecordingClient(responses={("GET", "/api/3/llm_activity_logs"): _LOGS})
    ai = AIApi(c)
    assert len(ai.investigation_tool_calls("task-1")) == 2


def test_find_investigations_groups_distinct_correlation_ids():
    logs = {
        "hydra:member": [
            {"correlationID": "task-a"},
            {"correlationID": "task-a"},
            {"correlationID": "task-b"},
            {"correlationID": None},
        ]
    }
    c = RecordingClient(responses={("GET", "/api/3/llm_activity_logs"): logs})
    ai = AIApi(c)
    found = ai.find_investigations("alerts:740a751c")
    assert {f["task_id"] for f in found} == {"task-a", "task-b"}
    assert next(f for f in found if f["task_id"] == "task-a")["log_count"] == 2


# -- upsert_mcp_server (create-or-update keyed by name) ---------------------
def test_upsert_mcp_server_updates_existing_by_name():
    # An existing row with the same name -> uuid injected -> PUT (update).
    c = RecordingClient(responses={("GET", "/api/ai/mcp"): [{"uuid": "m-7", "name": "FortiSIEM"}]})
    ai = AIApi(c)
    saved = ai.upsert_mcp_server({"name": "FortiSIEM", "active": True}, validate=False)
    put = [call for call in c.calls if call[0] == "PUT"][0]
    assert put[1] == "/api/3/mcp_configurations/m-7"
    assert saved["uuid"] == "m-7"


def test_upsert_mcp_server_creates_when_name_absent():
    c = RecordingClient(
        responses={
            ("GET", "/api/ai/mcp"): [{"uuid": "m-1", "name": "Other"}],
            ("POST", "/api/3/mcp_configurations"): {"uuid": "m-new"},
        }
    )
    ai = AIApi(c)
    saved = ai.upsert_mcp_server({"name": "FortiSIEM"}, validate=False)
    assert [call for call in c.calls if call[0] == "POST"]
    assert saved["uuid"] == "m-new"


def test_upsert_mcp_server_backfills_uuid_from_atid():
    c = RecordingClient(
        responses={
            ("GET", "/api/ai/mcp"): [],
            ("POST", "/api/3/mcp_configurations"): {"@id": "/api/3/mcp_configurations/m-x"},
        }
    )
    ai = AIApi(c)
    saved = ai.upsert_mcp_server({"name": "New"}, validate=False)
    assert saved["uuid"] == "m-x"


# -- register_and_verify (validate + upsert + tools in one call) -----------
def test_register_and_verify_merges_tools_from_validation():
    c = RecordingClient(
        responses={
            ("POST", "/api/ai/mcp/validate"): {"valid": True, "tools": [{"name": "read_wiki_structure"}]},
            ("GET", "/api/ai/mcp"): [],
            ("POST", "/api/3/mcp_configurations"): {"uuid": "m-new"},
        }
    )
    ai = AIApi(c)
    result = ai.register_and_verify({"name": "DeepWiki", "url": "https://mcp.deepwiki.com/mcp"})

    assert result["uuid"] == "m-new"
    assert result["tools"] == ["read_wiki_structure"]
    # Only ONE validate call -- upsert doesn't re-validate (already known-good).
    assert [call for call in c.calls if call[:2] == ("POST", "/api/ai/mcp/validate")].__len__() == 1


def test_register_and_verify_raises_without_saving_on_invalid_config():
    c = RecordingClient(responses={("POST", "/api/ai/mcp/validate"): {"valid": False, "message": "connection refused"}})
    ai = AIApi(c)

    with pytest.raises(ValueError, match="connection refused"):
        ai.register_and_verify({"name": "Bad", "url": "https://unreachable.example.com/mcp"})

    assert not any(call[0] in ("POST", "PUT") and "mcp_configurations" in call[1] for call in c.calls)


# -- connector -> MCP server -------------------------------------------------
def test_mcp_connector_candidates_hits_root_level_endpoint():
    c = RecordingClient(
        responses={("GET", "/mcp/servers/connector"): {"available": ["imap"], "restricted": ["code-snippet"]}}
    )
    ai = AIApi(c)
    cands = ai.mcp_connector_candidates()
    assert cands.available == ["imap"]
    assert cands.restricted == ["code-snippet"]


def _fake_imap_definition():
    from pyfsr.models._integration import ConnectorDefinition, Operation

    return ConnectorDefinition.model_validate(
        {
            "name": "imap",
            "label": "IMAP",
            "version": "3.5.8",
            "description": "Steps related to fetching and parsing email",
            "config_count": 0,
            "operations": [
                Operation.model_validate({"operation": "fetch_email_new", "title": "Fetch Email(s)"}),
                Operation.model_validate({"operation": "fetch_email", "title": "Fetch Email(s) Deprecated"}),
            ],
        }
    )


def test_host_connector_as_mcp_server_registers_and_wires_tools():
    from pyfsr.models._integration import ConnectorConfigSummary

    cfg = ConnectorConfigSummary.model_validate({"config_id": "cfg-1", "name": "Default", "default": True})
    connectors = FakeConnectors(definition=_fake_imap_definition(), configurations=[cfg])
    c = RecordingClient(
        responses={("POST", "/api/3/mcp_configurations"): {"uuid": "m-imap", "name": "IMAP"}},
        connectors=connectors,
    )
    ai = AIApi(c)
    saved = ai.host_connector_as_mcp_server("imap", operations=["fetch_email_new"])

    assert saved.uuid == "m-imap"
    register_call = next(call for call in c.calls if call[:2] == ("POST", "/api/3/mcp_configurations"))
    assert register_call[2]["type"] == "connector"
    assert register_call[2]["metadata"]["configId"] == "cfg-1"

    add_tools_call = next(call for call in c.calls if call[:2] == ("POST", "/mcp/add/tools"))
    assert add_tools_call[2]["mcp_configuration"] == {"name": "IMAP", "uuid": "m-imap"}
    assert [t["operation"] for t in add_tools_call[2]["tools"]] == ["fetch_email_new"]


def test_update_connector_mcp_server_tools_computes_removals():
    connectors = FakeConnectors(definition=_fake_imap_definition(), configurations=[])
    c = RecordingClient(
        responses={
            ("POST", "/mcp/config/export"): [{"uuid": "m-imap", "name": "imap", "tools": [{"name": "fetch_email"}]}],
        },
        connectors=connectors,
    )
    ai = AIApi(c)
    ai.update_connector_mcp_server_tools("m-imap", connector_name="imap", operations=["fetch_email_new"])

    put_call = next(call for call in c.calls if call[:2] == ("PUT", "/mcp/tools/m-imap"))
    assert put_call[2]["remove_tools"] == ["fetch_email"]
    assert [t["operation"] for t in put_call[2]["tools"]] == ["fetch_email_new"]


def test_delete_mcp_tools_sends_delete_request():
    c = RecordingClient()
    ai = AIApi(c)
    # Wire contract (live-verified 8.0.0): a plain list of strings --
    # object items {"uuid": .., "name": ..} answer 422 string_type.
    ai.delete_mcp_tools(["fetch_email"])
    assert ("DELETE", "/mcp/tools/delete", ["fetch_email"]) in c.calls


# ------------------------------------------------------------- get_mcp_config


class _ParamRecordingClient(RecordingClient):
    """RecordingClient that also records query params (get_mcp_config filters on them)."""

    def get(self, endpoint, params=None, **kw):
        self.calls.append(("GET", endpoint, params))
        return self.responses.get(("GET", endpoint), {})


# Shaped like a live 8.0.0 /api/3/mcp_configurations member. The stored
# `authentication` is a JSON *string*; the value here is a dummy, never a real token.
_MCP_CFG = {
    "@id": "/api/3/mcp_configurations/0df120f7-4676-46a7-9d74-a3f1ebd97361",
    "@type": "MCPConfiguration",
    "uuid": "0df120f7-4676-46a7-9d74-a3f1ebd97361",
    "name": "Bridge: Example",
    "url": "https://mcp.example.com/mcp/example/",
    "transport": "http",
    "type": "external",
    "active": True,
    "timeout": 30,
    "authentication": '{"value": "dummy-token", "type": "BEARER"}',
}


def test_get_mcp_config_by_name_uses_server_side_filter():
    c = _ParamRecordingClient({("GET", "/api/3/mcp_configurations"): {"hydra:member": [_MCP_CFG]}})
    cfg = AIApi(c).get_mcp_config("Bridge: Example")
    assert cfg.uuid == "0df120f7-4676-46a7-9d74-a3f1ebd97361"
    assert cfg.transport == "http"
    # One filtered round-trip, not a full scan of every configuration.
    assert c.calls == [("GET", "/api/3/mcp_configurations", {"name": "Bridge: Example"})]


def test_get_mcp_config_by_uuid_fetches_directly():
    c = _ParamRecordingClient({("GET", "/api/3/mcp_configurations/0df120f7-4676-46a7-9d74-a3f1ebd97361"): _MCP_CFG})
    cfg = AIApi(c).get_mcp_config("0df120f7-4676-46a7-9d74-a3f1ebd97361")
    assert cfg.name == "Bridge: Example"
    assert c.calls == [("GET", "/api/3/mcp_configurations/0df120f7-4676-46a7-9d74-a3f1ebd97361", None)]


def test_get_mcp_config_unknown_name_raises():
    c = _ParamRecordingClient({("GET", "/api/3/mcp_configurations"): {"hydra:member": []}})
    with pytest.raises(ValueError, match="MCP configuration 'Ghost' not found"):
        AIApi(c).get_mcp_config("Ghost")


# -- call_registered_tool / list_registered_tools ------------------------------
class _FakeNativeMCP:
    """Stands in for client.mcp -- records the (url, headers, ...) it's reached with."""

    def __init__(self, call_payload=None, tools=None):
        self.call_payload = call_payload
        self.tools = tools or []
        self.calls = []

    def call_tool_at(self, url, headers, name, arguments=None, *, verify=None):
        self.calls.append(("call", url, headers, name, arguments, verify))
        return self.call_payload

    def list_tools_at(self, url, headers, *, verify=None):
        self.calls.append(("list", url, headers, verify))
        return self.tools


class _RegisteredClient(_ParamRecordingClient):
    def __init__(self, responses=None, mcp=None, verify_ssl=False):
        super().__init__(responses)
        self.mcp = mcp
        self.verify_ssl = verify_ssl


def test_call_registered_tool_resolves_and_calls():
    from pyfsr.models import MCPToolResult

    mcp = _FakeNativeMCP(call_payload={"status": "success", "result": {"incidentId": 1}})
    c = _RegisteredClient({("GET", "/api/3/mcp_configurations"): {"hydra:member": [_MCP_CFG]}}, mcp=mcp)

    r = AIApi(c).call_registered_tool("Bridge: Example", "get_incident", {"incident_id": "1"})

    assert isinstance(r, MCPToolResult)
    assert r.ok is True
    assert r.result == {"incidentId": 1}
    # reached the registered url with the stored bearer, tool + args + client verify
    kind, url, headers, name, args, verify = mcp.calls[0]
    assert (kind, url, name, args, verify) == (
        "call",
        "https://mcp.example.com/mcp/example/",
        "get_incident",
        {"incident_id": "1"},
        False,
    )
    assert headers == {"Authorization": "Bearer dummy-token"}


def test_call_registered_tool_token_override():
    mcp = _FakeNativeMCP(call_payload={"status": "success"})
    c = _RegisteredClient({("GET", "/api/3/mcp_configurations"): {"hydra:member": [_MCP_CFG]}}, mcp=mcp)

    AIApi(c).call_registered_tool("Bridge: Example", "get_incident", token="demo-token")

    assert mcp.calls[0][2] == {"Authorization": "Bearer demo-token"}


def test_list_registered_tools_returns_typed():
    from pyfsr.models import MCPTool

    mcp = _FakeNativeMCP(tools=[MCPTool(name="get_incident", description="d")])
    c = _RegisteredClient({("GET", "/api/3/mcp_configurations"): {"hydra:member": [_MCP_CFG]}}, mcp=mcp)

    tools = AIApi(c).list_registered_tools("Bridge: Example")

    assert [t.name for t in tools] == ["get_incident"]
    assert mcp.calls[0][:2] == ("list", "https://mcp.example.com/mcp/example/")


def test_call_registered_tool_no_url_raises():
    cfg = {**_MCP_CFG, "url": None}
    c = _RegisteredClient({("GET", "/api/3/mcp_configurations"): {"hydra:member": [cfg]}}, mcp=_FakeNativeMCP())
    with pytest.raises(ValueError, match="has no url"):
        AIApi(c).call_registered_tool("Bridge: Example", "get_incident")


def test_get_mcp_config_empty_response_is_not_found_not_a_phantom_member():
    # A bare {} must not coerce into a single empty member (the _as_list trap).
    c = _ParamRecordingClient({("GET", "/api/3/mcp_configurations"): {}})
    with pytest.raises(ValueError, match="MCP configuration 'Ghost' not found"):
        AIApi(c).get_mcp_config("Ghost")


_IOC_AGENT = {
    "name": "ioc-enrichment",
    "version": "1.0.0",
    "inputformat": {
        "ioc": {"type": "array of objects", "required": True},
        "question": {"type": "string", "required": True},
        "context": "free-form string spec carries no required flag",
    },
}


def test_run_agent_posts_to_agents_prefix_not_triage():
    """The trigger must use /api/ai/agents/... -- the /ai/triage/ form exists on the
    service but matches no permission group at the front door, so it 403s."""
    c = RecordingClient(responses={("GET", "/api/ai/agent/ioc-enrichment/1.0.0"): _IOC_AGENT})
    ai = AIApi(c)
    handle = ai.run_agent("ioc-enrichment", {"question": "q", "ioc": [{"type": "IP Address", "value": "8.8.8.8"}]})
    assert handle.task_id == "t-1"
    posts = [call for call in c.calls if call[0] == "POST"]
    assert posts == [
        (
            "POST",
            "/api/ai/agents/ioc-enrichment/trigger",
            {"question": "q", "ioc": [{"type": "IP Address", "value": "8.8.8.8"}]},
        )
    ]
    assert not any("triage" in call[1] for call in c.calls)


def test_run_agent_validates_required_inputs_before_calling():
    c = RecordingClient(responses={("GET", "/api/ai/agent/ioc-enrichment/1.0.0"): _IOC_AGENT})
    ai = AIApi(c)
    with pytest.raises(ValueError) as exc:
        ai.run_agent("ioc-enrichment", {"question": "q"})
    assert "ioc" in str(exc.value)
    assert not any(call[0] == "POST" for call in c.calls)


def test_run_agent_validate_false_skips_schema_fetch():
    c = RecordingClient()
    ai = AIApi(c)
    ai.run_agent("ioc-enrichment", {}, validate=False)
    assert not any(call[0] == "GET" for call in c.calls)


def test_run_agent_ignores_non_dict_input_specs():
    """Several agents declare an input as a plain description string; those carry no
    required flag and must not be enforced."""
    c = RecordingClient(responses={("GET", "/api/ai/agent/ioc-enrichment/1.0.0"): _IOC_AGENT})
    ai = AIApi(c)
    ai.run_agent("ioc-enrichment", {"question": "q", "ioc": []})  # no 'context' supplied
    assert any(call[0] == "POST" for call in c.calls)


def test_agent_input_schema_returns_inputformat():
    c = RecordingClient(responses={("GET", "/api/ai/agent/ioc-enrichment/1.0.0"): _IOC_AGENT})
    ai = AIApi(c)
    assert sorted(ai.agent_input_schema("ioc-enrichment")) == ["context", "ioc", "question"]


def test_run_agent_wait_returns_typed_agent_result():
    c = RecordingClient(
        responses={
            ("GET", "/api/ai/agent/ioc-enrichment/1.0.0"): _IOC_AGENT,
            ("GET", "/api/ai/agents/t-1/status"): {"status": "completed"},
            ("GET", "/api/ai/agents/t-1/result"): {
                "answer": "No",
                "confidence": "90%",
                "evidence": "clean",
                "logs": [],
                "phases": [],
            },
        }
    )
    ai = AIApi(c)
    result = ai.run_agent("ioc-enrichment", {"question": "q", "ioc": []}, wait=True, interval=0, timeout=1)
    assert (result.answer, result.confidence, result.status) == ("No", "90%", "completed")
    assert result.task_id == "t-1"


def test_wait_for_agent_result_keeps_non_terminal_status_on_timeout():
    c = RecordingClient(
        responses={
            ("GET", "/api/ai/agents/t-1/status"): {"status": "inprogress"},
            ("GET", "/api/ai/agents/t-1/result"): {"answer": None},
        }
    )
    ai = AIApi(c)
    result = ai.wait_for_agent_result("t-1", interval=0, timeout=0)
    assert result.status == "inprogress"
    assert result.status not in TERMINAL_STATUSES


# -- LLM config idempotency ------------------------------------------------


def test_upsert_llm_config_creates_new_when_name_not_found():
    new_uuid = "new-uuid"
    c = RecordingClient(
        responses={
            ("GET", "/api/ai/llm/config"): [],
            ("GET", f"/api/ai/llm/config/{new_uuid}"): {
                "uuid": new_uuid,
                "name": "OpenAI Direct",
                "provider": "openai",
            },
        }
    )
    ai = AIApi(c)
    result = ai.upsert_llm_config(
        "OpenAI Direct",
        provider="openai",
        modelname="gpt-4.1",
        apikey="test-key-123",
        uuid=new_uuid,
    )
    posts = [call for call in c.calls if call[0] == "POST" and call[1] == "/api/ai/llm/config"]
    assert len(posts) == 1
    body = posts[0][2]
    assert isinstance(body, list) and len(body) == 1
    assert body[0]["name"] == "OpenAI Direct"
    assert body[0]["provider"] == "openai"
    assert body[0]["modelname"] == "gpt-4.1"
    assert body[0]["apikey"] == "test-key-123"
    assert body[0]["uuid"] == new_uuid  # supplied uuid honored
    assert result.uuid == new_uuid  # GET round-trip returns the saved config
    assert result.name == "OpenAI Direct"


def test_upsert_llm_config_generates_uuid_when_none_supplied():
    c = RecordingClient(responses={("GET", "/api/ai/llm/config"): []})
    ai = AIApi(c)
    ai.upsert_llm_config("Brand New", provider="openai", modelname="gpt-4.1", apikey="test-key-123")
    posts = [call for call in c.calls if call[0] == "POST" and call[1] == "/api/ai/llm/config"]
    assert len(posts) == 1
    body = posts[0][2][0]
    assert isinstance(body["uuid"], str) and body["uuid"]  # a fresh uuid was generated


def test_upsert_llm_config_reuses_existing_uuid_by_name():
    existing_uuid = "abc-123"
    c = RecordingClient(
        responses={
            ("GET", "/api/ai/llm/config"): [
                {"uuid": existing_uuid, "name": "Low Reasoning", "provider": "fortisoar"},
            ],
            ("GET", f"/api/ai/llm/config/{existing_uuid}"): {
                "uuid": existing_uuid,
                "name": "Low Reasoning",
                "provider": "fortisoar",
            },
        }
    )
    ai = AIApi(c)
    ai.upsert_llm_config(
        "Low Reasoning",
        provider="fortisoar",
        modelname="gpt-4.1",
        config={"connector_name": "openai", "connector_config_id": "cfg-1"},
    )
    posts = [call for call in c.calls if call[0] == "POST" and call[1] == "/api/ai/llm/config"]
    assert len(posts) == 1
    body = posts[0][2]
    assert body[0]["uuid"] == existing_uuid  # reused, not regenerated
    assert body[0]["modelname"] == "gpt-4.1"
    assert body[0]["config"]["connector_name"] == "openai"


def test_upsert_llm_config_is_idempotent_on_repeated_calls():
    existing_uuid = "abc-123"
    c = RecordingClient(
        responses={
            ("GET", "/api/ai/llm/config"): [
                {"uuid": existing_uuid, "name": "My Profile", "provider": "openai"},
            ],
            ("GET", f"/api/ai/llm/config/{existing_uuid}"): {
                "uuid": existing_uuid,
                "name": "My Profile",
                "provider": "openai",
            },
        }
    )
    ai = AIApi(c)
    ai.upsert_llm_config("My Profile", provider="openai", modelname="gpt-4.1", apikey="test-key-123")
    ai.upsert_llm_config("My Profile", provider="openai", modelname="gpt-4.1", apikey="test-key-123")
    posts = [call for call in c.calls if call[0] == "POST" and call[1] == "/api/ai/llm/config"]
    assert len(posts) == 2
    assert posts[0][2][0]["uuid"] == existing_uuid
    assert posts[1][2][0]["uuid"] == existing_uuid


def test_verify_llm_config_does_not_send_model_id_as_query_param():
    c = RecordingClient(
        responses={
            ("GET", "/api/ai/llm/config/abc/verify"): {"verified": True},
        }
    )
    ai = AIApi(c)
    result = ai.verify_llm_config("abc", model_id="gpt-4.1")
    assert result == {"verified": True}
    gets = [call for call in c.calls if call[0] == "GET" and "verify" in call[1]]
    assert len(gets) == 1
    assert gets[0][1] == "/api/ai/llm/config/abc/verify"


class ParamRecordingClient(RecordingClient):
    """RecordingClient whose GET also records params and can raise per-call."""

    def __init__(self, get_results):
        super().__init__()
        self.get_results = list(get_results)
        self.get_params = []

    def get(self, endpoint, params=None, **kw):
        self.calls.append(("GET", endpoint))
        self.get_params.append(params)
        result = self.get_results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def _api_error(status, message):
    return APIError(message, SimpleNamespace(status_code=status))


def test_verify_llm_config_retries_with_model_id_query_on_801():
    # fsr-ai 8.0.1: path {uuid} is ignored, ?model_id= is required and holds the config uuid
    missing = _api_error(422, "[{'type': 'missing', 'loc': ['query', 'model_id'], 'msg': 'Field required'}]")
    c = ParamRecordingClient([missing, {"uuid": "abc", "modelname": "gpt-4.1"}])
    ai = AIApi(c)
    result = ai.verify_llm_config("abc", model_id="gpt-4.1")
    assert result == {"uuid": "abc", "modelname": "gpt-4.1"}
    assert [call[1] for call in c.calls] == ["/api/ai/llm/config/abc/verify"] * 2
    assert c.get_params == [None, {"model_id": "abc"}]


@pytest.mark.parametrize(
    "error",
    [
        _api_error(500, "Internal server error"),
        _api_error(422, "[{'loc': ['body', 'name'], 'msg': 'Field required'}]"),
    ],
)
def test_verify_llm_config_does_not_retry_other_errors(error):
    c = ParamRecordingClient([error])
    ai = AIApi(c)
    with pytest.raises(APIError):
        ai.verify_llm_config("abc")
    assert c.get_params == [None]


def test_test_llm_config_posts_to_config_verify():
    c = RecordingClient(
        responses={
            ("POST", "/api/ai/llm/config/verify"): {"verified": True},
        }
    )
    ai = AIApi(c)
    result = ai.test_llm_config(
        name="OpenAI Direct",
        provider="openai",
        modelname="gpt-4.1",
        apikey="test-key-123",
        config={"temperature": 0.1},
    )
    assert result == {"verified": True}
    posts = [call for call in c.calls if call[0] == "POST" and call[1] == "/api/ai/llm/config/verify"]
    assert len(posts) == 1
    body = posts[0][2]
    assert body["name"] == "OpenAI Direct"
    assert body["provider"] == "openai"


def test_delete_llm_config_calls_delete_endpoint():
    c = RecordingClient()
    ai = AIApi(c)
    ai.delete_llm_config("abc-123")
    deletes = [call for call in c.calls if call[0] == "DELETE"]
    assert len(deletes) == 1
    assert deletes[0][1] == "/api/ai/llm/config/abc-123"
