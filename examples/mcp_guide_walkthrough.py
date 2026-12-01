#!/usr/bin/env python3
"""Run every example from the pyfsr MCP guide (``docs/source/guides/mcp.md``), live.

Proof-of-life for the guide: each numbered step mirrors one of its code blocks
and prints PASS / FAIL / SKIP. The run **nets to zero changes** on the
appliance -- the registered-server demo deletes what it registers and revokes
the agent allowlist it granted; the hosted-connector demo removes what it
hosts. A final check compares the registered-server and hosted-connector sets
against snapshots taken before any step ran.

Requires the MCP extra:

    pip install 'pyfsr[mcp]'

Configure via env (anything ``pyfsr.config.EnvConfig`` reads) or a registry
alias:

    FSR_BASE_URL (or FSR_HOST), FSR_USERNAME + FSR_PASSWORD (or FSR_API_KEY),
    FSR_PORT, FSR_VERIFY_SSL, FSR_SUPPRESS_INSECURE_WARNINGS

Usage:
    python examples/mcp_guide_walkthrough.py                  # FSR_* env
    python examples/mcp_guide_walkthrough.py --instance lab   # ~/.pyfsr/instances.toml
    python examples/mcp_guide_walkthrough.py --skip-host      # skip the
                                                              # host-a-connector demo

Related examples: ``native_mcp_gateway.py`` (a leisurely tour of the same
gateway), ``register_and_call_public_mcp_server.py`` and
``fortisiem_mcp_setup_and_test.py`` (registering an *external* MCP server and
proving an agent really calls it inside an investigation).

Live-verified on FortiSOAR 8.0.x.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Steps mutate nothing except what they undo; --skip-host skips the one step
# that publishes a connector as an MCP server (it removes it again, but the
# removal touches shared appliance state).
SKIP_HOST = "--skip-host"

PASS, FAIL, SKIP = "PASS", "FAIL", "SKIP"


@dataclass
class Result:
    label: str
    status: str
    note: str = ""


def _flat_exc(exc: BaseException) -> list[str]:
    """Flatten ExceptionGroup nesting (the MCP SDK raises through anyio)."""
    out: list[str] = []
    if hasattr(exc, "exceptions"):
        for sub in exc.exceptions:
            out.extend(_flat_exc(sub))
    else:
        out.append(f"{type(exc).__name__}: {exc}")
    return out


def _note_first(exc: BaseException, limit: int = 2) -> str:
    return " | ".join(_flat_exc(exc)[:limit])


def connect(args: argparse.Namespace):
    if args.instance:
        from pyfsr.instances import InstanceRegistry

        return InstanceRegistry.load().client(args.instance)
    from pyfsr.config import EnvConfig

    return EnvConfig.from_env().client()


# --- guide section: "SOAR as an MCP server: client.mcp" ----------------------


def step_families(c) -> tuple[str, str]:
    """list_tools on the four fixed families."""
    counts = {}
    for fam in ("soc", "modules", "playbooks", "utility"):
        tools = c.mcp.list_tools(fam)
        counts[fam] = [t.name for t in tools]
        if not counts[fam]:
            return FAIL, f"{fam} advertised 0 tools"
    detail = "; ".join(f"{fam}={len(t)}" for fam, t in counts.items())
    return PASS, f"all four families advertise tools ({detail})"


def _hydra_rows(page: Any) -> list:
    """Rows from the raw {'status', 'result', 'error'} envelope tools return.

    query_records nests them at ``result.data['hydra:member']``; get_alert
    puts them directly at ``result['hydra:member']``.
    """
    if not isinstance(page, dict):
        return []
    result = page.get("result")
    if not isinstance(result, dict):
        return []
    rows = result.get("hydra:member")
    if rows is None and isinstance(result.get("data"), dict):
        rows = result["data"].get("hydra:member")
    return rows if isinstance(rows, list) else []


def step_query_records(c, ctx: dict) -> tuple[str, str]:
    """query_records with the params-object shape -- and its documented traps."""
    # WORKS: everything under a single "params" OBJECT (not a JSON string),
    # module_id is the plural slug ("alerts"), filters is required (pass []),
    # and select/limit keep the answer under the gateway's 1MB SSE cap.
    page = c.mcp.call_tool("modules", "query_records", {
        "params": {"module_id": "alerts", "filters": [], "limit": 2,
                   "select": ["name", "uuid", "severity", "status"]},
    })
    rows = _hydra_rows(page)
    if rows:
        ctx["alert_uuid"] = rows[0]["uuid"]

    # TRAP (documented in the guide): bare args (no params wrapper) are
    # rejected with a pydantic validation error naming "params" -- the error
    # arrives IN-BAND as a string result (or as a raised MCPError, depending
    # on where the server fails), which is exactly why call_tool_result exists.
    try:
        outcome = c.mcp.call_tool("modules", "query_records",
                                  {"module_id": "alerts", "filters": [], "limit": 2})
        text = outcome if isinstance(outcome, str) else json.dumps(outcome, default=str)
    except Exception as exc:  # noqa: BLE001 - the failure IS the expected outcome
        text = _note_first(exc)
    if "params" not in text:
        return FAIL, f"bare-args call neither raised nor returned the documented error: {text[:200]}"
    return PASS, (f"query_records returned {len(rows)} row(s) via the params object; "
                  f"bare-args call rejected in-band with the documented 'params' validation error")


def step_get_alert(c, ctx: dict) -> tuple[str, str]:
    """get_alert takes BARE arguments (no params wrapper) -- the other shape."""
    uuid = ctx.get("alert_uuid")
    if not uuid:
        return SKIP, "no alert on the appliance to look up"
    page = c.mcp.call_tool("soc", "get_alert", {"uuid": [uuid]})
    rows = _hydra_rows(page)
    if not rows:
        return FAIL, f"get_alert returned no rows for {uuid}"
    first = rows[0]
    return PASS, f"get_alert returned alert {first.get('name') or first.get('uuid')}"


def step_typed_result(c, ctx: dict) -> tuple[str, str]:
    """call_tool_result wraps the same call in the typed envelope."""
    uuid = ctx.get("alert_uuid")
    if not uuid:
        return SKIP, "no alert on the appliance to look up"
    res = c.mcp.call_tool_result("soc", "get_alert", {"uuid": [uuid]})
    if not res.ok:
        return FAIL, f"envelope reports failure: {res.error}"
    rows = _hydra_rows({"result": res.result})
    if not rows or not rows[0].get("name"):
        return FAIL, "envelope result carried no alert name"
    _ = res["result"]  # dict-style access still works
    return PASS, f"res.ok / res.result / res['result'] all populated for {rows[0]['name']}"


def step_session(c) -> tuple[str, str]:
    """One MCP handshake shared by a batch of calls."""
    with c.mcp.session("modules") as mcp:
        tools = mcp.list_tools()
        modules = mcp.call_tool("get_modules", {})
    if not tools or not modules:
        return FAIL, "session produced empty results"
    return PASS, f"one handshake served list_tools ({len(tools)} tools) + get_modules"


def step_connector_servers(c, ctx: dict) -> tuple[str, str]:
    """connector:<install-name> servers -- hosted ones answer, others 404."""
    hosted = [cfg for cfg in c.ai.mcp_configs()
              if "/mcp/connector/" in (getattr(cfg, "url", "") or "")]
    if hosted:
        name = hosted[0].url.rstrip("/").rsplit("/", 1)[-1]
        tools = c.mcp.list_tools(f"connector:{name}")
        return PASS, f"{len(hosted)} hosted connector server(s); connector:{name} advertises {len(tools)} tool(s)"

    # Nothing hosted: prove the guide's documented symptom instead -- the
    # stream closes before the handshake completes and pyfsr raises
    # McpError("Session terminated").
    installed = c.mcp.call_tool("utility", "get_installed_connectors", {})
    names = installed if isinstance(installed, list) else (installed or {}).get("result", installed)
    if isinstance(names, dict):
        names = names.get("data") or list(names)
    if not names:
        return SKIP, "no connectors installed to demonstrate the 404 symptom with"
    first = names[0] if isinstance(names[0], str) else (names[0] or {}).get("name", "")
    try:
        c.mcp.list_tools(f"connector:{first}")
        return PASS, f"connector:{first} unexpectedly answers (something hosted it mid-run?)"
    except Exception as exc:  # noqa: BLE001 - the 404 symptom IS the expectation
        if "Session terminated" not in _note_first(exc):
            return FAIL, f"failed, but not with the documented symptom: {_note_first(exc)[:200]}"
        ctx["unhosted_connector"] = first
        return PASS, (f"no connector hosted (normal): connector:{first} answered the "
                      f"documented 404-as-'Session terminated' symptom")


def step_list_tools_at(c) -> tuple[str, str]:
    """list_tools_at reaches ANY streamable-HTTP MCP server with explicit headers."""
    base = c.base_url.rstrip("/")
    tools = c.mcp.list_tools_at(f"{base}/mcp/soc/",
                                headers=c.auth.get_auth_headers(),
                                verify=c.verify_ssl)
    if not tools:
        return FAIL, "explicit-header call returned no tools"
    return PASS, f"list_tools_at reached {base}/mcp/soc/ with explicit headers ({len(tools)} tools)"


# --- guide section: "CLI: pyfsr mcp" -----------------------------------------


def step_cli(c, ctx: dict) -> tuple[str, str]:
    """The same calls through the CLI, configured via a child FSR_* env."""
    exe = Path(sys.executable).with_name("pyfsr")
    if not exe.exists():
        return SKIP, f"no {exe} console script next to this interpreter"
    env = dict(os.environ)
    if ctx.get("via_instance"):
        # The registry profile's credentials are not in our env; hand them to
        # the child process the same way -- through FSR_* env, never argv.
        auth = c.auth
        env.update({
            "FSR_BASE_URL": c.base_url,
            "FSR_USERNAME": str(getattr(auth, "username", "") or ""),
            "FSR_PASSWORD": str(getattr(auth, "password", "") or ""),
            "FSR_VERIFY_SSL": "true" if c.verify_ssl else "false",
            "FSR_SUPPRESS_INSECURE_WARNINGS": "1",
        })
        if not env["FSR_USERNAME"]:
            return SKIP, "registry client carries no username/password to hand the CLI"
    cmd = [str(exe), "mcp", "list-tools", "--mcp-server", "utility"]
    if not c.verify_ssl:
        cmd.append("--no-verify-ssl")
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120, env=env)
    if proc.returncode != 0:
        return FAIL, f"pyfsr mcp list-tools failed: {(proc.stderr or proc.stdout)[:300]}"
    listing = [line for line in proc.stdout.splitlines() if line.strip()]
    cmd2 = [str(exe), "mcp", "call", "--mcp-server", "utility",
            "get_current_datetime", "--args", "{}"]
    if not c.verify_ssl:
        cmd2.append("--no-verify-ssl")
    proc2 = subprocess.run(cmd2, capture_output=True, text=True, timeout=120, env=env)
    if proc2.returncode != 0:
        return FAIL, f"pyfsr mcp call failed: {(proc2.stderr or proc2.stdout)[:300]}"
    return PASS, (f"pyfsr mcp list-tools listed {len(listing)} row(s); "
                  f"pyfsr mcp call get_current_datetime -> {proc2.stdout.strip()[:80]}")


# --- guide section: "Managing registered MCP servers: client.ai" -------------


def _self_referential_config(c, name: str) -> dict[str, Any]:
    """A registration pointing back at this appliance's own /mcp/utility/."""
    auth_header = c.auth.get_auth_headers().get("Authorization", "")
    token = auth_header.split(" ", 1)[1] if " " in auth_header else auth_header
    return {
        "name": name,
        "description": "pyfsr mcp_guide_walkthrough self-test (deleted at the end)",
        "type": "external",
        "transport": "http",
        "url": f"{c.base_url.rstrip('/')}/mcp/utility/",
        "active": True,
        "timeout": 30,
        "authentication": {"type": "bearer", "value": token},
    }


