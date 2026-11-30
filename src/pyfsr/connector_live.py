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
    ops:
      - op: fetch_indicator
        id: fetch_indicator_ips               # optional; defaults to op
        params: {region: Worldwide}
        expect: ok                            # ok | error (an expected refusal)
        expect_error: "404"                   # optional: with expect: error, the refusal must carry this text
        config: "Office 365 Feed Bad Secret"  # optional: this operation's own configuration
        retry_seconds: 0                      # keep retrying a not-yet-visible object
        delay_seconds: 0                      # wait before the call (Graph replication lag)
        note: "IP feed"
        requires: [SOME_ENV]                  # extra env names that must be set
    branches:
      - name: incremental
        playbook: "Office 365 feed - Incremental indicator pull"
        collection: "SOC Use Cases (lab)"     # optional, disambiguates the name
        inputs: {}
        env: {}
        answers: {"Approve": 0}               # exact prompt title or input name -> answer
        before: [ {op: ..., params: {...}} ]  # operations run before the branch
        after: [ {op: ..., params: {...}} ]   # operations run after it, even on failure
        expect_status: finished               # default finished
        expect_step: "Fetch"                  # optional step that must finish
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

import yaml

SPEC_NAME = "live.yaml"
TRACKED_RECORD = Path("docs") / "live-record.json"
LOCAL_RECORD = Path("scratch") / "live-record.json"
SEED_FILE = Path("scratch") / "seed.json"
PLACEHOLDER = re.compile(r"\$\{([A-Za-z0-9_.:\-]+)\}")

NEEDS = "needs-provisioning"
FAILING_OP = {"error", "unexpected-success"}
FAILING_BRANCH = {"failed"}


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
    for i, op in enumerate(spec.get("ops") or []):
        if not isinstance(op, dict) or not op.get("op"):
            raise SpecError(f"ops[{i}] needs an 'op' key")
        oid = str(op.get("id") or op["op"])
        if oid in ids:
            raise SpecError(f"duplicate op id {oid!r}")
        ids.add(oid)
        if op.get("expect", "ok") not in ("ok", "error"):
            raise SpecError(f"op {oid!r}: expect must be 'ok' or 'error'")
    names: set[str] = set()
    for i, br in enumerate(spec.get("branches") or []):
        if not isinstance(br, dict) or not br.get("name") or not br.get("playbook"):
            raise SpecError(f"branches[{i}] needs 'name' and 'playbook'")
        for phase in ("before", "after"):
            for step in br.get(phase) or []:
                if not isinstance(step, dict) or not step.get("op"):
                    raise SpecError(f"branch {br['name']!r}: {phase} entries need an 'op' key")
        if br["name"] in names or br["name"] in ids:
            raise SpecError(f"duplicate name {br['name']!r}")
        names.add(br["name"])
    return spec


def load_seed(path: Path | None) -> dict[str, Any]:
    if path is None or not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise SpecError(f"{path} must hold a JSON object")
    return data


def resolve(value: Any, env: dict[str, str], seed: dict[str, Any]) -> tuple[Any, list[str]]:
    """Substitute placeholders through a nested value. Returns (value, missing names)."""
    missing: list[str] = []

    def sub(text: str) -> str:
        def repl(match: re.Match[str]) -> str:
            key = match.group(1)
            if key.startswith("seed:"):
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


def _attempt(run: Run, op: str, params: dict[str, Any], config_name: str | None = None) -> tuple[bool, Any, str | None]:
    """One execute call. ``config_name`` (an operation's own ``config:``) overrides the run's configuration."""
    config = run.config if config_name is None else config_name
    try:
        out = run.client.connectors.execute(run.connector, op, version=run.version, config=config, params=params)
    except Exception as exc:  # noqa: BLE001 - connector and transport errors are data here
        return False, None, f"{type(exc).__name__}: {exc}"  # full text: expect_error matches it
    status = getattr(out, "status", None)
    if str(status or "Success").lower() != "success":
        return False, None, str(getattr(out, "message", None) or status)
    return True, getattr(out, "data", out), None


