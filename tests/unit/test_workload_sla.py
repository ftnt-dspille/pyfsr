"""Unit tests for ``client.workload`` (queues, shifts, leave, handover, approvals) and ``client.sla``.

Payload shapes are the ones the 8.0.1 UI wizards save, read back from a live box.
"""

from types import SimpleNamespace

import pytest

from pyfsr.api.sla import SlaAPI
from pyfsr.api.workload import QueueRule, WorkloadAPI, to_epoch_seconds
from pyfsr.query import Query

A = "11111111-1111-4111-8111-111111111111"
B = "22222222-2222-4222-8222-222222222222"
C = "33333333-3333-4333-8333-333333333333"
PA, PB, PC = (f"/api/3/people/{u}" for u in (A, B, C))
CRIT = "/api/3/picklists/7efa2220-39bb-44e4-961f-ac368776e3b0"


class FakeRecords:
    def __init__(self, client, module):
        self.client, self.module = client, module

    def iterate(self, query, raw=True, **kw):
        self.client.calls.append(("ITER", self.module, query.to_body()))
        return iter(self.client.rows.get(self.module, []))

    def update(self, ref, data, raw=True, **kw):
        self.client.calls.append(("UPDATE", self.module, ref, data))
        return {"uuid": ref, **data}

    def list(self, raw=True, limit=None, **kw):
        return SimpleNamespace(members=self.client.rows.get(self.module, []))

    def get(self, ref, raw=True, **kw):
        return self.client.store[ref]


class FakeClient:
    def __init__(self):
        self.calls = []
        self.rows = {}
        self.store = {}
        self.gets = {}
        self.picklists = SimpleNamespace(
            for_field=lambda m, f: "Severity" if f == "severity" else None,
            resolve=lambda v, **k: CRIT if v == "Critical" else None,
        )
        self.users = SimpleNamespace(
            find_by_email=lambda e: SimpleNamespace(uuid=A) if e == "a@example.com" else None,
            lookup=lambda login: SimpleNamespace(person_uuid=B),
        )
        self.teams = SimpleNamespace(_resolve_team_uuid=lambda t: "44444444-4444-4444-8444-444444444444")
        self.comments = SimpleNamespace(create=self._comment)
        self.content_hub = SimpleNamespace(find_installed_pack=lambda n: object())

    def _comment(self, content, record=None, **kw):
        self.calls.append(("COMMENT", content, record))
        return {"uuid": "cmt"}

    def records(self, module):
        return FakeRecords(self, module)

    def get(self, url, params=None, **kw):
        self.calls.append(("GET", url, params))
        base = url.split("?")[0]
        return self.gets.get(base, {"hydra:member": []})

    def post(self, url, data=None, **kw):
        self.calls.append(("POST", url, data))
        return {"uuid": "new", **(data or {})}

    def put(self, url, data=None, **kw):
        self.calls.append(("PUT", url, data))
        return {"uuid": url.rsplit("/", 1)[-1], **(data or {})}

    def delete(self, url, **kw):
        self.calls.append(("DELETE", url))


def _w():
    c = FakeClient()
    return WorkloadAPI(c), c


def _last(c, method):
    return [x for x in c.calls if x[0] == method][-1]


# ----------------------------------------------------------------------- people


def test_person_iri_forms():
    w, _ = _w()
    assert w.person_iri(PA) == PA
    assert w.person_iri(A) == PA
    assert w.person_iri("a@example.com") == PA
    assert w.person_iri("login-b") == PB
    with pytest.raises(LookupError):
        w.person_iri("nobody@example.com")


# ----------------------------------------------------------------------- queues


