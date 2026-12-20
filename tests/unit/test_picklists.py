"""Unit tests for the PicklistsAPI (live discovery + value -> IRI resolution)."""

import pytest

from pyfsr.api.picklists import PicklistsAPI
from pyfsr.exceptions import PicklistResolutionError
from pyfsr.models import PicklistCatalog, PicklistFieldMiss, PicklistItem, PicklistResolution
from pyfsr.query import Query
from pyfsr.records import RecordSet

# --- canned server payloads ------------------------------------------------

# picklist_names now carries each picklist's IRI (@id) so bulk items can map
# their listName IRI back to a name.
_NAMES = {
    "hydra:member": [
        {"name": "Severity", "@id": "/api/3/picklist_names/sev"},
        {"name": "AlertStatus", "@id": "/api/3/picklist_names/st"},
    ]
}

# The bulk /api/3/picklists listing: every item across every picklist in one
# page, each tagged with the listName IRI of its owning picklist.
_ALL_ITEMS = {
    "hydra:member": [
        {"itemValue": "High", "uuid": "sev-high", "orderIndex": 1, "listName": "/api/3/picklist_names/sev"},
        {"itemValue": "Low", "uuid": "sev-low", "orderIndex": 2, "listName": "/api/3/picklist_names/sev"},
        {"itemValue": "Open", "uuid": "st-open", "orderIndex": 1, "listName": "/api/3/picklist_names/st"},
    ]
}

# staging_model_metadatas?$relationships=true shape
_META = {
    "hydra:member": [
        {
            "type": "alerts",
            "module": "alerts",
            "attributes": [
                {"name": "name"},
                {
                    "name": "severity",
                    "dataSource": {"query": {"filters": [{"field": "listName__name", "value": "Severity"}]}},
                },
                {
                    "name": "status",
                    "dataSource": {"query": {"filters": [{"field": "listName__name", "value": "AlertStatus"}]}},
                },
            ],
        }
    ]
}


class FakeClient:
    """Routes get() by endpoint substring; counts calls per endpoint."""

    def __init__(self):
        self.get_calls = []
        self.post_calls = []
        self.put_calls = []
        self.picklists = None  # set after construction for RecordSet tests

    def get(self, endpoint, params=None, **kwargs):
        self.get_calls.append((endpoint, params))
        if endpoint.startswith("/api/3/picklist_names"):
            return _NAMES
        if endpoint.startswith("/api/3/staging_model_metadatas"):
            return _META
        if endpoint.startswith("/api/3/picklists"):
            return _ALL_ITEMS
        return {"hydra:member": []}

    def post(self, endpoint, data=None, params=None, **kwargs):
        self.post_calls.append((endpoint, data))
        return data or {}

    def put(self, endpoint, data=None, **kwargs):
        self.put_calls.append((endpoint, data))
        return data or {}


def _api():
    client = FakeClient()
    api = PicklistsAPI(client)
    client.picklists = api
    return api, client


# --- names / values --------------------------------------------------------
def test_list_names_sorted_and_cached():
    api, client = _api()
    assert api.list() == ["AlertStatus", "Severity"]
    api.list()  # second call hits cache
    name_calls = [c for c in client.get_calls if c[0].startswith("/api/3/picklist_names")]
    assert len(name_calls) == 1


def test_first_name_is_one_row_and_loads_no_catalog():
    api, client = _api()
    assert api.first_name() == "Severity"
    calls = [c for c in client.get_calls if c[0].startswith("/api/3/picklist")]
    assert calls == [("/api/3/picklist_names", {"$limit": 1})]  # no /api/3/picklists download
    assert api._items is None and api._names is None  # nothing cached


def test_first_name_none_on_empty_catalog():
    api, client = _api()
    client.get = lambda endpoint, params=None, **kw: {"hydra:member": []}
    assert api.first_name() is None


def test_first_name_refusal_propagates():
    from pyfsr.exceptions import PermissionError as FsrPermissionError

    api, client = _api()

    def refused(endpoint, params=None, **kw):
        raise FsrPermissionError("403 Access Denied")

    client.get = refused
    with pytest.raises(FsrPermissionError):
        api.first_name()


def test_values_shape_and_iri():
    api, _ = _api()
    items = api.values("Severity")
    assert isinstance(items[0], PicklistItem)
    assert items[0].itemValue == "High"
    # Derived properties are dict-reachable like on every API result.
    assert items[0]["iri"] == "/api/3/picklists/sev-high"
    assert items[0]["ordinal"] == 1
    assert items[0].order_index == 1


