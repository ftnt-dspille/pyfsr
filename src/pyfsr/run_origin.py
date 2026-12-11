"""Classify who or what started a playbook run: a person, the appliance, another playbook, or a schedule.

The run table does not record the trigger directly, but the row carries enough
to tell the common cases apart (live-measured on FortiSOAR 8.0.x):

- ``user`` is a ``/api/3/people/<uuid>`` when a person started the run (the
  Execute button, or the API as a user).
- ``user`` is a ``/api/3/appliances/<uuid>`` when the appliance fired it: a record
  create or update. The playbook's trigger step type says which.
- ``user`` is empty and ``parent_wf`` is set when another playbook started it.
- ``user`` is empty and there is no parent for a cron fire. The run's ``created``
  lands 0.3-0.6 s after the minute of a tick of an enabled periodic task whose
  ``kwargs.wf_iri`` is the run's ``template_iri``. The schedule's ``last_run_at``
  matches the newest such run.
- A run resumed from an approval link also has an empty user and no parent. It
  is not a schedule unless a tick explains it, so the trigger step type is kept
  and it reads as ``system_trigger`` when that type is a record trigger.

:func:`classify_run_origin` is pure: it takes the run row, the playbook's trigger
step type and the enabled schedules, and makes no calls.
:meth:`pyfsr.api.playbooks.PlaybooksAPI.run_origin` and
:meth:`~pyfsr.api.playbooks.PlaybooksAPI.run_origins` fetch those inputs.

Example:
    >>> from pyfsr.run_origin import classify_run_origin
    >>> classify_run_origin({"user": "/api/3/people/11111111-1111-4111-8111-111111111111"}).kind
    'person'
"""

from __future__ import annotations

import datetime as _dt
from collections.abc import Iterable, Mapping
from typing import Any
from zoneinfo import ZoneInfo

from .api.playbooks import TRIGGER_TYPE_NAMES
from .api.schedules import cron_matches
from .models import RunOrigin
from .utils.iri import uuid_from_iri

#: A run's ``created`` counts as a schedule fire when it lands this many seconds
#: after the tick's minute (live: 0.3-0.6 s; 10 s leaves room for a busy beat).
RUN_AFTER_TICK_SECONDS = 10

_PERSON_PREFIX = "/api/3/people/"
_APPLIANCE_PREFIX = "/api/3/appliances/"
_RECORD_TRIGGERS = frozenset({TRIGGER_TYPE_NAMES["on_create"], TRIGGER_TYPE_NAMES["on_update"]})


def _as_mapping(value: Any) -> Mapping[str, Any]:
    """A run row, schedule or step as a plain mapping (models dump to dicts, anything else is empty)."""
    if isinstance(value, Mapping):
        return value
    if hasattr(value, "model_dump"):
        return value.model_dump(by_alias=True)
    return {}


def _iri_of(value: Any) -> str | None:
    """An IRI string from a plain IRI, an ``{"@id": ...}`` object, or an int pk."""
    if isinstance(value, Mapping):
        value = value.get("@id")
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return str(value)
    return str(value) if value else None


def _parse_utc(value: Any) -> _dt.datetime | None:
    """An ISO timestamp as an aware UTC datetime (naive input is read as UTC), or ``None``."""
    if not value:
        return None
    try:
        parsed = _dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_dt.timezone.utc)
    return parsed.astimezone(_dt.timezone.utc)


def _kwargs_of(task: Mapping[str, Any]) -> Mapping[str, Any]:
    kwargs = task.get("kwargs")
    return kwargs if isinstance(kwargs, Mapping) else {}


def _schedule_claim(row: Mapping[str, Any], schedules: Iterable[Any]) -> tuple[str, str] | None:
    """The ``(schedule name, tick ISO)`` of the enabled schedule whose tick started this run, else ``None``.

    The tick is the run's ``created`` floored to its minute. It must be at or
    before ``created`` and within :data:`RUN_AFTER_TICK_SECONDS`, and the schedule
    must target the run's playbook and its cron must match that minute in the
    schedule's own timezone (UTC when none is set).
    """
    created = _parse_utc(row.get("created"))
    template = uuid_from_iri(_iri_of(row.get("template_iri")))
    if created is None or not template:
        return None
    tick = created.replace(second=0, microsecond=0)
    if not 0 <= (created - tick).total_seconds() <= RUN_AFTER_TICK_SECONDS:
        return None
    for raw in schedules:
        task = _as_mapping(raw)
        if not task.get("enabled") or uuid_from_iri(_iri_of(_kwargs_of(task).get("wf_iri"))) != template:
            continue
        crontab = _as_mapping(task.get("crontab"))
        if not crontab:
            continue
        cron = " ".join(
            str(crontab.get(field) or "*")
            for field in ("minute", "hour", "day_of_month", "month_of_year", "day_of_week")
        )
        try:
            zone = ZoneInfo(crontab.get("timezone") or "UTC")
        except (ValueError, KeyError):
            continue
        local_minute = tick.astimezone(zone).replace(tzinfo=None)
        if cron_matches(cron, local_minute):
            return str(task.get("name") or ""), tick.isoformat()
    return None


def classify_run_origin(
    run: Any,
    *,
    trigger_step_type: str | None = None,
    schedules: Iterable[Any] | None = None,
) -> RunOrigin:
    """Say who or what started one playbook run, from its row alone plus the two lookups it needs.

    Args:
        run: the run row (a dict, or a :class:`~pyfsr.models.RunSummary` whose
            ``extra`` holds the raw record). It needs ``user``, ``parent_wf``,
            ``created`` and ``template_iri``.
        trigger_step_type: the playbook's trigger ``stepType`` name, such as
            ``cybersponse.post_create`` (see
            :data:`~pyfsr.api.playbooks.TRIGGER_TYPE_NAMES`). It is only used to
            tell a record-trigger run from an unexplained one, and is echoed on the result.
        schedules: the enabled periodic tasks (raw dicts or
            :class:`~pyfsr.models.ScheduledTask`). Only needed for a run with no
            user and no parent. Pass ``None`` to skip the schedule check.

    Returns:
        A :class:`~pyfsr.models.RunOrigin` with ``kind`` in ``person``,
        ``system_trigger``, ``called``, ``schedule`` or ``system``.

    Example:
        >>> from pyfsr.run_origin import classify_run_origin
        >>> classify_run_origin({"user": "", "parent_wf": "/api/wf/api/workflows/9/"}).parent_pk
        '9'
    """
    row = _as_mapping(run)
    user = _iri_of(row.get("user")) or ""
    trigger = trigger_step_type

    if user.startswith(_PERSON_PREFIX):
        return RunOrigin(kind="person", person_iri=user, trigger_step=trigger)
    if user.startswith(_APPLIANCE_PREFIX):
        return RunOrigin(kind="system_trigger", trigger_step=trigger)

    parent = uuid_from_iri(_iri_of(row.get("parent_wf")))
    if not user and parent:
        return RunOrigin(kind="called", parent_pk=parent, trigger_step=trigger)

    if not user:
        claim = _schedule_claim(row, schedules or ())
        if claim is not None:
            name, tick = claim
            return RunOrigin(kind="schedule", schedule_name=name, schedule_tick=tick, trigger_step=trigger)
        if trigger in _RECORD_TRIGGERS:
            return RunOrigin(kind="system_trigger", trigger_step=trigger)

    return RunOrigin(kind="system", trigger_step=trigger)
