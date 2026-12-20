"""Offline tests for the connector live-test harness (no box, no network)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from pyfsr import connector_live as cl
from pyfsr.exceptions import ConnectorConfigNotFoundError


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


class _ConfigFakeClient(SimpleNamespace):
    """A client whose connector knows only the named configurations."""

    def __init__(self, known, outcomes):
        super().__init__(connectors=_FakeConnectors(outcomes))
        self.known = set(known)
        self.resolved = []

        def resolve_config(connector, name):
            # the real client raises for an unknown name (returns None only when there are no configurations)
            self.resolved.append(name)
            if name not in self.known:
                raise ConnectorConfigNotFoundError(connector, name, sorted(self.known))
            return "id-" + name

        self.connectors.resolve_config = resolve_config


def test_run_op_own_config_overrides_the_run_configuration():
    client = _ConfigFakeClient({"Lab", "Bad Secret"}, [SimpleNamespace(status="Failure", message="401")])
    run = _run(client, config="Lab")
    row = cl.run_op(run, {"op": "list_users", "config": "Bad Secret", "expect": "error"})
    assert row["status"] == "expected-error"
    assert client.connectors.calls[0][2]["config"] == "Bad Secret"


def test_run_op_without_config_uses_the_run_configuration():
    client = _ConfigFakeClient({"Lab"}, [SimpleNamespace(status="Success", data={})])
    run = _run(client, config="Lab")
    assert cl.run_op(run, {"op": "list_users"})["status"] == "ok"
    assert client.connectors.calls[0][2]["config"] == "Lab"
    assert client.resolved == []  # the run's own configuration is not looked up again per operation


def test_run_op_unknown_own_config_is_needs_provisioning_not_a_call():
    client = _ConfigFakeClient({"Lab"}, [])
    run = _run(client, config="Lab")
    row = cl.run_op(run, {"op": "list_users", "config": "Device Code"})
    assert row["status"] == cl.NEEDS
    assert "Device Code" in row["reason"]
    assert client.connectors.calls == []


def test_run_op_config_placeholder_resolves_from_seed():
    client = _ConfigFakeClient({"Lab", "Bad Secret"}, [SimpleNamespace(status="Success", data={})])
    run = _run(client, config="Lab", seed={"bad_config": "Bad Secret"})
    assert cl.run_op(run, {"op": "list_users", "config": "${seed:bad_config}"})["status"] == "ok"
    assert client.connectors.calls[0][2]["config"] == "Bad Secret"


def test_run_op_missing_run_configuration_still_needs_provisioning():
    client = _ConfigFakeClient(set(), [])
    run = _run(client, config="Lab")
    run.config_missing = True
    row = cl.run_op(run, {"op": "list_users"})
    assert row["status"] == cl.NEEDS
    assert client.connectors.calls == []


def test_run_branch_pass_and_expected_step_check():
    steps = [SimpleNamespace(name="Route", status="finished"), SimpleNamespace(name="Done", status="finished")]
    res = SimpleNamespace(status="finished", steps=steps, failure=None, pk="9", task_id="t", answered=["Approve"])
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
    assert row["answered"] == ["Approve"]


def test_run_branch_with_answers_that_answered_nothing_fails():
    res = SimpleNamespace(status="finished", steps=[], failure=None, pk="9", task_id="t", answered=[])
    client = SimpleNamespace(playbooks=SimpleNamespace(run_and_wait=lambda **kw: res))
    row = cl.run_branch(_run(client), {"name": "b", "playbook": "P", "answers": {"Approve": 0}})
    assert row["result"] == "failed"
    assert row["answered"] == []
    assert row["reason"] == "answers declared but no prompt was answered"
    assert "answered" in cl.build_record({"connector": "c"}, "1.0.0", [], [row])["branches"][0]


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
    assert calls == [("list", {"name": "Col"}), ("get", "u1", True)]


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


def test_config_on_box_treats_an_unknown_name_as_absent():
    client = SimpleNamespace(connectors=SimpleNamespace(resolve_config=lambda c, n: None))
    assert cl.config_on_box(client, "c", "Lab") is False
    client = _ConfigFakeClient({"Lab"}, [])
    assert cl.config_on_box(client, "c", "Lab") is True
    assert cl.config_on_box(client, "c", "Nope") is False


def test_run_op_expected_error_must_carry_the_declared_text():
    fake = _FakeConnectors(
        [RuntimeError("GET /v1.0/users/x returned HTTP 404 Request_ResourceNotFound"), RuntimeError("INTEGRATION-13")]
    )
    run = _run(SimpleNamespace(connectors=fake))
    ok_row = cl.run_op(run, {"op": "get_user", "expect": "error", "expect_error": "404"})
    assert ok_row["status"] == "expected-error"
    wrong = cl.run_op(run, {"op": "get_user", "expect": "error", "expect_error": "404"})
    assert wrong["status"] == "error"
    assert "404" not in json.dumps(wrong)  # the refusal text never reaches the row


def test_run_op_expected_error_matches_text_beyond_the_first_200_characters():
    long_text = "x" * 300 + " AuthorizationFailed"
    fake = _FakeConnectors([RuntimeError(long_text)])
    run = _run(SimpleNamespace(connectors=fake))
    assert (
        cl.run_op(run, {"op": "put_thing", "expect": "error", "expect_error": "AuthorizationFailed"})["status"]
        == "expected-error"
    )
    assert run.local_details[-1]["detail"].startswith("RuntimeError: xxx")


def test_pin_own_connector_overrides_catalog_version_and_box_config():
    from pyfsr.connector_live import pin_own_connector

    data = {
        "data": [
            {
                "workflows": [
                    {
                        "steps": [
                            {
                                "arguments": {
                                    "connector": "acme-v2",
                                    "version": "1.0.0",
                                    "config": "8ea7ce56-40e8-45ad-b4f9-caee92bad18a",
                                }
                            },
                            {"arguments": {"connector": "acme-v2", "version": "1.0.1", "config": ""}},
                            {
                                "arguments": {
                                    "connector": "other",
                                    "version": "9.9.9",
                                    "config": "8ea7ce56-40e8-45ad-b4f9-caee92bad18a",
                                }
                            },
                            {
                                "arguments": {
                                    "connector": "acme-v2",
                                    "version": "1.0.1",
                                    "config": "{{ vars.input.params.config }}",
                                }
                            },
                            {"name": "no args"},
                        ]
                    }
                ]
            }
        ]
    }
    assert pin_own_connector(data, "acme-v2", "1.0.1") == 1
    steps = data["data"][0]["workflows"][0]["steps"]
    assert steps[0]["arguments"] == {"connector": "acme-v2", "version": "1.0.1", "config": ""}
    assert steps[2]["arguments"]["version"] == "9.9.9"  # other connectors keep their pins
    assert steps[2]["arguments"]["config"].startswith("8ea7")
    assert steps[3]["arguments"]["config"].startswith("{{")  # a Jinja config is the playbook's choice


def test_check_branch_collections_refuses_an_undeployed_collection():
    import pytest

    from pyfsr.connector_live import SpecError, check_branch_collections

    data = {"data": [{"name": "SOC Use Cases - Acme v2", "workflows": []}]}
    check_branch_collections([{"name": "a", "collection": "SOC Use Cases - Acme v2"}, {"name": "b"}], data)
    with pytest.raises(SpecError, match=r"\(lab\)"):
        check_branch_collections([{"name": "a", "collection": "SOC Use Cases - Acme v2 (lab)"}], data)


def test_strip_box_config_ids_covers_every_connector():
    from pyfsr.connector_live import strip_box_config_ids

    uid = "8ea7ce56-40e8-45ad-b4f9-caee92bad18a"
    data = {
        "data": [
            {
                "workflows": [
                    {
                        "steps": [
                            {"arguments": {"connector": "smtp", "config": uid}},
                            {"arguments": {"connector": "acme-v2", "config": uid}},
                            {"arguments": {"connector": "acme-v2", "config": "{{ vars.cfg }}"}},
                        ]
                    }
                ]
            }
        ]
    }
    assert strip_box_config_ids(data) == 2
    cfgs = [s["arguments"]["config"] for s in data["data"][0]["workflows"][0]["steps"]]
    assert cfgs == ["", "", "{{ vars.cfg }}"]


# ---------------------------------------------------------------------------
# Chained values (save / ${saved:...}), typed refusals, auth_failure
# ---------------------------------------------------------------------------

import requests  # noqa: E402


class _HttpError(RuntimeError):
    def __init__(self, text, status_code=None):
        super().__init__(text)
        self.status_code = status_code


def _outcome(data):
    return SimpleNamespace(status="Success", data=data)


def test_load_spec_accepts_the_new_keys(tmp_path):
    text = """
