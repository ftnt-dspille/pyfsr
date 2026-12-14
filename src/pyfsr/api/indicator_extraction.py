"""Indicator extraction filters: excluded IOCs and regex patterns per indicator type.

Accessed as ``client.indicator_extraction``.

The configuration is one ``keys`` record,
``key == "sfsp-indicator-extraction-configuration"``, whose ``jSONValue`` is a
dict keyed by indicator type (``URL``, ``File``, ``Port``, ``Domain``,
``File Hash``, ``CIDR Range``, ``IP Address``, ``Indicator Type Mapping``). Each
entry carries ``pattern`` (regex list), ``excludedIOCs`` (list) and flags such
as ``applyIOCExtractionFilter``; unknown keys are preserved on write. The
separate ``sfsp-indicator-regex-mapping`` record (read-only here) maps each
indicator type to its extraction and defang regular expressions.

Writes read the record, change one list, PUT ``jSONValue`` back, then read it
again. A change that is already in place is not written.

Example:
    >>> client.indicator_extraction.add_excluded_ioc("Domain", "corp.example")  # doctest: +SKIP
    >>> client.indicator_extraction.get("Domain").excluded_iocs                  # doctest: +SKIP
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..client import FortiSOAR

EXTRACTION_KEY = "sfsp-indicator-extraction-configuration"
REGEX_MAPPING_KEY = "sfsp-indicator-regex-mapping"


@dataclass(frozen=True)
class IndicatorType:
    """One entry of the extraction configuration, typed."""

    name: str
    system: bool = False
    pattern: list[str] = field(default_factory=list)
    excluded_iocs: list[str] = field(default_factory=list)
    global_variable: str | None = None
    is_regex_editable: bool = False
    apply_ioc_extraction_filter: bool = False
    migrated_from_global_variable: bool = False


@dataclass(frozen=True)
class RegexMapping:
    """One row of ``sfsp-indicator-regex-mapping``."""

    indicator_type: str
    pattern_regx: str = ""
    defang_regx: str = ""


def _as_type(name: str, entry: dict[str, Any]) -> IndicatorType:
    return IndicatorType(
        name=name,
        system=bool(entry.get("system", False)),
        pattern=list(entry.get("pattern") or []),
        excluded_iocs=list(entry.get("excludedIOCs") or []),
        global_variable=entry.get("globalVariable"),
        is_regex_editable=bool(entry.get("isRegexEditable", False)),
        apply_ioc_extraction_filter=bool(entry.get("applyIOCExtractionFilter", False)),
        migrated_from_global_variable=bool(entry.get("migratedFromGlobalVariable", False)),
    )


class IndicatorExtractionAPI:
    """Excluded IOCs and regex patterns of indicator extraction (``client.indicator_extraction``)."""

    def __init__(self, client: FortiSOAR) -> None:
        self.client = client

    # ------------------------------------------------------------------ reads
    def _record(self) -> dict[str, Any]:
        query = {"logic": "AND", "filters": [{"field": "key", "operator": "eq", "value": EXTRACTION_KEY}]}
        page = self.client.records("keys").query(query, raw=True)
        members = page.get("hydra:member", []) if isinstance(page, dict) else list(page)
        if not members:
            raise LookupError(f"no {EXTRACTION_KEY!r} record in the keys module")
        return members[0]

    @staticmethod
    def _config(record: dict[str, Any]) -> dict[str, Any]:
        value = record.get("jSONValue")
        return value if isinstance(value, dict) else {}

    def config(self) -> list[IndicatorType]:
        """Every indicator type in the extraction configuration, typed, in stored order.

        Example::

            for t in client.indicator_extraction.config():
                print(t.name, len(t.excluded_iocs))
        """
        return [
            _as_type(name, entry) for name, entry in self._config(self._record()).items() if isinstance(entry, dict)
        ]

    def get(self, indicator_type: str) -> IndicatorType:
        """One indicator type. Raises ``LookupError`` for an unknown type.

        Example::

            client.indicator_extraction.get("Domain").pattern
        """
        entry = self._config(self._record()).get(indicator_type)
        if not isinstance(entry, dict):
            raise LookupError(f"no indicator type {indicator_type!r} in {EXTRACTION_KEY!r}")
        return _as_type(indicator_type, entry)

    def regex_mapping(self) -> list[RegexMapping]:
        """The ``sfsp-indicator-regex-mapping`` rows (read-only).

        Example::

            client.indicator_extraction.regex_mapping()[0].pattern_regx
        """
        query = {"logic": "AND", "filters": [{"field": "key", "operator": "eq", "value": REGEX_MAPPING_KEY}]}
        page = self.client.records("keys").query(query, raw=True)
        members = page.get("hydra:member", []) if isinstance(page, dict) else list(page)
        if not members:
            raise LookupError(f"no {REGEX_MAPPING_KEY!r} record in the keys module")
        rows = members[0].get("jSONValue") or []
        return [
            RegexMapping(
                indicator_type=row.get("indicator_type", ""),
                pattern_regx=row.get("pattern_regx") or "",
                defang_regx=row.get("defang_regx") or "",
            )
            for row in rows
            if isinstance(row, dict)
        ]

    # ----------------------------------------------------------------- writes
    def _edit_list(self, indicator_type: str, key: str, value: str, *, add: bool) -> IndicatorType:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key} entries must be non-empty strings, got {value!r}")
        record = self._record()
        config = copy.deepcopy(self._config(record))
        entry = config.get(indicator_type)
        if not isinstance(entry, dict):
            raise LookupError(f"no indicator type {indicator_type!r} in {EXTRACTION_KEY!r}")
        items = list(entry.get(key) or [])
        if (value in items) == add:
            return _as_type(indicator_type, entry)  # already in the wanted state
        entry[key] = items + [value] if add else [item for item in items if item != value]
        uuid = record.get("uuid") or str(record["@id"]).rsplit("/", 1)[-1]
        self.client.records("keys").update(uuid, {"jSONValue": config})

        got = self.get(indicator_type)
        now = got.excluded_iocs if key == "excludedIOCs" else got.pattern
        if (value in now) != add:
            verb = "added" if add else "removed"
            raise RuntimeError(f"{value!r} was not {verb} on {indicator_type!r}: the read-back does not show it")
        return got

    def add_excluded_ioc(self, indicator_type: str, value: str) -> IndicatorType:
        """Exclude ``value`` from extraction for ``indicator_type``. Returns the type read back.

        Example::

            client.indicator_extraction.add_excluded_ioc("Domain", "corp.example")
        """
        return self._edit_list(indicator_type, "excludedIOCs", value, add=True)

    def remove_excluded_ioc(self, indicator_type: str, value: str) -> IndicatorType:
        """Stop excluding ``value`` for ``indicator_type``. Returns the type read back.

        Example::

            client.indicator_extraction.remove_excluded_ioc("Domain", "corp.example")
        """
        return self._edit_list(indicator_type, "excludedIOCs", value, add=False)

    def add_pattern(self, indicator_type: str, pattern: str) -> IndicatorType:
        """Add a regex ``pattern`` to the extraction patterns of ``indicator_type``.

        Example::

            client.indicator_extraction.add_pattern("URL", "https?://.*")
        """
        return self._edit_list(indicator_type, "pattern", pattern, add=True)

    def remove_pattern(self, indicator_type: str, pattern: str) -> IndicatorType:
        """Remove a regex ``pattern`` from the extraction patterns of ``indicator_type``.

        Example::

            client.indicator_extraction.remove_pattern("URL", "https?://.*")
        """
        return self._edit_list(indicator_type, "pattern", pattern, add=False)
