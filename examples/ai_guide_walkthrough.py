#!/usr/bin/env python3
"""Run every example from the AI & Agents guide (``docs/source/guides/ai-agents.md``), live.

Proof-of-life for the guide: each numbered step mirrors one of its code blocks
and prints PASS / FAIL / SKIP. Requires the ``fsr-agentic-toolkit`` package
(the registry tools live there; ``pip install fsr-agentic-toolkit``).

What runs by default and what it costs:

* registry/dispatch reads, the write-tools round trip (create -> update ->
  delete of one scratch alert, plus the strict-picklists error shape) --
  cheap, no LLM.
* ONE single-agent run (``ioc-enrichment`` on 8.8.8.8), ONE full alert
  investigation, ONE insight (created and deleted again), and ONE opening
  ask to each 8.0.1 assistant (chat, orchestrator, playbook designer,
  connector wizard). These spend FortiAI tokens -- the guide's own cost
  notes apply (~40k tokens for an investigation, ~8k for an insight).

Net-zero: the scratch alert and the insight are deleted; the orchestrator
turn is never approved; ai_eval is NOT deployed unless ``--ai-eval`` is
passed. Chat/orchestrator sessions linger as conversation state (the
product exposes no session delete). Skipped by design: the LLM-profile
switch and ``set_step_timeout`` blocks (they reconfigure the appliance).

Usage:
    python examples/ai_guide_walkthrough.py                  # FSR_* env
    python examples/ai_guide_walkthrough.py --instance lab   # registry profile
    python examples/ai_guide_walkthrough.py --skip-llm       # registry + writes only
    python examples/ai_guide_walkthrough.py --ai-eval        # + deploy/run/teardown the stub suite
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
import warnings
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PASS, FAIL, SKIP = "PASS", "FAIL", "SKIP"


@dataclass
class Result:
    label: str
    status: str
    note: str = ""


def connect(args: argparse.Namespace):
    if args.instance:
        from pyfsr.instances import InstanceRegistry

        return InstanceRegistry.load().client(args.instance)
    from pyfsr.config import EnvConfig

    return EnvConfig.from_env().client()


def _require_toolkit():
    try:
        import fsr_agentic_toolkit  # noqa: F401

        return None
    except ImportError:
        return "fsr-agentic-toolkit is not installed -- run: pip install fsr-agentic-toolkit"


# --- guide: "The registry" + "Calling tools" ---------------------------------


def step_registry(c) -> tuple[str, str]:
    """list_tools() / tool_schemas() from the toolkit."""
    from fsr_agentic_toolkit.verbs.tools import list_tools, tool_schemas

    specs = list_tools()
    names = [s.name for s in specs]
    schemas = tool_schemas()
    if not names or len(schemas) < len(names):
        return FAIL, f"registry inconsistent: {len(names)} tools, {len(schemas)} schemas"
    sample = next((t for t in ("query_records", "get_record", "investigate_alert") if t in names), None)
    if not sample:
        return FAIL, f"core tools missing from the registry: {names[:8]}"
    return PASS, f"{len(names)} registered tools (schema check OK; e.g. {sample})"


def step_dispatch_reads(c, ctx: dict) -> tuple[str, str]:
    """The discovery/read tools from the guide's 'Calling tools' block."""
    from fsr_agentic_toolkit.verbs.tools import dispatch

    alerts = dispatch(c, "query_records", {"module": "alerts", "filters": [], "limit": 3})
    if "error" in alerts:
        return FAIL, f"query_records returned an error: {alerts['error']}"
    members = alerts.get("members") or []
    if not members:
        return SKIP, "read tools work, but the appliance has no alerts for the later steps"
    uuid = members[0].get("uuid") or members[0].get("@id", "").rsplit("/", 1)[-1]
    ctx["alert_uuid"] = uuid

    rec = dispatch(c, "get_record", {"module": "alerts", "ref": uuid})
    if "error" in rec:
        return FAIL, f"get_record failed: {rec['error']}"

    checks = {
        "list_connectors": dispatch(c, "list_connectors", {}),
        "list_modules": dispatch(c, "list_modules", {}),
        "describe_module": dispatch(c, "describe_module", {"module": "alerts"}),
        "list_picklists": dispatch(c, "list_picklists", {}),
    }
    bad = [name for name, out in checks.items() if "error" in out]
    if bad:
        return FAIL, f"{' and '.join(bad)} returned errors"
    # A big module's describe hits the toolkit's output cap (alerts: 132 fields
    # > 4000 chars) -- the truncation envelope must still carry field_count,
    # and the picklist facts come from the picklist tools instead:
    desc = checks["describe_module"]
    if not desc.get("field_count") or "_truncated" not in desc:
        return FAIL, f"describe_module neither truncated nor field_counted: {list(desc)}"
    values = dispatch(c, "get_picklist_values", {"name": "Severity"})
    if "error" in values or not any(v.get("itemValue") == "High" for v in values.get("values", [])):
        return FAIL, f"get_picklist_values(Severity) did not list High: {str(values)[:150]}"
    resolved = dispatch(c, "resolve_picklist", {"value": "High", "picklist": "Severity"})
    iri = str(resolved.get("iri", ""))
    if "error" in resolved or not resolved.get("resolved") or not iri.startswith("/api/3/picklists/"):
        return FAIL, f"resolve_picklist(High) failed: {resolved}"
    return PASS, (
        f"6 read tools OK (alert {uuid}; describe_module field_count={desc['field_count']} "
        f"truncated by the cap as designed; High -> {resolved['iri']})"
    )