connector: c
setup:
  - op: make
    save: {id_: id, first: "value[0].name"}
ops:
  - op: get
    params: {id: "${saved:id_}"}
    expect: error
    expect_error: {status: 404, code: Request_ResourceNotFound, contains: missing}
  - op: list
    config: "Bad Secret"
    auth_failure: true
branches:
  - name: b
    playbook: P
    config: Lab
    expect_not_steps: [Notify]
    answers: {"re:^Approve": 0}
teardown:
  - op: delete
"""
    spec = cl.load_spec(_spec(tmp_path, text))
    assert spec["setup"][0]["save"]["first"] == "value[0].name"


@pytest.mark.parametrize(
    "block,match",
    [
        ("expect: error\n    expect_error: {statuss: 404}", "takes status, code and/or contains"),
        ("expect: error\n    expect_error: {}", "takes status, code and/or contains"),
        ("expect: error\n    expect_error: {status: 999}", "HTTP status code"),
        ("expect_error: {status: 404}", "needs expect: error"),
        ("expect: error\n    expect_error: false", "expect_error must be"),
        ("auth_failure: true", "needs config"),
        ("config: Bad\n    expect: ok\n    auth_failure: 401", "drop expect: ok"),
        ("config: Bad\n    auth_failure: 418", "auth_failure must be"),
        ('save: {"bad name": id}', "save name"),
        ('save: {x: "items[*].id"}', "JMESPath"),
        ("transport_retries: -1", "transport_retries"),
    ],
)
def test_load_spec_rejects_bad_new_keys(tmp_path, block, match, monkeypatch):
    monkeypatch.setattr(cl, "_jmespath", lambda: None)
    text = f"connector: c\nops:\n  - op: a\n    {block}\n"
    with pytest.raises(cl.SpecError, match=match):
        cl.load_spec(_spec(tmp_path, text))


def test_load_spec_rejects_a_duplicate_id_across_setup_and_ops(tmp_path):
    text = "connector: c\nsetup:\n  - op: a\n    id: x\nops:\n  - op: b\n    id: x\n"
    with pytest.raises(cl.SpecError, match="duplicate op id"):
        cl.load_spec(_spec(tmp_path, text))


def test_resolve_reads_saved_values_and_keeps_a_whole_value_typed():
    out, missing = cl.resolve(
        {"ids": "${saved:ids}", "label": "x-${saved:name}", "gone": "${saved:nope}"},
        {},
        {},
        {"ids": ["a", "b"], "name": "vm"},
    )
    assert out == {"ids": ["a", "b"], "label": "x-vm", "gone": "${saved:nope}"}
    assert missing == ["saved:nope"]


def test_run_op_save_then_later_op_uses_the_value_and_a_missing_one_is_skipped():
    fake = _FakeConnectors(
        [
            _outcome({"items": [{"id": "vm-9", "name": "web"}], "count": 1}),
            _outcome({"ok": True}),
        ]
    )
    run = _run(SimpleNamespace(connectors=fake))
    first = cl.run_op(
        run,
        {"op": "create", "id": "create", "save": {"vm": "items[0].id", "web": "items[0].name"}},
    )
    assert first["status"] == "ok"
    second = cl.run_op(run, {"op": "power", "params": {"vm": "${saved:vm}", "name": "${saved:web}"}})
    assert second["status"] == "ok"
    assert fake.calls[1][2]["params"] == {"vm": "vm-9", "name": "web"}

    # a value that the earlier step did not produce: skipped, and no call is made
    third = cl.run_op(run, {"op": "delete", "params": {"id": "${saved:never}"}})
    assert third["status"] == cl.SKIPPED
    assert "never" in third["reason"]
    assert len(fake.calls) == 2


def test_save_that_finds_nothing_is_reported_and_dependents_skip():
    fake = _FakeConnectors([_outcome({"items": []}), _outcome({})])
    run = _run(SimpleNamespace(connectors=fake))
    row = cl.run_op(run, {"op": "list", "save": {"vm": "items[0].id"}})
    assert row["status"] == "ok"
    assert "vm" in row["reason"]
    assert cl.run_op(run, {"op": "use", "params": {"vm": "${saved:vm}"}})["status"] == cl.SKIPPED


def test_extract_path_dotted_indexes_and_absent_values():
    data = {"value": [{"id": "1"}], "props": {"list": ["a", "b"]}}
    assert cl.extract_path(data, "value[0].id") == "1"
    assert cl.extract_path(data, "props.list.1") == "b"
    assert cl.extract_path(data, "value[3].id") is None
    assert cl.extract_path(data, "props.missing") is None
    assert cl.extract_path(None, "a") is None


def test_typed_refusal_matches_on_http_status_code_and_text_without_leaking_it():
    fake = _FakeConnectors(
        [
            _HttpError("GET /v1.0/users/x returned HTTP 404 Request_ResourceNotFound", status_code=404),
            RuntimeError("Request_ResourceNotFound for tenant t-42"),
            RuntimeError("500 internal"),
        ]
    )
    run = _run(SimpleNamespace(connectors=fake))
    spec = {"op": "get_user", "expect": "error", "expect_error": {"status": 404, "code": "ResourceNotFound"}}
    row = cl.run_op(run, spec)
    assert row["status"] == "expected-error"
    assert row["error_match"] == "typed"

    # the code matches but no 404 appears: the status part fails, and the reason names only the key
    row = cl.run_op(run, spec)
    assert row["status"] == "error"
    assert row["reason"] == "refused, but not as declared (status)"
    assert "tenant" not in row["reason"]  # the reason names keys only; the scrubbed error text is separate

    # neither the status nor the code: both parts are named
    row = cl.run_op(run, spec)
    assert row["reason"] == "refused, but not as declared (status, code)"


def test_typed_refusal_contains_key_and_all_keys_must_match():
    fake = _FakeConnectors([RuntimeError("AuthorizationFailed: no role"), RuntimeError("AuthorizationFailed")])
    run = _run(SimpleNamespace(connectors=fake))
    assert (
        cl.run_op(run, {"op": "put", "expect": "error", "expect_error": {"contains": "authorization"}})["status"]
        == "expected-error"
    )
    row = cl.run_op(run, {"op": "put", "expect": "error", "expect_error": {"status": 403, "contains": "Auth"}})
    assert row["status"] == "error"
    assert row["reason"] == "refused, but not as declared (status)"


def test_legacy_text_and_true_are_expected_errors_reported_as_untyped():
    fake = _FakeConnectors([RuntimeError("HTTP 404"), RuntimeError("boom"), RuntimeError("anything")])
    run = _run(SimpleNamespace(connectors=fake))
    text_row = cl.run_op(run, {"op": "a", "expect": "error", "expect_error": "404"})
    assert text_row["status"] == "expected-error"
    assert text_row["error_match"] == "untyped"
    assert cl.run_op(run, {"op": "b", "expect": "error", "expect_error": True})["status"] == "expected-error"
    assert cl.run_op(run, {"op": "c", "expect": "error"})["error_match"] == "untyped"


def test_render_lists_untyped_refusals_and_counts_them():
    ops = [
        {"op": "a", "status": "expected-error", "error_match": "untyped"},
        {"op": "b", "status": "expected-error", "error_match": "typed"},
    ]
    text = cl.render(ops, [], {}, [])
    assert "UNTYPED REFUSALS" in text
    assert "untyped-refusal=1" in text
    assert "\n  a\n" in text


def test_auth_failure_is_a_typed_401_under_the_named_configuration():
    client = _ConfigFakeClient({"Lab", "Bad Secret"}, [_HttpError("HTTP 401 unauthorized", status_code=401)])
    run = _run(client, config="Lab")
    row = cl.run_op(run, {"op": "list_users", "config": "Bad Secret", "auth_failure": True})
    assert row["status"] == "expected-error"
    assert row["error_match"] == "typed"
    assert client.connectors.calls[0][2]["config"] == "Bad Secret"


def test_auth_failure_with_a_403_status_is_matched_by_status():
    client = _ConfigFakeClient({"Lab", "Reduced"}, [_HttpError("forbidden", status_code=401)])
    run = _run(client, config="Lab")
    row = cl.run_op(run, {"op": "x", "config": "Reduced", "auth_failure": 403})
    assert row["status"] == "error"


def test_transport_errors_retry_on_the_same_client_with_backoff_then_succeed():
    fake = _FakeConnectors(
        [requests.ConnectionError("reset"), requests.exceptions.ReadTimeout("slow"), _outcome({"n": 1})]
    )
    sleeps = []
    run = _run(SimpleNamespace(connectors=fake), sleep=sleeps.append)
    assert cl.run_op(run, {"op": "a"})["status"] == "ok"
    assert len(fake.calls) == 3
    assert sleeps == [cl.TRANSPORT_BACKOFF[0], cl.TRANSPORT_BACKOFF[1]]


def test_transport_retries_are_bounded_and_can_be_disabled():
    fake = _FakeConnectors([requests.ConnectionError("a")] * 5)
    run = _run(SimpleNamespace(connectors=fake), sleep=lambda s: None)
    assert cl.run_op(run, {"op": "a"})["status"] == "error"
    assert len(fake.calls) == cl.TRANSPORT_RETRIES + 1

    fake = _FakeConnectors([requests.ReadTimeout("slow")])
    run = _run(SimpleNamespace(connectors=fake), sleep=lambda s: None)
    assert cl.run_op(run, {"op": "create", "transport_retries": 0})["status"] == "error"
    assert len(fake.calls) == 1


def test_non_transport_errors_are_not_retried():
    fake = _FakeConnectors([RuntimeError("bad json"), _outcome({})])
    run = _run(SimpleNamespace(connectors=fake), sleep=lambda s: None)
    assert cl.run_op(run, {"op": "a"})["status"] == "error"
    assert len(fake.calls) == 1


def test_build_record_keeps_error_match_and_drops_nothing_else_new():
    ops = [{"op": "a", "version": "1", "status": "expected-error", "ref": "op:1", "error_match": "typed"}]
    record = cl.build_record({"connector": "c"}, "1", ops, [])
    assert record["ops"][0]["error_match"] == "typed"


def test_compare_with_prior_skips_skipped_rows():
    prior = {"ops": [{"op": "a", "status": "ok"}]}
    assert cl.compare_with_prior(prior, [{"op": "a", "status": cl.SKIPPED}]) == []


# ---- default-configuration preflight


class _DefaultsClient(SimpleNamespace):
    def __init__(self, conflicts):
        super().__init__(connectors=SimpleNamespace(find_default_conflicts=lambda connector=None: conflicts))


def _conflict(connector, names):
    from pyfsr.api.connectors import DefaultConflict, DefaultFlag

    flags = tuple(DefaultFlag(connector=connector, version="1", config_id=f"id-{n}", name=n) for n in names)
    return DefaultConflict(connector=connector, flags=flags)


def test_config_preflight_refuses_a_named_configuration_flagged_default_alongside_another():
    client = _DefaultsClient([_conflict("c", ["Lab", "Bad Secret"])])
    with pytest.raises(cl.HarnessError, match="INTEGRATION-13"):
        cl.check_config_defaults(client, "c", {"Bad Secret"})


def test_config_preflight_allows_a_named_config_that_is_not_flagged_or_no_conflict():
    client = _DefaultsClient([_conflict("c", ["Lab", "Other"])])
    cl.check_config_defaults(client, "c", {"Bad Secret"})  # conflict exists, but not for a named config
    cl.check_config_defaults(_DefaultsClient([]), "c", {"Lab"})
    cl.check_config_defaults(_DefaultsClient([_conflict("c", ["Lab", "X"])]), "c", set())


def test_configs_named_collects_and_resolves_names_from_the_spec():
    spec = {
        "ops": [{"op": "a", "config": "Bad"}],
        "setup": [{"op": "s", "config": "${seed:cfg}"}],
        "branches": [{"name": "b", "config": "Lab", "before": [{"op": "p", "config": "Lab"}]}],
    }
    names = cl._configs_named(spec, {}, {"cfg": "Seeded"}, "Run")
    assert names == {"Run", "Bad", "Seeded", "Lab"}


# ---- branch expectations: negative step assertions, branch configuration


def _steps_run(**statuses):
    return SimpleNamespace(
        status="finished",
        steps=[SimpleNamespace(name=n, status=s) for n, s in statuses.items()],
        failure=None,
        pk="9",
        task_id="t",
        children=[],
    )


def test_expect_not_steps_fails_when_a_forbidden_step_finished():
    res = _steps_run(Done="finished", Notify="finished")
    client = SimpleNamespace(playbooks=SimpleNamespace(run_and_wait=lambda **k: res))
    row = cl.run_branch(_run(client), {"name": "b", "playbook": "P", "expect_not_steps": ["Notify"]})
    assert row["result"] == "failed"
    assert "Notify (finished)" in row["reason"]


def test_expect_not_steps_passes_for_skipped_or_absent_steps_and_checks_child_runs():
    res = _steps_run(Done="finished", Notify="skipped")
    client = SimpleNamespace(playbooks=SimpleNamespace(run_and_wait=lambda **k: res))
    row = cl.run_branch(_run(client), {"name": "b", "playbook": "P", "expect_not_steps": ["Notify", "Gone"]})
    assert row["result"] == "live"

    child = SimpleNamespace(steps=[SimpleNamespace(name="Notify", status="failed")])
    res = _steps_run(Done="finished")
    res.children = [child]
    client = SimpleNamespace(playbooks=SimpleNamespace(run_and_wait=lambda **k: res))
    row = cl.run_branch(_run(client), {"name": "b", "playbook": "P", "expect_not_steps": ["Notify"]})
    assert row["result"] == "failed"


def test_expect_not_steps_without_step_detail_cannot_pass():
    res = _steps_run()
    client = SimpleNamespace(playbooks=SimpleNamespace(run_and_wait=lambda **k: res))
    row = cl.run_branch(_run(client), {"name": "b", "playbook": "P", "expect_not_steps": ["Notify"]})
    assert row["result"] == "failed"
    assert "no step detail" in row["reason"]


def test_branch_config_is_checked_on_box_and_handed_to_the_playbook_env():
    seen = {}

    def run_and_wait(**kwargs):
        seen.update(kwargs)
        return _steps_run(Done="finished")

    client = _ConfigFakeClient({"Lab"}, [])
    client.playbooks = SimpleNamespace(run_and_wait=run_and_wait)
    row = cl.run_branch(_run(client, config="Lab"), {"name": "b", "playbook": "P", "config": "Lab", "env": {"x": 1}})
    assert row["result"] == "live"
    assert seen["env"] == {"x": 1, "config": "Lab"}

    row = cl.run_branch(_run(client, config="Lab"), {"name": "b", "playbook": "P", "config": "Missing"})
    assert row["result"] == cl.NEEDS
    assert "Missing" in row["reason"]


def test_branch_before_and_after_ops_inherit_the_branch_configuration():
    branch = {"name": "b", "config": "Lab", "before": [{"op": "x"}, {"op": "y", "config": "Other"}]}
    steps = cl._branch_steps(branch, "before")
    assert [s.get("config") for s in steps] == ["Lab", "Other"]


def test_branch_with_a_chained_value_it_lacks_is_skipped_not_run():
    client = SimpleNamespace(playbooks=SimpleNamespace(run_and_wait=lambda **k: pytest.fail("must not run")))
    row = cl.run_branch(_run(client), {"name": "b", "playbook": "P", "inputs": {"id": "${saved:vm}"}})
    assert row["result"] == cl.SKIPPED
    assert row["status"] is None


# ---- setup and teardown, through main()


def _main_with(monkeypatch, tmp_path, text, outcomes):
    """Run main() against a fake box whose connector answers ``outcomes`` in order."""
    from pyfsr import instances

    (tmp_path / "live.yaml").write_text(text, encoding="utf-8")
    fake = _FakeConnectors(outcomes)
    client = SimpleNamespace(connectors=fake)

    class _Registry:
        @classmethod
        def load(cls):
            return cls()

        def client(self, alias):
            return client

    monkeypatch.setattr(instances, "InstanceRegistry", _Registry)
    code = cl.main(["--instance", "lab", "--repo", str(tmp_path), "--no-install", "--no-deploy", "--no-record"])
    return code, fake


_CHAIN_SPEC = """
connector: c
setup:
  - op: create
    id: create
    save: {vm: "id"}
