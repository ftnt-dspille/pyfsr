"""Shared helpers for resolving people records (resume attribution)."""

from __future__ import annotations

from typing import Any


def resolve_user_iri(client: Any) -> str:
    """A ``/api/3/people`` IRI to attribute a manual-input / resume action to.

    Prefers a person whose display name contains "admin" (the same recipe the
    FortiSOAR UI's service flows use), else the first people record. The
    ``wfinput_resume`` route 500s on 8.0.0 when the body carries no ``user``,
    so callers that cannot name a user should let this pick one.

    Tries the authenticated user's own record first (``GET /api/3/actors/current``): that attributes the action
    to the person who really took it and needs no People read permission, which a restricted role (for example a
    team-scoped role with no People grant) does not have. Falls back to scanning ``/api/3/people`` when the current
    actor is not a person (an API-key appliance) or the route fails.

    Raises:
        LookupError: the appliance has no people records to attribute to.
    """
    try:
        me = client.get("/api/3/actors/current")
        if isinstance(me, dict) and me.get("@type") == "Person" and str(me.get("@id", "")).startswith("/api/3/people/"):
            return me["@id"]
    except Exception:  # noqa: BLE001 - any failure falls back to the people scan below
        pass
    resp = client.get("/api/3/people", params={"$limit": 50})
    members = resp.get("hydra:member", []) if isinstance(resp, dict) else []
    if not members:
        raise LookupError("no people records found to attribute the action to")
    for m in members:
        name = f"{m.get('firstname') or ''} {m.get('lastname') or ''}".lower()
        if "admin" in name:
            return m["@id"]
    return members[0]["@id"]