def step_registered_overview(c) -> tuple[str, str]:
    """What is registered, and is it healthy."""
    servers = c.ai.list_mcp_servers()
    statuses = {s.name: s for s in c.ai.mcp_status()}
    unhealthy = [n for n, s in statuses.items() if not s.valid]
    note = f"{len(servers)} registered: {', '.join(s.name for s in servers[:6])}"
    if unhealthy:
        # Expected when run with an API key: the built-in servers authenticate
        # with the caller's JWT, so an API-key client sees them as 401.
        note += f"; reporting unhealthy: {', '.join(unhealthy)} (see the guide's gotchas)"
    return PASS, note


def step_register_update_delete(c, ctx: dict) -> tuple[str, str]:
    """validate -> register -> verify -> update -> delete (net zero)."""
    name = f"pyfsr-walkthrough-{int(time.time())}"
    config = _self_referential_config(c, name)

    check = c.ai.validate_mcp_server(config)
    if not check.valid:
        return FAIL, f"validate rejected the self-referential config: {check.message}"
    if not check.tools:
        return FAIL, "validate ran tools/list but saw no tools"

    saved = c.ai.register_mcp_server(config)
    uuid = saved.uuid
    ctx["test_server_uuid"] = uuid
    try:
        names = {s.name for s in c.ai.list_mcp_servers()}
        if name not in names:
            return FAIL, "registered server not visible in list_mcp_servers()"
        c.ai.update_mcp_server(uuid, {**config, "active": False})
        cfg = c.ai.get_mcp_config(uuid)
        if getattr(cfg, "active", True):
            return FAIL, "update to active=False did not stick"
        return PASS, f"validate ({len(check.tools)} tools) -> register -> update -> ready to delete ({uuid})"
    finally:
        try:
            c.ai.delete_mcp_server(uuid)
        except Exception:  # noqa: BLE001 - best-effort cleanup
            pass
        ctx["test_server_uuid"] = None


