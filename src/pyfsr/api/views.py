"""The views module — ``client.views``.

Resolve a module's **active** system view template (SVT) — the ``list``,
``detail``, or ``form`` layout the platform actually renders. A module can carry
several SVT rows for the same layout (duplicates both flagged ``isDefault``), so
the active layout must never be picked by name or flag; these methods resolve the
single live template. To enumerate or write the raw SVT rows instead, use
``client.modules_admin.get_view_templates(module)``.

Also serves the one view that isn't a module layout: :meth:`ViewsAPI.app` returns
the left-hand **navigation** view, whose section titles drive the ``views`` export
category.
"""

from __future__ import annotations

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
