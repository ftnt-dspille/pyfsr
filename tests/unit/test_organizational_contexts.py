"""Tests for the Organizational Contexts API (client.organizational_contexts)."""

import pytest

from pyfsr.models import MODEL_REGISTRY, OrganizationalContext, model_for
from pyfsr.models._contexts import OrgContextKeyMap

_ROW = {
    "@id": "/api/3/organizational_contexts/8218e1cb-93b8-4269-87d2-269551977517",
    "@type": "OrganizationalContext",
    "title": "FortiSOAR domain facts",
    "category": "CONVERSATION_CONFIG",
    "subCategory": "FORTISOAR_FACTS",
    "description": "FortiSOAR domain facts",
    "content": '- "Case" means an Incident record, not a separate module.',
    "llmSummarize": False,
    "uuid": "8218e1cb-93b8-4269-87d2-269551977517",
    "id": 58,
    "recordTags": [],
}
_TOOL_LIST = {
    "@id": "/api/3/organizational_contexts/88cfc4db-38c9-44a5-91db-ad70df50f796",
    "@type": "OrganizationalContext",
    "title": "TOOL_LIST",
    "category": "INFRA_INFO",
    "subCategory": "TOOL_LIST",
    "content": "| Avenue | Source | Required | Active |\n",
    "uuid": "88cfc4db-38c9-44a5-91db-ad70df50f796",
}
_ENVELOPE = {"hydra:member": [_ROW, _TOOL_LIST], "hydra:totalItems": 2}


@pytest.fixture
def capture(monkeypatch, mock_response):
    """Patch ``requests.Session.request`` to record calls and serve canned JSON."""
    from requests.sessions import Session

    calls = []
    state = {"json": _ENVELOPE}

    def fake_request(self, method, url, **kwargs):
        calls.append({"method": method, "url": url, "kwargs": kwargs})
        return mock_response(json_data=state["json"])

    monkeypatch.setattr(Session, "request", fake_request)
    return calls, state


@pytest.fixture
def client(mock_client):
    return mock_client


def test_list_returns_typed_rows(client, capture):
    """list() returns every page member as a typed, dict-compatible record."""
    calls, _ = capture
    rows = client.organizational_contexts.list()
    assert [type(r) for r in rows] == [OrganizationalContext, OrganizationalContext]
    assert rows[0].category == "CONVERSATION_CONFIG"
    assert rows[0].subCategory == "FORTISOAR_FACTS"
    assert rows[0].content.startswith('- "Case" means')
    assert rows[0].iri == _ROW["@id"]
    assert rows[0]["uuid"] == _ROW["uuid"]
    assert rows[0].key == ("CONVERSATION_CONFIG", "FORTISOAR_FACTS")
    assert calls[0]["method"] == "GET"
    assert calls[0]["url"].endswith("/api/3/organizational_contexts")
    assert calls[0]["kwargs"]["params"]["$limit"] == 500


def test_list_sends_category_filters(client, capture):
    """category / sub_category go to the server as query parameters."""
    calls, _ = capture
    client.organizational_contexts.list(category="INFRA_INFO", sub_category="TOOL_LIST", limit=10)
    params = calls[0]["kwargs"]["params"]
    assert params["category"] == "INFRA_INFO"
    assert params["subCategory"] == "TOOL_LIST"
    assert params["$limit"] == 10


def test_list_empty(client, capture):
    calls, state = capture
    state["json"] = {"hydra:member": [], "hydra:totalItems": 0}
    assert client.organizational_contexts.list() == []


def test_by_key_maps_the_address_pair(client, capture):
    """by_key() keys records by (category, subCategory), like lab_setup's map."""
    _, state = capture
    mapping = client.organizational_contexts.by_key()
    assert isinstance(mapping, OrgContextKeyMap)
    rec = mapping[("INFRA_INFO", "TOOL_LIST")]
    assert rec.uuid == _TOOL_LIST["uuid"]
    assert mapping.get(("INFRA_INFO", "TOOL_LIST")) is rec
    assert ("CONVERSATION_CONFIG", "FORTISOAR_FACTS") in mapping
    assert len(mapping) == 2
    assert set(mapping.model_dump()) == {("CONVERSATION_CONFIG", "FORTISOAR_FACTS"), ("INFRA_INFO", "TOOL_LIST")}
    state["json"] = {"hydra:member": [], "hydra:totalItems": 0}
    assert client.organizational_contexts.by_key().get(("INFRA_INFO", "TOOL_LIST")) is None


def test_get_accepts_uuid_module_shorthand_and_iri(client, capture):
    calls, state = capture
    state["json"] = _ROW
    rec = client.organizational_contexts.get(_ROW["uuid"])
    assert rec.uuid == _ROW["uuid"]
    client.organizational_contexts.get(f"organizational_contexts:{_ROW['uuid']}")
    client.organizational_contexts.get(_ROW["@id"])
    paths = [c["url"].split("13000")[-1] or c["url"] for c in calls]
    assert all(p.endswith(f"/api/3/organizational_contexts/{_ROW['uuid']}") for p in paths)


def test_create_posts_the_body(client, capture):
    calls, state = capture
    state["json"] = _ROW
    body = {"title": "Scratch", "category": "LAB_PROOF", "subCategory": "PYFSR_CARD048", "content": "hello"}
    rec = client.organizational_contexts.create(body)
    assert rec.uuid == _ROW["uuid"]
    assert calls[0]["method"] == "POST"
    assert calls[0]["kwargs"]["json"] == body


def test_update_accepts_iri_and_uuid(client, capture):
    calls, state = capture
    state["json"] = {**_ROW, "content": "new text"}
    rec = client.organizational_contexts.update(_ROW["@id"], {"content": "new text"})
    assert rec.content == "new text"
    assert calls[0]["method"] == "PUT"
    assert calls[0]["url"].endswith(_ROW["@id"])
    assert calls[0]["kwargs"]["json"] == {"content": "new text"}
    client.organizational_contexts.update(_ROW["uuid"], {"content": "x"})
    assert calls[1]["url"].endswith(f"/api/3/organizational_contexts/{_ROW['uuid']}")


def test_delete_soft_and_hard(client, capture):
    calls, _ = capture
    client.organizational_contexts.delete(_ROW["@id"])
    assert calls[0]["method"] == "DELETE"
    assert calls[0]["url"].endswith(_ROW["@id"])
    assert calls[0]["kwargs"].get("params") is None
    client.organizational_contexts.delete(_ROW["uuid"], hard=True)
    assert calls[1]["kwargs"]["params"] == {"$hardDelete": "true"}


def test_registry_types_the_generic_records_path():
    """client.records('organizational_contexts') hydrates the same model."""
    assert model_for("organizational_contexts") is OrganizationalContext
    assert "organizational_contexts" in MODEL_REGISTRY


def test_api_find_discovers_the_new_methods():
    from pyfsr.api_index import find

    assert "fsr.organizational_contexts.by_key" in [m.path for m in find("organization context tool list")]


def test_unknown_key_raises_keyerror(client, capture):
    _, state = capture
    state["json"] = {"hydra:member": [], "hydra:totalItems": 0}
    mapping = client.organizational_contexts.by_key()
    with pytest.raises(KeyError):
        mapping[("NOPE", "NOPE")]
