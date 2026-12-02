#!/usr/bin/env python3
"""Run every example from the Playbook Authoring guide, live.

Proof-of-life for ``docs/source/guides/playbook-authoring.md``: each numbered
step mirrors code blocks from the guide and prints PASS / FAIL / SKIP. The run
**nets to zero**: a scratch collection (three small playbooks -- a manual-input
validator, its do-until parent, and a no-pause stamper) is compiled, imported,
driven, versioned, and deleted again.

What runs and what it costs:

* compilation and diagnostics are offline (no network beyond the optional
  catalog warm);
* playbook runs: two parent runs (one driven with ``trigger`` + explicit
  ``answer``, one with ``wait_for_task(on_poll=...)``), each popping a
  Manual Input the run answers itself; one ``run_and_wait`` of the stamper.
  No LLM, no connectors, no appliance configuration -- except the
  ``code-snippet`` ``allow_imports`` step, which snapshots the connector's
  current default configuration first and restores it afterwards.
* playbook **versions**: two snapshots are created, diffed, the earlier one
  restored (the guide's rollback flow), and both deleted again.

Skipped by design: nothing runs against the ``code_snippet`` sandbox itself
(the guide's sandbox constraints are documented from live evidence; running a
snippet needs the Custom Code Execution system setting, which the walkthrough
does not toggle). The guide's ``import_from_file`` block is proven by
re-importing the compiled envelope of this very collection.

If a previous run crashed mid-way, its leftover collections match the family
prefix ``PyFSR Walkthrough ``; this run reports them and deletes them before
importing fresh.

Usage:
    python examples/playbook_authoring_walkthrough.py                  # FSR_* env
    python examples/playbook_authoring_walkthrough.py --instance lab   # registry profile
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
import uuid as _uuid
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from _walkthrough import FAIL, PASS, SKIP, Walkthrough, add_instance_arg, connect, note_first, quiet_ssl_warnings

FAMILY = "PyFSR Walkthrough "


def _yaml(tag: str) -> str:
    """The scratch collection: validator child + do-until parent + a stamper."""
    return f"""
collection: {FAMILY}{tag}
description: Scratch collection for the playbook authoring walkthrough (deleted at the end).
visible: true

playbooks:
  - name: WT Validate Number {tag}
    is_active: true
    steps:
      - name: Start
        type: start
        next: AskNumber

      - name: AskNumber
        type: manual_input
        title: Enter a six digit number ({tag})
        description: Please enter a number that is exactly 6 digits long.
        inputs:
          - {{name: my_number, kind: integer, label: My Number, required: true}}
        options:
          - {{option: Submit, primary: true}}
        next: Validate

      - name: Validate
        type: set_variable
        with:
          answer: "{{{{ vars.steps.AskNumber.input.my_number }}}}"
        vars:
          is_valid_number: "{{{{ (vars.answer | string | length) == 6 }}}}"
          validated_number: "{{{{ vars.answer }}}}"

  - name: WT Loop Until Six Digits {tag}
    is_active: true
    steps:
      - name: Start
        type: start
        next: CallChild

      - name: CallChild
        type: workflow_reference
        next: StampResult
        apply_async: false
        target: WT Validate Number {tag}
        retry:
          until: "{{{{ vars.steps.CallChild.is_valid_number == true }}}}"
          times: 8
          delay: 1

      - name: StampResult
        type: set_variable
        vars:
          stamped: "{{{{ vars.steps.CallChild.validated_number }}}}"

  - name: WT Stamp Greeting {tag}
    is_active: true
    steps:
      - name: Start
        type: start
        next: Stamp

      - name: Stamp
        type: set_variable
        vars:
          greeting: hello from the walkthrough
"""


def _pending_inputs(c, title: str, handled: set) -> list:
    rows = c.manual_input.list(assigned_to="all")
    return [mi for mi in rows if (mi.title or "") == title and mi.id not in handled]


def _wait_for_input(c, ctx: dict, handled: set, timeout: float = 90):
    """Block until a scratch manual input we have not handled yet appears."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rows = _pending_inputs(c, ctx["mi_title"], handled)
        if rows:
            return rows[0]
        time.sleep(2)
    return None


