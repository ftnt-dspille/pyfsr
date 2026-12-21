"""The views module — ``client.views``.

Resolve a module's **active** system view template (SVT) — the ``list``,
``detail``, or ``form`` layout the platform actually renders. A module can carry
several SVT rows for the same layout (duplicates both flagged ``isDefault``), so
the active layout must never be picked by name or flag; these methods resolve the
single live template. To enumerate or write the raw SVT rows instead, use
``client.modules_admin.get_view_templates(module)``.

Also serves the one view that isn't a module layout: :meth:`ViewsAPI.app` returns
the left-hand **navigation** view, whose section titles drive the ``views`` export
category, and :meth:`ViewsAPI.grid_columns` / :meth:`ViewsAPI.update_grid_columns`
read and rewrite the signed-in user's saved grid-column configuration (the list
view's column labels come from there, not from module metadata).
"""

from __future__ import annotations

from typing import Any

from ..models import NavigationView
from ..models._system import SystemViewTemplate
from .base import BaseAPI

#: Fixed canonical viewset segment. ``/api/views/1/...`` is the only routed
#: viewset (``0`` and ``2`` 404); the active layouts all hang off it.
_VIEWSET = 1

#: The three layout kinds a module exposes as system view templates.
_KINDS = ("list", "detail", "form")


