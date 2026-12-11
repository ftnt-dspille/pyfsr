"""Who started a playbook run: the pure classifier and the batched client lookup.

All data is synthetic (placeholder uuids, example names). The branches follow the
run-row evidence documented on :func:`pyfsr.run_origin.classify_run_origin`.
"""

from __future__ import annotations

import re
from typing import Any

from pyfsr.api.playbooks import TRIGGER_TYPE_NAMES, PlaybooksAPI
from pyfsr.run_origin import RUN_AFTER_TICK_SECONDS, classify_run_origin

PERSON = "/api/3/people/11111111-1111-4111-8111-111111111111"
APPLIANCE = "/api/3/appliances/22222222-2222-4222-8222-222222222222"
WF_UUID = "33333333-3333-4333-8333-333333333333"
WF_IRI = f"/api/3/workflows/{WF_UUID}"
PARENT_IRI = "/api/wf/api/workflows/901/"
POST_CREATE = TRIGGER_TYPE_NAMES["on_create"]
MANUAL = TRIGGER_TYPE_NAMES["manual"]


def _run(**overrides: Any) -> dict[str, Any]:
    row = {
        "@id": "/api/wf/api/workflows/1001/",
        "name": "Example Playbook",
        "user": "",
        "parent_wf": None,
        "template_iri": WF_IRI,
        "created": "2026-12-10T14:30:00.412345Z",
    }
    row.update(overrides)
    return row


def _schedule(**overrides: Any) -> dict[str, Any]:
    task = {
        "name": "example-sync",
        "enabled": True,
        "task": "workflow.tasks.periodic_task",
        "kwargs": {"wf_iri": WF_IRI},
        "crontab": {
            "minute": "30",
            "hour": "9",
            "day_of_month": "*",
            "month_of_year": "*",
            "day_of_week": "*",
            "timezone": "America/Toronto",
        },
    }
    task.update(overrides)
    return task


# -- branch 1: a person started it --------------------------------------------------
def test_person_user_is_a_person_run():
    origin = classify_run_origin(_run(user=PERSON), trigger_step_type=MANUAL)
    assert origin.kind == "person"
    assert origin.person_iri == PERSON
    assert origin.trigger_step == MANUAL


def test_person_beats_a_schedule_match():
    origin = classify_run_origin(_run(user=PERSON), schedules=[_schedule()])
    assert origin.kind == "person"
    assert origin.schedule_name is None


# -- branch 2: the appliance triggered it (record create/update) ---------------------
def test_appliance_user_is_a_system_trigger():
    origin = classify_run_origin(_run(user=APPLIANCE), trigger_step_type=POST_CREATE)
    assert origin.kind == "system_trigger"
    assert origin.trigger_step == POST_CREATE
    assert origin.person_iri is None


# -- branch 3: called by another playbook -------------------------------------------
def test_empty_user_with_parent_is_called_and_carries_parent_pk():
    origin = classify_run_origin(_run(parent_wf=PARENT_IRI), schedules=[_schedule()])
    assert origin.kind == "called"
    assert origin.parent_pk == "901"
    assert origin.schedule_name is None  # a child is never attributed to the schedule


# -- branch 4: scheduler ------------------------------------------------------------
def test_run_created_just_after_an_enabled_schedules_tick_is_a_schedule():
    # 09:30 America/Toronto in December (UTC-5) is 14:30 UTC.
    origin = classify_run_origin(_run(), schedules=[_schedule()])
    assert origin.kind == "schedule"
    assert origin.schedule_name == "example-sync"
    assert origin.schedule_tick == "2026-12-10T14:30:00+00:00"


def test_tick_window_is_inclusive_of_the_run_lag_and_no_further():
    edge = f"2026-12-10T14:30:{RUN_AFTER_TICK_SECONDS:02d}Z"
    assert classify_run_origin(_run(created=edge), schedules=[_schedule()]).kind == "schedule"
    late = "2026-12-10T14:30:11Z"
    assert classify_run_origin(_run(created=late), schedules=[_schedule()]).kind == "system"


