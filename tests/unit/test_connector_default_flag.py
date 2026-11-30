"""Default-flag handling for connector configurations, with a mocked HTTP client.

The appliance has no flag-only route, so every change is a read of the whole
record and a PUT of it back. These tests pin that the PUT differs from the
stored record in ``default`` alone, that the empty-record and NULL-sentinel
guards hold, and that version and name selection never reach the wrong install.
"""

from __future__ import annotations

import copy

import pytest

from pyfsr.api.connectors import ConnectorsAPI

_EMPTY_SHELL = {
    "agent": None,
    "config": {},
    "config_id": None,
    "connector": None,
    "default": False,
    "health_status": None,
    "name": "",
    "remote_status": None,
}


def _install(install_id, version, configs):
    return {
        "id": install_id,
        "name": "acme-connector",
        "version": version,
        "label": "Acme",
        "active": True,
        "configuration": [{"config_id": cid, "name": name, "default": default} for cid, name, default in configs],
    }


def _record(config_id, install_id, name, default, **extra):
    rec = {
        "id": hash(config_id) % 10_000,
        "config_id": config_id,
        "name": name,
        "default": default,
        "status": 1,
        "connector": install_id,
        "connector_version": None,
        "agent": None,
        "teams": [],
        "config": {"host": f"{name}.example.com", "api_key": "<ciphertext>", "verify": True},
    }
    rec.update(extra)
    return rec


class _Client:
    """Stands in for FortiSOAR: installs from the listing, records from the single-record GET."""

    def __init__(self, installs, records):
        self.installs = installs
        self.records = records
        self.puts: list[tuple[str, dict]] = []

    def get(self, endpoint, params=None, **kwargs):
        if endpoint.startswith("/api/integration/connectors/"):
            return {"data": copy.deepcopy(self.installs)}
        if endpoint.startswith("/api/integration/configuration/"):
            cid = endpoint.rstrip("/").rsplit("/", 1)[-1]
            return copy.deepcopy(self.records.get(cid, _EMPTY_SHELL))
        raise AssertionError(f"unexpected GET {endpoint}")

    def put(self, endpoint, data=None, params=None, **kwargs):
        self.puts.append((endpoint, copy.deepcopy(data)))
        return {"id": 1, **(data or {})}

    def post(self, endpoint, data=None, params=None, **kwargs):
        raise AssertionError(f"unexpected POST {endpoint}")

    def delete(self, endpoint, params=None, **kwargs):
        raise AssertionError(f"unexpected DELETE {endpoint}")


def _api(installs, records):
    client = _Client(installs, records)
    return ConnectorsAPI(client), client


# Two installed versions, one configuration each, the same name on both.
_TWO_VERSIONS = [
    _install(10, "3.0.0", [("cfg-old", "Lab", True)]),
    _install(11, "3.0.1", [("cfg-new", "Lab", True)]),
]
_TWO_VERSION_RECORDS = {
    "cfg-old": _record("cfg-old", 10, "Lab", True),
    "cfg-new": _record("cfg-new", 11, "Lab", True),
}


# -- verbatim re-send -----------------------------------------------------


def test_set_default_resends_the_stored_record_with_only_default_changed():
    rec = _record("cfg-1", 10, "Lab", False, agent="agent-uuid")
    api, client = _api([_install(10, "3.0.0", [("cfg-1", "Lab", False)])], {"cfg-1": rec})
    api.set_default_configuration("acme-connector", "cfg-1")
    endpoint, body = client.puts[0]
    assert endpoint == "/api/integration/configuration/cfg-1/"
    assert body["default"] is True
    assert body["config"] == rec["config"]
    assert body["name"] == "Lab"
    assert body["config_id"] == "cfg-1"
    assert body["connector"] == 10
    assert body["agent"] == "agent-uuid"
    assert body["connector_version"] == "3.0.0"


