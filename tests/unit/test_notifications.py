"""Unit tests for NotificationsAPI -- the bell-icon system notifications.

Offline: the HTTP layer is a scripted ``FakeClient`` (no live box). Pins the
endpoint/param wire shape, the typed returns (``Notification`` /
``NotificationPurge``), and the offset-pagination behaviour of ``list()``.
"""

import json
from pathlib import Path

from pyfsr.api.notifications import NotificationsAPI, _entity_filter
from pyfsr.models._system import Notification, NotificationPurge

_ENDPOINT = "/api/rule/api/system-notification/notifications/"
_PURGE = "/api/rule/api/system-notification/purge/"
_FIXTURE = Path(__file__).parent.parent / "resources" / "mock_responses" / "notifications_list.json"


def _row(uuid, *, entity_type="tasks", read=False, content="<p>A task has been assigned to you!</p>"):
    return {
        "uuid": uuid,
        "content": content,
        "footer": [],
        "entity_type": entity_type,
        "event_type": "create",
        "entity_id": "0fca18d8-d5ef-4c68-8e79-fde919a5cc99",
        "read": read,
        "dismissible": True,
        "created_on": "2025-01-01T00:00:00Z",  # placeholder, not a capture date
        "roles": [],
        "user": "3451141c-bac6-467c-8d72-85e0fab569ce",
        "teams": [],
    }


class FakeClient:
    """Stand-in for FortiSOAR that scripts the notification POSTs.

    ``pages`` maps a requested ``offset`` to the raw envelope returned for it.
    A single-page fetch (``limit`` set) and the per-page fetches of an
    all-pages walk both look up by ``offset``, so one mapping covers both.
    """

    def __init__(self, *, pages, purge=None):
        self.pages = pages
        self.purge = purge or {"result": "System Notification purge started", "status": "started"}
        self.posts = []  # (endpoint, params)

    def post(self, endpoint, data=None, params=None, **kwargs):
        self.posts.append((endpoint, params))
        if endpoint == _PURGE:
            return self.purge
        offset = (params or {}).get("offset", 0)
        return self.pages.get(offset, {"hydra:member": [], "hydra:nextPage": None})


def _single_page(members, *, total=None):
    """A single-page hydra envelope (no next page)."""
    env = {"hydra:member": members, "hydra:nextPage": None}
    if total is not None:
        env["hydra:totalItems"] = total
    return env


def _list_calls(client):
    """The (endpoint, params) of the notification-list POSTs."""
    return [p for p in client.posts if p[0] == _ENDPOINT]


# ---------------------------------------------------------------------------
# list() -- single page (limit set)
# ---------------------------------------------------------------------------


def test_list_single_page_returns_typed_rows():
    client = FakeClient(pages={0: _single_page([_row("a"), _row("b")], total=2)})
    out = NotificationsAPI(client).list(limit=2, offset=0)
    assert len(out) == 2
    assert all(isinstance(n, Notification) for n in out)
    assert [n.uuid for n in out] == ["a", "b"]
    assert out[0].entity_type == "tasks"
    assert out[0].read is False
    assert out[0].content == "<p>A task has been assigned to you!</p>"
    # dict-compatible access stays intact
    assert out[0]["dismissible"] is True


def test_list_single_page_sends_limit_and_offset():
    client = FakeClient(pages={0: _single_page([_row("a")])})
    NotificationsAPI(client).list(limit=10, offset=4)
    ((ep, params),) = _list_calls(client)
    assert ep == _ENDPOINT
    assert params["format"] == "json"
    assert params["limit"] == 10
    assert params["offset"] == 4


def test_list_read_false_serialized_lowercase():
    client = FakeClient(pages={0: _single_page([_row("a")])})
    NotificationsAPI(client).list(limit=1, read=False)
    ((ep, params),) = _list_calls(client)
    assert params["read"] == "false"


def test_list_read_true_serialized_lowercase():
    client = FakeClient(pages={0: _single_page([_row("a")])})
    NotificationsAPI(client).list(limit=1, read=True)
    ((ep, params),) = _list_calls(client)
    assert params["read"] == "true"


def test_list_omits_read_when_none():
    client = FakeClient(pages={0: _single_page([_row("a")])})
    NotificationsAPI(client).list(limit=1)
    ((ep, params),) = _list_calls(client)
    assert "read" not in params


def test_list_entity_type_string_sent_as_in_filter():
    client = FakeClient(pages={0: _single_page([_row("a")])})
    NotificationsAPI(client).list(limit=1, entity_type="comments")
    ((ep, params),) = _list_calls(client)
    assert params["entity_type__in"] == "comments"


