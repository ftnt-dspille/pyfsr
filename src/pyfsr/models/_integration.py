"""Typed models for FortiSOAR integration API response shapes.

These cover the ``/api/integration/`` surface (connectors, configurations,
healthchecks, execute) and the ``/api/3/import_jobs`` / ``/api/3/export_jobs``
job records.  All models subclass :class:`ApiResult` which adds dict-compat
shims so existing code that does ``result["config_id"]`` keeps working while
new code uses ``result.config_id``.

Shapes are validated against a live 7.6.5 appliance -- see the pyfsr dev notes
for the capture script.
"""

from __future__ import annotations

from collections.abc import ItemsView, Iterator, KeysView, ValuesView
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field, RootModel, field_validator

from .types import RecordIRI

if TYPE_CHECKING:  # `_system` imports ApiResult from here -- defer to break the cycle.
    from ._system import Workflow


def _coerce_display_text(v: Any) -> Any:
    """Tolerate non-string display values (``title``/``description``/``tooltip``/
    ``placeholder``) from sloppy connector definitions.

    Connector authors sometimes put a bare int (e.g. an example port ``34510``)
    or a list in a free-text display field. FortiSOAR itself accepts these, so
    the SDK must too, rather than failing the whole ``definition()`` parse (which
    would silently drop the connector from a warmed catalog).

    Live-grounded sweep of all 93 configured connectors on .205:
      - ``int`` (e.g. listener_port ``10443``, placeholder ``365``) → stringify.
      - ``list`` (e.g. activedirectory object_dn placeholder
        ``['CN=user-name,...']``) → a 1-element list whose single element IS
        the real string; take ``v[0]`` (NOT ``str(v)``, which yields the Python
        repr ``"['CN=...']"``).
      - empty ``dict``/``list`` (e.g. misp payload placeholder ``{}``) → ``None``.
    """
    if v is None or isinstance(v, str):
        return v
    if isinstance(v, list):
        return v[0] if v else None
    if isinstance(v, dict) and not v:
        return None
    return str(v)


class ApiResult(BaseModel):
    """Dict-compatible base for typed API result shapes.

    Subclasses get attribute access (``r.config_id``) **and** dict-style
    subscripting (``r["config_id"]``), so callers don't need to migrate all at
    once.  Unknown fields from the wire are preserved under ``extra``.
    """

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    def __getitem__(self, key: str) -> Any:
        for name, info in type(self).model_fields.items():
            if key == name or key == info.alias:
                return getattr(self, name)
        extra = self.__pydantic_extra__ or {}
        if key in extra:
            return extra[key]
        prop = getattr(type(self), key, None)
        if isinstance(prop, property):
            return prop.__get__(self, type(self))
        raise KeyError(key)

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, str):
            return False
        try:
            self[key]
            return True
        except KeyError:
            return False

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def to_dict(self, *, by_alias: bool = True, exclude_none: bool = False) -> dict[str, Any]:
        return self.model_dump(by_alias=by_alias, exclude_none=exclude_none)


# ---------------------------------------------------------------------------
# Custom (non-Hydra) list envelope
# ---------------------------------------------------------------------------


class IntegrationListEnvelope(ApiResult):
    """The custom (non-Hydra) list envelope several ``/api/integration`` endpoints return.

    Unlike the JSON-LD collection wrapped by :class:`~pyfsr.pagination.HydraPage`
    (``hydra:member``/``hydra:totalItems``), endpoints like
    ``GET /api/integration/connectors/`` and
    ``GET /api/integration/configuration/`` page with a plain envelope::

        {"status": "...", "totalItems": 73, "itemsPerPage": 30,
         "nextPage": 2, "previousPage": null, "data": [ {...}, ... ]}

    Typed once here so callers parse it the same way everywhere (it has been
    mis-read as a bare list more than once). ``data`` stays ``list[Any]`` --
    the per-endpoint method validates each row into its own model.
    """

    status: str | None = None
    totalItems: int | None = None
    itemsPerPage: int | None = None
    nextPage: int | None = None
    previousPage: int | None = None
    data: list[Any] = Field(default_factory=list)

    @classmethod
    def parse(cls, response: Any) -> IntegrationListEnvelope:
        """Coerce a raw response into an envelope, tolerating a bare list/None.

        A dict is validated as the envelope; a bare list is wrapped as its
        ``data`` (some endpoints/versions return the array directly); anything
        else yields an empty envelope.
        """
        if isinstance(response, dict):
            return cls.model_validate(response)
        if isinstance(response, list):
            return cls(data=response)
        return cls()

    @property
    def has_next(self) -> bool:
        """Whether the envelope advertises a further page (``nextPage`` set)."""
        return self.nextPage is not None


# ---------------------------------------------------------------------------
# Connector listing
# ---------------------------------------------------------------------------


class ConnectorConfigSummary(ApiResult):
    """A single configuration entry embedded in the connector listing.

    From ``/api/integration/connectors/`` ``configuration[]``.
    """

    id: int | None = None
    config_id: str | None = None
    name: str | None = None
    default: bool = False