def test_clear_default_resends_the_stored_record_with_only_default_changed():
    rec = _record("cfg-1", 10, "Lab", True, agent="agent-uuid")
    api, client = _api([_install(10, "3.0.0", [("cfg-1", "Lab", True)])], {"cfg-1": rec})
    api.clear_default_configuration("acme-connector", "cfg-1")
    _, body = client.puts[0]
    assert body["default"] is False
    assert body["config"] == rec["config"]
    assert body["agent"] == "agent-uuid"
    assert body["name"] == "Lab"


def test_clear_on_a_configuration_that_is_not_default_sends_nothing():
    rec = _record("cfg-1", 10, "Lab", False)
    api, client = _api([_install(10, "3.0.0", [("cfg-1", "Lab", False)])], {"cfg-1": rec})
    out = api.clear_default_configuration("acme-connector", "cfg-1")
    assert client.puts == []
    assert out.default is False


def test_connector_version_comes_from_the_record_install_not_the_newest_version():
    # connector_version is absent on the record. The newest installed version (3.0.1)
    # must not be written onto the 3.0.0 configuration.
    api, client = _api(_TWO_VERSIONS, _TWO_VERSION_RECORDS)
    api.set_default_configuration("acme-connector", "cfg-old")
    _, body = client.puts[0]
    assert body["connector"] == 10
    assert body["connector_version"] == "3.0.0"


# -- blank-record and NULL-sentinel guards ---------------------------------


@pytest.mark.parametrize("call", ["set", "clear"])
def test_empty_record_is_refused_before_any_put(call):
    api, client = _api([_install(10, "3.0.0", [("cfg-1", "Lab", True)])], {})
    fn = api.set_default_configuration if call == "set" else api.clear_default_configuration
    with pytest.raises(ValueError, match="empty configuration record"):
        fn("acme-connector", "not-a-config")
    assert client.puts == []


def test_null_secret_sentinel_is_refused():
    rec = _record("cfg-1", 10, "Lab", True)
    rec["config"]["api_key"] = "NULL"
    api, client = _api([_install(10, "3.0.0", [("cfg-1", "Lab", True)])], {"cfg-1": rec})
    with pytest.raises(ValueError, match="NULL"):
        api.clear_default_configuration("acme-connector", "cfg-1")
    assert client.puts == []


# -- name and version selection --------------------------------------------


def test_name_that_exists_on_two_versions_is_ambiguous_without_a_version():
    api, client = _api(_TWO_VERSIONS, _TWO_VERSION_RECORDS)
    with pytest.raises(ValueError, match="2 matching configurations"):
        api.set_default_configuration("acme-connector", name="Lab")
    assert client.puts == []


def test_version_scopes_a_name_to_one_install():
    api, client = _api(_TWO_VERSIONS, _TWO_VERSION_RECORDS)
    api.clear_default_configuration("acme-connector", name="Lab", version="3.0.0")
    endpoint, body = client.puts[0]
    assert endpoint == "/api/integration/configuration/cfg-old/"
    assert body["connector"] == 10


def test_config_id_on_the_wrong_version_is_refused():
    api, client = _api(_TWO_VERSIONS, _TWO_VERSION_RECORDS)
    with pytest.raises(ValueError, match="belongs to 'acme-connector' version '3.0.1'"):
        api.set_default_configuration("acme-connector", "cfg-new", version="3.0.0")
    assert client.puts == []


def test_uninstalled_version_is_refused():
    api, client = _api(_TWO_VERSIONS, _TWO_VERSION_RECORDS)
    with pytest.raises(ValueError, match="version '9.9.9' is not installed"):
        api.set_default_configuration("acme-connector", "cfg-old", version="9.9.9")
    assert client.puts == []


def test_name_passed_positionally_resolves_within_the_listing():
    api, client = _api(_TWO_VERSIONS, _TWO_VERSION_RECORDS)
    api.set_default_configuration("acme-connector", "cfg-old", version="3.0.0")
    assert client.puts[0][0] == "/api/integration/configuration/cfg-old/"


