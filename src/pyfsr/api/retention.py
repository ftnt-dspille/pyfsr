"""Purge and log-retention settings (System > Configuration > Application Configuration).

Accessed as ``client.retention``.

Every setting lives in the root ``system_settings`` ``publicValues`` (read and
written through :class:`~pyfsr.api.system_settings.SystemSettingsAPI`). The
Application Configuration page maps them as follows (FortiSOAR 8.0.x):

================================  =========================================================  =====================
Keyword                           publicValues key                                           Unit
================================  =========================================================  =====================
playbook_log_purge_enabled        workflow_ttl_config.enabled                                bool
playbook_log_purge_days           workflow_ttl_config.ttl                                    days
playbook_log_reclaim_enabled      workflow_vacuum_config.enabled                             bool
playbook_log_reclaim_frequency    workflow_vacuum_config.ttl (string)                        "0"=Weekly, "1"=Daily
completed_log_move_minutes        historical_workflow_config.completed_wf_transfer_interval  minutes
failed_log_move_minutes           historical_workflow_config.failed_wf_transfer_interval     minutes
audit_log_purge_enabled           auditlog_ttl_config.enabled                                bool
audit_log_purge_days              auditlog_ttl_config.ttl                                    days (0 = none)
ai_agent_purge_enabled            ai_agent_ttl_config.enabled                                bool
ai_agent_purge_days               ai_agent_ttl_config.ttl                                    days (inferred)
recycle_bin_purge_enabled         bin_ttl_config.enabled                                     bool
recycle_bin_purge_days            bin_ttl_config.ttl                                         days
recycle_bin_restrict_hard_delete  bin_ttl_config.restrictHardDelete                          bool
playbook_debug_logging            workflow_log_config.debug                                  bool (DEBUG vs INFO)
debug_failed_playbooks            workflow_log_config.failed_workflow                        bool
allow_playbook_log_override       workflow_log_config.allow_pb_to_override                   bool
================================  =========================================================  =====================

The two reclaim keywords also drive the schedule the Application Configuration
page saves with them. Measured on FortiSOAR 8.0.x (every save PUTs the root record first,
then the schedules):

* ``playbook_log_reclaim_enabled`` writes ``workflow_vacuum_config.enabled`` and
  the enabled flag of the ``Reclaim Disk Space (Playbook Logs)`` schedule.
* ``playbook_log_reclaim_frequency`` writes ``workflow_vacuum_config.ttl`` and the
  schedule's crontab ``day_of_week``: ``"0"`` (Weekly) is ``0`` (Sunday) at 02:01,
  ``"1"`` (Daily) is ``*`` at 02:01. The page also stores ``scheduleId`` (the
  schedule's current token) beside ``ttl`` and ``enabled``, so that is written too.
* ``recycle_bin_purge_enabled`` also sets the enabled flag of the
  ``Recycle Bin Cleanup`` schedule.

``"7"`` is stored on some boxes. The page has no option for it (it shows Weekly),
so :meth:`RetentionAPI.update` refuses to write anything but ``"0"`` or ``"1"``.
A box that already holds ``"7"`` keeps it unless a frequency is given.

Example:
    >>> client.retention.get().playbook_log_purge_days      # doctest: +SKIP
    15
    >>> client.retention.update(playbook_log_purge_days=30) # doctest: +SKIP
    >>> client.retention.update(playbook_log_reclaim_frequency="1")  # doctest: +SKIP
"""

from __future__ import annotations

from dataclasses import dataclass, fields
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..client import FortiSOAR

RECLAIM_SCHEDULE = "Reclaim Disk Space (Playbook Logs)"
RECYCLE_BIN_SCHEDULE = "Recycle Bin Cleanup"

# UI frequency value -> day_of_week of the reclaim schedule (minute 1, hour 2 stay).
_RECLAIM_DAY_OF_WEEK = {"0": "0", "1": "*"}  # "0" Weekly = Sunday, "1" Daily = every day
_RECLAIM_KEYS = frozenset({"playbook_log_reclaim_enabled", "playbook_log_reclaim_frequency"})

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
    "recycle_bin_purge_enabled": ("bin_ttl_config", "enabled"),
    "recycle_bin_purge_days": ("bin_ttl_config", "ttl"),
    "recycle_bin_restrict_hard_delete": ("bin_ttl_config", "restrictHardDelete"),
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
        "recycle_bin_purge_enabled",
        "recycle_bin_restrict_hard_delete",
        "playbook_debug_logging",
        "debug_failed_playbooks",
        "allow_playbook_log_override",
    }
)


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
    recycle_bin_purge_enabled: bool
    recycle_bin_purge_days: int
    recycle_bin_restrict_hard_delete: bool
    playbook_debug_logging: bool
    debug_failed_playbooks: bool
    allow_playbook_log_override: bool