def test_list_entity_type_sequence_comma_joined():
    client = FakeClient(pages={0: _single_page([_row("a")])})
    NotificationsAPI(client).list(limit=1, entity_type=["approvals", "manualinput"])
    ((ep, params),) = _list_calls(client)
    assert params["entity_type__in"] == "approvals,manualinput"


def test_list_omits_entity_type_when_none():
    client = FakeClient(pages={0: _single_page([_row("a")])})
    NotificationsAPI(client).list(limit=1)
    ((ep, params),) = _list_calls(client)
    assert "entity_type__in" not in params


def test_list_search_param_forwarded():
    client = FakeClient(pages={0: _single_page([_row("a")])})
    NotificationsAPI(client).list(limit=1, search="phish")
    ((ep, params),) = _list_calls(client)
    assert params["search"] == "phish"


def test_list_omits_search_when_none():
    client = FakeClient(pages={0: _single_page([_row("a")])})
    NotificationsAPI(client).list(limit=1)
    ((ep, params),) = _list_calls(client)
    assert "search" not in params


def test_list_single_page_accepts_an_already_unwrapped_list():
    # ``_members`` tolerates a bare list (no hydra envelope) and unwraps it.
    client = FakeClient(pages={0: [_row("a"), _row("b")]})
    out = NotificationsAPI(client).list(limit=2, offset=0)
    assert [n.uuid for n in out] == ["a", "b"]


# ---------------------------------------------------------------------------
# list() -- all pages (limit is None) walks hydra:nextPage
# ---------------------------------------------------------------------------


def test_list_all_pages_walks_until_next_page_exhausted():
    client = FakeClient(
        pages={
            0: {"hydra:member": [_row("a"), _row("b")], "hydra:nextPage": "next", "hydra:itemsPerPage": 2},
            2: {"hydra:member": [_row("c"), _row("d")], "hydra:nextPage": None, "hydra:itemsPerPage": 2},
        }
    )
    out = NotificationsAPI(client).list()  # limit=None -> every page
    assert [n.uuid for n in out] == ["a", "b", "c", "d"]
    assert all(isinstance(n, Notification) for n in out)
    # walked page 0, then page 2 (advance by itemsPerPage)
    offsets = [p[1]["offset"] for p in _list_calls(client)]
    assert offsets == [0, 2]


def test_list_all_pages_stops_on_empty_page_even_if_next_page_set():
    # The loop breaks when a page has no members, regardless of nextPage.
    client = FakeClient(
        pages={
            0: {"hydra:member": [_row("a")], "hydra:nextPage": "next", "hydra:itemsPerPage": 1},
            1: {"hydra:member": [], "hydra:nextPage": "next"},
        }
    )
    out = NotificationsAPI(client).list()
    assert [n.uuid for n in out] == ["a"]
    offsets = [p[1]["offset"] for p in _list_calls(client)]
    assert offsets == [0, 1]


def test_list_all_pages_advances_by_len_when_items_per_page_absent():
    # No hydra:itemsPerPage -> advance by the page size observed.
    client = FakeClient(
        pages={
            0: {"hydra:member": [_row("a"), _row("b")], "hydra:nextPage": "next"},
            2: {"hydra:member": [_row("c")], "hydra:nextPage": None},
        }
    )
    out = NotificationsAPI(client).list()
    assert [n.uuid for n in out] == ["a", "b", "c"]
    offsets = [p[1]["offset"] for p in _list_calls(client)]
    assert offsets == [0, 2]


def test_list_all_pages_empty_inbox_is_empty_list():
    client = FakeClient(pages={0: _single_page([], total=0)})
    out = NotificationsAPI(client).list()
    assert out == []


def test_list_all_pages_starts_at_given_offset():
    client = FakeClient(
        pages={
            5: {"hydra:member": [_row("c")], "hydra:nextPage": "next", "hydra:itemsPerPage": 1},
            6: {"hydra:member": [_row("d")], "hydra:nextPage": None},
        }
    )
    out = NotificationsAPI(client).list(offset=5)
    assert [n.uuid for n in out] == ["c", "d"]
    offsets = [p[1]["offset"] for p in _list_calls(client)]
    assert offsets == [5, 6]


# ---------------------------------------------------------------------------
# count() -- single-row fetch, only the envelope total is read
# ---------------------------------------------------------------------------