# -- conflict detection ----------------------------------------------------


def test_find_default_conflicts_reports_defaults_across_versions():
    api, _ = _api(_TWO_VERSIONS, _TWO_VERSION_RECORDS)
    conflicts = api.find_default_conflicts()
    assert [c.connector for c in conflicts] == ["acme-connector"]
    assert conflicts[0].versions == ("3.0.0", "3.0.1")
    assert conflicts[0].config_ids == ("cfg-old", "cfg-new")


def test_find_default_conflicts_reports_two_defaults_within_one_version():
    installs = [_install(10, "3.0.0", [("a", "A", True), ("b", "B", True), ("c", "C", False)])]
    api, _ = _api(installs, {})
    (conflict,) = api.find_default_conflicts("acme-connector")
    assert conflict.versions == ("3.0.0", "3.0.0")
    assert conflict.config_ids == ("a", "b")


def test_find_default_conflicts_is_empty_with_one_default_and_filters_by_connector():
    installs = [
        _install(10, "3.0.0", [("a", "A", True), ("b", "B", False)]),
        {**_install(20, "1.0.0", [("x", "X", True), ("y", "Y", True)]), "name": "other"},
    ]
    api, client = _api(installs, {})
    assert api.find_default_conflicts("acme-connector") == []
    assert [c.connector for c in api.find_default_conflicts()] == ["other"]
    assert client.puts == []


# -- resolve_default_conflict ----------------------------------------------


def test_resolve_dry_run_returns_the_plan_and_writes_nothing():
    api, client = _api(_TWO_VERSIONS, _TWO_VERSION_RECORDS)
    plan = api.resolve_default_conflict("acme-connector", "3.0.1")
    assert plan.keep.config_id == "cfg-new"
    assert plan.set_keep is False
    assert [f.config_id for f in plan.clear] == ["cfg-old"]
    assert plan.applied is False
    assert client.puts == []


def test_resolve_apply_clears_other_versions_and_keeps_the_chosen_one():
    api, client = _api(_TWO_VERSIONS, _TWO_VERSION_RECORDS)
    plan = api.resolve_default_conflict("acme-connector", "3.0.1", dry_run=False)
    assert plan.applied is True
    assert [(e, b["default"]) for e, b in client.puts] == [("/api/integration/configuration/cfg-old/", False)]
    assert client.puts[0][1]["config"] == _TWO_VERSION_RECORDS["cfg-old"]["config"]


def test_resolve_promotes_the_kept_configuration_when_it_is_not_default_yet():
    installs = [
        _install(10, "3.0.0", [("old", "Lab", True)]),
        _install(11, "3.0.1", [("new", "Lab", False)]),
    ]
    records = {"old": _record("old", 10, "Lab", True), "new": _record("new", 11, "Lab", False)}
    api, client = _api(installs, records)
    plan = api.resolve_default_conflict("acme-connector", "3.0.1", keep_config="new", dry_run=False)
    assert plan.set_keep is True
    assert [(e.rsplit("/", 2)[-2], b["default"]) for e, b in client.puts] == [("new", True), ("old", False)]


def test_resolve_needs_keep_config_when_the_kept_version_has_two_defaults():
    installs = [_install(11, "3.0.1", [("a", "A", True), ("b", "B", True)])]
    api, client = _api(installs, {})
    with pytest.raises(ValueError, match="pass keep_config="):
        api.resolve_default_conflict("acme-connector", "3.0.1")
    assert client.puts == []


def test_resolve_rejects_a_version_that_is_not_installed():
    api, _ = _api(_TWO_VERSIONS, _TWO_VERSION_RECORDS)
    with pytest.raises(ValueError, match="not installed"):
        api.resolve_default_conflict("acme-connector", "9.9.9")
