import pytest

from pyfsr.api.threat_intel import ThreatIntelAPI


class _Records:
    def __init__(self, store):
        self.store = store
        self.updates = []

    def query(self, query, raw=False):
        key = query["filters"][0]["value"]
        return {"hydra:member": [r for r in self.store if r["key"] == key]}

    def update(self, ref, data):
        self.updates.append((ref, data))
        for r in self.store:
            if r["uuid"] == ref:
                r.update(data)


class _Client:
    def __init__(self, store):
        self.recs = _Records(store)

    taxii = None
    connectors = None

    def records(self, module):
        assert module == "keys"
        return self.recs


def _api(value="Not Configured", present=True):
    store = (
        [{"uuid": "k1", "@id": "/api/3/keys/k1", "key": "threat-intel-management-configuration", "value": value}]
        if present
        else []
    )
    c = _Client(store)
    return ThreatIntelAPI(c), c


def test_status_reads_the_key_value():
    api, _ = _api()
    assert api.setup_status() == "Not Configured" and api.is_configured() is False


def test_mark_configured_writes_and_reads_back():
    api, c = _api()
    assert api.mark_configured() == "Configured"
    assert c.recs.updates == [("k1", {"value": "Configured"})]
    assert api.is_configured() is True


def test_mark_configured_is_a_no_op_when_already_set():
    api, c = _api(value="Configured")
    api.mark_configured()
    assert c.recs.updates == []


def test_missing_key_is_reported():
    api, _ = _api(present=False)
    assert api.setup_status() is None
    with pytest.raises(LookupError):
        api.mark_configured()


class _Taxii:
    def __init__(self, on=False):
        self.on = on

    def server_enabled(self):
        return self.on

    def set_server_enabled(self, enabled=True):
        self.on = enabled
        return self.on


class _Connectors:
    def __init__(self, fail=None):
        self.calls = []
        self.fail = fail or {}

    def data_ingest_wizard(self, name, **kw):
        self.calls.append((name, kw))
        if name in self.fail:
            raise ValueError(self.fail[name])
        return {"connector": name, "scheduled": True}


def _setup_api(fail=None, taxii_on=False):
    api, c = _api()
    c.taxii = _Taxii(taxii_on)
    c.connectors = _Connectors(fail)
    return api, c


def test_setup_ingests_switches_taxii_and_marks_configured():
    api, c = _setup_api()
    r = api.setup(cron="0 * * * *")
    assert [n for n, _ in c.connectors.calls] == ["fortinet-fortiguard-threat-intelligence"]
    assert c.connectors.calls[0][1]["cron"] == "0 * * * *"
    assert r.taxii_enabled is True and r.status == "Configured" and r.ok


def test_setup_does_not_mark_configured_when_a_feed_is_skipped():
    api, c = _setup_api(fail={"nist-nvd": "no configuration"})
    r = api.setup(connectors=["fortinet-fortiguard-threat-intelligence", "nist-nvd"])
    assert r.skipped == {"nist-nvd": "no configuration"}
    assert r.status == "Not Configured" and not r.ok
    assert c.recs.updates == []


def test_setup_dry_run_writes_nothing():
    api, c = _setup_api()
    r = api.setup(dry_run=True)
    assert c.connectors.calls[0][1]["dry_run"] is True
    assert c.taxii.on is False and c.recs.updates == [] and r.ok
