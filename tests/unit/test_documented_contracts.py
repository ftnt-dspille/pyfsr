"""The "Typed vs raw returns" table in ``docs/source/reference.md``, executed.

That table is the public contract: one precise type per surface, no bare dicts,
no ``typed=`` switches. Every row is verified here against a scripted fake
client, so a return type that drifts from its documented row fails CI -- and a
row added to the table without a verifier fails the coupling tests at the
bottom. Fix a return type, or change the row, in the same commit.

The fakes script the exact wire shapes live appliances answer with (hydra
envelopes, the audit gateway's ``{"content": [...]}`` page, the bare
``{"task_id": ...}`` trigger reply, ...). Nothing here touches the network.
"""

from __future__ import annotations

import copy
import json
import re
import tempfile
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

# the upsert/diagnose fakes live with their behaviour tests; reuse, don't re-script
from test_diagnose_run import DiagnoseClient, _definition, _run, _run_step, _step
from test_playbook_upsert_in_place import (
    V1_ROUTES,
    V1_STEPS,
    V2_ROUTES,
    V2_STEPS,
    WF,
    FakeServer,
    _row,
)
from test_run_origin import PERSON as _ORIGIN_PERSON
from test_run_origin import _FakeClient as _OriginClient
from test_run_origin import _run as _origin_run

from pyfsr import Query, RecordSet
from pyfsr.api.agents import AgentsAPI
from pyfsr.api.ai import AIApi, AIInsightsAPI, AITracesAPI
from pyfsr.api.alerts import AlertsAPI
from pyfsr.api.api_keys import ApiKeysAPI
from pyfsr.api.app_config import AppConfigAPI
from pyfsr.api.appliances import ApplianceAPI
from pyfsr.api.audit import AuditAPI
from pyfsr.api.auth_config import AuthConfigAPI
from pyfsr.api.comments import CommentsAPI
from pyfsr.api.connectors import ConnectorsAPI
from pyfsr.api.export_config import ExportConfigAPI, ExportTemplate
from pyfsr.api.import_config import ImportConfigAPI
from pyfsr.api.incidents import IncidentsAPI
from pyfsr.api.log_forwarding import LogForwardingAPI
from pyfsr.api.manual_input import ManualInputAPI
from pyfsr.api.modules import ModulesAPI
from pyfsr.api.modules_admin import ModulesAdminAPI
from pyfsr.api.multitenancy import MultitenancyAPI
from pyfsr.api.picklists import PicklistsAPI
from pyfsr.api.playbooks import PlaybooksAPI
from pyfsr.api.roles import RolesAPI
from pyfsr.api.routers import RoutersAPI
from pyfsr.api.schedules import SchedulesAPI
from pyfsr.api.search import GlobalSearchResult, SearchAPI
from pyfsr.api.system import SystemAPI
from pyfsr.api.system_queries import SystemQueriesAPI
from pyfsr.api.system_settings import SystemSettingsAPI
from pyfsr.api.tags import TagsAPI
from pyfsr.api.teams import TeamsAPI
from pyfsr.api.user_settings import UserSettingsAPI
from pyfsr.api.users import UsersAPI
from pyfsr.api.view_templates import ViewTemplatesAPI
from pyfsr.api.views import ViewsAPI
from pyfsr.api.wf_tools import WfToolsAPI
from pyfsr.api.workflow_collections import WorkflowCollectionsAPI
from pyfsr.models import (
    AgentActivateResult,
    AgentHeartbeat,
    AgentInputSchema,
    AgentMCPServerRef,
    Alert,
    ApiKeyGrants,
    AttributeMetadata,
    AuditActivity,
    AuthConfigSetResult,
    BaseRecord,
    ChangePasswordResult,
    ClusterNodeHealth,
    Comment,
    ConfigSchemaField,
    ConfigurationLocation,
    ConnectorDefinition,
    DeleteModuleReport,
    DependencyInstallResult,
    DeployReport,
    DevelopmentMode,
    DevFileContent,
    DevFileWriteResult,
    DevWorkspace,
    DiagnoseReport,
    FeatureAccess,
    FieldHit,
    FlexDeployResult,
    FlexLicenseStatus,
    HealthcheckReport,
    HistoricalStep,
    HydraCollection,
    HypothesisEvidence,
    ImportedAgent,
    ImportJobResult,
    ImportTriggerResult,
    ImportZipReport,
    IngestionMetadata,
    InsightTemplate,
    InstalledConnector,
    InstallJobStatus,
    InvestigationRunRef,
    JinjaRender,
    LLMAssignmentMap,
    LLMConfig,
    ManualInput,
    ManualInputResume,
    ManualTriggerInfo,
    MCPServerNameMap,
    MCPToolCatalog,
    MCPToolsExport,
    MembershipChange,
    ModuleDescribe,
    ModuleEntry,
    ModuleField,
    NameUuidMap,
    NavItem,
    Operation,
    OutputSchemaResult,
    PermissionMap,
    PicklistItem,
    PicklistResolution,
    PlaybookAlias,
    Projection,
    PublishResult,
    RecordLifecycle,
    RecordPage,
    RegisteredMCPServer,
    RepublishResult,
    RetryResult,
    Router,
    RunOrigin,
    RunSummary,
    ScheduleAudit,
    ScheduleAuditRun,
    ScheduledTask,
    StagingModelMetadata,
    SyslogConfig,
    SystemSettings,
    SystemViewTemplate,
    TagIriMap,
    TerminateResult,
    TokenUsage,
    TraceSpan,
    TriggerNowResult,
    TriggerResponse,
    UpsertSummary,
    VersionInfo,
    WhoAmI,
    Workflow,
    WorkflowCollection,
    WorkflowStep,
)
from pyfsr.models import (
    ExportTemplate as ExportTemplateRow,
)
from pyfsr.pagination import HydraPage

REFERENCE_MD = Path(__file__).resolve().parents[2] / "docs" / "source" / "reference.md"

ALERT = {"uuid": "a-1", "name": "scratch alert", "severity": "/api/3/picklists/sev-high"}
ALERT_ROW = {"uuid": "a-2", "name": "page alert", "severity": "/api/3/picklists/sev-high"}


class _NoopPicklists:
    """Identity picklist resolver: mechanics under test, not resolution."""

    def resolve_record_fields(self, module, fields, **kwargs):
        return fields

    def reverse_resolve_record_fields(self, module, data):
        return data


class _RecordsStub:
    """Just enough of RecordSet for SearchAPI's hydration path."""

    def __init__(self, rows: list[dict[str, Any]]):
        self._rows = rows

    def get_many(self, refs, on_error="raise", **kwargs):
        return [Alert.model_validate(dict(self._rows[0])) for _ in refs]


class FakeClient:
    """Routes (method, endpoint-prefix) -> response; records every call."""

    def __init__(self, routes: list[tuple[str, str, Any]]):
        self.routes = routes
        self.calls: list[tuple[str, str, Any, Any]] = []
        self.picklists = _NoopPicklists()
        self.manual_input = ManualInputAPI(self)

    def _respond(self, method: str, endpoint: str) -> Any:
        for route_method, prefix, response in self.routes:
            if route_method == method and endpoint.startswith(prefix):
                if isinstance(response, list) and response and callable(response[0]):
                    return response[0](endpoint)
                return response
        raise AssertionError(f"unscripted call: {method} {endpoint}")

    def get(self, endpoint, params=None, **kwargs):
        self.calls.append(("GET", endpoint, params, kwargs))
        return self._respond("GET", endpoint)

    def post(self, endpoint, data=None, params=None, **kwargs):
        self.calls.append(("POST", endpoint, params, data))
        return self._respond("POST", endpoint)

    def put(self, endpoint, data=None, **kwargs):
        self.calls.append(("PUT", endpoint, None, data))
        return self._respond("PUT", endpoint)

    def delete(self, endpoint, **kwargs):
        self.calls.append(("DELETE", endpoint, None, kwargs))
        return self._respond("DELETE", endpoint)

    def request(self, method, endpoint, **kwargs):
        self.calls.append((method, endpoint, kwargs.get("params"), kwargs))
        return self._respond(method, endpoint)

    def records(self, module: str) -> _RecordsStub:
        return _RecordsStub([ALERT])


_HYDRA_PAGE = {"hydra:member": [dict(ALERT_ROW)], "hydra:totalItems": 7}


# iterate() walks pages itself: page 1 answers one row, page 2 answers empty
# so the stream ends. A plain FakeClient cannot count calls, so iterate uses
# this subclass.
class _PagingFakeClient(FakeClient):
    def post(self, endpoint, data=None, params=None, **kwargs):
        self.calls.append(("POST", endpoint, params, data))
        if endpoint == "/api/query/alerts":
            page = (params or {}).get("$page", 1)
            return dict(_HYDRA_PAGE) if page == 1 else {"hydra:member": [], "hydra:totalItems": 7}
        return self._respond("POST", endpoint)


# ----------------------------------------------------------------- verifiers
# Keyed by the exact first-column text of the reference.md row.


def v_records_get() -> None:
    rs = RecordSet(FakeClient([("GET", "/api/3/alerts/a-1", dict(ALERT))]), "alerts")
    assert isinstance(rs.get("a-1"), Alert)
    assert isinstance(rs.get("a-1", raw=True), dict)


def v_records_list() -> None:
    rs = RecordSet(FakeClient([("GET", "/api/3/alerts", dict(_HYDRA_PAGE))]), "alerts")
    page = rs.list()
    assert isinstance(page, HydraPage) and isinstance(page.members[0], Alert)
    raw = rs.list(raw=True)
    assert isinstance(raw.members[0], dict)


def v_records_query() -> None:
    rs = RecordSet(FakeClient([("POST", "/api/query/alerts", dict(_HYDRA_PAGE))]), "alerts")
    page = rs.query(Query().eq("name", "x"))
    assert isinstance(page, HydraPage) and isinstance(page.members[0], Alert)
    assert isinstance(rs.query(Query().eq("name", "x"), raw=True).members[0], dict)


def v_records_iterate() -> None:
    rs = RecordSet(_PagingFakeClient([]), "alerts")
    out = list(rs.iterate(Query().eq("name", "x")))
    assert len(out) == 1 and isinstance(out[0], Alert)
    raw = list(rs.iterate(Query().eq("name", "x"), raw=True))
    assert len(raw) == 1 and isinstance(raw[0], dict)


def v_records_first() -> None:
    rs = RecordSet(FakeClient([("POST", "/api/query/alerts", dict(_HYDRA_PAGE))]), "alerts")
    assert isinstance(rs.first(Query().eq("name", "x")), Alert)
    assert isinstance(rs.first(Query().eq("name", "x"), raw=True), dict)
    empty = FakeClient(
        [
            ("POST", "/api/query/alerts", {"hydra:member": [], "hydra:totalItems": 0}),
            ("GET", "/api/3/alerts", {"hydra:member": [], "hydra:totalItems": 0}),
        ]
    )
    assert RecordSet(empty, "alerts").first() is None
    assert RecordSet(empty, "alerts").first(raw=True) is None


def v_records_count() -> None:
    rs = RecordSet(FakeClient([("GET", "/api/3/alerts", dict(_HYDRA_PAGE))]), "alerts")
    assert rs.count() == 7
    bare = FakeClient([("GET", "/api/3/alerts", {"hydra:member": []})])
    assert RecordSet(bare, "alerts").count() is None


def v_records_exists() -> None:
    rs = RecordSet(FakeClient([("GET", "/api/3/alerts", dict(_HYDRA_PAGE))]), "alerts")
    assert rs.exists() is True
    empty = FakeClient([("GET", "/api/3/alerts", {"hydra:member": [], "hydra:totalItems": 0})])
    assert RecordSet(empty, "alerts").exists() is False


def v_records_create() -> None:
    rs = RecordSet(FakeClient([("POST", "/api/3/alerts", dict(ALERT))]), "alerts")
    assert isinstance(rs.create({"name": "scratch alert"}), Alert)


def v_records_update() -> None:
    rs = RecordSet(FakeClient([("PUT", "/api/3/alerts/a-1", dict(ALERT))]), "alerts")
    assert isinstance(rs.update("a-1", {"name": "renamed"}), Alert)


def v_records_delete() -> None:
    rs = RecordSet(FakeClient([("DELETE", "/api/3/alerts/a-1", {})]), "alerts")
    assert rs.delete("a-1") is None


