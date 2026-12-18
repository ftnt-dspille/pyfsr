"""Organization Contexts (``/api/3/organizational_contexts``) — ``client.organizational_contexts``.

Organization Contexts are the named text records the FortiSOAR AI features read:
the investigation planner's tool table (``INFRA_INFO/TOOL_LIST``), chat
conversation configuration (``CONVERSATION_CONFIG/*``), static intent matches
and organization facts. Each record is addressed by its
``(category, subCategory)`` pair and carries its text in ``content``. This
wrapper adds the pair filters and the ``(category, subCategory)`` map on top of
the plain record CRUD, so callers stop hand-rolling ``client.get/put`` against
the raw path (as ``lab_setup.py`` in fsr-agentic-workshop did).

Example::

    client.organizational_contexts.list()                    # every row
    client.organizational_contexts.list(category="INFRA_INFO", sub_category="TOOL_LIST")
    client.organizational_contexts.by_key()[("INFRA_INFO", "TOOL_LIST")]
"""

from __future__ import annotations

from typing import Any

from ..models._contexts import OrganizationalContext, OrgContextKeyMap
from ..records import resolve_record_path
from .base import BaseAPI

_BASE = "/api/3/organizational_contexts"
_MODULE = "organizational_contexts"


class OrganizationalContextsAPI(BaseAPI):
    """Read and write the Organization Context records the AI features consume.

    Every context is one record on ``/api/3/organizational_contexts`` addressed
    by its ``(category, subCategory)`` pair; ``content`` holds the text the
    consuming feature reads (the planner's Markdown tool table, the chat
    configuration, the organization facts, ...).

    Example:
        .. code-block:: python

            tool_list = client.organizational_contexts.by_key().get(("INFRA_INFO", "TOOL_LIST"))
            print(tool_list.content)
    """

    def list(
        self,
        *,
        category: str | None = None,
        sub_category: str | None = None,
        limit: int = 500,
    ) -> list[OrganizationalContext]:
        """List Organization Context records, optionally narrowed to one pair.

        ``category`` / ``sub_category`` are sent as server-side filters (the
        endpoint accepts them as query parameters); pass both to fetch exactly
        the record the feature reads, or neither for the full table.

        Args:
            category: The top bucket (``CONVERSATION_CONFIG``, ``INFRA_INFO``, ...).
            sub_category: The name within the bucket (``TOOL_LIST``, ...).
            limit: Page size sent as ``$limit``.

        Returns:
            The page's rows as typed (dict-compatible)
            :class:`~pyfsr.models.OrganizationalContext` records.

        Example::

            rows = client.organizational_contexts.list(category="INFRA_INFO", sub_category="TOOL_LIST")
            print(rows[0].content)
        """
        params: dict[str, Any] = {"$limit": limit}
        if category is not None:
            params["category"] = category
        if sub_category is not None:
            params["subCategory"] = sub_category
        resp = self.client.get(_BASE, params=params)
        members = resp.get("hydra:member") if isinstance(resp, dict) else resp
        return [OrganizationalContext.model_validate(m) for m in (members or [])]

    def by_key(self, *, limit: int = 500) -> OrgContextKeyMap:
        """Map ``(category, subCategory)`` → record for every listed context.

        The address pair is how features and lab setup scripts find "the"
        record (the workshop's ``lab_setup.py`` builds exactly this map by
        hand). Last row wins when two records share a pair, mirroring the
        plain-dict build.

        Example::

            tool_list = client.organizational_contexts.by_key().get(("INFRA_INFO", "TOOL_LIST"))
            print(tool_list.content)
        """
        out: dict[tuple[str | None, str | None], OrganizationalContext] = {}
        for rec in self.list(limit=limit):
            out[rec.key] = rec
        return OrgContextKeyMap(out)

    def get(self, ref: str) -> OrganizationalContext:
        """Get one context by uuid, ``organizational_contexts:<uuid>`` or ``@id`` IRI.

        Example::

            rec = client.organizational_contexts.get(rec["@id"])
            print(rec.content)
        """
        path = resolve_record_path(_MODULE, ref)
        return OrganizationalContext.model_validate(self.client.get(path))

    def create(self, data: dict[str, Any]) -> OrganizationalContext:
        """Create a context from its field dict (``category``, ``subCategory``,
        ``title``, ``content``, ...), like the Organization Contexts form does.

        Args:
            data: The record body; ``category`` and ``subCategory`` name it,
                ``content`` carries its text.

        Returns:
            The created record as a typed (dict-compatible) model.

        Example::

            rec = client.organizational_contexts.create({
                "title": "Approved backup systems",
                "category": "ORGANIZATION_CONTEXT",
                "subCategory": "APPROVED_BACKUP_SYSTEM",
                "content": "Backup System Name: Nightly backup",
            })
            print(rec.uuid)
        """
        return OrganizationalContext.model_validate(self.client.post(_BASE, data=data))

    def update(self, ref: str, data: dict[str, Any]) -> OrganizationalContext:
        """Update one context, addressed by uuid, ``module:uuid`` or its ``@id`` IRI.

        The ``@id`` form is what a listed record carries, so the common call is
        ``update(rec["@id"], {"content": ...})`` — a partial body merges into
        the stored record.

        Returns:
            The updated record as a typed (dict-compatible) model.

        Example::

            client.organizational_contexts.update(rec["@id"], {"content": new_table})
        """
        path = resolve_record_path(_MODULE, ref)
        return OrganizationalContext.model_validate(self.client.put(path, data=data))

    def delete(self, ref: str, *, hard: bool = False) -> None:
        """Delete one context by uuid, ``module:uuid`` or ``@id`` IRI.

        Soft-deletes by default (the row goes to the recycle bin and keeps its
        uuid); ``hard=True`` purges it permanently via ``?$hardDelete=true``.

        Example::

            client.organizational_contexts.delete(rec["@id"])
        """
        path = resolve_record_path(_MODULE, ref)
        params = {"$hardDelete": "true"} if hard else None
        self.client.delete(path, params=params)
