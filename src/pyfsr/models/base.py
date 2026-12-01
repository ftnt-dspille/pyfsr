"""The base for every typed FortiSOAR record model.

:class:`BaseRecord` is a Pydantic v2 model that stays *dict-compatible* on
purpose: FortiSOAR entities carry far more fields than any curated model
enumerates, so unknown keys are preserved (``extra="allow"``) and the model
supports ``rec["field"]`` / ``rec.get(...)`` / ``"field" in rec`` alongside
attribute access. That means code written against the old dict-returning API
keeps working while new code gets typed fields and IDE completion.

JSON-LD envelope keys (``@id`` / ``@type``) are exposed as the ``iri`` and
``record_type`` properties (Python can't have ``@``-prefixed attributes), but
remain reachable as ``rec["@id"]`` for round-tripping.
"""

from __future__ import annotations

from collections.abc import ItemsView, Iterator, KeysView
from typing import TYPE_CHECKING, Any, Generic, TypeVar, get_args

from pydantic import BaseModel, ConfigDict, Field, RootModel, model_validator

from ._integration import ApiResult

if TYPE_CHECKING:
    from ._system import Actor, User

T = TypeVar("T", bound="BaseRecord")


def _is_str_like(t: Any) -> bool:
    """True if ``t`` is ``str`` or a NewType whose supertype chain reaches ``str``."""
    if t is str:
        return True
    sup = getattr(t, "__supertype__", None)
    while sup is not None:
        if sup is str:
            return True
        sup = getattr(sup, "__supertype__", None)
    return False


def _is_str_annotation(ann: Any) -> bool:
    """True if ``ann`` is ``str | None`` (or a str-NewType variant)."""
    if _is_str_like(ann):
        return True
    args = get_args(ann)
    if args:
        non_none = [a for a in args if a is not type(None)]
        return len(non_none) == 1 and _is_str_like(non_none[0])
    return False