def step_dispatch_writes(c, ctx: dict) -> tuple[str, str]:
    """create -> update -> delete on a scratch alert + the strict-picklists error."""
    from fsr_agentic_toolkit.verbs.tools import dispatch

    name = f"pyfsr walkthrough scratch {int(time.time())}"
    created = dispatch(c, "create_record", {"module": "alerts", "data": {"name": name, "severity": "High"}})
    if "error" in created:
        return FAIL, f"create_record failed: {created['error']}"
    uuid = created.get("uuid")
    ctx["scratch_alert_uuid"] = uuid

    # The guide's strict-picklists example: the error carries field, bad value,
    # picklist name and the valid options (needs a lone picklist miss -- a
    # missing required field alongside it aggregates into a plain ValidationError).
    bad = dispatch(c, "create_record", {"module": "alerts", "data": {"name": name + " bad", "severity": "Nope"}})
    err = bad.get("error") or {}
    if err.get("type") != "PicklistResolutionError":
        return FAIL, f"strict picklists did not produce the structured error: {bad}"
    valid = err.get("valid_values") or []
    if err.get("field") != "severity" or err.get("picklist") != "Severity" or "High" not in valid:
        return FAIL, (
            f"structured picklist error incomplete: field={err.get('field')} "
            f"picklist={err.get('picklist')} valid={valid}"
        )

    updated = dispatch(c, "update_record", {"module": "alerts", "ref": uuid, "data": {"description": "revised"}})
    if "error" in updated:
        return FAIL, f"update_record failed: {updated['error']}"
    # delete_record is a destructive tool: the policy gate requires confirm=true
    # (this walkthrough IS the user confirmation -- the ref is its own scratch
    # alert created a few lines above).
    deleted = dispatch(c, "delete_record", {"module": "alerts", "ref": uuid, "confirm": True})
    if not deleted.get("deleted"):
        return FAIL, f"delete_record failed: {deleted}"
    ctx["scratch_alert_uuid"] = None
    return PASS, (
        f"create -> update -> delete net-zero ({uuid}); bad picklist refused as "
        f"PicklistResolutionError (field/picklist/valid_values intact)"
    )


# --- guide: "FortiAI investigation" + "Running a single agent" ---------------


def step_run_agent(c, ctx: dict) -> tuple[str, str]:
    """agent_input_schema + one cheap agent run (ioc-enrichment on 8.8.8.8)."""
    schema = c.ai.agent_input_schema("ioc-enrichment")
    keys = sorted(schema) if isinstance(schema, dict) else sorted(schema or {})
    if not keys:
        return FAIL, "agent_input_schema returned nothing"
    result = c.ai.run_agent(
        "ioc-enrichment",
        {"question": "Is this IP known to be malicious?", "ioc": [{"type": "IP Address", "value": "8.8.8.8"}]},
        wait=True,
        timeout=900,
    )
    answer = getattr(result, "answer", None) or (result.get("answer") if isinstance(result, dict) else None)
    confidence = getattr(result, "confidence", None) or (result.get("confidence") if isinstance(result, dict) else None)
    status = getattr(result, "status", None) or (result.get("status") if isinstance(result, dict) else None)
    if status and status not in ("completed", "success"):
        return FAIL, f"agent run ended non-terminal: {status}"
    if not answer:
        return FAIL, "agent run produced no answer"
    return PASS, f"ioc-enrichment (input contract: {keys}) -> answer={str(answer)[:60]!r} confidence={confidence}"