class InstalledConnector(ApiResult):
    """An installed connector entry from ``GET /api/integration/connectors/``.

    Only the fields that are stable and useful for code are typed; the rest
    (icons, descriptions, help links) live in ``extra``.
    """

    id: int | None = None
    name: str | None = None
    version: str | None = None
    label: str | None = None
    active: bool | None = None
    system: bool | None = None
    config_count: int | None = None
    status: str | None = None
    configurations: list[ConnectorConfigSummary] = Field(default_factory=list, alias="configuration")
    ingestion_supported: bool | None = None
    tags: list[Any] = Field(default_factory=list)

    @field_validator("tags", mode="before")
    @classmethod
    def _coerce_tags(cls, v):
        if isinstance(v, str):
            return [v]
        return v

    agent: str | None = None
    development: bool | None = None
    created: str | None = None
    modified: str | None = None
    publisher: str | None = None
    contributor: str | None = None
    rpm_installed: bool | None = None


# ---------------------------------------------------------------------------
# Connector definition (config schema + operations)
# ---------------------------------------------------------------------------


class ParamOption(ApiResult):
    """One choice of a ``select``/``multiselect`` connector-operation parameter.

    Normalized from the two wire shapes an operation's ``options[]`` uses (see
    :meth:`OperationParam.select_options`): a plain string ``"Basic"`` becomes
    ``ParamOption(value="Basic", title="Basic")``; a ``{"value": ..., "title":
    ...}`` dict maps straight across (either key may be absent -- the other
    fills in). ``value`` is what you send as the param; ``title`` is the label a
    UI shows.
    """

    value: Any = None
    title: str | None = None


class OperationParam(ApiResult):
    """One input parameter of a connector operation, from a connector definition.

    The ``parameters[]`` of an operation in
    ``POST /api/integration/connectors/<name>/<version>/?format=json``. ``value``
    is the declared default (its type varies by field). ``visible``/``editable``
    default to ``True`` when the wire omits them. ``onchange`` is typed
    recursively (``dict[str, list[OperationParam]]``) so conditional sub-params
    validate too; ``options`` stays ``list[Any]`` (plain strings or
    ``{value,title}`` dicts).

    Dynamic dropdowns: ``apiOperation`` names a sibling connector operation whose
    result populates the choices at render time (e.g. ``get_incident_severities``);
    ``apiOnchange=True`` re-calls it whenever a sibling field changes (cascading
    dropdowns). See the Connector Building Guide section "Dynamic Options from an
    Operation".
    """

    name: str | None = None
    title: str | None = None
    type: str | None = None
    description: str | None = None
    tooltip: str | None = None
    placeholder: str | None = None
    # Wire defaults: a param is not required unless stated, and visible/editable
    # unless the definition explicitly turns them off. Matching these here keeps
    # ``param.visible`` correct whether or not the key was present on the wire.
    required: bool = False
    value: Any = None
    visible: bool = True
    editable: bool = True
    # ``onchange``: a ``select`` param reveals further sub-params once a given
    # option is chosen -- ``{option_value: [sub-param, ...]}``. Live-grounded on
    # .205 (smtp_ng.send_email_new type/body_type, fortigate-firewall
    # block_ip.method, etc.): one level deep across 50 connectors (no nesting),
    # but typed RECURSIVELY so each sub-param is itself a validated
    # ``OperationParam`` -- otherwise sub-params land in ``__pydantic_extra__``
    # as raw dicts, BYPASSING this model's display-text coercion (the
    # activedirectory.add_group_members.object_dn placeholder arrives as a
    # 1-element list ``['CN=user-name,...']``; un-coerced it's a list a SQLite
    # write can't bind, truncating the whole warm_catalog connector section).
    onchange: dict[str, list[OperationParam]] = Field(default_factory=dict)
    # ``select``/``multiselect`` params carry their choices here. Kept
    # ``list[Any]`` because the wire mixes plain strings and ``{value,title}``
    # dicts within one list; :meth:`select_options` normalizes both to
    # :class:`ParamOption`. Previously undeclared, so choices fell into
    # ``__pydantic_extra__`` -- a UI/agent staging the call couldn't reach them
    # without re-parsing the raw definition.
    options: list[Any] = Field(default_factory=list)
    # Dynamic dropdowns (Connector Building Guide section "Dynamic Options from
    # an Operation"): ``apiOperation`` names the connector operation whose result
    # populates the choices; ``apiOnchange=True`` re-calls it whenever a sibling
    # field changes (cascading dropdowns like SAP-RFC's pick-a-module-then-its-
    # params-appear). Live-grounded across ~30 connectors (cisco-threatgrid,
    # salesforce, symantec-mss, fortinet-fortimanager, misp, sap-rfc, ...).
    apiOperation: str | None = None
    apiOnchange: bool = False

    @field_validator("title", "description", "tooltip", "placeholder", mode="before")
    @classmethod
    def _coerce_display_text(cls, v: Any) -> Any:
        """Delegate to the module-level :func:`_coerce_display_text` (shared with
        :class:`ConfigSchemaField`). See that function's docstring for the
        live-grounded coercion rules."""
        return _coerce_display_text(v)

    def select_options(self) -> list[ParamOption]:
        """The param's choices as normalized :class:`ParamOption`\\ s.

        Empty for a non-``select`` param. Tolerates both wire shapes: a bare
        string ``"Basic"`` yields ``ParamOption(value="Basic", title="Basic")``;
        a ``{"value","title"}`` dict maps across, defaulting a missing ``title``
        to ``str(value)`` (and a missing ``value`` to ``title``) so a caller
        always has both a send-value and a label.
        """
        out: list[ParamOption] = []
        for opt in self.options:
            if isinstance(opt, dict):
                value = opt.get("value", opt.get("title"))
                title = opt.get("title")
                if title is None and value is not None:
                    title = str(value)
                out.append(ParamOption(value=value, title=title))
            else:
                out.append(ParamOption(value=opt, title=str(opt)))
        return out


