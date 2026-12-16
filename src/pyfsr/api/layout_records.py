"""Records whose ``config`` is a layout tree: dashboards, reports (and, via a helper, view templates).

:class:`LayoutRecordsAPI` is the shared base for :class:`~pyfsr.api.dashboards.DashboardsAPI` and
:class:`~pyfsr.api.reporting.ReportingAPI`. It reads the stored record, edits its layout with
:class:`~pyfsr.layout.Layout` and writes it back, so a change never rebuilds a record from scratch
and never loses a key it does not know about.
"""

from __future__ import annotations

import copy
import difflib
from dataclasses import dataclass, field
from typing import Any, Generic, TypeVar

from pydantic import BaseModel

from ..layout import Layout, new_row, new_wid, rows_from_layout
from ..pagination import extract_members
from .base import BaseAPI

# The info.json ``pages`` name for each kind of layout record (view templates span several pages).
_PAGE_NAMES = {"dashboard": "Dashboard", "reporting": "Reports"}

# Tile types the platform ships (not widgets from the widget store); seen on 8.0 dashboards.
BUILTIN_TILE_TYPES = (
    "chart",
    "cardCount",
    "cardList",
    "simpleGrid",
    "grid",
    "sectionHeader",
    "performanceMetrics",
    "relationshipCount",
    "roiCalculator",
    "lineItem",
    "tabs",
    "rows",
)

_UUID_LEN = 36

R = TypeVar("R", bound=BaseModel)


@dataclass
class LayoutChange(Generic[R]):
    """The result of :meth:`LayoutRecordsAPI.update`: the stored record, what was done, and whether it changed."""

    record: R
    done: list[str] = field(default_factory=list)
    changed: bool = False


@dataclass
class LayoutDeleted:
    """What :meth:`LayoutRecordsAPI.delete` removed."""

    deleted: bool
    uuid: str
    name: str | None


def _looks_like_uuid(value: str) -> bool:
    return len(value) == _UUID_LEN and value.count("-") == 4


class ConfiguredTile(BaseModel):
    """A tile already configured on a record: which record, its tile type and its settings."""

    record: str | None
    type: str
    config: dict[str, Any]


class TileCheck(BaseModel):
    """A placed tile that would show empty: settings its widget's form requires are ``missing``, or
    ``wrong_page`` is set (the pages the widget is built for, which do not include this kind of record)."""

    row: int
    column: int
    type: str
    title: str | None
    missing: list[str]
    wrong_page: list[str] | None = None


class LayoutPlan(BaseModel):
    """What :meth:`LayoutRecordsAPI.build` would save, without saving it (:meth:`LayoutRecordsAPI.plan`).

    Attributes:
        rows: the rows ``build`` would write.
        wireframe: the same rows drawn as text.
        needs_config: tiles missing settings their widget's form requires, or placed on a kind of page
            their widget is not built for (``wrong_page``); empty means ready.
    """

    rows: list[dict[str, Any]]
    wireframe: str
    needs_config: list[TileCheck]

    @property
    def ready(self) -> bool:
        return not self.needs_config


