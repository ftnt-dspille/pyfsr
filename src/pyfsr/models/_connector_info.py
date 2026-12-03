"""Typed ``info.json`` for a connector source folder (or bundle).

FortiSOAR's connector manifest is not published as a schema: the importer
validates it idiosyncratically and reports every rejection as the catch-all
"Connector with same name is already active." (the pipeline's own formatting
of the validation error crashes first), so the rules below were established
empirically, by installing one mutation at a time against a live appliance
rather than by reading documentation.

:class:`ConnectorInfo` is the typed shape of that manifest and carries the
empirical importer rules as validators, so every parser of ``info.json``
(pyfsr's :func:`~pyfsr.api.connectors.validate_connector_source`, the
packagers, the scaffolder) reads one definition instead of re-parsing raw
dicts and drifting apart. Unknown keys are preserved (the importer ignores
them) and the model stays dict-compatible via :class:`~pyfsr.models._integration.ApiResult`.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import Field, ValidationError, field_validator, model_validator

from ._integration import ApiResult

#: The importer's annotation model rejects any operation annotation that is not
#: a name token: 'Fetch a random dad joke' (spaces) is rejected with the
#: catch-all "same name" error while 'get_dad_joke' installs, and every
#: non-empty annotation in a corpus of 10000+ shipped connector info.json files
#: is a token (capitals included -- shipped connectors carry 'create_SIR').
ANNOTATION_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+")

#: Keys the importer requires to be present and non-empty.
INFO_REQUIRED_KEYS: tuple[str, ...] = ("name", "version", "label")


class ConnectorOperation(ApiResult):
    """One entry of ``info.json``'s ``operations`` list."""

    operation: str | None = None
    title: str | None = None
    annotation: str | None = None
    description: str | None = None
    category: str | None = None
    enabled: bool | None = None
    parameters: list[Any] | None = None
    output_schema: Any = None
    handler_method: str | None = None
    endpoint: str | None = None


class ConnectorInfo(ApiResult):
    """The typed ``info.json`` of a connector, with the importer's rules attached.

    Parse with :meth:`parse`, which returns the model plus the list of importer
    problems in the house wording (the same strings
    :func:`~pyfsr.api.connectors.validate_connector_source` has always reported).
    """

    name: str | None = None
    version: str | None = None
    label: str | None = None
    description: str | None = None
    publisher: str | None = None
    category: str | None = None
    cs_compatible: Any = None
    ingestion_supported: Any = None
    # The importer accepts tags as a string or a list (probe-proven), so the
    # source manifest types it loosely; installed-connector models coerce.
    tags: Any = None
    configuration: dict[str, Any] | None = None
    operations: list[ConnectorOperation] = Field(default_factory=list)
    icon_small_name: str | None = None
    icon_large_name: str | None = None

    @field_validator("version", mode="before")
    @classmethod
    def _version_is_semver(cls, v: Any) -> Any:
        # Before-type-coercion on purpose: version=1 must produce the house
        # message, not a pydantic int->str coercion error.
        if v and not _SEMVER_RE.match(str(v)):
            raise ValueError(
                f"info.json version is {v!r} -- the importer requires three "
                "numeric parts, e.g. '1.0.0'. '1.0', 'banana' and 1 are all rejected."
            )
        return v

    @model_validator(mode="after")
    def _operation_rules(self) -> ConnectorInfo:
        problems: list[str] = []
        seen: set[str] = set()
        for index, op in enumerate(self.operations):
            op_name = op.operation
            if not op_name:
                problems.append(f"operations[{index}] has no 'operation' key")
                continue
            if not op.title:
                problems.append(f"operations[{index}] ({op_name}) has no 'title' -- the importer rejects that")
            annotation = op.annotation
            if isinstance(annotation, str) and annotation.strip() and not ANNOTATION_RE.match(annotation):
                problems.append(
                    f"operations[{index}] ({op_name}) annotation is {annotation!r} -- the importer "
                    "requires a name token (letters, digits, underscores; no spaces), e.g. "
                    "'get_dad_joke'. Anything else is rejected with the meaningless 'Connector "
                    "with same name is already active.' -- live-established on 8.0.1. An empty "
                    "annotation is treated as absent and is fine."
                )
            desc = op.description
            if isinstance(desc, str) and len(desc) > 1000:
                problems.append(
                    f"operations[{index}] ({op_name}) description is {len(desc)} characters -- "
                    "the importer's serializer caps an operation description at 1000 and "
                    "rejects the WHOLE import over it. The rejection surfaces only as the "
                    "meaningless 'Connector with same name is already active.' (the import "
                    "pipeline's own formatting of the validation error crashes first), so "
                    "this cannot be diagnosed server-side -- live-established on 8.0.1"
                )
            if op_name in seen:
                problems.append(f"duplicate operation {op_name!r}")
            seen.add(op_name)
        if problems:
            # One raise per model; the parser splits the lines back into
            # individual problems so the caller's report is unchanged.
            raise ValueError("\n".join(problems))
        return self

    @classmethod
    def parse(cls, obj: dict[str, Any]) -> tuple[ConnectorInfo | None, list[str]]:
        """Parse a raw ``info.json`` dict into ``(model, importer_problems)``.

        Presence problems (a required key missing or empty, a nulled
        ``configuration``/``operations``) are checked on the raw dict because
        they are dict-shaped facts; everything else rides the typed validators.
        Returns ``(None, problems)`` when the manifest is too broken to type.
        """
        problems: list[str] = []
        for key in INFO_REQUIRED_KEYS:
            if not obj.get(key):
                problems.append(f"info.json {key!r} is missing or empty -- the importer rejects that")
        if "configuration" in obj and obj["configuration"] is None:
            problems.append("info.json configuration is null -- omit the key or use {} instead")
        if "operations" in obj and obj["operations"] is None:
            problems.append("info.json operations is null -- omit the key or use [] instead")
        elif "operations" not in obj:
            problems.append("info.json has no 'operations' key -- the importer rejects that")
        if problems:
            return None, problems
        try:
            return cls.model_validate(obj), []
        except ValidationError as err:
            for e in err.errors():
                msg = str(e.get("msg", ""))
                if msg.startswith("Value error, "):
                    # Aggregated operation rules arrive as one multi-line error.
                    problems.extend(msg[len("Value error, ") :].split("\n"))
                else:
                    loc = ".".join(str(p) for p in e.get("loc", ()))
                    problems.append(f"info.json field {loc!r} is not the expected type -- the importer rejects that")
            return None, problems
