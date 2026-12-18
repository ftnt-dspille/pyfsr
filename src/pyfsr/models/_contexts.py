"""Typed models for the Organization Context surface (``client.organizational_contexts``).

Organization Contexts are the named text blobs the FortiSOAR AI features read:
the investigation planner's tool table (``INFRA_INFO/TOOL_LIST``), chat
conversation configuration, static intent matches, approved-asset notes, ...
Each row is addressed by its ``(category, subCategory)`` pair and carries the
text in ``content``. Shapes are live-verified against an 8.0.1 appliance
(``GET/POST/PUT /api/3/organizational_contexts``).
"""

from __future__ import annotations

from typing import Any

from .base import BaseRecord


class OrganizationalContext(BaseRecord):
    """An Organization Context record (``/api/3/organizational_contexts``).

    Dict-compatible, so ``record["content"]`` works alongside ``record.content``.
    Fields not modeled here stay in ``extra`` and round-trip with
    ``model_dump(by_alias=True)``.

    Attributes:
        title: Human name shown in the UI's Organization Contexts page.
        category: Top bucket the AI feature reads (``CONVERSATION_CONFIG``,
            ``INFRA_INFO``, ``ORGANIZATION_CONTEXT``, ...).
        subCategory: The name within the bucket (``TOOL_LIST``,
            ``FORTISOAR_FACTS``, ``APPROVED_BACKUP_SYSTEM``, ...); the pair
            ``(category, subCategory)`` addresses one record.
        description: Short text shown beside the title.
        content: The text the consuming feature reads — a Markdown table for
            the tool list, ``key: value`` lines for asset facts, ...
        llmSummarize: Whether the box may summarize this text into the LLM's
            context window.
        uuid: The record's uuid; ``@id`` is ``/api/3/organizational_contexts/<uuid>``.
        recordTags: Tag IRIs attached to the record.
    """

    title: str | None = None
    category: str | None = None
    subCategory: str | None = None
    description: str | None = None
    content: str | None = None
    llmSummarize: bool | None = None
    uuid: str | None = None
    id: int | None = None
    recordTags: list[Any] | None = None

    @property
    def key(self) -> tuple[str | None, str | None]:
        """The record's ``(category, subCategory)`` address pair."""
        return (self.category, self.subCategory)


class OrgContextKeyMap:
    """``(category, subCategory)`` → record view over a page of org contexts.

    What ``existing_org_context()`` builds by hand in the workshop's
    ``lab_setup.py``, typed: ``map[("INFRA_INFO", "TOOL_LIST")]`` is the
    TOOL_LIST record and raises ``KeyError`` when the pair is absent
    (``.get(key)`` returns ``None`` instead); ``.items()`` and
    ``model_dump()`` give the plain dict of the same shape.
    """

    def __init__(self, root: dict[tuple[str | None, str | None], OrganizationalContext]) -> None:
        self._root = root

    def __getitem__(self, key: tuple[str | None, str | None]) -> OrganizationalContext:
        return self._root[key]

    def get(self, key: tuple[str | None, str | None]) -> OrganizationalContext | None:
        """The record at ``(category, subCategory)``, or ``None``."""
        return self._root.get(key)

    def __contains__(self, key: object) -> bool:
        return key in self._root

    def __len__(self) -> int:
        return len(self._root)

    def __iter__(self):
        return iter(self._root)

    def items(self):
        """``(key, record)`` pairs, like ``dict.items()``."""
        return self._root.items()

    def model_dump(self) -> dict[tuple[str | None, str | None], OrganizationalContext]:
        """The underlying plain dict (the same shape ``lab_setup.py`` builds)."""
        return dict(self._root)
