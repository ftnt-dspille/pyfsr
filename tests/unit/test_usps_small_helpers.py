"""Unit tests: role field permissions, record owners, aggregate fixes, dashboard URL, code-snippet imports."""

import warnings
from types import SimpleNamespace

import pytest

from pyfsr.api.connectors import ConnectorsAPI
from pyfsr.api.dashboards import DashboardsAPI
from pyfsr.api.roles import RolesAPI
from pyfsr.records import RecordSet

ROLE = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
MOD_IRI = "/api/3/modules/bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
TEAM1 = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
TEAM2 = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"


# ------------------------------------------------------------ field permissions


class RoleClient:
    def __init__(self, perms):
        self.perms = perms
        self.puts = []

    def get(self, url, params=None, **kw):
        return {"modulePermissions": self.perms}

    def put(self, url, data=None, **kw):
        self.puts.append((url, data))
        self.perms = data["modulePermissions"]
        return {}


def _roles(field_perms):
    perm = {
        "@id": "/api/3/module_permissions/p1",
        "@type": "ModulePermission",
        "canRead": True,
        "canCreate": True,
        "canUpdate": True,
        "canDelete": False,
        "canExecute": True,
        "module": {"@id": MOD_IRI},
        "fieldPermissions": field_perms,
        "uuid": "p1",
    }
    other = {
        "@id": "/api/3/module_permissions/p2",
        "module": {"@id": "/api/3/modules/other"},
        "canRead": True,
        "fieldPermissions": [],
    }
    api = RolesAPI(RoleClient([perm, other]))
    api._resolve_role_uuid = lambda role: ROLE  # type: ignore[method-assign]
    api._resolve_module_iri = lambda module: MOD_IRI  # type: ignore[method-assign]
    return api


def test_get_field_permissions_lists_rules():
    api = _roles([{"@id": "/x/1", "field": "sourceIp", "canRead": False, "canWrite": False}])
    rules = api.get_field_permissions("Analyst", "alerts")
    assert [(r.field, r.can_read, r.can_write) for r in rules] == [("sourceIp", False, False)]


def test_set_field_permissions_merges_and_writes_dicts():
    api = _roles([{"@id": "/x/1", "field": "sourceIp", "canRead": False, "canWrite": False}])
    out = api.set_field_permissions("Analyst", "alerts", {"description": "read", "name": (True, True)})
    url, body = api.client.puts[-1]
    assert url == f"/api/3/roles/{ROLE}"
    sent = {f["field"]: (f["canRead"], f["canWrite"]) for f in body["modulePermissions"][0]["fieldPermissions"]}
    assert sent == {"sourceIp": (False, False), "description": (True, False), "name": (True, True)}
    assert all(f["@type"] == "FieldPermission" for f in body["modulePermissions"][0]["fieldPermissions"])
    assert body["modulePermissions"][0]["canDelete"] is False  # the module grant is kept
    assert len(body["modulePermissions"]) == 2  # the other module's permission rides along
    assert {r.field for r in out} == {"sourceIp", "description", "name"}


def test_set_field_permissions_replace_clear_and_errors():
    api = _roles([{"field": "sourceIp", "canRead": False, "canWrite": False}])
    api.set_field_permissions("Analyst", "alerts", {"name": "hidden"}, replace=True)
    assert [f["field"] for f in api.client.puts[-1][1]["modulePermissions"][0]["fieldPermissions"]] == ["name"]
    api.clear_field_permissions("Analyst", "alerts")
    assert api.client.puts[-1][1]["modulePermissions"][0]["fieldPermissions"] == []
    with pytest.raises(ValueError, match="unknown field level"):
        api.set_field_permissions("Analyst", "alerts", {"name": "sideways"})
    api._resolve_module_iri = lambda module: "/api/3/modules/none"  # type: ignore[method-assign]
    with pytest.raises(ValueError, match="no permission on module"):
        api.set_field_permissions("Analyst", "alerts", {"name": "read"})


# -------------------------------------------------------------------- owners


class OwnerClient:
    def __init__(self):
        self.owners = []
        self.teams = SimpleNamespace(_resolve_team_uuid=lambda t: {"A": TEAM1, "B": TEAM2}.get(t, t.rsplit("/", 1)[-1]))
        self.puts = []
        self.picklists = SimpleNamespace(
            resolve_record_fields=lambda module, data, strict=False: data,
            reverse_resolve_record_fields=lambda module, data: data,
        )

    def put(self, url, data=None, **kw):
        self.puts.append(data)
        self.owners = [{"@id": i} for i in data["owners"]]
        return {"uuid": "r"}

    def post(self, url, data=None, **kw):
        return {"hydra:member": list(self.owners)}


