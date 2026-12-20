"""Unit tests for ManualInputAPI.answer() -- the one-call find+fill+resume."""

import pytest

from pyfsr.api.manual_input import ManualInputAPI
from pyfsr.api.playbooks import PlaybooksAPI


class FakeClient:
    """Stand-in for FortiSOAR that scripts the list/retrieve/resume sequence."""

    def __init__(self, *, pending=None, retrieve=None, people=None):
        self._pending = pending or []
        self._retrieve = retrieve or {}
        self._people = (
            people
            if people is not None
            else [
                {"@id": "/api/3/people/admin", "firstname": "CS", "lastname": "Admin"},
            ]
        )
        self.posts = []

    def get(self, endpoint, params=None, **kwargs):
        if endpoint == "/api/3/people":
            return {"hydra:member": self._people}
        return {}

    def post(self, endpoint, data=None, params=None, **kwargs):
        self.posts.append((endpoint, data, params))
        if endpoint.endswith("list_wfinput/"):
            return {"hydra:member": self._pending}
        if "retrieve_wfinput" in endpoint:
            return self._retrieve
        if "wfinput_resume" in endpoint:
            return {"task_id": "t-1", "message": "Awaiting Playbook resumed successfully."}
        return {}


def _retrieve_doc(*, workflow=42, step_id=7, var="my_number", options=None):
    return {
        "id": 5,
        "workflow": workflow,
        "step_id": step_id,
        "input": {"schema": {"inputVariables": [{"name": var}]}},
        "response_mapping": {"options": options or [{"option": "Submit", "step_iri": "/api/3/wf-steps/abc"}]},
    }


def test_answer_by_title_resolves_and_resumes():
    # `title` is the prompt's SCHEMA title -- the step's `title:` -- not the
    # step name ("AskNumber"). Live-verified on 8.0.0.
    client = FakeClient(
        pending=[{"id": 5, "title": "Enter a six digit number"}],
        retrieve=_retrieve_doc(),
    )
    res = ManualInputAPI(client).answer(654321, by_title="Enter a six digit number")
    assert res.task_id == "t-1"
    resume = next(p for p in client.posts if "wfinput_resume" in p[0])
    endpoint, body, _ = resume
    assert endpoint == "/api/wf/api/workflows/42/wfinput_resume/"  # numeric run id
    assert body["step_iri"] == "/api/3/wf-steps/abc"
    assert body["step_id"] == 7
    assert body["manual_input_id"] == 5
    assert body["input"] == {"my_number": 654321}  # scalar mapped to the lone var
    assert body["user"] == "/api/3/people/admin"  # admin auto-resolved


def test_answer_by_input_id_skips_list():
    client = FakeClient(retrieve=_retrieve_doc())
    ManualInputAPI(client).answer(11, input_id=5)
    assert not any(p[0].endswith("list_wfinput/") for p in client.posts)


def test_answer_requires_exactly_one_selector():
    client = FakeClient()
    with pytest.raises(ValueError):
        ManualInputAPI(client).answer(1)
    with pytest.raises(ValueError):
        ManualInputAPI(client).answer(1, by_title="X", input_id=5)


def test_answer_unknown_title_raises_lookup():
    client = FakeClient(pending=[{"id": 5, "title": "Other"}])
    with pytest.raises(LookupError):
        ManualInputAPI(client).answer(1, by_title="Enter a six digit number")


def test_answer_by_step_name_does_not_match_and_error_explains_why():
    """Regression: `.title` is the schema title, so the STEP NAME must not match.

    The prompt below is the live shape: a step *named* "AskNumber" whose
    `title:` is "Enter a six digit number". Passing the step name once appeared
    to work only because an old compiler dropped `title:` and defaulted the
    schema title to the step name -- the two are independent on the wire.
    """
    client = FakeClient(pending=[{"id": 5, "title": "Enter a six digit number"}])
    with pytest.raises(LookupError) as exc:
        ManualInputAPI(client).answer(654321, by_title="AskNumber")
    msg = str(exc.value)
    assert "schema title" in msg  # names the real semantics
    assert "Enter a six digit number" in msg  # lists what IS pending, to fix it


