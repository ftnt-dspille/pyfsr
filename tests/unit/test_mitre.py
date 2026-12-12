from types import SimpleNamespace as NS

import pytest

from pyfsr.api.mitre import MitreAPI, MitreStatus


def _wf(active=True):
    return NS(isActive=active, uuid="wf-" + str(id(object())))


class _Connectors:
    def __init__(
        self, *, installed=True, healthy=True, configured=True, schedule=True, ingest_active=True, setup_fixes=True
    ):
        self.installed = installed
        self.healthy = healthy
        self.configured = configured
        self.schedule = schedule
        self.ingest_active = ingest_active
        self.setup_fixes = setup_fixes
        self.wizard_calls = []
        self.trigger_calls = []

    def find_installed_connectors(self, query):
        return [NS(name="mitre-attack", version="2.0.2")] if self.installed else []

    def healthcheck(self, name):
        return NS(status="Available" if self.healthy else "Disconnected")

    def dependencies_status(self, name):
        return NS(dependencies_installed=True)

    def ingestion_status(self, name, *, live_schedule=False):
        assert live_schedule is True
        pb = NS(fetch=_wf(), ingest=_wf(self.ingest_active), create=_wf())
        return NS(configured=self.configured, playbooks=pb, schedule_enabled=self.schedule)

    def data_ingest_wizard(self, name, **kw):
        self.wizard_calls.append((name, kw))
        if self.setup_fixes:
            self.configured, self.schedule, self.ingest_active = True, True, True
        return NS()

    def trigger_ingestion(self, name, **kw):
        self.trigger_calls.append(name)
        return NS(task_id="run-1")


class _Playbooks:
    def __init__(self, last=None, run_status="finished"):
        self.last = last
        self.run_status = run_status
        self.waited = []

    def last_run(self, playbook=None, *, playbook_uuid=None):
        return NS(status=self.last) if self.last else None

    def wait(self, task_id, *, timeout=300, interval=3):
        self.waited.append(task_id)
        return NS(status=self.run_status)


class _Client:
    def __init__(self, connectors, playbooks):
        self.connectors = connectors
        self.playbooks = playbooks


def _api(conn=None, pb=None):
    conn = conn or _Connectors()
    pb = pb or _Playbooks(last="Finished")
    return MitreAPI(_Client(conn, pb)), conn, pb


def test_status_ready_and_loaded_when_everything_is_in_place():
    api, _, _ = _api()
    st = api.status()
    assert st.installed and st.healthy and st.ingestion_configured and st.schedule_enabled
    assert st.ready is True and st.loaded is True and st.version == "2.0.2"


def test_status_not_installed():
    api, _, _ = _api(_Connectors(installed=False))
    st = api.status()
    assert st == MitreStatus() and st.ready is False


def test_status_flags_inactive_ingest_and_disabled_schedule():
    api, _, _ = _api(_Connectors(ingest_active=False, schedule=False))
    st = api.status()
    assert st.inactive_playbooks == ["ingest"] and st.ready is False


def test_status_never_run_is_not_loaded():
    api, _, _ = _api(pb=_Playbooks(last=None))
    assert api.status().loaded is False


def test_ensure_is_a_no_op_when_ready():
    api, conn, _ = _api()
    r = api.ensure()
    assert conn.wizard_calls == [] and r.setup_written is False and r.after.ready


def test_ensure_repairs_an_unscheduled_setup_and_reads_back():
    api, conn, _ = _api(_Connectors(configured=True, schedule=False))
    r = api.ensure(cron="0 3 * * 0")
    assert conn.wizard_calls == [("mitre-attack", {"cron": "0 3 * * 0", "reuse_existing": True})]
    assert r.setup_written and r.after.ready


def test_ensure_raises_when_setup_does_not_read_back():
    api, _, _ = _api(_Connectors(configured=False, setup_fixes=False))
    with pytest.raises(RuntimeError, match="does not read back"):
        api.ensure()


def test_ensure_requires_the_connector_installed():
    api, conn, _ = _api(_Connectors(installed=False))
    with pytest.raises(LookupError):
        api.ensure()
    assert conn.wizard_calls == []


def test_ensure_load_triggers_ingest_and_waits_for_finished():
    api, conn, pb = _api()
    r = api.ensure(load=True)
    assert conn.trigger_calls == ["mitre-attack"] and pb.waited == ["run-1"]
    assert r.run_task_id == "run-1" and r.run_status == "finished" and r.loaded


def test_ensure_load_raises_when_the_run_fails():
    api, _, _ = _api(pb=_Playbooks(last="Finished", run_status="failed"))
    with pytest.raises(RuntimeError, match="failed"):
        api.ensure(load=True)


def test_ensure_refuses_an_unhealthy_connector():
    api, conn, _ = _api(_Connectors(healthy=False))
    with pytest.raises(RuntimeError, match="healthcheck"):
        api.ensure()
    assert conn.wizard_calls == []
