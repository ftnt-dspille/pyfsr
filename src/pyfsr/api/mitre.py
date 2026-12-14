"""MITRE ATT&CK content: the connector, its ingestion, and a loaded data set (``client.mitre``).

Setting MITRE up on FortiSOAR is three things, in order:

1. the ``mitre-attack`` connector is installed from Content Hub and healthy;
2. its data ingestion is set up (a per-configuration collection, the
   ``Fetch``/``Ingest``/``Create`` playbooks, and a schedule that runs ``Ingest``);
3. the data is loaded: ``Ingest`` has run and finished.

:meth:`MitreAPI.status` reads all three without writing. :meth:`MitreAPI.ensure`
makes the first two true (through
:meth:`~pyfsr.api.connectors.ConnectorsAPI.data_ingest_wizard`, which is a no-op
when the setup is already complete) and, with ``load=True``, runs ``Ingest`` now
and waits for it to finish. Installing the connector is not done here: install it from Content
Hub first. ``ensure`` raises if it is missing.

Example:
    >>> client.mitre.status().ready                     # doctest: +SKIP
    True
    >>> client.mitre.ensure(load=True).loaded          # doctest: +SKIP
    True
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..client import FortiSOAR

CONNECTOR = "mitre-attack"
INGEST_ROLE = "ingest"
LOADED_STATUS = "finished"


@dataclass
class MitreStatus:
    """Connector, ingestion and load state of MITRE ATT&CK on one box."""

    installed: bool = False
    version: str | None = None
    healthy: bool = False
    dependencies_installed: bool | None = None
    ingestion_configured: bool = False
    schedule_enabled: bool | None = None
    #: Playbook roles (``fetch``/``ingest``/``create``) present but not active.
    inactive_playbooks: list[str] = field(default_factory=list)
    #: Status of the most recent ``Ingest`` run (``"finished"`` when the data is loaded), or ``None``.
    last_ingest_status: str | None = None

    @property
    def ready(self) -> bool:
        """Installed, healthy, and ingestion set up with an enabled schedule and an active ``Ingest``."""
        return (
            self.installed
            and self.healthy
            and self.dependencies_installed is not False
            and self.ingestion_configured
            and self.schedule_enabled is True
            and not self.inactive_playbooks
        )

    @property
    def loaded(self) -> bool:
        """The last ``Ingest`` run finished. ``False`` when it never ran or did not finish."""
        return self.last_ingest_status == LOADED_STATUS


@dataclass
class MitreSetupResult:
    """What :meth:`MitreAPI.ensure` found and did."""

    before: MitreStatus
    after: MitreStatus
    setup_written: bool = False
    run_task_id: str | None = None
    run_status: str | None = None

    @property
    def loaded(self) -> bool:
        return self.after.loaded


def _as_task_id(task: Any) -> str | None:
    if isinstance(task, list):
        return str(task[0]) if task else None
    return str(task) if task else None


class MitreAPI:
    """MITRE ATT&CK connector, ingestion and data load (``client.mitre``)."""

    def __init__(self, client: FortiSOAR) -> None:
        self.client = client

    def status(self) -> MitreStatus:
        """Read the connector, ingestion and last-run state. Writes nothing.

        Example::

            st = client.mitre.status()
            print(st.installed, st.ready, st.loaded)
        """
        connectors = self.client.connectors
        installed = [c for c in connectors.find_installed_connectors(CONNECTOR) if c.name == CONNECTOR]
        if not installed:
            return MitreStatus()

        health = connectors.healthcheck(CONNECTOR)
        deps = connectors.dependencies_status(CONNECTOR)
        ingest = connectors.ingestion_status(CONNECTOR, live_schedule=True)

        playbooks = ingest.playbooks
        inactive = []
        for role in ("fetch", "ingest", "create"):
            wf = getattr(playbooks, role)
            if wf is not None and not wf.isActive:
                inactive.append(role)

        last_status = None
        ingest_wf = playbooks.ingest
        if ingest_wf is not None:
            last = self.client.playbooks.last_run(playbook_uuid=ingest_wf.uuid)
            if last is not None and last.status:
                last_status = last.status.lower()

        return MitreStatus(
            installed=True,
            version=installed[0].version,
            healthy=(health.status == "Available"),
            dependencies_installed=deps.dependencies_installed,
            ingestion_configured=bool(ingest.configured),
            schedule_enabled=ingest.schedule_enabled,
            inactive_playbooks=inactive,
            last_ingest_status=last_status,
        )

    def ensure(self, *, cron: str = "0 3 * * 0", load: bool = False, timeout: float = 900) -> MitreSetupResult:
        """Make MITRE ingestion set up and healthy; with ``load=True``, also load the data.

        Ingestion is written only when :meth:`status` is not ``ready``; an
        already-ready setup is left as it is, so the call is safe to repeat. An
        existing schedule keeps its cron (the wizard reuses it), so ``cron``
        applies when the schedule is first created. ``load=True`` triggers
        ``Ingest`` (the *Trigger Ingestion Now* button) and waits for it.

        Example::

            client.mitre.ensure()                  # set up ingestion if missing; no-op otherwise
            client.mitre.ensure(load=True)         # also run Ingest now and wait for it to finish

        Raises:
            LookupError: the ``mitre-attack`` connector is not installed.
            RuntimeError: the connector is not healthy, the setup does not read
                back as ready, or the load run did not finish.
        """
        before = self.status()
        if not before.installed:
            raise LookupError(f"{CONNECTOR!r} is not installed; install it from Content Hub first")
        if not before.healthy:
            raise RuntimeError(f"{CONNECTOR!r} healthcheck is not Available; fix the connector configuration first")

        result = MitreSetupResult(before=before, after=before)
        if not before.ready:
            self.client.connectors.data_ingest_wizard(CONNECTOR, cron=cron, reuse_existing=True)
            result.setup_written = True
            result.after = self.status()
            if not result.after.ready:
                raise RuntimeError(f"{CONNECTOR!r} ingestion does not read back as ready after setup")

        if load:
            task = self.client.connectors.trigger_ingestion(CONNECTOR)
            result.run_task_id = _as_task_id(task.task_id)
            if result.run_task_id is None:
                raise RuntimeError("trigger_ingestion returned no task id")
            run = self.client.playbooks.wait(result.run_task_id, timeout=timeout)
            result.run_status = (run.status or "").lower() or None
            if result.run_status != LOADED_STATUS:
                raise RuntimeError(f"MITRE ingest run ended {result.run_status!r}, not {LOADED_STATUS!r}")
            result.after = self.status()
        return result