def test_answer_ambiguous_title_refuses_rather_than_guessing():
    # The same step paused in two runs -> two identically-titled rows. Picking
    # one would resume an arbitrary run, so answer() must refuse.
    client = FakeClient(
        pending=[
            {"id": 5, "title": "Enter a six digit number"},
            {"id": 6, "title": "Enter a six digit number"},
        ],
        retrieve=_retrieve_doc(),
    )
    with pytest.raises(LookupError) as exc:
        ManualInputAPI(client).answer(654321, by_title="Enter a six digit number")
    assert "[5, 6]" in str(exc.value)
    # nothing was resumed
    assert not any("wfinput_resume" in p[0] for p in client.posts)


def test_answer_refuses_option_without_step_iri_instead_of_posting_null():
    """A button with no step_iri is unresumable -- fail with the cause, not a 500.

    `step_iri` is wired at author time from the step's `next:`; a Manual Input
    step with no next step compiles to an option without one. Live-verified:
    wfinput_resume returns HTTP 500 for a null *or* absent step_iri, so posting
    it anyway only yields an opaque server error.
    """
    client = FakeClient(retrieve=_retrieve_doc(options=[{"option": "Continue", "primary": True}]))
    with pytest.raises(ValueError) as exc:
        ManualInputAPI(client).answer(654321, input_id=5)
    msg = str(exc.value)
    assert "step_iri" in msg and "next" in msg
    assert not any("wfinput_resume" in p[0] for p in client.posts)


def test_answer_explicit_user_is_used_and_people_not_queried():
    queried = []

    class C(FakeClient):
        def get(self, endpoint, params=None, **kwargs):
            queried.append(endpoint)
            return super().get(endpoint, params, **kwargs)

    client = C(retrieve=_retrieve_doc())
    ManualInputAPI(client).answer(1, input_id=5, user="/api/3/people/bob")
    body = next(p[1] for p in client.posts if "wfinput_resume" in p[0])
    assert body["user"] == "/api/3/people/bob"
    assert "/api/3/people" not in queried


def test_answer_option_by_label():
    # The button label lives under the `option` key on the wire (live-verified),
    # NOT `label` -- selecting by label must match that key.
    opts = [
        {"option": "Reject", "step_iri": "/iri/reject"},
        {"option": "Approve", "step_iri": "/iri/approve"},
    ]
    client = FakeClient(retrieve=_retrieve_doc(options=opts))
    ManualInputAPI(client).answer(input_id=5, option="Approve")
    body = next(p[1] for p in client.posts if "wfinput_resume" in p[0])
    assert body["step_iri"] == "/iri/approve"
    assert body["input"] == {}  # no value -> approval/button only


def test_answer_scalar_rejected_for_multivariable_prompt():
    doc = _retrieve_doc()
    doc["input"]["schema"]["inputVariables"] = [{"name": "a"}, {"name": "b"}]
    client = FakeClient(retrieve=doc)
    with pytest.raises(ValueError):
        ManualInputAPI(client).answer(5, input_id=5)


def test_answer_inputs_dict_passes_through():
    doc = _retrieve_doc()
    doc["input"]["schema"]["inputVariables"] = [{"name": "a"}, {"name": "b"}]
    client = FakeClient(retrieve=doc)
    ManualInputAPI(client).answer(input_id=5, inputs={"a": 1, "b": 2})
    body = next(p[1] for p in client.posts if "wfinput_resume" in p[0])
    assert body["input"] == {"a": 1, "b": 2}


def test_answer_bad_option_index_raises():
    client = FakeClient(retrieve=_retrieve_doc())
    with pytest.raises(IndexError):
        ManualInputAPI(client).answer(1, input_id=5, option=9)


# ---------------------------------------------------------------------------
# pending_for_run(task_id) -- the run-scoped pending-input lookup
# ---------------------------------------------------------------------------


class _FakePlaybooks:
    """Stand-in for client.playbooks.log_list(task_id=...) -> run rows.

    Renders the live ordering: child runs share the parent's task_id and
    sort newest-first, so a child row lists BEFORE the top-level run's.
    """

    def __init__(self, run_pk=42, child_pk=None):
        self._run_pk = run_pk
        self._child_pk = child_pk if child_pk is not None else run_pk + 1
        self.log_calls = []

    def log_list(self, *, task_id=None, limit=None, **kw):
        self.log_calls.append({"task_id": task_id, "limit": limit})
        return {
            "hydra:member": [
                {"@id": f"/wf/api/workflows/{self._child_pk}/", "parent_wf": f"/wf/api/workflows/{self._run_pk}/"},
                {"@id": f"/wf/api/workflows/{self._run_pk}/"},
            ]
        }


