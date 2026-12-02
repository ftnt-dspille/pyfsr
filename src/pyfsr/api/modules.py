"""Module (schema) discovery: list modules and describe their fields.

A runtime discovery surface so a caller — or an agent — can learn the appliance's
schema before reading/writing records: which modules exist (and the
plural-vs-singular name that bites on FortiCloud), and each module's fields with
type, required-ness, and the picklist a field binds to.

Both read FortiSOAR's ``staging_model_metadatas`` (the same source
:class:`~pyfsr.api.picklists.PicklistsAPI` uses); results are cached in-process.
Accessed as ``client.modules`` (or the ``client.list_modules()`` /
``client.describe_module()`` shortcuts).

Example:
    >>> client.list_modules()[:3]
    [{'type': 'agents', 'label': 'Agent', 'plural': 'agents'}, ...]
    >>> client.describe_module("incidents")["fields"][0]
    {'name': 'name', 'title': 'Name', 'type': 'text', 'required': True,
     'picklist_name': None}
"""

from __future__ import annotations

import logging
from typing import Any

from ..models._modules import FieldHit, ModuleDescribe, ModuleEntry, ModuleField
from ..pagination import extract_members
from .base import BaseAPI
from .picklists import _picklist_name_from_attr

logger = logging.getLogger("pyfsr")

# No $relationships → small payload, enough for the module list.
_META_BASE = "/api/3/staging_model_metadatas?$limit=2147483647&$orderby=type"
# $relationships=true exposes each attribute's dataSource (picklist binding).
_META_FULL = _META_BASE + "&$relationships=true"
# Single-module fetch: params carry type=/module= and $relationships.
_META_SINGLE = "/api/3/staging_model_metadatas"


def _friendly(*candidates: Any) -> str:
    """Return the first non-empty candidate that isn't a Jinja template.

    Module/field ``displayName`` on a live appliance is often a template like
    ``{{ name }}`` rather than a human label; skip those in favour of a real
    ``descriptions.singular`` so search and printing read nicely.
    """
    for c in candidates:
        if c and isinstance(c, str) and "{{" not in c:
            return c
    # fall back to the first truthy value even if templated
    for c in candidates:
        if c:
            return str(c)
    return ""


