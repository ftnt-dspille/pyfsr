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