def test_run_before_its_tick_is_not_a_schedule():
    assert classify_run_origin(_run(created="2026-12-10T14:29:59Z"), schedules=[_schedule()]).kind == "system"


def test_run_off_the_cron_minute_is_not_a_schedule():
    # 14:31 UTC is 09:31 local: the cron says 09:30.
    assert classify_run_origin(_run(created="2026-12-10T14:31:00.2Z"), schedules=[_schedule()]).kind == "system"


def test_disabled_schedule_does_not_claim_the_run():
    assert classify_run_origin(_run(), schedules=[_schedule(enabled=False)]).kind == "system"


def test_schedule_for_another_workflow_does_not_claim_the_run():
    other = _schedule(kwargs={"wf_iri": "/api/3/workflows/44444444-4444-4444-8444-444444444444"})
    assert classify_run_origin(_run(), schedules=[other]).kind == "system"


def test_schedule_without_timezone_is_read_as_utc():
    task = _schedule(
        crontab={"minute": "30", "hour": "14", "day_of_month": "*", "month_of_year": "*", "day_of_week": "*"}
    )
    origin = classify_run_origin(_run(), schedules=[task])
    assert origin.kind == "schedule"
    assert origin.schedule_tick == "2026-12-10T14:30:00+00:00"


def test_unreadable_created_is_not_evidence_for_a_schedule():
    assert classify_run_origin(_run(created="not-a-time"), schedules=[_schedule()]).kind == "system"


# -- approval-resumed runs: empty user, no parent, no tick -----------------------
def test_record_trigger_without_a_tick_is_a_system_trigger_not_a_schedule():
    origin = classify_run_origin(_run(created="2026-12-10T10:00:00Z"), trigger_step_type=POST_CREATE)
    assert origin.kind == "system_trigger"
    assert origin.trigger_step == POST_CREATE


def test_record_trigger_inside_a_schedule_tick_is_still_a_schedule():
    origin = classify_run_origin(_run(), trigger_step_type=POST_CREATE, schedules=[_schedule()])
    assert origin.kind == "schedule"


def test_manual_trigger_with_no_user_and_no_tick_is_system():
    origin = classify_run_origin(_run(created="2026-12-10T10:00:00Z"), trigger_step_type=MANUAL)
    assert origin.kind == "system"


# -- fallback -------------------------------------------------------------------------
def test_unknown_user_shape_is_system():
    assert classify_run_origin(_run(user="/api/3/teams/x")).kind == "system"
    assert classify_run_origin(_run(user=None, created=None)).kind == "system"


def test_accepts_a_run_summary_like_mapping_and_model_schedules():
    from pyfsr.models import ScheduledTask

    task = ScheduledTask.model_validate(_schedule()).model_dump(by_alias=True)
    assert classify_run_origin(_run(), schedules=[task]).kind == "schedule"


# -- client: batched, one fetch per distinct lookup ---------------------------------
class _FakeClient:
    """Serves synthetic run rows, one workflow definition, one schedule list and people."""

    def __init__(self, *, runs: dict[str, dict[str, Any]], schedules=(), people=None):
        self.runs = runs
        self.schedules = list(schedules)
        self.people = people or {}
        self.calls: list[str] = []

    def get(self, endpoint, params=None, **kw):
        self.calls.append(endpoint)
        if endpoint.startswith("/api/wf/api/scheduled/"):
            return {"hydra:member": self.schedules}
        m = re.match(r"/api/wf/api/(?:historical-)?workflows/(\d+)/", endpoint)
        if m:
            row = self.runs.get(m.group(1))
            if row is None:
                raise LookupError("404")
            return row
        m = re.match(rf"/api/3/workflows/({WF_UUID})", endpoint)
        if m:
            return {
                "uuid": WF_UUID,
                "name": "Example Playbook",
                "steps": [
                    {"name": "Start", "stepType": {"name": POST_CREATE}, "arguments": {}},
                    {"name": "Done", "stepType": {"name": "Set Variable"}, "arguments": {}},
                ],
            }
        if endpoint.startswith("/api/3/people/"):
            if endpoint in self.people:
                return self.people[endpoint]
            raise LookupError("404")
        raise AssertionError(f"unexpected GET {endpoint}")

    def count(self, prefix: str) -> int:
        return sum(1 for c in self.calls if c.startswith(prefix))