class ModulesAPI(BaseAPI):
    """Live module + field schema discovery (cached in-process)."""

    def __init__(self, client):
        super().__init__(client)
        self._modules: list[ModuleEntry] | None = None
        self._described: dict[str, ModuleDescribe] = {}

    def clear_cache(self) -> None:
        """Drop the cached module list and per-module descriptions.

        Example::

            client.modules.clear_cache()  # next call re-fetches module metadata
        """
        self._modules = None
        self._described.clear()

    def list(self, *, refresh: bool = False) -> list[ModuleEntry]:
        """Return every module as typed, dict-compatible :class:`~pyfsr.models.ModuleEntry` rows (sorted).

        ``type`` is the singular module type used in record IRIs; ``plural`` is
        the collection name (they differ on some appliances). Cached after the
        first call; pass ``refresh=True`` to re-fetch.

        Note:
            This lists modules visible in the staging-model metadata. A module
            provided by a solution pack (e.g. ``scenario`` from SOC Simulator)
            may not appear here even though it's published and usable. To check
            whether a *specific* module exists (published), use
            :meth:`client.modules_admin.get_published <pyfsr.api.modules_admin.ModulesAdminAPI.get_published>`.

        Example::

            for mod in client.modules.list(refresh=True):
                print(mod["type"], mod["plural"])
        """
        if self._modules is not None and not refresh:
            return self._modules
        data = self.client.get(_META_BASE)
        members = extract_members(data)
        mods = [
            ModuleEntry(
                type=m.get("type"),
                label=_friendly(
                    m.get("displayName"),
                    (m.get("descriptions") or {}).get("singular"),
                    m.get("module"),
                    m.get("type"),
                ),
                plural=m.get("module"),
            )
            for m in members
            if m.get("type")
        ]
        mods.sort(key=lambda m: str(m.type))
        self._modules = mods
        return mods

    def describe(self, module: str, *, refresh: bool = False, with_values: bool = False) -> ModuleDescribe:
        """Describe one module's fields.

        Returns a typed :class:`~pyfsr.models.ModuleDescribe`: on a hit,
        ``module``/``label``/``plural``/``field_count``/``fields`` (each field
        a :class:`~pyfsr.models.ModuleField` with ``name``/``title``/``type``/
        ``required``/``picklist_name``). If the module isn't found, the shape
        switches to ``error`` + ``available`` listing the known module types.
        Cached per module. Dict-compatible, so ``info["fields"]`` keeps
        working.

        ``with_values=True`` additionally resolves each picklist-backed field's
        valid friendly values into ``picklist_values`` — so an AI authoring a
        record knows exactly which friendly strings are accepted (e.g. the
        ``AlertType`` options) before it submits.

        Example::

            info = client.modules.describe("alerts", with_values=True)
            print(info.field_count, info["fields"][0]["name"])
        """
        want = module.strip().lower()
        if not refresh and want in self._described:
            base = self._described[want]
            return self._with_picklist_values(base) if with_values else base
        # One module per fetch (~0.2 MB) rather than the whole catalog (~1.3 MB, seconds);
        # the full listing is only needed to name the alternatives when nothing matches.
        hit = None
        for key in ("type", "module"):
            data = self.client.get(_META_SINGLE, params={key: module, "$relationships": "true", "$limit": 5})
            members = extract_members(data)
            hit = next(
                (
                    m
                    for m in members
                    if str(m.get("type", "")).lower() == want or str(m.get("module", "")).lower() == want
                ),
                None,
            )
            if hit is not None:
                break
        if hit is None:
            members = extract_members(self.client.get(_META_BASE))
            types = sorted({m.get("type") for m in members if m.get("type")})
            return ModuleDescribe(error=f"module {module!r} not found", available=types)
        fields = []
        for a in hit.get("attributes") or []:
            if not isinstance(a, dict) or not a.get("name"):
                continue
            validation = a.get("validation")
            fields.append(
                ModuleField(
                    name=a.get("name"),
                    title=_friendly(
                        a.get("title"),
                        (a.get("descriptions") or {}).get("singular"),
                        a.get("displayName"),
                        a.get("name"),
                    ),
                    type=a.get("type") or a.get("formType"),
                    form_type=a.get("formType"),
                    required=bool(isinstance(validation, dict) and validation.get("required") is True),
                    picklist_name=_picklist_name_from_attr(a),
                )
            )
        out = ModuleDescribe(
            module=hit.get("type"),
            label=_friendly(
                hit.get("displayName"),
                (hit.get("descriptions") or {}).get("singular"),
                hit.get("module"),
                hit.get("type"),
            ),
            plural=hit.get("module"),
            field_count=len(fields),
            fields=fields,
        )
        self._described[want] = out
        return self._with_picklist_values(out) if with_values else out

    def _with_picklist_values(self, described: ModuleDescribe) -> ModuleDescribe:
        """Return a copy of a describe() result with ``picklist_values`` added to
        each picklist-backed field (friendly itemValues)."""
        if not described.fields:
            return described
        enriched = []
        for f in described.fields:
            f = f.model_copy()
            name = f.picklist_name
            if name:
                try:
                    f.picklist_values = self.client.picklists.options(name)
                except Exception as exc:
                    # Best-effort enrichment: a describe() call shouldn't fail just
                    # because one field's picklist lookup errored. But swallowing
                    # silently made "no values configured" indistinguishable from
                    # "the picklists API is down" — log so the latter is visible.
                    logger.warning("picklist lookup failed for %r (field %r): %s", name, f.name, exc)
                    f.picklist_values = []
            enriched.append(f)
        return described.model_copy(update={"fields": enriched})

    # ------------------------------------------------------------- search
    def search(self, query: str, *, refresh: bool = False) -> list[ModuleEntry]:
        """Return modules whose type, label, or plural contains ``query`` (case-insensitive).

        >>> [m.type for m in client.modules.search("incid")]
        ['incidents', 'security_incidents']
        """
        q = query.strip().lower()
        return [
            m
            for m in self.list(refresh=refresh)
            if q in str(m.type).lower() or q in str(m.label).lower() or q in str(m.plural).lower()
        ]

    def fields(self, module: str, *, refresh: bool = False) -> list[ModuleField]:
        """Shortcut for ``describe(module).fields`` (empty list if not found).

        Example::

            for field in client.modules.fields("alerts"):
                print(field.name, field.type, field.required)
        """
        return list(self.describe(module, refresh=refresh).fields)

    def find_field(
        self,
        name: str | None = None,
        *,
        type: str | None = None,
        required: bool | None = None,
        refresh: bool = False,
    ) -> list[FieldHit]:
        """Search fields across **all** modules.

        Filters (all optional, AND-combined): ``name`` substring (case-insensitive),
        exact field ``type``, and ``required``. Returns typed
        :class:`~pyfsr.models.FieldHit` rows (``{module, field}``).

        >>> client.modules.find_field(type="json")          # every JSON field, any module
        >>> client.modules.find_field(name="severity")      # where does 'severity' live
        """
        nq = name.strip().lower() if name else None
        hits: list[FieldHit] = []
        for mod in self.list(refresh=refresh):
            for f in self.fields(mod.type):
                if nq and nq not in str(f.name).lower() and nq not in str(f.title).lower():
                    continue
                if type is not None and f.type != type:
                    continue
                if required is not None and bool(f.required) != required:
                    continue
                hits.append(FieldHit(module=mod.type, field=f))
        return hits

    def format_module(self, module: str, *, refresh: bool = False, with_values: bool = True) -> str:
        """Return a human-readable description of a module and its fields.

        Handy for a quick "print one module as a sample" — e.g.
        ``print(client.modules.format_module("alerts"))``. By default it also
        lists the valid friendly values of each picklist field so an AI can see
        what to use.

        Example::

            text = client.modules.format_module("alerts")  # includes picklist values
            print(text)
        """
        d = self.describe(module, refresh=refresh, with_values=with_values)
        if d.error:
            return f"{d.error}\navailable: {', '.join(d.available)}"
        lines = [
            f"Module: {d['label']}  (type={d['module']}, plural={d['plural']})",
            f"Fields: {d['field_count']}",
            f"  {'NAME':<28} {'TYPE':<18} {'REQ':<4} {'TITLE'}",
            f"  {'-' * 28} {'-' * 18} {'-' * 4} {'-' * 20}",
        ]
        for f in d["fields"]:
            req = "yes" if f.get("required") else ""
            pick = f"  [picklist: {f['picklist_name']}]" if f.get("picklist_name") else ""
            lines.append(f"  {str(f['name']):<28} {str(f.get('type')):<18} {req:<4} {f.get('title', '')}{pick}")
            vals = f.get("picklist_values")
            if vals:
                shown = ", ".join(vals[:25]) + ("  …" if len(vals) > 25 else "")
                lines.append(f"  {'':<28} {'':<18} {'':<4} valid: {shown}")
        return "\n".join(lines)

    def print_module(self, module: str, *, refresh: bool = False) -> None:
        """Print :meth:`format_module` to stdout.

        Example::

            client.modules.print_module("alerts")
        """
        print(self.format_module(module, refresh=refresh))
