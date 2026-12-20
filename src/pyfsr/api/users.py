"""The users module -- ``client.users`` + ``complete_initial_password_reset``.

Manage FortiSOAR users (People records + auth credentials) via ``/api/3/people``.
Each user is two linked records -- a **People** profile and an internal **auth
user** -- which ``/api/3/people`` creates atomically when the ``user`` and
``roles`` keys are supplied. Roles and teams may be given as UUIDs or friendly
names; names are resolved via a per-instance cache populated on first use.

.. note::
    Not to be confused with ``/api/auth/users`` -- that is the **API-key user**
    surface (key material + lifecycle, wrapped by
    :class:`~pyfsr.api.api_users.ApiKeyUsersAPI` as ``client.api_users``).
    ``/api/3/people`` here is the **People module**: a Hydra collection of
    Person records (human profiles with name, email, department, roles,
    teams). The two are not aliases -- different paths, different record
    shapes (Hydra vs ``{"usersresp": [...]}``), different concepts.
"""

from __future__ import annotations

import base64
import builtins
import json as _json
from typing import Any, cast

import requests as _requests

from ..auth.base import BaseAuth
from ..auth.guards import ensure_jwt, requires_jwt
from ..exceptions import handle_api_error
from ..models import ChangePasswordResult, MembershipChange, Role, Team, User
from ..models._system import CallerIdentity, UserIdentity, WhoAmI
from ..models.base import NameUuidMap
from ..pagination import extract_members
from ..utils.validation import is_uuid as _is_uuid
from . import memberships
from .base import BaseAPI

# The special characters das accepts (from its refusal message, 8.0.1).
PASSWORD_SPECIALS = "~!@#$%^&*|?_-"


def password_problem(password: str) -> str | None:
    """Why das would refuse ``password``, or ``None``.

    Checks the rules das was seen enforcing on a live appliance: at least one
    capital letter and one special character from :data:`PASSWORD_SPECIALS`.
    """
    if not any(ch.isupper() for ch in password):
        return "the password must contain at least one capital letter"
    if not any(ch in PASSWORD_SPECIALS for ch in password):
        return f"the password must contain one special character from {PASSWORD_SPECIALS}"
    return None


def generate_password(length: int = 20) -> str:
    """A random password das accepts: upper, lower, digit and a special character."""
    import secrets
    import string

    pools = (string.ascii_uppercase, string.ascii_lowercase, string.digits, PASSWORD_SPECIALS)
    chars = [secrets.choice(pool) for pool in pools]
    chars += [secrets.choice("".join(pools)) for _ in range(max(length, 8) - len(chars))]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def complete_initial_password_reset(
    base_url: str,
    loginid: str,
    initial_password: str,
    new_password: str,
    *,
    verify_ssl: bool = True,
    ca_bundle: str | None = None,
    timeout: float = 15,
) -> dict[str, Any]:
    """Complete FortiSOAR's first-login forced password reset.

    FortiSOAR returns HTTP 401 with ``strategy="reset"`` and a reset JWT on
    ``POST /auth/authenticate`` when the user has never changed from the
    initial password (e.g. ``csadmin`` on a fresh install, or any new user
    with the "force password change on first login" flag set). The UI then
    posts the new password to ``PUT /api/auth/users`` carrying that JWT as
    a Bearer token. This helper does the same, without a FortiSOAR client
    (one can't be built until the reset is complete).

    Verified on FortiSOAR 8.0.0 marketplace BYOL AMI; endpoint path shown
    above is what the UI itself calls (captured via DevTools).

    Args:
        base_url: ``https://<host>/``.
        loginid: Login id of the user to reset (e.g. ``csadmin``).
        initial_password: The current (initial) password.
        new_password: The password to set. Must pass the FortiSOAR policy.
        verify_ssl: ``True`` to verify TLS; set ``False`` for a self-signed
            lab appliance.
        ca_bundle: Path to a CA bundle (overrides ``verify_ssl`` when set).
        timeout: Per-request timeout in seconds.

    Returns:
        Dict with ``{"loginid", "user_uuid", "status"}``.

    Raises:
        ValueError: when the initial login does NOT return the reset
            strategy (either credentials are wrong, or no reset is required).
        RuntimeError: when the PUT returns a non-2xx.
    """
    verify: bool | str = ca_bundle if ca_bundle else verify_ssl
    base = base_url.rstrip("/")

    r = _requests.post(
        f"{base}/auth/authenticate",
        json={"credentials": {"loginid": loginid, "password": initial_password}},
        verify=verify,
        timeout=timeout,
    )
    try:
        body = r.json()
    except Exception:
        body = {}
    if not (r.status_code == 401 and body.get("strategy") == "reset" and body.get("token")):
        # Scrub credential-shaped keys (the reset JWT) before surfacing in an
        # exception, which can land in logs. Report only safe diagnostic fields.
        safe = {k: v for k, v in body.items() if k not in ("token", "password")}
        raise ValueError(
            f"expected 401 strategy=reset + token on first login; "
            f"got HTTP {r.status_code} body={safe!r} -- check loginid/initial password, "
            f"or the user may not need a reset (try a normal login)"
        )
    reset_token = body["token"]

    # The reset JWT's payload carries the user's uuid; the PUT body needs it.
    try:
        payload_b64 = reset_token.split(".")[1]
        padded = payload_b64 + "=" * (-len(payload_b64) % 4)
        claims = _json.loads(base64.urlsafe_b64decode(padded))
        user_uuid = claims["uuid"]
    except Exception as e:
        raise RuntimeError(f"could not decode reset JWT: {e}") from e

    r2 = _requests.put(
        f"{base}/api/auth/users",
        headers={"Authorization": f"Bearer {reset_token}"},
        json={"uuid": user_uuid, "password": new_password},
        verify=verify,
        timeout=timeout,
    )
    if r2.status_code not in (200, 204):
        # Don't echo the raw body: the request carried a password + JWT and the
        # server may reflect fragments. Keep status + any safe reason text.
        try:
            err = r2.json()
            msg = err.get("message") or err.get("error") or err.get("reason") or "no detail"
        except Exception:
            msg = "non-JSON response"
        raise RuntimeError(f"PUT /api/auth/users failed: HTTP {r2.status_code} ({msg})")
    return {"loginid": loginid, "user_uuid": user_uuid, "status": "reset-complete"}


