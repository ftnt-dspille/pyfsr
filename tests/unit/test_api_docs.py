"""``client.system.api_docs()``: the appliance's JSON-LD API contract, parsed into collections.

The fixture mirrors the shape API Platform serves: ``hydra:Class`` entries with
``hydra:supportedOperation`` (verbs) and ``hydra:supportedProperty`` (fields), and the
``#Entrypoint`` class, which is not a collection.
"""

import pytest
from requests.sessions import Session

from pyfsr.api.system import ApiCollectionDoc

DOCS = {
    "@context": {"@vocab": "http://example.invalid/"},
    "hydra:supportedClass": [
        {"@id": "#Entrypoint", "@type": "hydra:Class", "hydra:title": "The API entrypoint"},
        {
            "@id": "#Alert",
            "@type": "hydra:Class",
            "hydra:title": "Alert",
            "hydra:supportedOperation": [
                {"@type": "hydra:Operation", "hydra:method": "GET"},
                {"@type": "hydra:Operation", "hydra:method": "PUT"},
            ],
            "hydra:supportedProperty": [
                {"hydra:title": "name", "hydra:readable": True, "hydra:writeable": True},
                {"hydra:title": "uuid", "hydra:readable": True, "hydra:writeable": False},
            ],
        },
        {
            "@id": "#Statistic",
            "@type": "hydra:Class",
            "hydra:title": "Statistic",
            "hydra:supportedOperation": "not-a-list",
            "hydra:supportedProperty": [{"hydra:title": "recordUuid", "hydra:readable": True}],
        },
    ],
}


@pytest.fixture
def docs_client(mock_client, mock_response, monkeypatch):
    def fake_request(self, method, url, **kwargs):
        if "/auth/authenticate" in url:
            return mock_response(json_data={"token": "mock-token-123"})
        return mock_response(json_data=DOCS)

    monkeypatch.setattr(Session, "request", fake_request)
    return mock_client


def _by_name(docs):
    return {doc.collection: doc for doc in docs}


def test_api_docs_returns_one_typed_row_per_collection(docs_client):
    docs = docs_client.system.api_docs()
    assert all(isinstance(doc, ApiCollectionDoc) for doc in docs)
    assert [doc.collection for doc in docs] == ["Alert", "Statistic"]  # sorted; no entrypoint


def test_api_docs_verbs_are_sorted_methods(docs_client):
    assert _by_name(docs_client.system.api_docs())["Alert"].verbs == ("GET", "PUT")


def test_api_docs_fields_split_readable_and_writable(docs_client):
    alert = _by_name(docs_client.system.api_docs())["Alert"]
    assert alert.readable == ("name", "uuid")
    assert alert.writable == ("name",)


def test_api_docs_tolerates_a_malformed_operation_list(docs_client):
    statistic = _by_name(docs_client.system.api_docs())["Statistic"]
    assert statistic.verbs == ()
    assert statistic.readable == ("recordUuid",)
    assert statistic.writable == ()