def stepCompileOffline(c, ctx: dict) -> tuple[str, str]:
    """authoring.md: compile first (offline), inspect ok/names, format diagnostics."""
    result = c.workflow_collections.compile_yaml(ctx["yaml"], refresh_catalog=False)
    if not result.ok:
        return FAIL, f"the scratch collection did not compile: {[str(d) for d in result.blocking][:2]}"
    if result.collection_names != [ctx["collection"]]:
        return FAIL, f"collection_names mismatch: {result.collection_names}"
    if len(result.playbook_names) != 3:
        return FAIL, f"expected 3 playbooks, got {result.playbook_names}"
    # The diagnostics path: something that won't import formats a helpful message.
    bad_yaml = (
        "collection: bad\ndescription: x\n"
        "playbooks:\n  - name: x\n    steps:\n      - name: A\n        type: teleport\n"
    )
    bad = c.workflow_collections.compile_yaml(bad_yaml)
    if bad.ok:
        return FAIL, "an unknown step type compiled clean; the diagnostics path is unprovable"
    from pyfsr.authoring import format_diagnostic

    text = format_diagnostic(bad.blocking[0]) if bad.blocking else ""
    if not text.strip():
        return FAIL, "format_diagnostic produced nothing for a blocking error"
    ctx["compiled"] = result
    return PASS, f"offline compile ok ({result.playbook_names}); bad YAML blocked with: {text.splitlines()[0][:60]}"


def stepImport(c, ctx: dict) -> tuple[str, str]:
    """authoring.md: import_from_yaml compiles and imports in one call."""
    created = c.workflow_collections.import_from_yaml(ctx["yaml"])
    names = {col["name"] for col in created}
    if ctx["collection"] not in names:
        return FAIL, f"the import did not return our collection: {names}"
    ours = [col for col in created if col["name"] == ctx["collection"]][0]
    ctx["collection_uuid"] = ours["uuid"]
    return PASS, f"imported collection {ours['uuid'][:8]} with {len(created)} collection(s) returned"


def stepRunAndWait(c, ctx: dict) -> tuple[str, str]:
    """authoring.md: run_and_wait returns a RunResult with status/steps/failure."""
    result = c.playbooks.run_and_wait(ctx["simple"], timeout=90)
    if not result.succeeded or result.status != "finished":
        return FAIL, f"the stamper did not succeed: status={result.status!r} failure={result.failure}"
    if not result.steps:
        return FAIL, "RunResult.steps is empty"
    line = {s.name: s.status for s in result.steps}
    if line.get("Stamp") != "finished":
        return FAIL, f"the Stamp step did not finish: {line}"
    if result.failure is not None:
        return FAIL, f"succeeded but failure is set: {result.failure}"
    slow = result.slow_steps  # the guide's field exists (empty for this fast run)
    if slow:
        return FAIL, f"slow_steps populated on a fast run: {slow}"
    return PASS, f"RunResult: status={result.status}, steps={line}, children={len(result.children)}"


def stepTriggerShapes(c, ctx: dict) -> tuple[str, str]:
    """authoring.md: trigger() returns task_id (scalar) and task_ids (list)."""
    resp = c.playbooks.trigger(ctx["parent"])
    task_id = resp["task_id"] if isinstance(resp, dict) else resp.task_id
    task_ids = resp["task_ids"] if isinstance(resp, dict) else resp.task_ids
    if not task_id or not isinstance(task_ids, list) or task_id not in task_ids:
        return FAIL, f"trigger shapes wrong: task_id={task_id!r} task_ids={task_ids!r}"
    ctx["task_id"] = task_id
    return PASS, f"task_id {str(task_id)[:8]}... and task_ids list agree"


def stepDriveManualInput(c, ctx: dict) -> tuple[str, str]:
    """authoring.md: answer(by_title=...) resumes; run_tree + step_status read the run."""
    handled = {mi.id for mi in _pending_inputs(c, ctx["mi_title"], set())}  # ignore stale rows
    for bad in (12, 345):
        mi = _wait_for_input(c, ctx, handled)
        if mi is None:
            return FAIL, f"no manual input appeared for the wrong answer {bad}"
        handled.add(mi.id)
        c.manual_input.answer(bad, by_title=ctx["mi_title"])
    mi = _wait_for_input(c, ctx, handled)
    if mi is None:
        return FAIL, "no manual input appeared for the correct answer"
    handled.add(mi.id)
    c.manual_input.answer(654321, by_title=ctx["mi_title"])  # the guide's exact call shape
    tree = c.playbooks.wait_for_task(ctx["task_id"], timeout=120)
    if tree.status != "finished":
        ctx["residue"].append(f"parent run {ctx['task_id']} ended {tree.status}")
        return FAIL, f"the parent did not finish after the valid answer: {tree.status}"
    if c.playbooks.step_status(tree.pk, "StampResult") != "finished":
        return FAIL, "StampResult did not finish (a broken child-output reference would fail it)"
    leftover = _wait_for_input(c, ctx, handled, timeout=8)
    if leftover is not None:
        return FAIL, "an extra prompt appeared - the do-until loop did not exit"
    return PASS, "wrong/wrong/right drove the loop; StampResult finished; no dangling prompt"


