"""``tune bench --ui-users``: account setup and teardown, the stop rule and the level summary.

Browsers are never launched here; the ramp's level runner is replaced with a scripted one.
"""

from __future__ import annotations

import types

import pytest

from pyfsr.cli.appliance import tune_ramp


class _Users:
    def __init__(self, fail_delete_for: set[str] | None = None, present: set[str] | None = None) -> None:
        self.created: list[dict] = []
        self.deleted: list[str] = []
        self.fail_create_at: int | None = None
        self.fail_delete_for = fail_delete_for or set()
        self.present = present or set()

    def create(self, **kw):
        if self.fail_create_at is not None and len(self.created) + 1 == self.fail_create_at:
            raise RuntimeError("create refused")
        self.created.append(kw)
        self.present.add(kw["loginid"])
        return types.SimpleNamespace()

    def delete(self, user, *, hard=True):
        if user in self.fail_delete_for:
            raise RuntimeError("delete refused")
        self.deleted.append(user)
        self.present.discard(user)

    def lookup(self, loginid):
        if loginid not in self.present:
            raise RuntimeError("not found")
        return types.SimpleNamespace(user_id="u-1", person_uuid="p-1")


class _Client:
    def __init__(self, users: _Users) -> None:
        self.users = users
        self.users.list_teams = lambda: [types.SimpleNamespace(name="SOC Team")]


class _FakeDas:
    """Stands in for the box's das ``users`` table and ``userDelete`` (no SSH in unit tests)."""

    def __init__(self) -> None:
        self.rows: dict[str, str] = {}  # login UUID -> login ID

    def das_users(self, loginid=None, uuid=None):
        """``client.users._das_users``: the das rows matching one login ID or one login UUID."""
        return [{"uuid": u, "loginid": login} for u, login in self.rows.items() if login == loginid or u == uuid]


@pytest.fixture(autouse=True)
def das(monkeypatch):
    fake = _FakeDas()
    monkeypatch.setattr(tune_ramp, "Facts", lambda transport: fake)
    monkeypatch.setattr(_Users, "_das_users", lambda self, **kw: fake.das_users(**kw), raising=False)

    def remove(facts, ids, *, yes=False, timeout=0, remaining=None):
        for i in ids:
            fake.rows.pop(i, None)
        assert remaining is not None and remaining(ids) == [], "removal is checked through the API"

    monkeypatch.setattr(tune_ramp, "delete_logins", remove)
    return fake


def test_make_users_tags_accounts_and_gives_the_analyst_role():
    users = _Users()
    created: list[tune_ramp.BenchUser] = []
    tune_ramp.make_users(_Client(users), 3, created)
    assert [u.login for u in created] == ["bench-001", "bench-002", "bench-003"]
    assert all(kw["roles"] == [tune_ramp.ROLE] and kw["teams"] == ["SOC Team"] for kw in users.created)
    assert all(kw["email"].endswith("@example.com") for kw in users.created)
    assert all(u.password and len(u.password) >= 12 for u in created)


def test_password_never_shows_in_repr():
    u = tune_ramp.BenchUser("bench-001", "s3cret-value")
    assert "s3cret-value" not in repr(u)


def test_teardown_deletes_people_and_removes_the_auth_logins(das):
    users = _Users()
    created: list[tune_ramp.BenchUser] = []
    tune_ramp.make_users(_Client(users), 3, created)
    das.rows = {"uuid-1": "bench-001", "uuid-2": "bench-002", "uuid-3": "bench-003", "uuid-9": "admin"}
    out = tune_ramp.teardown(_Client(users), None, created)
    assert out["people_deleted"] == 3 and out["logins_removed"] == 3
    assert out["still_present"] == 0 and out["errors"] == []
    assert das.rows == {"uuid-9": "admin"}, "only bench logins are removed"


