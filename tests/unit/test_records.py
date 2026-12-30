"""Unit tests for the generic RecordSet CRUD layer."""

import pytest

from pyfsr import Query, RecordSet
from pyfsr.records import resolve_record_path


class _NoopPicklists:
    """Identity picklist resolver, no HTTP call.

    create/update/upsert resolve picklists by default now; these tests exercise
    write *mechanics*, so resolution is a passthrough that doesn't perturb the
    recorded call sequence. The read-side mirror is a passthrough too.
    """

    def resolve_record_fields(self, module, fields, **kwargs):
        return fields

    def reverse_resolve_record_fields(self, module, data):
        return data


class FakeClient:
    """Records get/post/put/delete calls and returns scripted responses."""

    def __init__(self, responses=None, playbooks=None):
        self.calls = []
        self.responses = responses or {}
        self.picklists = _NoopPicklists()
        self.playbooks = playbooks

    def get(self, endpoint, params=None, **kwargs):
        self.calls.append(("GET", endpoint, params, None))
        return self._resp(endpoint)

    def post(self, endpoint, data=None, params=None, **kwargs):
        self.calls.append(("POST", endpoint, params, data))
        return self._resp(endpoint)

    def put(self, endpoint, data=None, params=None, **kwargs):
        self.calls.append(("PUT", endpoint, params, data))
        return data if data is not None else self._resp(endpoint)

    def delete(self, endpoint, params=None, **kwargs):
        self.calls.append(("DELETE", endpoint, params, None))
        return None

    def request(self, method, endpoint, params=None, data=None, **kwargs):
        self.calls.append((method, endpoint, params, data))
        return _FakeResponse(self.responses.get(endpoint) if isinstance(self.responses, dict) else None)

    def _resp(self, endpoint):
        if callable(self.responses):
            return self.responses(endpoint)
        return self.responses.get(endpoint, {"hydra:member": []})


class _FakeResponse:
    """Minimal stand-in for requests.Response (only what delete_by_query reads)."""

    def __init__(self, json_data):
        self._json = json_data
        self.content = b"{}" if json_data is not None else b""
        self.headers = {"Content-Type": "application/json"} if json_data is not None else {}

    def json(self):
        return self._json


# -- path resolution --------------------------------------------------------
def test_resolve_record_path_uuid():
    assert resolve_record_path("alerts", "abc-123") == "/api/3/alerts/abc-123"


def test_resolve_record_path_iri_passthrough():
    assert resolve_record_path("alerts", "/api/3/alerts/abc") == "/api/3/alerts/abc"


def test_resolve_record_path_module_colon_shorthand():
    assert resolve_record_path("alerts", "incidents:xyz") == "/api/3/incidents/xyz"


# -- reads ------------------------------------------------------------------
def test_get_by_uuid():
    client = FakeClient({"/api/3/incidents/u1": {"uuid": "u1"}})
    rec = RecordSet(client, "incidents").get("u1")
    assert rec["uuid"] == "u1"  # dict-compatible access on the typed model
    assert rec.uuid == "u1"
    assert client.calls[0] == ("GET", "/api/3/incidents/u1", None, None)
    # raw=True returns the plain dict
    assert RecordSet(client, "incidents").get("u1", raw=True) == {"uuid": "u1"}


def test_get_many_concurrent_ordered():
    client = FakeClient(
        {
            "/api/3/incidents/u1": {"uuid": "u1"},
            "/api/3/incidents/u2": {"uuid": "u2"},
            "/api/3/incidents/u3": {"uuid": "u3"},
        }
    )
    out = RecordSet(client, "incidents").get_many(["u1", "u2", "u3"], raw=True)
    # results ordered like the input refs regardless of thread completion order
    assert out == [{"uuid": "u1"}, {"uuid": "u2"}, {"uuid": "u3"}]


def test_get_many_empty():
    client = FakeClient()
    assert RecordSet(client, "incidents").get_many([]) == []


def test_get_with_relationships():
    client = FakeClient()
    RecordSet(client, "incidents").get("u1", relationships=True)
    assert client.calls[0] == ("GET", "/api/3/incidents/u1", {"$relationships": "true"}, None)


