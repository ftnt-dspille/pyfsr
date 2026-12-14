"""Playbook recovery (autosave) and comment soft-delete settings.

Accessed as ``client.app_settings``.

Both live in the root ``system_settings`` ``publicValues`` (read and written
through :class:`~pyfsr.api.system_settings.SystemSettingsAPI`, a deep merge, so
sibling keys are kept). Where the UI shows them (FortiSOAR 8.0.x):

==============================  ======================================  =========================================
Keyword                         publicValues key                         UI
==============================  ======================================  =========================================
playbook_autosave_enabled       playbook.autosave                        App Config, "Enable Playbook Recovery"
playbook_autosave_seconds       playbook.autosaveTime                    App Config, "Save Drafts Every N Sec."
comment_soft_delete             commentModification.softDelete           General, "Soft Delete"
==============================  ======================================  =========================================

Measured on FortiSOAR 8.0.x: the General page's Save PUTs the whole root record with the
new ``commentModification.softDelete``; the Application Configuration page's Save
PUTs ``playbook.autosaveTime`` the same way. Both were toggled and restored in one
run. ``playbook.autosave`` was read (it matches its checkbox) but not toggled.

Example:
    >>> client.app_settings.get().playbook_autosave_seconds   # doctest: +SKIP
    15
    >>> client.app_settings.update(playbook_autosave_seconds=30)  # doctest: +SKIP
"""

from __future__ import annotations

from dataclasses import dataclass, fields
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..client import FortiSOAR

# keyword -> (publicValues section, key within section)
_MAP: dict[str, tuple[str, str]] = {
    "playbook_autosave_enabled": ("playbook", "autosave"),
    "playbook_autosave_seconds": ("playbook", "autosaveTime"),
    "comment_soft_delete": ("commentModification", "softDelete"),
}
_BOOL_FIELDS = frozenset({"playbook_autosave_enabled", "comment_soft_delete"})


@dataclass(frozen=True)
class AppSettings:
    """Playbook recovery and comment soft-delete settings, as stored on the box."""

    playbook_autosave_enabled: bool
    playbook_autosave_seconds: int
    comment_soft_delete: bool


def _validate(name: str, value: Any) -> Any:
    if name in _BOOL_FIELDS:
        if not isinstance(value, bool):
            raise TypeError(f"{name} must be a bool, not {type(value).__name__}")
    elif isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, not {type(value).__name__}")
    elif value < 1:
        raise ValueError(f"{name} must be >= 1 second, got {value}")
    return value


class AppSettingsAPI:
    """Playbook autosave and comment soft-delete settings (``client.app_settings``)."""

    def __init__(self, client: FortiSOAR) -> None:
        self.client = client

    def get(self) -> AppSettings:
        """Read the settings from the root ``system_settings`` record.

        Example::

            client.app_settings.get().playbook_autosave_seconds
        """
        pv = self.client.system_settings.get_public_values() or {}
        values = {name: (pv.get(section) or {}).get(key) for name, (section, key) in _MAP.items()}
        return AppSettings(**values)

    def update(
        self,
        *,
        playbook_autosave_enabled: bool | None = None,
        playbook_autosave_seconds: int | None = None,
        comment_soft_delete: bool | None = None,
    ) -> AppSettings:
        """Set the given settings (``None`` leaves one as it is), read them back and return them.

        A value already stored is not written again. Raises ``ValueError`` when
        nothing is given or a number is below 1, ``TypeError`` for a bad type, and
        ``RuntimeError`` when the read-back does not hold what was written.

        Example::

            client.app_settings.update(playbook_autosave_seconds=30)
            client.app_settings.update(comment_soft_delete=False)
        """
        given = {
            name: _validate(name, value)
            for name, value in {
                "playbook_autosave_enabled": playbook_autosave_enabled,
                "playbook_autosave_seconds": playbook_autosave_seconds,
                "comment_soft_delete": comment_soft_delete,
            }.items()
            if value is not None
        }
        if not given:
            raise ValueError("app_settings.update() needs at least one setting")

        before = self.get()
        current = {f.name: getattr(before, f.name) for f in fields(before)}
        patch: dict[str, dict[str, Any]] = {}
        for name, value in given.items():
            if current[name] != value:
                section, key = _MAP[name]
                patch.setdefault(section, {})[key] = value
        if patch:
            self.client.system_settings.update(patch)

        after = self.get()
        stuck = {name: (getattr(after, name), want) for name, want in given.items() if getattr(after, name) != want}
        if stuck:
            detail = ", ".join(f"{n} reads {got!r}, wanted {want!r}" for n, (got, want) in stuck.items())
            raise RuntimeError(f"app settings did not stick: {detail}")
        return after