def stepWaitForTaskOnPoll(c, ctx: dict) -> tuple[str, str]:
    """authoring.md: wait_for_task(on_poll=...) acts mid-flight (answers while awaiting)."""
    resp = c.playbooks.trigger(ctx["parent"])
    task_id = resp["task_id"] if isinstance(resp, dict) else resp.task_id

    def on_poll(p):
        if p.tree.status == "awaiting":
            return c.manual_input.answer(654321, by_title=ctx["mi_title"])
        return None

    tree = c.playbooks.wait_for_task(task_id, timeout=120, on_poll=on_poll)
    if tree.status != "finished":
        ctx["residue"].append(f"on_poll run {task_id} ended {tree.status}")
        return FAIL, f"the on_poll-driven run ended {tree.status!r}"
    answered = c.playbooks.step_status(tree.pk, "StampResult")
    if answered != "finished":
        return FAIL, f"StampResult status after the on_poll run: {answered!r}"
    return PASS, "wait_for_task answered the gate from on_poll; the run finished"


def stepVersions(c, ctx: dict) -> tuple[str, str]:
    """authoring.md: snapshots -- create, list, diff, restore, delete."""
    tag = ctx["tag"]
    v1 = c.playbooks.create_version(ctx["simple"], note=f"wt-v1 {tag}")
    # Mutate a step so the two snapshots differ (the diff reads step arguments).
    raw = c.playbooks.get_definition(ctx["simple"], relationships=True)
    steps = raw["steps"]
    stamp = next(s for s in steps if s.get("name") == "Stamp")
    stamp["arguments"]["greeting"] = f"changed for v2 {tag}"
    c.playbooks.update(raw["uuid"], steps=steps)
    v2 = c.playbooks.create_version(ctx["simple"], note=f"wt-v2 {tag}")
    versions = c.playbooks.list_versions(ctx["simple"])
    notes = [v.note for v in versions]
    if notes[:2] != [f"wt-v2 {tag}", f"wt-v1 {tag}"]:
        return FAIL, f"list_versions order/notes unexpected: {notes[:3]}"
    d = c.playbooks.diff_versions(v1, v2)
    if d.is_clean or not d.changed:
        return FAIL, f"the diff did not see the step change: clean={d.is_clean} changed={d.changed}"
    c.playbooks.restore_version(ctx["simple"], v1.uuid)
    restored = c.playbooks.get_definition(ctx["simple"], relationships=True)
    rstamp = next(s for s in restored["steps"] if s.get("name") == "Stamp")
    if rstamp["arguments"]["greeting"] != "hello from the walkthrough":
        return FAIL, f"restore_version did not roll back the step: {rstamp['arguments']}"
    for v in (v1, v2):
        c.playbooks.delete_version(v.uuid)
    remaining = [v.note for v in c.playbooks.list_versions(ctx["simple"]) if v.note and "wt-v" in v.note]
    if remaining:
        ctx["residue"].append(f"snapshots remain on {ctx['simple']!r}: {remaining}")
    return PASS, f"v1/v2 snapshotted, diff saw {len(d.changed)} step change(s), restore rolled back, versions deleted"


def stepAllowImports(c, ctx: dict) -> tuple[str, str]:
    """authoring.md: the sandbox gate -- allow_imports on the code-snippet config."""
    rows = c.connectors.list_configurations(connector="code-snippet", page_size=100)
    if not rows:
        return SKIP, "code-snippet is not installed (or has no configuration) on this box"
    default_cfg = next((r for r in rows if r.name == "default" or r.default), None)
    if default_cfg is None:
        return SKIP, f"no default configuration to snapshot: {[r.name for r in rows]}"
    ctx["cs_backup_config"] = dict(default_cfg.config or {})
    c.connectors.upsert_configuration(
        "code-snippet", {"allow_imports": True}, name="default", default=True, validate=False
    )
    after = c.connectors.list_configurations(connector="code-snippet", page_size=100)
    cur = next((r for r in after if r.name == default_cfg.name), None)
    if cur is None or (cur.config or {}).get("allow_imports") is not True:
        return FAIL, f"the upsert did not take: {(cur.config if cur else None)}"
    return PASS, "allow_imports=True upserted on the default config and read back (restored in cleanup)"