def _validate(name: str, value: Any) -> Any:
    if name in _BOOL_FIELDS:
        if not isinstance(value, bool):
            raise TypeError(f"{name} must be a bool, not {type(value).__name__}")
    elif name == "playbook_log_reclaim_frequency":
        if not isinstance(value, str):
            raise TypeError(f"{name} must be a str such as '0' (Weekly), not {type(value).__name__}")
        if value not in _RECLAIM_DAY_OF_WEEK:
            raise ValueError(f"{name} must be '0' (Weekly) or '1' (Daily), got {value!r}")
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
        """Read the settings from the root ``system_settings`` record.

        Example::

            client.retention.get().playbook_log_reclaim_frequency  # "0" Weekly, "1" Daily
        """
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
        recycle_bin_purge_enabled: bool | None = None,
        recycle_bin_purge_days: int | None = None,
        recycle_bin_restrict_hard_delete: bool | None = None,
        playbook_debug_logging: bool | None = None,
        debug_failed_playbooks: bool | None = None,
        allow_playbook_log_override: bool | None = None,
    ) -> RetentionSettings:
        """Set the given settings (``None`` leaves a setting as it is), read them back and return them.

        Reclaim settings are written the way the Application Configuration page
        writes them: the ``workflow_vacuum_config`` setting, then the
        ``Reclaim Disk Space (Playbook Logs)`` schedule (see the module doc). A
        recycle-bin enabled flag also sets the ``Recycle Bin Cleanup`` schedule.
        A value already stored is not written again. Raises ``ValueError`` when
        nothing is given or a frequency is not ``"0"``/``"1"``, ``TypeError`` for
        a bad type, and ``RuntimeError`` when a read-back does not hold what was
        written.

        Example::

            client.retention.update(playbook_log_reclaim_frequency="1")  # Daily
            client.retention.update(playbook_log_purge_days=30, failed_log_move_minutes=120)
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
                "recycle_bin_purge_enabled": recycle_bin_purge_enabled,
                "recycle_bin_purge_days": recycle_bin_purge_days,
                "recycle_bin_restrict_hard_delete": recycle_bin_restrict_hard_delete,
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
        patch: dict[str, dict[str, Any]] = {}
        for name, value in given.items():
            if name in _RECLAIM_KEYS or current[name] == value:
                continue
            section, key = _MAP[name]
            patch.setdefault(section, {})[key] = value
        if patch:
            self.client.system_settings.update(patch)

        if _RECLAIM_KEYS & given.keys():
            self._sync_reclaim(
                enabled=given.get("playbook_log_reclaim_enabled"),
                frequency=given.get("playbook_log_reclaim_frequency"),
            )
        if "recycle_bin_purge_enabled" in given:
            self._sync_recycle_bin_schedule(given["recycle_bin_purge_enabled"])

        after = self.get()
        stuck = {
            name: (getattr(after, name), want)
            for name, want in given.items()
            if name not in _RECLAIM_KEYS and getattr(after, name) != want
        }
        if stuck:
            detail = ", ".join(f"{n} reads {got!r}, wanted {want!r}" for n, (got, want) in stuck.items())
            raise RuntimeError(f"retention settings did not stick: {detail}")
        return after

    def _reclaim_schedule(self) -> Any:
        task = self.client.schedules.get(RECLAIM_SCHEDULE)
        if task is None:
            raise LookupError(f"no {RECLAIM_SCHEDULE!r} schedule on this box")
        return task

    def _sync_reclaim(self, *, enabled: bool | None, frequency: str | None) -> None:
        """Write and read back the reclaim setting and its schedule (no-op when both already hold)."""
        now = self.get()
        want_enabled = now.playbook_log_reclaim_enabled if enabled is None else enabled
        want_freq = now.playbook_log_reclaim_frequency if frequency is None else frequency
        task = self._reclaim_schedule()
        dow_now = task.crontab.day_of_week if task.crontab else None
        want_dow = _RECLAIM_DAY_OF_WEEK.get(want_freq, dow_now)  # "7" keeps the schedule's day

        settings_ok = (
            now.playbook_log_reclaim_enabled == want_enabled and now.playbook_log_reclaim_frequency == want_freq
        )
        schedule_ok = task.enabled == want_enabled and dow_now == want_dow
        if settings_ok and schedule_ok:
            return
        if not settings_ok:
            # The page writes the setting before its schedule, with the schedule's current id.
            self.client.system_settings.update(
                {"workflow_vacuum_config": {"ttl": want_freq, "enabled": want_enabled, "scheduleId": task.id}}
            )
        if not schedule_ok:
            self.client.schedules.configure(
                RECLAIM_SCHEDULE,
                enabled=want_enabled,
                crontab={"day_of_week": want_dow} if want_dow is not None and want_dow != dow_now else None,
            )

        after = self.get()
        task = self._reclaim_schedule()
        dow_after = task.crontab.day_of_week if task.crontab else None
        problems = []
        if after.playbook_log_reclaim_enabled != want_enabled:
            problems.append(f"setting enabled reads {after.playbook_log_reclaim_enabled!r}, wanted {want_enabled!r}")
        if after.playbook_log_reclaim_frequency != want_freq:
            problems.append(f"setting frequency reads {after.playbook_log_reclaim_frequency!r}, wanted {want_freq!r}")
        if task.enabled != want_enabled:
            problems.append(f"schedule enabled reads {task.enabled!r}, wanted {want_enabled!r}")
        if dow_after != want_dow:
            problems.append(f"schedule day_of_week reads {dow_after!r}, wanted {want_dow!r}")
        if problems:
            raise RuntimeError("reclaim settings did not stick: " + "; ".join(problems))

    def _sync_recycle_bin_schedule(self, enabled: bool) -> None:
        """Set the ``Recycle Bin Cleanup`` schedule's enabled flag to match the recycle-bin purge setting."""
        task = self.client.schedules.get(RECYCLE_BIN_SCHEDULE)
        if task is None:
            raise LookupError(f"no {RECYCLE_BIN_SCHEDULE!r} schedule on this box")
        if task.enabled == enabled:
            return
        self.client.schedules.configure(RECYCLE_BIN_SCHEDULE, enabled=enabled)
        task = self.client.schedules.get(RECYCLE_BIN_SCHEDULE)
        if task is None or task.enabled != enabled:
            raise RuntimeError(
                f"{RECYCLE_BIN_SCHEDULE!r} did not stick: enabled reads {getattr(task, 'enabled', None)!r}"
            )