def step_agent_allowlist(c, ctx: dict) -> tuple[str, str]:
    """Grant a server to an agent, verify, revoke, verify restoration (net zero)."""
    agents = c.ai.list_agents()
    if not agents:
        return SKIP, "no AI agents installed"
    agent = next((a for a in agents if a.name == "alert-investigation"), agents[0])
    name, version = agent.name, agent.version

    # Needs a REGISTERED server: re-register briefly (validate already proven).
    short = _self_referential_config(c, f"pyfsr-walkthrough-allow-{int(time.time())}")
    saved = c.ai.register_mcp_server(short)
    uuid = saved.uuid
    try:
        before = c.ai.list_agent_mcp_servers(name, version)
        c.ai.allow_mcp_server_for_agent(name, version, uuid)
        granted = c.ai.list_agent_mcp_servers(name, version)
        if uuid not in granted:
            return FAIL, "allow_mcp_server_for_agent did not add the server"
        c.ai.disallow_mcp_server_for_agent(name, version, uuid)
        restored = c.ai.list_agent_mcp_servers(name, version)
        if restored != before:
            return FAIL, f"allowlist did not restore: {before} -> {restored}"
        # Note: if the agent was on the default config, the grant forked it
        # into its own (content-identical) config -- the allowlist content is
        # restored either way.
        return PASS, f"{name} {version}: granted -> verified -> revoked -> allowlist restored"
    finally:
        try:
            c.ai.delete_mcp_server(uuid)
        except Exception:  # noqa: BLE001 - best-effort cleanup
            pass


