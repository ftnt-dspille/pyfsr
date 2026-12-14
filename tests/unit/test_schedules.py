"""Unit tests for SchedulesAPI (list/toggle/create/trigger) + the scheduling tools."""

import pytest

from pyfsr.api.schedules import SchedulesAPI, _parse_cron, _utc_offset
from pyfsr.models import ScheduledTask

_ENDPOINT = "/api/wf/api/scheduled/"
_TRIGGER_NOW = "/api/wf/api/scheduled/trigger-now/"


# -- recorder (mirrors test_playbooks._Rec: records METHOD/endpoint/data/params) --
class _Rec:
    def __init__(self, *, get_response=None, post_response=None):
        self.calls = []
        self._get = get_response if get_response is not None else {"hydra:member": []}
        self._post = post_response if post_response is not None else {}

    def get(self, endpoint, params=None, **kw):
        self.calls.append(("GET", endpoint, None, params))
        return self._get

    def post(self, endpoint, data=None, params=None, **kw):
        self.calls.append(("POST", endpoint, data, params))
        return self._post

    def delete(self, endpoint, params=None, **kw):
        self.calls.append(("DELETE", endpoint, None, params))
        return None

    def put(self, endpoint, data=None, params=None, **kw):
        self.calls.append(("PUT", endpoint, data, params))
        return self._post


# -- _parse_cron / _utc_offset -------------------------------------------------
def test_parse_cron_splits_5_fields_into_crontab_map():
    assert _parse_cron("7 2 * * *") == {
        "minute": "7",
        "hour": "2",
        "day_of_month": "*",
        "month_of_year": "*",
        "day_of_week": "*",
    }


@pytest.mark.parametrize("cron", ["7 2 *", "7 2 * * * *", "", "7 2", "1 2 3 4 5 6 7"])
def test_parse_cron_rejects_non_5_field_expressions(cron):
    with pytest.raises(ValueError, match="5 fields"):
        _parse_cron(cron)


def test_utc_offset_for_utc_is_zero():
    assert _utc_offset("UTC") == "UTC+00:00"


def test_utc_offset_returns_none_for_unknown_timezone():
    assert _utc_offset("Not/A/Real_Tz") is None


# -- create() body construction -------------------------------------------------
def _create(cron="7 2 * * *", **kw):
    rec = _Rec(post_response={"id": "fernet-new", "name": "nightly-recon", "enabled": True})
    out = SchedulesAPI(rec).create("nightly-recon", "/api/3/workflows/abc", cron, **kw)
    assert out["id"] == "fernet-new"
    assert out["name"] == "nightly-recon"
    assert out["enabled"] is True
    assert len(rec.calls) == 1
    return rec.calls[0]


def test_create_builds_periodic_task_body():
    method, endpoint, body, params = _create()
    assert method == "POST"
    assert endpoint == _ENDPOINT
    assert params == {"format": "json"}
    assert body == {
        "name": "nightly-recon",
        "crontab": {
            "minute": "7",
            "hour": "2",
            "day_of_month": "*",
            "month_of_year": "*",
            "day_of_week": "*",
            "timezone": "UTC",
        },
        "kwargs": {
            "exit_if_running": True,
            "wf_iri": "/api/3/workflows/abc",
            "timezone": "UTC",
            "utcOffset": "UTC+00:00",
        },
        "expires": None,
        "start_time": None,
        "enabled": True,
    }


def test_create_weekly_cron_maps_day_of_week():
    _, _, body, _ = _create(cron="0 0 * * 1")  # midnight Mondays
    assert body["crontab"]["day_of_week"] == "1"
    assert body["crontab"]["minute"] == "0"
    assert body["crontab"]["hour"] == "0"


def test_create_passes_through_enabled_and_exit_if_running():
    _, _, body, _ = _create(enabled=False, exit_if_running=False)
    assert body["enabled"] is False
    assert body["kwargs"]["exit_if_running"] is False


def test_create_omits_create_user_and_priority_by_default():
    _, _, body, _ = _create()
    assert "createUser" not in body["kwargs"]
    assert "priority" not in body["kwargs"]


# -- typed (Pydantic ScheduledTask) return values -------------------------------

_TASK = {
    "id": "fernet-token-1",
    "name": "Purge System Notifications",
    "crontab": {"id": 1, "minute": "0", "hour": "0", "day_of_month": "*", "month_of_year": "*", "day_of_week": "*"},
    "task": "workflow.tasks.purge_system_notifications",
    "enabled": True,
    "total_run_count": 14,
}