ops:
  - op: power
    params: {vm: "${saved:vm}"}
teardown:
  - op: delete
    id: delete
    params: {vm: "${saved:vm}"}
"""


def test_setup_value_flows_into_ops_and_teardown_runs_last(monkeypatch, tmp_path, capsys):
    code, fake = _main_with(
        monkeypatch,
        tmp_path,
        _CHAIN_SPEC,
        [_outcome({"id": "vm-1"}), _outcome({}), _outcome({})],
    )
    assert code == 0
    assert [c[1] for c in fake.calls] == ["create", "power", "delete"]
    assert fake.calls[1][2]["params"] == {"vm": "vm-1"}
    assert fake.calls[2][2]["params"] == {"vm": "vm-1"}


def test_failed_setup_skips_the_body_and_teardown_is_still_recorded(monkeypatch, tmp_path, capsys):
    spec = (
        _CHAIN_SPEC
        + """branches:
  - name: b
    playbook: P
"""
    )
    code, fake = _main_with(monkeypatch, tmp_path, spec, [RuntimeError("quota"), _outcome({})])
    assert code == 1
    # the create failed, so power never ran; teardown is recorded but its saved value is unset, so no call
    assert [c[1] for c in fake.calls] == ["create"]
    assert "  delete" in capsys.readouterr().out


def test_every_teardown_step_runs_even_when_one_fails(monkeypatch, tmp_path):
    spec = """