# --- guide section: "Hosting a connector as an MCP server" -------------------


def step_host_connector(c, ctx: dict) -> tuple[str, str]:
    """Publish a connector's operations as MCP tools, then remove it (net zero).

    Candidate selection: hosting is gated only by the gateway's restricted
    list -- any installed, configured connector that is not already hosted
    converts, regardless of what GET /mcp/servers/connector lists (that
    endpoint reports servers already in memory, not candidates).
    """
    restricted = set(c.ai.mcp_connector_candidates().restricted or [])
    already = {cfg.url.rstrip("/").rsplit("/", 1)[-1]
               for cfg in c.ai.mcp_configs() if "/mcp/connector/" in (cfg.url or "")}

    target, ops, unusable = None, None, []
    for conn in c.connectors.list_configured():
        name = conn.name
        if not name or name in already or name in restricted:
            continue
        try:
            ops = [op.operation for op in c.connectors.operations(name, version=conn.version)][:2]
        except Exception as exc:  # noqa: BLE001 - definitions can be unfetchable on odd builds
            unusable.append(f"{name} ({_note_first(exc, limit=1)[:80]})")
            continue
        if ops:
            target = name
            break
    if not target:
        return SKIP, ("every installed, configured connector is already hosted or its "
                      f"definition is not fetchable: {', '.join(unusable) or 'none listed'}")

    hosted = c.ai.host_connector_as_mcp_server(target, operations=ops)
    uuid = hosted.uuid
    try:
        tools = c.mcp.list_tools(f"connector:{target}")
        if len(tools) < len(ops):
            return FAIL, f"hosted {len(ops)} operations but connector:{target} advertises {len(tools)}"
        exported = c.ai.export_mcp_server_tools([{"uuid": uuid, "name": hosted.name}])
        if not exported:
            return FAIL, "export_mcp_server_tools returned nothing for the hosted server"

        # PUT replaces the full exposed set: shrink to one operation.
        c.ai.update_connector_mcp_server_tools(uuid, connector_name=target, operations=[ops[0]])
        shrunk = c.mcp.list_tools(f"connector:{target}")
        if len(shrunk) != 1:
            return FAIL, f"PUT to one operation left {len(shrunk)} tools"
        return PASS, (f"hosted {target} ({len(ops)} ops) -> external tools/list saw them -> "
                      f"export saw them -> PUT shrank to 1 ({uuid}; removed in cleanup)")
    finally:
        # Unhost FIRST (delete_mcp_tools takes the server's config uuid and
        # drops its tool rows + in-memory server), then the FSR config row --
        # the reverse order orphans the gateway-side rows.
        try:
            c.ai.delete_mcp_tools([uuid])
        except Exception as exc:  # noqa: BLE001 - best-effort cleanup
            ctx.setdefault("residue", []).append(f"delete_mcp_tools({target}): {_note_first(exc, limit=1)}")
        try:
            leftover = c.mcp.list_tools(f"connector:{target}")
            ctx.setdefault("residue", []).append(f"connector:{target} still advertises {[t.name for t in leftover]}")
        except Exception:  # noqa: BLE001 - gone, as expected
            pass
        try:
            c.ai.delete_mcp_server(uuid)
        except Exception:  # noqa: BLE001 - best-effort cleanup
            pass