def test_list_sets_limit_and_page():
    client = FakeClient({"/api/3/alerts": {"hydra:member": [1, 2], "hydra:totalItems": 2}})
    page = RecordSet(client, "alerts").list(limit=10, page=2)
    assert page.members == [1, 2]
    assert page.total == 2
    assert client.calls[0] == ("GET", "/api/3/alerts", {"$limit": 10, "$page": 2}, None)


def test_list_refuses_a_dollar_filter_param():
    """GET /api/3/<module> has no $filter parameter: the appliance silently
    ignores it (live-verified: even "uuid eq <a real uuid>" returns every row).
    pyfsr refuses it instead of passing through a silent false result."""
    client = FakeClient({"/api/3/incidents": {"hydra:member": [], "hydra:totalItems": 0}})
    with pytest.raises(ValueError, match=r"no \$filter parameter"):
        RecordSet(client, "incidents").list(params={"$filter": "name like 'CASE-000%'"})
    assert client.calls == []  # refused before anything reached the wire


def test_list_accepts_the_get_native_field_op_params():
    """The GET-native URL-param grammar (field$op=value) passes through."""
    client = FakeClient({"/api/3/incidents": {"hydra:member": [], "hydra:totalItems": 0}})
    RecordSet(client, "incidents").list(params={"name$like": "%case-000%"})
    assert client.calls[0][2]["name$like"] == "%case-000%"


def test_record_module_list_refuses_a_dollar_filter_param():
    from pyfsr.api._record_module import RecordModuleAPI

    class _M(RecordModuleAPI):
        module = "incidents"

    client = FakeClient()
    client.picklists = _NoopPicklists()
    with pytest.raises(ValueError, match=r"no \$filter parameter"):
        _M(client).list(params={"$filter": "name like 'CASE-000%'"})
    assert client.calls == []


def test_refuse_get_filter_message_names_the_working_alternatives():
    from pyfsr.records import refuse_get_filter

    with pytest.raises(ValueError, match="Query\\(\\)") as exc:
        refuse_get_filter({"$filter": "x"}, "incidents")
    msg = str(exc.value)
    assert "query(" in msg  # the POST DSL surface
    assert "name$like" in msg  # the GET-native grammar


def test_search_adds_search_param():
    client = FakeClient()
    RecordSet(client, "alerts").search("malware", limit=5)
    method, endpoint, params, _ = client.calls[0]
    assert params["$search"] == "malware"
    assert params["$limit"] == 5


def test_query_posts_to_query_endpoint():
    client = FakeClient({"/api/query/incidents": {"hydra:member": [{"uuid": "x"}], "hydra:totalItems": 1}})
    q = Query().eq("status.itemValue", "Open").limit(50)
    page = RecordSet(client, "incidents").query(q)
    method, endpoint, params, data = client.calls[0]
    assert (method, endpoint) == ("POST", "/api/query/incidents")
    assert data["filters"][0]["operator"] == "eq"
    # limit/page travel as $-params, NOT in the body (FSR ignores body limit).
    assert "limit" not in data
    assert params == {"$page": 1, "$limit": 50}
    assert page.members[0]["uuid"] == "x"


def test_query_honors_the_querys_own_page():
    """Query().page(n) reaches the wire as $page.

    _page used to be written and never read, so the documented
    `.filter(q.limit(30).page(2))` pagination silently returned page 1.
    """
    client = FakeClient({"/api/query/alerts": {"hydra:member": [], "hydra:totalItems": 0}})
    RecordSet(client, "alerts").query(Query().eq("name", "x").page(2))
    assert client.calls[0][2]["$page"] == 2


def test_query_explicit_page_arg_wins_over_the_querys_page():
    client = FakeClient({"/api/query/alerts": {"hydra:member": [], "hydra:totalItems": 0}})
    RecordSet(client, "alerts").query(Query().eq("name", "x").page(2), page=5)
    assert client.calls[0][2]["$page"] == 5


def test_iterate_ignores_the_querys_page_and_walks_from_one():
    """iterate() controls paging itself; .page(n) on the query must not pin it."""
    seen_pages = []
    client = FakeClient()

    def post(endpoint, data=None, params=None, **kwargs):
        seen_pages.append(params["$page"])
        return {"hydra:member": [{"i": seen_pages[-1]}]}

    client.post = post
    out = list(RecordSet(client, "alerts").iterate(Query().eq("x", 1).page(3), page_size=1, max_records=2))
    assert len(out) == 2
    assert seen_pages == [1, 2]


