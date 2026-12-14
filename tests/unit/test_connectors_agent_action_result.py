"""get_agent_action_result() reads an agent-run connector action's result by its run pk.

execute(agent=...) runs the operation through a temporary playbook. The run
persists after the temp playbook is removed, so its connector step's result is
still readable. These tests fake the playbook store; nothing touches an appliance.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from pyfsr.api.connectors import ConnectorsAPI
from pyfsr.models import ExecuteResult, RunSummary

AGENT_NAME = "edge-agent-example"
AGENT_ID = "a" * 32

# Sanitized shape of a finished agent-exec run (get_execution with step_detail=True).
NO_OP_RUN = {
    "name": "pyfsr-agent-exec-abc",
    "status": "finished",
    "pk": "8881",
    "result": {"data": None, "status": "Success", "message": "", "operation": None},
    "steps": [
        {
            "func": "connector",
            "args": {"connector": "cyops_utilities", "operation": "no_op", "version": "3.7.3"},
            "result": {"data": None, "status": "Success", "message": "", "operation": None},
            "status": "finished",
        }
    ],
}


class FakePlaybooks:
    def __init__(self, run: dict | None):
        self.run = run
        self.calls: list[tuple[str, bool]] = []

    def get_execution(self, run_pk, *, step_detail=False):
        self.calls.append((run_pk, step_detail))
        if self.run is None:
            raise LookupError(f"no run {run_pk}")
        return RunSummary(**self.run)


def _api(run: dict | None) -> tuple[ConnectorsAPI, FakePlaybooks]:
    playbooks = FakePlaybooks(run)
    api = ConnectorsAPI(SimpleNamespace(playbooks=playbooks))
    return api, playbooks


def test_run_pk_returns_the_connector_step_result():
    api, playbooks = _api(NO_OP_RUN)
    res = api.get_agent_action_result("8881")
    assert playbooks.calls == [("8881", True)]  # step_detail is what carries the steps
    assert isinstance(res, ExecuteResult)
    assert res.status == "Success" and res.ok
    assert res.data is None
    assert res.operation == "no_op"  # falls back to the connector step's args
    assert res.run_pk == "8881"


def test_execute_result_is_accepted_and_its_agent_fields_are_kept():
    run = {
        **NO_OP_RUN,
        "steps": [
            {
                **NO_OP_RUN["steps"][0],
                "result": {"data": {"hostname": "example-host"}, "status": "Success", "message": "", "operation": "x"},
            }
        ],
    }
    api, playbooks = _api(run)
    first = ExecuteResult(status="Success", run_pk="8881", agent=AGENT_NAME, agent_id=AGENT_ID, via_playbook="temp")
    res = api.get_agent_action_result(first)
    assert playbooks.calls == [("8881", True)]
    assert res.data == {"hostname": "example-host"}
    assert (res.agent, res.agent_id, res.via_playbook, res.run_pk) == (AGENT_NAME, AGENT_ID, "temp", "8881")


def test_run_without_a_run_pk_is_refused_before_any_read():
    api, playbooks = _api(NO_OP_RUN)
    with pytest.raises(ValueError, match="run pk"):
        api.get_agent_action_result(ExecuteResult(status="Success"))  # hub/local execute has no run pk
    with pytest.raises(ValueError):
        api.get_agent_action_result("  ")
    assert playbooks.calls == []


def test_run_with_no_connector_step_raises_a_clear_error():
    run = {
        **NO_OP_RUN,
        "steps": [{"func": "start", "args": {}, "result": {"status": "ok"}, "status": "finished"}],
    }
    api, _ = _api(run)
    with pytest.raises(LookupError, match="no connector step"):
        api.get_agent_action_result("8881")


def test_connector_step_without_a_result_yet_raises_instead_of_returning_none():
    run = {
        **NO_OP_RUN,
        "steps": [{**NO_OP_RUN["steps"][0], "result": None, "status": "in-progress"}],
    }
    api, _ = _api(run)
    with pytest.raises(LookupError, match="no result"):
        api.get_agent_action_result("8881")