class _RunScopedFakeClient(FakeClient):
    """FakeClient whose .get scripts the manual-wf-input list_wfinput GET."""

    def __init__(self, *, pending, run_pk=42):
        super().__init__()
        self.playbooks = _FakePlaybooks(run_pk=run_pk)
        self._pending = pending
        self.gets = []

    def get(self, endpoint, params=None, **kwargs):
        self.gets.append((endpoint, params))
        if endpoint == "/api/wf/api/manual-wf-input/":
            return {"hydra:member": self._pending, "hydra:nextPage": None}
        return super().get(endpoint, params=params, **kwargs)


def _pending_doc(*, mid=51, is_approval=False, title="Approve ingestion?"):
    return {
        "id": mid,
        "is_approval": is_approval,
        "step_id": 2159467,
        "workflow": "gAAAAABqencryptedtoken",
        "input": {"schema": {"title": title, "inputVariables": [{"name": "analyst_comment"}]}},
        "response_mapping": {"options": [{"option": "approve", "primary": True}]},
    }


def test_pending_for_run_resolves_task_id_to_run_pk_and_filters():
    client = _RunScopedFakeClient(pending=[_pending_doc()], run_pk=149763)
    out = ManualInputAPI(client).pending_for_run("105189fa-task-id")
    # task_id -> log_list -> run pk 149763
    assert client.playbooks.log_calls == [{"task_id": "105189fa-task-id", "limit": 50}]
    # GET manual-wf-input with the workflow=<run_pk> filter
    ep, params = client.gets[-1]
    assert ep == "/api/wf/api/manual-wf-input/"
    assert params["workflow"] == "149763"
    assert params["format"] == "json"
    # typed return
    assert len(out) == 1
    from pyfsr.models._system import ManualInput

    assert isinstance(out[0], ManualInput)
    assert out[0].id == 51
    assert out[0].step_id == 2159467
    assert out[0].is_approval is False
    # the full prompt survives (input.schema + response_mapping.options)
    assert out[0].input.schema_.title == "Approve ingestion?"
    assert out[0].input.schema_.inputVariables[0].name == "analyst_comment"
    assert out[0].response_mapping.options[0].option == "approve"


def test_pending_for_run_picks_parent_run_not_the_child_that_shares_its_task_id():
    """The 8.0.1 gate-poll miss, as it happened live: a workflow_reference
    child's row sorted newest-first, the CHILD's pk got resolved, and the
    parent's paused approval gate never surfaced to a run-scoped poll."""
    client = _RunScopedFakeClient(pending=[_pending_doc()], run_pk=54747)
    client.playbooks._child_pk = 54748
    out = ManualInputAPI(client).pending_for_run("d489eea7-parent-task")

    _ep, params = client.gets[-1]
    assert params["workflow"] == "54747"  # the parent -- not the child 54748
    assert [m.id for m in out] == [51]


def test_pending_for_run_is_approval_filter_is_client_side():
    docs = [_pending_doc(mid=51, is_approval=False), _pending_doc(mid=52, is_approval=True)]
    client = _RunScopedFakeClient(pending=docs)
    out = ManualInputAPI(client).pending_for_run("tid", is_approval=True)
    assert [m.id for m in out] == [52]
    out_false = ManualInputAPI(_RunScopedFakeClient(pending=docs)).pending_for_run("tid", is_approval=False)
    assert [m.id for m in out_false] == [51]


def test_pending_for_run_empty_when_no_run_matches_task_id():
    class _NoRunPlaybooks:
        def log_list(self, *, task_id=None, limit=None, **kw):
            return {"hydra:member": []}

    class _C(FakeClient):
        def __init__(self):
            super().__init__()
            self.playbooks = _NoRunPlaybooks()
            self.gets = []

        def get(self, endpoint, params=None, **kwargs):
            self.gets.append(endpoint)
            return {}

    client = _C()
    assert ManualInputAPI(client).pending_for_run("nope") == []
    assert client.gets == []  # never queried manual-wf-input