def test_values_cached():
    api, client = _api()
    api.values("Severity")
    api.values("Severity")
    # One bulk /api/3/picklists fetch backs every values() call.
    pl_calls = [c for c in client.get_calls if c[0].startswith("/api/3/picklists")]
    assert len(pl_calls) == 1


def test_all_catalog_mapping():
    api, _ = _api()
    catalog = api.all()
    assert isinstance(catalog, PicklistCatalog)
    assert sorted(catalog) == ["AlertStatus", "Severity"]  # iteration yields names
    assert len(catalog) == 2
    assert "Severity" in catalog and "Nope" not in catalog
    assert [it.itemValue for it in catalog["Severity"]] == ["High", "Low"]
    assert catalog.get("Nope") is None
    assert set(catalog.keys()) == {"AlertStatus", "Severity"}
    assert dict(catalog.items())["Severity"][0].itemValue == "High"


def test_all_catalog_dumps_to_plain_dict():
    api, _ = _api()
    dumped = api.all().model_dump()
    assert set(dumped) == {"AlertStatus", "Severity"}
    assert dumped["Severity"][0]["itemValue"] == "High"
    assert dumped["Severity"][0]["order_index"] == 1


def test_reverse_resolve_returns_model():
    api, _ = _api()
    info = api.reverse_resolve("/api/3/picklists/sev-high")
    assert isinstance(info, PicklistResolution)
    assert info.picklist == "Severity"
    assert info.itemValue == "High"
    assert info["iri"] == "/api/3/picklists/sev-high"


def test_reverse_resolve_unknown_or_non_iri():
    api, _ = _api()
    assert api.reverse_resolve("/api/3/picklists/ghost") is None
    assert api.reverse_resolve("alerts/1") is None
    assert api.reverse_resolve("") is None


# --- (module, field) discovery --------------------------------------------
def test_for_field_from_metadata():
    api, _ = _api()
    assert api.for_field("alerts", "severity") == "Severity"
    assert api.for_field("alerts", "status") == "AlertStatus"
    assert api.for_field("alerts", "name") is None  # not picklist-backed
    assert api.for_field("alerts", "nonexistent") is None


def test_field_map_cached():
    api, client = _api()
    api.for_field("alerts", "severity")
    api.for_field("alerts", "status")
    meta_calls = [c for c in client.get_calls if c[0].startswith("/api/3/staging_model_metadatas")]
    assert len(meta_calls) == 1


# --- resolve ---------------------------------------------------------------
def test_resolve_by_explicit_picklist():
    api, _ = _api()
    assert api.resolve("High", picklist="Severity") == "/api/3/picklists/sev-high"


def test_resolve_case_insensitive():
    api, _ = _api()
    assert api.resolve("high", picklist="Severity") == "/api/3/picklists/sev-high"


def test_resolve_iri_passthrough():
    api, client = _api()
    assert api.resolve("/api/3/picklists/x") == "/api/3/picklists/x"
    assert client.get_calls == []  # no lookup needed


def test_resolve_by_module_field():
    api, _ = _api()
    assert api.resolve("Open", module="alerts", field="status") == "/api/3/picklists/st-open"


def test_resolve_unknown_value_returns_none():
    api, _ = _api()
    assert api.resolve("Bogus", picklist="Severity") is None


def test_resolve_needs_picklist_or_module_field():
    api, _ = _api()
    assert api.resolve("High") is None


def test_resolve_caches_iri():
    api, client = _api()
    api.resolve("High", picklist="Severity")
    api.resolve("High", picklist="Severity")
    pl_calls = [c for c in client.get_calls if c[0].startswith("/api/3/picklists")]
    assert len(pl_calls) == 1


# --- resolve_record_fields -------------------------------------------------
def test_resolve_record_fields():
    api, _ = _api()
    out = api.resolve_record_fields(
        "alerts",
        {"name": "x", "severity": "High", "status": "Open"},
    )
    assert out == {
        "name": "x",
        "severity": "/api/3/picklists/sev-high",
        "status": "/api/3/picklists/st-open",
    }


def test_resolve_record_fields_leaves_unresolvable():
    api, _ = _api()
    out = api.resolve_record_fields("alerts", {"severity": "Nope", "name": "x"})
    assert out == {"severity": "Nope", "name": "x"}  # unchanged


def test_resolve_record_fields_iri_passthrough():
    api, _ = _api()
    out = api.resolve_record_fields("alerts", {"severity": "/api/3/picklists/sev-low"})
    assert out == {"severity": "/api/3/picklists/sev-low"}


