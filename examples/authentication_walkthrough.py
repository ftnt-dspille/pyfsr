"""Walkthrough of ``docs/source/guides/authentication.md`` -- API keys end to end.

Cost model: every step is read-only except one transient API key the run
mints with ``ensure_usable()``, exercises, and deletes before the summary
(the netzero check compares this walkthrough's api-key bindings before and
after). The das user row behind the binding can outlive the binding on some
builds -- the run requests the shortest validity (1 day) and says so if the
row remains. ``retrievable_mode`` is never touched: the plaintext comes back
inside the create/regenerate responses, and toggling the flag trips the das
``encrypt(preserve_compatibility)`` bug. Sign-in policy writes
(``set_token_lifetime`` and friends) are an explicit SKIP -- they
reconfigure how every user signs in, which is never net-zero.

Live-verified on 8.0.1: a fresh binding returns its plaintext from
``ensure_usable()`` with the mode off, the key client identifies as the
``ApiKey`` actor, ``whoami()`` raises ``UnsupportedAuthOperationError``
under it, and ``regenerate()`` hands back a new plaintext in its response.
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

from pyfsr import FortiSOAR
from pyfsr.exceptions import UnsupportedAuthOperationError

PREFIX = "zz-pyfsr-auth-wt-"


def _binding_names(c) -> list[str]:
    """Sorted names of this walkthrough's bindings (the netzero snapshot)."""
    return sorted(k["name"] for k in c.api_keys.list() if str(k.get("name", "")).startswith(PREFIX))


def step_jwt_actor(c, ctx: dict) -> tuple[str, str]:
    """``whoami()`` -- the password/JWT client can always ask who it is."""
    ident = c.users.identify()
    who = c.users.whoami()
    if not who:
        return FAIL, f"whoami() returned {who!r}"
    if hasattr(who, "get"):
        name = who.get("name") or who.get("username") or who.get("loginid") or "ok"
    else:
        name = getattr(who, "name", None) or getattr(who, "loginid", None) or "ok"
    return PASS, f"identify(): auth_mode={ident.get('auth_mode')!r} | whoami: {name}"


def step_ensure_usable(c, ctx: dict) -> tuple[str, str]:
    """``ensure_usable()`` -- binding + plaintext in one call (net-zero begins)."""
    name = f"{PREFIX}{int(time.time())}"
    binding, plaintext = c.api_keys.ensure_usable(
        name=name,
        teams=["SOC Team"],
        roles=["Full App Permissions"],
        api_key_validity=1,  # shortest window: nothing outlives the run by much
    )
    ctx["name"] = name
    ctx["binding_uuid"] = binding["uuid"]
    ctx["user_uuid"] = binding["userId"]
    ctx["plaintext"] = plaintext
    if not plaintext:
        return FAIL, "ensure_usable returned no plaintext (response shape changed?)"
    return PASS, f"binding {name}: plaintext len={len(plaintext)} (deleted again in the cleanup step)"


def step_key_client(c, ctx: dict) -> tuple[str, str]:
    """A client built on the key: ``identify()`` works, ``whoami()`` is refused."""
    kc = FortiSOAR(c.base_url, token=ctx["plaintext"], verify_ssl=False, suppress_insecure_warnings=True)
    ident = kc.users.identify()
    if ident.get("auth_mode") != "api_key":
        return FAIL, f"key client identify() auth_mode={ident.get('auth_mode')!r}"
    try:
        kc.users.whoami()
    except UnsupportedAuthOperationError:
        pass
    else:
        return FAIL, "whoami() did not raise under the key client"
    kc.alerts.list(params={"$limit": 1})  # any successful read proves the key authenticates
    return PASS, f"identify(): api_key actor {ident.get('name')!r} | whoami() refused | read OK"


def step_get_or_create_grants(c, ctx: dict) -> tuple[str, str]:
    """``get_or_create()`` is idempotent by name; ``grants()`` resolves names."""
    binding, created = c.api_keys.get_or_create(
        name=ctx["name"],
        user_uuid=ctx["user_uuid"],
        roles=["Full App Permissions"],
        teams=["SOC Team"],
    )
    if created:
        return FAIL, "get_or_create created a second binding instead of matching by name"
    g = c.api_keys.grants(ctx["name"])
    if g is None:
        return FAIL, "grants() found nothing for a binding that exists"
    teams, roles = list(g.teams), list(g.roles)
    if "SOC Team" not in teams or not roles:
        return FAIL, f"unexpected grants: teams={teams} roles={roles}"
    return PASS, f"reused binding {binding['uuid'][:8]}… | grants: teams={teams} roles={roles}"


