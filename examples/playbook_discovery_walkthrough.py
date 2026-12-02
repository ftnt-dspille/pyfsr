#!/usr/bin/env python3
"""Run every example from the Finding Playbooks guide, live.

Proof-of-life for ``docs/source/guides/playbook-discovery.md``: each numbered
step mirrors code blocks from the guide and prints PASS / FAIL / SKIP. The
guide is **read-only** -- every call here is a search over the playbook
corpus, so the run costs nothing and nets to zero by construction (the final
steps re-count the corpus and compare it against the snapshot taken before
step one).

What is asserted, deliberately, as *properties* rather than counts: a lab box
may carry zero FortiGate playbooks, so empty results SKIP with a note while
wrongly-shaped results FAIL. Two guide claims get measured, not just echoed:

* the over-match warning -- ``find(uses_connector=...)`` must return a
  superset of the same-step-precise ``match()`` result, and combining two
  ``steps.arguments`` facets in one ``find()`` call must raise ``ValueError``;
* the recipes' per-kind counts, run exactly as the guide writes them
  (default ``limit``) *and* with a high limit, so a silently truncated recipe
  FAILS instead of undercounting on a big box.

Usage:
    python examples/playbook_discovery_walkthrough.py                  # FSR_* env
    python examples/playbook_discovery_walkthrough.py --instance lab   # registry profile
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from _walkthrough import FAIL, PASS, SKIP, Walkthrough, add_instance_arg, connect, quiet_ssl_warnings

from pyfsr.playbook_match import all_of, count, has, parse_playbook, step, trigger

# /api/3/workflows LIST rows never inline the steps collection (even with
# $relationships=true, live-verified): parse_playbook needs the full record,
# exactly as the guide's parse_playbook section says ("fetched with
# relationships so steps are inlined"). Parse-back checks therefore fetch a
# sample of hits individually instead of parsing the list rows.
SAMPLE = 6


def _full(c, pb):
    """The full /api/3/workflows record for a find() hit (steps inlined)."""
    return c.get(f"/api/3/workflows/{pb.uuid}", params={"$relationships": "true"})


def stepFindByTrigger(c, ctx: dict) -> tuple[str, str]:
    """discovery.md: find(trigger_type=..., trigger_module=...) filters exactly."""
    counts = {}
    sampled = 0
    for kind in ("on_create", "on_update", "manual"):
        hits = c.playbooks.find(trigger_type=kind, trigger_module="alerts", limit=2000)
        counts[kind] = len(hits)
        for pb in hits[:SAMPLE]:  # full-fetch a sample; the trigger kind IS the start step's type
            sampled += 1
            if trigger(kind)(parse_playbook(_full(c, pb))) is not True:
                return FAIL, f"a {kind} hit does not parse as {kind}: {pb.name!r}"
    total = sum(counts.values())
    if total == 0:
        return SKIP, "no alert-bound playbooks on this box in any of the three kinds"
    return PASS, f"per-kind counts {counts}; {sampled} sampled hits parse back to their kind"


def stepRecipeLimit(c, ctx: dict) -> tuple[str, str]:
    """discovery.md: the recipes count per kind -- as written (limit=1000) vs honest."""
    as_written = {
        kind: len(c.playbooks.find(trigger_type=kind, trigger_module="alerts", limit=1000))
        for kind in ("on_create", "on_update", "manual")
    }
    honest = {
        kind: len(c.playbooks.find(trigger_type=kind, trigger_module="alerts", limit=2000))
        for kind in ("on_create", "on_update", "manual")
    }
    if as_written != honest:
        return FAIL, f"the guide's recipe undercounts on this box: limit=1000 {as_written} vs limit=2000 {honest}"
    return PASS, f"recipe counts match at both limits: {as_written}"


def stepServerFilters(c, ctx: dict) -> tuple[str, str]:
    """discovery.md: name / name_contains / active / private / remote_executable."""
    exact = c.playbooks.find(name_contains="block", limit=200)
    for pb in exact:
        if "block" not in pb.name.lower():
            return FAIL, f"name_contains returned {pb.name!r}"
    disabled = c.playbooks.find(trigger_type="on_create", active=False, limit=200)
    for pb in disabled:
        if pb.isActive:
            return FAIL, f"active=False returned an active playbook: {pb.name!r}"
    api = c.playbooks.find(trigger_type="api_endpoint", limit=200)
    for pb in api[:SAMPLE]:  # full-fetch a sample: list rows carry no steps to parse
        if trigger("api_endpoint")(parse_playbook(_full(c, pb))) is not True:
            return FAIL, f"api_endpoint hit parses as another kind: {pb.name!r}"
    return (
        PASS,
        f"name_contains {len(exact)}, disabled {len(disabled)}, api_endpoint {len(api)} - shapes and kinds verified",
    )


def stepManualOnModule(c, ctx: dict) -> tuple[str, str]:
    """discovery.md: manual_on_module returns button labels and tied modules."""
    rows = c.playbooks.manual_on_module("alerts")
    for pb in rows:
        for key in ("label", "name", "resources", "execute_button_text"):
            if key not in pb:
                return FAIL, f"manual_on_module row is missing {key!r}: {sorted(pb)[:6]}..."
        if "alerts" not in (pb.get("resources") or []):
            return FAIL, f"a row's resources lost the queried module: {pb.get('resources')}"
    if not rows:
        return SKIP, "no manual playbooks bound to alerts on this box"
    return PASS, f"{len(rows)} rows carry label/name/resources/execute_button_text and name alerts"


def stepOverMatch(c, ctx: dict) -> tuple[str, str]:
    """discovery.md: the warning block -- server facets over-match; two facets raise."""
    # One facet per call is the rule; two on the shared JSON column raise.
    try:
        c.playbooks.find(uses_connector="fortigate", uses_operation="block_ip", limit=10)
        return FAIL, "find() allowed two steps.arguments facets in one call"
    except ValueError:
        pass
    loose = c.playbooks.find(uses_connector="fortigate", limit=2000)
    precise = c.playbooks.match(
        has(step(connector="fortigate")),
        prefilter={"uses_connector": "fortigate"},
    )
    if not len(loose) >= len(precise):
        return FAIL, f"the precise match ({len(precise)}) outran the server filter ({len(loose)})"
    if not loose:
        return SKIP, "no fortigate-referencing playbooks on this box; over-match ratio unmeasurable"
    false_positives = len(loose) - len(precise)
    pct = round(100 * false_positives / len(loose))
    return PASS, f"find {len(loose)} vs same-step-precise {len(precise)} ({pct}% over-match, as the guide warns)"


def stepMatchCounts(c, ctx: dict) -> tuple[str, str]:
    """discovery.md: quantities -- counts evaluate against the parsed shape."""
    pred = all_of(count(step(step_type="set_variable"), min=1), count(step(step_type="code_snippet"), min=1))
    hits = c.playbooks.match(pred, prefilter={"step_type": "set_variable"})
    is_setvar, is_code = step(step_type="set_variable"), step(step_type="code_snippet")
    for pb in hits:
        parsed = parse_playbook(pb)
        n_setvar = sum(1 for s in parsed.steps if is_setvar(s))
        n_code = sum(1 for s in parsed.steps if is_code(s))
        if n_setvar < 1 or n_code < 1:
            return FAIL, f"a hit fails its own predicate on recount: {pb.name!r} ({n_setvar} setvar, {n_code} code)"
    if not hits:
        return SKIP, "no playbook with both a set-variable and a code-snippet step on this box"
    return PASS, f"{len(hits)} hits recounted against the parsed shape; all satisfy the predicate"


def stepMatchAcross(c, ctx: dict) -> tuple[str, str]:
    """discovery.md: parent/child join -- a manual parent referencing a matching child."""
    parents = c.playbooks.match_across(
        trigger("manual"),
        has(step(connector="fortigate")),
    )
    for pb in parents:
        parsed = parse_playbook(pb)
        if trigger("manual")(parsed) is not True:
            return FAIL, f"a joined parent is not manual: {pb.name!r}"
        if not any(step(step_type="reference")(s) for s in parsed.steps):
            return FAIL, f"a joined parent has no reference step: {pb.name!r}"
    if not parents:
        return SKIP, "no manual playbook on this box references a fortigate-invoking child"
    return PASS, f"{len(parents)} parent(s) are manual and reference a matching child by IRI"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    add_instance_arg(parser)
    args = parser.parse_args()
    quiet_ssl_warnings()
    c = connect(args)

    wt = Walkthrough(c)
    ctx = wt.ctx
    ctx["residue"] = []

    def corpus_count() -> int:
        return len(c.playbooks.find(limit=5000))

    before = corpus_count()
    print(f"target: {c.base_url}  playbook corpus: {before}\n")

    steps: list[tuple[str, Callable]] = [
        ("find(trigger_type, trigger_module) filters exactly", stepFindByTrigger),
        ("the recipes' per-kind counts (limit check)", stepRecipeLimit),
        ("name / active / api_endpoint server filters", stepServerFilters),
        ("manual_on_module carries button labels + resources", stepManualOnModule),
        ("the over-match warning: measured, and two facets raise", stepOverMatch),
        ("match() quantities recount against the parse", stepMatchCounts),
        ("match_across joins parents to matching children", stepMatchAcross),
    ]
    wt.run(steps)
    wt.netzero("playbook corpus", [before], [corpus_count()])
    wt.flush_residue()
    return wt.finish()


if __name__ == "__main__":
    sys.exit(main())
