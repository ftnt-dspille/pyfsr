"""Typed models for the workflow-engine authoring helpers (``client.wf_tools``)."""

from __future__ import annotations

from typing import Any

from ._integration import ApiResult


class DynamicVariable(ApiResult):
    """One FortiSOAR global ("dynamic") variable.

    From ``GET /api/wf/api/dynamic-variable/`` (whole list) and the create /
    update routes - see :class:`~pyfsr.api.wf_tools.WfToolsAPI`. Referenced in
    playbooks as ``{{ globalVars.<name> }}``. ``value`` and ``default_value``
    are strings on the wire even when they hold numbers or booleans.
    Dict-compatible (``var["value"]``) like every :class:`ApiResult`.
    """

    id: int | None = None
    name: str | None = None
    value: str | None = None
    default_value: str | None = None


class JinjaRender(ApiResult):
    """The workflow engine's Jinja-render response envelope.

    From ``POST /api/wf/api/jinja-editor/`` - see
    :meth:`~pyfsr.api.wf_tools.WfToolsAPI.render_raw`. ``result`` is the
    rendered value and can be any JSON shape (scalar, list, or dict), so it is
    typed loosely on purpose; use :meth:`~pyfsr.api.wf_tools.WfToolsAPI.render`
    to get the unwrapped value. Dict-compatible (``raw["result"]``).
    """

    result: Any = None