def step_user_lifecycle(c, ctx: dict) -> tuple[str, str]:
    """``api_users`` lifecycle on our own user, ending with ``regenerate()``."""
    u = ctx["user_uuid"]
    c.api_users.deactivate(u)
    c.api_users.activate(u)
    c.api_users.reset_validity(u, 1)
    fresh = c.api_users.regenerate(u, api_key_validity=1)
    ak = fresh.get("api_key") if hasattr(fresh, "get") else None
    new_key = ak.get("key") if isinstance(ak, dict) else getattr(getattr(fresh, "api_key", None), "key", None)
    if not new_key:
        return FAIL, "regenerate() response carried no plaintext under api_key.key"
    if new_key == ctx["plaintext"]:
        return FAIL, "regenerate() returned the same key value"
    return PASS, "deactivate/activate/reset_validity OK; regenerate() returned a NEW plaintext in the response"


def step_plaintext_signal(c, ctx: dict) -> tuple[str, str]:
    """``get_plaintext()`` -- ``None`` for a masked key means regenerate, not missing."""
    if c.auth_config.is_api_key_retrievable():
        return SKIP, "retrievable_mode is on here -- masking cannot be demonstrated"
    got = c.api_keys.get_plaintext(ctx["user_uuid"])
    if got is None:
        return PASS, "mode off -> None (the documented signal to regenerate, not 'no key')"
    return FAIL, f"expected None under retrievable_mode off, got a {len(got)}-char key"


def step_auth_config(c, ctx: dict) -> tuple[str, str]:
    """``auth_config`` read -- the global flag, without touching it."""
    flag = c.auth_config.is_api_key_retrievable()
    if not isinstance(flag, bool):
        return FAIL, f"is_api_key_retrievable() returned {flag!r}"
    return PASS, f"retrievable_mode={flag} (never toggled -- the mode-on path trips the das encrypt bug)"


def step_policy_writes(c, ctx: dict) -> tuple[str, str]:
    """Sign-in policy setters change how every user signs in."""
    return (
        SKIP,
        "set_token_lifetime/set_idle_timeout/set_max_session reconfigure sign-in for every user -- skipped by design",
    )


def step_cleanup(c, ctx: dict) -> tuple[str, str]:
    """Retire the probe key: revoke the user, delete the binding."""
    notes: list[str] = []
    try:
        c.api_users.revoke(ctx["user_uuid"])
        notes.append("user revoked")
    except Exception as exc:  # noqa: BLE001 - report, keep cleaning up
        notes.append(f"user revoke refused ({type(exc).__name__})")
    try:
        if any(k["uuid"] == ctx["binding_uuid"] for k in c.api_keys.list()):
            c.api_keys.delete(ctx["binding_uuid"])
            notes.append("binding deleted")
        else:
            notes.append("binding already gone (revoke removed it)")
    except Exception as exc:
        ctx.setdefault("residue", []).append(
            f"api-key binding {ctx['binding_uuid']} ({ctx['name']}) could not be deleted: {note_first(exc)}"
        )
        return FAIL, "binding delete failed -- recorded as residue"
    try:
        c.api_users.get(ctx["user_uuid"])
        notes.append("das user row remains (expires after its 1-day validity)")
    except Exception:
        notes.append("das user row gone")
    return PASS, "; ".join(notes)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    add_instance_arg(parser)
    args = parser.parse_args()
    quiet_ssl_warnings()
    wt = Walkthrough(connect(args), traceback=args.traceback)
    before = _binding_names(wt.c)
    wt.run(
        [
            ("whoami() under the password client", step_jwt_actor),
            ("ensure_usable(): mint binding + plaintext", step_ensure_usable),
            ("key client: identify / whoami guard / read", step_key_client),
            ("get_or_create() idempotent + grants()", step_get_or_create_grants),
            ("api_users lifecycle + regenerate()", step_user_lifecycle),
            ("get_plaintext(): the masked-key signal", step_plaintext_signal),
            ("auth_config read (retrievable_mode)", step_auth_config),
            ("sign-in policy writes", step_policy_writes),
            ("cleanup: revoke + delete the probe key", step_cleanup),
        ]
    )
    wt.netzero("api-key bindings from this walkthrough", before, _binding_names(wt.c))
    wt.flush_residue()
    return wt.finish()


if __name__ == "__main__":
    raise SystemExit(main())
