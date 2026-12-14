"""System and cluster health monitoring: the notification switch and the health thresholds.

Accessed as ``client.health_monitoring``.

Where the UI shows them (FortiSOAR 8.0.x): System Configuration > General,
block "System & Cluster Health Monitoring". The values are the ``HA`` section of
the DAS auth config (``client.auth_config``, ``/api/auth/config``), not
``system_settings``. Keyword -> HA key (range), with the UI label:

* ``notifications_enabled`` -> ``enabled`` (bool). "Enable Notification".
* ``email`` -> ``email`` (string, required while enabled). "Email".
* ``service`` -> ``service`` (``"smtp"`` or ``"exchange"``). "Service" select, shown as SMTP / Exchange.
  The page says Exchange needs an Exchange connector configured and available.
* ``monitoring_interval_minutes`` -> ``heartbeat_interval`` (5-120). "Monitoring Interval (Minutes)".
* ``memory_threshold`` -> ``memory_threshold`` (10-100). "Memory Utilization (%)".
* ``cpu_threshold`` -> ``cpu_threshold`` (10-100). "CPU Utilization (%)".
* ``disk_threshold`` -> ``disk_threshold`` (10-100). "Disk Utilization (%)".
* ``workflow_threshold`` -> ``workflow_threshold`` (10-10000, default 100). "Workflow Queue". The page shows
  no unit. The range and the System Monitoring widget's "Queued Workflows" suggest a count of queued workflows.
* ``wal_threshold_gb`` -> ``wal_threshold`` (10-1000). "WAL Files Size (GB)".

The page saves the whole ``HA`` value on every change, including three keys it
does not show (``missed_heartbeat_count``, ``swap_memory_threshold``,
``pg_replication_lag_threshold``). :meth:`HealthMonitoringAPI.update` keeps them
as read. The General page's Save also PUTs the root ``system_settings`` record
(with the page's own fields); this API does not, so it changes only the ``HA``
section. That PUT can add ``publicValues`` keys the record did not hold before
(seen on a live box: ``dateFormat``, ``datetimeFormat`` and ``user.view.language``,
the values the page shows). Remove them with
``client.system_settings.update(unset=["dateFormat", "datetimeFormat", "user.view.language"])``
if the record must stay as it was.

The page does not let notifications be enabled without an email address; so
does :meth:`HealthMonitoringAPI.update`.

Who acts on these values: the HA service (``cyops-ha``), which runs on cluster
nodes. On a standalone node that service is disabled, so the settings are saved
but no health check runs and no notification is sent.

Example:
    >>> client.health_monitoring.get().memory_threshold          # doctest: +SKIP
    80
    >>> client.health_monitoring.set_notifications_enabled(True, email="ops@example.com")  # doctest: +SKIP
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..client import FortiSOAR

SECTION = "HA"
SERVICES = ("smtp", "exchange")  # the "Service" select: SMTP or Exchange

# keyword -> (HA key, minimum, maximum or None)
_THRESHOLDS: dict[str, tuple[str, int, int | None]] = {
    "monitoring_interval_minutes": ("heartbeat_interval", 5, 120),
    "memory_threshold": ("memory_threshold", 10, 100),
    "cpu_threshold": ("cpu_threshold", 10, 100),
    "disk_threshold": ("disk_threshold", 10, 100),
    "workflow_threshold": ("workflow_threshold", 10, 10000),
    "wal_threshold_gb": ("wal_threshold", 10, 1000),
}


@dataclass(frozen=True)
class HealthMonitoring:
    """The system and cluster health monitoring settings, as stored in the ``HA`` section."""

    notifications_enabled: bool
    email: str | None
    service: str | None
    monitoring_interval_minutes: int | None
    memory_threshold: int | None
    cpu_threshold: int | None
    disk_threshold: int | None
    workflow_threshold: int | None
    wal_threshold_gb: int | None


def _validate_threshold(name: str, value: Any) -> int:
    _, low, high = _THRESHOLDS[name]
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, not {type(value).__name__}")
    if value < low or (high is not None and value > high):
        bound = f"{low}-{high}" if high is not None else f">= {low}"
        raise ValueError(f"{name} must be {bound}, got {value}")
    return value


class HealthMonitoringAPI:
    """System and cluster health monitoring settings (``client.health_monitoring``)."""

    def __init__(self, client: FortiSOAR) -> None:
        self.client = client

    def _section(self) -> dict[str, Any]:
        return {row.key: row.value for row in self.client.auth_config.get_raw(SECTION) if row.key is not None}

    @staticmethod
    def _as_settings(values: dict[str, Any]) -> HealthMonitoring:
        return HealthMonitoring(
            notifications_enabled=bool(values.get("enabled", False)),
            email=values.get("email") or None,
            service=values.get("service"),
            monitoring_interval_minutes=values.get("heartbeat_interval"),
            memory_threshold=values.get("memory_threshold"),
            cpu_threshold=values.get("cpu_threshold"),
            disk_threshold=values.get("disk_threshold"),
            workflow_threshold=values.get("workflow_threshold"),
            wal_threshold_gb=values.get("wal_threshold"),
        )

    def get(self) -> HealthMonitoring:
        """Read the health monitoring settings from the ``HA`` auth-config section.

        Example::

            hm = client.health_monitoring.get()
            print(hm.notifications_enabled, hm.memory_threshold)
        """
        return self._as_settings(self._section())

    def update(
        self,
        *,
        notifications_enabled: bool | None = None,
        email: str | None = None,
        service: str | None = None,
        monitoring_interval_minutes: int | None = None,
        memory_threshold: int | None = None,
        cpu_threshold: int | None = None,
        disk_threshold: int | None = None,
        workflow_threshold: int | None = None,
        wal_threshold_gb: int | None = None,
    ) -> HealthMonitoring:
        """Set the given settings (``None`` leaves one as it is), read them back and return them.

        ``email=""`` clears the address (stored as null, as the page does). ``service``
        is ``"smtp"`` or ``"exchange"``, the two the page offers. Writes
        the whole ``HA`` section once, only when a value changes; a value already
        stored is not written again. Raises ``ValueError`` when nothing is given,
        a threshold is out of range, or notifications would be enabled with no
        email address. Raises ``TypeError`` for a wrong type, and ``RuntimeError``
        when the read-back does not hold what was written.

        Example::

            client.health_monitoring.update(notifications_enabled=True, email="ops@example.com")
            client.health_monitoring.update(memory_threshold=85, cpu_threshold=90)
            client.health_monitoring.update(service="exchange")
        """
        given: dict[str, Any] = {}
        if notifications_enabled is not None:
            if not isinstance(notifications_enabled, bool):
                raise TypeError(f"notifications_enabled must be a bool, not {type(notifications_enabled).__name__}")
            given["enabled"] = notifications_enabled
        if email is not None:
            if not isinstance(email, str):
                raise TypeError(f"email must be a str, not {type(email).__name__}")
            given["email"] = email.strip() or None
        if service is not None:
            if not isinstance(service, str):
                raise TypeError(f"service must be a str, not {type(service).__name__}")
            if service not in SERVICES:
                raise ValueError(f"service must be one of {', '.join(SERVICES)}, got {service!r}")
            given["service"] = service
        thresholds = {
            "monitoring_interval_minutes": monitoring_interval_minutes,
            "memory_threshold": memory_threshold,
            "cpu_threshold": cpu_threshold,
            "disk_threshold": disk_threshold,
            "workflow_threshold": workflow_threshold,
            "wal_threshold_gb": wal_threshold_gb,
        }
        for name, value in thresholds.items():
            if value is not None:
                given[_THRESHOLDS[name][0]] = _validate_threshold(name, value)
        if not given:
            raise ValueError("health_monitoring.update() needs at least one setting")

        value = self._section()
        new = {**value, **given}
        if new == value:
            return self._as_settings(value)  # already in the wanted state: nothing is written
        if new.get("enabled") and not new.get("email"):
            raise ValueError("an email address is required while notifications are enabled")

        self.client.auth_config.set_section(SECTION, new)

        after = self._section()
        stuck = {
            key: (after.get(key), want) for key, want in given.items() if (after.get(key) or None) != (want or None)
        }
        if stuck:
            detail = ", ".join(f"{k} reads {got!r}, wanted {want!r}" for k, (got, want) in stuck.items())
            raise RuntimeError(f"health monitoring settings did not stick: {detail}")
        return self._as_settings(after)

    def set_notifications_enabled(self, enabled: bool, email: str | None = None) -> HealthMonitoring:
        """Turn the system-notifications switch ("Enable Notification") on or off.

        Turning it on needs an email address, given here or already stored.

        Example::

            client.health_monitoring.set_notifications_enabled(True, email="ops@example.com")
            client.health_monitoring.set_notifications_enabled(False, email="")  # clears the address too
        """
        if email is None:
            return self.update(notifications_enabled=enabled)
        return self.update(notifications_enabled=enabled, email=email)