def test_pending_for_run_wait_absorbs_registration_race(monkeypatch):
    # A run registers in the log store a beat after trigger() returns (measured
    # up to ~10s on 8.0.0): with wait>0 the lookup re-polls log_list instead of
    # answering an empty list that reads as "no pending inputs".
    sleeps = []
    monkeypatch.setattr("pyfsr.api.manual_input.time.sleep", sleeps.append)

    class _LateRunPlaybooks:
        def __init__(self):
            self.calls = 0

        def log_list(self, *, task_id=None, limit=None, **kw):
            self.calls += 1
            if self.calls < 3:
                return {"hydra:member": []}
            return {"hydra:member": [{"@id": "/wf/api/workflows/149764/"}]}

    class _C(FakeClient):
        def __init__(self):
            super().__init__()
            self.playbooks = _LateRunPlaybooks()
            self.gets = []

        def get(self, endpoint, params=None, **kwargs):
            self.gets.append((endpoint, params))
            if endpoint == "/api/wf/api/manual-wf-input/":
                return {"hydra:member": [_pending_doc()], "hydra:nextPage": None}
            return super().get(endpoint, params=params, **kwargs)

    client = _C()
    out = ManualInputAPI(client).pending_for_run("tid", wait=30)
    assert client.playbooks.calls == 3  # two empty polls, then registered
    assert len(sleeps) == 2
    ep, params = client.gets[-1]
    assert params["workflow"] == "149764"
    assert len(out) == 1


# ---------------------------------------------------------------------------
# Captured wire shapes -- these pin the fixtures to what a live 8.0.0 box
# actually returns. The three endpoints do NOT share a shape, and an earlier
# fixture invented one that merged them (a list row carrying `input` and a
# `step_iri`), which let a wrong `.title` claim go unnoticed.
# ---------------------------------------------------------------------------


def test_captured_list_row_is_summary_only_and_title_is_the_schema_title():
    from pyfsr._testing import client_captures as cap
    from pyfsr.models._system import ManualInput

    row = ManualInput.model_validate(cap.MANUAL_INPUT_LIST_RESPONSE["hydra:member"][0])
    # POST list_wfinput/ omits the prompt entirely -- these only exist on the
    # full shapes. A fixture that carries them here is fiction.
    assert row.input is None
    assert row.response_mapping is None
    assert row.custom_fields is None
    # ...and `workflow` is the encrypted Fernet token, not the numeric run id.
    assert isinstance(row.workflow, str) and row.workflow.startswith("gAAAAA")
    # The captured prompt is step "AskNumber" with title: "Enter a six digit
    # number" -- title is the latter, so the two can never be conflated again.
    assert row.title == "Enter a six digit number"


def test_captured_retrieve_is_full_and_carries_the_numeric_run_id():
    from pyfsr._testing import client_captures as cap
    from pyfsr.models._system import ManualInput

    full = ManualInput.model_validate(cap.MANUAL_INPUT_RETRIEVE_RESPONSE)
    assert full.workflow == 1  # numeric run id -- what wfinput_resume needs
    assert full.input.schema_.title == "Enter a six digit number"
    assert full.input.schema_.inputVariables[0].name == "my_number"
    opt = full.response_mapping.options[0]
    # step_iri is an /api/3/workflow_steps/<uuid> IRI (not a /api/wf/... path).
    assert opt.step_iri.startswith("/api/3/workflow_steps/")


def test_captured_pending_for_run_row_is_full_unlike_the_list_row():
    from pyfsr._testing import client_captures as cap
    from pyfsr.models._system import ManualInput

    # GET manual-wf-input/?workflow=<pk> returns the FULL row -- verified live.
    row = ManualInput.model_validate(cap.APPROVAL_MANUAL_INPUT_LIST_RESPONSE["hydra:member"][0])
    assert row.input is not None and row.response_mapping is not None
    assert row.workflow == 2  # numeric, so no follow-up retrieve() is needed
    # An approval gate is a manual_input with is_approval -- the wire reports it
    # as ApprovalManualInput. (The legacy `approval` step type never lands here.)
    assert row.is_approval is True
    assert row.type == "ApprovalManualInput"
    assert row.input.schema_.inputVariables == []  # button-only prompt
    # The non-primary button omits `primary` rather than sending False.
    assert row.response_mapping.options[0].primary is True
    assert row.response_mapping.options[1].primary is None