class LayoutRecordsAPI(BaseAPI, Generic[R]):
    """Create, read, change and delete records that hold a layout tree.

    Subclasses set ``_BASE`` (the collection path), ``_MODEL`` (the typed record), ``_TEMPLATE_TYPE`` (the
    ``templateType`` a new record gets) and ``_NOUN`` (for messages).
    """

    _BASE = ""
    _MODEL: type[R]
    _TEMPLATE_TYPE = ""
    _NOUN = "record"

    # ------------------------------------------------------------------ read
    def _raw_find(self, name_or_uuid: str) -> dict[str, Any]:
        """The stored record by uuid or exact ``displayName``; ``ValueError`` when none or several match."""
        if _looks_like_uuid(name_or_uuid):
            rec = self.client.get(f"{self._BASE}/{name_or_uuid}")
            assert isinstance(rec, dict)
            return rec
        hits = [
            m
            for m in extract_members(self.client.get(self._BASE, params={"displayName": name_or_uuid, "$limit": 50}))
            if isinstance(m, dict) and m.get("displayName") == name_or_uuid
        ]
        if not hits:
            raise ValueError(f"no {self._NOUN} named {name_or_uuid!r}")
        if len(hits) > 1:
            raise ValueError(
                f"{len(hits)} {self._NOUN}s are named {name_or_uuid!r}; pass the uuid: "
                + ", ".join(str(h.get("uuid")) for h in hits)
            )
        rec = self.client.get(f"{self._BASE}/{hits[0]['uuid']}")
        assert isinstance(rec, dict)
        return rec

    def layout(self, name_or_uuid: str) -> Layout:
        """The record's layout, to read (``summary()``, ``tiles()``). Edit through :meth:`update`, not this.

        Example::

            for tile in client.dashboards.layout("SOC wall").tiles():
                print(tile.wid, tile.type, tile.title)
        """
        rec = self._raw_find(name_or_uuid)
        return Layout(rec.setdefault("config", {}))

    # ----------------------------------------------------------------- write
    def create(self, name: str, rows: list[dict[str, Any]] | None = None, **extra: Any) -> R:
        """Create a record with rows of columns of tiles (each tile gets a ``wid``). Refuses an existing name.

        ``rows`` is ``[{"columns": [{"style": "col-lg-6", "widgets": [{"type": ..., "config": {...}}]}]}]``.

        Example::

            client.dashboards.create("SOC wall", [
                {"columns": [{"style": "col-lg-6", "widgets": [{"type": "myWidget-1.0.0"}]}]},
            ])
        """
        hits = [
            m
            for m in extract_members(self.client.get(self._BASE, params={"displayName": name, "$limit": 5}))
            if isinstance(m, dict) and m.get("displayName") == name
        ]
        if hits:
            raise ValueError(f"a {self._NOUN} named {name!r} already exists ({hits[0].get('uuid')}); use update")
        body: dict[str, Any] = {
            "displayName": name,
            "type": "rows",
            "templateType": self._TEMPLATE_TYPE,
            "hidden": False,
            "filterArray": [],
            "config": {"rows": [new_row(r.get("columns") or []) for r in rows or []], "wid": new_wid()},
            **extra,
        }
        saved = self.client.post(self._BASE, data=body)
        assert isinstance(saved, dict)
        return self._MODEL.model_validate(saved)

    def update(self, name_or_uuid: str, actions: list[dict[str, Any]]) -> LayoutChange[R]:
        """Change a record by actions, applied to the stored record.

        Actions: ``rename {name}``, ``add_row {columns, index?}``, ``remove_row {wid}``, ``move_row {wid, index}``,
        ``set_widget_config {wid, config}`` (merged; the tile's ``wid`` is kept) and ``remove_widget {wid}``.
        Every action is applied to a copy first: a bad action raises and nothing is written.

        Example::

            change = client.dashboards.update("SOC wall", [
                {"action": "rename", "name": "SOC wall 2"},
                {"action": "set_widget_config", "wid": wid, "config": {"title": "Open alerts"}},
            ])
            print(change.changed, change.done)
        """
        stored = self._raw_find(name_or_uuid)
        rec = copy.deepcopy(stored)
        layout = Layout(rec.setdefault("config", {}))
        done: list[str] = []
        for act in actions:
            if act.get("action") == "rename":
                rec["displayName"] = act["name"]
                done.append(f"renamed to {act['name']!r}")
            else:
                done += layout.apply([act])
        if rec == stored:
            return LayoutChange(self._MODEL.model_validate(stored), done, False)
        saved = self.client.put(f"{self._BASE}/{rec['uuid']}", data=rec)
        return LayoutChange(self._MODEL.model_validate(saved if isinstance(saved, dict) else rec), done, True)

    def delete(self, name_or_uuid: str) -> LayoutDeleted:
        """Delete a record by uuid or exact name. Refuses the default one (make another the default first).

        Example::

            result = client.dashboards.delete("SOC wall 2")
            print(result.deleted, result.uuid)
        """
        rec = self._raw_find(name_or_uuid)
        if rec.get("isDefault"):
            raise ValueError(f"{rec.get('displayName')!r} is the default {self._NOUN}; make another the default first")
        self.client.delete(f"{self._BASE}/{rec['uuid']}")
        return LayoutDeleted(True, str(rec["uuid"]), rec.get("displayName"))

    def place_widget(
        self,
        name_or_uuid: str,
        widget: str,
        version: str,
        *,
        title: str | None = None,
        config: dict[str, Any] | None = None,
        create: bool = True,
    ) -> tuple[R, str]:
        """Add an installed widget as a new row, creating the record when it does not exist.

        Returns ``(record, wid)``. The ``wid`` is how a later read finds the tile's saved settings.

        Example::

            record, wid = client.dashboards.place_widget("SOC wall", "myWidget", "1.0.0", title="Open")
        """
        cfg = dict(config or {})
        if title:
            cfg["title"] = title
        cfg.setdefault("wid", new_wid())
        columns = [{"style": "col-lg-6", "widgets": [{"type": f"{widget}-{version}", "config": cfg}]}]
        try:
            self._raw_find(name_or_uuid)
        except ValueError:
            if not create or _looks_like_uuid(name_or_uuid):
                raise
            return self.create(name_or_uuid, [{"columns": columns}]), cfg["wid"]
        change = self.update(name_or_uuid, [{"action": "add_row", "columns": columns}])
        return change.record, cfg["wid"]

    # ----------------------------------------------------------------- build
    def _tile_type(self, name: str, version: str | None, installed: dict[str, str]) -> str:
        """``<widget>-<version>`` for an installed widget; a built-in tile type (``chart``) as given."""
        if version:
            return f"{name}-{version}"
        if name in installed:
            return f"{name}-{installed[name]}"
        head, _, tail = name.rpartition("-")
        if head and tail[:1].isdigit():
            return name  # already <widget>-<version>
        if name in BUILTIN_TILE_TYPES:
            return name
        close = difflib.get_close_matches(name, list(installed) + list(BUILTIN_TILE_TYPES), n=3)
        hint = f"; did you mean {', '.join(close)}?" if close else ""
        raise ValueError(f"{name!r} is not an installed widget or a built-in tile type{hint}")

    def _installed_widgets(self) -> dict[str, str]:
        from .widgets import _version_key

        newest: dict[str, str] = {}
        widgets_api = getattr(self.client, "widgets", None)
        records = widgets_api.list(installed=True) if widgets_api is not None else []
        for rec in records:
            if rec.name and rec.version:
                if rec.name not in newest or _version_key(rec.version) > _version_key(newest[rec.name]):
                    newest[rec.name] = rec.version
        return newest

    def configured_tiles(
        self, widget: str, *, source: str | None = None, exclude: str | None = None
    ) -> list[ConfiguredTile]:
        """Settings of every tile of ``widget`` (any version) already placed on this kind of record.

        ``source`` limits the search to one record (name or uuid); ``exclude`` skips one record by name.
        Each entry is a
        :class:`ConfiguredTile` (``record``, ``type``, ``config``); reuse a ``config`` in
        :meth:`build` (``{"widget": ..., "config_from": True}`` does that for you).

        Example::

            for t in client.dashboards.configured_tiles("recordDistribution"):
                print(t.record, t.config.get("title"))
        """
        if source:
            records = [self._raw_find(source)]
        else:
            records = [
                m for m in extract_members(self.client.get(self._BASE, params={"$limit": 500})) if isinstance(m, dict)
            ]
        found: list[ConfiguredTile] = []
        for rec in records:
            if exclude and rec.get("displayName") == exclude:
                continue
            for tile in Layout(rec.get("config") or {}).tiles():
                ttype = tile.type or ""
                head, _, tail = ttype.rpartition("-")
                base = head if head and tail[:1].isdigit() else ttype
                settings = set(tile.widget.get("config") or {}) - {"wid", "title"}
                if base == widget and settings:  # a tile that was only placed, never configured, is skipped
                    found.append(
                        ConfiguredTile(record=rec.get("displayName"), type=ttype, config=tile.widget["config"])
                    )
        return found

    def _tiles(self, widgets: list[Any], installed: dict[str, str], exclude: str | None = None) -> list[dict[str, Any]]:
        tiles = []
        for w in widgets:
            spec = {"widget": w} if isinstance(w, str) else dict(w)
            name = spec.get("widget") or spec.get("type")
            if not name:
                raise ValueError(f"each widget needs a name (a string or {{'widget': ...}}), got {w!r}")
            config: dict[str, Any] = {}
            source = spec.get("config_from")
            if source:
                base = name.rpartition("-")[0] if name.rpartition("-")[2][:1].isdigit() else name
                found = self.configured_tiles(base, source=None if source is True else str(source), exclude=exclude)
                if not found:
                    where = "" if source is True else f" on {source!r}"
                    raise ValueError(f"no configured {base!r} tile{where} to copy settings from")
                config = copy.deepcopy(found[0].config)
                config.pop("wid", None)
            config.update(spec.get("config") or {})
            if spec.get("title"):
                config["title"] = spec["title"]
            tiles.append({"type": self._tile_type(name, spec.get("version"), installed), "config": config})
        return tiles

    def plan(
        self,
        widgets: list[Any] | None = None,
        *,
        layout: str = "two-columns",
        rows: list[dict[str, Any]] | None = None,
        name: str | None = None,
    ) -> LayoutPlan:
        """Dry run of :meth:`build`: the rows, a wireframe, and tiles missing required settings.

        Nothing is written. ``name`` is the record it is for: ``config_from`` never copies from it.
        Required settings come from each widget's edit form
        (``client.widgets.config_fields``); built-in tile types are not checked.

        Example::

            p = client.dashboards.plan(["speedometer", "insightCards"], layout="halves")
            print(p.wireframe)
            for t in p.needs_config:
                print(t.type, "needs", t.missing)
        """
        if not widgets and not rows:
            raise ValueError("give widgets, rows, or both")
        installed = self._installed_widgets()
        new_rows: list[dict[str, Any]] = []
        if widgets:
            new_rows += rows_from_layout(layout, self._tiles(widgets, installed, name))
        for r in rows or []:
            new_rows += rows_from_layout(
                r.get("layout") or layout, self._tiles(r.get("widgets") or [], installed, name)
            )
        checks: list[TileCheck] = []
        widgets_api = getattr(self.client, "widgets", None)
        for ri, row in enumerate(new_rows, 1):
            for ci, col in enumerate(row["columns"], 1):
                for tile in col["widgets"]:
                    head, _, tail = tile["type"].rpartition("-")
                    if not (head and tail[:1].isdigit()) or widgets_api is None:
                        continue  # built-in tile type
                    spec = widgets_api.config_fields(head, version=tail)
                    cfg = tile.get("config") or {}
                    missing = [k for k in spec.required if cfg.get(k) in (None, "", [], {})]
                    page = _PAGE_NAMES.get(self._TEMPLATE_TYPE)
                    wrong = list(spec.pages) if page and spec.pages and page not in spec.pages else None
                    if missing or wrong:
                        checks.append(
                            TileCheck(
                                row=ri,
                                column=ci,
                                type=tile["type"],
                                title=cfg.get("title"),
                                missing=missing,
                                wrong_page=wrong,
                            )
                        )
        return LayoutPlan(rows=new_rows, wireframe=Layout({"rows": new_rows}).wireframe(), needs_config=checks)

    def build(
        self,
        name: str,
        widgets: list[Any] | None = None,
        *,
        layout: str = "two-columns",
        rows: list[dict[str, Any]] | None = None,
        if_exists: str = "error",
        strict: bool = False,
        **extra: Any,
    ) -> R:
        """Make a record from widget names and a named layout, the way the layout editor lays rows out.

        ``widgets`` is a list of widget names (the newest installed version is used), built-in tile
        types (``"chart"``, ``"cardCount"``) or dicts ``{"widget", "version"?, "title"?, "config"?,
        "config_from"?}``. A widget placed with no settings shows empty until someone configures it, so
        give its ``config``, or ``config_from=True`` to copy the settings of the first tile of that
        widget already on the box (``config_from="<record name>"`` to copy from one record);
        ``config`` and ``title`` are then merged over the copy. :meth:`configured_tiles` lists them.
        They fill ``layout``'s columns left to right, one per column, starting a new row when a row
        is full. For rows with different layouts, pass ``rows=[{"layout": ..., "widgets": [...]}, ...]``
        instead (or as well: ``rows`` come after ``widgets``).

        Layouts (the editor's Structure buttons): ``one-column``, ``two-columns``, ``three-columns``,
        ``four-columns``, ``narrow-left`` (25/75), ``narrow-right`` (75/25), and ``split-left`` /
        ``split-right``: 25/75 and 75/25 with the narrow pane collapsible. Aliases: ``full``,
        ``halves``/``split``, ``thirds``, ``quarters``, ``sidebar-left``/``sidebar-right``.

        ``if_exists``: ``"error"`` (default) refuses an existing name; ``"replace"`` rewrites that
        record's rows in place (same uuid, other settings kept). ``strict=True`` refuses to save while
        any tile lacks a setting its widget's form requires; :meth:`plan` shows the same check, plus a
        wireframe, without saving.

        Example::

            client.dashboards.build("SOC wall", ["openWorkCount", "socSeverityBars"], layout="halves")
            client.dashboards.build("Ops", rows=[
                {"layout": "full", "widgets": [{"widget": "systemOverview", "title": "Health"}]},
                {"layout": "split-right", "widgets": [
                    {"widget": "recordDistribution", "config_from": True},
                    {"widget": "speedometer", "config": {"title": "Risk"}},
                ]},
            ])
        """
        if if_exists not in ("error", "replace"):
            raise ValueError("if_exists must be 'error' or 'replace'")
        planned = self.plan(widgets, layout=layout, rows=rows, name=name)
        if strict and planned.needs_config:
            lines = "; ".join(
                f"row {t.row} col {t.column} {t.type}: "
                + (f"built for {', '.join(t.wrong_page)} only" if t.wrong_page else ", ".join(t.missing))
                for t in planned.needs_config
            )
            raise ValueError(f"tiles need settings their widget requires (pass config or config_from): {lines}")
        new_rows = planned.rows
        try:
            stored = self._raw_find(name)
        except ValueError:
            stored = None
        if stored is None:
            body: dict[str, Any] = {
                "displayName": name,
                "type": "rows",
                "templateType": self._TEMPLATE_TYPE,
                "hidden": False,
                "filterArray": [],
                "config": {"rows": new_rows, "wid": new_wid()},
                **extra,
            }
            saved = self.client.post(self._BASE, data=body)
            assert isinstance(saved, dict)
            return self._MODEL.model_validate(saved)
        if if_exists == "error":
            raise ValueError(
                f"a {self._NOUN} named {name!r} already exists ({stored.get('uuid')}); pass if_exists='replace'"
            )
        rec = copy.deepcopy(stored)
        rec.setdefault("config", {})["rows"] = new_rows
        rec.update(extra)
        saved = self.client.put(f"{self._BASE}/{rec['uuid']}", data=rec)
        return self._MODEL.model_validate(saved if isinstance(saved, dict) else rec)