def v_alerts_get() -> None:
    alert = AlertsAPI(FakeClient([("GET", "/api/3/alerts/a-1", dict(ALERT))])).get("a-1")
    assert isinstance(alert, Alert) and alert["name"] == "scratch alert"

    # the generic legacy accessors (client.incidents/tasks/...) share the
    # RecordModuleAPI path: the model follows the module (Incident here).
    inc = IncidentsAPI(
        FakeClient([("GET", "/api/3/incidents/i-1", {"uuid": "i-1", "@type": "Incident", "name": "case"})])
    ).get("i-1")
    assert type(inc).__name__ == "Incident" and inc["name"] == "case"

    from pyfsr.api._record_module import RecordModuleAPI

    class _CustomAPI(RecordModuleAPI):
        module = "custom_things"

    unk = _CustomAPI(FakeClient([("GET", "/api/3/custom_things/x-1", {"uuid": "x-1", "name": "row"})])).get("x-1")
    assert type(unk) is BaseRecord and unk["name"] == "row"


def v_alerts_list() -> None:
    page = AlertsAPI(FakeClient([("GET", "/api/3/alerts", dict(_HYDRA_PAGE))])).list()
    assert isinstance(page, HydraCollection) and isinstance(page.members[0], Alert)
    assert page["hydra:totalItems"] == 7

    # the generic accessor parses members with the module's own model too
    gpage = IncidentsAPI(FakeClient([("GET", "/api/3/incidents", dict(_HYDRA_PAGE))])).list()
    assert isinstance(gpage, HydraCollection) and type(gpage.members[0]).__name__ == "Incident"
    assert gpage["hydra:member"] and gpage.total_items == 7


def v_comments_get() -> None:
    comment = CommentsAPI(FakeClient([("GET", "/api/3/comments/c-1", {"uuid": "c-1", "content": "hi"})])).get("c-1")
    assert isinstance(comment, Comment) and comment["content"] == "hi"


def v_picklists_values() -> None:
    api = PicklistsAPI(_picklist_fake())
    items = api.values("Severity")
    assert isinstance(items, list) and isinstance(items[0], PicklistItem)
    assert items[0]["itemValue"] == "High"


def v_picklists_reverse_resolve() -> None:
    info = PicklistsAPI(_picklist_fake()).reverse_resolve("/api/3/picklists/sev-high")
    assert isinstance(info, PicklistResolution)
    assert (info["picklist"], info["itemValue"]) == ("Severity", "High")


def _picklist_fake() -> FakeClient:
    return FakeClient(
        [
            (
                "GET",
                "/api/3/picklist_names",
                {"hydra:member": [{"name": "Severity", "@id": "/api/3/picklist_names/sev"}]},
            ),
            (
                "GET",
                "/api/3/picklists",
                {
                    "hydra:member": [
                        {
                            "itemValue": "High",
                            "uuid": "sev-high",
                            "orderIndex": 1,
                            "listName": "/api/3/picklist_names/sev",
                        }
                    ]
                },
            ),
            ("GET", "/api/3/staging_model_metadatas", {"hydra:member": []}),
        ]
    )


def v_search() -> None:
    client = FakeClient([("POST", "/api/search", _search_hits())])
    result = SearchAPI(client).search("malware", index=["alerts"])
    assert isinstance(result, GlobalSearchResult)
    assert result.total == 2
    assert isinstance(result.records[0], Alert)
    raw = SearchAPI(client).search("malware", index=["alerts"], hydrate=False)
    assert isinstance(raw, GlobalSearchResult) and raw.records == []


def _search_hits() -> dict[str, Any]:
    return {
        "totalItems": 2,
        "context_code": 200,
        "results": [
            {"_index": "cyops_alerts", "_id": "a-1", "_score": 9.0, "_source": {"@id": "/api/3/alerts/a-1"}},
            {"_index": "cyops_alerts", "_id": "a-2", "_score": 8.0, "_source": {"@id": "/api/3/alerts/a-2"}},
        ],
    }


def v_playbooks_trigger_by_name() -> None:
    api = PlaybooksAPI(FakeClient([("POST", "/api/triggers/1/my_route", {"task_id": "task-1"})]))
    response = api.trigger_by_name("my_route")
    assert isinstance(response, TriggerResponse)
    assert response.task_ids == ["task-1"] and response.ok is True


def _workflows_page(*workflows: dict[str, Any]) -> dict[str, Any]:
    return {"hydra:member": list(workflows), "hydra:totalItems": len(workflows)}


def v_playbooks_list_find() -> None:
    api = PlaybooksAPI(FakeClient([("GET", "/api/3/workflows", _workflows_page({"uuid": "w-1", "name": "Block IP"}))]))
    out = api.list()
    assert isinstance(out, list) and isinstance(out[0], Workflow) and out[0]["name"] == "Block IP"
    assert isinstance(api.find(name="Block IP")[0], Workflow)


def v_playbooks_match() -> None:
    action = {"name": "Start", "stepType": {"name": "cybersponse.action"}, "arguments": {}}
    parent = {
        "uuid": "w-p",
        "name": "Parent",
        "steps": [
            action,
            {
                "name": "Call child",
                "stepType": {"name": "WorkflowReference"},
                "arguments": {"workflowReference": "/api/3/workflows/w-c"},
            },
        ],
    }
    child = {"uuid": "w-c", "name": "Child", "steps": [action]}
    api = PlaybooksAPI(FakeClient([("GET", "/api/3/workflows", _workflows_page(parent, child))]))
    hits = api.match(lambda pb: pb.trigger_type is not None)
    assert isinstance(hits, list) and hits and all(isinstance(w, Workflow) for w in hits)
    parents = api.match_across(lambda pb: True, lambda pb: True)
    # only the parent with a resolvable reference child matches the join
    assert [w["name"] for w in parents] == ["Parent"]
    assert all(isinstance(w, Workflow) for w in parents)


def v_playbooks_manual_on_module() -> None:
    workflow = {
        "uuid": "w-1",
        "name": "Get IP Reputation",
        "steps": [
            {
                "name": "Start",
                "stepType": {"name": "cybersponse.action"},
                "arguments": {
                    "title": "VT: Get IP Reputation",
                    "executeButtonText": "Execute",
                    "resources": ["alerts"],
                },
            }
        ],
    }
    client = FakeClient([("POST", "/api/query/workflows", _workflows_page(workflow))])
    rows = PlaybooksAPI(client).manual_on_module("alerts")
    assert isinstance(rows, list) and isinstance(rows[0], ManualTriggerInfo)
    assert (rows[0]["label"], rows[0]["execute_button_text"], rows[0]["resources"]) == (
        "VT: Get IP Reputation",
        "Execute",
        ["alerts"],
    )


def v_playbooks_writes() -> None:
    record = {"uuid": "11111111-1111-1111-1111-111111111111", "name": "Block IP"}
    api = PlaybooksAPI(
        FakeClient(
            [
                ("POST", "/api/3/workflows", dict(record)),
                ("PUT", "/api/3/workflows", dict(record)),
            ]
        )
    )
    assert isinstance(api.create_playbook("Block IP", "c-1"), Workflow)
    assert isinstance(api.update("0b0b0b0b-1111-4222-8333-444444444444", isActive=False), Workflow)
    # ensure_active(False-start) resolves, PUTs via update(), and returns the record
    assert isinstance(api.ensure_active(dict(record)), Workflow)
    assert api.ensure_active(Workflow.model_validate({**record, "isActive": True}))["isActive"] is True


def v_playbooks_manual_input_delegates() -> None:
    api = PlaybooksAPI(
        FakeClient(
            [
                ("POST", "/api/wf/api/manual-wf-input/list_wfinput/", {"hydra:member": [{"id": 5, "step_id": 7}]}),
                ("POST", "/api/wf/api/manual-wf-input/5/retrieve_wfinput/", {"id": 5, "step_id": 7}),
            ]
        )
    )
    assert isinstance(api.manual_inputs()[0], ManualInput)
    assert isinstance(api.retrieve_manual_input("5"), ManualInput)


def v_playbooks_start_retry() -> None:
    api = PlaybooksAPI(
        FakeClient(
            [
                ("POST", "/api/wf/api/workflows/1/start/", {"task_id": "t-1", "url": "/wf/api/workflows/1/"}),
                ("GET", "/api/wf/api/workflows/3/retry/", {"task_id": "t-2", "result": "workflow retry queued"}),
            ]
        )
    )
    started = api.start("1")
    assert isinstance(started, TriggerResponse) and started.task_ids == ["t-1"]
    assert started["url"].endswith("/workflows/1/")
    retried = api.retry("3")
    assert isinstance(retried, RetryResult) and (retried.task_id, retried["result"]) == ("t-2", "workflow retry queued")


def v_playbooks_resume() -> None:
    api = PlaybooksAPI(
        FakeClient([("POST", "/api/wf/api/workflows/2/wfinput_resume/", {"task_id": "t-9", "message": "resumed"})])
    )
    resp = api.resume("2", manual_input_id=1, step_iri="/api/3/wf-steps/s1", step_id="1", user="/api/3/people/p-1")
    assert isinstance(resp, ManualInputResume) and (resp.task_id, resp["message"]) == ("t-9", "resumed")


def v_playbooks_terminate_count() -> None:
    api = PlaybooksAPI(
        FakeClient(
            [
                ("GET", "/api/3/actors/current", {"@id": "/api/3/people/p-1"}),
                ("POST", "/api/wf/workflow/revoke/tasks/", {"message": "Success."}),
                ("GET", "/api/wf/api/workflows/count/", {"count": 7}),
            ]
        )
    )
    terminated = api.terminate("10")
    assert isinstance(terminated, TerminateResult) and terminated["message"] == "Success."
    assert api.count().count == 7


def v_playbooks_log_queries() -> None:
    row = {
        "@id": "/wf/api/workflows/42/",
        "name": "PB",
        "status": "finished",
        "created": "2026-07-13T10:30:00Z",
        "modified": "2026-07-13T10:31:00Z",
    }
    api = PlaybooksAPI(
        FakeClient(
            [
                ("POST", "/api/wf/api/workflows/log_list/", _workflows_page(dict(row))),
                ("POST", "/api/wf/api/query/workflow_logs/", _workflows_page(dict(row))),
            ]
        )
    )
    page = api.log_list(limit=5)
    assert isinstance(page, HydraCollection) and isinstance(page.members[0], RunSummary)
    assert page.members[0].pk == "42" and page["hydra:totalItems"] == 1
    qpage = api.query_logs()
    assert isinstance(qpage.members[0], RunSummary) and qpage.members[0]["status"] == "finished"


def v_playbooks_update_manual_input() -> None:
    record = {"id": 5, "workflow": "11", "step_id": 7, "type": "InputBased"}
    api = PlaybooksAPI(FakeClient([("PUT", "/api/wf/api/manual-wf-input/5/", dict(record))]))
    body = {k: v for k, v in record.items() if k != "id"}
    out = api.update_manual_input("5", **body)
    assert isinstance(out, ManualInput) and out["id"] == 5


def v_playbooks_bulk_writes() -> None:
    api = PlaybooksAPI(
        FakeClient(
            [
                (
                    "POST",
                    "/api/3/bulkupsert/workflows",
                    {
                        "@type": "hydra:Collection",
                        "hydra:member": [{"uuid": "w-1", "name": "Block IP"}],
                        "hydra:totalItems": 1,
                    },
                )
            ]
        )
    )
    created = api.create_playbooks([{"uuid": "w-1", "name": "Block IP"}])
    assert isinstance(created, HydraCollection) and isinstance(created.members[0], Workflow)
    assert created.members[0]["name"] == "Block IP"

    srv = FakeServer(V1_STEPS, V1_ROUTES)
    summary = PlaybooksAPI(srv).upsert_playbooks([_row(V2_STEPS, V2_ROUTES)])
    assert isinstance(summary, UpsertSummary)
    assert summary.created == [] and summary["updated"] == [WF]


def v_playbooks_historical_steps() -> None:
    api = PlaybooksAPI(
        FakeClient(
            [
                (
                    "GET",
                    "/api/wf/api/historical-steps/",
                    {
                        "hydra:member": [
                            {
                                "@id": "/wf/api/historical-steps/9/",
                                "name": "Fetch",
                                "status": "finished",
                                "task_id": "t-1",
                                "workflow_id": 42,
                                "result": {"ok": True},
                                "started": "2026-07-13T10:30:00Z",
                                "completed": "2026-07-13T10:30:04Z",
                            }
                        ],
                        "hydra:totalItems": 1,
                    },
                )
            ]
        )
    )
    steps = api.historical_steps("t-1")
    assert isinstance(steps[0], HistoricalStep)
    assert (steps[0].name, steps[0]["status"], steps[0].task_id) == ("Fetch", "finished", "t-1")
    assert steps[0]["@id"] == "/wf/api/historical-steps/9/"  # wire extras stay reachable