class ViewsAPI(BaseAPI):
    """Resolve a module's **active** system view template (SVT) layout.

    A module can carry several SVT rows for the same layout — duplicates, both
    flagged ``isDefault: true`` — so the live layout must never be picked by name
    or flag. ``GET /api/views/1/modules-<module>-<kind>`` resolves the single
    active template the platform actually renders; that is what these methods
    return. To enumerate (or write) the raw SVT rows instead, use
    ``client.modules_admin.get_view_templates(module)``.

    Example:
        .. code-block:: python

            svt = client.views.detail("alerts")
            print(svt["uuid"], svt["type"])  # active detail layout

            # Walk the tabs of the detail layout to place a widget, etc.
            tabs = svt["config"].get("tabs", [])
    """

    def __init__(self, client):
        super().__init__(client)

    def resolve(self, module: str, kind: str = "detail") -> SystemViewTemplate:
        """Return the active SVT for ``module`` and layout ``kind``.

        Args:
            module: Module name (e.g. ``"alerts"``).
            kind: One of ``"list"``, ``"detail"`` (default), or ``"form"``.

        Returns:
            The resolved active system view template as a
            :class:`~pyfsr.models.SystemViewTemplate` (a ``type: "rows"`` layout
            for list/detail, ``type: "form"`` for form), including its ``uuid``,
            ``config``, ``module``, and ``isDefault``. Dict-compatible
            (``view["config"]``).

        Raises:
            ValueError: if ``kind`` is not one of the three layout kinds.

        Example::

            view = client.views.resolve("alerts", kind="list")
            print(view["uuid"], view["isDefault"])
        """
        if kind not in _KINDS:
            raise ValueError(f"kind must be one of {_KINDS}, got {kind!r}")
        result = self.client.get(f"/api/views/{_VIEWSET}/modules-{module}-{kind}")
        assert isinstance(result, dict)
        return SystemViewTemplate.model_validate(result)

    def detail(self, module: str) -> SystemViewTemplate:
        """Return the active **detail** (View Panel) layout SVT for ``module``.

        Example::

            detail = client.views.detail("alerts")  # the View Panel layout
            print(detail["config"])
        """
        return self.resolve(module, "detail")

    def listing(self, module: str) -> SystemViewTemplate:
        """Return the active **list** (grid) layout SVT for ``module``.

        Example::

            grid = client.views.listing("alerts")  # the list (grid) layout
        """
        return self.resolve(module, "list")

    def form(self, module: str) -> SystemViewTemplate:
        """Return the active **form** (add/edit) layout SVT for ``module``.

        Example::

            form = client.views.form("alerts")  # the add/edit layout (type "form")
        """
        return self.resolve(module, "form")

    def app(self) -> NavigationView:
        """Return the **"app" navigation view** (``GET /api/views/1/app``).

        Not a module layout: this is the single view record describing the
        left-hand navigation. ``config["navigation"]`` holds the top-level
        sections, whose titles are what the ``views`` export category ships.

        Args:

        Example::

            nav = client.views.app()
            print(nav.section_titles)  # e.g. ['Dashboard', 'AI', ...]
        """
        result = self.client.get(f"/api/views/{_VIEWSET}/app")
        assert isinstance(result, dict)
        return NavigationView.model_validate(result)

    def navigation_sections(self) -> list[str]:
        """Return the top-level navigation section titles, in display order.

        Convenience over :meth:`app` for the common case — validating or
        enumerating the sections available to the ``views`` export category.

        Example::

            print(client.views.navigation_sections())  # e.g. ['Dashboard', 'AI', ...]
        """
        nav = self.app()
        assert isinstance(nav, NavigationView)
        return nav.section_titles

    # ------------------------------------------------- saved grid columns

    def grid_columns(self) -> SystemViewTemplate:
        """Return the signed-in user's saved grid-column configuration.

        ``GET /api/views/1/grid_columns`` serves one record owned by the signed-in
        user (``type: "gridColumns"``): ``config`` maps each grid the user has
        touched (keyed by the grid's id) to its saved column list — order, widths,
        visibility, and each column's ``displayName``. The list view takes its
        column labels from this record, not from module metadata, so a field
        retitled through :meth:`~pyfsr.api.modules_admin.ModulesAdminAPI.set_field_title`
        keeps its old label in the grid until this record is rewritten with the
        fresh label (a stored column's ``filter.field`` snapshot follows the
        metadata; its ``displayName`` copy does not).

        Returns:
            The record as a :class:`~pyfsr.models.SystemViewTemplate` (the
            ``type: "gridColumns"`` row of the ``/api/views/1/{name}`` family;
            ``config`` maps grid ids to column lists). Every key round-trips
            through :meth:`update_grid_columns`, which PUTs the record back
            verbatim.

        Example::

            doc = client.views.grid_columns()
            cols = doc["config"]["983c83be-44e2-45a4-9877-3a1745192dd1"]
            print([c["displayName"] for c in cols])
        """
        # pyfsr-gap: this method IS the gap fix (lab-task #417). No pyfsr surface
        # read the saved grid-column record before it; the path mirrors the
        # app_config GET/PUT pattern on the same /api/views/1 viewset.
        return SystemViewTemplate.model_validate(self._grid_doc())

    def _grid_doc(self) -> dict[str, Any]:
        """The raw grid-columns record dict (what the write PUTs back verbatim)."""
        result = self.client.get(f"/api/views/{_VIEWSET}/grid_columns")  # pyfsr-gap: lab-task #417
        assert isinstance(result, dict)
        return result

    def update_grid_columns(self, config: dict[str, Any]) -> SystemViewTemplate:
        """Replace the saved grid-column configuration and commit via PUT.

        Full replacement of ``config``, not a merge: the record is re-read fresh,
        its ``config`` is substituted with ``config`` (every other key — ``uuid``,
        ``owner``, ``type`` — is preserved from the fresh read), and the document
        is PUT back to ``/api/views/1/grid_columns``. To change one grid's labels
        surgically, read with :meth:`grid_columns`, edit the entries you want, and
        pass the whole ``config`` back here.

        Args:
            config: The full ``config`` mapping of grid ids to column lists.

        Returns:
            The updated record as a :class:`~pyfsr.models.SystemViewTemplate`
            (the PUT answers the full row, live-verified on 8.0.1).

        Raises:
            ValueError: if ``config`` is empty (that would wipe every saved grid;
                there is no tested reset-to-defaults path).

        Example::

            doc = client.views.grid_columns()
            for col in doc["config"]["983c83be-44e2-45a4-9877-3a1745192dd1"]:
                if col.get("field") == "dwellTime":
                    col["displayName"] = "Dwell Time (Seconds)"
            client.views.update_grid_columns(doc["config"])  # full replacement
        """
        if not config:
            raise ValueError("config cannot be empty: it would wipe every saved grid")
        doc = self._grid_doc()
        doc["config"] = config
        # pyfsr-gap: the PUT side of the saved grid-column record (lab-task #417),
        # mirroring app_config's read-fresh-then-PUT-verbatim write.
        result = self.client.put(f"/api/views/{_VIEWSET}/grid_columns", data=doc)  # pyfsr-gap: lab-task #417
        assert isinstance(result, dict)
        return SystemViewTemplate.model_validate(result)
