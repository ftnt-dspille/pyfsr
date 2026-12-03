"""The layout tree engine and the record APIs built on it (dashboards, reports, view templates). Offline."""

from __future__ import annotations

import copy
import uuid

import pytest

from pyfsr.api.dashboards import DashboardsAPI
from pyfsr.api.reporting import ReportingAPI
from pyfsr.api.view_templates import ViewTemplatesAPI
from pyfsr.layout import Layout, new_row


def cols(*types, style="col-lg-6"):
    return [{"style": style, "widgets": [{"type": t, "config": {"title": t}} for t in types]}]


# ------------------------------------------------------------------------------------ the engine


def test_every_tile_and_row_gets_a_wid_and_a_given_wid_is_kept():
    row = new_row([{"widgets": [{"type": "a"}, {"type": "b", "config": {"wid": "mine"}}]}])
    wids = [w["config"]["wid"] for w in row["columns"][0]["widgets"]]
    assert wids[1] == "mine" and wids[0] and wids[0] != "mine" and row["wid"]
    with pytest.raises(ValueError, match="needs a type"):
        new_row([{"widgets": [{"config": {}}]}])
    with pytest.raises(ValueError, match="at least one column"):
        new_row([])


def test_set_tile_config_merges_and_can_never_change_or_drop_the_wid():
    layout = Layout({"rows": []})
    layout.add_row(cols("t"))
    wid = next(layout.tiles()).wid
    layout.set_tile_config(wid, {"title": "New", "module": "alerts", "wid": "attacker"})
    cfg = layout.find(wid).widget["config"]
    assert cfg == {"title": "New", "module": "alerts", "wid": wid}


def test_removing_the_last_tile_removes_its_empty_column_and_row_but_not_a_neighbour():
    layout = Layout({"rows": []})
    layout.add_row(cols("a", "b"))
    layout.add_row(cols("c"))
    a = next(t for t in layout.tiles() if t.type == "a").wid
    layout.remove_tile(a)
    assert [t.type for t in layout.tiles()] == ["b", "c"]
    for t in [t for t in layout.tiles() if t.type == "b"]:
        layout.remove_tile(t.wid)
    assert len(layout.rows) == 1 and [t.type for t in layout.tiles()] == ["c"]


def test_tiles_are_found_inside_a_nested_rows_tile():
    inner = new_row(cols("deep"))
    layout = Layout({"rows": [new_row([{"widgets": [{"type": "rows", "config": {"rows": [inner]}}]}])]})
    deep = next(t for t in layout.tiles() if t.type == "deep")
    layout.remove_tile(deep.wid)
    assert [t.type for t in layout.tiles()] == ["rows"]


def test_move_and_remove_row_and_unknown_things_raise_instead_of_guessing():
    layout = Layout({"rows": []})
    r1, r2 = layout.add_row(cols("a")), layout.add_row(cols("b"))
    layout.move_row(r2["wid"], 0)
    assert [r["wid"] for r in layout.rows] == [r2["wid"], r1["wid"]]
    layout.remove_row(r1["wid"])
    with pytest.raises(ValueError, match="no top-level row"):
        layout.remove_row("nope")
    with pytest.raises(ValueError, match="no tile"):
        layout.find("nope")
    with pytest.raises(ValueError, match="unknown layout action"):
        layout.apply([{"action": "explode"}])


def test_a_config_without_rows_gets_an_empty_list_and_other_keys_are_untouched():
    cfg = {"actionButtons": [1], "workspace": {"x": 1}}
    Layout(cfg).add_row(cols("a"))
    assert cfg["actionButtons"] == [1] and cfg["workspace"] == {"x": 1} and len(cfg["rows"]) == 1


# ------------------------------------------------------------------- a fake platform for the APIs


class FakeBox:
    """Stores records by uuid under a base path; GET honours ?displayName=; PUT replaces."""

    def __init__(self, base, records=()):
        self.base, self.store, self.puts, self.deleted = base, {r["uuid"]: copy.deepcopy(r) for r in records}, [], []

    def get(self, path, params=None):
        if path == self.base:
            rows = [
                r
                for r in self.store.values()
                if not (params or {}).get("displayName") or r["displayName"] == params["displayName"]
            ]
            return {"hydra:member": copy.deepcopy(rows)}
        return copy.deepcopy(self.store[path.rsplit("/", 1)[1]])

    def post(self, path, data=None):
        rec = {**copy.deepcopy(data), "uuid": str(uuid.uuid4())}
        self.store[rec["uuid"]] = rec
        return copy.deepcopy(rec)

    def put(self, path, data=None):
        self.puts.append(copy.deepcopy(data))
        self.store[data["uuid"]] = copy.deepcopy(data)
        return copy.deepcopy(data)

    def delete(self, path):
        self.deleted.append(path)
        self.store.pop(path.rsplit("/", 1)[1])


