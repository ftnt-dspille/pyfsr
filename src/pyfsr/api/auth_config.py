"""Authentication / DAS config - ``/api/auth/config`` (session timeout, 2FA, …).

These settings live in the ``cyops-auth`` (DAS) service, not the PHP platform,
so they are reached under the ``/api/auth/*`` prefix rather than ``/api/3``.
The most-tuned values are in the ``TOKEN`` section - idle timeout, token
lifetime, max session length.

Accessed as ``client.auth_config``. Requires username/password auth (the DAS
``/api/auth/*`` routes reject API-key auth).

Server-enforced caps (PUT returns HTTP 400 otherwise):
    * ``idle_time``      ≤ 360  minutes (6 h)
    * ``token_lifetime`` ≤ 7200 seconds (2 h)

Example:
    >>> client = demo_client_jwt()
    >>> client.auth_config.get("TOKEN")["idle_time"]
    30
    >>> client.auth_config.set_idle_timeout(360)  # doctest: +SKIP
    >>> client.auth_config.set("max_session", 1440)  # doctest: +SKIP

.. note::
    Requires username/password auth - raises ``UnsupportedAuthOperationError``
    under ``demo_client()``'s ``APIKeyAuth`` (hence ``demo_client_jwt()`` here).
    The read (``get``) replays offline; the writes (``set*``) stay ``+SKIP``.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from ..auth.base import BaseAuth
from ..auth.guards import jwt_only
from ..models._system import AuthConfigSetResult
from ..pagination import extract_members
from .base import BaseAPI

_ENDPOINT = "/api/auth/config"


class AuthConfigRow(BaseModel):
    """One row of the DAS auth config (``/api/auth/config?section=`` ``hydra:member``).

    The value is heterogeneous across sections (strings, ints, bools), so
    ``value`` stays ``Any``; ``dataType`` carries the server's type hint.
    """

    model_config = {"extra": "allow"}

    id: int | None = None
    section: str | None = None
    key: str | None = None
    dataType: str | None = None
    value: Any = None


@jwt_only(BaseAuth.OPERATION_AUTH, "the DAS /api/auth routes reject API keys")
class AuthConfigAPI(BaseAPI):
    """Read/write the DAS authentication config (``/api/auth/config``)."""

    def get_raw(self, section: str) -> list[AuthConfigRow]:
        """Return the raw config rows for ``section`` (``TOKEN``, ``PASSWORD``, …).

        Each row is parsed into an :class:`AuthConfigRow`
        (``{id, section, key, dataType, value}``).

        Example::

            for row in client.auth_config.get_raw("TOKEN"):
                print(row.key, row.value, row.dataType)
        """
        resp = self.client.get(_ENDPOINT, params={"section": section})
        return [AuthConfigRow.model_validate(r) for r in extract_members(resp)]

    def get(self, section: str) -> dict[str, Any]:
        """Return a ``{key: value}`` dict for one config ``section``.

        Example::

            print(client.auth_config.get("TOKEN"))  # {key: value} for the TOKEN section
        """
        return {row.key: row.value for row in self.get_raw(section) if row.key is not None}

    def set(self, option: str, value: Any) -> AuthConfigSetResult:
        """Set a single config ``option`` to ``value``.

        ``PUT /api/auth/config`` with ``{"option": ..., "value": ...}``. The
        server validates bounds and answers a typed
        :class:`~pyfsr.models.AuthConfigSetResult` -- live-verified on 8.0.0,
        two shapes: a real change answers ``{"response": "Success"}``; writing
        a value the option already has answers HTTP 200 with
        ``{"status": "WARN", "message": "Option [x] already set to [y]"}``.
        Out-of-bounds values 400 with an ``{"Error": "..."}`` body.

        Example::

            client.auth_config.set("idle_time", 15)  # same as set_idle_timeout(15)
        """
        return AuthConfigSetResult.model_validate(self.client.put(_ENDPOINT, data={"option": option, "value": value}))

    def set_section(self, section: str, value: dict[str, Any]) -> AuthConfigSetResult:
        """Replace the whole ``section`` with ``value`` (``PUT /api/auth/config`` with ``{"section", "value"}``).

        The page that owns a section (for example System Configuration > General
        for ``HA``) PUTs the full set of keys of that section, not one option, so
        pass every key of the section: keys left out are not kept. Answers the
        typed :class:`~pyfsr.models.AuthConfigSetResult`. Read the section first
        with :meth:`get_raw` and change only what you need.

        Example::

            rows = client.auth_config.get("HA")
            client.auth_config.set_section("HA", {**rows, "enabled": False})
        """
        return AuthConfigSetResult.model_validate(self.client.put(_ENDPOINT, data={"section": section, "value": value}))

    # ------------------------------------------------------------- convenience
    def set_api_key_retrievable(self, enabled: bool) -> AuthConfigSetResult:
        """Toggle whether newly created API keys stay plaintext-recoverable.

        ``PUT /api/auth/config`` with the ``API-KEYS.retrievable_mode`` option.
        When **on at the time a key is created**, that key stays retrievable for
        its lifetime even if the global flag is later flipped off - so
        :meth:`~pyfsr.api.api_users.ApiKeyUsersAPI.get` with
        ``show_api_key=True`` can recover the plaintext on re-runs. The key
        plaintext is also returned in the create response regardless of this
        setting.

        Example::

            # Affects keys created from now on; existing keys keep their setting.
            client.auth_config.set_api_key_retrievable(True)
        """
        return self.set("retrievable_mode", bool(enabled))

    def is_api_key_retrievable(self) -> bool:
        """Whether the ``API-KEYS.retrievable_mode`` global flag is on.

        Example::

            if not client.auth_config.is_api_key_retrievable():
                print("new API keys will not be recoverable")
        """
        return bool(self.get("API-KEYS").get("retrievable_mode", False))

    def set_idle_timeout(self, minutes: int) -> AuthConfigSetResult:
        """Idle auto-logout, in minutes (``TOKEN.idle_time``; server cap 360).

        Example::

            client.auth_config.set_idle_timeout(30)  # log idle users out after 30 minutes
        """
        return self.set("idle_time", minutes)

    def set_max_session(self, minutes: int) -> AuthConfigSetResult:
        """Absolute session length cap, in minutes (``TOKEN.max_session``).

        Example::

            client.auth_config.set_max_session(480)  # hard cap on session length: 8 hours
        """
        return self.set("max_session", minutes)

    def set_token_lifetime(self, seconds: int) -> AuthConfigSetResult:
        """JWT lifetime before refresh, in seconds (``TOKEN.token_lifetime``; cap 7200).

        Example::

            client.auth_config.set_token_lifetime(3600)  # JWT lifetime before refresh
        """
        return self.set("token_lifetime", seconds)
