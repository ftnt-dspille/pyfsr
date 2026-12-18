"""Scenario 2/3 gaps: connector failure shape, healthcheck on save, auto-answer by rendered title,
investigation error text, playbook tags, Content Hub category list."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from pyfsr.api.ai import AIApi
from pyfsr.api.connectors import ConnectorsAPI
from pyfsr.api.playbooks import PlaybooksAPI
from pyfsr.exceptions import APIError
from pyfsr.models import ConnectorVersionInfo, ExecuteResult


def test_execute_result_error_reads_the_failure_text():
    bad = ExecuteResult.model_validate({"Error message": "Unauthorized: failed with status code 400"})
    assert not bad.ok and "Unauthorized" in bad.error
    good = ExecuteResult.model_validate({"status": "Success", "data": {"a": 1}})
    assert good.ok and good.error is None
    assert ExecuteResult.model_validate({"status": "Failed", "message": "boom"}).error == "boom"
    assert ExecuteResult.model_validate({}).error == "no status returned"


def test_execute_raise_on_error():
    class C:
        def post(self, url, data=None, **kw):
            return {"Error message": "Unauthorized"}

    api = ConnectorsAPI(C())
    api.resolve_version = lambda c: "1.0.0"  # type: ignore[method-assign]
    api._agent_bound_target = lambda *a, **k: None  # type: ignore[method-assign]
    assert api.execute("c", "op").error == "Unauthorized"
    with pytest.raises(APIError, match="c.op failed: Unauthorized"):
        api.execute("c", "op", raise_on_error=True)


def test_upsert_configuration_healthcheck_runs_after_save():
    api = ConnectorsAPI(SimpleNamespace())
    api.resolve_version = lambda c: "1.0.0"  # type: ignore[method-assign]
    api._agent_id = lambda a: None  # type: ignore[method-assign]
    api._find_configuration_by_name = lambda *a, **k: None  # type: ignore[method-assign]
    api.create_configuration = lambda *a, **k: "saved"  # type: ignore[method-assign]
    seen = []
    api.healthcheck = lambda c, **kw: seen.append((c, kw))  # type: ignore[method-assign]
    assert api.upsert_configuration("azure-active-directory", {}, name="n") == "saved"
    assert seen == []
    api.upsert_configuration("azure-active-directory", {}, name="n", healthcheck=True)
    assert seen == [("azure-active-directory", {"version": "1.0.0", "config": "n"})]


def test_connector_version_info_accepts_a_category_list():
    info = ConnectorVersionInfo(name="proofpoint-trap", category=["Case Management", "Threat Intelligence"])
    assert info.category == ["Case Management", "Threat Intelligence"]
    assert ConnectorVersionInfo(name="x", category="SIEM").category == "SIEM"


def test_investigation_error_returns_the_provider_text():
    class C:
        def post(self, url, params=None, data=None, **kw):
            return {"hydra:member": []}

    api = AIApi(C())
    call = SimpleNamespace(error="You have reached your specified API usage limits", status="ERROR", output=None)
    api.__dict__["_traces"] = SimpleNamespace(llm_calls=lambda task_id: [call, call])
    assert api.investigation_error("t") == "You have reached your specified API usage limits"
    api.__dict__["_traces"] = SimpleNamespace(llm_calls=lambda task_id: [])
    assert api.investigation_error("t") is None


def test_playbook_tags_and_mcp_tool_playbooks():
    pb = PlaybooksAPI(SimpleNamespace())
    pb._resolve_uuid = lambda name: "u1"  # type: ignore[method-assign]
    pb.get_definition = lambda uuid, **kw: {"recordTags": ["MCP Tool", "x"]}  # type: ignore[method-assign]
    assert pb.tags("Block IP") == ["MCP Tool", "x"]
    pb._resolve_uuid = lambda name: None  # type: ignore[method-assign]
    with pytest.raises(ValueError, match="no playbook"):
        pb.tags("nope")

    found = []
    ai = AIApi(SimpleNamespace(playbooks=SimpleNamespace(find=lambda **kw: found.append(kw) or ["p"])))
    assert ai.mcp_tool_playbooks() == ["p"] and found == [{"tag": "MCP Tool", "active": True}]


def test_auto_answer_matches_the_rendered_title_of_a_summary_row():
    calls = []
    mi = SimpleNamespace(id=9, title="Approve high-risk response for jordan.rivera", input=None)
    manual_input = SimpleNamespace(pending_for_run=lambda t: [mi], answer=lambda *a, **kw: calls.append((a, kw)))
    api = PlaybooksAPI(SimpleNamespace(manual_input=manual_input))
    api._make_auto_answer("t", {"Approve high-risk response for jordan.rivera": "Approve"})(None)
    assert calls == [(("Approve",), {"input_id": 9})]


def test_auto_answer_falls_back_to_the_full_row_schema():
    calls = []
    mi = SimpleNamespace(id=9, title=None, input=None)
    full = SimpleNamespace(
        title=None,
        input=SimpleNamespace(schema_=SimpleNamespace(title="Gate for bob", inputVariables=[])),
    )
    manual_input = SimpleNamespace(
        pending_for_run=lambda t: [mi], retrieve=lambda i: full, answer=lambda *a, **kw: calls.append((a, kw))
    )
    api = PlaybooksAPI(SimpleNamespace(manual_input=manual_input))
    api._make_auto_answer("t", {"Gate for bob": "Yes"})(None)
    assert calls == [(("Yes",), {"input_id": 9})]
