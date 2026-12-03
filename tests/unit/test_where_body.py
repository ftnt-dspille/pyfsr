"""RecordSet.where_body: picklist fields compare on itemValue, whatever shape describe() returns."""

import pytest

from pyfsr import RecordSet
from pyfsr.models._modules import ModuleDescribe, ModuleField


class _Modules:
    def __init__(self, info):
        self.info = info

    def describe(self, module):
        return self.info


class _Client:
    def __init__(self, info):
        self.modules = _Modules(info)


_FIELDS = [
    {"name": "status", "type": "picklists", "form_type": "picklist"},
    {"name": "name", "type": "string", "form_type": "text"},
]


@pytest.mark.parametrize(
    "info",
    [
        # describe() returns ModuleField models (the real client): this shape matched nothing before.
        ModuleDescribe(module="incidents", fields=[ModuleField(**f) for f in _FIELDS]),
        {"module": "incidents", "fields": _FIELDS},
    ],
    ids=["models", "dicts"],
)
def test_picklist_compares_on_item_value(info):
    body = RecordSet(_Client(info), "incidents").where_body("status!=Resolved and name~case")
    fields = {f["field"]: f for f in body["filters"]}
    assert fields["status.itemValue"]["value"] == "Resolved"
    assert "status" not in fields
    assert "name" in fields


@pytest.mark.parametrize(
    "spelled", ["Open, In Progress", "(Open, In Progress)", "[Open, In Progress]", "('Open', 'In Progress')"]
)
def test_in_list_brackets_are_not_values(spelled):
    from pyfsr.predicate import parse_predicate

    filters, _ = parse_predicate(f"status in {spelled}", {"status"})
    assert filters == [{"field": "status.itemValue", "operator": "in", "value": ["Open", "In Progress"]}]