def test_create_queue_payload():
    w, c = _w()
    rule = QueueRule("alerts", priority="high", name="r").eq("severity", "Critical").like("source", "src%")
    w.create_queue(
        "Q",
        [rule],
        members=[B],
        leader="a@example.com",
        shift_based=True,
        fallback="shift_lead",
        owner_teams=["SOC"],
        update_record_ownership=True,
    )
    _, url, body = _last(c, "POST")
    assert url == "/api/3/fsr_queues"
    assert body["assignmentMethod"] == "round_robin"
    assert body["assignmentParameters"] == {
        "secondaryOption": "shift_lead",
        "requireShift": True,
        "updateRecordOwnership": True,
    }
    assert body["members"] == [PB, PA]  # the leader joins the members
    assert body["leader"] == PA
    assert body["owners"] == ["/api/3/teams/44444444-4444-4444-8444-444444444444"]
    assert body["recordTypes"] == ["alerts"] and body["active"] is True and body["draft"] is False
    r = body["recordTypeRules"][0]
    assert r["priority"] == 20 and r["eventType"] == "create" and r["_uuid"]
    f = r["condition"]["filters"]
    assert f[0] == {"field": "severity", "value": CRIT, "operator": "eq", "type": "object"}
    assert f[1] == {"field": "source", "value": "src%", "operator": "like"}


def test_create_queue_refuses_a_method_the_box_would_silently_ignore():
    w, _ = _w()
    with pytest.raises(ValueError, match="method"):
        w.create_queue("Q", [QueueRule("alerts")], method="roundRobin")
    with pytest.raises(ValueError, match="fallback"):
        w.create_queue("Q", [QueueRule("alerts")], fallback="x")
    with pytest.raises(ValueError, match="rule"):
        w.create_queue("Q", [])


def test_queue_rule_validation():
    with pytest.raises(ValueError):
        QueueRule("alerts", event="delete")
    with pytest.raises(ValueError):
        QueueRule("alerts", priority="urgent")
    assert QueueRule("alerts", priority="very_high").priority == 10


def test_get_update_delete_queue_by_name():
    w, c = _w()
    c.gets["/api/3/fsr_queues"] = {"hydra:member": [{"uuid": A, "name": "Q"}]}
    w.update_queue("Q", members=["a@example.com"], leader=B)
    _, url, body = _last(c, "PUT")
    assert url == f"/api/3/fsr_queues/{A}" and body == {"members": [PA], "leader": PB}
    w.set_queue_active("Q", False)
    assert _last(c, "PUT")[2] == {"active": False, "draft": False}
    w.delete_queue("Q")
    assert _last(c, "DELETE")[1] == f"/api/3/fsr_queues/{A}"


def test_duplicate_queue_name_is_refused():
    w, c = _w()
    c.gets["/api/3/fsr_queues"] = {"hydra:member": [{"uuid": A, "name": "Q"}, {"uuid": B, "name": "Q"}]}
    with pytest.raises(ValueError, match="2 fsr_queues"):
        w.get_queue("Q")


# ----------------------------------------------------------------------- shifts


def test_create_shift_and_validation():
    w, c = _w()
    w.create_shift("S", 1000, 2000, users=[B], leader=A)
    body = _last(c, "POST")[2]
    assert body == {"name": "S", "startDate": 1000.0, "endDate": 2000.0, "users": [PB, PA], "leader": PA}
    with pytest.raises(ValueError, match="end after"):
        w.create_shift("S", 2000, 1000)


def test_shift_series_weekdays_and_overnight():
    w, c = _w()
    made = w.create_shift_series(
        "N", start_time="22:00", hours=8, weekdays=["mon", "Fri"], weeks=2, first_day="2026-12-14", tz="UTC", users=[A]
    )
    assert [m["name"] for m in made] == ["N 2026-12-14", "N 2026-12-18", "N 2026-12-21", "N 2026-12-25"]
    first = made[0]
    assert first["endDate"] - first["startDate"] == 8 * 3600
    with pytest.raises(ValueError, match="weekday"):
        w.create_shift_series("N", start_time="22:00", hours=8, weekdays=["xyz"])


def test_current_shifts_and_available_analysts():
    w, c = _w()
    c.gets["/api/3/shifts"] = {
        "hydra:member": [
            {"uuid": A, "name": "now", "startDate": 100, "endDate": 200},
            {"uuid": B, "name": "later", "startDate": 300, "endDate": 400},
        ]
    }
    c.gets[f"/api/3/shifts/{A}"] = {"name": "now", "users": [PA, PB], "leader": PA}
    c.gets["/api/3/leave_schedules"] = {"hydra:member": [{"analyst": PB, "fromDate": 100, "toDate": 150}]}
    assert [s["name"] for s in w.current_shifts(120)] == ["now"]
    assert w.available_analysts(120) == [PA]
    assert w.available_analysts(180) == [PA, PB]
    assert w.on_leave(PB, 120) is True and w.on_leave(PB, 180) is False


