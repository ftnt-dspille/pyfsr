"""Team CRUD (``/api/3/teams``).

A FortiSOAR **team** owns records (the ``owners`` relationship) and scopes
visibility. Teams are their own ``/api/3/teams`` collection - first-class on the
client as ``client.teams`` ��� and accept uuids **or** friendly names anywhere a
team is referenced, resolved via a per-instance cache populated on first use.

Reads come back as typed :class:`~pyfsr.models.Team` records (dict-compatible,
so ``t["name"]`` / ``t.get("uuid")`` keep working). The role/team name→uuid
resolution helpers here are the single source of truth -
:meth:`pyfsr.api.users.UsersAPI.list_teams` and friends delegate to this class.

Example:
    >>> team = client.teams.create("Tier 1 SOC", description="front-line triage")
    >>> [t.name for t in client.teams.list() if t.description]
    ['Tier 1 SOC']
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from ..models import Team
from ..models.base import NameUuidMap
from ..pagination import extract_members
from ..utils.iri import uuid_from_iri
from ..utils.validation import is_uuid as _is_uuid
from .base import BaseAPI

_BASE = "/api/3/teams"


def team_ref(team: Any) -> str:
    """Reduce a team given as a uuid, IRI, name, record dict or model to one string.

    A record contributes its ``uuid`` (else its ``@id`` IRI, else its ``name``).
    Raises ``ValueError`` for anything that yields nothing, so a blank entry
    can never be turned into an empty ``teams`` list further down.
    """
    if isinstance(team, str):
        ref = team.strip()
    else:
        get = team.get if isinstance(team, dict) else lambda k: getattr(team, k, None)
        try:
            ref = str(get("uuid") or get("@id") or get("name") or "").strip()
        except Exception:  # noqa: BLE001 - an exotic object is just "not a team"
            ref = ""
    if not ref:
        raise ValueError(f"cannot read a team from {team!r}: pass a uuid, IRI, name or team record")
    return ref


class TeamsAPI(BaseAPI):
    """Team discovery and creation (``/api/3/teams``)."""

    _team_cache: dict[str, Team] | None = None  # name -> record

    def _team_by_name(self) -> dict[str, Team]:
        if self._team_cache is None:
            # Explicit $limit: with no params the server returns only its default
            # page (30 records on 8.0.x), so teams beyond page 1 silently vanish
            # from this cache -- name resolution false-misses ("team 'x' not
            # found") and get_or_create 409s on teams that do exist.
            # Live-verified on 8.0.0.
            self._team_cache = {t["name"]: t for t in self.list(params={"$limit": 1000}) if t.get("name")}
        return self._team_cache

    def _resolve_team_uuid(self, team: Any) -> str:
        """Accept a team uuid, IRI (``/api/3/teams/<uuid>``), name, dict or model; return the uuid."""
        team = team_ref(team)
        if team.startswith("/api/3/teams/"):
            team = uuid_from_iri(team) or team
        if _is_uuid(team):
            return team.strip()
        record = self._team_by_name().get(team)
        if not record:
            raise ValueError(f"team {team!r} not found; call list() to see available teams")
        return record["uuid"]

    # ------------------------------------------------------ name/uuid resolution
    def team_map(self) -> NameUuidMap:
        """Return ``{name: uuid}`` for all teams, cached for the instance lifetime.

        Returns a :class:`~pyfsr.models.NameUuidMap` - a mapping-style view
        (``teams["Tier 1 SOC"]``, iteration over the names).

        Example::

            teams = client.teams.team_map()
            print(teams["Tier 1 SOC"])
        """
        return NameUuidMap(root={name: t["uuid"] for name, t in self._team_by_name().items()})

    def team_uuid_by_name(self, name: str) -> str | None:
        """Look up a team UUID by display name (case-sensitive); ``None`` if absent.

        Example::

            uuid = client.teams.team_uuid_by_name("Tier 1 SOC")
            if uuid is None:
                print("no such team")
        """
        return self.team_map().get(name)

    def _resolve_teams(self, teams: Sequence[Any]) -> list[str]:
        """Accept team UUIDs, IRIs or names; return UUIDs. Raises ``ValueError`` for unknown names."""
        return [self._resolve_team_uuid(t) for t in teams]

    # ------------------------------------------------------------------- read
    def list(self, params: dict[str, Any] | None = None) -> list[Team]:
        """List all teams (``GET /api/3/teams``) as typed :class:`~pyfsr.models.Team` records.

        Doctest:

            >>> from pyfsr._testing import demo_client
            >>> client = demo_client()
            >>> teams = client.teams.list()
            >>> len(teams)
            1
            >>> teams[0].name
            'SOC Team'
        """
        return [Team.model_validate(m) for m in extract_members(self.client.get(_BASE, params=params))]

    def get(self, team: str) -> Team:
        """Fetch one team by uuid or name as a :class:`~pyfsr.models.Team`.

        Example::

            team = client.teams.get("Tier 1 SOC")  # uuid or name
            print(team.uuid, team.description)
        """
        uuid = self._resolve_team_uuid(team)
        return Team.model_validate(self.client.get(f"{_BASE}/{uuid}"))

    # ------------------------------------------------------------------ write
    def _relations(
        self,
        parents: Sequence[str] | None,
        children: Sequence[str] | None,
        siblings: Sequence[str] | None,
    ) -> dict[str, Any]:
        """The hierarchy fields to send, as team IRIs; names, uuids and IRIs are accepted."""
        body: dict[str, Any] = {}
        for field, teams in (("parents", parents), ("children", children), ("siblings", siblings)):
            if teams is not None:
                bare = [t.rsplit("/", 1)[-1] if str(t).startswith(f"{_BASE}/") else t for t in teams]
                body[field] = [f"{_BASE}/{u}" for u in self._resolve_teams(bare)]
        return body

    def create(
        self,
        name: str,
        *,
        description: str | None = None,
        parents: Sequence[str] | None = None,
        children: Sequence[str] | None = None,
        siblings: Sequence[str] | None = None,
    ) -> Team:
        """Create a team (``POST /api/3/teams``).

        Only ``name`` is required. ``parents``/``children``/``siblings`` place it in
        the team hierarchy (names, uuids or IRIs): members of a *parent* team see
        and edit the records its child teams own, child teams do not see each
        other, and siblings share records both ways. Live-verified on 8.0.0: with
        "SOC Team" as parent of per-student teams, the Playbook appliance (a SOC
        Team member) can update a student's alert, and other students still get 403.

        Example::

            team = client.teams.create(
                "Student 1",
                description="Per-student lab team",
                parents=["SOC Team"],  # SOC Team members can see and edit what this team owns
            )
        """
        body: dict[str, Any] = {"name": name}
        if description is not None:
            body["description"] = description
        body.update(self._relations(parents, children, siblings))
        team = Team.model_validate(self.client.post(_BASE, data=body))
        self._team_cache = None  # name→record cache is now stale
        return team

    def get_or_create(
        self,
        name: str,
        *,
        description: str | None = None,
        parents: Sequence[str] | None = None,
    ) -> tuple[Team, bool]:
        """Idempotently ensure team ``name`` exists; return ``(team, created)``.

        If a team with that name already exists, it is returned unchanged (its
        ``description`` is **not** modified), except that ``parents`` it lacks are
        added. Returns ``created=True`` only when the team was newly created.

        Example::

            team, created = client.teams.get_or_create("Student 1", parents=["SOC Team"])
            # Adds missing parents to an existing team; the description is not changed.
        """
        existing = self.team_uuid_by_name(name)
        if existing is not None:
            if parents:
                self.add_parents(name, parents)
            return self.get(name), False
        return self.create(name, description=description, parents=parents), True

    def update(
        self,
        team: str,
        *,
        name: str | None = None,
        description: str | None = None,
        parents: Sequence[str] | None = None,
        children: Sequence[str] | None = None,
        siblings: Sequence[str] | None = None,
    ) -> Team:
        """Update a team (``PUT /api/3/teams/<uuid>``).

        ``team`` is a uuid or current name. Only the given fields are sent (a
        partial update). ``parents``/``children``/``siblings`` REPLACE that list
        (``[]`` clears it; see :meth:`add_parents` to add one); omitted, a list is
        left as it is. Returns the full updated :class:`~pyfsr.models.Team`.

        Example::

            client.teams.update("Tier 1 SOC", description="First-line alert triage")
        """
        uuid = self._resolve_team_uuid(team)
        body: dict[str, Any] = {}
        if name is not None:
            body["name"] = name
        if description is not None:
            body["description"] = description
        body.update(self._relations(parents, children, siblings))
        if not body:
            raise ValueError("update() needs at least one of name= or description= (or parents=/children=/siblings=)")
        updated = Team.model_validate(self.client.put(f"{_BASE}/{uuid}", data=body))
        self._team_cache = None  # a renamed team invalidates the name→record cache
        return updated

    def hierarchy(self, team: str) -> Team:
        """The team read with ``$relationships=true``: its ``parents``/``children``/
        ``siblings`` as :class:`~pyfsr.models.TeamRef` rows (``parent_names`` etc.).

        Example::

            team = client.teams.hierarchy("Tier 1 SOC")
            print(team.parents, team.children)
        """
        uuid = self._resolve_team_uuid(team)
        return Team.model_validate(self.client.get(f"{_BASE}/{uuid}", params={"$relationships": "true"}))

    def add_parents(self, team: str, parents: Sequence[str]) -> Team:
        """Add ``parents`` to ``team``'s parent teams, keeping the ones it has.

        Example::

            client.teams.add_parents("Tier 1 SOC", ["SOC Team"])  # keeps existing parents
        """
        current = self.hierarchy(team)
        have = [t.rsplit("/", 1)[-1] if isinstance(t, str) else (t.uuid or "") for t in current.parents or []]
        return self.update(current.uuid or team, parents=list(dict.fromkeys([*have, *parents])))

    def delete(self, team: str) -> None:
        """Delete a team (``DELETE /api/3/teams/<uuid>``). ``team`` is a uuid or name.

        Example::

            client.teams.delete("Old Team")  # destructive: removes the team
        """
        uuid = self._resolve_team_uuid(team)
        self.client.delete(f"{_BASE}/{uuid}")
        self._team_cache = None