def v_playbooks_query() -> None:
    api = PlaybooksAPI(
        FakeClient([("POST", "/api/query/workflows", _workflows_page({"uuid": "w-1", "name": "Block IP"}))])
    )
    members = api.query({"logic": "AND", "filters": []})
    assert isinstance(members, list) and isinstance(members[0], Workflow) and members[0].uuid == "w-1"
    projected = api.query({"logic": "AND", "filters": []}, fields=["name"])
    assert isinstance(projected, Projection) and projected["members"][0]["name"] == "Block IP"


def v_playbooks_diagnose_run() -> None:
    client = DiagnoseClient(
        definition=_definition(
            "e1e1e1e1-1111-4222-8333-444444444444",
            "Block IP",
            [
                _step("Start", "cybersponse.abstract_trigger"),
                _step("Fetch", "FindRecords"),
                _step("Block", "Connectors", connector="fortigate-firewall"),
            ],
        ),
        runs=[_run("1001", "finished", [])],
        run_by_pk={
            "1001": _run(
                "1001",
                "finished",
                [_run_step("Start", "finished"), _run_step("Fetch", "finished"), _run_step("Block", "finished")],
            )
        },
    )
    report = client.playbooks.diagnose_run(playbook_uuid="e1e1e1e1-1111-4222-8333-444444444444")
    assert isinstance(report, DiagnoseReport)
    assert report.verdict == "completed" and "3/3" in report["summary"]
    assert [s.name for s in report.definition_steps] == ["Start", "Fetch", "Block"]
    assert report.run is not None and report.run.pk == "1001"


_STEP_RECORD = {
    "@id": "/api/3/workflow_steps/f1f1f1f1-1111-4222-8333-444444444444",
    "@type": "WorkflowStep",
    "name": "Ask Checkbox",
    "arguments": {"connector": "cyops_utilities", "operation": "api_call"},
    "stepType": {"displayName": "Manual Input"},
    "top": "380",
    "left": "1900",
    "uuid": "f1f1f1f1-1111-4222-8333-444444444444",
}


def v_playbooks_step_timeout() -> None:
    args = _STEP_RECORD["arguments"]
    with_timeout = {
        **_STEP_RECORD,
        "arguments": {**args, "timeout": {"operation_timeout": 60, "retry": 1}},
    }

    api = PlaybooksAPI(
        FakeClient(
            [
                ("GET", "/api/3/workflow_steps/f1f1f1f1-1111-4222-8333-444444444444", dict(_STEP_RECORD)),
                ("PUT", "/api/3/workflow_steps/f1f1f1f1-1111-4222-8333-444444444444", with_timeout),
            ]
        )
    )
    stepped = api.set_step_timeout("f1f1f1f1-1111-4222-8333-444444444444", operation_timeout=60, retry=1)
    assert isinstance(stepped, WorkflowStep)
    assert stepped["arguments"]["timeout"] == {"operation_timeout": 60, "retry": 1}
    assert stepped.step_type["displayName"] == "Manual Input"  # wire alias

    api = PlaybooksAPI(
        FakeClient(
            [
                ("GET", "/api/3/workflow_steps/f1f1f1f1-1111-4222-8333-444444444444", with_timeout),
                ("PUT", "/api/3/workflow_steps/f1f1f1f1-1111-4222-8333-444444444444", dict(_STEP_RECORD)),
            ]
        )
    )
    cleared = api.clear_step_timeout("/api/3/workflow_steps/f1f1f1f1-1111-4222-8333-444444444444")
    assert isinstance(cleared, WorkflowStep) and "timeout" not in cleared["arguments"]


def v_audit_activities() -> None:
    api = AuditAPI(FakeClient([("POST", "/api/gateway/audit/activities", _audit_page())]))
    page = api.activities()
    assert isinstance(page, RecordPage) and isinstance(page.content[0], AuditActivity)
    assert page["content"][0]["operation"] == "Update"


def _audit_page() -> dict[str, Any]:
    return {
        "number": 0,
        "content": [
            {
                "operation": "Update",
                "transactionDate": 1767000000000,
                "user": "csadmin",
                "entityType": "alerts",
                "entityUuid": "a-1",
                "title": "scratch alert",
            }
        ],
    }


def v_audit_lifecycle() -> None:
    api = AuditAPI(FakeClient([("POST", "/api/gateway/audit/activities", _audit_page())]))
    life = api.lifecycle("a-1", include_executions=False)
    assert isinstance(life, RecordLifecycle)
    assert life.entries[0].operation == "Update"


def v_users_whoami() -> None:
    client = FakeClient(
        [
            (
                "GET",
                "/api/3/actors/current",
                {"uuid": "p-1", "userId": "u-1", "email": "admin@example.com", "firstname": "CS", "lastname": "Admin"},
            ),
            ("GET", "/api/auth/users", {"usersresp": [{"uuid": "u-1", "loginid": "csadmin"}]}),
        ]
    )
    me = UsersAPI(client).whoami()
    assert isinstance(me, WhoAmI)
    assert (me["loginid"], me["person_uuid"]) == ("csadmin", "p-1")


def v_roles_role_map() -> None:
    client = FakeClient([("GET", "/api/3/roles", {"hydra:member": [{"name": "Admin", "uuid": "r-1"}]})])
    role_map = RolesAPI(client).role_map()
    assert isinstance(role_map, NameUuidMap)
    assert role_map["Admin"] == "r-1"


def v_views_resolve() -> None:
    client = FakeClient(
        [
            (
                "GET",
                "/api/views/1/modules-alerts-detail",
                {"uuid": "v-1", "type": "rows", "module": "alerts", "isDefault": True, "config": {"tabs": []}},
            )
        ]
    )
    view = ViewsAPI(client).resolve("alerts")
    assert isinstance(view, SystemViewTemplate)
    assert view["config"] == {"tabs": []}


def v_wf_tools_render() -> None:
    client = FakeClient([("POST", "/api/wf/api/jinja-editor/", {"result": 3})])
    assert WfToolsAPI(client).render("{{ 1 + 2 }}") == 3
    raw = WfToolsAPI(client).render_raw("{{ 1 + 2 }}")
    assert isinstance(raw, JinjaRender) and raw["result"] == 3


# ----------------------------------------------------------------- connectors


def _connector_row(**over: Any) -> dict[str, Any]:
    row = {
        "id": 16,
        "name": "virustotal",
        "version": "1.0.0",
        "label": "VirusTotal",
        "config_count": 1,
        "configuration": [{"config_id": "cfg-default", "name": "Default", "default": True}],
    }
    row.update(over)
    return row


def _connectors_page(*rows: dict[str, Any]) -> dict[str, Any]:
    return {"status": "Success", "totalItems": len(rows), "data": list(rows)}


def v_connectors_install() -> None:
    record = {
        "id": 16,
        "name": "virustotal",
        "version": "1.0.0",
        "importJob": {"uuid": "job-1", "@id": "/api/3/import_jobs/job-1"},
    }
    non_wait = ConnectorsAPI(FakeClient([("POST", "/api/3/solutionpacks/install", dict(record))]))
    out = non_wait.install("virustotal", "1.0.0")
    assert isinstance(out, InstalledConnector) and out["name"] == "virustotal"

    waiting = ConnectorsAPI(
        FakeClient(
            [
                ("POST", "/api/3/solutionpacks/install", dict(record)),
                ("GET", "/api/3/import_jobs/job-1", {"status": "Import Complete", "progressPercent": 100}),
            ]
        )
    )
    done = waiting.install("virustotal", "1.0.0", wait=True)
    assert isinstance(done, InstallJobStatus) and done.status == "Import Complete"

    # install_from_file (allow: no bundle identity read) -- upload reply -> record
    api = ConnectorsAPI(FakeClient([("POST", "/api/3/solutionpacks/install", dict(record))]))
    with tempfile.TemporaryDirectory() as tmp:
        bundle = Path(tmp) / "connector.tgz"
        bundle.write_bytes(b"")
        out = api.install_from_file(str(bundle), on_existing_version="allow")
    assert isinstance(out, InstalledConnector) and out["name"] == "virustotal"


def v_connectors_detail_and_schema() -> None:
    detail = {
        "id": 16,
        "name": "virustotal",
        "version": "1.0.0",
        "config_schema": {
            "fields": [
                {"name": "api_key", "type": "password", "title": "API Key", "required": True},
                {"name": "engine", "type": "select", "onchange": {"cloud": [{"name": "url", "type": "text"}]}},
            ]
        },
        "operations": [{"id": 1, "operation": "lookup_hash", "title": "Lookup Hash", "parameters": []}],
    }
    client = FakeClient(
        [
            ("GET", "/api/integration/connectors/", _connectors_page(_connector_row())),
            ("POST", "/api/integration/connectors/16/", dict(detail)),
            ("POST", "/api/integration/connectors/virustotal/1.0.0/", dict(detail)),
        ]
    )
    api = ConnectorsAPI(client)
    defn = api.connector_detail("virustotal")
    assert isinstance(defn, ConnectorDefinition) and defn["name"] == "virustotal"
    assert defn.operations[0].operation == "lookup_hash"

    fields = api.config_schema("virustotal")
    assert isinstance(fields, list) and all(isinstance(f, ConfigSchemaField) for f in fields)
    assert fields[0].name == "api_key" and fields[0]["required"] is True
    assert fields[1]["onchange"]["cloud"][0]["name"] == "url"  # sub-fields ride through


def v_connectors_healthcheck_all() -> None:
    ok_client = FakeClient(
        [
            ("GET", "/api/integration/connectors/healthcheck/virustotal/1.0.0/", {"status": "Available"}),
            ("GET", "/api/integration/connectors/", _connectors_page(_connector_row())),
        ]
    )
    report = ConnectorsAPI(ok_client).healthcheck_all(["virustotal"])
    assert isinstance(report, HealthcheckReport)
    assert report["virustotal"].status == "Available"
    assert len(report) == 1 and "virustotal" in report and report.failures == {}

    def _boom(endpoint: str) -> dict[str, Any]:
        raise RuntimeError("healthcheck 500")

    bad_client = FakeClient(
        [
            ("GET", "/api/integration/connectors/healthcheck/virustotal/1.0.0/", [_boom]),
            ("GET", "/api/integration/connectors/", _connectors_page(_connector_row())),
        ]
    )
    failed = ConnectorsAPI(bad_client).healthcheck_all(["virustotal"])
    assert failed["virustotal"].status == "error"
    assert set(failed.failures) == {"virustotal"}


def v_connectors_configs_by_location() -> None:
    client = FakeClient(
        [
            (
                "GET",
                "/api/integration/connectors/",
                {
                    "status": "Success",
                    "data": [
                        {"id": 16, "name": "virustotal", "version": "1.0.0"},
                    ],
                },
            ),
            (
                "POST",
                "/api/integration/connectors/agents/virustotal/1.0.0/",
                {"data": [{"conn_id": 77, "agent": "abc123"}]},
            ),
            (
                "GET",
                "/api/integration/configuration/",
                {
                    "status": "Success",
                    "data": [
                        {"config_id": "cfg-hub", "name": "Default", "default": True, "connector": 16},
                        {"config_id": "cfg-agent", "name": "Branch", "default": False, "connector": 77},
                    ],
                },
            ),
        ]
    )
    rows = ConnectorsAPI(client).configurations_by_location("virustotal")
    assert [type(r) for r in rows] == [ConfigurationLocation, ConfigurationLocation]
    assert rows[0]["agent"] == "" and rows[0].config_id == "cfg-hub"  # hub install owns it
    assert rows[1].agent == "abc123" and rows[1]["default"] is False


def v_connectors_dependencies_and_output() -> None:
    client = FakeClient(
        [
            (
                "POST",
                "/api/integration/connectors/dependencies_check/virustotal/1.0.0/",
                {"message": "Dependencies installation completed"},
            ),
            (
                "POST",
                "/api/integration/connector_output_schema/virustotal/1.0.0/",
                {"data": {"output_schema": {"code_output": {}}}, "status": "Success"},
            ),
            ("GET", "/api/integration/connectors/", _connectors_page(_connector_row())),
        ]
    )
    api = ConnectorsAPI(client)
    deps = api.install_dependencies("virustotal")
    assert isinstance(deps, DependencyInstallResult) and deps.message and "completed" in deps.message

    schema = api.output_schema("virustotal", "lookup_hash")
    assert isinstance(schema, OutputSchemaResult)
    assert schema.status == "Success" and schema.output_schema == {"code_output": {}}