# ------------------------------------------------------------------------ leave


def test_create_leave_and_filter():
    w, c = _w()
    w.create_leave("a@example.com", "2026-12-24T00:00:00+00:00", "2026-12-26T00:00:00+00:00", note="holiday")
    body = _last(c, "POST")[2]
    assert body["analyst"] == PA and body["additionalInformation"] == "holiday"
    assert body["toDate"] - body["fromDate"] == 2 * 86400
    with pytest.raises(ValueError):
        w.create_leave(A, 10, 5)
    c.gets["/api/3/leave_schedules"] = {"hydra:member": [{"analyst": {"@id": PA}}, {"analyst": PB}]}
    assert len(w.list_leave(A)) == 1


# ------------------------------------------------------------------- eligibility


def test_eligible_members_drops_leave_and_off_shift():
    w, c = _w()
    q = {"uuid": A, "name": "Q", "members": [PA, PB, PC], "assignmentParameters": {"requireShift": True}}
    c.gets["/api/3/fsr_queues"] = {"hydra:member": [q]}
    c.gets[f"/api/3/fsr_queues/{A}"] = q
    c.gets["/api/3/shifts"] = {"hydra:member": [{"uuid": B, "name": "s", "startDate": 0, "endDate": 10**10}]}
    c.gets[f"/api/3/shifts/{B}"] = {"users": [PA, PB]}
    c.gets["/api/3/leave_schedules"] = {"hydra:member": [{"analyst": PB, "fromDate": 0, "toDate": 10**10}]}
    assert w.eligible_members("Q", at=5) == [PA]


# ----------------------------------------------------------------------- handover


def _handover_setup(c):
    c.gets["/api/3/shifts"] = {"hydra:member": [{"uuid": A, "name": "Day"}, {"uuid": B, "name": "Night"}]}
    c.gets[f"/api/3/shifts/{A}"] = {"name": "Day", "users": [PA], "leader": PA}
    c.gets[f"/api/3/shifts/{B}"] = {"name": "Night", "users": [PB, PC], "leader": PC}
    c.rows["alerts"] = [{"uuid": f"u{i}"} for i in range(3)]


def test_handover_shift_lead_updates_assignee_and_writes_one_comment():
    w, c = _w()
    _handover_setup(c)
    out = w.handover("Day", "Night", criteria=Query().nin("status.itemValue", ["Closed"]), comment="note")
    assert out.reassigned == {"u0": PC, "u1": PC, "u2": PC} and out.comment == "cmt"
    updates = [x for x in c.calls if x[0] == "UPDATE"]
    assert all(u[3] == {"assignedTo": PC} for u in updates)
    comment = _last(c, "COMMENT")
    assert comment[1] == "note" and comment[2] == ["/api/3/alerts/u0", "/api/3/alerts/u1", "/api/3/alerts/u2"]
    filters = [x for x in c.calls if x[0] == "ITER"][0][2]
    assert "assignedTo" in str(filters) and "Closed" in str(filters)


def test_handover_round_robin_skips_leave_and_nobody_clears():
    w, c = _w()
    _handover_setup(c)
    c.gets["/api/3/leave_schedules"] = {"hydra:member": [{"analyst": PB, "fromDate": 0, "toDate": 10**11}]}
    out = w.handover("Day", "Night", assign="round_robin")
    assert set(out.reassigned.values()) == {PC}
    out = w.handover("Day", "Night", assign="nobody")
    assert set(out.reassigned.values()) == {None}
    with pytest.raises(ValueError, match="assign"):
        w.handover("Day", "Night", assign="random")
    with pytest.raises(ValueError, match="assignee field"):
        w.handover("Day", "Night", module="unknown_mod")


def test_handover_tasks_use_their_own_assignee_field():
    w, c = _w()
    _handover_setup(c)
    c.rows["tasks"] = [{"uuid": "t1"}]
    w.handover("Day", "Night", module="tasks")
    assert _last(c, "UPDATE")[3] == {"assignedToPerson": PC}


