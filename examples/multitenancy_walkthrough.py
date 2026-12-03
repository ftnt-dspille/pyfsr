"""Walkthrough of ``docs/source/guides/multitenancy.md`` -- tenants on a live master.

Cost model: the only write the run makes by default is ONE shared tenant,
created and deleted in-run (the netzero check compares the tenants snapshot
before/after). The dedicated-tenant dance runs only with
``--tenant-alias <alias>`` -- a second, FREE FortiSOAR node (one with no
Master records): the run links it to this master, walks the two-sided dance,
and tears the link down again (``delete_tenant`` on the master,
``remove_master`` on the tenant node). Without a tenant node that step SKIPs
with the reason. ``configure_master()``/``remove_master()`` are never run on
the master itself (they belong to the tenant node -- the dance runs them
there when asked), ``push_playbooks()`` is skipped by design (it copies
collections onto tenant nodes; see
``examples/multitenancy_remote_playbook.py`` for the live end-to-end), and
existing tenants are only ever read.

Live-verified on 8.0.1 masters: tenant_id/status reads, a shared tenant
created and deleted with its snapshot unchanged, and (with a tenant node)
the full dance through ``Connection Verified``.
"""

from __future__ import annotations

import argparse
import time

from _walkthrough import (
    FAIL,
    PASS,
    SKIP,
    Walkthrough,
    add_instance_arg,
    connect,
    note_first,
    quiet_ssl_warnings,
)

from pyfsr.api.multitenancy import MultitenancyError
from pyfsr.exceptions import FortiSOARException

PROBE_PREFIX = "zz-pyfsr-mt-wt-"


def _members(resp) -> list:
    """Rows from any list shape: raw hydra envelope dict or bare array."""
    if isinstance(resp, list):
        return resp
    if isinstance(resp, dict):
        rows = resp.get("hydra:member")
        return rows if isinstance(rows, list) else []
    return list(resp or [])


def _tenants(c) -> list[dict]:
    """The box's tenants (name + isDedicated), via the same GET the UI makes."""
    return _members(c.get("/api/3/tenants", params={"$limit": 50}))


def _tenant_names(c) -> list[str]:
    return sorted(str(t.get("name")) for t in _tenants(c))


def step_self(c, ctx: dict) -> tuple[str, str]:
    """``tenant_id("Self")`` + the tenants overview -- who this box is."""
    tid = c.multitenancy.tenant_id("Self")
    if not (isinstance(tid, str) and len(tid) == 32 and all(ch in "0123456789abcdef" for ch in tid)):
        return FAIL, f"tenant_id('Self') is not a 32-hex id: {tid!r}"
    rows = _tenants(c)
    ctx["tenants"] = rows
    dedicated = [t["name"] for t in rows if t.get("isDedicated") and t.get("name") not in ("Self", "Master")]
    ctx["dedicated"] = dedicated
    return PASS, f"Self tenantId {tid} | {len(rows)} tenants ({len(dedicated)} dedicated: {dedicated or 'none'})"


def step_status_existing(c, ctx: dict) -> tuple[str, str]:
    """``status()`` on an existing dedicated tenant -- read-only health check."""
    names = ctx.get("dedicated") or []
    if not names:
        return SKIP, "no existing dedicated tenant to read"
    name = names[0]
    st = c.multitenancy.status(name)
    health = getattr(st, "configurationHealth", None)
    return PASS, f"{name}: configurationHealth={health!r}"


def step_shared_lifecycle(c, ctx: dict) -> tuple[str, str]:
    """``add_shared_tenant`` + ``delete_tenant`` -- the net-zero shared lifecycle."""
    teams = c.teams.list()
    if not teams:
        return SKIP, "no teams exist -- a shared tenant needs an owner team"
    team = teams[0].get("name")
    name = f"{PROBE_PREFIX}{int(time.time())}"
    try:
        tenant = c.multitenancy.add_shared_tenant(name, owners=[team])
    except FortiSOARException as exc:
        if _refusal(str(exc)):
            return SKIP, f"this box does not take shared tenants: {note_first(exc)}"
        raise
    if tenant is None or not getattr(tenant, "name", None):
        return FAIL, f"add_shared_tenant returned {tenant!r}"
    if name not in _tenant_names(c):
        return FAIL, "tenant not visible in the tenants list after create"
    try:
        c.multitenancy.delete_tenant(name)
    except Exception as exc:
        ctx.setdefault("residue", []).append(f"shared tenant {name!r} could not be deleted: {note_first(exc)}")
        return FAIL, "create OK but delete failed -- recorded as residue"
    if name in _tenant_names(c):
        return FAIL, "tenant still listed after delete_tenant()"
    return PASS, f"shared tenant {name} (owners=[{team!r}]) created and deleted"


