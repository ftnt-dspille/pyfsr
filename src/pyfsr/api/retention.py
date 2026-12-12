"""Purge and log-retention settings (System > Configuration > Application Configuration).

Accessed as ``client.retention``.

Every setting lives in the root ``system_settings`` ``publicValues`` (read and
written through :class:`~pyfsr.api.system_settings.SystemSettingsAPI`). The
Application Configuration page maps them as follows (box 92, FortiSOAR 8.0.x):

==================================  ==========================================  ======
Keyword                             publicValues key                             Unit
==================================  ==========================================  ======
playbook_log_purge_enabled          workflow_ttl_config.enabled                  bool
playbook_log_purge_days             workflow_ttl_config.ttl                      days
playbook_log_reclaim_enabled        workflow_vacuum_config.enabled               bool
playbook_log_reclaim_frequency      workflow_vacuum_config.ttl (string)          "0"=Weekly, "1"=Daily
completed_log_move_minutes          historical_workflow_config.completed_wf_transfer_interval   minutes
failed_log_move_minutes             historical_workflow_config.failed_wf_transfer_interval      minutes
audit_log_purge_enabled             auditlog_ttl_config.enabled                  bool
audit_log_purge_days                auditlog_ttl_config.ttl                      days (0 = none)
ai_agent_purge_enabled              ai_agent_ttl_config.enabled                  bool
ai_agent_purge_days                 ai_agent_ttl_config.ttl                      days (inferred)
playbook_debug_logging              workflow_log_config.debug                    bool (DEBUG vs INFO)
debug_failed_playbooks              workflow_log_config.failed_workflow          bool
allow_playbook_log_override         workflow_log_config.allow_pb_to_override     bool
==================================  ==========================================  ======

``playbook_log_reclaim_frequency`` stores only the value. The Reclaim Disk Space
(Playbook Logs) schedule that the UI also changes is a separate record, so use the
UI (or the schedules API) to move the job itself.

``ai_agent_ttl_config`` has no control on the pages checked (Application
Configuration, General, AI Features Setup, AI Configurations, Agent
Configurations); its schedule is "Purge Executed AI Agent Logs". The unit is
inferred from the other ``ttl`` keys, not seen in the UI.

Example:
    >>> client.retention.get().playbook_log_purge_days      # doctest: +SKIP
    15
    >>> client.retention.update(playbook_log_purge_days=30) # doctest: +SKIP
"""

from __future__ import annotations

import re
from dataclasses import dataclass, fields
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..client import FortiSOAR

# keyword -> (publicValues section, key within section)
_MAP: dict[str, tuple[str, str]] = {
    "playbook_log_purge_enabled": ("workflow_ttl_config", "enabled"),
    "playbook_log_purge_days": ("workflow_ttl_config", "ttl"),
    "playbook_log_reclaim_enabled": ("workflow_vacuum_config", "enabled"),
    "playbook_log_reclaim_frequency": ("workflow_vacuum_config", "ttl"),
    "completed_log_move_minutes": ("historical_workflow_config", "completed_wf_transfer_interval"),
    "failed_log_move_minutes": ("historical_workflow_config", "failed_wf_transfer_interval"),
    "audit_log_purge_enabled": ("auditlog_ttl_config", "enabled"),
    "audit_log_purge_days": ("auditlog_ttl_config", "ttl"),
    "ai_agent_purge_enabled": ("ai_agent_ttl_config", "enabled"),
    "ai_agent_purge_days": ("ai_agent_ttl_config", "ttl"),
    "playbook_debug_logging": ("workflow_log_config", "debug"),
    "debug_failed_playbooks": ("workflow_log_config", "failed_workflow"),
    "allow_playbook_log_override": ("workflow_log_config", "allow_pb_to_override"),
}
_BOOL_FIELDS = frozenset(
    {
        "playbook_log_purge_enabled",
        "playbook_log_reclaim_enabled",
        "audit_log_purge_enabled",
        "ai_agent_purge_enabled",
        "playbook_debug_logging",
        "debug_failed_playbooks",
        "allow_playbook_log_override",
    }
)
_FREQUENCY_RE = re.compile(r"^\d+$")