def test_iterate_walks_pages_via_query():
    pages = {
        1: {"hydra:member": [{"i": 1}, {"i": 2}]},
        2: {"hydra:member": [{"i": 3}]},
    }
    seen_pages = []

    def responder(endpoint):
        return None  # unused; overridden below

    client = FakeClient()

    def post(endpoint, data=None, params=None, **kwargs):
        page = params["$page"]
        seen_pages.append(page)
        assert params["$limit"] == 2  # page_size drives $limit
        return pages.get(page, {"hydra:member": []})

    client.post = post
    out = list(RecordSet(client, "incidents").iterate(Query().eq("x", 1), page_size=2))
    assert [r["i"] for r in out] == [1, 2, 3]
    assert seen_pages == [1, 2]


def test_iterate_without_query_uses_list_endpoint():
    pages = {1: {"hydra:member": [{"i": 1}]}, 2: {"hydra:member": []}}
    client = FakeClient()

    def get(endpoint, params=None, **kwargs):
        return pages.get(params["$page"], {"hydra:member": []})

    client.get = get
    out = list(RecordSet(client, "alerts").iterate(page_size=1))
    assert [r["i"] for r in out] == [1]


# -- writes -----------------------------------------------------------------
def test_create():
    client = FakeClient({"/api/3/alerts": {"uuid": "new"}})
    rec = RecordSet(client, "alerts").create({"name": "x"})
    assert client.calls[0] == ("POST", "/api/3/alerts", None, {"name": "x"})
    assert rec["uuid"] == "new"


def test_update_uses_put():
    client = FakeClient()
    RecordSet(client, "alerts").update("u1", {"severity": "High"})
    assert client.calls[0] == ("PUT", "/api/3/alerts/u1", None, {"severity": "High"})


def test_delete():
    client = FakeClient()
    RecordSet(client, "alerts").delete("u1")
    assert client.calls[0] == ("DELETE", "/api/3/alerts/u1", None, None)


# -- P4: safe deletes + recycle ---------------------------------------------
def test_hard_delete_sets_param():
    client = FakeClient()
    RecordSet(client, "alerts").delete("u1", hard=True)
    assert client.calls[0] == ("DELETE", "/api/3/alerts/u1", {"$hardDelete": "true"}, None)


def test_delete_module_colon_and_iri():
    client = FakeClient()
    RecordSet(client, "alerts").delete("incidents:x")
    RecordSet(client, "alerts").delete("/api/3/alerts/y", hard=True)
    assert client.calls[0] == ("DELETE", "/api/3/incidents/x", None, None)
    assert client.calls[1] == ("DELETE", "/api/3/alerts/y", {"$hardDelete": "true"}, None)


@pytest.mark.parametrize("bad", ["", "   ", None])
def test_delete_rejects_blank_ref(bad):
    client = FakeClient()
    with pytest.raises(ValueError):
        RecordSet(client, "alerts").delete(bad)
    assert client.calls == []  # never reaches the wire


def test_delete_by_query_sends_delete_with_filter_body():
    client = FakeClient()
    q = Query().eq("severity.itemValue", "Low")
    RecordSet(client, "alerts").delete_by_query(q)
    method, endpoint, params, data = client.calls[0]
    assert method == "DELETE"
    assert endpoint == "/api/3/delete-with-query/alerts"
    assert params is None
    assert data["filters"]  # the filter is carried in the body


def test_delete_by_query_hard_sets_param_and_returns_json():
    client = FakeClient({"/api/3/delete-with-query/alerts": {"deleted": 3}})
    out = RecordSet(client, "alerts").delete_by_query(
        {"logic": "AND", "filters": [{"field": "name", "operator": "eq", "value": "x"}]},
        hard=True,
    )
    assert out == {"deleted": 3}
    assert client.calls[0][2] == {"$hardDelete": "true"}


def test_delete_by_query_rejects_empty_filters():
    client = FakeClient()
    with pytest.raises(ValueError, match="non-empty 'filters'"):
        RecordSet(client, "alerts").delete_by_query({"logic": "AND", "filters": []})
    assert client.calls == []  # never reaches the wire