def _recordset():
    c = OwnerClient()
    rs = RecordSet(c, "tasks")
    rs.prepare_values = lambda data, op="create": data  # type: ignore[method-assign]
    return rs, c


def test_set_add_remove_owners():
    rs, c = _recordset()
    assert [o["@id"] for o in rs.set_owners("t1", ["A"])] == [f"/api/3/teams/{TEAM1}"]
    rs.add_owners("t1", ["B", "A"])
    assert c.puts[-1]["owners"] == [f"/api/3/teams/{TEAM1}", f"/api/3/teams/{TEAM2}"]
    rs.remove_owners("t1", ["A"])
    assert c.puts[-1]["owners"] == [f"/api/3/teams/{TEAM2}"]


def test_set_owners_raises_when_the_box_drops_them():
    rs, c = _recordset()
    c.post = lambda url, data=None, **kw: {"hydra:member": []}  # type: ignore[method-assign]
    with pytest.raises(ValueError, match="did not take"):
        rs.set_owners("t1", ["A"])


# ----------------------------------------------------------------- aggregates


class AggClient:
    def __init__(self, picklist_fields=()):
        self.picklists = SimpleNamespace(for_field=lambda m, f: "AlertStatus" if f in picklist_fields else None)
        self.bodies = []

    def post(self, url, data=None, params=None, **kw):
        self.bodies.append(data)
        return {"hydra:member": [{"name": "x", "avg_id": "1316.7", "n": "5", "label": "7"}]}


def test_aggregate_coerces_numeric_metrics_only():
    rs = RecordSet(AggClient(), "alerts")
    row = rs.aggregate(metrics=[("avg", "id", "avg_id"), ("sum", "id", "n")], group_by="name")[0]
    assert row["avg_id"] == 1316.7 and row["n"] == 5 and isinstance(row["n"], int)
    assert row["label"] == "7"  # not a metric alias: untouched


def test_aggregate_warns_on_a_bare_picklist_filter():
    rs = RecordSet(AggClient(picklist_fields=("status",)), "alerts")
    bare = [{"field": "status", "operator": "nin", "value": ["Closed"]}]
    with pytest.warns(UserWarning, match="status.itemValue"):
        rs.aggregate(count=True, filters=bare)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        rs.aggregate(count=True, filters=[{"field": "status.itemValue", "operator": "nin", "value": ["Closed"]}])
        rs.aggregate(
            count=True, filters=[{"logic": "AND", "filters": [{"field": "name", "operator": "eq", "value": "a"}]}]
        )
        rs.aggregate(count=True, filters=[{"field": "status", "operator": "eq", "value": "/api/3/picklists/x"}])


# ------------------------------------------------------- dashboards + snippet


def test_dashboard_url_uses_module_param():
    api = DashboardsAPI(SimpleNamespace(base_url="https://soar.example.com/"))
    api.get = lambda name: SimpleNamespace(uuid="u-1")  # type: ignore[method-assign]
    assert api.url("SOC wall") == "https://soar.example.com/dashboard?module=u-1"


def test_code_snippet_allow_imports_sends_only_allow_imports():
    api = ConnectorsAPI(SimpleNamespace())
    seen = {}

    def fake_upsert(connector, config, **kw):
        seen.update(connector=connector, config=config, **kw)
        return "cfg"

    api.upsert_configuration = fake_upsert  # type: ignore[method-assign]
    assert api.code_snippet_allow_imports("mine") == "cfg"
    assert seen["connector"] == "code-snippet" and seen["config"] == {"allow_imports": True} and seen["name"] == "mine"


# ------------------------------------------------- re-grant keeps field rules


def test_regrant_keeps_field_permissions_and_replaces_crud_flags():
    api = _roles([{"@id": "/x/1", "field": "sourcedata", "canRead": False, "canWrite": False}])
    api.grant_module_permissions("Analyst", module="alerts", can_update=False)
    sent = api.client.puts[-1][1]["modulePermissions"]
    target = [p for p in sent if p["module"] == MOD_IRI][0]
    assert target["canUpdate"] is False
    assert [(f["field"], f["canRead"], f["canWrite"]) for f in target["fieldPermissions"]] == [
        ("sourcedata", False, False)
    ]


# ----------------------------------------------------------- bulk trigger


