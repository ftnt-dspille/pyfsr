"""Generic CRUD for any FortiSOAR module.

``client.records("incidents")`` returns a :class:`RecordSet` bound to that
module, so callers don't hand-build ``/api/3/<module>`` URLs or unwrap Hydra
envelopes. This is the generic counterpart to the typed ``client.alerts`` API
and works for every module on the appliance::

    incidents = client.records("incidents")
    inc = incidents.get("0d2c...")                   # by uuid
    page = incidents.query(Query().eq("status.itemValue", "Open").limit(50))
    for rec in incidents.iterate(Query().gt("createDate", ts)):
        ...

Run offline against a replay capture (``demo_client``) -- a typed ``Alert``:

>>> client = demo_client()
>>> alert = client.records("alerts").get("9f0eb603-ac1e-41c3-b47b-444589beed39")
>>> (alert.name, type(alert).__name__)
('Response Capture Test Alert', 'Alert')
"""

from __future__ import annotations

import copy
import json
import logging
import re
import warnings
from collections.abc import Iterable, Iterator
from typing import TYPE_CHECKING, Any, Generic, Literal, TypeVar, overload

from pydantic import BaseModel, ConfigDict

from .exceptions import ValidationError
from .models import AggregateRow, BaseRecord, model_for
from .pagination import HydraPage, paginate
from .projection import project
from .query import Query

logger = logging.getLogger("pyfsr")

if TYPE_CHECKING:
    from .client import FortiSOAR

T = TypeVar("T", bound=BaseRecord)

_BULK_FAILURE_INDEX_RE = re.compile(r"index #(\d+)")


class BulkUpsertFailure(BaseModel):
    """One failed row from a :meth:`RecordSet.bulk_upsert` call.

    FortiSOAR's ``/api/3/bulkupsert/<module>`` reports failures as bare
    strings (not structured objects), e.g.::

        'POST method for object at index #2 in the request payload failed
         with error: {"type":"UnexpectedValueException","message":"..."}'

    ``index`` is parsed out of that string (0-based, matching the input
    ``rows`` list) when the message follows this shape; ``None`` if a future
    FortiSOAR version's message doesn't match, so a format change degrades to
    "no index" rather than raising. ``message`` is always the untouched raw
    string -- the caller doing precise error handling still has everything
    FortiSOAR returned. Live-verified against a real ``severity`` picklist
    rejection on FortiSOAR 8.0.0-6034.
    """

    model_config = ConfigDict(frozen=True)

    index: int | None
    message: str

    @classmethod
    def from_raw(cls, raw: str) -> BulkUpsertFailure:
        m = _BULK_FAILURE_INDEX_RE.search(raw)
        return cls(index=int(m.group(1)) if m else None, message=raw)