def test_count_returns_total_items():
    client = FakeClient(pages={0: _single_page([_row("a")], total=18206)})
    assert NotificationsAPI(client).count() == 18206
    ((ep, params),) = _list_calls(client)
    assert ep == _ENDPOINT
    assert params["limit"] == 1
    assert params["offset"] == 0
    assert params["format"] == "json"


def test_count_forwards_filters():
    client = FakeClient(pages={0: _single_page([], total=3)})
    NotificationsAPI(client).count(read=False, entity_type="comments", search="sla")
    ((ep, params),) = _list_calls(client)
    assert params["read"] == "false"
    assert params["entity_type__in"] == "comments"
    assert params["search"] == "sla"


def test_count_without_total_is_zero():
    client = FakeClient(pages={0: _single_page([_row("a")])})  # no hydra:totalItems
    assert NotificationsAPI(client).count() == 0


def test_count_none_total_is_zero():
    client = FakeClient(pages={0: {"hydra:member": [], "hydra:totalItems": None}})
    assert NotificationsAPI(client).count() == 0


def test_count_non_dict_response_is_zero():
    class _BareClient(FakeClient):
        def post(self, endpoint, data=None, params=None, **kwargs):
            self.posts.append((endpoint, params))
            return ["a", "b"]  # a bare list, not a dict envelope

    client = _BareClient(pages={})
    assert NotificationsAPI(client).count() == 0


# ---------------------------------------------------------------------------
# purge() -- async ack, scoped by read state
# ---------------------------------------------------------------------------


def test_purge_returns_typed_ack():
    client = FakeClient(pages={0: _single_page([])})
    ack = NotificationsAPI(client).purge()
    assert isinstance(ack, NotificationPurge)
    assert ack.result == "System Notification purge started"
    assert ack.status == "started"
    ((ep, params),) = [p for p in client.posts if p[0] == _PURGE]
    assert params == {"format": "json"}


def test_purge_read_true_serialized_lowercase():
    client = FakeClient(pages={0: _single_page([])})
    NotificationsAPI(client).purge(read=True)
    ((ep, params),) = [p for p in client.posts if p[0] == _PURGE]
    assert params["read"] == "true"


def test_purge_read_false_serialized_lowercase():
    client = FakeClient(pages={0: _single_page([])})
    NotificationsAPI(client).purge(read=False)
    ((ep, params),) = [p for p in client.posts if p[0] == _PURGE]
    assert params["read"] == "false"


def test_purge_omits_read_when_none():
    client = FakeClient(pages={0: _single_page([])})
    NotificationsAPI(client).purge()
    ((ep, params),) = [p for p in client.posts if p[0] == _PURGE]
    assert "read" not in params


def test_purge_does_not_touch_the_list_endpoint():
    client = FakeClient(pages={0: _single_page([])})
    NotificationsAPI(client).purge()
    assert _list_calls(client) == []


# ---------------------------------------------------------------------------
# _entity_filter -- the param-normalization helper
# ---------------------------------------------------------------------------


def test_entity_filter_none_is_none():
    assert _entity_filter(None) is None


def test_entity_filter_string_passthrough():
    assert _entity_filter("comments") == "comments"


def test_entity_filter_sequence_comma_joined():
    assert _entity_filter(["approvals", "manualinput"]) == "approvals,manualinput"


def test_entity_filter_empty_sequence_is_empty_string():
    assert _entity_filter([]) == ""


# ---------------------------------------------------------------------------
# Captured wire shape -- pins the fixture to what a live box actually returns
# ---------------------------------------------------------------------------


def test_captured_fixture_is_typed_and_single_page():
    fixture = json.loads(_FIXTURE.read_text())
    client = FakeClient(pages={0: fixture})
    out = NotificationsAPI(client).list()  # hydra:nextPage is null -> one page
    assert [n.uuid for n in out] == [m["uuid"] for m in fixture["hydra:member"]]
    assert all(isinstance(n, Notification) for n in out)
    # field mapping from the captured wire row
    assert out[0].entity_type == "tasks"
    assert out[0].event_type == "create"
    assert out[0].read is False
    assert out[0].dismissible is True
    assert out[0].entity_id == "0fca18d8-d5ef-4c68-8e79-fde919a5cc99"
    assert out[0].content.startswith("<p>A task, Revoke active sessions")
    assert out[0].teams == []
    assert out[0].roles == []


def test_captured_fixture_count_matches_total_items():
    fixture = json.loads(_FIXTURE.read_text())
    client = FakeClient(pages={0: fixture})
    assert NotificationsAPI(client).count() == fixture["hydra:totalItems"] == 2
