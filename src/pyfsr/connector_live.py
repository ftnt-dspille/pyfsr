"""Shared live-test harness for connector repositories.

A connector repo declares its live test in ``live.yaml`` at the repo root. The
harness reads that file and, against one FortiSOAR box:

1. packs the repo and installs it with ``replace=False`` (a same-version
   install is bumped by ``install_from_file``'s default ``bump_patch``, never
   replaced);
2. runs every declared operation through ``connectors.execute``;
3. compiles the playbook YAML with ``fsrpb`` and deploys the collections
   (``dry_run`` first, then ``prune=False``);
4. runs every declared playbook branch through ``playbooks.run_and_wait``,
   which auto-answers manual-input and approval gates from ``answers``;
5. writes a tracked, machine-readable record (``docs/live-record.json``) and a
   local record with timestamps, the box alias and run primary keys
   (``scratch/live-record.json``, gitignored), prints one table, and exits
   non-zero when anything failed.

Usage, from a connector repo root::

    python -m pyfsr.connector_live --instance <alias> [--only a,b]
        [--ops-only | --branches-only] [--no-install] [--no-deploy]
        [--no-record] [--seed scratch/seed.json] [--fsrpb PATH]

``--instance`` is required; there is no default box.

``live.yaml`` schema (every key below is optional except ``connector``)::

    connector: microsoft-office-365-feed-v2   # name the box knows the connector by
    config: "Office 365 Feed Lab"             # configuration name (or ${NAME})
    playbooks:
      source: playbooks/playbooks.yaml        # compiled with fsrpb
      fsrpb_db: .cache/fsr_reference.db       # optional catalog copy for fsrpb
    setup: [ {op: create_scratch_user, save: {user_id: id}} ]   # runs once, first
    teardown: [ {op: delete_scratch_user, params: {user_id: "${saved:user_id}"}} ]  # runs once, last, always
    ops:
      - op: fetch_indicator
        id: fetch_indicator_ips               # optional; defaults to op
        params: {region: Worldwide}
        expect: ok                            # ok | error (an expected refusal)
        expect_error: {status: 404}           # typed refusal: status, code and/or contains (all given must match)
        config: "Office 365 Feed Bad Secret"  # optional: this operation's own configuration
        auth_failure: 401                     # shorthand: config required, expect error with status 401
        save: {feed_id: "value[0].id"}        # values from the result, for later ${saved:feed_id}
        retry_seconds: 0                      # keep retrying a not-yet-visible object
        delay_seconds: 0                      # wait before the call (Graph replication lag)
        transport_retries: 2                  # ConnectionError / ReadTimeout retries (0 disables)
        note: "IP feed"
        requires: [SOME_ENV]                  # extra env names that must be set
    branches:
      - name: incremental
        playbook: "Office 365 feed - Incremental indicator pull"
        collection: "SOC Use Cases (lab)"     # optional, disambiguates the name
        inputs: {}
        env: {}
        config: "Office 365 Feed Lab"         # optional: run's configuration for the playbook and before/after ops
        answers:                              # exact prompt title or input name -> answer
          "Approve": 0
          "re:^Review export of case .*": "Approve"   # regex on the title (key prefix re:)
        before: [ {op: ..., params: {...}} ]  # operations run before the branch
        after: [ {op: ..., params: {...}} ]   # operations run after it, even on failure
        expect_status: finished               # default finished
        expect_step: "Fetch"                  # optional step that must finish
        expect_not_steps: ["Notify Analyst"]  # optional steps that must not finish (skipped or absent is fine)
        expect_outcome: "indicators_fetched"  # informational label in the record
        timeout: 300
    not_live_testable:
      - item: "HTTP 401 from a bad secret"
        reason: "the feed is anonymous, so no 401 can be produced live"

Placeholders: ``${NAME}`` resolves from the environment and ``${seed:key}``
from the seed file (``scratch/seed.json`` by default, written by ``make seed``).
An item whose placeholders (or ``requires``) are unresolved is reported as
``needs-provisioning``. That status is not a failure: it means the lab does not
have the object the test needs yet. Secrets never reach the record.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
import yaml

SPEC_NAME = "live.yaml"
TRACKED_RECORD = Path("docs") / "live-record.json"
LOCAL_RECORD = Path("scratch") / "live-record.json"
SEED_FILE = Path("scratch") / "seed.json"
PLACEHOLDER = re.compile(r"\$\{([A-Za-z0-9_.:\-]+)\}")

NEEDS = "needs-provisioning"
SKIPPED = "skipped"  # a chained value an earlier step did not produce; the step did not run
NOT_RUN = {NEEDS, SKIPPED}
FAILING_OP = {"error", "unexpected-success"}
FAILING_BRANCH = {"failed"}
# step statuses that mean "did not run" for expect_not_steps
_STEP_NOT_RAN = {None, "", "skipped", "not_run", "pending"}

TRANSPORT_RETRIES = 2  # per operation; ConnectionError and ReadTimeout only, never a server error
TRANSPORT_BACKOFF = (2.0, 5.0)  # seconds before the first and second retry
SAVE_NAME = re.compile(r"^[A-Za-z0-9_.\-]+$")
PLAIN_PATH = re.compile(r"^[A-Za-z0-9_\-]+(?:\.[A-Za-z0-9_\-]+|\[\d+\])*$")
_REFUSAL_KEYS = ("status", "code", "contains")
# Operations whose first name token is one of these change state, so a transport retry could repeat
# the change. They default to no transport retries (an explicit transport_retries still wins).
WRITE_VERBS = frozenset(
    {
        "add",
        "approve",
        "assign",
        "block",
        "cancel",
        "clone",
        "close",
        "create",
        "deploy",
        "delete",
        "disable",
        "enable",
        "enroll",
        "execute",
        "import",
        "install",
        "invite",
        "isolate",
        "lock",
        "mark",
        "move",
        "patch",
        "post",
        "publish",
        "purge",
        "put",
        "quarantine",
        "reboot",
        "reject",
        "remediate",
        "remove",
        "rename",
        "reset",
        "resume",
        "restart",
        "restore",
        "restrict",
        "retire",
        "revoke",
        "rollback",
        "run",
        "send",
        "set",
        "shutdown",
        "start",
        "stop",
        "submit",
        "subscribe",
        "sync",
        "trigger",
        "unassign",
        "unblock",
        "unisolate",
        "unlock",
        "unrestrict",
        "unsubscribe",
        "update",
        "upload",
        "wipe",
    }
)


def is_write_op(op: str) -> bool:
    """Whether an operation name marks it as a write: its first underscore-separated token is a write verb."""
    first = re.split(r"[_\-]", op.strip().lower(), maxsplit=1)[0]
    return first in WRITE_VERBS


def transport_retries_for(spec: dict[str, Any]) -> int:
    """The transport retry count for one operation: its explicit ``transport_retries``, else 0 for a
    write (see :data:`WRITE_VERBS`), else :data:`TRANSPORT_RETRIES`."""
    if spec.get("transport_retries") is not None:
        return int(spec["transport_retries"])
    return 0 if is_write_op(str(spec["op"])) else TRANSPORT_RETRIES


SAVED_ONLY = re.compile(r"^\$\{saved:([A-Za-z0-9_.\-]+)\}$")


class SpecError(ValueError):
    """live.yaml is missing or malformed."""


class HarnessError(RuntimeError):
    """A harness step (install, compile, deploy) could not complete."""


# --------------------------------------------------------------------------- spec


def load_spec(path: Path) -> dict[str, Any]:
    """Read and validate ``live.yaml``. Raises :class:`SpecError` on any problem."""
    if not path.is_file():
        raise SpecError(f"no {path.name} at {path.parent}")
    try:
        spec = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise SpecError(f"{path.name} is not valid YAML: {exc}") from exc
    if not isinstance(spec, dict):
        raise SpecError(f"{path.name} must be a mapping")
    if not spec.get("connector"):
        raise SpecError(f"{path.name} needs a 'connector' key")
    ids: set[str] = set()
    for key in ("setup", "teardown"):
        for i, op in enumerate(spec.get(key) or []):
            if not isinstance(op, dict) or not op.get("op"):
                raise SpecError(f"{key}[{i}] needs an 'op' key")
            _check_op(op, f"{key}[{i}]")
            oid = str(op.get("id") or f"{key}.{i + 1}")
            if oid in ids:
                raise SpecError(f"duplicate op id {oid!r}")
            ids.add(oid)
    for i, op in enumerate(spec.get("ops") or []):
        if not isinstance(op, dict) or not op.get("op"):
            raise SpecError(f"ops[{i}] needs an 'op' key")
        _check_op(op, f"ops[{i}]")
        oid = str(op.get("id") or op["op"])
        if oid in ids:
            raise SpecError(f"duplicate op id {oid!r}")
        ids.add(oid)
    names: set[str] = set()
    for i, br in enumerate(spec.get("branches") or []):
        if not isinstance(br, dict) or not br.get("name") or not br.get("playbook"):
            raise SpecError(f"branches[{i}] needs 'name' and 'playbook'")
        if br.get("config") is not None and not isinstance(br["config"], str):
            raise SpecError(f"branch {br['name']!r}: config must be a configuration name")
        not_steps = br.get("expect_not_steps")
        if not_steps is not None and (
            not isinstance(not_steps, list) or not all(isinstance(x, str) for x in not_steps)
        ):
            raise SpecError(f"branch {br['name']!r}: expect_not_steps must be a list of step names")
        for phase in ("before", "after"):
            for step in br.get(phase) or []:
                if not isinstance(step, dict) or not step.get("op"):
                    raise SpecError(f"branch {br['name']!r}: {phase} entries need an 'op' key")
                _check_op(step, f"branch {br['name']!r} {phase}")
        if br["name"] in names or br["name"] in ids:
            raise SpecError(f"duplicate name {br['name']!r}")
        names.add(br["name"])
    return spec


def _jmespath() -> Any:
    """The ``jmespath`` module when it is installed, else None. It is optional: dotted paths need nothing."""
    try:
        import jmespath  # noqa: PLC0415 - optional dependency, checked at use

        return jmespath
    except ImportError:
        return None


def _check_op(op: dict[str, Any], where: str) -> None:
    """Validate one operation's new keys (save, config, expect_error, auth_failure, transport_retries)."""
    oid = str(op.get("id") or op.get("op"))
    expect = op.get("expect", "ok")
    if expect not in ("ok", "error"):
        raise SpecError(f"op {oid!r}: expect must be 'ok' or 'error'")
    if op.get("config") is not None and not isinstance(op["config"], str):
        raise SpecError(f"op {oid!r}: config must be a configuration name")
    want = op.get("expect_error")
    if isinstance(want, dict):
        unknown = sorted(set(want) - set(_REFUSAL_KEYS))
        if unknown or not want:
            raise SpecError(f"op {oid!r}: expect_error takes status, code and/or contains (got {unknown or 'nothing'})")
        if "status" in want:
            try:
                code = int(want["status"])
            except (TypeError, ValueError) as exc:
                raise SpecError(f"op {oid!r}: expect_error.status must be an HTTP status code") from exc
            if not 100 <= code <= 599:
                raise SpecError(f"op {oid!r}: expect_error.status must be an HTTP status code")
        for key in ("code", "contains"):
            if key in want and not str(want[key]).strip():
                raise SpecError(f"op {oid!r}: expect_error.{key} must not be empty")
        if expect != "error":
            raise SpecError(f"op {oid!r}: a typed expect_error needs expect: error")
    elif want is not None and not isinstance(want, str) and want is not True:
        raise SpecError(f"op {oid!r}: expect_error must be a string, true, or a mapping of status/code/contains")
    auth = op.get("auth_failure")
    if auth:
        if auth not in (True, 401, 403):
            raise SpecError(f"op {oid!r}: auth_failure must be true (401), 401 or 403")
        if not op.get("config"):
            raise SpecError(f"op {oid!r}: auth_failure needs config: the configuration with the bad secret")
        if "expect" in op and expect != "error":
            raise SpecError(f"op {oid!r}: auth_failure expects an error; drop expect: ok")
    for name, path in (op.get("save") or {}).items():
        if not isinstance(name, str) or not SAVE_NAME.match(name):
            raise SpecError(f"op {oid!r}: save name {name!r} may hold letters, digits, '_', '.' and '-'")
        if not isinstance(path, str) or not path.strip():
            raise SpecError(f"op {oid!r}: save {name!r} needs a path")
        if not PLAIN_PATH.match(path) and _jmespath() is None:
            raise SpecError(
                f"op {oid!r}: save {name!r} uses a JMESPath expression, which needs the optional jmespath "
                "package; use a dotted path (items[0].id) or install jmespath"
            )
    retries = op.get("transport_retries")
    if retries is not None and (not isinstance(retries, int) or isinstance(retries, bool) or retries < 0):
        raise SpecError(f"op {oid!r}: transport_retries must be a whole number, 0 or more")