def test_create_returns_typed_scheduled_task_by_default():
    rec = _Rec(post_response=_TASK)
    out = SchedulesAPI(rec).create("Purge System Notifications", "/api/3/workflows/abc", "0 0 * * *")
    assert isinstance(out, ScheduledTask)
    assert out.name == "Purge System Notifications"
    assert out.crontab.hour == "0"
    assert out["task"] == "workflow.tasks.purge_system_notifications"  # dict-compat still works


def test_list_and_get_return_typed_scheduled_tasks():
    rec = _Rec(get_response={"hydra:member": [_TASK]})
    tasks = SchedulesAPI(rec).list()
    assert len(tasks) == 1
    assert isinstance(tasks[0], ScheduledTask)

    task = SchedulesAPI(rec).get("Purge System Notifications")
    assert isinstance(task, ScheduledTask)
    assert task.enabled is True


def test_list_and_get_are_dict_compatible():
    rec = _Rec(get_response={"hydra:member": [_TASK]})
    assert SchedulesAPI(rec).list()[0]["name"] == _TASK["name"]
    assert SchedulesAPI(rec).get("Purge System Notifications")["name"] == _TASK["name"]


def test_create_includes_create_user_and_priority_when_given():
    _, _, body, _ = _create(
        create_user="/api/3/people/3451141c-bac6-467c-8d72-85e0fab569ce",
        priority={"itemValue": "High", "@type": "Picklist"},
    )
    assert body["kwargs"]["createUser"] == "/api/3/people/3451141c-bac6-467c-8d72-85e0fab569ce"
    assert body["kwargs"]["priority"] == {"itemValue": "High", "@type": "Picklist"}


def test_create_bad_cron_raises_before_post():
    rec = _Rec()
    with pytest.raises(ValueError, match="5 fields"):
        SchedulesAPI(rec).create("x", "/api/3/workflows/abc", "7 2 *")
    assert rec.calls == []  # no request sent


# -- trigger_now() -------------------------------------------------------------
def test_trigger_now_by_name_resolves_id_then_posts():
    rec = _Rec(
        get_response={"hydra:member": [{"name": "nightly-recon", "id": "fernet-abc"}]},
        post_response={"message": "The associated workflow is successfully triggered"},
    )
    out = SchedulesAPI(rec).trigger_now(name="nightly-recon")
    assert out["message"] == "The associated workflow is successfully triggered"
    # GET (list to resolve name->id), then POST trigger-now with the id.
    assert rec.calls[0][0] == "GET"
    assert rec.calls[1] == ("POST", _TRIGGER_NOW, {"id": "fernet-abc"}, {"format": "json"})


def test_trigger_now_by_task_id_skips_lookup():
    rec = _Rec(post_response={"message": "triggered"})
    SchedulesAPI(rec).trigger_now(task_id="fernet-direct")
    assert len(rec.calls) == 1
    assert rec.calls[0] == ("POST", _TRIGGER_NOW, {"id": "fernet-direct"}, {"format": "json"})


def test_trigger_now_requires_name_or_task_id():
    with pytest.raises(ValueError, match="name or task_id"):
        SchedulesAPI(_Rec()).trigger_now()


def test_trigger_now_unknown_name_raises():
    rec = _Rec(get_response={"hydra:member": []})
    with pytest.raises(ValueError, match="No scheduled task named"):
        SchedulesAPI(rec).trigger_now(name="nope")


# -- delete() -----------------------------------------------------------------
def test_delete_resolves_name_to_fresh_id_then_deletes():
    rec = _Rec(get_response={"hydra:member": [{"name": "nightly-recon", "id": "fernet-abc"}]})
    out = SchedulesAPI(rec).delete("nightly-recon")
    assert out is None
    # GET (resolve name->id), then DELETE the resolved id.
    assert rec.calls[0][0] == "GET"
    assert rec.calls[1] == ("DELETE", f"{_ENDPOINT}fernet-abc/", None, {"format": "json"})


def test_delete_unknown_name_raises_before_any_delete():
    rec = _Rec(get_response={"hydra:member": []})
    with pytest.raises(ValueError, match="No scheduled task named"):
        SchedulesAPI(rec).delete("nope")
    assert [c for c in rec.calls if c[0] == "DELETE"] == []  # no DELETE sent


# -- tools (dispatch) ----------------------------------------------------------
class _FakePlaybooks:
    def __init__(self, iri=None):
        self._iri = iri

    def resolve_iri(self, playbook):
        return self._iri


