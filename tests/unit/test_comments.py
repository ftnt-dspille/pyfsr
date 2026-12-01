"""Tests for the Comments API typed returns (Comment rows, HydraCollection page)."""

import json
from pathlib import Path

from pyfsr.models import Comment, HydraCollection


def load_mock_response(filename):
    """Helper to load mock response data"""
    path = Path(__file__).parent.parent / "resources" / "mock_responses" / filename
    with open(path) as f:
        return json.load(f)


def test_list_returns_typed_envelope(mock_client, mock_response, monkeypatch):
    """comments.list() returns HydraCollection[Comment]; wire keys stay reachable."""
    mock_data = load_mock_response("comments_list.json")
    monkeypatch.setattr("requests.Session.request", lambda *args, **kwargs: mock_response(json_data=mock_data))

    page = mock_client.comments.list()
    assert isinstance(page, HydraCollection)
    assert page.record_type == "hydra:Collection"
    assert page.total_items == mock_data["hydra:totalItems"]
    assert len(page.members) == len(mock_data["hydra:member"])
    assert isinstance(page.members[0], Comment)
    assert page.members[0].content == mock_data["hydra:member"][0]["content"]
    # Expanded picklist refs collapse to their IRI on str-annotated fields
    assert page.members[0]["type"] == mock_data["hydra:member"][0]["type"]["@id"]
    # Wire keys stay reachable through the dict-compatible model
    assert page["hydra:member"][0]["uuid"] == mock_data["hydra:member"][0]["uuid"]
    assert page["@context"] == mock_data["@context"]


def test_create_returns_comment(mock_client, mock_response, monkeypatch):
    """comments.create() returns the created comment as a Comment model."""
    created = {
        "@id": "/api/3/comments/abc-123",
        "@type": "Comment",
        "uuid": "abc-123",
        "content": "Triaged - false positive.",
    }
    monkeypatch.setattr("requests.Session.request", lambda *args, **kwargs: mock_response(json_data=created))

    comment = mock_client.comments.create("Triaged - false positive.", record="/api/3/alerts/alert-1")
    assert isinstance(comment, Comment)
    assert comment.content == "Triaged - false positive."
    assert comment["uuid"] == "abc-123"


def test_get_returns_comment(mock_client, mock_response, monkeypatch):
    """comments.get() returns a Comment model with dict-style access."""
    mock_data = load_mock_response("comments_list.json")
    row = mock_data["hydra:member"][0]
    monkeypatch.setattr("requests.Session.request", lambda *args, **kwargs: mock_response(json_data=row))

    comment = mock_client.comments.get(row["uuid"])
    assert isinstance(comment, Comment)
    assert comment.uuid == row["uuid"]
    assert comment.iri == row["@id"]