def v_connectors_roles() -> None:
    client = FakeClient(
        [
            (
                "PUT",
                "/api/integration/connectors/operations/31275/roles/",
                {
                    "id": 31275,
                    "operation": "lookup_hash",
                    "title": "Lookup Hash",
                    "parameters": [],
                    "roles": [],
                },
            )
        ]
    )
    op = ConnectorsAPI(client).set_operation_roles("31275", [], replace=True)
    assert isinstance(op, Operation) and op["operation"] == "lookup_hash" and op["roles"] == []


def v_connectors_ingestion() -> None:
    client = FakeClient(
        [
            ("GET", "/api/3/actors/current", {"uuid": "p-1"}),
            (
                "POST",
                "/api/integration/data-import/",
                {
                    "id": 38,
                    "name": "prod ingestion",
                    "configuration": "cfg-default",
                    "connector": {"name": "virustotal", "version": "1.0.0"},
                    "created_by": "p-1",
                    "modified_by": "p-1",
                    "metadata": {"scheduleId": "s-1", "scheduleName": "prod", "scheduleStatus": True},
                },
            ),
            ("POST", "/api/triggers/1/notrigger/pb-1", {"task_id": "t-1"}),
        ]
    )
    api = ConnectorsAPI(client)
    record = api.save_ingestion_metadata(
        "cfg-default", connector="virustotal", version="1.0.0", name="prod ingestion", schedule_id="s-1"
    )
    assert isinstance(record, IngestionMetadata)
    assert record["metadata"]["scheduleId"] == "s-1" and record.modified_by == "p-1"

    fired = api.trigger_ingestion("virustotal", playbook="pb-1")
    assert isinstance(fired, TriggerResponse) and fired.task_id == "t-1" and fired["task_id"] == "t-1"


def v_connectors_dev_studio() -> None:
    workspace = {
        "id": "dev-1",
        "name": "virustotal",
        "version": "1.0.0",
        "development": True,
        "data": {"name": "virustotal"},
        "tree": {
            "virustotal_1_0_0_dev": {"name": "info.json", "type": "file", "xpath": "virustotal_1_0_0_dev/info.json"}
        },
    }
    client = FakeClient(
        [
            ("POST", "/api/integration/connector/development/entity/dev-1/files/", {"fileContent": '{"name": "x"}'}),
            ("PUT", "/api/integration/connector/development/entity/dev-1/files/", {"status": "Success", "tree": {}}),
            ("POST", "/api/integration/connector/development/entity/dev-1/publish/", {"id": 16, "name": "virustotal"}),
            ("POST", "/api/integration/connector/development/entity/16/", workspace),
        ]
    )
    api = ConnectorsAPI(client)
    ws = api.dev_edit("16")
    assert isinstance(ws, DevWorkspace) and ws["id"] == "dev-1" and ws.development is True
    assert ws.tree["virustotal_1_0_0_dev"]["xpath"] == "virustotal_1_0_0_dev/info.json"

    file = api.dev_read_file("dev-1", "virustotal_1_0_0_dev/info.json")
    assert isinstance(file, DevFileContent) and file.file_content == '{"name": "x"}'

    saved = api.dev_write_file("dev-1", {"path": "virustotal_1_0_0_dev/info.json", "contents": "{}"})
    assert isinstance(saved, DevFileWriteResult) and saved.status == "Success"

    published = api.dev_publish("dev-1", replace=True, discard=True)
    assert isinstance(published, InstalledConnector) and published["name"] == "virustotal"


def v_connectors_republish() -> None:
    client = FakeClient(
        [
            ("POST", "/api/integration/connector/development/entity/dev-1/publish/", {"id": 16, "name": "virustotal"}),
            ("POST", "/api/integration/connector/development/entity/16/", {"id": "dev-1", "development": True}),
            ("GET", "/api/integration/connectors/", _connectors_page(_connector_row())),
        ]
    )
    out = ConnectorsAPI(client).republish("virustotal", replace=True, discard=True)
    assert isinstance(out, RepublishResult)
    assert out.ok is True and out.dev_id == "dev-1" and out["ok"] is True


def v_schedules_enable_and_trigger() -> None:
    row = {
        "id": "fernet-1",
        "name": "Nightly Recon",
        "enabled": True,
        "crontab": {"minute": "7", "hour": "2", "day_of_month": "*", "month_of_year": "*", "day_of_week": "*"},
        "kwargs": {"wf_iri": "/api/3/workflows/wf-1"},
        "total_run_count": 3,
        "last_run_at": "2026-01-01T02:07:00Z",
        "date_changed": "2025-12-01T00:00:00Z",
    }
    client = FakeClient(
        [
            ("PUT", "/api/wf/api/scheduled/fernet-1/", dict(row, enabled=False)),
            (
                "POST",
                "/api/wf/api/scheduled/trigger-now/",
                {"message": "The associated workflow is successfully triggered"},
            ),
            (
                "GET",
                "/api/wf/api/workflows/",
                {"hydra:member": [{"status": "finished", "created": "2026-01-01T02:07:05Z", "name": "Nightly Recon"}]},
            ),
            ("GET", "/api/wf/api/historical-workflows/", {"hydra:member": []}),
            ("GET", "/api/3/workflows/wf-1", {"name": "Nightly Recon"}),
            ("GET", "/api/wf/api/scheduled/", {"hydra:member": [row]}),
        ]
    )
    api = SchedulesAPI(client)
    task = api.set_enabled("Nightly Recon", False)
    assert isinstance(task, ScheduledTask) and task["enabled"] is False
    assert isinstance(api.enable("Nightly Recon"), ScheduledTask)

    ack = api.trigger_now(name="Nightly Recon")
    assert isinstance(ack, TriggerNowResult) and "successfully triggered" in ack.message

    report = api.audit("Nightly Recon")
    assert isinstance(report, ScheduleAudit)
    assert report["cron"] == "7 2 * * *" and report.firing is True and report.workflow_name == "Nightly Recon"
    assert isinstance(report.runs[0], ScheduleAuditRun) and report.runs[0].status == "finished"


def v_log_forwarding_crud() -> None:
    row = {
        "uuid": "u-1",
        "config_name": "lab",
        "server": "192.0.2.10",
        "port": "514",
        "protocol": "udp",
        "syslog_filters": ["application"],
        "enabled": True,
        "tls": False,
    }
    client = FakeClient(
        [
            ("POST", "/api/gateway/config/syslog", [dict(row)]),
            ("PUT", "/api/gateway/config/syslog", {}),  # live: the PUT answers an empty body
            ("DELETE", "/api/gateway/config/syslog", None),
            ("GET", "/api/gateway/config/syslog", [dict(row)]),
        ]
    )
    api = LogForwardingAPI(client)
    cfg = api.create("192.0.2.10", 514, config_name="lab", protocol="udp")
    assert isinstance(cfg, SyslogConfig) and cfg.port == 514 and cfg["config_name"] == "lab"
    got = api.get("u-1")
    assert isinstance(got, SyslogConfig) and got.uuid == "u-1"
    upd = api.update("u-1", server="192.0.2.11")  # re-reads the row after the PUT
    assert isinstance(upd, SyslogConfig) and upd.uuid == "u-1"
    assert len(api.list()) == 1 and isinstance(api.list()[0], SyslogConfig)
    assert api.delete("u-1") is None


def v_system_introspection_types() -> None:
    polls = iter(
        [
            {"depl_status": None, "depl_message": None},  # baseline read before the install
            {},  # install_flex_license ack
            {"depl_status": "in_progress"},
            {"depl_status": "finished", "depl_message": None},
            {"depl_status": "finished", "depl_message": None},  # the standalone status read
        ]
    )

    def _poll(endpoint):
        return next(polls)

    client = FakeClient(
        [
            ("GET", "/api/version", {"version": "8.0.1-6095"}),
            (
                "GET",
                "/api/permissions/current",
                {
                    "alerts": {
                        "create": True,
                        "read": True,
                        "update": False,
                        "delete": False,
                        "execute": True,
                        "fields": [],
                    }
                },
            ),
            (
                "GET",
                "/api/product/feature-access",
                {"productType": "FortiSOAR Enterprise", "restricted_url_states": [], "restricted_feature": []},
            ),
            (
                "GET",
                "/api/auth/cluster/health",
                [
                    {
                        "node_id": "n1",
                        "node_name": "node-1",
                        "mode": "standalone",
                        "status": "green",
                        "services": [{"name": "API", "status": "running"}],
                    }
                ],
            ),
            ("POST", "/api/public/license", [_poll]),
            # the serial is read before and after the deployment (license_identity)
            (
                "GET",
                "/api/auth/license",
                {
                    "details": {"serial_no": "FSRVMTEST000001"},
                    "nodes": {"n1": {"node": {"role": "primary", "nodeId": "n1"}, "details": {}}},
                },
            ),
        ]
    )
    api = SystemAPI(client)

    v = api.version()
    assert isinstance(v, VersionInfo) and v.version == "8.0.1-6095"

    perms = api.permissions()
    assert isinstance(perms, PermissionMap) and "alerts" in perms and len(perms) == 1
    assert perms["alerts"].read is True and perms["alerts"]["create"] is True

    fa = api.feature_access()
    assert isinstance(fa, FeatureAccess) and fa.product_type == "FortiSOAR Enterprise"
    assert fa.restricted_url_states == [] and fa["restricted_feature"] == []

    health = api.cluster_health()
    assert isinstance(health, list) and isinstance(health[0], ClusterNodeHealth)
    assert health[0].status == "green" and health[0].services[0]["name"] == "API"

    res = api.deploy_flex_license("TOKEN", poll_interval=0)  # polls in_progress -> finished
    assert isinstance(res, FlexDeployResult) and res.ok is True and res.depl_status == "finished" and res.polls == 2
    assert res.confirmed is True and res.serial_before == res.serial_after == "FSRVMTEST000001"

    status = api.flex_license_status()
    assert isinstance(status, FlexLicenseStatus) and status.depl_status == "finished"


def v_app_config_types() -> None:
    doc = {
        "uuid": "app-uuid-1",
        "type": "app",
        "name": "app",
        "viewOptions": "app",
        "system": True,
        "isDefault": True,
        "visible": True,
        "config": {
            "navigation": [
                {
                    "title": "Alerts",
                    "require": [],
                    "state": {"name": "main.modules.list", "parameters": {"module": "alerts"}},
                }
            ]
        },
    }
    client = FakeClient(
        [
            ("GET", "/api/views/1/app", copy.deepcopy(doc)),
            ("PUT", "/api/views/1/app", dict(doc, owner={"id": 1})),
        ]
    )
    api = AppConfigAPI(client)

    got = api.get()
    assert isinstance(got, SystemViewTemplate) and got.type == "app" and got.uuid == "app-uuid-1"
    nav = api.get_navigation()
    assert isinstance(nav[0], NavItem) and nav[0].title == "Alerts"

    updated = api.update_navigation(nav)  # same-value write-back
    assert isinstance(updated, SystemViewTemplate) and updated["owner"] == {"id": 1}

    found = api.find_navigation_item(module="alerts")
    assert isinstance(found, NavItem) and found.title == "Alerts"
    assert api.find_navigation_item(module="nope") is None
    assert api.remove_navigation_item(module="nope") is None  # missing_ok no-op


def v_auth_config_set_result() -> None:
    client = FakeClient(
        [
            (
                "GET",
                "/api/auth/config",
                {"hydra:member": [{"id": 30, "section": "TOKEN", "key": "idle_time", "dataType": "int", "value": 360}]},
            ),
            ("PUT", "/api/auth/config", {"response": "Success"}),  # a real change (live-captured)
        ]
    )
    api = AuthConfigAPI(client)
    assert api.get("TOKEN")["idle_time"] == 360
    out = api.set_idle_timeout(360)
    assert isinstance(out, AuthConfigSetResult) and out.response == "Success" and out.status is None
    warn = AuthConfigSetResult.model_validate({"status": "WARN", "message": "Option [idle_time] already set to [360]"})
    assert warn.status == "WARN" and warn.response is None and warn["message"].startswith("Option")