def stepImportFromFile(c, ctx: dict) -> tuple[str, str]:
    """authoring.md: importing an existing export -- no compiler needed."""
    result = ctx.get("compiled")
    if result is None:
        return SKIP, "the offline compile step did not run"
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
        json.dump(result.fsr_json, fh)
        path = fh.name
    created = c.workflow_collections.import_from_file(path, replace=True)
    names = {col["name"] for col in created}
    if ctx["collection"] not in names:
        return FAIL, f"import_from_file did not return our collection: {names}"
    Path(path).unlink(missing_ok=True)
    return PASS, "the compiled envelope re-imported from a file via import_from_file(replace=True)"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    add_instance_arg(parser)
    args = parser.parse_args()
    quiet_ssl_warnings()
    c = connect(args)

    wt = Walkthrough(c, traceback=args.traceback)
    ctx = wt.ctx
    ctx["residue"] = []
    tag = _uuid.uuid4().hex[:8]
    ctx["tag"] = tag
    ctx["yaml"] = _yaml(tag)
    ctx["collection"] = f"{FAMILY}{tag}"
    ctx["parent"] = f"WT Loop Until Six Digits {tag}"
    ctx["simple"] = f"WT Stamp Greeting {tag}"
    ctx["mi_title"] = f"Enter a six digit number ({tag})"

    # Baselines + leftover sweep (a previous crashed run's collections).
    def collection_names() -> list[str]:
        return sorted(col["name"] for col in c.workflow_collections.list())

    def corpus_count() -> int:
        return len(c.playbooks.find(limit=5000))

    before_collections, before_corpus = collection_names(), corpus_count()
    leftovers = [name for name in before_collections if name.startswith(FAMILY)]
    for name in leftovers:
        col = next(col for col in c.workflow_collections.list() if col["name"] == name)
        c.workflow_collections.delete(col["uuid"], hard=True)
    if leftovers:
        before_collections = collection_names()
    print(f"target: {c.base_url}  collections: {len(before_collections)}  corpus: {before_corpus}")
    if leftovers:
        print(f"swept {len(leftovers)} leftover walkthrough collection(s) from an earlier crashed run\n")

    steps: list[tuple[str, Callable]] = [
        ("compile offline + format a blocking diagnostic", stepCompileOffline),
        ("import_from_yaml deploys the collection", stepImport),
        ("run_and_wait returns the RunResult fields", stepRunAndWait),
        ("trigger() task_id / task_ids shapes", stepTriggerShapes),
        ("answer(by_title=...) drives the do-until loop", stepDriveManualInput),
        ("wait_for_task(on_poll=...) answers mid-flight", stepWaitForTaskOnPoll),
        ("versions: create / list / diff / restore / delete", stepVersions),
        ("code-snippet allow_imports upsert (config snapshotted)", stepAllowImports),
        ("import_from_file re-imports the compiled envelope", stepImportFromFile),
    ]
    wt.run(steps)

    # Cleanup: restore the code-snippet config, delete the collection + versions.
    backup = ctx.get("cs_backup_config")
    if backup is not None:
        try:  # re-upsert the captured field map: restores allow_imports AND everything else
            c.connectors.upsert_configuration("code-snippet", backup, name="default", default=True, validate=False)
        except Exception as exc:  # noqa: BLE001
            ctx["residue"].append(f"code-snippet config restore failed: {note_first(exc, limit=2)}")
    coll_uuid = ctx.get("collection_uuid")
    if coll_uuid:
        try:
            c.workflow_collections.delete(coll_uuid, hard=True)
        except Exception as exc:  # noqa: BLE001
            ctx["residue"].append(f"collection {coll_uuid} delete failed: {note_first(exc, limit=2)}")

    wt.netzero("collections", before_collections, collection_names())
    wt.netzero("playbook corpus", [before_corpus], [corpus_count()])
    wt.flush_residue()
    return wt.finish()


if __name__ == "__main__":
    sys.exit(main())