def test_captured_unwired_prompt_has_no_step_iri():
    from pyfsr._testing import client_captures as cap
    from pyfsr.models._system import ManualInput

    row = ManualInput.model_validate(cap.UNWIRED_MANUAL_INPUT_RETRIEVE_RESPONSE)
    # A Manual Input step with no `next:` -> its button carries no step_iri.
    assert row.response_mapping.options[0].step_iri is None


# ---------------------------------------------------------------------------
# Prompts with only buttons: the value names the button
# ---------------------------------------------------------------------------


def _buttons_only():
    doc = _retrieve_doc(
        options=[{"option": "Reject", "step_iri": "/iri/reject"}, {"option": "Approve", "step_iri": "/iri/approve"}]
    )
    doc["input"]["schema"]["inputVariables"] = []
    return doc


@pytest.mark.parametrize("value,iri", [("Approve", "/iri/approve"), (0, "/iri/reject")])
def test_answer_value_presses_the_button_when_the_prompt_has_no_fields(value, iri):
    client = FakeClient(retrieve=_buttons_only())
    ManualInputAPI(client).answer(value, input_id=5)
    body = next(p[1] for p in client.posts if "wfinput_resume" in p[0])
    assert (body["step_iri"], body["input"]) == (iri, {})


def test_answer_unknown_button_label_still_raises():
    client = FakeClient(retrieve=_buttons_only())
    with pytest.raises(LookupError):
        ManualInputAPI(client).answer("Maybe", input_id=5)


def test_auto_answer_takes_a_button_and_inputs():
    from types import SimpleNamespace

    from pyfsr.api.playbooks import PlaybooksAPI

    calls = []
    mi = SimpleNamespace(id=5, input=SimpleNamespace(schema_=SimpleNamespace(title="Review", inputVariables=[])))
    manual_input = SimpleNamespace(pending_for_run=lambda task_id: [mi], answer=lambda *a, **kw: calls.append((a, kw)))
    api = PlaybooksAPI(SimpleNamespace(manual_input=manual_input))
    on_poll = api._make_auto_answer("t-1", {"Review": {"option": "Approve", "inputs": {"why": "ok"}}})
    on_poll(None)
    on_poll(None)  # answered once only
    assert calls == [((), {"input_id": 5, "option": "Approve", "inputs": {"why": "ok"}})]

    calls.clear()
    log: list[str] = []
    api._make_auto_answer("t-1", {"Review": "Approve"}, log)(None)
    assert calls == [(("Approve",), {"input_id": 5})]
    assert log == ["Review"]  # the matched key, not the box's prompt text


# ---------------------------------------------------------------------------
# Auto-answer: child runs and regex title keys
# ---------------------------------------------------------------------------


def _prompt(mi_id, title, names=()):
    from types import SimpleNamespace

    variables = [SimpleNamespace(name=n) for n in names]
    return SimpleNamespace(
        id=mi_id, input=SimpleNamespace(schema_=SimpleNamespace(title=title, inputVariables=variables))
    )


class _TreeAPI:
    """A PlaybooksAPI whose run tree is a parent (pk 10) with one child (pk 11).

    ``pending`` maps a run pk (or the task id for the root listing) to its prompts.
    """

    def __init__(self, pending, *, answer_errors=0):
        from types import SimpleNamespace

        self.calls = []
        self.errors_left = answer_errors
        self.pending = pending
        self.manual_input = SimpleNamespace(
            pending_for_run=lambda task_id: list(self.pending.get("task", [])),
            pending_for_pk=lambda pk: list(self.pending.get(str(pk), [])),
            answer=self._answer,
        )
        self.api = PlaybooksAPI(SimpleNamespace(manual_input=self.manual_input))

    def _answer(self, *args, **kwargs):
        if self.errors_left:
            self.errors_left -= 1
            raise RuntimeError("transient")
        self.calls.append((args, kwargs))

    def run_tree(self, task_id, *, depth=3):
        from pyfsr.models import RunNode

        child = RunNode(pk="11", name="child", status="running")
        return RunNode(pk="10", name="parent", status="running", children=[child])


def _tree_api(pending, **kw):
    fake = _TreeAPI(pending, **kw)
    fake.api.run_tree = fake.run_tree
    return fake


