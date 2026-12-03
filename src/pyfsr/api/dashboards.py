"""The dashboards module: ``client.dashboards``.

Create, read, change and delete dashboards (``/api/3/dashboard``) without hand-writing their JSON.
A dashboard is rows of columns of tiles; every tile carries a ``wid`` and a saved setting is matched
to its tile through it, so these methods edit the stored record and never rebuild one.

The tile configs the platform's own tiles use (Card Count, Chart, ...) are large and tuned, so there
are no presets: read a tile that already exists (``client.dashboards.layout(name)``, then the tile's
``widget["config"]``) and reuse it.

Example:
    .. code-block:: python

        dash = client.dashboards.create("SOC wall", [
            {"columns": [{"style": "col-lg-6", "widgets": [{"type": "myWidget-1.0.0", "config": {"title": "Open"}}]}]},
        ])
        tile = next(client.dashboards.layout("SOC wall").tiles())
        client.dashboards.update("SOC wall", [
            {"action": "set_widget_config", "wid": tile.wid, "config": {"title": "Open alerts"}},
        ])
        client.dashboards.delete("SOC wall")
"""

from __future__ import annotations

from typing import Any

from ..models import Dashboard
from ..pagination import extract_members
from .layout_records import LayoutRecordsAPI

_BASE = "/api/3/dashboard"


class DashboardsAPI(LayoutRecordsAPI[Dashboard]):
    """Dashboards (``/api/3/dashboard``): list, get, create, update, delete, place a widget."""

    _BASE = _BASE
    _MODEL = Dashboard
    _TEMPLATE_TYPE = "dashboard"
    _NOUN = "dashboard"

    def list(self, params: dict[str, Any] | None = None) -> list[Dashboard]:
        """List dashboards.

        Example::

            for dash in client.dashboards.list():
                print(dash.displayName, dash.isDefault)
        """
        members = [
            m
            for m in extract_members(self.client.get(_BASE, params={"$limit": 200, **(params or {})}))
            if isinstance(m, dict)
        ]
        return [Dashboard.model_validate(m) for m in members]

    def get(self, name_or_uuid: str) -> Dashboard:
        """One dashboard by exact name or uuid. ``ValueError`` when none or several match.

        Example::

            dash = client.dashboards.get("SOC wall")
            print(dash.uuid, dash.config["rows"])
        """
        return Dashboard.model_validate(self._raw_find(name_or_uuid))