def load_seed(path: Path | None) -> dict[str, Any]:
    if path is None or not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise SpecError(f"{path} must hold a JSON object")
    return data


def resolve(
    value: Any,
    env: dict[str, str],
    seed: dict[str, Any],
    saved: dict[str, Any] | None = None,
) -> tuple[Any, list[str]]:
    """Substitute placeholders through a nested value. Returns (value, missing names).

    ``${saved:name}`` reads a value an earlier operation saved. A string that is exactly one such
    placeholder takes the saved object itself (a list stays a list); inside a larger string it is
    stringified. A saved name that is not set is reported as ``saved:name`` among the missing.
    """
    missing: list[str] = []
    saved = saved or {}

    def sub(text: str) -> str:
        def repl(match: re.Match[str]) -> str:
            key = match.group(1)
            if key.startswith("saved:"):
                found = saved.get(key[len("saved:") :])
                if found is not None:
                    return str(found)
            elif key.startswith("seed:"):
                found = seed.get(key[len("seed:") :])
                if found not in (None, ""):
                    return str(found)
            elif env.get(key):
                return env[key]
            missing.append(key)
            return match.group(0)

        return PLACEHOLDER.sub(repl, text)

    def walk(node: Any) -> Any:
        if isinstance(node, str):
            whole = SAVED_ONLY.match(node)
            if whole and saved.get(whole.group(1)) is not None:
                return saved[whole.group(1)]
            return sub(node)
        if isinstance(node, dict):
            return {(sub(k) if isinstance(k, str) else k): walk(v) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    out = walk(value)
    return out, sorted(set(missing))


def _missing_requires(names: list[str], env: dict[str, str]) -> list[str]:
    return [n for n in names if not env.get(n)]


# --------------------------------------------------------------------- execution


def classify_op(ok: bool, expect: str) -> str:
    if expect == "error":
        return "expected-error" if not ok else "unexpected-success"
    return "ok" if ok else "error"


def config_on_box(client: Any, connector: str, name: str) -> bool:
    """Whether the box has a configuration of ``connector`` with this name.

    ``resolve_config`` raises ConnectorConfigNotFoundError for an unknown name (it returns None only when
    the connector has no configuration at all). Both mean "not on the box" here.
    """
    from pyfsr.exceptions import ConnectorConfigNotFoundError

    try:
        return bool(client.connectors.resolve_config(connector, name))
    except ConnectorConfigNotFoundError:
        return False


class Run:
    """State for one harness run: the client, the connector version, counters."""

    def __init__(
        self,
        client: Any,
        connector: str,
        version: str,
        config: str | None,
        env: dict[str, str],
        seed: dict[str, Any],
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.client = client
        self.connector = connector
        self.version = version
        self.config = config
        self.config_name: str | None = None
        self.env = env
        self.seed = seed
        self.sleep = sleep
        self._seq = {"op": 0, "run": 0}
        self.local_details: list[dict[str, Any]] = []
        self.config_missing = False
        self.playbook_uuids: dict[tuple[str, str], str] = {}
        self._config_found: dict[str, bool] = {}
        self.saved: dict[str, Any] = {}  # values from ``save:``, read back by ${saved:name}

    def next_ref(self, kind: str) -> str:
        self._seq[kind] += 1
        return f"{kind}:{self._seq[kind]}"

    def config_available(self, name: str | None) -> bool:
        """Whether a configuration name is on the box. The run's own configuration is checked once, up front."""
        if not name or name == self.config_name:
            return not self.config_missing
        if name not in self._config_found:
            self._config_found[name] = config_on_box(self.client, self.connector, name)
        return self._config_found[name]


def _attempt(
    run: Run,
    op: str,
    params: dict[str, Any],
    config_name: str | None = None,
    retries: int = TRANSPORT_RETRIES,
) -> tuple[bool, Any, str | None, int | None]:
    """One execute call; returns (ok, data, detail, http_status).

    ``config_name`` (an operation's own ``config:``) overrides the run's configuration. The same client
    is reused for every retry. Only a ConnectionError or ReadTimeout is retried, at most ``retries``
    times with a short backoff. A ReadTimeout does not prove the call did not run, so an operation that
    creates or changes state sets ``transport_retries: 0``.
    """
    config = run.config if config_name is None else config_name
    attempt = 0
    while True:
        try:
            out = run.client.connectors.execute(run.connector, op, version=run.version, config=config, params=params)
            break
        except (requests.ConnectionError, requests.Timeout) as exc:
            if attempt >= retries:
                return False, None, f"{type(exc).__name__}: {exc}", None
            run.sleep(TRANSPORT_BACKOFF[min(attempt, len(TRANSPORT_BACKOFF) - 1)])
            attempt += 1
        except Exception as exc:  # noqa: BLE001 - connector and server errors are data here
            # full text: expect_error matches it. The HTTP status rides on FortiSOARException.
            return False, None, f"{type(exc).__name__}: {exc}", getattr(exc, "status_code", None)
    status = getattr(out, "status", None)
    if str(status or "Success").lower() != "success":
        return False, None, str(getattr(out, "message", None) or status), None
    return True, getattr(out, "data", out), None, None


def error_mode(expect_error: Any) -> str:
    """``typed`` for a mapping of status/code/contains; ``untyped`` for true, text, or no declaration."""
    return "typed" if isinstance(expect_error, dict) else "untyped"


def refusal_mismatch(want: Any, detail: str | None, http_status: int | None) -> list[str]:
    """The declared parts of an expected refusal that the error does not show. Empty when it matches.

    ``want`` is ``None`` or ``True`` (any refusal), a text (legacy: the text must appear), or a mapping
    whose ``status``, ``code`` and ``contains`` must each match. ``status`` is compared with the
    HTTP status of the error (``http_status``) only: a "404" in the message does not match it.
    Returns the names of the mismatched keys, never the error text, which can carry tenant values.
    """
    text = detail or ""
    if want is None or want is True:
        return []
    if not isinstance(want, dict):
        return [] if str(want).lower() in text.lower() else ["text"]
    bad: list[str] = []
    if "status" in want and http_status != int(want["status"]):
        # the HTTP status of the error only, never a number in its text
        bad.append("status")
    if "code" in want and str(want["code"]).lower() not in text.lower():
        bad.append("code")
    if "contains" in want and str(want["contains"]).lower() not in text.lower():
        bad.append("contains")
    return bad


ERROR_TEXT_CAP = 200  # characters of the connector's message kept in a row's ``error``

_ERROR_SCRUBS = (
    (re.compile(r"https?://\S+", re.IGNORECASE), "<url>"),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"), "<ip>"),
    (re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"), "<uuid>"),
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "<email>"),
    (re.compile(r"\b(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}\b"), "<host>"),
    (re.compile(r"\b[A-Za-z0-9+/_=-]{32,}\b"), "<token>"),
    # Azure quotes a resource name after its kind: keep the kind, drop the name.
    (
        re.compile(
            r"(?i)\b(resource group|vault|subscription|workspace|secret|key|certificate|network security group|"
            r"tenant|application|account|namespace|site|list|group|user)\s+'[^']*'"
        ),
        r"\1 '<name>'",
    ),
)
_ERROR_CODE = re.compile(r'"code"\s*:\s*"([^"]+)"|\b([A-Z][A-Za-z]+(?:_[A-Za-z0-9]+)+)\b')


def sanitize_error(detail: str | None, http_status: int | None) -> str | None:
    """A short, scrubbed description of a refusal or failure for the live record.

    ``HTTP <status>``, the connector or server error code when the text shows one, then the first
    ``ERROR_TEXT_CAP`` characters of the message. Hosts, URLs, IPs, UUID-like and token-like values,
    and e-mail addresses are replaced with ``<host>``, ``<url>``, ``<ip>``, ``<uuid>``, ``<email>``
    and ``<token>``. Returns None when there is nothing to describe.
    """
    text = " ".join(str(detail or "").split())
    if not text and http_status is None:
        return None
    code = None
    match = _ERROR_CODE.search(text)
    if match:
        code = match.group(1) or match.group(2)
    message = text
    if code:
        message = message.replace(code, " ", 1)
    for pattern, placeholder in _ERROR_SCRUBS:
        message = pattern.sub(placeholder, message)
    message = " ".join(message.split())
    if len(message) > ERROR_TEXT_CAP:
        message = message[:ERROR_TEXT_CAP].rstrip() + "..."
    parts = []
    if http_status is not None:
        parts.append(f"HTTP {http_status}")
    if code:
        parts.append(code)
    if message:
        parts.append(message)
    return " ".join(parts) or None


def _effective_expect(spec: dict[str, Any]) -> tuple[str, Any]:
    """(expect, expect_error). ``auth_failure`` is shorthand for a typed refusal with status 401 or 403."""
    expect = spec.get("expect", "ok")
    want = spec.get("expect_error")
    auth = spec.get("auth_failure")
    if auth:
        expect = "error"
        if want is None:
            want = {"status": 401 if auth is True else int(auth)}
    return expect, want


_PATH_TOKEN = re.compile(r"\[(\d+)\]|([^.\[\]]+)")


def extract_path(data: Any, path: str) -> Any:
    """The value at ``path`` in an operation's data, or None when the path is absent.

    A dotted path (``value[0].id``, ``properties.0.name``) needs nothing. Any other expression is
    JMESPath and needs the optional ``jmespath`` package (checked at load time).
    """
    if not PLAIN_PATH.match(path):
        jm = _jmespath()
        if jm is None:  # pragma: no cover - load_spec refuses this earlier
            raise HarnessError(f"save path {path!r} needs the jmespath package")
        return jm.search(path, data)
    cur = data
    for index, key in _PATH_TOKEN.findall(path):
        if cur is None:
            return None
        if index or (key.isdigit() and isinstance(cur, list)):
            i = int(index or key)
            if not isinstance(cur, list) or i >= len(cur):
                return None
            cur = cur[i]
        elif isinstance(cur, dict):
            cur = cur.get(key)
        else:
            cur = getattr(cur, key, None)
    return cur


def run_op(run: Run, spec: dict[str, Any]) -> dict[str, Any]:
    """Execute one declared operation and return its record row."""
    op = spec["op"]
    oid = str(spec.get("id") or op)
    expect, want = _effective_expect(spec)
    row: dict[str, Any] = {
        "op": op,
        "version": run.version,
        "status": None,
        "note": spec.get("note"),
        "ref": run.next_ref("op"),
    }
    if oid != op:
        row["id"] = oid
    declared = {"params": spec.get("params") or {}}
    if spec.get("config") is not None:
        declared["config"] = spec["config"]  # a configuration other than the run's own (for example a bad secret)
    values, missing = resolve(declared, run.env, run.seed, run.saved)
    missing = sorted(set(missing) | set(_missing_requires(spec.get("requires") or [], run.env)))
    provision = [m for m in missing if not m.startswith("saved:")]
    not_set = [m[len("saved:") :] for m in missing if m.startswith("saved:")]
    if provision:
        row.update(status=NEEDS, reason="missing: " + ", ".join(provision))
        return row
    if not_set:
        row.update(status=SKIPPED, reason="saved value not set: " + ", ".join(not_set))
        run.local_details.append({"kind": "op", "id": oid, "ref": row["ref"], "status": SKIPPED, "detail": None})
        return row
    op_config = values.get("config") or None
    if not run.config_available(op_config):
        name = op_config or run.config_name
        row.update(status=NEEDS, reason=f"configuration {name!r} is not on the box")
        return row
    if spec.get("delay_seconds"):
        run.sleep(float(spec["delay_seconds"]))  # Graph replicas lag a state change
    retries = transport_retries_for(spec)
    ok, data, detail, http_status = _attempt(run, op, values["params"], op_config, retries=retries)
    retry = int(spec.get("retry_seconds") or 0)
    deadline = time.time() + retry
    while not ok and retry and time.time() < deadline:
        run.sleep(5)
        ok, data, detail, http_status = _attempt(run, op, values["params"], op_config, retries=retries)
    row["status"] = classify_op(ok, expect)
    if expect == "error":
        row["error_match"] = error_mode(want)  # "untyped" rows are reported so the spec can be upgraded
    if row["status"] == "expected-error" and want is not None:
        mismatched = refusal_mismatch(want, detail, http_status)
        if mismatched:
            row["status"] = "error"
            # The text stays out of the tracked record: it can carry tenant values.
            if isinstance(want, dict):
                row["reason"] = "refused, but not as declared (" + ", ".join(mismatched) + ")"
            else:
                row["reason"] = "refused, but not with the declared text"
    if row["status"] in ("error", "expected-error") and detail is not None:
        row["error"] = sanitize_error(detail, http_status)  # failed and refused rows say why, scrubbed
    if ok and spec.get("save"):
        unset = []
        for name, path in spec["save"].items():
            found = extract_path(data, path)
            if found is None:
                unset.append(name)
            else:
                run.saved[name] = found
        if unset:
            row["reason"] = "save found no value for: " + ", ".join(unset)
    run.local_details.append(
        {
            "kind": "op",
            "id": oid,
            "ref": row["ref"],
            "status": row["status"],
            "detail": None if ok else str(detail)[:400],
        }
    )
    return row


def _field(obj: Any, key: str) -> Any:
    return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)


def _playbook_uuid(run: Run, collection: str, name: str) -> str:
    """UUID of a playbook in a named collection, with two cheap calls.

    ``playbooks.run_and_wait(collection=...)`` lists every collection *with*
    relationships, which a busy box answers too slowly for the client timeout.
    The plain listing takes seconds; the relationships are fetched for the one
    collection only.
    """
    key = (collection, name)
    if key not in run.playbook_uuids:
        col = next(
            (c for c in run.client.workflow_collections.list(name=collection) if _field(c, "name") == collection), None
        )
        if col is None:
            raise LookupError(f"collection {collection!r} is not on the box (deploy it first)")
        full = run.client.workflow_collections.get(_field(col, "uuid"), relationships=True)
        wf = next((w for w in (_field(full, "workflows") or []) if _field(w, "name") == name), None)
        if wf is None:
            raise LookupError(f"playbook {name!r} is not in collection {collection!r}")
        run.playbook_uuids[key] = _field(wf, "uuid")
    return run.playbook_uuids[key]


def _run_branch_playbook(run: Run, spec: dict[str, Any], values: dict[str, Any]) -> Any:
    if spec.get("collection"):
        target: dict[str, Any] = {"playbook_uuid": _playbook_uuid(run, spec["collection"], spec["playbook"])}
    else:
        target = {"playbook": spec["playbook"]}
    return run.client.playbooks.run_and_wait(
        **target,
        inputs=values.get("inputs") or None,
        env=values.get("env") or None,
        answers=values.get("answers") or None,
        timeout=float(spec.get("timeout", 300)),
    )


def _steps_that_ran(res: Any, names: list[str]) -> list[str]:
    """Named steps that ran (any status but not-run) on the root run or any child run."""
    wanted = set(names)
    runs = [res] + list(getattr(res, "children", None) or [])
    found = []
    for node in runs:
        for step in getattr(node, "steps", None) or []:
            if step.name in wanted and step.status not in _STEP_NOT_RAN:
                found.append(f"{step.name} ({step.status})")
    return found


def _has_step_detail(res: Any) -> bool:
    runs = [res] + list(getattr(res, "children", None) or [])
    return any(getattr(node, "steps", None) for node in runs)


def run_branch(run: Run, spec: dict[str, Any]) -> dict[str, Any]:
    """Run one declared playbook branch and return its record row."""
    name = spec["name"]
    row: dict[str, Any] = {
        "branch": name,
        "version": run.version,
        "status": None,
        "expected_outcome": spec.get("expect_outcome"),
        "result": None,
        "ref": run.next_ref("run"),
    }
    values, missing = resolve(
        {k: spec.get(k) or {} for k in ("inputs", "env", "answers")}, run.env, run.seed, run.saved
    )
    branch_config, cfg_missing = resolve(spec.get("config") or None, run.env, run.seed, run.saved)
    missing = sorted(set(missing) | set(cfg_missing) | set(_missing_requires(spec.get("requires") or [], run.env)))
    provision = [m for m in missing if not m.startswith("saved:")]
    not_set = [m[len("saved:") :] for m in missing if m.startswith("saved:")]
    if provision:
        row.update(result=NEEDS, reason="missing: " + ", ".join(provision))
        return row
    if not_set:
        row.update(result=SKIPPED, reason="saved value not set: " + ", ".join(not_set))
        return row
    if run.config_missing:
        row.update(result=NEEDS, reason=f"configuration {run.config_name!r} is not on the box")
        return row
    if branch_config and not run.config_available(branch_config):
        row.update(result=NEEDS, reason=f"configuration {branch_config!r} is not on the box")
        return row
    if branch_config:
        # The playbook reads the configuration from its own input (a connector step whose config is
        # "{{ vars.input.params.config }}"). The branch's before/after operations use it directly.
        if "config" not in (values.get("env") or {}):
            values["env"] = dict(values.get("env") or {}, config=branch_config)
    try:
        res = _run_branch_playbook(run, spec, values)
    except Exception as exc:  # noqa: BLE001
        row.update(status="error", result="failed", reason=f"{type(exc).__name__}: {str(exc)[:200]}")
        run.local_details.append(
            {"kind": "branch", "id": name, "ref": row["ref"], "status": "error", "detail": row["reason"]}
        )
        return row
    status = res.status or "unknown"
    want = spec.get("expect_status", "finished")
    passed = status == want
    step_note = None
    if spec.get("expect_step"):
        hits = [s for s in (res.steps or []) if s.name == spec["expect_step"]]
        step_ok = bool(hits) and hits[0].status == "finished"
        passed = passed and step_ok
        step_note = "step {!r} {}".format(spec["expect_step"], "finished" if step_ok else "did not finish")
    not_steps_note = None
    if spec.get("expect_not_steps"):
        if not _has_step_detail(res):
            passed = False
            not_steps_note = "cannot check expect_not_steps: the run reports no step detail"
        else:
            ran = _steps_that_ran(res, list(spec["expect_not_steps"]))
            if ran:
                passed = False
                not_steps_note = "step ran that must not: " + ", ".join(ran)
    answers_note = None
    if values.get("answers"):
        # Record which answer keys (from live.yaml, so no box data) answered a prompt. A branch
        # that declares answers but answered nothing proved nothing about its gates.
        row["answered"] = list(getattr(res, "answered", None) or [])
        if not row["answered"]:
            passed = False
            answers_note = "answers declared but no prompt was answered"
    row.update(status=status, result="live" if passed else "failed")
    if not passed:
        row["reason"] = answers_note or not_steps_note or step_note or (f"expected {want}, got {status}")
    if res.failure:
        row["reason"] = (row.get("reason") or "") + f" failed at: {res.failure.failing_step}"
    run.local_details.append(
        {
            "kind": "branch",
            "id": name,
            "ref": row["ref"],
            "status": status,
            "pk": res.pk,
            "task_id": res.task_id,
            "detail": row.get("reason"),
        }
    )
    return row


# ---------------------------------------------------------------- repo actions


_STAGE_IGNORE = (
    "scratch",
    ".docubot",
    ".env",
    ".env.*",
    ".git",
    ".venv",
    "venv",
    ".cache",
    "__pycache__",
    ".pytest_cache",
    "dist",
    "*.tgz",
    ".mypy_cache",
    ".ruff_cache",
    ".coverage*",
    "coverage_html_report",
)


def install_repo(client: Any, repo: Path, scratch: Path, connector: str, info_version: str) -> str:
    """Make the box serve the staged version of ``connector``; return that version.

    The harness never replaces. If the box already serves the staged version the
    install is skipped. Otherwise the staged bundle is installed with
    ``replace=False``, and the call fails unless the box then serves that version:
    ``replace=False`` either is refused for a name that is already active, or
    installs alongside the old version while execution keeps routing to the old
    one (see the ghost-connector note in ``install_from_file``).
    """
    from pyfsr.api.connectors import pack_connector
    from pyfsr.exceptions import APIError

    installed = _served_version(client, connector)
    if installed == info_version:
        return installed
    scratch.mkdir(parents=True, exist_ok=True)
    stage = scratch / "stage"
    shutil.rmtree(stage, ignore_errors=True)
    name = json.loads((repo / "info.json").read_text(encoding="utf-8"))["name"]
    # The package folder must carry the info.json name; the repo folder may not
    # (repos are named without a -v2 suffix), so pack a staged copy.
    shutil.copytree(repo, stage / name, ignore=shutil.ignore_patterns(*_STAGE_IGNORE))
    tgz = pack_connector(str(stage / name), output=str(scratch / f"{connector}-{info_version}.tgz"))
    try:
        resp = client.connectors.install_from_file(tgz, replace=False, wait=True, on_existing_version="error")
    except APIError as exc:
        raise HarnessError(
            f"the box refused the replace=False install of {connector} {info_version} "
            f"(box serves {installed}): {exc}. The harness never replaces; reconcile the connector "
            "on the box, or pass --no-install to test what it serves."
        ) from exc
    status = resp.get("status") if isinstance(resp, dict) else getattr(resp, "status", None)
    # The import job's final status is "Import Complete" (the classic job record)
    # or "Completed" (what /api/3/import_jobs answers once the whole job is done);
    # ConnectorsAPI._INSTALL_TERMINAL accepts both spellings and so does this gate.
    if str(status or "").strip().lower() not in ("import complete", "completed"):
        err = resp.get("errorMessage") if isinstance(resp, dict) else getattr(resp, "errorMessage", None)
        raise HarnessError(f"install did not complete (status {status!r}): {err}")
    now = _served_version(client, connector)
    if now != info_version:
        raise HarnessError(
            f"after the replace=False install the box serves {now}, not the staged {info_version}: "
            "execution would run the old code. Reconcile the connector on the box, then rerun."
        )
    return now


def _served_version(client: Any, connector: str) -> str | None:
    try:
        return client.connectors.resolve_version(connector)
    except Exception:  # noqa: BLE001 - not installed yet
        return None


def compile_playbooks(repo: Path, pb: dict[str, Any], scratch: Path, fsrpb: str | None) -> dict[str, Any]:
    """Compile the playbook YAML with fsrpb and return the import envelope as a dict."""
    exe = fsrpb or shutil.which("fsrpb")
    if not exe:
        raise HarnessError("fsrpb is not on PATH; pass --fsrpb or install fsr-playbook-framework")
    src = repo / pb["source"]
    scratch.mkdir(parents=True, exist_ok=True)  # a fresh checkout has no scratch/ yet
    out = scratch / "compiled-playbooks.json"
    cmd = [exe]
    if pb.get("fsrpb_db"):
        cmd += ["--db", str(repo / pb["fsrpb_db"])]
    proc = subprocess.run(cmd + ["compile", str(src), "-o", str(out)], capture_output=True, text=True)
    if proc.returncode != 0:
        raise HarnessError("fsrpb compile failed: " + (proc.stderr or proc.stdout)[-400:])
    data = json.loads(out.read_text(encoding="utf-8"))
    info_path = repo / "info.json"
    if info_path.is_file():
        info = json.loads(info_path.read_text(encoding="utf-8"))
        pin_own_connector(data, info["name"], info["version"])
    strip_box_config_ids(data)
    out.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return data


def strip_box_config_ids(data: dict[str, Any]) -> int:
    """Replace every connector step's configuration UUID with ``""`` (the box default).

    A configuration UUID exists on one box only, so a compiled playbook that carries one fails
    elsewhere (and on the same box once that configuration is gone). Applies to every connector,
    not just the repo's own. A Jinja expression in ``config`` is the playbook's choice and is kept.
    Returns the number of steps changed.
    """
    changed = 0
    for coll in data.get("data", []):
        for wf in coll.get("workflows", []):
            for step in wf.get("steps", []):
                args = step.get("arguments")
                cfg = args.get("config") if isinstance(args, dict) else None
                if isinstance(cfg, str) and _CONFIG_UUID.match(cfg):
                    args["config"] = ""
                    changed += 1
    return changed


_CONFIG_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def pin_own_connector(data: dict[str, Any], name: str, version: str) -> int:
    """Pin every step of connector ``name`` to ``version`` and to the default configuration.

    fsrpb takes the version and the configuration UUID from its catalog. A stale catalog pins an
    old version, and a configuration UUID belongs to one box (another box, or the same box after an
    upgrade, has no such config). The repo's info.json is the truth for its own connector, and
    ``config: ""`` means the box's default configuration. Returns the number of steps changed.
    """
    changed = 0
    for coll in data.get("data", []):
        for wf in coll.get("workflows", []):
            for step in wf.get("steps", []):
                args = step.get("arguments")
                if not isinstance(args, dict) or args.get("connector") != name:
                    continue
                before = (args.get("version"), args.get("config"))
                args["version"] = version
                if isinstance(args.get("config"), str) and _CONFIG_UUID.match(args["config"]):
                    args["config"] = ""
                if (args.get("version"), args.get("config")) != before:
                    changed += 1
    return changed


def check_branch_collections(branches: list[dict[str, Any]], data: dict[str, Any]) -> None:
    """Refuse a branch whose ``collection`` is not one this run deploys.

    Otherwise the branch runs an older copy of the playbook left on the box (for example a
    renamed "(lab)" collection) and tests stale steps while the fresh deploy goes unused.
    """
    deployed = {coll.get("name") for coll in data.get("data", [])}
    stale = sorted({b["collection"] for b in branches if b.get("collection") and b["collection"] not in deployed})
    if stale:
        raise SpecError(
            f"branch collection(s) {stale} are not deployed by this run "
            f"(deployed: {sorted(n for n in deployed if n)}); point the branches at the deployed collection"
        )


def deploy_playbooks(client: Any, data: dict[str, Any]) -> dict[str, Any]:
    """Dry-run the collection deploy, then deploy it non-destructively (prune=False)."""
    plan = client.workflow_collections.deploy(data, dry_run=True, prune=False)
    result = client.workflow_collections.deploy(data, prune=False)
    return {
        "plan_keys": sorted(plan) if isinstance(plan, dict) else None,
        "deploy_keys": sorted(result) if isinstance(result, dict) else None,
    }


# ------------------------------------------------------------------- records


_RECORD_OP_KEYS = ("op", "id", "version", "status", "note", "ref", "reason", "error_match", "error")


def build_record(
    spec: dict[str, Any], version: str, ops: list[dict[str, Any]], branches: list[dict[str, Any]]
) -> dict[str, Any]:
    """The tracked record. No timestamps, box names, primary keys or secrets."""
    record: dict[str, Any] = {
        "connector": spec["connector"],
        "version": version,
        "ops_total": len(ops),
        "ops": [{k: v for k, v in r.items() if k in _RECORD_OP_KEYS} for r in ops],
        "branches": [
            {
                k: v
                for k, v in r.items()
                if k in ("branch", "version", "status", "expected_outcome", "result", "ref", "reason", "answered")
            }
            for r in branches
        ],
        "not_live_testable": [{"item": n["item"], "reason": n["reason"]} for n in spec.get("not_live_testable") or []],
    }
    return record


def merge_record(prior: dict[str, Any] | None, partial: dict[str, Any]) -> dict[str, Any]:
    """Fold a partial run (``--only``, ``--ops-only``, ``--branches-only``) into the tracked record.

    Without this a partial run replaced the whole record with its few rows. Op rows match by
    ``id`` (or op name) in order, branch rows by ``branch``; a row that ran replaces the prior
    row with the same key, rows that did not run are kept, and new keys are appended. A prior
    record for another connector version is not merged (the partial run is the record).
    """
    if not prior or prior.get("version") != partial.get("version"):
        return partial

    def _key(row: dict[str, Any]) -> str:
        return str(row.get("id") or row.get("op"))

    fresh: dict[str, list[dict[str, Any]]] = {}
    for row in partial["ops"]:
        fresh.setdefault(_key(row), []).append(row)
    ops: list[dict[str, Any]] = []
    for row in prior.get("ops", []):
        queue = fresh.get(_key(row))
        ops.append(queue.pop(0) if queue else row)
    ops.extend(r for queue in fresh.values() for r in queue)
    ran = {b["branch"]: b for b in partial["branches"]}
    branches = [ran.pop(b["branch"], b) for b in prior.get("branches", [])]
    branches.extend(ran.values())
    merged = dict(partial)
    merged.update(ops=ops, ops_total=len(ops), branches=branches)
    return merged


def compare_with_prior(prior: dict[str, Any] | None, ops: list[dict[str, Any]]) -> list[str]:
    """Human lines for every op whose status differs from the tracked record.

    Rows match in order by id (or op name), so an op that appears twice with different
    params is compared row for row. Rows that did not run (``needs-provisioning``) are skipped.
    """
    if not prior:
        return []
    old: dict[str, list[str]] = {}
    for o in prior.get("ops", []):
        old.setdefault(str(o.get("id") or o.get("op")), []).append(o.get("status"))
    diffs = []
    for r in ops:
        key = str(r.get("id") or r["op"])
        if r["status"] in NOT_RUN or not old.get(key):
            continue
        before = old[key].pop(0)
        if before != r["status"]:
            diffs.append("{}: was {}, now {}".format(key, before, r["status"]))
    return diffs


def _table(title: str, rows: list[tuple[Any, ...]], header: tuple[str, ...]) -> str:
    if not rows:
        return ""
    widths = [max(len(str(x)) for x in col) for col in zip(header, *rows, strict=False)]
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    lines = [title, "  " + fmt.format(*header), "  " + fmt.format(*("-" * w for w in widths))]
    lines += ["  " + fmt.format(*(str(c) for c in r)) for r in rows]
    return "\n".join(lines)


def render(ops: list[dict[str, Any]], branches: list[dict[str, Any]], spec: dict[str, Any], diffs: list[str]) -> str:
    parts = [
        _table(
            "OPERATIONS",
            [(r.get("id") or r["op"], r["status"], r.get("note") or r.get("reason") or "") for r in ops],
            ("op", "status", "note"),
        ),
        _table(
            "BRANCHES",
            [(r["branch"], r["status"] or "-", r["result"], r.get("reason") or "") for r in branches],
            ("branch", "run status", "result", "reason"),
        ),
    ]
    if spec.get("not_live_testable"):
        parts.append("NOT LIVE-TESTABLE")
        parts += ["  {}: {}".format(n["item"], n["reason"]) for n in spec["not_live_testable"]]
    untyped = [r.get("id") or r["op"] for r in ops if r.get("error_match") == "untyped"]
    if untyped:
        parts.append("UNTYPED REFUSALS (declare expect_error as a mapping of status, code or contains)")
        parts += ["  " + oid for oid in untyped]
    if diffs:
        parts.append("DIFFERS FROM TRACKED RECORD")
        parts += ["  " + d for d in diffs]
    counts: dict[str, int] = {}
    for r in ops:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    if untyped:
        counts["untyped-refusal"] = len(untyped)
    for r in branches:
        counts["branch:" + r["result"]] = counts.get("branch:" + r["result"], 0) + 1
    parts.append("SUMMARY " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    return "\n\n".join(p for p in parts if p)


def failed(ops: list[dict[str, Any]], branches: list[dict[str, Any]], diffs: list[str], strict: bool) -> bool:
    if any(r["status"] in FAILING_OP for r in ops):
        return True
    if any(r["result"] in FAILING_BRANCH for r in branches):
        return True
    return bool(strict and diffs)


# ------------------------------------------------------------------------ main


def _branch_steps(branch: dict[str, Any], phase: str) -> list[dict[str, Any]]:
    """The branch's before/after operations, with ids that name the branch and phase.

    An operation without its own ``config:`` inherits the branch's configuration.
    """
    steps = []
    for i, step in enumerate(branch.get(phase) or []):
        extra: dict[str, Any] = {"id": str(step.get("id") or f"{branch['name']}.{phase}.{i + 1}")}
        if branch.get("config") and "config" not in step:
            extra["config"] = branch["config"]
        steps.append(dict(step, **extra))
    return steps


def _named_steps(steps: list[dict[str, Any]] | None, label: str) -> list[dict[str, Any]]:
    """Top-level setup or teardown operations, with ids such as ``setup.1``."""
    return [dict(step, id=str(step.get("id") or f"{label}.{i + 1}")) for i, step in enumerate(steps or [])]


def _configs_named(spec: dict[str, Any], env: dict[str, str], seed: dict[str, Any], run_config: str | None) -> set[str]:
    """Every configuration name the spec asks for, placeholders resolved where they can be."""
    raw: list[Any] = [run_config]
    raw += [op.get("config") for op in (spec.get("setup") or []) + (spec.get("ops") or [])]
    raw += [op.get("config") for op in spec.get("teardown") or []]
    for br in spec.get("branches") or []:
        raw.append(br.get("config"))
        raw += [op.get("config") for phase in ("before", "after") for op in br.get(phase) or []]
    names: set[str] = set()
    for value in raw:
        if not value:
            continue
        resolved, missing = resolve(str(value), env, seed)
        if not missing:
            names.add(str(resolved))
    return names


def check_config_defaults(client: Any, connector: str, names: set[str]) -> None:
    """Refuse a run that names a configuration flagged default while another is also default.

    Two configurations flagged default for one connector is ``INTEGRATION-13``: every operation with no
    explicit configuration fails. A second configuration used by a test must therefore not be a default.
    Runs only when the spec names a configuration and the box reports such a conflict.
    """
    if not names:
        return
    conflicts = [c for c in client.connectors.find_default_conflicts(connector) if c.connector == connector]
    if not conflicts:
        return
    flagged = {x for c in conflicts for f in c.flags for x in (f.name, f.config_id) if x}
    clash = sorted(n for n in names if n in flagged)
    if clash:
        raise HarnessError(
            f"configuration(s) {clash} of {connector} are flagged default alongside another default "
            "(INTEGRATION-13): every operation without an explicit configuration fails. Clear the extra "
            "default with pyfsr connectors.resolve_default_conflict, then rerun."
        )


def _skipped_row(run: Run, kind: str, spec: dict[str, Any], reason: str) -> dict[str, Any]:
    """A record row for a selected step that did not run because its setup did not finish."""
    if kind == "op":
        oid = str(spec.get("id") or spec["op"])
        row: dict[str, Any] = {"op": spec["op"], "version": run.version, "status": SKIPPED, "note": spec.get("note")}
        if oid != spec["op"]:
            row["id"] = oid
        row.update(reason=reason, ref=run.next_ref("op"))
        return row
    return {
        "branch": spec["name"],
        "version": run.version,
        "status": None,
        "expected_outcome": spec.get("expect_outcome"),
        "result": SKIPPED,
        "reason": reason,
        "ref": run.next_ref("run"),
    }


def _progress(kind: str, row: dict[str, Any]) -> None:
    label = row.get("id") or row.get("op") if kind == "op" else row["branch"]
    state = row.get("status") if kind == "op" else "{} ({})".format(row.get("status"), row.get("result"))
    print(f"  {kind:<7} {label:<44} {state}", flush=True)


def _selected(name: str, only: set[str] | None) -> bool:
    return only is None or name in only


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m pyfsr.connector_live", description=__doc__.split("\n")[0])
    ap.add_argument("--instance", required=True, help="pyfsr registry alias of the box (no default)")
    ap.add_argument("--repo", default=".", help="connector repo root (default: current directory)")
    ap.add_argument("--spec", default=SPEC_NAME, help="spec file, relative to the repo (default live.yaml)")
    ap.add_argument("--only", default="", help="comma-separated op ids and branch names to run")
    grp = ap.add_mutually_exclusive_group()
    grp.add_argument("--ops-only", action="store_true")
    grp.add_argument("--branches-only", action="store_true")
    ap.add_argument("--no-install", action="store_true", help="use the version already on the box")
    ap.add_argument("--no-deploy", action="store_true", help="skip the playbook compile and deploy")
    ap.add_argument("--no-record", action="store_true", help="do not write docs/live-record.json")
    ap.add_argument("--strict", action="store_true", help="fail when a status differs from the tracked record")
    ap.add_argument("--seed", default=None, help="seed JSON (default scratch/seed.json, if present)")
    ap.add_argument("--fsrpb", default=None, help="path to the fsrpb executable")
    ap.add_argument(
        "--request-timeout",
        type=float,
        default=120.0,
        help="seconds per API request (default 120; the client default of 30 is too short on a busy box)",
    )
    args = ap.parse_args(argv)

    repo = Path(args.repo).resolve()
    try:
        spec = load_spec(repo / args.spec)
        seed = load_seed(Path(args.seed) if args.seed else repo / SEED_FILE)
    except (SpecError, OSError, json.JSONDecodeError) as exc:
        print("live: " + str(exc), file=sys.stderr)
        return 2
    only = {s.strip() for s in args.only.split(",") if s.strip()} or None
    env = dict(os.environ)
    scratch = repo / "scratch"
    info_path = repo / "info.json"
    info_version = json.loads(info_path.read_text())["version"] if info_path.is_file() else "0"

    from pyfsr.instances import InstanceRegistry

    client = InstanceRegistry.load().client(args.instance)
    client.timeout = args.request_timeout  # a busy box answers the big collection listing slowly
    connector = spec["connector"]
    config_raw, _ = resolve(spec.get("config"), env, seed)
    config_name = config_raw or None

    ops: list[dict[str, Any]] = []
    branches: list[dict[str, Any]] = []
    run: Run | None = None
    try:
        try:
            version = info_version
            if not args.no_install:
                version = install_repo(client, repo, scratch, connector, info_version)
            config_found = bool(config_name) and config_on_box(client, connector, config_name)
            run = Run(client, connector, version, config_name if config_found else None, env, seed)
            run.config_missing = bool(config_name) and not config_found
            run.config_name = config_name
            check_config_defaults(client, connector, _configs_named(spec, env, seed, config_name))
            selected_ops = (
                []
                if args.branches_only
                else [o for o in spec.get("ops") or [] if _selected(str(o.get("id") or o["op"]), only)]
            )
            selected_branches = (
                [] if args.ops_only else [b for b in spec.get("branches") or [] if _selected(b["name"], only)]
            )
            setup_ok = True
            for step in _named_steps(spec.get("setup"), "setup"):
                ops.append(run_op(run, step))
                _progress("op", ops[-1])
                if ops[-1]["status"] in FAILING_OP or ops[-1]["status"] in NOT_RUN:
                    setup_ok = False  # the rest of the run needs what setup provides
                    break
            if setup_ok:
                for op in selected_ops:
                    ops.append(run_op(run, op))
                    _progress("op", ops[-1])
                if selected_branches and not args.no_deploy and spec.get("playbooks"):
                    data = compile_playbooks(repo, spec["playbooks"], scratch, args.fsrpb)
                    check_branch_collections(selected_branches, data)
                    deploy_playbooks(client, data)
                for br in selected_branches:
                    for step in _branch_steps(br, "before"):
                        ops.append(run_op(run, step))
                        _progress("op", ops[-1])
                    try:
                        branches.append(run_branch(run, br))
                        _progress("branch", branches[-1])
                    finally:
                        for step in _branch_steps(br, "after"):
                            ops.append(run_op(run, step))
                            _progress("op", ops[-1])
            else:
                reason = "setup did not finish"
                ops += [_skipped_row(run, "op", op, reason) for op in selected_ops]
                branches += [_skipped_row(run, "branch", br, reason) for br in selected_branches]
        finally:
            # teardown runs once setup has started, whatever happened above; every teardown step runs
            if run is not None:
                for step in _named_steps(spec.get("teardown"), "teardown"):
                    ops.append(run_op(run, step))
                    _progress("op", ops[-1])
    except (HarnessError, SpecError) as exc:
        print("live: " + str(exc), file=sys.stderr)
        return 1

    prior_path = repo / TRACKED_RECORD
    prior = json.loads(prior_path.read_text()) if prior_path.is_file() else None
    diffs = compare_with_prior(prior, ops)
    print(render(ops, branches, spec, diffs))
    print(f"\nconnector {connector} version {version} on box {args.instance}")

    record = build_record(spec, info_version, ops, branches)
    if only or args.ops_only or args.branches_only:
        record = merge_record(prior, record)
    if not args.no_record:
        prior_path.parent.mkdir(parents=True, exist_ok=True)
        prior_path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    local = {
        "ran_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "instance": args.instance,
        "installed_version": version,
        "details": run.local_details if run is not None else [],
        "record": record,
    }
    scratch.mkdir(parents=True, exist_ok=True)
    (repo / LOCAL_RECORD).write_text(json.dumps(local, indent=2) + "\n", encoding="utf-8")

    bad = failed(ops, branches, diffs, args.strict)
    print(f"RESULT: {'FAIL' if bad else 'PASS'}")
    return 1 if bad else 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