def test_delete_many_resolves_refs_to_uuid_in_filter():
    client = FakeClient({"/api/3/delete-with-query/alerts": {"deleted": 3}})
    out = RecordSet(client, "alerts").delete_many(
        ["u1", "/api/3/alerts/u2", "alerts:u3"],
    )
    method, endpoint, params, data = client.calls[0]
    assert method == "DELETE"
    assert endpoint == "/api/3/delete-with-query/alerts"
    assert params is None
    assert data["filters"][0]["operator"] == "in"
    assert data["filters"][0]["value"] == ["u1", "u2", "u3"]
    assert out == {"deleted": 3}


def test_delete_many_hard_sets_param():
    client = FakeClient()
    RecordSet(client, "alerts").delete_many(["u1"], hard=True)
    assert client.calls[0][2] == {"$hardDelete": "true"}


def test_delete_many_empty_refs_is_noop():
    client = FakeClient()
    assert RecordSet(client, "alerts").delete_many([]) is None
    assert client.calls == []


def test_delete_many_rejects_empty_ref_like_delete_does():
    client = FakeClient()
    with pytest.raises(ValueError, match="delete_many"):
        RecordSet(client, "alerts").delete_many(["u1", ""])
    assert client.calls == []


def test_restore_clears_deleted_at_and_puts():
    deleted = {"@id": "/api/3/alerts/u1", "uuid": "u1", "name": "x", "deletedAt": 1234.5}
    client = FakeClient({"/api/3/alerts/u1": deleted})
    rec = RecordSet(client, "alerts").restore("u1", raw=True)
    get_call, put_call = client.calls
    assert get_call == ("GET", "/api/3/alerts/u1", {"$showDeleted": "true"}, None)
    method, endpoint, params, data = put_call
    assert (method, endpoint, params) == ("PUT", "/api/3/alerts/u1", {"$showDeleted": "true"})
    assert data["deletedAt"] is None
    assert data["uuid"] == "u1"  # full prior body preserved
    assert rec["deletedAt"] is None


def test_restore_rejects_blank_ref():
    client = FakeClient()
    with pytest.raises(ValueError):
        RecordSet(client, "alerts").restore("")


# -- link / unlink -----------------------------------------------------------
def test_link_puts_link_body_with_resolved_iri():
    client = FakeClient({"/api/3/alerts/a1": {"uuid": "a1"}})
    RecordSet(client, "alerts").link("a1", "assets", "assets:x1")
    method, endpoint, params, data = client.calls[0]
    assert (method, endpoint, params) == ("PUT", "/api/3/alerts/a1", None)
    assert data == {"__link": {"assets": ["/api/3/assets/x1"]}}


def test_link_accepts_list_of_related_and_full_iri():
    client = FakeClient({"/api/3/alerts/a1": {"uuid": "a1"}})
    RecordSet(client, "alerts").link("a1", "assets", ["assets:x1", "/api/3/assets/x2"])
    _, _, _, data = client.calls[0]
    assert data == {"__link": {"assets": ["/api/3/assets/x1", "/api/3/assets/x2"]}}


def test_unlink_puts_unlink_body():
    client = FakeClient({"/api/3/alerts/a1": {"uuid": "a1"}})
    RecordSet(client, "alerts").unlink("a1", "assets", "assets:x1")
    method, endpoint, params, data = client.calls[0]
    assert (method, endpoint, params) == ("PUT", "/api/3/alerts/a1", None)
    assert data == {"__unlink": {"assets": ["/api/3/assets/x1"]}}


def test_link_rejects_bare_uuid_for_related():
    client = FakeClient({"/api/3/alerts/a1": {"uuid": "a1"}})
    with pytest.raises(ValueError):
        RecordSet(client, "alerts").link("a1", "assets", "x1")


def test_link_rejects_blank_ref():
    client = FakeClient()
    with pytest.raises(ValueError):
        RecordSet(client, "alerts").link("", "assets", "assets:x1")


# -- P4: show_deleted plumbing ----------------------------------------------
def test_get_show_deleted_param():
    client = FakeClient({"/api/3/alerts/u1": {"uuid": "u1"}})
    RecordSet(client, "alerts").get("u1", show_deleted=True)
    assert client.calls[0] == ("GET", "/api/3/alerts/u1", {"$showDeleted": "true"}, None)


