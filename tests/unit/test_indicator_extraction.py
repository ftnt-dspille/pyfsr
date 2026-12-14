"""Unit tests for IndicatorExtractionAPI (client.indicator_extraction) with a fake keys module."""

import pytest

from pyfsr.api.indicator_extraction import IndicatorExtractionAPI

_CONFIG = {
    "Domain": {
        "system": True,
        "pattern": ["dom-regex"],
        "excludedIOCs": ["google.com"],
        "globalVariable": 19,
        "isRegexEditable": False,
        "applyIOCExtractionFilter": True,
        "migratedFromGlobalVariable": True,
        "futureKey": "kept",
    },
    "Indicator Type Mapping": {"system": True, "createFileIOCs": True, "fieldTypeMapping": {"alerts": {}}},
}

_REGEX = [{"indicator_type": "URL", "pattern_regx": "u", "defang_regx": "d"}]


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


def _api(config=None, regex=True):
    import copy

    store = [
        {
            "uuid": "k1",
            "key": "sfsp-indicator-extraction-configuration",
            "value": "",
            "jSONValue": copy.deepcopy(config or _CONFIG),
        }
    ]
    if regex:
        store.append({"uuid": "k2", "key": "sfsp-indicator-regex-mapping", "value": None, "jSONValue": _REGEX})
    c = _Client(store)
    return IndicatorExtractionAPI(c), c


def test_config_is_typed_and_tolerates_entries_without_patterns():
    api, _ = _api()
    cfg = {t.name: t for t in api.config()}
    assert cfg["Domain"].excluded_iocs == ["google.com"]
    assert cfg["Domain"].pattern == ["dom-regex"] and cfg["Domain"].apply_ioc_extraction_filter is True
    assert cfg["Indicator Type Mapping"].pattern == [] and cfg["Indicator Type Mapping"].excluded_iocs == []


def test_get_unknown_type_raises():
    api, _ = _api()
    with pytest.raises(LookupError):
        api.get("Nope")


def test_add_excluded_ioc_writes_and_reads_back_keeping_unknown_keys():
    api, c = _api()
    got = api.add_excluded_ioc("Domain", "corp.example")
    assert got.excluded_iocs == ["google.com", "corp.example"]
    ref, data = c.recs.updates[0]
    assert ref == "k1"
    assert data["jSONValue"]["Domain"]["excludedIOCs"] == ["google.com", "corp.example"]
    assert data["jSONValue"]["Domain"]["futureKey"] == "kept"


def test_add_excluded_ioc_is_a_no_op_when_present():
    api, c = _api()
    api.add_excluded_ioc("Domain", "google.com")
    assert c.recs.updates == []


def test_remove_excluded_ioc_restores_the_list():
    api, c = _api()
    api.add_excluded_ioc("Domain", "corp.example")
    got = api.remove_excluded_ioc("Domain", "corp.example")
    assert got.excluded_iocs == ["google.com"]
    assert len(c.recs.updates) == 2


def test_remove_absent_ioc_is_a_no_op():
    api, c = _api()
    api.remove_excluded_ioc("Domain", "never-there")
    assert c.recs.updates == []


def test_add_and_remove_pattern():
    api, c = _api()
    assert api.add_pattern("Domain", "proof-regex").pattern == ["dom-regex", "proof-regex"]
    assert api.remove_pattern("Domain", "proof-regex").pattern == ["dom-regex"]
    assert len(c.recs.updates) == 2


def test_read_back_mismatch_raises():
    class _Stuck(_Records):
        def update(self, ref, data):
            self.updates.append((ref, data))

    api, c = _api()
    c.recs = _Stuck(c.recs.store)
    with pytest.raises(RuntimeError, match="read-back"):
        api.add_excluded_ioc("Domain", "corp.example")


def test_empty_value_is_rejected():
    api, _ = _api()
    with pytest.raises(ValueError):
        api.add_excluded_ioc("Domain", "  ")


def test_regex_mapping_is_read_only_and_typed():
    api, c = _api()
    rows = api.regex_mapping()
    assert rows[0].indicator_type == "URL" and rows[0].pattern_regx == "u" and rows[0].defang_regx == "d"
    assert c.recs.updates == []


def test_missing_record_is_reported():
    api, _ = _api(regex=False)
    with pytest.raises(LookupError):
        api.regex_mapping()
    api2 = IndicatorExtractionAPI(_Client([]))
    with pytest.raises(LookupError):
        api2.config()
