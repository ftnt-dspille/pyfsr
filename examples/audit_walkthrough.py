#!/usr/bin/env python3
"""Run every example from the audit trail guide (``docs/source/guides/audit.md``), live.

Proof-of-life for the guide: each step mirrors one of its code blocks and
prints PASS / FAIL / SKIP.

What runs by default and what it costs:

* READ-ONLY by design. Every call proven here only reads the audit store:
  ``operations()``, ``activities()``/``all_activities()``/``count()``,
  ``lifecycle()``, ``execution_context()``. No step writes, so there is no
  net-zero snapshot to compare and no residue to flush.
* Skipped by design: ``disable_ttl()`` and ``purge()`` -- they reconfigure or
  destroy audit retention, which is not net-zero on any box.
* Cost: none (no LLM tokens, no configuration changes).

    python examples/audit_walkthrough.py                  # FSR_* env
    python examples/audit_walkthrough.py --instance lab   # registry profile
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent))

from _walkthrough import FAIL, PASS, SKIP, Walkthrough, add_instance_arg, connect, quiet_ssl_warnings


def step_operations(c, ctx: dict) -> tuple[str, str]:
    """``client.audit.operations()`` -- the valid ``operation=`` filter values."""
    ops = c.audit.operations()
    if not isinstance(ops, list) or not ops:
        return FAIL, f"expected a non-empty list, got {ops!r}"
    ctx["operations"] = ops
    return PASS, f"{len(ops)} operations, e.g. {ops[:3]}"


def step_recent_activities(c, ctx: dict) -> tuple[str, str]:
    """``activities(limit=...)`` -- one page of the newest rows."""
    page = c.audit.activities(limit=5)
    rows = list(page.content)
    if not rows:
        return SKIP, "the audit store returned no rows (unusual but possible on a quiet box)"
    row = rows[0]
    ctx["trace_uuid"] = row.entity_uuid
    ctx["trace_type"] = row.entity_type
    return PASS, f"{len(rows)} rows; newest: {row.operation!r} by {row.user!r}"


def step_trace_one_record(c, ctx: dict) -> tuple[str, str]:
    """``all_activities(entity_uuid=...)`` + ``count(entity_uuid=...)`` -- one record's trail."""
    uuid = ctx.get("trace_uuid")
    if not uuid:
        return SKIP, "no audited entity uuid in the recent page to trace"
    everything = c.audit.all_activities(entity_uuid=uuid)
    total = c.audit.count(entity_uuid=uuid)
    if len(everything) == 0:
        return FAIL, f"all_activities returned 0 rows for entity {uuid} that activities() had audited"
    if total.total < len(everything):
        return FAIL, f"count() says {total.total} but all_activities() fetched {len(everything)}"
    kinds = sorted({r.operation for r in everything if r.operation})
    return PASS, f"{len(everything)} rows / total {total.total} for {ctx.get('trace_type')} {uuid}: {kinds[:4]}"


def _members(resp: Any) -> list[Any]:
    """Rows from any list shape: a typed HydraCollection (registry clients),
    a raw hydra envelope dict, or a bare array."""
    if isinstance(resp, list):
        return resp
    if hasattr(resp, "get"):
        rows = resp.get("hydra:member")
        if rows is None and isinstance(resp.get("data"), dict):
            rows = resp["data"].get("hydra:member")
        return rows if isinstance(rows, list) else []
    return list(resp or [])


def step_lifecycle(c, ctx: dict) -> tuple[str, str]:
    """``lifecycle()`` -- a real alert's audit entries + playbook runs, one timeline."""
    alerts = c.alerts.list(params={"$limit": 1})
    members = _members(alerts)
    if not members:
        return SKIP, "the box has no alerts to trace"
    first = members[0]
    uuid = first.get("uuid") if hasattr(first, "get") else getattr(first, "uuid", None)
    story = c.audit.lifecycle(uuid)
    if not isinstance(story.audit_count, int) or not isinstance(story.execution_count, int):
        return FAIL, f"lifecycle counts are not ints: {story.audit_count!r}/{story.execution_count!r}"
    entries = list(story.entries)
    if story.audit_count + story.execution_count > 0 and not entries:
        return FAIL, "counts claim activity but the merged timeline is empty"
    return PASS, f"{story.audit_count} audit rows + {story.execution_count} runs -> {len(entries)} entries"


def step_execution_context(c, ctx: dict) -> tuple[str, str]:
    """``execution_context()`` -- what else touched the record during a playbook run."""
    runs = c.playbooks.execution_history(limit=1)
    if not runs:
        return SKIP, "the box has no playbook executions to cross-reference"
    run = runs[0]
    story = c.audit.execution_context(run.pk, window_seconds=60)
    changes, concurrent = list(story.concurrent_changes), list(story.concurrent_runs)
    return PASS, f"run {run.pk} ({run.name!r}): {len(changes)} concurrent changes, {len(concurrent)} concurrent runs"


def step_skipped_by_design(c, ctx: dict) -> tuple[str, str]:
    """``disable_ttl()`` / ``purge()`` -- retention surgery is never net-zero."""
    return SKIP, "disable_ttl()/purge() reconfigure or destroy audit retention -- skipped by design"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    add_instance_arg(parser)
    args = parser.parse_args()
    quiet_ssl_warnings()
    wt = Walkthrough(connect(args))
    wt.run(
        [
            ("audit.operations()", step_operations),
            ("audit.activities(limit=5)", step_recent_activities),
            ("audit.all_activities/count(entity_uuid=...)", step_trace_one_record),
            ("audit.lifecycle(alert)", step_lifecycle),
            ("audit.execution_context(run)", step_execution_context),
            ("audit.disable_ttl()/purge()", step_skipped_by_design),
        ]
    )
    wt.flush_residue()
    return wt.finish()


if __name__ == "__main__":
    raise SystemExit(main())
