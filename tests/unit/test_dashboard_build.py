"""dashboards.build: widget names + a named layout -> rows the layout editor would make."""

import pytest

from pyfsr.api.dashboards import DashboardsAPI
from pyfsr.layout import ROW_LAYOUTS, row_layout, rows_from_layout
from pyfsr.models import WidgetRecord


class FakeWidgets:
    def list(self, installed=None, name=None):
        return [
            WidgetRecord.model_validate({"name": "openWorkCount", "version": "1.0.0", "installed": True}),
            WidgetRecord.model_validate({"name": "openWorkCount", "version": "1.0.10", "installed": True}),
            WidgetRecord.model_validate({"name": "speedometer", "version": "1.1.0", "installed": True}),
        ]


class FakeClient:
    def __init__(self, existing=None):
        self.widgets = FakeWidgets()
        self.existing = existing or []
        self.posted = None
        self.put_args = None

    def get(self, endpoint, params=None, **kw):
        for rec in self.existing:
            if endpoint.endswith("/" + rec["uuid"]):
                return rec
        return {"hydra:member": self.existing}

    def post(self, endpoint, data=None, **kw):
        self.posted = data
        return {"uuid": "d-1", **data}

    def put(self, endpoint, data=None, **kw):
        self.put_args = (endpoint, data)
        return data


def styles(rows):
    return [[c["style"] for c in r["columns"]] for r in rows]


def types(rows):
    return [[w["type"] for c in r["columns"] for w in c["widgets"]] for r in rows]


def test_every_editor_structure_is_named():
    assert styles(rows_from_layout("one-column", [])) == [["col-lg-12"]]
    assert row_layout("halves") == ROW_LAYOUTS["two-columns"]
    assert row_layout("Split Left")["collapsible"] == 0
    with pytest.raises(ValueError, match="unknown layout"):
        row_layout("five-columns")


def test_widgets_wrap_into_new_rows_and_resolve_newest_version():
    c = FakeClient()
    DashboardsAPI(c).build(
        "SOC", ["openWorkCount", "speedometer", {"widget": "chart", "title": "Trend"}], layout="halves"
    )
    rows = c.posted["config"]["rows"]
    assert styles(rows) == [["col-lg-6", "col-lg-6"], ["col-lg-6", "col-lg-6"]]
    assert types(rows) == [["openWorkCount-1.0.10", "speedometer-1.1.0"], ["chart"]]
    assert rows[1]["columns"][0]["widgets"][0]["config"]["title"] == "Trend"
    assert all(w["config"]["wid"] for r in rows for col in r["columns"] for w in col["widgets"])
    assert c.posted["templateType"] == "dashboard"


def test_mixed_rows_and_collapsible_split():
    c = FakeClient()
    DashboardsAPI(c).build(
        "Ops",
        rows=[
            {"layout": "full", "widgets": ["openWorkCount"]},
            {"layout": "split-right", "widgets": ["speedometer", {"widget": "openWorkCount", "version": "1.0.0"}]},
        ],
    )
    rows = c.posted["config"]["rows"]
    assert styles(rows) == [["col-lg-12"], ["col-lg-9", "col-lg-3"]]
    assert rows[1]["collapsible"] is True and rows[1]["collapsibleIndex"] == 1
    assert rows[0]["collapsible"] is False
    assert types(rows)[1] == ["speedometer-1.1.0", "openWorkCount-1.0.0"]


def test_unknown_widget_suggests_close_names():
    with pytest.raises(ValueError, match="did you mean openWorkCount"):
        DashboardsAPI(FakeClient()).build("X", ["openWorkCont"])


def test_existing_name_refused_or_replaced_in_place():
    existing = [{"uuid": "d-9", "displayName": "SOC", "config": {"rows": [], "wid": "w", "keep": 1}}]
    with pytest.raises(ValueError, match="if_exists='replace'"):
        DashboardsAPI(FakeClient(existing)).build("SOC", ["speedometer"])
    c = FakeClient(existing)
    DashboardsAPI(c).build("SOC", ["speedometer"], layout="full", if_exists="replace")
    endpoint, data = c.put_args
    assert endpoint.endswith("/d-9")
    assert data["config"]["keep"] == 1 and types(data["config"]["rows"]) == [["speedometer-1.1.0"]]


def test_config_from_copies_an_existing_tile_with_a_new_wid():
    src = {
        "uuid": "d-2",
        "displayName": "Old",
        "config": {
            "rows": [
                {
                    "columns": [
                        {
                            "widgets": [
                                {
                                    "type": "speedometer-1.0.0",
                                    "config": {"wid": "old", "module": "alerts", "title": "Risk"},
                                }
                            ]
                        }
                    ]
                }
            ]
        },
    }
    c = FakeClient([src])
    DashboardsAPI(c).build("New", [{"widget": "speedometer", "config_from": True, "title": "Risk 2"}], layout="full")
    cfg = c.posted["config"]["rows"][0]["columns"][0]["widgets"][0]["config"]
    assert cfg["module"] == "alerts" and cfg["title"] == "Risk 2" and cfg["wid"] != "old"
    with pytest.raises(ValueError, match="no configured 'openWorkCount' tile"):
        DashboardsAPI(c).build("New2", [{"widget": "openWorkCount", "config_from": True}])


def test_wireframe_draws_columns_by_width():
    from pyfsr.layout import Layout

    rows = rows_from_layout("split-right", [{"type": "a-1.0.0", "config": {"title": "Big"}}, {"type": "b-1.0.0"}])
    text = Layout({"rows": rows}).wireframe(width=60)
    first = text.splitlines()[0]
    assert first.startswith("+ 9/12") and " 3/12 >>" in first
    assert "Big" in text and "[b-1.0.0]" in text
