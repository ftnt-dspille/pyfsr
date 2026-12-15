"""Password policy and account lockout (``client.password_policy``).

Both halves live in the DAS auth config (``/api/auth/config``), so this API is a
typed front for :attr:`client.auth_config <pyfsr.api.auth_config.AuthConfigAPI>`:

* ``PASSWORD`` section: ``history`` (previous passwords a user may not reuse),
  ``min_password_age`` (how long a password must stand before it can change
  again), ``max_reset_attempts`` and ``reset_locktime`` (the forgot-password
  throttle).
* ``CSDATA`` section: ``max_failed`` (failed logins before the account locks)
  and ``lock_minutes`` (how long the lock lasts). Authentication > Account shows
  these as *Maximum Failed Login Attempts* and *Account Unlock Time*.

Live on 8.0.1 the Authentication pages expose only the lockout pair. The four
``PASSWORD`` keys are stored and read back, but no UI control was found for
them on that build, so they are API-only here. Password complexity (minimum
length, character classes) is not in either section; there is no typed method
for it.

Writes go through :meth:`~pyfsr.api.auth_config.AuthConfigAPI.set` and need
username/password (JWT) auth, like every ``/api/auth`` route.

Example:
    >>> client.password_policy.get()                              # doctest: +SKIP
    PasswordPolicy(history=10, ..., max_failed_logins=5, lock_minutes=30)
    >>> client.password_policy.set(max_failed_logins=5, lock_minutes=30)  # doctest: +SKIP
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..client import FortiSOAR

# API keyword -> (DAS section, option key). Each option is written by its key alone.
_FIELDS: dict[str, tuple[str, str]] = {
    "history": ("PASSWORD", "history"),
    "min_password_age": ("PASSWORD", "min_password_age"),
    "max_reset_attempts": ("PASSWORD", "max_reset_attempts"),
    "reset_locktime": ("PASSWORD", "reset_locktime"),
    "max_failed_logins": ("CSDATA", "max_failed"),
    "lock_minutes": ("CSDATA", "lock_minutes"),
}


@dataclass(frozen=True)
class PasswordPolicy:
    """The password and lockout values as the box stores them.

    ``min_password_age`` and ``reset_locktime`` are kept in the server's own
    units; the UI does not show them on 8.0.1, so no unit conversion is done.
    """

    history: int | None = None
    min_password_age: int | None = None
    max_reset_attempts: int | None = None
    reset_locktime: int | None = None
    max_failed_logins: int | None = None
    lock_minutes: int | None = None

    def as_dict(self) -> dict[str, int | None]:
        return asdict(self)


def _check_int(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer, got {value!r}")
    return value


class PasswordPolicyAPI:
    """Password policy and lockout settings (``client.password_policy``)."""

    def __init__(self, client: FortiSOAR) -> None:
        self.client = client

    def get(self) -> PasswordPolicy:
        """Read every policy and lockout value from the DAS config.

        Example:
            >>> client.password_policy.get().max_failed_logins   # doctest: +SKIP
            5
        """
        sections: dict[str, dict[str, object]] = {}
        values: dict[str, int | None] = {}
        for field_name, (section, key) in _FIELDS.items():
            if section not in sections:
                sections[section] = self.client.auth_config.get(section)
            raw = sections[section].get(key)
            values[field_name] = raw if isinstance(raw, int) and not isinstance(raw, bool) else None
        return PasswordPolicy(**values)

    def set(
        self,
        *,
        history: int | None = None,
        min_password_age: int | None = None,
        max_reset_attempts: int | None = None,
        reset_locktime: int | None = None,
        max_failed_logins: int | None = None,
        lock_minutes: int | None = None,
    ) -> PasswordPolicy:
        """Set the given values, read them back, and return the stored policy.

        Only the arguments you pass are considered; ``None`` leaves a value
        alone. A value that already matches is not written. Raises
        ``ValueError`` when nothing is given or a value is not a non-negative
        integer, and ``RuntimeError`` when a value does not read back as set.

        Example:
            >>> client.password_policy.set(lock_minutes=30)   # doctest: +SKIP
        """
        wanted: dict[str, int] = {}
        for name, value in {
            "history": history,
            "min_password_age": min_password_age,
            "max_reset_attempts": max_reset_attempts,
            "reset_locktime": reset_locktime,
            "max_failed_logins": max_failed_logins,
            "lock_minutes": lock_minutes,
        }.items():
            if value is not None:
                wanted[name] = _check_int(name, value)
        if not wanted:
            raise ValueError("password_policy.set() needs at least one value")

        current = self.get().as_dict()
        for name, value in wanted.items():
            if current[name] != value:
                self.client.auth_config.set(_FIELDS[name][1], value)

        stored = self.get()
        for name, value in wanted.items():
            got = getattr(stored, name)
            if got != value:
                raise RuntimeError(f"password policy {name!r} reads back {got!r} after setting {value!r}")
        return stored
