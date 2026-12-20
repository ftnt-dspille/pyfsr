"""Appliances -- ``client.appliances``: the engine principals and their roles and teams.

An **appliance** is an actor (``record_type == "Appliance"``) that FortiSOAR
authenticates as when it acts on its own: the built-in ``Playbook`` appliance that
runs scheduled and triggered playbooks, the access nodes, and any appliance a
Security Administrator creates under Settings > Access Keys. Its authority is its
roles and teams, exactly as for a user: a playbook step runs with whatever the
Playbook appliance may read or write, so a new module stays out of reach until a
role that grants it is on the appliance.

``/api/3/appliances`` is the appliance view of the shared ``actors`` table. Roles
and teams are read with ``$relationships=true`` and written with a PUT of the
whole list; see :mod:`pyfsr.api.memberships` for the guard rails (add/remove
never drop other values, the last role or team is refused unless ``force=True``,
names are case-sensitive, the write is read back).

Example::

    from pyfsr import FortiSOAR

    client = FortiSOAR("https://soar.example.com", username="csadmin", password="...")
    pb = client.appliances.get("Playbook")
    print([r.name for r in client.appliances.get_roles("Playbook")])
    client.appliances.add_roles("Playbook", ["Security Administrator"])

Writing needs a username/password (JWT) client: FortiSOAR refuses an API key's
writes to appliances, people and API keys.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from ..auth.base import BaseAuth
from ..auth.guards import requires_jwt
from ..models import Role, Team
from ..models._system import Appliance, MembershipChange
from ..pagination import extract_members
from ..utils.iri import uuid_from_iri
from ..utils.validation import is_uuid as _is_uuid
from . import memberships
from .base import BaseAPI

_BASE = "/api/3/appliances"

_WRITE_REASON = (
    "the server refuses an API key's create/update of appliances (403 Access Denied, whatever the key's role)"
)


class ApplianceAPI(BaseAPI):
    """List and look up appliances, and set their roles and teams."""

    def list(self) -> list[Appliance]:
        """Every appliance on the box as typed :class:`~pyfsr.models.Appliance` records.

        Example::

            for appliance in client.appliances.list():
                print(appliance.name, appliance.uuid)
        """
        members = extract_members(self.client.get(_BASE, params={"$limit": 1000}))
        return [Appliance.model_validate(m) for m in members if isinstance(m, dict)]

    def get(self, ref: str) -> Appliance:
        """One appliance by uuid, IRI or name (names are case-sensitive).

        Raises ``ValueError`` when nothing matches, or when a name matches more
        than one appliance (use the uuid then).

        Example::

            playbook = client.appliances.get("Playbook")
            print(playbook.uuid)
        """
        return self._find(ref)

    def _find(self, ref: str) -> Appliance:
        appliances = self.list()
        text = (ref or "").strip()
        if text.startswith(f"{_BASE}/"):
            text = uuid_from_iri(text) or text
        if _is_uuid(text):
            for appliance in appliances:
                if appliance.uuid == text:
                    return appliance
            raise ValueError(f"no appliance with uuid {text!r} on this box")
        matches = [a for a in appliances if a.name == text]
        if len(matches) == 1:
            return matches[0]
        if matches:
            uuids = ", ".join(a.uuid or "?" for a in matches)
            raise ValueError(f"appliance name {text!r} matches {len(matches)} appliances ({uuids}); pass the uuid")
        names = sorted(a.name for a in appliances if a.name)
        raise ValueError(f"no appliance named {text!r} (names are case-sensitive). Appliances on this box: {names}")

    def _path(self, ref: str) -> str:
        return f"{_BASE}/{self._find(ref).uuid}"

    # ------------------------------------------------------------------ roles
    def get_roles(self, ref: str) -> list[Role]:
        """The roles an appliance holds, as typed :class:`~pyfsr.models.Role` records.

        Example::

            print([r.name for r in client.appliances.get_roles("Playbook")])
        """
        return memberships.members(self.client, self._path(ref), "roles")

    @requires_jwt(BaseAuth.OPERATION_ACTOR_WRITE, _WRITE_REASON)
    def add_roles(self, ref: str, roles: Iterable[Any], *, force: bool = False) -> MembershipChange:
        """Add roles to an appliance, keeping the ones it already has.

        ``roles`` are names, uuids, IRIs or role records. Names are case-sensitive.

        Example::

            change = client.appliances.add_roles("Playbook", ["Application Administrator"])
            print(change.added, change.after)
        """
        return self._change(ref, add=roles, force=force)

    @requires_jwt(BaseAuth.OPERATION_ACTOR_WRITE, _WRITE_REASON)
    def remove_roles(self, ref: str, roles: Iterable[Any], *, force: bool = False) -> MembershipChange:
        """Remove the named roles from an appliance; every other role is kept.

        Refused when it would leave the appliance with no role at all, unless
        ``force=True``.

        Example::

            change = client.appliances.remove_roles("Playbook", ["Application Administrator"])
            print(change.removed, change.after)
        """
        return self._change(ref, remove=roles, force=force)

    @requires_jwt(BaseAuth.OPERATION_ACTOR_WRITE, _WRITE_REASON)
    def set_roles(self, ref: str, roles: Iterable[Any], *, force: bool = False) -> MembershipChange:
        """Make ``roles`` the appliance's complete role list (replaces the current list).

        Refused when ``roles`` is empty and the appliance has roles now, unless
        ``force=True``.

        Example::

            client.appliances.set_roles("Playbook", ["Security Administrator", "Full App Permissions"])
        """
        return self._change(ref, replace=roles, force=force)

    # ------------------------------------------------------------------ teams
    def get_teams(self, ref: str) -> list[Team]:
        """The teams an appliance belongs to, as typed :class:`~pyfsr.models.Team` records.

        Example::

            print([t.name for t in client.appliances.get_teams("Playbook")])
        """
        return memberships.members(self.client, self._path(ref), "teams")

    @requires_jwt(BaseAuth.OPERATION_ACTOR_WRITE, _WRITE_REASON)
    def add_teams(self, ref: str, teams: Iterable[Any], *, force: bool = False) -> MembershipChange:
        """Add teams to an appliance, keeping the ones it already has.

        Example::

            client.appliances.add_teams("Playbook", ["SOC Team"])
        """
        return self._change(ref, add=teams, kind="teams", force=force)

    @requires_jwt(BaseAuth.OPERATION_ACTOR_WRITE, _WRITE_REASON)
    def remove_teams(self, ref: str, teams: Iterable[Any], *, force: bool = False) -> MembershipChange:
        """Remove the named teams from an appliance; the other teams are kept.

        Refused when it would leave the appliance in no team, unless ``force=True``.

        Example::

            client.appliances.remove_teams("Playbook", ["Tier 2 SOC"])
        """
        return self._change(ref, remove=teams, kind="teams", force=force)

    @requires_jwt(BaseAuth.OPERATION_ACTOR_WRITE, _WRITE_REASON)
    def set_teams(self, ref: str, teams: Iterable[Any], *, force: bool = False) -> MembershipChange:
        """Make ``teams`` the appliance's complete team list (replaces the current list).

        Example::

            client.appliances.set_teams("Playbook", ["SOC Team"])
        """
        return self._change(ref, replace=teams, kind="teams", force=force)

    # ----------------------------------------------------------------- helper
    def _change(self, ref: str, *, kind: str = "roles", force: bool = False, **lists: Any) -> MembershipChange:
        return memberships.change(
            self.client,
            subject_kind="appliance",
            path=self._path(ref),
            kind=kind,  # type: ignore[arg-type]
            force=force,
            **lists,
        )
