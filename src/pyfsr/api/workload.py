"""Workload and shift management: queues, shifts, leave, approvals -- ``client.workload``.

FortiSOAR 8.0.1 builds these as ordinary modules (Security Operations > Workflow & Shift
Management): ``fsr_queues``, ``shifts``, ``leave_schedules`` and ``approvals``. This API
speaks the exact payloads the UI wizards save, resolving people, teams and picklist values
from friendly names.

* A **queue** holds record rules (``recordTypeRules``: record type, create/update event,
  priority, condition), members, a leader and an assignment method (``round_robin``,
  ``queue_lead`` or ``none``). Shift-based assignment sets ``requireShift`` and a fallback.
* A **shift** is one window (``startDate``/``endDate`` epoch seconds) with users and a leader.
  The UI's recurring generator writes one record per occurrence; so does
  :meth:`WorkloadAPI.create_shift_series`.
* A **leave schedule** removes an analyst from round robin for a window.

Note: a queue only auto-assigns when the queue engine runs for the module; check on the box
before relying on routing.
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from ..models import BaseRecord, HandoverResult
from ..pagination import extract_members
from .base import BaseAPI

__all__ = ["WorkloadAPI", "QueueRule", "to_epoch_seconds"]

_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)

#: ``assignmentMethod`` values and what the wizard calls them.
ASSIGNMENT_METHODS = {"round_robin": "Round Robin", "queue_lead": "Assign to Queue Lead", "none": "Assign to Nobody"}
#: ``assignmentParameters.secondaryOption`` values (the fallback when nobody is eligible).
FALLBACKS = ("none", "queue_lead", "shift_lead")

#: The queue wizard's "Set Priority" names. The LOWEST number wins when several queues match.
QUEUE_PRIORITIES = {"very_high": 10, "high": 20, "medium": 30, "low": 40, "very_low": 50}
#: The assignee field of each queueable module (tasks use a person lookup of their own).
ASSIGNEE_FIELDS = {"alerts": "assignedTo", "incidents": "assignedTo", "tasks": "assignedToPerson"}

_WEEKDAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def to_epoch_seconds(value: Any) -> float:
    """A date as epoch seconds (what shifts, leave and rule end dates store).

    Accepts epoch seconds, epoch milliseconds, a ``datetime`` (naive is UTC) or ISO-8601.

    Example::

        to_epoch_seconds("2026-12-18T08:00:00+00:00")  # 1797580800.0
    """
    if isinstance(value, bool):
        raise ValueError("a date cannot be a bool")
    if isinstance(value, (int, float)):
        return float(value) / 1000 if value > 10**11 else float(value)
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.timestamp()
    raise ValueError(f"{value!r} is not a date: pass epoch seconds, a datetime or ISO-8601")


class QueueRule:
    """One queue rule: which records of a module land in the queue.

    Args:
        record_type: module the rule watches (``"alerts"``, ``"incidents"``, ``"tasks"``).
        name: rule name (default ``"<record_type> rule"``).
        priority: when several queues match, the **lowest** number wins. The wizard's named
            priorities are in :data:`QUEUE_PRIORITIES` (Very High 10 ... Very Low 50, the
            Default queue uses 50); any number 1 to 99 is stored.
        event: ``"create"`` or ``"update"``.
        condition: a :class:`~pyfsr.preprocessing.RuleCondition`-style group is not used here;
            build filters with :meth:`eq` / :meth:`add`. Picklist values may be friendly names
            (``"Critical"``) and are resolved to IRIs, with ``type: "object"``, on create.

    Example::

        rule = QueueRule("alerts", priority=70).eq("severity", "Critical").eq("source", "SIEM")
        client.workload.create_queue("Critical", [rule], members=["analyst@example.com"])
    """

    def __init__(
        self,
        record_type: str,
        *,
        name: str | None = None,
        priority: int | str = 50,
        event: str = "create",
        logic: str = "AND",
        **extra: Any,
    ) -> None:
        if event not in ("create", "update"):
            raise ValueError(f"event must be 'create' or 'update', got {event!r}")
        if isinstance(priority, str):
            if priority not in QUEUE_PRIORITIES:
                raise ValueError(f"priority name must be one of {sorted(QUEUE_PRIORITIES)}, got {priority!r}")
            priority = QUEUE_PRIORITIES[priority]
        if not 1 <= int(priority) <= 99:
            raise ValueError(f"priority must be 1..99, got {priority!r}")
        self.record_type = record_type
        self.name = name or f"{record_type} rule"
        self.priority = int(priority)
        self.event = event
        self.logic = logic.upper()
        self.filters: list[dict[str, Any]] = []
        self.extra = extra

    def add(self, field: str, operator: str, value: Any) -> QueueRule:
        """Add a filter on ``field``."""
        self.filters.append({"field": field, "value": value, "operator": operator})
        return self

    def eq(self, field: str, value: Any) -> QueueRule:
        """Field equals ``value``."""
        return self.add(field, "eq", value)

    def like(self, field: str, value: str) -> QueueRule:
        """Field matches ``value``. SQL wildcards are required: ``like "abc"`` matches nothing, ``"abc%"`` does."""
        return self.add(field, "like", value)

    def to_dict(self, resolver: Any = None) -> dict[str, Any]:
        """The ``recordTypeRules`` entry. ``resolver(module, field, value)`` maps picklists to IRIs."""
        filters = []
        for f in self.filters:
            f = dict(f)
            if resolver is not None:
                iri = resolver(self.record_type, f["field"], f["value"])
                if iri:
                    f["value"], f["type"] = iri, "object"
            filters.append(f)
        rule = {
            "name": self.name,
            "priority": self.priority,
            "condition": {"sort": [], "limit": 30, "logic": self.logic, "filters": filters},
            "eventType": self.event,
            "recordType": self.record_type,
        }
        rule.update(self.extra)
        return rule


class WorkloadAPI(BaseAPI):
    """Queues, shifts, leave and approvals (``fsr_queues``, ``shifts``, ``leave_schedules``, ``approvals``).

    Accessed as ``client.workload``. Needs CRUD on those modules. Names this API creates are
    yours to prefix; the box does not enforce unique queue names, so :meth:`get_queue` fails
    on a duplicate rather than guess.

    Example::

        w = client.workload
        q = w.create_queue("Phishing", [QueueRule("alerts").eq("type", "Phishing")],
                           members=["a@example.com", "b@example.com"], leader="a@example.com")
        w.create_leave("b@example.com", "2026-12-24", "2026-12-26", note="holiday")
    """

    # ----------------------------------------------------------------- resolvers
    def person_iri(self, person: Any) -> str:
        """A People IRI from an IRI, uuid, email address or login ID.

        Raises:
            LookupError: nobody matches.

        Example::

            iri = client.workload.person_iri("analyst@example.com")
        """
        if isinstance(person, dict):
            person = person.get("@id") or person.get("uuid")
        if not isinstance(person, str) or not person:
            raise ValueError("a person (IRI, uuid, email or login ID) is required")
        if person.startswith("/api/3/people/"):
            return person
        if _UUID.match(person):
            return f"/api/3/people/{person}"
        if "@" in person:
            user = self.client.users.find_by_email(person)
            if user is None or not user.uuid:
                raise LookupError(f"no user with email {person!r}")
            return f"/api/3/people/{user.uuid}"
        return f"/api/3/people/{self.client.users.lookup(person).person_uuid}"

    def team_iri(self, team: Any) -> str:
        """A team IRI from an IRI, uuid or team name.

        Example::

            iri = client.workload.team_iri("SOC Team")
        """
        return f"/api/3/teams/{self.client.teams._resolve_team_uuid(team)}"

    def _picklist_iri(self, module: str, field: str, value: Any) -> str | None:
        if not isinstance(value, str) or value.startswith("/api/"):
            return None
        try:
            if not self.client.picklists.for_field(module, field):
                return None
        except Exception:  # noqa: BLE001 - a field with no picklist
            return None
        return self.client.picklists.resolve(value, module=module, field=field)

    def _uuid(self, module: str, ref: Any, by: str = "name") -> str:
        if isinstance(ref, dict):
            ref = ref.get("uuid") or ref.get("@id")
        if not isinstance(ref, str) or not ref:
            raise ValueError(f"a {module} uuid, IRI, record or name is required")
        if ref.startswith("/api/"):
            return ref.rstrip("/").rsplit("/", 1)[-1]
        if _UUID.match(ref):
            return ref
        hits = extract_members(self.client.get(f"/api/3/{module}", params={by: ref, "$limit": 5}))
        hits = [h for h in hits if h.get(by) == ref]
        if not hits:
            raise ValueError(f"{module} {ref!r} not found")
        if len(hits) > 1:
            raise ValueError(f"{len(hits)} {module} are named {ref!r}; use the uuid")
        return hits[0]["uuid"]

    # -------------------------------------------------------------------- queues
    def create_queue(
        self,
        name: str,
        rules: list[QueueRule | dict[str, Any]],
        *,
        members: list[Any] | None = None,
        leader: Any = None,
        method: str = "round_robin",
        fallback: str = "none",
        shift_based: bool = False,
        owner_teams: list[Any] | None = None,
        update_record_ownership: bool = False,
        active: bool = True,
        description: str | None = None,
    ) -> BaseRecord:
        """Create a queue, as the Create New Queue wizard saves it (``POST /api/3/fsr_queues``).

        Args:
            name: queue name.
            rules: :class:`QueueRule` objects (or ready ``recordTypeRules`` dicts).
            members: people (IRI, uuid, email or login ID).
            leader: the queue lead, a person; also added to ``members`` when missing.
            method: ``round_robin``, ``queue_lead`` or ``none`` (Assign to Nobody).
            fallback: when nobody is eligible: ``none``, ``queue_lead`` or ``shift_lead``.
            shift_based: only assign to analysts on a current shift (``requireShift``).
            owner_teams: teams that own the queue (record ownership).
            update_record_ownership: "Update Record Ownership To Match Queue".
            active: enabled. The queue is saved as a non-draft.

        Only ``none``, ``queue_lead`` and ``round_robin`` assign anything; the box stores any
        other string without complaint and the queue then claims records but never assigns
        them, which is why ``method`` is checked here. Round robin follows membership order and
        ignores workload; a queue edited with a bad value never recovers, so create a new one.
        The engine decides at record creation: existing records stay with their assignee.

        Returns:
            The created queue record (dict).

        Example::

            client.workload.create_queue(
                "Night", [QueueRule("alerts", priority=70).eq("severity", "Critical")],
                members=["a@example.com"], shift_based=True, fallback="shift_lead",
            )
        """
        if method not in ASSIGNMENT_METHODS:
            raise ValueError(f"method must be one of {sorted(ASSIGNMENT_METHODS)}, got {method!r}")
        if fallback not in FALLBACKS:
            raise ValueError(f"fallback must be one of {FALLBACKS}, got {fallback!r}")
        if not rules:
            raise ValueError("a queue needs at least one rule")
        params: dict[str, Any] = {"secondaryOption": fallback}
        if shift_based:
            params["requireShift"] = True
        if update_record_ownership:
            params["updateRecordOwnership"] = True
        member_iris = [self.person_iri(m) for m in (members or [])]
        leader_iri = self.person_iri(leader) if leader is not None else None
        if leader_iri and leader_iri not in member_iris:
            member_iris.append(leader_iri)
        rule_dicts = [r.to_dict(self._picklist_iri) if isinstance(r, QueueRule) else dict(r) for r in rules]
        for r in rule_dicts:
            r.setdefault("_uuid", _new_uuid())
        body: dict[str, Any] = {
            "name": name,
            "description": description or "",
            "assignmentMethod": method,
            "assignmentParameters": params,
            "recordTypeRules": rule_dicts,
            "recordTypes": sorted({r["recordType"] for r in rule_dicts}),
            "members": member_iris,
            "active": active,
            "draft": False,
        }
        if leader_iri:
            body["leader"] = leader_iri
        if owner_teams:
            body["owners"] = [self.team_iri(t) for t in owner_teams]
        return _rec(self.client.post("/api/3/fsr_queues", data=body))

    def list_queues(self) -> list[BaseRecord]:
        """Every queue (raw records; ``members`` and ``owners`` need :meth:`get_queue`).

        Example::

            for q in client.workload.list_queues():
                print(q["name"], q["assignmentMethod"])
        """
        return _recs(extract_members(self.client.get("/api/3/fsr_queues", params={"$limit": 2147483647})))

    def get_queue(self, queue: Any) -> BaseRecord:
        """One queue with ``members``, ``leader`` and ``owners``, by uuid, IRI or exact name.

        Example::

            q = client.workload.get_queue("Phishing")
            print(q["assignmentMethod"], q["members"])
        """
        uuid = self._uuid("fsr_queues", queue)
        return _rec(self.client.get(f"/api/3/fsr_queues/{uuid}", params={"$relationships": "true"}))

    def update_queue(self, queue: Any, **fields: Any) -> BaseRecord:
        """Change queue fields. ``members`` / ``leader`` accept friendly person references.

        Example::

            client.workload.update_queue("Phishing", members=["a@example.com"], active=True)
        """
        uuid = self._uuid("fsr_queues", queue)
        if "members" in fields:
            fields["members"] = [self.person_iri(m) for m in fields["members"]]
        if fields.get("leader") is not None:
            fields["leader"] = self.person_iri(fields["leader"])
        return _rec(self.client.put(f"/api/3/fsr_queues/{uuid}", data=fields))

    def set_queue_active(self, queue: Any, active: bool) -> BaseRecord:
        """Enable or disable a queue (a disabled queue assigns nothing).

        Example::

            client.workload.set_queue_active("Phishing", False)
        """
        return self.update_queue(queue, active=active, draft=False)

    def delete_queue(self, queue: Any) -> None:
        """Delete a queue by uuid, IRI or exact name.

        Example::

            client.workload.delete_queue("Phishing")
        """
        self.client.delete(f"/api/3/fsr_queues/{self._uuid('fsr_queues', queue)}")

    # -------------------------------------------------------------------- shifts
    def create_shift(
        self,
        name: str,
        start: Any,
        end: Any,
        *,
        users: list[Any] | None = None,
        leader: Any = None,
    ) -> BaseRecord:
        """Create one shift window (``POST /api/3/shifts``).

        ``start``/``end`` take epoch seconds, a ``datetime`` or ISO-8601. The leader is also
        added to ``users`` when missing.

        Example::

            client.workload.create_shift("Day", "2026-12-18T08:00:00+00:00", "2026-12-18T16:00:00+00:00",
                                         users=["a@example.com"], leader="a@example.com")
        """
        s, e = to_epoch_seconds(start), to_epoch_seconds(end)
        if e <= s:
            raise ValueError("a shift must end after it starts")
        user_iris = [self.person_iri(u) for u in (users or [])]
        body: dict[str, Any] = {"name": name, "startDate": s, "endDate": e, "users": user_iris}
        if leader is not None:
            lead = self.person_iri(leader)
            body["leader"] = lead
            if lead not in user_iris:
                user_iris.append(lead)
        return _rec(self.client.post("/api/3/shifts", data=body))

    def create_shift_series(
        self,
        name: str,
        *,
        start_time: str,
        hours: float,
        weekdays: list[str],
        weeks: int = 1,
        first_day: Any = None,
        tz: str = "UTC",
        users: list[Any] | None = None,
        leader: Any = None,
    ) -> list[BaseRecord]:
        """The shift generator: one shift per chosen weekday for ``weeks`` weeks.

        Mirrors the wizard's start time, duration, weekdays, timezone and number of weeks;
        each occurrence is a separate shift named ``"<name> <YYYY-MM-DD>"``. A shift that
        crosses midnight is fine (``start_time="22:00"``, ``hours=8``).

        Args:
            start_time: local ``HH:MM`` in ``tz``.
            weekdays: any of ``mon``..``sun``.
            first_day: first date to consider (default today in ``tz``).
            tz: IANA timezone name.

        Example::

            client.workload.create_shift_series("Night", start_time="22:00", hours=8,
                weekdays=["mon", "tue"], weeks=2, tz="America/New_York", users=["a@example.com"])
        """
        from zoneinfo import ZoneInfo

        days = []
        for w in weekdays:
            if w[:3].lower() not in _WEEKDAYS:
                raise ValueError(f"unknown weekday {w!r}")
            days.append(_WEEKDAYS[w[:3].lower()])
        if weeks < 1 or hours <= 0:
            raise ValueError("weeks must be >= 1 and hours > 0")
        zone = ZoneInfo(tz)
        hh, mm = (int(x) for x in start_time.split(":"))
        if first_day is None:
            day0 = datetime.now(zone).date()
        elif isinstance(first_day, datetime):
            day0 = first_day.date()
        else:
            day0 = datetime.fromisoformat(str(first_day)).date()
        created = []
        for offset in range(weeks * 7):
            day = day0 + timedelta(days=offset)
            if day.weekday() not in days:
                continue
            start = datetime(day.year, day.month, day.day, hh, mm, tzinfo=zone)
            created.append(
                self.create_shift(
                    f"{name} {day.isoformat()}", start, start + timedelta(hours=hours), users=users, leader=leader
                )
            )
        return created

    def list_shifts(self) -> list[BaseRecord]:
        """Every shift (raw records, without ``users``).

        Example::

            for s in client.workload.list_shifts():
                print(s["name"], s["startDate"], s["endDate"])
        """
        return _recs(extract_members(self.client.get("/api/3/shifts", params={"$limit": 2147483647})))

    def get_shift(self, shift: Any) -> BaseRecord:
        """One shift with ``users`` and ``leader``, by uuid, IRI or exact name.

        Example::

            shift = client.workload.get_shift("Day 2026-12-18")
            print(shift["users"], shift["leader"])
        """
        return _rec(self.client.get(f"/api/3/shifts/{self._uuid('shifts', shift)}", params={"$relationships": "true"}))

    def delete_shift(self, shift: Any) -> None:
        """Delete a shift by uuid, IRI or exact name.

        Example::

            client.workload.delete_shift("Day 2026-12-18")
        """
        self.client.delete(f"/api/3/shifts/{self._uuid('shifts', shift)}")

    def current_shifts(self, at: Any = None) -> list[BaseRecord]:
        """Shifts running at ``at`` (default now), each with ``users`` and ``leader``.

        Example::

            for s in client.workload.current_shifts():
                print(s["name"], s["users"])
        """
        t = to_epoch_seconds(at) if at is not None else time.time()
        return [self.get_shift(s["uuid"]) for s in self.list_shifts() if s["startDate"] <= t <= s["endDate"]]

    # --------------------------------------------------------------------- leave
    def create_leave(self, analyst: Any, start: Any, end: Any, *, note: str | None = None) -> BaseRecord:
        """Record leave for an analyst (``POST /api/3/leave_schedules``).

        An analyst on leave is skipped by round robin for the window.

        Example::

            client.workload.create_leave("b@example.com", "2026-12-24", "2026-12-26", note="holiday")
        """
        s, e = to_epoch_seconds(start), to_epoch_seconds(end)
        if e <= s:
            raise ValueError("leave must end after it starts")
        body: dict[str, Any] = {"analyst": self.person_iri(analyst), "fromDate": s, "toDate": e}
        if note is not None:
            body["additionalInformation"] = note
        return _rec(self.client.post("/api/3/leave_schedules", data=body))

    def list_leave(self, analyst: Any = None) -> list[BaseRecord]:
        """Leave records, optionally only one analyst's.

        Example::

            for leave in client.workload.list_leave("analyst@example.com"):
                print(leave["fromDate"], leave["toDate"])
        """
        rows = _recs(extract_members(self.client.get("/api/3/leave_schedules", params={"$limit": 2147483647})))
        if analyst is None:
            return rows
        iri = self.person_iri(analyst)
        return [r for r in rows if _iri(r.get("analyst")) == iri]

    def delete_leave(self, leave: Any) -> None:
        """Delete a leave record by uuid, IRI or record.

        Example::

            client.workload.delete_leave(leave_uuid)
        """
        self.client.delete(f"/api/3/leave_schedules/{self._uuid('leave_schedules', leave)}")

    def on_leave(self, analyst: Any, at: Any = None) -> bool:
        """Is ``analyst`` on leave at ``at`` (default now)?

        Example::

            if client.workload.on_leave("analyst@example.com"):
                print("skipped by round robin")
        """
        t = to_epoch_seconds(at) if at is not None else time.time()
        return any(r["fromDate"] <= t <= r["toDate"] for r in self.list_leave(analyst))

    def available_analysts(self, at: Any = None) -> list[str]:
        """People IRIs on a current shift and not on leave: who round robin can pick.

        Example::

            print(client.workload.available_analysts())
        """
        t = to_epoch_seconds(at) if at is not None else time.time()
        on_shift: list[str] = []
        for shift in self.current_shifts(t):
            for u in shift.get("users") or []:
                iri = _iri(u)
                if iri and iri not in on_shift:
                    on_shift.append(iri)
        leave = {_iri(r.get("analyst")) for r in self.list_leave() if r["fromDate"] <= t <= r["toDate"]}
        return [i for i in on_shift if i not in leave]

    def eligible_members(self, queue: Any, at: Any = None) -> list[str]:
        """People IRIs the queue could assign to now: members, minus anyone on leave, and
        (for a shift-based queue) only those on a current shift.

        Example::

            print(client.workload.eligible_members("Phishing"))
        """
        t = to_epoch_seconds(at) if at is not None else time.time()
        q = self.get_queue(queue)
        members = [_iri(m) for m in q.get("members") or []]
        on_leave = {_iri(r.get("analyst")) for r in self.list_leave() if r["fromDate"] <= t <= r["toDate"]}
        if (q.get("assignmentParameters") or {}).get("requireShift"):
            on_shift = set(self.available_analysts(t)) | on_leave
            members = [m for m in members if m in on_shift]
        return [m for m in members if m and m not in on_leave]

    # ------------------------------------------------------------------ handover
    def handover(
        self,
        from_shift: Any,
        to_shift: Any,
        *,
        module: str = "alerts",
        assign: str = "shift_lead",
        criteria: Any = None,
        created_since: Any = None,
        comment: str | None = None,
        assignee_field: str | None = None,
    ) -> HandoverResult:
        """Initiate a shift handover: move the outgoing shift's records to the incoming shift.

        The UI's Shift Management > Initiate Shift Handover has no server endpoint; it
        queries the records assigned to the outgoing shift's users, bulk-updates only the
        assignee, then saves one comment linked to every reassigned record. This does the
        same. Linked tasks, pending approvals, comments, attachments and indicators are not
        touched (see :meth:`reassign_approvals`).

        Args:
            from_shift, to_shift: shifts (uuid, IRI or name).
            module: ``alerts``, ``incidents`` or ``tasks``.
            assign: ``shift_lead`` (the incoming shift's leader), ``round_robin`` (the incoming
                users not on leave, in order) or ``nobody``.
            criteria: a :class:`~pyfsr.query.Query` that narrows the records, for example
                ``Query().nin("status.itemValue", ["Closed"])``.
            created_since: only records created after this date.
            comment: handover note written once, linked to all reassigned records.

        Returns:
            A :class:`~pyfsr.models.HandoverResult` (``reassigned`` uuid to assignee IRI, ``comment`` uuid).

        Example::

            client.workload.handover("Day", "Night", assign="round_robin",
                                     criteria=Query().nin("status.itemValue", ["Closed"]),
                                     comment="Handover: 3 criticals open, see notes.")
        """
        from ..query import Query

        if assign not in ("shift_lead", "round_robin", "nobody"):
            raise ValueError("assign must be 'shift_lead', 'round_robin' or 'nobody'")
        field = assignee_field or ASSIGNEE_FIELDS.get(module)
        if field is None:
            raise ValueError(f"no assignee field known for module {module!r}; pass assignee_field=")
        out_shift, in_shift = self.get_shift(from_shift), self.get_shift(to_shift)
        out_users = [_iri(u) for u in out_shift.get("users") or []]
        if not out_users:
            return HandoverResult()
        in_users = [_iri(u) for u in in_shift.get("users") or []]
        if assign == "shift_lead":
            if not in_shift.get("leader"):
                raise ValueError(f"shift {in_shift.get('name')!r} has no leader")
            pool: list[Any] = [_iri(in_shift["leader"])]
        elif assign == "round_robin":
            now = time.time()
            on_leave = {_iri(r.get("analyst")) for r in self.list_leave() if r["fromDate"] <= now <= r["toDate"]}
            pool = [u for u in in_users if u not in on_leave]
            if not pool:
                raise ValueError("nobody in the incoming shift is available (all on leave)")
        else:
            pool = [None]
        query = criteria if isinstance(criteria, Query) else Query()
        query.in_(field, out_users)
        if created_since is not None:
            query.gte("createDate", to_epoch_seconds(created_since))
        records = self.client.records(module)
        reassigned: dict[str, Any] = {}
        for i, rec in enumerate(
            list(records.iterate(query, raw=True))
        ):  # collect first: updates move rows out of the filter
            target = pool[i % len(pool)]
            records.update(rec["uuid"], {field: target}, raw=True)
            reassigned[rec["uuid"]] = target
        note = None
        if comment and reassigned:
            note = self.client.comments.create(comment, record=[f"/api/3/{module}/{u}" for u in reassigned])["uuid"]
        return HandoverResult(reassigned=reassigned, comment=note)

    # ----------------------------------------------------------------- approvals
    def list_approvals(self, *, assigned_to: Any = None, status: str | None = "Pending") -> list[BaseRecord]:
        """Approval records (the ``approvals`` module), by default only ``Pending`` ones.

        These rows mirror playbook Approval steps; answering one is
        :meth:`~pyfsr.api.manual_input.ManualInputAPI.approve` / ``reject``.

        Example::

            pending = client.workload.list_approvals(assigned_to="a@example.com")
        """
        rows = _recs(extract_members(self.client.get("/api/3/approvals", params={"$limit": 2147483647})))
        if status is not None:
            rows = [r for r in rows if _pick(r.get("status")) == status]
        if assigned_to is not None:
            iri = self.person_iri(assigned_to)
            rows = [r for r in rows if _iri(r.get("assignedTo")) == iri]
        return rows

    def reassign_approvals(self, from_user: Any, to_user: Any, *, status: str = "Pending") -> list[BaseRecord]:
        """Move one person's pending approvals to another (an approval follows the shift).

        Only person-assigned approvals move; team-assigned ones stay with the team.
        Returns the updated approval records.

        Example::

            client.workload.reassign_approvals("night@example.com", "day@example.com")
        """
        target = self.person_iri(to_user)
        moved = []
        for row in self.list_approvals(assigned_to=from_user, status=status):
            moved.append(_rec(self.client.put(f"/api/3/approvals/{row['uuid']}", data={"assignedTo": target})))
        return moved


def _rec(row: Any) -> BaseRecord:
    return BaseRecord.model_validate(row)


def _recs(rows: list[Any]) -> list[BaseRecord]:
    return [BaseRecord.model_validate(r) for r in rows]


def _new_uuid() -> str:
    import uuid

    return str(uuid.uuid4())


def _iri(value: Any) -> str | None:
    if isinstance(value, dict):
        return value.get("@id")
    return value if isinstance(value, str) else None


def _pick(value: Any) -> Any:
    return value.get("itemValue") if isinstance(value, dict) else value