class _FakeSchedules:
    def __init__(self):
        self.create_calls = []
        self.trigger_calls = []
        self.delete_calls = []

    def create(self, name, workflow_iri, cron, **kw):
        self.create_calls.append((name, workflow_iri, cron, kw))
        return {"id": "fernet-new", "name": name, "enabled": kw.get("enabled", True)}

    def trigger_now(self, *, name=None, task_id=None):
        self.trigger_calls.append((name, task_id))
        return {"message": "The associated workflow is successfully triggered"}

    def delete(self, name):
        self.delete_calls.append(name)
        return None


class _FakeClient:
    def __init__(self, iri="/api/3/workflows/pb-uuid"):
        self.playbooks = _FakePlaybooks(iri)
        self.schedules = _FakeSchedules()


# -- audit ----------------------------------------------------------------------
class _AuditClient:
    """Routes GETs by path: schedule list, workflow lookup, run tables."""

    def __init__(self, *, sched_row, wf=None, live_runs=None, hist_runs=None):
        self._sched = {"hydra:member": [sched_row]}
        self._wf = wf
        self._live = {"hydra:member": live_runs or []}
        self._hist = {"hydra:member": hist_runs or []}
        self.calls = []

    def get(self, endpoint, params=None, **kw):
        self.calls.append(("GET", endpoint, params))
        if endpoint.startswith("/api/wf/api/scheduled"):
            return self._sched
        if endpoint.startswith("/api/3/workflows/"):
            if self._wf is None:
                raise RuntimeError("404")
            return self._wf
        if endpoint.startswith("/api/wf/api/historical-workflows/"):
            return self._hist
        if endpoint.startswith("/api/wf/api/workflows/"):
            return self._live
        raise AssertionError(f"unexpected GET {endpoint}")

    @property
    def schedules(self):  # what dispatch handlers reach for on a real client
        return SchedulesAPI(self)


def _sched_row(**over):
    row = {
        "name": "nightly",
        "id": "tok",
        "enabled": True,
        "total_run_count": 5,
        "last_run_at": "2026-08-19T02:07:00Z",
        "crontab": {
            "minute": "7",
            "hour": "2",
            "day_of_month": "*",
            "month_of_year": "*",
            "day_of_week": "*",
            "timezone": "UTC",
        },
        "kwargs": {"wf_iri": "/api/3/workflows/abc"},
    }
    row.update(over)
    return row


def test_audit_healthy_schedule_has_no_problems():
    c = _AuditClient(
        sched_row=_sched_row(),
        wf={"name": "Nightly Recon"},
        live_runs=[
            {"name": "Nightly Recon", "status": "finished", "created": "t1"},
            {"name": "other wf", "status": "failed", "created": "t0"},
        ],
    )
    a = SchedulesAPI(c).audit("nightly")
    assert a["problems"] == []
    assert a["firing"] is True
    assert a["cron"] == "7 2 * * *"
    # fuzzy search results for OTHER workflows are pinned out
    assert [r["name"] for r in a["runs"]] == ["Nightly Recon"]
    assert a["last_run_status"] == "finished"


def test_audit_flags_disabled_and_deleted_workflow():
    c = _AuditClient(sched_row=_sched_row(enabled=False, total_run_count=0), wf=None)
    a = SchedulesAPI(c).audit("nightly")
    assert a["firing"] is False
    assert any("DISABLED" in p for p in a["problems"])
    assert any("does not exist" in p for p in a["problems"])


def test_audit_flags_an_inactive_target_playbook():
    # Live: beat fires and counts the fire, but FortiSOAR starts no run for an inactive playbook.
    c = _AuditClient(
        sched_row=_sched_row(),
        wf={"name": "Nightly Recon", "isActive": False},
        live_runs=[{"name": "Nightly Recon", "status": "finished", "created": "t1"}],
    )
    a = SchedulesAPI(c).audit("nightly")
    assert a["workflow_active"] is False
    assert any("INACTIVE" in p for p in a["problems"])


def test_audit_an_active_or_unknown_playbook_is_not_flagged():
    for wf in ({"name": "Nightly Recon", "isActive": True}, {"name": "Nightly Recon"}):
        c = _AuditClient(
            sched_row=_sched_row(), wf=wf, live_runs=[{"name": "Nightly Recon", "status": "finished", "created": "t1"}]
        )
        assert SchedulesAPI(c).audit("nightly")["problems"] == []


def test_audit_falls_back_to_historical_runs_and_notes_purge():
    c = _AuditClient(
        sched_row=_sched_row(),
        wf={"name": "Nightly Recon"},
        live_runs=[],
        hist_runs=[{"name": "Nightly Recon", "status": "finished", "created": "t1"}],
    )
    a = SchedulesAPI(c).audit("nightly")
    assert a["runs"] and a["problems"] == []
    # and when BOTH tables are empty, the purge explanation appears
    c2 = _AuditClient(sched_row=_sched_row(), wf={"name": "Nightly Recon"})
    a2 = SchedulesAPI(c2).audit("nightly")
    assert any("purged" in p for p in a2["problems"])