# --- driver ------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--instance", help="registry alias (overrides FSR_* env)")
    parser.add_argument("--skip-host", action="store_true",
                        help="skip the host-a-connector-as-MCP-server demo")
    args = parser.parse_args()

    import warnings

    warnings.filterwarnings("ignore", message="Unverified HTTPS request.*")

    try:
        c = connect(args)
    except Exception as exc:  # noqa: BLE001
        print(f"connect failed: {_note_first(exc)}", file=sys.stderr)
        return 1

    try:
        import mcp  # noqa: F401
    except ImportError:
        print("the MCP SDK is not installed -- run: pip install 'pyfsr[mcp]'", file=sys.stderr)
        return 1

    if not c.supports_native_mcp():
        print("this appliance does not run the native MCP gateway (FortiSOAR 8.0+ needed)",
              file=sys.stderr)
        return 1

    ctx: dict[str, Any] = {"via_instance": bool(args.instance)}

    # Net-zero baseline: what is registered / hosted before we touch anything.
    baseline_registered = sorted(s.name for s in c.ai.list_mcp_servers())
    baseline_hosted = sorted(cfg.url for cfg in c.ai.mcp_configs()
                             if "/mcp/connector/" in (cfg.url or ""))

    steps: list[tuple[str, Callable]] = [
        ("list_tools on the four fixed families", step_families),
        ("query_records: the params-object shape + documented traps", step_query_records),
        ("get_alert: the bare-arguments shape", step_get_alert),
        ("call_tool_result: the typed .ok/.result/.error envelope", step_typed_result),
        ("session reuse: one handshake for a batch", step_session),
        ("connector:<name> servers", step_connector_servers),
        ("list_tools_at: any streamable-HTTP MCP server", step_list_tools_at),
        ("the pyfsr mcp CLI", step_cli),
        ("client.ai: what is registered, and is it healthy", step_registered_overview),
        ("client.ai: validate -> register -> update -> delete", step_register_update_delete),
        ("client.ai: per-agent MCP allowlist (grant + revoke)", step_agent_allowlist),
    ]
    if not args.skip_host:
        steps.append(("client.ai: host a connector as an MCP server", step_host_connector))

    results: list[Result] = []
    print(f"target: {c.base_url}  ({len(steps)} steps)\n")
    for label, fn in steps:
        try:
            status, note = fn(c, ctx) if _takes_ctx(fn) else fn(c)
        except Exception as exc:  # noqa: BLE001 - a step failing must not stop the run
            status, note = FAIL, _note_first(exc, limit=3)
        results.append(Result(label, status, note))
        print(f"[{status}] {label}" + (f"\n       {note}" if note else ""))

    # Net-zero verification.
    after_registered = sorted(s.name for s in c.ai.list_mcp_servers())
    after_hosted = sorted(cfg.url for cfg in c.ai.mcp_configs()
                          if "/mcp/connector/" in (cfg.url or ""))
    if after_registered != baseline_registered:
        results.append(Result("net-zero: registered servers", FAIL,
                              f"{baseline_registered} -> {after_registered}"))
    else:
        results.append(Result("net-zero: registered servers", PASS,
                              f"{len(after_registered)} unchanged"))
    if after_hosted != baseline_hosted:
        results.append(Result("net-zero: hosted connector servers", FAIL,
                              f"{baseline_hosted} -> {after_hosted}"))
    else:
        results.append(Result("net-zero: hosted connector servers", PASS,
                              f"{len(after_hosted)} unchanged"))
    for leftover in ctx.get("residue", []):
        results.append(Result("cleanup residue", FAIL, leftover))

    print()
    failed = [r for r in results if r.status == FAIL]
    skipped = [r for r in results if r.status == SKIP]
    for r in failed:
        print(f"[FAIL] {r.label}: {r.note}")
    print(f"\n{len(results) - len(failed) - len(skipped)} passed, "
          f"{len(skipped)} skipped, {len(failed)} failed")
    return 1 if failed else 0


def _takes_ctx(fn: Callable) -> bool:
    import inspect

    return len(inspect.signature(fn).parameters) > 1


if __name__ == "__main__":
    sys.exit(main())