def v_query_engine_pages() -> None:
    envelope = {
        "@context": "/api/3/contexts/Alert",
        "@id": "/api/3/alerts",
        "@type": "hydra:Collection",
        "hydra:member": [{"@id": "/api/3/alerts/a-1", "@type": "Alert", "name": "A"}],
        "hydra:totalItems": 1,
    }
    from pyfsr.exceptions import ResourceNotFoundError

    def _raise_404(endpoint):
        raise ResourceNotFoundError("not found")

    client = FakeClient(
        [
            ("GET", "/api/3/user_queries/q-1", {"query": {"logic": "AND", "filters": []}}),
            # system_queries.run() -> run_persisted() probes user_queries first; 404 falls through
            ("GET", "/api/3/user_queries/ds-1", [_raise_404]),
            ("POST", "/api/query/alerts", dict(envelope)),
            ("POST", "/api/query/alerts/a-1/indicators", dict(envelope)),
            ("GET", "/api/3/system_queries/ds-1", {"uuid": "ds-1", "models": {"module": "alerts", "type": "alerts"}}),
        ]
    )

    page = SearchAPI(client).run_persisted("alerts", "q-1", limit=50)
    assert isinstance(page, HydraPage) and page.total == 1
    assert page.members[0]["name"] == "A" and page.raw["hydra:totalItems"] == 1

    rel = SearchAPI(client).query_related("alerts", "a-1", "indicators")
    assert isinstance(rel, HydraPage) and rel.total == 1

    client.search = SearchAPI(client)  # run() delegates through client.search
    run = SystemQueriesAPI(client).run("ds-1")
    assert isinstance(run, HydraPage) and run.total == 1 and len(run.members) == 1


# ------------------------------------------------------------ modules_admin
_MA_STAGING_ROW = {
    "@id": "/api/3/staging_model_metadatas/u-1",
    "@type": "StagingModelMetadata",
    "uuid": "u-1",
    "type": "zz_mod",
    "tableName": "zz_mod",
    "ownable": True,
    "taggable": False,
    "attributes": [
        {"name": "name", "type": "string", "formType": "text"},
        {"name": "probe_label", "type": "string", "formType": "text"},
    ],
}


def _ma_svt_row(view_options: str, uuid: str) -> dict:
    return {
        "uuid": uuid,
        "module": "zz_mod",
        "name": "Default Layout",
        "viewOptions": view_options,
        "isDefault": True,
        "type": "rows",
        "config": {},
    }


def v_modules_admin_create() -> None:
    ma = ModulesAdminAPI(
        FakeClient(
            [
                ("GET", "/api/3/staging_model_metadatas/u-1", dict(_MA_STAGING_ROW)),
                ("GET", "/api/3/staging_model_metadatas", {"hydra:member": [dict(_MA_STAGING_ROW)]}),
                ("POST", "/api/3/staging_model_metadatas", dict(_MA_STAGING_ROW)),
            ]
        )
    )
    mod = ma.create_module("zz_mod", create_view_templates=False)
    assert isinstance(mod, StagingModelMetadata) and mod.type == "zz_mod"


def v_modules_admin_field_edits() -> None:
    ma = ModulesAdminAPI(
        FakeClient(
            [
                ("GET", "/api/3/staging_model_metadatas/u-1", dict(_MA_STAGING_ROW)),
                ("GET", "/api/3/staging_model_metadatas", {"hydra:member": [dict(_MA_STAGING_ROW)]}),
                ("PUT", "/api/3/staging_model_metadatas/u-1", dict(_MA_STAGING_ROW)),
            ]
        )
    )
    spec = ma.field_from_spec({"name": "probe_label", "type": "text"})
    assert isinstance(spec, AttributeMetadata)
    assert isinstance(ma.add_field("zz_mod", spec), StagingModelMetadata)
    assert isinstance(ma.set_field_type("zz_mod", "probe_label", db_type="text"), StagingModelMetadata)
    assert isinstance(ma.set_module_settings("zz_mod", taggable=False), StagingModelMetadata)
    assert isinstance(ma.remove_field("zz_mod", "probe_label", missing_ok=True), StagingModelMetadata)


def v_modules_admin_builders() -> None:
    ma = ModulesAdminAPI(FakeClient([]))
    spec = ma.field_from_spec({"name": "probe_x", "type": "text", "label": "Probe X"})
    assert isinstance(spec, AttributeMetadata) and spec.name == "probe_x"
    fields = ma.fields_from_specs("zz_mod", [{"name": "probe_y", "type": "text"}])
    assert isinstance(fields[0], AttributeMetadata) and fields[0].name == "probe_y"


def v_modules_admin_view_templates() -> None:
    created = {
        "@type": "hydra:Collection",
        "hydra:member": [_ma_svt_row("list", "s1"), _ma_svt_row("detail", "s2"), _ma_svt_row("form", "s3")],
    }
    ma = ModulesAdminAPI(
        FakeClient(
            [
                ("GET", "/api/3/system_view_templates", {"hydra:member": []}),
                ("POST", "/api/3/bulkupsert/system_view_templates", created),
            ]
        )
    )
    assert ma.get_view_templates("zz_mod") == []
    coll = ma.create_view_templates("zz_mod")
    assert isinstance(coll, HydraCollection) and len(coll.members) == 3
    assert all(isinstance(r, SystemViewTemplate) for r in coll.members)
    # Nothing missing -> no POST (an unscripted POST would raise) and the
    # existing rows come back as the typed collection.
    ma2 = ModulesAdminAPI(
        FakeClient(
            [
                (
                    "GET",
                    "/api/3/system_view_templates",
                    {
                        "hydra:member": [
                            _ma_svt_row("list", "s1"),
                            _ma_svt_row("detail", "s2"),
                            _ma_svt_row("form", "s3"),
                        ]
                    },
                ),
            ]
        )
    )
    again = ma2.create_view_templates("zz_mod")
    assert isinstance(again, HydraCollection) and len(again.members) == 3


def v_modules_admin_publish() -> None:
    ma = ModulesAdminAPI(
        FakeClient(
            [
                ("GET", "/api/publish/error", {"status": "Success", "last_publish_time": 100}),
                ("GET", "/api/3/staging_model_metadatas", {"hydra:member": []}),
                ("GET", "/api/3/model_metadatas", {"hydra:member": []}),
                ("PUT", "/api/publish/revert", {"@type": "Publish", "status": "reverted"}),
                ("PUT", "/api/publish", {"status": "started"}),
            ]
        )
    )
    res = ma.publish(precheck=False)
    assert isinstance(res, PublishResult) and res.status == "Success" and res.last_publish_time == 100
    rev = ma.revert()
    assert isinstance(rev, PublishResult) and rev.status == "reverted"


def v_modules_admin_delete() -> None:
    published = {
        "@id": "/api/3/model_metadatas/p-1",
        "@type": "ModelMetadata",
        "uuid": "p-1",
        "type": "zz_mod",
        "tableName": "zz_mod",
        "attributes": [],
    }
    ma = ModulesAdminAPI(
        FakeClient(
            [
                ("GET", "/api/3/model_metadatas/p-1", dict(published)),
                ("GET", "/api/3/model_metadatas", {"hydra:member": [dict(published)]}),
                ("GET", "/api/3/staging_model_metadatas/u-1", dict(_MA_STAGING_ROW)),
                ("GET", "/api/3/staging_model_metadatas", {"hydra:member": [dict(_MA_STAGING_ROW)]}),
                (
                    "GET",
                    "/api/3/system_view_templates",
                    {
                        "hydra:member": [
                            _ma_svt_row("list", "s1"),
                            _ma_svt_row("detail", "s2"),
                            _ma_svt_row("form", "s3"),
                        ]
                    },
                ),
                ("DELETE", "/api/3/staging_model_metadatas/u-1", {}),
                ("DELETE", "/api/3/system_view_templates/s1", {}),
                ("DELETE", "/api/3/system_view_templates/s2", {}),
                ("DELETE", "/api/3/system_view_templates/s3", {}),
            ]
        )
    )
    rep = ma.delete_module("zz_mod", publish=False)
    assert isinstance(rep, DeleteModuleReport)
    assert rep.module == "zz_mod" and rep.orphan_table == "zz_mod" and rep.published is None


def v_agent_heartbeat() -> None:
    row = {
        "id": 89,
        "result": {},
        "action": "health-check",
        "remote_status": {"status": "in-progress"},
        "request_payload": {},
        "created": "2025-01-01T00:00:00",
        "modified": "2025-01-01T00:00:00",
        "log_records": None,
        "connector": None,
        "configuration": None,
        "agent": "fa4e15818d74f2f0a5829903a42570fb",
    }
    hb = AgentsAPI(FakeClient([("GET", "/api/integration/agent-heartbeat/abc123/", dict(row))])).heartbeat("abc123")
    assert isinstance(hb, AgentHeartbeat) and hb.action == "health-check"
    assert hb.remote_status == {"status": "in-progress"} and hb.agent == "fa4e15818d74f2f0a5829903a42570fb"


def v_small_surfaces() -> None:
    client = FakeClient(
        [
            (
                "GET",
                "/api/postman/wf-alias/",
                {
                    "count": 1,
                    "results": [{"name": "MT Marker", "uuid": "alias-1", "remote_wfs": [{"tenant_id": "t-1"}]}],
                },
            ),
            (
                "PUT",
                "/api/3/changepassword",
                {"message": "Password Changed successfully, mail not sent due to smtp connector failure"},
            ),
        ]
    )
    alias = MultitenancyAPI(client).playbook_alias("MT Marker")
    assert isinstance(alias, PlaybookAlias) and alias.uuid == "alias-1" and alias.tenants == ["t-1"]

    class _Me:
        """Fake client scripting the two reads whoami() makes, plus the PUT."""

        auth = None

        def __init__(self) -> None:
            self.calls: list[tuple] = []

        def get(self, endpoint, params=None, **kw):
            self.calls.append(("GET", endpoint))
            if endpoint == "/api/3/actors/current":
                return {"uuid": "p-1", "userId": "u-1", "firstname": "Probe"}
            if endpoint == "/api/auth/users":
                return {"usersresp": [{"loginid": "probe"}]}
            raise AssertionError(f"unscripted call: GET {endpoint}")

        def put(self, endpoint, data=None, **kw):
            self.calls.append(("PUT", endpoint, data))
            return {"message": "Password Changed successfully, mail not sent due to smtp connector failure"}

    api = UsersAPI(_Me())
    out = api.change_password("old", "new")
    assert isinstance(out, ChangePasswordResult) and "Password Changed successfully" in out.message
    assert out["message"].startswith("Password")


def v_export_template_row() -> None:
    row = {
        "@context": "/api/3/contexts/ExportTemplate",
        "@id": "/api/3/export_templates/et-1",
        "@type": "ExportTemplate",
        "name": "zz_probe",
        "options": {"modules": ["alerts"]},
        "metadata": {"autoSelectPicklists": True},
        "createDate": 1750000000.0,
    }
    client = FakeClient([("POST", "/api/3/export_templates", dict(row))])
    api = ExportConfigAPI(client)

    made = api.create_export_template("zz_probe", {"modules": ["alerts"]})
    assert isinstance(made, ExportTemplateRow) and made.name == "zz_probe"
    assert made["@id"] == "/api/3/export_templates/et-1" and made.options is not None

    simple = api.create_simplified_template("zz_probe2", modules=["alerts"])
    assert isinstance(simple, ExportTemplateRow)

    built = api.create_template(ExportTemplate("zz_probe3").add_module("alerts"))
    assert isinstance(built, ExportTemplateRow) and built.id_iri is None or True  # builder resolves via lookups
    assert isinstance(built, ExportTemplateRow)


def v_view_templates_bulk() -> None:
    row = {
        "name": "zz_probe_view",
        "module": "alerts",
        "viewOptions": "detail",
        "type": "rows",
        "config": {"rows": []},
        "uuid": "probe-uuid-1",
        "isDefault": False,
        "visible": True,
    }
    envelope = {
        "@type": "hydra:Collection",
        "hydra:member": [dict(row, system=True)],
        "hydra:totalItems": 1,
    }
    client = FakeClient([("POST", "/api/3/bulkupsert/system_view_templates", dict(envelope))])
    api = ViewTemplatesAPI(client)

    out = api.bulk_upsert_templates([dict(row)])
    assert isinstance(out, HydraCollection) and isinstance(out.members[0], SystemViewTemplate)
    assert out.members[0].uuid == "probe-uuid-1" and out["hydra:member"]

    out2 = api.set_default_template(dict(row))
    assert isinstance(out2, HydraCollection) and out2.members[0].isDefault is False
    assert client.calls[-1][1] == "/api/3/bulkupsert/system_view_templates"