class UsersAPI(BaseAPI):
    """
    Manage FortiSOAR users (People records + auth credentials) via ``/api/3/people``.

    Each FortiSOAR user has two linked records:
    - A **People** record (profile -- name, email, department, …)
    - An **auth user** record (login credentials, managed internally by the auth service)

    The ``/api/3/people`` endpoint creates both atomically when the ``user`` and
    ``roles`` keys are supplied in the payload.

    Roles and teams can be specified as UUIDs **or** friendly names -- the API resolves
    names automatically using a per-instance cache populated on first use.

    Example::

        from pyfsr import FortiSOAR

        client = FortiSOAR("https://your-fsr", username="csadmin", password="password", verify_ssl=False)

        # Create a user using friendly role/team names
        person = client.users.create(
            loginid="j.smith",
            password="Str0ng!Pass",
            firstname="Jane",
            lastname="Smith",
            email="j.smith@corp.example",
            roles=["SOC Analyst"],
            teams=["Tier 1 SOC"],
        )
    """

    def role_map(self) -> NameUuidMap:
        """Map every role's display name to its UUID (delegates to :class:`~pyfsr.api.roles.RolesAPI`).

        Example::

            roles = client.users.role_map()
            soc_uuid = roles["SOC Analyst"]
        """
        return self.client.roles.role_map()

    def team_map(self) -> NameUuidMap:
        """Return ``{name: uuid}`` for all teams (delegates to :class:`~pyfsr.api.teams.TeamsAPI`).

        Example::

            teams = client.users.team_map()
            tier1_uuid = teams["Tier 1 SOC"]
        """
        return self.client.teams.team_map()

    def _resolve_roles(self, roles: list[str]) -> list[str]:
        """Accept role UUIDs or names; return UUIDs (delegates to RolesAPI)."""
        return self.client.roles._resolve_roles(roles)

    def _resolve_teams(self, teams: list[str]) -> list[str]:
        """Accept team UUIDs or names; return UUIDs (delegates to TeamsAPI)."""
        return self.client.teams._resolve_teams(teams)

    @requires_jwt(
        BaseAuth.OPERATION_ACTOR_WRITE,
        "the server refuses People-record writes from API-key principals (403 Access Denied, whatever the key's role)",
    )
    def create(
        self,
        loginid: str,
        password: str,
        firstname: str,
        lastname: str,
        email: str,
        roles: list[str],
        *,
        access_type: str = "Named",
        active: bool = True,
        department: str | None = None,
        phone_work: str | None = None,
        phone_mobile: str | None = None,
        teams: list[str] | None = None,
        # legacy parameter names kept for backwards compatibility
        role_uuids: list[str] | None = None,
        team_uuids: list[str] | None = None,
    ) -> User:
        """
        Create a FortiSOAR user (People record + auth credentials).

        Args:
            loginid: Login username (must be unique).
            password: Initial password (must meet the appliance password policy).
                Set for real via the admin reset endpoint after creation, because
                the People POST alone leaves the das login without a password.
            firstname: First name.
            lastname: Last name.
            email: Email address.
            roles: Role UUIDs **or** friendly names (e.g. ``["SOC Analyst"]``).
                At least one required.
            access_type: ``"Named"`` (default) or ``"Concurrent"``.
            active: Whether the account is active on creation. Defaults to ``True``.
                Maps to the nested ``user.status`` (1=active, 2=inactive) that das
                requires; omitting it made das default the login to inactive.
            department: Optional department name.
            phone_work: Optional work phone number.
            phone_mobile: Optional mobile phone number.
            teams: Team UUIDs **or** friendly names (e.g. ``["Tier 1 SOC"]``).
                **Required** -- at least one. A teamless user gets 403 on every
                record create/update, so creating one is refused (``ValueError``)
                before the POST, with the tenant's team names listed.
            role_uuids: Deprecated alias for ``roles``.
            team_uuids: Deprecated alias for ``teams``.

        Returns:
            The created People record.

        Raises:
            ValueError: If a role or team name cannot be resolved.
            pyfsr.exceptions.APIError: If the payload is invalid or a user with the
                same ``loginid`` already exists.

        Example::

            person = client.users.create(
                loginid="j.smith",
                password="<new-password>",  # needs a capital and a special character
                firstname="Jane",
                lastname="Smith",
                email="jane.smith@fortisoar.example.com",
                roles=["SOC Analyst"],
                teams=["Tier 1 SOC"],  # at least one team is required
            )
            print(person.uuid)
        """
        effective_roles = role_uuids if role_uuids is not None else roles
        effective_teams = team_uuids if team_uuids is not None else teams
        if problem := password_problem(password):
            # das sets the password AFTER the People record exists, so a refused
            # password used to leave an account that cannot log in.
            raise ValueError(f"cannot create user {loginid!r}: {problem}")

        if not effective_teams:
            # A team is REQUIRED. The wire would accept a teamless user (das
            # saves the People record with ``teams: []``, live-verified 8.0.0),
            # but such a user gets 403 on every record create/update and the
            # UI's Add User wizard forbids it too. Refuse before the POST (no
            # mutation yet) and list the tenant's teams so the caller can pick.
            try:
                names = sorted(self.client.teams.team_map())
            except Exception:  # noqa: BLE001 - the error must not depend on the lookup
                names = []
            options = ""
            if names:
                shown = ", ".join(repr(n) for n in names[:8])
                extra = len(names) - 8
                options = f" Available team names: {shown}" + (f" (+{extra} more)." if extra > 0 else ".")
            raise ValueError(
                f"cannot create user {loginid!r} with no team: a teamless user gets 403 "
                f"on every record create/update (FortiSOAR requires at least one team).{options} "
                f"Pass teams=[...]."
            )

        payload: dict[str, Any] = {
            "firstname": firstname,
            "lastname": lastname,
            "email": email,
            "csActive": active,
            "accessType": access_type,
            "roles": self._resolve_roles(effective_roles),
            "user": {
                "loginid": loginid,
                "password": password,
                "email": email,
                # das provisions the login from this nested object and defaults
                # the account to status 2 (INACTIVE) when `status` is omitted --
                # cyops-api PeopleSubscriber::handlePeoplePreCreate, live-verified
                # on 8.0.0. Without this the created user cannot log in ("User is
                # either inactive or locked"). 1 = active, 2 = inactive.
                "status": 1 if active else 2,
            },
        }
        if department is not None:
            payload["department"] = department
        if phone_work is not None:
            payload["phoneWork"] = phone_work
        if phone_mobile is not None:
            payload["phoneMobile"] = phone_mobile
        if effective_teams:
            payload["teams"] = self._resolve_teams(effective_teams)

        resp = self.client.post("/api/3/people", data=payload)

        # The People POST does NOT set the das login password -- cyops-api's
        # create flow (PeopleSubscriber::handlePeopleCreate) only generates a
        # reset token and emails it, so the nested user.password above is inert
        # and the account logs in with "Password not set ... reset first"
        # (live-verified 8.0.0). Set it explicitly via the admin reset endpoint
        # so the created user can actually authenticate. This requires the
        # caller to be an admin other than the new user (das forbids self-reset);
        # if it fails we surface a clear error rather than returning a user who
        # silently cannot log in.
        if password:
            try:
                self.client.post(
                    "/api/3/resetpassword",
                    data={"loginId": loginid, "password": password, "confirmPassword": password},
                )
            except Exception as exc:  # noqa: BLE001 - re-raise with context
                from ..exceptions import APIError

                raise APIError(
                    f"user {loginid!r} was created but setting its password failed "
                    f"({exc}); the account exists but cannot log in until an admin "
                    f"resets its password (POST /api/3/resetpassword)."
                ) from exc

        return User.model_validate(resp)

    def find_by_email(self, email: str) -> User | None:
        """Find a user by email address (``GET /api/3/people?email=``).

        Returns ``None`` if no user has that email. ``email`` is the filterable
        unique key for People records (unlike ``loginid``, which lives on the
        nested auth-user and is not queryable on ``/api/3/people``).

        Args:
            email: the email address to look up.

        Returns:
            The matching :class:`~pyfsr.models.User`, or ``None``.

        Example::

            user = client.users.find_by_email("jane.smith@fortisoar.example.com")
            if user is None:
                print("no such user")
        """
        members = extract_members(self.client.get("/api/3/people", params={"email": email}))
        if not members:
            return None
        return User.model_validate(members[0])

    def get_or_create(
        self,
        loginid: str,
        password: str,
        firstname: str,
        lastname: str,
        email: str,
        roles: list[str],
        **kwargs: Any,
    ) -> tuple[User, bool]:
        """Idempotently ensure a user with ``email`` exists; return ``(user, created)``.

        Looks up by ``email`` (the filterable unique key on ``/api/3/people`` --
        ``loginid`` is not queryable). If found, the existing user is returned
        unchanged (``created=False``); otherwise a new user is created with the
        given credentials, roles, and profile fields (``created=True``).

        Accepts the same keyword arguments as :meth:`create` (``access_type``,
        ``active``, ``department``, ``teams``, etc.). Like :meth:`create`, the
        create path warns when no team is given -- pass ``teams`` to avoid the
        warning and give the new user data visibility.

        Args:
            loginid: Login username (must be unique). Used only on the create path.
            password: Initial password. Used only on the create path.
            firstname: First name. Used only on the create path.
            lastname: Last name. Used only on the create path.
            email: Email address -- the lookup key and the create-time email.
            roles: Role UUIDs or friendly names. Used only on the create path.
            **kwargs: Additional :meth:`create` arguments (``access_type``,
                ``active``, ``department``, ``teams``, etc.).

        Returns:
            ``(User, created)`` -- the existing user with ``created=False``, or
            the newly-created user with ``created=True``.

        Example::

            user, created = client.users.get_or_create(
                loginid="j.smith",
                password="<new-password>",
                firstname="Jane",
                lastname="Smith",
                email="jane.smith@fortisoar.example.com",
                roles=["SOC Analyst"],
                teams=["Tier 1 SOC"],
            )
            print("created" if created else "already existed", user.uuid)
        """
        existing = self.find_by_email(email)
        if existing is not None:
            return existing, False
        return self.create(
            loginid=loginid,
            password=password,
            firstname=firstname,
            lastname=lastname,
            email=email,
            roles=roles,
            **kwargs,
        ), True

    def list(self, params: dict | None = None) -> list[User]:
        """
        List People records.

        Args:
            params: Optional query parameters (e.g. ``{"csActive": True}``).

        Returns:
            Typed :class:`~pyfsr.models.User` records (dict-compatible).

        Doctest:

            >>> from pyfsr._testing import demo_client
            >>> client = demo_client()
            >>> users = client.users.list()
            >>> len(users)
            2
            >>> users[0].firstname
            'CS'
            >>> users[0].lastname
            'Admin'
        """
        resp = self.client.get("/api/3/people", params=params)
        return [User.model_validate(m) for m in extract_members(resp)]

    def get(self, person_uuid: str) -> User:
        """
        Get a single People record by UUID.

        Args:
            person_uuid: The UUID of the person.

        Returns:
            The People record.

        Example::

            person = client.users.get("00000000-0000-4000-8000-000000000001")
            print(person.firstname, person.email)
        """
        resp = self.client.get(f"/api/3/people/{person_uuid}")
        return User.model_validate(resp)

    @requires_jwt(
        BaseAuth.OPERATION_ACTOR_WRITE,
        "the server refuses People-record writes from API-key principals (403 Access Denied, whatever the key's role)",
    )
    def update(self, person_uuid: str, **data: Any) -> User:
        """
        Update a People record.

        Args:
            person_uuid: UUID of the person to update.
            **data: Fields to update (e.g. ``department="SOC"``, ``csActive=False``).

        Returns:
            The updated People record.

        Example::

            # Changes only the People profile; it does not deactivate the login.
            client.users.update(
                "00000000-0000-4000-8000-000000000001",
                department="SOC",
                phoneMobile="+1 555 0100",
            )
        """
        resp = self.client.put(f"/api/3/people/{person_uuid}", data=data)
        return User.model_validate(resp)

    def _das_users(self, **params: str) -> builtins.list[dict[str, Any]]:
        """``GET /api/auth/users`` filtered by ``loginid`` or ``uuid``.

        das answers an unknown login with HTTP 400 ``{"reason": "Invalid
        credentials or account locked"}`` rather than an empty list; that is
        returned here as ``[]`` so callers can raise a clear ``LookupError``.
        """
        resp = self.client.get("/api/auth/users", params=params, raise_on_status=False)
        if isinstance(resp, dict):  # already-parsed body (test doubles)
            return resp.get("usersresp") or []
        if resp.status_code == 400:
            return []
        if not resp.ok:
            handle_api_error(resp)
        return resp.json().get("usersresp") or []

    def _set_active(self, user: str, active: bool) -> User:
        """Activate/deactivate ``user`` (login ID or People UUID) the way the UI does.

        1. ``PUT /api/auth/users`` with ``{"update": {uuid, status, user_type,
           access_type}}`` sets the das login ``status`` (1=active, 2=inactive).
           This is what allows or blocks login. The body must carry the current
           ``user_type``/``access_type`` inside the ``update`` wrapper; a bare
           ``{uuid, status}`` returns 200 but changes nothing.
        2. ``csActive`` on the People record, which is what the UI displays.
        """
        if _is_uuid(user):
            person_uuid = user
            person = cast(dict[str, Any], self.client.get(f"/api/3/people/{person_uuid}"))
            user_id = person.get("userId")
            if not user_id:
                raise LookupError(f"People record {person_uuid} has no linked login (userId)")
        else:
            ids = self.lookup(user)
            person_uuid, user_id = ids["person_uuid"], ids["user_id"]
        users = self._das_users(uuid=user_id)
        if not users:
            raise LookupError(f"no das user for userId {user_id!r}")
        self.client.put(
            "/api/auth/users",
            data={
                "update": {
                    "uuid": user_id,
                    "status": 1 if active else 2,
                    "user_type": users[0]["user_type"],
                    "access_type": users[0]["access_type"],
                }
            },
        )
        return self.update(person_uuid, csActive=active)

    @requires_jwt(
        BaseAuth.OPERATION_AUTH,
        "deactivation writes the das login status through the admin-only "
        "user-administration route (403 under an API key, live-verified)",
    )
    def deactivate(self, user: str) -> User:
        """
        Deactivate a user account, as the UI does.

        New logins are refused (``Invalid credentials or account locked``) and
        the user's existing tokens stop working within seconds. Setting
        ``csActive=False`` alone (e.g. via :meth:`update`) does **not** do this;
        it only changes how the UI shows the user.

        Args:
            user: the login ID (username) or the People UUID.

        Returns:
            The updated People record.

        Raises:
            LookupError: no such login, or no login linked to the People record.

        Usage: ``client.users.deactivate("jsmith")``.

        Example::

            # Blocks new logins and kills existing tokens. Reverse with activate().
            client.users.deactivate("jsmith")
        """
        return self._set_active(user, False)

    @requires_jwt(
        BaseAuth.OPERATION_AUTH,
        "activation writes the das login status through the admin-only "
        "user-administration route (403 under an API key, live-verified)",
    )
    def activate(self, user: str) -> User:
        """
        Reactivate a user account; the reverse of :meth:`deactivate`.

        Args:
            user: the login ID (username) or the People UUID.

        Returns:
            The updated People record.

        Raises:
            LookupError: no such login, or no login linked to the People record.

        Example::

            # Re-enables a login previously blocked by deactivate().
            client.users.activate("jsmith")
        """
        return self._set_active(user, True)

    @requires_jwt(
        BaseAuth.OPERATION_AUTH,
        "deleting a user goes through the das user-administration route, which is admin-only (403 under an API key)",
    )
    def delete(self, user: str, *, hard: bool = True) -> None:
        """Delete a user's People record, by login ID or People UUID.

        The login is blocked first (``deactivate``), so the account cannot sign in.
        The das login row itself survives: ``DELETE /api/auth/users`` is refused by
        the API, and removing the row needs the appliance's own ``userDelete`` script
        (see ``pyfsr.cli.appliance.users.delete_logins``). ``hard=True`` (default)
        purges the People row instead of leaving it in the recycle bin, so a later
        user with the same login is not resurrected from it.

        Raises:
            LookupError: no such login, or no People record for it.

        Example::

            # Blocks the login, then purges the People record. Irreversible.
            client.users.delete("jsmith")
        """
        if _is_uuid(user):
            person_uuid = user
            person = cast(dict[str, Any], self.client.get(f"/api/3/people/{person_uuid}"))
            login_uuid = person.get("userId")
        else:
            ids = self.lookup(user)
            person_uuid, login_uuid = ids["person_uuid"], ids["user_id"]
        if not person_uuid:
            raise LookupError(f"no People record for login {user!r}")
        if login_uuid:
            self.deactivate(person_uuid)  # block sign-in before the People row goes
        params = {"$hardDelete": "true", "$showDeleted": "true"} if hard else None
        self.client.delete(f"/api/3/people/{person_uuid}", params=params)

    @requires_jwt(
        BaseAuth.OPERATION_AUTH,
        "resolving a login ID goes through the das user-administration route, "
        "which is admin-only (403 under an API key, live-verified)",
    )
    def lookup(self, loginid: str) -> UserIdentity:
        """Resolve a login ID to its das user UUID and People UUID.

        ``GET /api/auth/users?loginid=`` gives the das user; ``GET
        /api/3/people?userId=`` gives the People record linked to it.

        Returns:
            A :class:`~pyfsr.models.UserIdentity` (``loginid`` / ``user_id`` /
            ``person_uuid``).

        Raises:
            LookupError: no such login, or no People record linked to it.

        Example::

            ids = client.users.lookup("jsmith")
            print(ids["user_id"], ids["person_uuid"])
        """
        users = self._das_users(loginid=loginid)
        if not users:
            raise LookupError(f"no user with login ID {loginid!r}")
        user_id = users[0]["uuid"]
        people = extract_members(self.client.get("/api/3/people", params={"userId": user_id}))
        if not people:
            raise LookupError(f"no People record for login ID {loginid!r} (das user {user_id})")
        return UserIdentity(loginid=loginid, user_id=user_id, person_uuid=people[0]["uuid"])

    @requires_jwt(
        BaseAuth.OPERATION_AUTH,
        "resetting resolves the login through the admin-only das "
        "user-administration route (403 under an API key, live-verified)",
    )
    def reset_password(self, loginid: str, new_password: str, *, send_email: bool = False) -> str:
        """Admin reset of another user's application password (``POST /api/3/resetpassword``).

        Sends the same body as the UI's *Reset Password* dialog::

            {"uuid": <People UUID>, "currentUUID": <das user UUID>,
             "loginId": ..., "password": ..., "sendEmail": false}

        Both UUIDs are looked up from ``loginid`` (see :meth:`lookup`). The
        server returns the string ``"Password Changed sucessfully"`` (sic).

        das refuses resetting your own login this way -- use
        :meth:`change_password`. This changes the **application** login only;
        the appliance's OS account of the same name (e.g. ``csadmin`` over SSH)
        is a separate credential -- see
        :meth:`pyfsr.appliance.HostNamespace.set_os_password`.

        Args:
            loginid: Login ID of the user whose password is reset.
            new_password: The new password; must pass the password policy and history check.
            send_email: Ask FortiSOAR to email a notice of the reset.

        Returns:
            The response body.

        Example::

            # Admin reset of another login. Does not touch the OS account of the same name.
            client.users.reset_password("jsmith", "<new-password>", send_email=True)
        """
        ids = self.lookup(loginid)
        return self.client.post(
            "/api/3/resetpassword",
            data={
                "uuid": ids["person_uuid"],
                "currentUUID": ids["user_id"],
                "loginId": loginid,
                "password": new_password,
                "sendEmail": send_email,
            },
        )

    @requires_jwt(
        BaseAuth.OPERATION_AUTH,
        "the das user-administration route is admin-only (403 under an API key, live-verified)",
    )
    def whoami(self) -> WhoAmI:
        """Identify the calling user (JWT clients only).

        Combines ``GET /api/3/actors/current`` (the People profile) with
        ``GET /api/auth/users?uuid=<userId>`` (the das login record). The login
        ID is the username typed on the login page.

        API-key clients raise :class:`~pyfsr.exceptions.UnsupportedAuthOperationError`
        here: the das user-administration route is admin-only (403 under an API
        key, live-verified), and pyfsr refuses it client-side to match. An
        API-key principal has no People record at all (``GET /api/3/people
        ?userId=<its userId>`` comes back empty) -- its self-description is the
        ``ApiKey`` actor returned by ``GET /api/3/actors/current`` (which works
        under both auth modes).

        Returns:
            A :class:`~pyfsr.models.WhoAmI` (``loginid`` / ``person_uuid`` /
            ``user_id`` / ``email`` / ``name``) - ``person_uuid`` is the People
            UUID, ``user_id`` the das user UUID.

        Example::

            me = client.users.whoami()
            print(me["loginid"], me["person_uuid"])
        """
        actor = self.client.get("/api/3/actors/current")
        users = self._das_users(uuid=actor["userId"])
        if not users:
            raise LookupError(f"no das user for userId {actor['userId']!r}")
        return WhoAmI(
            loginid=users[0]["loginid"],
            person_uuid=actor["uuid"],
            user_id=actor["userId"],
            email=actor.get("email"),
            name=" ".join(filter(None, (actor.get("firstname"), actor.get("lastname")))),
        )

    def identify(self) -> CallerIdentity:
        """Identify the caller under either auth mode.

        :meth:`whoami` plus ``"auth_mode": "jwt"`` for a user login. Under an API
        key (where :meth:`whoami` is refused) the key's ``ApiKey`` actor from
        ``GET /api/3/actors/current``: ``{"auth_mode": "api_key", "loginid": None,
        "principal_type", "name", "person_uuid", "user_id", "email": None}``.

        Returns:
            A :class:`~pyfsr.models.CallerIdentity` with ``auth_mode`` set.

        Example::

            who = client.users.identify()
            if who["auth_mode"] == "api_key":
                print("API key principal", who["name"])
            else:
                print("logged in as", who["loginid"])
        """
        from ..exceptions import UnsupportedAuthOperationError

        try:
            me = self.whoami()
        except UnsupportedAuthOperationError:
            actor = self.client.get("/api/3/actors/current")
            return CallerIdentity(
                auth_mode="api_key",
                loginid=None,
                principal_type=actor.get("@type") or actor.get("userType"),
                name=actor.get("name"),
                person_uuid=actor.get("uuid"),
                user_id=actor.get("userId"),
                email=None,
            )
        return CallerIdentity(
            auth_mode="jwt",
            loginid=me.loginid,
            person_uuid=me.person_uuid,
            user_id=me.user_id,
            email=me.email,
            name=me.name,
        )

    @requires_jwt(
        BaseAuth.OPERATION_AUTH,
        "changing a password is a username/password-credential operation (an "
        "API key has no password), and the lookup goes through the das "
        "user-administration route",
    )
    def change_password(self, old_password: str, new_password: str) -> ChangePasswordResult:
        """Change the calling user's own application password (``PUT /api/3/changepassword``).

        Only the two passwords are needed: the People UUID and login ID the
        endpoint also requires are looked up with :meth:`whoami`. When the client
        authenticated with a username/password, its stored password is updated
        so token refreshes keep working (the UI logs out instead).

        Server-side rules (cyops-api + das, 8.0.1): the body needs ``uuid``,
        ``loginId``, ``oldPassword`` and ``newPassword``; ``uuid`` and
        ``loginId`` must be the caller's own; the new password must differ from
        the old one and pass the password policy. LDAP/SAML users cannot change
        their password here ("Password change is not allowed for this user").

        Args:
            old_password: The current password.
            new_password: The new password.

        Returns:
            A typed :class:`~pyfsr.models.ChangePasswordResult` (live-verified
            on 8.0.0 with a scratch user: ``{"message": "Password Changed
            successfully, mail not sent due to smtp connector failure"}`` -- the
            change succeeds even when the trailing notification-mail clause
            reports the SMTP failure; the new password authenticates and the
            old one is rejected afterwards).

        Example::

            # Changes the calling user's own password. Use a new password that differs
            # from the old one and passes the password policy.
            client.users.change_password("<old-password>", "<new-password>")
        """
        if new_password == old_password:
            raise ValueError("new password can not be same as old password")
        me = self.whoami()
        resp = self.client.put(
            "/api/3/changepassword",
            data={
                "uuid": me["person_uuid"],
                "loginId": me["loginid"],
                "oldPassword": old_password,
                "newPassword": new_password,
            },
        )
        auth = getattr(self.client, "auth", None)
        if getattr(auth, "username", None) == me["loginid"] and hasattr(auth, "password"):
            auth.password = new_password
        return ChangePasswordResult.model_validate(resp)

    # ----------------------------------------------------- roles and teams
    # A user's roles and teams are the ``roles`` / ``teams`` lists of the People
    # record. Every write is a read-modify-write (see :mod:`pyfsr.api.memberships`):
    # add/remove change only the values named, set replaces the whole list, and
    # the last role or team is refused unless ``force=True``.

    def _person_path(self, user: str) -> str:
        """``/api/3/people/<uuid>`` for a People UUID or a login ID."""
        person_uuid = user if _is_uuid(user) else self.lookup(user)["person_uuid"]
        return f"/api/3/people/{person_uuid}"

    def get_roles(self, user: str) -> builtins.list[Role]:
        """The roles a user holds, as typed :class:`~pyfsr.models.Role` records.

        ``user`` is a login ID or a People UUID. A login ID needs a JWT client
        (it is resolved through the admin user-administration route); a UUID works
        with any client.

        Example::

            print([r.name for r in client.users.get_roles("jsmith")])
        """
        if not _is_uuid(user):
            ensure_jwt(
                self,
                BaseAuth.OPERATION_AUTH,
                "resolving a login ID goes through the das user-administration route (admin-only)",
            )
        return memberships.members(self.client, self._person_path(user), "roles")

    @requires_jwt(
        BaseAuth.OPERATION_ACTOR_WRITE,
        "the server refuses People-record writes from API-key principals (403 Access Denied, whatever the key's role)",
    )
    def add_roles(self, user: str, roles: builtins.list[Any], *, force: bool = False) -> MembershipChange:
        """Add roles to a user, keeping every role the user already has.

        ``roles`` are role names (case-sensitive), uuids, IRIs or role records.

        Example::

            change = client.users.add_roles("jsmith", ["SOC Analyst"])
            print(change.added, change.after)
        """
        return self._roles_change(user, add=roles, force=force)

    @requires_jwt(
        BaseAuth.OPERATION_ACTOR_WRITE,
        "the server refuses People-record writes from API-key principals (403 Access Denied, whatever the key's role)",
    )
    def remove_roles(self, user: str, roles: builtins.list[Any], *, force: bool = False) -> MembershipChange:
        """Remove the named roles from a user; every other role is kept.

        Refused when it would leave the user with no role, unless ``force=True``.

        Example::

            change = client.users.remove_roles("jsmith", ["SOC Analyst"])
        """
        return self._roles_change(user, remove=roles, force=force)

    @requires_jwt(
        BaseAuth.OPERATION_ACTOR_WRITE,
        "the server refuses People-record writes from API-key principals (403 Access Denied, whatever the key's role)",
    )
    def set_roles(self, user: str, roles: builtins.list[Any], *, force: bool = False) -> MembershipChange:
        """Make ``roles`` the user's complete role list (replaces the current list).

        Refused when ``roles`` is empty and the user has roles now, unless ``force=True``.

        Example::

            client.users.set_roles("jsmith", ["SOC Analyst", "Read-Only User"])
        """
        return self._roles_change(user, replace=roles, force=force)

    def get_teams(self, user: str) -> builtins.list[Team]:
        """The teams a user belongs to, as typed :class:`~pyfsr.models.Team` records.

        Example::

            print([t.name for t in client.users.get_teams("jsmith")])
        """
        if not _is_uuid(user):
            ensure_jwt(
                self,
                BaseAuth.OPERATION_AUTH,
                "resolving a login ID goes through the das user-administration route (admin-only)",
            )
        return memberships.members(self.client, self._person_path(user), "teams")

    @requires_jwt(
        BaseAuth.OPERATION_ACTOR_WRITE,
        "the server refuses People-record writes from API-key principals (403 Access Denied, whatever the key's role)",
    )
    def add_teams(self, user: str, teams: builtins.list[Any], *, force: bool = False) -> MembershipChange:
        """Add teams to a user, keeping every team the user already has.

        Example::

            client.users.add_teams("jsmith", ["Tier 1 SOC"])
        """
        return self._teams_change(user, add=teams, force=force)

    @requires_jwt(
        BaseAuth.OPERATION_ACTOR_WRITE,
        "the server refuses People-record writes from API-key principals (403 Access Denied, whatever the key's role)",
    )
    def remove_teams(self, user: str, teams: builtins.list[Any], *, force: bool = False) -> MembershipChange:
        """Remove the named teams from a user; every other team is kept.

        Refused when it would leave the user in no team (a teamless user gets 403 on
        every record write), unless ``force=True``.

        Example::

            client.users.remove_teams("jsmith", ["Tier 1 SOC"])
        """
        return self._teams_change(user, remove=teams, force=force)

    @requires_jwt(
        BaseAuth.OPERATION_ACTOR_WRITE,
        "the server refuses People-record writes from API-key principals (403 Access Denied, whatever the key's role)",
    )
    def set_teams(self, user: str, teams: builtins.list[Any], *, force: bool = False) -> MembershipChange:
        """Make ``teams`` the user's complete team list (replaces the current list).

        Example::

            client.users.set_teams("jsmith", ["Tier 1 SOC"])
        """
        return self._teams_change(user, replace=teams, force=force)

    def _roles_change(self, user: str, *, force: bool, **lists: Any) -> MembershipChange:
        return memberships.change(
            self.client, subject_kind="user", path=self._person_path(user), kind="roles", force=force, **lists
        )

    def _teams_change(self, user: str, *, force: bool, **lists: Any) -> MembershipChange:
        return memberships.change(
            self.client, subject_kind="user", path=self._person_path(user), kind="teams", force=force, **lists
        )

    def list_roles(self, params: dict | None = None) -> list[Role]:
        """List all roles available for assignment (delegates to :class:`~pyfsr.api.roles.RolesAPI`).

        Returns typed :class:`~pyfsr.models.Role` records (dict-compatible:
        ``r["name"]`` / ``r["uuid"]`` still work).

        Example::

            for role in client.users.list_roles():
                print(role.name, role.uuid)
        """
        return self.client.roles.list(params=params)

    def list_teams(self, params: dict | None = None) -> list[Team]:
        """List all teams available for assignment (delegates to :class:`~pyfsr.api.teams.TeamsAPI`).

        Returns typed :class:`~pyfsr.models.Team` records (dict-compatible:
        ``t["name"]`` / ``t["uuid"]`` still work).

        Example::

            for team in client.users.list_teams():
                print(team.name, team.uuid)
        """
        return self.client.teams.list(params)

    def role_uuid_by_name(self, name: str) -> str | None:
        """Look up a role UUID by display name (case-sensitive); ``None`` if not found.

        Example::

            uuid = client.users.role_uuid_by_name("SOC Analyst")
            if uuid is None:
                print("no role with that name")
        """
        return self.client.roles.role_uuid_by_name(name)

    def team_uuid_by_name(self, name: str) -> str | None:
        """Look up a team UUID by display name (case-sensitive); ``None`` if not found.

        Example::

            uuid = client.users.team_uuid_by_name("Tier 1 SOC")
            if uuid is None:
                print("no team with that name")
        """
        return self.client.teams.team_uuid_by_name(name)