# Self-recursive ``onchange`` (dict[str, list[OperationParam]]) needs the
# class to exist in the module namespace before pydantic can resolve the
# forward ref -- rebuild now that ``OperationParam`` is defined.
OperationParam.model_rebuild()


class Operation(ApiResult):
    """One action a connector exposes, from its definition's ``operations[]``.

    Richer than :class:`~pyfsr.models._system.ConnectorOperation` (the Content-Hub
    catalog shape) -- this is the *runtime* definition, carrying typed
    :class:`OperationParam` inputs. ``visible``/``enabled`` default to ``True``
    when omitted. Dict-compatible (``op["operation"]`` still works).
    """

    operation: str | None = None
    title: str | None = None
    description: str | None = None
    annotation: str | None = None
    category: str | None = None
    # Visible/enabled unless the definition explicitly turns them off (matches
    # the wire default and the warm-catalog reader's ``op.get("visible", True)``).
    visible: bool = True
    enabled: bool = True
    parameters: list[OperationParam] = Field(default_factory=list)
    output_schema: Any = None

    @field_validator("parameters", mode="before")
    @classmethod
    def _coerce_parameters(cls, v: Any) -> Any:
        """Tolerate a param-less operation serialized as ``{}`` instead of ``[]``.

        Live-grounded on box 206 (8.0.0): ``fortinet-fortiai-proxy`` ships an
        operation whose ``parameters`` is an empty **dict**, not a list -- enough
        to fail the whole :class:`ConnectorDefinition` parse (so ``operations()``
        raised and the connector dropped out of a warmed catalog entirely).
        FortiSOAR treats an empty ``{}`` as "no parameters"; coerce it to ``[]``
        so one sloppy connector can't sink the definition. A non-empty dict is
        left as-is for pydantic to reject loudly (it's genuinely malformed)."""
        if isinstance(v, dict) and not v:
            return []
        return v

    def ui_params(
        self,
        *,
        required_only: bool = False,
        selections: dict[str, Any] | None = None,
    ) -> list[OperationParam]:
        """The params a UI/agent must render to stage this action, ordered.

        Returns the operation's :attr:`parameters` filtered to the **visible**
        ones (hidden params are platform-managed, not author-facing), ordered
        **required-first** then by declared order, and **deduped by name** -- a
        param that appears in several conditional ``onchange`` groups (e.g.
        ``block_ip``'s ``ip`` under each ``method`` option) collapses to its
        first occurrence, so the list reads as one form, not a repeated field.

        This is the schema every action-staging caller was re-deriving by hand
        (the fsr-playbook-framework MCP discovery tool's ``_param_sig`` /
        ``_required_params``). Each returned :class:`OperationParam` still
        carries its ``type``/``title``/``required`` and -- for a ``select`` -- its
        :meth:`~OperationParam.select_options`, so the caller picks valid param
        names and valid choice values straight from the definition.

        **Conditional reveal (``selections``).** A ``select`` param can gate
        further inputs via its :attr:`~OperationParam.onchange` map (option value
        → the sub-params that become active when it is chosen). By default those
        sub-params are **not** returned -- the base form only. Pass ``selections``
        (a ``{param_name: chosen_value}`` map of what the user has picked so far)
        to also include the sub-params those choices reveal, so you render only
        the fields actually needed for the current state. On box 206, choosing
        ``smtp/send_email_new``'s ``type`` reveals ``to``/``cc``/``bcc``::

            op.ui_params()                              # base params only
            op.ui_params(selections={"type": "Team"})   # base + to, cc, bcc

        Reveal is **recursive** (a revealed sub-param may itself be a gating
        ``select``) and matches a selection against the ``onchange`` keys by the
        value or its string form. Revealed params fold into the same
        visible/required-first/deduped result. Unrecognized selections (unknown
        param, or a value with no matching branch) are ignored.

        Pass ``required_only=True`` to keep just the required params.
        """
        selections = selections or {}
        seen: set[str] = set()
        collected: list[OperationParam] = []

        def visit(params: list[OperationParam]) -> None:
            for param in params:
                if not param.visible:
                    continue
                key = param.name or ""
                if key not in seen:
                    seen.add(key)
                    collected.append(param)
                # Conditional reveal: descend into the branch the caller selected.
                if param.onchange and param.name in selections:
                    chosen = selections[param.name]
                    revealed = param.onchange.get(chosen)
                    if revealed is None:
                        revealed = param.onchange.get(str(chosen))
                    if revealed:
                        visit(revealed)

        visit(self.parameters)
        # Stable sort keeps collection order within each required/optional group,
        # so a revealed param stays just after the choice that surfaced it.
        ordered = sorted(collected, key=lambda p: not p.required)
        if required_only:
            ordered = [p for p in ordered if p.required]
        return ordered


