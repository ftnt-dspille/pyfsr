"""Roles and teams of a user or an appliance: read, add, remove and set.

FortiSOAR keeps who a principal is allowed to be as two relationship lists on its
record: ``roles`` and ``teams``. A user is ``/api/3/people/<uuid>``; an appliance
(the "Playbook" engine that runs scheduled playbooks, an access node) is
``/api/3/appliances/<uuid>``. Both are read with ``$relationships=true`` and
written with a PUT that carries the **whole** list, so every change here is a
read-modify-write: read the current list, compute the new one, write it, then
read it back and check the server kept it.

Guard rails shared by every method:

- ``add_*`` and ``remove_*`` change only the values named; the rest are kept.
- Removing the last role (or team) of a subject is refused unless ``force=True``.
- Names are matched case-sensitively. An unknown name fails before anything is
  written, with the close matches listed.
- The result is read back from the box; :class:`~pyfsr.models.MembershipChange` reports what
  the server now holds, not what was asked for.

Used by :class:`~pyfsr.api.users.UsersAPI` (``client.users``) and
:class:`~pyfsr.api.appliances.ApplianceAPI` (``client.appliances``).
"""

from __future__ import annotations

import difflib
from collections.abc import Iterable
from typing import Any, Literal

from ..models._system import MembershipChange
from ..utils.iri import uuid_from_iri
from ..utils.validation import is_uuid as _is_uuid

Kind = Literal["roles", "teams"]

_SINGULAR: dict[Kind, str] = {"roles": "role", "teams": "team"}
#: IRI prefix of each collection, with the trailing slash (``/api/3/roles/<uuid>``).
_IRI_PREFIX: dict[Kind, str] = {"roles": "/api/3/roles/", "teams": "/api/3/teams/"}


class MembershipVerificationError(RuntimeError):
    """FortiSOAR answered the write but the read-back does not show the change.

    Raised instead of returning a result that would claim a change the box does
    not hold. ``str(exc)`` names the subject, the field and what was read back.
    """


def _catalog(client: Any, kind: Kind) -> list[Any]:
    """Every role or team on the box, as typed records (fresh read, no cache)."""
    if kind == "roles":
        return list(client.roles.list())
    return list(client.teams.list({"$limit": 1000}))


def _ref_text(item: Any) -> str:
    """The text a caller gave for one role or team: a name, uuid, IRI or record."""
    if isinstance(item, str):
        return item.strip()
    if isinstance(item, dict):
        get = item.get
    else:

        def get(key: str) -> Any:
            return getattr(item, key, None)

    return str(get("uuid") or get("@id") or get("name") or "").strip()


def _unknown_message(kind: Kind, ref: str, catalog: list[Any]) -> str:
    single = _SINGULAR[kind]
    if _is_uuid(ref):
        return f"no {single} with uuid {ref!r} on this box"
    names = sorted(r.name for r in catalog if r.name)
    by_lower = {n.lower(): n for n in names}
    close = [by_lower[k] for k in difflib.get_close_matches(ref.lower(), list(by_lower), n=5, cutoff=0.5)]
    if close:
        hint = "Did you mean " + ", ".join(repr(n) for n in close) + "?"
    else:
        hint = "Known " + kind + " on this box: " + ", ".join(repr(n) for n in names) + "."
    return f"no {single} named {ref!r} (names are case-sensitive). {hint}"


def resolve(client: Any, kind: Kind, items: Iterable[Any], catalog: list[Any] | None = None) -> list[str]:
    """Turn roles or teams given as names, uuids, IRIs or records into uuids.

    Order is kept and duplicates dropped. Raises ``ValueError`` naming the
    first value that does not match, before any write happens.
    """
    catalog = _catalog(client, kind) if catalog is None else catalog
    known_uuids = {r.uuid for r in catalog if r.uuid}
    out: list[str] = []
    for item in items:
        ref = _ref_text(item)
        if not ref:
            raise ValueError(f"cannot read a {_SINGULAR[kind]} from {item!r}: pass a name, uuid, IRI or record")
        ref = ref.removeprefix(_IRI_PREFIX[kind])
        if ref in known_uuids:
            uuid = ref
        else:
            matches = [r for r in catalog if r.name == ref]
            if len(matches) != 1:
                raise ValueError(_unknown_message(kind, ref, catalog))
            uuid = matches[0].uuid
        if uuid not in out:
            out.append(uuid)
    return out


