"""Playbook run history and manual-input resume.

Wraps FortiSOAR's workflow-run surface (``/api/wf/api``). Accessed as
``client.playbooks``.

Run history lives in two tables: ``/workflows/`` holds recent/live runs, but
FortiSOAR purges them to ``/historical-workflows/`` every ~30-60 min (the
historical table also carries richer inline fields). ``execution_history()``
queries both and merges them, deduped by IRI and sorted newest-first.

Example:
    >>> client.playbooks.list(limit=10)                                    # doctest: +SKIP
    >>> client.playbooks.get_definition("<uuid>")                          # doctest: +SKIP
    >>> client.playbooks.create_playbooks([payload])                      # doctest: +SKIP
    >>> client.playbooks.execution_history(playbook="Block IP", limit=5)  # doctest: +SKIP
    >>> client.playbooks.last_run(playbook="Block IP")                    # doctest: +SKIP
    >>> client.playbooks.why_failed(playbook="Block IP")                  # doctest: +SKIP
    >>> client.playbooks.get_execution("<run-pk>")                         # doctest: +SKIP
    >>> client.playbooks.search_executions("High Risk", status="failed")  # doctest: +SKIP
"""

from __future__ import annotations

import builtins
import json
import re
import time
import urllib.parse
import warnings
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any
from uuid import uuid4 as _uuid4

from pydantic import ValidationError

from ..exceptions import (
    AuthenticationError,
    FortiSOARException,
    NoRunCreatedError,
    PermissionError,
    ResourceNotFoundError,
)
from ..jinja_validate import JinjaIssue
from ..models import (
    ArchivedRun,
    BaseRecord,
    CreatePlaybookRequest,
    CreateVersionRequest,
    DiagnoseReport,
    HistoricalStep,
    HydraCollection,
    ManualInput,
    ManualInputOption,
    ManualInputResume,
    ManualTriggerInfo,
    PlaybookVersion,
    Projection,
    ResumeRequest,
    RetryResult,
    RunCount,
    RunEnv,
    RunFailure,
    RunNode,
    RunOrigin,
    RunResult,
    RunStep,
    RunStepSnapshot,
    RunSummary,
    TerminateResult,
    TriggerActionRequest,
    TriggerRequest,
    TriggerResponse,
    UpsertSummary,
    VersionDiff,
    VersionStepDelta,
    WaitProgress,
    Workflow,
    WorkflowStep,
)
from ..pagination import HydraPage, extract_members
from ..projection import project
from ..query import Query
from ..utils.iri import uuid_from_iri
from ..utils.validation import is_uuid
from ._people import resolve_user_iri as _resolve_user_iri
from .base import BaseAPI


def _pick_approval_option(
    options: list[dict[str, Any]] | list[ManualInputOption],
    decision: str,
) -> ManualInputOption:
    """Map an approval ``decision`` to a ``response_mapping`` option dict.

    ``"approve"`` selects the primary option (``primary: true``, else the first);
    ``"reject"`` selects the first non-primary option. Any other string is
    matched against an option's ``option`` label case-insensitively.
    """
    if not options:
        raise LookupError("the pending input exposes no response options")
    d = (decision or "approve").strip().lower()
    for opt in options:
        if (opt.get("option") or "").strip().lower() == d:
            return opt
    if d == "approve":
        for opt in options:
            if opt.get("primary"):
                return opt
        return options[0]
    if d == "reject":
        for opt in options:
            if not opt.get("primary"):
                return opt
        raise LookupError(
            f"no non-primary option to map 'reject' to; options: "
            f"{[(o.get('option'), o.get('primary')) for o in options]}"
        )
    raise LookupError(
        f"no response option matching decision {decision!r}; available: {[o.get('option') for o in options]}"
    )


def _build(model_cls: Any, op: str, **kwargs: Any) -> Any:
    """Construct a typed request model, re-raising pydantic errors as a friendly
    ``ValueError`` so the SDK keeps its single, predictable exception type."""
    try:
        return model_cls(**kwargs)
    except ValidationError as e:
        first = e.errors()[0]
        loc = ".".join(str(p) for p in first.get("loc", ())) or "?"
        raise ValueError(f"{op}(): invalid {loc} -- {first.get('msg')}") from e


# ``finished with error`` is deliberately NOT here. Measured on 8.0.0: a run
# whose step failed under ``ignore_errors`` reports that status while the rest
# of the branch is still executing -- the step timeline of such a run shows
# every later step reaching ``finished`` after the status had already flipped.
# Treating it as terminal makes ``wait()`` return mid-flight, and the caller
# reads a world the run has not finished building.
_TERMINAL_STATUSES = frozenset({"finished", "failed", "error", "cancelled", "aborted"})

# ...but a run can also END in `finished with error`, and then treating it as
# non-terminal forever costs the caller their entire timeout on a run that
# completed in seconds. :meth:`wait` resolves the ambiguity by watching
# `modified`: these statuses are terminal once the run has stopped changing.
_SETTLING_STATUSES = frozenset({"finished with error"})
_SETTLE_SECONDS = 15.0

# How many run rows to pull per task_id. Child playbook runs share their
# parent's task_id, so this must comfortably exceed the number of children a
# single run can spawn -- a polling loop that calls a child per iteration is
# the normal way to exceed a small cap.
_RUN_ROW_LIMIT = 200

# Statuses that mean a step actually FAILED -- used by ``why_failed`` to pick the
# real failing step. Deliberately excludes ``incipient``/``pending``/``skipped``/
# ``running``: when a non-last step fails, its downstream steps stay ``incipient``,
# and those must NOT be mistaken for the failure (live-confirmed on run 686500).
_STEP_FAILURE_STATUSES = frozenset({"failure", "failed", "error", "errored", "cancelled", "aborted"})

_RUN_PATHS = ("/api/wf/api/workflows/", "/api/wf/api/historical-workflows/")
# Playbook *definitions* (the templates), distinct from the run-history tables above.
_WORKFLOWS = "/api/3/workflows"

# A relationships-expanded page of ~250 workflows answers in ~20-25 s. 500-row
# expanded pages run ~90 s and get cut by the gateway; a 2000-row expanded query
# can wedge the box entirely (live-verified on 8.0). Relationship scans above
# this size are therefore delivered in pages of this many rows.
_REL_SCAN_PAGE = 250
_WORKFLOWS_BULKUPSERT = "/api/3/bulkupsert/workflows"
# Saved playbook *snapshots* (the editor's "Versions" tab). A version is a
# frozen copy of a workflow stringified into ``json`` -- not a revision/diff
# resource. Live-verified on 8.0.0 (.159); wire traced from the editor bundle's
# ``playbookService.saveVersion``/``loadVersion``/``loadVersionsForPlaybook``.
_WORKFLOW_VERSIONS = "/api/3/workflow_versions"
# Server-managed fields the bundle's ``preparePlaybookForOverwrite`` strips
# before stringifying a workflow into a snapshot (and before a restore PUT).
_VERSION_STRIP_FIELDS = ("versions", "collection", "modifyUser", "modifyDate")
# A hard delete must also reach already-recycled rows; together they skip the recycle bin.
_HARD_DELETE = {"$hardDelete": "true", "$showDeleted": "true"}

# Friendly step-type aliases -> the step-type *name the API filters on*
# (``steps.stepType.name``). These are the names the server actually stores --
# live-verified against /api/3/workflows, so a few differ from the names the
# fsr_playbooks compiler emits (e.g. query name ``ApprovalManualInput`` vs the
# compiler's ``Approval``; the product's ``CyopsUtilites`` is misspelled on the
# wire). An unknown value is passed through verbatim, so the raw API name always
# works too. Cross-ref: fsr_playbooks ``compiler/resolver/_constants.SHORT_TYPE_TO_FSR``.
STEP_TYPE_NAMES: dict[str, str] = {
    "connector": "Connectors",
    "set_variable": "SetVariable",
    "decision": "Decision",
    "find_record": "FindRecords",
    "find_records": "FindRecords",
    "update_record": "UpdateRecord",
    "create_record": "InsertData",
    "insert_record": "InsertData",
    "ingest_bulk_feed": "IngestBulkFeed",
    "delay": "Delay",
    "wait": "Delay",
    "manual_input": "ManualInput",
    "code_snippet": "CodeSnippet",
    "approval": "ApprovalManualInput",
    "workflow_reference": "WorkflowReference",
    "reference": "WorkflowReference",
    "reference_playbook": "WorkflowReference",
    "send_mail": "SendMail",
    "email": "SendMail",
    "utility": "CyopsUtilites",
    "no_op": "CyopsUtilites",
    "set_api_keys": "SetAPIKeys",
}

# Friendly trigger aliases -> the start step's ``triggerStep.stepType.name``.
# The trigger step uses the engine's internal ``cybersponse.*`` names (NOT the
# friendly step names above) -- live-verified. Unknown values pass through.
TRIGGER_TYPE_NAMES: dict[str, str] = {
    "manual": "cybersponse.action",  # right-click / Execute menu
    "referenced": "cybersponse.abstract_trigger",  # called by another playbook
    "child": "cybersponse.abstract_trigger",
    "on_create": "cybersponse.post_create",  # record-created trigger
    "on_update": "cybersponse.post_update",  # record-updated trigger
    "api_endpoint": "cybersponse.api_call",  # POST /api/triggers/1/<route>
    "api": "cybersponse.api_call",
}


_looks_like_uuid = is_uuid


def _one_task_id(task_id: Any) -> Any:
    """Unwrap a one-element task-id list; refuse a longer one.

    The record-action trigger answers ``task_ids: [...]`` and
    :class:`~pyfsr.models.TriggerResponse` keeps it as a list in ``task_id``.
    Passed on as-is, the list stringified to ``"['…']"``, resolved to no run,
    and :meth:`PlaybooksAPI.wait_for_task` polled a ``None`` status until its
    timeout (a run that failed in 10s reported a 420s timeout).
    """
    if isinstance(task_id, (list, tuple)):
        if len(task_id) == 1:
            return task_id[0]
        raise ValueError(
            f"got {len(task_id)} task_ids {list(task_id)!r}; wait on one at a time "
            "(TriggerResponse.task_ids lists every run the trigger started)"
        )
    return task_id


_STEP_PREVIEW_LIMIT = 500


def _parse_step_timing(s: dict[str, Any]) -> tuple[str | None, str | None, int | None]:
    """Extract (start_time, end_time, duration_ms) from a wire step record.

    The wire carries ``started`` and ``completed`` as ISO-8601 strings
    (e.g. ``2026-07-24T20:09:02.770832Z``). Returns raw strings + computed
    duration in milliseconds; ``None`` for any field that's missing.
    """
    started = s.get("started")
    completed = s.get("completed")
    duration_ms: int | None = None
    if started and completed:
        try:
            from datetime import datetime

            def _parse_iso(ts: str) -> datetime:
                return datetime.fromisoformat(ts.replace("Z", "+00:00"))

            start_dt = _parse_iso(str(started))
            end_dt = _parse_iso(str(completed))
            duration_ms = int((end_dt - start_dt).total_seconds() * 1000)
        except Exception:
            pass
    return (
        str(started) if started else None,
        str(completed) if completed else None,
        duration_ms,
    )


def _trim_result_preview(result: Any, *, limit: int = _STEP_PREVIEW_LIMIT) -> str | None:
    """JSON-encode a step result and cap it to ``limit`` chars (a snapshot preview).

    Returns ``None`` for a ``None`` result. The preview keeps enough of the shape
    for an agent to decide whether to fetch the full result via :meth:`run_env`.
    """
    if result is None:
        return None
    try:
        text = json.dumps(result, default=str)
    except (TypeError, ValueError):
        text = str(result)
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


def _step_snapshots(full: Any) -> list[RunStepSnapshot]:
    """Build slim :class:`RunStepSnapshot`s from a ``step_detail=True`` run record.

    Mirrors :meth:`run_env`'s step extraction (name resolution fallback to
    ``metadata.metadata.name``), but trims each step's ``result`` to a preview
    instead of carrying the full blob.
    """
    out: list[RunStepSnapshot] = []
    for s in full.get("steps") or []:
        if not isinstance(s, dict):
            continue
        name = s.get("name")
        if not name:
            md = s.get("metadata") or {}
            name = (md.get("metadata") or {}).get("name") or md.get("name")
        if not name:
            continue
        start_time, end_time, duration_ms = _parse_step_timing(s)
        out.append(
            RunStepSnapshot(
                name=name,
                status=s.get("status"),
                result_preview=_trim_result_preview(s.get("result")),
                start_time=start_time,
                end_time=end_time,
                duration_ms=duration_ms,
            )
        )
    return out


def _require_uuid(uuid: str, op: str) -> str:
    """Validate a playbook reference that must be a uuid (or an IRI ending in one).

    A playbook NAME is rejected with an actionable message instead of being
    URL-appended into a confusing 404 (live-verified trap); methods that accept
    names resolve them via ``_resolve_playbook_uuid`` instead.
    """
    if not isinstance(uuid, str) or not uuid.strip():
        raise ValueError(f"{op}() requires a non-empty playbook uuid")
    ref = uuid.strip()
    if ref.startswith("/api/"):
        tail = ref.rstrip("/").rsplit("/", 1)[-1]
        if _looks_like_uuid(tail):
            return tail
    if not _looks_like_uuid(ref):
        raise ValueError(
            f"{op}() requires a playbook uuid (or a /api/3/workflows/<uuid> IRI), got {ref!r} -- "
            "resolve a name first, e.g. client.playbooks.find(name=...)[0].uuid, or use a "
            "method that accepts names"
        )
    return ref


def _pk(pk: str) -> str:
    """Validate + normalize a run / manual-input pk."""
    if not isinstance(pk, str) or not pk.strip():
        raise ValueError("a non-empty pk is required")
    return pk.strip()


# Server-managed fields that must NOT be carried into a clone -- the appliance
# assigns them. Left in place they'd either be ignored or cause the POST to look
# like an update of the source row.
_CLONE_STRIP_FIELDS = (
    "@id",
    "id",
    "createDate",
    "modifyDate",
    "lastModifyDate",
    "createUser",
    "modifyUser",
    "deletedAt",
    "versions",
    "owners",
    "importedBy",
    "recordTags",
)


def _collect_uuids(definition: dict[str, Any]) -> set[str]:
    """Every UUID owned by a playbook definition: the workflow + its steps,
    routes, and groups. These are the ids that must be regenerated for a clone."""
    uuids: set[str] = set()
    top = definition.get("uuid")
    if isinstance(top, str) and _looks_like_uuid(top):
        uuids.add(top)
    for key in ("steps", "routes", "groups"):
        for item in definition.get(key) or []:
            u = item.get("uuid") if isinstance(item, dict) else None
            if isinstance(u, str) and _looks_like_uuid(u):
                uuids.add(u)
    return uuids


def _version_id(version: str, op: str) -> str:
    """Validate + normalize a workflow_version ref (uuid or IRI) to a bare uuid."""
    if not isinstance(version, str) or not version.strip():
        raise ValueError(f"{op}() requires a non-empty version uuid")
    ref = version.strip()
    if ref.startswith("/api/"):
        ref = ref.rstrip("/").rsplit("/", 1)[-1]
    if not _looks_like_uuid(ref):
        raise ValueError(f"{op}() expected a workflow_versions uuid or IRI, got {version!r}")
    return ref


def _prepare_version_body(workflow: dict[str, Any]) -> dict[str, Any]:
    """Strip server-managed fields + normalize step/group lists for a snapshot.

    Mirrors the editor bundle's ``preparePlaybookForOverwrite``: removes
    ``versions``/``collection``/``modifyUser``/``modifyDate`` and coerces
    ``steps``/``groups`` from dict-keyed to list form (the wire shape a
    snapshot ``json`` and a restore PUT expect). Routes are filtered to those
    with both endpoints resolved.
    """
    body = {k: v for k, v in workflow.items() if k not in _VERSION_STRIP_FIELDS}
    steps = body.get("steps")
    if isinstance(steps, dict):
        body["steps"] = list(steps.values())
    groups = body.get("groups")
    if isinstance(groups, dict):
        body["groups"] = list(groups.values())
    return body


# Step fields whose change between two snapshots is worth surfacing in a diff.
_DIFF_STEP_FIELDS = ("arguments", "name", "stepType")


def _diff_snapshots(a: dict[str, Any], b: dict[str, Any]) -> VersionDiff:
    """Compare two parsed-workflow snapshots at the step/route/group level."""

    def _keyed(items: Any) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for it in items or []:
            if isinstance(it, dict) and it.get("uuid"):
                out[it["uuid"]] = it
        return out

    a_steps, b_steps = _keyed(a.get("steps")), _keyed(b.get("steps"))
    a_routes, b_routes = _keyed(a.get("routes")), _keyed(b.get("routes"))
    a_groups, b_groups = _keyed(a.get("groups")), _keyed(b.get("groups"))

    changed: list[VersionStepDelta] = []
    for suuid in a_steps.keys() & b_steps.keys():
        sa, sb = a_steps[suuid], b_steps[suuid]
        for field in _DIFF_STEP_FIELDS:
            if sa.get(field) != sb.get(field):
                changed.append(
                    VersionStepDelta(
                        step=suuid,
                        field=field,
                        **{"from": sa.get(field), "to": sb.get(field)},
                    )
                )

    return VersionDiff(
        added=sorted(b_steps.keys() - a_steps.keys()),
        removed=sorted(a_steps.keys() - b_steps.keys()),
        changed=changed,
        routes_added=sorted(b_routes.keys() - a_routes.keys()),
        routes_removed=sorted(a_routes.keys() - b_routes.keys()),
        groups_added=sorted(b_groups.keys() - a_groups.keys()),
        groups_removed=sorted(a_groups.keys() - b_groups.keys()),
    )


# Per-entity metadata keys that must be dropped off every nested step/route/group
# of a clone. A nested ``@id`` is the critical one: API-Platform treats an embedded
# child carrying ``@id: /api/3/workflow_steps/<uuid>`` as a *reference to an existing
# entity* and fails the whole POST with ``EntityNotFoundException`` when that uuid
# was regenerated for the clone. The FortiSOAR playbook designer deletes the nested
# ``@id`` on every step/route before saving a copy for exactly this reason (and
# leaves ``stepType`` untouched -- it points at a real, shared step-type row).
_CLONE_CHILD_STRIP_FIELDS = ("@id", "@type", "id", "_oldUuid")


def _prepare_clone_body(src: dict[str, Any], *, new_name: str, is_active: bool) -> dict[str, Any]:
    """Build the POST body for a playbook clone from a source definition.

    Regenerates every **owned** UUID (the workflow plus its steps, routes, and
    groups -- never the shared ``stepType``) and rewrites all references in one
    pass by substituting old→new UUID strings over the serialized definition.
    Because UUIDs are globally-unique 36-char tokens, a plain string replacement
    safely catches both bare references (route ``sourceStep``/``targetStep``) and
    ones embedded in IRIs (``triggerStep``, step ``group``) without needing to
    know every field that can hold one.

    The nested ``@id``/``@type``/``id`` of each step/route/group is then stripped
    so the appliance creates them fresh rather than treating them as references to
    (now-nonexistent) existing rows -- mirroring what the FortiSOAR playbook
    designer does when it duplicates a playbook. Without this the POST fails with
    ``EntityNotFoundException`` for any definition whose steps were inlined
    (e.g. anything fetched with ``$relationships=true``, or imported via YAML).
    """
    import json
    import uuid as _uuid

    remap = {old: str(_uuid.uuid4()) for old in _collect_uuids(src)}
    blob = json.dumps(src)
    for old, new in remap.items():
        blob = blob.replace(old, new)
    body: dict[str, Any] = json.loads(blob)

    for field in _CLONE_STRIP_FIELDS:
        body.pop(field, None)
    body.pop("@type", None)
    body.pop("@context", None)
    for key in ("steps", "routes", "groups"):
        for child in body.get(key) or []:
            if isinstance(child, dict):
                for field in _CLONE_CHILD_STRIP_FIELDS:
                    child.pop(field, None)
    body["name"] = new_name
    body["aliasName"] = None  # the alias (#Name anchor) must be unique; let it re-derive
    body["isActive"] = is_active
    return body


def _run_failure_from_full(full: Any, pk: str | None) -> RunFailure:
    """Project a full run record (``get_execution(step_detail=True)``) into a
    typed :class:`RunFailure` -- the first failing step and its error message
    (step-level preferred, else the run's top-level result). Shared by
    :meth:`PlaybooksAPI.why_failed` (most-recent run for a playbook) and
    :meth:`PlaybooksAPI.run_failure` (a specific run)."""
    failing_step = None
    failing_step_msg = None
    for step in full.get("steps") or []:
        if not isinstance(step, dict):
            continue
        status = (step.get("status") or "").lower()
        # Only ACTUAL failure statuses: a non-last step failing leaves its
        # downstream steps incipient/pending/skipped -- not failures.
        if status in _STEP_FAILURE_STATUSES:
            failing_step = step.get("name")
            result = step.get("result") or {}
            if isinstance(result, dict):
                failing_step_msg = result.get("Error message") or result.get("error") or result.get("message")
            break
    res = full.get("result") if isinstance(full.get("result"), dict) else {}
    top_error = None
    if isinstance(res, dict):
        top_error = res.get("Error message") or res.get("error") or res.get("message")
    return RunFailure(
        status=full.get("status"),
        failing_step=failing_step,
        error_message=failing_step_msg or top_error,
        pk=pk,
    )


def _run_tree_fingerprint(node: Any) -> tuple:
    """The observable status content of a run tree: the run's status, each
    child's status, and every step's (name, status) pair, recursing.

    ``wait_for_task`` settles a run wearing ``finished with error`` on this
    holding still (see the ``_TERMINAL_STATUSES`` note: a pass-through run
    keeps flipping later steps to ``finished`` after the status flips, so a
    moving fingerprint means the run is still executing). ``RunNode``
    carries no modified stamp -- this is the tree-side stand-in for the
    run-table stamp :meth:`PlaybooksAPI.wait` settles on."""
    steps = tuple(
        sorted(
            (str(getattr(s, "name", None)), str(getattr(s, "status", None))) for s in getattr(node, "steps", []) or []
        )
    )
    children = tuple(_run_tree_fingerprint(c) for c in getattr(node, "children", []) or [])
    return (str(getattr(node, "status", None)), steps, children)


def _iri_str(value: Any) -> str | None:
    """A plain IRI string, or ``None`` (an ``{"@id": ...}`` object is unwrapped)."""
    if isinstance(value, Mapping):
        value = value.get("@id")
    return value if isinstance(value, str) and value else None


def _shape_run(m: dict[str, Any]) -> RunSummary:
    """Wrap a raw workflow-run record in a typed :class:`RunSummary`.

    The curated fields (``pk``, ``error_message``, ``source``, …) are promoted to
    typed attributes; **every other field of the raw record is preserved** in the
    model's ``extra`` (``RunSummary`` is ``ApiResult`` with ``extra="allow"``), so
    the typed view never loses data -- there's no "raw vs typed" trade-off to make.
    """
    res = m.get("result") if isinstance(m.get("result"), dict) else {}
    err = None
    if isinstance(res, dict):
        err = res.get("Error message") or res.get("error") or res.get("message")
    pk = uuid_from_iri(m.get("@id"))
    data = dict(m)
    data.update(error_message=err, pk=pk, source=m.get("_source"))  # "live"/"historical"
    return RunSummary(**data)


_ANSWER_TREE_DEPTH = 5
_ANSWER_ATTEMPTS = 3
_REGEX_KEY = "re:"