class BulkUpsertResult(BaseModel, Generic[T]):
    """Parsed result of a :meth:`RecordSet.bulk_upsert` call.

    Splits FortiSOAR's raw ``{"success": [...], "failure": [...]}`` 207-style
    envelope into typed, indexable pieces instead of leaving every caller to
    reach into that dict by hand. ``succeeded`` holds each created/updated
    record (parsed into the module's bound model unless the call used
    ``raw=True``); ``failed`` holds a :class:`BulkUpsertFailure` per rejected
    row. ``raw`` is the untouched server response, in case a caller needs a
    field this class doesn't surface.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    succeeded: list[Any]
    failed: list[BulkUpsertFailure]
    raw: dict[str, Any]

    @property
    def ok(self) -> bool:
        """True if every row succeeded (``failed`` is empty)."""
        return not self.failed

    def __len__(self) -> int:
        return len(self.succeeded) + len(self.failed)


def resolve_record_path(module: str, ref: str) -> str:
    """Build the ``/api/3/<module>/<uuid>`` path for a record reference.

    Accepts a full IRI (``/api/3/alerts/<uuid>`` -- returned as-is), the
    ``module:uuid`` shorthand, or a bare uuid (combined with ``module``).
    """
    if ref.startswith("/api/"):
        return ref
    if ":" in ref and "/" not in ref:
        mod, _, uuid = ref.partition(":")
        return f"/api/3/{mod}/{uuid}"
    return f"/api/3/{module}/{ref}"


def refuse_get_filter(params: dict[str, Any] | None, module: str) -> None:
    """Raise ``ValueError`` when ``params`` carries a ``$filter`` for a GET listing.

    ``GET /api/3/<module>`` has **no** ``$filter`` parameter: the appliance
    silently ignores it and returns every row (live-verified on 8.0.x -- even
    ``$filter=uuid eq '<a real uuid>'`` returns the unfiltered page, so a
    caller trusting it gets silent false results). The two working filters are:

    * :meth:`RecordSet.query` / :meth:`RecordSet.filter` with a
      :class:`~pyfsr.query.Query` -- the ``POST /api/query/<module>`` DSL, full
      AND/OR, pyfsr's ``like`` is a case-insensitive substring match;
    * the GET-native URL-param grammar, ``field$op=value`` params (AND-only,
      ``eq`` is the default operator, ``like`` is SQL LIKE -- explicit ``%``
      wildcards and the value lowercased), e.g.
      ``list(params={"name$like": "%case-000%"})``.
    """
    if params and "$filter" in params:
        raise ValueError(
            f"GET /api/3/{module} has no $filter parameter -- the appliance silently ignores it "
            "(live-verified: even \"$filter=uuid eq '<a real uuid>'\" returns every row). Filter with "
            f"records({module!r}).query(Query().like('name', 'x')) (POST /api/query, full AND/OR DSL), "
            'or the GET-native URL-param grammar: list(params={"name$like": "%x%"}) -- '
            "field$op=value, AND-only, eq is the default operator, like is SQL LIKE "
            "(% wildcards, value lowercased)."
        )


_NUMERIC_AGGREGATES = frozenset({"avg", "sum", "median", "min", "max"})


def _to_number(value: Any) -> Any:
    """A numeric string as int or float; anything else unchanged."""
    if isinstance(value, str):
        try:
            number = float(value)
        except ValueError:
            return value
        return int(number) if number.is_integer() and "." not in value else number
    return value


def _leaf_filters(filters: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    for f in filters:
        if isinstance(f.get("filters"), list):
            yield from _leaf_filters(f["filters"])
        else:
            yield f


class RecordSet(Generic[T]):
    """CRUD operations scoped to a single FortiSOAR module.

    ``T`` is the bound model type (e.g. ``Alert``, ``Incident``).  Reads parse
    responses into typed :class:`~pyfsr.models.BaseRecord` subclasses when one
    is registered for the module, falling back to a bare ``BaseRecord``
    otherwise.  ``BaseRecord`` is dict-compatible (``rec["field"]`` /
    ``rec.get(...)`` / ``"field" in rec``), so typing is additive.

    Reads always come back as the bound model; pass ``model=...`` to force a
    specific one, or ``raw=True`` on an individual call for a one-off plain dict.

    The ``raw=True`` overloads narrow the return type to ``dict[str, Any]``
    so type checkers know exactly which shape they're getting.
    """

    def __init__(
        self,
        client: FortiSOAR,
        module: str,
        *,
        model: type[T] | None = None,
        check_values: bool = True,
    ) -> None:
        self.client = client
        self.module = module
        self.model = model or model_for(module)  # type: ignore[assignment]
        self.check_values = check_values
        #: Conversions the last write applied (e.g. ``"seenOn: ISO date -> epoch seconds"``).
        self.last_conversions: list[str] = []

    def where_body(self, where: str, *, sort: str | list[dict[str, str]] | None = None) -> dict[str, Any]:
        """Compile a terse predicate (``"status=Open and name~Agent"``) to a query body.

        See :mod:`pyfsr.predicate`. The module's picklist fields come from its cached
        schema, so ``status=Open`` becomes ``status.itemValue=Open`` (a bare picklist
        comparison silently matches nothing). Pass the result to :meth:`query`.
        """
        from .predicate import parse_predicate, parse_sort

        # The shared schema cache (the one writes and picklist resolution use), so a
        # query does not download the module's metadata a second time.
        try:
            schema = self.client.schema.get(self.module)
        except Exception:  # noqa: BLE001 - no schema: compile without .itemValue rewriting
            schema = None
        picklists = {n for n, f in (schema.fields if schema else {}).items() if f.is_picklist}
        filters, logic = parse_predicate(where, picklists)
        body: dict[str, Any] = {"logic": logic, "filters": filters}
        if sort:
            body["sort"] = parse_sort(sort) if isinstance(sort, str) else sort
        return body

    def prepare_values(self, data: Any, *, op: str = "create") -> Any:
        """Fix or refuse values the box would corrupt, drop or reject unhelpfully.

        Checks ``data`` against the module's live schema (``client.schema``, cached
        per instance; see :mod:`pyfsr.schema`): unknown fields, ``owners`` on a
        module that is not team-ownable, required fields on create, max lengths,
        read-only fields, picklist values, relationship targets, and the value
        rules in :mod:`pyfsr.field_values`. Raises
        :class:`~pyfsr.exceptions.ValidationError` naming every problem before
        anything is sent. Skipped when ``check_values=False`` or the module has
        no readable schema.
        """
        self.last_conversions = []
        if not self.check_values or not isinstance(data, dict):
            return data
        schema = getattr(self.client, "schema", None)
        if schema is not None and hasattr(schema, "check"):
            try:
                result = schema.check(self.module, data, op="update" if op == "update" else "create")
            except ValidationError:
                raise
            except Exception as exc:  # noqa: BLE001 - schema unreadable: fall back to the field-type check
                logger.debug("schema check unavailable for %s: %s", self.module, exc)
            else:
                result.raise_for_problems()
                self.last_conversions = result.conversions
                return result.data
        try:
            fields = self.client.modules.describe(self.module).get("fields") or []
        except Exception:  # noqa: BLE001 - no schema to check against; send as given
            return data
        forms = {f["name"]: f.get("form_type") or "" for f in fields if isinstance(f, dict) and f.get("name")}
        from .field_values import check_record, unknown_fields_problem

        if forms and (problem := unknown_fields_problem(forms, data, self.module)):
            raise ValidationError(f"refused before writing for {self.module}: {problem}")
        out, self.last_conversions = check_record(forms, data, module=self.module)
        return out

    # -- parsing ------------------------------------------------------------
    def _parse(self, obj: Any, *, raw: bool) -> Any:
        """Coerce a record dict into the bound model (unless ``raw``)."""
        if raw or self.model is None or not isinstance(obj, dict):
            return obj
        return self.model.model_validate(obj)

    def _parse_page(self, page: HydraPage[Any], *, raw: bool) -> HydraPage[Any]:
        if raw or self.model is None:
            return page
        page.members = [self._parse(m, raw=False) for m in page.members]
        return page

    def _resolve_response(self, obj: Any, *, resolve_picklists: bool) -> Any:
        """Map picklist IRIs in a response record back to friendly values.

        The read-side mirror of the request-side ``resolve_record_fields``:
        ``severity`` comes back as ``"High"`` instead of its picklist IRI.
        Only picklist-backed fields are touched; unknown IRIs pass through,
        so a record round-trips (writes re-resolve friendly values anyway).
        Skipped on clients without a ``picklists`` API (minimal shims).
        """
        picklists = getattr(self.client, "picklists", None)
        if resolve_picklists and picklists is not None and isinstance(obj, dict):
            return picklists.reverse_resolve_record_fields(self.module, obj)
        return obj

    # -- reads --------------------------------------------------------------
    @overload
    def get(
        self,
        ref: str,
        *,
        relationships: bool = ...,
        show_deleted: bool = ...,
        params: dict[str, Any] | None = ...,
        raw: Literal[True],
        fields: list[str] | tuple[str, ...] | None = ...,
        summary: bool = ...,
        resolve_picklists: bool = ...,
    ) -> dict[str, Any]: ...

    @overload
    def get(
        self,
        ref: str,
        *,
        relationships: bool = ...,
        show_deleted: bool = ...,
        params: dict[str, Any] | None = ...,
        raw: Literal[False] = ...,
        fields: list[str] | tuple[str, ...] | None = ...,
        summary: bool = ...,
        resolve_picklists: bool = ...,
    ) -> T: ...

    def get(
        self,
        ref: str,
        *,
        relationships: bool = False,
        show_deleted: bool = False,
        params: dict[str, Any] | None = None,
        raw: bool = False,
        fields: list[str] | tuple[str, ...] | None = None,
        summary: bool = False,
        resolve_picklists: bool = True,
    ) -> Any:
        """Fetch one record by uuid, ``module:uuid`` shorthand, or IRI.

        Returns the bound model (or ``BaseRecord``); pass ``raw=True`` for the
        plain decoded dict. Pass ``show_deleted=True`` to read a soft-deleted
        record from the recycle bin (a plain ``get`` 404s on those).

        Picklist fields come back as friendly values (``"High"``) by default;
        pass ``resolve_picklists=False`` to keep the raw picklist IRIs.

        ``fields=[...]`` / ``summary=True`` trim the result to a token-efficient
        plain dict (handy for agents); see :mod:`pyfsr.projection`.
        """
        path = resolve_record_path(self.module, ref)
        query = dict(params or {})
        if relationships:
            query["$relationships"] = "true"
        if show_deleted:
            query["$showDeleted"] = "true"
        resp = self._resolve_response(self.client.get(path, params=query or None), resolve_picklists=resolve_picklists)
        rec = self._parse(resp, raw=raw)
        if fields or summary:
            return project(rec, fields=fields, summary=summary)
        return rec

    def get_many(
        self,
        refs: list[str] | tuple[str, ...],
        *,
        relationships: bool = False,
        show_deleted: bool = False,
        raw: bool = False,
        fields: list[str] | tuple[str, ...] | None = None,
        summary: bool = False,
        resolve_picklists: bool = True,
        max_workers: int = 8,
        on_error: str = "none",
    ) -> list[Any]:
        """Fetch many records by id **concurrently**, results ordered like ``refs``.

        Each ref is fetched with the same semantics as :meth:`get` (a uuid,
        ``module:uuid`` shorthand, or IRI), in a bounded thread pool -- N
        independent ``GET``s collapse from N round-trips to roughly one. Use this
        when you need *full* per-record reads (relationships, soft-deleted rows,
        or :mod:`pyfsr.projection` trimming) for a known id list; for a plain
        field read across ids, a single ``list(params={"uuid__in": ...})`` filter
        is cheaper.

        ``on_error="none"`` (default) puts ``None`` in the slot of any ref whose
        fetch fails (e.g. a 404) and keeps the rest; ``on_error="raise"`` lets the
        first failure propagate. See ``pyfsr._concurrency.map_threaded``.
        """
        from ._concurrency import map_threaded

        def _one(ref: str) -> Any:
            return self.get(
                ref,
                relationships=relationships,
                show_deleted=show_deleted,
                raw=raw,
                fields=fields,
                summary=summary,
                resolve_picklists=resolve_picklists,
            )

        return map_threaded(_one, list(refs), max_workers=max_workers, on_error=on_error)

    def comments(
        self,
        ref: str,
        *,
        limit: int = 30,
        page: int = 1,
        orderby: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """List comments on a record (``GET /api/3/<module>/<uuid>/comments``).

        The server scopes the comment query to the parent record for you -- cheaper
        than ``GET /api/3/comments?<module>.uuid=<uuid>``. ``ref`` is a uuid,
        ``module:uuid`` shorthand, or IRI. Returns the ``hydra:member`` array.

        Note: comments are read-only on this path (create 405s); to add one,
        ``client.records("comments").create({...})`` against ``/api/3/comments``.

        >>> client = demo_client()
        >>> comments = client.records("alerts").comments("9f0eb603-ac1e-41c3-b47b-444589beed39")
        >>> (len(comments), comments[0]["comment"])
        (1, 'Investigating this alert.')
        """
        from .pagination import extract_members

        path = resolve_record_path(self.module, ref).rstrip("/") + "/comments"
        query = dict(params or {})
        query["$limit"] = limit
        query["$page"] = page
        if orderby is not None:
            query["$orderby"] = orderby
        return extract_members(self.client.get(path, params=query))

    def owners(self, ref: str, *, select_fields: list[str] | None = None) -> list[dict[str, Any]]:
        """List the teams that own a record (``POST /api/3/<module>/<uuid>/owners/query``).

        New in FortiSOAR 8.0.1 (the 8.0.1 API guide, "Get Owners of an Entity"); an
        8.0.0 appliance has no such route. Only team-ownable modules answer: on an
        8.0.1 box ``tasks`` does and ``alerts``/``incidents`` are refused with "does
        not support ownership". ``ref`` is a uuid, ``module:uuid`` or IRI.
        ``select_fields`` sends ``__selectFields`` so each team carries only the
        listed columns (``["name"]`` is enough to show who owns it). Returns the
        ``hydra:member`` array of team rows.

        Example::

            client.records("tasks").owners("6c1f0e2a-6b3d-4a52-9f0e-2d6a7b1c9e10", select_fields=["name"])
            # -> [{"@id": "/api/3/teams/...", "@type": "Team", "name": "SOC Team"}]
        """
        from .pagination import extract_members

        if not isinstance(ref, str) or not ref.strip():
            raise ValueError("owners() requires a non-empty record reference")
        path = resolve_record_path(self.module, ref.strip()).rstrip("/") + "/owners/query"
        body: dict[str, Any] = {}
        if select_fields:
            body["__selectFields"] = list(select_fields)
        return extract_members(self.client.post(path, data=body))

    def set_owners(self, ref: str, teams: list[str]) -> list[dict[str, Any]]:
        """Replace the teams that own a record (team-based record isolation).

        ``teams`` are team names, uuids or IRIs. Only team-ownable modules keep ``owners``
        (others answer 200 and drop it, which the pre-flight check refuses). The new owners
        are read back with :meth:`owners` and a mismatch raises ``ValueError``.
        Team membership grants record ownership; the role still decides what a member can do.
        Caution: replacing the owners with teams the caller is not in hides the record from the
        caller (the read-back then answers 404), admins included.

        Example::

            client.records("tasks").set_owners(task_uuid, ["SOC Team"])
        """
        iris = [f"/api/3/teams/{self.client.teams._resolve_team_uuid(t)}" for t in teams]
        self.update(ref, {"owners": iris}, raw=True)
        owners = self.owners(ref, select_fields=["name"])
        if sorted(o.get("@id", "") for o in owners) != sorted(iris):
            raise ValueError(
                f"owners of {ref!r} did not take: wanted {iris}, box holds {[o.get('@id') for o in owners]}"
            )
        return owners

    def add_owners(self, ref: str, teams: list[str]) -> list[dict[str, Any]]:
        """Add teams to a record's owners, keeping the current ones."""
        current = [o["@id"] for o in self.owners(ref, select_fields=["name"])]
        extra = [f"/api/3/teams/{self.client.teams._resolve_team_uuid(t)}" for t in teams]
        return self.set_owners(ref, current + [i for i in extra if i not in current])

    def remove_owners(self, ref: str, teams: list[str]) -> list[dict[str, Any]]:
        """Remove teams from a record's owners, keeping the others."""
        drop = {f"/api/3/teams/{self.client.teams._resolve_team_uuid(t)}" for t in teams}
        return self.set_owners(
            ref, [o["@id"] for o in self.owners(ref, select_fields=["name"]) if o["@id"] not in drop]
        )

    @overload
    def list(
        self,
        *,
        limit: int = ...,
        page: int = ...,
        show_deleted: bool = ...,
        params: dict[str, Any] | None = ...,
        raw: Literal[True],
        resolve_picklists: bool = ...,
    ) -> HydraPage[dict[str, Any]]: ...

    @overload
    def list(
        self,
        *,
        limit: int = ...,
        page: int = ...,
        show_deleted: bool = ...,
        params: dict[str, Any] | None = ...,
        raw: Literal[False] = ...,
        resolve_picklists: bool = ...,
    ) -> HydraPage[T]: ...

    def list(
        self,
        *,
        limit: int = 30,
        page: int = 1,
        show_deleted: bool = False,
        params: dict[str, Any] | None = None,
        raw: bool = False,
        resolve_picklists: bool = True,
    ) -> HydraPage[Any]:
        """List one page of a module's records, unfiltered (``GET /api/3/<module>``); use :meth:`query` to filter.

        For structured filtering use :meth:`filter` (or :meth:`query` with a
        :class:`~pyfsr.query.Query`); for free-text search use :meth:`search`;
        to page through all results lazily use :meth:`iterate`.
        ``params`` may carry the GET-native URL-param filters (``field$op=value``,
        AND-only -- e.g. ``{"severity.itemValue$in": "high,critical"}``; ``eq`` is
        the default operator and ``like`` is SQL LIKE with explicit ``%``
        wildcards and a lowercased value). A ``$filter`` param is refused: this
        endpoint has no such parameter and would silently ignore it.
        Pass ``show_deleted=True`` to include recycle-bin records.
        Picklist fields come back as friendly values (``"High"``) by default;
        pass ``resolve_picklists=False`` to keep the raw picklist IRIs.

        >>> client = demo_client()
        >>> page = client.records("alerts").list(limit=10)
        >>> (page.total, len(page.members), page.members[0].name)
        (1, 1, 'Response Capture Test Alert')
        """
        refuse_get_filter(params, self.module)
        query = dict(params or {})
        query["$limit"] = limit
        query["$page"] = page
        if show_deleted:
            query["$showDeleted"] = "true"
        resp = self.client.get(f"/api/3/{self.module}", params=query)
        result = HydraPage.from_response(resp, page=page, limit=limit)
        if resolve_picklists:
            result.members = [self._resolve_response(m, resolve_picklists=True) for m in result.members]
        return self._parse_page(result, raw=raw)

    def search(
        self,
        term: str = "",
        *,
        limit: int = 30,
        page: int = 1,
        show_deleted: bool = False,
        params: dict[str, Any] | None = None,
        raw: bool = False,
        fields: list[str] | tuple[str, ...] | None = None,
        summary: bool = False,
    ) -> Any:
        """Free-text search via ``GET /api/3/<module>?$search=<term>``.

        With ``fields=``/``summary=`` the page members are trimmed into a
        typed :class:`~pyfsr.models.Projection` envelope (dict-compatible;
        see :mod:`pyfsr.projection`).
        """
        query = dict(params or {})
        if term:
            query["$search"] = term
        page_obj = self.list(limit=limit, page=page, show_deleted=show_deleted, params=query, raw=raw)
        if fields or summary:
            return project(page_obj, fields=fields, summary=summary)
        return page_obj

    def aggregate(
        self,
        *,
        group_by: str | list[str] | None = None,
        metrics: list[tuple[str, str, str]] | None = None,
        count: bool = False,
        filters: list[dict[str, Any]] | None = None,
        logic: str = "AND",
        search: str | None = None,
        limit: int | None = None,
    ) -> list[AggregateRow]:
        """Server-side aggregation via ``POST /api/query/<module>`` ``aggregates[]``.

        Pushes grouping/counting to the database instead of pulling records and
        tallying client-side. Each result row is a dict keyed by the aliases.

        Args:
            group_by: field path(s) to ``GROUP BY`` (e.g. ``"severity.itemValue"``,
                or ``"triggerStep.stepType.name"`` on ``workflows``). Each becomes a
                ``groupby`` aggregate aliased to the field's last path segment.
            metrics: explicit ``(operator, field, alias)`` triples -- ``operator`` is
                an ``AggregateOperators`` name (``count``/``countdistinct``/``sum``/
                ``avg``/``min``/``max``/``median``). ``field="*"`` counts rows.
            count: shorthand to append ``("countdistinct", "*", "total")``.
            filters: leaf/group filter dicts applied before aggregation (two-phase:
                filtered to a uuid subquery, then aggregated). Same grammar as
                :meth:`query`.
            logic: ``"AND"``/``"OR"`` for ``filters``.
            search: optional ``$search`` term (AND-combined with filters).
            limit: max aggregate rows (``$limit``).

        Returns:
            The aggregate rows as dict-compatible
            :class:`~pyfsr.models._system.AggregateRow` objects keyed by the
            aliases -- e.g. ``row["total"]`` / ``row.value("total")`` for
            ``[{"itemValue": "high", "total": 42}, …]``.

        Note:
            Grouping by an association *from the child side* (e.g. grouping
            ``workflow_steps`` by ``workflow.uuid``) is rejected server-side, and
            there is no ``HAVING`` -- post-aggregate count thresholds must be applied
            client-side. For per-playbook step quantities use
            :meth:`~pyfsr.api.playbooks.PlaybooksAPI.match`.

        Example:
            >>> client.records("workflows").aggregate(
            ...     group_by="triggerStep.stepType.name", count=True)  # doctest: +SKIP
            [{'name': 'cybersponse.action', 'total': 390}, ...]
        """
        aggregates: list[dict[str, Any]] = []
        for field in [group_by] if isinstance(group_by, str) else (group_by or []):
            aggregates.append({"operator": "groupby", "field": field, "alias": field.split(".")[-1]})
        for operator, field, alias in metrics or []:
            aggregates.append({"operator": operator, "field": field, "alias": alias})
        if count:
            aggregates.append({"operator": "countdistinct", "field": "*", "alias": "total"})
        if not aggregates:
            raise ValueError("aggregate() needs group_by, metrics, or count=True")

        self._warn_bare_picklist_filters(filters)
        body: dict[str, Any] = {"logic": logic, "filters": filters or [], "aggregates": aggregates}
        params: dict[str, Any] = {}
        if search is not None:
            params["$search"] = search
        if limit is not None:
            params["$limit"] = limit
        resp = self.client.post(f"/api/query/{self.module}", data=body, params=params or None)
        rows: list[Any]
        if isinstance(resp, dict):
            members = resp.get("hydra:member")
            rows = members if isinstance(members, list) else []
        else:
            rows = resp if isinstance(resp, list) else []
        numeric = {alias for op, _f, alias in (metrics or []) if op in _NUMERIC_AGGREGATES}
        out: list[AggregateRow] = []
        for r in rows:
            if not isinstance(r, dict):
                out.append(AggregateRow())
                continue
            # avg/sum come back as strings ("1316.7"); hand back numbers
            r = {k: (_to_number(v) if k in numeric else v) for k, v in r.items()}
            out.append(AggregateRow.model_validate(r))
        return out

    def _warn_bare_picklist_filters(self, filters: list[dict[str, Any]] | None) -> None:
        """Warn when an aggregate filter names a picklist field without ``.itemValue``.

        ``/api/query`` aggregates silently ignore such a filter and return unfiltered counts
        (the same query without ``aggregates`` accepts it), so a dashboard built on it is wrong.
        """
        picklists = getattr(self.client, "picklists", None)
        for leaf in _leaf_filters(filters or []):
            field, value = leaf.get("field"), leaf.get("value")
            values = value if isinstance(value, list) else [value]
            if (
                not isinstance(field, str)
                or "." in field
                or not any(isinstance(v, str) and not v.startswith("/api/") for v in values)
            ):
                continue
            try:
                is_picklist = bool(picklists and picklists.for_field(self.module, field))
            except Exception:  # noqa: BLE001 - no schema, no warning
                continue
            if is_picklist:
                warnings.warn(
                    f"aggregate filter on picklist field {field!r} is ignored by the box (unfiltered counts); "
                    f"use {field + '.itemValue'!r} with the item's text",
                    UserWarning,
                    stacklevel=3,
                )

    def query(
        self,
        query: Query | dict[str, Any],
        *,
        page: int | None = None,
        show_deleted: bool = False,
        raw: bool = False,
        fields: list[str] | tuple[str, ...] | None = None,
        summary: bool = False,
        resolve_picklists: bool = True,
    ) -> Any:
        """Filter records by field conditions (structured query, ``POST /api/query/<module>``).

        FortiSOAR paginates this endpoint with the ``$limit``/``$page``/``$search``
        *query params* -- the ``limit``/``search`` keys in the body are ignored -- so
        they are lifted out of the body and sent as params. A page set on the query
        itself (``Query().page(n)``) drives pagination too; an explicit ``page=``
        argument wins. Pass ``show_deleted=True`` to include recycle-bin records
        (sent both as the ``$showDeleted`` param and the ``showDeleted`` body flag
        the endpoint wants).

        Picklist fields come back as friendly values (``"High"``) by default;
        pass ``resolve_picklists=False`` to keep the raw picklist IRIs.

        Returns a :class:`~pyfsr.pagination.HydraPage`; with ``fields=``/``summary=``
        the members are trimmed into a typed :class:`~pyfsr.models.Projection`
        envelope instead (dict-compatible; see :mod:`pyfsr.projection`).
        """
        if page is None:
            page = getattr(query, "_page", None) or 1
        body, params = self._split_query(query, page=page)
        if show_deleted:
            params["$showDeleted"] = "true"
            body["showDeleted"] = True
        resp = self.client.post(f"/api/query/{self.module}", data=body, params=params)
        page_obj = HydraPage.from_response(resp, page=page, limit=params.get("$limit"))
        if resolve_picklists:
            page_obj.members = [self._resolve_response(m, resolve_picklists=True) for m in page_obj.members]
        parsed = self._parse_page(page_obj, raw=raw)
        if fields or summary:
            return project(parsed, fields=fields, summary=summary)
        return parsed

    @staticmethod
    def _split_query(
        query: Query | dict[str, Any], *, page: int, page_size: int | None = None
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Split a query into (POST body, $-prefixed query params).

        ``$limit``/``$page``/``$search`` drive pagination as params; everything
        else (logic/filters/sort/__selectFields…) stays in the body.
        """
        if isinstance(query, Query):
            body = query.to_body()
        else:
            from .query_models import check_filter_body

            body = check_filter_body(copy.deepcopy(dict(query)))
        params: dict[str, Any] = {"$page": page}
        limit = page_size if page_size is not None else body.pop("limit", None)
        if page_size is not None:
            body.pop("limit", None)
        if limit is not None:
            params["$limit"] = limit
        search = body.pop("search", None)
        if search is not None:
            params["$search"] = search
        return body, params

    @overload
    def iterate(
        self,
        query: Query | dict[str, Any] | None = ...,
        *,
        page_size: int = ...,
        max_records: int | None = ...,
        show_deleted: bool = ...,
        prefetch: int = ...,
        raw: Literal[True],
        resolve_picklists: bool = ...,
    ) -> Iterator[dict[str, Any]]: ...

    @overload
    def iterate(
        self,
        query: Query | dict[str, Any] | None = ...,
        *,
        page_size: int = ...,
        max_records: int | None = ...,
        show_deleted: bool = ...,
        prefetch: int = ...,
        raw: Literal[False] = ...,
        resolve_picklists: bool = ...,
    ) -> Iterator[T]: ...

    def iterate(
        self,
        query: Query | dict[str, Any] | None = None,
        *,
        page_size: int = 100,
        max_records: int | None = None,
        show_deleted: bool = False,
        prefetch: int = 0,
        raw: bool = False,
        resolve_picklists: bool = True,
    ) -> Iterator[Any]:
        """Lazily yield every matching record across all pages.

        Uses the structured query endpoint when ``query`` is given, otherwise a
        plain list. The page size overrides any ``limit`` on the query. Yields
        typed models unless ``raw=True``. Pass ``show_deleted=True`` to include
        recycle-bin records. Picklist fields come back as friendly values
        (``"High"``) by default; pass ``resolve_picklists=False`` to keep the
        raw picklist IRIs.

        Set ``prefetch=N`` to pipeline the page fetches -- the next ``N`` pages
        download in a background thread pool while you process the current one,
        overlapping network latency with consumer work. Order is preserved; the
        walk may fetch up to ``N`` pages past the end (results discarded). Leave
        it ``0`` (default) for strictly sequential fetching.
        """
        if query is None:

            def fetch(page: int) -> Any:
                params = {"$limit": page_size, "$page": page}
                if show_deleted:
                    params["$showDeleted"] = "true"
                return self.client.get(f"/api/3/{self.module}", params=params)
        else:

            def fetch(page: int) -> Any:
                body, params = self._split_query(query, page=page, page_size=page_size)
                if show_deleted:
                    params["$showDeleted"] = "true"
                    body["showDeleted"] = True
                return self.client.post(f"/api/query/{self.module}", data=body, params=params)

        for record in paginate(fetch, page_size=page_size, max_records=max_records, prefetch=prefetch):
            yield self._parse(self._resolve_response(record, resolve_picklists=resolve_picklists), raw=raw)

    # -- writes -------------------------------------------------------------
    @overload
    def create(
        self,
        data: dict[str, Any],
        *,
        raw: Literal[True],
        resolve_picklists: bool = ...,
        strict_picklists: bool = ...,
    ) -> dict[str, Any]: ...

    @overload
    def create(
        self,
        data: dict[str, Any],
        *,
        raw: Literal[False] = ...,
        resolve_picklists: bool = ...,
        strict_picklists: bool = ...,
    ) -> T: ...

    def create(
        self,
        data: dict[str, Any],
        *,
        raw: bool = False,
        resolve_picklists: bool = True,
        strict_picklists: bool = False,
    ) -> Any:
        """Create a record via ``POST /api/3/<module>``.

        ``data`` may be a dict or a model instance; the created record is
        returned parsed (or raw, with ``raw=True``). Friendly picklist values
        (e.g. ``"High"``) are mapped to their IRIs via ``client.picklists``
        before sending, and picklist fields in the created record come back as
        friendly values -- pass ``resolve_picklists=False`` to skip both (and
        the metadata lookup they need) when every value is already an IRI.

        Pass ``strict_picklists=True`` to raise
        :class:`~pyfsr.exceptions.PicklistResolutionError` *before* the POST when
        a friendly value doesn't resolve (typo, wrong casing, stale picklist):
        the error names the field, bad value, and valid options, instead of
        letting the box return an opaque ``FSR_CH_0000001`` 400. Default
        ``False`` leaves unresolvable values in place (back-compatible).

        >>> client = demo_client()
        >>> alert = client.records("alerts").create({"name": "Suspicious Activity"})
        >>> alert.name
        'Response Capture Test Alert'
        """
        if isinstance(data, BaseRecord):
            data = data.to_dict(exclude_none=True)
        data = self.prepare_values(data)
        if resolve_picklists:
            data = self.client.picklists.resolve_record_fields(self.module, data, strict=strict_picklists)
        resp = self.client.post(f"/api/3/{self.module}", data=data)
        return self._parse(self._resolve_response(resp, resolve_picklists=resolve_picklists), raw=raw)

    @overload
    def update(
        self,
        ref: str,
        data: dict[str, Any],
        *,
        raw: Literal[True],
        resolve_picklists: bool = ...,
        strict_picklists: bool = ...,
    ) -> dict[str, Any]: ...

    @overload
    def update(
        self,
        ref: str,
        data: dict[str, Any],
        *,
        raw: Literal[False] = ...,
        resolve_picklists: bool = ...,
        strict_picklists: bool = ...,
    ) -> T: ...

    def update(
        self,
        ref: str,
        data: dict[str, Any],
        *,
        raw: bool = False,
        resolve_picklists: bool = True,
        strict_picklists: bool = False,
    ) -> Any:
        """Update a record via ``PUT /api/3/<module>/<uuid>``.

        Friendly picklist values are mapped to IRIs before sending, and picklist
        fields in the updated record come back as friendly values; pass
        ``resolve_picklists=False`` to skip both (see :meth:`create`). Pass
        ``strict_picklists=True`` to raise pre-flight on an unresolvable value
        (see :meth:`create`).

        >>> client = demo_client()
        >>> alert = client.records("alerts").update(
        ...     "9f0eb603-ac1e-41c3-b47b-444589beed39", {"description": "Escalated"}
        ... )
        >>> alert.name
        'Response Capture Test Alert'
        """
        if isinstance(data, BaseRecord):
            data = data.to_dict(exclude_none=True)
        data = self.prepare_values(data, op="update")
        if resolve_picklists:
            data = self.client.picklists.resolve_record_fields(self.module, data, strict=strict_picklists)
        path = resolve_record_path(self.module, ref)
        resp = self.client.put(path, data=data)
        return self._parse(self._resolve_response(resp, resolve_picklists=resolve_picklists), raw=raw)

    @overload
    def get_or_create(
        self,
        data: dict[str, Any],
        *,
        key: str | list[str] = ...,
        raw: Literal[True],
        resolve_picklists: bool = ...,
        strict_picklists: bool = ...,
    ) -> tuple[dict[str, Any], bool]: ...

    @overload
    def get_or_create(
        self,
        data: dict[str, Any],
        *,
        key: str | list[str] = ...,
        raw: Literal[False] = ...,
        resolve_picklists: bool = ...,
        strict_picklists: bool = ...,
    ) -> tuple[T, bool]: ...

    def get_or_create(
        self,
        data: dict[str, Any],
        *,
        key: str | list[str] = "uuid",
        raw: bool = False,
        resolve_picklists: bool = True,
        strict_picklists: bool = False,
    ) -> tuple[Any, bool]:
        """Look up an existing record by key field(s), or create if absent.

        Queries for an existing record matching the given key field(s). If found,
        returns it with ``created=False``. Otherwise creates the record and
        returns ``created=True``.

        Args:
            data: dict or model instance with the record to create/match.
            key: field name (str) or list of field names to match against
                (default ``"uuid"`` -- the natural key). Multiple keys are AND'ed.
            raw: if ``True``, returns a plain dict; otherwise a typed model.
            resolve_picklists: if ``True``, friendly picklist values are mapped to
                IRIs before posting (see :meth:`create`).
            strict_picklists: if ``True``, raise pre-flight on an unresolvable
                picklist value (see :meth:`create`).

        Returns:
            A tuple of ``(record, created)`` where ``created`` is ``True`` if the
            record was newly created, ``False`` if it already existed.

        Raises:
            ValueError: if ``key`` field(s) are missing from ``data``.

        Example:
            >>> alert, created = client.records("alerts").get_or_create(  # doctest: +SKIP
            ...     {"name": "Malware Alert", "severity": "High"},
            ...     key="name"
            ... )
            >>> if created:  # doctest: +SKIP
            ...     print(f"Created new alert {alert.uuid}")
            ... else:
            ...     print(f"Alert already exists: {alert.uuid}")
        """
        if isinstance(data, BaseRecord):
            data = data.to_dict(exclude_none=True)

        # Normalize key to a list
        keys = [key] if isinstance(key, str) else list(key)
        if not keys:
            raise ValueError("key must be a non-empty field name or list of field names")

        # Verify all key fields are present in data
        for k in keys:
            if k not in data:
                raise ValueError(f"get_or_create() requires the key field {k!r} to be present in data")

        # Build a query to find existing record by key field(s)
        q = Query()
        for k in keys:
            q = q.eq(k, data[k])
        q = q.limit(1)

        existing = self.first(q, raw=raw)
        if existing is not None:
            return (existing, False)

        # Create if not found
        created_rec = self.create(data, raw=raw, resolve_picklists=resolve_picklists, strict_picklists=strict_picklists)
        return (created_rec, True)

    @overload
    def upsert(
        self,
        data: dict[str, Any],
        *,
        key: str | list[str] | None = ...,
        raw: Literal[True],
        resolve_picklists: bool = ...,
        strict_picklists: bool = ...,
    ) -> dict[str, Any]: ...

    @overload
    def upsert(
        self,
        data: dict[str, Any],
        *,
        key: str | list[str] | None = ...,
        raw: Literal[False] = ...,
        resolve_picklists: bool = ...,
        strict_picklists: bool = ...,
    ) -> T: ...

    def upsert(
        self,
        data: dict[str, Any],
        *,
        key: str | list[str] | None = None,
        raw: bool = False,
        resolve_picklists: bool = True,
        strict_picklists: bool = False,
    ) -> Any:
        """Insert-or-update one record via ``POST /api/3/upsert/<module>``.

        When ``key`` is ``None`` (default), FortiSOAR matches an existing row by
        the record's natural key (its ``uuid`` / ``@id`` when present, else the
        module's unique field) and updates it, otherwise creates a new one.

        When ``key`` is specified (a field name or list of field names),
        uses :meth:`get_or_create` to find an existing record by those fields;
        if found, updates it with the provided ``data``; otherwise creates it.

        ``data`` may be a dict or a model instance; friendly picklist values
        are mapped to IRIs first -- pass ``resolve_picklists=False`` to skip that
        (see :meth:`create`).

        Args:
            data: dict or model instance with the record to create/update.
            key: optional field name(s) to match on for the lookup. If ``None``
                (default), uses FortiSOAR's natural key (``uuid`` or the module's
                unique field). If a str or list of strs, finds-by-key then updates
                if present, else creates.
            raw: if ``True``, returns a plain dict; otherwise a typed model.
            resolve_picklists: if ``True``, friendly picklist values are mapped to
                IRIs before posting.
            strict_picklists: if ``True``, raise pre-flight on an unresolvable
                picklist value (see :meth:`create`).

        Returns:
            The upserted record (newly created or updated), parsed as the bound
            model (or raw dict if ``raw=True``).

        >>> client = demo_client()
        >>> alert = client.records("alerts").upsert({"name": "Response Capture Test Alert"})
        >>> alert.name
        'Response Capture Test Alert'
        """
        if isinstance(data, BaseRecord):
            data = data.to_dict(exclude_none=True)

        # When no custom key is specified, use the FortiSOAR natural-key upsert endpoint
        if key is None:
            data = self.prepare_values(data, op="update")
            if resolve_picklists:
                data = self.client.picklists.resolve_record_fields(self.module, data, strict=strict_picklists)
            resp = self.client.post(f"/api/3/upsert/{self.module}", data=data)
            return self._parse(self._resolve_response(resp, resolve_picklists=resolve_picklists), raw=raw)

        # When a custom key is specified, use get_or_create + update pattern
        existing, created = self.get_or_create(
            data,
            key=key,
            raw=False,  # Always get the typed record internally
            resolve_picklists=resolve_picklists,
            strict_picklists=strict_picklists,
        )
        if created:
            # Record was just created, return it
            return self._parse(existing, raw=raw)

        # Record exists; update it
        ref = existing.get("@id") or existing.get("uuid") or existing.get("id")
        if not ref:
            raise ValueError("could not determine record reference for update (no @id, uuid, or id)")
        updated = self.update(
            ref,
            data,
            raw=False,
            resolve_picklists=resolve_picklists,
            strict_picklists=strict_picklists,
        )
        return self._parse(updated, raw=raw)

    @overload
    def bulk_upsert(
        self,
        rows: list[dict[str, Any]],
        *,
        parse: Literal[False] = ...,
        resolve_picklists: bool = ...,
        strict_picklists: bool = ...,
    ) -> dict[str, Any]: ...

    @overload
    def bulk_upsert(
        self,
        rows: list[dict[str, Any]],
        *,
        parse: Literal[True],
        resolve_picklists: bool = ...,
        strict_picklists: bool = ...,
    ) -> BulkUpsertResult[T]: ...

    def bulk_upsert(
        self,
        rows: list[dict[str, Any]],
        *,
        parse: bool = False,
        resolve_picklists: bool = True,
        strict_picklists: bool = False,
    ) -> dict[str, Any] | BulkUpsertResult[T]:
        """Insert-or-update many records via ``POST /api/3/bulkupsert/<module>``.

        .. note::
            The ``/api/3/bulkupsert/*`` family rejects **API-key** auth on
            8.0.0/8.0.1 (a product bug returns a misleading ``Invalid
            credentials.`` 500). This still works under an API-key client: the
            client transparently decomposes the batch into single-record
            natural-key upserts (``POST /api/3/upsert/<module>``) and rebuilds
            the same ``{"success": [...], "failure": [...]}`` envelope. A JWT
            client hits the real bulk route unchanged.

        ``rows`` is a list of dicts or model instances. Each row is matched the
        same way as :meth:`upsert`. By default the raw server response is
        returned unparsed (back-compatible) -- bulk endpoints reply with a
        multi-status envelope shaped ``{"success": [<created/updated record>,
        ...], "failure": [<raw error string>, ...]}`` (live-verified on
        FortiSOAR 8.0.0-6034) whose per-row results a caller previously had to
        unwrap by hand.

        Pass ``parse=True`` to get a :class:`BulkUpsertResult` instead:
        ``.succeeded`` (each row parsed into the module's bound model),
        ``.failed`` (one :class:`BulkUpsertFailure` per rejected row, with
        ``index`` parsed out of FortiSOAR's raw error string where possible),
        and ``.ok`` (``True`` iff nothing failed) -- so a caller checks
        ``result.ok`` instead of hand-parsing ``"failure" in raw and raw["failure"]``.

        Friendly picklist values are resolved on every row; pass
        ``resolve_picklists=False`` to skip that. Pass ``strict_picklists=True``
        to raise pre-flight on the first row with an unresolvable picklist value
        (see :meth:`create`).

        >>> client = demo_client_jwt()  # bulkupsert needs JWT (API keys are rejected)
        >>> result = client.records("alerts").bulk_upsert(
        ...     [{"name": "pyfsr-bulk-doctest-ok"}], parse=True
        ... )
        >>> (result.ok, len(result.succeeded), len(result.failed))
        (False, 1, 1)
        """
        payload, positions, refused = self._bulk_rows(
            rows, op="update", parse=parse, resolve_picklists=resolve_picklists, strict_picklists=strict_picklists
        )
        if not payload and refused:
            return BulkUpsertResult(succeeded=[], failed=refused, raw={"success": [], "failure": []})
        resp = self.client.post(f"/api/3/bulkupsert/{self.module}", data=payload)
        if not parse:
            return resp
        raw_resp = resp if isinstance(resp, dict) else {}
        # All-succeeded responses come back as a bare hydra:Collection (no
        # "success"/"failure" keys) instead of the multi-status envelope a
        # partial failure gets -- normalize both to the same shape, exactly as
        # bulk_insert does.
        if "success" not in raw_resp and "failure" not in raw_resp:
            raw_resp = {"success": raw_resp.get("hydra:member", []), "failure": []}
        succeeded = [
            self._parse(self._resolve_response(row, resolve_picklists=resolve_picklists), raw=False)
            for row in raw_resp.get("success", [])
            if isinstance(row, dict)
        ]
        failed = self._bulk_failures(raw_resp, positions, refused)
        return BulkUpsertResult(succeeded=succeeded, failed=failed, raw=raw_resp)

    @overload
    def bulk_insert(
        self,
        rows: list[dict[str, Any]],
        *,
        parse: Literal[False] = ...,
        resolve_picklists: bool = ...,
        strict_picklists: bool = ...,
    ) -> dict[str, Any]: ...

    @overload
    def bulk_insert(
        self,
        rows: list[dict[str, Any]],
        *,
        parse: Literal[True],
        resolve_picklists: bool = ...,
        strict_picklists: bool = ...,
    ) -> BulkUpsertResult[T]: ...

    def bulk_insert(
        self,
        rows: list[dict[str, Any]],
        *,
        parse: bool = False,
        resolve_picklists: bool = True,
        strict_picklists: bool = False,
    ) -> dict[str, Any] | BulkUpsertResult[T]:
        """Create many records via ``POST /api/3/insert/<module>``.

        Unlike :meth:`bulk_upsert`, this is a pure create: a row that collides
        with an existing natural key fails instead of silently overwriting it.
        Use this for bulk-loading data where an accidental overwrite of an
        existing record would be a bug rather than the intended outcome; use
        :meth:`bulk_upsert` when "create or update" is what you actually want.

        ``rows``, ``parse``, ``resolve_picklists``, and ``strict_picklists``
        behave exactly as in :meth:`bulk_upsert` -- same multi-status
        ``{"success": [...], "failure": [...]}`` envelope, same
        :class:`BulkUpsertResult` / :class:`BulkUpsertFailure` shapes when
        ``parse=True``.

        Note:
            Unlike ``bulkupsert`` (which takes a bare list), this endpoint
            expects the rows wrapped as ``{"data": [...]}`` -- passing a bare
            list 500s. Also note picklist values/attributes are **not**
            server-side validated on this "bulk feed" ingest path the way
            they are on single-record ``create()``; ``resolve_picklists``
            still resolves friendly picklist labels to IRIs client-side, but
            an invalid picklist value won't be rejected by the server.

            Live-verified on 8.0.0-6034: when every row succeeds, the server
            replies ``201`` with a bare ``hydra:Collection`` (no
            ``success``/``failure`` keys) instead of the multi-status
            envelope; this method normalizes that case so ``parse=True``
            always yields a consistent :class:`BulkUpsertResult` either way.

        >>> client = demo_client_jwt()  # bulk routes need JWT (API keys are rejected)
        >>> result = client.records("alerts").bulk_insert(
        ...     [{"name": "Response Capture Test Alert"}], parse=True
        ... )
        >>> (result.ok, len(result.succeeded))
        (True, 1)
        """
        payload, positions, refused = self._bulk_rows(
            rows, op="create", parse=parse, resolve_picklists=resolve_picklists, strict_picklists=strict_picklists
        )
        if not payload and refused:
            return BulkUpsertResult(succeeded=[], failed=refused, raw={"success": [], "failure": []})
        resp = self.client.post(f"/api/3/insert/{self.module}", data={"data": payload})
        if not parse:
            return resp
        raw_resp = resp if isinstance(resp, dict) else {}
        # All-succeeded responses come back as a bare hydra:Collection (no
        # "success"/"failure" keys) instead of the multi-status envelope a
        # partial failure gets -- normalize both to the same shape.
        if "success" not in raw_resp and "failure" not in raw_resp:
            raw_resp = {"success": raw_resp.get("hydra:member", []), "failure": []}
        succeeded = [
            self._parse(self._resolve_response(row, resolve_picklists=resolve_picklists), raw=False)
            for row in raw_resp.get("success", [])
            if isinstance(row, dict)
        ]
        failed = self._bulk_failures(raw_resp, positions, refused)
        return BulkUpsertResult(succeeded=succeeded, failed=failed, raw=raw_resp)

    def _bulk_rows(
        self,
        rows: Iterable[Any],
        *,
        op: str,
        parse: bool,
        resolve_picklists: bool,
        strict_picklists: bool,
    ) -> tuple[list[dict[str, Any]], list[int], list[BulkUpsertFailure]]:
        """Prepare bulk rows: (payload, input index of each payload row, rows refused).

        With ``parse=True`` a row the pre-write check refuses is reported as a
        failed row and left out, so the rest of the batch still goes; without it
        the check raises, as a single write does.
        """
        payload: list[dict[str, Any]] = []
        positions: list[int] = []
        refused: list[BulkUpsertFailure] = []
        for i, row in enumerate(rows):
            if isinstance(row, BaseRecord):
                row = row.to_dict(exclude_none=True)
            try:
                row = self.prepare_values(row, op=op)
            except ValidationError as exc:
                if not parse:
                    raise
                refused.append(BulkUpsertFailure(index=i, message=str(exc)))
                continue
            if resolve_picklists:
                row = self.client.picklists.resolve_record_fields(self.module, row, strict=strict_picklists)
            payload.append(row)
            positions.append(i)
        return payload, positions, refused

    @staticmethod
    def _bulk_failures(
        raw_resp: dict[str, Any], positions: list[int], refused: list[BulkUpsertFailure]
    ) -> list[BulkUpsertFailure]:
        """Server failures with their index mapped back to the caller's rows, plus refused rows."""
        failed = list(refused)
        for msg in raw_resp.get("failure", []):
            if not isinstance(msg, str):
                continue
            f = BulkUpsertFailure.from_raw(msg)
            if f.index is not None and 0 <= f.index < len(positions):
                f = BulkUpsertFailure(index=positions[f.index], message=f.message)
            failed.append(f)
        return sorted(failed, key=lambda f: (f.index is None, f.index or 0))

    def _single_record_path(self, ref: str, *, action: str) -> str:
        """Resolve ``ref`` to a single-record path, refusing collection-wide refs.

        Guards against an empty/blank ``ref`` (or one that resolves to the bare
        ``/api/3/<module>`` collection) ever reaching a destructive endpoint --
        FortiSOAR has no safe bulk delete here, and an empty body has bitten
        before by acting collection-wide.
        """
        if not isinstance(ref, str) or not ref.strip():
            raise ValueError(f"{action}() requires a non-empty record reference")
        path = resolve_record_path(self.module, ref.strip())
        if path.rstrip("/") in (f"/api/3/{self.module}", "/api/3"):
            raise ValueError(f"refusing to {action}: {ref!r} does not identify a single record")
        return path

    def delete(self, ref: str, *, hard: bool = False) -> None:
        """Delete one record by uuid, ``module:uuid`` shorthand, or IRI.

        Soft-delete (default) moves the record to the recycle bin via
        ``DELETE /api/3/<module>/<uuid>``. A soft-deleted row keeps reserving
        *both* its uuid and any unique name, so re-creating with the same name
        will collide until it's purged or restored; reverse it with
        :meth:`restore`.

        Pass ``hard=True`` to permanently delete via ``?$hardDelete=true``. This
        is a single-row, URL-scoped delete; on relationship-parent modules
        (e.g. ``workflow_collections``) the server cascades to children. An
        empty/blank ``ref`` raises -- to delete many rows by filter use
        :meth:`delete_by_query`.

        >>> client = demo_client()
        >>> client.records("alerts").delete("9f0eb603-ac1e-41c3-b47b-444589beed39")
        """
        path = self._single_record_path(ref, action="delete")
        params = {"$hardDelete": "true"} if hard else None
        self.client.delete(path, params=params)

    def delete_by_query(self, query: Query | dict[str, Any], *, hard: bool = False) -> dict[str, Any] | None:
        """Bulk-delete every record matching ``query`` in one call.

        Sends the filter as the body of ``DELETE /api/3/delete-with-query/<module>``
        (the route is DELETE-only and module-scoped). ``query`` is the same
        structured filter :meth:`query` accepts -- a :class:`~pyfsr.query.Query`
        or a raw ``{"logic": ..., "filters": [...]}`` dict; only the filter part
        is used (pagination/sort keys are irrelevant to a delete).

        Soft-deletes by default (rows go to the recycle bin); pass ``hard=True``
        to purge permanently via ``?$hardDelete=true``.

        ⚠️ This deletes **all** matching rows server-side in one shot -- there is
        no per-row confirmation. An empty/missing filter would match the whole
        module, so a query with no ``filters`` is rejected.

        Returns:
            The decoded JSON response when the API returns a body (typically a
            count/summary), otherwise ``None``.
        """
        body = query.to_body() if isinstance(query, Query) else dict(query)
        if not body.get("filters"):
            raise ValueError("delete_by_query requires a non-empty 'filters' -- refusing to delete the whole module.")
        params = {"$hardDelete": "true"} if hard else None
        resp = self.client.request("DELETE", f"/api/3/delete-with-query/{self.module}", data=body, params=params)
        if resp.content and "application/json" in resp.headers.get("Content-Type", ""):
            result = resp.json()
            assert isinstance(result, dict)
            return result
        return None

    def delete_many(self, refs: list[str], *, hard: bool = False) -> dict[str, Any] | None:
        """Delete many records by ref (uuid, ``module:uuid`` shorthand, or IRI) in one call.

        A convenience over :meth:`delete_by_query` for the common case of
        already having a list of refs (e.g. the uuids from a
        :meth:`bulk_upsert` result you're cleaning up, or a prior
        :meth:`query`/:meth:`search`) rather than a filter -- resolves each ref
        to its bare uuid the same way :meth:`delete` does (raising on an
        empty/collection-wide ref) and issues one ``uuid in [...]`` bulk
        delete instead of a caller hand-rolling a per-ref loop.

        ``refs=[]`` is a no-op (returns ``None``) rather than an error, since
        "nothing to delete" is a normal outcome of a filtered cleanup, not a
        misuse the way an empty filter is for :meth:`delete_by_query`.

        Soft-deletes by default; pass ``hard=True`` to purge permanently.
        """
        if not refs:
            return None
        uuids = [self._single_record_path(ref, action="delete_many").rsplit("/", 1)[-1] for ref in refs]
        return self.delete_by_query(Query().in_("uuid", uuids), hard=hard)

    @overload
    def restore(self, ref: str, *, raw: Literal[True]) -> dict[str, Any]: ...

    @overload
    def restore(self, ref: str, *, raw: Literal[False] = ...) -> T: ...

    def restore(self, ref: str, *, raw: bool = False) -> Any:
        """Restore a soft-deleted record from the recycle bin.

        Loads the deleted record (``$showDeleted=true``), clears its
        ``deletedAt``, and PUTs it back. Returns the restored record. Note: via
        Doctrine cascade-persist this also re-attaches the record's *original*
        children, even if your current state has since diverged.
        """
        path = self._single_record_path(ref, action="restore")
        current = self.client.get(path, params={"$showDeleted": "true"})
        if not isinstance(current, dict):
            raise ValueError(f"could not load deleted record {ref!r} to restore")
        body = dict(current)
        body["deletedAt"] = None
        restored = self.client.put(path, data=body, params={"$showDeleted": "true"})
        return self._parse(restored, raw=raw)

    def verify_write(self, ref: str, sent: dict[str, Any], returned: dict[str, Any] | None = None) -> dict[str, Any]:
        """Read a record back and compare it with what a write sent.

        A key the record does not have comes back as ``<absent>``; with
        ``returned`` (the write's response), a field whose stored value differs
        from what the write answered is reported too. Returns
        ``{"verified": bool | None, "mismatches"?: {...}, "note"?: str}``;
        ``verified`` is ``None`` when the record could not be read.
        """
        try:
            fresh = self.get(ref, raw=True)
        except Exception as exc:  # noqa: BLE001 - say what could not be checked
            return {"verified": None, "note": f"read-back failed: {exc}"}
        if not isinstance(fresh, dict):
            return {"verified": None, "note": "read-back returned no record"}
        returned = returned or {}
        mismatches: dict[str, Any] = {}
        for k in sent:
            if k not in fresh:
                mismatches[k] = {"stored": "<absent: not a field of this module?>"}
            elif k in returned and _comparable(fresh[k]) != _comparable(returned[k]):
                mismatches[k] = {"returned": returned[k], "stored": fresh[k]}
        out: dict[str, Any] = {"verified": not mismatches}
        if mismatches:
            out["mismatches"] = mismatches
        return out

    def restore_if_deleted(self, ref: str) -> bool:
        """Restore ``ref`` only if it is in the recycle bin; ``True`` when it was restored.

        A recycle-bin row 404s on a plain GET yet still owns its uuid, so reusing the
        uuid (a redeploy, an import) collides with it (live-verified on 8.0.1 with a
        deleted playbook: plain GET 404, ``$showDeleted`` GET shows ``deletedAt``,
        :meth:`restore` brings it back). A live record, or one that is genuinely gone
        (a module without a recycle bin hard-deletes), returns ``False``.
        """
        path = self._single_record_path(ref, action="restore")
        try:
            if self.client.get(path):
                return False
        except Exception:  # noqa: BLE001, S110 - 404: absent or in the recycle bin
            pass
        try:
            row = self.client.get(path, params={"$showDeleted": "true"})
        except Exception:  # noqa: BLE001 - genuinely absent
            return False
        if not (isinstance(row, dict) and row.get("deletedAt")):
            return False
        self.restore(ref, raw=True)
        return True

    @staticmethod
    def _resolve_related_iri(related: str) -> str:
        """Resolve one related-record reference to a full ``/api/3/...`` IRI.

        Unlike :meth:`_single_record_path`, there's no ``self.module`` to fall
        back on here -- the related record is (usually) a *different* module
        than the one this ``RecordSet`` is scoped to. A bare uuid is
        therefore ambiguous and rejected; pass a full IRI or ``module:uuid``.
        """
        if not isinstance(related, str) or not related.strip():
            raise ValueError("relationship refs must be non-empty")
        ref = related.strip()
        if ref.startswith("/api/"):
            return ref
        if ":" in ref:
            mod, _, uuid = ref.partition(":")
            return f"/api/3/{mod}/{uuid}"
        raise ValueError(f"relationship ref {related!r} must be a full IRI or 'module:uuid' shorthand, not a bare uuid")

    def link(self, ref: str, field: str, related: str | list[str]) -> dict[str, Any]:
        """Add one or more related records to a relationship field.

        Sends ``PUT /api/3/<module>/<uuid>`` with ``{"__link": {field:
        [<iri>, ...]}}`` -- the wire shape FortiSOAR uses to add objects to a
        relationship without resending the whole parent record. ``related``
        entries must each be a full IRI (``/api/3/assets/<uuid>``) or a
        ``module:uuid`` shorthand -- a bare uuid is ambiguous since the related
        module usually differs from this ``RecordSet``'s own module.

        Example::

            client.records("alerts").link("alert-uuid", "assets", "assets:asset-uuid")

        Live-verified on FortiSOAR 8.0.0-6034: linking an ``Asset`` onto an
        ``Alert``'s ``assets`` field, confirmed via a follow-up
        ``GET /api/3/alerts/<uuid>/assets`` read.
        """
        path = self._single_record_path(ref, action="link")
        refs = [related] if isinstance(related, str) else list(related)
        iris = [self._resolve_related_iri(r) for r in refs]
        return self.client.put(path, data={"__link": {field: iris}})

    def unlink(self, ref: str, field: str, related: str | list[str]) -> dict[str, Any]:
        """Remove one or more related records from a relationship field.

        Sends ``PUT /api/3/<module>/<uuid>`` with ``{"__unlink": {field:
        [<iri>, ...]}}`` -- the inverse of :meth:`link`. Same ``related``
        formats accepted (full IRI or ``module:uuid``).
        """
        path = self._single_record_path(ref, action="unlink")
        refs = [related] if isinstance(related, str) else list(related)
        iris = [self._resolve_related_iri(r) for r in refs]
        return self.client.put(path, data={"__unlink": {field: iris}})

    # -- convenience shortcuts ---------------------------------------------

    def filter(
        self,
        query: Query | dict[str, Any],
        *,
        page: int | None = None,
        show_deleted: bool = False,
        raw: bool = False,
        fields: list[str] | tuple[str, ...] | None = None,
        summary: bool = False,
    ) -> Any:
        """Alias for :meth:`query` -- filter records with a structured query.

        Example::

            from pyfsr import Query
            open_alerts = client.records("alerts").filter(
                Query().eq("status.itemValue", "Open").sort("createDate", "DESC").limit(50)
            )
            for alert in open_alerts:
                print(alert.name, alert.severity)
        """
        return self.query(query, page=page, show_deleted=show_deleted, raw=raw, fields=fields, summary=summary)

    def first(
        self,
        query: Query | dict[str, Any] | None = None,
        *,
        show_deleted: bool = False,
        raw: bool = False,
        resolve_picklists: bool = True,
    ) -> T | dict[str, Any] | None:
        """Return the first matching record, or ``None`` if there are none.

        With no ``query``, returns the first record in the default server order.
        Pass a :class:`~pyfsr.query.Query` to filter and/or sort first::

            latest = client.records("alerts").first(
                Query().eq("status.itemValue", "Open").sort("createDate", "DESC")
            )

        Picklist fields come back as friendly values (``"High"``) by default;
        pass ``resolve_picklists=False`` to keep the raw picklist IRIs.
        """
        if query is None:
            page = self.list(limit=1, show_deleted=show_deleted, raw=raw, resolve_picklists=resolve_picklists)
        else:
            if isinstance(query, Query):
                query = query.limit(1)
            else:
                query = dict(query)
                query["limit"] = 1
            page = self.query(query, show_deleted=show_deleted, raw=raw, resolve_picklists=resolve_picklists)
        return page.members[0] if page.members else None

    def count(
        self,
        query: Query | dict[str, Any] | None = None,
        *,
        show_deleted: bool = False,
    ) -> int | None:
        """Return ``hydra:totalItems`` for the module (or a filtered subset).

        Fetches a single-record page (``limit=1``) -- cheap, just the envelope
        metadata. Returns ``None`` when the server omits ``hydra:totalItems``.

        Example::

            n = client.records("alerts").count(Query().eq("status.itemValue", "Open"))
        """
        if query is None:
            page = self.list(limit=1, show_deleted=show_deleted, raw=True)
        else:
            if isinstance(query, Query):
                query = query.limit(1)
            else:
                query = dict(query)
                query["limit"] = 1
            page = self.query(query, show_deleted=show_deleted, raw=True)
        return page.total

    def exists(
        self,
        query: Query | dict[str, Any] | None = None,
        *,
        show_deleted: bool = False,
    ) -> bool:
        """Return ``True`` if at least one matching record exists.

        Uses a ``limit=1`` fetch -- avoids pulling unnecessary data::

            if client.records("alerts").exists(Query().eq("sourceId", sid)):
                ...
        """
        if query is None:
            page = self.list(limit=1, show_deleted=show_deleted, raw=True)
        else:
            if isinstance(query, Query):
                query = query.limit(1)
            else:
                query = dict(query)
                query["limit"] = 1
            page = self.query(query, show_deleted=show_deleted, raw=True)
        return bool(page.members)

    @staticmethod
    def _narrowed(
        query: Query | dict[str, Any] | None,
        *,
        fields: list[str] | tuple[str, ...] | None,
        created_after: float | None,
    ) -> Query | dict[str, Any]:
        """``query`` (copied, never mutated) limited to ``fields`` and to records
        created after ``created_after`` (epoch seconds), newest first."""
        import copy as _copy
        from datetime import datetime, timezone

        if query is None:
            query = Query().sort("createDate", "DESC")
        query = _copy.deepcopy(query)
        since = (
            datetime.fromtimestamp(created_after, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            if created_after is not None
            else None
        )
        if isinstance(query, Query):
            if since:
                query.gte("createDate", since)
            if fields:
                query.select(*fields)
            return query
        if since:
            filters = list(query.get("filters") or [])
            filters.append({"field": "createDate", "operator": "gte", "value": since})
            query["filters"] = filters
            query.setdefault("logic", "AND")
        if fields:
            query["__selectFields"] = list(fields)
        return query

    def wait_for(
        self,
        query: Query | dict[str, Any] | None = None,
        *,
        predicate: Any = None,
        timeout: float = 60,
        poll_interval: float = 3,
        show_deleted: bool = False,
        raw: bool = False,
        fields: list[str] | tuple[str, ...] | None = None,
        new_only: bool = False,
    ) -> T | dict[str, Any]:
        """Poll until a record matching ``query`` (and ``predicate``) appears; return it.

        The record-side counterpart to
        :meth:`~pyfsr.api.playbooks.PlaybooksAPI.wait_for_task`: use it when a
        downstream side effect *creates a record* you must wait on but hold no
        ``task_id`` for -- e.g. a ticket-intake playbook that mints an alert, where
        the only link back is a marker the intake wrote into the alert. Replaces the
        hand-rolled ``for _ in range(n): time.sleep(); query(); check`` loop.

        ``query`` narrows server-side (cheap); ``predicate`` -- a callable taking one
        record and returning bool -- filters what the query can't express (e.g. a
        substring in a description). With neither, waits for *any* record to exist.

        Args:
            query: optional :class:`~pyfsr.query.Query`/dict to filter server-side.
            predicate: optional ``callable(record) -> bool`` applied to each member
                of the fetched page; the first record it accepts is returned.
            timeout: seconds to wait before raising :exc:`TimeoutError`.
            poll_interval: seconds between polls.
            show_deleted: include soft-deleted records.
            raw: return the raw record dict rather than the typed model.
            fields: fetch only these fields on each poll (``__selectFields``). A
                poll then costs a few KB instead of whole records (30 alerts were
                205 KB / 1.25s, 4 fields 6.8 KB / 0.24s on an 8.0.1 box). The
                predicate sees only these fields, and the returned record holds
                only them.
            new_only: only records created after the wait started (with a minute
                of margin for clock skew between this host and the box). Without
                it a record that already existed matches at once.

        Returns:
            The first matching record (typed model or dict).

        Raises:
            TimeoutError: if no matching record appears within ``timeout``.

        Example::

            # wait for the intake playbook to create an alert carrying our marker
            alert = client.records("alerts").wait_for(
                predicate=lambda a: f"snow_sys_id={sys_id}" in (a.get("description") or ""),
                timeout=60,
            )
        """
        import time as _time_module

        # Without a predicate a limit=1 fetch suffices; with one, pull a page so a
        # matching-but-not-first record is still found.
        if fields or new_only:
            query = self._narrowed(query, fields=fields, created_after=_time_module.time() - 60 if new_only else None)
        if predicate is None:
            fetch = lambda: [self.first(query, show_deleted=show_deleted, raw=raw)]  # noqa: E731
        else:
            if query is None:
                fetch = lambda: self.list(limit=30, show_deleted=show_deleted, raw=raw).members  # noqa: E731
            else:
                fetch = lambda: self.query(query, show_deleted=show_deleted, raw=raw).members  # noqa: E731

        deadline = _time_module.monotonic() + timeout
        while True:
            for rec in fetch():
                if rec is None:
                    continue
                if predicate is None or predicate(rec):
                    return rec
            if _time_module.monotonic() >= deadline:
                raise TimeoutError(
                    f"no {self.module} record matched within {timeout}s"
                    + (" (with predicate)" if predicate is not None else "")
                )
            _time_module.sleep(poll_interval)

    def create_and_wait(
        self,
        data: dict[str, Any],
        *,
        playbook: str | None = None,
        playbook_uuid: str | None = None,
        timeout: float = 120,
        poll_interval: float = 3,
        resolve_picklists: bool = True,
        strict_picklists: bool = False,
    ) -> Any:
        """Create a record and wait for its on-create playbook to complete.

        Posts the record to ``/api/3/<module>``, then uses the playbooks API
        to poll until the triggered on-create playbook reaches a terminal state
        (finished/failed/error/cancelled/aborted).

        Useful when a record's creation triggers a downstream playbook workflow
        and you need to confirm the full pipeline completes before proceeding.

        Args:
            data: dict or model instance with the record to create.
            playbook: the playbook name to wait for. This is the on-create
                playbook that should be auto-triggered when the record is posted.
            playbook_uuid: the playbook uuid (use instead of ``playbook`` when
                you already have it).
            timeout: seconds to wait before raising :exc:`TimeoutError`
                (default 120).
            poll_interval: seconds between polls (default 3).
            resolve_picklists: if ``True`` (default), friendly picklist values
                are mapped to IRIs before posting (see :meth:`create`).
            strict_picklists: if ``True``, raise pre-flight on an unresolvable
                picklist value (see :meth:`create`).

        Returns:
            A tuple of ``(record, run)`` where:
            - ``record`` is the created record (typed model or dict,
              matching the bound model type).
            - ``run`` is the shaped run dict from
              :meth:`~pyfsr.api.playbooks.PlaybooksAPI.wait_for_run`
              (``{task_id, name, status, error_message, modified, uuid, pk, source}``).

        Raises:
            TimeoutError: if the playbook run does not complete within ``timeout``.
            ValueError: if the playbook does not exist.

        Note:
            The playbook lookup is done via :meth:`~pyfsr.api.playbooks.PlaybooksAPI`
            on the same client. If the client does not have a playbooks API (unlikely
            for FortiSOAR), this method may not work; check `client.playbooks` before
            calling this method.

        Example:
            >>> # Create a record and wait for its on-create playbook to finish
            >>> record, run = client.records("alerts").create_and_wait(  # doctest: +SKIP
            ...     {"name": "Suspicious Activity", "severity": "High"},
            ...     playbook="Auto Investigate",
            ...     timeout=120
            ... )
            >>> print(f"Alert created: {record.uuid}")  # doctest: +SKIP
            >>> print(f"Playbook run {run['pk']}: {run['status']}")  # doctest: +SKIP
            >>> if run["error_message"]:  # doctest: +SKIP
            ...     print(f"Error: {run['error_message']}")
        """
        # Create the record first
        record = self.create(data, raw=False, resolve_picklists=resolve_picklists, strict_picklists=strict_picklists)

        # Wait for the on-create playbook
        # Use 'since' to only poll runs created after this record was posted
        import time as _time_module

        post_time = _time_module.time()
        try:
            run = self.client.playbooks.wait_for_run(
                playbook=playbook,
                playbook_uuid=playbook_uuid,
                since=post_time,
                timeout=timeout,
                poll_interval=poll_interval,
            )
        except AttributeError as e:
            raise RuntimeError(f"create_and_wait() requires the client to have a playbooks API: {e}") from e

        return (record, run)

    def __repr__(self) -> str:  # pragma: no cover - debug aid
        return f"RecordSet(module={self.module!r})"


def _comparable(v: Any) -> Any:
    """A stored value reduced to what identifies it (IRI, picklist value, uuid)."""
    if isinstance(v, dict):
        return v.get("@id") or v.get("itemValue") or v.get("uuid") or json.dumps(v, sort_keys=True)
    if isinstance(v, list):
        return sorted(str(_comparable(x)) for x in v)
    return v
