"""RecordSet.where_body: picklist fields compare on itemValue, read from the shared schema cache."""

import pytest

from pyfsr import RecordSet
from pyfsr.schema import FieldSchema, ModuleSchema


class _Schema:
    def __init__(self, schema):
        self.schema = schema
        self.calls = 0

    def get(self, module):
        self.calls += 1
        return self.schema


class _Client:
    def __init__(self, schema):
        self.schema = _Schema(schema)


def test_picklist_compares_on_item_value():
    schema = ModuleSchema(
        type="incidents",
        fields={
            "status": FieldSchema(name="status", type="picklists", form_type="picklist"),
            "name": FieldSchema(name="name", type="string", form_type="text"),
        },
    )
    client = _Client(schema)
    body = RecordSet(client, "incidents").where_body("status!=Resolved and name~case")
    fields = {f["field"]: f for f in body["filters"]}
    assert fields["status.itemValue"]["value"] == "Resolved"
    assert "status" not in fields
    assert "name" in fields
    assert client.schema.calls == 1


def test_no_schema_compiles_without_rewrite():
    body = RecordSet(_Client(None), "incidents").where_body("status=Open")
    assert body["filters"][0]["field"] == "status"


@pytest.mark.parametrize(
    "spelled", ["Open, In Progress", "(Open, In Progress)", "[Open, In Progress]", "('Open', 'In Progress')"]
)
def test_in_list_brackets_are_not_values(spelled):
    from pyfsr.predicate import parse_predicate

    filters, _ = parse_predicate(f"status in {spelled}", {"status"})
    assert filters == [{"field": "status.itemValue", "operator": "in", "value": ["Open", "In Progress"]}]