class BaseRecord(BaseModel):
    """Dict-compatible base for typed FortiSOAR records.

    Every concrete entity model (Alert, Incident, Task, Comment, ...) subclasses
    this. Modules without a registered model are parsed into a bare
    ``BaseRecord`` so callers still get IRI/uuid helpers and dict access.
    """

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    id_iri: str | None = Field(default=None, alias="@id")
    record_type: str | None = Field(default=None, alias="@type")
    uuid: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _collapse_expanded_refs(cls, data: Any) -> Any:
        """Collapse expanded relationship objects back to their IRI string.

        FortiSOAR returns a single-relationship field (e.g. ``modifyUser``) as a
        bare IRI string normally, but as the full ``{"@id": ...}`` object when
        relationships are pulled. For fields the model types as ``str`` we
        replace such an object with its ``@id`` so the typed model never breaks;
        picklist fields typed ``Any`` keep their full expanded value.
        """
        if not isinstance(data, dict):
            return data
        result = dict(data)
        for name, info in cls.model_fields.items():
            if not _is_str_annotation(info.annotation):
                continue
            for key in (info.alias, name):
                value = result.get(key) if key else None
                if isinstance(value, dict) and "@id" in value:
                    result[key] = value["@id"]
        return result

    # -- IRI / identity helpers --------------------------------------------
    @property
    def iri(self) -> str | None:
        """The record's ``@id`` IRI (e.g. ``/api/3/alerts/<uuid>``)."""
        return self.id_iri

    def picklist_uuid(self, field: str) -> str | None:
        """Return the trailing uuid of a picklist/relationship IRI field.

        Picklist and single-relationship fields hold an IRI like
        ``/api/3/picklists/<uuid>``; this pulls out the ``<uuid>`` tail. Returns
        ``None`` when the field is absent or not a string IRI.
        """
        value = self.get(field)
        if isinstance(value, str) and "/" in value:
            return value.rsplit("/", 1)[-1]
        return None

    # -- relationship accessors --------------------------------------------
    def as_record(self, field: str, model: type[BaseModel]) -> Any:
        """Coerce relationship ``field`` into ``model``, whether expanded or an IRI.

        A single-relationship field comes back either as a bare IRI string (not
        expanded) or as the full nested object (relationships pulled). This
        normalizes both into a ``model`` instance — an IRI string yields a thin
        instance carrying only ``@id`` (so ``.iri`` works) — and returns ``None``
        when the field is absent/null.
        """
        value = self.get(field)
        if value is None:
            return None
        if isinstance(value, model):
            return value
        if isinstance(value, str):
            return model.model_validate({"@id": value})
        if isinstance(value, dict):
            return model.model_validate(value)
        return None

    def _as_actor(self, field: str, default_model: type[BaseModel], by_type: dict[str, type[BaseModel]]) -> Any:
        """Coerce an actor field (createUser/modifyUser) to its subtype by ``@type``.

        FortiSOAR stores every principal in one ``actors`` table (single-table
        inheritance on ``record_type``); an expanded actor reference carries the
        subtype in ``@type`` — live-verified values ``Person`` (default →
        ``default_model``), ``Appliance`` (playbook engine), and ``ApiKey`` (a
        record created via an API key). ``by_type`` maps the non-default
        discriminator values to their models.
        """
        value = self.get(field)
        if value is None:
            return None
        atype = None
        if isinstance(value, dict):
            atype = value.get("@type")
        elif hasattr(value, "record_type"):
            atype = value.record_type
        model = by_type.get(atype, default_model) if atype else default_model
        return self.as_record(field, model)

    def _as_records(self, field: str, model: type[BaseModel]) -> list[Any]:
        """List variant of :meth:`as_record` for to-many relationships."""
        value = self.get(field)
        if not isinstance(value, list):
            return []
        out = []
        for item in value:
            if isinstance(item, model):
                out.append(item)
            elif isinstance(item, str):
                out.append(model.model_validate({"@id": item}))
            elif isinstance(item, dict):
                out.append(model.model_validate(item))
        return out

    @property
    def create_user(self) -> Actor | None:
        """The ``createUser`` as a :class:`~pyfsr.models.User` or :class:`~pyfsr.models.Appliance`.

        Dispatches on ``@type``: ``"Appliance"`` records (playbook-engine actors)
        return an :class:`~pyfsr.models.Appliance`, ``"ApiKey"`` records (a record
        created via an API key) return an :class:`~pyfsr.models.ApiKey`, and
        everything else (``"Person"``) returns a :class:`~pyfsr.models.User`. All
        share ``BaseRecord`` so ``.iri`` and ``.uuid`` always work.
        """
        from ._system import ApiKey, Appliance, User

        return self._as_actor("createUser", User, {"Appliance": Appliance, "ApiKey": ApiKey})

    @property
    def modify_user(self) -> Actor | None:
        """The ``modifyUser`` as a :class:`~pyfsr.models.User` or :class:`~pyfsr.models.Appliance`.

        See :attr:`create_user` for dispatch logic.
        """
        from ._system import ApiKey, Appliance, User

        return self._as_actor("modifyUser", User, {"Appliance": Appliance, "ApiKey": ApiKey})

    @property
    def assigned_to(self) -> User | None:
        """The assignee as a :class:`~pyfsr.models.User`, or ``None``.

        Reads ``assignedTo`` (alerts/incidents) and falls back to
        ``assignedToPerson`` (tasks).
        """
        from ._system import User

        if self.get("assignedTo") is not None:
            return self.as_record("assignedTo", User)
        return self.as_record("assignedToPerson", User)

    @property
    def owner_teams(self) -> list[Any]:
        """The ``owners`` relationship as a list of :class:`~pyfsr.models.Team`."""
        from ._system import Team

        return self._as_records("owners", Team)

    # -- dict-compatibility shims ------------------------------------------
    def _lookup_attr(self, key: str) -> tuple[bool, Any]:
        """Resolve ``key`` against field names, aliases, extras, then properties."""
        for name, info in type(self).model_fields.items():
            if key == name or key == info.alias:
                return True, getattr(self, name)
        extra = self.__pydantic_extra__ or {}
        if key in extra:
            return True, extra[key]
        prop = getattr(type(self), key, None)
        if isinstance(prop, property):
            return True, prop.__get__(self, type(self))
        return False, None

    def __getitem__(self, key: str) -> Any:
        found, value = self._lookup_attr(key)
        if not found:
            raise KeyError(key)
        return value

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, str):
            return False
        found, _ = self._lookup_attr(key)
        return found

    def get(self, key: str, default: Any = None) -> Any:
        """Dict-style accessor: value for ``key`` (by name or ``@``-alias) or default."""
        found, value = self._lookup_attr(key)
        return value if found else default

    def to_dict(
        self,
        *,
        by_alias: bool = True,
        exclude_none: bool = False,
        serialize_special: bool = False,
    ) -> dict[str, Any]:
        """Serialize back to a plain FortiSOAR-shaped dict.

        Defaults to ``by_alias=True`` so ``@id``/``@type`` round-trip with their
        wire names.

        When ``serialize_special=True``, object/array fields (typed as ``list[Any]``
        or ``dict[str, Any]``) are JSON-encoded to strings for wire submission,
        as FortiSOAR expects. When ``False`` (the default), they remain as native
        Python objects for backward compatibility.
        """
        import json

        result = self.model_dump(by_alias=by_alias, exclude_none=exclude_none)

        if not serialize_special:
            return result

        # Inspect model fields to identify which ones need JSON encoding
        for name, info in type(self).model_fields.items():
            # Determine the key in the result dict (use alias if by_alias, else field name)
            key = info.alias if by_alias and info.alias else name
            if key not in result:
                continue

            value = result[key]
            if value is None:
                continue

            # Check if this field is a "special" type that needs JSON encoding
            # Special types: list[Any], dict[str, Any], and similar structures
            ann = info.annotation
            if self._is_special_field_type(ann):
                # Encode the value as a JSON string
                result[key] = json.dumps(value)

        return result

    @staticmethod
    def _is_special_field_type(annotation: Any) -> bool:
        """Check if a field annotation represents a special (object/array) type.

        Returns True for list[Any], dict[str, Any], and similar untyped containers
        that FortiSOAR expects as JSON-encoded strings on the wire.
        """
        from typing import Any, Union, get_args, get_origin

        origin = get_origin(annotation)
        args = get_args(annotation)

        # Handle UnionType (Python 3.10+ X | Y syntax) or typing.Union
        # Both have args where we need to filter out NoneType and recurse
        if origin is Union or (hasattr(annotation, "__class__") and annotation.__class__.__name__ == "UnionType"):
            non_none_args = [a for a in args if a is not type(None)]
            if len(non_none_args) == 1:
                return BaseRecord._is_special_field_type(non_none_args[0])
            return False

        # Check for list[Any]
        if origin is list:
            return len(args) == 1 and args[0] is Any

        # Check for dict[str, Any]
        if origin is dict:
            return len(args) == 2 and args[0] is str and args[1] is Any

        return False