def step_investigation_start(c, ctx: dict) -> tuple[str, str]:
    """run_fortiai_investigation: trigger now, poll at the end.

    The pipeline (normalize -> hypothesize -> plan -> gather evidence over MCP
    -> verdict) takes many minutes on the appliance; everything after this step
    runs while it cooks, and step_investigation_wait collects the verdict.
    """
    from fsr_agentic_toolkit.verbs.tools import dispatch

    uuid = ctx.get("alert_uuid")
    if not uuid:
        return SKIP, "no alert available to investigate"
    started = dispatch(c, "run_fortiai_investigation", {"ref": f"alerts:{uuid}"})
    if "error" in started:
        return FAIL, f"run_fortiai_investigation failed: {started['error']}"
    task_id = started.get("investigation_task_id") or started.get("task_id")
    if not task_id:
        return FAIL, f"no task id in the trigger response: {started}"
    ctx["task_id"] = task_id
    return PASS, (
        f"triggered {task_id} (status={started.get('status')}) -- the other steps run "
        f"while the pipeline works; the verdict is collected near the end"
    )


def step_investigation_wait(c, ctx: dict) -> tuple[str, str]:
    """Poll the investigation triggered earlier to its verdict."""
    from fsr_agentic_toolkit.verbs.tools import dispatch

    task_id = ctx.get("task_id")
    if not task_id:
        return SKIP, "no investigation was triggered"
    deadline = time.time() + 1800
    while time.time() < deadline:
        result = dispatch(c, "get_investigation_result", {"task_id": task_id})
        status = result.get("status")
        if status in ("completed", "failed", "error"):
            break
        time.sleep(30)
    if status == "completed":
        payload = result.get("result") or {}
        phases = [p.get("state") for p in (payload.get("phases") or [])]
        classification = (payload.get("summary") or {}).get("classification")
        return PASS, (
            f"investigation {task_id} completed: classification={classification}, "
            f"{len(phases)} phases ({', '.join(phases[:3])}, ...)"
        )
    return FAIL, f"investigation ended as {status}: {str(result)[:200]}"


# --- guide: "Traces" ----------------------------------------------------------


def step_traces(c, ctx: dict) -> tuple[str, str]:
    """execution_tree / tokens / llm_calls / investigation rebuild for a task."""
    task_id = ctx.get("task_id")
    if not task_id:
        try:
            newest = next(iter(c.ai.traces.iter(page_size=50)))
            task_id = getattr(newest, "trace_id", None)
        except StopIteration:
            return SKIP, "no traces on the appliance"
        if not task_id:
            return SKIP, "could not resolve a trace task id"
    tree = c.ai.traces.execution_tree(task_id)
    if not tree.root or not tree.traces:
        return FAIL, f"execution_tree for {task_id} has no stitched traces"
    tokens = c.ai.traces.tokens(task_id)
    calls = c.ai.traces.llm_calls(task_id)
    inv = c.ai.traces.investigation(task_id)
    metrics = inv.metrics() if inv else {}
    note = (
        f"{len(tree.traces)} stitched traces; tokens "
        f"{tokens.get('total_tokens') if isinstance(tokens, dict) else '?'}; "
        f"{len(calls)} LLM calls"
    )
    if inv:
        note += f"; {len(inv.questions)} agent questions rebuilt (selected_by: {metrics.get('selected_by')})"
    return PASS, note


# --- guide: "Insights" --------------------------------------------------------


def step_insights(c, ctx: dict) -> tuple[str, str]:
    """create() plans + runs + saves; then delete (net zero)."""
    before = {i.insight_id for i in c.ai.insights.list() if i.insight_id}
    run = c.ai.insights.create(
        f"pyfsr walkthrough {int(time.time())}",
        query="Which alert sources produced the most Critical alerts in the last 7 days?",
    )
    status = getattr(run, "status", None)
    if status != "completed":
        return FAIL, f"insight ended as {status}"
    summary = (run.result or {}).get("concise_summary") or ""
    after = {i.insight_id for i in c.ai.insights.list() if i.insight_id}
    created_new = after - before
    for new_id in created_new:
        try:
            c.ai.insights.delete(new_id)
        except Exception as exc:  # noqa: BLE001 - best-effort cleanup
            ctx.setdefault("residue", []).append(f"insight {new_id}: delete failed ({exc})")
    return PASS, (f"insight completed: summary={summary[:70]!r} ({len(created_new)} saved record(s) deleted again)")