def test_list_show_deleted_param():
    client = FakeClient()
    RecordSet(client, "alerts").list(show_deleted=True)
    _, endpoint, params, _ = client.calls[0]
    assert endpoint == "/api/3/alerts"
    assert params["$showDeleted"] == "true"


def test_query_show_deleted_param_and_body():
    client = FakeClient()
    RecordSet(client, "alerts").query(Query().limit(5), show_deleted=True)
    method, endpoint, params, data = client.calls[0]
    assert method == "POST"
    assert params["$showDeleted"] == "true"
    assert data["showDeleted"] is True


def test_records_accessor_on_client(mock_client):
    rs = mock_client.records("alerts")
    assert isinstance(rs, RecordSet)
    assert rs.module == "alerts"


# -- upsert / bulk_upsert ---------------------------------------------------
def test_upsert_posts_to_upsert_path():
    client = FakeClient({"/api/3/upsert/alerts": {"uuid": "u9", "name": "x"}})
    rec = RecordSet(client, "alerts").upsert({"name": "x"})
    assert client.calls[0] == ("POST", "/api/3/upsert/alerts", None, {"name": "x"})
    assert rec["uuid"] == "u9"


# -- get_or_create ----------------------------------------------------------
def test_get_or_create_returns_existing_with_false():
    existing = {"uuid": "u1", "name": "Alert A", "alias": "alert_a"}
    client = FakeClient({"/api/query/alerts": {"hydra:member": [existing], "hydra:totalItems": 1}})
    rec, created = RecordSet(client, "alerts").get_or_create({"name": "Alert A", "alias": "alert_a"}, key="alias")
    assert created is False
    assert rec["uuid"] == "u1"
    assert rec["alias"] == "alert_a"


def test_get_or_create_creates_when_missing():
    client = FakeClient(
        {
            "/api/query/alerts": {"hydra:member": [], "hydra:totalItems": 0},
            "/api/3/alerts": {"uuid": "new-uuid", "name": "Alert B", "alias": "alert_b"},
        }
    )
    rec, created = RecordSet(client, "alerts").get_or_create({"name": "Alert B", "alias": "alert_b"}, key="alias")
    assert created is True
    assert rec["uuid"] == "new-uuid"
    # Verify it queried first, then created
    assert client.calls[0][0] == "POST"  # query call
    assert client.calls[1][0] == "POST"  # create call


def test_get_or_create_with_multiple_keys():
    client = FakeClient(
        {
            "/api/query/alerts": {"hydra:member": [], "hydra:totalItems": 0},
            "/api/3/alerts": {"uuid": "new", "severity": "High", "source": "api"},
        }
    )
    rec, created = RecordSet(client, "alerts").get_or_create(
        {"severity": "High", "source": "api", "name": "Test"}, key=["severity", "source"]
    )
    assert created is True
    # Should have queried with both keys
    _, _, _, query_data = client.calls[0]
    assert len(query_data["filters"]) == 2


def test_get_or_create_rejects_missing_key_field():
    client = FakeClient()
    with pytest.raises(ValueError, match="key field 'alias' to be present"):
        RecordSet(client, "alerts").get_or_create(
            {"name": "Alert"},  # missing 'alias'
            key="alias",
        )


def test_get_or_create_with_raw_returns_plain_dict():
    existing = {"uuid": "u1", "name": "x"}
    client = FakeClient({"/api/query/alerts": {"hydra:member": [existing], "hydra:totalItems": 1}})
    rec, created = RecordSet(client, "alerts").get_or_create({"name": "x"}, key="name", raw=True)
    assert isinstance(rec, dict)
    assert created is False


# -- upsert with key --------------------------------------------------------
def test_upsert_with_key_uses_get_or_create():
    client = FakeClient(
        {
            "/api/query/alerts": {"hydra:member": [], "hydra:totalItems": 0},
            "/api/3/alerts": {"uuid": "new", "alias": "alert_x", "name": "Alert X"},
        }
    )
    rec = RecordSet(client, "alerts").upsert({"alias": "alert_x", "name": "Alert X"}, key="alias")
    assert rec["uuid"] == "new"