class ConnectorDefinition(ApiResult):
    """A connector's full definition (config schema + operations).

    Returned by :meth:`~pyfsr.api.connectors.ConnectorsAPI.definition` -- the
    ``POST /api/integration/connectors/<name>/<version>/?format=json`` payload
    ``warm_catalog`` reads to sync the installed connector catalog. ``category``
    may arrive as a string or a list; both are tolerated. Curated fields are
    typed; ``config_schema``/``configuration`` stay loose (shape varies by
    connector). Dict-compatible.
    """

    name: str | None = None
    version: str | None = None
    label: str | None = None
    description: str | None = None
    publisher: str | None = None
    category: str | list[str] | None = None
    active: bool | None = None
    cs_approved: bool | None = None
    cs_compatible: bool | None = None
    operations: list[Operation] = Field(default_factory=list)
    config_schema: ConfigSchema = Field(default_factory=lambda: ConfigSchema())
    configuration: Any = None


# Self-recursive ``ConnectorDefinition.config_schema`` forward-ref -- rebuild
# after ``ConfigSchema``/``ConfigSchemaField`` are defined (end of this block).
class ConfigSchemaField(ApiResult):
    """One field of a connector's configuration schema, from a connector
    definition's ``config_schema.fields[]``.

    Live-grounded on an 8.0.0 appliance (40 connectors) and cross-checked
    against ``fsr_connector_toolkit/CONNECTOR_BUILDING_GUIDE.md`` §"Configuration
    Parameters" (universal-property survey of 711 connectors / 29,066 fields):
    every field carries ``name``/``type``/``title``/``visible``/``editable``/
    ``required``; ``description``/``value``/``tooltip``/``placeholder`` are
    common; ``options``/``onchange`` appear on ``select``/conditional fields;
    Pattern-B ``isOnChange``/``onChangeParam``/``onChangeOption`` and the
    dynamic-options ``apiOperation``/``apiOnchange``/``renderer_type``/
    ``validation`` are declared too. ``type`` is one of the documented types
    (``text``/``password``/``checkbox``/``integer``/``select``/``json``/
    ``multiselect``/``file`` + aliases) ��� left as ``str | None`` rather than an
    enum because the guide documents undocumented/legacy aliases (§"Type
    aliases") and typos in the wild that the loader drops. ``onchange`` reveals
    sub-fields when a controlling selection is made (keyed by the parent's
    option value, or ``"true"``/``"false"`` for checkboxes) -- typed RECURSIVELY
    so sub-fields validate too (microsoft-graph auth trees nest), mirroring
    :class:`OperationParam`. Display fields use the same shared display-text
    coercion as the other list-rendering models. Note: the guide warns of real
    field-name typos in published connectors (``tootltip``, ``Description``, …);
    the FortiSOAR loader is key-strict and drops them, so they're deliberately
    NOT modeled -- they fall through to ``extra`` as the loader itself does.
    """

    name: str | None = None
    type: str | None = None
    title: str | None = None
    description: str | None = None
    tooltip: str | None = None
    placeholder: str | None = None
    required: bool = False
    value: Any = None
    visible: bool = True
    editable: bool = True
    # ``options`` elements are plain strings OR ``{"value"/"title": ...}`` dicts
    # (see connectors._option_values), so stay ``list[Any]``.
    options: list[Any] = Field(default_factory=list)
    onchange: dict[str, list[ConfigSchemaField]] = Field(default_factory=dict)
    # Pattern-B conditional fields (CONNECTOR_BUILDING_GUIDE §"Conditional
    # Fields" Pattern B): a child declares which parent value makes it visible,
    # instead of the parent carrying an ``onchange`` block. ``onChangeParam`` is
    # the parent's ``title`` (not its ``name``); ``onChangeOption`` is the parent
    # value that triggers visibility. Declared (not ``extra``) so the walker
    # that resolves conditionals can read them as typed fields.
    isOnChange: bool = False
    onChangeParam: str | None = None
    onChangeOption: str | None = None
    # Dynamic dropdowns (§"Dynamic Options from an Operation"): ``apiOperation``
    # names the connector operation whose result populates the choices;
    # ``apiOnchange=True`` re-calls it whenever a sibling field changes. ``renderer_type``
    # overrides the default render (e.g. ``richtext``+``"html"``); ``validation``
    # is an integer-field constraint block.
    apiOperation: str | None = None
    apiOnchange: bool = False
    renderer_type: str | None = None
    validation: dict[str, Any] = Field(default_factory=dict)

    @field_validator("title", "description", "tooltip", "placeholder", mode="before")
    @classmethod
    def _coerce_display_text(cls, v: Any) -> Any:
        return _coerce_display_text(v)


class ConfigSchema(ApiResult):
    """A connector's configuration schema -- always ``{fields: [...]}`` on the
    wire (live-verified: ``fields`` is the sole top-level key across 40
    connectors). Typed so the config-field walkers
    (``default_config``/``validate_config``/``required_config_fields``) read
    validated :class:`ConfigSchemaField` objects instead of raw dicts -- closing
    the ``dict[str, Any]`` escape hatch ``ConnectorDefinition.config_schema``
    used to be.
    """

    fields: list[ConfigSchemaField] = Field(default_factory=list)