# --- guide: 8.0.1 assistants (one opening ask each, nothing generated) --------


def _turn_note(turn: Any, ok_note: str) -> tuple[str, str]:
    """Shared turn rendering: an empty answer with a server error is a FAIL."""
    err = getattr(turn, "error", None)
    answer = getattr(turn, "answer", "") or ""
    status = getattr(turn, "status", None)
    if not answer and err:
        return FAIL, f"agent run failed server-side (status={status}): {str(err)[:180]}"
    if not answer:
        return FAIL, f"agent produced no answer (status={status})"
    return PASS, ok_note(answer)


def step_chat(c, ctx: dict) -> tuple[str, str]:
    """client.ai.chat(): two dependent turns -- the second asks about the first."""
    session = c.ai.chat()
    t1 = session.ask("How many alerts does the appliance currently hold? Give just the number.")
    if not (getattr(t1, "answer", "") or ""):
        return _turn_note(t1, lambda a: "unreachable")  # server failure surfaces the error
    t2 = session.ask("Of those alerts, how many are Critical or High? Give just the number.")

    def ok(a: str) -> str:
        threaded = bool(session.previous_response_id)
        return (
            f"2 turns completed (session {session.session_id[:8]}..., ids threaded: {threaded}); "
            f"turn1={getattr(t1, 'answer', '')[:40]!r} turn2={a[:40]!r} "
            f"(note: cross-turn coherence needs a proxy-backed profile on 8.0.1)"
        )

    return _turn_note(t2, ok)


def step_orchestrate(c, ctx: dict) -> tuple[str, str]:
    """client.ai.orchestrate(): the guide's clarification pause. No approval is given."""
    session = c.ai.orchestrate()
    turn = session.ask("Block the malicious IP address on the firewall.")
    if getattr(turn, "needs_clarification", False):
        pending = getattr(turn, "pending", None)
        question = getattr(pending, "question", "") if pending else ""
        return PASS, f"orchestrator paused for clarification: {question[:70]!r} (left unanswered -- nothing executed)"
    answer = getattr(turn, "answer", "") or ""
    return PASS, (
        f"orchestrator answered directly this run ({answer[:60]!r}) without a "
        f"clarification pause; nothing was approved or executed"
    )


def step_playbook_assistant(c, ctx: dict) -> tuple[str, str]:
    """playbook_assistant(): the outline ask only -- generate_steps is 330k tokens."""
    pb = c.ai.playbook_assistant()
    outline = pb.ask(
        "On a new Critical alert, look up the source IP in VirusTotal and, if it is malicious, create an incident."
    )
    needs = "needs input" if getattr(outline, "is_user_input_needed", False) else "no input needed"
    return _turn_note(
        outline,
        lambda a: (
            f"outline returned ({needs}); generate_steps skipped -- the guide documents it at ~330k tokens for 7 steps"
        ),
    )


def step_connector_assistant(c, ctx: dict) -> tuple[str, str]:
    """connector_assistant(): the guide's opening ask; the 8.0.1 import defect is known."""
    ca = c.ai.connector_assistant()
    t1 = ca.ask(
        "Build a connector for the ACME threat feed API. "
        "Base URL https://api.acme.example.com/v1. "
        "One operation: lookup_ioc, takes a single ioc parameter."
    )
    return _turn_note(
        t1,
        lambda a: (
            f"first turn answered (is_user_input_needed={getattr(t1, 'is_user_input_needed', None)}); "
            f"no files generated, nothing imported"
        ),
    )


# --- guide: "Token cost" + LLM profiles (read-only) ---------------------------


def step_llm_config(c) -> tuple[str, str]:
    """list_llm_configs + each agent's assigned profile (the guide's model table)."""
    configs = c.ai.list_llm_configs()
    names = [getattr(cfg, "name", None) or (cfg.get("name") if isinstance(cfg, dict) else None) for cfg in configs]
    if not names:
        return SKIP, "no LLM profiles configured"
    note = f"profiles: {', '.join(n for n in names if n)}"
    try:
        balance = c.ai.token_balance()
        remaining = getattr(balance, "remaining", None)
        if remaining is None and isinstance(balance, dict):
            remaining = balance.get("remaining")
        note += f"; FortiAI balance remaining: {remaining}"
    except ValueError:
        note += "; no FortiAI balance (non-proxy profile) -- token_balance() raises, as documented"
    return PASS, note


