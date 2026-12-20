"""The dashboards module: ``client.dashboards``.

Create, read, change and delete dashboards (``/api/3/dashboard``) without hand-writing their JSON.
A dashboard is rows of columns of tiles; every tile carries a ``wid`` and a saved setting is matched
to its tile through it, so these methods edit the stored record and never rebuild one.

The quick way is :meth:`~pyfsr.api.layout_records.LayoutRecordsAPI.build`: widget names plus a named
row layout (the layout editor's Structure buttons: ``one-column`` ... ``four-columns``, ``narrow-left``,
``narrow-right``, ``split-left``, ``split-right``). Widget settings are large and specific to each widget, so
there are no presets: pass ``config``, or ``config_from=True`` to copy a tile already configured on the box.

Example:
    .. code-block:: python

        client.dashboards.build("SOC wall", rows=[
            {"layout": "full", "widgets": [{"widget": "systemOverview", "config_from": True}]},
            {"layout": "split-right", "widgets": [
                {"widget": "recordDistribution", "config_from": True},
                {"widget": "recordSummaryTile", "config_from": True},
            ]},
        ])

Lower level:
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

    def url(self, name_or_uuid: str) -> str:
        """The UI address of a dashboard: ``<base>/dashboard?module=<uuid>``.

        ``/dashboard/<uuid>`` looks right but silently redirects to the default dashboard.

        Example::

            print(client.dashboards.url("SOC wall"))
        """
        uuid = self.get(name_or_uuid).uuid
        return f"{self.client.base_url.rstrip('/')}/dashboard?module={uuid}"

    def get(self, name_or_uuid: str) -> Dashboard:
        """One dashboard by exact name or uuid. ``ValueError`` when none or several match.

        Example::

            dash = client.dashboards.get("SOC wall")
            print(dash.uuid, dash.config["rows"])
        """
        return Dashboard.model_validate(self._raw_find(name_or_uuid))
