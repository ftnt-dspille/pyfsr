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