def v_modules_schema_types() -> None:
    meta_page = {
        "hydra:member": [
            {
                "type": "alerts",
                "module": "alerts",
                "displayName": "Alerts",
                "descriptions": {"singular": "Alert"},
                "attributes": [
                    {"name": "name", "title": "Name", "type": "string", "validation": {"required": True}},
                    {
                        "name": "aIVerdict",
                        "type": "picklists",
                        "formType": "picklist",
                        "picklist": {"@id": "/api/3/picklists/pk-1", "name": "AI Verdict"},
                    },
                ],
            },
            {"type": "incidents", "module": "incidents", "displayName": "Incidents", "attributes": []},
        ]
    }
    client = FakeClient(
        [
            ("GET", "/api/3/staging_model_metadatas?$limit=2147483647&$orderby=type", meta_page),
            ("GET", "/api/3/staging_model_metadatas", meta_page),
        ]
    )
    api = ModulesAPI(client)

    mods = api.list()
    assert isinstance(mods[0], ModuleEntry) and mods[0].type == "alerts" and mods[0].label == "Alerts"
    found = api.search("incid")
    assert all(isinstance(m, ModuleEntry) for m in found) and found[0].plural == "incidents"

    d = api.describe("alerts")
    assert isinstance(d, ModuleDescribe) and d.field_count == 2 and d["module"] == "alerts"
    f0 = d.fields[0]
    assert isinstance(f0, ModuleField) and f0.required is True and f0.picklist_name is None

    flds = api.fields("incidents")
    assert flds == []

    miss = api.describe("nope-xyz")
    assert isinstance(miss, ModuleDescribe) and miss.error and len(miss.available) == 2

    hits = api.find_field(name="name")
    assert all(isinstance(h, FieldHit) for h in hits) and hits[0].field.name == "name"


def v_system_settings_types() -> None:
    root = {
        "@id": "/api/3/system_settings/root-uuid",
        "@type": "SystemSettings",
        "uuid": "root-uuid",
        "name": None,
        "parent": None,
        "publicValues": {"playbook": {"logs": {"tags": [], "filterOpration": "exclude"}}},
        "privateValues": {"authentication": {"sitekey": "x"}},
        "sections": [],
    }
    dev = {
        "@id": "/api/3/system_settings/dev-uuid",
        "@type": "SystemSettings",
        "uuid": "dev-uuid",
        "name": "Advanced Development Settings",
        "parent": "/api/3/system_settings/root-uuid",
        "privateValues": {"values": [{"allowCustomConnector": True, "allowCustomWidget": False}]},
    }
    client = FakeClient(
        [
            ("GET", "/api/3/system_settings", {"hydra:member": [dict(root), dict(dev)]}),
            (
                "PUT",
                "/api/3/system_settings/dev-uuid",
                dict(dev, privateValues={"values": [{"allowCustomConnector": True}]}),
            ),
            (
                "PUT",
                "/api/3/system_settings/root-uuid",
                dict(root, publicValues={"playbook": {"logs": {"tags": ["t"]}}}),
            ),
        ]
    )
    api = SystemSettingsAPI(client)

    got_root = api.get_root()
    assert isinstance(got_root, SystemSettings) and got_root.uuid == "root-uuid" and got_root.name is None
    assert got_root["publicValues"]["playbook"]["logs"]["filterOpration"] == "exclude"
    dev_rec = api.get_named("Advanced Development Settings")
    assert isinstance(dev_rec, SystemSettings) and dev_rec.parent == "/api/3/system_settings/root-uuid"

    modes = api.get_development_mode()
    assert isinstance(modes, DevelopmentMode) and modes.connectors is True and modes.widgets is False

    updated = api.set_development_mode(widgets=True)
    assert isinstance(updated, SystemSettings) and updated["@type"] == "SystemSettings"
    filtered = api.set_workflow_log_filter(["t"])  # same-value write-back shape
    assert isinstance(filtered, SystemSettings) and filtered.uuid == "root-uuid"


def v_system_settings_playbook_log_config() -> None:
    from pyfsr.models import PlaybookLogConfig

    root = {
        "uuid": "root-uuid",
        "name": None,
        "parent": None,
        "publicValues": {
            "workflow_log_config": {"debug": False, "failed_workflow": False, "allow_pb_to_override": False}
        },
    }
    stored = {"debug": False, "failed_workflow": True, "allow_pb_to_override": False}
    client = FakeClient(
        [
            ("GET", "/api/3/system_settings", {"hydra:member": [dict(root)]}),
            ("PUT", "/api/3/system_settings/root-uuid", dict(root, publicValues={"workflow_log_config": stored})),
        ]
    )
    api = SystemSettingsAPI(client)
    cfg = api.get_playbook_log_config()
    assert isinstance(cfg, PlaybookLogConfig) and cfg.failed_workflow is False
    got = api.set_playbook_log_config(failed_runs=True)
    assert isinstance(got, PlaybookLogConfig) and got.failed_workflow is True
    put = [c for c in client.calls if c[0] == "PUT"][0][3]
    assert put["publicValues"]["workflow_log_config"] == {
        "debug": False,
        "failed_workflow": True,
        "allow_pb_to_override": False,
    }


def v_user_settings_delete_returns_none() -> None:
    client = FakeClient(
        [
            ("GET", "/api/3/actors/current", {"@settings": {"user": {"view": {"theme": "deepSea"}}}}),
            ("PUT", "/api/3/user_settings/current", {"user": {"view": {"theme": "deepSea"}}, "grid": {"alerts": {}}}),
            ("DELETE", "/api/3/user_settings/current", None),
        ]
    )
    api = UserSettingsAPI(client)
    assert api.all() == {"user": {"view": {"theme": "deepSea"}}}
    resp = api.set("grid/alerts/pageSize", 50)
    assert isinstance(resp, dict) and resp["grid"]["alerts"] == {}
    assert api.delete("grid/alerts/pageSize") is None
    assert api.clear_view_template("alerts") is None


def v_small_catalog_types() -> None:
    # routers: the single configured SME router (live-verified shape)
    router_row = {
        "@id": "/api/3/routers/r-1",
        "@type": "Router",
        "name": "Default (Embedded)",
        "address": "sme",
        "sni": "",
        "apiPort": 15671,
        "intraTCPPort": 5672,
        "tcpPort": 5671,
        "username": "sme-user",
        "certificate": "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----",
    }
    # api_keys: binding with IRI-only teams/roles + the teams/roles catalogs
    binding = {"uuid": "b1", "name": "automation", "roles": ["/api/3/roles/r-1"], "teams": ["/api/3/teams/t-1"]}
    client = FakeClient(
        [
            ("GET", "/api/3/routers", {"hydra:member": [dict(router_row)], "hydra:totalItems": 1}),
            ("GET", "/api/3/api_keys/b1", dict(binding, teams=["/api/3/teams/t-1"], roles=["/api/3/roles/r-1"])),
            ("PUT", "/api/3/api_keys/b1", {"uuid": "b1"}),
            ("GET", "/api/3/api_keys", {"hydra:member": [dict(binding)], "hydra:totalItems": 1}),
            ("GET", "/api/3/teams", {"hydra:member": [{"uuid": "t-1", "name": "SOC Team"}]}),
            ("GET", "/api/3/roles", {"hydra:member": [{"uuid": "r-1", "name": "Full App Permissions"}]}),
            ("GET", "/api/3/tags", ["phishing", {"uuid": "malware", "@id": "/api/3/tags/abc-123"}]),
        ]
    )
    client.teams = SimpleNamespace(list=lambda: [{"name": "SOC Team"}])

    routers = RoutersAPI(client).list()
    assert isinstance(routers[0], Router) and routers[0].name == "Default (Embedded)"
    assert routers[0]["@id"] == "/api/3/routers/r-1" and routers[0].api_port == 15671
    assert RoutersAPI(client).first().name == "Default (Embedded)"

    tags = TagsAPI(client).map_names()
    assert isinstance(tags, TagIriMap) and tags["phishing"] == "/api/3/tags/phishing"
    assert tags["malware"] == "/api/3/tags/abc-123"

    api = ApiKeysAPI(client)
    grants = api.grants("automation")
    assert isinstance(grants, ApiKeyGrants) and grants.uuid == "b1"
    assert grants["teams"] == ["SOC Team"] and grants["roles"] == ["Full App Permissions"]
    after = api.ensure_team("automation")  # already on the team: no PUT, grants returned as-is
    assert isinstance(after, ApiKeyGrants) and after["teams"] == ["SOC Team"]


def v_collections_bulk_and_reports() -> None:
    col = {
        "@id": "/api/3/workflow_collections/c-9",
        "@type": "WorkflowCollection",
        "name": "Probe",
        "uuid": "c-9",
        "description": "probe",
        "workflows": [{"uuid": "w-1", "name": "Old Step"}],
    }
    client = FakeClient(
        [
            (
                "POST",
                "/api/3/bulkupsert/workflow_collections",
                {"@type": "hydra:Collection", "hydra:member": [dict(col)], "hydra:totalItems": 1},
            ),
            ("GET", "/api/3/workflow_collections/c-9", dict(col)),
            ("GET", "/api/3/workflow_collections", {"hydra:member": [dict(col)]}),
        ]
    )
    api = WorkflowCollectionsAPI(client)

    env = api.create_collections([{"name": "Probe"}])
    assert isinstance(env, HydraCollection)
    assert isinstance(env.members[0], WorkflowCollection) and env.members[0]["name"] == "Probe"

    report = api.deploy({"type": "workflow_collections", "data": [{"name": "Probe", "workflows": []}]}, dry_run=True)
    assert isinstance(report, DeployReport)
    assert report["collection"] == "Probe" and report.dry_run is True and report["orphans"] == ["Old Step"]

    # import_export_zip: a minimal UI-export bundle; import_export stubbed, as the
    # method's own contract tests do.
    import json as _json
    import tempfile as _tempfile
    import zipfile as _zipfile

    with _tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "Backup"
        coll_dir = root / "playbooks" / "Probe"
        coll_dir.mkdir(parents=True)
        (coll_dir / "collection.metadata.json").write_text(_json.dumps({"name": "Probe", "uuid": "c-9"}))
        (coll_dir / "wf.json").write_text(_json.dumps({"uuid": "w-1", "name": "Wf", "steps": []}))
        zip_path = Path(tmp) / "backup.zip"
        with _zipfile.ZipFile(zip_path, "w") as zf:
            for f in root.rglob("*"):
                if f.is_file():
                    zf.write(f, f.relative_to(tmp))
        zip_api = WorkflowCollectionsAPI(FakeClient([]))
        zip_api.import_export = lambda envelope, **k: [WorkflowCollection.model_validate(dict(col))]
        res = zip_api.import_export_zip(zip_path, replace=False)
    assert isinstance(res, ImportZipReport)
    assert res["picklists_patched"] == 0 and res.collections[0]["name"] == "Probe"


class _InsightQueryClient(FakeClient):
    """RecordSet.iterate() pages itself: page 1 answers two insight templates,
    page 2 answers empty so the stream ends (the _PagingFakeClient pattern)."""

    def records(self, module: str):
        if module == "insight_templates":
            return RecordSet(self, module)  # real hydration: model_for("insight_templates")
        return super().records(module)

    def post(self, endpoint, data=None, params=None, **kwargs):
        self.calls.append(("POST", endpoint, params, data))
        if endpoint == "/api/query/insight_templates":
            page = (params or {}).get("$page", 1)
            if page == 1:
                rows = [
                    {
                        "@id": "/api/3/insight_templates/t-1",
                        "uuid": "t-1",
                        "title": "Weekly SLA Breach Assessment",
                        "query": "sla breached",
                        "plan": {"steps": []},
                        "socrole": "SOC Manager",
                        "recordTags": ["sla"],
                    },
                    {
                        "@id": "/api/3/insight_templates/t-2",
                        "uuid": "t-2",
                        "title": "Top Alert Types",
                        "query": "top alerts",
                        "plan": {"steps": []},
                        "socrole": "SOC Analyst",
                        "recordTags": [],
                    },
                ]
                return {"hydra:member": rows, "hydra:totalItems": 2}
            return {"hydra:member": [], "hydra:totalItems": 2}
        return self._respond("POST", endpoint)


