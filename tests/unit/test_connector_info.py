"""ConnectorInfo: the typed info.json manifest (models._connector_info)."""

from pyfsr.models import ConnectorInfo


def _info(**extra):
    base = {"name": "demo", "version": "1.0.0", "label": "Demo", "operations": []}
    base.update(extra)
    return base


def test_parse_returns_model_and_no_problems():
    model, problems = ConnectorInfo.parse(_info())
    assert problems == []
    assert model.name == "demo"
    assert model["name"] == "demo"  # dict-compatible like every ApiResult


def test_extra_keys_are_preserved():
    # The importer ignores unknown keys, so the model must too.
    model, problems = ConnectorInfo.parse(_info(publisher="Acme", custom_key={"a": 1}))
    assert problems == []
    assert model.publisher == "Acme"
    assert model["custom_key"] == {"a": 1}


def test_presence_problems_come_back_without_a_model():
    model, problems = ConnectorInfo.parse({"name": "demo"})
    assert model is None
    assert any("'label' is missing or empty" in p for p in problems)
    assert any("has no 'operations' key" in p for p in problems)


def test_version_int_gets_the_house_message():
    # Before-type-coercion: version=1 must name the rule, not fail as a type error.
    _, problems = ConnectorInfo.parse(_info(version=1))
    assert any("three numeric parts" in p for p in problems)


def test_operation_problems_aggregate():
    _, problems = ConnectorInfo.parse(
        _info(
            operations=[
                {"operation": "a", "title": "A", "annotation": "Fetch a random dad joke"},
                {"operation": "b", "title": "B", "description": "d" * 1001},
                {"operation": "a", "title": "A"},
            ]
        )
    )
    assert any("annotation is 'Fetch a random dad joke'" in p for p in problems)
    assert any("description is 1001 characters" in p for p in problems)
    assert any("duplicate operation 'a'" in p for p in problems)


def test_generic_dispatch_sentinels_from_shipped_connectors():
    # Real shipped connectors (FortiEDR v2, MS Graph Mail, MISP, Zabbix) drive
    # dispatch generically and carry sentinel markers the importer accepts:
    # "handler_method": false and "parameters": "list". Found by running the
    # model over the machine's whole connector corpus -- they must never block.
    model, problems = ConnectorInfo.parse(
        _info(
            operations=[
                {
                    "operation": "get_event_by_id",
                    "title": "Get Event by ID",
                    "category": "investigation",
                    "annotation": "get_event",
                    "handler_method": False,
                    "endpoint": "/management-rest/events/list-events",
                    "http_method": "GET",
                    "output_schema": "list",
                    "parameters": "list",
                }
            ]
        )
    )
    assert problems == [], problems
    op = model.operations[0]
    assert op["handler_method"] is False
    assert op["parameters"] == "list"


def test_loose_keys_the_importer_accepts_stay_loose():
    # All of these installed cleanly when probed; typing them strictly would
    # block builds the importer allows.
    for key, value in [
        ("description", ""),
        ("publisher", ""),
        ("cs_compatible", False),
        ("category", "Not A Real Category"),
        ("tags", "a-string"),
        ("ingestion_supported", None),
    ]:
        _, problems = ConnectorInfo.parse(_info(**{key: value}))
        assert problems == [], (key, value, problems)