connector: c
setup:
  - op: create
    save: {vm: "id"}
teardown:
  - op: delete_disk
    params: {vm: "${saved:vm}"}
  - op: delete_vm
    params: {vm: "${saved:vm}"}
"""
    code, fake = _main_with(
        monkeypatch,
        tmp_path,
        spec,
        [_outcome({"id": "vm-2"}), RuntimeError("disk busy"), _outcome({})],
    )
    assert code == 1
    assert [c[1] for c in fake.calls] == ["create", "delete_disk", "delete_vm"]


def test_teardown_row_gets_a_generated_id(monkeypatch, tmp_path, capsys):
    code, _fake = _main_with(
        monkeypatch,
        tmp_path,
        "connector: c\nteardown:\n  - op: cleanup\n",
        [_outcome({})],
    )
    assert code == 0
    assert "teardown.1" in capsys.readouterr().out


# ---- status matches the HTTP status only; write operations default to no transport retries


def test_typed_status_is_not_matched_by_a_number_in_the_message():
    # the text says 404, the HTTP status is 500: a mismatch, not a match
    fake = _FakeConnectors([_HttpError("HTTP 404 Request_ResourceNotFound", status_code=500)])
    run = _run(SimpleNamespace(connectors=fake))
    row = cl.run_op(run, {"op": "get_user", "expect": "error", "expect_error": {"status": 404}})
    assert row["status"] == "error"
    assert row["reason"] == "refused, but not as declared (status)"


def test_typed_status_needs_a_real_http_status_even_when_the_text_has_it():
    # a plain exception has no HTTP status; "404" in its text does not stand in for one
    fake = _FakeConnectors([RuntimeError("returned 404")])
    run = _run(SimpleNamespace(connectors=fake))
    row = cl.run_op(run, {"op": "get_user", "expect": "error", "expect_error": {"status": 404}})
    assert row["status"] == "error"


def test_write_verbs_are_recognised_by_the_first_name_token():
    assert cl.is_write_op("create_vm")
    assert cl.is_write_op("run-av-scan")
    assert cl.is_write_op("Delete_user")
    assert not cl.is_write_op("get_user")
    assert not cl.is_write_op("list_runs")  # "run" is not the first token
    assert not cl.is_write_op("check_run_status")


def test_transport_retries_default_to_zero_for_writes_and_two_for_reads():
    assert cl.transport_retries_for({"op": "create_vm"}) == 0
    assert cl.transport_retries_for({"op": "get_vm"}) == cl.TRANSPORT_RETRIES == 2
    # an explicit value in live.yaml wins either way
    assert cl.transport_retries_for({"op": "create_vm", "transport_retries": 2}) == 2
    assert cl.transport_retries_for({"op": "get_vm", "transport_retries": 0}) == 0


def test_a_write_operation_is_not_retried_on_a_transport_error_by_default():
    fake = _FakeConnectors([requests.ReadTimeout("slow")])
    run = _run(SimpleNamespace(connectors=fake), sleep=lambda s: None)
    assert cl.run_op(run, {"op": "delete_user"})["status"] == "error"
    assert len(fake.calls) == 1


def test_a_read_operation_keeps_the_transport_retries():
    fake = _FakeConnectors([requests.ConnectionError("reset"), _outcome({})])
    run = _run(SimpleNamespace(connectors=fake), sleep=lambda s: None)
    assert cl.run_op(run, {"op": "get_user"})["status"] == "ok"
    assert len(fake.calls) == 2


def test_merge_record_keeps_rows_a_partial_run_did_not_touch():
    from pyfsr.connector_live import merge_record

    prior = {
        "version": "1.0.0",
        "ops_total": 3,
        "ops": [{"op": "a", "status": "ok"}, {"op": "b", "status": "error"}, {"op": "c", "status": "ok"}],
        "branches": [{"branch": "x", "result": "live"}, {"branch": "y", "result": "failed"}],
    }
    partial = {
        "version": "1.0.0",
        "ops_total": 1,
        "ops": [{"op": "b", "status": "ok"}],
        "branches": [{"branch": "y", "result": "live"}, {"branch": "z", "result": "live"}],
    }
    merged = merge_record(prior, partial)
    assert [(o["op"], o["status"]) for o in merged["ops"]] == [("a", "ok"), ("b", "ok"), ("c", "ok")]
    assert merged["ops_total"] == 3
    assert [(b["branch"], b["result"]) for b in merged["branches"]] == [("x", "live"), ("y", "live"), ("z", "live")]
    assert merge_record({**prior, "version": "0.9.0"}, partial) is partial  # another version: no merge


def test_sanitize_error_keeps_status_and_code_and_scrubs_identifiers():
    text = (
        "Request_ResourceNotFound: site https://contoso.sharepoint.com/sites/x for 192.0.2.12 "
        "tenant 0b1c2d3e-4f5a-6b7c-8d9e-0f1a2b3c4d5e owner alice@contoso.example "
        "token abcdefABCDEF0123456789abcdefABCDEF01"
    )
    out = cl.sanitize_error(text, 404)
    assert out.startswith("HTTP 404 Request_ResourceNotFound ")
    for leaked in ("contoso", "192.0.2.12", "0b1c2d3e", "alice", "abcdefABCDEF0123"):
        assert leaked not in out
    assert "<url>" in out and "<ip>" in out and "<uuid>" in out and "<email>" in out and "<token>" in out


def test_sanitize_error_reads_a_json_code_and_caps_the_message():
    out = cl.sanitize_error('{"error": {"code": "accessDenied", "message": "' + "x" * 500 + '"}}', None)
    assert out.startswith("accessDenied ")
    assert "HTTP" not in out
    assert len(out) <= len("accessDenied ") + cl.ERROR_TEXT_CAP + 3


def test_sanitize_error_is_none_for_nothing_to_say_and_keeps_status_only():
    assert cl.sanitize_error(None, None) is None
    assert cl.sanitize_error("", None) is None
    assert cl.sanitize_error("", 500) == "HTTP 500"


def test_failed_and_refused_rows_carry_a_scrubbed_error_and_passing_rows_do_not():
    fake = _FakeConnectors(
        [
            _HttpError("GET https://graph.example.net/v1.0/users returned Request_ResourceNotFound", status_code=404),
            SimpleNamespace(status="Failure", message="no access for alice@contoso.example"),
            SimpleNamespace(status="Success", data={}),
        ]
    )
    run = _run(SimpleNamespace(connectors=fake))
    refused = cl.run_op(run, {"op": "get_user", "expect": "error", "expect_error": {"status": 404}})
    assert refused["status"] == "expected-error"
    assert refused["error"].startswith("HTTP 404 Request_ResourceNotFound")
    assert "graph.example" not in refused["error"]
    failed = cl.run_op(run, {"op": "list_users", "expect": "ok"})
    assert failed["status"] == "error"
    assert "alice" not in failed["error"] and "<email>" in failed["error"]
    passed = cl.run_op(run, {"op": "get_me", "expect": "ok"})
    assert "error" not in passed


def test_build_record_keeps_the_error_field_of_failed_rows():
    ops = [{"op": "a", "version": "1", "status": "error", "ref": "op:1", "error": "HTTP 500 Boom"}]
    record = cl.build_record({"connector": "c"}, "1", ops, [])
    assert record["ops"][0]["error"] == "HTTP 500 Boom"


def test_sanitize_error_drops_resource_names_quoted_after_their_kind():
    text = "The Resource 'x/y' under resource group 'rg-lab-prod' was not found; vault 'kv-lab' is missing"
    out = cl.sanitize_error(text, 404)
    assert "rg-lab-prod" not in out and "kv-lab" not in out
    assert "resource group '<name>'" in out and "vault '<name>'" in out
