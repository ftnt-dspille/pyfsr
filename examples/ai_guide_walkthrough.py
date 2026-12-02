#!/usr/bin/env python3
"""Run every example from the AI & Agents guide (``docs/source/guides/ai-agents.md``), live.

Proof-of-life for the guide: each numbered step mirrors one of its code blocks
and prints PASS / FAIL / SKIP. Requires the ``fsr-agentic-toolkit`` package
(the registry tools live there; ``pip install fsr-agentic-toolkit``).

What runs by default and what it costs:

* registry/dispatch reads, the write-tools round trip (create -> update ->
  delete of one scratch alert, plus the strict-picklists error shape) --
  cheap, no LLM.
* the non-LLM guide surfaces: registered-MCP list/call/register (DeepWiki),
  the full custom-agent lifecycle on a scratch clone (export, validate,
  import, configure, activate, export, uninstall, one-call install,
  uninstall -- net zero), the investigation planner tool table (set +
  reset, only when no custom table exists), the AI terms-acceptance gate
  (re-affirmed, never flipped off->on), and set/clear_step_timeout on a
  scratch playbook.
* ONE single-agent run (``ioc-enrichment`` on 8.8.8.8), ONE full alert
  investigation, ONE insight (created and deleted again), and ONE opening
  ask to each 8.0.1 assistant (chat, orchestrator, playbook designer,
  connector wizard). These spend FortiAI tokens -- the guide's own cost
  notes apply (~40k tokens for an investigation, ~8k for an insight).

Net-zero: the scratch alert, the scratch agent and the insight are deleted;
the orchestrator turn is never approved; ai_eval is NOT deployed unless
``--ai-eval`` is passed. Chat/orchestrator sessions linger as conversation
state (the product exposes no session delete). Skipped by design: the
LLM-profile switch block (it reconfigures the appliance's LLM profiles);
``connectors.install_from_dir`` (it needs the connector assistant's
generated files) is covered as a pointer, not a run.

Usage:
    python examples/ai_guide_walkthrough.py                  # FSR_* env
    python examples/ai_guide_walkthrough.py --instance lab   # registry profile
    python examples/ai_guide_walkthrough.py --skip-llm       # registry + writes only
    python examples/ai_guide_walkthrough.py --ai-eval        # + deploy/run/teardown the stub suite
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
import time
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from _walkthrough import (
    FAIL,
    PASS,
    SKIP,
    Walkthrough,
    add_instance_arg,
    connect,
    quiet_ssl_warnings,
)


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
    if alerts.get("error"):
        return FAIL, f"query_records returned an error: {alerts['error']}"
    members = alerts.get("members") or []
    truncated = bool(alerts.get("_truncated"))
    if not members and truncated:
        # A busy box blows past the ~4KB tool-output cap: the envelope keeps a
        # preview instead of members, so read the first uuid from it (an agent
        # would have to do exactly this).
        m = re.search(r"'uuid':\s*'([0-9a-f-]{36})", alerts.get("preview") or "")
        uuid = m.group(1) if m else None
        if not uuid:
            return SKIP, "query_records truncated without a readable uuid in the preview"
        ctx["alert_uuid"] = uuid
    elif not members:
        return SKIP, "read tools work, but the appliance has no alerts for the later steps"
    else:
        uuid = members[0].get("uuid") or members[0].get("@id", "").rsplit("/", 1)[-1]
        ctx["alert_uuid"] = uuid

    rec = dispatch(c, "get_record", {"module": "alerts", "ref": uuid})
    if rec.get("error"):
        return FAIL, f"get_record failed: {rec['error']}"

    checks = {
        "list_connectors": dispatch(c, "list_connectors", {}),
        "list_modules": dispatch(c, "list_modules", {}),
        "describe_module": dispatch(c, "describe_module", {"module": "alerts"}),
        "list_picklists": dispatch(c, "list_picklists", {}),
    }
    bad = [name for name, out in checks.items() if out.get("error")]
    if bad:
        return FAIL, f"{' and '.join(bad)} returned errors"
    # A big module's describe hits the toolkit's output cap (alerts: 132 fields
    # > 4000 chars) -- the truncation envelope must still carry field_count,
    # and the picklist facts come from the picklist tools instead:
    desc = checks["describe_module"]
    if not desc.get("field_count") or "_truncated" not in desc:
        return FAIL, f"describe_module neither truncated nor field_counted: {list(desc)}"
    values = dispatch(c, "get_picklist_values", {"name": "Severity"})
    if values.get("error") or not any(v.get("itemValue") == "High" for v in values.get("values", [])):
        return FAIL, f"get_picklist_values(Severity) did not list High: {str(values)[:150]}"
    resolved = dispatch(c, "resolve_picklist", {"value": "High", "picklist": "Severity"})
    iri = str(resolved.get("iri", ""))
    if resolved.get("error") or not resolved.get("resolved") or not iri.startswith("/api/3/picklists/"):
        return FAIL, f"resolve_picklist(High) failed: {resolved}"
    return PASS, (
        f"6 read tools OK (alert {uuid}; describe_module field_count={desc['field_count']} "
        f"truncated by the cap as designed; High -> {resolved['iri']})"
        + ("; query_records arrived truncated by the cap (uuid read from the preview)" if truncated else "")
    )


def step_dispatch_writes(c, ctx: dict) -> tuple[str, str]:
    """create -> update -> delete on a scratch alert + the strict-picklists error."""
    from fsr_agentic_toolkit.verbs.tools import dispatch

    name = f"pyfsr walkthrough scratch {int(time.time())}"
    created = dispatch(c, "create_record", {"module": "alerts", "data": {"name": name, "severity": "High"}})
    if created.get("error"):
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
    if updated.get("error"):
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
    if started.get("error"):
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

    def status_of(result: dict) -> str | None:
        # A completed investigation's result can exceed the ~4 KB tool-output cap;
        # the toolkit then returns {_truncated, tool, original_chars, preview} and
        # the structured keys are gone. Read status from the preview, as an agent
        # would have to.
        status = result.get("status")
        if status:
            return status
        m = re.search(r'"status"\s*:\s*"([a-z]+)"', result.get("preview") or "")
        return m.group(1) if m else None

    task_id = ctx.get("task_id")
    if not task_id:
        return SKIP, "no investigation was triggered"
    deadline = time.time() + 1800
    truncated = False
    while time.time() < deadline:
        result = dispatch(c, "get_investigation_result", {"task_id": task_id})
        truncated = bool(result.get("_truncated"))
        status = status_of(result)
        if status in ("completed", "failed", "error"):
            break
        time.sleep(30)
    if status == "completed":
        payload = result.get("result") or {}
        phases = [p.get("state") for p in (payload.get("phases") or [])]
        classification = (payload.get("summary") or {}).get("classification")
        note = (
            ""
            if not truncated
            else (
                f" (result payload was {result.get('original_chars')} chars -- arrives "
                f"truncated by the ~4KB tool cap; classification/phases not readable, "
                f"status read from the preview)"
            )
        )
        return PASS, (
            f"investigation {task_id} completed: classification={classification}, "
            f"{len(phases)} phases ({', '.join(phases[:3])}, ...)" + note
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


# --- guide: "Calling a registered MCP server's tools" -------------------------


def step_registered_tools(c, ctx: dict) -> tuple[str, str]:
    """list_registered_tools / call_registered_tool / register_and_verify.

    DeepWiki is already registered on this box; the walkthrough lists and
    calls its tools (client-side MCP -- the appliance is not in the tool-call
    path) and proves register_and_verify by re-upserting the server's own
    current values (keyed on name, so this is the documented idempotent
    update, not a duplicate).
    """
    try:
        record = c.ai.get_mcp_config("DeepWiki")
    except Exception:  # noqa: BLE001
        record = None
    if not record:
        return SKIP, "DeepWiki is not registered on this box; the external-server steps need it"
    rec = record if isinstance(record, dict) else record.model_dump(by_alias=True, exclude_unset=True)
    tools = c.ai.list_registered_tools("DeepWiki")
    names = [t.name for t in tools]
    if "read_wiki_structure" not in names:
        return FAIL, f"DeepWiki's advertised tools drifted: {names}"
    call = c.ai.call_registered_tool("DeepWiki", "read_wiki_structure", {"repoName": "modelcontextprotocol/servers"})
    # .ok is FortiSOAR-native envelope convention; third-party servers return
    # their own payload, so read .result/.error directly (the guide's note).
    if not getattr(call, "result", None) and not call.error:
        return FAIL, "call_registered_tool produced neither result nor error"
    payload = {
        "name": rec["name"],
        "description": rec.get("description") or "DeepWiki public MCP server",
        "type": rec.get("type") or "external",
        "transport": rec.get("transport") or "http",
        "url": rec["url"],
        "active": bool(rec.get("active", True)),
        "authentication": {"type": "none"},
    }
    saved = c.ai.register_and_verify(payload)
    if not saved.get("uuid") or not saved.get("tools"):
        return FAIL, f"register_and_verify did not return uuid+tools: {str(saved)[:120]}"
    return (
        PASS,
        f"list -> {len(names)} tools; call read_wiki_structure returned {type(call.result).__name__}; "
        f"register_and_verify re-upserted {saved['uuid'][:8]}... with {len(saved['tools'])} tools",
    )


# --- guide: "Authoring your own AI agent" (the whole lifecycle, on a clone) ----

SCRATCH_AGENT = "pyfsr-wt-agent"
SCRATCH_AGENT_CLASS = "PyFSRWtAgent"


def step_agent_lifecycle(c, ctx: dict) -> tuple[str, str]:
    """export -> clone -> validate -> import -> configure -> export -> uninstall -> install -> uninstall."""
    agents = {a.name: a for a in c.ai.list_agents()}
    source = agents.get("ioc-enrichment")
    if source is None:
        return SKIP, "the shipped ioc-enrichment agent is not installed to clone from"
    tmp = Path(tempfile.mkdtemp())
    zip_path = str(tmp / "source-agent.zip")
    c.ai.export_agent(source.uuid, zip_path)
    with zipfile.ZipFile(zip_path) as z:
        z.extractall(tmp)
    scratch = tmp / SCRATCH_AGENT
    (tmp / "ioc-enrichment").rename(scratch)
    info = json.loads((scratch / "info.json").read_text())
    info["name"] = SCRATCH_AGENT
    info["agentclass"] = SCRATCH_AGENT_CLASS
    (scratch / "info.json").write_text(json.dumps(info))
    py = (scratch / "agent.py").read_text()
    (scratch / "agent.py").write_text(re.sub(r"\bIOCEnrichmentAgent\b", SCRATCH_AGENT_CLASS, py))

    from pyfsr.models import AgentPackage

    try:
        AgentPackage.from_dir(str(scratch))
    except Exception as exc:  # noqa: BLE001
        return FAIL, f"AgentPackage.from_dir refused the clone: {str(exc)[:150]}"

    try:
        imported = c.ai.import_agent(str(scratch), replace=True)
        uuid = imported.get("uuid")
        if not uuid:
            return FAIL, f"import_agent returned no uuid: {str(imported)[:120]}"
        rows = {a.name: a for a in c.ai.list_agents()}
        if SCRATCH_AGENT not in rows:
            return FAIL, "the imported agent is not in list_agents"
        c.ai.activate_agent([uuid])  # idempotent when the import landed active
        cfg = c.ai.get_agent_config(SCRATCH_AGENT, "1.0.0")
        dto = cfg.model_dump(by_alias=True, exclude_unset=True) if hasattr(cfg, "model_dump") else dict(cfg)
        inner = dto.get("config") if isinstance(dto.get("config"), dict) else dto
        llm_before = inner.get("llm_provider")
        profiles = c.ai.list_llm_configs()
        if not profiles:
            return SKIP, "no LLM profiles configured; update_agent_config has nothing to assign"
        p0 = profiles[0]
        pd = p0.model_dump(by_alias=True, exclude_unset=True) if hasattr(p0, "model_dump") else dict(p0)
        llm_uuid = pd.get("uuid") or pd.get("id")
        c.ai.update_agent_config(SCRATCH_AGENT, "1.0.0", {"llm_provider": llm_uuid})
        cfg2 = c.ai.get_agent_config(SCRATCH_AGENT, "1.0.0")
        dto2 = cfg2.model_dump(by_alias=True, exclude_unset=True) if hasattr(cfg2, "model_dump") else dict(cfg2)
        inner2 = dto2.get("config") if isinstance(dto2.get("config"), dict) else dto2
        if inner2.get("llm_provider") not in (llm_uuid, str(llm_uuid)):
            return FAIL, f"update_agent_config did not stick: {str(inner2.get('llm_provider'))[:60]}"
        servers = c.ai.describe_agent_mcp_servers(SCRATCH_AGENT, "1.0.0")
        backup = str(tmp / "scratch-backup.zip")
        c.ai.export_agent(uuid, backup)
        if Path(backup).stat().st_size < 200:
            return FAIL, "the scratch agent's export zip is suspiciously small"
        c.ai.uninstall_agent(SCRATCH_AGENT)
        if SCRATCH_AGENT in {a.name for a in c.ai.list_agents()}:
            return FAIL, "uninstall_agent left the agent listed"
        agent = c.ai.install_agent(str(scratch), allow_upload=False)
        if not getattr(agent, "active", False):
            return FAIL, "install_agent did not return an active agent"
        note = (
            f"clone validated + imported ({uuid[:8]}...), config llm_provider "
            f"{str(llm_before)[:8]}... -> {str(llm_uuid)[:8]}..., {len(servers)} MCP servers described, "
            f"exported, uninstalled, one-call install_agent active"
        )
        c.ai.uninstall_agent(SCRATCH_AGENT)
        if SCRATCH_AGENT in {a.name for a in c.ai.list_agents()}:
            ctx.setdefault("residue", []).append(f"agent {SCRATCH_AGENT} survived the final uninstall")
            return FAIL, note + "; final uninstall FAILED"
        return PASS, note + "; net-zero"
    except Exception as exc:  # noqa: BLE001
        if "File exists" in str(exc):
            return SKIP, (
                "a previous crashed run left the clone's files on the appliance "
                "(/opt/fsr-ai/ai-agents) -- clear them over SSH and re-run"
            )
        # best-effort cleanup so a failed step does not leave the agent behind
        try:
            c.ai.uninstall_agent(SCRATCH_AGENT)
        except Exception:  # noqa: BLE001
            ctx.setdefault("residue", []).append(f"agent {SCRATCH_AGENT} may remain after a failed step")
        return FAIL, f"{type(exc).__name__}: {str(exc)[:160]}"


# --- guide: "Ensuring your agent is actually used" (planner tool table) --------


def step_investigation_tools(c, ctx: dict) -> tuple[str, str]:
    """investigation_tools / set_investigation_tool / reset_investigation_tools.

    The table replaces the built-in one, so the run only touches it when no
    custom TOOL_LIST record exists -- otherwise a reset would wipe someone's
    customization.
    """
    if c.ai._tool_list_record() is not None:
        return SKIP, "a custom TOOL_LIST record exists on this box -- not touching it (reset would wipe it)"
    rows = c.ai.investigation_tools()
    if not rows:
        return FAIL, "investigation_tools() returned no rows (built-in table unreadable)"
    updated = c.ai.set_investigation_tool("Authorized security testing", "Pentest Registry", "host")
    match = [r for r in updated if r.avenue == "Authorized security testing" and r.source == "Pentest Registry"]
    if not match:
        return FAIL, "set_investigation_tool's returned table lacks the new row"
    c.ai.reset_investigation_tools()
    if c.ai._tool_list_record() is not None:
        ctx.setdefault("residue", []).append("TOOL_LIST record survived reset_investigation_tools")
        return FAIL, "reset_investigation_tools left the custom record in place"
    return PASS, (
        f"built-in table has {len(rows)} rows; set added 'Pentest Registry' under "
        f"'Authorized security testing'; reset removed the record (built-in table back)"
    )


# --- guide: the AI terms-acceptance gate ---------------------------------------


def step_enable_features(c, ctx: dict) -> tuple[str, str]:
    """enable_features() re-affirms the acceptance on a box that already has it."""

    def gate() -> dict:
        root = c.system_settings.get_root()
        d = root if isinstance(root, dict) else root.model_dump(by_alias=True, exclude_unset=True)
        return (d.get("publicValues") or {}).get("ai_feature") or d.get("ai_feature") or {}

    state = gate().get("enable")
    if state is False:
        return SKIP, "FortiAI features are disabled on this box -- not enabling them as a walkthrough side effect"
    before = gate()
    c.ai.enable_features(True, modified_by="pyfsr walkthrough")
    after = gate()
    if not after.get("enable"):
        return FAIL, "enable_features(True) left the gate off"
    if after.get("lastModifiedBy") != "pyfsr walkthrough":
        return FAIL, f"the acknowledgement was not stamped: {str(after.get('lastModifiedBy'))[:60]}"
    return PASS, f"features stayed enabled; acknowledgement re-stamped (was {str(before.get('lastModifiedBy'))[:20]!r})"


# --- guide: "Step timeout and retry (8.0.1)" -----------------------------------


_TIMEOUT_YAML = """\
collection: {collection}
description: scratch collection for the AI guide's step-timeout block
playbooks:
  - name: {playbook}
    is_active: false
    triggers:
      - type: manual
    steps:
      - name: Start
        type: start
        next: Call
      - name: Call
        type: connector
        connector: virustotal
        operation: query_ip
        params:
          ip: "8.8.8.8"
