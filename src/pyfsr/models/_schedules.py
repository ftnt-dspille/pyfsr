"""Typed models for the workflow-engine's periodic tasks (``/api/wf/api/scheduled/``).

A scheduled task is a django-celery-beat ``PeriodicTask`` row, not an ``/api/3``
module record — no ``@id``/``uuid`` envelope, just a Fernet-token ``id``. Shape
live-verified against an 8.0 box (``client.schedules.list()``).
"""

from __future__ import annotations

from typing import Any

from pydantic import Field

from ._integration import ApiResult


class CrontabScheduleModel(ApiResult):
    """The nested ``crontab`` on a :class:`ScheduledTask`."""

    id: int | None = None
    minute: str | None = None
    hour: str | None = None
    day_of_month: str | None = None
    month_of_year: str | None = None
    day_of_week: str | None = None
    timezone: str | None = None


class ScheduledTask(ApiResult):
    """A django-celery-beat ``PeriodicTask`` from ``/api/wf/api/scheduled/``.

    ``id`` is a per-request Fernet token (not a stable primary key) — always
    look a task up by ``name`` before writing it back, per
    :class:`~pyfsr.api.schedules.SchedulesAPI`'s module docstring. ``kwargs``
    carries the workflow-specific payload (``wf_iri``, ``exit_if_running``,
    ``schedule_id``, ...) and is left untyped since its shape varies by task.
    """

    id: str | None = None
    name: str | None = None
    crontab: CrontabScheduleModel | None = None
    interval: Any | None = None
    task: str | None = None
    args: str | None = None
    kwargs: dict[str, Any] | None = None
    queue: str | None = None
    exchange: str | None = None
    routing_key: str | None = None
    headers: str | None = None
    priority: Any | None = None
    expires: str | None = None
    expire_seconds: int | None = None
    one_off: bool | None = None
    start_time: str | None = None
    enabled: bool | None = None
    last_run_at: str | None = None
    total_run_count: int | None = None
    date_changed: str | None = None
    description: str | None = None
    solar: Any | None = None
    clocked: Any | None = None


# ---------------------------------------------------------------------------
# schedules API result shapes
# ---------------------------------------------------------------------------


class TriggerNowResult(ApiResult):
    """The acknowledgement ``POST .../scheduled/trigger-now/`` answers with.

    Live-captured shape: ``{"message": "The associated workflow is
    successfully triggered"}``. The fire itself is asynchronous.
    """

    message: str | None = None


class ScheduleAuditRun(ApiResult):
    """One recent playbook-run row inside a :class:`ScheduleAudit`.

    Derived client-side from the run list's ``search=`` matches -- each row
    keeps only ``status``/``created``/``name``.
    """

    status: str | None = None
    created: str | None = None
    name: str | None = None


class ScheduleAudit(ApiResult):
    """The health report :meth:`~pyfsr.api.schedules.SchedulesAPI.audit` assembles.

    **Derived, not a wire entity**: the config half comes from the schedule
    row (cron expanded to a 5-field string, the target workflow resolved),
    the firing half from correlating the workflow's recent run rows.
    ``ever_fired`` is beat's ``total_run_count`` or a run at/after the
    schedule's last change; ``firing`` is ``enabled and ever_fired``;
    ``pending`` is enabled-but-never-fired with a fire still due (with
    ``first_fire_due``); ``problems`` lists every reason the schedule may not
    be doing its job. Dict-compatible, so ``report["problems"]`` keeps
    working.
    """

    name: str | None = None
    enabled: bool = False
    cron: str | None = None
    timezone: str | None = None
    last_run_at: str | None = None
    total_run_count: int | None = None
    workflow_iri: str = ""
    workflow_name: str | None = None
    workflow_exists: bool = False
    workflow_active: bool | None = None
    ever_fired: bool = False
    firing: bool = False
    pending: bool = False
    first_fire_due: str | None = None
    last_run_status: str | None = None
    runs: list[ScheduleAuditRun] = Field(default_factory=list)
    problems: list[str] = Field(default_factory=list)