def test_run_origin_by_pk_fetches_the_row_trigger_and_person_name():
    client = _FakeClient(
        runs={"1001": _run(user=PERSON)},
        people={PERSON: {"@id": PERSON, "firstname": "Pat", "lastname": "Example"}},
    )
    origin = PlaybooksAPI(client).run_origin("1001")
    assert origin.kind == "person"
    assert origin.person_name == "Pat Example"
    assert origin.trigger_step == POST_CREATE


def test_batch_fetches_schedules_once_and_each_distinct_lookup_once():
    runs = {
        "1001": _run(user=PERSON),
        "1002": _run(user=PERSON),
        "1003": _run(user=APPLIANCE),
        "1004": _run(parent_wf=PARENT_IRI),
        "1005": _run(),  # scheduled tick
        "1006": _run(created="2026-12-10T14:30:03Z"),  # same tick, second run
        "1007": _run(created="2026-12-10T09:00:00Z"),  # no tick: a record-trigger playbook, so approval-resumed
    }
    client = _FakeClient(
        runs=runs,
        schedules=[_schedule()],
        people={PERSON: {"@id": PERSON, "firstname": "Pat", "lastname": "Example"}},
    )
    origins = PlaybooksAPI(client).run_origins([{"pk": pk, **row} for pk, row in runs.items()])
    kinds = [o.kind for o in origins]
    assert kinds == ["person", "person", "system_trigger", "called", "schedule", "schedule", "system_trigger"]
    assert origins[0].person_name == "Pat Example"
    assert origins[1].person_name == "Pat Example"
    assert client.count("/api/wf/api/scheduled/") == 1
    assert client.count(f"/api/3/workflows/{WF_UUID}") == 1
    assert client.count(f"/api/3/people/{PERSON.rsplit('/', 1)[-1]}") == 1


def test_batch_skips_schedule_fetch_when_no_run_needs_it():
    client = _FakeClient(runs={"1001": _run(user=APPLIANCE)})
    PlaybooksAPI(client).run_origins([_run(user=APPLIANCE)])
    assert client.count("/api/wf/api/scheduled/") == 0


def test_a_missing_person_leaves_the_name_empty_without_failing():
    client = _FakeClient(runs={})
    origin = PlaybooksAPI(client).run_origin(_run(user=PERSON))
    assert origin.kind == "person"
    assert origin.person_name is None


# -- live list rows omit user/template_iri: read the run in full --------------------
def test_live_list_row_without_user_is_read_in_full_once():
    # The live run table's list omits user and template_iri (only the per-run GET has them).
    list_row = {
        "@id": "/api/wf/api/workflows/1001/",
        "name": "Example Playbook",
        "status": "finished",
        "created": "2026-12-10T14:30:00.412345Z",
        "parent_wf": None,
    }
    client = _FakeClient(
        runs={"1001": _run(user=PERSON)},
        people={PERSON: {"@id": PERSON, "firstname": "Pat", "lastname": "Example"}},
    )
    origin = PlaybooksAPI(client).run_origins([list_row])[0]
    assert origin.kind == "person"
    assert origin.person_name == "Pat Example"
    assert client.count("/api/wf/api/workflows/1001/") == 1


def test_complete_rows_are_not_read_again():
    client = _FakeClient(runs={})
    PlaybooksAPI(client).run_origins([_run(user=APPLIANCE)])
    assert not any(c.startswith("/api/wf/api/") for c in client.calls)