def test_handover_incidents_use_the_incident_lead_field():
    w, c = _w()
    _handover_setup(c)
    c.rows["incidents"] = [{"uuid": "i1"}]
    w.handover("Day", "Night", module="incidents")
    assert _last(c, "UPDATE")[3] == {"incidentLead": PC}
    filters = [x for x in c.calls if x[0] == "ITER"][0][2]
    assert "incidentLead" in str(filters) and "assignedTo" not in str(filters)


# --------------------------------------------------------------------- approvals


def test_list_and_reassign_approvals():
    w, c = _w()
    c.gets["/api/3/approvals"] = {
        "hydra:member": [
            {"uuid": "x1", "status": "Pending", "assignedTo": PA},
            {"uuid": "x2", "status": "Approved", "assignedTo": PA},
            {"uuid": "x3", "status": {"itemValue": "Pending"}, "assignedTo": {"@id": PB}},
        ]
    }
    assert [r["uuid"] for r in w.list_approvals(assigned_to=A)] == ["x1"]
    assert len(w.list_approvals(status=None)) == 3
    moved = w.reassign_approvals(A, B)
    assert [m["uuid"] for m in moved] == ["x1"]
    assert _last(c, "PUT")[1:] == ("/api/3/approvals/x1", {"assignedTo": PB})


def test_to_epoch_seconds_forms():
    assert to_epoch_seconds(1797580800) == 1797580800.0
    assert to_epoch_seconds(1797580800000) == 1797580800.0
    assert to_epoch_seconds("2026-12-18T08:00:00+00:00") == 1797580800.0
    with pytest.raises(ValueError):
        to_epoch_seconds(True)


# --------------------------------------------------------------------------- SLA


def _sla():
    c = FakeClient()
    row = {
        "uuid": A,
        "incSeverity": {"itemValue": "High"},
        "alertAckTime": "20",
        "alertResTime": "30",
        "ackSlaTime": "25",
        "resTime": "35",
        "alertAckTrackedOn": {"itemValue": "Investigating"},
    }
    c.rows["sla_template"] = [row]
    c.store[A] = dict(row)
    return SlaAPI(c), c


def test_template_read_and_minutes():
    s, _ = _sla()
    assert s.get_template("High")["uuid"] == A
    assert s.minutes("High") == (20, 30)
    assert s.minutes("High", module="incidents") == (25, 35)
    assert s.due_dates("High", created=1000) == (1000 + 1200, 1000 + 1800)
    with pytest.raises(ValueError, match="severity"):
        s.get_template("Urgent")


def test_set_template_writes_only_given_values_and_verifies():
    s, c = _sla()
    c.store[A]["alertAckTime"] = "15"
    out = s.set_template("High", ack_minutes=15)
    assert [x for x in c.calls if x[0] == "UPDATE"][-1][3] == {"alertAckTime": "15"}
    assert out["alertAckTime"] == "15"
    # the box ignoring a later change (8.0.1 custom-field quirk) is reported
    c.store[A]["alertAckTime"] = "15"
    with pytest.raises(ValueError, match="did not keep"):
        s.set_template("High", ack_minutes=99)


def test_set_template_custom_module_field_names():
    s, c = _sla()
    c.store[A]["tickets_ackTime"] = "7"
    s.set_template("High", module="tickets", ack_minutes=7)
    assert [x for x in c.calls if x[0] == "UPDATE"][-1][3] == {"tickets_ackTime": "7"}


def test_breached_filters_server_side_with_an_iso_date():
    s, c = _sla()
    c.rows["alerts"] = [{"uuid": "late"}]
    assert [r.uuid for r in s.breached("alerts", "resp")] == ["late"]
    body = str([x for x in c.calls if x[0] == "ITER"][0][2])
    assert "respSlaStatus.itemValue" in body and "respDueDate" in body and "T" in body
    s.breached("incidents", "resp")
    assert "resDueBy" in str([x for x in c.calls if x[0] == "ITER"][-1][2])
    s.breached("tickets", "ack")
    assert "slaAckDueDate" in str([x for x in c.calls if x[0] == "ITER"][-1][2])


def test_require_pack():
    s, c = _sla()
    c.content_hub = SimpleNamespace(find_installed_pack=lambda n: None)
    with pytest.raises(RuntimeError, match="not installed"):
        s.list_templates()