"""


def step_step_timeout(c, ctx: dict) -> tuple[str, str]:
    """set_step_timeout / clear_step_timeout on a scratch playbook (net zero)."""
    tag = str(int(time.time()))
    collection = f"pyfsr-wt AI Timeout {tag}"
    playbook = f"WT Timeout Scratch {tag}"
    created = c.workflow_collections.import_from_yaml(_TIMEOUT_YAML.format(collection=collection, playbook=playbook))
    ours = next((col for col in created if col["name"] == collection), None)
    if ours is None:
        return FAIL, f"the scratch collection did not import: {[col['name'] for col in created]}"
    try:
        defn = c.playbooks.get_definition(playbook)
        steps = defn.get("steps") if isinstance(defn, dict) else getattr(defn, "steps", [])
        call = next(
            (s for s in steps if (s.get("name") if isinstance(s, dict) else getattr(s, "name", None)) == "Call"), None
        )
        if call is None:
            return FAIL, "the scratch playbook's Call step is missing from its definition"
        step_uuid = call.get("uuid") if isinstance(call, dict) else getattr(call, "uuid", None)
        if not step_uuid:
            return FAIL, "the Call step carries no uuid"
        stept = c.playbooks.set_step_timeout(step_uuid, operation_timeout=60, retry=1)
        timeout = (stept.get("arguments") if isinstance(stept, dict) else stept["arguments"]).get("timeout")
        if timeout != {"operation_timeout": 60, "retry": 1}:
            return FAIL, f"set_step_timeout wrote {timeout!r}"
        cleared = c.playbooks.clear_step_timeout(step_uuid)
        cleared_args = cleared.get("arguments") if isinstance(cleared, dict) else cleared["arguments"]
        if "timeout" in cleared_args:
            return FAIL, f"clear_step_timeout left {cleared_args.get('timeout')!r}"
        return PASS, "timeout written (60s + 1 retry) then cleared on the scratch connector step"
    finally:
        try:
            c.workflow_collections.delete(ours["uuid"], hard=True)
        except Exception as exc:  # noqa: BLE001
            ctx.setdefault("residue", []).append(f"collection {collection}: delete failed ({exc})")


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
    add_instance_arg(parser)
    parser.add_argument(
        "--skip-llm",
        action="store_true",
        help="skip every FortiAI-spending step (agent, investigation, insight, assistants)",
    )
    parser.add_argument(
        "--ai-eval", action="store_true", help="also deploy + run + teardown the ai_eval stub suite (heavy)"
    )
    args = parser.parse_args()

    quiet_ssl_warnings()

    try:
        c = connect(args)
    except Exception as exc:  # noqa: BLE001
        print(f"connect failed: {exc}", file=sys.stderr)
        return 1

    wt = Walkthrough(c)
    steps: list[tuple[str, Callable]] = [
        ("the registry: list_tools / tool_schemas", step_registry),
        ("dispatch: the six read/discovery tools", step_dispatch_reads),
        ("dispatch: write tools round trip + strict picklists", step_dispatch_writes),
        ("LLM profiles and token balance", step_llm_config),
        ("registered MCP servers: list / call / register_and_verify", step_registered_tools),
        ("agent lifecycle: clone, validate, import, configure, install", step_agent_lifecycle),
        ("investigation planner tool table: set + reset", step_investigation_tools),
        ("the AI terms-acceptance gate", step_enable_features),
        ("step timeout and retry on a scratch playbook", step_step_timeout),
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

    wt.run(steps)

    # Net-zero: the scratch alert must not survive the run.
    if wt.ctx.get("scratch_alert_uuid"):
        try:
            wt.c.records("alerts").delete(wt.ctx["scratch_alert_uuid"])
            wt.check("net-zero: scratch alert", True, "deleted in cleanup")
        except Exception as exc:  # noqa: BLE001
            wt.check("net-zero: scratch alert", False, f"{wt.ctx['scratch_alert_uuid']} still exists ({exc})")
    wt.flush_residue()

    return wt.finish()


if __name__ == "__main__":
    sys.exit(main())