def test_upsert_with_key_updates_existing():
    existing = {"uuid": "u1", "alias": "alert_a", "name": "Old Name"}
    client = FakeClient(
        {
            "/api/query/alerts": {"hydra:member": [existing], "hydra:totalItems": 1},
            "/api/3/alerts/u1": {"uuid": "u1", "alias": "alert_a", "name": "New Name"},
        }
    )
    rec = RecordSet(client, "alerts").upsert({"alias": "alert_a", "name": "New Name"}, key="alias")
    # Should have queried, found it, then updated
    calls_by_method = {c[0]: c for c in client.calls}
    assert "POST" in calls_by_method  # query
    assert "PUT" in calls_by_method  # update
    assert rec["name"] == "New Name"


def test_upsert_without_key_uses_natural_key_endpoint():
    client = FakeClient({"/api/3/upsert/alerts": {"uuid": "u1", "name": "x"}})
    RecordSet(client, "alerts").upsert({"name": "x"})
    # Should hit the /api/3/upsert/ endpoint, not query-then-update
    assert client.calls[0] == ("POST", "/api/3/upsert/alerts", None, {"name": "x"})


# -- create_and_wait (bonus feature) ----------------------------------------
def test_create_and_wait_creates_and_polls_playbook(monkeypatch):
    """create_and_wait creates a record and waits for on-create playbook to finish."""
    monkeypatch.setattr("time.sleep", lambda _: None)
    monkeypatch.setattr("time.monotonic", lambda: 0.0)

    # Mock playbooks API
    class FakePlaybooksAPI:
        def wait_for_run(self, playbook=None, playbook_uuid=None, since=None, timeout=None, poll_interval=None):
            return {
                "task_id": "t1",
                "name": "Auto Investigate",
                "status": "finished",
                "error_message": None,
                "pk": "r1",
            }

    client = FakeClient({"/api/3/alerts": {"uuid": "new-alert", "name": "Test Alert"}})
    client.playbooks = FakePlaybooksAPI()

    rec, run = RecordSet(client, "alerts").create_and_wait(
        {"name": "Test Alert"},
        playbook="Auto Investigate",
        timeout=30,
    )
    assert rec["uuid"] == "new-alert"
    assert run["status"] == "finished"


def test_create_and_wait_raises_without_playbooks_api():
    """create_and_wait raises RuntimeError if client.playbooks is missing."""
    client = FakeClient({"/api/3/alerts": {"uuid": "new", "name": "x"}})
    client.playbooks = None  # Simulate missing playbooks API

    with pytest.raises(RuntimeError, match="playbooks API"):
        RecordSet(client, "alerts").create_and_wait(
            {"name": "x"},
            playbook="Some PB",
        )


def test_upsert_raw_returns_plain_dict():
    client = FakeClient({"/api/3/upsert/alerts": {"uuid": "u9"}})
    assert RecordSet(client, "alerts").upsert({"name": "x"}, raw=True) == {"uuid": "u9"}


def test_bulk_upsert_posts_list_and_returns_raw():
    client = FakeClient({"/api/3/bulkupsert/workflow_collections": {"hydra:member": [1, 2]}})
    rows = [{"name": "a"}, {"name": "b"}]
    out = RecordSet(client, "workflow_collections").bulk_upsert(rows)
    method, endpoint, _params, data = client.calls[0]
    assert (method, endpoint) == ("POST", "/api/3/bulkupsert/workflow_collections")
    assert data == rows
    assert out == {"hydra:member": [1, 2]}


def test_bulk_upsert_parse_true_splits_success_and_failure():
    """Shape live-verified against FortiSOAR 8.0.0-6034: {"success": [<record>,
    ...], "failure": [<raw error string>, ...]}."""
    from pyfsr.records import BulkUpsertResult

    raw_response = {
        "success": [
            {"@id": "/api/3/alerts/aaa", "name": "row 1"},
            {"@id": "/api/3/alerts/bbb", "name": "row 2"},
        ],
        "failure": [
            "POST method for object at index #2 in the request payload failed "
            'with error: {"type":"UnexpectedValueException","message":"FSR_CH_0000001 : '
            "The \\u0022severity\\u0022 field is required to have a value from the "
            "\\u0022Severity\\u0022 picklist. However, the provided value does not match "
            'any of the options listed in the specified picklist."}'
        ],
    }
    client = FakeClient({"/api/3/bulkupsert/alerts": raw_response})
    rows = [{"name": "row 1"}, {"name": "row 2"}, {"name": "row 3", "severity": "bogus"}]

    result = RecordSet(client, "alerts").bulk_upsert(rows, parse=True)

    assert isinstance(result, BulkUpsertResult)
    assert result.ok is False
    assert len(result) == 3
    assert [s["name"] for s in result.succeeded] == ["row 1", "row 2"]
    assert len(result.failed) == 1
    assert result.failed[0].index == 2
    assert "severity" in result.failed[0].message
    assert result.raw == raw_response


