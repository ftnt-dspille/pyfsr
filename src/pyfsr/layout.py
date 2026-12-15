"""The layout tree behind dashboards, reports and detail/list view templates.

FortiSOAR stores a dashboard (``/api/3/dashboard``), a report (``/api/3/reporting``) and a module's
detail or list template (``system_view_templates``) the same way: a ``config`` whose ``rows`` is a
list of rows, each with ``columns``, each column with ``widgets`` (the tiles). A tile is
``{"type": ..., "config": {...}}`` and its config carries a ``wid``: the platform matches a saved
setting to its tile through that key.

:class:`Layout` edits that tree in place and nothing else. It never builds a record from scratch, so
every key it does not know about (``actionButtons``, ``workspace``, ``filterArray``, ...) survives, and
it never drops a ``wid``. The API classes that read and write the three kinds of record
(:class:`~pyfsr.api.dashboards.DashboardsAPI`, :class:`~pyfsr.api.reporting.ReportingAPI`,
:class:`~pyfsr.api.view_templates.ViewTemplatesAPI`) all go through it.

Example:
    >>> layout = Layout({"rows": []})
    >>> row = layout.add_row([{"style": "col-lg-6", "widgets": [{"type": "cardCount", "config": {"title": "Open"}}]}])
    >>> [t.type for t in layout.tiles()]
    ['cardCount']
    >>> wid = next(layout.tiles()).wid
    >>> layout.set_tile_config(wid, {"title": "Open alerts"})
    >>> layout.find(wid).title
    'Open alerts'
    >>> layout.remove_tile(wid)
    >>> layout.rows
    []
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

# Row structures the layout editor offers (its "Structure" buttons), by name. ``collapsible`` is the
# side that folds away: the editor's split view with a collapsible pane.
ROW_LAYOUTS: dict[str, dict[str, Any]] = {
    "one-column": {"styles": ["col-lg-12"]},
    "two-columns": {"styles": ["col-lg-6", "col-lg-6"]},
    "three-columns": {"styles": ["col-lg-4", "col-lg-4", "col-lg-4"]},
    "four-columns": {"styles": ["col-lg-3", "col-lg-3", "col-lg-3", "col-lg-3"]},
    "narrow-left": {"styles": ["col-lg-3", "col-lg-9"]},
    "narrow-right": {"styles": ["col-lg-9", "col-lg-3"]},
    "split-left": {"styles": ["col-lg-3", "col-lg-9"], "collapsible": 0},
    "split-right": {"styles": ["col-lg-9", "col-lg-3"], "collapsible": 1},
}
_LAYOUT_ALIASES = {
    "full": "one-column",
    "full-width": "one-column",
    "1": "one-column",
    "halves": "two-columns",
    "split": "two-columns",
    "2": "two-columns",
    "thirds": "three-columns",
    "3": "three-columns",
    "quarters": "four-columns",
    "4": "four-columns",
    "sidebar-left": "narrow-left",
    "sidebar-right": "narrow-right",
    "collapsible-left": "split-left",
    "collapsible-right": "split-right",
}


def row_layout(name: str) -> dict[str, Any]:
    """The column styles (and collapsible side) for a named row layout. ``ValueError`` on an unknown name."""
    key = str(name).strip().lower().replace("_", "-").replace(" ", "-")
    key = _LAYOUT_ALIASES.get(key, key)
    if key not in ROW_LAYOUTS:
        raise ValueError(f"unknown layout {name!r}; use one of {', '.join(ROW_LAYOUTS)}")
    return ROW_LAYOUTS[key]


def rows_from_layout(layout: str, tiles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Lay ``tiles`` (``{"type", "config"}``) out left to right in rows of ``layout``.

    One tile per column; when the tiles outnumber the columns, another row of the same layout starts.
    A last row with fewer tiles keeps the layout's widths and leaves the rest of its columns empty.
    """
    spec = row_layout(layout)
    styles = spec["styles"]
    rows: list[dict[str, Any]] = []
    for start in range(0, max(len(tiles), 1), len(styles)):
        chunk = tiles[start : start + len(styles)]
        columns = [{"style": st, "widgets": [chunk[i]] if i < len(chunk) else []} for i, st in enumerate(styles)]
        row = new_row(columns)
        if "collapsible" in spec:
            row["collapsible"] = True
            row["collapsibleIndex"] = spec["collapsible"]
        rows.append(row)
    return rows