def test_teardown_removes_the_login_of_an_account_whose_people_record_is_gone(das):
    das.rows = {"uuid-7": "bench-007"}  # People already gone, login left behind
    out = tune_ramp.teardown(_Client(_Users()), None, [tune_ramp.BenchUser("bench-007", "x")])
    assert out["logins_removed"] == 1 and out["still_present"] == 0 and das.rows == {}


def test_teardown_reports_a_failed_people_delete_and_keeps_going(das):
    users = _Users(fail_delete_for={"bench-002"})
    created = [tune_ramp.BenchUser("bench-001", "a"), tune_ramp.BenchUser("bench-002", "b")]
    das.rows = {"uuid-1": "bench-001", "uuid-2": "bench-002"}
    out = tune_ramp.teardown(_Client(users), None, created)
    assert out["people_deleted"] == 1
    assert out["errors"] and out["errors"][0].startswith("people bench-002")
    assert out["still_present"] == 0


def test_run_ramp_deletes_accounts_even_when_a_level_raises(monkeypatch):
    users = _Users()

    def boom(**kw):
        raise KeyboardInterrupt  # Ctrl-C mid-level

    monkeypatch.setattr(tune_ramp, "run_level", boom)
    with pytest.raises(KeyboardInterrupt):
        tune_ramp.run_ramp(
            client=_Client(users),
            transport=None,
            base_url="https://fsr.example.com",
            verify_tls=False,
            levels=[2, 4],
            hold_minutes=0.1,
            per_process=2,
            channel=None,
            sample_fn=dict,
        )
    assert users.present == set(), "bench accounts must not outlive a failed run"
    assert len(users.deleted) == 4


def _level(users, p95, err=0.0):
    return {"users": users, "p95_ms": p95, "error_rate": err}


def test_ramp_stops_when_p95_passes_twice_the_baseline(monkeypatch):
    p95s = iter([1000, 1500, 2100, 9000])
    monkeypatch.setattr(
        tune_ramp,
        "run_level",
        lambda **kw: _level(len(kw["users"]), next(p95s)),
    )
    users = _Users()
    out = tune_ramp.run_ramp(
        client=_Client(users),
        transport=None,
        base_url="u",
        verify_tls=False,
        levels=[10, 25, 50, 100],
        hold_minutes=0.1,
        per_process=10,
        channel=None,
        sample_fn=dict,
    )
    assert out["baseline_p95_ms"] == 1000
    assert out["supported_users"] == 25  # 1500 ms is within 2x the 1000 ms baseline
    assert out["stopped"]["at_users"] == 50  # 2100 ms is above it
    assert out["stopped"]["reason"] == "p95 2100 ms above 2x the baseline 1000 ms"
    assert [lvl["users"] for lvl in out["levels"]] == [10, 25, 50]
    assert out["teardown"]["people_deleted"] == 100


def test_ramp_stops_on_error_rate(monkeypatch):
    rates = iter([0.0, 0.2])
    monkeypatch.setattr(
        tune_ramp,
        "run_level",
        lambda **kw: _level(len(kw["users"]), 1000, next(rates)),
    )
    out = tune_ramp.run_ramp(
        client=_Client(_Users()),
        transport=None,
        base_url="u",
        verify_tls=False,
        levels=[10, 25],
        hold_minutes=0.1,
        per_process=10,
        channel=None,
        sample_fn=dict,
    )
    assert out["supported_users"] == 10
    assert out["stopped"] == {"at_users": 25, "reason": "error rate 20.0% above 5%"}


def test_ramp_with_no_good_level_reports_no_supported_count(monkeypatch):
    monkeypatch.setattr(tune_ramp, "run_level", lambda **kw: _level(len(kw["users"]), 1000, 0.5))
    out = tune_ramp.run_ramp(
        client=_Client(_Users()),
        transport=None,
        base_url="u",
        verify_tls=False,
        levels=[10, 25],
        hold_minutes=0.1,
        per_process=10,
        channel=None,
        sample_fn=dict,
    )
    assert out["supported_users"] is None


