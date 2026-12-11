"""API-key user management (``/api/auth/users``).

The lifecycle of *API-key users* -- the user records that carry key material,
distinct from the people/roles/teams of :class:`~pyfsr.api.users.UsersAPI`.
Accessed as ``client.api_users``.

Creating a usable key is two steps, mirroring the product: create the API-key
user here (:meth:`ApiKeyUsersAPI.create`), then attach roles/teams by POSTing its
``uuid`` to ``/api/3/api_keys``. The ``uuid`` used throughout is the ``userId``
returned by ``GET /api/3/api_keys``.

Example:
    >>> client = demo_client_jwt()
    >>> u = client.api_users.create(api_key_validity=365)
    >>> u["user_type"]
    9
    >>> u["status"]
    1

.. note::
    Requires JWT auth -- raises ``UnsupportedAuthOperationError`` under
    ``demo_client()``'s ``APIKeyAuth`` (hence ``demo_client_jwt()`` here).
"""

from __future__ import annotations

import logging
import warnings
from typing import Any

from ..auth.base import BaseAuth
from ..auth.guards import jwt_only
from ..exceptions import APIError, ApikeyCreateUnavailable
from ..models import ApiKeyUser
from .base import BaseAPI

_BASE = "/api/auth/users"

_logger = logging.getLogger(__name__)

#: ``type`` discriminator for an API-key user.
_TYPE_API_KEY = 9
#: ``status`` value meaning active.
_STATUS_ACTIVE = 1

#: Valid ``operation`` values for :meth:`lifecycle` (PUT discriminator).
_OPS = frozenset({"REVOKE", "ACTIVATE", "DEACTIVATE", "REGENERATE", "RESET_VALIDITY"})


