"""Typed models for the playbook *run* surface (``client.playbooks``).

Two families live here:

- **Output shapes** (``ApiResult`` subclasses) -- the flattened dicts that
  :class:`~pyfsr.api.playbooks.PlaybooksAPI` returns by default. They stay
  dict-compatible (``r["status"]`` / ``r.get(...)`` / ``"pk" in r``) so callers
  written against the old dict API keep working, while new code gets typed
  fields and IDE completion. The full, unshaped run entity is
  :class:`~pyfsr.models.WorkflowRun`; these are the curated *views* of it.

- **Input requests** (``BaseModel`` subclasses) -- typed, validated argument
  bundles for the write verbs (trigger / resume / approval / create). Each
  exposes :meth:`to_body` to build the wire payload. ``PlaybooksAPI`` constructs
  these internally from keyword args (mapping pydantic ``ValidationError`` back
  to a friendly :class:`ValueError`), but callers may also build and pass one
  directly.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator

from ._integration import ApiResult

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def _alert_iri(ref: str) -> str:
    """Expand a bare alert uuid/ref to a full ``/api/3/alerts/<uuid>`` IRI."""
    if ref.startswith("/api/"):
        return ref
    return f"/api/3/alerts/{ref.rstrip('/').split('/')[-1].split(':')[-1]}"


# ---------------------------------------------------------------- output shapes
class RunSummary(ApiResult):
    """A flattened playbook-run summary (the default :class:`~pyfsr.api.playbooks.PlaybooksAPI` view).

    Produced by ``_shape_run`` for
    :meth:`~pyfsr.api.playbooks.PlaybooksAPI.execution_history`,
    :meth:`~pyfsr.api.playbooks.PlaybooksAPI.last_run`,
    :meth:`~pyfsr.api.playbooks.PlaybooksAPI.wait`, and friends. ``pk`` is the
    trailing segment of the run's ``@id`` (what :meth:`~pyfsr.api.playbooks.PlaybooksAPI.get_execution` takes);
    ``source`` is ``"live"`` or ``"historical"`` (which run table it came from).
    """

    task_id: str | None = None
    name: str | None = None
    status: str | None = None
    error_message: str | None = None
    modified: str | None = None
    uuid: str | None = None
    pk: str | None = None
    source: str | None = None


class ArchivedRun(ApiResult):
    """One archived playbook run (:meth:`~pyfsr.api.playbooks.PlaybooksAPI.historical_run`).

    The row ``GET /api/wf/api/historical-workflows/<id>/`` returns. Fields the box sends
    beyond these stay reachable by key (``extra``).
    """

    name: str | None = None
    status: str | None = None
    task_id: str | None = None
    created: str | None = None
    modified: str | None = None
    node_name: str | None = None
    result: Any = None


class RunOrigin(ApiResult):
    """Who or what started one playbook run (:meth:`~pyfsr.api.playbooks.PlaybooksAPI.run_origin`).

    Derived client-side from the run row, the playbook's trigger step and the
    enabled schedules; not a wire entity. ``kind`` is one of:

    - ``person``: a user started it (the Execute button, the API as a user).
      ``person_iri`` is the ``/api/3/people/<uuid>``; ``person_name`` when looked up.
    - ``system_trigger``: the appliance fired it (a record create/update, or a
      run resumed from an approval link). ``trigger_step`` says which trigger.
    - ``called``: another playbook started it (``parent_pk`` is that run's pk).
    - ``schedule``: a cron tick started it. ``schedule_name`` is the periodic
      task, ``schedule_tick`` the UTC minute it matched.
    - ``system``: none of the above could be shown from the row.

    ``trigger_step`` is the playbook's trigger ``stepType`` name when it was known
    (for example ``cybersponse.post_create``).
    """

    kind: str
    person_iri: str | None = None
    person_name: str | None = None
    parent_pk: str | None = None
    schedule_name: str | None = None
    schedule_tick: str | None = None
    trigger_step: str | None = None


class RunStep(ApiResult):
    """One step's outcome within a run, as reshaped by :meth:`~pyfsr.api.playbooks.PlaybooksAPI.run_env`.

    Timing fields (``start_time`` / ``end_time`` / ``duration_ms``) are parsed
    from the wire's ``started`` / ``completed`` ISO timestamps -- available
    when ``step_detail=True`` (which :meth:`~pyfsr.api.playbooks.PlaybooksAPI.run_env` always sets).
    """

    status: str | None = None
    result: Any | None = None
    start_time: str | None = None
    end_time: str | None = None
    duration_ms: int | None = None
    #: Threshold :attr:`is_slow` compares against. Excluded from serialization --
    #: it is a client-side view setting, not a field the appliance sends.
    slow_threshold_ms: int = Field(default=30_000, exclude=True)

    @property
    def is_slow(self) -> bool:
        """``True`` when ``duration_ms`` exceeds :attr:`slow_threshold_ms` (default 30s)."""
        return self.duration_ms is not None and self.duration_ms > self.slow_threshold_ms


class RunStepSnapshot(ApiResult):
    """A slim per-step outcome snapshot for :meth:`~pyfsr.api.playbooks.PlaybooksAPI.run_tree` (``steps=True``).

    A trimmed preview of a step's result -- enough for an agent to decide whether
    to call :meth:`~pyfsr.api.playbooks.PlaybooksAPI.run_env` for the full detail,
    without the full result bloating the tree. ``result_preview`` is the step's
    ``result`` JSON-encoded and capped to ~500 chars.

    Timing fields (``start_time`` / ``end_time`` / ``duration_ms``) are parsed
    from the wire's ``started`` / ``completed`` ISO timestamps.
    """

    name: str | None = None
    status: str | None = None
    result_preview: str | None = None
    start_time: str | None = None
    end_time: str | None = None
    duration_ms: int | None = None
    #: Threshold :attr:`is_slow` compares against. Excluded from serialization --
    #: it is a client-side view setting, not a field the appliance sends.
    slow_threshold_ms: int = Field(default=30_000, exclude=True)

    @property
    def is_slow(self) -> bool:
        """``True`` when ``duration_ms`` exceeds :attr:`slow_threshold_ms` (default 30s)."""
        return self.duration_ms is not None and self.duration_ms > self.slow_threshold_ms


class RunEnv(ApiResult):
    """A run's Jinja-context view, from :meth:`~pyfsr.api.playbooks.PlaybooksAPI.run_env`.

    ``env`` is the run's top-level environment (input/request/resources/…);
    ``steps`` is keyed by step display name. In Jinja a step is referenced as
    ``vars.steps.<name with spaces replaced by underscores>``. ``name`` is the
    run's playbook display name (handy for pulling the live playbook back).
    """

    name: str | None = None
    env: dict[str, Any] = Field(default_factory=dict)
    status: str | None = None
    steps: dict[str, RunStep] = Field(default_factory=dict)


class RunNode(ApiResult):
    """One node in a run tree, from :meth:`~pyfsr.api.playbooks.PlaybooksAPI.run_tree`.

    The run plus its referenced-child runs (linked by ``parent_wf``), recursively.
    ``pk`` is the numeric run id; ``children`` are the sub-playbook runs this run
    spawned. Encodes the trigger->run->child linkage so callers don't have to find
    the parent by name in the raw ``/api/wf/api/workflows`` listing.

    ``steps`` carries a slim per-step snapshot (name/status/result_preview) on
    the root node when ``run_tree(steps=True)``; empty otherwise (and always
    empty on child nodes). Call :meth:`~pyfsr.api.playbooks.PlaybooksAPI.run_env`
    for a child's full step detail.
    """

    pk: str | None = None
    name: str | None = None
    status: str | None = None
    task_id: str | None = None
    children: list[RunNode] = Field(default_factory=list)
    steps: list[RunStepSnapshot] = Field(default_factory=list)


class WaitProgress(BaseModel):
    """A single poll snapshot handed to the ``on_poll`` callback of
    :meth:`~pyfsr.api.playbooks.PlaybooksAPI.wait_for_task`.

    Lets a caller act on the live run *between* polls -- answer a pending
    manual-input gate, patch a field to unblock an SLA timer, log progress --
    without re-implementing the poll loop. ``tree`` is the freshly-fetched
    :class:`RunNode`; ``poll_count`` counts polls so far (1-based);
    ``elapsed_s`` is seconds since the wait began; ``is_terminal`` is ``True``
    on the final poll (the run has reached a terminal status and the wait is
    about to return).

    Return ``False`` from the callback to stop waiting early and return the
    current tree; return ``None``/``True`` (or nothing) to keep polling.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    tree: RunNode
    poll_count: int
    elapsed_s: float
    is_terminal: bool


class RunFailure(ApiResult):
    """The slim failure projection from :meth:`~pyfsr.api.playbooks.PlaybooksAPI.why_failed`.

    ``failing_step`` is the display name of the first non-success step (``None``
    if the run succeeded); ``error_message`` is the step-level error when present,
    else the run's top-level error.
    """

    status: str | None = None
    failing_step: str | None = None
    error_message: str | None = None
    pk: str | None = None


class RunResult(ApiResult):
    """The typed result of :meth:`~pyfsr.api.playbooks.PlaybooksAPI.run_and_wait`.

    The all-in-one outcome of a trigger-and-poll cycle: the run's terminal
    status, per-step snapshots (with timing), failure details, and child-run
    results (for sub-playbook chains). Everything an agent needs to debug a
    playbook in one object.
    """

    status: str | None = None
    task_id: str | None = None
    pk: str | None = None
    name: str | None = None
    steps: list[RunStepSnapshot] = Field(default_factory=list)
    failure: RunFailure | None = None
    children: list[RunResult] = Field(default_factory=list)
    #: The ``answers`` keys that answered a prompt during the run, in the order they
    #: were used (one entry per answered prompt; root and child runs alike).
    answered: list[str] = Field(default_factory=list)

    @property
    def succeeded(self) -> bool:
        """``True`` when ``status == "finished"``."""
        return self.status == "finished"

    @property
    def slow_steps(self) -> list[RunStepSnapshot]:
        """Steps flagged slow by each step's own :attr:`RunStepSnapshot.slow_threshold_ms` (default 30s)."""
        return [s for s in self.steps if s.is_slow]


class TriggerResponse(ApiResult):
    """The response from a trigger verb (``trigger`` / ``trigger_by_name`` / ``trigger_action``).

    Normally ``{"task_id": "<run-uuid>"}``, but a trigger that starts more than
    one run (e.g. an API-endpoint route bound to several playbooks) returns
    ``task_id`` as a **list** of run-uuids -- so this accepts either. Extra keys
    (e.g. a deferred 202 envelope) are preserved. Use :attr:`task_ids` for a
    uniform list, or :attr:`task_id` to track the started run with
    :meth:`~pyfsr.api.playbooks.PlaybooksAPI.wait`.

    The routes do not agree on the key. Live-verified on the record-action route
    (``/api/triggers/1/action/<route>``): it answers ``{"task_ids": [...]}`` --
    **plural** -- where the manual-execute route (``notrigger``) answers
    ``{"task_id": "..."}``. Because only ``task_id`` was declared, a wire
    ``task_ids`` used to land in ``model_extra`` while the :attr:`task_ids`
    *property* (which normalizes ``task_id``) shadowed it and returned ``[]`` --
    so ``trigger_action`` callers could not reach the run they had just started
    through either accessor. ``_absorb_plural_task_ids`` folds the plural wire
    key into ``task_id`` before validation, making both accessors work for both
    routes and honouring this docstring's "task_id may be a list" contract.
    """

    task_id: str | list[str] | None = None
    #: The wf-engine URL of the (re-)queued run -- answered by the
    #: ``/api/wf/api/workflows/<pk>/start/`` re-queue route.
    url: str | None = None
    _failure: Exception | None = PrivateAttr(default=None)

    @classmethod
    def _from_failure(cls, exc: Exception) -> TriggerResponse:
        """A response for a trigger the server answered with an error status."""
        response = cls()
        response._failure = exc
        return response

    @model_validator(mode="before")
    @classmethod
    def _absorb_plural_task_ids(cls, data: Any) -> Any:
        """Fold the action route's plural ``task_ids`` wire key into ``task_id``."""
        if isinstance(data, dict) and data.get("task_id") is None and data.get("task_ids") is not None:
            data = {**data, "task_id": data["task_ids"]}
        return data

    @property
    def task_ids(self) -> list[str]:
        """``task_id`` normalized to a list (empty when absent)."""
        if self.task_id is None:
            return []
        return list(self.task_id) if isinstance(self.task_id, list) else [self.task_id]

    @property
    def ok(self) -> bool:
        """``True`` when the trigger was accepted (a 2xx answer); ``False`` when the server answered an error status.

        Example::

            trig = client.playbooks.trigger_by_name("my-hook")
            if trig.ok:
                run_ids = trig.task_ids
        """
        return self._failure is None

    def raise_for_status(self) -> None:
        """Raise the error the server answered, if any; do nothing when :attr:`ok` is ``True``.

        Raises the same :class:`~pyfsr.exceptions.FortiSOARException` subclass, with the same
        message and ``response``, that :meth:`~pyfsr.api.playbooks.PlaybooksAPI.trigger_by_name`
        raised before it stopped raising on status.

        Example::

            trig = client.playbooks.trigger_by_name("my-hook", body={"a": 1})
            trig.raise_for_status()  # ResourceNotFoundError / APIError / ... on a 4xx or 5xx
            print(trig.task_id)
        """
        if self._failure is not None:
            raise self._failure


class RunCount(ApiResult):
    """The run-count envelope (``GET /api/wf/api/workflows/count/``).

    Live-verified shape: a single ``count`` key. ``resp["count"]`` and
    ``resp.count`` both work.
    """

    count: int | None = None


class RetryResult(ApiResult):
    """The retry queue acknowledgement (``GET /api/wf/api/workflows/<pk>/retry/``).

    Live-captured shape: a fresh ``task_id`` for the retried run plus a
    ``result`` message (``"workflow retry queued"``). Track the retried run
    with :meth:`~pyfsr.api.playbooks.PlaybooksAPI.wait`.
    """

    task_id: str | None = None
    result: str | None = None


class TerminateResult(ApiResult):
    """The revoke acknowledgement (``POST /api/wf/workflow/revoke/tasks/``).

    Live-verified shape: ``{"message": "Success."}`` when the run (the
    ``wfLogId`` in the request body) was revoked.
    """

    message: str | None = None


class UpsertSummary(ApiResult):
    """What :meth:`~pyfsr.api.playbooks.PlaybooksAPI.upsert_playbooks` did, per workflow uuid.

    The upsert pass is orchestrated client-side (create-empty-then-fill vs.
    update-in-place), so this is a derived summary, not a wire envelope --
    each list holds the workflow uuids that were created vs. updated.
    Unrelated to :class:`pyfsr.records.BulkUpsertResult` (the bulk write
    endpoints' ``success``/``failure`` multi-status envelope).
    """

    created: list[str] = []
    updated: list[str] = []


class HistoricalStep(ApiResult):
    """One executed step (``GET /api/wf/api/historical-steps/``).

    The step's inputs, result and timing inside its parent run. ``args``/
    ``data``/``input``/``result``/``initial`` are free-form step payloads;
    ``metadata`` nests the step's design metadata (``template_iri``, canvas
    position, the step's ``stepType`` display info). ``@id``/``@type`` stay
    reachable as extras (``row["@id"]``).

    Live-verified on 8.0.0: the ``task_id`` filter resolves a run's steps
    precisely; ``status``/``name`` also filter; query params the endpoint
    does not know (e.g. ``workflow_id``) are silently ignored.
    """

    name: str | None = None
    status: str | None = None
    task_id: str | None = None
    workflow_id: str | int | None = None
    parent_id: str | int | None = None
    input: Any | None = None
    result: Any | None = None
    args: dict[str, Any] | None = None
    data: dict[str, Any] | None = None
    initial: Any | None = None
    started: str | None = None
    completed: str | None = None
    created: str | None = None
    modified: str | None = None
    metadata: dict[str, Any] | None = None


class DiagnoseStep(ApiResult):
    """One step row inside a :class:`DiagnoseReport`.

    ``definition_steps`` rows carry ``step_type``; ``executed_not_defined``
    (drift) rows carry only ``name``/``status``.
    """

    name: str | None = None
    step_type: str | None = None
    status: str | None = None


class DiagnosePlaybook(ApiResult):
    """The playbook reference inside a :class:`DiagnoseReport`."""

    name: str | None = None
    uuid: str | None = None


class DiagnoseReport(ApiResult):
    """The structured comparison :meth:`~pyfsr.api.playbooks.PlaybooksAPI.diagnose_run` returns.

    Diff of the playbook's **definition** (step graph) against a **run**
    (executed steps): every defined step with the status the run recorded for
    it (``None`` = the engine never reached it), steps the run recorded that
    the definition lacks (``executed_not_defined`` -- drift, e.g. after a
    re-publish), and the first failing step + its error message.

    ``verdict`` is one of ``completed``/``failed``/``running``/``no_run``/
    ``no_definition`` (or the raw run status when it maps to none of those);
    :attr:`summary` is a one-line human rendering. The report states facts --
    whether the reached/skipped set matches intent is the caller's judgement.
    """

    verdict: str
    summary: str
    playbook: DiagnosePlaybook
    definition_steps: list[DiagnoseStep]
    executed_not_defined: list[DiagnoseStep]
    not_reached: list[str]
    run: RunSummary | None = None
    failing_step: str | None = None
    error_message: str | None = None


class WorkflowStep(ApiResult):
    """A playbook step record (``GET``/``PUT /api/3/workflow_steps/<uuid>``).

    The appliance's ``@type`` for these rows is ``WorkflowStep``.
    ``arguments`` carries the step's configuration (connector/operation,
    input mappings, and the ``timeout`` block
    :meth:`~pyfsr.api.playbooks.PlaybooksAPI.set_step_timeout` writes);
    ``stepType`` is the designer's step-type descriptor (display name, icon,
    colour -- shape varies per step type); ``top``/``left`` are the canvas
    position (strings, as stored). ``@id``/``@type``/``@context`` stay
    reachable as extras.

    Live-verified on 8.0.0: a ``PUT`` of ``{"arguments": ...}`` answers the
    full updated record (same key set as the ``GET``).
    """

    name: str | None = None
    description: str | None = None
    arguments: dict[str, Any] | None = None
    status: str | None = None
    #: Canvas position as stored by the designer (string coordinates).
    top: str | None = None
    left: str | None = None
    step_type: dict[str, Any] | None = Field(default=None, alias="stepType")
    group: str | None = None
    uuid: str | None = None


# ------------------------------------------------------------- input requests
class _RequestModel(BaseModel):
    """Base for typed write-request bodies. Forbids unknown keys so a typo'd
    field is caught at construction rather than silently posted."""

    model_config = ConfigDict(extra="forbid")


class TriggerRequest(_RequestModel):
    """Typed body for :meth:`~pyfsr.api.playbooks.PlaybooksAPI.trigger`.

    ``records`` accepts a single ref or a list; bare uuids/refs are expanded to
    ``/api/3/alerts/<uuid>`` IRIs. ``env`` keys are merged into the body verbatim
    for the rare playbook expecting a custom trigger envelope.
    """

    records: list[str] = Field(default_factory=list)
    inputs: dict[str, Any] | None = None
    env: dict[str, Any] = Field(default_factory=dict)

    @field_validator("records", mode="before")
    @classmethod
    def _coerce_records(cls, v: Any) -> Any:
        if v is None:
            return []
        if isinstance(v, str):
            return [v]
        return v

    def to_body(self) -> dict[str, Any]:
        """Render the request as the JSON body FortiSOAR's trigger route expects."""
        body: dict[str, Any] = dict(self.env)
        if self.records:
            body["records"] = [_alert_iri(r) for r in self.records]
        if self.inputs is not None:
            body["inputs"] = self.inputs
        return body


class TriggerActionRequest(_RequestModel):
    """Typed body for :meth:`~pyfsr.api.playbooks.PlaybooksAPI.trigger_action`
    (the record-action / ``cybersponse.action`` trigger route)."""

    module: str
    record_uuid: str | None = None
    record_uuids: list[str] | None = None
    playbook_uuid: str | None = None
    env: dict[str, Any] = Field(default_factory=dict)

    @field_validator("module")
    @classmethod
    def _non_empty(cls, v: str) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("must be a non-empty string")
        return v.strip()

    @model_validator(mode="after")
    def _one_or_many(self) -> TriggerActionRequest:
        if bool(self.record_uuid and self.record_uuid.strip()) == bool(self.record_uuids):
            raise ValueError("pass exactly one of record_uuid (one record) or record_uuids (several)")
        return self

    def to_body(self) -> dict[str, Any]:
        """Render the action-trigger JSON body: one record, or the bulk Execute shape."""
        body: dict[str, Any] = dict(self.env)
        uuids = [u.strip() for u in self.record_uuids] if self.record_uuids else [str(self.record_uuid).strip()]
        body["singleRecordExecution"] = not self.record_uuids
        body["__resource"] = self.module
        body["records"] = [f"/api/3/{self.module}/{u}" for u in uuids]
        if self.playbook_uuid is not None:
            body["__uuid"] = self.playbook_uuid
        return body


class ResumeRequest(_RequestModel):
    """Typed body for :meth:`~pyfsr.api.playbooks.PlaybooksAPI.resume`
    (manual-input / approval resume)."""

    manual_input_id: int
    input: Any = None
    step_iri: str | None = None
    step_id: str | None = None
    approved: bool | None = None
    user: str | None = None

    def to_body(self) -> dict[str, Any]:
        """Render the manual-input/approval resume JSON body."""
        body: dict[str, Any] = {
            "input": self.input,
            "step_iri": self.step_iri,
            "step_id": self.step_id,
            "manual_input_id": int(self.manual_input_id),
        }
        if self.approved is not None:
            body["approved"] = bool(self.approved)
        if self.user is not None:
            body["user"] = self.user
        return body


class ApprovalRequest(_RequestModel):
    """Typed body for :meth:`~pyfsr.api.playbooks.PlaybooksAPI.approval`."""

    decision: str
    comment: str | None = None

    @field_validator("decision")
    @classmethod
    def _non_empty(cls, v: str) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("approval decision must be a non-empty string")
        return v

    def to_body(self) -> dict[str, Any]:
        """Render the approval-decision JSON body."""
        body: dict[str, Any] = {"decision": self.decision}
        if self.comment is not None:
            body["comment"] = self.comment
        return body


class CreatePlaybookRequest(_RequestModel):
    """Typed body for :meth:`~pyfsr.api.playbooks.PlaybooksAPI.create_playbook`.

    Deliberately **shallow**: it validates the playbook-definition envelope
    (name / collection / flags / picklist IRIs) and passes any other fields
    through verbatim. The deep step/route shape is owned by the ``fsr_playbooks``
    compiler, not this model.
    """

    model_config = ConfigDict(extra="allow")

    name: str
    collection: str
    is_active: bool = True
    remote_executable: bool = False
    priority: str | None = None
    origin: str | None = None

    @field_validator("name")
    @classmethod
    def _name_non_empty(cls, v: str) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("create_playbook() requires a non-empty name")
        return v.strip()

    @field_validator("collection")
    @classmethod
    def _collection_non_empty(cls, v: str) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("create_playbook() requires a collection uuid or IRI")
        return v.strip()

    def to_body(self) -> dict[str, Any]:
        """Render the playbook-definition JSON body, expanding the collection to an IRI."""
        coll = self.collection
        coll_iri = coll if coll.startswith("/api/") else f"/api/3/workflow_collections/{coll}"
        body: dict[str, Any] = {
            "name": self.name,
            "collection": coll_iri,
            "isActive": self.is_active,
            "remoteExecutableFlag": self.remote_executable,
        }
        # Pass-through extras (model_config extra="allow").
        body.update(self.__pydantic_extra__ or {})
        if self.priority is not None:
            body["priority"] = self.priority
        if self.origin is not None:
            body["playbookOrigin"] = self.origin
        return body


# --------------------------------------------------------- version-control shapes
class PlaybookVersion(ApiResult):
    """One saved playbook snapshot (the ``workflow_versions`` module).

    FortiSOAR's playbook "version control" is a **snapshot history**, not a
    revision/diff resource: each version is a frozen copy of the playbook
    stored under ``/api/3/workflow_versions`` (capped at 20 per playbook). A
    version is either a manual snapshot (``autosave=False``, a caller-supplied
    ``note``) or an editor auto-save (``autosave=True``).

    ``json`` is the snapshot payload -- the full workflow definition
    stringified (``steps`` / ``routes`` / ``groups`` / ``triggerStep`` / …).
    It is populated on ``list_versions`` / ``get_version`` but **not** echoed
    back by ``create_version`` (the server omits the blob on the POST
    response); fetch the version again to read ``json``. ``workflow`` is the
    embedded workflow the snapshot belongs to.
    """

    note: str | None = None
    autosave: bool | None = None
    uuid: str | None = None
    # Stored under ``snapshot_json`` to avoid shadowing pydantic's ``.json()``
    # method; the wire field is ``json`` (alias), and the ``snapshot`` property
    # below exposes it under a name that doesn't clash with BaseModel.
    snapshot_json: str | None = Field(default=None, alias="json")
    workflow: Any | None = None
    create_date: float | None = Field(default=None, alias="createDate")
    modify_date: float | None = Field(default=None, alias="modifyDate")

    @property
    def snapshot(self) -> str | None:
        """The snapshot payload (stringified workflow). Wire field ``json``."""
        return self.snapshot_json

    @property
    def workflow_iri(self) -> str | None:
        """The snapshot's workflow ``@id`` (the playbook it belongs to)."""
        wf = self.workflow
        if isinstance(wf, dict):
            return wf.get("@id")
        return wf if isinstance(wf, str) else None

    def parsed_json(self) -> dict[str, Any]:
        """Decode the snapshot's ``json`` field into the workflow dict.

        Raises ``ValueError`` if ``json`` is absent (e.g. a ``create_version``
        response, which does not echo the blob) -- call ``get_version`` first.
        """
        if not self.snapshot_json:
            raise ValueError(
                "version has no json payload (create_version does not echo one); "
                "call get_version() to load the snapshot"
            )
        import json as _json

        return dict(_json.loads(self.snapshot_json))


class VersionStepDelta(ApiResult):
    """One changed step between two playbook versions (:meth:`~pyfsr.api.playbooks.PlaybooksAPI.diff_versions`).

    ``field`` is the top-level step key that differs (``arguments``,
    ``name``, ``stepType``…); ``from`` / ``to`` are the old / new values
    (``Any`` -- may be dicts, strings, or ``None``).
    """

    step: str | None = None
    field: str | None = None
    from_value: Any | None = Field(default=None, alias="from")
    to_value: Any | None = Field(default=None, alias="to")


class VersionDiff(ApiResult):
    """A step-graph diff between two playbook snapshots (:meth:`~pyfsr.api.playbooks.PlaybooksAPI.diff_versions`).

    Steps are keyed by ``uuid``. ``added`` / ``removed`` are step uuids present
    in only one side; ``changed`` holds per-step field deltas. ``routes`` /
    ``groups`` are the simpler added/removed-uuid lists for those graphs.
    """

    added: list[str] = Field(default_factory=list)
    removed: list[str] = Field(default_factory=list)
    changed: list[VersionStepDelta] = Field(default_factory=list)
    routes_added: list[str] = Field(default_factory=list)
    routes_removed: list[str] = Field(default_factory=list)
    groups_added: list[str] = Field(default_factory=list)
    groups_removed: list[str] = Field(default_factory=list)

    @property
    def is_clean(self) -> bool:
        """True when the two snapshots are identical (no added/removed/changed)."""
        return not (
            self.added
            or self.removed
            or self.changed
            or self.routes_added
            or self.routes_removed
            or self.groups_added
            or self.groups_removed
        )


class CreateVersionRequest(_RequestModel):
    """Typed body for :meth:`~pyfsr.api.playbooks.PlaybooksAPI.create_version`.

    Mirrors FortiSOAR's editor ``saveSnapshot`` wire: ``json`` is the prepared
    workflow stringified, ``workflow`` is the workflow IRI, ``modifyDate`` is
    an epoch second timestamp. ``note`` labels the snapshot.
    """

    workflow: str
    # Wire field is ``json``; renamed on the model to avoid shadowing
    # pydantic's ``.json()`` method (see :class:`PlaybookVersion`).
    snapshot_json: str = Field(alias="json")
    note: str = ""
    modify_date: int | None = None

    @field_validator("workflow")
    @classmethod
    def _workflow_non_empty(cls, v: str) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("create_version() requires a workflow IRI")
        return v

    def to_body(self) -> dict[str, Any]:
        """Render the snapshot-create JSON body (the editor's ``Q()`` shape)."""
        body: dict[str, Any] = {
            "note": self.note,
            "json": self.snapshot_json,
            "workflow": self.workflow,
        }
        if self.modify_date is not None:
            body["modifyDate"] = self.modify_date
        return body


# ---------------------------------------------------------------------------
# workflow_collections deploy / import reports (derived, not wire entities)
# ---------------------------------------------------------------------------


class DeployReport(ApiResult):
    """The plan-and-outcome report :meth:`~pyfsr.api.workflow_collections.WorkflowCollectionsAPI.deploy`
    returns.

    Derived client-side. ``new``/``changed``/``unchanged`` compare the source
    YAML's workflows against the live collection (by fingerprint); ``created``
    /``updated`` are what the in-place upsert actually did; ``pruned`` lists
    the soft-deleted orphans. ``diverged`` maps a workflow to the box-only
    steps a deploy would delete (empty unless ``overwrite_changed=True`` was
    passed). ``rename`` appears when an adopted import stub took the source's
    name. Dict-compatible, so ``report["created"]`` keeps working.
    """

    collection: str | None = None
    collection_uuid: str | None = None
    backup: str | None = None
    new: list[str] = Field(default_factory=list)
    changed: list[str] = Field(default_factory=list)
    unchanged: list[str] = Field(default_factory=list)
    diverged: dict[str, list[str]] = Field(default_factory=dict)
    orphans: list[str] = Field(default_factory=list)
    created: list[str] = Field(default_factory=list)
    updated: list[str] = Field(default_factory=list)
    pruned: list[str] = Field(default_factory=list)
    dry_run: bool = False


class ImportZipReport(ApiResult):
    """What :meth:`~pyfsr.api.workflow_collections.WorkflowCollectionsAPI.import_export_zip`
    did with a UI-export bundle.

    Derived client-side: ``collections`` holds the imported
    :class:`~pyfsr.models.WorkflowCollection` records, ``modules_created``
    the module type-names it created, ``records_created`` the record IRIs it
    created, and ``picklists_patched`` the count of hardcoded picklist IRIs
    replaced with Jinja ``picklist`` filters. Dict-compatible.
    """

    collections: list[Any] = Field(default_factory=list)
    modules_created: list[str] = Field(default_factory=list)
    records_created: list[str] = Field(default_factory=list)
    picklists_patched: int = 0
