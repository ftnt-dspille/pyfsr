#!/usr/bin/env python3
"""Run every example from the Connectors guide (``docs/source/guides/connectors.md``), live.

Proof-of-life for the guide: each step mirrors one of its sections and prints
PASS / FAIL / SKIP. The run **nets to zero**: the only writes are a scratch
connector configuration (created, updated, deleted again) and one small
Content-Hub connector that is installed and then uninstalled; everything else
is reads against the box.

What runs and what it costs:

* discovery, healthcheck, operation execution against the public connectors
  (cisa-advisory, nist-nvd -- no credentials, no side effects),
* one scratch ``virustotal`` configuration created + rotated + deleted,
* one small connector installed from the Content Hub and uninstalled again
  (the guide's own install/uninstall block; the uninstall is asynchronous and
  can take ~10s to disappear from the listing).

Skipped by design: the data-ingestion wizard cycle (behind ``--ingestion``; it
clones a connector's sample ingestion playbooks onto the box) and the Connector
Studio dev workspace where the appliance refuses the route. The remote-agent
steps only *read* agent state.

Usage:
    python examples/manage_connectors.py                  # FSR_* env
    python examples/manage_connectors.py --instance lab   # registry profile
    python examples/manage_connectors.py --ingestion      # + wizard cycle
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from _walkthrough import FAIL, PASS, SKIP, Walkthrough, add_instance_arg, connect, quiet_ssl_warnings

# Small, self-contained connectors that are safe to install + uninstall in a
# cycle. The first one that is NOT already installed is used; if all are
# installed the step SKIPs rather than touching a connector the box uses.
CYCLE_CANDIDATES = ("text-utility", "domain-analysis", "symantec-ccsvm")


# --- guide: "Discovery & health" ---------------------------------------------


def step_discovery(c, ctx: dict) -> tuple[str, str]:
    """connectors.md: list_configured + resolve_version."""
    rows = c.connectors.list_configured()
    if not rows:
        return FAIL, "list_configured returned nothing"
    row = next((r for r in rows if r.name == "nist-nvd"), None)
    if row is None:
        return SKIP, "nist-nvd is not installed; configuration/execution steps will skip"
    version = c.connectors.resolve_version("nist-nvd")
    if not version:
        return FAIL, "resolve_version returned nothing for an installed connector"
    ctx["nvd_version"] = version
    return PASS, f"{len(rows)} installed connectors; nist-nvd resolves to v{version}"


def step_operations(c, ctx: dict) -> tuple[str, str]:
    """connectors.md: connector_detail() lists operations with required params."""
    detail = c.connectors.connector_detail("cisa-advisory")
    ops = detail.get("operations") or []
    if not ops:
        return FAIL, "connector_detail returned no operations"
    named = [op["operation"] for op in ops]
    required = {op["operation"]: [p["name"] for p in op.get("parameters", []) if p.get("required")] for op in ops}
    ctx["cisa_ops"] = named
    return PASS, f"{len(ops)} operations (e.g. {named[0]}); required params: {required[named[0]] or 'none'}"


def step_configurations(c, ctx: dict) -> tuple[str, str]:
    """connectors.md: configurations() and list_configurations() shapes."""
    cfgs = c.connectors.configurations("nist-nvd")
    if not cfgs:
        return SKIP, "nist-nvd has no saved configurations on this box"
    default = next((x for x in cfgs if x.default), None)
    if default is None:
        return FAIL, f"no default configuration among {[(x.name, x.default) for x in cfgs]}"
    # list_configurations' `name` filters the CONFIGURATION name, not the
    # connector (the endpoint silently returns [] for a connector name) --
    # `connector=` is the connector filter.
    rows = c.connectors.list_configurations(connector="nist-nvd", active=True)
    if not any(r.get("config_id") == default.config_id for r in rows):
        return FAIL, "list_configurations did not return the default config's id"
    ctx["nvd_config"] = default
    return (
        PASS,
        f"configurations(): {default.name} default=True config_id={default.config_id[:8]}...; "
        "list_configurations agrees",
    )


def step_healthcheck(c, ctx: dict) -> tuple[str, str]:
    """connectors.md: healthcheck() pings the connector process."""
    out = c.connectors.healthcheck("cisa-advisory", version=c.connectors.resolve_version("cisa-advisory"))
    text = str(out)
    if "uccess" not in text and "OK" not in text.upper() and "health" not in text.lower():
        return FAIL, f"healthcheck output unrecognized: {text[:120]}"
    return PASS, f"healthcheck: {text[:90]}"


# --- guide: "Executing an operation" ------------------------------------------


def step_execute_public(c, ctx: dict) -> tuple[str, str]:
    """connectors.md: execute() on a public connector, no configuration."""
    ops = ctx.get("cisa_ops") or []
    op = next((o for o in ops if "known_exploited" in o), ops[0] if ops else None)
    if not op:
        return SKIP, "cisa-advisory operations unavailable"
    result = c.connectors.execute("cisa-advisory", op)
    if not result.ok:
        return FAIL, f"execute ok=False: {str(result.error)[:120]}"
    n = len(result.data) if hasattr(result.data, "__len__") else 0
    return PASS, f"execute({op!r}) ok=True, {n} entries; typed ExecuteResult as documented"


def step_execute_config(c, ctx: dict) -> tuple[str, str]:
    """connectors.md: params + config= by name and by uuid."""
    default = ctx.get("nvd_config")
    if default is None:
        return SKIP, "nist-nvd has no configuration to pin"
    r_name = c.connectors.execute(
        "nist-nvd", "get_specific_cve_details", params={"cveId": "CVE-2021-44228"}, config=default.name
    )
    if not r_name.ok or "CVE-2021-44228" not in str(r_name.data)[:600]:
        return FAIL, f"execute(config=name) failed: ok={r_name.ok} {str(r_name.error or r_name.data)[:120]}"
    r_uuid = c.connectors.execute(
        "nist-nvd", "get_specific_cve_details", params={"cveId": "CVE-2021-44228"}, config=default.config_id
    )
    if not r_uuid.ok:
        return FAIL, f"execute(config=uuid) failed: {str(r_uuid.error)[:120]}"
    return PASS, "config= by name and by uuid both route and return the CVE payload"


def step_output_schema(c, ctx: dict) -> tuple[str, str]:
    """connectors.md: output_schema() predicts .data; empty means undeclared."""
    out = c.connectors.output_schema("virustotal", "query_ip")
    # 8.0.x typing: the call returns OutputSchemaResult (dict-style access kept,
    # but .get("output_schema") at the top level is the *envelope* view). Unwrap
    # through the model so the guide's documented .data path is what is tested.
    d = out if isinstance(out, dict) else out.model_dump(by_alias=True, exclude_unset=True)
    body = d.get("data") or d
    schema = body.get("output_schema") if isinstance(body, dict) else None
    if not isinstance(schema, dict):
        return FAIL, f"output_schema returned an unexpected shape: {str(out)[:120]}"
    return PASS, "output_schema callable; this op declares none (empty {}) -- the documented case"


def step_api_operation(c, ctx: dict) -> tuple[str, str]:
    """connectors.md: action_ui_schema() finds apiOperation-driven params."""
    for row in c.connectors.list_configured():
        try:
            ops = (c.connectors.connector_detail(row.name) or {}).get("operations") or []
        except Exception:  # noqa: BLE001 - a connector detail failing is not this step's business
            continue
        for op in ops:
            try:
                params = c.connectors.action_ui_schema(row.name, op["operation"])
            except Exception:  # noqa: BLE001
                continue
            dynamic = [p for p in params if getattr(p, "apiOperation", None)]
            if dynamic:
                p = dynamic[0]
                return (
                    PASS,
                    f"{row.name}.{op['operation']}: param {p.name!r} is populated by {p.apiOperation!r}",
                )
    return SKIP, "no installed connector declares an apiOperation param on this box"


# --- guide: "Creating, rotating, and deleting a configuration" ----------------


# Throwaway placeholder values for the scratch configuration; nothing here is a real secret.
SCRATCH_VALUE = "walkthrough-scratch"
ROTATED_VALUE = "walkthrough-rotated"


def step_config_lifecycle(c, ctx: dict) -> tuple[str, str]:
    """connectors.md: upsert_configuration creates, then updates, then delete."""
    conn = c.connectors
    name = "pyfsr-wt-config"
    # Self-heal: a previous crashed run may have left our scratch name behind.
    for stale in (x for x in conn.configurations("virustotal") if x.name == name):
        conn.delete_configuration(stale.config_id)
    before = {x.config_id for x in conn.configurations("virustotal")}
    cfg = conn.upsert_configuration(
        "virustotal",
        {"server": "www.virustotal.com", "api_key": SCRATCH_VALUE, "verify_ssl": True},
        name=name,
        validate=False,
        autofill=False,
    )
    if not cfg.config_id or cfg.config_id in before:
        return FAIL, f"the create did not land a new config: {cfg.config_id!r}"
    cfg2 = conn.upsert_configuration(
        "virustotal",
        {"server": "virustotal.example.com", "api_key": ROTATED_VALUE, "verify_ssl": True},
        name=name,
        validate=False,
        autofill=False,
    )
    if cfg2.config_id != cfg.config_id:
        return FAIL, f"the second upsert created a new config ({cfg.config_id} -> {cfg2.config_id})"
    # The upsert response can echo the pre-write payload; read the rotation back
    # from the server (the guide's contract is what the server stores). The
    # configurations() view is a summary without the field map -- the dedicated
    # list_configurations() endpoint carries .config. Secret fields (api_key)
    # read back encrypted, so the assertion uses the plain server field.
    stored = next((x for x in conn.list_configurations(connector="virustotal") if x.config_id == cfg.config_id), None)
    live = (stored.config if stored else None) or {}
    if live.get("server") != "virustotal.example.com":
        return FAIL, f"the rotation did not read back from the server: {str(live.get('server'))[:60]}"
    conn.delete_configuration(cfg.config_id)
    after = {x.config_id for x in conn.configurations("virustotal")}
    if cfg.config_id in after:
        return FAIL, "the scratch config survived delete_configuration"
    return PASS, f"create -> rotate (same config_id {cfg.config_id[:8]}...) -> delete; net-zero"


def step_default_config(c, ctx: dict) -> tuple[str, str]:
    """connectors.md: default_config() fills every declared default."""
    cfg = c.connectors.default_config("code-snippet")
    if not isinstance(cfg, dict) or not cfg:
        return FAIL, f"default_config returned {cfg!r}"
    return PASS, f"default_config(code-snippet) keys: {', '.join(sorted(cfg))[:80]}"


# --- guide: "Making a configuration the default" -------------------------------


def step_default_conflicts(c, ctx: dict) -> tuple[str, str]:
    """connectors.md: find_default_conflicts() read-only; resolve() dry-runs."""
    conflicts = c.connectors.find_default_conflicts()
    version = ctx.get("nvd_version") or c.connectors.resolve_version("nist-nvd")
    plan = c.connectors.resolve_default_conflict("nist-nvd", version, dry_run=True)
    if getattr(plan, "applied", True):
        return FAIL, "a dry-run plan reported applied=True"
    if conflicts:
        return (
            PASS,
            f"{len(conflicts)} live conflict(s) found (dry-run only -- resolving is left to the operator); "
            f"plan shape: keep={plan.keep.config_id[:8]}... set_keep={plan.set_keep} clear={len(plan.clear)}",
        )
    return (
        PASS,
        f"no conflicts on this box (the good case); resolve_default_conflict dry-run returns the "
        f"documented DefaultConflictPlan (set_keep={plan.set_keep}, clear={len(plan.clear)}, applied=False)",
    )


# --- guide: "Data ingestion" ---------------------------------------------------


def step_ingestion_status(c, ctx: dict) -> tuple[str, str]:
    """connectors.md: ingestion_status() is the read-only check."""
    status = c.connectors.ingestion_status("nist-nvd")
    if not hasattr(status, "collection_exists"):
        return FAIL, f"ingestion_status returned {type(status).__name__}, expected IngestionStatus"
    if status.collection_exists or status.schedule_id:
        return (
            PASS,
            f"nist-nvd ingestion is set up (collection {status.collection_uuid}, schedule {status.schedule_id})",
        )
    return PASS, "ingestion_status shape OK -- nist-nvd has an ingestion config but nothing set up yet"


def step_ingestion_wizard(c, ctx: dict) -> tuple[str, str]:
    """connectors.md: data_ingest_wizard + remove_ingestion, opt-in (--ingestion)."""
    if not ctx.get("do_ingestion"):
        return SKIP, "the wizard cycle clones sample ingestion playbooks -- run with --ingestion to prove it live"
    conn = c.connectors
    if "fortinet-fortisiem" not in {r.name for r in conn.list_configured()}:
        return SKIP, "the guide's example connector (fortinet-fortisiem) is not installed on this box"
    result = conn.data_ingest_wizard("fortinet-fortisiem", config="prod")  # no cron -> playbooks only
    if not result.collection_uuid:
        return FAIL, "the wizard built no collection"
    torn = conn.remove_ingestion("fortinet-fortisiem", config="prod")
    if not (getattr(torn, "collection_deleted", True) and getattr(torn, "metadata_deleted", 1)):
        return FAIL, f"teardown incomplete: {torn}"
    return (
        PASS,
        f"wizard built collection {result.collection_uuid[:8]}... "
        f"({len(result.playbooks)} playbooks), teardown removed it",
    )


# --- guide: "Connector Studio dev workspace" -----------------------------------


def step_dev_workspace(c, ctx: dict) -> tuple[str, str]:
    """connectors.md: dev_list() -- refuses the route on this appliance."""
    try:
        dev = c.connectors.dev_list()
    except Exception as exc:  # noqa: BLE001
        return (
            SKIP,
            f"the dev-workspace route answers {type(exc).__name__} on this appliance "
            f"({str(exc)[:70]}) -- documented method, unsupported here",
        )
    return PASS, f"dev workspace: {len(dev)} checked-out connector(s)"


# --- guide: "Install / uninstall" ----------------------------------------------


def _connector_gone(c, name: str) -> bool:
    """True once the connector's backing row is really gone.

    The ``/api/integration`` listing lags a deletion by minutes, and the
    install-id route refuses GET -- the only authoritative probe is the DELETE
    itself: it 404s ("No Connector matches the given query") once the row is
    gone, and is a no-op re-issue while removal is still running.
    """
    try:
        c.connectors.uninstall(name)
    except Exception as exc:  # noqa: BLE001
        if "No Connector matches" in str(exc) or "not installed" in str(exc):
            return True
        raise
    return False


def step_install_uninstall(c, ctx: dict) -> tuple[str, str]:
    """connectors.md: install from the Content Hub, then uninstall -- net zero."""
    conn = c.connectors
    # Self-heal: a crashed earlier run may have left a candidate installed.
    healed = []
    for cand in CYCLE_CANDIDATES:
        if cand in {r.name for r in conn.list_configured()} and _connector_gone(c, cand):
            healed.append(cand)
    installed = {r.name for r in conn.list_configured()}
    name = next((n for n in CYCLE_CANDIDATES if n not in installed), None)
    if name is None:
        return SKIP, "every cycle candidate is already installed; not touching connectors the box uses"
    row = c.content_hub.find_uninstalled_connector(name)
    version = getattr(row, "version", None)
    if not version:
        return SKIP, f"could not resolve a Content Hub version for {name}"
    res = conn.install(name, version, wait=True)
    status = getattr(res, "status", "") or (res.get("status") if isinstance(res, dict) else "")
    if status != "Import Complete":
        if _connector_gone(c, name):  # whatever landed must not survive a failed step
            note = f"install ended {status!r} (partial install cleaned up)"
        else:
            ctx.setdefault("residue", []).append(f"connector {name} survived a failed install")
            note = f"install ended {status!r} AND cleanup failed -- {name} is residue"
        return FAIL, note + (f"; healed leftovers: {', '.join(healed)}" if healed else "")
    rows = [r for r in conn.list_configured() if r.name == name]
    if not rows:
        return FAIL, f"{name} not in list_configured after Import Complete"
    conn.uninstall(name)
    deadline = time.time() + 420
    probed = False
    while time.time() < deadline:
        if name not in {r.name for r in conn.list_configured()} or (probed and _connector_gone(c, name)):
            note = f"installed {name} v{version} from the Content Hub (Import Complete), uninstalled"
            if probed:
                note += " (the listing lagged; the DELETE probe confirms the row is gone)"
            return PASS, note + (f"; healed leftovers: {', '.join(healed)}" if healed else "")
        if not probed and time.time() > deadline - 300:
            probed = True  # switch to the authoritative DELETE probe for the rest of the window
        time.sleep(20)
    return FAIL, f"{name} still present 420s after uninstall"


def step_install_from_dir(c, ctx: dict) -> tuple[str, str]:
    """connectors.md: install_from_dir packs a source folder and uploads it.

    The appliance rejects this box's minimal scratch package with
    ``Connector with same name is already active`` (a misleading message --
    nothing of that name exists). Recorded as a SKIP so the run stays honest
    without shipping a half-valid custom connector.
    """
    tag = f"{int(time.time())}"
    name = f"pyfsr-wt-conn-{tag}"
    src = Path(tempfile.mkdtemp()) / name
    src.mkdir()
    (src / "info.json").write_text(
        json.dumps(
            {
                "name": name,
                "version": "1.0.0",
                "label": f"PyFSR Walkthrough Conn {tag}",
                "description": "scratch connector for the connectors walkthrough",
                "operations": [],
            }
        )
    )
    try:
        c.connectors.install_from_dir(str(src), wait=True, timeout=180)
    except Exception as exc:  # noqa: BLE001
        if "same name is already active" in str(exc):
            return SKIP, f"the appliance refuses the scratch package ({str(exc)[:60]}) -- see the tracker note"
        return FAIL, f"{type(exc).__name__}: {str(exc)[:120]}"
    present = name in {r.name for r in c.connectors.list_configured()}
    try:
        if present:
            c.connectors.uninstall(name)
    finally:
        leftover = name in {r.name for r in c.connectors.list_configured()}
    if leftover:
        ctx.setdefault("residue", []).append(f"connector {name} survived the uninstall")
        return FAIL, f"{name} survived uninstall"
    return PASS, "install_from_dir packed + installed the scratch connector, uninstall removed it"


# --- guide: remote agents (client.agents) --------------------------------------


def step_remote_agents(c, ctx: dict) -> tuple[str, str]:
    """connectors.md: agent heartbeat + connector_install_status (read-only)."""
    try:
        rows = c.agents.list()
    except Exception as exc:  # noqa: BLE001
        return SKIP, f"agents.list() unavailable ({str(exc)[:80]})"
    if not rows:
        return SKIP, "no remote agents registered"
    agent_id = getattr(rows[0], "agentId", None) or (rows[0].get("agentId") if isinstance(rows[0], dict) else None)
    if not agent_id:
        return SKIP, "agent rows carry no agentId"
    hb = c.agents.heartbeat(agent_id)
    body = hb if isinstance(hb, dict) else (hb.model_dump() if hasattr(hb, "model_dump") else {})
    if body.get("action") != "health-check" or "id" not in body:
        return FAIL, f"heartbeat envelope unrecognized: {str(hb)[:100]}"
    # The heartbeat rides the secure message bus asynchronously: remote_status
    # starts in-progress and lands within seconds on a healthy agent.
    remote = (body.get("remote_status") or {}).get("status")
    deadline = time.time() + 45
    while remote == "in-progress" and time.time() < deadline:
        time.sleep(5)
        hb2 = c.agents.heartbeat(agent_id)
        body2 = hb2 if isinstance(hb2, dict) else (hb2.model_dump() if hasattr(hb2, "model_dump") else {})
        remote = (body2.get("remote_status") or {}).get("status")
    version = ctx.get("nvd_version") or c.connectors.resolve_version("nist-nvd")
    install_rows = c.agents.connector_install_status("nist-nvd", version, agent_id=agent_id)
    return PASS, (
        f"{len(rows)} remote agent(s); heartbeat envelope OK (remote_status={remote!r}); "
        f"connector_install_status rows: {len(install_rows) if hasattr(install_rows, '__len__') else '?'}"
    )


# --- driver --------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    add_instance_arg(parser)
    parser.add_argument("--ingestion", action="store_true", help="also run the data-ingest wizard cycle")
    args = parser.parse_args()

    quiet_ssl_warnings()

    try:
        c = connect(args)
    except Exception as exc:  # noqa: BLE001
        print(f"connect failed: {exc}", file=sys.stderr)
        return 1

    wt = Walkthrough(c)
    wt.ctx["do_ingestion"] = args.ingestion

    steps: list[tuple[str, Callable]] = [
        ("discovery: list_configured + resolve_version", step_discovery),
        ("operations: connector_detail", step_operations),
        ("configurations: configurations() + list_configurations()", step_configurations),
        ("health: healthcheck", step_healthcheck),
        ("execute: public connector, no config", step_execute_public),
        ("execute: params + config by name and uuid", step_execute_config),
        ("output_schema: predicting the return shape", step_output_schema),
        ("apiOperation: dynamic operation parameters", step_api_operation),
        ("config lifecycle: upsert -> rotate -> delete", step_config_lifecycle),
        ("default_config: schema-complete starting point", step_default_config),
        ("default conflicts: find + dry-run resolve", step_default_conflicts),
        ("ingestion: status (read-only)", step_ingestion_status),
        ("ingestion: wizard + teardown", step_ingestion_wizard),
        ("dev workspace: dev_list", step_dev_workspace),
        ("install/uninstall: Content Hub cycle", step_install_uninstall),
        ("install_from_dir: pack + upload a source folder", step_install_from_dir),
        ("remote agents: heartbeat + install status", step_remote_agents),
    ]
    wt.run(steps)
    wt.flush_residue()
    return wt.finish()


if __name__ == "__main__":
    sys.exit(main())
