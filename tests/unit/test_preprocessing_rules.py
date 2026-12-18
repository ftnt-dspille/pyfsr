"""Unit tests for preprocessing-rule write helpers (``client.rules`` + ``pyfsr.preprocessing``).

Payload shapes are what the UI saved on a live 8.0.1 box (picklist IRIs, the ``exists``
operator with no ``type``/``_operator``, a dict ``action.update``, ``endDate`` in epoch
seconds).
"""

from types import SimpleNamespace

import pytest

from pyfsr.api.rules import RulesAPI
from pyfsr.models import AuditActivity
from pyfsr.preprocessing import RuleCondition, drop_action, to_end_date, update_action

DROP = "/api/3/picklists/e71346e9-408f-4989-8eef-fa170ca05515"
UPDATE = "/api/3/picklists/8d091eb5-e1a3-469a-a2d0-9c50d1b96d9c"
CRITICAL = "/api/3/picklists/7efa2220-39bb-44e4-961f-ac368776e3b0"
RULE_UUID = "6f6db7aa-6d7d-4baf-b8f3-5d3dd27b6ac4"


class FakePicklists:
    def resolve(self, value, *, picklist=None, module=None, field=None):
        assert picklist == "Preprocessing Action Types"
        return {"Drop": DROP, "Update": UPDATE}.get(value)

    def resolve_record_fields(self, module, data, strict=False):
        return {k: (CRITICAL if k == "severity" and v == "Critical" else v) for k, v in data.items()}


class FakeAudit:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def all_activities(self, **kw):
        self.calls.append(kw)
        return [r for r in self.rows if r.operation == kw["operation"]]


class FakeClient:
    def __init__(self, audit_rows=()):
        self.calls = []
        self.picklists = FakePicklists()
        self.audit = FakeAudit(list(audit_rows))
        self.auth = SimpleNamespace(check_operation_supported=lambda operation=None: None)

    def post(self, url, data=None, **kw):
        self.calls.append(("POST", url, data))
        return {"uuid": RULE_UUID, **data}

    def put(self, url, data=None, **kw):
        self.calls.append(("PUT", url, data))
        return {"uuid": RULE_UUID, "name": "r", **data}

    def delete(self, url, **kw):
        self.calls.append(("DELETE", url, None))

    def get(self, url, params=None, **kw):
        self.calls.append(("GET", url, params))
        return {"hydra:member": [{"uuid": RULE_UUID, "name": (params or {}).get("name")}]}


def _api(**kw):
    c = FakeClient(**kw)
    return RulesAPI(c), c


# ------------------------------------------------------------------ condition


def test_exists_has_no_type_or_underscore_operator():
    cond = RuleCondition(days=3).exists("computerName").exists("sourceIp")
    crit = cond.to_dict()
    assert crit["days"] == "3"
    assert crit["condition"] == {
        "sort": [],
        "limit": 30,
        "logic": "AND",
        "filters": [
            {"field": "computerName", "value": None, "operator": "exists"},
            {"field": "sourceIp", "value": None, "operator": "exists"},
        ],
    }


def test_known_values_filter_is_primitive():
    crit = RuleCondition().eq("computerName", "h").like("name", "%x%").is_in("sourceIp", ["1.1.1.1"]).to_dict()
    f = crit["condition"]["filters"]
    assert f[0] == {"type": "primitive", "field": "computerName", "value": "h", "operator": "eq", "_operator": "eq"}
    assert f[1]["operator"] == "like" and f[2]["value"] == ["1.1.1.1"]


@pytest.mark.parametrize("days", [0, 8, "x"])
def test_days_out_of_window_is_rejected(days):
    with pytest.raises(ValueError):
        RuleCondition(days=days)


def test_empty_condition_and_bad_logic_rejected():
    with pytest.raises(ValueError, match="at least one"):
        RuleCondition().to_dict()
    with pytest.raises(ValueError, match="logic"):
        RuleCondition(logic="XOR")


# --------------------------------------------------------------------- action


def test_update_action_is_a_dict_and_adds_priority_weight_for_severity():
    assert update_action({"severity": CRITICAL, "description": "x"}) == {
        "link": True,
        "update": {"severity": CRITICAL, "description": "x", "priorityWeight": 1},
    }
    assert update_action({"description": "x"}, link=False) == {"link": False, "update": {"description": "x"}}
    assert update_action({"severity": CRITICAL}, priority_weight=3)["update"]["priorityWeight"] == 3