def test_bulk_upsert_parse_true_all_succeeded_is_ok():
    from pyfsr.records import BulkUpsertResult

    raw_response = {"success": [{"@id": "/api/3/alerts/aaa", "name": "row 1"}], "failure": []}
    client = FakeClient({"/api/3/bulkupsert/alerts": raw_response})

    result = RecordSet(client, "alerts").bulk_upsert([{"name": "row 1"}], parse=True)

    assert isinstance(result, BulkUpsertResult)
    assert result.ok is True
    assert result.failed == []
    assert len(result.succeeded) == 1


def test_bulk_upsert_parse_true_normalizes_a_bare_all_success_collection():
    """Live-verified on 8.0.1: an all-success bulkupsert answers a bare
    hydra:Collection (no success/failure keys) instead of the multi-status
    envelope a partial batch gets. bulk_insert already normalized that shape;
    bulk_upsert reported 0 succeeded while every row landed."""
    raw_response = {
        "@type": "hydra:Collection",
        "hydra:member": [{"@id": "/api/3/alerts/aaa", "name": "row 1"}],
        "hydra:totalItems": 1,
    }
    client = FakeClient({"/api/3/bulkupsert/alerts": raw_response})

    result = RecordSet(client, "alerts").bulk_upsert([{"name": "row 1"}], parse=True)

    assert result.ok is True
    assert [s["name"] for s in result.succeeded] == ["row 1"]
    assert result.failed == []
    assert result.raw["success"] == raw_response["hydra:member"]


# -- bulk_insert --------------------------------------------------------------
def test_bulk_insert_posts_list_and_returns_raw():
    client = FakeClient({"/api/3/insert/workflow_collections": {"hydra:member": [1, 2]}})
    rows = [{"name": "a"}, {"name": "b"}]
    out = RecordSet(client, "workflow_collections").bulk_insert(rows)
    method, endpoint, _params, data = client.calls[0]
    assert (method, endpoint) == ("POST", "/api/3/insert/workflow_collections")
    assert data == {"data": rows}
    assert out == {"hydra:member": [1, 2]}


def test_bulk_insert_parse_true_splits_success_and_failure():
    from pyfsr.records import BulkUpsertResult

    raw_response = {
        "success": [{"@id": "/api/3/alerts/aaa", "name": "row 1"}],
        "failure": [
            "POST method for object at index #1 in the request payload failed "
            'with error: {"type":"UniqueConstraintViolationException","message":"duplicate key"}'
        ],
    }
    client = FakeClient({"/api/3/insert/alerts": raw_response})
    rows = [{"name": "row 1"}, {"name": "row 1 (dup)"}]

    result = RecordSet(client, "alerts").bulk_insert(rows, parse=True)

    assert isinstance(result, BulkUpsertResult)
    assert result.ok is False
    assert [s["name"] for s in result.succeeded] == ["row 1"]
    assert len(result.failed) == 1
    assert result.failed[0].index == 1


def test_bulk_insert_parse_true_normalizes_all_succeeded_hydra_collection():
    """All-succeeded responses come back as a bare hydra:Collection (live-verified
    on FortiSOAR 8.0.0-6034), unlike the {"success": [...], "failure": [...]}
    envelope a partial failure gets - both must parse to the same result shape."""
    from pyfsr.records import BulkUpsertResult

    raw_response = {
        "@type": "hydra:Collection",
        "hydra:member": [
            {"@id": "/api/3/alerts/aaa", "name": "row 1"},
            {"@id": "/api/3/alerts/bbb", "name": "row 2"},
        ],
    }
    client = FakeClient({"/api/3/insert/alerts": raw_response})

    result = RecordSet(client, "alerts").bulk_insert([{"name": "row 1"}, {"name": "row 2"}], parse=True)

    assert isinstance(result, BulkUpsertResult)
    assert result.ok is True
    assert result.failed == []
    assert [s["name"] for s in result.succeeded] == ["row 1", "row 2"]