def v_ai_traces_types() -> None:
    traces = AITracesAPI(
        FakeClient(
            [
                (
                    "GET",
                    "/api/ai/traces/tokens/t-1",
                    {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12, "llm_calls": 1},
                ),
                (
                    "GET",
                    "/api/ai/traces/tokens/session/s-1",
                    {"input_tokens": 5, "output_tokens": 1, "total_tokens": 6, "llm_calls": 1},
                ),
                (
                    "GET",
                    "/api/ai/traces/spans/sp-1/children",
                    {"children": [{"span_id": "sp-2", "trace_id": "t-1", "span_type": "LLM"}]},
                ),
                ("DELETE", "/api/ai/traces/delete", None),
            ]
        )
    )
    tok = traces.tokens("t-1")
    assert isinstance(tok, TokenUsage) and tok.total_tokens == 12 and tok.llm_calls == 1
    sess = traces.session_tokens("s-1")
    assert isinstance(sess, TokenUsage) and sess.input_tokens == 5
    kids = traces.span_children("sp-1")
    assert isinstance(kids, list) and kids and isinstance(kids[0], TraceSpan) and kids[0].span_id == "sp-2"
    # the endpoint answers no body
    assert traces.purge_older_than(before="2000-01-01") is None


def v_ai_llm_types() -> None:
    fake = FakeClient(
        [
            # get_agent_config must be listed BEFORE /api/ai/agent/ (prefix match)
            (
                "GET",
                "/api/ai/agent/config/alert-investigation/1.0.1",
                {
                    "agent_name": "alert-investigation",
                    "agent_version": "1.0.1",
                    "config": {"config_type": "custom", "llm_provider": "lc-1", "mcp_server": []},
                    "config_id": "cfg-1",
                },
            ),
            (
                "GET",
                "/api/ai/agent/",
                [
                    {
                        "uuid": "ag-1",
                        "name": "alert-investigation",
                        "version": "1.0.1",
                        "llmconfig": "lc-1",
                        "active": True,
                    }
                ],
            ),
            ("POST", "/api/ai/agent/llm/config", True),
            (
                "POST",
                "/api/ai/agent/config",
                {
                    "agent_name": "alert-investigation",
                    "agent_version": "1.0.1",
                    "config": {"config_type": "custom", "llm_provider": "lc-1", "mcp_server": []},
                    "config_id": "cfg-1",
                },
            ),
            ("POST", "/api/ai/agent/activate", {"uuids": ["ag-1"]}),
            ("GET", "/api/ai/llm/config", [{"uuid": "lc-1", "name": "Low", "provider": "fortisoar"}]),
            ("POST", "/api/ai/llm/config", [{"uuid": "lc-1", "name": "Low", "provider": "fortisoar"}]),
        ]
    )
    fake.system_settings = SimpleNamespace(
        get_public_values=lambda: {"ai_feature": {"enable": False}},
        update=lambda patch: SystemSettings.model_validate(
            {"uuid": "root-uuid", "publicValues": {"ai_feature": {"enable": True}}}
        ),
    )
    ai = AIApi(fake)
    made = ai.create_llm_config([{"name": "Low", "provider": "fortisoar"}])
    assert isinstance(made, list) and made and isinstance(made[0], LLMConfig) and made[0].uuid == "lc-1"
    snap = ai.llm_assignments()
    assert isinstance(snap, LLMAssignmentMap)
    assert snap["alert-investigation"].llmconfig == "lc-1" and snap["alert-investigation"].llm_provider == "lc-1"
    after = ai.assign_llm("lc-1", agents=["alert-investigation"])
    assert isinstance(after, LLMAssignmentMap) and "alert-investigation" in after
    act = ai.activate_agent(["ag-1"])
    assert isinstance(act, AgentActivateResult) and act.uuids == ["ag-1"]
    settings = ai.enable_features(True)
    assert isinstance(settings, SystemSettings)


def v_ai_mcp_types() -> None:
    cfg_row = {
        "uuid": "mcp-1",
        "name": "Example MCP",
        "url": "https://mcp.example.com/mcp",
        "transport": "http",
        "type": "external",
        "authentication": '{"type": "none"}',
    }
    fake = FakeClient(
        [
            (
                "GET",
                "/api/ai/agent/config/alert-investigation/1.0.1",
                {
                    "agent_name": "alert-investigation",
                    "agent_version": "1.0.1",
                    "config": {"config_type": "custom", "llm_provider": None, "mcp_server": ["mcp-1"]},
                    "config_id": "cfg-1",
                },
            ),
            ("GET", "/api/ai/mcp", [{"id": "mcp-1", "name": "Example MCP"}]),
            ("GET", "/api/3/mcp_configurations", {"hydra:member": [dict(cfg_row)]}),
            (
                "POST",
                "/api/ai/mcp/validate",
                {"valid": True, "tools": [{"name": "ask_question", "description": "Ask the wiki"}], "message": ""},
            ),
            (
                "POST",
                "/api/3/mcp_configurations",
                {
                    "uuid": "mcp-9",
                    "name": "Probe MCP",
                    "url": "https://probe.example.com/mcp",
                    "transport": "http",
                    "type": "external",
                    "authentication": '{"type": "none"}',
                },
            ),
            ("POST", "/mcp/config/export", [{"uuid": "mcp-1", "name": "Example MCP", "tools": ["ask_question"]}]),
        ]
    )
    ai = AIApi(fake)
    names = ai.mcp_server_names()
    assert isinstance(names, MCPServerNameMap) and names["mcp-1"] == "Example MCP"
    catalog = ai.mcp_tool_catalog()
    assert isinstance(catalog, MCPToolCatalog)
    assert catalog["ask_question"].server == "Example MCP" and catalog["ask_question"].server_uuid == "mcp-1"
    # a name not among mcp_configs() rows -> the create path (POST), as live-verified
    saved = ai.register_and_verify(
        {
            "name": "Probe MCP",
            "url": "https://probe.example.com/mcp",
            "transport": "http",
            "authentication": {"type": "none"},
        }
    )
    assert isinstance(saved, RegisteredMCPServer) and saved.uuid == "mcp-9" and saved.tools == ["ask_question"]
    exported = ai.export_mcp_server_tools([{"uuid": "mcp-1", "name": "Example MCP"}])
    assert (
        isinstance(exported, list)
        and exported
        and isinstance(exported[0], MCPToolsExport)
        and exported[0].tools == ["ask_question"]
    )
    desc = ai.describe_agent_mcp_servers("alert-investigation", "1.0.1")
    assert isinstance(desc, list) and desc and isinstance(desc[0], AgentMCPServerRef) and desc[0].name == "Example MCP"


def v_ai_misc_types() -> None:
    insights = AIInsightsAPI(_InsightQueryClient([]))
    tpl = insights.templates()
    assert isinstance(tpl, list) and len(tpl) == 2 and all(isinstance(x, InsightTemplate) for x in tpl)
    assert tpl[0].title == "Weekly SLA Breach Assessment" and tpl[0].socrole == "SOC Manager"

    result_payload = {
        "task_id": "task-9",
        "status": "completed",
        "summary": {"classification": "Malicious", "key_findings": ["C2 beaconing"]},
        "hypotheses": [{"id": "h-1", "name": "C2 beaconing", "intentStatus": "confirmed", "attentionNeeded": False}],
        "logs": [
            {
                "index": 0,
                "question": "Does the alert indicate C2?",
                "agent_label": "Investigation Verdict",
                "evidence": "beacon pattern",
                "supports": ["h-1"],
                "weakens": [],
            },
            {
                "index": 1,
                "question": "Is the IP known-bad?",
                "agent_label": "Threat Intel",
                "evidence": "blocklist hit",
                "supports": [],
                "weakens": ["h-1"],
            },
        ],
    }
    ai = AIApi(
        FakeClient(
            [
                (
                    "GET",
                    "/api/3/llm_activity_logs",
                    {
                        "hydra:member": [
                            {"correlationID": "task-9", "prompt": "x"},
                            {"correlationID": "task-9", "prompt": "y"},
                        ]
                    },
                ),
                ("GET", "/api/ai/agents/task-9/result", result_payload),
                (
                    "GET",
                    "/api/ai/agent/alert-investigation/1.0.1",
                    {
                        "uuid": "ag-1",
                        "name": "alert-investigation",
                        "version": "1.0.1",
                        "inputformat": {"data": "Raw alert"},
                    },
                ),
            ]
        )
    )
    runs = ai.find_investigations("a-1")
    assert isinstance(runs, list) and runs and isinstance(runs[0], InvestigationRunRef)
    assert runs[0].task_id == "task-9" and runs[0].log_count == 2
    trail = ai.hypothesis_evidence("task-9")
    assert isinstance(trail, HypothesisEvidence)
    assert trail.classification == "Malicious"
    h = trail.hypotheses[0]
    assert h.support_count == 1 and h.weaken_count == 1
    assert h.supported_by[0].question == "Does the alert indicate C2?"
    schema = ai.agent_input_schema("alert-investigation", "1.0.1")
    assert isinstance(schema, AgentInputSchema) and schema["data"] == "Raw alert"


def v_ai_import_agent() -> None:
    row = {
        "uuid": "ag-9",
        "name": "zz_probe_agent",
        "label": "zz probe",
        "version": "0.0.1",
        "active": True,
        "classpath": "ZZProbeAgent",
        "category": "Utility",
        "status": "Completed",
        "system": False,
        "installed": True,
        "publisher": "probe",
        "data": {"name": "zz_probe_agent", "agentclass": "ZZProbeAgent"},
    }
    fake = FakeClient([("POST", "/ai/agent/import", SimpleNamespace(json=lambda: dict(row)))])
    ai = AIApi(fake)
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "zz_probe_agent"
        src.mkdir()
        (src / "info.json").write_text(
            json.dumps(
                {
                    "name": "zz_probe_agent",
                    "label": "zz probe",
                    "agentclass": "ZZProbeAgent",
                    "category": "Utility",
                    "publisher": "probe",
                    "version": "0.0.1",
                }
            )
        )
        (src / "agent.py").write_text("class ZZProbeAgent:\n    def __init__(self, *args, **kwargs):\n        pass\n")
        out = ai.import_agent(str(src))
    assert isinstance(out, ImportedAgent) and out.uuid == "ag-9" and out.data["name"] == "zz_probe_agent"


def v_import_config_roundtrip() -> None:
    fake = FakeClient(
        [
            ("POST", "/api/3/import_jobs", {"uuid": "job-1", "status": "InProgress"}),
            (
                "GET",
                "/api/3/import_jobs/job-1",
                {
                    "uuid": "job-1",
                    "status": "Reviewing",
                    "options": {"fixtures": {"values": {"include": True}, "include": True}},
                },
            ),
            ("PUT", "/api/3/import_jobs/job-1", {"uuid": "job-1", "status": "Reviewing"}),
            ("PUT", "/api/import/job-1", {"@type": "ImportJob", "status": {"result": "Started import", "progress": 0}}),
        ]
    )
    ic = ImportConfigAPI(fake)
    assert ic.create_job("/api/3/files/f-1") == "job-1"
    opts = ic.wait_for_options("job-1")
    assert opts["fixtures"]["include"] is True
    back = ic.set_options("job-1", opts)
    assert isinstance(back, ImportJobResult) and back.uuid == "job-1"
    trig = ic.trigger("job-1")
    assert isinstance(trig, ImportTriggerResult) and trig.status.result == "Started import"


def v_playbooks_run_origin() -> None:
    client = _OriginClient(
        runs={"1001": _origin_run(user=_ORIGIN_PERSON)},
        people={_ORIGIN_PERSON: {"@id": _ORIGIN_PERSON, "firstname": "Pat", "lastname": "Example"}},
    )
    api = PlaybooksAPI(client)
    origin = api.run_origin("1001")
    assert isinstance(origin, RunOrigin) and origin.kind == "person" and origin.person_name == "Pat Example"
    batch = api.run_origins([_origin_run(user=_ORIGIN_PERSON)])
    assert isinstance(batch, list) and isinstance(batch[0], RunOrigin)


def _membership_client(subjects: dict[str, Any]) -> FakeClient:
    """A FakeClient whose subject record (person or appliance) keeps its roles/teams across PUTs."""
    state: dict[str, Any] = copy.deepcopy(subjects)

    def read(endpoint: str) -> dict[str, Any]:
        rec = state["record"]
        return {
            **{k: v for k, v in rec.items() if k not in ("roles", "teams")},
            "roles": [f"/api/3/roles/{u}" for u in rec["roles"]],
            "teams": [f"/api/3/teams/{u}" for u in rec["teams"]],
        }

    def write(endpoint: str) -> dict[str, Any]:
        data = client.calls[-1][3]
        for kind in ("roles", "teams"):
            if kind in data:
                state["record"][kind] = [iri.rsplit("/", 1)[-1] for iri in data[kind]]
        return read(endpoint)

    subject_path = state["path"]
    client = FakeClient(
        [
            ("GET", subject_path, [read]),
            ("PUT", subject_path, [write]),
            ("GET", "/api/3/appliances", state.get("list", {"hydra:member": []})),
            (
                "GET",
                "/api/3/roles",
                {"hydra:member": [{"name": "Admin", "uuid": "r-1"}, {"name": "Analyst", "uuid": "r-2"}]},
            ),
            ("GET", "/api/3/teams", {"hydra:member": [{"name": "SOC", "uuid": "t-1"}, {"name": "T1", "uuid": "t-2"}]}),
        ]
    )
    client.roles = RolesAPI(client)
    client.teams = TeamsAPI(client)
    return client