def test_audit_flags_failing_last_run():
    c = _AuditClient(
        sched_row=_sched_row(),
        wf={"name": "Nightly Recon"},
        live_runs=[{"name": "Nightly Recon", "status": "failed", "created": "t1"}],
    )
    a = SchedulesAPI(c).audit("nightly")
    assert any("'failed'" in p for p in a["problems"])


def test_audit_zero_counter_with_runs_is_beat_lag_not_never_fired():
    # Beat saves total_run_count a few minutes after it fires: a fresh schedule
    # can show 0 while its first run already exists.
    c = _AuditClient(
        sched_row=_sched_row(total_run_count=0, last_run_at=None),
        wf={"name": "Nightly Recon"},
        live_runs=[{"name": "Nightly Recon", "status": "finished", "created": "t1"}],
    )
    assert SchedulesAPI(c).audit("nightly")["problems"] == []
    # with no runs either, it is still flagged
    c2 = _AuditClient(sched_row=_sched_row(total_run_count=0, last_run_at=None), wf={"name": "Nightly Recon"})
    assert any("never fired" in p for p in SchedulesAPI(c2).audit("nightly")["problems"])


# -- configure (enabled + crontab fields, whole-record PUT like the page) -------
_RECLAIM_ROW = {
    "id": "fernet-1",
    "name": "Reclaim Disk Space (Playbook Logs)",
    "enabled": True,
    "crontab": {
        "id": 4,
        "minute": "1",
        "hour": "2",
        "day_of_week": "0",
        "day_of_month": "*",
        "month_of_year": "*",
        "timezone": "UTC",
    },
    "task": "workflow.tasks.periodic_task",
    "args": "[]",
    "kwargs": {"wf_iri": "/api/3/workflows/x"},
}


def test_configure_puts_the_whole_record_with_the_crontab_field_changed():
    rec = _Rec(get_response={"hydra:member": [dict(_RECLAIM_ROW)]}, post_response=dict(_RECLAIM_ROW))
    out = SchedulesAPI(rec).configure("Reclaim Disk Space (Playbook Logs)", crontab={"day_of_week": "*"})
    put = [c for c in rec.calls if c[0] == "PUT"]
    assert len(put) == 1
    body = put[0][2]
    assert put[0][1] == f"{_ENDPOINT}fernet-1/"
    assert body["crontab"] == {**_RECLAIM_ROW["crontab"], "day_of_week": "*"}  # id and other fields kept
    assert body["enabled"] is True and body["kwargs"] == _RECLAIM_ROW["kwargs"]
    assert isinstance(out, ScheduledTask)


def test_configure_enabled_only_leaves_the_crontab_alone():
    rec = _Rec(get_response={"hydra:member": [dict(_RECLAIM_ROW)]}, post_response={**_RECLAIM_ROW, "enabled": False})
    out = SchedulesAPI(rec).configure("Reclaim Disk Space (Playbook Logs)", enabled=False)
    body = [c for c in rec.calls if c[0] == "PUT"][0][2]
    assert body["enabled"] is False and body["crontab"] == _RECLAIM_ROW["crontab"]
    assert out.enabled is False


def test_configure_is_a_no_op_when_the_task_already_holds_the_values():
    rec = _Rec(get_response={"hydra:member": [dict(_RECLAIM_ROW)]})
    out = SchedulesAPI(rec).configure("Reclaim Disk Space (Playbook Logs)", enabled=True, crontab={"day_of_week": "0"})
    assert [c for c in rec.calls if c[0] == "PUT"] == []
    assert out.crontab.day_of_week == "0"


def test_configure_rejects_unknown_task_unknown_field_and_non_bool():
    rec = _Rec(get_response={"hydra:member": [dict(_RECLAIM_ROW)]})
    with pytest.raises(ValueError, match="No scheduled task named"):
        SchedulesAPI(_Rec(get_response={"hydra:member": []})).configure("nope", enabled=True)
    with pytest.raises(ValueError, match="unknown crontab field"):
        SchedulesAPI(rec).configure("Reclaim Disk Space (Playbook Logs)", crontab={"weekday": "0"})
    with pytest.raises(ValueError, match="must be a bool"):
        SchedulesAPI(rec).configure("Reclaim Disk Space (Playbook Logs)", enabled=1)
    assert [c for c in rec.calls if c[0] == "PUT"] == []
