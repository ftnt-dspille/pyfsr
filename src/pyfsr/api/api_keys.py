"""API-key bindings -- ``/api/3/api_keys``.

An *API key* is the binding that attaches roles/teams to an **API-key user**
-- the user record created via :class:`~pyfsr.api.api_users.ApiKeyUsersAPI`,
which carries the key material. Creating a usable key is two steps,
mirroring the product:

1. ``client.api_users.create(api_key_validity=...)`` → ``POST /api/auth/users``
   returns ``{"uuid", "api_key": {"key": "<plaintext>", "retrievable": bool}}``.
   The plaintext ``key`` is available **only here, at creation time** (unless
   the user was created while global ``retrievable_mode`` was on, in which
   case :meth:`~pyfsr.api.api_users.ApiKeyUsersAPI.get` with
   ``show_api_key=True`` recovers it).
2. ``client.api_keys.create(name=..., user_uuid=..., roles=..., teams=...)``
   → ``POST /api/3/api_keys`` binds roles/teams to that user.

``roles`` / ``teams`` accept IRIs (``/api/3/roles/<uuid>``,
``/api/3/teams/<uuid>``) **or** friendly names -- resolved via the shared
:class:`~pyfsr.api.users.UsersAPI` maps, the same convention as
:meth:`~pyfsr.api.users.UsersAPI.create`.

**Teams matter for agents.** A record is owned by the team(s) of whoever creates
it, and an *agent* record is then configured by the appliance's own message
router, which can only read records on the team the agent is linked to (the
**SOC Team** by default). An API key on any other team creates agent records the
router cannot see: the record sticks at ``Configuration In Progress`` forever,
the router logs ``404 .../api/3/agents/<uuid>``, and the same ``agents.create``
works with a username/password. Keep keys that provision agents on ``SOC Team``
(:data:`DEFAULT_TEAM`); :meth:`ApiKeysAPI.grants` reads a key's teams and roles
and :meth:`ApiKeysAPI.ensure_team` repairs them.

Accessed as ``client.api_keys``.

Example:
    >>> client = demo_client()
    >>> keys = client.api_keys.list()
    >>> len(keys)
    1
    >>> keys[0]["name"]
    'api-key-demo'
"""

from __future__ import annotations

import logging
from typing import Any

from ..auth.base import BaseAuth
from ..auth.guards import requires_jwt
from ..models import ApiKey
from ..models._system import ApiKeyGrants
from ..pagination import extract_members
from .base import BaseAPI

_BASE = "/api/3/api_keys"

#: The team agent records are linked to by default, and so the team a key that
#: provisions agents must be on. :meth:`ApiKeysAPI.ensure_usable` prefers it.
DEFAULT_TEAM = "SOC Team"

_logger = logging.getLogger(__name__)


def _api_key_plaintext(client: Any, user_uuid: str) -> str | None:
    """Recover an API-key user's plaintext (``GET /api/auth/users?show_api_key``).

    Returns ``None`` when the key is masked -- i.e. its per-key ``retrievable``
    flag is false (the key was created while global ``retrievable_mode`` was off).
    A masked key is non-empty (``"xxxx…d517"``) but useless, so the ``retrievable``
    flag -- not the key's truthiness -- is what decides recoverability. Callers
    should :meth:`~pyfsr.api.api_users.ApiKeyUsersAPI.regenerate` when this
    returns ``None`` (verified live: toggling ``retrievable_mode`` on does not
    retroactively unmask existing keys).
    """
    u = client.api_users.get(user_uuid, show_api_key=True)
    ak = u.get("api_key") or {}
    if not ak.get("retrievable"):
        return None
    return ak.get("key")


def _response_plaintext(user: Any) -> str | None:
    """Pull the plaintext key out of a create/regenerate ``ApiKeyUser`` response.

    ``POST``/``PUT /api/auth/users`` echo the freshly minted key under
    ``api_key.key`` -- the *only* moment the plaintext is exposed (a masked key
    can never be unmasked afterwards, regardless of ``retrievable_mode``). This
    avoids the ``retrievable_mode`` global flag entirely, which on FortiSOAR
    7.6.5 / 8.0.0 activates a broken ``encrypt(preserve_compatibility=...)``
    path that 400s all API-key creation.
    """
    ak = user.get("api_key") or {} if hasattr(user, "get") else {}
    return ak.get("key") or None


