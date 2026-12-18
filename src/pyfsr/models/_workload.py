"""Models for workload management and field permissions (``client.workload``, ``client.roles``)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class FieldPermissionRule(BaseModel):
    """One field-level rule of a role's module permission (Roles > Set Field Permissions).

    ``can_read`` False hides the field; ``can_write`` False makes it read-only.
    """

    model_config = ConfigDict(populate_by_name=True)

    field: str
    can_read: bool = Field(alias="canRead")
    can_write: bool = Field(alias="canWrite")


class WidgetUse(BaseModel):
    """A view widget type and the modules whose default template uses it
    (:meth:`~pyfsr.api.view_templates.ViewTemplatesAPI.widget_types`)."""

    type: str
    modules: list[str]


class HandoverResult(BaseModel):
    """What :meth:`~pyfsr.api.workload.WorkloadAPI.handover` changed.

    ``reassigned`` maps each moved record uuid to its new assignee IRI (``None`` when handed
    to nobody); ``comment`` is the uuid of the one handover note, if any.
    """

    reassigned: dict[str, str | None] = Field(default_factory=dict)
    comment: str | None = None
