"""Derived shapes of the :mod:`pyfsr.api.modules` schema-discovery API.

These are client-side summaries built from the appliance's staging-model
metadata (``/api/3/meta``), not wire entities. All are dict-compatible.
"""

from __future__ import annotations

from typing import Any

from pydantic import Field

from ._integration import ApiResult


class ModuleEntry(ApiResult):
    """One row of :meth:`~pyfsr.api.modules.ModulesAPI.list`.

    ``type`` is the singular module type used in record IRIs; ``plural`` is
    the collection name (they differ on some appliances); ``label`` is the
    friendliest display name the metadata offers.
    """

    type: str | None = None
    label: str | None = None
    plural: str | None = None


class ModuleField(ApiResult):
    """One field row inside a :class:`ModuleDescribe`.

    ``type`` is the metadata's field type (for reference fields this is the
    *target module's* type, e.g. ``alerts``); ``form_type`` is the UI form
    type (``picklist``, ``reference``, ...). ``picklist_values`` is present
    only when ``describe(..., with_values=True)`` resolved the friendly
    option values of a picklist-backed field.
    """

    name: str | None = None
    title: str | None = None
    type: str | None = None
    form_type: str | None = None
    required: bool = False
    picklist_name: str | None = None
    picklist_values: list[Any] = Field(default_factory=list)


class ModuleDescribe(ApiResult):
    """What :meth:`~pyfsr.api.modules.ModulesAPI.describe` returns for a module.

    On a hit: ``module``/``label``/``plural`` identify the module and
    ``fields`` lists its :class:`ModuleField` rows. On a miss the shape
    switches to ``{"error", "available"}`` -- ``error`` explains the miss and
    ``available`` lists every known module type; the hit-side fields stay at
    their defaults. Dict-compatible, so ``info["fields"]`` keeps working.
    """

    module: str | None = None
    label: str | None = None
    plural: str | None = None
    field_count: int = 0
    fields: list[ModuleField] = Field(default_factory=list)
    error: str | None = None
    available: list[str] = Field(default_factory=list)


class FieldHit(ApiResult):
    """One :meth:`~pyfsr.api.modules.ModulesAPI.find_field` match.

    ``module`` is the module type the field lives on; ``field`` is its
    :class:`ModuleField` row.
    """

    module: str | None = None
    field: ModuleField | None = None