def dash(name, uid=None, **kw):
    return {
        "uuid": uid or str(uuid.uuid4()),
        "displayName": name,
        "type": "rows",
        "templateType": "dashboard",
        "config": {"rows": []},
        **kw,
    }


def test_create_then_read_back_a_dashboard_with_wids_and_no_duplicate_names():
    box = FakeBox("/api/3/dashboard")
    api = DashboardsAPI(box)
    made = api.create("Wall", [{"columns": cols("cardCount")}])
    assert made.displayName == "Wall" and made.templateType == "dashboard"
    tile = next(api.layout("Wall").tiles())
    assert tile.type == "cardCount" and tile.wid
    with pytest.raises(ValueError, match="already exists"):
        api.create("Wall")


def test_update_edits_the_stored_record_keeps_unknown_keys_and_writes_once():
    box = FakeBox("/api/3/dashboard", [dash("Wall", "u1", filterArray=[{"k": 1}], extra="keep")])
    api = DashboardsAPI(box)
    wid = api.update("Wall", [{"action": "add_row", "columns": cols("t")}]).record.config["rows"][0]["columns"][0][
        "widgets"
    ][0]["config"]["wid"]
    change = api.update(
        "Wall",
        [
            {"action": "rename", "name": "Wall 2"},
            {"action": "set_widget_config", "wid": wid, "config": {"module": "alerts"}},
        ],
    )
    assert change.changed and len(box.puts) == 2
    stored = box.store["u1"]
    assert stored["extra"] == "keep" and stored["filterArray"] == [{"k": 1}] and stored["displayName"] == "Wall 2"
    assert stored["config"]["rows"][0]["columns"][0]["widgets"][0]["config"] == {
        "title": "t",
        "wid": wid,
        "module": "alerts",
    }


def test_a_bad_action_anywhere_in_the_list_writes_nothing():
    box = FakeBox("/api/3/dashboard", [dash("Wall", "u1")])
    api = DashboardsAPI(box)
    with pytest.raises(ValueError, match="no tile"):
        api.update("Wall", [{"action": "add_row", "columns": cols("t")}, {"action": "remove_widget", "wid": "nope"}])
    assert box.puts == [] and box.store["u1"]["config"]["rows"] == []


def test_an_update_that_changes_nothing_does_not_write():
    box = FakeBox("/api/3/dashboard", [dash("Wall", "u1")])
    assert DashboardsAPI(box).update("Wall", []).changed is False and box.puts == []


def test_a_name_matching_two_dashboards_asks_for_the_uuid_and_a_uuid_just_works():
    box = FakeBox(
        "/api/3/dashboard",
        [dash("Dup", "11111111-1111-1111-1111-111111111111"), dash("Dup", "22222222-2222-2222-2222-222222222222")],
    )
    api = DashboardsAPI(box)
    with pytest.raises(ValueError, match="pass the uuid"):
        api.get("Dup")
    assert api.get("11111111-1111-1111-1111-111111111111").displayName == "Dup"


def test_delete_refuses_the_default_dashboard_and_deletes_the_rest():
    box = FakeBox("/api/3/dashboard", [dash("Home", "u1", isDefault=True), dash("Spare", "u2")])
    api = DashboardsAPI(box)
    with pytest.raises(ValueError, match="default"):
        api.delete("Home")
    assert api.delete("Spare").deleted and box.deleted == ["/api/3/dashboard/u2"]


