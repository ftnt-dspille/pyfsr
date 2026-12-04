"""Typed ``info.json`` for a connector source folder (or bundle).

FortiSOAR's connector manifest is not published as a schema: the importer
validates it idiosyncratically and reports every rejection as the catch-all
"Connector with same name is already active." (the pipeline's own formatting
of the validation error crashes first), so the rules below were established
empirically -- a 54-mutation install sweep plus a boundary sweep, one mutated
connector at a time against a live 8.0.1 appliance, on top of an earlier
probe matrix on 8.0.0 -- rather than by reading documentation.

The typing policy follows the importer, not JSON-schema aesthetics: a field
is strict exactly where the importer proved strict (``name`` rejects a
non-string and a bad shape; ``operations`` must be a list; ``configuration``
must be a dict; ``version`` must be three numeric parts) and ``Any`` where
the importer proved loose (it happily installs ``"label": 42`` and
``"parameters": {"a": 1}``). A stricter field would block builds the box
accepts; a looser strict field would wave through a catch-all rejection.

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

#: The importer's annotation model rejects an operation annotation that is not
#: a word of letters, digits and underscores: 'Fetch a random dad joke'
#: (spaces), 'get-dad-joke' (hyphen) and 'get_däd_joke' (non-ASCII) are each
#: rejected with the catch-all "same name" error, while 'get_dad_joke' and a
#: leading digit ('1_dad') install. Every non-empty annotation in a corpus of
#: 10000+ shipped connector info.json files matches.
ANNOTATION_RE = re.compile(r"^[A-Za-z0-9_]+$")

#: Annotation length is capped at exactly 100: 100 characters install, 101 do
#: not -- and the longest annotation in the corpus is exactly 100.
ANNOTATION_MAX = 100

#: The connector name rejects spaces ('pyfsr sweep') and dots ('pyfsr.sweep')
#: while capitals ('Pyfsr_Sweep'), hyphens ('pyfsr-sweep') and underscores
#: install; the corpus uses only letters, digits, underscores and hyphens.
NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")

#: Name length is capped at exactly 100: 100 characters install, 101 do not.
NAME_MAX = 100

#: Label length: 200 characters install, 220 do not (the exact cap is between;
#: the corpus max is 49). The importer accepts a non-string label (42 installs).
LABEL_MAX = 200

#: Operation title length: 100 characters install, 200 do not (corpus max 68).
#: The importer accepts a non-string title.
TITLE_MAX = 100

#: Operation description length: 1001 characters installed on the 8.0.1 sweep
#: box while 1024 was rejected, and an earlier probe box rejected anything over
#: 1000 -- the cap is version-drifty, so block at the conservative round 1000
#: (corpus max: 980).
DESCRIPTION_MAX = 1000

_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")

#: Keys the importer requires to be present and non-empty.
INFO_REQUIRED_KEYS: tuple[str, ...] = ("name", "version", "label")


class ConnectorOperation(ApiResult):
    """One entry of ``info.json``'s ``operations`` list.

    Loosely typed on purpose, matching probe evidence: the importer installs
    ``"title": 42`` and ``"parameters": {"a": 1}`` without complaint. The
    importer's per-operation rules (title presence and length, annotation
    token and length, the description cap) live on :class:`ConnectorInfo`.
    """

    operation: str | None = None
    title: Any = None
    annotation: str | None = None
    description: Any = None
    category: Any = None
    enabled: Any = None
    parameters: Any = None
    output_schema: Any = None
    # Generic-dispatch connectors (FortiEDR v2, MS Graph Mail, MISP, ...) carry
    # sentinel markers the importer accepts: "handler_method": false and
    # "parameters": "list" (corpus-proven). Typing these strictly would refuse
    # installing real shipped connectors.
    handler_method: Any = None
    endpoint: Any = None


class ConnectorInfo(ApiResult):
    """The typed ``info.json`` of a connector, with the importer's rules attached.

    Parse with :meth:`parse`, which returns the model plus the list of importer
    problems in the house wording (the same strings
    :func:`~pyfsr.api.connectors.validate_connector_source` has always reported).
    """

    name: str | None = None
    version: str | None = None
    label: Any = None
    description: Any = None
    publisher: Any = None
    category: Any = None
    cs_compatible: Any = None
    ingestion_supported: Any = None
    # The importer accepts tags as a string or a list (probe-proven), so the
    # source manifest types it loosely; installed-connector models coerce.
    tags: Any = None
    configuration: dict[str, Any] | None = None
    operations: list[ConnectorOperation] = Field(default_factory=list)
    icon_small_name: Any = None
    icon_large_name: Any = None

    @field_validator("version", mode="before")
    @classmethod
    def _version_is_semver(cls, v: Any) -> Any:
        # Before-type-coercion on purpose: version=1 must produce the house
        # message, not a pydantic int->str coercion error. The regex is
        # anchored at both ends: '1.0.0-beta' is rejected by the importer
        # even though it starts with three numeric parts.
        if v and not _SEMVER_RE.match(str(v)):
            raise ValueError(
                f"info.json version is {v!r} -- the importer requires exactly "
                "three numeric parts, e.g. '1.0.0'. '1.0', 'banana', the integer "
                "1 and '1.0.0-beta' are all rejected; leading zeros ('01.02.03') "
                "are accepted."
            )
        return v

    @field_validator("name", mode="after")
    @classmethod
    def _name_shape(cls, v: Any) -> Any:
        # A non-string name is a pydantic type error (the importer rejects
        # 42 as a name); these rules cover the string shapes.
        if isinstance(v, str) and v:
            if not NAME_RE.match(v):
                raise ValueError(
                    f"info.json name is {v!r} -- the importer rejects spaces and "
                    "punctuation in the name ('pyfsr sweep' and 'pyfsr.sweep' are "
                    "rejected with the meaningless 'Connector with same name is "
                    "already active.'); letters, digits, underscores and hyphens "
                    "install, capitals included -- live-established on 8.0.1"
                )
            if len(v) > NAME_MAX:
                raise ValueError(
                    f"info.json name is {len(v)} characters -- the importer rejects "
                    f"a name over {NAME_MAX} (100 characters install, 101 do not) "
                    "with the meaningless 'Connector with same name is already "
                    "active.' -- live-established on 8.0.1"
                )
        return v

    @field_validator("label", mode="after")
    @classmethod
    def _label_length(cls, v: Any) -> Any:
        if isinstance(v, str) and len(v) > LABEL_MAX:
            raise ValueError(
                f"info.json label is {len(v)} characters -- the importer rejects a "
                f"label over about {LABEL_MAX} (200 characters install, 220 do not) "
                "with the meaningless 'Connector with same name is already active.' "
                "-- live-established on 8.0.1"
            )
        return v

    @model_validator(mode="after")
    def _importer_rules(self) -> ConnectorInfo:
        problems: list[str] = []
        cs = self.cs_compatible
        if cs is not None and cs != "" and not isinstance(cs, bool):
            if not (isinstance(cs, str) and cs.lower() in ("true", "false")):
                # Accepted: booleans, and the words 'true'/'false' in any case
                # (probe-proven). Rejected: version strings ('8.0.0'), integers
                # and lists -- each with the catch-all error.
                problems.append(
                    f"info.json cs_compatible is {cs!r} -- the importer rejects anything "
                    "but a boolean or the word 'true'/'false' there (a version string, an "
                    "integer and a list are all rejected with the meaningless 'Connector "
                    "with same name is already active.'); use true/false or omit the key -- "
                    "live-established on 8.0.1"
                )
        seen: set[str] = set()
        for index, op in enumerate(self.operations):
            op_name = op.operation
            if not op_name:
                problems.append(f"operations[{index}] has no 'operation' key")
                continue
            if not op.title:
                problems.append(f"operations[{index}] ({op_name}) has no 'title' -- the importer rejects that")
            if isinstance(op.title, str) and len(op.title) > TITLE_MAX:
                problems.append(
                    f"operations[{index}] ({op_name}) title is {len(op.title)} characters -- "
                    f"the importer rejects a title over about {TITLE_MAX} (100 characters "
                    "install, 200 do not), surfacing only as the meaningless 'Connector "
                    "with same name is already active.' -- live-established on 8.0.1"
                )
            annotation = op.annotation
            if isinstance(annotation, str) and annotation.strip():
                if not ANNOTATION_RE.match(annotation):
                    problems.append(
                        f"operations[{index}] ({op_name}) annotation is {annotation!r} -- the importer "
                        "requires a word of letters, digits and underscores (no spaces, hyphens "
                        "or non-ASCII; a leading digit is fine), e.g. 'get_dad_joke'. Anything "
                        "else is rejected with the meaningless 'Connector with same name is "
                        "already active.' -- live-established on 8.0.1. An empty annotation is "
                        "treated as absent and is fine."
                    )
                elif len(annotation) > ANNOTATION_MAX:
                    problems.append(
                        f"operations[{index}] ({op_name}) annotation is {len(annotation)} characters -- "
                        f"the importer caps an annotation at exactly {ANNOTATION_MAX} (100 installs, "
                        "101 does not; the longest annotation in the shipped corpus is 100) -- "
                        "live-established on 8.0.1"
                    )
            desc = op.description
            if isinstance(desc, str) and len(desc) > DESCRIPTION_MAX:
                problems.append(
                    f"operations[{index}] ({op_name}) description is {len(desc)} characters -- "
                    "the importer rejects an over-long description (1001 characters installed "
                    "on the 8.0.1 sweep box while 1024 did not; an earlier probe box rejected "
                    "anything over 1000 -- the cap is version-drifty, so this blocks at the "
                    "conservative 1000). The rejection surfaces only as the meaningless "
                    "'Connector with same name is already active.' -- live-established on 8.0.1"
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
                    # Aggregated rules arrive as one multi-line error.
                    problems.extend(msg[len("Value error, ") :].split("\n"))
                else:
                    loc = ".".join(str(p) for p in e.get("loc", ()))
                    problems.append(f"info.json field {loc!r} is not the expected type -- the importer rejects that")
            return None, problems