def test_drop_action_matches_the_ui():
    assert drop_action() == {"link": False, "update": []}


def test_end_date_normalises_to_epoch_seconds():
    assert to_end_date(None) is None
    assert to_end_date(1893456000) == 1893456000
    assert to_end_date(1893456000000) == 1893456000
    assert to_end_date("2030-01-01T00:00:00Z") == 1893456000
    with pytest.raises(ValueError):
        to_end_date(True)


# ---------------------------------------------------------------------- rules


def test_resolve_action_type_and_unknown():
    api, _ = _api()
    assert api.resolve_action_type("Drop") == DROP
    with pytest.raises(ValueError, match="Merge"):
        api.resolve_action_type("Merge")


def test_create_update_rule_payload():
    api, c = _api()
    rule = api.create_update_rule(
        "r1",
        "alerts",
        RuleCondition().exists("computerName"),
        update={"severity": "Critical"},
        priority=2,
        end_date="2030-01-01T00:00:00Z",
    )
    method, url, body = c.calls[-1]
    assert (method, url) == ("POST", "/api/3/preprocessing_rules")
    assert body["actionType"] == UPDATE
    assert body["applicableOn"] == "existing"
    assert body["skipPlaybookExecution"] is True
    assert body["endDate"] == 1893456000
    assert body["action"] == {"link": True, "update": {"severity": CRITICAL, "priorityWeight": 1}}
    assert body["criteria"]["condition"]["filters"][0]["operator"] == "exists"
    assert rule.uuid == RULE_UUID


def test_create_drop_rule_payload_incoming_by_default():
    api, c = _api()
    api.create_drop_rule("d1", "alerts", RuleCondition().eq("computerName", "x"))
    body = c.calls[-1][2]
    assert body["actionType"] == DROP
    assert body["applicableOn"] == "incoming"
    assert body["action"] == {"link": False, "update": []}
    assert body["skipPlaybookExecution"] is None
    assert body["endDate"] is None
    assert body["isActive"] is True


def test_priority_and_compare_validated():
    api, _ = _api()
    cond = RuleCondition().eq("a", 1)
    with pytest.raises(ValueError, match="priority"):
        api.create_drop_rule("d", "alerts", cond, priority=6)
    with pytest.raises(ValueError, match="compare"):
        api.create_drop_rule("d", "alerts", cond, compare="both")


def test_update_set_active_and_delete_by_name_or_uuid():
    api, c = _api()
    api.update_preprocessing_rule("some-rule", endDate="2030-01-01T00:00:00Z", criteria=RuleCondition().exists("a"))
    assert ("GET", "/api/3/preprocessing_rules", {"name": "some-rule"}) in c.calls
    method, url, body = c.calls[-1]
    assert (method, url) == ("PUT", f"/api/3/preprocessing_rules/{RULE_UUID}")
    assert body["endDate"] == 1893456000 and body["criteria"]["days"] == "1"
    api.set_preprocessing_rule_active(RULE_UUID, False)
    assert c.calls[-1] == ("PUT", f"/api/3/preprocessing_rules/{RULE_UUID}", {"isActive": False})
    api.delete_preprocessing_rule(f"/api/3/preprocessing_rules/{RULE_UUID}")
    assert c.calls[-1] == ("DELETE", f"/api/3/preprocessing_rules/{RULE_UUID}", None)


# ---------------------------------------------------------------------- audit


def _row(op, rule, ts):
    return AuditActivity.model_validate(
        {"operation": op, "transactionDate": ts, "data": {"rule": {"name": rule}, "data": {"name": "a"}}}
    )


def test_preprocessing_hits_queries_each_operation_and_filters_by_rule():
    rows = [
        _row("Pre-Processing(Update)", "r1", 3),
        _row("Pre-Processing(Drop)", "r1", 2),
        _row("Pre-Processing(Drop)", "r2", 1),
        _row("Pre-Processing(Fail)", "r1", 4),
    ]
    api, c = _api(audit_rows=rows)
    assert [r.transaction_date for r in api.preprocessing_hits()] == [1, 2, 3, 4]
    assert {k["operation"] for k in c.audit.calls} == {
        "Pre-Processing(Drop)",
        "Pre-Processing(Update)",
        "Pre-Processing(Fail)",
    }
    assert [r.transaction_date for r in api.preprocessing_hits(outcome="Drop", rule="r1")] == [2]
    with pytest.raises(ValueError, match="outcome"):
        api.preprocessing_hits(outcome="Merge")