def run_op(run: Run, spec: dict[str, Any]) -> dict[str, Any]:
    """Execute one declared operation and return its record row."""
    op = spec["op"]
    oid = str(spec.get("id") or op)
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
    values, missing = resolve(declared, run.env, run.seed)
    missing = sorted(set(missing) | set(_missing_requires(spec.get("requires") or [], run.env)))
    if missing:
        row.update(status=NEEDS, reason="missing: " + ", ".join(missing))
        return row
    op_config = values.get("config") or None
    if not run.config_available(op_config):
        name = op_config or run.config_name
        row.update(status=NEEDS, reason=f"configuration {name!r} is not on the box")
        return row
    if spec.get("delay_seconds"):
        run.sleep(float(spec["delay_seconds"]))  # Graph replicas lag a state change
    ok, _data, detail = _attempt(run, op, values["params"], op_config)
    retry = int(spec.get("retry_seconds") or 0)
    deadline = time.time() + retry
    while not ok and retry and time.time() < deadline:
        run.sleep(5)
        ok, _data, detail = _attempt(run, op, values["params"], op_config)
    row["status"] = classify_op(ok, spec.get("expect", "ok"))
    want_text = spec.get("expect_error")
    if row["status"] == "expected-error" and want_text and str(want_text).lower() not in (detail or "").lower():
        # a refusal of another kind (a configuration fault, a 500) is not the refusal the test declares.
        # The text stays out of the tracked record: it can carry tenant values.
        row["status"] = "error"
        row["reason"] = "refused, but not with the declared text"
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
        col = next((c for c in run.client.workflow_collections.list() if _field(c, "name") == collection), None)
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
    values, missing = resolve({k: spec.get(k) or {} for k in ("inputs", "env", "answers")}, run.env, run.seed)
    missing = sorted(set(missing) | set(_missing_requires(spec.get("requires") or [], run.env)))
    if missing:
        row.update(result=NEEDS, reason="missing: " + ", ".join(missing))
        return row
    if run.config_missing:
        row.update(result=NEEDS, reason=f"configuration {run.config_name!r} is not on the box")
        return row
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
    row.update(status=status, result="live" if passed else "failed")
    if not passed:
        row["reason"] = step_note or (f"expected {want}, got {status}")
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
    if status != "Import Complete":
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


def build_record(
    spec: dict[str, Any], version: str, ops: list[dict[str, Any]], branches: list[dict[str, Any]]
) -> dict[str, Any]:
    """The tracked record. No timestamps, box names, primary keys or secrets."""
    record: dict[str, Any] = {
        "connector": spec["connector"],
        "version": version,
        "ops_total": len(ops),
        "ops": [
            {k: v for k, v in r.items() if k in ("op", "id", "version", "status", "note", "ref", "reason")} for r in ops
        ],
        "branches": [
            {
                k: v
                for k, v in r.items()
                if k in ("branch", "version", "status", "expected_outcome", "result", "ref", "reason")
            }
            for r in branches
        ],
        "not_live_testable": [{"item": n["item"], "reason": n["reason"]} for n in spec.get("not_live_testable") or []],
    }
    return record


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
        if r["status"] == NEEDS or not old.get(key):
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
    if diffs:
        parts.append("DIFFERS FROM TRACKED RECORD")
        parts += ["  " + d for d in diffs]
    counts: dict[str, int] = {}
    for r in ops:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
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
    """The branch's before/after operations, with ids that name the branch and phase."""
    steps = []
    for i, step in enumerate(branch.get(phase) or []):
        steps.append(dict(step, id=str(step.get("id") or f"{branch['name']}.{phase}.{i + 1}")))
    return steps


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

    try:
        version = info_version
        if not args.no_install:
            version = install_repo(client, repo, scratch, connector, info_version)
        config_found = bool(config_name) and config_on_box(client, connector, config_name)
        run = Run(client, connector, version, config_name if config_found else None, env, seed)
        run.config_missing = bool(config_name) and not config_found
        run.config_name = config_name
        ops: list[dict[str, Any]] = []
        branches: list[dict[str, Any]] = []
        if not args.branches_only:
            for op in spec.get("ops") or []:
                if _selected(str(op.get("id") or op["op"]), only):
                    ops.append(run_op(run, op))
                    _progress("op", ops[-1])
        if not args.ops_only:
            todo = [b for b in spec.get("branches") or [] if _selected(b["name"], only)]
            if todo and not args.no_deploy and spec.get("playbooks"):
                data = compile_playbooks(repo, spec["playbooks"], scratch, args.fsrpb)
                check_branch_collections(todo, data)
                deploy_playbooks(client, data)
            for br in todo:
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
    except (HarnessError, SpecError) as exc:
        print("live: " + str(exc), file=sys.stderr)
        return 1

    prior_path = repo / TRACKED_RECORD
    prior = json.loads(prior_path.read_text()) if prior_path.is_file() else None
    diffs = compare_with_prior(prior, ops)
    print(render(ops, branches, spec, diffs))
    print(f"\nconnector {connector} version {version} on box {args.instance}")

    record = build_record(spec, info_version, ops, branches)
    if not args.no_record:
        prior_path.parent.mkdir(parents=True, exist_ok=True)
        prior_path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    local = {
        "ran_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "instance": args.instance,
        "installed_version": version,
        "details": run.local_details,
        "record": record,
    }
    scratch.mkdir(parents=True, exist_ok=True)
    (repo / LOCAL_RECORD).write_text(json.dumps(local, indent=2) + "\n", encoding="utf-8")

    bad = failed(ops, branches, diffs, args.strict)
    print(f"RESULT: {'FAIL' if bad else 'PASS'}")
    return 1 if bad else 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