def test_bulk_upsert_failure_from_raw_handles_unmatched_shape():
    """A future FortiSOAR message format that doesn't carry 'index #N' degrades
    to index=None rather than raising."""
    from pyfsr.records import BulkUpsertFailure

    failure = BulkUpsertFailure.from_raw("some unrelated error format")
    assert failure.index is None
    assert failure.message == "some unrelated error format"


# -- comments ---------------------------------------------------------------
def test_comments_scopes_to_record_path():
    c = FakeClient({"/api/3/alerts/abc-123/comments": {"hydra:member": [{"id": "c1"}]}})
    rs = RecordSet(c, "alerts")
    out = rs.comments("abc-123", limit=10, orderby="-createDate")
    assert out == [{"id": "c1"}]
    method, endpoint, params, _ = c.calls[-1]
    assert method == "GET" and endpoint == "/api/3/alerts/abc-123/comments"
    assert params["$limit"] == 10 and params["$orderby"] == "-createDate"


# --- aggregate() ----------------------------------------------------------


def test_aggregate_builds_groupby_count_body():
    rows = [{"name": "cybersponse.action", "total": 390}]
    client = FakeClient(responses={"/api/query/workflows": {"hydra:member": rows}})
    out = RecordSet(client, "workflows").aggregate(group_by="triggerStep.stepType.name", count=True)
    # Rows are typed AggregateRow now, but stay dict-compatible.
    assert [r.to_dict() for r in out] == rows
    assert out[0]["name"] == "cybersponse.action"
    assert out[0].value("total") == 390
    method, endpoint, params, data = client.calls[-1]
    assert (method, endpoint) == ("POST", "/api/query/workflows")
    assert data["aggregates"] == [
        {"operator": "groupby", "field": "triggerStep.stepType.name", "alias": "name"},
        {"operator": "countdistinct", "field": "*", "alias": "total"},
    ]


def test_aggregate_many_fans_out_per_module():
    from pyfsr.client import FortiSOAR

    client = FakeClient(
        responses={
            "/api/query/alerts": {"hydra:member": [{"itemValue": "high", "total": 7}]},
            "/api/query/incidents": {"hydra:member": [{"total": 3}]},
        }
    )
    # aggregate_many only needs ``records`` + ``post`` from the client.
    client.records = lambda module: RecordSet(client, module)  # type: ignore[attr-defined]
    out = FortiSOAR.aggregate_many(
        client,
        {
            "alerts": {"group_by": "severity.itemValue", "count": True},
            "incidents": {"count": True},
        },
    )
    assert set(out) == {"alerts", "incidents"}
    assert out["alerts"][0].value("total") == 7
    assert out["incidents"][0]["total"] == 3


def test_aggregate_many_isolates_failures():
    from pyfsr.client import FortiSOAR

    client = FakeClient(responses={"/api/query/alerts": {"hydra:member": [{"total": 1}]}})
    client.records = lambda module: RecordSet(client, module)  # type: ignore[attr-defined]
    # A bad spec (no group_by/metrics/count) raises inside aggregate → empty list,
    # without sinking the sibling module.
    out = FortiSOAR.aggregate_many(client, {"alerts": {"count": True}, "broken": {}})
    assert out["alerts"][0]["total"] == 1
    assert out["broken"] == []


def test_aggregate_metrics_and_filters():
    client = FakeClient(responses={"/api/query/alerts": {"hydra:member": []}})
    RecordSet(client, "alerts").aggregate(
        group_by=["severity.itemValue", "status.itemValue"],
        metrics=[("count", "*", "cnt")],
        filters=[{"field": "isActive", "operator": "eq", "value": True}],
        search="phish",
        limit=100,
    )
    _, _, params, data = client.calls[-1]
    assert params["$search"] == "phish"
    assert params["$limit"] == 100
    assert data["filters"] == [{"field": "isActive", "operator": "eq", "value": True}]
    ops = [(a["operator"], a["field"], a["alias"]) for a in data["aggregates"]]
    assert ops == [
        ("groupby", "severity.itemValue", "itemValue"),
        ("groupby", "status.itemValue", "itemValue"),
        ("count", "*", "cnt"),
    ]


def test_aggregate_requires_something():
    client = FakeClient()
    with pytest.raises(ValueError):
        RecordSet(client, "alerts").aggregate()