# Resolve the recursive/forward refs now that all config-schema classes exist:
# ``ConfigSchemaField.onchange`` references itself, and ``ConnectorDefinition``
# (defined above) references ``ConfigSchema`` (defined here) via a forward ref.
ConfigSchemaField.model_rebuild()
ConnectorDefinition.model_rebuild()


# ---------------------------------------------------------------------------
# Connector configuration record
# ---------------------------------------------------------------------------


class ConnectorConfig(ApiResult):
    """A connector configuration record from ``/api/integration/configuration/``.

    Returned by ``create_configuration()``, ``update_configuration()``, and
    ``list_configurations()``.  ``config`` is the live field map -- its shape
    varies by connector.
    """

    id: int | None = None
    config_id: str | None = None
    name: str | None = None
    default: bool = False
    # Active flag: 1 == active. Verified int on the live wire (list, create, and
    # 7.x update all return the saved record). Kept as int so callers can rely on
    # ``cfg.status == 1``; unknown *fields* are still tolerated via extra="allow".
    # FortiSOAR 8.0's *update* echo instead nests an async op-envelope here
    # (``{"status":"finished","message":...}``) -- that conveys no active-flag, so
    # the validator coerces any non-int (dict/str) to None rather than failing.
    status: int | None = None

    @field_validator("status", mode="before")
    @classmethod
    def _coerce_status(cls, v: Any) -> int | None:
        if isinstance(v, bool):  # avoid True->1 surprises
            return None
        if isinstance(v, int):
            return v
        if isinstance(v, str):
            try:
                return int(v)
            except ValueError:
                return None
        return None  # dict op-envelope (8.0) or anything else -> no active flag

    config: dict[str, Any] = Field(default_factory=dict)
    connector: int | None = None
    agent: str | None = None
    # Owner teams, as bare team uuids on the wire. Non-empty = a Private configuration:
    # only those teams see it on the connector page and may run actions with it.
    teams: list[str] = Field(default_factory=list)
    remote_status: dict[str, Any] = Field(default_factory=dict)
    health_status: dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# Config validation
# ---------------------------------------------------------------------------


class ConfigValidationError(ApiResult):
    """A single field-level error from ``validate_config()``."""

    field: str | None = None
    code: str | None = None
    message: str | None = None
    valid_options: list[Any] | None = None
    expected: str | None = None


class ConfigValidationResult(ApiResult):
    """Return value of ``client.connectors.validate_config()``.

    ``valid`` is ``True`` only when ``missing`` and ``invalid`` are both empty.
    ``unknown`` fields are reported but do not make the config invalid.
    """

    valid: bool = False
    missing: list[str] = Field(default_factory=list)
    invalid: list[str] = Field(default_factory=list)
    unknown: list[str] = Field(default_factory=list)
    errors: list[ConfigValidationError] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Healthcheck
# ---------------------------------------------------------------------------


class HealthcheckResult(ApiResult):
    """Return value of ``client.connectors.healthcheck()``.

    ``status == "Available"`` is green.  ``status == "no-config"`` means the
    connector isn't configured on this instance (pyfsr-synthesised, not from
    the wire).
    """

    status: str | None = None
    message: str | None = None
    name: str | None = None
    version: str | None = None
    config_id: str | None = None
    request_id: str | None = None
    http_status: int | None = None
    ok: bool | None = Field(default=None, alias="_status")


class HealthcheckReport(RootModel):
    """The fleet sweep :meth:`~pyfsr.api.connectors.ConnectorsAPI.healthcheck_all` returns.

    A mapping view keyed by connector name over the per-connector
    :class:`HealthcheckResult` -- ``report["virustotal"]``, ``len(report)``,
    iteration over names, ``.keys()``/``.items()``/``.get()``,
    ``model_dump()`` for the plain dict. :attr:`failures` pulls the entries
    that did not come back green so a sweep's problems are one access away.
    """

    root: dict[str, HealthcheckResult]

    def __getitem__(self, name: str) -> HealthcheckResult:
        return self.root[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self.root)

    def __len__(self) -> int:
        return len(self.root)

    def __contains__(self, name: object) -> bool:
        return name in self.root

    def keys(self) -> KeysView[str]:
        return self.root.keys()

    def items(self) -> ItemsView[str, HealthcheckResult]:
        return self.root.items()

    def values(self) -> ValuesView[HealthcheckResult]:
        return self.root.values()

    def get(self, name: str, default: HealthcheckResult | None = None) -> HealthcheckResult | None:
        return self.root.get(name, default)

    @property
    def failures(self) -> dict[str, HealthcheckResult]:
        """Entries that did not come back green (``_status`` false, or an
        ``error``/``failed``/``unavailable`` status -- includes the sweep's own
        catch-all for connectors whose check raised). ``no-config`` entries are
        informational, not failures, and are excluded.
        """
        out: dict[str, HealthcheckResult] = {}
        for name, result in self.root.items():
            if result.ok is False or str(result.status or "").strip().lower() in {"error", "failed", "unavailable"}:
                out[name] = result
        return out