@pytest.mark.parametrize("levels", [[], [25, 10], [0, 5]])
def test_bad_levels_are_refused_before_any_account_is_created(levels):
    users = _Users()
    with pytest.raises(ValueError):
        tune_ramp.run_ramp(
            client=_Client(users),
            transport=None,
            base_url="u",
            verify_tls=False,
            levels=levels,
            hold_minutes=0.1,
            per_process=10,
            channel=None,
            sample_fn=dict,
        )
    assert users.created == []


def test_level_summary_counts_failures_and_percentiles():
    t = tune_ramp.LevelTally()
    t.sessions = 2
    for ms in (100, 200, 300, 400):
        t.ok("incidents", ms)
    t.fail("alerts", timed_out=True)
    t.fail("alerts", timed_out=False)
    t.failed_sign_ins = 1
    s = tune_ramp._level_summary(2, t, 3.0, {"mean_pct": 10.0}, {"samples": 0})
    assert s["requests"] == 6  # page requests
    assert s["errors_and_timeouts"] == 3  # two page failures and one failed sign-in
    assert s["error_rate"] == round(3 / 8, 4)  # over 6 page requests plus 2 sign-ins
    assert s["pages"]["incidents"]["p95_ms"] == 400
    assert s["pages"]["alerts"]["timeouts"] == 1 and s["pages"]["alerts"]["errors"] == 1
    assert s["failed_sign_ins"] == 1


def test_guest_summary_takes_the_php_hit_delta_across_the_window():
    class _G(tune_ramp._GuestSampler):
        def __init__(self, samples):
            self.samples = samples

    g = _G(
        [
            {"php_hits_total": 5, "cpu_busy": 40.0, "avail_mb": 2000, "svc_mb": {"celeryd": 300}},
            {"php_hits_total": 8, "cpu_busy": 75.0, "avail_mb": 1500, "svc_mb": {"celeryd": 450}},
        ]
    )
    s = g.summary()
    assert s["php_max_children_hits"] == 3
    assert s["cpu_busy_peak"] == 75.0
    assert s["avail_mb_min"] == 1500
    assert s["svc_mb_peak"] == {"celeryd": 450}


def test_report_renders_the_ramp_table_chart_and_teardown():
    from pyfsr.cli.appliance import tune_report

    level = {
        "users": 10,
        "p50_ms": 400,
        "p95_ms": 900,
        "max_ms": 1500,
        "requests": 120,
        "errors_and_timeouts": 0,
        "error_rate": 0.0,
        "failed_sign_ins": 0,
        "active_at_end": 10,
        "sessions": 10,
        "client_cpu": {"mean_pct": 120.0, "max_pct": 210.0, "cpus": 8},
        "guest": {"cpu_busy_peak": 35.0, "avail_mb_min": 4000, "php_max_children_hits": 0, "logged_bench_peak": 10},
    }
    run = {
        "label": "ramp",
        "started": "2026-12-12T10:00:00Z",
        "ui_ramp": {
            "levels": [level, dict(level, users=25, p95_ms=1100)],
            "supported_users": 25,
            "baseline_p95_ms": 900,
            "hold_minutes": 3,
            "browsers_per_process": 10,
            "stopped": None,
            "teardown": {"requested": 25, "people_deleted": 25, "logins_removed": 25, "still_present": 0},
        },
    }
    html = tune_report.build([run])
    assert "UI ramp: concurrent signed-in users" in html
    assert "supported <b>25</b> users" in html
    assert "p95 page time against concurrent users" in html
    assert "25 of 25 People records deleted, 25 logins removed; still present: 0" in html


def test_setup_error_is_reported_and_accounts_are_still_deleted(monkeypatch):
    users = _Users()
    users.fail_create_at = 2
    out = tune_ramp.run_ramp(
        client=_Client(users),
        transport=None,
        base_url="u",
        verify_tls=False,
        levels=[10, 25],
        hold_minutes=0.1,
        per_process=10,
        channel=None,
        sample_fn=dict,
    )
    assert "create refused" in out["error"]
    assert out["teardown"]["people_deleted"] == 1
    assert users.present == set()