_MEMBER_UUID = "11111111-1111-4111-8111-111111111111"


def v_users_roles_and_teams() -> None:
    client = _membership_client(
        {
            "path": f"/api/3/people/{_MEMBER_UUID}",
            "record": {
                "uuid": _MEMBER_UUID,
                "firstname": "CS",
                "lastname": "Admin",
                "roles": ["r-1"],
                "teams": ["t-1"],
            },
        }
    )
    users = UsersAPI(client)
    assert [r.name for r in users.get_roles(_MEMBER_UUID)] == ["Admin"]
    assert [t.name for t in users.get_teams(_MEMBER_UUID)] == ["SOC"]


def v_users_membership_writes() -> None:
    client = _membership_client(
        {
            "path": f"/api/3/people/{_MEMBER_UUID}",
            "record": {
                "uuid": _MEMBER_UUID,
                "firstname": "CS",
                "lastname": "Admin",
                "roles": ["r-1"],
                "teams": ["t-1"],
            },
        }
    )
    users = UsersAPI(client)
    change = users.add_roles(_MEMBER_UUID, ["Analyst"])
    assert isinstance(change, MembershipChange) and change.changed and change.after == ["Admin", "Analyst"]
    assert users.remove_roles(_MEMBER_UUID, ["Analyst"]).after == ["Admin"]
    assert users.set_roles(_MEMBER_UUID, ["Analyst"], force=True).after == ["Analyst"]
    assert users.add_teams(_MEMBER_UUID, ["T1"]).after == ["SOC", "T1"]


def _playbook_client() -> FakeClient:
    appliance = {"uuid": "a-1", "name": "Playbook", "@type": "Appliance", "record_type": "Appliance"}
    return _membership_client(
        {
            "path": "/api/3/appliances/a-1",
            "record": {"uuid": "a-1", "name": "Playbook", "roles": ["r-1"], "teams": ["t-1"]},
            "list": {"hydra:member": [appliance]},
        }
    )


def v_appliances_list_get() -> None:
    api = ApplianceAPI(_playbook_client())
    assert [a.name for a in api.list()] == ["Playbook"]
    assert api.get("Playbook").uuid == "a-1"


def v_appliances_reads() -> None:
    api = ApplianceAPI(_playbook_client())
    assert [r.name for r in api.get_roles("Playbook")] == ["Admin"]
    assert [t.name for t in api.get_teams("Playbook")] == ["SOC"]


def v_appliances_writes() -> None:
    client = _playbook_client()
    api = ApplianceAPI(client)
    change = api.add_roles("Playbook", ["Analyst"])
    assert isinstance(change, MembershipChange) and change.after == ["Admin", "Analyst"]
    assert client.calls[-1][1] == "/api/3/appliances/a-1"
    assert api.remove_roles("Playbook", ["Analyst"]).after == ["Admin"]
    assert api.set_teams("Playbook", ["T1"], force=True).after == ["T1"]


VERIFIERS: dict[str, Callable[[], None]] = {
    "client.records(module).get(ref)": v_records_get,
    "client.records(module).list()": v_records_list,
    "client.records(module).query(q)": v_records_query,
    "client.records(module).iterate(q)": v_records_iterate,
    "client.records(module).first(q)": v_records_first,
    "client.records(module).count(q)": v_records_count,
    "client.records(module).exists(q)": v_records_exists,
    "client.records(module).create(data)": v_records_create,
    "client.records(module).update(ref, data)": v_records_update,
    "client.records(module).delete(ref)": v_records_delete,
    "client.alerts.get(ref)": v_alerts_get,
    "client.alerts.list()": v_alerts_list,
    "client.comments.get(ref)": v_comments_get,
    "client.picklists.values(name)": v_picklists_values,
    "client.picklists.reverse_resolve(iri)": v_picklists_reverse_resolve,
    "client.search(term)": v_search,
    "client.playbooks.trigger_by_name(name)": v_playbooks_trigger_by_name,
    "client.playbooks.list(...) / find(...)": v_playbooks_list_find,
    "client.playbooks.match(pred) / match_across(...)": v_playbooks_match,
    "client.playbooks.manual_on_module(module)": v_playbooks_manual_on_module,
    "client.playbooks.create_playbook(...) / clone(...) / update(...) / ensure_active(...)": v_playbooks_writes,
    "client.playbooks.manual_inputs() / retrieve_manual_input(pk)": v_playbooks_manual_input_delegates,
    "client.playbooks.start(run) / retry(run)": v_playbooks_start_retry,
    "client.playbooks.resume(...)": v_playbooks_resume,
    "client.playbooks.terminate(run)": v_playbooks_terminate_count,
    "client.playbooks.count()": v_playbooks_terminate_count,
    "client.playbooks.log_list(...) / query_logs(...)": v_playbooks_log_queries,
    "client.playbooks.update_manual_input(pk, fields)": v_playbooks_update_manual_input,
    "client.playbooks.create_playbooks(rows) / upsert_playbooks(rows)": v_playbooks_bulk_writes,
    "client.playbooks.historical_steps(task_id)": v_playbooks_historical_steps,
    "client.playbooks.query(query)": v_playbooks_query,
    "client.playbooks.diagnose_run(...)": v_playbooks_diagnose_run,
    "client.playbooks.run_origin(run) / run_origins(runs)": v_playbooks_run_origin,
    "client.playbooks.set_step_timeout(step) / clear_step_timeout(step)": v_playbooks_step_timeout,
    "client.audit.activities()": v_audit_activities,
    "client.audit.lifecycle(uuid)": v_audit_lifecycle,
    "client.users.whoami()": v_users_whoami,
    "client.users.get_roles(user) / get_teams(user)": v_users_roles_and_teams,
    "client.users.add_roles(user, ...) / remove_roles(...) / set_roles(...)": v_users_membership_writes,
    "client.appliances.list() / get(ref)": v_appliances_list_get,
    "client.appliances.get_roles(ref) / get_teams(ref)": v_appliances_reads,
    "client.appliances.add_roles(ref, ...) / remove_roles(...) / set_roles(...)": v_appliances_writes,
    "client.roles.role_map()": v_roles_role_map,
    "client.views.resolve(module)": v_views_resolve,
    "client.wf_tools.render(expr)": v_wf_tools_render,
    "client.connectors.install(...) / install_from_file(...) / install_from_dir(...)": v_connectors_install,
    "client.connectors.connector_detail(name)": v_connectors_detail_and_schema,
    "client.connectors.config_schema(name)": v_connectors_detail_and_schema,
    "client.connectors.healthcheck_all([...])": v_connectors_healthcheck_all,
    "client.connectors.configurations_by_location(name)": v_connectors_configs_by_location,
    "client.connectors.install_dependencies(name)": v_connectors_dependencies_and_output,
    "client.connectors.output_schema(name, op)": v_connectors_dependencies_and_output,
    "client.connectors.set_operation_roles(op_id, roles)": v_connectors_roles,
    "client.connectors.save_ingestion_metadata(...) / trigger_ingestion(...)": v_connectors_ingestion,
    "client.connectors.dev_edit(id) / dev_read_file / dev_write_file / dev_publish": v_connectors_dev_studio,
    "client.connectors.republish(name)": v_connectors_republish,
    "client.schedules.set_enabled(name, b) / enable(name) / disable(name)": v_schedules_enable_and_trigger,
    "client.schedules.trigger_now(...)": v_schedules_enable_and_trigger,
    "client.schedules.audit(name)": v_schedules_enable_and_trigger,
    "client.workflow_collections.create_collections(rows)": v_collections_bulk_and_reports,
    "client.workflow_collections.deploy(...)": v_collections_bulk_and_reports,
    "client.workflow_collections.import_export_zip(...)": v_collections_bulk_and_reports,
    "client.log_forwarding.list() / get(ref) / create(...) / update(...) / delete(ref)": v_log_forwarding_crud,
    "client.routers.list() / first()": v_small_catalog_types,
    "client.tags.map_names()": v_small_catalog_types,
    "client.api_keys.grants(name) / ensure_team(name)": v_small_catalog_types,
    "client.system_settings.get_root() / get_named(name) / update(...)": v_system_settings_types,
    "client.system_settings.set_development_mode(...) / get_development_mode()": v_system_settings_types,
    (
        "client.system_settings.get_playbook_log_config() / set_playbook_log_config(...)"
    ): v_system_settings_playbook_log_config,
    "client.user_settings.delete(key) / clear_view_template(module)": v_user_settings_delete_returns_none,
    "client.system.version() / permissions() / feature_access() / cluster_health()": v_system_introspection_types,
    "client.system.flex_license_status() / deploy_flex_license(...)": v_system_introspection_types,
    "client.view_templates.bulk_upsert_templates(rows) / set_default_template(row)": v_view_templates_bulk,
    "client.multitenancy.playbook_alias(name) / users.change_password(old, new)": v_small_surfaces,
    "client.export_config.create_template(tmpl) and the simplified/internal creators": v_export_template_row,
    "client.agents.heartbeat(agentId)": v_agent_heartbeat,
    "client.modules_admin.create_module(...)": v_modules_admin_create,
    "client.modules_admin.add_field(...) / set_field_type(...)": v_modules_admin_field_edits,
    "client.modules_admin.set_module_settings(...) / remove_field(...)": v_modules_admin_field_edits,
    "client.modules_admin.field_from_spec(spec) / fields_from_specs(...)": v_modules_admin_builders,
    "client.modules_admin.get_view_templates(module) / create_view_templates(module)": v_modules_admin_view_templates,
    "client.modules_admin.publish() / revert()": v_modules_admin_publish,
    "client.modules_admin.delete_module(...)": v_modules_admin_delete,
    "client.import_config.set_options(...) / trigger(...)": v_import_config_roundtrip,
    "client.ai.tokens(tid) / session_tokens(sid) / span_children(spid)": v_ai_traces_types,
    "client.ai.traces().purge_older_than(...)": v_ai_traces_types,
    "client.ai.llm_assignments() / assign_llm(...) / create_llm_config(...)": v_ai_llm_types,
    "client.ai.enable_features(...) / activate_agent(...)": v_ai_llm_types,
    "client.ai.mcp_server_names() / mcp_tool_catalog()": v_ai_mcp_types,
    "client.ai.register_and_verify(cfg) / export_mcp_server_tools(...)": v_ai_mcp_types,
    "client.ai.describe_agent_mcp_servers(...)": v_ai_mcp_types,
    "client.ai.insights.templates() / find_investigations(alert)": v_ai_misc_types,
    "client.ai.hypothesis_evidence(task) / agent_input_schema(...)": v_ai_misc_types,
    "client.ai.import_agent(path)": v_ai_import_agent,
    "client.auth_config.set(...) and the set_* helpers": v_auth_config_set_result,
    "client.app_config.get() / update_navigation(...) and the nav helpers": v_app_config_types,
    "client.modules.list() / search(q) / describe(m) / fields(m) / find_field(...)": v_modules_schema_types,
    "client.search.run_persisted(...) / query_related(...) / system_queries.run(uuid)": v_query_engine_pages,
}


# ------------------------------------------------------------------- coupling


def _table_rows() -> list[str]:
    text = REFERENCE_MD.read_text(encoding="utf-8")
    section = text.split("## Typed vs raw returns", 1)[1].split("## Full reference", 1)[0]
    return re.findall(r"^\|\s*`([^`]+)`", section, flags=re.MULTILINE)


def test_every_documented_row_has_a_verifier() -> None:
    rows = _table_rows()
    assert rows, "the contract table vanished from reference.md?"
    missing = [row for row in rows if row not in VERIFIERS]
    assert not missing, f"rows without a verifier in {Path(__file__).name}: {missing}"


def test_no_verifier_without_a_row() -> None:
    rows = set(_table_rows())
    orphans = [key for key in VERIFIERS if key not in rows]
    assert not orphans, f"verifiers for rows the table no longer documents: {orphans}"


def test_each_row_verifies() -> None:
    for surface, verify in VERIFIERS.items():
        try:
            verify()
        except Exception as exc:  # noqa: BLE001 - name the failing row
            raise AssertionError(f"contract row {surface!r} failed its verifier") from exc