def test_validate_record_fields_all_resolve():
    api, _ = _api()
    misses = api.validate_record_fields("alerts", {"name": "x", "severity": "High", "status": "Open"})
    assert misses == []  # every picklist field resolves cleanly


def test_validate_record_fields_reports_misses():
    api, _ = _api()
    misses = api.validate_record_fields("alerts", {"severity": "Nope", "name": "x"})
    assert len(misses) == 1
    assert isinstance(misses[0], PicklistFieldMiss)
    assert misses[0].field == "severity"
    assert misses[0]["value"] == "Nope"
    assert misses[0].picklist == "Severity"
    assert misses[0].valid_values == ["High", "Low"]


def test_clear_cache():
    api, client = _api()
    api.list()
    api.clear_cache()
    api.list()
    name_calls = [c for c in client.get_calls if c[0].startswith("/api/3/picklist_names")]
    assert len(name_calls) == 2


# --- RecordSet opt-in integration -----------------------------------------
def test_recordset_create_resolves_picklists_opt_in():
    api, client = _api()
    RecordSet(client, "alerts").create({"name": "x", "severity": "High"}, resolve_picklists=True)
    endpoint, data = client.post_calls[0]
    assert endpoint == "/api/3/alerts"
    assert data["severity"] == "/api/3/picklists/sev-high"


def test_recordset_create_resolves_picklists_by_default():
    api, client = _api()
    RecordSet(client, "alerts").create({"severity": "High"})
    _, data = client.post_calls[0]
    assert data["severity"] == "/api/3/picklists/sev-high"  # resolved by default


def test_recordset_create_resolution_opt_out():
    api, client = _api()
    RecordSet(client, "alerts").create({"severity": "High"}, resolve_picklists=False)
    _, data = client.post_calls[0]
    assert data["severity"] == "High"  # untouched when opted out


def test_recordset_update_resolves_picklists_opt_in():
    api, client = _api()
    RecordSet(client, "alerts").update("u1", {"status": "Open"}, resolve_picklists=True)
    endpoint, data = client.put_calls[0]
    assert endpoint == "/api/3/alerts/u1"
    assert data["status"] == "/api/3/picklists/st-open"


# --- strict picklist pre-flight on writes ----------------------------------
# strict_picklists=True turns an unresolvable friendly value (typo, wrong
# casing, stale picklist) into a clear pre-flight error naming the field, bad
# value, and valid options - instead of letting the box return an opaque
# FSR_CH_0000001 400. Default False leaves the value in place (back-compatible).
def test_recordset_create_strict_raises_on_miss():
    api, client = _api()
    with pytest.raises(PicklistResolutionError) as ei:
        RecordSet(client, "alerts").create({"severity": "Nope", "name": "x"}, strict_picklists=True)
    err = ei.value
    assert err.field == "severity"
    assert err.value == "Nope"
    assert err.picklist == "Severity"
    assert "High" in err.valid_values
    # No POST reached the wire - the error fired pre-flight.
    assert client.post_calls == []


def test_recordset_create_strict_default_passes_through():
    """Default (strict_picklists=False) leaves an unresolvable value untouched
    (back-compatible with the pre-strict behavior)."""
    api, client = _api()
    RecordSet(client, "alerts").create({"severity": "Nope", "name": "x"})
    _, data = client.post_calls[0]
    assert data["severity"] == "Nope"  # passed through unchanged


def test_recordset_update_strict_raises_on_miss():
    api, client = _api()
    with pytest.raises(PicklistResolutionError) as ei:
        RecordSet(client, "alerts").update("u1", {"status": "Nope"}, strict_picklists=True)
    assert ei.value.field == "status"
    assert ei.value.picklist == "AlertStatus"
    assert client.put_calls == []


def test_recordset_upsert_strict_raises_on_miss_natural_key():
    """Natural-key upsert path (key=None) honors strict_picklists pre-flight."""
    api, client = _api()
    with pytest.raises(PicklistResolutionError):
        RecordSet(client, "alerts").upsert({"severity": "Nope", "name": "x"}, strict_picklists=True)
    assert client.post_calls == []


def test_recordset_get_or_create_strict_raises_on_miss():
    api, client = _api()
    with pytest.raises(PicklistResolutionError):
        RecordSet(client, "alerts").get_or_create(
            {"severity": "Nope", "name": "x", "uuid": "u1"},
            key="name",
            strict_picklists=True,
        )
    # The lookup query ran (POST /api/query/alerts), but the create half never
    # fired - strict raised before the POST /api/3/alerts.
    create_posts = [c for c in client.post_calls if c[0] == "/api/3/alerts"]
    assert create_posts == []