@dataclass(frozen=True)
class RetentionSettings:
    """The purge, log-movement and log-level settings, as stored on the box."""

    playbook_log_purge_enabled: bool
    playbook_log_purge_days: int
    playbook_log_reclaim_enabled: bool
    playbook_log_reclaim_frequency: str
    completed_log_move_minutes: int
    failed_log_move_minutes: int
    audit_log_purge_enabled: bool
    audit_log_purge_days: int
    ai_agent_purge_enabled: bool
    ai_agent_purge_days: int
    playbook_debug_logging: bool
    debug_failed_playbooks: bool
    allow_playbook_log_override: bool


def _validate(name: str, value: Any) -> Any:
    if name in _BOOL_FIELDS:
        if not isinstance(value, bool):
            raise TypeError(f"{name} must be a bool, not {type(value).__name__}")
    elif name == "playbook_log_reclaim_frequency":
        if not isinstance(value, str) or not _FREQUENCY_RE.match(value):
            raise ValueError(f"{name} must be a digit string such as '0' (Weekly) or '1' (Daily), got {value!r}")
    else:
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError(f"{name} must be an int, not {type(value).__name__}")
        if value < 0:
            raise ValueError(f"{name} must be >= 0, got {value}")
    return value


class RetentionAPI:
    """Purge and log-retention settings (``client.retention``)."""

    def __init__(self, client: FortiSOAR) -> None:
        self.client = client

    def get(self) -> RetentionSettings:
        """Read the settings from the root ``system_settings`` record."""
        pv = self.client.system_settings.get_public_values() or {}
        values: dict[str, Any] = {}
        for name, (section, key) in _MAP.items():
            raw = (pv.get(section) or {}).get(key)
            values[name] = raw
        return RetentionSettings(**values)

    def update(
        self,
        *,
        playbook_log_purge_enabled: bool | None = None,
        playbook_log_purge_days: int | None = None,
        playbook_log_reclaim_enabled: bool | None = None,
        playbook_log_reclaim_frequency: str | None = None,
        completed_log_move_minutes: int | None = None,
        failed_log_move_minutes: int | None = None,
        audit_log_purge_enabled: bool | None = None,
        audit_log_purge_days: int | None = None,
        ai_agent_purge_enabled: bool | None = None,
        ai_agent_purge_days: int | None = None,
        playbook_debug_logging: bool | None = None,
        debug_failed_playbooks: bool | None = None,
        allow_playbook_log_override: bool | None = None,
    ) -> RetentionSettings:
        """Set the given settings (``None`` leaves a setting as it is), read them back and return them.

        A value already stored is not written again. Raises ``ValueError`` when
        nothing is given, ``TypeError``/``ValueError`` for a bad value, and
        ``RuntimeError`` when the read-back does not hold what was written.
        """
        given = {
            name: _validate(name, value)
            for name, value in {
                "playbook_log_purge_enabled": playbook_log_purge_enabled,
                "playbook_log_purge_days": playbook_log_purge_days,
                "playbook_log_reclaim_enabled": playbook_log_reclaim_enabled,
                "playbook_log_reclaim_frequency": playbook_log_reclaim_frequency,
                "completed_log_move_minutes": completed_log_move_minutes,
                "failed_log_move_minutes": failed_log_move_minutes,
                "audit_log_purge_enabled": audit_log_purge_enabled,
                "audit_log_purge_days": audit_log_purge_days,
                "ai_agent_purge_enabled": ai_agent_purge_enabled,
                "ai_agent_purge_days": ai_agent_purge_days,
                "playbook_debug_logging": playbook_debug_logging,
                "debug_failed_playbooks": debug_failed_playbooks,
                "allow_playbook_log_override": allow_playbook_log_override,
            }.items()
            if value is not None
        }
        if not given:
            raise ValueError("retention.update() needs at least one setting")

        before = self.get()
        current = {f.name: getattr(before, f.name) for f in fields(before)}
        changed = {name: value for name, value in given.items() if current[name] != value}
        if not changed:
            return before

        patch: dict[str, dict[str, Any]] = {}
        for name, value in changed.items():
            section, key = _MAP[name]
            patch.setdefault(section, {})[key] = value
        self.client.system_settings.update(patch)

        after = self.get()
        stuck = {name: (getattr(after, name), want) for name, want in changed.items() if getattr(after, name) != want}
        if stuck:
            detail = ", ".join(f"{n} reads {got!r}, wanted {want!r}" for n, (got, want) in stuck.items())
            raise RuntimeError(f"retention settings did not stick: {detail}")
        return after
