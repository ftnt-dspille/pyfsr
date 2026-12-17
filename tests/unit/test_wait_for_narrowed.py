"""RecordSet.wait_for(fields=, new_only=): the poll asks for less, and never mutates the caller's query."""

from pyfsr import Query
from pyfsr.records import RecordSet


def test_fields_and_new_only_on_a_dict_query():
    q = {"logic": "AND", "filters": [{"field": "name", "operator": "eq", "value": "x"}]}
    out = RecordSet._narrowed(q, fields=["uuid", "name"], created_after=0)
    assert out["__selectFields"] == ["uuid", "name"]
    assert out["filters"][-1] == {"field": "createDate", "operator": "gte", "value": "1970-01-01T00:00:00.000Z"}
    assert len(q["filters"]) == 1 and "__selectFields" not in q  # caller's query untouched


def test_no_query_becomes_newest_first_with_select():
    out = RecordSet._narrowed(None, fields=["uuid"], created_after=None)
    assert isinstance(out, Query)
    built = out.to_body()
    assert built["__selectFields"] == ["uuid"]
    assert built["sort"][0]["field"] == "createDate"


def test_query_object_is_copied():
    q = Query().eq("name", "x")
    RecordSet._narrowed(q, fields=["uuid"], created_after=None)
    assert q._select is None


def test_deep_draft_check_reads_attributes_from_one_list():
    from unittest.mock import MagicMock

    from pyfsr.api.modules_admin import ModulesAdminAPI

    client = MagicMock()
    client.get.return_value = {
        "hydra:member": [
            {"type": "goodmod", "uuid": "u1", "attributes": [{"name": "ok_field"}, {"name": "Bad Field"}]},
        ]
    }
    problems = ModulesAdminAPI(client).find_invalid_drafts(deep=True)
    assert [(p.module, p.field) for p in problems] == [("goodmod", "Bad Field")]
    assert client.get.call_count == 1


def test_manual_input_get_and_still_pending():
    from unittest.mock import MagicMock

    from pyfsr.api.manual_input import ManualInputAPI
    from pyfsr.exceptions import ResourceNotFoundError

    client = MagicMock()
    client.get.return_value = {"id": 7, "type": "DecisionBased"}
    api = ManualInputAPI(client)
    assert api.get(7).id == 7 and api._still_pending(7) is True
    client.get.side_effect = ResourceNotFoundError("404")
    assert api.get(7) is None and api._still_pending(7) is False
    client.get.side_effect = RuntimeError("connection reset")
    assert api._still_pending(7) is True  # ambiguous counts as pending
    client.post.assert_not_called()  # no inbox listing, no retrieve()


def test_inbox_list_sends_run_record_type_filters_in_the_query_string():
    from unittest.mock import MagicMock

    from pyfsr.api.manual_input import ManualInputAPI

    client = MagicMock()
    client.post.return_value = {"hydra:member": []}
    ManualInputAPI(client).list(workflow=42, type="DecisionBased", record="/api/3/alerts/a1", limit=5)
    params = client.post.call_args.kwargs["params"]
    assert (params["workflow"], params["type"], params["record"]) == (42, "DecisionBased", "/api/3/alerts/a1")
    assert client.post.call_args.kwargs["data"] == {"assigned_to": "all"}  # body keeps only the inbox keys