class ApiKeysAPI(BaseAPI):
    """Create and inspect API-key bindings (roles/teams on an API-key user)."""

    def list(self, params: dict[str, Any] | None = None) -> list[ApiKey]:
        """List API-key bindings (``GET /api/3/api_keys``) as typed :class:`~pyfsr.models.ApiKey` records.

        Each member carries ``name``, ``userId``, ``roles``, ``teams`` (the key
        value itself is masked).

        Example:
            >>> client = demo_client()
            >>> keys = client.api_keys.list()
            >>> len(keys)
            1
            >>> keys[0]["name"]
            'api-key-demo'
        """
        return [ApiKey.model_validate(m) for m in extract_members(self.client.get(_BASE, params=params))]

    def get(self, uuid: str) -> ApiKey:
        """Fetch one API-key binding by uuid (``GET /api/3/api_keys/{uuid}``).

        Example:
            >>> client = demo_client()
            >>> key = client.api_keys.get("660e8400-e29b-41d4-a716-446655440008")
            >>> key["name"]
            'api-key-demo'
            >>> key["userId"]
            '550e8400-e29b-41d4-a716-446655440007'
        """
        return ApiKey.model_validate(self.client.get(f"{_BASE}/{uuid}"))

    @requires_jwt(
        BaseAuth.OPERATION_AUTH,
        "the api_keys module refuses writes from API-key principals (403 Access "
        "Denied, even with admin-equivalent grants)",
    )
    def create(
        self,
        *,
        name: str,
        user_uuid: str,
        roles: list[str] | None = None,
        teams: list[str] | None = None,
    ) -> ApiKey:
        """Create an API key: grant roles/teams to an API-key user (``POST /api/3/api_keys``).

        Step 2 of making a key; step 1 is :meth:`~pyfsr.api.api_users.ApiKeyUsersAPI.create`.

        Args:
            name: friendly identifier for the key binding.
            user_uuid: the API-key user's uuid (from
                :meth:`~pyfsr.api.api_users.ApiKeyUsersAPI.create`).
            roles: optional role IRIs or names (resolved via
                :meth:`~pyfsr.api.roles.RolesAPI.role_uuid_by_name`).
            teams: team IRIs or names (resolved via
                :meth:`~pyfsr.api.teams.TeamsAPI.team_uuid_by_name`).
                **Required** -- at least one. A key with no team gets 403 on
                every record create/update, so an empty ``teams`` is refused
                (``ValueError``).

        Example:
            >>> client = demo_client_jwt()
            >>> key = client.api_keys.create(
            ...     name="test-key",
            ...     user_uuid="550e8400-e29b-41d4-a716-446655440007",
            ...     teams=["SOC Team"],
            ... )
            >>> key["name"]
            'api-key-demo'
        """
        if not teams:
            # A team is REQUIRED: a key with an empty ``teams`` authenticates
            # and reads fine but gets 403 on every record create/update, which
            # is silent misconfiguration. Refuse before the POST.
            raise ValueError(
                f"cannot create API key {name!r} with no team: a teamless key gets 403 "
                "on every record create/update (FortiSOAR requires at least one team). "
                "Pass teams=[...]."
            )
        body: dict[str, Any] = {"name": name, "userId": user_uuid}
        if roles is not None:
            body["roles"] = self._resolve_roles(list(roles))
        body["teams"] = self._resolve_teams(list(teams))
        return ApiKey.model_validate(self.client.post(_BASE, data=body))

    @requires_jwt(
        BaseAuth.OPERATION_AUTH,
        "the api_keys module refuses writes from API-key principals (403 Access "
        "Denied, even with admin-equivalent grants)",
    )
    def update(self, uuid: str, **fields: Any) -> ApiKey:
        """Partially update an API-key binding (``PUT /api/3/api_keys/{uuid}``).

        Pass only the keys to change, e.g. ``teams=[...]``, ``roles=[...]``.
        ``roles``/``teams`` accept IRIs or names, like :meth:`create`.

        Example:
            >>> client = demo_client_jwt()
            >>> key = client.api_keys.update("660e8400-e29b-41d4-a716-446655440008", name="updated-key")
            >>> key["name"]
            'api-key-demo'
        """
        if "roles" in fields and fields["roles"] is not None:
            fields["roles"] = self._resolve_roles(list(fields["roles"]))
        if "teams" in fields and fields["teams"] is not None:
            fields["teams"] = self._resolve_teams(list(fields["teams"]))
        return ApiKey.model_validate(self.client.put(f"{_BASE}/{uuid}", data=fields))

    def delete(self, uuid: str) -> None:
        """Delete an API-key binding (``DELETE /api/3/api_keys/{uuid}``).

        Removes the role/team binding. The underlying API-key *user* is separate
        -- revoke it via
        :meth:`~pyfsr.api.api_users.ApiKeyUsersAPI.revoke` if it should no longer
        authenticate.

        Example::

            # Removes only the binding; revoke the API-key user too to stop it authenticating.
            client.api_keys.delete("<binding-uuid>")
        """
        self.client.delete(f"{_BASE}/{uuid}")

    def get_plaintext(self, user_uuid: str) -> str | None:
        """Recover an API-key user's plaintext key, or ``None`` if it is masked.

        Public wrapper over the ``GET /api/auth/users?show_api_key`` recovery flow.
        Returns ``None`` when the key's per-key ``retrievable`` flag is false (it was
        minted while global ``retrievable_mode`` was off) -- a masked key is non-empty
        but useless, so ``None`` signals "regenerate it" rather than "no key". Toggling
        ``retrievable_mode`` on does **not** retroactively unmask existing keys, so a
        ``None`` here means :meth:`~pyfsr.api.api_users.ApiKeyUsersAPI.regenerate`.

        Example::

            key = client.api_keys.get_plaintext("<api-key-user-uuid>")
            if key is None:
                print("key is masked: call regenerate() instead")
        """
        return _api_key_plaintext(self.client, user_uuid)

    def get_or_create(
        self,
        *,
        name: str,
        user_uuid: str,
        roles: list[str] | None = None,
        teams: list[str] | None = None,
    ) -> tuple[ApiKey, bool]:
        """Find an existing binding by ``name``, or create if absent.

        Returns ``(binding, created)`` -- idempotent by ``name`` (the natural
        key for an API-key binding). When an existing binding is reused, the
        plaintext key is **not** available here; capture it from
        :meth:`~pyfsr.api.api_users.ApiKeyUsersAPI.create` or recover via
        ``show_api_key=True`` (requires ``retrievable_mode``).

        NB: this matches on ``name`` only; a pre-existing binding bound to a
        *different* user or teams is returned as-is. Call :meth:`update` to
        reconcile teams/roles if a stale binding must be repaired.

        Example::

            binding, created = client.api_keys.get_or_create(
                name="automation",
                user_uuid="<api-key-user-uuid>",
                roles=["Full App Permissions"],
                teams=["SOC Team"],
            )
        """
        for k in self.list(params={"name": name}):
            if k.get("name") == name:
                return k, False
        return self.create(name=name, user_uuid=user_uuid, roles=roles, teams=teams), True

    def ensure_usable(
        self,
        *,
        name: str,
        teams: list[str] | None = None,
        roles: list[str] | None = None,
        api_key_validity: int = 365,
    ) -> tuple[ApiKey, str]:
        """Find or create an API-key binding by ``name`` and return its plaintext.

        The one-call version of the two-step key lifecycle for callers that need
        to *use* a key (e.g. to build a second client that authenticates as a
        specific team). Coordinates the pieces :meth:`get_or_create` leaves to
        the caller:

        1. Finds an existing binding by ``name``; if none, creates the API-key
           user (:meth:`~pyfsr.api.api_users.ApiKeyUsersAPI.create`) and binds it
           (:meth:`create`). A freshly created user returns its plaintext key in
           the create response.
        2. On a *reused* binding the original plaintext is gone (a masked key can
           never be unmasked after the fact), so
           :meth:`~pyfsr.api.api_users.ApiKeyUsersAPI.regenerate` mints a fresh
           key -- its plaintext comes back in the regenerate **response**. This
           invalidates the previous key value for that binding.
        3. Reconciles ``teams``/``roles`` on a reused binding.

        This deliberately does **not** touch the global ``retrievable_mode``
        flag. ``retrievable_mode`` only enables recovering a key *later* via
        ``GET …?show_api_key=true``; capturing the plaintext from the
        create/regenerate response makes it unnecessary. Toggling it on also
        activates a broken ``apikeys_helper`` branch that calls
        ``encrypt(preserve_compatibility=...)`` -- unsupported by the shipped
        ``PasswordModule`` on FortiSOAR 7.6.5 / 8.0.0 -- which makes *all*
        API-key creation fail with HTTP 400 on those builds.

        **Auto-discovery of teams and roles.** FortiSOAR requires an API key
        to be on at least one team to create records, and without roles the key
        has no permissions at all. When ``teams`` is ``None``, ``"SOC Team"``
        is assigned if the instance has it (agent records are linked to it by
        default, and a key on another team cannot provision agents), otherwise
        the first available team (with a warning). When ``roles`` is
        ``None``, ``"Full App Permissions"`` is used if it exists on the
        instance (with a warning). Pass explicit ``teams``/``roles`` to
        override.

        Idempotent by ``name`` (reuse regenerates). Returns ``(binding, plaintext)``.
        ``teams``/``roles`` accept IRIs or names (resolved like :meth:`create`).

        Raises:
            RuntimeError: if the create/regenerate response carries no plaintext.

        Example::

            binding, key = client.api_keys.ensure_usable(name="automation", teams=["SOC Team"])
            # Keep the plaintext secret out of logs; it is the only copy you get.
            bot = FortiSOAR("https://fortisoar.example.com", api_key=key)
        """
        client = self.client

        # ── auto-discover teams when omitted ──────────────────────────────
        # FortiSOAR requires at least one team on an API key to create records.
        # Without it, every write returns 403 "A user must be on at least one
        # team in order to create records." Auto-assign DEFAULT_TEAM when the box
        # has it (agent records are linked to it, and a key on another team
        # creates agents the router cannot configure), else the first team.
        if teams is None:
            available_teams = client.teams.list()
            if available_teams:
                names = [t["name"] for t in available_teams]
                teams = [DEFAULT_TEAM if DEFAULT_TEAM in names else names[0]]
                _logger.warning(
                    "ensure_usable: no teams specified -- auto-assigned %r%s. "
                    "Pass teams=[...] explicitly to control team membership.",
                    teams[0],
                    ""
                    if teams[0] == DEFAULT_TEAM
                    else f" ({DEFAULT_TEAM!r} does not exist here; agents created with this key "
                    "will not be configured by the message router)",
                )
            else:
                _logger.warning(
                    "ensure_usable: no teams specified and no teams exist on "
                    "the instance -- the key will not be able to create records."
                )

        # ── default roles when omitted ────────────────────────────────────
        # Without roles the key authenticates but has zero permissions (every
        # endpoint returns 403). Default to "Full App Permissions" if it exists.
        if roles is None:
            role_map = client.roles.role_map()
            if "Full App Permissions" in role_map:
                roles = ["Full App Permissions"]
                _logger.warning(
                    "ensure_usable: no roles specified -- defaulting to "
                    "'Full App Permissions'. Pass roles=[...] to control "
                    "permissions."
                )
            elif role_map:
                _logger.warning(
                    "ensure_usable: no roles specified and 'Full App "
                    "Permissions' not found on the instance -- the key will "
                    "have no permissions. Available roles: %s",
                    ", ".join(sorted(role_map)),
                )

        existing = next((k for k in self.list(params={"name": name}) if k.get("name") == name), None)
        if existing:
            binding = existing
            user_uuid = existing["userId"]
            created = False
            # The original plaintext is unrecoverable on reuse -- mint a fresh one
            # and read it straight from the regenerate response.
            plaintext = _response_plaintext(client.api_users.regenerate(user_uuid, api_key_validity=api_key_validity))
        else:
            u = client.api_users.create(api_key_validity=api_key_validity, warn_unbound=False)
            user_uuid = u["uuid"]
            binding = self.create(name=name, user_uuid=user_uuid, roles=roles, teams=teams)
            created = True
            plaintext = _response_plaintext(u)

        # Reconcile teams/roles on a reused binding (get_or_create matches on
        # name only and returns a possibly-stale binding as-is). Only pass the
        # keys that were supplied so we don't null out the other side.
        if not created:
            reconcile: dict[str, Any] = {}
            if teams is not None:
                reconcile["teams"] = teams
            if roles is not None:
                reconcile["roles"] = roles
            if reconcile:
                self.update(binding["uuid"], **reconcile)

        if not plaintext:
            raise RuntimeError(
                f"create/regenerate response for API key {name!r} (user {user_uuid}) carried no plaintext key value"
            )
        return binding, plaintext

    # --------------------------------------------------------------- helpers
    def grants(self, name: str) -> ApiKeyGrants | None:
        """Team and role *names* of the API key ``name``, or ``None`` when no such key exists.

        The list view omits them and the binding returns IRIs only with
        ``$relationships=true``; this resolves both to names. Returns a typed
        :class:`~pyfsr.models.ApiKeyGrants` (dict-compatible:
        ``{"uuid", "teams": [...], "roles": [...]}``).

        Example:
            >>> client = demo_client()
            >>> client.api_keys.grants("no-such-key") is None
            True
        """
        binding = next((k for k in self.list(params={"name": name}) if k.get("name") == name), None)
        if binding is None:
            return None
        full = self.client.get(f"{_BASE}/{binding['uuid']}", params={"$relationships": "true"})

        def names(kind: str, iris: Any) -> list[str]:
            members = extract_members(self.client.get(f"/api/3/{kind}", params={"$limit": 200}))
            by_id = {m["uuid"]: m["name"] for m in members}
            return [by_id.get(str(i).rsplit("/", 1)[-1], str(i)) for i in iris or []]

        return ApiKeyGrants(
            uuid=binding["uuid"],
            teams=names("teams", full.get("teams")),
            roles=names("roles", full.get("roles")),
        )

    def ensure_team(self, name: str, team: str = DEFAULT_TEAM) -> ApiKeyGrants:
        """Make sure the key ``name`` is on ``team``, keeping the teams it already has.

        Does not regenerate the key, so the plaintext in use stays valid. Returns the
        key's grants (see :meth:`grants`) after the change.

        Raises:
            LookupError: the key does not exist.
            ValueError: ``team`` does not exist on this instance.

        Example::

            grants = client.api_keys.ensure_team("automation", team="Tier 1 SOC")
            print(grants["teams"])
        """
        g = self.grants(name)
        if g is None:
            raise LookupError(f"no API key named {name!r}")
        if team in g["teams"]:
            return g
        if team not in [t["name"] for t in self.client.teams.list()]:
            on = ", ".join(g["teams"]) or "no team"
            raise ValueError(f"team {team!r} does not exist on this instance (key {name!r} is on: {on})")
        self.update(g["uuid"], teams=[*g["teams"], team])
        return self.grants(name) or g

    def _resolve_roles(self, roles: list[str]) -> list[str]:
        """Accept role UUIDs or names; return UUIDs (delegates to RolesAPI)."""
        return self.client.roles._resolve_roles(roles)

    def _resolve_teams(self, teams: list[str]) -> list[str]:
        """Accept team UUIDs or names; return UUIDs (delegates to TeamsAPI)."""
        return self.client.teams._resolve_teams(teams)