# ---------------------------------------------------------------------------
# Execute
# ---------------------------------------------------------------------------


class ExecuteResult(ApiResult):
    """Return value of ``client.connectors.execute()``.

    ``data`` is the connector's own output -- its shape varies by connector and
    operation.

    The last five fields are set only when the operation ran on an agent
    (``execute(agent=...)`` or an agent-bound configuration): the agent's name
    and agentId, the temporary playbook it ran through, that playbook's run pk,
    and whether the playbook and its collection were deleted afterwards.
    """

    operation: str | None = None
    status: str | None = None
    message: str | None = None
    data: Any = None
    agent: str | None = None
    agent_id: str | None = None
    via_playbook: str | None = None
    run_pk: str | None = None
    playbook_removed: bool | None = None

    @property
    def ok(self) -> bool:
        """True when the connector reported success (``status == "Success"``).

        Saves callers the recurring ``str(r.status).lower() == "success"`` check.
        Note (see ``ConnectorsAPI.execute``): an agent-bound, fire-and-forget call
        can succeed with empty ``data`` -- ``ok`` reflects ``status``, not ``data``.
        """
        return str(self.status).strip().lower() == "success"


# ---------------------------------------------------------------------------
# Install job status
# ---------------------------------------------------------------------------


class InstallJobStatus(ApiResult):
    """Progress record for a connector install import job.

    Returned by ``install_status()`` and ``wait_for_install()``.
    ``status == "Import Complete"`` means the install finished successfully.
    """

    status: str | None = None
    progressPercent: int | None = None
    errorMessage: str | None = None
    currentlyImporting: str | None = None


# ---------------------------------------------------------------------------
# ensure_version summary
# ---------------------------------------------------------------------------


class EnsureVersionResult(ApiResult):
    """Return value of ``client.connectors.ensure_version()``.

    ``action`` is one of ``"noop"``, ``"in_place"``, ``"restored"``,
    ``"reinstalled"``, or ``"failed"``.
    """

    action: str | None = None
    from_version: str | None = Field(default=None, alias="from")
    to: str | None = None
    backup: str | None = None
    configs_before: int = 0
    configs_after: int = 0


# ---------------------------------------------------------------------------
# install / dev-studio / misc connector shapes
# ---------------------------------------------------------------------------


class DependencyInstallResult(ApiResult):
    """The dependency (re)install acknowledgement.

    From ``POST /api/integration/connectors/dependencies_check/<name>/<version>/``
    (:meth:`~pyfsr.api.connectors.ConnectorsAPI.install_dependencies` -- the
    *Retry* button next to a failed *Requirements* badge). Live-captured
    shape: ``{"message": "Dependencies installation completed"}``; poll
    :meth:`~pyfsr.api.connectors.ConnectorsAPI.dependencies_status` (a
    :class:`DependencyStatus`) for the outcome.
    """

    message: str | None = None


class OutputSchemaResult(ApiResult):
    """The output-schema inference answer.

    From ``POST /api/integration/connector_output_schema/<name>/<version>/``
    (:meth:`~pyfsr.api.connectors.ConnectorsAPI.output_schema`). Live-captured
    shape: ``{"data": {"output_schema": {...}}, "status": "Success"}`` --
    :attr:`output_schema` unwraps the nested block. Note the UI resolves this
    endpoint's *failures* as successes too, so check :attr:`status` (and the
    payload) rather than trusting a 2xx.
    """

    status: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)

    @property
    def output_schema(self) -> dict[str, Any]:
        """The inferred output schema (the ``data.output_schema`` block)."""
        value = (self.data or {}).get("output_schema")
        return value if isinstance(value, dict) else {}


class RepublishResult(ApiResult):
    """What :meth:`~pyfsr.api.connectors.ConnectorsAPI.republish` did.

    Derived client-side: ``ok`` is always ``True`` on return (a failure
    raises), and ``dev_id`` is the dev-workspace twin id the recycle used.
    """

    ok: bool = False
    dev_id: str | int | None = None


class DevWorkspace(InstalledConnector):
    """A Connector Studio dev-workspace connector (``POST .../entity/{id}/``).

    The dev twin's record: everything an installed connector record carries,
    plus the editor bundle -- ``data`` (the workspace's own connector payload)
    and ``tree`` (the workspace file tree, ``{<dir>: {files: {...}, name, type,
    xpath}}``). ``development`` is ``True`` for the twin. ``id`` is overridden
    to ``int | str``: the dev-workspace entity id is opaque (``republish``
    treats it as a handle, never arithmetic).
    """

    id: int | str | None = None
    data: dict[str, Any] = Field(default_factory=dict)
    tree: dict[str, Any] = Field(default_factory=dict)


class DevFileContent(ApiResult):
    """One source file read from a dev workspace (``POST .../entity/{id}/files/``).

    Live-captured shape: a single ``fileContent`` key with the file's text.
    """

    file_content: str | None = Field(default=None, alias="fileContent")