def test_trigger_action_bulk_body_and_exclusive_args():
    from pyfsr.api.playbooks import PlaybooksAPI

    calls = []

    class C:
        def post(self, url, data=None, **kw):
            calls.append((url, data))
            return {"task_ids": ["t"]}

    api = PlaybooksAPI(C())
    api.trigger_action("route", module="alerts", record_uuids=["a", "b"], playbook_uuid="pb")
    body = calls[-1][1]
    assert body["singleRecordExecution"] is False
    assert body["records"] == ["/api/3/alerts/a", "/api/3/alerts/b"] and body["__uuid"] == "pb"
    with pytest.raises(ValueError, match="exactly one"):
        api.trigger_action("route", module="alerts")
    with pytest.raises(ValueError, match="exactly one"):
        api.trigger_action("route", module="alerts", record_uuid="a", record_uuids=["b"])


# ---------------------------------------------------------------- ownable


def test_set_ownable_sets_then_publishes():
    from pyfsr.api.modules_admin import ModulesAdminAPI

    api = ModulesAdminAPI(SimpleNamespace())
    seen = []
    api.set_module_settings = lambda module, **kw: seen.append(("set", module, kw)) or "staged"  # type: ignore[method-assign]
    api.publish = lambda **kw: seen.append(("publish",))  # type: ignore[method-assign]
    assert api.set_ownable("alerts", True) == "staged"
    assert seen == [("set", "alerts", {"ownable": True}), ("publish",)]
    seen.clear()
    api.set_ownable("alerts", False, publish=False)
    assert seen == [("set", "alerts", {"ownable": False})]


# ---------------------------------------------------------- saved filters


def test_saved_filters_create_list_delete():
    from pyfsr.api.saved_filters import SavedFiltersAPI
    from pyfsr.query import Query

    log = []
    uq = "11111111-1111-4111-8111-111111111111"

    class C:
        def get(self, url, params=None, **kw):
            if url == "/api/3/model_metadatas":
                return {"hydra:member": [{"type": params["type"], "uuid": "m-" + params["type"]}]}
            return {"hydra:member": [{"uuid": uq, "name": "Mine", "models": "/api/3/model_metadatas/m-alerts"}]}

        def post(self, url, data=None, **kw):
            log.append(("POST", url, data))
            return {"uuid": "new", **data}

        def delete(self, url, **kw):
            log.append(("DELETE", url))

    api = SavedFiltersAPI(C())
    api.create("Mine", "alerts", Query().eq("severity.itemValue", "Critical"))
    _, url, body = log[-1]
    assert url == "/api/3/user_queries" and body["models"] == "/api/3/model_metadatas/m-alerts"
    assert body["name"] == "Mine" and body["query"]["filters"]
    assert [r["name"] for r in api.list("alerts")] == ["Mine"] and api.list("incidents") == []
    api.delete("Mine")
    assert log[-1] == ("DELETE", f"/api/3/user_queries/{uq}")


# --------------------------------------------------- non-admin picklist read


def test_picklist_field_map_falls_back_to_published_then_to_nothing():
    from pyfsr.api.picklists import PicklistsAPI
    from pyfsr.exceptions import PermissionError as FSRPermissionError

    paths = []

    class C:
        schema = None

        def get(self, url, **kw):
            paths.append(url.split("?")[0])
            if "staging_model_metadatas" in url:
                raise FSRPermissionError("no", None)
            if "denied" in kw.get("params", {}):
                raise FSRPermissionError("no", None)
            return {
                "hydra:member": [
                    {
                        "type": "alerts",
                        "attributes": [
                            {
                                "name": "severity",
                                "dataSource": {
                                    "query": {"filters": [{"field": "listName__name", "value": "Severity"}]}
                                },
                            }
                        ],
                    }
                ]
            }

    api = PicklistsAPI(C())
    assert api._field_map("alerts") == {"severity": "Severity"}
    assert paths == ["/api/3/staging_model_metadatas", "/api/3/model_metadatas"]

    class D(C):
        def get(self, url, **kw):
            raise FSRPermissionError("no", None)

    assert PicklistsAPI(D())._field_map("alerts") == {}


# ----------------------------------------------------- manual input message


def test_manual_input_no_options_message_names_the_likely_cause():
    from pyfsr.api.manual_input import _NO_OPTIONS

    assert "assigned to another user or team" in _NO_OPTIONS.format(id=5)


def test_view_template_widget_types_lists_types_per_module():
    from pyfsr.api.view_templates import ViewTemplatesAPI

    api = ViewTemplatesAPI(SimpleNamespace())
    cfg = {"rows": [{"columns": [{"widgets": [{"type": "slaCountDownClock", "config": {}}]}]}]}
    api.list_templates = lambda module=None: [  # type: ignore[method-assign]
        {"viewOptions": "detail", "isDefault": True, "module": "alerts", "config": cfg},
        {"viewOptions": "list", "isDefault": True, "module": "x", "config": cfg},
    ]
    assert [(u.type, u.modules) for u in api.widget_types()] == [("slaCountDownClock", ["alerts"])]