def test_auto_answer_reaches_a_prompt_on_a_child_run_while_the_parent_waits():
    # the parent is paused on a prompt nobody answers; the child's prompt must still be answered
    fake = _tree_api(
        {"task": [_prompt(1, "Parent gate")], "11": [_prompt(2, "Shift handoff note")]},
    )
    on_poll = fake.api._make_auto_answer("t-1", {"Shift handoff note": "done"})
    on_poll(None)
    assert fake.calls == [(("done",), {"input_id": 2})]


def test_auto_answer_regex_key_matches_a_dynamic_title():
    fake = _tree_api({"task": [_prompt(7, "Review export of case 'Acme' (3 items)")]})
    on_poll = fake.api._make_auto_answer("t-1", {r"re:^Review export of case .* \(\d+ items\)$": 0})
    on_poll(None)
    assert fake.calls == [((0,), {"input_id": 7})]


def test_auto_answer_exact_title_beats_a_regex_key_and_values_stay_unchanged():
    from pyfsr.api.playbooks import match_answer

    answers = {"re:^Approve": "Reject", "Approve now": "Approve"}
    assert match_answer(answers, "Approve now", []) == ("Approve now", "Approve")
    assert match_answer(answers, "Approve later", []) == ("re:^Approve", "Reject")
    assert match_answer({"Approve": 1}, "Approve", []) == ("Approve", 1)  # exact keys keep working
    with pytest.raises(ValueError, match="not a valid regular expression"):
        match_answer({"re:[": 1}, "x", [])


def test_auto_answer_input_variable_name_still_matches_exactly():
    from pyfsr.api.playbooks import match_answer

    assert match_answer({"my_number": 5}, "Enter a number", ["my_number"]) == ("my_number", 5)


def test_auto_answer_retries_a_failed_answer_a_bounded_number_of_times():
    fake = _tree_api({"task": [_prompt(3, "Gate")]}, answer_errors=1)
    on_poll = fake.api._make_auto_answer("t-1", {"Gate": "Yes"})
    on_poll(None)  # first answer raises, retried on the next poll
    on_poll(None)
    assert fake.calls == [(("Yes",), {"input_id": 3})]


def test_auto_answer_gives_up_after_the_attempt_limit():
    fake = _tree_api({"task": [_prompt(3, "Gate")]}, answer_errors=5)
    on_poll = fake.api._make_auto_answer("t-1", {"Gate": "Yes"})
    on_poll(None)
    on_poll(None)
    with pytest.raises(RuntimeError, match="transient"):
        on_poll(None)
    assert fake.calls == []


def test_pending_for_pk_lists_by_the_given_run_pk():
    seen = []

    class _Client:
        def get(self, endpoint, params=None, **kwargs):
            seen.append(params)
            return {"hydra:member": [{"id": 9, "workflow": "11"}], "hydra:nextPage": None}

        def post(self, endpoint, data=None, params=None, **kwargs):  # empty inbox: no record-linked prompts
            return {"hydra:member": [], "hydra:nextPage": None}

    rows = ManualInputAPI(_Client()).pending_for_pk(11)
    assert [(r["id"], r["workflow"]) for r in rows] == [(9, "11")]
    assert seen[-1]["workflow"] == "11"


# ---------------------------------------------------------------------------
# record-linked prompts: the run-scoped GET (workflow=<run pk>) does not list
# them, so the lookup finds them through the inbox and retrieve (the 8.0.1 live
# miss on a root run whose approval card links an alert)
# ---------------------------------------------------------------------------