class DevFileWriteResult(ApiResult):
    """The dev-workspace file save acknowledgement (``PUT .../entity/{id}/files/``).

    Live-captured shape: ``status`` (``"Success"``) plus the refreshed
    workspace ``tree`` (``{<dir>: {files: {...}, name, type, xpath}}``).
    Saved changes stay staged until
    :meth:`~pyfsr.api.connectors.ConnectorsAPI.dev_publish`.
    """

    status: str | None = None
    tree: dict[str, Any] = Field(default_factory=dict)


class ConfigurationLocation(ApiResult):
    """One configuration of a connector, mapped to the install that owns it.

    Derived by :meth:`~pyfsr.api.connectors.ConnectorsAPI.configurations_by_location`:
    ``agent`` is the owning install's hex agentId, ``""`` for the hub's own
    install. A configuration ``connector`` field carries the numeric install
    id it belongs to -- each agent holds its own install of the connector.
    """

    name: str | None = None
    config_id: str | None = None
    default: bool = False
    agent: str = ""


# ---------------------------------------------------------------------------
# Import / export jobs
# ---------------------------------------------------------------------------


class LogMessage(ApiResult):
    """A single entry from an import job's ``logMessages`` list."""

    message: str | None = None
    date: int | None = None


class ImportTriggerStatus(BaseModel):
    """The ``status`` object of an import-job trigger answer."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    result: str | None = None
    progress: int | None = None


class ImportTriggerResult(BaseModel):
    """What ``import_config.trigger()`` answers (``PUT /api/import/{job_uuid}``):
    ``{"@type": "ImportJob", "status": {"result": "Started import", "progress": 0}}``
    (live-verified on 8.0.1)."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    record_type: str | None = Field(default=None, alias="@type")
    status: ImportTriggerStatus | None = None


class ImportJobResult(ApiResult):
    """A ``/api/3/import_jobs`` record.

    Returned by ``import_config.import_file()`` and the lower-level job
    polling methods.  ``status == "Import Complete"`` means success.
    ``options`` is the server-generated import option tree (section → include
    flags).
    """

    id_iri: str | None = Field(default=None, alias="@id")
    record_type: str | None = Field(default=None, alias="@type")
    uuid: str | None = None
    id: int | None = None
    status: str | None = None
    errorMessage: str | None = None
    logMessages: list[LogMessage] = Field(default_factory=list)
    options: dict[str, Any] | list = Field(default_factory=dict)
    file: RecordIRI | dict[str, Any] | None = None
    # Client-side cross-reference (NOT a wire field): the SDK records the job
    # UUID the caller polled with, so callers using the dict-compat legacy path
    # ``result["jobUuid"]`` still get it. Declared here (typed) instead of
    # stashed into ``__pydantic_extra__`` so the field is visible on the model.
    jobUuid: str | None = None
    #: Bundled widgets/connectors ``import_file`` re-versioned before upload
    #: because the box already held that version: ``[{kind, name, from, to}]``.
    bumpedInstallers: list[dict[str, Any]] | None = None


class ExportJobResult(ApiResult):
    """A ``/api/3/export_jobs`` record.

    Returned by export polling in ``export_config``.
    ``status == "Export Complete"`` means the archive is ready for download.
    ``file`` is the ``/api/3/files/<uuid>`` record (or its IRI string) once
    the export finishes.
    """

    id_iri: str | None = Field(default=None, alias="@id")
    record_type: str | None = Field(default=None, alias="@type")
    uuid: str | None = None
    id: int | None = None
    status: str | None = None
    errorMessage: str | None = None
    fileName: str | None = None
    progressPercent: int | None = None
    currentlyExporting: str | None = None
    type: str | None = None
    file: RecordIRI | dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# Data ingestion (the "Configure Data Ingestion" wizard)
# ---------------------------------------------------------------------------


class DependencyStatus(ApiResult):
    """Python-dependency state for an installed connector.

    From ``GET /api/integration/connectors/dependencies_check/<name>/<version>/``.
    The UI maps ``dependencies_installed`` onto the tri-state badge
    ``Completed`` / ``Failed`` / ``In-Progress`` shown on the connector card.
    """

    dependencies_installed: bool | None = None
    message: str | None = None


class IngestionMetadata(ApiResult):
    """A ``/api/integration/data-import/`` record.

    The join between a connector *configuration* and the periodic task that
    drives its ingestion. The UI writes one of these per configuration and
    later re-finds the schedule through ``metadata.scheduleId`` -- without it
    the *Configure Data Ingestion* screen cannot show an existing schedule.
    """

    id: int | None = None
    name: str | None = None
    description: str | None = None
    configuration: str | None = None
    connector: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)
    sample_data: Any = None
    owners: list[Any] = Field(default_factory=list)
    created_by: str | None = None
    modified_by: str | None = None
    created_at: str | None = None
    modified_at: str | None = None
    data_mapping: Any = None
    playbooks: Any = None
    previous_config_id: str | None = None
    status: str | None = None

    @property
    def schedule_id(self) -> str | None:
        """The periodic-task id this configuration's ingestion runs under."""
        value = (self.metadata or {}).get("scheduleId")
        return str(value) if value not in (None, "") else None


