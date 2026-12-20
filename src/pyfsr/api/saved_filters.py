"""Saved grid filters (the UI's *Save Filter*) -- ``client.saved_filters``.

A saved filter is a ``user_queries`` record: ``{name, models, query}``, where ``models`` is the
module's published metadata IRI. Filters are **per user**: another user's query is not listed.
A user needs create/read/delete on the ``application`` module to use them (not on a module
called ``user_queries``). The UI's "Save as System" (visible to everyone) variant is not covered.
"""

from __future__ import annotations

from typing import Any

from ..models import BaseRecord
from ..pagination import extract_members
from ..query import Query
from .base import BaseAPI

_BASE = "/api/3/user_queries"


class SavedFiltersAPI(BaseAPI):
    """Create, list and delete the calling user's saved filters. Accessed as ``client.saved_filters``.

    Example::

        client.saved_filters.create("My open criticals", "alerts",
                                    Query().eq("severity.itemValue", "Critical"))
    """

    def _models_iri(self, module: str) -> str:
        members = extract_members(self.client.get("/api/3/model_metadatas", params={"type": module, "$limit": 5}))
        for m in members:
            if m.get("type") == module and m.get("uuid"):
                return f"/api/3/model_metadatas/{m['uuid']}"
        raise ValueError(f"module {module!r} not found")

    def create(self, name: str, module: str, query: Query | dict[str, Any]) -> BaseRecord:
        """Save a filter for ``module`` under ``name``.

        ``query`` is a :class:`~pyfsr.query.Query` or its ``{"logic", "filters"}`` dict.

        Example::

            client.saved_filters.create("Mine", "alerts", Query().eq("assignedTo", me_iri))
        """
        body = query.to_body() if isinstance(query, Query) else dict(query)
        data = {"name": name, "models": self._models_iri(module), "query": body}
        return BaseRecord.model_validate(self.client.post(_BASE, data=data))

    def list(self, module: str | None = None) -> list[BaseRecord]:
        """The calling user's saved filters, optionally only those of one module.

        Example::

            for f in client.saved_filters.list("alerts"):
                print(f["name"])
        """
        rows = extract_members(self.client.get(_BASE, params={"$limit": 2147483647}))
        if module is not None:
            iri = self._models_iri(module)
            rows = [
                r
                for r in rows
                if (r.get("models", {}).get("@id") if isinstance(r.get("models"), dict) else r.get("models")) == iri
            ]
        return [BaseRecord.model_validate(r) for r in rows]

    def delete(self, saved_filter: str) -> None:
        """Delete a saved filter by uuid, IRI or exact name (the caller's own).

        Example::

            client.saved_filters.delete("Mine")
        """
        ref = saved_filter
        if ref.startswith("/api/"):
            ref = ref.rstrip("/").rsplit("/", 1)[-1]
        elif len(ref) != 36 or ref.count("-") != 4:
            hits = [r for r in self.list() if r.get("name") == ref]
            if len(hits) != 1:
                raise ValueError(f"{len(hits)} saved filters are named {ref!r}")
            ref = str(hits[0].uuid)
        self.client.delete(f"{_BASE}/{ref}")