class _LinkedRunClient(FakeClient):
    """A box where a root run (pk 900) and a child (pk 901) each pause on a prompt.

    The GET filtered by ``workflow`` lists only unlinked prompts; the inbox lists
    every prompt with its ``record``, and ``retrieve`` reports the numeric run."""

    def __init__(self, *, linked_run=900, extra=()):
        super().__init__()
        self.playbooks = _FakePlaybooks(run_pk=900, child_pk=901)
        self.rows = {
            # linked: in the inbox only (record set), run pk comes from retrieve
            5: {"id": 5, "record": "/api/3/alerts/aaaa", "is_approval": True, "workflow": "gAAAtoken5"},
            # unlinked child prompt: the GET finds it
            6: {"id": 6, "record": "", "is_approval": False, "workflow": "gAAAtoken6"},
            **{r["id"]: r for r in extra},
        }
        self.run_of = {5: linked_run, 6: 901, **{r["id"]: r.get("_run", 900) for r in extra}}
        self.retrieved = []
        self.unauth_seen = []

    def get(self, endpoint, params=None, **kwargs):
        self.gets = getattr(self, "gets", []) + [params]
        if endpoint == "/api/wf/api/manual-wf-input/":
            hits = [
                dict(r, workflow=str(self.run_of[i]))
                for i, r in self.rows.items()
                if not r["record"] and str(self.run_of[i]) == str(params["workflow"])
            ]
            return {"hydra:member": hits, "hydra:nextPage": None}
        return super().get(endpoint, params=params, **kwargs)

    def post(self, endpoint, data=None, params=None, **kwargs):
        if endpoint.endswith("list_wfinput/"):
            unauth = str((params or {}).get("unauthenticated_input")) == "true"
            self.unauth_seen.append(unauth)
            return {"hydra:member": [dict(r) for r in self.rows.values()], "hydra:nextPage": None}
        if "retrieve_wfinput" in endpoint:
            mid = int(endpoint.split("manual-wf-input/")[1].split("/")[0])
            self.retrieved.append(mid)
            r = self.rows[mid]
            return _retrieve_doc_for(mid, r, self.run_of[mid])
        return super().post(endpoint, data=data, params=params, **kwargs)


def _retrieve_doc_for(mid, row, run):
    return {
        "id": mid,
        "workflow": run,
        "record": row["record"],
        "is_approval": row["is_approval"],
        "step_id": 7,
        "input": {"schema": {"title": f"Prompt {mid}", "inputVariables": []}},
        "response_mapping": {"options": [{"option": "Continue", "step_iri": "/api/3/wf-steps/x"}]},
    }


def test_pending_for_run_finds_a_root_prompt_that_links_a_record():
    client = _LinkedRunClient()
    rows = ManualInputAPI(client).pending_for_run("tid")  # root run 900 via log_list
    assert [r.id for r in rows] == [5]  # the linked root prompt, not the child's
    assert rows[0].workflow == 900 and rows[0].record == "/api/3/alerts/aaaa"
    assert rows[0].input.schema_.title == "Prompt 5"  # full row from retrieve
    assert client.retrieved == [5, 6]  # the GET found nothing for run 900, so the inbox rows are opened
    assert client.unauth_seen == [False, True]  # both inbox scopes were read


def test_pending_for_pk_finds_a_linked_child_prompt_too():
    client = _LinkedRunClient(linked_run=901)
    assert sorted(r.id for r in ManualInputAPI(client).pending_for_pk(901)) == [5, 6]


def test_linked_rows_are_opened_once_and_not_for_other_runs():
    client = _LinkedRunClient(linked_run=777)  # the linked prompt belongs to another run
    api = ManualInputAPI(client)
    assert [r.id for r in api.pending_for_run("tid")] == []
    api.pending_for_run("tid")
    api.pending_for_run("tid")
    assert client.retrieved == [5, 6]  # each row's run is cached per input id


def test_a_row_that_cannot_be_opened_does_not_hide_the_others():
    class _Refuses(_LinkedRunClient):
        def post(self, endpoint, data=None, params=None, **kwargs):
            if "retrieve_wfinput" in endpoint and "/5/" in endpoint:
                raise PermissionError("owner-scoped")
            return super().post(endpoint, data=data, params=params, **kwargs)

    client = _Refuses(linked_run=901)  # both prompts on the child run
    assert [r.id for r in ManualInputAPI(client).pending_for_pk(901)] == [6]


def test_limit_returns_the_single_run_page_only():
    client = _LinkedRunClient(linked_run=901)
    assert [r.id for r in ManualInputAPI(client).pending_for_pk(901, limit=10)] == [6]
    assert client.unauth_seen == []  # no inbox listing for a paged read


def test_a_gate_the_run_scoped_get_misses_is_found_through_the_inbox():
    """8.0.1: ``workflow=<pk>`` returned nothing for a team-assigned, unlinked gate."""

    class _GetBlind(_LinkedRunClient):
        def get(self, endpoint, params=None, **kwargs):
            if endpoint == "/api/wf/api/manual-wf-input/":
                return {"hydra:member": [], "hydra:nextPage": None}
            return super().get(endpoint, params=params, **kwargs)

    client = _GetBlind(linked_run=777)
    assert [r.id for r in ManualInputAPI(client).pending_for_pk(901)] == [6]