def _read(client: Any, path: str, kind: Kind) -> tuple[dict[str, Any], list[str]]:
    """The subject record (with relationships) and the uuids of its ``kind`` list."""
    record = client.get(path, params={"$relationships": "true"})
    ids: list[str] = []
    for item in record.get(kind) or []:
        iri = item.get("@id") if isinstance(item, dict) else item
        uuid = uuid_from_iri(iri)
        if uuid:
            ids.append(uuid)
    return record, ids


def _write(client: Any, path: str, kind: Kind, uuids: list[str]) -> None:
    """PUT the whole ``kind`` list of the subject (FortiSOAR replaces it)."""
    client.put(path, data={kind: [f"{_IRI_PREFIX[kind]}{u}" for u in uuids]})


def _display_name(record: dict[str, Any]) -> str | None:
    if record.get("name"):
        return str(record["name"])
    parts = [p for p in (record.get("firstname"), record.get("lastname")) if p]
    return " ".join(parts) or None


def members(client: Any, path: str, kind: Kind) -> list[Any]:
    """The roles or teams a subject holds, as typed :class:`~pyfsr.models.Role` / :class:`~pyfsr.models.Team` records.

    A uuid on the subject that no longer exists on the box is left out (there is
    no record to return for it).
    """
    _, ids = _read(client, path, kind)
    by_uuid = {r.uuid: r for r in _catalog(client, kind)}
    return [by_uuid[u] for u in ids if u in by_uuid]


def change(
    client: Any,
    *,
    subject_kind: Literal["user", "appliance"],
    path: str,
    kind: Kind,
    add: Iterable[Any] | None = None,
    remove: Iterable[Any] | None = None,
    replace: Iterable[Any] | None = None,
    force: bool = False,
) -> MembershipChange:
    """Read, change, write and read back one roles or teams list of a subject.

    Exactly one of ``add``/``remove`` (either may be given together) or ``replace``
    may be used. ``replace`` is the whole new list and is what ``set_*`` sends.
    """
    if replace is not None and (add is not None or remove is not None):
        raise ValueError("pass replace= on its own, or add= and/or remove= -- not both")
    if replace is None and add is None and remove is None:
        raise ValueError(f"pass the {kind} to add, remove or set")

    catalog = _catalog(client, kind)
    record, current = _read(client, path, kind)
    uuid = path.rstrip("/").rsplit("/", 1)[-1]
    name = _display_name(record)
    label = f"{subject_kind} {name!r}" if name else f"{subject_kind} {uuid}"

    if replace is not None:
        target = resolve(client, kind, replace, catalog)
    else:
        to_add = resolve(client, kind, add or [], catalog)
        to_remove = resolve(client, kind, remove or [], catalog)
        target = [u for u in current if u not in to_remove]
        target += [u for u in to_add if u not in target]

    if current and not target and not force:
        raise ValueError(
            f"refusing to remove every {_SINGULAR[kind]} from {label}: it would be left with none. "
            "Pass force=True to do it anyway."
        )

    if set(target) != set(current):
        _write(client, path, kind, target)
        _, after = _read(client, path, kind)
        if set(after) != set(target):
            raise MembershipVerificationError(
                f"FortiSOAR accepted the {kind} write for {label} but reads back "
                f"{len(after)} {kind} where {len(target)} were sent"
            )
        changed = True
    else:
        after = current
        changed = False

    names = {r.uuid: r.name for r in catalog}

    def show(uuids: list[str]) -> list[str]:
        return [names.get(u) or u for u in uuids]

    return MembershipChange(
        subject=subject_kind,
        uuid=uuid,
        name=name,
        field=kind,
        before=show(current),
        after=show(after),
        added=show([u for u in after if u not in current]),
        removed=show([u for u in current if u not in after]),
        changed=changed,
    )


__all__ = [
    "Kind",
    "MembershipVerificationError",
    "change",
    "members",
    "resolve",
]