class IngestionPlaybooks(ApiResult):
    """The tag-bucketed ingestion playbooks for one connector.

    FortiSOAR identifies ingestion playbooks purely by **record tag**: a
    playbook tagged ``fetch`` is the sample-data fetcher, ``ingest`` is the one
    the schedule fires, ``create``/``update`` are the record writers. A single
    playbook can carry several of these tags at once (FortiSIEM's
    *FortiSIEM > Ingest* is tagged ``ingest`` **and** ``create``).
    """

    fetch: Workflow | None = None
    ingest: Workflow | None = None
    create: Workflow | None = None
    update: Workflow | None = None

    def missing(self) -> list[str]:
        """Which of the four ingestion roles have no playbook."""
        return [role for role in ("fetch", "ingest", "create", "update") if getattr(self, role) is None]


class IngestionSetupResult(ApiResult):
    """What :meth:`~pyfsr.api.connectors.ConnectorsAPI.data_ingest_wizard` built.

    Mirrors the end state of the UI wizard: a per-configuration playbook
    collection, the cloned+rewritten ingestion playbooks inside it, the
    periodic task that fires the ``ingest`` playbook, and the
    ``data-import`` metadata record that ties them together.
    """

    connector: str | None = None
    version: str | None = None
    config_id: str | None = None
    config_name: str | None = None
    collection_uuid: str | None = None
    collection_name: str | None = None
    playbooks: list[Workflow] = Field(default_factory=list)
    ingest_playbook_iri: str | None = None
    schedule_id: str | None = None
    schedule_name: str | None = None
    scheduled: bool = False
    health_status: str | None = None
    cloned: bool = False
    dry_run: bool = False
    #: ``True`` when :meth:`~pyfsr.api.connectors.ConnectorsAPI.ensure_ingestion`
    #: found ingestion already configured and returned it without writing
    #: ("get"); ``False`` when the wizard actually built it ("make").
    existed: bool = False


class IngestionTeardownResult(ApiResult):
    """What :meth:`~pyfsr.api.connectors.ConnectorsAPI.remove_ingestion` removed.

    The inverse of :class:`IngestionSetupResult`: it records which of the
    wizard's four artifacts were torn down -- the periodic task, the
    ``data-import`` metadata record(s), and the per-configuration collection
    (which cascades the cloned playbooks). With ``dry_run=True`` the ``*_deleted``
    flags/counts stay ``False``/``0`` and the fields report what *would* be
    removed.
    """

    connector: str | None = None
    config_id: str | None = None
    schedule_name: str | None = None
    schedule_deleted: bool = False
    metadata_ids: list[int] = Field(default_factory=list)
    metadata_deleted: int = 0
    collection_uuid: str | None = None
    collection_deleted: bool = False
    dry_run: bool = False


class ConnectorUpgradeReport(ApiResult):
    """What :meth:`~pyfsr.api.connectors.ConnectorsAPI.upgrade` did (or, with ``dry_run``, would do)."""

    connector: str
    #: Versions installed on the tenant before the call, and the version in the folder.
    from_versions: list[str] = Field(default_factory=list, alias="from")
    to: str
    #: agentIds that hold the connector, and the names of its configurations.
    agents: list[str] = Field(default_factory=list)
    configurations: list[str] = Field(default_factory=list)
    #: config_ids whose Data Ingestion existed (and is rebuilt after the upgrade).
    ingestion: list[str] = Field(default_factory=list)
    #: Whether the folder ships ``playbooks/playbooks.json``.
    playbooks: bool = False
    dry_run: bool = False
    upgraded: bool = False
    #: Tenant versions removed after the agents moved to the new one.
    removed: list[str] = Field(default_factory=list)
    #: config_ids the tenant had dropped and the upgrade re-created.
    configurations_restored: list[str] = Field(default_factory=list)
    ingestion_rebuilt: list[str] = Field(default_factory=list)
    #: Configuration name -> its healthcheck status after the upgrade.
    health: dict[str, str] = Field(default_factory=dict)


class IngestionStatus(ApiResult):
    """The current data-ingestion state of one connector configuration.

    The read-only counterpart to
    :meth:`~pyfsr.api.connectors.ConnectorsAPI.data_ingest_wizard`: it inspects
    what the wizard would have built -- the per-configuration collection, the
    cloned ingestion playbooks, the periodic task, and the ``data-import``
    metadata record -- and reports whether each piece is present, without
    writing anything.
    """

    connector: str | None = None
    config_id: str | None = None
    #: ``True`` when the per-configuration ingestion collection exists.
    collection_exists: bool = False
    #: The ingestion playbooks found in that collection, bucketed by role.
    playbooks: IngestionPlaybooks = Field(default_factory=lambda: IngestionPlaybooks())
    #: ``data-import`` metadata record for this config, if one was written.
    metadata: IngestionMetadata | None = None
    schedule_id: str | None = None
    schedule_name: str | None = None
    #: ``True`` when a schedule exists and is enabled; ``None`` when unknown
    #: (no schedule referenced by the metadata record).
    schedule_enabled: bool | None = None

    @property
    def configured(self) -> bool:
        """Whether ingestion has been set up at all for this configuration.

        ``True`` once the collection exists **and** holds an ``ingest``-tagged
        playbook -- the minimum the *Trigger Ingestion Now* button needs. A
        configured setup may still be unscheduled (``schedule_id is None``).
        """
        return self.collection_exists and self.playbooks.ingest is not None
