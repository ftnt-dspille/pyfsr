"""Tests for the system view template (SVT) resolution API."""

import copy

import pytest

from pyfsr.models import SystemViewTemplate


def _capture(monkeypatch, mock_response, json_data):
    captured = {}

    def mock_request(*args, **kwargs):
        captured.update(kwargs)
        return mock_response(json_data=json_data)

    monkeypatch.setattr("requests.Session.request", mock_request)
    return captured


_SVT = {
    "uuid": "817eeca5-52db-4198-b655-ebce665b361f",
    "type": "rows",
    "name": "def",
    "module": "alerts",
    "isDefault": True,
    "config": {"tabs": []},
}


def test_detail_resolves_active_svt(mock_client, mock_response, monkeypatch):
    captured = _capture(monkeypatch, mock_response, _SVT)
    svt = mock_client.views.detail("alerts")
    assert captured["url"].endswith("/api/views/1/modules-alerts-detail")
    assert svt["uuid"] == _SVT["uuid"]
    assert svt["type"] == "rows"


def test_listing_and_form_paths(mock_client, mock_response, monkeypatch):
    captured = _capture(monkeypatch, mock_response, _SVT)
    mock_client.views.listing("incidents")
    assert captured["url"].endswith("/api/views/1/modules-incidents-list")
    mock_client.views.form("tasks")
    assert captured["url"].endswith("/api/views/1/modules-tasks-form")


def test_resolve_generic(mock_client, mock_response, monkeypatch):
    captured = _capture(monkeypatch, mock_response, _SVT)
    mock_client.views.resolve("alerts", "detail")
    assert captured["url"].endswith("/api/views/1/modules-alerts-detail")


def test_resolve_rejects_bad_kind(mock_client, mock_response, monkeypatch):
    _capture(monkeypatch, mock_response, _SVT)
    with pytest.raises(ValueError, match="kind must be one of"):
        mock_client.views.resolve("alerts", "grid")


# ------------------------------------------------------- app navigation view

# Trimmed from a live 8.0.0 GET /api/views/1/app. Note the record arrives with no
# JSON-LD envelope, so `iri` is None and `uuid` is the identifier.
_NAV = {
    "uuid": "nav-1",
    "type": "app",
    "name": "app",
    "owner": "/api/3/people/aaa",
    "system": True,
    "config": {
        "navigation": [
            {"title": "Dashboard", "mergeType": "merge"},
            {"title": "Security Operations", "items": [{"title": "Alerts"}]},
            {"icon": "icon-x"},  # a section with no title must be skipped
        ]
    },
}


def test_app_returns_typed_navigation_view(mock_client, mock_response, monkeypatch):
    captured = _capture(monkeypatch, mock_response, _NAV)
    nav = mock_client.views.app()
    assert captured["url"].endswith("/api/views/1/app")
    assert nav.uuid == "nav-1"
    assert nav.type == "app"


def test_app_untyped_returns_raw_dict(mock_client, mock_response, monkeypatch):
    _capture(monkeypatch, mock_response, _NAV)
    assert mock_client.views.app()["uuid"] == "nav-1"


def test_navigation_sections_skips_untitled_entries(mock_client, mock_response, monkeypatch):
    _capture(monkeypatch, mock_response, _NAV)
    assert mock_client.views.navigation_sections() == ["Dashboard", "Security Operations"]


def test_navigation_view_without_config_yields_no_sections(mock_client, mock_response, monkeypatch):
    _capture(monkeypatch, mock_response, {"uuid": "nav-2", "type": "app"})
    assert mock_client.views.navigation_sections() == []


def test_resolve_returns_typed_svt(mock_client, mock_response, monkeypatch):
    _capture(monkeypatch, mock_response, _SVT)
    svt = mock_client.views.resolve("alerts")
    assert isinstance(svt, SystemViewTemplate)
    assert svt.uuid == _SVT["uuid"]
    assert svt.isDefault is True
    assert svt["config"] == {"tabs": []}  # dict-compat still works


# ------------------------------------------------------- saved grid columns

# Trimmed from a live 8.0.1 GET /api/views/1/grid_columns. One record owned by
# the signed-in user; config maps grid ids to saved column lists whose
# ``displayName`` copies go stale when a field is retitled in module metadata
# (the embedded ``filter.field`` snapshot follows the metadata, the copy does not).
_GRID = {
    "uuid": "00000000-0000-4000-8000-000000000001",
    "type": "gridColumns",
    "name": "grid_columns",
    "module": "grid_columns",
    "owner": "/api/3/people/00000000-0000-4000-8000-000000000002",
    "config": {
        "00000000-0000-4000-8000-000000000003": [
            {"field": "name", "displayName": "Name", "filter": {"field": {"name": "name", "title": "Name"}}},
            {
                "field": "dwellTime",
                "displayName": "Dwell Time (Minutes)",
                "filter": {"field": {"name": "dwellTime", "title": "Dwell Time (Seconds)"}},
            },
        ],
    },
}


def test_grid_columns_reads_the_record(mock_client, mock_response, monkeypatch):
    captured = _capture(monkeypatch, mock_response, _GRID)
    doc = mock_client.views.grid_columns()
    assert captured["url"].endswith("/api/views/1/grid_columns")
    assert doc["uuid"] == _GRID["uuid"]
    assert doc["type"] == "gridColumns"


def test_update_grid_columns_puts_fresh_doc_with_new_config(mock_client, mock_response, monkeypatch):
    captured = _capture(monkeypatch, mock_response, _GRID)
    config = copy.deepcopy(_GRID["config"])
    grid = next(iter(config))
    config[grid][1]["displayName"] = "Dwell Time (Seconds)"
    doc = mock_client.views.update_grid_columns(config)
    assert captured["method"] == "PUT"
    assert captured["url"].endswith("/api/views/1/grid_columns")
    assert captured["json"]["config"] == config  # the edited config went up verbatim
    assert captured["json"]["uuid"] == _GRID["uuid"]  # identity re-read fresh, not from the caller
    assert doc["config"][grid][1]["displayName"] == "Dwell Time (Seconds)"


def test_update_grid_columns_rejects_empty_config(mock_client, mock_response, monkeypatch):
    _capture(monkeypatch, mock_response, _GRID)
    with pytest.raises(ValueError, match="cannot be empty"):
        mock_client.views.update_grid_columns({})