ACTIONS = ("rename", "add_row", "remove_row", "move_row", "set_widget_config", "remove_widget")


@dataclass(frozen=True)
class Tile:
    """One tile found in a layout. ``widget`` is the live dict, so editing it edits the layout."""

    wid: str | None
    type: str | None
    title: str | None
    widget: dict[str, Any]
    column: dict[str, Any]
    row: dict[str, Any]
    rows: list[dict[str, Any]]


def new_wid() -> str:
    return str(uuid.uuid4())


def new_tile(spec: dict[str, Any]) -> dict[str, Any]:
    """A tile from ``{"type": ..., "config": {...}}``, given a ``wid`` when its config has none."""
    if not isinstance(spec, dict) or not spec.get("type"):
        raise ValueError("every tile needs a type, e.g. 'cardCount' or '<widgetName>-<version>'")
    config = dict(spec.get("config") or {})
    config.setdefault("wid", new_wid())
    return {"type": spec["type"], "config": config}


def new_row(columns: list[dict[str, Any]]) -> dict[str, Any]:
    """A row from ``[{"style": "col-lg-6", "widgets": [tile, ...]}, ...]`` with fresh ``wid`` keys."""
    if not columns:
        raise ValueError("a row needs at least one column")
    return {
        "columns": [
            {"widgets": [new_tile(t) for t in (c.get("widgets") or [])], "style": c.get("style") or "col-lg-12"}
            for c in columns
        ],
        "wid": new_wid(),
        "collapsible": False,
        "collapsibleIndex": 0,
        "_collapsed": False,
    }