def match_answer(answers: dict[str, Any], title: str | None, var_names: list[Any]) -> tuple[str | None, Any]:
    """Return ``(key, value)`` for the first ``answers`` entry that matches a prompt, else ``(None, None)``.

    Order: the exact title, then an exact input variable name, then a ``"re:<pattern>"`` key
    whose pattern :func:`re.search`-matches the title. A ``None`` value never matches.
    """
    if title and answers.get(title) is not None:
        return title, answers[title]
    for name in var_names:
        if name and answers.get(name) is not None:
            return name, answers[name]
    if title:
        for key, value in answers.items():
            if not (isinstance(key, str) and key.startswith(_REGEX_KEY)) or value is None:
                continue
            try:
                hit = re.search(key[len(_REGEX_KEY) :], title)
            except re.error as exc:
                raise ValueError(f"answers key {key!r} is not a valid regular expression: {exc}") from exc
            if hit:
                return key, value
    return None, None


# Archived playbook runs (the box moves finished runs here; see historical_run()).
_HISTORICAL_RUNS = "/api/wf/api/historical-workflows"


def _server_key(key: Any) -> bool:
    """A key the server adds inside a stored value (``__triggerLimit``, JSON-LD ``@id``/``@type``)."""
    return isinstance(key, str) and (key.startswith("__") or key in ("@id", "@type", "@context"))


def _same(src: Any, live: Any, *, _nested: bool = False) -> bool:
    """True when ``live`` already holds ``src``.

    The server adds keys of its own (``__triggerLimit``), stores an empty ``{}``
    as ``[]``, and expands an IRI into an object carrying ``@id``.

    At the top level (a playbook's or a row's own fields) only the keys sent are
    compared: a PUT leaves a field it does not name alone, so a field missing from
    ``src`` is not a change. Inside a field (``arguments`` and other nested
    values) a PUT replaces the whole value, so a key the live value has and
    ``src`` lacks *is* a change -- a removed step argument must be written, or the
    box keeps the old one. Only server-added keys are ignored there.
    """
    if src in ({}, []) and live in ({}, [], None):
        return True
    if isinstance(src, str) and isinstance(live, dict) and "@id" in live:
        return src in (live["@id"], live.get("uuid")) or uuid_from_iri(src) == live.get("uuid")
    if isinstance(src, dict):
        if not isinstance(live, dict):
            return False
        if _nested and any(k not in src and not _server_key(k) for k in live):
            return False
        return all(k in live and _same(v, live[k], _nested=True) for k, v in src.items())
    if isinstance(src, list):
        if not isinstance(live, list) or len(src) != len(live):
            return False
        return all(_same(a, b, _nested=True) for a, b in zip(src, live, strict=True))
    return bool(src == live)