@jwt_only(BaseAuth.OPERATION_AUTH, "the DAS /api/auth routes reject API keys")
class ApiKeyUsersAPI(BaseAPI):
    """Create, inspect, and run lifecycle ops on API-key users."""

    @staticmethod
    def _members(resp: Any) -> list[dict[str, Any]]:
        """Return the ``usersresp`` list from a GET/POST response, or ``[]``."""
        members = resp.get("usersresp") if isinstance(resp, dict) else None
        return members if isinstance(members, list) else []

    @staticmethod
    def _raise_if_encrypt_bug(exc: APIError) -> None:
        """Re-raise the das ``encrypt(preserve_compatibility)`` 400 as
        :class:`ApikeyCreateUnavailable` (which carries the workaround).

        The bug fires on every call that mints key material -- the create POST
        and the lifecycle PUT's ``REGENERATE`` -- whenever
        ``API-KEYS.retrievable_mode`` is on.
        """
        sig = f"{exc.message or ''} {exc.error_type or ''}"
        if "preserve_compatibility" in sig or "encrypt()" in sig:
            raise ApikeyCreateUnavailable(response=exc.response, original_message=exc.message) from exc

    def get(self, uuid: str, *, show_api_key: bool = False) -> ApiKeyUser:
        """Look up an API-key user by uuid (``GET /api/auth/users?uuid=``).

        The response masks the key by default; ``show_api_key=True`` returns the
        plaintext -- but only when the key was created with ``retrievable_mode``
        (the per-key ``api_key.retrievable`` flag is set at creation; toggling the
        global flag on later does **not** retroactively unmask existing keys).
        Unwraps the ``{"usersresp": [user]}`` envelope and parses the user into an
        :class:`~pyfsr.models.ApiKeyUser` (dict-compatible: ``u["uuid"]``,
        ``u["api_key"]["key"]`` still work).

        Example:
            >>> client = demo_client_jwt()
            >>> u = client.api_users.get("550e8400-e29b-41d4-a716-446655440007")
            >>> u["uuid"]
            '550e8400-e29b-41d4-a716-446655440007'
            >>> u["user_type"]
            9

            .. note::
                Requires JWT auth -- raises ``UnsupportedAuthOperationError`` under
                ``demo_client()``'s ``APIKeyAuth`` (hence ``demo_client_jwt()`` here).
        """
        params: dict[str, Any] = {"uuid": uuid}
        if show_api_key:
            params["show_api_key"] = "true"
        resp = self.client.get(_BASE, params=params)
        members = self._members(resp)
        return ApiKeyUser.model_validate(members[0] if members else (resp if isinstance(resp, dict) else {}))

    def bulk_get(self, uuids: list[str], *, show_api_key: bool = False) -> list[ApiKeyUser]:
        """Bulk-fetch API-key users by a list of uuids (``POST /api/auth/query/users``).

        ``uuids`` are ``userId`` values from ``GET /api/3/api_keys``. Keys are
        masked unless ``show_api_key=True`` (and the user was ``retrievable_mode``).
        Returns typed :class:`~pyfsr.models.ApiKeyUser` records.

        Example:
            >>> client = demo_client_jwt()
            >>> users = client.api_users.bulk_get(["550e8400-e29b-41d4-a716-446655440007"])
            >>> len(users)
            1
            >>> users[0]["uuid"]
            '550e8400-e29b-41d4-a716-446655440007'

            .. note::
                Requires JWT auth -- raises ``UnsupportedAuthOperationError`` under
                ``demo_client()``'s ``APIKeyAuth`` (hence ``demo_client_jwt()`` here).
        """
        body: dict[str, Any] = {"users": list(uuids)}
        if show_api_key:
            body["show_api_key"] = True
        resp = self.client.post("/api/auth/query/users", data=body)
        return [ApiKeyUser.model_validate(m) for m in self._members(resp)]

    def query(self, uuids: list[str], *, show_api_key: bool = False) -> list[ApiKeyUser]:
        """Deprecated alias for :meth:`bulk_get` -- bulk-fetch API-key users by a list of uuids.

        .. deprecated::
            Renamed to :meth:`bulk_get` -- "query" everywhere else in pyfsr means
            the query DSL (``fsr.query``, ``records.query``), not a fetch by uuid
            list. This alias still works (and emits a ``DeprecationWarning``);
            it will be removed in a future release.

        Example::

            users = client.api_users.query([...])  # deprecated: api_users.bulk_get([...])
        """
        warnings.warn(
            "api_users.query() is deprecated; use api_users.bulk_get() -- same endpoint and behaviour, clearer name.",
            DeprecationWarning,
            stacklevel=2,
        )
        return self.bulk_get(uuids, show_api_key=show_api_key)

    def create(
        self,
        *,
        api_key_validity: int,
        type: int = _TYPE_API_KEY,
        status: int = _STATUS_ACTIVE,
        warn_unbound: bool = True,
    ) -> ApiKeyUser:
        """Create an API-key user (``POST /api/auth/users``).

        Creates the user record carrying the key material; its returned ``uuid``
        feeds ``POST /api/3/api_keys`` to attach roles/teams. ``api_key_validity``
        is the key's validity in days. ``type=9`` (API-key user) and ``status=1``
        (active) are the defaults -- all three fields are required by the endpoint.

        .. warning::
           The returned key is **non-functional** until roles and teams are
           bound via :meth:`~pyfsr.api.api_keys.ApiKeysAPI.create` (or in one
           call via :meth:`~pyfsr.api.api_keys.ApiKeysAPI.ensure_usable`). An
           unbound key authenticates (200 on read endpoints) but gets 403 on
           every write -- FortiSOAR requires at least one team to create records.
           Prefer ``ensure_usable`` unless you need the two-step control.
           A warning is logged as a reminder; pass ``warn_unbound=False`` when
           the binding follows straight after (``ensure_usable`` does).

        Raises:
            ApikeyCreateUnavailable: when the box has the 7.6.5/8.0.0
                ``encrypt(preserve_compatibility)`` product bug (global
                ``retrievable_mode`` on). The exception carries the workaround
                (``client.auth_config.set_api_key_retrievable(False)``) instead
                of surfacing the cryptic encrypt 400.

        Example:
            >>> client = demo_client_jwt()
            >>> u = client.api_users.create(api_key_validity=365)
            >>> u["uuid"]
            '550e8400-e29b-41d4-a716-446655440007'
            >>> u["user_type"]
            9
            >>> u["status"]
            1

            .. note::
                Requires JWT auth -- raises ``UnsupportedAuthOperationError`` under
                ``demo_client()``'s ``APIKeyAuth`` (hence ``demo_client_jwt()`` here).
        """
        body = {"type": type, "status": status, "api_key_validity": api_key_validity}
        try:
            resp = self.client.post(_BASE, data=body)
        except APIError as exc:
            self._raise_if_encrypt_bug(exc)
            raise
        members = self._members(resp)
        user = ApiKeyUser.model_validate(members[0] if members else (resp if isinstance(resp, dict) else {}))
        if warn_unbound:
            _logger.warning(
                "api_users.create: key for user %s is created but has NO roles or "
                "teams bound -- it will get 403 on all writes. Call "
                "client.api_keys.create(name=..., user_uuid=...) or "
                "client.api_keys.ensure_usable(name=..., ...) to bind permissions.",
                user.get("uuid"),
            )
        return user

    def lifecycle(
        self,
        uuid: str,
        operation: str,
        *,
        key_type: str = "API_KEY",
        api_key_validity: int | None = None,
    ) -> ApiKeyUser:
        """Run a lifecycle operation on an API-key user (``PUT /api/auth/users``).

        One endpoint, discriminated by ``operation``:

        - ``REVOKE`` -- permanent deactivation.
        - ``ACTIVATE`` / ``DEACTIVATE`` -- toggle active state.
        - ``REGENERATE`` -- mint a new key value.
        - ``RESET_VALIDITY`` -- extend/reset validity (pass ``api_key_validity``).

        Prefer the named convenience wrappers (:meth:`revoke`, :meth:`activate`,
        …) over calling this directly.

        Example:
            >>> client = demo_client_jwt()
            >>> u = client.api_users.lifecycle("550e8400-e29b-41d4-a716-446655440007", "REVOKE")
            >>> u["uuid"]
            '550e8400-e29b-41d4-a716-446655440007'

            .. note::
                Requires JWT auth -- raises ``UnsupportedAuthOperationError`` under
                ``demo_client()``'s ``APIKeyAuth`` (hence ``demo_client_jwt()`` here).
        """
        op = operation.upper()
        if op not in _OPS:
            raise ValueError(f"operation must be one of {sorted(_OPS)}, got {operation!r}")
        body: dict[str, Any] = {"uuid": uuid, "key_type": key_type, "operation": op}
        if api_key_validity is not None:
            body["api_key_validity"] = api_key_validity
        try:
            resp = self.client.put(_BASE, data=body)
        except APIError as exc:
            # REGENERATE mints key material, so it hits the same das encrypt bug
            # create() does when API-KEYS.retrievable_mode is on (live-verified on
            # 8.0.1); the other operations never touch that path.
            self._raise_if_encrypt_bug(exc)
            raise
        members = self._members(resp)
        return ApiKeyUser.model_validate(members[0] if members else (resp if isinstance(resp, dict) else {}))

    def revoke(self, uuid: str, *, key_type: str = "API_KEY") -> ApiKeyUser:
        """Permanently revoke an API-key user (lifecycle ``REVOKE``).

        Example::

            # Permanent: the key can never authenticate again. Prefer deactivate() to pause it.
            client.api_users.revoke("<api-key-user-uuid>")
        """
        return self.lifecycle(uuid, "REVOKE", key_type=key_type)

    def activate(self, uuid: str, *, key_type: str = "API_KEY") -> ApiKeyUser:
        """Activate an API-key user (lifecycle ``ACTIVATE``).

        Example::

            client.api_users.activate("<api-key-user-uuid>")  # reverse of deactivate()
        """
        return self.lifecycle(uuid, "ACTIVATE", key_type=key_type)

    def deactivate(self, uuid: str, *, key_type: str = "API_KEY") -> ApiKeyUser:
        """Deactivate an API-key user (lifecycle ``DEACTIVATE``).

        Example::

            client.api_users.deactivate("<api-key-user-uuid>")  # key stops working until activated
        """
        return self.lifecycle(uuid, "DEACTIVATE", key_type=key_type)

    def regenerate(self, uuid: str, *, api_key_validity: int = 365, key_type: str = "API_KEY") -> ApiKeyUser:
        """Regenerate an API-key user's key (lifecycle ``REGENERATE``): the old key stops working.

        ``api_key_validity`` (days) is **required by the server** for a
        regenerate -- omitting it errors -- so it carries a default here. The
        fresh plaintext is returned under ``api_key.key`` in the response.

        Example::

            user = client.api_users.regenerate("<uuid of the svc-siem API-key user>", api_key_validity=90)
            new_key = user.api_key.key
        """
        return self.lifecycle(uuid, "REGENERATE", key_type=key_type, api_key_validity=api_key_validity)

    def reset_validity(self, uuid: str, api_key_validity: int, *, key_type: str = "API_KEY") -> ApiKeyUser:
        """Reset an API-key user's validity window (lifecycle ``RESET_VALIDITY``).

        Example::

            client.api_users.reset_validity("<api-key-user-uuid>", 180)  # new validity window in days
        """
        return self.lifecycle(uuid, "RESET_VALIDITY", key_type=key_type, api_key_validity=api_key_validity)
