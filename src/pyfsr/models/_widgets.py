"""Typed models for the widget upload + publish surface (``client.widgets``).

Covers the widget record shape used across upload (``POST
/api/3/solutionpacks/install?$type=widget``), the development-workspace
manifest (``GET /api/3/widgets/development/<uuid>``), and the live listing
(``GET /api/3/widgets``). Shapes are live-verified against an 8.0 appliance —
see ``docs/plans/WIDGET_UPLOAD_PUBLISH_PLAN.md`` for provenance.
"""

from __future__ import annotations

from pydantic import Field

from ._integration import ApiResult


class WidgetRecord(ApiResult):
    """A widget record from ``client.widgets`` (upload/publish/list/get).

    Dict-compatible, so ``record["uuid"]`` works alongside ``record.uuid``.
    Fields not modeled here (``tree``, layout metadata, ...) stay in ``extra``.
    """

    id_iri: str | None = Field(default=None, alias="@id")
    uuid: str | None = None
    name: str | None = None
    version: str | None = None
    title: str | None = None
    subTitle: str | None = None
    draft: bool | None = None
    installed: bool | None = None
    enablePublish: bool | None = None
    metadata: dict | None = None

    @property
    def published(self) -> bool:
        """True once the widget is live -- installed and no longer a draft."""
        return bool(self.installed) and not bool(self.draft)


class WidgetConfigField(ApiResult):
    """One setting on a widget's edit form (``ng-model="config.<name>"``).

    Attributes:
        name: the config key (``config.<name>``); nested models give the top key.
        required: the form marks the control ``required`` (or ``ng-required``). A control shown only
            in some modes (``ng-if``) may be required only there.
        control: ``input``, ``select``, ``textarea`` or a directive name, plus ``:type`` for inputs.
        label: the label text tied to the control, when the form has one (often a translation key).
    """

    name: str
    required: bool = False
    control: str | None = None
    label: str | None = None


class WidgetConfigSpec(ApiResult):
    """What a widget asks for before it shows anything (:meth:`~pyfsr.api.widgets.WidgetsAPI.config_fields`).

    Attributes:
        widget: widget name.
        version: version the form was read from.
        fields: every setting on its edit form, in form order.
        pages: where the widget is built to go (``Dashboard``, ``Reports``, ``View Panel``, ``Listing``,
            ``Add Form``), from its ``info.json``; empty when the package does not say.
    """

    widget: str
    version: str | None = None
    fields: list[WidgetConfigField] = Field(default_factory=list)
    pages: list[str] = Field(default_factory=list)

    @property
    def required(self) -> list[str]:
        """Names of the settings the form requires."""
        return [f.name for f in self.fields if f.required]