# --- reverse_resolve_record_fields (read side) ------------------------------
def test_reverse_resolve_record_fields():
    api, _ = _api()
    out = api.reverse_resolve_record_fields(
        "alerts",
        {"name": "x", "severity": "/api/3/picklists/sev-high", "status": "/api/3/picklists/st-open"},
    )
    assert out == {"name": "x", "severity": "High", "status": "Open"}


def test_reverse_resolve_record_fields_multi_select():
    api, _ = _api()
    out = api.reverse_resolve_record_fields(
        "alerts", {"severity": ["/api/3/picklists/sev-high", "/api/3/picklists/sev-low"]}
    )
    assert out["severity"] == ["High", "Low"]


def test_reverse_resolve_record_fields_unknown_iri_passthrough():
    """An IRI the picklist catalog doesn't know (deleted item) stays as-is."""
    api, _ = _api()
    out = api.reverse_resolve_record_fields("alerts", {"severity": "/api/3/picklists/ghost"})
    assert out["severity"] == "/api/3/picklists/ghost"


def test_reverse_resolve_record_fields_expanded_dict():
    """The wire shape on 8.0: picklist fields arrive as expanded objects."""
    api, _ = _api()
    out = api.reverse_resolve_record_fields(
        "alerts",
        {
            "name": "x",
            "severity": {
                "@id": "/api/3/picklists/sev-high",
                "@type": "Picklist",
                "itemValue": "High",
                "uuid": "sev-high",
            },
        },
    )
    assert out["severity"] == "High"


def test_reverse_resolve_record_fields_non_picklist_expanded_ref_untouched():
    """An expanded *relationship* object (no itemValue) is not a picklist value."""
    api, _ = _api()
    ref = {"@id": "/api/3/users/u1", "@type": "User", "name": "admin"}
    out = api.reverse_resolve_record_fields("alerts", {"assignedTo": ref})
    assert out["assignedTo"] == ref


def test_reverse_resolve_record_fields_no_iris_skips_metadata():
    """A record with no picklist IRIs returns unchanged without the metadata lookup."""
    api, client = _api()
    out = api.reverse_resolve_record_fields("alerts", {"name": "x", "uuid": "u1"})
    assert out == {"name": "x", "uuid": "u1"}
    assert [c for c in client.get_calls if "staging_model_metadatas" in c[0]] == []


# --- RecordSet read-side integration ---------------------------------------
class _ReadFakeClient(FakeClient):
    """FakeClient that can also serve record endpoints from a responses dict."""

    def __init__(self, responses=None):
        super().__init__()
        self.responses = responses or {}

    def get(self, endpoint, params=None, **kwargs):
        if endpoint in self.responses:
            return self.responses[endpoint]
        return super().get(endpoint, params, **kwargs)

    def post(self, endpoint, data=None, params=None, **kwargs):
        if endpoint in self.responses:
            return self.responses[endpoint]
        return super().post(endpoint, data, params, **kwargs)


def _record_client(responses):
    client = _ReadFakeClient(responses)
    client.picklists = PicklistsAPI(client)
    return client


_LIST_RESP = {
    "hydra:member": [
        {
            "uuid": "u1",
            "name": "x",
            "severity": "/api/3/picklists/sev-high",
            "status": "/api/3/picklists/st-open",
        }
    ],
    "hydra:totalItems": 1,
}


def test_recordset_list_resolves_picklists_by_default():
    client = _record_client({"/api/3/alerts": _LIST_RESP})
    row = RecordSet(client, "alerts").list().members[0]
    assert row.severity == "High"
    assert row.status == "Open"


def test_recordset_list_resolution_opt_out():
    client = _record_client({"/api/3/alerts": _LIST_RESP})
    row = RecordSet(client, "alerts").list(resolve_picklists=False).members[0]
    assert row.severity == "/api/3/picklists/sev-high"
    assert row.status == "/api/3/picklists/st-open"


def test_recordset_get_resolves_picklists_by_default():
    client = _record_client({"/api/3/alerts/u1": _LIST_RESP["hydra:member"][0]})
    rec = RecordSet(client, "alerts").get("u1")
    assert rec.severity == "High"


def test_recordset_query_resolves_picklists_by_default():
    client = _record_client({"/api/query/alerts": _LIST_RESP})
    row = RecordSet(client, "alerts").filter(Query()).members[0]
    assert row.severity == "High"


def test_recordset_create_response_resolves_picklists():
    client = _record_client({"/api/3/alerts": _LIST_RESP["hydra:member"][0]})
    rec = RecordSet(client, "alerts").create({"name": "x", "severity": "High"})
    assert rec.severity == "High"