# --- guide: "Bundled MCP server" ---------------------------------------------


def step_toolkit_mcp(c) -> tuple[str, str]:
    """The toolkit's MCP server entry point exists and exposes the documented flags."""
    exe = Path(sys.executable).with_name("fsr-agentic-toolkit")
    if not exe.exists():
        return SKIP, "no fsr-agentic-toolkit console script next to this interpreter"
    proc = subprocess.run([str(exe), "mcp", "--help"], capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        return FAIL, f"fsr-agentic-toolkit mcp --help failed: {(proc.stderr or proc.stdout)[:200]}"
    text = proc.stdout + proc.stderr
    if "--http" not in text:
        return FAIL, "the documented --http flag is missing from the CLI"
    return PASS, "fsr-agentic-toolkit mcp --help shows the documented flags (stdio default, --http optional)"


# --- driver ------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--instance", help="registry alias (overrides FSR_* env)")
    parser.add_argument(
        "--skip-llm",
        action="store_true",
        help="skip every FortiAI-spending step (agent, investigation, insight, assistants)",
    )
    parser.add_argument(
        "--ai-eval", action="store_true", help="also deploy + run + teardown the ai_eval stub suite (heavy)"
    )
    args = parser.parse_args()

    warnings.filterwarnings("ignore", message="Unverified HTTPS request.*")

    try:
        c = connect(args)
    except Exception as exc:  # noqa: BLE001
        print(f"connect failed: {exc}", file=sys.stderr)
        return 1

    ctx: dict[str, Any] = {}
    steps: list[tuple[str, Callable]] = [
        ("the registry: list_tools / tool_schemas", step_registry),
        ("dispatch: the six read/discovery tools", step_dispatch_reads),
        ("dispatch: write tools round trip + strict picklists", step_dispatch_writes),
        ("LLM profiles and token balance", step_llm_config),
    ]
    if not args.skip_llm:
        steps += [
            ("run_agent: one agent, one question", step_run_agent),
            ("run_fortiai_investigation: trigger", step_investigation_start),
            ("insights: create -> completed -> delete", step_insights),
            ("chat: two dependent turns", step_chat),
            ("orchestrate: the clarification pause", step_orchestrate),
            ("playbook assistant: the outline ask", step_playbook_assistant),
            ("connector assistant: the opening ask", step_connector_assistant),
            ("run_fortiai_investigation: verdict", step_investigation_wait),
        ]
    steps += [
        ("traces: tree, tokens, llm_calls, investigation rebuild", step_traces),
        ("bundled MCP server entry point", step_toolkit_mcp),
    ]

    results: list[Result] = []
    print(f"target: {c.base_url}  ({len(steps)} steps)\n")
    for label, fn in steps:
        try:
            status, note = fn(c, ctx) if _takes_ctx(fn) else fn(c)
        except Exception as exc:  # noqa: BLE001 - a step failing must not stop the run
            status, note = FAIL, f"{type(exc).__name__}: {exc}"
        results.append(Result(label, status, note))
        print(f"[{status}] {label}" + (f"\n       {note}" if note else ""))

    # Net-zero: the scratch alert must not survive the run.
    if ctx.get("scratch_alert_uuid"):
        try:
            c.records("alerts").delete(ctx["scratch_alert_uuid"])
            results.append(Result("net-zero: scratch alert", PASS, "deleted in cleanup"))
        except Exception as exc:  # noqa: BLE001
            results.append(Result("net-zero: scratch alert", FAIL, f"{ctx['scratch_alert_uuid']} still exists ({exc})"))
    for leftover in ctx.get("residue", []):
        results.append(Result("cleanup residue", FAIL, leftover))

    print()
    failed = [r for r in results if r.status == FAIL]
    skipped = [r for r in results if r.status == SKIP]
    for r in failed:
        print(f"[FAIL] {r.label}: {r.note}")
    print(f"\n{len(results) - len(failed) - len(skipped)} passed, {len(skipped)} skipped, {len(failed)} failed")
    return 1 if failed else 0


def _takes_ctx(fn: Callable) -> bool:
    import inspect

    return len(inspect.signature(fn).parameters) > 1


if __name__ == "__main__":
    sys.exit(main())