def _refusal(text: str) -> bool:
    low = text.lower()
    return "403" in low or "multitenancy" in low or "not enabled" in low or "license" in low


def step_dance(c, ctx: dict) -> tuple[str, str]:
    """The dedicated-tenant dance -- only with ``--tenant-alias <free node>``."""
    alias = ctx.get("tenant_alias")
    if not alias:
        return SKIP, "pass --tenant-alias <alias-of-free-node> to run the two-sided dance"
    from pyfsr.instances import InstanceRegistry

    t = InstanceRegistry.load().client(alias)
    try:
        t.multitenancy.status("Master")
    except MultitenancyError:
        pass  # no Master records: the node is free
    else:
        return SKIP, f"{alias} already has Master records -- not a free tenant node"
    tid = t.multitenancy.tenant_id("Self")
    name = f"{PROBE_PREFIX}dance-{int(time.time())}"
    try:
        tenant, agent = c.multitenancy.add_dedicated_tenant(name, tid)
        health = c.multitenancy.wait_for_health(name, "Remote Node Connected", timeout=600)
        cfg = c.multitenancy.export_config(name)
        if not all(cfg.get(k) for k in ("agentId", "address", "tcpPort", "username", "password")):
            return FAIL, f"export_config is missing keys: {sorted(cfg)}"
        if cfg["password"] and cfg["password"] in repr(cfg):
            return FAIL, "export_config repr leaked the password (mask_secrets broken)"
        key = c.multitenancy.encryption_key(name)
        if not (isinstance(key, str) and key):
            return FAIL, "encryption_key() returned an empty key"
        t.multitenancy.configure_master(cfg, key)
        st = t.multitenancy.status("Master")
        if st.configstatus != "Connection Verified":
            return FAIL, f"tenant-side configstatus is {st.configstatus!r}, not 'Connection Verified'"
        return PASS, f"dance complete: master-side health={health!r}, tenant-side {st.configstatus!r}"
    finally:
        try:
            c.multitenancy.delete_tenant(name)
        except Exception as exc:
            ctx.setdefault("residue", []).append(
                f"tenant {name!r} on the master could not be deleted: {note_first(exc)}"
            )
        try:
            t.multitenancy.remove_master()
        except Exception as exc:
            ctx.setdefault("residue", []).append(f"Master records on {alias} could not be removed: {note_first(exc)}")


def step_tenant_side_only(c, ctx: dict) -> tuple[str, str]:
    """``configure_master``/``remove_master`` belong on the tenant node."""
    return SKIP, "tenant-side calls run on the tenant node (the dance step, with --tenant-alias)"


def step_push_playbooks(c, ctx: dict) -> tuple[str, str]:
    """``push_playbooks`` copies collections onto tenant nodes."""
    return SKIP, "by design: it writes playbooks onto tenant nodes -- see examples/multitenancy_remote_playbook.py"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    add_instance_arg(parser)
    parser.add_argument("--tenant-alias", help="registry alias of a FREE second node for the dedicated-tenant dance")
    args = parser.parse_args()
    quiet_ssl_warnings()
    wt = Walkthrough(connect(args), traceback=args.traceback)
    wt.ctx["tenant_alias"] = args.tenant_alias
    before = _tenant_names(wt.c)
    wt.run(
        [
            ("tenant_id('Self') + tenants overview", step_self),
            ("status() on an existing dedicated tenant", step_status_existing),
            ("shared tenant: create + delete (net-zero)", step_shared_lifecycle),
            ("dedicated-tenant dance (two-sided)", step_dance),
            ("tenant-side calls on this box", step_tenant_side_only),
            ("push_playbooks()", step_push_playbooks),
        ]
    )
    wt.netzero("tenants", before, _tenant_names(wt.c))
    wt.flush_residue()
    return wt.finish()


if __name__ == "__main__":
    raise SystemExit(main())
