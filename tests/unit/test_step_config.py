"""Unit tests for ``client.playbooks.set_step_config`` / ``update_step_arguments`` (8.0.1)."""

import pytest

from pyfsr.api.playbooks import PlaybooksAPI

STEP = "11111111-2222-3333-4444-555555555555"


class FakeClient:
    def __init__(self, arguments=None):
        self.calls = []
        default = {
            "connector": "microsoft-sharepoint",
            "operation": "audit_sharing",
            "config": "2213afd7-da30-4a65-9cf1-30ba87b02689",
        }
        self.arguments = arguments if arguments is not None else default

    def get(self, endpoint, params=None, **kw):
        self.calls.append(("GET", endpoint, None))
        return {"@id": endpoint, "arguments": dict(self.arguments)}

    def put(self, endpoint, data=None, params=None, **kw):
        self.calls.append(("PUT", endpoint, data))
        return data


def test_pin_writes_config_and_keeps_other_arguments():
    c = FakeClient()
    PlaybooksAPI(c).set_step_config(STEP, "71452cd5-bc92-431d-9406-a144ff0f8e7b")
    method, endpoint, body = c.calls[-1]
    assert (method, endpoint) == ("PUT", f"/api/3/workflow_steps/{STEP}")
    assert body["arguments"]["config"] == "71452cd5-bc92-431d-9406-a144ff0f8e7b"
    assert body["arguments"]["operation"] == "audit_sharing"


def test_clear_removes_only_the_config_pin():
    c = FakeClient()
    PlaybooksAPI(c).set_step_config(STEP, None)
    args = c.calls[-1][2]["arguments"]
    assert "config" not in args
    assert args == {"connector": "microsoft-sharepoint", "operation": "audit_sharing"}


def test_clear_is_a_no_op_when_unpinned():
    c = FakeClient({"connector": "cyops_utilities", "operation": "api_call"})
    PlaybooksAPI(c).set_step_config(STEP, None)
    assert c.calls[-1][2]["arguments"] == {"connector": "cyops_utilities", "operation": "api_call"}


def test_accepts_step_iri():
    c = FakeClient()
    PlaybooksAPI(c).set_step_config(f"/api/3/workflow_steps/{STEP}", None)
    assert c.calls[0][1] == f"/api/3/workflow_steps/{STEP}"


def test_update_sets_and_removes_arguments():
    c = FakeClient(
        {
            "connector": "microsoft-sharepoint",
            "version": "2.3.0",
            "config": "b9cf690f-015d-48ec-9ba2-ca9cf937fe07",
            "operation": "audit_sharing",
        }
    )
    PlaybooksAPI(c).update_step_arguments(
        STEP, connector="microsoft-sharepoint-v2", version="5.0.1", remove=("config",)
    )
    args = c.calls[-1][2]["arguments"]
    assert args == {"connector": "microsoft-sharepoint-v2", "version": "5.0.1", "operation": "audit_sharing"}


def test_update_returns_workflow_step():
    from pyfsr.models import WorkflowStep

    out = PlaybooksAPI(FakeClient()).update_step_arguments(STEP, operation="x")
    assert isinstance(out, WorkflowStep)


def test_rejects_bad_step():
    with pytest.raises(Exception):
        PlaybooksAPI(FakeClient()).set_step_config("not-a-uuid", None)