class HydraCollection(BaseRecord, Generic[T]):
    """The JSON-LD/hydra collection envelope of ``GET /api/3/<module>`` pages.

    Generic over the member record: ``HydraCollection[Alert]`` from
    ``alerts.list()``, ``HydraCollection[Comment]`` from ``comments.list()``.
    ``hydra:member`` is typed as :attr:`members` and ``hydra:totalItems`` as
    :attr:`total_items`; the keys stay reachable by their wire names
    (``page["hydra:member"]``) and the rest of the envelope (``@context``,
    ``hydra:view``, ...) rides through in ``extra``.

    Example::

        page = client.alerts.list(limit=5)
        print(page.total_items, len(page.members))
        for alert in page.members:
            print(alert.name)
    """

    members: list[T] = Field(default_factory=list, alias="hydra:member")
    total_items: int | None = Field(default=None, alias="hydra:totalItems")


class Projection(ApiResult):
    """The token-efficient projection envelope :func:`pyfsr.projection.project` builds for a page.

    ``members`` holds the projected (trimmed/summarized) records as plain
    dicts, alongside the page's ``total``/``page``/``has_next``. Returned by
    projection-aware queries -- e.g.
    :meth:`pyfsr.api.playbooks.PlaybooksAPI.query` with ``fields``/``summary``
    -- instead of a bare dict. Dict-compatible: ``projected["members"]``
    keeps working.
    """

    members: list[Any] = Field(default_factory=list)
    total: int | None = None
    page: int | None = None
    has_next: bool | None = None


class RecordPage(BaseRecord, Generic[T]):
    """One page of records from an endpoint that pages with ``{"content": [...]}``.

    Endpoints outside the JSON-LD/hydra convention (:class:`HydraCollection`)
    answer a plainer envelope: the audit-log gateway
    (``POST /api/gateway/audit/activities``) returns
    ``{"number": <page>, "content": [...]}`` (plus ``first`` and, on some
    versions, ``size``/``totalElements``/``totalPages``). Generic over the row
    record: ``RecordPage[AuditActivity]`` from
    :meth:`~pyfsr.api.audit.AuditAPI.activities`. The keys stay reachable by
    their wire names (``page["content"]``); anything unrecognized rides
    through in ``extra``.

    Example::

        page = client.audit.activities(entity_uuid=alert_uuid)
        print(page.number, len(page.content))
        for entry in page.content:
            print(entry.operation, entry.timestamp_iso)
    """

    content: list[T] = Field(default_factory=list)
    number: int | None = None
    size: int | None = None
    total_elements: int | None = Field(default=None, alias="totalElements")
    total_pages: int | None = Field(default=None, alias="totalPages")


class NameUuidMap(RootModel):
    """A ``{name: uuid}`` lookup view over a fixed system catalog (roles, teams).

    Mapping-style: ``roles["SOC Analyst"]``, ``len(roles)``, ``"x" in roles``,
    iteration over the names, ``.keys()``/``.items()``/``.get()``.
    ``model_dump()`` gives the plain dict.
    """

    root: dict[str, str]

    def __getitem__(self, name: str) -> str:
        return self.root[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self.root)

    def __len__(self) -> int:
        return len(self.root)

    def __contains__(self, name: object) -> bool:
        return name in self.root

    def keys(self) -> KeysView[str]:
        return self.root.keys()

    def items(self) -> ItemsView[str, str]:
        return self.root.items()

    def get(self, name: str, default: str | None = None) -> str | None:
        return self.root.get(name, default)
