"""Records whose ``config`` is a layout tree: dashboards, reports (and, via a helper, view templates).

:class:`LayoutRecordsAPI` is the shared base for :class:`~pyfsr.api.dashboards.DashboardsAPI` and
:class:`~pyfsr.api.reporting.ReportingAPI`. It reads the stored record, edits its layout with
:class:`~pyfsr.layout.Layout` and writes it back, so a change never rebuilds a record from scratch
and never loses a key it does not know about.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any, Generic, TypeVar

from pydantic import BaseModel

from ..layout import Layout, new_row, new_wid
from ..pagination import extract_members
from .base import BaseAPI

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