class PlaybooksAPI(BaseAPI):
    """Live playbook-run history and resume."""

    #: The run statuses that count as terminal (a run in one of these will not
    #: change again). Handy for polling with :meth:`status`:
    #: ``pb.status(tid) in pb.TERMINAL_STATUSES``.
    TERMINAL_STATUSES = _TERMINAL_STATUSES

    def __init__(self, client: Any) -> None:
        super().__init__(client)

    # --------------------------------------------------------------- helpers
    def _resolve_uuid(self, playbook: str | None) -> str | None:
        if playbook is None:
            return None
        qs = urllib.parse.urlencode({"name": playbook, "$limit": 5})
        resp = self.client.get(f"{_WORKFLOWS}?{qs}")
        members = extract_members(resp)
        return members[0].get("uuid") if members else None

    def resolve_iri(self, playbook: str) -> str | None:
        """Resolve a playbook name to its workflow IRI (``/api/3/workflows/<uuid>``).

        Returns ``None`` if no playbook with that name exists. Use when an
        operation needs the IRI rather than the uuid -- e.g. scheduling a
        periodic task whose ``kwargs.wf_iri`` points at the workflow.

        Example::

            iri = client.playbooks.resolve_iri("Block IP")  # e.g. for a scheduled task's wf_iri
            if iri is None:
                print("no playbook with that name")
        """
        uuid = self._resolve_uuid(playbook)
        return f"{_WORKFLOWS}/{uuid}" if uuid else None

    def resolve(
        self,
        playbook: str,
        *,
        collection: str | None = None,
    ) -> None:
        """Resolve a playbook by name, optionally scoped to a collection name.

        The preferred lookup when you know the playbook's (and optionally its
        collection's) display name but not its UUID. Playbook names are unique
        within a collection, so ``collection + name`` always resolves to exactly
        one playbook. Without a collection, a name that exists in multiple
        collections is ambiguous -- the first match is returned (with a debug
        log if more than one was found).

        Args:
            playbook: the playbook's display name (exact match).
            collection: optional -- the collection's display name (not uuid).
                When given, the collection is resolved by name first, then
                the playbook is looked up within it.

        Returns:
            The playbook definition dict (with ``uuid``, ``name``,
            ``collection``, etc.), or ``None`` if not found.

        Example::

            pb = client.playbooks.resolve("Manual Trigger FortiEDR C2 Response",
                                          collection="02 - Use Case - FortiEDR C2 Response")
            pb_uuid = pb["uuid"]
        """
        if collection:
            # Resolve the collection by name, filtered on the server: listing every
            # collection with its playbooks inline costs tens of seconds on a busy box.
            cols = self.client.workflow_collections.list(name=collection)
            col_match = next((c for c in cols if (c.get("name") or "") == collection), None)
            if not col_match:
                return None
            col_uuid = col_match.get("uuid")
            results = self.list(name=playbook, collection=col_uuid, limit=5)
        else:
            results = self.list(name=playbook, limit=5)
        if not results:
            return None
        return results[0]

    # ------------------------------------------------------ definition CRUD
    def list(
        self,
        *,
        name: str | None = None,
        collection: str | None = None,
        limit: int = 50,
        relationships: bool = False,
        params: dict[str, Any] | None = None,
    ) -> builtins.list[Workflow]:
        """List playbook **definitions** (``GET /api/3/workflows``), newest table order.

        These are the playbook templates, not run history (see :meth:`runs`). Filter by
        ``name`` (exact) or ``collection`` (a collection uuid; the bare uuid or a full
        ``/api/3/workflow_collections/<uuid>`` IRI both work). ``relationships=True`` adds
        ``$relationships=true`` so each workflow's ``steps``/``routes`` come back inline
        (heavier). Pass ``params=`` to forward additional API-Platform filters such as
        ``triggerStep.stepType.name=...`` or ``$fields=...``.

        A relationships scan larger than {data}`~pyfsr.api.playbooks._REL_SCAN_PAGE` rows
        is paged automatically: expanded pages beyond ~250 rows run past the gateway's
        cut-off and can wedge the appliance, so the same rows are fetched in bounded
        pages and concatenated.

        Returns typed :class:`~pyfsr.models.Workflow` records (dict-compatible:
        ``pb["name"]`` works; ``pb.to_dict()`` gives the plain wire dict).

        Example::

            for pb in client.playbooks.list(collection="<collection-uuid>", limit=100):
                print(pb["name"], pb["isActive"])
        """
        query: dict[str, Any] = dict(params or {})
        if name is not None:
            query["name"] = name
        if collection is not None:
            query["collection"] = collection.rstrip("/").rsplit("/", 1)[-1]
        if relationships:
            query["$relationships"] = "true"
        if relationships and limit > _REL_SCAN_PAGE:
            # Same rows, same order -- delivered in pages the appliance survives
            # (see _REL_SCAN_PAGE). Each page re-reads the table, so a playbook
            # created mid-scan can shift a boundary row; acceptable for a scan
            # helper, and unavoidable without a server-side cursor.
            rows: list[Any] = []
            page = 1
            while len(rows) < limit:
                batch = extract_members(
                    self.client.get(_WORKFLOWS, params=dict(query, **{"$limit": _REL_SCAN_PAGE, "$page": page}))
                )
                rows.extend(batch)
                if len(batch) < _REL_SCAN_PAGE:
                    break
                page += 1
            return [Workflow.model_validate(m) for m in rows[:limit]]
        query["$limit"] = limit
        return [Workflow.model_validate(m) for m in extract_members(self.client.get(_WORKFLOWS, params=query))]

    def tags(self, playbook: str, *, collection: str | None = None) -> builtins.list[str]:
        """The designer tags of one playbook (name or uuid), such as ``["MCP Tool"]``.

        Read from the playbook's ``recordTags``; to go the other way (which playbooks carry a
        tag) use ``find(tag=...)``.

        Example::

            client.playbooks.tags("Block IP", collection="Response")
        """
        if collection:
            found = self.resolve(playbook, collection=collection)
            uuid = found.get("uuid") if found else None
        else:
            uuid = self._resolve_uuid(playbook)
        if not uuid:
            raise ValueError(f"no playbook named {playbook!r}")
        row = self.get_definition(uuid)
        return [str(t) for t in (row.get("recordTags") or [])]

    def find(
        self,
        *,
        name: str | None = None,
        name_contains: str | None = None,
        collection: str | None = None,
        tag: str | None = None,
        active: bool | None = None,
        private: bool | None = None,
        trigger_type: str | None = None,
        trigger_module: str | None = None,
        step_type: str | None = None,
        uses_connector: str | None = None,
        uses_operation: str | None = None,
        route: str | None = None,
        references: str | None = None,
        remote_executable: bool | None = None,
        single_record: bool | None = None,
        limit: int = 50,
        relationships: bool = False,
        params: dict[str, Any] | None = None,
    ) -> builtins.list[Workflow]:
        """Search playbook definitions across the most useful dimensions at once.

        A thin, ergonomic layer over the FortiSOAR API-Platform deep-relationship
        filter language (all filters are ANDed; each maps to a ``/api/3/workflows``
        query param). Every argument is optional; pass only what you want to
        constrain. All values are **live-verified** against the query API.

        Args:
            name: exact playbook name.
            name_contains: case-insensitive substring of the name (``name$like``).
            collection: collection uuid or ``/api/3/workflow_collections/<uuid>`` IRI.
            tag: a tag name, exact match on the playbook's ``recordTags`` (the
                designer's tags -- e.g. ``"IP_Enrichment"``).
            active: ``True`` for active playbooks only, ``False`` for disabled.
            private: ``True`` for private (owner-scoped) playbooks, ``False`` for public.
            trigger_type: filter on the **start step** -- a friendly alias from
                ``TRIGGER_TYPE_NAMES`` (``manual``, ``on_create``, ``on_update``,
                ``referenced``, ``api_endpoint``) or a raw ``cybersponse.*`` name.
            trigger_module: module the trigger is bound to (``"assets"``,
                ``"alerts"``). Combine with ``trigger_type`` to answer "what runs
                when an asset is created?"::

                    find(trigger_type="on_create", trigger_module="assets")

                This is the ``on_create``/``on_update`` counterpart to
                :meth:`manual_on_module`.
            step_type: playbooks **containing** a step of this type -- a friendly
                alias from ``STEP_TYPE_NAMES`` (``connector``, ``decision``,
                ``manual_input``, ``approval``, ``reference``, ``code_snippet``,
                …) or a raw API step-type name.
            uses_connector: playbooks with a step invoking this connector (matched
                as a substring of step ``arguments``, e.g. ``"fortigate"``).
            uses_operation: playbooks with a step calling this connector operation
                (substring of ``arguments``, e.g. ``"block_ip"``).
            route: playbooks exposing this API-endpoint route (implies an
                ``api_endpoint`` trigger; substring of ``arguments``).
            references: playbooks that reference another playbook by name (implies
                a ``reference`` step; substring of ``arguments``).
            remote_executable: agent/remote-executable playbooks only.
            single_record: single-record-execution playbooks only.
            limit: max results (default 50).
            relationships: inline each playbook's ``steps``/``routes`` (heavier).
            params: extra raw query params, merged last (escape hatch).

        Returns:
            The matching playbook-definition records as typed
            :class:`~pyfsr.models.Workflow` objects (dict-compatible).

        Note:
            ``arguments``-substring filters (``uses_connector``, ``uses_operation``,
            ``route``, ``references``) all target the same JSON column, so at most
            **one** may be combined with the others per call -- passing two raises
            ``ValueError``. For richer boolean logic use :meth:`query` with a
            :class:`~pyfsr.query.Query`.

        Example::

            hits = client.playbooks.find(name_contains="phish", active=True)
            for pb in hits:
                print(pb["name"])
        """
        q: dict[str, Any] = {}
        if name_contains is not None:
            q["name$like"] = f"%{name_contains}%"
        if tag is not None:
            # The tags live in the ``recordTags`` JSON array column (the ``tag``
            # column stays null), and the API answers an equality filter on it --
            # ``tag$like`` matched nothing and ``recordTags$like`` 500s server-side
            # (live-verified on 8.0.1: recordTags=IP_Enrichment returns both
            # IP_Enrichment playbooks). Exact tag name, not a substring.
            q["recordTags"] = tag
        if active is not None:
            q["isActive"] = "true" if active else "false"
        if private is not None:
            q["isPrivate"] = "true" if private else "false"
        if remote_executable is not None:
            q["remoteExecutableFlag"] = "true" if remote_executable else "false"
        if single_record is not None:
            q["singleRecordExecution"] = "true" if single_record else "false"
        if trigger_type is not None:
            q["triggerStep.stepType.name"] = TRIGGER_TYPE_NAMES.get(trigger_type.lower(), trigger_type)
        if trigger_module is not None:
            # The bound module lives in the trigger step's own ``arguments.resources``
            # list. That is a different JSON column from ``steps.arguments``, so this
            # composes freely with uses_connector/uses_operation/route/references.
            # Quoted to keep ``assets`` from also matching ``asset_change_activities``.
            q["triggerStep.arguments$like"] = f'%"{trigger_module}"%'
        if step_type is not None:
            q["steps.stepType.name"] = STEP_TYPE_NAMES.get(step_type.lower(), step_type)

        # All of these match a substring of the shared JSON `arguments` column,
        # so only one $like on `steps.arguments` can live in the param dict.
        arg_likes = {
            "uses_connector": uses_connector,
            "uses_operation": uses_operation,
            "route": route,
            "references": references,
        }
        supplied = {k: v for k, v in arg_likes.items() if v is not None}
        if len(supplied) > 1:
            raise ValueError(
                "find(): only one of uses_connector/uses_operation/route/references "
                f"can be combined per call (got {sorted(supplied)}); use query() for "
                "multiple step-argument conditions"
            )
        if supplied:
            ((_, val),) = supplied.items()
            q["steps.arguments$like"] = f"%{val}%"
        # `route`/`references` further imply a specific step/trigger; only set the
        # implied type when the caller didn't already constrain it themselves.
        if route is not None and trigger_type is None:
            q["triggerStep.stepType.name"] = TRIGGER_TYPE_NAMES["api_endpoint"]
        if references is not None and step_type is None:
            q["steps.stepType.name"] = STEP_TYPE_NAMES["reference"]

        if params:
            q.update(params)
        return self.list(name=name, collection=collection, limit=limit, relationships=relationships, params=q)

    def find_with_step_type(self, step_type: str, **kwargs: Any) -> builtins.list[Workflow]:
        """Playbooks containing at least one step of ``step_type`` (see :meth:`find`).

        Example::

            approvals = client.playbooks.find_with_step_type("approval")
        """
        return self.find(step_type=step_type, **kwargs)

    def find_by_trigger_type(self, trigger_type: str, **kwargs: Any) -> builtins.list[Workflow]:
        """Playbooks whose start step is ``trigger_type`` (see :meth:`find`).

        Example::

            on_asset_create = client.playbooks.find_by_trigger_type("on_create", trigger_module="assets")
        """
        return self.find(trigger_type=trigger_type, **kwargs)

    def find_using_connector(
        self, connector: str, *, operation: str | None = None, **kwargs: Any
    ) -> builtins.list[Workflow]:
        """Playbooks with a step that invokes ``connector`` (optionally a specific
        ``operation``). Matched as a substring of the step ``arguments`` -- pass the
        connector slug as it appears on the wire (e.g. ``"fortigate"``,
        ``"fortinet-fortimanager"``). ``operation`` and ``connector`` can't both be
        used here (same JSON column); pass whichever is more selective.

        Example::

            fortigate = client.playbooks.find_using_connector("fortigate")
        """
        if operation is not None:
            return self.find(uses_operation=operation, **kwargs)
        return self.find(uses_connector=connector, **kwargs)

    def find_referencing(self, playbook: str, **kwargs: Any) -> builtins.list[Workflow]:
        """Playbooks that reference ``playbook`` (by name) via a reference step.

        Example::

            callers = client.playbooks.find_referencing("Block IP")  # parents that call it
        """
        return self.find(references=playbook, **kwargs)

    def find_by_route(self, route: str, **kwargs: Any) -> builtins.list[Workflow]:
        """Playbooks exposing the API-endpoint ``route`` (``POST /api/triggers/1/<route>``).

        Example::

            routed = client.playbooks.find_by_route("block-ip")  # POST /api/triggers/1/block-ip
        """
        return self.find(route=route, **kwargs)

    def match(
        self,
        predicate: Callable[[Any], bool],
        *,
        prefilter: dict[str, Any] | None = None,
        limit: int = 2000,
    ) -> builtins.list[Workflow]:
        """Structural search the server filter language can't express.

        Fetches playbook definitions **with steps inlined**, parses each into a
        :class:`~pyfsr.playbook_match.ParsedPlaybook`, and returns the definitions
        whose parse satisfies ``predicate`` (built from
        :mod:`pyfsr.playbook_match` helpers -- ``step``/``count``/``has``/
        ``trigger``/``all_of``/``any_of``/``none_of``).

        Use this for same-step precision ("fortigate AND block_ip on one step"),
        quantities ("exactly 2 set-variable steps"), or any boolean mix. Pass
        ``prefilter`` (a :meth:`find` kwargs dict) to narrow server-side first and
        avoid pulling every playbook -- e.g. ``prefilter={"trigger_type": "manual"}``.

        Example:
            >>> from pyfsr.playbook_match import step, count, all_of
            >>> pred = all_of(count(step(step_type="set_variable"), n=2),
            ...               count(step(step_type="code_snippet"), n=1))
            >>> client.playbooks.match(pred)  # doctest: +SKIP
        """
        from ..playbook_match import parse_playbook

        kwargs = dict(prefilter or {})
        kwargs.pop("relationships", None)
        defs = self.find(limit=limit, relationships=True, **kwargs)
        return [d for d in defs if predicate(parse_playbook(d))]

    def match_across(
        self,
        parent_predicate: Callable[[Any], bool],
        child_predicate: Callable[[Any], bool],
        *,
        limit: int = 2000,
    ) -> builtins.list[Workflow]:
        """Parent/child join: parents matching ``parent_predicate`` that reference a
        child matching ``child_predicate``.

        Pulls the playbook corpus once (with steps), resolves each parent's
        reference steps to children by name, and returns the parent
        definitions as typed :class:`~pyfsr.models.Workflow` records. Answers
        questions like "a manual playbook whose referenced
        child blocks an IP"::

            from pyfsr.playbook_match import trigger, has, step
            client.playbooks.match_across(
                trigger("manual"), has(step(operation="block_ip")))

        Example::

            from pyfsr.playbook_match import has, step, trigger

            hits = client.playbooks.match_across(
                trigger("manual"),
                has(step(operation="block_ip")),
            )
        """
        from ..playbook_match import join_parent_child, parse_playbook

        corpus = [parse_playbook(d) for d in self.find(limit=limit, relationships=True)]
        matched = join_parent_child(corpus, parent_predicate, child_predicate)
        return [Workflow.model_validate(pb.raw) for pb in matched]

    def manual_on_module(
        self,
        module: str,
        *,
        active: bool | None = None,
        limit: int = 2000,
    ) -> builtins.list[ManualTriggerInfo]:
        """Manual-trigger playbooks tied to ``module``, with their UI button labels.

        A *manual* trigger (the right-click / Execute menu on a module's records)
        carries the modules it's tied to in its trigger step's
        ``arguments.resources`` list (live-verified -- module name-slugs like
        ``"alerts"``, not IRIs). This finds every manual playbook whose resources
        include ``module`` and returns the label the UI shows for it -- the trigger
        step's ``title`` when set, else the playbook ``name`` -- plus the
        manual-input dialog's ``executeButtonText`` and every module the trigger
        is tied to.

        Filtering is done **server-side** via a JSON containment query
        (``triggerStep.arguments contains {"resources": ["<module>"]}``) on the
        POST query endpoint, so only matching playbooks are transferred -- not the
        full corpus. (The URL-param ``$contains`` returns 0 for this shape;
        containment only works via the POST payload -- live-verified.)

        Args:
            module: a module name-slug (``"alerts"``, ``"incidents"``,
                ``"threat_intel_feeds"``), matched as a JSON containment value
                against the trigger step's ``resources`` list.
            active: ``True`` to restrict to active playbooks, ``False`` for
                disabled only; ``None`` (default) for both.
            limit: max playbooks to return (default 2000 covers most instances).

        Returns:
            One :class:`~pyfsr.models.ManualTriggerInfo` per matching playbook --
            ``name``, ``uuid``, ``label`` (the Execute-menu button label),
            ``execute_button_text`` (the manual-input dialog button, e.g.
            ``"Execute"``), and ``resources`` (every tied module).

        Example:
            >>> for pb in client.playbooks.manual_on_module("alerts"):  # doctest: +SKIP
            ...     print(pb["label"], "--", pb["name"])
            VirusTotal: Get IP Reputation -- Get IP Reputation
            Get Industry List -- Get Industry List
        """
        from ..playbook_match import (
            parse_playbook,
            trigger_label,
            trigger_resources,
            trigger_step,
        )
        from ..query import Query

        if not isinstance(module, str) or not module.strip():
            raise ValueError("manual_on_module() requires a non-empty module name")
        module = module.strip()

        q = Query(logic="AND").eq("triggerStep.stepType.name", TRIGGER_TYPE_NAMES["manual"])
        q = q.contains("triggerStep.arguments", {"resources": [module]})
        if active is not None:
            q = q.eq("isActive", active)
        q = q.limit(limit)
        # The query returns Workflow objects (dict-compatible); parse each to
        # extract the trigger step's label / button text from the inlined steps.
        members = self.query(q, relationships=True, raw=True).members
        out: builtins.list[ManualTriggerInfo] = []
        for m in members:
            d = m.to_dict(by_alias=True) if hasattr(m, "to_dict") else m
            pb = parse_playbook(d)
            ts = trigger_step(pb)
            ts_args = ts.arguments if (ts is not None and isinstance(ts.arguments, dict)) else {}
            out.append(
                ManualTriggerInfo(
                    name=d.get("name"),
                    uuid=d.get("uuid"),
                    label=trigger_label(pb),
                    execute_button_text=ts_args.get("executeButtonText"),
                    resources=trigger_resources(pb),
                )
            )
        return out

    def get_definition(
        self,
        playbook: str,
        *,
        relationships: bool = True,
    ) -> Workflow:
        """Fetch one playbook definition by uuid, IRI, or name (``GET /api/3/workflows/{uuid}``).

        Returns a typed :class:`~pyfsr.models.Workflow`. It stays dict-compatible
        (``wf["name"]`` / ``wf.get(...)``) and round-trips to a plain dict via
        ``wf.to_dict()`` when a JSON-serializable copy is needed (e.g. by
        :meth:`clone`). ``relationships=True`` (default) inlines the workflow's
        steps/routes/groups, which is the usual shape callers want when inspecting
        or cloning a playbook. A name is resolved server-side first (first exact
        match), so ``get_definition("Block IP")`` and
        ``get_definition(client.playbooks.find(name="Block IP")[0].uuid)`` agree.

        Example::

            wf = client.playbooks.get_definition("<playbook-uuid>")  # steps and routes inline
            print(wf["name"], wf["isActive"])
        """
        uuid = self._resolve_playbook_uuid(playbook, "get_definition")
        params = {"$relationships": "true"} if relationships else None
        resp = self.client.get(f"{_WORKFLOWS}/{uuid}", params=params)
        assert isinstance(resp, dict)
        return Workflow(**resp)

    def validate_jinja(
        self,
        playbook: str,
        *,
        known_filters: Any = None,
    ) -> list[JinjaIssue]:
        """Statically lint every Jinja expression in a playbook's step arguments.

        Fetches the playbook definition by uuid/IRI/name and runs
        :func:`pyfsr.jinja_validate.validate_jinja_expressions` over its steps,
        catching -- *before* deploy -- the runtime-only failures Jinja causes:
        syntax errors, unknown filters, and the ``picklist``-returns-dict bug that
        400s a string field mid-run (the FortiEDR C2 scenario). Returns a list of
        :class:`~pyfsr.jinja_validate.JinjaIssue` (empty when clean); filter on
        ``severity`` (``"error"`` vs ``"warning"``) to gate a deploy.

        Args:
            playbook: a workflow uuid, a ``/api/3/workflows/<uuid>`` IRI, or a
                playbook name (resolved to the first match).
            known_filters: optional set of valid filter names to check against
                (defaults to the built-in FortiSOAR catalog).

        Example::

            issues = client.playbooks.validate_jinja("Manual Trigger FortiEDR C2 Response")
            if any(i.severity == "error" for i in issues):
                raise SystemExit("fix Jinja errors before deploying")
        """
        from ..jinja_validate import validate_jinja_expressions

        uuid = self._resolve_playbook_uuid(playbook, "validate_jinja")
        definition = self.get_definition(uuid)
        steps = definition.get("steps") or []
        step_dicts = [s if isinstance(s, dict) else s.to_dict() for s in steps]
        return validate_jinja_expressions(step_dicts, known_filters=known_filters)

    def create_playbook(
        self,
        name: str,
        collection: str,
        *,
        is_active: bool = True,
        remote_executable: bool = False,
        priority: str | None = None,
        origin: str | None = None,
        **fields: Any,
    ) -> Workflow:
        """Create a single playbook definition (``POST /api/3/workflows``).

        Args:
            name: display name of the playbook.
            collection: the collection to place it in -- a uuid or full
                ``/api/3/workflow_collections/<uuid>`` IRI.
            is_active: whether the playbook is active (default ``True``).
            remote_executable: allow remote agent execution (default ``False``).
            priority: priority picklist IRI (e.g.
                ``/api/3/picklists/<uuid>``). Omit to let the appliance use
                its default.
            origin: playbookOrigin picklist IRI. Omit for the appliance default.
            **fields: any additional fields to merge into the POST body verbatim.

        Returns:
            The created playbook definition record, as a typed
            :class:`~pyfsr.models.Workflow` (dict-compatible).

        Example::

            pb = client.playbooks.create_playbook(
                "Block IP",
                "<collection-uuid>",
                is_active=False,  # review before it fires on triggers
            )
            print(pb["uuid"])
        """
        req = _build(
            CreatePlaybookRequest,
            "create_playbook",
            name=name,
            collection=collection,
            is_active=is_active,
            remote_executable=remote_executable,
            priority=priority,
            origin=origin,
            **fields,
        )
        resp = self.client.post(_WORKFLOWS, data=req.to_body())
        assert isinstance(resp, dict)
        return Workflow(**resp)

    def clone(
        self,
        uuid: str,
        new_name: str,
        *,
        collection: str | None = None,
        is_active: bool = False,
        record_tags: list[str] | None = None,
        transform: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
    ) -> Workflow:
        """Clone an existing playbook definition under a new name.

        Fetches the source playbook with its steps/routes/groups inlined, then
        **remaps every owned UUID** (the workflow itself plus each step, route,
        and group -- never the shared ``stepType``) to a fresh one, rewiring all
        the internal references -- route ``sourceStep``/``targetStep``, the
        workflow's ``triggerStep``, and each step's ``group`` -- so the copy is
        fully self-contained and never collides with the original. Server-managed
        fields (``@id``/``id``/create+modify stamps, ``deletedAt``, ``versions``)
        are dropped at the top level, and the nested ``@id``/``@type``/``id`` of
        every step/route/group is stripped so the appliance creates them fresh
        (otherwise an inlined child carrying an ``@id`` is read as a reference to
        a now-nonexistent row and the POST fails with ``EntityNotFoundException``).
        POSTs the result to ``/api/3/workflows``.

        Args:
            uuid: source playbook uuid.
            new_name: display name for the clone (required -- a clone must be
                distinguishable from its source).
            collection: optionally re-home the clone into a different collection
                (uuid or IRI). Defaults to the source's collection.
            is_active: whether the clone is active. Defaults to ``False`` so a
                copy never starts firing on triggers before it's been reviewed.
            record_tags: tags to set on the clone. ``clone()`` otherwise strips
                ``recordTags`` (a copy shouldn't inherit the source's
                user-facing labels), but some tags are *functional* -- data
                ingestion discovers its ``fetch``/``ingest``/``create`` playbooks
                purely by tag, so the ingestion wizard passes them through here.
                ``None`` (default) keeps the strip; a list (incl. ``[]``) sets it.
            transform: optional callback to mutate the prepared POST body
                **before** it is sent -- receives the body dict (already remapped,
                stripped, and renamed) and may edit it in place or return a
                replacement. Use it to tweak a cloned definition at create time,
                e.g. rename a Set-Variable arg, so the change is part of the same
                save the appliance validates.

        Returns:
            The created clone's playbook definition record, as a typed
            :class:`~pyfsr.models.Workflow` (dict-compatible).

        Example::

            copy = client.playbooks.clone("<playbook-uuid>", "Block IP (copy)")  # inactive by default
            print(copy["uuid"])
        """
        if not isinstance(new_name, str) or not new_name.strip():
            raise ValueError("clone() requires a non-empty new_name")
        uuid = _require_uuid(uuid, "clone")
        src = self.get_definition(uuid, relationships=True).to_dict(by_alias=True)

        body = _prepare_clone_body(src, new_name=new_name.strip(), is_active=is_active)
        if record_tags is not None:
            body["recordTags"] = record_tags
        if collection is not None:
            if not isinstance(collection, str) or not collection.strip():
                raise ValueError("clone() collection must be a uuid or IRI")
            body["collection"] = (
                collection if collection.startswith("/api/") else f"/api/3/workflow_collections/{collection}"
            )
        if transform is not None:
            body = transform(body) or body
        resp = self.client.post(_WORKFLOWS, data=body)
        assert isinstance(resp, dict)
        return Workflow(**resp)

    def update(self, uuid: str, **fields: Any) -> Workflow:
        """Partially update a playbook definition (``PUT /api/3/workflows/{uuid}``).

        Pass only the keys to change, e.g. ``debug=True``, ``isActive=False``,
        ``name=...``. Returns the updated record as a typed
        :class:`~pyfsr.models.Workflow` (dict-compatible).

        Example::

            client.playbooks.update("<playbook-uuid>", isActive=False)
        """
        uuid = _require_uuid(uuid, "update")
        if not fields:
            raise ValueError("update() requires at least one field to change")
        resp = self.client.put(f"{_WORKFLOWS}/{uuid}", data=fields)
        assert isinstance(resp, dict)
        return Workflow(**resp)

    def set_step_timeout(self, step: str, *, operation_timeout: int, retry: int = 0) -> WorkflowStep:
        """Set a connector step's timeout and retry count (FortiSOAR 8.0.1+).

        Writes ``arguments.timeout = {"operation_timeout": <s>, "retry": <n>}`` on
        the step -- what the designer's *Timeout* step option saves. The
        connector operation is abandoned after ``operation_timeout`` seconds and
        re-run up to ``retry`` more times.

        Live-verified on 8.0.1: retries fire on a **timeout only**. An operation
        that raises an error is not retried, whatever ``retry`` says (the
        designer tooltip suggests otherwise). All attempts run inside one
        connector execute call, so the step's duration is roughly
        ``operation_timeout * (retry + 1)``.

        The appliance stores any value without checking it, so the designer's
        rules are enforced here: whole seconds, ``operation_timeout >= 1``,
        ``retry >= 0``, and ``operation_timeout * (retry + 1) < 1800`` (30 min).

        Args:
            step: step uuid or ``/api/3/workflow_steps/<uuid>`` IRI.
            operation_timeout: seconds per attempt.
            retry: extra attempts after a timeout (0 = no retry).

        Returns:
            The updated step record, as a typed :class:`~pyfsr.models.WorkflowStep`
            (dict-compatible; the ``PUT`` answers the full record, live-verified).

        Example::

            # Per attempt 60 s, one retry after a timeout: the step can run up to 120 s.
            client.playbooks.set_step_timeout("<step-uuid>", operation_timeout=60, retry=1)
        """
        if isinstance(operation_timeout, bool) or not isinstance(operation_timeout, int) or operation_timeout < 1:
            raise ValueError(f"operation_timeout must be a whole number of seconds >= 1, got {operation_timeout!r}")
        if isinstance(retry, bool) or not isinstance(retry, int) or retry < 0:
            raise ValueError(f"retry must be a whole number >= 0, got {retry!r}")
        if operation_timeout * (retry + 1) >= 1800:
            raise ValueError(
                f"total timeout including retries must be under 1800s; "
                f"{operation_timeout}s x {retry + 1} attempt(s) = {operation_timeout * (retry + 1)}s"
            )
        return self._put_step_timeout(step, {"operation_timeout": operation_timeout, "retry": retry})

    def update_step_arguments(self, step: str, *, remove: Sequence[str] = (), **set_: Any) -> WorkflowStep:
        """Change keys inside a step's ``arguments`` (read-modify-write of the whole object).

        The appliance stores ``arguments`` wholesale, so this sends the full
        object back with the requested keys changed: values in ``set_`` are
        written, names in ``remove`` are deleted (e.g. ``remove=("config",)``
        clears a configuration pin -- see :meth:`set_step_config` for the
        friendlier form of that one case).

        Args:
            step: step uuid or ``/api/3/workflow_steps/<uuid>`` IRI.
            remove: argument keys to delete.
            **set_: argument keys to set.

        Returns:
            The updated step record, as a typed :class:`~pyfsr.models.WorkflowStep`
            (dict-compatible).

        Example::

            client.playbooks.update_step_arguments(
                "<step-uuid>", connector="microsoft-sharepoint-v2", version="5.0.1", remove=("config",))
        """
        step_uuid = uuid_from_iri(step) if "/" in step else step
        step_uuid = _require_uuid(step_uuid, "update_step_arguments")
        # pyfsr-gap: no public method edits arbitrary step arguments (connector
        # rebinds, param tweaks); mirrors _put_step_timeout's read-modify-write.
        current = self.client.get(f"/api/3/workflow_steps/{step_uuid}")  # pyfsr-gap: generic step arguments update
        args = dict((current or {}).get("arguments") or {})
        for k in remove:
            args.pop(k, None)
        args.update(set_)
        resp = self.client.put(
            f"/api/3/workflow_steps/{step_uuid}", data={"arguments": args}
        )  # pyfsr-gap: generic step arguments update
        assert isinstance(resp, dict)
        return WorkflowStep(**resp)

    def clear_step_timeout(self, step: str) -> WorkflowStep:
        """Remove a step's timeout/retry option (back to the connector's own timeout).

        Returns:
            The updated step record, as a typed :class:`~pyfsr.models.WorkflowStep`
            (dict-compatible).

        Example::

            client.playbooks.clear_step_timeout("<step-uuid>")  # back to the connector's own timeout
        """
        return self._put_step_timeout(step, None)

    def set_step_config(self, step: str, config: str | None) -> WorkflowStep:
        """Pin or clear a connector step's configuration.

        ``config=None`` clears the pin so the step follows the connector's
        **default** configuration -- what the designer saves when no
        configuration is selected in the step panel. A configuration uuid (or
        IRI) pins the step to that exact configuration; a pinned step ignores
        later default switches (config switching for rehearsals, config
        recreation after a delete), which is rarely what unattended automation
        wants.

        Args:
            step: step uuid or ``/api/3/workflow_steps/<uuid>`` IRI.
            config: configuration uuid/IRI to pin, or ``None`` to clear the pin.

        Returns:
            The updated step record, as a typed :class:`~pyfsr.models.WorkflowStep`
            (dict-compatible).

        Example::

            client.playbooks.set_step_config("<step-uuid>", None)          # follow the default
            client.playbooks.set_step_config("<step-uuid>", "<config-uuid>")  # pin
        """
        step_uuid = uuid_from_iri(step) if "/" in step else step
        step_uuid = _require_uuid(step_uuid, "set_step_config")
        # pyfsr-gap: no public method updates a step's pinned configuration; the
        # read-modify-write below mirrors _put_step_timeout's sanctioned pattern.
        current = self.client.get(f"/api/3/workflow_steps/{step_uuid}")  # pyfsr-gap: step config pin/clear
        args = dict((current or {}).get("arguments") or {})
        if config is None:
            args.pop("config", None)
        else:
            args["config"] = config
        resp = self.client.put(
            f"/api/3/workflow_steps/{step_uuid}", data={"arguments": args}
        )  # pyfsr-gap: step config pin/clear
        assert isinstance(resp, dict)
        return WorkflowStep(**resp)

    def _put_step_timeout(self, step: str, timeout: dict[str, int] | None) -> WorkflowStep:
        step_uuid = uuid_from_iri(step) if "/" in step else step
        step_uuid = _require_uuid(step_uuid, "set_step_timeout")
        current = self.client.get(f"/api/3/workflow_steps/{step_uuid}")
        args = dict((current or {}).get("arguments") or {})
        if timeout is None:
            args.pop("timeout", None)
        else:
            args["timeout"] = timeout
        resp = self.client.put(f"/api/3/workflow_steps/{step_uuid}", data={"arguments": args})
        assert isinstance(resp, dict)
        return WorkflowStep(**resp)

    def ensure_active(self, playbook: str | dict[str, Any] | BaseRecord, *, active: bool = True) -> Workflow:
        """Idempotently ensure a playbook's ``isActive`` flag is set; no-op if already correct.

        Resolves ``playbook`` (a uuid, IRI, name, or a playbook record carrying
        ``uuid``/``@id`` -- a plain dict or a typed :class:`~pyfsr.models.Workflow`)
        to its definition record. If the ``isActive``
        field already matches ``active``, returns the record unchanged; otherwise PUTs
        ``{"isActive": active}`` and returns the updated record.

        This is the idempotent alternative to :meth:`update` when the only goal
        is to flip activation state -- re-running a deploy script that activates
        a playbook won't issue a redundant PUT.

        Args:
            playbook: uuid, ``/api/3/workflows/<uuid>`` IRI, playbook name, or a
                playbook record (e.g. from :meth:`list` / :meth:`find`).
            active: the desired ``isActive`` value (default ``True`` -- activate).

        Returns:
            The playbook definition record (current state after any update), as
            a typed :class:`~pyfsr.models.Workflow` (dict-compatible).

        Raises:
            ValueError: if ``playbook`` can't be resolved to a definition.

        Example::

            pb = client.playbooks.ensure_active("Block IP")  # no PUT if it is already active
        """
        if isinstance(playbook, BaseRecord):
            playbook = playbook.to_dict(by_alias=True)
        if isinstance(playbook, dict):
            uuid = playbook.get("uuid") or playbook.get("@id", "").rstrip("/").split("/")[-1]
            if not uuid or not _looks_like_uuid(uuid):
                raise ValueError("ensure_active(): playbook dict has no resolvable uuid")
            record = playbook
        else:
            uuid = self._resolve_playbook_uuid(playbook, "ensure_active")
            fetched = self.client.get(f"{_WORKFLOWS}/{uuid}")
            assert isinstance(fetched, dict)
            record = fetched
        if bool(record.get("isActive", False)) == active:
            return Workflow.model_validate(record)
        return self.update(uuid, isActive=active)

    def delete(self, uuid: str, *, hard: bool = True) -> None:
        """Delete a playbook definition. ``hard=True`` (default) bypasses the recycle bin.

        Sends **no request body** -- the appliance silently no-ops a delete carrying a ``{}``
        body and leaks the row, so this never passes one. ``hard=False`` does a soft
        (recycle-bin) delete.

        Example::

            # hard=False moves the playbook to the recycle bin; hard=True (default) purges it.
            client.playbooks.delete("<playbook-uuid>", hard=False)
        """
        uuid = _require_uuid(uuid, "delete")
        params = dict(_HARD_DELETE) if hard else None
        self.client.delete(f"{_WORKFLOWS}/{uuid}", params=params)

    # ---------------------------------------------- version control (snapshots)
    # Playbook "versions" are saved snapshots (the ``workflow_versions`` module),
    # not a revision/diff resource. The editor's Versions tab reads/writes these:
    # each snapshot freezes a workflow definition into a stringified ``json``
    # field, capped at 20 per playbook. ``restore_version`` is a client-side
    # content swap (get_version -> parse json -> PUT back onto the workflow),
    # mirroring the editor's ``selectVersion`` flow; FortiSOAR has no restore
    # endpoint. Wire live-verified on 8.0.0 (.159).

    def _resolve_playbook_uuid(self, playbook: str, op: str) -> str:
        """Resolve a playbook ref (uuid / IRI / name) to a bare uuid for versions."""
        if not isinstance(playbook, str) or not playbook.strip():
            raise ValueError(f"{op}() requires a playbook uuid, IRI, or name")
        ref = playbook.strip()
        if ref.startswith("/api/"):
            tail = ref.rstrip("/").rsplit("/", 1)[-1]
            if _looks_like_uuid(tail):
                return tail
        if _looks_like_uuid(ref):
            return ref
        uuid = self._resolve_uuid(ref)
        if not uuid:
            raise ValueError(f"{op}() could not resolve playbook name {ref!r}")
        return uuid

    def list_versions(
        self,
        playbook: str,
        *,
        include_data: bool = True,
        limit: int = 100,
    ) -> builtins.list[PlaybookVersion]:
        """List a playbook's saved snapshots (``GET /api/3/workflow_versions``).

        Snapshots are returned newest-first by ``modifyDate`` (the editor's sort).
        ``include_data=True`` (default) inlines each snapshot's ``json`` payload;
        pass ``False`` for a lighter metadata-only listing. ``playbook`` accepts a
        uuid, a ``/api/3/workflows/<uuid>`` IRI, or a name (resolved to the first
        matching playbook).

        Returns typed :class:`~pyfsr.models.PlaybookVersion` records (also
        dict-compatible). Example:

            >>> client = demo_client()
            >>> versions = client.playbooks.list_versions("Block IP")
            >>> len(versions)
            2
        """
        uuid = self._resolve_playbook_uuid(playbook, "list_versions")
        params: dict[str, Any] = {"workflow": uuid, "$limit": limit}
        if include_data:
            params["$includeData"] = "true"
        resp = self.client.get(_WORKFLOW_VERSIONS, params=params)
        return [PlaybookVersion.model_validate(m) for m in extract_members(resp)]

    def get_version(
        self,
        version: str,
        *,
        include_data: bool = True,
    ) -> PlaybookVersion:
        """Fetch one saved snapshot (``GET /api/3/workflow_versions/{id}``).

        ``version`` accepts a uuid or ``/api/3/workflow_versions/<uuid>`` IRI. The
        snapshot's ``json`` (the stringified workflow) is always present on GET --
        use :meth:`PlaybookVersion.parsed_json` to decode it, e.g. before a
        :meth:`restore_version`. ``include_data`` is kept for wire-faithfulness
        but the server returns ``json`` either way.

            >>> client.playbooks.get_version("<uuid>").note  # doctest: +SKIP
        """
        vid = _version_id(version, "get_version")
        params = {"$includeData": "true"} if include_data else None
        resp = self.client.get(f"{_WORKFLOW_VERSIONS}/{vid}", params=params)
        return PlaybookVersion.model_validate(resp)

    def create_version(
        self,
        playbook: str,
        *,
        note: str = "",
    ) -> PlaybookVersion:
        """Save a snapshot of the current playbook definition (``POST /api/3/workflow_versions``).

        Mirrors the editor's ``saveSnapshot``: fetches the live workflow, strips
        server-managed fields (``versions``/``collection``/``modifyUser``/
        ``modifyDate``), stringifies it into ``json``, and POSTs the bundle
        ``{note, json, workflow, modifyDate}``. The snapshot captures the playbook
        **as it currently is** on the appliance.

        The server does **not** echo the large ``json`` blob back on the create
        response (it comes back ``None``); call :meth:`get_version` on the
        returned record to read ``json``. FortiSOAR caps snapshots at 20 per
        playbook -- beyond that the server rejects the POST (delete an old one
        first). Returns the created :class:`~pyfsr.models.PlaybookVersion`.

            >>> v = client.playbooks.create_version("Block IP", note="v2")  # doctest: +SKIP
        """
        uuid = self._resolve_playbook_uuid(playbook, "create_version")
        wf = self.get_definition(uuid, relationships=True).to_dict(by_alias=True)
        prepared = _prepare_version_body(wf)
        req = _build(
            CreateVersionRequest,
            "create_version",
            workflow=f"{_WORKFLOWS}/{uuid}",
            json=json.dumps(prepared, default=str),
            note=note,
            modify_date=int(time.time()),
        )
        resp = self.client.post(_WORKFLOW_VERSIONS, data=req.to_body())
        return PlaybookVersion.model_validate(resp)

    def restore_version(self, playbook: str, version: str) -> Workflow:
        """Overwrite a playbook with a saved snapshot's content (client-side restore).

        FortiSOAR has no restore endpoint: the editor's flow is
        ``loadVersion -> JSON.parse(.json) -> PUT /api/3/workflows/{id}``. This
        method does the same -- it fetches the snapshot, decodes its ``json``, and
        PUTs the workflow definition back onto ``playbook``.

        .. warning::
            This **overwrites the live playbook** with the snapshot's steps/routes
            (the snapshot's step uuids must already belong to this playbook, which
            they do for a snapshot taken from it). It does not create a new
            snapshot first; call :meth:`create_version` beforehand if you want a
            rollback point.

        ``playbook`` accepts a uuid/IRI/name; ``version`` accepts a uuid/IRI.
        Returns the updated :class:`~pyfsr.models.Workflow`.

            >>> client.playbooks.restore_version("Block IP", "<ver-uuid>")  # doctest: +SKIP
        """
        uuid = self._resolve_playbook_uuid(playbook, "restore_version")
        snap = self.get_version(version)
        try:
            payload = snap.parsed_json()
        except ValueError as e:
            raise ValueError(
                "restore_version() needs the snapshot's json; the version record has none -- re-fetch via get_version()"
            ) from e
        payload["uuid"] = uuid
        prepared = _prepare_version_body(payload)
        resp = self.client.put(f"{_WORKFLOWS}/{uuid}", data=prepared)
        assert isinstance(resp, dict)
        return Workflow(**resp)

    def delete_version(self, version: str) -> None:
        """Delete a saved snapshot (``DELETE /api/3/workflow_versions/{id}``).

        ``version`` accepts a uuid or ``/api/3/workflow_versions/<uuid>`` IRI.
        This deletes the snapshot record only -- the playbook itself is untouched.

        Example::

            client.playbooks.delete_version("<version-uuid>")  # the snapshot only; the playbook stays
        """
        vid = _version_id(version, "delete_version")
        self.client.delete(f"{_WORKFLOW_VERSIONS}/{vid}")

    def diff_versions(
        self,
        a: str | PlaybookVersion,
        b: str | PlaybookVersion,
    ) -> VersionDiff:
        """Compare two snapshots' step graphs (client-side; no server diff API).

        ``a``/``b`` accept a :class:`PlaybookVersion` or a uuid/IRI (fetched via
        :meth:`get_version`). Each snapshot's ``json`` is decoded and the steps
        (keyed by ``uuid``), routes, and groups are compared: ``added``/``removed``
        are uuids present on only one side; ``changed`` holds per-step field deltas
        (``arguments``/``name``/``stepType``…). Useful to see what a restore would
        change before running :meth:`restore_version`.

            >>> d = client.playbooks.diff_versions("<v1>", "<v2>")  # doctest: +SKIP
            >>> d.is_clean, d.added, d.removed  # doctest: +SKIP
        """
        va = self._version_with_json(a)
        vb = self._version_with_json(b)
        return _diff_snapshots(va.parsed_json(), vb.parsed_json())

    def _version_with_json(self, version: str | PlaybookVersion) -> PlaybookVersion:
        """Resolve a version arg to one carrying its ``json`` payload.

        A :class:`PlaybookVersion` from :meth:`create_version` has ``json=None``
        (the server doesn't echo the blob on POST); a uuid/IRI needs fetching.
        Either way, fetch fresh so the snapshot payload is present.
        """
        if isinstance(version, PlaybookVersion) and version.snapshot:
            return version
        if isinstance(version, PlaybookVersion):
            # Object from create_version (json=None): refetch by its uuid/IRI.
            vid = version.uuid or uuid_from_iri(version.model_dump().get("@id", ""))
            if not vid:
                raise ValueError("diff_versions(): version object has no uuid to refetch")
            return self.get_version(vid)
        return self.get_version(version)

    def _ensure_collections(self, rows: builtins.list[dict[str, Any]]) -> None:
        """Create any ``collection`` a row points at that does not exist yet.

        Workflows carry ``collection`` as an IRI. If that collection is absent the
        server rejects the whole bulk POST with a ForeignKeyConstraintViolation
        naming only the uuid -- which is a poor experience when the caller has done
        nothing wrong (compiling a YAML whose ``collection:`` names a new collection
        produces exactly this: the compiler mints a deterministic uuid for the
        collection but only the *workflow* rows get posted).

        An IRI alone has no name, so the placeholder is named from the row's
        ``_collection_name`` hint when present, else from the uuid. Callers that
        care about the display name should pass ``collection=``.
        """
        seen: dict[str, str] = {}
        for row in rows:
            col = row.get("collection")
            iri = col.get("@id") if isinstance(col, dict) else col
            if not isinstance(iri, str) or "/workflow_collections/" not in iri:
                continue
            uuid = iri.rsplit("/", 1)[-1]
            if uuid in seen:
                continue
            seen[uuid] = row.get("_collection_name") or f"Imported collection {uuid[:8]}"
        for uuid, name in seen.items():
            try:
                if self.client.workflow_collections.exists(uuid):
                    continue
                self.client.workflow_collections.create_collection(name, uuid=uuid)
            except Exception:
                # Leave it to the server to complain -- the error surfacing in
                # exceptions._rollup_bulk_failures now names the real cause.
                pass

    def create_playbooks(
        self,
        rows: builtins.list[dict[str, Any]],
        *,
        collection: str | dict[str, Any] | None = None,
        ensure_collection: bool = True,
    ) -> HydraCollection[Workflow]:
        """Create many playbook definitions (``POST /api/3/bulkupsert/workflows``).

        Pass the workflow rows exactly as they would appear in a collection payload.

        ``collection`` optionally names the collection the rows belong to (a name, or
        a dict with ``name``/``uuid``/``description``); it is created if missing so a
        first-time deploy does not fail on a collection that does not exist yet. With
        ``ensure_collection=True`` (default) any collection referenced by a row's
        ``collection`` IRI is created as a placeholder if absent.

        Returns a typed :class:`~pyfsr.models.HydraCollection` of the created
        :class:`~pyfsr.models.Workflow` records (live-verified on 8.0.0; a clean
        batch answers a plain hydra collection of the full records).

        Raises :class:`~pyfsr.exceptions.APIError` when the server reports per-row
        ``failure`` entries -- the endpoint can answer HTTP 200 with a partly failed
        batch, which would otherwise be returned as if it had succeeded.

        .. warning::
            Despite the endpoint's name, ``bulkupsert/workflows`` is
            **create-only** (live-verified on 8.0.0): a row whose ``uuid``
            already exists fails with a foreign-key/uniqueness violation on the
            existing workflow's own step rows instead of updating it. To push a
            changed definition over an existing playbook, use
            :meth:`upsert_playbooks`.

        Example::

            result = client.playbooks.create_playbooks(rows, collection="SOC Starter")
            for wf in result.members:
                print(wf.uuid)
            # Create-only: a row whose uuid already exists fails. Use upsert_playbooks() to update.
        """
        if collection is not None:
            spec = {"name": collection} if isinstance(collection, str) else dict(collection)
            name = spec.get("name")
            uuid = spec.get("uuid")
            if uuid and not self.client.workflow_collections.exists(uuid):
                self.client.workflow_collections.create_collection(
                    name or f"Imported collection {str(uuid)[:8]}", uuid=uuid, description=spec.get("description", "")
                )
            elif not uuid and name:
                existing = next(
                    (
                        x
                        for x in self.client.workflow_collections.list(name=name)
                        if (x.name if hasattr(x, "name") else x.get("name")) == name
                    ),
                    None,
                )
                if existing is None:
                    created = self.client.workflow_collections.create_collection(
                        name, description=spec.get("description", "")
                    )
                    uuid = created.uuid if hasattr(created, "uuid") else created.get("uuid")
                else:
                    uuid = existing.uuid if hasattr(existing, "uuid") else existing.get("uuid")
            if uuid:
                for row in rows:
                    row.setdefault("collection", f"/api/3/workflow_collections/{uuid}")
        elif ensure_collection:
            self._ensure_collections(rows)

        resp = self.client.post(_WORKFLOWS_BULKUPSERT, data=rows)
        failures = resp.get("failure") if isinstance(resp, dict) else None
        if failures:
            from ..exceptions import APIError, _rollup_bulk_failures

            raise APIError(
                _rollup_bulk_failures(failures) or f"bulkupsert reported {len(failures)} failure(s)",
                None,
                error_type="BulkUpsertFailure",
            )
        assert isinstance(resp, dict)
        return HydraCollection[Workflow].model_validate(resp)

    def upsert_playbooks(self, rows: builtins.list[dict[str, Any]]) -> UpsertSummary:
        """Create-or-update playbook definitions, keyed by workflow ``uuid``.

        For each row: if no workflow with that ``uuid`` exists, an empty playbook
        is created (``POST /api/3/workflows`` with no steps) and then filled the
        same way an existing one is updated, so creates and updates share one
        path. A playbook in the recycle bin is restored and updated in place.
        Updates happen **in place**. ``bulkupsert/workflows`` is create-only, and a whole-row
        ``PUT`` with *every* step as a nested dict fails because existing children
        are treated as inserts of already-existing uuids (live-verified on 8.0.0).
        What does work is a ``PUT`` whose ``steps``/``routes`` reference the rows
        being kept by IRI and carry only the new rows as dicts. So:

        1. ``PUT /api/3/workflows/<uuid>`` with the scalar fields only,
        2. ``PUT /api/3/workflow_steps/<uuid>`` (and ``workflow_routes``) for each
           row being kept, so edits to existing steps land,
        3. one ``PUT /api/3/workflows/<uuid>`` with ``steps`` and ``routes`` --
           kept rows as IRIs, new rows as dicts. The server creates the new rows
           attached to the playbook and drops (deletes) rows absent from the
           lists, so removed steps and rewired routes need no separate calls,
        4. ``triggerStep`` is set last (it references a step that must exist),
        5. the playbook is read back, and a mismatch between the intended and
           live step/route uuids raises rather than reporting success.

        A standalone ``POST /api/3/workflow_steps`` is deliberately avoided: the
        server ignores its ``workflow`` field and leaves the step unattached, so
        the playbook keeps running the old flow while the call reports success,
        and the next update 409s on that leftover uuid (live-verified on 8.0.0).
        Leftovers from that older behaviour are adopted -- updated and referenced
        by IRI -- instead of being re-created.

        The playbook keeps its uuid, routes, and collection membership, so
        record-action routes and triggers stay registered.

        Creating through ``bulkupsert/workflows`` (:meth:`create_playbooks`) is
        avoided here for two reasons, both live-verified on 8.0.0: it fails with a
        uniqueness error when the playbook's step rows outlived it (for example
        after its collection was hard-deleted while the playbook sat in the
        recycle bin -- the steps survive, attached to nothing, and no API call can
        see the playbook), and it rejects API-key auth. The empty-shell create
        adopts those stranded rows like any other leftover, and plain POST/PUT
        works with API keys.

        Returns a typed :class:`~pyfsr.models.UpsertSummary` -- ``created``/
        ``updated`` uuid lists (dict-compatible; not the bulk endpoints'
        :class:`pyfsr.records.BulkUpsertResult` error envelope).

        Example::

            result = client.playbooks.upsert_playbooks(rows)  # rows as in a collection payload
            print(result.created, result.updated)
        """
        created: builtins.list[str] = []
        updated: builtins.list[str] = []
        for row in rows:
            wf_uuid = row.get("uuid") or str(_uuid4())
            existing = self._live_or_restored(str(wf_uuid))
            if not existing:
                self._create_shell(row, str(wf_uuid))

            new_steps = row.get("steps") or []
            scalar = {
                k: v
                for k, v in row.items()
                if k
                not in (
                    # child collections whose rows carry their own uuids -- a PUT
                    # embedding them is treated as inserts of existing rows and
                    # dies on the uuid uniqueness constraint (live-verified):
                    "steps",
                    "routes",
                    "groups",
                    "versions",
                    "owners",
                    "triggerStep",
                    "uuid",
                    "@context",
                    "@id",
                    "@type",
                    "id",
                    "createDate",
                    "createUser",
                    "modifyDate",
                    "modifyUser",
                    "deletedAt",
                )
            }
            wf_uuid = str(wf_uuid)
            wf_iri = f"/api/3/workflows/{wf_uuid}"
            # Read the live definition first and write only what differs: a
            # redeploy of an unchanged playbook used to re-PUT every step and route.
            live = self._get_dict(f"{wf_iri}?$relationships=true")
            wrote = False
            if scalar and not _same(scalar, live):
                self.client.put(wf_iri, data=scalar)
                wrote = True
            live_steps = self._member_uuids(live.get("steps"))
            live_routes = self._member_uuids(live.get("routes"))
            live_rows = {
                m["uuid"]: m
                for key in ("steps", "routes")
                for m in (live.get(key) or [])
                if isinstance(m, dict) and m.get("uuid")
            }
            routes = row.get("routes") or []
            known = self._existing_rows(new_steps, routes, live_steps | live_routes)

            relations: dict[str, Any] = {}
            relations["steps"], changed = self._relation_refs(
                new_steps, "workflow_steps", live_steps, wf_iri, live_rows, known
            )
            wrote |= changed
            if "routes" in row:
                relations["routes"], changed = self._relation_refs(
                    routes, "workflow_routes", live_routes, wf_iri, live_rows, known
                )
                wrote |= changed
            if not self._membership_unchanged(relations, live_steps, live_routes):
                self.client.put(wf_iri, data=relations)
                wrote = True

            trigger = row.get("triggerStep")
            if trigger and not _same(trigger, live.get("triggerStep")):
                self.client.put(wf_iri, data={"triggerStep": trigger})
                wrote = True
            if wrote:
                self._verify_relations(wf_uuid, relations)
            (updated if existing else created).append(wf_uuid)

        return UpsertSummary(created=created, updated=updated)

    _SHELL_EXCLUDE = frozenset(
        {"steps", "routes", "groups", "versions", "triggerStep", "@context", "@id", "id", "createDate", "modifyDate"}
    )

    def _create_shell(self, row: dict[str, Any], wf_uuid: str) -> None:
        """Create the playbook with no steps; the caller fills it in place."""
        self._ensure_collections([row])
        shell = {k: v for k, v in row.items() if k not in self._SHELL_EXCLUDE}
        shell["uuid"] = wf_uuid
        self.client.post(_WORKFLOWS, data=shell)

    def _live_or_restored(self, wf_uuid: str) -> None:
        """The live workflow row, restoring it first if it is in the recycle bin.

        A soft-deleted playbook 404s on a plain GET but still owns its uuid, so
        creating it again fails (``bulkupsert`` 400, then a uniqueness 500). A
        deploy that ships that playbook again means "bring it back": clear its
        ``deletedAt`` (the steps come back with it) and update it in place.
        """
        try:
            row = self.client.get(f"/api/3/workflows/{wf_uuid}")
            if isinstance(row, dict) and row:
                return row
        except Exception:  # noqa: BLE001 - 404 when absent or soft-deleted
            pass
        try:
            row = self.client.get(f"/api/3/workflows/{wf_uuid}", params={"$showDeleted": "true"})
        except Exception:  # noqa: BLE001 - genuinely absent
            return None
        if not isinstance(row, dict) or not row.get("deletedAt"):
            return None
        self.client.put(f"/api/3/workflows/{wf_uuid}", data={"deletedAt": None}, params={"$showDeleted": "true"})
        return self._get_dict(f"/api/3/workflows/{wf_uuid}")

    @staticmethod
    def _member_uuids(members: Any) -> set[str]:
        """Uuids of a ``$relationships=true`` child list (dicts or bare IRIs)."""
        out: set[str] = set()
        for m in members or []:
            sid = m.get("uuid") if isinstance(m, dict) else uuid_from_iri(str(m))
            if not sid and isinstance(m, dict):
                sid = uuid_from_iri(m.get("@id", ""))
            if sid:
                out.add(sid)
        return out

    def _get_dict(self, endpoint: str) -> dict[str, Any]:
        resp = self.client.get(endpoint)
        return resp if isinstance(resp, dict) else {}

    def _row_exists(self, entity: str, uuid: str) -> bool:
        """True when the row is live, restoring it first if it is in the recycle bin.

        A soft-deleted step/route 404s on a plain GET but still owns its uuid, so
        re-creating it 409s/500s on the uniqueness constraint (the deterministic
        trigger-step uuid of a playbook deleted and shipped again). Clearing
        ``deletedAt`` brings it back to be adopted and updated in place, the same
        way :meth:`_live_or_restored` handles a soft-deleted playbook.
        """
        try:
            if self.client.get(f"/api/3/{entity}/{uuid}"):
                return True
        except Exception:  # noqa: BLE001 - 404 when absent or soft-deleted
            pass
        try:
            row = self.client.get(f"/api/3/{entity}/{uuid}", params={"$showDeleted": "true"})
        except Exception:  # noqa: BLE001 - genuinely absent
            return False
        if not isinstance(row, dict) or not row.get("deletedAt"):
            return False
        try:
            self.client.put(f"/api/3/{entity}/{uuid}", data={"deletedAt": None}, params={"$showDeleted": "true"})
        except Exception:  # noqa: BLE001 - could not restore; let the caller's create surface the real error
            return False
        return True

    def _existing_rows(
        self,
        steps: builtins.list[dict[str, Any]],
        routes: builtins.list[dict[str, Any]],
        attached: set[str],
    ) -> set[str]:
        """Uuids among ``steps``/``routes`` that exist on the box but are not attached here.

        One query per entity, live first and then the recycle bin (restoring what
        it finds), instead of up to two GETs per row. A brand-new playbook's rows
        are all unknown, so this used to cost two GETs for every step and route.
        """
        found: set[str] = set()
        for entity, rows in (("workflow_steps", steps), ("workflow_routes", routes)):
            want = [str(r["uuid"]) for r in rows if r.get("uuid") and str(r["uuid"]) not in attached]
            for deleted in (False, True):
                if not want:
                    break
                body: dict[str, Any] = {
                    "logic": "AND",
                    "filters": [{"field": "uuid", "operator": "in", "value": want}],
                    "__selectFields": ["uuid"],
                }
                params: dict[str, Any] = {"$limit": len(want) + 1}
                if deleted:
                    params["$showDeleted"] = "true"
                    body["showDeleted"] = True
                try:
                    resp = self.client.post(f"/api/query/{entity}", data=body, params=params)
                except Exception:  # noqa: BLE001 - a query refused: fall back to the per-row check
                    hits = {u for u in want if self._row_exists(entity, u)}
                    found |= hits
                    break
                members = resp.get("hydra:member", []) if isinstance(resp, dict) else resp or []
                hits = {str(m["uuid"]) for m in members if isinstance(m, dict) and m.get("uuid")} & set(want)
                if deleted:
                    for rid in hits:
                        self.client.put(
                            f"/api/3/{entity}/{rid}", data={"deletedAt": None}, params={"$showDeleted": "true"}
                        )
                found |= hits
                want = [u for u in want if u not in hits]
        return found

    @staticmethod
    def _membership_unchanged(relations: dict[str, Any], live_steps: set[str], live_routes: set[str]) -> bool:
        """True when the steps/routes lists name exactly the rows already attached."""
        for key, live in (("steps", live_steps), ("routes", live_routes)):
            if key not in relations:
                continue
            refs = relations[key]
            if any(not isinstance(r, str) for r in refs) or {uuid_from_iri(r) for r in refs} != live:
                return False
        return True

    def _relation_refs(
        self,
        rows: builtins.list[dict[str, Any]],
        entity: str,
        live_uuids: set[str],
        wf_iri: str,
        live_rows: dict[str, Any] | None = None,
        known: set[str] | None = None,
    ) -> tuple[builtins.list[Any], bool]:
        """Build a ``steps``/``routes`` list for the workflow PUT, and whether a row was written.

        Rows already on the box are referenced by IRI and updated in place only
        when they differ from the live row; new rows are passed as dicts so the
        server creates them attached. A row whose uuid exists but is not attached
        to this playbook (a leftover from an interrupted update) is adopted.
        """
        refs: builtins.list[Any] = []
        wrote = False
        for row in rows:
            body = {
                k: v
                for k, v in row.items()
                if k not in ("@context", "@id", "@type", "id", "uuid", "createDate", "modifyDate")
            }
            rid = row.get("uuid") or uuid_from_iri(row.get("@id", ""))
            if rid and (rid in live_uuids or rid in (known or set())):
                live_row = (live_rows or {}).get(rid)
                if not (rid in live_uuids and live_row is not None and _same(body, live_row)):
                    self.client.put(f"/api/3/{entity}/{rid}", data={**body, "workflow": wf_iri})
                    wrote = True
                refs.append(f"/api/3/{entity}/{rid}")
            else:
                if rid:
                    body["uuid"] = rid
                refs.append(body)
        return refs, wrote

    def _verify_relations(self, wf_uuid: str, relations: dict[str, Any]) -> None:
        """Read the playbook back; raise if its steps/routes are not what was sent."""
        after = self._get_dict(f"/api/3/workflows/{wf_uuid}?$relationships=true")
        problems = []
        for key, refs in relations.items():
            want: set[str] = set()
            for r in refs:
                rid = r.get("uuid") if isinstance(r, dict) else uuid_from_iri(r)
                if rid:
                    want.add(str(rid))
            got = self._member_uuids(after.get(key))
            if want - got or (len(want) == len(refs) and got - want):
                problems.append(f"{key}: missing {sorted(want - got)}, unexpected {sorted(got - want)}")
        if problems:
            from ..exceptions import APIError

            raise APIError(
                f"playbook {wf_uuid} update did not take effect -- " + "; ".join(problems),
                None,
                error_type="PlaybookUpdateMismatch",
            )

    def query(
        self,
        query: Query | dict[str, Any],
        *,
        page: int = 1,
        raw: bool = False,
        relationships: bool = False,
        fields: builtins.list[str] | tuple[str, ...] | None = None,
        summary: bool = False,
        show_deleted: bool = False,
    ) -> builtins.list[Workflow] | HydraPage[Workflow] | Projection:
        """Run a structured query against ``/api/query/workflows``.

        Mirrors :meth:`pyfsr.records.RecordSet.query` for the workflow-definition
        surface. Members come back as typed :class:`~pyfsr.models.Workflow` objects;
        ``raw=True`` returns the whole :class:`~pyfsr.pagination.HydraPage` instead of
        just its members, and ``fields``/``summary`` apply a token-efficient
        projection -- returning a typed :class:`~pyfsr.models.Projection` envelope
        (``members``/``total``/``page``/``has_next``; dict-compatible) of trimmed
        records for agent reads.

        ``relationships=True`` inlines each workflow's ``steps``/``routes``/
        ``groups`` (heavier, but needed when inspecting step-level shape -- e.g.
        :meth:`manual_on_module` uses it to read the trigger step's label).

        Example::

            from pyfsr import Query

            active = client.playbooks.query(Query().eq("isActive", True).sort("name", "ASC"))
        """
        body = query.to_body() if isinstance(query, Query) else dict(query)
        params: dict[str, Any] = {"$page": page}
        limit = body.pop("limit", None)
        if limit is not None:
            params["$limit"] = limit
        search = body.pop("search", None)
        if search is not None:
            params["$search"] = search
        if relationships:
            params["$relationships"] = "true"
        if show_deleted:
            params["$showDeleted"] = "true"
            body["showDeleted"] = True
        resp = self.client.post("/api/query/workflows", data=body, params=params)
        page_obj = HydraPage.from_response(resp, page=page, limit=params.get("$limit"))
        if fields or summary:
            return project(page_obj, fields=fields, summary=summary)
        page_obj.members = [Workflow(**m) if isinstance(m, dict) else m for m in page_obj.members]
        return page_obj if raw else page_obj.members

    def _fetch_runs_both(
        self, *, limit: int, extra_qs: str = "", parent_filter: str = "parent_wf__isnull=True"
    ) -> builtins.list[dict[str, Any]]:
        """Fetch + merge ``/workflows/`` and ``/historical-workflows/``.

        ``parent_filter`` is the run-tree scope clause appended to the query.
        The default (``parent_wf__isnull=True``) returns only top-level runs --
        async sub-playbook children are excluded. Pass ``parent_wf=<pk>`` to
        fetch the children of one run, or ``""`` for an unscoped list.
        """
        out: builtins.list[dict[str, Any]] = []
        seen: set[str] = set()
        for path in _RUN_PATHS:
            scope = f"&{parent_filter}" if parent_filter else ""
            qs = f"?format=json&limit={limit}&ordering=-modified{scope}{extra_qs}"
            try:
                resp = self.client.get(path + qs)
            except Exception:  # noqa: BLE001 - one table being down shouldn't blank the other
                continue
            for m in extract_members(resp):
                iri = m.get("@id") or ""
                if iri and iri in seen:
                    continue
                seen.add(iri)
                m["_source"] = "historical" if "historical" in path else "live"
                out.append(m)
        out.sort(key=lambda m: m.get("modified") or "", reverse=True)
        return out

    # ---------------------------------------------------------------- reads
    def execution_history(
        self,
        *,
        playbook: str | None = None,
        playbook_uuid: str | None = None,
        limit: int = 20,
        top_level_only: bool = False,
    ) -> builtins.list[RunSummary]:
        """List playbook executions, newest first (live + historical merged, async children included).

        Defaults to what a person looking for "what ran" means: every run, including sub-playbooks launched
        asynchronously (``apply_async`` references and loops record each as its own run linked by ``parent_wf``),
        from both the live and the archived (historical) table. Pass ``top_level_only=True`` for only the
        runs that nothing else started -- the old default, which hid a playbook that only ever ran as a child
        (a poll loop, a render helper) as if it had never run.

        Scope to one playbook by ``playbook`` (name, resolved to uuid) or
        ``playbook_uuid``. Returns typed :class:`~pyfsr.models.RunSummary` objects
        -- the curated fields (``task_id``/``status``/``error_message``/``pk``/…) as
        typed attributes, with the full raw run record preserved in ``extra`` and
        reachable by item access (``run["created"]``).

        Example:
            >>> client = demo_client()
            >>> runs = client.playbooks.execution_history(limit=1)
            >>> len(runs)
            1
            >>> runs[0].status
            'finished'
            >>> runs[0]["uuid"]
            'a0afba58-9dbe-44dd-a6e6-7227e33990db'
        """
        extra = ""
        if playbook_uuid or playbook:
            if not playbook_uuid:
                playbook_uuid = self._resolve_uuid(playbook)
                if not playbook_uuid:
                    return []
            extra = f"&template_iri=/api/3/workflows/{playbook_uuid}"
        members = self._fetch_runs_both(
            limit=limit, extra_qs=extra, parent_filter="parent_wf__isnull=True" if top_level_only else ""
        )[:limit]
        return [_shape_run(m) for m in members]

    def child_runs(
        self,
        parent: str | int | RunSummary,
        *,
        limit: int = 100,
    ) -> builtins.list[RunSummary]:
        """List the child executions spawned by one parent run, newest first.

        A loop step with ``parallel`` + ``apply_async`` (or any ``apply_async``
        workflow_reference) records each sub-playbook invocation as its OWN
        execution, linked to the parent by ``parent_wf``. :meth:`execution_history`
        includes them by default (``top_level_only=True`` filters them out); this is
        the method to retrieve the children of ONE parent -- e.g. to measure loop max-parallel concurrency by
        feeding the returned runs (``created``/``modified`` timestamps) to
        :func:`pyfsr.concurrency.compute_overlap`.

        The parent run is tagged ``#has_async_childwf_cyops`` when it has async
        children; see :meth:`has_async_children`.

        Args:
            parent: the parent run -- a numeric run pk (``210`` / ``"210"``), a run
                ``@id``/path (``"/wf/api/workflows/210/"``), or a ``task_id`` uuid
                (resolved to its pk via the live log).
            limit: maximum number of children to return (default 100).

        Returns:
            A list of typed :class:`~pyfsr.models.RunSummary` children, newest
            first. Empty if the parent has no async children (or isn't found).

        Example::

            for child in client.playbooks.child_runs("<task-id>"):
                print(child.pk, child.name, child.status)
        """
        pk = self._resolve_run_pk(parent)
        if pk is None:
            return []
        members = self._fetch_runs_both(limit=limit, parent_filter=f"parent_wf={pk}")[:limit]
        return [_shape_run(m) for m in members]

    def has_async_children(self, parent: str | int | RunSummary) -> bool:
        """Whether a run dispatched async sub-playbook children.

        Checks for the ``#has_async_childwf_cyops`` tag FortiSOAR stamps on a run
        once it launches an ``apply_async`` child -- the same signal the UI uses to
        decide whether to offer a child-run drill-down. ``parent`` accepts the same
        forms as :meth:`child_runs`.

        Example::

            if client.playbooks.has_async_children("<task-id>"):
                print("this run launched async sub-playbooks; see child_runs()")
        """
        pk = self._resolve_run_pk(parent)
        if pk is None:
            return False
        try:
            run = self.get_execution(str(pk))
        except Exception:  # noqa: BLE001 - absence is a clean "no"
            return False
        return "has_async_childwf_cyops" in str(run.get("tags") or "")

    def _resolve_run_pk(self, parent: str | int | RunSummary | RunSummary) -> str | None:
        """Coerce a pk / @id-path / task_id / :class:`RunSummary` into a pk string.

        Accepting :class:`RunSummary` lets callers pass the object returned by
        :meth:`last_run` / :meth:`child_runs` straight back in -- otherwise the
        ``str()`` of the model looks like neither a pk nor an IRI and the call
        dies with ``could not resolve a run pk``.
        """
        if isinstance(parent, RunSummary):
            for candidate in (
                getattr(parent, "pk", None),
                getattr(parent, "task_id", None),
                (parent.model_dump().get("@id") if hasattr(parent, "model_dump") else None),
            ):
                if candidate:
                    pk = self._resolve_run_pk(candidate)
                    if pk:
                        return pk
            return None
        if isinstance(parent, int):
            return str(parent)
        s = str(parent).strip()
        if not s:
            return None
        if s.isdigit():
            return s
        if "/" in s:  # an @id or path like /wf/api/workflows/210/
            tail = s.rstrip("/").rsplit("/", 1)[-1]
            return tail if tail.isdigit() else None
        if _looks_like_uuid(s):  # a task_id -- map to its pk via the live log
            # A referenced child playbook runs under its parent's task_id, and the
            # log lists newest first -- so the first row is the child, not the run
            # that was triggered. Take the top-level run (no parent_wf).
            resp = self.log_list(task_id=s, limit=50)
            members = extract_members(resp)
            root = next((m for m in members if not m.get("parent_wf")), members[0] if members else None)
            if root:
                iri = root.get("@id") or ""
                tail = iri.rstrip("/").rsplit("/", 1)[-1]
                return tail if tail.isdigit() else None
        return None

    def get_execution(
        self,
        run_pk: str,
        *,
        step_detail: bool = False,
    ) -> RunSummary:
        """Fetch one playbook execution by its pk.

        The pk is the trailing segment of a run's ``@id`` URL. Tries the live
        table first, then historical. Returns a typed
        :class:`~pyfsr.models.RunSummary` -- curated fields as attributes, the full
        raw record preserved in ``extra`` (so ``run["result"]`` etc. still work).

        Pass ``step_detail=True`` to include the per-step execution trace; the
        per-step results then ride in the model's ``extra`` under ``steps``/``env``
        (see :meth:`run_env` for a reshaped view of them).

        Example:
            >>> client = demo_client()
            >>> run = client.playbooks.get_execution("1")
            >>> run.status
            'finished'
            >>> run.task_id
            'a0afba58-9dbe-44dd-a6e6-7227e33990db'
        """
        if not isinstance(run_pk, str) or not run_pk.strip():
            raise ValueError("get_execution() requires a non-empty run pk")
        run_pk = run_pk.strip()
        suffix = "&step_detail=true" if step_detail else ""
        last_err: Exception | None = None
        for path in _RUN_PATHS:
            try:
                resp = self.client.get(f"{path}{run_pk}/?format=json{suffix}")
            except Exception as e:  # noqa: BLE001 - fall through to historical
                last_err = e
                continue
            if isinstance(resp, dict) and resp.get("@id"):
                resp["_source"] = "historical" if "historical" in path else "live"
                return _shape_run(resp)
        if last_err is not None:
            raise last_err
        raise ValueError(f"execution {run_pk!r} not found")

    def search_executions(
        self,
        query: str | None = None,
        *,
        tags_include: str | builtins.list[str] | None = None,
        tags_exclude: str | builtins.list[str] | None = None,
        status: str | None = None,
        playbook: str | None = None,
        playbook_uuid: str | None = None,
        limit: int = 20,
        offset: int = 0,
        ordering: str = "-modified",
        include_historical: bool = True,
    ) -> builtins.list[RunSummary]:
        """Search playbook execution history with human-friendly filters.

        Queries ``POST /api/wf/api/workflows/log_list/`` (live runs, children included) and, by default, the
        archived (historical) table too, merged newest first. ``log_list`` alone returns nothing for runs the
        platform has already archived (live-observed on 8.0.1: a playbook whose every execution was archived
        listed empty), so a search that stopped there reported "never ran" for anything older than the archive
        interval. ``include_historical=False`` restores the live-only listing. The archived table is filtered
        by ``query``, ``status`` and ``playbook``; ``tags_include`` / ``tags_exclude`` apply to the live table.

        Args:
            query: free-text search across playbook name / run metadata
                (forwarded as ``search=``).
            tags_include: tag name(s) a run must have (comma-joined string or
                list of strings).
            tags_exclude: tag name(s) to exclude (same format).
            status: execution status filter, e.g. ``"finished"``, ``"failed"``,
                ``"Running"``.
            playbook: playbook name -- resolved to a uuid and forwarded as
                ``template_iri``.
            playbook_uuid: playbook uuid (use instead of ``playbook`` when you
                already have it).
            limit: max results (default 20).
            offset: page offset.
            ordering: sort field (default ``"-modified"`` = newest first).

        Returns:
            List of shaped run dicts
            (``{task_id, name, status, error_message, modified, uuid, pk, source}``).

        Example::

            runs = client.playbooks.search_executions(
                status="failed",
                playbook="Block IP",
                limit=20,
            )
            for run in runs:
                print(run["task_id"], run["error_message"])
        """
        params: dict[str, Any] = {
            "limit": limit,
            "offset": offset,
            "ordering": ordering,
            "format": "json",
        }
        if query is not None:
            params["search"] = query
        if status is not None:
            params["status"] = status
        if tags_include is not None:
            params["tags_include"] = ",".join(tags_include) if isinstance(tags_include, list) else tags_include
        if tags_exclude is not None:
            params["tags_exclude"] = ",".join(tags_exclude) if isinstance(tags_exclude, list) else tags_exclude
        if playbook_uuid or playbook:
            if not playbook_uuid:
                playbook_uuid = self._resolve_uuid(playbook)
            if playbook_uuid:
                params["template_iri"] = f"/api/3/workflows/{playbook_uuid}"
        resp = self.client.post("/api/wf/api/workflows/log_list/", data={}, params=params)
        members = extract_members(resp)
        if include_historical:
            from urllib.parse import urlencode

            hq = "?" + urlencode(
                {
                    "format": "json",
                    "limit": limit,
                    "offset": offset,
                    "ordering": ordering,
                    **{k: params[k] for k in ("search", "status", "template_iri") if k in params},
                }
            )
            try:
                hist = extract_members(self.client.get(_RUN_PATHS[1] + hq))
            except Exception:  # noqa: BLE001 - the archive being unavailable must not blank the live results
                hist = []
            seen = {str(m.get("pk") or m.get("id") or m.get("@id")) for m in members}
            members = members + [m for m in hist if str(m.get("pk") or m.get("id") or m.get("@id")) not in seen]
            members.sort(key=lambda m: m.get("modified") or "", reverse=(not ordering.startswith("modified")))
            members = members[:limit]
        return [_shape_run(m) for m in members]

    def last_run(
        self,
        playbook: str | None = None,
        *,
        playbook_uuid: str | None = None,
    ) -> RunSummary | None:
        """Return the most recent run for a playbook as a typed :class:`~pyfsr.models.RunSummary`.

        Fetches the most recent execution (merged from live + historical tables,
        newest first) for the specified playbook. The playbook may be identified
        by ``playbook`` (name, resolved to uuid) or ``playbook_uuid``. The full raw
        run record is preserved in the model's ``extra`` (e.g. ``run["@id"]``).

        Args:
            playbook: the playbook name -- resolved to uuid internally.
            playbook_uuid: the playbook uuid (use instead of ``playbook`` when
                you already have it).

        Returns:
            The :class:`~pyfsr.models.RunSummary` for the most recent execution,
            or ``None`` if the playbook has no runs or does not exist.

        Example:
            >>> client = demo_client()
            >>> run = client.playbooks.last_run(playbook="Block IP")
            >>> if run:
            ...     print(f"{run.name}: {run.status} ({run.pk})")
            Example Playbook: finished (1)
        """
        runs = self.execution_history(
            playbook=playbook,
            playbook_uuid=playbook_uuid,
            limit=1,
        )
        return runs[0] if runs else None

    def why_failed(
        self,
        playbook: str | None = None,
        *,
        playbook_uuid: str | None = None,
    ) -> RunFailure | None:
        """Find the most recent run and return its error details as a typed :class:`~pyfsr.models.RunFailure`.

        Locates the most recent execution for the specified playbook, then
        calls :meth:`get_execution` with ``step_detail=True`` to retrieve the
        full record (error_message and step results are only fully populated
        there). The playbook may be identified by ``playbook`` (name, resolved
        to uuid) or ``playbook_uuid``. For the full run record (all steps/env),
        call :meth:`get_execution` with the returned ``pk``.

        Args:
            playbook: the playbook name -- resolved to uuid internally.
            playbook_uuid: the playbook uuid (use instead of ``playbook`` when
                you already have it).

        Returns:
            A :class:`~pyfsr.models.RunFailure` with ``status`` (the run's terminal
            status), ``error_message`` (from the run result or first failing step;
            ``None`` if it succeeded), ``failing_step`` (name of the first non-success
            step, ``None`` if it succeeded), and ``pk``. Returns ``None`` if the
            playbook has no runs or does not exist.

        Example:
            >>> client = demo_client()
            >>> failure = client.playbooks.why_failed(playbook="Block IP")
            >>> if failure and failure.failing_step:
            ...     print(f"{failure.pk} failed at {failure.failing_step}")
        """
        run = self.last_run(playbook=playbook, playbook_uuid=playbook_uuid)
        if not run:
            return None

        pk = run.get("pk") or uuid_from_iri(run.get("@id"))
        if not pk:
            return None

        return _run_failure_from_full(self.get_execution(pk, step_detail=True), pk)

    def run_origin(self, run: str | int | RunSummary | dict[str, Any]) -> RunOrigin:
        """Who or what started one run: a person, the appliance, another playbook, or a schedule.

        ``run`` is a run pk, a :class:`~pyfsr.models.RunSummary`, or a raw run row.
        A pk is fetched first. Returns a :class:`~pyfsr.models.RunOrigin`; see
        :mod:`pyfsr.run_origin` for the rules. For many runs, use
        :meth:`run_origins`, which shares one schedule fetch and one lookup per
        playbook and per person.

        Example:
            >>> origin = client.playbooks.run_origin("1234")  # doctest: +SKIP
            >>> origin.kind, origin.schedule_name  # doctest: +SKIP
            ('schedule', 'Sync FortiSASE')
        """
        return self.run_origins([run])[0]

    def run_origins(self, runs: Iterable[str | int | RunSummary | dict[str, Any]]) -> builtins.list[RunOrigin]:
        """:meth:`run_origin` for many runs, in order, with each lookup made once.

        Fetches the enabled schedules once (only if some run needs the schedule
        check: no user and no parent), the trigger step of each distinct playbook,
        and each distinct person's name. A failed lookup leaves its field empty.
        The live run table's list omits ``user`` and ``template_iri``, so each live
        run in the input costs one per-run GET to read it in full; historical rows
        and rows that already carry both keys cost none.

        Example:
            >>> runs = client.playbooks.execution_history(limit=20)  # doctest: +SKIP
            >>> kinds = [o.kind for o in client.playbooks.run_origins(runs)]  # doctest: +SKIP
        """
        from ..playbook_match import parse_playbook, trigger_step
        from ..run_origin import classify_run_origin
        from .schedules import SchedulesAPI

        rows: builtins.list[Mapping[str, Any]] = []
        for run in runs:
            if isinstance(run, RunSummary):
                row: dict[str, Any] = run.model_dump(by_alias=True)
            elif isinstance(run, Mapping):
                row = dict(run)
            else:
                row = {"pk": str(run)}
            # The live run table's list omits user and template_iri (the historical list and
            # the per-run GET carry them), so a row without both is read in full: one GET each.
            if "user" not in row or "template_iri" not in row:
                pk = row.get("pk") or uuid_from_iri(_iri_str(row.get("@id")))
                if pk:
                    row = self.get_execution(str(pk)).model_dump(by_alias=True)
            rows.append(row)

        def _needs_schedules(row: Mapping[str, Any]) -> bool:
            return not row.get("user") and not row.get("parent_wf")

        schedules: builtins.list[Any] = []
        if any(_needs_schedules(r) for r in rows):
            schedules = SchedulesAPI(self.client).list()

        trigger_of: dict[str, str | None] = {}
        # One query reads every playbook's definition (with its steps) instead of
        # one GET each: 6 playbooks took 0.9s against 1.9s on an 8.0.1 box. A
        # playbook the query does not return (deleted, or the query refused) falls
        # back to the per-playbook read below.
        templates = sorted({uuid_from_iri(r["template_iri"]) for r in rows if r.get("template_iri")} - {None})
        if len(templates) > 1:
            try:
                resp = self.query(Query().in_("uuid", templates).limit(len(templates)), relationships=True, raw=True)
                members = getattr(resp, "members", None)
                if members is None:
                    members = resp.get("hydra:member", []) if isinstance(resp, dict) else []
                for definition in members:
                    if hasattr(definition, "model_dump"):
                        definition = definition.model_dump(by_alias=True)
                    if isinstance(definition, dict) and definition.get("uuid") in templates:
                        step = trigger_step(parse_playbook(definition))
                        trigger_of[definition["uuid"]] = step.step_type_raw if step else None
            except Exception:  # noqa: BLE001 - fall back to one read per playbook
                pass
        names: dict[str, str | None] = {}
        out: builtins.list[RunOrigin] = []
        for row in rows:
            template = uuid_from_iri(row.get("template_iri")) if row.get("template_iri") else None
            if template and template not in trigger_of:
                try:
                    step = trigger_step(parse_playbook(self.get_definition(template, relationships=True)))
                    trigger_of[template] = step.step_type_raw if step else None
                except Exception:  # noqa: BLE001 - a deleted playbook leaves the trigger unknown
                    trigger_of[template] = None
            origin = classify_run_origin(
                row,
                trigger_step_type=trigger_of.get(template or ""),
                schedules=schedules,
            )
            if origin.person_iri and origin.person_iri not in names:
                try:
                    person = self.client.get(origin.person_iri)
                    parts = [person.get("firstname") or "", person.get("lastname") or ""]
                    names[origin.person_iri] = " ".join(p for p in parts if p).strip() or None
                except Exception:  # noqa: BLE001 - a person we cannot read stays unnamed
                    names[origin.person_iri] = None
            if origin.person_iri:
                origin = origin.model_copy(update={"person_name": names[origin.person_iri]})
            out.append(origin)
        return out

    def run_failure(self, run: str | int | RunSummary) -> RunFailure | None:
        """Failure projection for a SPECIFIC run -- by pk, ``@id`` path, or task_id.

        The by-run counterpart to :meth:`why_failed` (which locates the most
        recent run for a *playbook*). Resolves ``run`` the same way as
        :meth:`run_env`/:meth:`step_status`, fetches the full record with
        ``step_detail=True``, and returns a typed :class:`~pyfsr.models.RunFailure`
        (``status``, ``failing_step``, ``error_message``, ``pk``). Returns
        ``None`` if the run pk can't be resolved.

        Use this when you already have a run in hand (e.g. from
        :meth:`trigger`/:meth:`search_executions`) and want its failure detail
        without a second name→run lookup.

        Example::

            failure = client.playbooks.run_failure("<task-id>")
            if failure is not None:
                print(failure.failing_step, failure.error_message)
        """
        pk = self._resolve_run_pk(run)
        if pk is None:
            return None
        return _run_failure_from_full(self.get_execution(str(pk), step_detail=True), str(pk))

    def run_env(self, run: str | int | RunSummary) -> RunEnv:
        """Return a run's execution environment + per-step results.

        ``run`` may be a run pk, an ``@id`` path, or a ``task_id`` (what
        :meth:`trigger`/:meth:`trigger_by_name` return) -- it is resolved the
        same way as :meth:`step_status`/:meth:`child_runs`, so you can pass a
        ``task_id`` straight through without resolving the pk yourself.

        Fetches the run with ``step_detail=true`` and reshapes it into the
        Jinja-context view used when authoring/debugging a playbook::

            {
              "env":   {...},                      # the run's top-level env dict
                                                   # (input, request, resources, …)
              "status": "finished",
              "steps": {                           # keyed by step display name
                "Step Name": {"status": ..., "result": {...}},
                ...
              },
            }

        Step names are returned verbatim; in Jinja they are referenced as
        ``vars.steps.<name with spaces replaced by underscores>``.

        .. note::
            Runtime ``set_variable`` / jinja values are only captured in the
            retrievable run record when the appliance has **global workflow debug
            logging enabled**; with it off (the default), ``env`` and a step's
            ``result`` come back empty for them. So unless you've turned debug
            logging on, assert on the *verifiable* signal -- the step's
            ``status`` -- via :meth:`step_status` rather than a value that may not
            be recorded.

        Example::

            env = client.playbooks.run_env("<task-id>")
            print(env.status, list(env.steps))
        """
        pk = self._resolve_run_pk(run)
        if pk is None:
            raise ValueError(f"could not resolve a run pk from {run!r}")
        full = self.get_execution(str(pk), step_detail=True)
        steps: dict[str, RunStep] = {}
        for s in full.get("steps") or []:
            if not isinstance(s, dict):
                continue
            name = s.get("name")
            if not name:
                md = s.get("metadata") or {}
                name = (md.get("metadata") or {}).get("name") or md.get("name")
            if not name:
                continue
            start_time, end_time, duration_ms = _parse_step_timing(s)
            steps[name] = RunStep(
                status=s.get("status"),
                result=s.get("result"),
                start_time=start_time,
                end_time=end_time,
                duration_ms=duration_ms,
            )
        return RunEnv(
            name=full.get("name"),
            env=full.get("env") or {},
            status=full.get("status"),
            steps=steps,
        )

    def step_status(self, run: str | int | RunSummary, step_name: str) -> str | None:
        """The status of one step in a run (or ``None`` if the step isn't found).

        Use this to assert on a step's *verifiable* outcome rather than chasing a
        runtime value: FortiSOAR only records ``set_variable`` / jinja values in
        the retrievable run record when **global workflow debug logging is
        enabled**, so ``run_env(...).env`` is empty for them with debug logging
        off (the default). A step's ``status`` (``"finished"``, ``"failed"``, …)
        always survives -- assert on that instead.

        Args:
            run: a run pk / ``@id`` path / ``task_id`` (resolved like
                :meth:`child_runs`).
            step_name: the step's display ``name``.

        Example::

            status = client.playbooks.step_status("<task-id>", "Enrich IP")
            print(status)  # e.g. "finished"; use this rather than set_variable values
        """
        pk = self._resolve_run_pk(run)
        if pk is None:
            return None
        env = self.run_env(str(pk))
        step = env.steps.get(step_name)
        return step.status if step else None

    def run_tree(
        self,
        run: str | int | RunSummary,
        *,
        depth: int = 3,
        limit: int = 100,
        steps: bool = False,
        detailed: bool = False,
    ) -> RunNode:
        """Resolve a run to its execution tree: the run plus its child runs.

        Returns a :class:`~pyfsr.models.RunNode` (``pk``/``name``/``status`` +
        nested ``children``), walking ``parent_wf`` links down to ``depth``. This
        encodes the trigger->run->child linkage so you don't have to locate a
        parent/child by name in the raw ``/api/wf/api/workflows`` listing.

        A ``task_id`` from :meth:`trigger` resolves to the run it directly started;
        any sub-playbooks that run launches (``workflow_reference`` /
        ``apply_async`` loop children, linked by ``parent_wf``) appear as
        ``children``. Synchronous references whose children the platform links by
        ``parent_wf`` are included too.

        Args:
            run: a run pk / ``@id`` path / ``task_id`` (same forms as
                :meth:`child_runs`).
            depth: how many generations to descend (default 3; ``1`` = the run and
                its immediate children only, ``0`` = just the run).
            limit: max children fetched per node (default 100).
            steps: when ``True``, enrich the root node with a slim per-step
                snapshot (``RunStepSnapshot``: name/status/result_preview/timing)
                so an agent can drill into the root run's step outcomes without a
                separate :meth:`run_env` call. Each step's ``result`` is
                JSON-capped to ~500 chars (a preview, not the full blob).
                Default ``False`` (cheaper -- no ``step_detail`` fetch).
            detailed: when ``True``, populate step snapshots on **every node**
                in the tree, not just the root. This is the one-call equivalent of
                manually calling :meth:`run_env` on each child -- useful for
                debugging deep subplaybook chains (e.g. C2 Response →
                Get Record IOCs → Query Record State). Implies ``steps=True``
                on children at every depth. Default ``False`` (children stay
                slim; call :meth:`run_env(child_pk) <run_env>` for a child's
                detail).

        Returns:
            the root :class:`~pyfsr.models.RunNode`. ``pk`` is ``None`` if ``run``
            can't be resolved (the node still carries the original ``task_id``).

        Example::

            tree = client.playbooks.run_tree("602295", steps=True, detailed=True)
            for s in tree.steps:
                print(f"{s.name:40} {s.duration_ms}ms")
            for child in tree.children:
                print(f"\\n{child.name} ({child.status})")
                for s in child.steps:
                    print(f"  {s.name:40} {s.duration_ms}ms")
        """
        run = _one_task_id(run)
        pk = self._resolve_run_pk(run)
        task_id = str(run) if _looks_like_uuid(str(run)) else None
        if pk is None:
            return RunNode(pk=None, task_id=task_id)
        step_snapshots: builtins.list[RunStepSnapshot] = []
        try:
            full = self.get_execution(str(pk), step_detail=steps)
            name, status = full.get("name"), full.get("status")
            if steps:
                step_snapshots = _step_snapshots(full)
        except Exception:  # noqa: BLE001 - a missing run still yields a node
            name = status = None
        node = RunNode(pk=str(pk), name=name, status=status, task_id=task_id, steps=step_snapshots)
        if depth > 0:
            for child in self.child_runs(pk, limit=limit):
                child_pk = child.get("pk")
                if child_pk:
                    # When detailed=True, children also get step snapshots (with
                    # timing) -- the one-call way to inspect a deep subplaybook
                    # chain. Otherwise children stay slim (call run_env for detail).
                    child_steps = steps if detailed else False
                    node.children.append(
                        self.run_tree(child_pk, depth=depth - 1, limit=limit, steps=child_steps, detailed=detailed)
                    )
        return node

    def step_timeline(
        self,
        run: str | int | RunSummary,
        *,
        slow_threshold_ms: int = 30_000,
    ) -> list[RunStepSnapshot]:
        """Return a run's steps sorted by start time, with timing + slow flags.

        Answers "which step took how long?" -- the most common debugging
        question when a playbook is slow or stuck. Fetches the run with
        ``step_detail=True`` (same as :meth:`run_env`), extracts per-step
        ``start_time`` / ``end_time`` / ``duration_ms`` from the wire's
        ``started`` / ``completed`` timestamps, and returns a list sorted
        by start time.

        Each step's ``is_slow`` property flags steps exceeding
        ``slow_threshold_ms`` (default 30s) -- useful for spotting a
        ``do_until`` loop that ran the full timeout.

        Args:
            run: a run pk / ``@id`` path / ``task_id`` (resolved like
                :meth:`run_env`).
            slow_threshold_ms: duration threshold in milliseconds; steps
                taking longer get ``is_slow=True`` in the returned models.
                Set on each returned snapshot, so the flag reflects the
                threshold you asked for.

        Returns:
            a list of :class:`~pyfsr.models.RunStepSnapshot` with timing
            populated, sorted by ``start_time`` (steps without a
            ``start_time`` sort last by name).

        Example::

            for step in client.playbooks.step_timeline("<task-id>", slow_threshold_ms=10000):
                print(step.name, step.duration_ms, step.status)
        """
        pk = self._resolve_run_pk(run)
        if pk is None:
            return []
        full = self.get_execution(str(pk), step_detail=True)
        steps = _step_snapshots(full)
        for step in steps:
            step.slow_threshold_ms = slow_threshold_ms
        steps.sort(key=lambda s: (s.start_time is None, s.start_time or "", s.name or ""))
        return steps

    def diagnose_run(
        self,
        playbook: str | None = None,
        *,
        playbook_uuid: str | None = None,
        run: str | int | RunSummary | None = None,
    ) -> DiagnoseReport:
        """Diff a playbook's **definition** (step graph) against a **run** (executed steps).

        Answers the agent question "did my playbook run do what I defined?" without
        making the agent cross-reference :meth:`get_definition`, :meth:`run_env`, and
        :meth:`why_failed` by hand. Resolves the playbook, fetches its step graph,
        resolves a run (the latest for the playbook, or the ``run`` pk/``@id``/
        ``task_id`` you pass), and returns a structured comparison:

          - each **defined step** with the status the run recorded for it (or
            ``None`` if the engine never reached it),
          - steps the run recorded that the current definition doesn't have
            (drift, e.g. after a re-publish changed the graph),
          - the run's overall status + the first failing step + its error,
          - a one-word ``verdict`` (``completed``/``failed``/``running``/
            ``no_run``/``no_definition``) and a one-line ``summary``.

        Step names are matched by display name (how :meth:`run_env` keys them); a
        step that appears in the definition but not in the run either was skipped
        by a decision branch (normal) or never reached because the run stopped
        early (the ``failing_step`` then names where it stopped). This method
        reports the facts; the agent judges whether the reached/skipped set
        matches intent.

        Args:
            playbook: the playbook name -- resolved to uuid internally.
            playbook_uuid: the playbook uuid (use instead of ``playbook`` when you
                already have it).
            run: a run pk / ``@id`` path / ``task_id`` (resolved like
                :meth:`run_env`). When ``None`` (default), uses the most recent run
                for the playbook.

        Returns:
            A structured dict (see above). ``verdict`` is ``"no_definition"`` if
            the playbook can't be resolved, ``"no_run"`` if it has no executions.

        Example::

            report = client.playbooks.diagnose_run("Block IP")  # latest run of the playbook
            print(report["verdict"], report["summary"])
        """
        # A run passed positionally (``diagnose_run(last_run)``) lands in ``playbook``:
        # treat it as the run and take the playbook name from it.
        if isinstance(playbook, RunSummary):
            if run is None:
                run = playbook
            playbook = playbook.name
        elif isinstance(playbook, int):
            if run is None:
                run = playbook
            playbook = None
        if playbook is None and isinstance(run, RunSummary):
            playbook = run.name
        # --- resolve the playbook definition --------------------------------
        if not playbook_uuid and playbook:
            playbook_uuid = self._resolve_uuid(playbook)
        if not playbook_uuid:
            return DiagnoseReport(
                verdict="no_definition",
                summary=f"playbook {playbook!r} not found",
                playbook={"name": playbook, "uuid": None},
                definition_steps=[],
                executed_not_defined=[],
                not_reached=[],
                run=None,
                failing_step=None,
                error_message=None,
            )
        try:
            wf = self.get_definition(playbook_uuid, relationships=True)
        except Exception as exc:  # noqa: BLE001 - surface a clean verdict, not a crash
            return DiagnoseReport(
                verdict="no_definition",
                summary=f"could not fetch definition for {playbook_uuid!r}: {exc}",
                playbook={"name": playbook, "uuid": playbook_uuid},
                definition_steps=[],
                executed_not_defined=[],
                not_reached=[],
                run=None,
                failing_step=None,
                error_message=None,
            )
        # Imported lazily to avoid a circular import: playbook_match imports
        # STEP_TYPE_NAMES/TRIGGER_TYPE_NAMES from this module.
        from ..playbook_match import parse_playbook

        parsed = parse_playbook(dict(wf))
        defined: builtins.list[dict[str, Any]] = []
        defined_names: set[str] = set()
        for s in parsed.steps:
            nm = s.name
            if nm:
                defined_names.add(nm)
            defined.append({"name": nm, "step_type": s.step_type_raw})

        # --- resolve the run -------------------------------------------------
        run_meta: dict[str, Any] | None = None
        run_pk: str | None
        if run is not None:
            run_pk = self._resolve_run_pk(run)
        else:
            latest = self.last_run(playbook=playbook, playbook_uuid=playbook_uuid)
            run_pk = (latest.get("pk") if latest else None) or (uuid_from_iri(latest.get("@id")) if latest else None)
            if run_pk and latest:
                # Carry the summary fields the latest-run fetch already gave us.
                run_meta = {
                    "pk": str(run_pk),
                    "name": latest.get("name"),
                    "status": latest.get("status"),
                    "modified": latest.get("modified"),
                }
        if not run_pk:
            return DiagnoseReport(
                verdict="no_run",
                summary=f"no executions found for playbook {parsed.name!r}",
                playbook={"name": parsed.name, "uuid": playbook_uuid},
                definition_steps=defined,
                executed_not_defined=[],
                not_reached=[d["name"] for d in defined if d["name"]],
                run=None,
                failing_step=None,
                error_message=None,
            )

        # --- fetch the run's executed steps + failure detail -----------------
        env = self.run_env(str(run_pk))
        executed = env.steps or {}
        run_status = (env.status or "").lower() or None
        if run_meta is None:
            run_meta = {"pk": str(run_pk), "name": parsed.name, "status": run_status, "modified": None}
        else:
            # Prefer the authoritative status from the full execution record.
            run_meta["status"] = run_status

        # Per-defined-step: did the run record an outcome for it, and what?
        not_reached: builtins.list[str] = []
        for d in defined:
            nm = d["name"]
            st = executed[nm].status if nm and nm in executed else None
            d["status"] = st
            # A step that never got an outcome (None) or was left pending/incipient
            # was not evaluated by the engine.
            if st is None or (isinstance(st, str) and st.lower() in {"incipient", "pending"}):
                if nm:
                    not_reached.append(nm)

        # Steps the run recorded that the current definition lacks (drift).
        executed_not_defined = [
            {"name": nm, "status": step.status} for nm, step in executed.items() if nm not in defined_names
        ]

        # First actual failing step + its error (reuse the why_failed selection).
        failing_step: str | None = None
        error_message: str | None = None
        for nm, step in executed.items():
            st = (step.status or "").lower()
            if st in _STEP_FAILURE_STATUSES:
                failing_step = nm
                res = step.result
                if isinstance(res, dict):
                    error_message = (
                        res.get("Error message") or res.get("errorMessage") or res.get("message") or res.get("error")
                    )
                elif res is not None:
                    error_message = str(res)
                break

        # --- verdict ---------------------------------------------------------
        if run_status in _STEP_FAILURE_STATUSES:
            verdict = "failed"
        elif run_status in {"running", "queued", "pending"}:
            verdict = "running"
        elif run_status in {"finished", "success"}:
            verdict = "completed"
        else:
            verdict = run_status or "unknown"

        reached = len(defined) - len(not_reached)
        summary = f"{parsed.name}: run {run_pk} {verdict} ({reached}/{len(defined)} defined steps reached"
        if failing_step:
            summary += f"; failed at {failing_step!r}"
        summary += ")"

        return DiagnoseReport(
            verdict=verdict,
            summary=summary,
            playbook={"name": parsed.name, "uuid": playbook_uuid},
            run=run_meta,
            definition_steps=defined,
            executed_not_defined=executed_not_defined,
            not_reached=not_reached,
            failing_step=failing_step,
            error_message=error_message,
        )

    # --------------------------------------------------------------- trigger
    def trigger(
        self,
        playbook: str,
        *,
        records: builtins.list[str] | str | None = None,
        inputs: dict[str, Any] | None = None,
        env: dict[str, Any] | None = None,
        follow: bool = False,
        timeout: float = 300,
        interval: float = 3,
        request_timeout: float | None = None,
    ) -> TriggerResponse | RunSummary:
        """Manually trigger a playbook and return its run handle.

        POSTs to ``/api/triggers/1/notrigger/<playbook_uuid>`` -- the route the
        FortiSOAR UI uses for the *Execute* button on a manual-trigger playbook --
        and returns ``{"task_id": ...}`` for the started run. The ``task_id`` is a
        **query-only** key: pass it to :meth:`get_execution` / :meth:`wait` (which
        resolve it server-side via ``log_list(task_id=...)``) to track the run. Note
        the run *log records do not echo* ``task_id`` -- it is a filter parameter, not
        a field on the returned run, so matching it against a listed run's fields will
        not work; query *by* it instead.

        Args:
            playbook: the playbook to run -- a uuid, or a name resolved to its
                uuid (the playbook must have a *manual* trigger step).
            records: **rejected -- raises ValueError.** The ``notrigger`` route
                cannot deliver record context: the run starts but
                ``vars.input.records`` stays empty, so a step reading
                ``{{ vars.input.records[0]['@id'] }}`` fails with *CS-WF-35:
                Record IRI is empty*. Live-verified as a property of the route,
                not the body (the full action envelope does not help). Use
                :meth:`trigger_action` for a record-scoped run. The parameter is
                kept only to fail loudly rather than start a silently
                record-blind run.
            inputs: sent as the request body's ``inputs`` key. **Caveat
                (live-verified):** this lands in the run env as top-level
                ``vars.inputs`` -- it does NOT populate ``vars.input.params``,
                which stays ``{}`` on this route. The notrigger handler
                array_merges the body into the trigger step's arguments and only
                interprets a fixed key set (``env``/``priority``/``parent_wf``/
                ``step_id``/``runtime_tags``/``force_debug``/
                ``_eval_input_params_from_env``/``inputVariables``); ``inputs``
                is not one of them. So read it as ``{{ vars.inputs.<name> }}``,
                and note a playbook whose trigger declares ``inputVariables``
                expects those values as **top-level** body keys (pass them via
                ``env=``), not nested under ``inputs``.
            env: keys merged into the POST body verbatim -- live-verified to
                arrive as top-level ``vars.<key>``.
            follow: if ``True``, block until the run completes and return the
                shaped run dict instead of the raw trigger response. Equivalent
                to calling :meth:`wait` on the returned ``task_id``.
            timeout: seconds to wait when ``follow=True`` (default 300).
            interval: poll interval in seconds when ``follow=True`` (default 3).

        Returns:
            When ``follow=False`` (default): the trigger response, typically
            ``{"task_id": "<run-uuid>"}``. When ``follow=True``: the shaped run
            dict after completion (same shape as :meth:`wait`).

        Args (timeouts):
            request_timeout: seconds to bound the trigger **POST itself** (default
                ``None`` = the client's configured timeout). Distinct from
                ``timeout``, which only bounds the completion poll when
                ``follow=True``. Set this when firing triggers against an
                appliance that may stall mid-request (e.g. during a schema
                publish) so a hung submit is raised quickly instead of blocking.

        See also:
            :meth:`run_tree` resolves the returned ``task_id`` to the run **plus
            its child runs** (so you don't find a referenced child by name);
            :meth:`step_status` asserts a step finished without relying on
            ``set_variable`` values (only recorded with debug logging on).

        Example::

            run = client.playbooks.trigger(
                "Block IP",
                inputs={"ip": "<ip-address>"},  # read as {{ vars.inputs.ip }}
                follow=True,  # block until the run finishes
                timeout=300,
            )
            print(run["status"])
        """
        if records:
            raise ValueError(
                "trigger() cannot pass records: it posts to the manual-execute "
                "(notrigger) route, which does NOT deliver record context -- the run "
                "starts, but `vars.input.records` is empty and any step reading "
                "`{{ vars.input.records[0]['@id'] }}` fails with "
                "'CS-WF-35: Record IRI is empty'. Confirmed in the appliance source: "
                "the notrigger handler only array_merges the POST body into the "
                "trigger step's arguments (it never fetches a record), so the route "
                "ignores records even given the full action envelope. Use "
                "trigger_action(route_uuid, module=..., record_uuid=...) for a "
                "record-scoped run -- its route uuid is the trigger step's "
                "`arguments.route` (see get_definition(..., relationships=True))."
            )
        uuid = playbook if _looks_like_uuid(playbook) else self._resolve_uuid(playbook)
        if not uuid:
            raise ValueError(f"playbook {playbook!r} not found")
        req = _build(TriggerRequest, "trigger", records=records, inputs=inputs, env=env or {})
        post_kwargs: dict[str, Any] = {} if request_timeout is None else {"timeout": request_timeout}
        resp = self.client.post(f"/api/triggers/1/notrigger/{uuid}", data=req.to_body(), **post_kwargs)
        if follow:
            task_id = resp.get("task_id") if isinstance(resp, dict) else None
            if not task_id:
                raise ValueError(f"trigger response missing task_id: {resp!r}")
            return self.wait(task_id, timeout=timeout, interval=interval)
        return TriggerResponse(**resp) if isinstance(resp, dict) else resp

    # ------------------------------------------------------------- terminate
    def terminate(self, run: str | int | RunSummary | builtins.list[str]) -> TerminateResult:
        """Terminate a running or awaiting playbook run, as the UI's Terminate does.

        ``POST /api/wf/workflow/revoke/tasks/`` with ``{"wfLogId": <run pk>,
        "user": <caller IRI>}`` -- the route behind the Executed Playbook Logs
        "Terminate current instance" button (read from the 7.6.6 UI bundle;
        live-verified under an API key, where the caller IRI is the key's
        ``/api/3/api_keys/<uuid>``). The run then reads ``terminated``. Use it
        to clear a run parked ``awaiting`` that will never resume.

        Args:
            run: a run pk / ``@id`` / ``task_id`` (or a one-element ``task_id``
                list, as a record-action trigger returns).

        Returns:
            A typed :class:`~pyfsr.models.TerminateResult` --
            ``{"message": "Success."}`` (live-verified on 8.0.0).

        Raises:
            ValueError: ``run`` resolves to no run.

        Example::

            # Stops a run, including one parked awaiting input that will never resume.
            client.playbooks.terminate("<task-id>")
        """
        pk = self._resolve_run_pk(_one_task_id(run))
        if pk is None:
            raise ValueError(f"could not resolve a run for {run!r}")
        user = self.client.get("/api/3/actors/current").get("@id")
        resp = self.client.post(
            "/api/wf/workflow/revoke/tasks/?format=json",
            data={"wfLogId": int(pk), "user": user},
        )
        assert isinstance(resp, dict)
        return TerminateResult(**resp)

    # ------------------------------------------------------------------ wait
    def wait(
        self,
        task_id: str,
        *,
        timeout: float = 300,
        interval: float = 3,
    ) -> RunSummary:
        """Poll until a run reaches a terminal status and return the shaped run dict.

        Uses :meth:`log_list` (keyed by ``task_id``) rather than the heavier
        per-run fetch, so it works even before the run appears in the live table.
        Raises :exc:`TimeoutError` if ``timeout`` seconds elapse before completion.

        Args:
            task_id: the ``task_id`` returned by :meth:`trigger` or
                :meth:`trigger_by_name`.
            timeout: seconds to wait before raising (default 300).
            interval: seconds between polls (default 3).

        Returns:
            A shaped run dict (``{task_id, name, status, error_message, ...}``).

        Example::

            run = client.playbooks.wait("<task-id>", timeout=600)
            print(run["status"], run["error_message"])
        """
        task_id = _one_task_id(task_id)
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("wait() requires a non-empty task_id")
        deadline = time.monotonic() + timeout
        # `finished with error` is not terminal on its own -- see the note on
        # _TERMINAL_STATUSES: a run wearing it may still be executing the rest
        # of its branch. But a run can also END in it, and then this loop would
        # poll until the caller's whole timeout expired: measured, a run that
        # completed in 41s cost a 900s wait and reported "did not finish".
        #
        # So it is terminal once it STOPS CHANGING. `modified` advances while
        # the run is still doing work, so a stable stamp across several polls
        # means the run is done and simply wore the error status at the end.
        settled_since: float | None = None
        last_modified: str | None = None
        while True:
            # EVERY row for this task_id, not just the first. A playbook that
            # calls a child (`workflow_reference`) produces one row per child
            # run SHARING the parent's task_id -- a refetch loop was measured
            # emitting twelve. With `limit=1` this returned whichever row
            # happened to sort first, so a child that finished in 28s reported
            # the whole run "finished" while the parent still had five minutes
            # of verify leg left. The caller then read the record before the
            # run had written its verdict and saw a missing comment, which
            # reads as a broken playbook rather than as a premature wait.
            resp = self.log_list(task_id=task_id, limit=_RUN_ROW_LIMIT)
            members = extract_members(resp)
            if members:
                # The parent is the row with no `parent_wf`; it is the run the
                # caller triggered and the one whose shape they expect back.
                parent = next((m for m in members if not m.get("parent_wf")), members[0])
                statuses = [(m.get("status") or "").lower() for m in members]
                # A run is done when NOTHING under it is still going.
                if all(st in _TERMINAL_STATUSES for st in statuses):
                    return _shape_run(parent)
                if all(st in _TERMINAL_STATUSES or st in _SETTLING_STATUSES for st in statuses):
                    # Settle on the NEWEST stamp across the whole tree, so a
                    # quiet parent cannot mask a child still doing work.
                    modified = max(str(m.get("modified") or "") for m in members)
                    now = time.monotonic()
                    if modified != last_modified:
                        last_modified, settled_since = modified, now
                    elif settled_since is not None and now - settled_since >= _SETTLE_SECONDS:
                        return _shape_run(parent)
                else:
                    settled_since = last_modified = None
            if time.monotonic() >= deadline:
                raise TimeoutError(f"playbook run {task_id!r} did not finish within {timeout}s")
            time.sleep(interval)

    def status(self, task_id: str) -> str | None:
        """Return a run's current status by ``task_id``, without blocking.

        The cheap, non-raising counterpart to :meth:`wait`: one
        :meth:`log_list` read keyed by ``task_id`` (what :meth:`trigger`
        returns), returning the lowercased status string -- ``"running"``,
        ``"finished"``, ``"failed"``, ``"error"``, ``"cancelled"``,
        ``"aborted"`` -- or ``None`` if no run has appeared for this ``task_id``
        yet (just triggered, or unknown id). Use it to poll many runs on your
        own cadence, or to read a last-known status after :meth:`wait` times
        out. Compare against :attr:`TERMINAL_STATUSES` to test for completion.

        Args:
            task_id: the ``task_id`` returned by :meth:`trigger` /
                :meth:`trigger_by_name`.

        Returns:
            The current status (lowercased), or ``None`` if the run is not yet
            queryable.

        Example::

            if client.playbooks.status("<task-id>") == "finished":
                print("done")
        """
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("status() requires a non-empty task_id")
        members = extract_members(self.log_list(task_id=task_id, limit=_RUN_ROW_LIMIT))
        if not members:
            return None
        # The parent row, for the same reason :meth:`wait` looks for it: child
        # runs share the parent's task_id and finish before it does.
        parent = next((m for m in members if not m.get("parent_wf")), members[0])
        return (parent.get("status") or "").lower() or None

    def wait_for_run(
        self,
        playbook: str | None = None,
        *,
        playbook_uuid: str | None = None,
        since: str | float | None = None,
        timeout: float = 120,
        poll_interval: float = 3,
    ) -> RunSummary:
        """Poll until the most recent run of a playbook reaches a terminal status.

        Queries :meth:`execution_history` (merged from live + historical tables,
        newest first) and polls until the most recent run *newer than* ``since``
        reaches a terminal state (status in finished/failed/error/cancelled/aborted).

        This is useful for verifying that a triggered playbook has completed --
        more ergonomic than manually tracking ``task_id`` when the playbook's
        definition (by name) is the natural reference.

        Args:
            playbook: the playbook name -- resolved to uuid internally.
            playbook_uuid: the playbook uuid (use instead of ``playbook`` when
                you already have it).
            since: an optional timestamp (ISO string or UNIX float) -- only polls
                runs *newer* than this. Useful when the playbook may have old
                runs already in a terminal state. Default ``None`` (polls the
                absolute newest run, which is often still running).
            timeout: seconds to wait before raising :exc:`TimeoutError`
                (default 120).
            poll_interval: seconds between polls (default 3).

        Returns:
            A shaped run dict (``{task_id, name, status, error_message, modified,
            uuid, pk, source}``) for the completed run.

        Raises:
            TimeoutError: if no terminal run newer than ``since`` is found within
                ``timeout`` seconds.
            ValueError: if the playbook does not exist or is not found.

        Example (illustrative only, requires trigger fixtures):
            >>> result = client.playbooks.trigger("AI Investigation")  # doctest: +SKIP
            >>> task_id = result["task_id"]  # doctest: +SKIP
            >>> run = client.playbooks.wait_for_run(playbook="AI Investigation", timeout=120)  # doctest: +SKIP
            >>> print(f"Run {run['pk']}: {run['status']}")  # doctest: +SKIP
            >>> if run["error_message"]:  # doctest: +SKIP
            ...     print(f"Error: {run['error_message']}")  # doctest: +SKIP
        """
        # Resolve playbook name to uuid if needed
        uuid = playbook_uuid or (self._resolve_uuid(playbook) if playbook else None)
        if not uuid:
            raise ValueError(f"playbook {playbook!r} not found")

        deadline = time.monotonic() + timeout
        while True:
            # Fetch the most recent run(s)
            runs = self.execution_history(playbook_uuid=uuid, limit=1)
            if not runs:
                # No runs found yet; keep polling
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"playbook {playbook or uuid!r} has no runs after {since!r} within {timeout}s")
                time.sleep(poll_interval)
                continue

            run = runs[0]

            # Check if this run is newer than 'since', if given
            if since is not None:
                # Parse since as ISO string or UNIX float
                if isinstance(since, str):
                    # ISO string comparison (modified is ISO)
                    since_str = since
                else:
                    # Convert UNIX float to ISO string for comparison
                    import datetime

                    since_dt = datetime.datetime.fromtimestamp(since, tz=datetime.timezone.utc)
                    since_str = since_dt.isoformat()

                run_modified = run.get("modified", "")
                if run_modified < since_str:
                    # This run is older than 'since'; keep polling for a newer one
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"playbook {playbook or uuid!r} has no runs newer than {since!r} within {timeout}s"
                        )
                    time.sleep(poll_interval)
                    continue

            # Check if this run is in a terminal state
            status = (run.get("status") or "").lower()
            if status in _TERMINAL_STATUSES:
                return run

            # Not terminal yet; keep polling
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"playbook {playbook or uuid!r} run {run.get('pk') or run.get('uuid')!r} "
                    f"did not finish within {timeout}s (currently {status!r})"
                )
            time.sleep(poll_interval)

    def wait_for_task(
        self,
        task_id: str,
        *,
        timeout: float = 120,
        poll_interval: float = 3,
        steps: bool = True,
        detailed: bool = False,
        on_poll: Callable[[WaitProgress], bool | None] | None = None,
        no_run_grace: float | None = 60,
    ) -> RunNode:
        """Poll a known ``task_id`` until its run tree reaches a terminal status.

        Use this when you've already triggered a playbook (via :meth:`trigger`
        or :meth:`trigger_action`) and hold the ``task_id``, but need to do work
        *between* the trigger and the wait -- e.g. patch a record mid-flight to
        unblock an SLA gate. :meth:`run_and_wait` triggers and waits atomically,
        leaving no such window; :meth:`wait_for_run` polls by playbook *name*
        via execution history rather than by ``task_id``. This method is the
        by-``task_id`` primitive both of those build on.

        Args:
            task_id: the trigger's task id (``TriggerResponse.task_ids[0]``).
            timeout: seconds to wait before raising :exc:`TimeoutError`.
            poll_interval: seconds between polls.
            no_run_grace: seconds to wait for a run to appear at all. If no run
                exists for the task after this long, raise
                :exc:`~pyfsr.exceptions.NoRunCreatedError` (a ``TimeoutError``
                subclass) at once instead of polling to ``timeout``. ``None``
                disables the check. The default (60 s) covers a queued start.
            steps: pass through to :meth:`run_tree` -- include per-step snapshots.
            detailed: pass through to :meth:`run_tree` -- recurse child runs and
                surface per-step timing on every node.
            on_poll: optional callback invoked once per poll with a
                :class:`~pyfsr.models.WaitProgress` (the freshly-fetched tree,
                poll count, elapsed seconds, and whether this is the terminal
                poll). Use it to act on the *live* run -- answer a pending
                manual-input gate, patch a field to unblock an SLA timer, log
                progress -- without re-implementing the poll loop. Returning
                ``False`` stops the wait early and returns the current tree.

        Returns:
            The terminal :class:`~pyfsr.models.RunNode` tree (or the current
            tree if ``on_poll`` requested an early stop).

        Raises:
            TimeoutError: if the run doesn't finish within ``timeout`` seconds.

        Note:
            A run that ENDS in ``finished with error`` (not every run that
            reports it is still executing -- see ``_TERMINAL_STATUSES``)
            settles: with ``steps=True`` the wait returns once the tree's
            visible content -- the run's status, each child's status, and
            (with the step snapshots that flag carries) every root step's
            (name, status) -- holds still for ``_SETTLE_SECONDS``. A child's
            *internal* step flips are hashed only with ``detailed=True`` as
            well; without it a child's own status flip is the stillness
            signal, the same one ``wait()`` reads off the run row's
            ``modified`` stamp. Without ``steps=True`` the settling signal
            is not observable and the wait polls to the timeout, status quo.
            Without the settle, a degradation-wrapped run that completes in
            seconds burns the caller's whole timeout and raises with
            "currently 'finished with error'" (live-measured on 8.0.1:
            900s spent on a run that ended in 13s).

        Example::

            >>> resp = client.playbooks.trigger_action(route, module="alerts", record_uuid=uuid)  # doctest: +SKIP
            >>> tree = client.playbooks.wait_for_task(resp.task_ids[0], detailed=True)  # doctest: +SKIP
            >>> tree.status  # doctest: +SKIP
            'finished'

        Drive approval gates while the run executes::

            >>> def drive(p):  # doctest: +SKIP
            ...     gate = pending_gate_for_run(client, p.tree.pk)
            ...     if gate:
            ...         client.manual_input.answer(input_id=gate, option=0)
            >>> tree = client.playbooks.wait_for_task(task_id, on_poll=drive)  # doctest: +SKIP
        """
        task_id = _one_task_id(task_id)
        deadline = time.monotonic() + timeout
        started = time.monotonic()
        poll_count = 0
        settled_since: float | None = None
        last_fingerprint: tuple | None = None
        # The task_id -> pk lookup is done once (it cost a log query on every
        # poll), and a plain running poll reads the run alone: the child-run
        # listing is fetched only when something uses it -- detailed=True, an
        # on_poll callback, the settle fingerprint, and the tree returned.
        pk: str | None = None
        light = on_poll is None and not detailed

        def _tree(full: bool) -> RunNode:
            node = self.run_tree(pk or task_id, steps=steps, detailed=detailed, depth=3 if full else 0)
            if node.task_id is None:
                node.task_id = task_id
            return node

        no_run_since: float | None = None
        while True:
            # run_tree resolves the task id itself; once a run exists its pk is kept,
            # so later polls skip the task_id -> pk lookup.
            tree = _tree(full=not light)
            if pk is None and tree.pk is not None:
                pk = str(tree.pk)
            poll_count += 1
            if light and pk and tree.status in (_TERMINAL_STATUSES | _SETTLING_STATUSES):
                tree = _tree(full=True)
            if tree.pk is None:
                # No run record exists for this task yet. Give it the grace period
                # to appear, then stop: a trigger that never creates a run is dead.
                now = time.monotonic()
                if no_run_since is None:
                    no_run_since = now
                if no_run_grace is not None and now - no_run_since >= no_run_grace:
                    raise NoRunCreatedError(task_id, no_run_grace)
            else:
                no_run_since = None
            is_terminal = tree.status in _TERMINAL_STATUSES
            if not is_terminal and tree.status in _SETTLING_STATUSES and steps:
                # A run can also END wearing 'finished with error' (the
                # _TERMINAL_STATUSES note records the pass-through case; it
                # is not the only one) and then polling to the caller's
                # whole timeout is pure waste. RunNode has no modified stamp
                # to reuse wait()'s settle, so settle on the tree's own
                # content: terminal once every visible status holds still
                # for _SETTLE_SECONDS. A run genuinely still executing keeps
                # flipping something -- later steps finish (8.0.0-measured),
                # children change status -- so the fingerprint keeps moving
                # and the wait does not return mid-flight. Root step
                # snapshots (``steps=True``) hash every step the root owns;
                # a child's *internal* step flips are only hashed with
                # ``detailed=True``, but a child's own status flip is always
                # hashed, which is the stillness signal ``wait()``'s
                # run-row ``modified`` stamp would see anyway.
                fingerprint = _run_tree_fingerprint(tree)
                now = time.monotonic()
                if fingerprint != last_fingerprint:
                    last_fingerprint, settled_since = fingerprint, now
                elif settled_since is not None and now - settled_since >= _SETTLE_SECONDS:
                    is_terminal = True
            if on_poll is not None:
                verdict = on_poll(
                    WaitProgress(
                        tree=tree,
                        poll_count=poll_count,
                        elapsed_s=time.monotonic() - started,
                        is_terminal=is_terminal,
                    )
                )
                if verdict is False:
                    return tree
            if is_terminal:
                return tree
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"playbook run {task_id!r} did not finish within {timeout}s (currently {tree.status!r})"
                )
            time.sleep(poll_interval)

    def _pending_in_run_tree(self, task_id: str) -> list[Any]:
        """Pending manual inputs of the triggered run and of every child run it started.

        A ``workflow_reference`` child shares its parent's ``task_id`` and has no
        ``task_id`` of its own, so its prompts are listed by pk (``run_tree``).
        Walking the whole tree means a parent that is itself paused on a prompt
        nobody listed no longer hides a child's prompt.
        """
        pending = list(self.client.manual_input.pending_for_run(task_id) or [])
        try:
            tree = self.run_tree(task_id, depth=_ANSWER_TREE_DEPTH)
        except Exception:  # noqa: BLE001 - no tree yet: the root listing still answers
            return pending
        stack = list(tree.children)
        while stack:
            node = stack.pop()
            if node.pk:
                pending.extend(self.client.manual_input.pending_for_pk(node.pk) or [])
            stack.extend(node.children)
        return pending

    def _make_auto_answer(
        self,
        task_id: str,
        answers: dict[str, Any],
        log: list[str] | None = None,
    ) -> Callable[[WaitProgress], bool | None]:
        """Build an ``on_poll`` callback that auto-answers manual_input gates.

        Each pending prompt in the run tree (the triggered run and its child
        runs) is matched against ``answers``: first by exact title (the step's
        ``title:``), then by exact input variable name, then by a key written as
        ``"re:<pattern>"``, which matches the title with :func:`re.search`. The
        first ``re:`` key that matches wins, in dict order. A matched prompt is
        answered through :meth:`~pyfsr.api.manual_input.ManualInputAPI.answer`
        and logged to stderr (and its matched key appended to ``log`` when one is
        given). A prompt is answered once; an answer that raises is
        retried on later polls up to ``_ANSWER_ATTEMPTS`` times, then re-raised.
        """
        import sys

        answered: set[int | str] = set()
        attempts: dict[int | str, int] = {}

        def _on_poll(p: WaitProgress) -> bool | None:
            for mi in self._pending_in_run_tree(task_id):
                mi_id = mi.id if hasattr(mi, "id") else mi.get("id")
                if mi_id is None or mi_id in answered:
                    continue
                # Title lives in input.schema_.title (the step's `title:` field),
                # not on the ManualInput itself (mi.title is often None from
                # pending_for_run).
                title: str | None = None
                input_vars: list[Any] = []
                if hasattr(mi, "input") and mi.input:
                    schema = getattr(mi.input, "schema_", None)
                    if schema:
                        title = getattr(schema, "title", None)
                        iv = getattr(schema, "inputVariables", None)
                        if iv:
                            input_vars = iv
                # A summary row (pending_for_run) can carry the rendered title but no schema, and a
                # title written with {{ ... }} shows rendered on the prompt: try every spelling.
                titles = [t for t in (title, getattr(mi, "title", None)) if t]
                matched_key, value = None, None
                for candidate in titles or [None]:
                    var_names = [
                        (getattr(var, "name", None) if not isinstance(var, dict) else var.get("name"))
                        for var in input_vars
                    ]
                    matched_key, value = match_answer(answers, candidate, var_names)
                    if matched_key is not None:
                        break
                if matched_key is None and not input_vars:
                    try:  # the full row has the schema (title and input variable names)
                        full = self.client.manual_input.retrieve(mi_id)
                        schema = getattr(getattr(full, "input", None), "schema_", None)
                        extra = [getattr(schema, "title", None)] + [
                            getattr(v, "name", None) if not isinstance(v, dict) else v.get("name")
                            for v in (getattr(schema, "inputVariables", None) or [])
                        ]
                        names = [x for x in extra[1:] if x]
                        for candidate in [t for t in (extra[0], getattr(full, "title", None)) if t] or [None]:
                            matched_key, value = match_answer(answers, candidate, names)
                            if matched_key is not None:
                                break
                    except Exception:  # noqa: BLE001 - an unreadable row just stays unanswered this poll
                        pass
                if matched_key is None:
                    continue
                print(
                    f"  [auto-answer] {matched_key!r} -> {value!r} (input_id={mi_id})",
                    file=sys.stderr,
                )
                try:
                    if isinstance(value, dict) and ("option" in value or "inputs" in value):
                        # {"option": <button>, "inputs": {...}}: a button plus field values
                        self.client.manual_input.answer(
                            input_id=mi_id, option=value.get("option", 0), inputs=value.get("inputs")
                        )
                    else:
                        self.client.manual_input.answer(value, input_id=mi_id)
                except Exception:
                    attempts[mi_id] = attempts.get(mi_id, 0) + 1
                    if attempts[mi_id] >= _ANSWER_ATTEMPTS:
                        raise
                    continue
                answered.add(mi_id)
                if log is not None:
                    log.append(matched_key)
            return None

        return _on_poll

    def run_and_wait(
        self,
        playbook: str | None = None,
        *,
        playbook_uuid: str | None = None,
        collection: str | None = None,
        record_uuid: str | None = None,
        module: str | None = None,
        route_uuid: str | None = None,
        inputs: dict[str, Any] | None = None,
        env: dict[str, Any] | None = None,
        answers: dict[str, Any] | None = None,
        timeout: float = 120,
        poll_interval: float = 3,
        step_detail: bool = True,
        collect_children: bool = True,
        no_run_grace: float | None = 60,
    ) -> RunResult:
        """Trigger a playbook and poll until it reaches a terminal status.

        The all-in-one convenience for the most common test pattern:
        trigger -> wait -> inspect. Returns a :class:`~pyfsr.models.RunResult`
        with the run's status, per-step outcomes (with timing), failure details,
        and child runs -- everything you need to debug a playbook in one call.

        Picks the trigger route automatically:
          - If ``route_uuid`` is given, uses :meth:`trigger_action` (record-action).
          - If ``record_uuid`` + ``module`` are given but no ``route_uuid``,
            resolves the playbook's trigger route automatically.
          - Otherwise, uses :meth:`trigger` (manual-execute / ``notrigger``).

        When ``answers`` is provided, any ``manual_input`` or approval gate
        that pauses the run is **auto-answered** during polling -- no need for a
        separate :meth:`~pyfsr.api.manual_input.ManualInputAPI.answer` call. The
        dict keys match by the prompt's **title** (the step's ``title:`` field)
        or by **input variable name** (e.g. ``"my_number"``); the value is the
        answer to submit. For a prompt with only buttons (an approval, or a
        message with buttons), pass the button label or index as the value (e.g.
        ``"Approve"`` or ``0``). To press a specific button *and* fill fields,
        pass ``{"option": "Submit", "inputs": {"reason": "ok"}}``::

            result = client.playbooks.run_and_wait(
                "Validate Six Digit Number",
                answers={"Enter a six digit number": 654321},
            )
            # or by variable name:
            result = client.playbooks.run_and_wait(
                "Validate Six Digit Number",
                answers={"my_number": 654321},
            )

        Args:
            playbook: the playbook name -- resolved to uuid if needed.
                When ``collection`` is also given, the lookup is scoped to
                that collection (by name, not uuid).
            playbook_uuid: the playbook uuid (use instead of ``playbook``).
            collection: the collection's display name -- used to scope the
                playbook name lookup. Optional but recommended when the
                playbook name might exist in multiple collections.
            record_uuid: for record-action triggers, the record to run against.
            module: for record-action triggers, the module name (e.g. ``"alerts"``).
            route_uuid: the trigger step's route uuid (for record-action).
                When omitted but ``record_uuid`` + ``module`` are given, the
                route is resolved from the playbook definition automatically.
            inputs: manual-input parameters (merged into trigger body).
                **Caveat (live-verified, see :meth:`trigger`):** these land in
                the run env as top-level ``vars.inputs`` -- a playbook reading
                ``vars.input.params.<name>`` (its trigger's declared
                ``inputVariables``) will NOT see them. For that, use ``env=``.
            env: trigger values sent as **top-level** body keys. This is what
                populates ``vars.input.params.<name>`` for a playbook whose
                start step declares ``inputVariables`` -- the same shape the
                UI Execute dialog produces.
            answers: auto-answer manual_input/approval gates during polling.
                Keys match the prompt's title (the step's ``title:``) or the
                input variable name; values are the answers to submit.
            timeout: seconds to wait before raising :exc:`TimeoutError`.
            no_run_grace: seconds to wait for a run to appear before raising
                :exc:`~pyfsr.exceptions.NoRunCreatedError` (see :meth:`wait_for_task`).
            poll_interval: seconds between polls.
            step_detail: when ``True`` (default), include per-step status +
                timing in the result.
            collect_children: when ``True`` (default), walk child runs and
                include their step outcomes too.

        Returns:
            A :class:`~pyfsr.models.RunResult` with ``status``, ``task_id``,
            ``pk``, ``steps`` (list of :class:`~pyfsr.models.RunStepSnapshot`
            with timing), ``failure`` (the :class:`~pyfsr.models.RunFailure` or
            ``None``), and ``children`` (list of child
            :class:`~pyfsr.models.RunResult` for sub-playbook runs).

        Raises:
            TimeoutError: if the run doesn't finish within ``timeout`` seconds.
            ValueError: if the playbook can't be resolved or the trigger
                parameters are invalid.

        Example::

            >>> result = client.playbooks.run_and_wait("My Playbook", timeout=60)  # doctest: +SKIP
            >>> result.status  # doctest: +SKIP
            'finished'
            >>> [s for s in result.steps if s.is_slow]  # doctest: +SKIP
            []
        """
        # Resolve playbook uuid if needed
        if not playbook_uuid and playbook:
            if collection:
                pb = self.resolve(playbook, collection=collection)
                if pb:
                    playbook_uuid = pb.get("uuid")
            else:
                playbook_uuid = self._resolve_uuid(playbook)
        if not playbook_uuid and not route_uuid:
            raise ValueError("run_and_wait() requires a playbook name/uuid or route_uuid")

        # Auto-resolve route from the playbook definition if needed
        if record_uuid and module and not route_uuid and playbook_uuid:
            d = self.get_definition(playbook_uuid, relationships=True)
            for s in d.get("steps") or []:
                r = (s.get("arguments") or {}).get("route")
                if r:
                    route_uuid = r
                    break

        # --- trigger ---
        if route_uuid:
            if not module or not record_uuid:
                raise ValueError("record-action trigger requires module + record_uuid")
            if inputs:
                # The action route has no `inputs` envelope: they used to be dropped
                # here without a word, and the run started with every input blank.
                raise ValueError(
                    "inputs= is not delivered on a record-action trigger; pass the "
                    "trigger's input values as env= (they land in vars.input.params)"
                )
            resp = self.trigger_action(
                route_uuid,
                module=module,
                record_uuid=record_uuid,
                playbook_uuid=playbook_uuid,
                env=env,
            )
        else:
            resp = self.trigger(playbook_uuid, inputs=inputs, env=env)
        resp = TriggerResponse(**resp) if isinstance(resp, dict) else resp
        if not resp.task_ids:
            raise ValueError("trigger returned no task_id")
        task_id = resp.task_ids[0]

        # --- poll to terminal ---
        answered_keys: list[str] = []
        if answers:
            tree = self.wait_for_task(
                task_id,
                timeout=timeout,
                poll_interval=poll_interval,
                steps=step_detail,
                on_poll=self._make_auto_answer(task_id, answers, answered_keys),
                no_run_grace=no_run_grace,
            )
        else:
            tree = self.wait_for_task(
                task_id,
                timeout=timeout,
                poll_interval=poll_interval,
                steps=step_detail,
                no_run_grace=no_run_grace,
            )

        # --- build result ---
        steps = tree.steps if step_detail else []
        if step_detail and not steps:
            # Root may not have steps; fetch via run_env
            try:
                env = self.run_env(task_id)
                steps = [
                    RunStepSnapshot(
                        name=name,
                        status=s.status,
                        result_preview=_trim_result_preview(s.result),
                        start_time=s.start_time,
                        end_time=s.end_time,
                        duration_ms=s.duration_ms,
                    )
                    for name, s in env.steps.items()
                ]
            except Exception:  # noqa: BLE001
                pass

        failure = None
        if tree.status != "finished":
            try:
                failure = self.why_failed(tree.pk or task_id)
            except Exception:  # noqa: BLE001
                pass

        children: list[RunResult] = []
        if collect_children and tree.children:
            for ch in tree.children:
                child_steps: list[RunStepSnapshot] = []
                if step_detail and ch.pk:
                    child_steps = self.step_timeline(ch.pk)
                child_failure = None
                if ch.status and ch.status != "finished":
                    try:
                        child_failure = self.why_failed(ch.pk)
                    except Exception:  # noqa: BLE001
                        pass
                children.append(
                    RunResult(
                        status=ch.status,
                        task_id=ch.task_id,
                        pk=ch.pk,
                        name=ch.name,
                        steps=child_steps,
                        failure=child_failure,
                        children=[],
                    )
                )

        return RunResult(
            status=tree.status,
            task_id=task_id,
            pk=tree.pk,
            name=tree.name,
            steps=steps,
            failure=failure,
            children=children,
            answered=answered_keys,
        )

    # ---------------------------------------------------------------- resume
    def resume(
        self,
        run_pk: str,
        *,
        manual_input_id: int,
        input: Any = None,
        step_iri: str | None = None,
        step_id: str | None = None,
        approved: bool | None = None,
        user: str | None = None,
    ) -> ManualInputResume:
        """Resume a run waiting on manual input / approval.

        POSTs to ``/api/wf/api/workflows/<pk>/wfinput_resume/``. ``input`` is the
        manual-input value payload; ``approved`` (when set) drives an approval
        step. The other args identify which waiting step to resume.

        ``user`` is the ``/api/3/people`` IRI the submission is attributed to.
        On 8.0.0 the route 500s when the body carries no ``user`` (live-verified
        on 8.0.0-6034), so ``None`` (default) resolves one automatically --
        preferring an admin, else the first people record. Pass an explicit IRI
        to attribute the action to a specific account.

        Returns a typed :class:`~pyfsr.models.ManualInputResume`
        (``task_id`` + ``message``; dict-compatible).

        Example:
            >>> client = demo_client()
            >>> result = client.playbooks.resume("2", manual_input_id=2, step_id="200")
            >>> result["task_id"]
            'b0afba58-9dbe-44dd-a6e6-7227e33990dc'
            >>> result["message"]
            'Awaiting Playbook resumed successfully.'
        """
        if not isinstance(run_pk, str) or not run_pk.strip():
            raise ValueError("resume() requires a non-empty run pk")
        if user is None:
            user = _resolve_user_iri(self.client)
        req = _build(
            ResumeRequest,
            "resume",
            input=input,
            step_iri=step_iri,
            step_id=step_id,
            manual_input_id=manual_input_id,
            approved=approved,
            user=user,
        )
        resp = self.client.post(
            f"/api/wf/api/workflows/{run_pk.strip()}/wfinput_resume/?format=json",
            data=req.to_body(),
        )
        assert isinstance(resp, dict)
        return ManualInputResume(**resp)

    # ------------------------------------------------------- run control verbs
    def start(self, run_pk: str) -> TriggerResponse:
        """Re-queue an existing playbook run (``POST .../workflows/<run pk>/start/``).

        ``<run pk>`` is the **numeric pk of an existing run row** (the trailing
        segment of the run's ``@id`` -- a uuid or a definition id answers 404,
        live-verified on 8.0.0). The engine re-queues that same run row and
        answers ``{"task_id": <fresh task uuid>, "url": <wf URL of the run>}``
        (live-verified; the ``url`` points back at the same run pk). To start a
        **new** run of a playbook, use :meth:`trigger` / :meth:`trigger_by_name`
        instead -- those are the manual-fire routes the UI uses.

        Returns a typed :class:`~pyfsr.models.TriggerResponse`; track the
        re-queued run with :meth:`wait` on ``resp.task_id``.

        Example:
            >>> client = demo_client()
            >>> result = client.playbooks.start("1")
            >>> result["task_id"]
            'b0afba58-9dbe-44dd-a6e6-7227e33990dc'
            >>> result["url"].endswith("/wf/api/workflows/1/")
            True
        """
        resp = self.client.post(f"/api/wf/api/workflows/{_pk(run_pk)}/start/", data={})
        assert isinstance(resp, dict)
        return TriggerResponse(**resp)

    def retry(self, run_pk: str) -> RetryResult:
        """Retry a failed run from its failed step (``GET .../workflows/{pk}/retry/``).

        The verb is a **GET** on 8.0.0 -- the API guide documents POST, but that
        answers 405 ``Method "POST" not allowed.`` (live-verified on
        8.0.0-6034). The response is a queue acknowledgement carrying a fresh
        ``task_id`` for the retried run, as a typed
        :class:`~pyfsr.models.RetryResult` (``task_id`` + ``result``;
        dict-compatible):

        Example:
            >>> client = demo_client()
            >>> result = client.playbooks.retry("3")
            >>> result["task_id"]
            'b0afba58-9dbe-44dd-a6e6-7227e33990dc'
            >>> result["result"]
            'workflow retry queued'
        """
        resp = self.client.get(f"/api/wf/api/workflows/{_pk(run_pk)}/retry/")
        assert isinstance(resp, dict)
        return RetryResult(**resp)

    def approval(
        self,
        run_pk: str,
        *,
        decision: str = "approve",
        comment: str | None = None,
        user: str | None = None,
    ) -> ManualInputResume:
        """Drive an approval / manual-input gate on a paused run to a decision.

        Resolves the run's pending manual-wf-input (the modern, resumable
        approval gate -- a ``manual_input`` step, optionally with
        ``is_approval: true``), picks the response option matching ``decision``,
        and resumes via ``wfinput_resume`` -- the canonical resume path the
        FortiSOAR UI uses (per ``app.unmin.js`` + ``data/MANUAL_INPUT.md``).

        ``decision`` maps to a response option: ``"approve"`` (default) selects
        the primary option; ``"reject"`` selects the first non-primary option;
        any other string is matched against an option label case-insensitively.

        **Legacy ``type: approval`` (ApprovalManualInput) is NOT resumable here.**
        That step creates an ``approvals``-module record but NO
        ``manual-wf-input``, so ``wfinput_resume`` has no ``manual_input_id`` to
        target (the old ``POST .../approval/`` endpoint only *lists* approvals,
        it does not resume them). Author the gate as a ``manual_input`` step
        (optionally ``is_approval: true``) instead. This raises :class:`ValueError`
        with that guidance when the run has no pending manual-wf-input.

        Args:
            run_pk: the paused run's primary key (the trailing segment of its
                ``@id`` -- what :meth:`get_execution` takes).
            decision: ``"approve"`` (default), ``"reject"``, or an option label.
            comment: advisory note (not currently sent on the wire for the modern
                resume; reserved for approval-audit use).
            user: submitting user IRI (``/api/3/people/<uuid>``); auto-resolved
                to an admin when omitted.

        Returns:
            The :class:`~pyfsr.models.ManualInputResume` ack (``task_id`` +
            ``message``); the resume is asynchronous.

        Raises:
            ValueError: the run has no pending manual-wf-input (it already
                finished, or it is paused on a legacy ``type: approval`` step).
            LookupError: ``decision`` does not match any response option.

        Example:
            >>> client = demo_client()  # doctest: +SKIP
            >>> result = client.playbooks.approval("2", decision="Approve")  # doctest: +SKIP
            >>> result["task_id"]  # doctest: +SKIP
            'b0afba58-9dbe-44dd-a6e6-7227e33990dc'
            >>> result.message  # doctest: +SKIP
            'Awaiting Playbook resumed successfully.'

        .. note::
            Approval is a complex multi-call flow. The doctest is skipped
            pending a complete hydra response fixture for the people endpoint.
        """
        mi_api = self.client.manual_input
        resp = self.client.get(
            "/api/wf/api/manual-wf-input/",
            params={"workflow": _pk(run_pk), "format": "json", "ordering": "-id"},
        )
        rows = extract_members(resp)
        if not rows:
            raise ValueError(
                f"run {run_pk!r} has no pending manual-input/approval to resume. If it "
                f"is paused on a legacy `type: approval` step, that step is NOT "
                f"programmatically resumable (it creates an approvals-module record, "
                f"not a manual-wf-input). Author the gate as a `manual_input` step "
                f"(optionally `is_approval: true`) instead."
            )
        input_id = int(rows[0]["id"])
        user_iri = user or mi_api._resolve_user_iri()
        full = mi_api.retrieve(input_id, owners=user_iri)
        if not isinstance(full, ManualInput):
            raise TypeError(f"expected ManualInput from retrieve(), got {type(full).__name__}")
        options = (full.response_mapping.options if full.response_mapping else None) or []
        opt = _pick_approval_option(options, decision)
        assert full.workflow is not None  # retrieve always populates the numeric run id
        assert full.step_id is not None
        return mi_api.resume(
            full.workflow,
            step_iri=opt["step_iri"],
            step_id=full.step_id,
            manual_input_id=input_id,
            user=user_iri,
            input={},
        )

    def count(self, *, logs: str = "all") -> RunCount:
        """Total run count (``GET .../workflows/count/``).

        ``logs`` is ``"all"`` (recent + historical, default), ``"recent"``, or
        ``"historical"``. The trailing slash matters (the slashless path 403s).
        Returns a typed :class:`~pyfsr.models.RunCount` (a single ``count``
        key; ``resp["count"]`` and ``resp.count`` both work).

        Example:
            >>> client = demo_client()
            >>> client.playbooks.count()["count"]
            42
        """
        resp = self.client.get("/api/wf/api/workflows/count/", params={"logs": logs})
        assert isinstance(resp, dict)
        return RunCount(**resp)

    def log_list(
        self,
        *,
        task_id: str | None = None,
        status: str | None = None,
        limit: int = 30,
        **filters: Any,
    ) -> HydraCollection[RunSummary]:
        """Status lookup for executing playbooks (``POST .../workflows/log_list/``).

        Primarily keyed by ``task_id`` (what :meth:`trigger`/:meth:`trigger_by_name`
        return). Other query filters (``status``, ``template_iri``, ``records``,
        ``created_after``, ``tags_include``, …) pass through verbatim as
        ``filters``; ``limit`` caps the page.

        Returns a typed :class:`~pyfsr.models.HydraCollection` of
        :class:`~pyfsr.models.RunSummary` rows (``page.members`` /
        ``page["hydra:member"]``); rows are shaped like the rest of the run
        surface (``pk`` from ``@id``, plus every wire field as an extra).

        Example:
            >>> client = demo_client()
            >>> page = client.playbooks.log_list(limit=1)
            >>> page.members[0]["status"]
            'finished'
        """
        params: dict[str, Any] = {"limit": limit, **filters}
        if task_id is not None:
            params["task_id"] = task_id
        if status is not None:
            params["status"] = status
        resp = self.client.post("/api/wf/api/workflows/log_list/", data={}, params=params)
        assert isinstance(resp, dict)
        page = HydraCollection[RunSummary].model_validate(resp)
        page.members = [_shape_run(m) for m in (resp.get("hydra:member") or [])]
        return page

    def query_logs(
        self,
        *,
        filters: builtins.list[dict[str, Any]] | None = None,
        logic: str = "AND",
        limit: int | None = None,
        sort: builtins.list[dict[str, Any]] | None = None,
        aggregates: builtins.list[dict[str, Any]] | None = None,
        logs: str = "all",
    ) -> HydraCollection[RunSummary]:
        """Query the playbook log store by body filter (``POST .../query/workflow_logs/``).

        ``filters`` is a list of filter dicts combined by ``logic`` (``"AND"``/
        ``"OR"``); ``sort``/``aggregates`` follow the engine's query shape. ``logs``
        restricts the source (``"all"``/``"recent"``/``"historical"``).

        Returns a typed :class:`~pyfsr.models.HydraCollection` of
        :class:`~pyfsr.models.RunSummary` rows. Log-store rows are richer than
        :meth:`log_list` rows -- they carry ``result``/``env`` and a nested
        ``metadata`` block with the definition's steps/routes (all preserved as
        extras); the numeric id in a row's ``@id`` is the run pk
        (``get_execution`` accepts it, live-verified).

        Example:
            >>> client = demo_client()
            >>> page = client.playbooks.query_logs()
            >>> page.members[0].get("status")
            'finished'
        """
        body: dict[str, Any] = {"logic": logic}
        if filters is not None:
            body["filters"] = filters
        if sort is not None:
            body["sort"] = sort
        if aggregates is not None:
            body["aggregates"] = aggregates
        if limit is not None:
            body["limit"] = limit
        resp = self.client.post("/api/wf/api/query/workflow_logs/", data=body, params={"logs": logs})
        assert isinstance(resp, dict)
        page = HydraCollection[RunSummary].model_validate(resp)
        page.members = [_shape_run(m) for m in (resp.get("hydra:member") or [])]
        return page

    # ----------------------------------------------------------- manual inputs
    def manual_inputs(self) -> builtins.list[ManualInput]:
        """List runs awaiting manual input (``POST .../manual-wf-input/list_wfinput/``).

        .. deprecated::
            Use :meth:`client.manual_input.list <pyfsr.api.manual_input.ManualInputAPI.list>`
            -- the same endpoint, but filterable (``is_approval=``), paginated,
            and assignment-scoped. This form is retained as a thin delegate.

        Each entry carries ``id`` (the ``manual_input_id`` for :meth:`resume`) and
        ``step_id``. Buttons/options are omitted here -- fetch them per-record with
        :meth:`retrieve_manual_input`. (POST-only; GET 405s.)

        Example::

            for item in client.playbooks.manual_inputs():  # deprecated: client.manual_input.list() is typed
                print(item["id"], item["step_id"])
        """
        warnings.warn(
            "playbooks.manual_inputs() is deprecated; use client.manual_input.list("
            "assigned_to='all') -- same endpoint, typed and filterable.",
            DeprecationWarning,
            stacklevel=2,
        )
        # assigned_to='all' preserves the old behaviour exactly: this method posted a
        # bare `{}` body, and the server treats a missing `assigned_to` as 'all' (live-
        # verified: {} and 'all' both returned the full queue; 'me' returned none).
        return self.client.manual_input.list(assigned_to="all")

    def retrieve_manual_input(self, pk: str) -> ManualInput:
        """Fetch one manual-input record with its buttons/options.

        .. deprecated::
            Use :meth:`client.manual_input.retrieve <pyfsr.api.manual_input.ManualInputAPI.retrieve>`
            -- the same endpoint, able to scope the retrieve with
            ``owners=``. This form is retained as a thin delegate.

        ``POST .../manual-wf-input/{pk}/retrieve_wfinput/``. Returns the full
        record including ``response_mapping.options[]`` (each option's label and
        ``step_iri``) -- which :meth:`manual_inputs` omits, so you need this to know
        what to send when resuming via :meth:`resume`.

        Example::

            item = client.playbooks.retrieve_manual_input("<manual-input-pk>")
            print(item["response_mapping"]["options"])  # labels to send to resume()
        """
        warnings.warn(
            "playbooks.retrieve_manual_input() is deprecated; use "
            "client.manual_input.retrieve() -- same endpoint, typed.",
            DeprecationWarning,
            stacklevel=2,
        )
        # Live-verified payload-identical to the old bare-`{}` POST.
        return self.client.manual_input.retrieve(_pk(pk))

    def update_manual_input(self, pk: str, **fields: Any) -> ManualInput:
        """Update a manual-input record (``PUT .../manual-wf-input/{pk}/``).

        .. warning::
            This updates the record but does **not** advance an ``awaiting`` run.
            To actually resume, use :meth:`resume`.

        .. warning::
            The route is a **full-record replace** (DRF PUT semantics): a
            partial field dict is rejected with ``{"workflow": ["This field
            is required."]}`` (live-verified on 8.0.0). Pass the complete
            record -- e.g. from
            :meth:`client.manual_input.retrieve
            <pyfsr.api.manual_input.ManualInputAPI.retrieve>` -- with the keys
            to change merged in, and **drop ``assignment_type``**: its write
            serializer's choices do not include the ``"none"`` value records
            read back with (live-verified). ``format=json`` is sent for you.

        Returns the updated record as a typed :class:`~pyfsr.models.ManualInput`.

        Example::

            rec = client.manual_input.retrieve("<manual-input-pk>")
            body = rec.to_dict()
            body.pop("id"); body.pop("assignment_type")
            body["<field>"] = "<new value>"
            client.playbooks.update_manual_input("<manual-input-pk>", **body)
            # the run stays awaiting. Call resume() to continue it.
        """
        resp = self.client.put(f"/api/wf/api/manual-wf-input/{_pk(pk)}/", data=fields, params={"format": "json"})
        assert isinstance(resp, dict)
        return ManualInput(**resp)

    # --------------------------------------------------------- named triggers
    def trigger_by_name(
        self,
        name: str,
        *,
        body: dict[str, Any] | None = None,
        deferred: bool = False,
        request_timeout: float | None = None,
    ) -> TriggerResponse:
        """Fire a playbook by its trigger's endpoint name.

        ``POST /api/triggers/1/{name}`` (or ``/api/triggers/1/deferred/{name}``
        when ``deferred=True``, which always 202s and runs on a worker -- but
        on 8.0.0 that route 404s for every name, live-verified; the error says so). This is
        the named-webhook trigger route -- distinct from :meth:`trigger`, which
        uses the manual-execute (``notrigger``) route by playbook uuid.

        Always returns a :class:`~pyfsr.models.TriggerResponse`. A server error
        status (a missing route, a 400, a 5xx) does not raise here: it comes back
        with :attr:`~pyfsr.models.TriggerResponse.ok` ``False``, and
        :meth:`~pyfsr.models.TriggerResponse.raise_for_status` raises the error.
        Authentication and permission errors (401/403) and transport failures
        (connection, timeout) still raise from this call.

        ``request_timeout`` bounds the POST itself (default ``None`` = the client's
        configured timeout) -- set it to fail fast on a stalled submit.

        Example::

            trig = client.playbooks.trigger_by_name("my-hook", body={"a": 1})
            trig.raise_for_status()       # raises if the route answered an error status
            run_id = trig.task_id

            # Probe without raising on a 4xx, e.g. a route that may not exist:
            probe = client.playbooks.trigger_by_name("maybe-missing")
            if not probe.ok:
                print("route unavailable")
        """
        if not isinstance(name, str) or not name.strip():
            raise ValueError("trigger_by_name() requires a non-empty name")
        prefix = "/api/triggers/1/deferred/" if deferred else "/api/triggers/1/"
        post_kwargs: dict[str, Any] = {} if request_timeout is None else {"timeout": request_timeout}
        try:
            resp = self.client.post(f"{prefix}{name.strip('/ ')}", data=body or {}, **post_kwargs)
        except (AuthenticationError, PermissionError):
            raise
        except FortiSOARException as exc:
            if deferred and isinstance(exc, ResourceNotFoundError):
                exc = ResourceNotFoundError(
                    f"{prefix}{name} not found. On 8.0.0 the deferred route 404s for every endpoint name "
                    "(before authentication); call trigger_by_name(name) without deferred=True.",
                    exc.response,
                )
            return TriggerResponse._from_failure(exc)
        return TriggerResponse(**resp)

    def trigger_action(
        self,
        route_uuid: str,
        *,
        module: str,
        record_uuid: str | None = None,
        record_uuids: list[str] | None = None,
        playbook_uuid: str | None = None,
        env: dict[str, Any] | None = None,
        request_timeout: float | None = None,
    ) -> TriggerResponse:
        """Fire a record-context action trigger (``POST /api/triggers/1/action/{route_uuid}``).

        This is the route FortiSOAR uses for playbooks with a *record-action*
        (``cybersponse.action``) trigger step -- distinct from :meth:`trigger`, which
        uses the manual-execute (``notrigger``) route. The ``route_uuid`` is the
        trigger step's ``route`` field on the playbook definition; retrieve it via
        ``client.playbooks.get_definition(uuid, relationships=True)`` and look under
        ``triggerStep.arguments.route``.

        Args:
            route_uuid: the trigger step's route uuid.
            module: the module name (e.g. ``"alerts"``).
            record_uuid: uuid of the record to run against.
            record_uuids: instead of ``record_uuid``, several records at once: the grid's
                bulk *Execute* on selected rows (``singleRecordExecution: false``). Pass
                exactly one of the two. A playbook meant for that (``run_mode: once_for_all``)
                sees every record in ``vars.input.records``.
            playbook_uuid: added to the body as ``__uuid`` (the playbook being
                triggered). Live-verified on 8.0.1: the route REFUSES a body
                without it -- ``Workflow UUID Not Found In Request`` -- so pass
                it whenever the trigger's playbook is known.
            env: extra keys merged into the POST body verbatim. They do NOT
                populate ``vars.request`` (live-verified on 8.0.1: an
                ``env_setup`` key sent on this route left a wizard-style
                playbook's ``{{ vars.request.env_setup }}`` condition false), so
                branches driven by the UI's own envelopes -- the Data Ingestion
                Wizard's mapping-preview conditions -- cannot be entered from
                this route.

        Returns:
            The trigger response. Live-verified -- **this route answers**
            ``{"task_ids": [...]}`` -- plural, a list -- where :meth:`trigger`'s
            ``notrigger`` route answers a scalar ``{"task_id": ...}``.
            :class:`~pyfsr.models.TriggerResponse` folds the plural key into
            ``task_id``, so :attr:`~pyfsr.models.TriggerResponse.task_ids` is the
            uniform accessor across both routes.

        Example:
            >>> client = demo_client()
            >>> route = "2b6a1e8e-6f0a-4c6b-9e29-6c2f6a1d8b30"
            >>> client.playbooks.trigger_action(
            ...     route, module="alerts", record_uuid="9f0eb603-ac1e-41c3-b47b-444589beed39"
            ... ).task_ids
            ['c0afba58-9dbe-44dd-a6e6-7227e33990dd']
        """
        if not isinstance(route_uuid, str) or not route_uuid.strip():
            raise ValueError("trigger_action() requires a non-empty route_uuid")
        req = _build(
            TriggerActionRequest,
            "trigger_action",
            module=module,
            record_uuid=record_uuid,
            record_uuids=record_uuids,
            playbook_uuid=playbook_uuid,
            env=env or {},
        )
        post_kwargs: dict[str, Any] = {} if request_timeout is None else {"timeout": request_timeout}
        resp = self.client.post(f"/api/triggers/1/action/{route_uuid.strip()}", data=req.to_body(), **post_kwargs)
        return TriggerResponse(**resp)

    # --------------------------------------------------------- step diagnostics
    def historical_run(self, run_id: int | str) -> ArchivedRun:
        """Read one archived run: ``GET /api/wf/api/historical-workflows/<id>/``.

        ``run_id`` is the numeric id of the archived run, as listed by
        ``GET /api/wf/api/historical-workflows/`` (the box archives finished runs
        there, hourly on stock schedules). Use :meth:`historical_steps` for the
        per-step rows of the same run, keyed by ``task_id``. The live run of the
        same name is :meth:`get` (``GET /api/wf/api/workflows/<id>/``).

        Returns a typed :class:`~pyfsr.models.ArchivedRun` (dict-compatible): ``name``,
        ``status``, ``task_id``, ``result`` and the timing fields. It raises the usual
        :class:`~pyfsr.exceptions.ResourceNotFoundError` when no archived run has that id.

        Example::

            run = client.playbooks.historical_run(29)
            print(run["name"], run["status"], run.get("result"))
        """
        if isinstance(run_id, bool) or (isinstance(run_id, str) and not run_id.strip()):
            raise ValueError("historical_run() requires a run id")
        resp = self.client.get(f"{_HISTORICAL_RUNS}/{str(run_id).strip()}/", params={"format": "json"})
        return ArchivedRun.model_validate(resp if isinstance(resp, dict) else {})

    def historical_steps(
        self,
        task_id: str,
        *,
        limit: int = 200,
        status: str | None = None,
        name: str | None = None,
    ) -> builtins.list[HistoricalStep]:
        """Fetch per-step execution records for a run from ``/api/wf/api/historical-steps/``.

        Keyed by ``task_id`` (what :meth:`trigger` returns -- it resolves a
        run's steps precisely, live-verified on 8.0.0). Steps are ordered
        by creation time (oldest first). This endpoint only populates after a run
        reaches a terminal state -- on a live run, check :meth:`get` with
        ``step_detail=True`` instead.

        Supported filters beyond ``task_id``: ``status`` and ``name`` (step
        display name) also filter (live-verified); ``func`` (step function
        key) is a registered filter whose value space is undocumented. Query
        params the endpoint does not know are silently ignored, not rejected
        (live-verified).

        Returns typed :class:`~pyfsr.models.HistoricalStep` rows carrying
        ``name``, ``status``, ``task_id``, ``input``/``result``/``args``/
        ``data``, timing (``started``/``completed``/``created``/``modified``)
        and the step's design ``metadata``.

        Example::

            for step in client.playbooks.historical_steps("<task-id>", status="failed"):
                print(step["name"], step["result"])
        """
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("historical_steps() requires a non-empty task_id")
        params: dict[str, Any] = {
            "task_id": task_id.strip(),
            "format": "json",
            "limit": limit,
            "ordering": "created",
        }
        if status is not None:
            params["status"] = status
        if name is not None:
            params["name"] = name
        resp = self.client.get("/api/wf/api/historical-steps/", params=params)
        return [HistoricalStep.model_validate(m) for m in extract_members(resp)]

    def render_jinja(
        self,
        template: str,
        values: dict[str, Any] | None = None,
    ) -> str:
        """Render a Jinja2 template against a context via ``POST /api/wf/api/jinja-editor/``.

        Sends ``template`` + ``values`` (the Jinja context, typically a run's
        ``env`` dict) to FortiSOAR's built-in Jinja editor endpoint and returns
        the rendered string. Useful for testing playbook Jinja expressions against
        real run data without triggering a full run.

        Args:
            template: the Jinja2 template string to render.
            values: the context dict (e.g. from :meth:`run_env`'s ``"env"`` key).

        Returns:
            The rendered output as a string.

        Example:
            >>> client = demo_client()
            >>> output = client.playbooks.render_jinja("Hello {{ name }}", {"name": "World"})
            >>> output
            'Rendered Jinja output'
        """
        resp = self.client.post(
            "/api/wf/api/jinja-editor/",
            data={"template": template, "values": values or {}},
        )
        if isinstance(resp, dict):
            out = resp.get("result") or resp.get("output") or resp.get("rendered") or resp.get("value")
            if out is not None:
                return str(out)
            import json as _json

            return _json.dumps(resp, indent=2, default=str)
        return str(resp)
