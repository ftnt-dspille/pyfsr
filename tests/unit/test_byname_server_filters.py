"""By-name lookups send the server a ``name`` filter instead of downloading the
whole list and matching in Python.

Each test asserts two things: the filter is on the wire, and the lookup does not
ask for ``$relationships`` (which inlines every workflow of every collection).
The exact-name re-check stays, so a server that matches by substring cannot
return the wrong record.
"""

import pytest

from pyfsr.api.connectors import ConnectorsAPI
from pyfsr.api.widgets import WidgetsAPI
from pyfsr.api.workflow_collections import WorkflowCollectionsAPI
from pyfsr.exceptions import ResourceNotFoundError


class Client:
    """Records every GET and answers from a per-endpoint function of the params."""

    def __init__(self, answer):
        self.calls = []
        self._answer = answer

    def get(self, endpoint, params=None, **kw):
        self.calls.append(("GET", endpoint, dict(params or {})))
        return self._answer(endpoint, params or {})

    def post(self, endpoint, data=None, params=None, **kw):
        self.calls.append(("POST", endpoint, data))
        return {"ok": True}

    def put(self, endpoint, data=None, params=None, **kw):
        self.calls.append(("PUT", endpoint, data))
        return {"ok": True}

    def delete(self, endpoint, params=None, **kw):
        self.calls.append(("DELETE", endpoint, params))
        return {"ok": True}


def _listing_calls(client, endpoint):
    return [c for c in client.calls if c[0] == "GET" and c[1] == endpoint]


# -- workflow collections -----------------------------------------------------


def _wc_answer(endpoint, params):
    if endpoint == "/api/3/workflow_collections":
        members = [
            {"uuid": "c-1", "name": "Pack"},
            {"uuid": "c-2", "name": "Pack Extra"},  # a substring match the server might return
            {"uuid": "c-9", "name": "Other"},
        ]
        if "name" in params:
            # Simulate a server that matches by substring.
            members = [m for m in members if params["name"] in m["name"]]
        return {"hydra:member": members}
    if endpoint == "/api/3/workflow_collections/c-1":
        return {"uuid": "c-1", "name": "Pack", "workflows": []}
    return {"hydra:member": []}


def test_resolve_collection_name_is_filtered_server_side():
    c = Client(_wc_answer)
    coll = WorkflowCollectionsAPI(c)._resolve_collection("Pack")
    assert coll["uuid"] == "c-1"

    listing = _listing_calls(c, "/api/3/workflow_collections")
    assert len(listing) == 1, c.calls
    assert listing[0][2].get("name") == "Pack"
    assert "$relationships" not in listing[0][2]


def test_resolve_collection_exact_recheck_drops_substring_match():
    # The server returned "Pack Extra" for name=Pack; the exact re-check must not pick it.
    c = Client(_wc_answer)
    coll = WorkflowCollectionsAPI(c)._resolve_collection("Pack")
    assert coll["name"] == "Pack"
    detail = [call for call in c.calls if call[1] == "/api/3/workflow_collections/c-1"]
    assert detail, c.calls


def test_resolve_collection_missing_name_still_raises():
    c = Client(lambda endpoint, params: {"hydra:member": []})
    with pytest.raises(ResourceNotFoundError):
        WorkflowCollectionsAPI(c)._resolve_collection("Nope")
    assert _listing_calls(c, "/api/3/workflow_collections")[0][2].get("name") == "Nope"


def test_import_replace_looks_up_the_copy_by_name():
    c = Client(_wc_answer)
    api = WorkflowCollectionsAPI(c)
    payload = {"type": "workflow_collections", "data": [{"name": "Pack", "uuid": None, "workflows": []}]}
    api.import_export(payload, replace=True)
    listing = _listing_calls(c, "/api/3/workflow_collections")
    assert listing, c.calls
    for call in listing:
        assert call[2].get("name") == "Pack"
        assert "$relationships" not in call[2]


# -- widgets ------------------------------------------------------------------


def _widget_answer(endpoint, params):
    members = [
        {"uuid": "w-1", "name": "taskManagement", "version": "1.0.0"},
        {"uuid": "w-2", "name": "taskManagementPro", "version": "1.0.0"},
        {"uuid": "w-3", "name": "other", "version": "2.0.0"},
    ]
    if "name" in params:
        members = [m for m in members if params["name"] in m["name"]]
    return {"hydra:member": members}


def test_widgets_list_name_is_sent_to_the_server():
    c = Client(_widget_answer)
    out = WidgetsAPI(c).list(name="taskManagement")
    assert [w.uuid for w in out] == ["w-1"]
    listing = _listing_calls(c, "/api/3/widgets")
    assert listing[0][2] == {"name": "taskManagement"}


def test_widgets_list_without_name_sends_no_filter():
    c = Client(_widget_answer)
    out = WidgetsAPI(c).list()
    assert len(out) == 3
    assert _listing_calls(c, "/api/3/widgets")[0][2] == {}


def test_widgets_get_uses_the_server_filter():
    c = Client(_widget_answer)
    newest = WidgetsAPI(c).get("taskManagement")
    assert newest is not None and newest.uuid == "w-1"
    assert _listing_calls(c, "/api/3/widgets")[0][2] == {"name": "taskManagement"}


# -- connectors ---------------------------------------------------------------


def _connector_answer(endpoint, params):
    rows = [
        {"name": "imap", "version": "1.0.0", "id": 1},
        {"name": "imap-plus", "version": "1.0.0", "id": 2},
        {"name": "smtp", "version": "3.0.0", "id": 3},
    ]
    if "name" in params:
        rows = [r for r in rows if params["name"] in r["name"]]
    return {"totalItems": len(rows), "data": rows}


def test_list_configured_by_name_is_server_filtered_and_exact():
    c = Client(_connector_answer)
    api = ConnectorsAPI(c)
    out = api.list_configured(name="imap")
    assert [i.name for i in out] == ["imap"]
    calls = _listing_calls(c, "/api/integration/connectors/")
    assert calls and all(call[2].get("name") == "imap" for call in calls)


def test_list_configured_by_name_does_not_fill_the_cache():
    c = Client(_connector_answer)
    api = ConnectorsAPI(c)
    api.list_configured(name="imap")
    assert api._configured is None
    # A later unfiltered call still lists everything, unfiltered.
    full = api.list_configured()
    assert len(full) == 3
    assert "name" not in _listing_calls(c, "/api/integration/connectors/")[-1][2]


def test_list_configured_by_name_ignores_refresh_cache_for_name_only():
    c = Client(_connector_answer)
    api = ConnectorsAPI(c)
    api.list_configured()  # warm the cache with the full listing
    n_before = len(_listing_calls(c, "/api/integration/connectors/"))
    api.list_configured(name="smtp")
    assert len(_listing_calls(c, "/api/integration/connectors/")) == n_before + 1
