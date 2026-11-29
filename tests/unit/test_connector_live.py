"""Offline tests for the connector live-test harness (no box, no network)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from pyfsr import connector_live as cl


def _spec(tmp_path, text):
    path = tmp_path / "live.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_load_spec_requires_connector(tmp_path):
    with pytest.raises(cl.SpecError, match="needs a 'connector'"):
        cl.load_spec(_spec(tmp_path, "ops: []\n"))


def test_load_spec_rejects_duplicate_op_ids(tmp_path):
    text = "connector: c\nops:\n  - op: a\n  - op: a\n"
    with pytest.raises(cl.SpecError, match="duplicate op id"):
        cl.load_spec(_spec(tmp_path, text))


def test_load_spec_rejects_bad_expect(tmp_path):
    text = "connector: c\nops:\n  - op: a\n    expect: maybe\n"
    with pytest.raises(cl.SpecError, match="expect must be"):
        cl.load_spec(_spec(tmp_path, text))


def test_load_spec_rejects_branch_without_playbook(tmp_path):
    text = "connector: c\nbranches:\n  - name: b\n"
    with pytest.raises(cl.SpecError, match="needs 'name' and 'playbook'"):
        cl.load_spec(_spec(tmp_path, text))


def test_resolve_uses_env_and_seed_and_reports_missing():
    value = {"a": "${TOKEN}", "b": ["${seed:vault}", "x-${NOPE}"]}
    out, missing = cl.resolve(value, {"TOKEN": "t1"}, {"vault": "v1"})
    assert out == {"a": "t1", "b": ["v1", "x-${NOPE}"]}
    assert missing == ["NOPE"]


def test_resolve_treats_empty_env_as_missing():
    _, missing = cl.resolve("${EMPTY}", {"EMPTY": ""}, {})
    assert missing == ["EMPTY"]


def test_classify_op_expected_refusal_and_failures():
    assert cl.classify_op(True, "ok") == "ok"
    assert cl.classify_op(False, "ok") == "error"
    assert cl.classify_op(False, "error") == "expected-error"
    assert cl.classify_op(True, "error") == "unexpected-success"


class _FakeConnectors:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def execute(self, connector, op, **kwargs):
        self.calls.append((connector, op, kwargs))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _run(client, **kwargs):
    base = dict(connector="c", version="2.0.1", config=None, env={}, seed={}, sleep=lambda s: None)
    base.update(kwargs)
    return cl.Run(client, **base)


def test_run_op_retries_until_visible_then_records_ok():
    fake = _FakeConnectors([RuntimeError("not yet"), SimpleNamespace(status="Success", data={"n": 1})])
    run = _run(SimpleNamespace(connectors=fake))
    row = cl.run_op(run, {"op": "get_user", "params": {"u": "x"}, "retry_seconds": 30})
    assert row["status"] == "ok"
    assert row["ref"] == "op:1"
    assert len(fake.calls) == 2


def test_run_op_non_success_status_is_error_and_expected_refusal_passes():
    fake = _FakeConnectors([SimpleNamespace(status="Failure", message="no"), RuntimeError("403")])
    run = _run(SimpleNamespace(connectors=fake))
    assert cl.run_op(run, {"op": "a", "expect": "ok"})["status"] == "error"
    assert cl.run_op(run, {"op": "b", "expect": "error"})["status"] == "expected-error"


def test_run_op_missing_placeholder_is_needs_provisioning_not_a_call():
    fake = _FakeConnectors([])
    run = _run(SimpleNamespace(connectors=fake))
    row = cl.run_op(run, {"op": "list_vaults", "params": {"vault": "${AKV_VAULT}"}})
    assert row["status"] == cl.NEEDS
    assert "AKV_VAULT" in row["reason"]
    assert fake.calls == []


def test_run_branch_pass_and_expected_step_check():
    steps = [SimpleNamespace(name="Route", status="finished"), SimpleNamespace(name="Done", status="finished")]
    res = SimpleNamespace(status="finished", steps=steps, failure=None, pk="9", task_id="t")
    seen = {}

    def run_and_wait(**kwargs):
        seen.update(kwargs)
        return res

    client = SimpleNamespace(playbooks=SimpleNamespace(run_and_wait=run_and_wait))
    row = cl.run_branch(
        _run(client),
        {"name": "b", "playbook": "P", "expect_step": "Done", "answers": {"Approve": 0}, "expect_outcome": "done"},
    )
    assert row["result"] == "live"
    assert row["expected_outcome"] == "done"
    assert seen["answers"] == {"Approve": 0}


def test_run_branch_wrong_terminal_step_fails():
    steps = [SimpleNamespace(name="Done", status="failed")]
    res = SimpleNamespace(status="finished", steps=steps, failure=None, pk=None, task_id=None)
    client = SimpleNamespace(playbooks=SimpleNamespace(run_and_wait=lambda **k: res))
    row = cl.run_branch(_run(client), {"name": "b", "playbook": "P", "expect_step": "Done"})
    assert row["result"] == "failed"
    assert "did not finish" in row["reason"]


def test_failed_only_on_failing_rows_or_strict_diff():
    ok_ops = [{"op": "a", "status": "ok"}, {"op": "b", "status": cl.NEEDS}]
    assert cl.failed(ok_ops, [], [], strict=False) is False
    assert cl.failed([{"op": "a", "status": "error"}], [], [], strict=False) is True
    assert cl.failed(ok_ops, [{"result": "failed"}], [], strict=False) is True
    assert cl.failed(ok_ops, [], ["a: was ok, now error"], strict=True) is True
    assert cl.failed(ok_ops, [], ["a: was ok, now error"], strict=False) is False


def test_compare_with_prior_reports_only_changed_known_ops():
    prior = {"ops": [{"op": "a", "status": "ok"}, {"id": "b2", "op": "b", "status": "ok"}]}
    rows = [{"op": "a", "status": "error"}, {"op": "b", "id": "b2", "status": "ok"}, {"op": "new", "status": "ok"}]
    assert cl.compare_with_prior(prior, rows) == ["a: was ok, now error"]
    assert cl.compare_with_prior(None, rows) == []


def test_compare_with_prior_matches_duplicate_op_names_in_order_and_skips_unrun():
    prior = {"ops": [{"op": "list_users", "status": "ok"}, {"op": "list_users", "status": "expected-error"}]}
    rows = [
        {"op": "list_users", "status": "ok"},
        {"op": "list_users", "status": "expected-error"},
        {"op": "list_users", "status": cl.NEEDS},
    ]
    assert cl.compare_with_prior(prior, rows) == []


def test_build_record_has_no_timestamps_or_refs_to_primary_keys():
    spec = {"connector": "c", "not_live_testable": [{"item": "401", "reason": "anonymous"}]}
    ops = [{"op": "a", "version": "1", "status": "ok", "note": None, "ref": "op:1", "extra": "drop me"}]
    branches = [
        {
            "branch": "b",
            "version": "1",
            "status": "finished",
            "expected_outcome": "x",
            "result": "live",
            "ref": "run:1",
            "pk": "123456",
        }
    ]
    record = cl.build_record(spec, "1", ops, branches)
    text = json.dumps(record)
    assert "extra" not in text and "123456" not in text
    assert record["ops_total"] == 1
    assert record["not_live_testable"] == [{"item": "401", "reason": "anonymous"}]


def test_render_lists_summary_and_not_live_items():
    spec = {"not_live_testable": [{"item": "401", "reason": "anonymous"}]}
    text = cl.render(
        [{"op": "a", "status": "ok", "note": "n"}],
        [{"branch": "b", "status": "finished", "result": "live", "reason": None}],
        spec,
        [],
    )
    assert "SUMMARY" in text and "branch:live=1" in text and "401: anonymous" in text


def test_main_requires_instance(capsys):
    with pytest.raises(SystemExit):
        cl.main([])


def test_playbook_uuid_uses_cheap_listing_then_one_get():
    calls = []

    class _Collections:
        def list(self, **kwargs):
            calls.append(("list", kwargs))
            return [{"name": "Other", "uuid": "u0"}, {"name": "Col", "uuid": "u1"}]

        def get(self, uuid, relationships=False):
            calls.append(("get", uuid, relationships))
            return SimpleNamespace(workflows=[{"name": "P", "uuid": "wf-1"}])

    run = _run(SimpleNamespace(workflow_collections=_Collections()))
    assert cl._playbook_uuid(run, "Col", "P") == "wf-1"
    assert cl._playbook_uuid(run, "Col", "P") == "wf-1"  # cached: no further calls
    assert calls == [("list", {}), ("get", "u1", True)]


def test_playbook_uuid_missing_collection_or_playbook_is_a_lookup_error():
    class _Collections:
        def list(self, **kwargs):
            return [{"name": "Col", "uuid": "u1"}]

        def get(self, uuid, relationships=False):
            return SimpleNamespace(workflows=[])

    run = _run(SimpleNamespace(workflow_collections=_Collections()))
    with pytest.raises(LookupError, match="not on the box"):
        cl._playbook_uuid(run, "Nope", "P")
    with pytest.raises(LookupError, match="not in collection"):
        cl._playbook_uuid(run, "Col", "P")