class Layout:
    """A view onto a ``config`` dict's ``rows`` tree. Methods edit ``config`` in place."""

    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config

    @property
    def rows(self) -> list[dict[str, Any]]:
        rows = self.config.get("rows")
        if not isinstance(rows, list):
            rows = self.config["rows"] = []
        return rows

    # ------------------------------------------------------------------ read
    def tiles(self, rows: list[dict[str, Any]] | None = None) -> Iterator[Tile]:
        """Every tile, depth first, including tiles inside a nested ``rows`` tile."""
        rows = self.rows if rows is None else rows
        for row in rows:
            for col in row.get("columns") or []:
                for widget in col.get("widgets") or []:
                    cfg = widget.get("config") or {}
                    yield Tile(cfg.get("wid"), widget.get("type"), cfg.get("title"), widget, col, row, rows)
                    inner = cfg.get("rows")
                    if isinstance(inner, list):
                        yield from self.tiles(inner)

    def find(self, wid: str) -> Tile:
        for tile in self.tiles():
            if tile.wid == wid:
                return tile
        raise ValueError(f"no tile with wid {wid!r}")

    def summary(self) -> list[dict[str, Any]]:
        """Rows, columns and tiles as plain dicts: what an agent or a person needs to pick a ``wid``."""
        return [
            {
                "wid": row.get("wid"),
                "columns": [
                    {
                        "style": col.get("style"),
                        "tiles": [
                            {
                                "wid": (w.get("config") or {}).get("wid"),
                                "type": w.get("type"),
                                "title": (w.get("config") or {}).get("title"),
                            }
                            for w in col.get("widgets") or []
                        ],
                    }
                    for col in row.get("columns") or []
                ],
            }
            for row in self.rows
        ]

    def wireframe(self, width: int = 96) -> str:
        """The layout as a text wireframe: one box per tile, sized by its column width.

        Each box shows the tile's title (or type) and its type. A collapsible pane is marked ``<<``
        (folds left) or ``>>`` (folds right); an empty column shows as blank.

        Example::

            print(client.dashboards.layout("SOC wall").wireframe())
        """
        lines: list[str] = []
        for row in self.rows:
            cols = row.get("columns") or []
            spans = []
            for col in cols:
                m = re.search(r"col-lg-(\d+)", str(col.get("style") or ""))
                spans.append(int(m.group(1)) if m else 12 // max(len(cols), 1))
            total = sum(spans) or 12
            widths = [max(12, width * sp // total) for sp in spans]
            if widths:
                widths[-1] += max(0, width - sum(widths))  # rounding: every row ends at the same edge
            depth = max([len(c.get("widgets") or []) for c in cols] + [1])
            fold = row.get("collapsibleIndex") if row.get("collapsible") else None
            cells: list[list[str]] = []
            for i, (col, w) in enumerate(zip(cols, widths, strict=False)):
                inner = w - 2
                head = f" {spans[i]}/12" + (" >>" if fold == i and i else " <<" if fold == i else "")
                box = ["+" + head[:inner].ljust(inner, "-") + "+"]
                for tile in (col.get("widgets") or [])[:depth]:
                    cfg = tile.get("config") or {}
                    label = str(cfg.get("title") or tile.get("type") or "")
                    box.append("|" + (" " + label)[:inner].ljust(inner) + "|")
                    box.append("|" + (" [" + str(tile.get("type")) + "]")[:inner].ljust(inner) + "|")
                while len(box) < 1 + 2 * depth:
                    box.append("|" + " " * inner + "|")
                box.append("+" + "-" * inner + "+")
                cells.append(box)
            for k in range(len(cells[0]) if cells else 0):
                lines.append("".join(c[k] for c in cells))
        return "\n".join(lines)

    # ----------------------------------------------------------------- write
    def add_row(self, columns: list[dict[str, Any]], index: int | None = None) -> dict[str, Any]:
        row = new_row(columns)
        self.rows.insert(len(self.rows) if index is None else index, row)
        return row

    def _row_index(self, wid: str) -> int:
        for i, r in enumerate(self.rows):
            if r.get("wid") == wid:
                return i
        raise ValueError(f"no top-level row with wid {wid!r}")

    def remove_row(self, wid: str) -> None:
        self.rows.pop(self._row_index(wid))

    def move_row(self, wid: str, index: int) -> None:
        self.rows.insert(index, self.rows.pop(self._row_index(wid)))

    def set_tile_config(self, wid: str, config: dict[str, Any]) -> None:
        """Merge ``config`` into the tile's settings. The tile's ``wid`` never changes."""
        tile = self.find(wid)
        merged = {**(tile.widget.get("config") or {}), **config}
        merged["wid"] = wid
        tile.widget["config"] = merged

    def remove_tile(self, wid: str) -> None:
        """Remove a tile and any column or row that this leaves empty."""
        tile = self.find(wid)
        tile.column["widgets"].remove(tile.widget)
        if not tile.column["widgets"]:
            tile.row["columns"].remove(tile.column)
        if not tile.row["columns"]:
            tile.rows.remove(tile.row)

    # --------------------------------------------------------------- actions
    def apply(self, actions: list[dict[str, Any]]) -> list[str]:
        """Apply layout actions in order and say what each did.

        The layout actions are ``add_row {columns, index?}``, ``remove_row {wid}``,
        ``move_row {wid, index}``, ``set_widget_config {wid, config}`` and ``remove_widget {wid}``.
        ``rename`` is not a layout action: it changes the record, so the record's API handles it.
        Raises ``ValueError`` on an unknown action or a ``wid`` that is not there; apply to a copy
        (the record APIs do) when a half-applied list would matter.
        """
        done: list[str] = []
        for act in actions:
            kind = act.get("action")
            if kind == "add_row":
                row = self.add_row(act.get("columns") or [], act.get("index"))
                done.append(f"added row {row['wid']}")
            elif kind == "remove_row":
                self.remove_row(act["wid"])
                done.append(f"removed row {act['wid']}")
            elif kind == "move_row":
                self.move_row(act["wid"], int(act["index"]))
                done.append(f"moved row {act['wid']} to {act['index']}")
            elif kind == "set_widget_config":
                self.set_tile_config(act["wid"], act.get("config") or {})
                done.append(f"updated settings of {act['wid']}")
            elif kind == "remove_widget":
                self.remove_tile(act["wid"])
                done.append(f"removed tile {act['wid']}")
            else:
                raise ValueError(
                    f"unknown layout action {kind!r}; use " + ", ".join(a for a in ACTIONS if a != "rename")
                )
        return done