def test_place_widget_creates_a_missing_dashboard_or_appends_a_row_and_returns_the_wid():
    box = FakeBox("/api/3/dashboard")
    api = DashboardsAPI(box)
    rec, wid = api.place_widget("New", "myWidget", "1.0.0", title="Hi")
    tile = rec.config["rows"][0]["columns"][0]["widgets"][0]
    assert tile["type"] == "myWidget-1.0.0" and tile["config"] == {"title": "Hi", "wid": wid}
    rec2, wid2 = api.place_widget("New", "other", "2.0.0")
    assert len(rec2.config["rows"]) == 2 and wid2 != wid
    with pytest.raises(ValueError, match="no dashboard"):
        api.place_widget("Missing", "w", "1.0.0", create=False)


def test_reports_use_the_same_tree_and_template_type():
    box = FakeBox("/api/3/reporting")
    api = ReportingAPI(box)
    made = api.create("Weekly", [{"columns": cols("chart")}])
    assert made.templateType == "reporting"
    api.update("Weekly", [{"action": "add_row", "columns": cols("grid")}])
    assert [t.type for t in api.layout("Weekly").tiles()] == ["chart", "grid"]


class FakeTemplates:
    """system_view_templates by uuid, GET honouring ?name=/module=/viewOptions=."""

    def __init__(self, *rows):
        self.rows, self.puts = {r["uuid"]: copy.deepcopy(r) for r in rows}, []

    def get(self, path, params=None):
        if path == "/api/3/system_view_templates":
            p = params or {}
            hits = [
                r
                for r in self.rows.values()
                if all(r.get(k) == p[k] for k in ("name", "module", "viewOptions") if k in p)
            ]
            return {"hydra:member": copy.deepcopy(hits)}
        return copy.deepcopy(self.rows[path.rsplit("/", 1)[1]])

    def put(self, path, data=None):
        self.puts.append(copy.deepcopy(data))
        self.rows[data["uuid"]] = copy.deepcopy(data)
        return copy.deepcopy(data)


def detail(uid, name="Custom Detail", module="alerts", view="detail", config=None):
    return {
        "uuid": uid,
        "name": name,
        "module": module,
        "viewOptions": view,
        "type": "rows",
        "isDefault": False,
        "config": config
        if config is not None
        else {"rows": [], "actionButtons": [{"id": "a"}], "workspace": {"similarRecords": {"enable": True}}},
    }


def test_a_detail_template_layout_is_edited_in_place_and_keeps_buttons_and_workspace():
    box = FakeTemplates(detail("t1"))
    api = ViewTemplatesAPI(box)
    change = api.update_layout("Custom Detail", [{"action": "add_row", "columns": cols("myWidget-1.0.0")}])
    assert change.changed
    sent = box.puts[0]["config"]
    assert sent["actionButtons"] == [{"id": "a"}] and sent["workspace"]["similarRecords"]["enable"] is True
    assert sent["rows"][0]["columns"][0]["widgets"][0]["type"] == "myWidget-1.0.0"
    assert box.puts[0]["isDefault"] is False and box.puts[0]["module"] == "alerts"


def test_template_names_repeat_so_an_ambiguous_name_asks_for_module_and_view_and_a_uuid_works():
    box = FakeTemplates(
        detail("11111111-1111-1111-1111-111111111111", "Default Layout", "alerts", "detail"),
        detail("22222222-2222-2222-2222-222222222222", "Default Layout", "alerts", "list"),
        detail("33333333-3333-3333-3333-333333333333", "Default Layout", "incidents", "detail"),
    )
    api = ViewTemplatesAPI(box)
    with pytest.raises(ValueError, match="pass module= and view="):
        api.update_layout("Default Layout", [])
    change = api.update_layout(
        "Default Layout", [{"action": "add_row", "columns": cols("w-1.0.0")}], module="alerts", view="list"
    )
    assert change.changed and box.puts[0]["uuid"] == "22222222-2222-2222-2222-222222222222"
    assert api.update_layout("11111111-1111-1111-1111-111111111111", []).changed is False


def test_a_form_template_without_rows_is_refused_and_rename_is_not_a_layout_action():
    api = ViewTemplatesAPI(FakeTemplates(detail("t1", "F", view="form", config={"fields": []})))
    with pytest.raises(ValueError, match="no rows layout"):
        api.update_layout("F", [])
    api = ViewTemplatesAPI(FakeTemplates(detail("t2", "D")))
    with pytest.raises(ValueError, match="rename"):
        api.update_layout("D", [{"action": "rename", "name": "x"}])
    with pytest.raises(ValueError, match="no view template named"):
        api.update_layout("Nope", [])
