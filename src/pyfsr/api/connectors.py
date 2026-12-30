"""Connector discovery, health, and operation execution.

Wraps FortiSOAR's ``/api/integration`` surface so callers don't hand-build
execute payloads or hunt for a connector's configured version / config UUID.
Covers discovery, healthcheck, operation execution, and writing a connector's
*configuration* (its credentials) -- see :meth:`ConnectorsAPI.create_configuration`.

Accessed as ``client.connectors``.

Example:
    >>> client = demo_client()
    >>> conn = client.connectors
    >>> [c.name for c in conn.list_configured()[:3]]   # installed + configured
    ['smtp', 'code-snippet', 'mitre-attack']
    >>> conn.resolve_version("mitre-attack")            # the configured version
    '2.0.2'
    >>> conn.healthcheck("mitre-attack").status         # "Available" is green
    'Available'

    Writes (install, create_configuration, execute) need a live appliance; see
    the connectors guide for those::

        conn.install("fortinet-fortisiem", "6.1.0", wait=True)
        conn.create_configuration("fortinet-fortisiem", {...}, name="prod")
        conn.execute("virustotal", "get_reputation_ip", params={"ip": "8.8.8.8"})

.. note::
    Setting up **data ingestion** (the *Configure Data Ingestion* wizard) is
    automated by :meth:`ConnectorsAPI.data_ingest_wizard`, which reproduces what
    the UI writes: a per-configuration playbook collection, the connector's
    sample ingestion playbooks cloned and rewritten into it, the periodic task
    that fires the ``ingest`` playbook, and the ``data-import`` metadata record
    that ties them together.

.. warning::
    The direct ``/api/integration/execute/`` call is **synchronous only for
    connectors that run on the FortiSOAR appliance itself**. For a configuration
    bound to a remote *agent* that call is fire-and-forget: it returns at once
    with an in-progress status and an empty ``data``, and on 8.0.1 agents it can
    fail with "missing integrations verification key" (it sends an empty
    ``secret_key``). :meth:`ConnectorsAPI.execute` therefore runs an
    agent-bound operation through a temporary one-step playbook -- playbook runs
    carry the key -- waits for the run, returns the step's result, and deletes
    the playbook and its collection. Pass ``agent=`` (a name or agentId), or a
    configuration that lives on an agent; hub configurations keep the direct call.
"""

from __future__ import annotations

import difflib
import io
import json
import mimetypes
import os
import re
import shutil
import tarfile
import tempfile
import time
import uuid
import warnings
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..auth.base import BaseAuth
from ..auth.guards import requires_jwt
from ..exceptions import (
    APIError,
    ConfigurationExistsError,
    ConfigValidationError,
    ConnectorConfigNotFoundError,
    ResourceNotFoundError,
)
from ..exceptions import PermissionError as FSRPermissionError
from ..models._connector_info import ConnectorInfo
from ..models._integration import (
    ConfigSchemaField,
    ConfigurationLocation,
    ConfigValidationResult,
    ConnectorConfig,
    ConnectorConfigSummary,
    ConnectorDefinition,
    DependencyInstallResult,
    DependencyStatus,
    DevFileContent,
    DevFileWriteResult,
    DevWorkspace,
    EnsureVersionResult,
    ExecuteResult,
    HealthcheckReport,
    HealthcheckResult,
    IngestionMetadata,
    IngestionPlaybooks,
    IngestionSetupResult,
    IngestionStatus,
    IngestionTeardownResult,
    InstalledConnector,
    InstallJobStatus,
    IntegrationListEnvelope,
    Operation,
    OperationParam,
    OutputSchemaResult,
    RepublishResult,
)
from ..models._playbooks import TriggerResponse
from ..models._schedules import ScheduledTask
from ..models._system import Workflow
from ..pagination import extract_members
from ._solutionpacks import upload_solutionpack
from .base import BaseAPI

if TYPE_CHECKING:
    from .agent_host import AgentHost


def _agent_exec_yaml(
    name: str,
    step: str,
    connector: str,
    operation: str,
    config_uuid: str,
    params: dict[str, Any],
) -> str:
    """YAML for the temporary playbook :meth:`ConnectorsAPI._execute_on_agent` imports.

    ``collection:`` in wrap mode gives the playbook a collection of its own, so
    the import never touches the shared studio bucket. JSON scalars are valid
    YAML, so every value is quoted with :func:`json.dumps` (no YAML escaping to
    get wrong). A playbook without a trigger step gets a manual Start.
    """

    def q(value: Any) -> str:
        return json.dumps(value)

    return (
        f"collection: {q(name)}\n"
        "playbooks:\n"
        f"  - name: {q(name)}\n"
        "    steps:\n"
        "      - name: Start\n"
        "        type: start\n"
        f"        next: {q(step)}\n"
        f"      - name: {q(step)}\n"
        "        type: connector\n"
        f"        connector: {q(connector)}\n"
        f"        operation: {q(operation)}\n"
        f"        config: {q(config_uuid)}\n"
        f"        params: {q(params)}\n"
        "        next: End\n"
        "      - name: End\n"
        "        type: end\n"
    )


def _resolve_config_kwarg(
    config: str | None,
    config_id: str | None,
    config_name: str | None,
) -> str | None:
    """Resolve the configuration argument for :meth:`ConnectorsAPI.execute` /
    :meth:`ConnectorsAPI.healthcheck`.

    ``config=`` is canonical -- it accepts either a configuration **UUID** or a
    display **name**; the FortiSOAR server resolves both in the wire ``config``
    field (live-verified on 8.0.0: a name and a UUID both select the right
    configuration). ``config_id=`` and ``config_name=`` are deprecated aliases
    that funnel into ``config=`` with a warning. Passing more than one raises.
    """
    given = [
        (k, v)
        for k, v in (
            ("config", config),
            ("config_id", config_id),
            ("config_name", config_name),
        )
        if v is not None
    ]
    if len(given) > 1:
        names = ", ".join(k for k, _ in given)
        raise ValueError(
            "Pass a configuration UUID or name as config= -- not together with "
            f"config_id= or config_name= (those are deprecated aliases). Got: {names}"
        )
    for label, value in given:
        if not isinstance(value, str):
            raise TypeError(
                f"{label!r} on execute/healthcheck takes a configuration UUID or name "
                f"(str), got {type(value).__name__} -- the field-map 'config=' on "
                "create_configuration/upsert_configuration is a dict; use config= "
                "for the UUID or name here."
            )
    if config_id is not None:
        warnings.warn(
            "The 'config_id' keyword is deprecated; use config= (it accepts a "
            "UUID or a name -- the server resolves both).",
            DeprecationWarning,
            stacklevel=3,  # 3: caller -> public method -> here
        )
        return config_id
    if config_name is not None:
        warnings.warn(
            "The 'config_name' keyword is deprecated; use config= (it accepts a "
            "UUID or a name -- the server resolves both).",
            DeprecationWarning,
            stacklevel=3,
        )
        return config_name
    return config


#: Directory names never shipped to the appliance -- virtualenvs, test suites,
#: caches, VCS / IDE metadata, and build artifacts that bloat the tgz (a .venv
#: alone can add hundreds of MB) and have no place in a running connector.
_PACK_EXCLUDE_DIRS: frozenset[str] = frozenset(
    {
        "__pycache__",
        ".venv",
        "venv",
        ".env",
        "env",
        "tests",
        "test",
        ".pytest_cache",
        ".tox",
        ".mypy_cache",
        ".ruff_cache",
        ".cache",
        ".nox",
        ".hypothesis",
        "htmlcov",
        ".git",
        ".hg",
        ".svn",
        ".idea",
        ".vscode",
        "node_modules",
        "dist",
        "build",
        ".eggs",
        ".DS_Store",
        ".docubot",
    }
)

#: File names / suffixes never shipped -- OS metadata, bytecode, editor swap,
#: VCS config. Suffixes are matched on the file's own name.
_PACK_EXCLUDE_SUFFIXES: tuple[str, ...] = (".pyc", ".pyo", ".DS_Store", ".swp", ".swo", ".egg-info")

#: Exact file names never shipped (dotfile / VCS metadata that has no place
#: in a running connector).
_PACK_EXCLUDE_FILES: frozenset[str] = frozenset(
    {
        ".DS_Store",
        ".gitignore",
        ".gitattributes",
        ".gitmodules",
        ".editorconfig",
        ".python-version",
        ".flake8",
        ".env",
        ".coverage",
    }
)

#: File-name prefixes never shipped: ``.env.<host>`` files hold credentials, and ``coverage`` writes
#: ``.coverage.<host>.<pid>`` files in parallel mode.
_PACK_EXCLUDE_FILE_PREFIXES: tuple[str, ...] = (".env.", ".coverage.")


#: Top-level folders of a connector source that are dev-only and never shipped.
#: Matched only against the first path segment under the connector root, so a
#: nested package named ``tools`` is still bundled. Mirrors the ConnectorsV2
#: ``package.sh`` exclusions. ``reference/`` matters most: it holds stock
#: connector copies (``reference/stock-*/info.json``), and bundling those makes
#: the importer reject the install with "Connector with same name is already active."
_PACK_EXCLUDE_ROOT_DIRS: frozenset[str] = frozenset({"reference", "scripts", "tools", "fixtures", "mocks", "scratch"})

#: Top-level files never shipped (docs and release notes). ``requirements.txt``
#: is deliberately kept: pyfsr's connector layout requires it.
_PACK_EXCLUDE_ROOT_FILES: frozenset[str] = frozenset({"README.md", "release_notes.md"})

#: Playbook *sources* under the top-level ``playbooks/`` folder. The compiled
#: ``.json`` next to them is what the appliance imports, so only these suffixes go.
_PACK_EXCLUDE_PLAYBOOK_SUFFIXES: tuple[str, ...] = (".yaml", ".py")

#: info.json keys the importer genuinely requires, established by probing a
#: live 8.0.0 appliance one mutation at a time (see
#: ``fortisoar/connectors/probe_info_json.py`` in the Miscellaneous repo).
#: Dropping or emptying any of these is rejected. Notably *not* required:
#: description, publisher, cs_approved, cs_compatible, category,
#: icon_small_name, icon_large_name, ingestion_supported, tags.
#: The manifest rules themselves (required keys, semver version, per-operation
#: annotation tokens, the 1000-character description cap) are enforced through
#: :class:`~pyfsr.models.ConnectorInfo` and imported from there.


@dataclass(frozen=True)
class DefaultFlag:
    """One configuration flagged default: the installed version it belongs to and its identity."""

    connector: str
    version: str
    config_id: str
    name: str | None = None


@dataclass(frozen=True)
class DefaultConflict:
    """A connector with two or more configurations flagged default (``INTEGRATION-13``).

    ``flags`` lists every default-flagged configuration of the connector across
    its installed versions. ``versions`` and ``config_ids`` are the same data
    unzipped, for quick reads.
    """

    connector: str
    flags: tuple[DefaultFlag, ...]

    @property
    def versions(self) -> tuple[str, ...]:
        return tuple(f.version for f in self.flags)

    @property
    def config_ids(self) -> tuple[str, ...]:
        return tuple(f.config_id for f in self.flags)


@dataclass(frozen=True)
class DefaultConflictPlan:
    """What :meth:`ConnectorsAPI.resolve_default_conflict` will do (or did, when ``applied``).

    ``keep`` stays the default; ``set_keep`` is True when it is not one yet and
    must be promoted; ``clear`` are the other default-flagged configurations to unset.
    """

    connector: str
    keep: DefaultFlag
    set_keep: bool
    clear: tuple[DefaultFlag, ...]
    applied: bool = False


class ConnectorPackageError(ValueError):
    """A connector source folder will not import, and we can tell before upload.

    FortiSOAR's importer wraps every failure in one catch-all message --
    *"Connector with same name is already active."* -- regardless of the real
    cause. That message is emitted even when no connector of that name exists,
    so it cannot be acted on. These checks exist to name the actual problem
    locally instead.
    """


def validate_connector_source(source_dir: str, *, strict: bool = True, blocking_only: bool = False) -> list[str]:
    """Check a connector source folder against what the importer requires.

    Returns the list of problems found, worst first. With ``strict`` (the
    default) any problem raises :class:`ConnectorPackageError` instead, since
    uploading a package with any of these produces a server-side error that
    identifies none of them.

    The blocking rules were established empirically, by installing one
    mutation at a time against a live 8.0.0 appliance rather than by reading
    documentation. Blocking:

    * the folder is named **exactly** ``info.json``'s ``name``. The
      ``<name>_<version>`` form (``aws_3_1_2``) is the appliance's *installed*
      layout, not the package layout, and packing it that way fails.
    * ``info.json`` parses and has a non-empty ``name``, ``version``, ``label``.
    * ``version`` has three numeric parts -- ``1.0``, ``banana`` and ``1`` are
      each rejected.
    * ``operations`` is present and not ``null`` (an empty list is fine).
    * ``configuration`` is not ``null`` (absent or ``{}`` is fine).
    * every ``operations`` entry has an ``operation`` and a ``title``, and no
      two share an ``operation``.
    * every operation ``description`` is at most 1000 characters -- the
      importer's serializer caps the field at 1000 and rejects the whole
      import over it (live-established on 8.0.1). Parameter-level strings
      (tooltips, descriptions) are NOT capped on this path; stock
      connectors ship ~3000-character ones.
    * every operation ``annotation``, when present and non-empty, is a name
      token (``get_dad_joke``): letters, digits, underscores, no spaces.
      A prose annotation ('Fetch a random dad joke') is rejected by the
      importer's annotation model with only the catch-all "same name"
      error (live-established on 8.0.1). Capitals are fine -- shipped
      connectors carry ``create_SIR``. An empty annotation is treated as
      absent and is fine.

    Advisory -- accepted by the importer but wrong or dangerous anyway:
    a declared operation with no implementation in ``operations.py`` (installs
    cleanly, fails at runtime), a missing ``__init__.py``, ``connector.py`` or
    ``operations.py``, an icon named but not shipped, ``cs_approved`` left
    ``true``, and a ``name`` with uppercase or spaces.

    Not required by the importer at all, despite appearances: ``description``,
    ``publisher``, ``cs_compatible``, ``category``, ``ingestion_supported``,
    ``tags``, and per-operation ``description`` / ``category`` / ``enabled`` /
    ``parameters`` / ``output_schema``. (Per-operation ``annotation`` is
    optional too, but when present it must be a name token -- see the blocking
    rules.)

    Problems are either *blocking* -- the import is guaranteed to fail, and
    the server will not tell you why -- or advisory. ``blocking_only`` reports
    just the former, which is what :func:`pack_connector` enforces so that a
    rough working folder still packs.

    Args:
        source_dir: the connector folder (the one holding ``info.json``).
        strict: raise instead of returning the list.
        blocking_only: report only problems that guarantee an import failure.

    Returns:
        Problem descriptions; empty when the folder looks importable.

    Raises:
        ConnectorPackageError: with ``strict``, when anything is wrong.
        FileNotFoundError: if ``source_dir`` is not a directory.
    """
    src = Path(source_dir).resolve()
    if not src.is_dir():
        raise FileNotFoundError(f"connector source folder not found: {src}")

    problems: list[str] = []
    advisories: list[str] = []
    info_path = src / "info.json"
    if not info_path.exists():
        problems.append(f"{src} has no info.json -- not a connector source folder")
        if strict:
            raise ConnectorPackageError(problems[0])
        return problems

    try:
        info = json.loads(info_path.read_text())
    except ValueError as err:
        problems.append(f"info.json is not valid JSON: {err}")
        if strict:
            raise ConnectorPackageError(problems[0]) from err
        return problems

    # The manifest rules were probed by installing one mutation at a time
    # against a live 8.0.0 appliance; they are enforced through the typed
    # :class:`~pyfsr.models.ConnectorInfo` so every parser of info.json shares
    # one definition instead of re-deriving them from raw dicts.
    parsed, parse_problems = ConnectorInfo.parse(info)
    problems.extend(parse_problems)

    # A checkout folder may carry any name (connector-<name>, a worktree); pack_connector names the archive's
    # top-level folder after info.json's name, which is what the platform matches on.
    name = info.get("name")

    for required in ("connector.py", "operations.py"):
        if not (src / required).exists():
            advisories.append(f"missing {required}")

    if not (src / "__init__.py").exists():
        advisories.append("missing __init__.py -- the connector will not import as a package")

    for key in ("icon_small_name", "icon_large_name"):
        icon = info.get(key)
        if icon and not (src / "images" / icon).exists():
            advisories.append(f"info.json {key} is {icon!r} but images/{icon} is not in the package")

    operations_py = ""
    if (src / "operations.py").exists():
        operations_py = (src / "operations.py").read_text()

    for operation in parsed.operations if parsed is not None else []:
        op_name = operation.operation or ""
        # The importer does NOT check that the code implements the operation:
        # a name with no implementation installs cleanly and fails at runtime.
        if operations_py and op_name and op_name not in operations_py:
            advisories.append(
                f"operation {op_name!r} is declared in info.json but does not appear "
                "in operations.py -- the importer accepts this and it fails only when run"
            )

    if info.get("cs_approved"):
        advisories.append(
            "cs_approved is true -- a locally built package should set it false. "
            "The importer accepts it either way, but it claims a certification the "
            "bundle does not carry, and the appliance still needs its custom-connector "
            "gate on (system_settings.set_development_mode(connectors=True))"
        )

    if isinstance(name, str) and name and name != name.lower():
        advisories.append(
            f"name {name!r} has uppercase -- the importer accepts capitals "
            "(probe-proven: 'Pyfsr_Sweep' installs; spaces, dots and over-long "
            "names are what it rejects, and those block above), but every "
            "shipped connector uses lowercase; prefer lowercase-with-dashes"
        )

    found = problems if blocking_only else problems + advisories
    if found and strict:
        raise ConnectorPackageError(f"{src} will not import:\n  - " + "\n  - ".join(found))
    return found


def _info_name(src: Path) -> str | None:
    try:
        name = json.loads((src / "info.json").read_text(encoding="utf-8")).get("name")
    except (OSError, ValueError):
        return None
    return name if isinstance(name, str) and name else None


def pack_connector(source_dir: str, output: str | None = None, *, validate: bool = True) -> str:
    """Bundle a connector source folder into a SOAR-importable ``.tgz``.

    FortiSOAR expects a connector archive to contain exactly **one top-level
    directory** (named for the connector) holding ``info.json``, ``connector.py``,
    ``operations.py``, etc. -- e.g. ``flatten-json/info.json``. This packs
    ``source_dir`` as that top-level directory, preserving its own name.

    Non-deployment artifacts are excluded so the bundle stays small and clean:

    * **Virtualenvs** -- ``.venv``, ``venv``, ``.env``, ``env``
    * **Test suites** -- ``tests``, ``test``, ``.pytest_cache``, ``.tox``
    * **Caches** -- ``__pycache__``, ``.mypy_cache``, ``.ruff_cache``
    * **VCS / IDE** -- ``.git``, ``.hg``, ``.svn``, ``.idea``, ``.vscode``
    * **Build output** -- ``dist``, ``build``, ``.eggs``, ``node_modules``
    * **OS / editor cruft** -- ``.DS_Store``, ``*.pyc``, ``*.pyo``, ``*.swp``
    * **Dev-only top-level folders** -- ``reference``, ``scripts``, ``tools``,
      ``fixtures``, ``mocks`` (matched at the connector root only)
    * **Docs / release notes** -- top-level ``README.md``, ``release_notes.md``
    * **Playbook sources** -- ``playbooks/*.yaml`` and ``playbooks/*.py``

    Args:
        source_dir: path to the connector folder (the one containing ``info.json``).
        output: destination ``.tgz`` path. Defaults to ``<source_dir>.tgz``
            alongside the folder.
        validate: run :func:`validate_connector_source` first and refuse to
            build a package the importer will reject. Pass ``False`` only to
            reproduce a known-bad bundle deliberately.

    Returns:
        The path to the written ``.tgz``.

    Raises:
        FileNotFoundError: if ``source_dir`` doesn't exist.
        ValueError: if ``source_dir`` has no ``info.json`` (not a connector).
        ConnectorPackageError: with ``validate``, when the folder would fail to
            import -- the importer's own error names no cause, so this catches
            it locally instead.
    """
    src = Path(source_dir).resolve()
    if not src.is_dir():
        raise FileNotFoundError(f"connector source folder not found: {src}")
    if not (src / "info.json").exists():
        raise ValueError(f"{src} has no info.json -- not a connector source folder")
    if validate:
        validate_connector_source(str(src), strict=True, blocking_only=True)
    out = Path(output) if output else src.with_suffix(".tgz")

    def _filter(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
        parts = Path(info.name).parts
        # Exclude any path component in the blocklist (e.g. .venv/lib/...).
        if any(p in _PACK_EXCLUDE_DIRS for p in parts):
            return None
        name = parts[-1]
        if name in _PACK_EXCLUDE_FILES or name.startswith(_PACK_EXCLUDE_FILE_PREFIXES):
            return None
        if name.endswith(_PACK_EXCLUDE_SUFFIXES):
            return None
        # Root-relative checks: parts[0] is the connector folder itself.
        rel = parts[1:]
        if rel:
            if rel[0] in _PACK_EXCLUDE_ROOT_DIRS:
                return None
            if len(rel) == 1 and rel[0] in _PACK_EXCLUDE_ROOT_FILES:
                return None
            if rel[0] == "playbooks" and len(rel) == 2 and rel[1].endswith(_PACK_EXCLUDE_PLAYBOOK_SUFFIXES):
                return None
        return info

    with tarfile.open(out, "w:gz") as tar:
        # One top-level dir, named after info.json's name (the platform matches on it), whatever the checkout is called.
        tar.add(src, arcname=_info_name(src) or src.name, filter=_filter)
    return str(out)


#: Import-job statuses that mean a Content-Hub install has stopped running.
_INSTALL_TERMINAL = frozenset({"import complete", "completed", "failed", "error"})

#: Fields worth fetching when polling an install/import job's progress.
_INSTALL_FIELDS = "errorMessage,status,progressPercent,file,currentlyImporting,options"


def _field_label(field: dict[str, Any]) -> str:
    """Human label for a config field -- its ``title``, falling back to ``name``."""
    return field.get("title") or field.get("name") or "?"


def _option_values(field: dict[str, Any]) -> list[Any]:
    """The accepted values of a ``select`` field. Options are usually plain
    strings, but tolerate ``{"value"/"title": ...}`` dict forms too."""
    out: list[Any] = []
    for opt in field.get("options") or []:
        if isinstance(opt, dict):
            out.append(opt.get("value", opt.get("title")))
        else:
            out.append(opt)
    return out


def _value_fits_type(ftype: str, value: Any) -> bool:
    """Best-effort type check for a *present* config value. Lenient on purpose --
    FortiSOAR stores most values as strings -- flagging only clearly-wrong ones.
    Emptiness is handled separately by the required check."""
    if ftype == "integer":
        if isinstance(value, bool):
            return False
        if isinstance(value, int):
            return True
        return isinstance(value, str) and value.strip().lstrip("+-").isdigit()
    if ftype == "checkbox":
        return isinstance(value, bool) or (
            isinstance(value, str) and value.strip().lower() in {"true", "false", "1", "0", "yes", "no"}
        )
    if ftype == "json":
        if isinstance(value, (dict, list)):
            return True
        if isinstance(value, str):
            try:
                json.loads(value)
                return True
            except (ValueError, TypeError):
                return False
        return False
    # text / password / select(no options) / email / etc. -- no value constraint here.
    return True


def _onchange_key(value: Any) -> str | None:
    """Coerce a config value to its ``onchange`` map key. Checkbox values are
    keyed as the strings ``"true"`` / ``"false"``; everything else by ``str``."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _type_default(ftype: str | None) -> Any:
    """A type-appropriate empty default for a field with no declared ``value``."""
    if ftype == "checkbox":
        return False
    if ftype == "integer":
        return 0
    if ftype == "json":
        return {}
    return ""


def _missing_message(field: dict[str, Any], condition: dict[str, Any] | None) -> str:
    """Guidance for a missing required field, naming the selection that requires
    it when the field lives in a conditional ``onchange`` branch."""
    msg = f"{_field_label(field)} is required"
    if condition:
        msg += f" when {condition['label']} = {condition['value']!r}"
    return msg


def _format_validation_error(connector: str, check: ConfigValidationResult) -> str:
    """Render a :meth:`ConnectorsAPI.validate_config` result as a multi-line,
    user-facing error for the create/update raise path."""
    lines = [f"{connector!r} configuration is invalid:"]
    for err in check.errors or []:
        if err.code == "unknown_field":
            continue  # non-fatal; don't fail the write on extra keys
        suffix = ""
        if err.valid_options is not None:
            suffix = f" (valid: {', '.join(map(str, err.valid_options))})"
        lines.append(f"  - {err.message}{suffix}")
    lines.append("(see client.connectors.config_schema(name) for the full schema)")
    return "\n".join(lines)


_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-?([0-9a-fA-F]{4}-?){3}[0-9a-fA-F]{12}$")


def _is_remote_action(raw: Any) -> bool:
    """A queued agent action (not a health status): what the healthcheck endpoint
    returns for a configuration bound to a remote agent."""
    return (
        isinstance(raw, dict) and "remote_status" in raw and raw.get("action") == "health-check" and "status" not in raw
    )


def _require_numeric_version(version: Any, where: str) -> None:
    """Refuse a non-numeric connector version (``"latest"``, ``""``) before it is sent:
    the platform stores it verbatim and later imports fail on ``int(version)``."""
    if not (isinstance(version, str) and version and all(p.isdigit() for p in version.split("."))):
        raise ValueError(f"{where}(): connector version must be numeric like '3.7.3', got {version!r}")


def _bump_version(version: str, part: str = "patch") -> str:
    """Increment a ``MAJOR.MINOR.PATCH`` version. Non-semver input gets a numeric
    suffix bumped if present, else ``.1`` appended -- never raises, so a reupload
    can always be made distinct to avoid a ghost connector."""
    m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(.*)", version.strip())
    if m:
        major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if part == "major":
            major, minor, patch = major + 1, 0, 0
        elif part == "minor":
            minor, patch = minor + 1, 0
        else:
            patch += 1
        return f"{major}.{minor}.{patch}"
    tail = re.search(r"(\d+)(\D*)$", version)
    if tail:
        return version[: tail.start(1)] + str(int(tail.group(1)) + 1) + tail.group(2)
    return f"{version}.1"


def _source_version(source_dir: str | Path) -> str:
    """The top-level ``version`` of a connector source folder's info.json."""
    return str(json.loads((Path(source_dir) / "info.json").read_text(encoding="utf-8"))["version"])


def _upload_succeeded(result: Any) -> bool:
    """True when an install reports success: an upload that returned, or a waited install at Import Complete."""
    if isinstance(result, InstallJobStatus):
        return (result.status or "").lower() == "import complete" and not result.errorMessage
    return True


def _write_back_version(source_dir: str | Path, old: str, new: str) -> None:
    """Set the top-level ``version`` in source_dir/info.json from ``old`` to ``new``, changing nothing else.

    The edit is textual (the file keeps its formatting) and is verified: parsed before and after, the two
    documents must differ only in that one value.
    """
    path = Path(source_dir) / "info.json"
    text = path.read_text(encoding="utf-8")
    pattern = re.compile(r'^(\s*"version"\s*:\s*)"' + re.escape(old) + r'"', re.MULTILINE)
    new_text, count = pattern.subn(lambda m: f'{m.group(1)}"{new}"', text, count=1)
    before = json.loads(text)
    if count != 1 or before.get("version") != old:
        warnings.warn(
            f"could not write version {new!r} back to {path}: its top-level version is not {old!r}; "
            "set it by hand so the source matches the box",
            RuntimeWarning,
            stacklevel=3,
        )
        return
    if json.loads(new_text) != dict(before, version=new):  # pragma: no cover - the edit must touch only the version
        raise ConnectorPackageError(f"refusing to write {path}: the edit would change more than the version")
    path.write_text(new_text, encoding="utf-8")


def _tgz_identity(tgz: str | Path) -> tuple[str, str]:
    """(name, version) read from a built bundle's archived info.json."""
    with tarfile.open(tgz, "r:gz") as tar:
        name = tar.getnames()[0].split("/", 1)[0]
        member = tar.extractfile(f"{name}/info.json")
        version = json.loads(member.read())["version"] if member else ""
    return name, version


def _error_text(resp: Any) -> str:
    """The server's own message from an error response (JSON ``message``/``detail``), else a short text excerpt."""
    if resp is None:
        return ""
    try:
        body = resp.json()
    except Exception:  # noqa: BLE001 - an HTML 500 has no JSON body
        body = None
    if isinstance(body, dict):
        for key in ("message", "detail", "error", "hydra:description"):
            if body.get(key):
                return str(body[key])[:300]
    text = (getattr(resp, "text", "") or "").strip()
    if not text or text.startswith("<"):
        return "an HTML error page with no message"
    return " ".join(text.split())[:200]


def _save_config_snapshot(connector: str, snapshot: list[dict[str, Any]]) -> str:
    """Write a configuration backup to a private (0600) JSON file and return its path, for a failed restore."""
    fd, path = tempfile.mkstemp(prefix=f"pyfsr-configs-{connector}-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(snapshot, fh, indent=2, default=str)
    return path


def _precheck_replace_bundle(tgz: str | Path) -> None:
    """Refuse a replace-install whose bundle the importer will reject, before any server call.

    A ``$replace=true`` upload removes the box's active connector record and its
    configurations *before* the importer validates the bundle. A bundle the
    importer rejects (an operation description over 1000 characters, for one)
    therefore leaves the connector gone, and the caller sees only the catch-all
    "Connector with same name is already active." Reproduced on 8.0.1 with a
    throwaway connector under both the default and ``on_existing_version="allow"``.
    The blocking rules of :func:`validate_connector_source` name these problems
    locally, so the replace is refused while the existing connector is untouched.
    """
    try:
        with tarfile.open(tgz, "r:gz") as tar:
            names = tar.getnames()
            top = names[0].split("/", 1)[0] if names else ""
            if not top:
                raise ConnectorPackageError(f"{tgz} is empty; refusing a replace install")
            staging = tempfile.mkdtemp(prefix="pyfsr-precheck-")
            if hasattr(tarfile, "data_filter"):
                tar.extractall(staging, filter="data")
            else:  # pragma: no cover - Python builds without the tarfile filters
                tar.extractall(staging)
    except (tarfile.TarError, OSError, EOFError) as err:
        raise ConnectorPackageError(
            f"{tgz} is not a readable connector bundle ({err}); refusing a replace install "
            "because a replace removes the active connector before the importer reads it"
        ) from err
    source = Path(staging) / top
    try:
        if not source.is_dir():
            raise ConnectorPackageError(f"{tgz} does not unpack to a {top!r} folder; refusing a replace install")
        name = _info_name(source)
        if name and top != name:
            raise ConnectorPackageError(
                f"{tgz}'s top folder is {top!r} but info.json name is {name!r} -- they must match exactly "
                "(pack the folder with pack_connector, which names it after info.json)"
            )
        validate_connector_source(str(source), strict=True, blocking_only=True)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _repin_playbooks(node: Any, name: str, old: str, new: str) -> None:
    """Move every step of a playbooks.json document pinned to ``name`` ``old`` to ``new``, and the collection name."""
    if isinstance(node, dict):
        if node.get("connector") == name and node.get("version") == old:
            node["version"] = new
        if node.get("@type") == "WorkflowCollection" and isinstance(node.get("name"), str):
            node["name"] = re.sub(rf"(- ){re.escape(old)}$", rf"\g<1>{new}", node["name"])
        for value in node.values():
            _repin_playbooks(value, name, old, new)
    elif isinstance(node, list):
        for value in node:
            _repin_playbooks(value, name, old, new)


def _rebundle_with_version(tgz: str | Path, version: str) -> str:
    """Copy of a built bundle with ``info.json``'s version set to ``version``.

    The package's ``playbooks/playbooks.json`` is moved with it: steps pinned to this connector's old version are
    re-pinned, or the playbooks would keep calling a version that is no longer installed.
    Written to a fresh temporary directory; the source bundle is untouched.
    """
    src = Path(tgz)
    out = Path(tempfile.mkdtemp(prefix="pyfsr-bump-")) / src.name
    with tarfile.open(src, "r:gz") as tin, tarfile.open(out, "w:gz") as tout:
        name, old = _tgz_identity(src)
        for member in tin.getmembers():
            data = tin.extractfile(member) if member.isfile() else None
            if data is not None and member.name == f"{name}/info.json":
                info = json.loads(data.read())
                info["version"] = version
                raw = json.dumps(info, indent=2).encode()
                member.size = len(raw)
                tout.addfile(member, io.BytesIO(raw))
            elif data is not None and member.name == f"{name}/playbooks/playbooks.json":
                doc = json.loads(data.read())
                _repin_playbooks(doc, name, old, version)
                raw = json.dumps(doc, indent=2).encode()
                member.size = len(raw)
                tout.addfile(member, io.BytesIO(raw))
            else:
                tout.addfile(member, data)
    return str(out)


# FortiSOAR stores connector secrets as ``AK<7>.0x<8 hex>.<ciphertext>``; the part before the second dot names
# the appliance key that encrypted it. A read returns secrets in this form.
_CIPHERTEXT = re.compile(r"^(AK[A-Za-z0-9]{7}\.0x[0-9a-f]{8})\.")


def _ciphertext_fields(value: Any, path: str = "") -> list[tuple[str, str]]:
    """``(field path, key id)`` for every string in ``value`` that is FortiSOAR ciphertext."""
    found: list[tuple[str, str]] = []
    if isinstance(value, str):
        m = _CIPHERTEXT.match(value)
        if m:
            found.append((path or "<value>", m.group(1)))
    elif isinstance(value, dict):
        for k, v in value.items():
            found.extend(_ciphertext_fields(v, f"{path}.{k}" if path else str(k)))
    elif isinstance(value, list):
        for i, v in enumerate(value):
            found.extend(_ciphertext_fields(v, f"{path}[{i}]"))
    return found


class ConnectorsAPI(BaseAPI):
    """Live connector listing, healthcheck, and operation execution."""

    def __init__(self, client):
        super().__init__(client)
        self._configured: list[InstalledConnector] | None = None

    def clear_cache(self) -> None:
        """Drop the cached configured-connector listing.

        Example::

            client.connectors.clear_cache()  # next lookup re-reads the installed connectors
        """
        self._configured = None

    # ------------------------------------------------------------- install
    @requires_jwt(
        BaseAuth.OPERATION_SOLUTIONPACK_INSTALL,
        "Content Hub install forwards the caller's credential to the integrations service as a "
        "Bearer token; an API key is not a JWT, so the import stalls at Draft and never runs",
    )
    def install(
        self,
        name: str,
        version: str,
        *,
        wait: bool = False,
        interval: float = 3.0,
        timeout: float = 300.0,
    ) -> InstalledConnector | InstallJobStatus:
        """Install a connector from Content Hub by ``name`` + ``version``.

        Posts ``{"name", "version"}`` to ``POST /api/3/solutionpacks/install`` --
        the same call the Content Hub *Install* button makes. The install runs
        asynchronously as an *import job*; the response carries that job's id
        (poll it with :meth:`install_status`). Discover installable
        ``name``/``version`` pairs via
        ``client.content_hub.search_available_connectors(...)``.

        Args:
            name: connector name (e.g. ``"fortinet-fortisiem"``).
            version: the Content Hub version to install (e.g. ``"6.1.0"``).
            wait: block until the import job reaches a terminal status.
            interval: seconds between polls when ``wait`` (default 3).
            timeout: give up waiting after this many seconds (default 300).

        Returns:
            With ``wait=False``, the install response as a typed
            :class:`~pyfsr.models.InstalledConnector` -- the full connector
            record, carrying any import-job id (live-captured shape). With
            ``wait=True``, the final :meth:`install_status` payload as a typed
            :class:`~pyfsr.models.InstallJobStatus` -- check its ``status``
            (``"Import Complete"`` means success). The configured-connector
            cache is dropped on a successful wait.

        Example::

            client.connectors.install("fortinet-fortisiem", "6.1.0", wait=True)
        """
        _require_numeric_version(version, "install")
        resp = self.client.post("/api/3/solutionpacks/install", data={"name": name, "version": version})
        resp = resp if isinstance(resp, dict) else {"result": resp}
        if not wait:
            return InstalledConnector.model_validate(resp)
        job_id = _import_job_id(resp)
        if not job_id:
            return InstalledConnector.model_validate(resp)
        final = self.wait_for_install(job_id, interval=interval, timeout=timeout)
        if str(final.status or "").strip().lower() in _INSTALL_TERMINAL:
            self.clear_cache()
        return final

    def install_from_file(
        self,
        path: str,
        *,
        agent: str | None = None,
        agent_host: AgentHost | Mapping[str, AgentHost] | None = None,
        replace: bool = False,
        wait: bool = False,
        interval: float = 3.0,
        timeout: float = 300.0,
        on_existing_version: str = "bump_patch",
    ) -> InstalledConnector | InstallJobStatus:
        """Install a connector by uploading its ``.tgz`` bundle; whatever the box already has, it does the right thing.

        A first install, a new version, or a version the box already has (installed as the next patch) all go through
        this call, with or without agents, sample playbooks or Data Ingestion; it raises before changing anything
        when it cannot do the job safely. ``agent`` names an automation agent to put the connector on. A connector
        that already has configurations on agents is upgraded on every one of them (the plain replace would break
        them, Mantis 1381266): agents first, then the old version is removed, the playbooks are imported and each
        Data Ingestion is rebuilt with its schedule. By default an agent is moved over the tenant API alone: its
        configurations are removed, the new version is installed on it beside the old one, and the configurations
        are re-created under their old ``config_id`` (the old version's files stay on the agent, because the tenant
        cannot uninstall an uploaded connector from an agent, Mantis 1381267). Pass ``agent_host`` (an
        :class:`~pyfsr.api.agent_host.AgentHost`, or ``{agent name: AgentHost}``) to upgrade an agent in place
        over SSH instead, which also removes the old files. ``replace`` and ``on_existing_version`` apply to the
        no-agent path.

        The multipart-upload form of ``POST /api/3/solutionpacks/install`` (the
        same endpoint :meth:`install` posts a name to). Sends the archive as
        ``file`` with the required ``$type=connector`` query parameter; pass
        ``replace=True`` to re-install over an existing version (``$replace=true``).
        The response carries the full connector record -- including the integer
        ``id`` other calls need.

        Use this for connectors not in Content Hub (a locally built or
        custom ``.tgz``); use :meth:`install` to pull a published one by name.

        Args:
            path: filesystem path to the connector ``.tgz``.
            replace: overwrite an already-installed version of the same name. The
                bundle is checked locally first (the blocking rules of
                :func:`validate_connector_source`) and a problem raises
                :class:`ConnectorPackageError` with the box untouched. The server
                removes the active connector and its configurations before it
                validates an upload, and a rejection it finds (which it reports only
                as "Connector with same name is already active.") is not undone.
                Dump the configurations first when the bundle is not known good.
            wait: block until the import job reaches a terminal status.
            interval: seconds between polls when ``wait`` (default 3).
            timeout: give up waiting after this many seconds (default 300).
            on_existing_version: what to do when the box already has this
                connector at the bundle's version. A connector is never installed
                at the same version: the box holds one version of it, and a
                same-version install leaves the integrations workers running the
                old code. ``"bump_patch"`` (default) installs the bundle with its
                patch version bumped as a replacement of the installed connector
                (the result records ``bumped``). Every configuration of the connector is snapshotted first and,
                once the new version is installed, any the replace dropped are re-created under their original
                ``config_id``. ``"error"`` raises :class:`ConnectorPackageError`.
                ``"allow"`` is an unsafe escape hatch: it installs the same version
                over the old one and the workers keep the old code until a restart.

        Returns:
            With ``wait=False``, the install response as a typed
            :class:`~pyfsr.models.InstalledConnector` -- the connector record,
            carrying any import-job id (and ``bumped`` when
            ``on_existing_version="bump_patch"`` installed a new patch version). With
            ``wait=True``, the final :meth:`install_status` payload as a typed
            :class:`~pyfsr.models.InstallJobStatus`. The configured-connector
            cache is dropped on a successful upload/wait.

        Raises:
            FileNotFoundError: if ``path`` doesn't exist.

        Example:
            >>> import io, tarfile, tempfile
            >>> from pathlib import Path
            >>> client = demo_client_jwt()  # connector install needs JWT auth
            >>> with tempfile.TemporaryDirectory() as tmp:
            ...     tgz = Path(tmp) / "demo-connector.tgz"
            ...     with tarfile.open(tgz, "w:gz") as tar:
            ...         info = tarfile.TarInfo("demo-connector/info.json")
            ...         data = b'{"name": "demo-connector", "version": "1.0.0"}'
            ...         info.size = len(data)
            ...         tar.addfile(info, io.BytesIO(data))
            ...     resp = client.connectors.install_from_file(str(tgz))
            >>> result = (resp["id"], resp["name"], resp["version"])
            >>> result
            (42, 'demo-connector', '1.0.0')
        """
        result, _bumped = self._install_routed(
            path,
            agent=agent,
            agent_host=agent_host,
            replace=replace,
            wait=wait,
            interval=interval,
            timeout=timeout,
            on_existing_version=on_existing_version,
        )
        return result

    def _install_routed(
        self,
        path: str,
        *,
        agent: str | None,
        agent_host: AgentHost | Mapping[str, AgentHost] | None,
        replace: bool,
        wait: bool,
        interval: float,
        timeout: float,
        on_existing_version: str,
    ) -> tuple[Any, str | None]:
        """The one install decision: the agent route when agents are involved, else the plain bundle install."""
        try:
            name, _ = _tgz_identity(path)
        except (tarfile.TarError, KeyError, ValueError, OSError, EOFError):
            name = None  # not a readable bundle: the plain path refuses it before any server call
        snapshot = self._snapshot_configurations(name) if (name and self.resolve_version(name)) else []
        if agent or any(c.get("agent") for c in snapshot):
            return self._install_with_agents(
                path, snapshot, agent=agent, agent_host=agent_host, timeout=timeout, interval=interval
            )
        return self._install_bundle(
            path,
            replace=replace,
            wait=wait,
            interval=interval,
            timeout=timeout,
            on_existing_version=on_existing_version,
        )

    def _install_bundle(
        self,
        path: str,
        *,
        replace: bool,
        wait: bool,
        interval: float,
        timeout: float,
        on_existing_version: str,
    ) -> tuple[Any, str | None]:
        """Upload a bundle, keeping the box's configurations of that connector across a replace.

        A replace removes the active connector record on the box, and the server's behaviour with its
        configurations is not something pyfsr can rely on (a bundle the importer rejects after the removal
        leaves them gone). So every replace first snapshots every configuration of the connector (hub and
        agent-bound, with its ``config_id``, name, default flag, owner teams and field map as read; secret
        fields stay encrypted) and, after the install reaches the target version, re-creates any that are
        missing under the same ``config_id``. A failed install restores onto whatever version is left.
        """
        name = None
        if replace:
            try:
                name, _ = _tgz_identity(path)
            except (tarfile.TarError, KeyError, ValueError, OSError, EOFError):
                name = None  # not a readable bundle: _precheck_replace_bundle refuses it before any server call
        # A connector not installed yet has no configurations to keep: a first install takes no snapshot.
        snapshot = self._snapshot_configurations(name) if (replace and name and self.resolve_version(name)) else []
        on_agents = sorted({str(c["agent"]) for c in snapshot if c.get("agent")})
        if on_agents:
            # A replace that changes the version recreates the connector record on the box, and a configuration
            # bound to an agent keeps pointing at the removed record: every action on it then fails with
            # "Operation matching query does not exist", and recreating the configuration does not repair it (the
            # box gets the agent's operations only from a real install on the agent). Refuse before anything
            # changes. install_from_file / install_from_dir route such a connector through the agent upgrade first.
            raise ConnectorPackageError(
                f"{name} has configurations on agent(s) {', '.join(on_agents)}. Replacing it with a different version "
                "would break them. Use install_from_file / install_from_dir; they move the agents first."
            )
        if not snapshot:
            return self._install_bundle_once(
                path,
                replace=replace,
                wait=wait,
                interval=interval,
                timeout=timeout,
                on_existing_version=on_existing_version,
            )
        try:
            result, bumped = self._install_bundle_once(
                path,
                replace=replace,
                wait=wait,
                interval=interval,
                timeout=timeout,
                on_existing_version=on_existing_version,
            )
        except Exception as err:
            current = self.resolve_version(name)
            if current is None:
                snapshot_path = _save_config_snapshot(name, snapshot)
                raise ConnectorPackageError(
                    f"{name}: the replace install failed and the connector is no longer installed, so its "
                    f"{len(snapshot)} configuration(s) cannot be re-created here. Their backup is at {snapshot_path} "
                    f"(config_id, name, default, agent, teams and field map). Original error: {err}"
                ) from err
            self._restore_missing_configurations(name, current, snapshot, timeout=timeout, interval=interval)
            raise
        target = bumped or _tgz_identity(path)[1]
        self._restore_missing_configurations(name, target, snapshot, timeout=timeout, interval=interval)
        return result, bumped

    def _snapshot_configurations(self, connector: str) -> list[dict[str, Any]]:
        """Every configuration of ``connector`` on the hub and on each agent, as re-creatable records.

        Each record carries ``config_id``, ``name``, ``default``, ``agent`` (the agentId, ``None`` for the hub),
        ``teams`` (owner team uuids, ``[]`` when public) and ``config`` (the field map as the server returns it;
        secrets come back encrypted and re-send unchanged).
        """
        locations = self.configurations_by_location(connector)
        if not locations:
            return []
        wanted = {loc.config_id: loc for loc in locations if loc.config_id}
        out: list[dict[str, Any]] = []
        page = 1
        while True:
            rows = self.list_configurations(page=page, page_size=500)
            for row in rows:
                loc = wanted.get(row.config_id)
                if loc is None:
                    continue
                out.append(
                    {
                        "config_id": row.config_id,
                        "name": loc.name or row.name,
                        "default": bool(loc.default),
                        "agent": loc.agent or None,
                        "teams": list(row.teams or []),
                        "config": dict(row.config or {}),
                    }
                )
            if len(rows) < 500:
                break
            page += 1
        return out

    def _recreate_snapshot_configuration(self, connector: str, version: str, cfg: dict[str, Any]) -> Any:
        """Re-create one snapshot record (:meth:`_snapshot_configurations`) under its original ``config_id``."""
        return self.create_configuration(
            connector,
            cfg["config"],
            name=cfg["name"] or cfg["config_id"],
            version=version,
            default=bool(cfg["default"]),
            config_id=cfg["config_id"],
            agent=cfg["agent"],
            teams=cfg["teams"] or None,
            validate=False,
            autofill=False,
            refuse_unknown=False,
        )

    def _restore_missing_configurations(
        self,
        connector: str,
        version: str | None,
        snapshot: list[dict[str, Any]],
        *,
        timeout: float,
        interval: float,
    ) -> list[str]:
        """Re-create the snapshot's configurations that the box no longer has, under their original ``config_id``.

        Waits until ``connector`` is installed at ``version`` (an install with ``wait=False`` may still be running),
        then re-creates each missing configuration. Configurations still present are left alone. Returns the
        ``config_id`` s re-created; raises :class:`ConnectorPackageError` naming any that could not be restored,
        with the snapshot saved to a file.
        """
        if not version:
            raise ConnectorPackageError(f"{connector}: no installed version to restore configurations onto")
        deadline = time.monotonic() + timeout
        while True:
            self.clear_cache()
            if self.resolve_version(connector) == version:
                break
            if time.monotonic() > deadline:
                snapshot_path = _save_config_snapshot(connector, snapshot)
                raise ConnectorPackageError(
                    f"{connector} {version} did not become the installed version within {timeout:.0f}s; "
                    f"its configurations were not restored. Backup: {snapshot_path}"
                )
            time.sleep(interval)
        present = {loc.config_id for loc in self.configurations_by_location(connector)}
        restored: list[str] = []
        failed: list[str] = []
        for cfg in snapshot:
            if cfg["config_id"] in present:
                continue
            try:
                self._recreate_snapshot_configuration(connector, version, cfg)
                restored.append(cfg["config_id"])
            except Exception as err:  # noqa: BLE001 - collect every failure, then report them together
                failed.append(f"{cfg['name']} ({cfg['config_id']}): {err}")
        self.clear_cache()
        if failed:
            snapshot_path = _save_config_snapshot(connector, snapshot)
            raise ConnectorPackageError(
                f"{connector} {version} installed, but {len(failed)} configuration(s) could not be restored: "
                + "; ".join(failed)
                + f". Backup: {snapshot_path}"
            )
        return restored

    def _install_bundle_once(
        self,
        path: str,
        *,
        replace: bool,
        wait: bool,
        interval: float,
        timeout: float,
        on_existing_version: str,
    ) -> tuple[Any, str | None]:
        """Upload a bundle; returns ``(result, bumped)`` where ``bumped`` is the version this call installed instead.

        ``bumped`` is set only when the bundle's version was already on the box and ``bump_patch`` re-versioned it.
        Such an install is always a replace: the box holds one version of a connector at a time.
        """
        if on_existing_version not in ("bump_patch", "error", "allow"):
            raise ValueError(
                f"on_existing_version must be 'bump_patch', 'error' or 'allow', not {on_existing_version!r}"
            )
        if not Path(path).exists():
            raise FileNotFoundError(path)
        bumped = None
        if on_existing_version != "allow":
            try:
                name, version = _tgz_identity(path)
            except (tarfile.TarError, KeyError, ValueError, OSError, EOFError):
                name = version = None  # not a readable bundle; let the box judge it
            installed = None
            if name and version:
                # Re-read the box: a long-lived client (an MCP server) caches the listing, and a connector uninstalled
                # since (by another process) must not count as installed, or a fresh install ships as a bumped patch.
                self.clear_cache()
                try:
                    installed = self.resolve_version(name)
                except Exception:  # noqa: BLE001 - not installed (or unreadable): a first install
                    installed = None
            if installed and installed == version:
                if on_existing_version == "error":
                    raise ConnectorPackageError(
                        f"{name} {version} is already installed on this box. A connector is never installed at the "
                        f"same version: use on_existing_version='bump_patch' (the default), which installs the next "
                        f"patch as a replacement, or set the version in info.json yourself. 'allow' is unsafe: it "
                        f"leaves the workers running the old code, and republish() is not a release step."
                    )
                bumped = _bump_version(version)
                path = _rebundle_with_version(path, bumped)
                replace = True  # one version on the box: the bumped bundle replaces the installed one
        if replace:
            # Before anything reaches the box: a replace removes the active record first.
            _precheck_replace_bundle(path)
        if BaseAuth.OPERATION_SOLUTIONPACK_INSTALL in getattr(
            getattr(self.client, "auth", None), "unsupported_operations", ()
        ):
            # An API key cannot use the solution-pack installer (its import step forwards the caller's credential as a
            # JWT and stalls at Draft). The UI's Upload Connector route posts the raw archive straight to the
            # integrations service and accepts an API key: it installs in one call and answers with the record.
            resp = self._import_connector_file(path, replace=replace)
            self.clear_cache()
            record = dict(resp) if isinstance(resp, dict) else {"result": resp}
            if bumped:
                record["bumped"] = bumped
            return InstalledConnector.model_validate(record), bumped
        mime_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
        # NOTE: kept on the mimetypes-guessed content-type (unlike widgets, which
        # default to the live-verified "application/gzip") to avoid changing this
        # long-working path's wire behavior without re-verifying live against a
        # real connector bundle -- see upload_solutionpack's docstring.
        resp = upload_solutionpack(self.client, path, type_="connector", replace=replace, content_type=mime_type)
        self.clear_cache()
        if wait and (job_id := _import_job_id(resp)):
            return self.wait_for_install(job_id, interval=interval, timeout=timeout), bumped
        record = dict(resp) if isinstance(resp, dict) else {"result": resp}
        if bumped:
            record["bumped"] = bumped
        return InstalledConnector.model_validate(record), bumped

    def _import_connector_file(self, path: str, *, replace: bool) -> Any:
        """Upload a connector ``.tgz`` the way the UI's Upload Connector button does (works with an API key).

        ``POST /api/integration/import-connector/<file name up to the first dot>/?replace=<bool>`` with the archive as
        the raw body. The install runs inside the call: the answer is the connector record with ``status`` and
        ``install_result``. A failed install raises :class:`ConnectorPackageError` with the server's message.
        """
        stem = Path(path).name.split(".")[0]
        with open(path, "rb") as fh:
            raw = fh.read()
        resp = self.client.request(
            "POST",
            f"/api/integration/import-connector/{stem}/",
            params={"replace": "true" if replace else "false", "format": "json"},
            data=raw,  # type: ignore[arg-type]  # raw body: files={} makes the client send data as-is
            files={},
            headers={"Content-Type": "application/octet-stream"},
        )
        body = resp.json() if resp.content else {}
        status = str((body or {}).get("status") or "") if isinstance(body, dict) else ""
        if isinstance(body, dict) and status and status.lower() not in ("completed", "import complete"):
            msg = ((body.get("install_result") or {}).get("message")) or status
            raise ConnectorPackageError(f"connector upload did not complete: {msg}")
        return body

    def install_from_dir(
        self,
        source_dir: str,
        *,
        agent: str | None = None,
        agent_host: AgentHost | Mapping[str, AgentHost] | None = None,
        replace: bool = True,
        wait: bool = False,
        interval: float = 3.0,
        timeout: float = 300.0,
        on_existing_version: str = "bump_patch",
    ) -> InstalledConnector | InstallJobStatus:
        """Install a connector from its source folder. Whatever the box already has, this does the right thing.

        The one install command: first install, new version, same version again, with or without agents,
        sample playbooks or Data Ingestion. It never leaves a broken state, and when it cannot do the job safely it
        raises before changing anything. A version the box already has is installed as the next patch version and
        the new number is written back to ``source_dir/info.json``.

        ``agent`` names an automation agent (FortiSOC access node) to put the connector on. A connector that
        already has configurations on agents is upgraded on every one of them: the plain replace would break them
        (Mantis 1381266), so the agents are upgraded first, the old version is removed, the playbooks are imported
        and each Data Ingestion is rebuilt with its schedule. Without ``agent_host`` an agent is moved over the
        tenant API alone: its configurations are removed, the new version is installed on it beside the old one (a
        fresh install, not the broken in-place upgrade) and the configurations are re-created under their old
        ``config_id`` s; the old version's files stay on the agent. Pass ``agent_host`` (an
        :class:`~pyfsr.api.agent_host.AgentHost`; with several agents a ``{agent name: AgentHost}`` map) to upgrade
        in place over SSH, which also removes the old files.

        Returns the installed connector record (``wait=False``) or the import job (``wait=True``) when no agent is
        involved; otherwise the installed connector record at its new version. ``replace`` and
        ``on_existing_version`` are for the no-agent path.

        Example::

            client.connectors.install_from_dir("./my-connector", wait=True)  # build-test loop
            client.connectors.install_from_dir("./my-connector", agent="edge-1", agent_host=host)
        """
        source_version = _source_version(source_dir)
        with tempfile.TemporaryDirectory() as tmp:
            tgz = pack_connector(source_dir, output=str(Path(tmp) / "bundle.tgz"))
            result, bumped = self._install_routed(
                tgz,
                agent=agent,
                agent_host=agent_host,
                replace=replace,
                wait=wait,
                interval=interval,
                timeout=timeout,
                on_existing_version=on_existing_version,
            )
        if bumped and _upload_succeeded(result):
            # The box now holds bumped; the source must say so too, or the next push bumps again from the old number.
            _write_back_version(source_dir, source_version, bumped)
        return result

    def install_status(self, job_id: str) -> InstallJobStatus:
        """Fetch a connector install's import-job progress.

        ``GET /api/3/import_jobs/{job_id}`` (selecting just the progress fields).
        ``status == "Import Complete"`` means the install finished.

        Example::

            status = client.connectors.install_status("<job-id>")
            print(status.status)  # "Import Complete" when finished
        """
        resp = self.client.get(f"/api/3/import_jobs/{job_id}", params={"__selectFields": _INSTALL_FIELDS})
        return InstallJobStatus.model_validate(resp if isinstance(resp, dict) else {"result": resp})

    def wait_for_install(self, job_id: str, *, interval: float = 3.0, timeout: float = 300.0) -> InstallJobStatus:
        """Poll an install import job until it reaches a terminal status.

        Returns the latest :meth:`install_status` payload. On timeout, returns
        the last poll with a non-terminal ``status`` rather than raising.

        Example::

            status = client.connectors.wait_for_install("<job-id>", timeout=600)
            print(status.status, status.errorMessage)
        """
        deadline = time.monotonic() + timeout
        status = self.install_status(job_id)
        while str(status.status or "").strip().lower() not in _INSTALL_TERMINAL and time.monotonic() < deadline:
            time.sleep(interval)
            status = self.install_status(job_id)
        return status

    def uninstall(self, connector: str, *, version: str | None = None, refresh: bool = True) -> None:
        """Uninstall a connector from the **appliance** (its self-agent).

        ``DELETE /api/integration/connectors/{id}/`` -- the integer install id is
        resolved from ``connector`` (a name-only call won't work). The trailing
        slash is mandatory; the endpoint returns 204 on success. To remove a
        connector from a remote *agent* instead, use
        :meth:`~pyfsr.api.agents.AgentsAPI.uninstall_connector`.

        ``version`` picks one install when several versions sit side by side
        (an upgrade by package import leaves the old one installed). Without
        it, a name with more than one installed version is REFUSED rather than
        guessed: name-only resolution picks the newest, so a cleanup of "the
        old version" would otherwise delete the one in use.

        Raises ``ValueError`` if the connector (or that version) isn't
        installed, or if the name is ambiguous.

        Example:
            >>> client = demo_client()
            >>> client.connectors.uninstall("virustotal")
        """
        hits = [c for c in self.list_configured() if c.name == connector]
        if version is not None:
            hits = [c for c in hits if c.version == version]
        if not hits:
            what = f"{connector!r} {version}" if version else repr(connector)
            raise ValueError(f"{what} is not installed")
        if len(hits) > 1:
            raise ValueError(
                f"{connector!r} has {len(hits)} installed versions "
                f"({', '.join(sorted(c.version or '?' for c in hits))}); pass version= to pick one"
            )
        self._refuse_uninstall_held_by_agents(connector, hits[0].version)
        self._uninstall_record(hits[0].id, refresh)

    def _uninstall_record(self, connector_id: Any, refresh: bool) -> None:
        self.client.delete(f"/api/integration/connectors/{connector_id}/")
        if refresh:
            self.clear_cache()

    def _refuse_uninstall_held_by_agents(self, connector: str, version: str | None) -> None:
        """Refuse a tenant uninstall of a version an access node still holds (Mantis 1382323).

        The tenant forgets the connector, but the node keeps its files and the tenant keeps the per-agent install
        record: importing the same connector again then shows the node "Installed (Active)" with nothing installed
        on it, and neither can be removed from the tenant afterwards (Mantis 1381267). An unreadable status never
        blocks the uninstall (a tenant with no access nodes has none to read).
        """
        if not version:
            return
        try:
            rows = self.client.agents.connector_install_status(connector, version)
        except Exception:  # noqa: BLE001
            return
        holders = sorted({r.agent_name or r.agent or "?" for r in rows if (r.conn_version or r.version) == version})
        if holders:
            raise ConnectorPackageError(
                f"{connector} {version} is installed on access node(s) {', '.join(holders)}. Uninstalling it at the "
                "tenant would leave the node's copy and the tenant's per-agent record behind, and neither could be "
                "removed from the tenant afterwards (Mantis 1382323, 1381267). Remove it from the node first with "
                "agents.uninstall_connector(agent, name=..., version=..., host=AgentHost.ssh(...)), which also "
                "drops the tenant's record, or move the node to a newer version with install_from_dir()."
            )

    def ensure_version(
        self,
        name: str,
        version: str,
        *,
        bundle_path: str | None = None,
        auto_fetch: bool = True,
        backup_dir: str | None = None,
        allow_uninstall_fallback: bool = False,
        wait: bool = True,
        interval: float = 3.0,
        timeout: float = 600.0,
    ) -> EnsureVersionResult:
        """Make ``name`` be installed at exactly ``version``, preserving configs.

        The safe way to change a connector's version -- including a **downgrade** --
        without losing its saved configurations. An in-place install (upgrade or
        downgrade) preserves configs on its own; this method additionally takes a
        Configuration-Export backup first and, if the version swap drops or
        shrinks the config set, restores it from that backup (re-creating configs
        with their original ``config_id`` so playbook references survive).

        Steps:

        1. If already at ``version``, no-op.
        2. If installed *and* configured, export a backup ``.zip`` (configs +
           encrypted secrets) via ``client.export_config.export_connector``.
        3. Install ``version`` in place -- from ``bundle_path`` if given (a local
           ``.tgz``/zip), else by name from Content Hub; if Content Hub won't
           serve that version and ``auto_fetch`` is set (default), the exact-
           version ``.tgz`` is downloaded from the public repo and installed.
        4. Verify. If configs survived, done. If they didn't (downgrade schema
           drift, or a forced replace), re-import the backup.
        5. Only if the in-place install didn't reach ``version`` *and*
           ``allow_uninstall_fallback`` is set: uninstall (destroys configs),
           reinstall, then restore configs from the backup.

        Args:
            name: connector machine name (e.g. ``"code-snippet"``).
            version: target version (e.g. ``"2.1.5"``).
            bundle_path: optional local connector archive to install instead of
                pulling ``version`` from Content Hub. Usually unnecessary now --
                when Content Hub won't serve the target, ``auto_fetch`` downloads
                the exact-version ``.tgz`` from the public repo for you.
            auto_fetch: when no ``bundle_path`` is given and the by-name Content
                Hub install fails, download ``version`` from the public content
                repository (:mod:`pyfsr.repo`) and install that. On by default;
                set False to require Content Hub / an explicit bundle.
            backup_dir: directory to write the backup ``.zip`` into (default cwd).
            allow_uninstall_fallback: permit the destructive uninstall→reinstall
                path if an in-place install can't reach ``version``. Off by
                default -- leaving the connector untouched is safer than a wipe.
            wait: block on installs/imports (default True).
            interval: poll interval for the install wait.
            timeout: per-install/-import timeout in seconds.

        Returns:
            A typed :class:`~pyfsr.models.EnsureVersionResult` (dict-compatible)
            summarizing what happened::

                {"action": "noop"|"in_place"|"restored"|"reinstalled"|"failed",
                 "from": <old version or None>, "to": <resolved version>,
                 "backup": <path or None>,
                 "configs_before": N, "configs_after": M}

        Example::

            # Keeps configurations across the change; exports a backup zip first.
            summary = client.connectors.ensure_version("code-snippet", "2.1.5", backup_dir="./backups")
            print(summary["action"], summary["configs_before"], summary["configs_after"])
        """
        _require_numeric_version(version, "ensure_version")
        import os

        cur = self.resolve_version(name)
        if cur == version:
            n = len(self.configurations(name))
            return {
                "action": "noop",
                "from": cur,
                "to": cur,
                "backup": None,
                "configs_before": n,
                "configs_after": n,
            }

        installed = cur is not None
        configs_before = self.configurations(name) if installed else []

        backup_path: str | None = None
        if configs_before:
            out = os.path.join(backup_dir, f"{name}-{cur}-backup.zip") if backup_dir else None
            backup_path = self.client.export_config.export_connector(name, output_path=out)

        def _do_install() -> None:
            if bundle_path:
                self.install_from_file(bundle_path, replace=True, wait=wait, interval=interval, timeout=timeout)
                return
            try:
                self.install(name, version, wait=wait, interval=interval, timeout=timeout)
            except Exception:
                # Content Hub wouldn't serve ``version`` in place -- fall back to
                # downloading the exact-version .tgz from the public repo and
                # installing that, so the caller doesn't have to fetch by hand.
                if not auto_fetch:
                    raise
                from .. import repo as _repo

                fetched = _repo.download_connector(name, version, backup_dir)
                self.install_from_file(fetched, replace=True, wait=wait, interval=interval, timeout=timeout)

        _do_install()
        self.clear_cache()
        new = self.resolve_version(name)
        configs_after = self.configurations(name)

        # In-place install reached the target -- restore configs only if the swap
        # lost some (a clean in-place change keeps them).
        if new == version:
            if backup_path and len(configs_after) < len(configs_before):
                self.client.import_config.import_file(backup_path, wait=True)
                self.clear_cache()
                configs_after = self.configurations(name)
                return self._ensure_summary("restored", cur, version, backup_path, configs_before, configs_after)
            return self._ensure_summary("in_place", cur, version, backup_path, configs_before, configs_after)

        # In-place didn't take -- destructive fallback, only if allowed.
        if allow_uninstall_fallback:
            # Every installed version, explicitly: uninstall() refuses an
            # ambiguous name, and a leftover old install would keep answering.
            for inst in [c for c in self.list_configured() if c.name == name]:
                self.uninstall(name, version=inst.version, refresh=False)
            self.clear_cache()
            _do_install()
            self.clear_cache()
            new = self.resolve_version(name)
            if backup_path:
                self.client.import_config.import_file(backup_path, wait=True)
                self.clear_cache()
            configs_after = self.configurations(name)
            action = "reinstalled" if new == version else "failed"
            return self._ensure_summary(action, cur, new, backup_path, configs_before, configs_after)

        return self._ensure_summary("failed", cur, new, backup_path, configs_before, configs_after)

    @staticmethod
    def _ensure_summary(
        action: str,
        old: str | None,
        new: str | None,
        backup: str | None,
        before: list,
        after: list,
    ) -> EnsureVersionResult:
        return EnsureVersionResult.model_validate(
            {
                "action": action,
                "from": old,
                "to": new,
                "backup": backup,
                "configs_before": len(before),
                "configs_after": len(after),
            }
        )

    # ------------------------------------------------------------------ upgrade (agents, playbooks, ingestion)
    def _snapshot_ingestion(self, connector: str, config_id: str) -> dict[str, Any] | None:
        """What a configuration's data ingestion looks like now, or ``None`` when it has none (a read)."""
        status = self.ingestion_status(connector, config=config_id)
        if not status.collection_exists:
            return None
        schedule = None
        if status.schedule_name:
            cron = tz = None
            try:
                audit = self.client.schedules.audit(status.schedule_name)
                cron, tz = audit.cron, audit.timezone
            except Exception:  # noqa: BLE001 -- the schedule row is unreadable; restore the ingestion without a cron
                pass
            schedule = {
                "name": status.schedule_name,
                "cron": cron,
                "timezone": tz or "UTC",
                "enabled": bool(status.schedule_enabled),
            }
        return {"schedule": schedule}

    def _ingestion_pins(self, connector: str, config_id: str) -> set[str]:
        """Versions of ``connector`` that the configuration's cloned ingestion playbooks are pinned to."""
        status = self.ingestion_status(connector, config=config_id)
        pins: set[str] = set()
        for pb in (status.playbooks.fetch, status.playbooks.ingest, status.playbooks.create, status.playbooks.update):
            for step in (pb.steps if pb is not None else None) or []:
                args = step.get("arguments") or {}
                if args.get("connector") == connector and args.get("version"):
                    pins.add(str(args["version"]))
        return pins

    def _restore_ingestion(self, connector: str, version: str, snapshot: dict[str, dict[str, Any]]) -> list[str]:
        """Re-create each snapshotted configuration's ingestion from the installed version's playbooks.

        A clone still pinned to another version is removed first (``ensure_ingestion`` would return it as it is).
        The schedule comes back with its cron and its enabled flag, pointing at the new ingest playbook.
        """
        restored = []
        for config_id, saved in snapshot.items():
            if self._ingestion_pins(connector, config_id) not in (set(), {version}):
                self.remove_ingestion(connector, config=config_id)
            schedule = saved.get("schedule")
            if schedule and schedule.get("cron"):
                self.data_ingest_wizard(
                    connector,
                    config=config_id,
                    cron=schedule["cron"],
                    schedule_name=schedule["name"],
                    timezone=schedule["timezone"],
                    enabled=schedule["enabled"],
                )
            else:
                self.ensure_ingestion(connector, config=config_id)
            restored.append(config_id)
        return restored

    def _install_with_agents(
        self,
        tgz: str,
        snapshot: list[dict[str, Any]],
        *,
        agent: str | None,
        agent_host: AgentHost | Mapping[str, AgentHost] | None,
        timeout: float,
        interval: float,
    ) -> tuple[InstalledConnector, str | None]:
        """Install a bundle when agents are involved; ``(connector record, version it was bumped to or None)``.

        Everything that can be checked is checked before anything changes. Order, proven live on a FortiSOC tenant
        with a bash agent: snapshot the configurations and each Data Ingestion; install the new version beside the
        old; upgrade (or first-install) the connector on each agent; remove the old tenant version; re-create any hub
        configuration the removal took; import the package's playbooks (only a replace install imports them, so the
        new version is installed over itself, which leaves agents working); rebuild each ingestion with its
        schedule; health-check every configuration.
        """
        name, version = _tgz_identity(tgz)
        installed = sorted({c.version for c in self.list_configured(refresh=True) if c.name == name and c.version})
        bumped = None
        if version in installed:
            bumped = _bump_version(version)
            while bumped in installed:
                bumped = _bump_version(bumped)
            tgz = _rebundle_with_version(tgz, bumped)
            version = bumped
        old = [v for v in installed if v != version]
        with tarfile.open(tgz, "r:gz") as tar:
            ships_playbooks = f"{name}/playbooks/playbooks.json" in tar.getnames()
        held_by = sorted({str(c["agent"]) for c in snapshot if c.get("agent")})
        target = self.client.agents.resolve(agent) if agent else None
        if isinstance(agent_host, Mapping):
            hosts = {self.client.agents.resolve(k): v for k, v in agent_host.items()}
        elif agent_host is not None:
            only = target or (held_by[0] if len(held_by) == 1 else None)
            if only is None:
                raise ConnectorPackageError("pass agent_host as {agent name: AgentHost} when several agents hold it")
            hosts = {only: agent_host}
        else:
            hosts = {}
        # An agent without SSH access is moved over the tenant API alone: its configurations are removed first, the
        # new version is installed beside the old one (a fresh install, not an upgrade), and the configurations are
        # re-created under their old config_id. The old version's files stay on that agent.
        by_api = [a for a in held_by if old and a not in hosts]
        ingestion = {}
        for cfg in snapshot:
            saved = self._snapshot_ingestion(name, cfg["config_id"])
            if saved:
                ingestion[cfg["config_id"]] = saved

        removed = [cfg for cfg in snapshot if cfg.get("agent") in by_api]
        try:
            for cfg in removed:
                self.delete_configuration(cfg["config_id"], refresh=False)
            self._install_bundle_once(
                tgz, replace=False, wait=True, interval=interval, timeout=timeout, on_existing_version="error"
            )
            for agent_id in sorted(set(held_by) | ({target} if target else set())):
                if agent_id in held_by and old and agent_id in hosts:
                    self.client.agents.upgrade_connector(
                        agent_id, name=name, version=version, host=hosts[agent_id], timeout=timeout, interval=interval
                    )
                else:
                    if agent_id in by_api:
                        self.client.agents._install_beside(agent_id, name, version)
                    else:
                        self.client.agents.install_connector(agent_id, name=name, version=version)
                    self.client.agents._wait_stored(agent_id, name, version, timeout=timeout, interval=interval)
        except Exception:
            if removed and old:
                # Best effort: put the removed configurations back on the version the agents still run, and never let
                # a failed rollback hide the error that started it (the snapshot is saved to a file either way).
                try:
                    self._restore_missing_configurations(name, old[-1], removed, timeout=timeout, interval=interval)
                except Exception as rollback:  # noqa: BLE001
                    warnings.warn(f"{name}: rolling back the removed configurations failed: {rollback}", stacklevel=3)
            raise
        for v in old:
            # Only the tenant's record of the old version goes; an agent moved over the API keeps its files.
            gone = next((i for i in self.list_configured(refresh=True) if i.name == name and i.version == v), None)
            if gone is not None:
                self._uninstall_record(gone.id, True)
        self._restore_missing_configurations(name, version, snapshot, timeout=timeout, interval=interval)
        if ships_playbooks:
            self._install_bundle_once(
                tgz, replace=True, wait=True, interval=interval, timeout=timeout, on_existing_version="allow"
            )
        self._restore_ingestion(name, version, ingestion)
        self.clear_cache()
        unhealthy = {}
        for cfg in snapshot:
            try:
                status = self.healthcheck(name, config=cfg["config_id"]).status
            except Exception as err:  # noqa: BLE001 -- reported below; the install itself is done
                status = f"{type(err).__name__}: {err}"[:120]
            if status != "Available":
                unhealthy[cfg["name"]] = status
        if unhealthy:
            warnings.warn(f"{name} {version} is installed, but its health check reports: {unhealthy}", stacklevel=3)
        record = next(c for c in self.list_configured(refresh=True) if c.name == name and c.version == version)
        return record, bumped

    def connector_detail(self, connector: str | int) -> ConnectorDefinition:
        """Fetch a connector's full record by id (operations-discovery endpoint).

        ``connector`` is a name (resolved to the tenant's own install) or a record
        id (an int, or a digit string), which also reaches an access node's
        per-agent record (``agents.connector_install_status(...).conn_id``).

        ``POST /api/integration/connectors/{id}/`` with a ``{}`` body -- the
        spec-canonical way to enumerate a connector's installed operations.
        Returns the full record: ``operations[]`` (each with ``operation``,
        ``title``, ``description``, ``parameters[]``, ``output_schema``),
        ``configuration[]`` (each with ``config_id``, ``name``, ``config``,
        ``agent``), and ``config_schema``. GET is forbidden and an empty body
        415s, so this always POSTs ``{}``.

        Prefer this over :meth:`definition` when you have an installed connector
        and want exactly what the appliance reports for it. Raises ``ValueError``
        if the connector isn't installed.

        Returns a typed :class:`~pyfsr.models.ConnectorDefinition` (the same
        shape :meth:`definition` parses, fetched by install id; dict-compatible).

        Example:
            >>> client = demo_client()
            >>> detail = client.connectors.connector_detail("smtp")
            >>> (detail["name"], detail["version"])
            ('smtp', '2.6.0')
            >>> [op["operation"] for op in detail["operations"][:2]]
            ['send_email_new', 'send_email']
        """
        if isinstance(connector, int) or str(connector).isdigit():
            connector_id: int | None = int(connector)
        else:
            connector_id = self.resolve_connector_id(connector)
        if connector_id is None:
            raise ValueError(f"{connector!r} is not installed")
        resp = self.client.post(f"/api/integration/connectors/{connector_id}/", data={})
        return ConnectorDefinition.model_validate(resp if isinstance(resp, dict) else {})

    # ------------------------------------------------------------- discovery
    def list_configured(self, *, refresh: bool = False, name: str | None = None) -> list[InstalledConnector]:
        """Installed + configured connectors.

        Cached after the first call; pass ``refresh=True`` to re-fetch.

        ``name`` asks the server for just that connector (exact name, re-checked
        here) and skips the cache. Use it for a by-name lookup: the full listing
        is ~0.8s on a box with 50 connectors and is re-downloaded on every
        ``refresh=True`` call.

        Example:
            >>> client = demo_client()
            >>> [c.name for c in client.connectors.list_configured()[:3]]
            ['smtp', 'code-snippet', 'mitre-attack']
        """
        if name is None and self._configured is not None and not refresh:
            return self._configured
        # The endpoint pages at ``page_size`` (default 30) and ignores ``$limit``
        # -- walk every page so a connector past the first 30 isn't silently
        # dropped (which would make resolve_version/healthcheck miss it).
        out: list[InstalledConnector] = []
        page = 1
        page_size = 100
        extra = {"name": name} if name is not None else {}
        while True:
            env = IntegrationListEnvelope.parse(
                self.client.get(
                    "/api/integration/connectors/",
                    params={"page": page, "page_size": page_size, **extra},
                )
            )
            for m in env.data:
                # Some versions label the field "title" rather than "label".
                if isinstance(m, dict) and "label" not in m and "title" in m:
                    m = dict(m, label=m["title"])
                out.append(InstalledConnector.model_validate(m))
            if not env.data:
                break
            if env.totalItems is not None:
                if len(out) >= env.totalItems:
                    break
            elif not env.has_next and len(env.data) < page_size:
                break
            page += 1
        if name is not None:
            return [i for i in out if i.name == name]
        self._configured = out
        return out

    def list_configurations(
        self,
        *,
        name: str | None = None,
        connector: str | int | None = None,
        active: bool | None = None,
        page: int = 1,
        page_size: int = 100,
    ) -> list[ConnectorConfig]:
        """List connector configuration records via ``GET /api/integration/configuration/``.

        The dedicated, filterable configurations endpoint (distinct from the
        connector-derived view of :meth:`configurations`). Each entry carries
        ``id`` (int), ``config_id`` (uuid), ``connector`` (int connector id),
        ``agent`` (set when remote), and ``config`` (the field map). Returns the
        ``data[]`` array (this endpoint is the custom ``{status, totalItems,
        data[]}`` envelope, not Hydra).

        Filters:

        * ``name`` -- the **configuration's** name (e.g. ``"Branch FortiManager"``),
          i.e. what you passed as ``name`` to :meth:`upsert_configuration`.
        * ``connector`` -- every configuration of one connector, by machine name
          (``"fortinet-fortimanager-json-rpc"``) or integer install id.
        * ``active`` -- active configurations only.

        .. warning::
           ``name`` filters the CONFIGURATION name, **not** the connector name.
           This docstring claimed "connector name" until it was checked against a
           live appliance. The mistake is invisible at runtime: a connector name
           in ``name`` returns ``[]`` rather than raising, because the endpoint
           silently ignores filters it doesn't understand and this one simply
           matches nothing. Use ``connector=`` for that.

        ``connector`` resolves a name to its install id before querying -- the
        endpoint's ``connector`` filter is the numeric id, and a name passed
        straight through errors ("Unknown error occurred"). A not-installed
        connector yields ``[]``: it cannot have configurations.

        Example:
            >>> client = demo_client()
            >>> configs = client.connectors.list_configurations()
            >>> [(c.name, c.connector) for c in configs]
            [('localhost-postfix', 3), ('Demo', 21)]
        """
        params: dict[str, Any] = {"page": page, "page_size": page_size}
        if name is not None:
            params["name"] = name
        if connector is not None:
            # bool is an int subclass -- connector=True would query id 1.
            if isinstance(connector, bool):
                raise TypeError("connector must be a machine name or install id, not a bool")
            if isinstance(connector, int):
                connector_id: int | None = connector
            else:
                connector_id = self.resolve_connector_id(connector)
                if connector_id is None:
                    return []
            params["connector"] = connector_id
        if active is not None:
            params["active"] = active
        env = IntegrationListEnvelope.parse(self.client.get("/api/integration/configuration/", params=params))
        return [ConnectorConfig.model_validate(r) for r in env.data]

    def _find_configured(self, connector: str) -> InstalledConnector | None:
        """The install entry for ``connector`` -- the NEWEST when several
        versions are installed side by side.

        An upgrade by package import leaves the old version installed, active
        and configured next to the new one, so one name lists several entries.
        Taking the first (the oldest, by install order) made every
        version-less call -- ``execute``, ``operations``, ``resolve_version``
        -- run the superseded code: live, on a box with fortinet-fortisiemv2
        6.0.0/6.1.0/6.1.1, ``execute`` ran 6.0.0 and its 58 ops, missing the
        ops 6.1.x added.
        """
        hits = [c for c in self.list_configured() if c.name == connector]
        if not hits:
            return None

        def key(c: InstalledConnector) -> tuple:
            nums = tuple(int(p) for p in re.findall(r"\d+", c.version or ""))
            return (c.active is not False, nums)

        return max(hits, key=key)

    def find_installed_connectors(self, query: str) -> list[InstalledConnector]:
        """Search *installed* connectors by partial, case-insensitive match.

        Scoped to connectors installed on this appliance (the
        :meth:`list_configured` set) -- it does **not** see the Content Hub
        catalog of installable-but-not-installed connectors. For that, use
        ``client.content_hub.search_available_connectors(...)``.

        Matches ``query`` as a substring of either the connector ``name`` or its
        ``label`` -- so ``"fortigate"`` finds ``fortigate-firewall`` (label
        ``"Fortinet FortiGate"``) regardless of hyphen/underscore or casing.
        Returns the matching :meth:`list_configured` entries (possibly empty),
        ordered with exact ``name`` matches first.

        Useful when you don't know a connector's exact machine name -- note that
        :meth:`resolve_version` and friends require the exact ``name``, while the
        human-facing label differs (``"Fortinet FortiGate"`` vs
        ``"fortigate-firewall"``).

        Example::

            for connector in client.connectors.find_installed_connectors("fortigate"):
                print(connector.name, connector.label, connector.version)
        """

        def norm(s: str | None) -> str:
            # fold case and treat '-', '_', and whitespace as interchangeable so
            # 'fortigate_firewall', 'FortiGate', and 'forti gate' all match.
            return re.sub(r"[-_\s]+", "-", (s or "").strip().lower())

        q = norm(query)
        hits = [c for c in self.list_configured() if q in norm(c.name) or q in norm(c.label)]
        hits.sort(key=lambda c: norm(c.name) != q)
        return hits

    def configurations(self, connector: str) -> list[ConnectorConfigSummary]:
        """List a connector's configurations (``[{config_id, name, default}]``).

        Example::

            for cfg in client.connectors.configurations("fortinet-fortisiem"):
                print(cfg.name, cfg.config_id, cfg.default)
        """
        hit = self._find_configured(connector)
        return hit.configurations if hit else []

    def _configurations_anywhere(self, connector: str) -> list[ConnectorConfigSummary]:
        """:meth:`configurations` plus every configuration bound to a remote agent.

        The hub listing carries only the hub's own install, so a configuration
        created on an agent is invisible to it: name and default resolution then
        failed ("has no configuration") for a connector configured only there.
        Hub rows come first, so a hub default still wins a version-less lookup.
        """
        hub = list(self.configurations(connector))
        seen = {c.config_id for c in hub}
        for loc in self.configurations_by_location(connector):
            # every row not in the hub listing: agent-bound ones, and hub rows of
            # another installed version (now labelled hub, agent "")
            if loc.config_id not in seen:
                hub.append(ConnectorConfigSummary(config_id=loc.config_id, name=loc.name, default=loc.default))
                seen.add(loc.config_id)
        return hub

    def configurations_by_location(self, connector: str) -> list[ConfigurationLocation]:
        """Every configuration of ``connector`` on the hub AND on each remote agent.

        :meth:`configurations` reads the hub's own install only, so a connector
        installed just on agents (live: a FortiSOC tenant whose AD lived only on
        agents) lists nothing. Each agent holds its own install of the connector
        -- a separate install id (``conn_id``) -- and a configuration's
        ``connector`` field carries the id of the install it belongs to. This maps
        those ids back to their location.

        Returns typed :class:`~pyfsr.models.ConfigurationLocation` rows --
        ``name``/``config_id``/``default`` plus ``agent``, the owning install's
        hex agentId (``""`` for the hub).

        Example::

            for cfg in client.connectors.configurations_by_location("fortinet-fortisiem"):
                print(cfg["name"], cfg["agent"] or "hub")  # agent is "" for the hub
        """
        catalog = self.client.get("/api/integration/connectors/", params={"name": connector, "format": "json"})
        rows = catalog.get("data") if isinstance(catalog, dict) else catalog
        location: dict[int, str] = {}
        # The hub's catalog row carries the appliance's own node id in ``agent``;
        # hub installs and hub configurations report that same id (live, 8.0.1).
        own_ids = {str(r["agent"]) for r in rows or [] if isinstance(r, dict) and r.get("agent")}
        for row in rows or []:
            if not isinstance(row, dict) or row.get("name", connector) != connector:
                continue
            if row.get("id") is not None:
                location[int(row["id"])] = ""
            version = row.get("version")
            if not version:
                continue
            installs = self.client.post(
                f"/api/integration/connectors/agents/{connector}/{version}/?format=json&active=true", data={}
            )
            installs = installs.get("data") if isinstance(installs, dict) else installs
            for inst in installs or []:
                if isinstance(inst, dict) and inst.get("conn_id") and inst.get("agent"):
                    location.setdefault(int(inst["conn_id"]), inst["agent"])  # the hub's own install stays ""
        # The appliance reports its own node as an agent too. It is the hub, not a
        # remote agent, so it maps to "" (it made hub configurations look agent-bound).
        out: list[ConfigurationLocation] = []
        for cfg in self.list_configurations(page_size=500):
            d = cfg if isinstance(cfg, dict) else cfg.model_dump()
            conn = d.get("connector")
            if isinstance(conn, int) and conn in location:
                agent = location[conn]
                out.append(
                    ConfigurationLocation(
                        name=d.get("name"),
                        config_id=d.get("config_id"),
                        default=bool(d.get("default")),
                        # The install a configuration belongs to decides its location. The record's own ``agent``
                        # field names the hub's self-agent for a hub configuration, so it must not win here; and
                        # the appliance's own node id is the hub, not a remote agent.
                        agent="" if agent in own_ids else agent,
                    )
                )
        return out

    def resolve_version(self, connector: str) -> str | None:
        """The configured version of ``connector`` (``None`` if not configured).

        Example::

            version = client.connectors.resolve_version("fortinet-fortisiem")
            if version is None:
                print("not configured")
        """
        hit = self._find_configured(connector)
        return hit.version if hit else None

    def resolve_connector_id(self, connector: str) -> int | None:
        """The integer install id of ``connector`` (``None`` if not installed).

        Required by :meth:`create_configuration` -- the
        ``/api/integration/configuration/`` endpoint 500s on a name-only body
        and needs this numeric id.

        Example::

            install_id = client.connectors.resolve_connector_id("fortinet-fortisiem")  # integer id
        """
        hit = self._find_configured(connector)
        return hit.id if hit else None

    def _agent_id(self, agent: str | None) -> str | None:
        """``agent`` as an ``agentId`` -- callers may pass the agent's unique
        name instead (see :func:`~pyfsr.api.agents.resolve_agent_id`)."""
        if not agent:
            return None
        from .agents import resolve_agent_id

        return resolve_agent_id(self.client, agent)

    def _install_id(self, connector: str, version: str, agent: str | None) -> int | None:
        """The install id a configuration's ``connector`` field must carry.

        For the appliance itself that is :meth:`resolve_connector_id`. For a
        remote **agent** it is the agent's OWN install of the connector -- a
        different row with a different id. Sending the appliance's id with an
        ``agent`` set stores a configuration that executes on the agent (the
        ``agent`` field routes it) but is attached to the appliance's install:
        the agent's connector page and the playbook designer's per-agent
        Configuration list never show it, so it reads as "not linked to the
        agent". Resolved from the per-agent install rows (``conn_id``).
        """
        if not agent:
            return self.resolve_connector_id(connector)
        path = f"/api/integration/connectors/agents/{connector}/{version}/?format=json&active=true"
        rows = self.client.post(path, data={})
        if isinstance(rows, dict):
            rows = rows.get("data") or rows.get("hydra:member") or []
        for row in rows or []:
            if isinstance(row, dict) and row.get("agent") == agent and row.get("conn_id"):
                return int(row["conn_id"])
        return None

    def resolve_config(
        self, connector: str, config_name: str | None = None, *, include_agents: bool = True
    ) -> str | None:
        """Return a config UUID for ``connector``.

        With ``config_name`` given, matches by name; otherwise picks the
        configuration flagged default (falling back to the first one).

        An unknown ``config_name`` raises
        :class:`~pyfsr.exceptions.ConnectorConfigNotFoundError` -- it does NOT
        fall back to the default. The default is often a stale or reclaimed
        instance, so falling back turns a typo into a call against the wrong
        tenant that fails later as something unrelated (a DNS error, an empty
        result) instead of "that config doesn't exist".

        Raises:
            ConnectorConfigNotFoundError: ``config_name`` was given and no
                configuration of ``connector`` carries that name.

        Example::

            config_id = client.connectors.resolve_config("fortinet-fortisiem", "prod")  # unknown name raises
        """
        configs = self.configurations(connector)
        chosen = None
        if config_name:
            chosen = next((c for c in configs if config_name in (c.name, c.config_id)), None)
            if chosen is None and include_agents:
                configs = self._configurations_anywhere(connector)
                chosen = next((c for c in configs if config_name in (c.name, c.config_id)), None)
            if chosen is None:
                raise ConnectorConfigNotFoundError(connector, config_name, [c.name for c in configs if c.name])
        if not configs and include_agents:
            configs = self._configurations_anywhere(connector)
        if not configs:
            return None
        if chosen is None:
            chosen = next((c for c in configs if c.default), None) or configs[0]
        return chosen.config_id if chosen else None

    # ------------------------------------------------------------- health
    def healthcheck(
        self,
        connector: str,
        *,
        version: str | None = None,
        config: str | None = None,
        config_id: str | None = None,
        agent_timeout: float = 120.0,
    ) -> HealthcheckResult:
        """Live-check whether a connector configuration is reachable.

        ``status="Available"`` is green. A 404 is normalized to
        ``status="no-config"`` meaning the connector isn't configured.

        ``config`` selects which configuration to check. It accepts either a
        configuration **UUID** or a display **name** -- the FortiSOAR server
        resolves both (live-verified on 8.0.0). Omit it to check the connector's
        *default* configuration.

        A configuration bound to a remote **agent** is checked on that agent: the
        server queues the check and this waits (up to ``agent_timeout`` seconds)
        for the agent's answer, returning ``status="timeout"`` if none arrives.
        Name such a configuration by name or UUID -- a name is resolved here,
        since the server only resolves names among its own configurations.

        .. deprecated::
           ``config_id=`` is a deprecated alias for ``config=``. It still works
           (and emits a warning) but gains nothing -- ``config=`` accepts both a
           UUID and a name. Passing both raises.

        Example:
            >>> client = demo_client()
            >>> client.connectors.healthcheck("mitre-attack").status
            'Available'
        """
        config = _resolve_config_kwarg(config, config_id, None)
        version = version or self.resolve_version(connector)
        if not version:
            return HealthcheckResult(
                name=connector,
                status="no-config",
                message=f"{connector!r} is not configured on this instance",
            )
        path = f"/api/integration/connectors/healthcheck/{connector}/{version}/"
        # The server resolves a config NAME only among the appliance's own
        # configurations. Asked by name for one bound to a remote agent it never
        # answers: the request hangs to the read timeout and was retried twice,
        # ~90s per check (measured). So an agent-bound config is asked for by
        # UUID; the name lookup is a fast listing.
        name = config
        if config and not _UUID_RE.match(config):
            # Fail fast: an unknown name is a caller error, and the server would only answer it with an error.
            row = self._find_configuration_by_name(connector, config)
            if row is None:
                known = self._configurations_anywhere(connector)
                if not any(c.name == config for c in known):
                    raise ConnectorConfigNotFoundError(connector, config, [c.name for c in known if c.name])
            if row and row.get("agent") and row.get("config_id"):
                config = row["config_id"]
        params = {"config": config} if config else None
        try:
            raw = self.client.get(path, params=params)
        except Exception as e:  # noqa: BLE001 - normalize "not configured" and server errors to data
            resp = getattr(e, "response", None)
            code = getattr(resp, "status_code", None)
            if code == 404:
                return HealthcheckResult(
                    name=connector,
                    version=version,
                    status="no-config",
                    message="no configuration on this instance",
                    http_status=404,
                )
            if isinstance(code, int) and code >= 500:
                return HealthcheckResult(
                    name=connector,
                    version=version,
                    status="error",
                    message=f"the appliance answered HTTP {code} to the healthcheck: {_error_text(resp)}",
                    http_status=code,
                )
            raise
        if _is_remote_action(raw):
            return self._await_remote_health(
                connector, version, raw, name=name if name != config else None, timeout=agent_timeout
            )
        return HealthcheckResult.model_validate(raw)

    def _await_remote_health(
        self, connector: str, version: str, action: dict[str, Any], *, name: str | None = None, timeout: float
    ) -> HealthcheckResult:
        """Wait for an agent-run healthcheck to report back.

        For a configuration bound to a remote agent the endpoint does not answer
        with a health status: it queues the check on the agent and returns the
        action record (``remote_status: in-progress``). The agent's answer lands
        on the configuration row's ``health_status``, stamped with the action's
        id as ``request_id``, so poll that row until it carries this request.
        """
        deadline = time.monotonic() + timeout
        config_id, request_id = action.get("configuration"), action.get("id")
        while True:
            row = self._configuration_row(config_id, name)
            health = dict(getattr(row, "health_status", None) or {})
            if health and (request_id is None or (health.get("request_id") or 0) >= request_id):
                health.setdefault("name", connector)
                health.setdefault("version", version)
                if health.get("request_id") is not None:  # int from the agent
                    health["request_id"] = str(health["request_id"])
                return HealthcheckResult.model_validate(health)
            if time.monotonic() > deadline:
                return HealthcheckResult(
                    name=connector,
                    version=version,
                    status="timeout",
                    message=f"agent {action.get('agent')} did not report health within {timeout:.0f}s",
                )
            time.sleep(2)

    def _configuration_row(self, config_id: str | None, name: str | None) -> Any:
        """The configuration record with ``config_id``: by name when known (one
        small page), else the unfiltered listing page by page. Filtering on the
        action's ``connector`` (the agent's install id) returns NOTHING, so a
        wait keyed on it never saw the agent's answer and always timed out.

        The single-record GET comes first: one small call however many
        configurations the box holds. An unknown id comes back as an empty
        shell (no ``id``), so that falls through to the listing."""
        if config_id:
            cur = self.client.get(f"/api/integration/configuration/{config_id}/")
            if isinstance(cur, dict) and cur.get("id") is not None and cur.get("config_id") == config_id:
                return ConnectorConfig.model_validate(cur)
        if name:
            rows = self.list_configurations(name=name)
            return next((r for r in rows if getattr(r, "config_id", None) == config_id), None)
        page = 1
        while True:
            rows = self.list_configurations(page=page)
            hit = next((r for r in rows if getattr(r, "config_id", None) == config_id), None)
            if hit is not None or len(rows) < 100:
                return hit
            page += 1

    def healthcheck_all(self, connectors: list[str] | None = None, *, max_workers: int = 8) -> HealthcheckReport:
        """Healthcheck many connectors **concurrently**, keyed by connector name.

        With ``connectors=None`` (default), checks every configured connector
        (the :meth:`list_configured` set with a resolvable version). Each check is
        an independent ``GET``, so they run in a bounded thread pool -- a fleet
        status sweep that was N round-trips becomes roughly one. A connector whose
        check raises lands as a ``status="error"``
        :class:`~pyfsr.models._integration.HealthcheckResult` so
        one failure never sinks the whole sweep.

        Returns a typed :class:`~pyfsr.models.HealthcheckReport` -- a mapping
        view keyed by connector name (``report["name"]``, ``report.items()``,
        ``report.failures`` for the non-green entries; ``model_dump()`` for the
        plain dict).

        Example::

            report = client.connectors.healthcheck_all(["fortinet-fortisiem", "code-snippet"])
            for name, result in report.items():
                print(name, result.status, result.message)
        """
        from .._concurrency import map_threaded

        names = (
            connectors if connectors is not None else [c.name for c in self.list_configured() if c.name and c.version]
        )

        def _one(name: str) -> tuple[str, HealthcheckResult]:
            try:
                return name, self.healthcheck(name)
            except Exception as e:  # noqa: BLE001 - report, don't abort the sweep
                return name, HealthcheckResult(name=name, status="error", message=str(e))

        return HealthcheckReport(root=dict(map_threaded(_one, names, max_workers=max_workers, on_error="raise")))

    # ------------------------------------------------------------- definition
    def definition(self, connector: str, *, version: str | None = None) -> ConnectorDefinition:
        """Fetch a connector's full definition (config schema + operations).

        ``POST /api/integration/connectors/<name>/<version>/?format=json`` (the
        endpoint forbids GET). ``version`` is resolved from the configured
        connector when omitted. The returned
        :class:`~pyfsr.models._integration.ConnectorDefinition` carries
        ``config_schema``, ``configuration``, and typed ``operations`` (each an
        :class:`~pyfsr.models._integration.Operation` with ``operation``,
        ``title``, typed ``parameters``, ``output_schema``). Dict-compatible, so
        ``defn["operations"][0]["operation"]`` still works.

        Raises ``ValueError`` if the version can't be resolved.

        Example::

            defn = client.connectors.definition("fortinet-fortisiem")
            print(defn.config_schema[0]["name"], len(defn.operations))
        """
        version = version or self.resolve_version(connector)
        if not version:
            raise ValueError(f"{connector!r} is not configured; pass version= to fetch its definition")
        resp = self.client.post(f"/api/integration/connectors/{connector}/{version}/?format=json", data={})
        return ConnectorDefinition.model_validate(resp if isinstance(resp, dict) else {})

    def operations(self, connector: str, *, version: str | None = None) -> list[Operation]:
        """List a connector's operations (the ``operations`` of :meth:`definition`).

        Returns typed, dict-compatible
        :class:`~pyfsr.models._integration.Operation` objects -- each carries
        ``operation`` (the api name), ``title``, ``description``, typed
        ``parameters`` (:class:`~pyfsr.models._integration.OperationParam`), and
        ``output_schema``.

        Example::

            for op in client.connectors.operations("fortinet-fortisiem"):
                print(op.operation, op.title)
        """
        defn = self.definition(connector, version=version)
        return defn.operations

    def action_ui_schema(
        self,
        connector: str,
        operation: str,
        *,
        version: str | None = None,
        required_only: bool = False,
        selections: dict[str, Any] | None = None,
    ) -> list[OperationParam]:
        """The input params a UI/agent must render to stage one connector action.

        Resolves ``connector``'s definition, finds ``operation`` by its api name,
        and returns its :meth:`~pyfsr.models.Operation.ui_params` --
        the visible params, required-first, deduped across conditional groups,
        each carrying its ``type``/``title``/``required`` and (for a ``select``)
        its :meth:`~pyfsr.models.OperationParam.select_options`.

        This is the "connector action UI schema" widget and tooling authors were
        re-deriving by hand from the raw definition.

        Pass ``selections`` (a ``{param_name: chosen_value}`` map of what the
        user has picked so far) to also include the sub-params those choices
        reveal via each ``select``'s ``onchange`` map -- so you render only the
        fields needed for the current state. Without it, only the base form is
        returned. Pass ``required_only=True`` for just the required inputs. See
        :meth:`~pyfsr.models.Operation.ui_params` for the reveal
        semantics. Raises :class:`ValueError` if the operation is not found on
        the connector.

        Example::

            params = client.connectors.action_ui_schema(
                "fortinet-fortisiem",
                "<operation>",
                required_only=True,
            )
            for param in params:
                print(param.name, param.type, param.required)
        """
        for op in self.operations(connector, version=version):
            if op.operation == operation:
                return op.ui_params(required_only=required_only, selections=selections)
        raise ValueError(f"connector {connector!r} has no operation {operation!r}")

    def config_schema(self, connector: str, *, version: str | None = None) -> list[ConfigSchemaField]:
        """Return a connector's configuration field schema (its ``config_schema``).

        Each field carries ``name``, ``type`` (``text``/``password``/``select``/
        ``checkbox``/…), ``title``, ``required``, a default ``value``, and -- for
        ``select`` fields -- an ``onchange`` map whose keys are option values and
        whose values are the *sub-fields* that become active when that option is
        chosen (e.g. FortiSIEM's ``fsm_type`` reveals ``server``/``username``/
        ``password`` only when set to ``"FortiSIEM"``). Feed the same shape to
        :meth:`validate_config` to check a config before saving.

        Returns typed :class:`~pyfsr.models.ConfigSchemaField` rows
        (``field["name"]`` and ``field.name`` both work; recursive ``onchange``
        sub-fields validate too).

        Example::

            for field in client.connectors.config_schema("fortinet-fortisiem"):
                print(field["name"], field["type"], field["required"])
        """
        defn = self.definition(connector, version=version)
        schema = defn.get("config_schema") or {}
        return [ConfigSchemaField.model_validate(f) for f in (schema.get("fields") or [])]

    def default_config(self, connector: str, *, version: str | None = None) -> dict[str, Any]:
        """Build a schema-complete **default** configuration dict for ``connector``.

        Walks the config schema and fills every field with its declared default
        ``value`` (or a type-appropriate empty default -- ``False`` for checkbox,
        ``0`` for integer, ``""`` otherwise), **including the conditional
        sub-fields that** ``onchange`` **reveals for those defaults**. That last
        part is the point: a connector like ``code-snippet`` requires
        ``restrict_imports`` only when ``allow_imports`` is unchecked, and that
        requirement is invisible until the *playbook run* fails with a
        ``KeyError``. Start from this dict, override what you need, and pass it to
        :meth:`create_configuration` / :meth:`upsert_configuration`.

        Example:
            >>> cfg = client.connectors.default_config("code-snippet")  # doctest: +SKIP
            >>> cfg                                   # doctest: +SKIP
            {'allow_imports': False, 'restrict_imports': ''}

        Args:
            connector: connector name (e.g. ``"code-snippet"``).
            version: connector version (resolved from configured instance if omitted).

        Returns:
            A dict with every config field populated with its default value,
            including onchange-revealed sub-fields for the default selections.
        """
        return self._materialize_config(self.config_schema(connector, version=version), {})

    def _materialize_config(self, fields: list[dict[str, Any]], overrides: dict[str, Any]) -> dict[str, Any]:
        """Resolve ``fields`` to a value map, honoring ``overrides`` and walking
        each chosen value's ``onchange`` branch so revealed fields are filled too."""
        out: dict[str, Any] = {}
        for field in fields:
            name = field.get("name")
            if not name:
                continue
            if name in overrides:
                value = overrides[name]
            else:
                value = field.get("value")
                if value is None:
                    # For select fields with options, default to the first option
                    # when no explicit value is declared.
                    if field.get("type") == "select" and field.get("options"):
                        opts = _option_values(field)
                        value = opts[0] if opts else ""
                    else:
                        value = _type_default(field.get("type"))
            out[name] = value
            branch = (field.get("onchange") or {}).get(_onchange_key(value))
            if isinstance(branch, list):
                out.update(self._materialize_config(branch, overrides))
        for leftover in overrides:
            # Keys the schema doesn't declare pass through verbatim: silently
            # stripping them here hid typos from validate_config's unknown
            # check (and from the server) -- the write "succeeded" while the
            # appliance dropped them unseen.
            if leftover not in out:
                out[leftover] = overrides[leftover]
        return out

    def required_config_fields(
        self, connector: str, config: dict[str, Any], *, version: str | None = None
    ) -> list[str]:
        """The config field names *required* given the selections in ``config``.

        Resolves ``select`` / ``checkbox`` ``onchange`` branches against the
        values already in ``config`` (so for FortiSIEM with ``fsm_type="FortiSIEM"``
        you get ``server``/``username``/``password``, and for ``code-snippet`` with
        ``allow_imports=False`` you get ``restrict_imports``). Use it to know which
        fields a user must supply.

        Example::

            needed = client.connectors.required_config_fields(
                "fortinet-fortisiem",
                {"fsm_type": "FortiSIEM"},  # reveals the sub-fields for this choice
            )
        """
        required: list[str] = []

        def walk(fields: list[dict[str, Any]]) -> None:
            for field in fields:
                fname = field.get("name")
                if fname and field.get("required"):
                    required.append(fname)
                # onchange keys are strings ("true"/"false" for checkboxes); coerce
                # the config value the same way so checkbox branches aren't missed.
                branch = (field.get("onchange") or {}).get(_onchange_key(config.get(fname)))
                if isinstance(branch, list):
                    walk(branch)

        walk(self.config_schema(connector, version=version))
        return required

    def validate_config(
        self, connector: str, config: dict[str, Any], *, version: str | None = None
    ) -> ConfigValidationResult:
        """Check ``config`` against a connector's schema *before* saving it.

        Returns a :class:`~pyfsr.models.ConfigValidationResult` with:

        - ``missing`` -- required fields absent or blank in ``config``.
        - ``invalid`` -- fields with wrong values (bad select option, wrong type).
        - ``unknown`` -- keys in ``config`` not declared by the active schema.
        - ``errors`` -- one structured entry per problem with ``field``, ``code``,
          ``message``, and (for select fields) ``valid_options``.

        ``valid`` is ``True`` only when ``missing`` and ``invalid`` are empty.
        ``unknown`` keys are reported but don't make the config invalid.

        Example::

            result = client.connectors.validate_config("fortinet-fortisiem", {"server": "siem.example.com"})
            if not result.valid:
                print("missing:", result.missing, "invalid:", result.invalid)
        """
        missing: list[str] = []
        invalid: list[str] = []
        known: set[str] = set()
        errors: list[dict[str, Any]] = []
        self._collect_field_problems(
            self.config_schema(connector, version=version),
            config,
            condition=None,
            missing=missing,
            invalid=invalid,
            known=known,
            errors=errors,
        )
        unknown = [k for k in config if k not in known]
        for key in unknown:
            errors.append(
                {
                    "field": key,
                    "code": "unknown_field",
                    "message": (
                        f"{key!r} is not a recognized configuration field (typo, or gated behind a different selection)"
                    ),
                }
            )
        return ConfigValidationResult(
            valid=not missing and not invalid,
            missing=missing,
            invalid=invalid,
            unknown=unknown,
            errors=errors,
        )

    def _schema_field_names(self, fields: list[dict[str, Any]]) -> list[str]:
        """Every config field name declared anywhere in a schema -- including
        ``onchange``-gated branches -- for did-you-mean suggestions."""
        names: list[str] = []
        for field in fields:
            name = field.get("name")
            if name:
                names.append(name)
            for branch in (field.get("onchange") or {}).values():
                if isinstance(branch, list):
                    names.extend(self._schema_field_names(branch))
        return names

    def _gate_unknown_config_keys(
        self,
        connector: str,
        version: str | None,
        check: ConfigValidationResult,
        *,
        refuse_unknown: bool,
    ) -> None:
        """Surface ``validate_config``'s ``unknown`` findings on every config write.

        A typo'd field name (``"verify_ssl"`` for a connector that declares
        ``"verify"``) is not ``invalid`` -- validation passes and the appliance
        accepts the write, **silently dropping** the unknown key. The save reports
        success while the real field keeps its previous/default value: a switch
        that just won't turn off, with nothing in the logs. Unknown keys split
        into two classes with different treatment:

        - **undeclared** -- named nowhere in the schema: almost certainly a
          typo. Refused by default (``refuse_unknown=True``), else warned.
        - **branch-gated** -- declared under an ``onchange`` branch that the
          config's current selections leave inactive (read-modify-write of a
          row whose ``auth_type`` switched): only ever warned, never refused;
          round-tripping stale branch keys is legitimate.
        """
        unknown = getattr(check, "unknown", None) or []
        if not unknown:
            return
        fields = self.config_schema(connector, version=version) or []
        all_names = self._schema_field_names(fields)
        if not all_names:
            # No usable schema (fieldless connector / unreadable response):
            # classification is impossible -- nothing to say, don't block.
            return
        undeclared = [k for k in unknown if k not in all_names]
        gated = [k for k in unknown if k in all_names]
        listed = ""
        if undeclared:
            listed = ", ".join(
                f"{key!r} (did you mean {close[0]!r}?)"
                if (close := difflib.get_close_matches(key, all_names, n=1, cutoff=0.6))
                else f"{key!r}"
                for key in undeclared
            )
        if undeclared and refuse_unknown is not False:
            raise ConfigValidationError(
                f"{connector!r} {version or ''}configuration has field(s) no schema "
                f"branch declares, which the appliance would silently drop: {listed}. "
                "Refusing the write; pass refuse_unknown=False to write anyway "
                "with a warning.",
                errors=[
                    {
                        "field": key,
                        "code": "unknown_field",
                        "message": f"{key!r} is not declared anywhere in the connector's config schema",
                    }
                    for key in undeclared
                ],
            )
        parts = []
        if undeclared:
            parts.append(f"field(s) no schema branch declares -- the appliance silently drops them on write: {listed}")
        if gated:
            parts.append(
                "field(s) declared only under onchange branches inactive for the "
                "current selections -- the appliance drops them on write: " + ", ".join(repr(k) for k in gated)
            )
        warnings.warn(
            f"{connector!r} {version or ''}configuration has unknown "
            + "; also ".join(parts)
            + ". The real fields keep their previous/default values while "
            "the save still reports success.",
            category=UserWarning,
            stacklevel=3,
        )

    def _collect_field_problems(
        self,
        fields: list[dict[str, Any]],
        config: dict[str, Any],
        *,
        condition: dict[str, Any] | None,
        missing: list[str],
        invalid: list[str],
        known: set[str],
        errors: list[dict[str, Any]],
    ) -> None:
        """Walk a config schema collecting required/invalid/known field info.

        Recurses only into a ``select`` field's ``onchange`` branch that matches
        the value currently in ``config`` -- so conditionally-revealed fields are
        evaluated only when their controlling selection is active. ``condition``
        carries the controlling field that revealed the current branch, for
        guidance messages.
        """
        for field in fields:
            fname = field.get("name")
            if not fname:
                continue
            known.add(fname)
            ftype = (field.get("type") or "text").lower()
            value = config.get(fname)
            present = value is not None and value != ""

            if field.get("required") and not present:
                missing.append(fname)
                errors.append(
                    {
                        "field": fname,
                        "code": "missing_required",
                        "message": _missing_message(field, condition),
                    }
                )
            elif present:
                if ftype == "select" and field.get("options"):
                    allowed = _option_values(field)
                    if value not in allowed:
                        invalid.append(fname)
                        errors.append(
                            {
                                "field": fname,
                                "code": "invalid_option",
                                "message": (f"{_field_label(field)}: {value!r} is not a valid option"),
                                "valid_options": allowed,
                            }
                        )
                elif not _value_fits_type(ftype, value):
                    invalid.append(fname)
                    errors.append(
                        {
                            "field": fname,
                            "code": "wrong_type",
                            "message": (f"{_field_label(field)}: expected {ftype}, got {value!r}"),
                            "expected": ftype,
                        }
                    )

            branch = (field.get("onchange") or {}).get(_onchange_key(value))
            if isinstance(branch, list):
                self._collect_field_problems(
                    branch,
                    config,
                    condition={"name": fname, "label": _field_label(field), "value": value},
                    missing=missing,
                    invalid=invalid,
                    known=known,
                    errors=errors,
                )

    # ------------------------------------------------------------- configure
    def _team_iris(self, teams: Any) -> list[str]:
        """Owner teams as the ``/api/3/teams/<uuid>`` IRIs a configuration takes.

        Accepts names, uuids, IRIs, team dicts or models (singly or in a list).
        The appliance ACCEPTS bare uuids in ``teams`` but silently stores ``[]``,
        which makes a private configuration public, so only IRIs are ever sent.
        Raises ``ValueError`` when non-empty input resolves to nothing.
        """
        if isinstance(teams, (str, dict)) or not isinstance(teams, (list, tuple, set, frozenset)):
            teams = [teams]
        if not teams:
            return []
        try:
            uuids = self.client.teams._resolve_teams(list(teams))
        except FSRPermissionError as e:
            # A uuid needs no lookup; a name does, and many roles cannot list teams.
            raise ValueError(
                f"cannot resolve team names {list(teams)!r}: this user may not read /api/3/teams "
                "(needs Security: Read); pass the team uuid or /api/3/teams/<uuid> IRI instead"
            ) from e
        iris = [f"/api/3/teams/{u}" for u in uuids if u]
        if not iris:
            raise ValueError(f"teams {list(teams)!r} resolved to no team; refusing to send an empty owner list")
        return iris

    @staticmethod
    def _team_uuid_set(teams: Any) -> set[str]:
        """Uuids in a ``teams`` value as the server returns it (uuids, IRIs or records)."""
        out: set[str] = set()
        for t in teams or []:
            ref = (t.get("uuid") or t.get("@id")) if isinstance(t, dict) else t
            ref = str(ref or "")
            if ref:
                out.add(ref.rstrip("/").rsplit("/", 1)[-1])
        return out

    def _guard_not_going_public(self, config_id: str, *, allow_public: bool) -> None:
        """Refuse ``teams=[]`` on a configuration that currently has owner teams."""
        if allow_public:
            return
        cur = self.client.get(f"/api/integration/configuration/{config_id}/")
        owners = self._team_uuid_set(cur.get("teams")) if isinstance(cur, dict) else set()
        if owners:
            raise ValueError(
                f"refusing to set teams=[] on private configuration {config_id!r} "
                f"(owned by {len(owners)} team(s)): that makes it public. "
                "Pass allow_public=True if that is intended."
            )

    def _verify_teams_saved(self, config_id: str, sent: list[str], echo: Any) -> None:
        """Raise unless the saved owner teams equal ``sent`` (echo first, then a GET)."""
        rec = echo if isinstance(echo, dict) and "teams" in echo else None
        if rec is None:
            got = self.client.get(f"/api/integration/configuration/{config_id}/")
            rec = got if isinstance(got, dict) and "teams" in got else None
        if rec is None:
            return  # the appliance reported no teams at all; nothing to compare
        want, have = self._team_uuid_set(sent), self._team_uuid_set(rec["teams"])
        if want != have:
            raise ValueError(
                f"configuration {config_id!r}: the appliance saved teams {sorted(have)!r} but "
                f"{sorted(want)!r} were sent. It silently drops teams it does not accept "
                "(send /api/3/teams/<uuid> IRIs); check the configuration's visibility."
            )

    def create_configuration(
        self,
        connector: str,
        config: dict[str, Any],
        *,
        name: str,
        version: str | None = None,
        default: bool = False,
        config_id: str | None = None,
        agent: str | None = None,
        teams: list[str] | None = None,
        validate: bool = True,
        autofill: bool = True,
        refuse_unknown: bool | None = None,
        exist_ok: bool = False,
        refresh: bool = True,
    ) -> ConnectorConfig:
        """Create (or update) a connector configuration -- write its credentials.

        Persists a named configuration for ``connector`` via
        ``POST /api/integration/configuration/`` (the same endpoint the UI's
        connector-config form uses). ``config`` is the connector's own field
        map -- for ``fortinet-fortisiem`` that's
        ``{"server", "username", "password", "organization", "verify_ssl"}``;
        inspect :meth:`definition` (its ``config_schema``) for any connector's
        fields. Secrets (e.g. ``password``) are encrypted server-side, so always
        create configs through this API rather than writing the table directly.

        Args:
            connector: connector *name* (e.g. ``"fortinet-fortisiem"``).
            config: the connector's configuration field values.
            name: a label for this configuration (required; what the UI shows).
            version: connector version; resolved from an already-configured
                connector when omitted. Pass it explicitly the first time a
                connector is configured (``resolve_version`` only sees
                already-configured connectors). If invalid, the appliance falls
                back to the latest installed version.
            default: mark this the connector's default configuration. Mind the
                ``config_id`` case below: the write replaces the whole row, so
                ``default=False`` (the default) on an existing row's id CLEARS
                its default flag -- for a plain update that keeps the flag, use
                :meth:`update_configuration` (whose ``default=None`` preserves
                it) or :meth:`upsert_configuration`.
            config_id: reuse a specific UUID -- passing an existing config's id
                **updates** that configuration instead of creating a new one
                (the endpoint upserts on ``config_id``); omit to mint a new one.
            agent: run the connector on a remote *agent* -- its name (unique),
                ``agentId`` or uuid; the configuration is attached to that
                agent's own install of the connector. Omit to use
                the appliance's self-agent.
            teams: owner teams -- names, uuids or ``/api/3/teams/<uuid>`` IRIs;
                omit for a public configuration. A
                configuration with owner teams is *Private* in the UI: only
                members of those teams see it in the connector's page and may
                run actions with it (others get ``CS-INTEGRATION-5``; live-verified
                on 8.0.0). Note ``GET /api/integration/configuration/`` still lists
                it, with its non-secret fields, to anyone with Connectors read.
            validate: structurally check ``config`` against the connector's
                schema first (via :meth:`validate_config`) and raise on a missing
                required field -- turns the server's opaque 500 into a clear
                error. Pass ``False`` to skip (default ``True``).
            autofill: fill any schema-defaulted fields ``config`` omits -- including
                the ``onchange``-revealed sub-fields that are otherwise required
                only at *playbook runtime* (see :meth:`default_config`). Your
                explicit values always win. Pass ``False`` to send ``config``
                verbatim (default ``True``).
            refuse_unknown: guard against keys the appliance would silently
                drop (a typo'd name saves "successfully" while the real field
                keeps its previous value). ``None`` (default) defers to
                ``validate``: validated writes refuse keys no schema branch
                declares, and inactive-``onchange``-branch keys (stale fields
                from before a select was switched) only warn, so
                read-modify-write of real rows keeps working. ``True`` /
                ``False`` set the stance explicitly and imply
                ``validate=True`` (the gate needs the schema); ``False``
                always warns but writes.
            exist_ok: when ``True``, if a configuration with the same ``name``
                already exists for this connector/agent pair, delegate to
                :meth:`upsert_configuration` instead of raising
                :exc:`~pyfsr.exceptions.ConfigurationExistsError` (default ``False``).
            refresh: drop the cached configured-connector listing afterwards so
                the new config is visible to :meth:`resolve_config` etc.
                (default ``True``).

        The integer ``connector`` id the endpoint requires (a name-only body
        500s) is resolved automatically from ``connector``.

        Returns:
            The persisted configuration record (including its ``config_id``).

        Raises:
            ValueError: if the connector isn't installed or ``version`` can't be
                resolved.
            ConfigValidationError: when ``validate=True`` and the configuration
                fails structural validation (missing required fields, invalid
                option values, or wrong field types). Includes field-level error
                details so callers can programmatically handle them.
            ConfigurationExistsError: when ``exist_ok=False`` (the default) and
                the server rejects the write with a unique constraint violation
                on ``(name, connector, agent)``.

        Example::

            cfg = client.connectors.create_configuration(
                "fortinet-fortisiem",
                {"server": "siem.example.com", "username": "api-user", "password": "<password>"},
                name="prod",
                default=True,
            )
            print(cfg.config_id)
        """
        version = version or self.resolve_version(connector)
        if not version:
            raise ValueError(f"{connector!r} version unknown (not yet configured); pass version=")
        agent = self._agent_id(agent)
        connector_id = self._install_id(connector, version, agent)
        if connector_id is None:
            raise ValueError(
                f"{connector!r} {version} is not installed on agent {agent!r}; install it there "
                "first (client.agents.install_connector)"
                if agent
                else f"{connector!r} is not installed; install it before configuring "
                "(client.connectors.install(name, version))"
            )
        if config_id and agent:
            # The endpoint upserts on config_id, so an id that already belongs to another agent's
            # configuration silently MOVES it to this agent (live-verified on 8.0.1, Mantis 1381379): the other agent
            # loses its configuration and every playbook step naming it runs here instead.
            held = next(
                (c for c in self.list_configurations(page_size=1000) if c.config_id == config_id),
                None,
            )
            if held is not None and held.agent and held.agent != agent:
                raise ValueError(
                    f"config_id {config_id} is already the configuration {held.name!r} on agent {held.agent}; "
                    f"creating it for agent {agent} would move it there and take it away from that agent. "
                    "Omit config_id for a new configuration, or delete the old one first if moving it is intended."
                )
        self._refuse_foreign_ciphertext(connector, config)

        if refuse_unknown is not None:
            validate = True  # an explicit stance implies the schema check the gate needs
        if autofill:
            config = self._materialize_config(self.config_schema(connector, version=version), config)
        if validate:
            check = self.validate_config(connector, config, version=version)
            if not check.valid:
                # Convert to the new ConfigValidationError with structured errors
                msg = _format_validation_error(connector, check)
                raise ConfigValidationError(msg, errors=check.errors)
            self._gate_unknown_config_keys(connector, version, check, refuse_unknown=refuse_unknown)
        body: dict[str, Any] = {
            "connector": connector_id,
            "connector_name": connector,
            "connector_version": version,
            "name": name,
            "default": default,
            "config": config,
        }
        if config_id is not None:
            body["config_id"] = config_id
        if agent is not None:
            body["agent"] = agent
        if teams is not None:
            body["teams"] = self._team_iris(teams)
        try:
            resp = self.client.post("/api/integration/configuration/", data=body)
        except APIError as e:
            # Catch unique constraint violations and offer exist_ok hint
            error_msg = (e.message or "").lower()
            if "unique" in error_msg and ("name" in error_msg or "must" in error_msg):
                if not exist_ok:
                    raise ConfigurationExistsError(connector, name, response=e.response, error_type=e.error_type) from e
                # exist_ok=True: delegate to upsert
                return self.upsert_configuration(
                    connector,
                    config,
                    name=name,
                    version=version,
                    default=default,
                    agent=agent,
                    teams=teams,
                    validate=False,  # already validated
                    autofill=False,  # already autofilled
                )
            raise
        if refresh:
            self.clear_cache()
        raw = resp if isinstance(resp, dict) else {"result": resp}
        return ConnectorConfig.model_validate(raw)

    def update_configuration(
        self,
        connector: str,
        config_id: str,
        config: dict[str, Any],
        *,
        name: str,
        version: str | None = None,
        default: bool | None = None,
        agent: str | None = None,
        teams: list[str] | None = None,
        allow_public: bool = False,
        validate: bool = True,
        autofill: bool = True,
        refuse_unknown: bool | None = None,
        refresh: bool = True,
    ) -> ConnectorConfig:
        """Update an existing connector configuration by ``config_id``.

        ``PUT /api/integration/configuration/{config_id}/`` (the POST create path
        *rejects* a known ``config_id`` rather than upserting). Use this to
        rotate credentials on a configured connector -- e.g. re-stamp a FortiSIEM
        ``password`` or a refreshed token. ``config`` is sent whole, so include
        every field, not just the changed one.

        A read-modify-write is safe, including for secrets: writes return
        secrets *encrypted at rest*, and the appliance re-encrypts whatever it
        stores on save -- re-sending the encrypted values a read returned keeps
        the plaintext unchanged (the stored ciphertext may legitimately differ
        after the call; same guarantee :meth:`set_default_configuration`
        relies on). Do NOT scrub secret fields to placeholders as a "safety"
        measure: that overwrites live credentials with garbage.

        Like :meth:`create_configuration`, the integer ``connector`` id is
        resolved automatically, and ``config`` is structurally validated first
        unless ``validate=False``.

        Args:
            connector: connector name.
            config_id: the UUID of the configuration to update.
            config: the new connector configuration field values.
            name: the configuration's label.
            version: connector version (resolved if omitted).
            default: ``True`` marks this the connector's default configuration
                (the appliance demotes the previous default). ``False``
                explicitly clears the flag -- if this configuration IS the
                default, playbooks that address the connector by ``config: ""``
                then fail with ``INTEGRATION-12`` until another default exists.
                ``None`` (default) preserves what is stored: the current record
                is read first and its flag re-sent, so a plain credential
                rotation cannot silently strip the default. Explicit
                ``True``/``False`` skips that read and behaves as before.
            agent: run the connector on a remote agent -- name, ``agentId`` or
                uuid (omit to keep existing).
            teams: owner teams -- names, uuids or ``/api/3/teams/<uuid>`` IRIs.
                Omit to keep the current ones; ``[]`` makes it public (refused
                for a private configuration unless ``allow_public=True``). A
                configuration with owner teams is *Private* in the UI: only
                members of those teams see it in the connector's page and may
                run actions with it (others get ``CS-INTEGRATION-5``; live-verified
                on 8.0.0). Note ``GET /api/integration/configuration/`` still lists
                it, with its non-secret fields, to anyone with Connectors read.
            allow_public: permit ``teams=[]`` on a configuration that currently
                has owner teams (default ``False``: raises ``ValueError``).
            validate: structurally check ``config`` against the schema first
                (default ``True``).
            autofill: fill any schema-defaulted fields ``config`` omits (default ``True``).
            refuse_unknown: reject the write when ``config`` has keys no
                schema branch declares (the appliance would silently drop
                them); inactive-onchange-branch keys only warn. ``None``
                (default) defers to ``validate``; ``True``/``False`` imply
                ``validate=True``.
            refresh: drop the cached configured-connector listing afterwards
                (default ``True``).

        Returns:
            The updated :class:`~pyfsr.models.ConnectorConfig`.

        Raises:
            ValueError: if the connector isn't installed or version can't be resolved.
            ConfigValidationError: when ``validate=True`` and the configuration
                fails structural validation.

        Example::

            # Send every field: config is written whole. Re-send secrets as read; do not blank them.
            current = client.connectors.configurations("fortinet-fortisiem")[0]
            client.connectors.update_configuration(
                "fortinet-fortisiem",
                current.config_id,
                {"server": "siem.example.com", "username": "api-user", "password": "<password>"},
                name="prod",
            )
        """
        version = version or self.resolve_version(connector)
        if not version:
            raise ValueError(f"{connector!r} version unknown; pass version=")
        if isinstance(config, str) or not isinstance(config, dict):
            if isinstance(config_id, dict):
                raise TypeError(
                    "update_configuration(connector, config_id, config): did you swap "
                    f"config_id and config? Got config_id={type(config_id).__name__}, "
                    f"config={type(config).__name__} -- config must be the field dict."
                )
            raise TypeError(
                f"config must be a dict of the connector's configuration values, got {type(config).__name__}"
            )
        agent = self._agent_id(agent)
        connector_id = self._install_id(connector, version, agent)
        if connector_id is None:
            raise ValueError(
                f"{connector!r} {version} is not installed on agent {agent!r}"
                if agent
                else f"{connector!r} is not installed"
            )
        self._refuse_location_move(config_id, connector_id, agent)
        self._refuse_foreign_ciphertext(connector, config)
        if refuse_unknown is not None:
            validate = True  # an explicit stance implies the schema check the gate needs
        if autofill:
            config = self._materialize_config(self.config_schema(connector, version=version), config)
        if validate:
            check = self.validate_config(connector, config, version=version)
            if not check.valid:
                msg = _format_validation_error(connector, check)
                raise ConfigValidationError(msg, errors=check.errors)
            self._gate_unknown_config_keys(connector, version, check, refuse_unknown=refuse_unknown)
        if default is None:
            # Preserve the stored default flag: a plain credential rotation must
            # not silently strip the connector's default configuration (live
            # failure mode: after such an update, playbooks that address the
            # connector by ``config: ""`` fail INTEGRATION-12 until the default
            # is restored). An explicit True/False skips this read entirely.
            cur = self.client.get(f"/api/integration/configuration/{config_id}/")
            if not isinstance(cur, dict) or "config" not in cur or cur.get("id") is None or not cur.get("name"):
                raise ValueError(
                    f"configuration {config_id!r} not found on this appliance (the endpoint answers an "
                    f"unknown identifier with an empty 200 rather than a 404); pass default=True/False "
                    f"explicitly to update without this lookup"
                )
            default = bool(cur.get("default"))
        body: dict[str, Any] = {
            "connector": connector_id,
            "connector_name": connector,
            "connector_version": version,
            "name": name,
            "default": default,
            "config_id": config_id,
            "config": config,
        }
        if agent is not None:
            body["agent"] = agent
        if teams is not None:  # omitted, the PUT keeps the current owner teams (live-verified on 8.0.0)
            body["teams"] = self._team_iris(teams)
            if not body["teams"]:
                self._guard_not_going_public(config_id, allow_public=allow_public)
        resp = self.client.put(f"/api/integration/configuration/{config_id}/", data=body)
        if "teams" in body:
            self._verify_teams_saved(config_id, body["teams"], resp)
        if refresh:
            self.clear_cache()
        raw = resp if isinstance(resp, dict) else {"result": resp}
        # NB: FortiSOAR 8.0's PUT echoes the saved row but puts an async
        # op-envelope in ``status`` (``{"status":"finished","message":...}``)
        # instead of 7.x's int active-flag. ``ConnectorConfig.status`` tolerates
        # this (coerced to None) -- see its validator in models/_integration.py.
        return ConnectorConfig.model_validate(raw)

    def _box_key_ids(self) -> set[str]:
        """The key ids this appliance's own stored secrets carry (read from its configurations)."""
        keys: set[str] = set()
        page = 1
        while True:
            try:
                rows = self.list_configurations(page=page, page_size=100)
            except ResourceNotFoundError:  # "Invalid page": the previous page was the last, and exactly full
                return keys
            for row in rows:
                cfg = row.get("config") if isinstance(row, dict) else getattr(row, "config", None)
                keys.update(k for _, k in _ciphertext_fields(cfg or {}))
            if len(rows) < 100:
                return keys
            page += 1

    def _refuse_foreign_ciphertext(self, connector: str, config: dict[str, Any]) -> None:
        """Refuse a config whose secret was encrypted by ANOTHER appliance.

        Reading a configuration returns its secrets encrypted with that box's key. Re-sending them to the SAME
        box is a safe read-modify-write. Sending them to another box is not: the appliance stores the
        ciphertext as-is, cannot decrypt it, and from then on cannot update or delete that configuration
        (both decrypt first), while every connector export on the box fails with HTTP 500 -- which breaks
        Content Hub installs. Seen live: a configuration copied from one lab box to another. Supply the
        plaintext secret (from the vault) instead.
        """
        found = _ciphertext_fields(config)
        if not found:
            return
        own = self._box_key_ids()
        foreign = [(f, k) for f, k in found if k not in own]
        if foreign:
            fields = ", ".join(f"{f} (key {k})" for f, k in foreign)
            raise ValueError(
                f"{connector}: refusing a configuration whose secret was encrypted by another FortiSOAR: "
                f"{fields}. This appliance cannot decrypt it, and once stored the configuration cannot be "
                "updated or deleted and every connector export fails. Pass the plaintext secret (from the "
                "vault), never a value read from another box's configuration."
            )

    def _refuse_location_move(self, config_id: str, connector_id: int, agent: str | None) -> None:
        """Refuse a PUT that would move an existing configuration onto another agent.

        The PUT re-parents the row onto the agent's install (``connector``) but
        keeps its stored ``agent``, so the row belongs nowhere: the healthcheck
        and every playbook step then answer "Could not find a configuration
        matching the id". Create a configuration on the agent instead
        (:meth:`create_configuration` with ``agent=``).
        """
        if not agent:
            return
        row = self._configuration_row(config_id, None)
        current = getattr(row, "agent", None) if row is not None else None
        if current and current != agent:
            raise ValueError(
                f"configuration {config_id} runs on agent {current!r}; update_configuration cannot move it to "
                f"agent {agent!r} (install {connector_id}) -- create a new configuration there instead"
            )

    def _default_candidates(self, connector: str, version: str | None = None) -> list[tuple[str, Any]]:
        """``(installed version, configuration summary)`` for every configuration
        of ``connector`` across its installed versions, or only ``version``.

        Each entry comes from that install's own ``configuration[]``, so the
        version is known for every row even when two installed versions carry
        a configuration of the same name.
        """
        installs = [i for i in self.list_configured() if i.name == connector]
        if version is not None:
            installs = [i for i in installs if i.version == version]
            if not installs:
                raise ValueError(f"{connector!r} version {version!r} is not installed on this appliance")
        return [(i.version or "", c) for i in installs for c in i.configurations]

    def _install_versions(self, connector: str) -> dict[int, str]:
        """Map each installed version's install id to its version string."""
        return {i.id: i.version or "" for i in self.list_configured() if i.name == connector and i.id is not None}

    @staticmethod
    def _describe_default_rows(connector: str, rows: list[tuple[str, Any]]) -> str:
        return ", ".join(f"{c.name or '?'!r} on {v or '?'} ({c.config_id})" for v, c in rows)

    def _resolve_config_id(
        self,
        connector: str,
        config_id: str | None,
        name: str | None,
        version: str | None,
    ) -> str:
        """The uuid of the configuration a default-flag call targets.

        ``config_id`` may also carry a configuration *name* (it is positional),
        which is matched before the identifier is sent as-is. Anything that
        matches no listed configuration is returned unchanged so the
        single-record read in :meth:`_set_default_flag` decides: an unknown
        identifier answers with an empty record, which is refused there.
        """
        if config_id is not None and name is not None:
            raise ValueError("pass config_id or name, not both")
        rows = self._default_candidates(connector, version)
        scope = f" on version {version!r}" if version is not None else ""
        if config_id is None:
            hits = [(v, c) for v, c in rows if name is None or c.name == name]
            if not hits:
                if name is not None:
                    raise ValueError(f"{connector!r} has no configuration named {name!r}{scope}")
                raise ValueError(f"{connector!r} has no configurations{scope} to choose from")
            if len(hits) > 1:
                raise ValueError(
                    f"{connector!r} has {len(hits)} matching configurations "
                    f"({self._describe_default_rows(connector, hits)}); pass config_id= or version= to choose one"
                )
            return hits[0][1].config_id

        hits = [(v, c) for v, c in rows if c.config_id == config_id]
        if not hits:
            hits = [(v, c) for v, c in rows if c.name == config_id]
        if len(hits) > 1:
            raise ValueError(
                f"{connector!r} has {len(hits)} configurations named {config_id!r} "
                f"({self._describe_default_rows(connector, hits)}); pass the config_id"
            )
        if hits:
            return hits[0][1].config_id
        try:
            resolved = self.resolve_config(connector, config_id, include_agents=False)
        except ConnectorConfigNotFoundError:
            resolved = None
        return resolved or config_id

    def _set_default_flag(
        self,
        connector: str,
        config_id: str,
        *,
        default: bool,
        version: str | None = None,
        refresh: bool = True,
    ) -> ConnectorConfig:
        """Read one configuration and re-send it verbatim with ``default`` changed.

        The shared read-then-PUT behind :meth:`set_default_configuration` and
        :meth:`clear_default_configuration`. Every field of the stored record is
        echoed back exactly as the appliance holds it; ``default`` is the only
        value that differs. ``version`` refuses a configuration that belongs to
        another installed version of ``connector``.

        Clearing a configuration that is already not the default sends nothing.
        """
        cur = self.client.get(f"/api/integration/configuration/{config_id}/")
        if not isinstance(cur, dict) or "config" not in cur:
            raise ValueError(f"configuration {config_id!r} not found on this appliance")
        action = "promote" if default else "clear"

        # An identifier the endpoint does not recognise is answered with 200 and
        # an EMPTY record rather than a 404 -- `name` is '', `config` is empty,
        # and the `id` key is absent. Live-verified on two 8.0.0 appliances,
        # including for an identifier that matches nothing at all.
        #
        # `"config" not in cur` above does not catch that: the shell carries the
        # key. Re-sending the shell PUTs `name: ""` and an empty `config` over a
        # live configuration -- the credential wipe this method exists to
        # prevent -- so the emptiness itself has to be the check.
        if cur.get("id") is None or not cur.get("name"):
            raise ValueError(
                f"refusing to {action} {config_id!r}: the appliance returned an empty "
                f"configuration record for it. The endpoint keys on the configuration "
                f"uuid or numeric id and answers an unknown identifier with an empty "
                f"200 rather than a 404 -- pass name= for a lookup by name."
            )

        installed = self._install_versions(connector).get(cur.get("connector"))
        if version is not None and installed != version:
            raise ValueError(
                f"configuration {config_id!r} belongs to {connector!r} version {installed!r}, not {version!r}"
            )
        if not default and not cur.get("default"):
            return ConnectorConfig.model_validate(cur)

        stored = cur.get("config") or {}
        # Some responses substitute the literal string "NULL" for a stored
        # secret rather than echoing it -- create_configuration's POST response
        # always does. Re-sending that sentinel would write the four characters
        # N-U-L-L over a live credential: the exact wipe this method exists to
        # prevent. The single-record GET returns the real encrypted value on
        # 8.0.0, so this is a guard on an unexpected shape, not the normal path.
        masked = sorted(k for k, v in stored.items() if v == "NULL")
        if masked:
            raise ValueError(
                f"refusing to {action} {config_id!r}: the appliance returned the "
                f"'NULL' secret sentinel for {', '.join(masked)}, so re-sending this "
                f"config would overwrite the stored credential. Set the default in "
                f"the UI, or re-send the real values via update_configuration(default={default})."
            )

        body: dict[str, Any] = {
            "connector": cur.get("connector"),
            "connector_name": connector,
            # The record's own version first; the install it points at next. The
            # newest installed version is only a last resort: with two versions
            # side by side it would mislabel an older version's configuration.
            "connector_version": cur.get("connector_version") or installed or self.resolve_version(connector),
            "name": cur.get("name"),
            "default": default,
            "config_id": config_id,
            "config": cur.get("config"),
        }
        if cur.get("teams"):
            # Same trap as agent: re-send the owners (as IRIs) so the PUT cannot reset them.
            body["teams"] = self._team_iris(list(cur["teams"]))
        if cur.get("agent"):
            # A connector bound to a remote agent loses that binding if the PUT
            # omits it, which silently moves execution back to the self-agent.
            body["agent"] = cur["agent"]
        resp = self.client.put(f"/api/integration/configuration/{config_id}/", data=body)
        if refresh:
            self.clear_cache()
        raw = resp if isinstance(resp, dict) else {"result": resp}
        return ConnectorConfig.model_validate(raw)

    def set_default_configuration(
        self,
        connector: str,
        config_id: str | None = None,
        *,
        name: str | None = None,
        version: str | None = None,
        refresh: bool = True,
    ) -> ConnectorConfig:
        """Mark an existing configuration the connector's default, changing nothing else.

        There is no flag-only route: the API only exposes
        ``PUT /api/integration/configuration/{config_id}/``, which replaces the
        whole record. Doing that by hand is how credentials get wiped -- the
        connector listing returns ``config: null`` (the field map is only on the
        single-record GET), so a caller who builds the body from the listing
        PUTs an empty ``config`` over live secrets. This reads the current
        record first and re-sends it verbatim with ``default=True``.

        ``validate``/``autofill`` are deliberately NOT applied. The stored
        ``config`` is already whatever the appliance accepted, and secrets come
        back encrypted at rest; materializing it against the schema would
        rewrite fields this call has no business touching.

        The appliance re-encrypts secrets on save, so the stored ciphertext for
        a field like ``api_key`` legitimately DIFFERS after this call while the
        plaintext is unchanged -- do not read that as corruption. Verified on a
        live 8.0.0 appliance: a FortiGate configuration that could not be
        health-checked (``Could not find a configuration matching the id
        get_default_config or the default configuration``) reported
        ``Available`` afterwards, with the upstream still reachable.

        Setting a default does not clear the default on other configurations of
        the same connector. If two end up flagged, the connector fails with
        ``INTEGRATION-13``; see :meth:`find_default_conflicts` and
        :meth:`resolve_default_conflict`.

        Args:
            connector: connector machine name, e.g. ``"fortigate-firewall"``.
            config_id: the configuration to promote. Omit when the connector has
                exactly one configuration and it should be the default. A
                configuration name is also accepted here, as it is positional.
            name: select the configuration by its label instead of ``config_id``.
            version: restrict the choice to one installed version of
                ``connector``. Needed when two versions have a configuration of
                the same name. With ``config_id``, the configuration must belong
                to that version.
            refresh: drop the cached configured-connector listing afterwards.

        Returns:
            The updated :class:`~pyfsr.models.ConnectorConfig`.

        Raises:
            ValueError: if the connector isn't installed (or ``version`` isn't),
                if neither ``config_id`` nor ``name`` is given and the connector
                has zero or more than one configuration in scope, if ``name``
                matches no configuration or more than one, or if the appliance
                answers the lookup with an empty configuration record. That last
                case is why the check exists: the endpoint keys on the
                configuration uuid or numeric id, and answers an identifier it
                does not recognise -- a configuration *name*, or a string
                matching nothing at all -- with ``200`` and a blank record rather
                than a ``404``. Re-sending that record would write an empty
                ``name`` and ``config`` over live credentials.

        Example::

            # Reads the record first and re-sends it with default=True; nothing else changes.
            client.connectors.set_default_configuration("fortinet-fortisiem", name="prod")
        """
        target = self._resolve_config_id(connector, config_id, name, version)
        return self._set_default_flag(connector, target, default=True, version=version, refresh=refresh)

    def clear_default_configuration(
        self,
        connector: str,
        config_id: str | None = None,
        *,
        name: str | None = None,
        version: str | None = None,
        refresh: bool = True,
    ) -> ConnectorConfig:
        """Unset a configuration's default flag, changing nothing else.

        The inverse of :meth:`set_default_configuration`, with the same
        read-then-re-send: the record is read and PUT back verbatim with
        ``default=False``, so credentials, teams and the agent binding are kept.
        A configuration that is not the default already is returned unchanged
        without a write.

        Args:
            connector: connector machine name.
            config_id: the configuration to unset. A configuration name is also
                accepted, as it is positional.
            name: select the configuration by its label instead of ``config_id``.
            version: restrict the choice to one installed version of
                ``connector``; with ``config_id``, the configuration must belong
                to that version.
            refresh: drop the cached configured-connector listing afterwards.

        Returns:
            The updated :class:`~pyfsr.models.ConnectorConfig`.

        Raises:
            ValueError: for the same selection and empty-record reasons as
                :meth:`set_default_configuration`.

        Example::

            client.connectors.clear_default_configuration("fortinet-fortisiem", name="prod")
        """
        target = self._resolve_config_id(connector, config_id, name, version)
        return self._set_default_flag(connector, target, default=False, version=version, refresh=refresh)

    def find_default_conflicts(self, connector: str | None = None) -> list[DefaultConflict]:
        """Connectors with more than one configuration flagged default. Read-only.

        Two defaults for one connector name are the ``INTEGRATION-13`` precondition:
        the runtime cannot choose which configuration an operation with no
        explicit config should use, so every such operation fails. The flags
        can sit on two installed versions of the same connector, or on two
        configurations of one version. Both are reported.

        Scope: the hub's own installs (each install's ``configuration[]`` from the
        connector listing). Configurations bound to a remote agent are not listed
        here; see :meth:`configurations_by_location`.

        Args:
            connector: check only this connector name. ``None`` checks every
                installed connector.

        Returns:
            One :class:`DefaultConflict` per connector with two or more defaults,
            sorted by connector name. Empty when there is no conflict.

        Example::

            for conflict in client.connectors.find_default_conflicts():
                print(conflict)  # two defaults make INTEGRATION-13 fail every operation
        """
        flags: dict[str, list[DefaultFlag]] = {}
        for inst in self.list_configured(refresh=True):
            if not inst.name or (connector is not None and inst.name != connector):
                continue
            for cfg in inst.configurations:
                if cfg.default:
                    flags.setdefault(inst.name, []).append(
                        DefaultFlag(inst.name, inst.version or "", cfg.config_id or "", cfg.name)
                    )
        return [DefaultConflict(name, tuple(found)) for name, found in sorted(flags.items()) if len(found) > 1]

    def resolve_default_conflict(
        self,
        connector: str,
        keep_version: str,
        *,
        keep_config: str | None = None,
        dry_run: bool = True,
    ) -> DefaultConflictPlan:
        """Leave one configuration as the connector's default and unset every other.

        The configuration to keep is the single default on ``keep_version``, or
        the one ``keep_config`` names (a uuid or a name on that version). Every
        other default-flagged configuration of ``connector``, on any version, is
        cleared with :meth:`clear_default_configuration`'s read-then-re-send. If
        ``keep_config`` is not the default yet it is promoted first, so the
        connector is never left with no default in between.

        Args:
            connector: connector machine name.
            keep_version: the installed version whose default stays.
            keep_config: the configuration on ``keep_version`` to keep. Needed
                when that version has more than one default.
            dry_run: ``True`` (the default) only builds and returns the plan;
                ``False`` applies it.

        Returns:
            The :class:`DefaultConflictPlan`. Its ``applied`` flag is set when the
            writes were sent.

        Raises:
            ValueError: if ``keep_version`` is not installed, if it has no default
                or several and ``keep_config`` does not pick one, or if
                ``keep_config`` matches no configuration on that version.

        Example::

            plan = client.connectors.resolve_default_conflict("fortinet-fortisiem", "6.1.0")  # dry run
            if plan.applied is False:
                client.connectors.resolve_default_conflict("fortinet-fortisiem", "6.1.0", dry_run=False)
        """
        installs = self.list_configured(name=connector)
        keep_installs = [i for i in installs if i.version == keep_version]
        if not keep_installs:
            raise ValueError(f"{connector!r} version {keep_version!r} is not installed on this appliance")
        on_keep = [
            DefaultFlag(connector, keep_version, c.config_id or "", c.name) for c in keep_installs[0].configurations
        ]
        all_defaults = [
            DefaultFlag(connector, i.version or "", c.config_id or "", c.name)
            for i in installs
            for c in i.configurations
            if c.default
        ]
        if keep_config is None:
            kept_defaults = [f for f in all_defaults if f.version == keep_version]
            if len(kept_defaults) != 1:
                raise ValueError(
                    f"{connector!r} version {keep_version!r} has {len(kept_defaults)} default configurations; "
                    f"pass keep_config= to choose which one stays the default"
                )
            keep = kept_defaults[0]
        else:
            matches = [f for f in on_keep if keep_config in (f.config_id, f.name)]
            if len(matches) != 1:
                raise ValueError(f"{connector!r} version {keep_version!r} has no configuration {keep_config!r}")
            keep = matches[0]

        set_keep = all(f.config_id != keep.config_id for f in all_defaults)
        clear = tuple(f for f in all_defaults if f.config_id != keep.config_id)
        plan = DefaultConflictPlan(connector=connector, keep=keep, set_keep=set_keep, clear=clear)
        if dry_run or (not set_keep and not clear):
            return plan
        if set_keep:
            self._set_default_flag(connector, keep.config_id, default=True, version=keep.version, refresh=False)
        for flag in clear:
            self._set_default_flag(connector, flag.config_id, default=False, version=flag.version, refresh=False)
        self.clear_cache()
        return replace(plan, applied=True)

    def delete_configuration(
        self, config_id: str, *, refresh: bool = True, timeout: float = 30.0, interval: float = 2.0
    ) -> None:
        """Delete a connector configuration by id
        (``DELETE /api/integration/configuration/{config_id}/``).

        The trailing slash is mandatory -- without it the gateway rejects the
        call with ``403 Could not validate HMAC fingerprint``.

        Example::

            # Destructive: removes the configuration and its stored credentials.
            client.connectors.delete_configuration("<config-uuid>")
        """
        self.client.delete(f"/api/integration/configuration/{config_id}/")
        if refresh:
            self.clear_cache()
        # The box can answer the DELETE without removing anything (seen for an agent-bound configuration on 8.0.1):
        # read it back so a caller never goes on believing it is gone.
        # An agent-bound configuration is removed asynchronously (gone within seconds), so wait before judging.
        deadline = time.monotonic() + timeout
        while True:
            survivors = [c for c in self.list_configurations(page_size=1000) if c.config_id == config_id]
            if not survivors or time.monotonic() >= deadline:
                break
            time.sleep(interval)
        if survivors:
            raise APIError(
                f"configuration {config_id} ({survivors[0].name}) is still on the box after the DELETE"
                + (f"; it is bound to agent {survivors[0].agent}" if getattr(survivors[0], "agent", None) else "")
            )

    # --------------------------------------------------------- connector studio
    # The Connector Studio development workspace: list checked-out connectors,
    # open one for editing, read/write its source files, then publish to land
    # the changes on the running appliance. ``entity_id`` is the dev-workspace
    # entity id (from :meth:`dev_list`), not the integer install id.
    _DEV_BASE = "/api/integration/connector/development/entity"

    def dev_list(self) -> list[dict[str, Any]]:
        """List connectors checked out into the Connector Studio dev workspace.

        .. warning::
            **Broken on 8.0.0** (live-verified): the workspace-list route answers
            ``405 Method "GET" not allowed``, and ``POST`` with an empty body
            500s -- the request the Connector Studio UI actually makes for this
            listing was never captured, so the working shape is unknown. Dev
            twins do show up in the installed-connectors catalog with
            ``development: true`` (live-verified while a twin existed), but no
            server-side filter for them was found.

        ``entity_id`` for :meth:`dev_edit`/:meth:`dev_read_file` comes from this
        listing -- the dev-workspace entity id, not the integer install id.

        Example::

            for entity in client.connectors.dev_list():
                print(entity["id"], entity.get("name"))
        """
        resp = self.client.get(f"{self._DEV_BASE}/") or {}
        if isinstance(resp, dict) and resp.get("data"):
            return resp["data"]
        return extract_members(resp)

    def dev_edit(self, entity_id: str) -> DevWorkspace:
        """Open a dev-workspace connector for editing (Studio's *Edit* action).

        ``POST .../entity/{id}/`` with ``{"edit_repo_connector": true}``. Returns
        the entity's full operations + configuration schema + file tree. Follow
        with :meth:`dev_read_file`/:meth:`dev_write_file`, then :meth:`dev_publish`.

        Returns a typed :class:`~pyfsr.models.DevWorkspace` -- the twin's
        connector record plus the editor ``data`` bundle and the workspace
        ``tree`` (live-verified on 8.0.0: the record's ``id`` is the dev
        entity id and ``development`` is ``True``). The ``xpath`` values inside
        ``workspace.tree`` are what :meth:`dev_read_file` takes.

        Example::

            workspace = client.connectors.dev_edit("<entity-id>")  # operations, schema and file tree
        """
        resp = self.client.post(f"{self._DEV_BASE}/{entity_id}/", data={"edit_repo_connector": True})
        return DevWorkspace.model_validate(resp if isinstance(resp, dict) else {})

    def dev_read_file(self, entity_id: str, xpath: str) -> DevFileContent:
        """Read one source file from a dev-workspace connector.

        ``POST .../entity/{id}/files/`` with ``{"xpath": ...}``. ``xpath`` is
        relative to the connector's dev-workspace root and starts with
        ``/<name>_<vtag>_dev/...``. Returns the file payload as a typed
        :class:`~pyfsr.models.DevFileContent` (``file.file_content`` /
        ``file["fileContent"]`` -- the live-captured shape is that single key;
        take the exact ``xpath`` from the workspace's ``tree``, not a guessed
        layout -- a wrong path answers ``Cannot read file: <resolved path>``).

        Example::

            file = client.connectors.dev_read_file("<entity-id>", "/<name>_<vtag>_dev/connector.py")
        """
        resp = self.client.post(f"{self._DEV_BASE}/{entity_id}/files/", data={"xpath": xpath})
        return DevFileContent.model_validate(resp if isinstance(resp, dict) else {})

    def dev_write_file(self, entity_id: str, file_data: dict[str, Any]) -> DevFileWriteResult:
        """Write one source file in a dev-workspace connector (Studio *Save*).

        ``PUT .../entity/{id}/files/`` with ``{"fileData": ...}``. ``file_data``
        is the editor's file object (path + contents). Saved changes are staged
        in the workspace and do **not** affect playbook execution until
        :meth:`dev_publish` is called.

        Returns a typed :class:`~pyfsr.models.DevFileWriteResult` --
        ``status`` (``"Success"``) plus the refreshed workspace ``tree``
        (live-captured shape).

        Example::

            client.connectors.dev_write_file(
                "<entity-id>",
                {"path": "/<name>_<vtag>_dev/connector.py", "contents": "<new source>"},
            )  # staged only; see dev_publish()
        """
        resp = self.client.put(f"{self._DEV_BASE}/{entity_id}/files/", data={"fileData": file_data})
        return DevFileWriteResult.model_validate(resp if isinstance(resp, dict) else {})

    def dev_publish(
        self,
        entity_id: str,
        *,
        replace: bool = False,
        discard: bool = False,
        refresh: bool = True,
    ) -> InstalledConnector:
        """Publish a dev-workspace connector onto the running appliance.

        ``POST .../entity/{id}/publish/``. Lands the workspace contents into the
        live installed-connectors area and refreshes the integrations service so
        subsequent playbook runs pick up the new code immediately. ``replace``
        overwrites an existing installed version of the same name + version.
        ``discard`` controls the dev-workspace twin's lifecycle (not whether
        edits are published). This is also the supported escape hatch when a
        same-version tgz upload left stale code cached in the integrations
        service (the standard ``$replace=true`` install path does not refresh it).

        Returns the published connector record as a typed
        :class:`~pyfsr.models.InstalledConnector` (live-captured shape).

        .. warning::
            Live-verified on 8.0.0: a ``publish`` with ``discard=True`` can fail
            with an ini-parse error *after* already replacing the install (the
            install row is re-created), and :meth:`dev_delete`'s ``DELETE`` is
            refused (405) -- so a failed publish can leave the twin behind
            despite the discard intent. Verify the outcome on the box.

        Example::

            # Publishes onto the live appliance; playbook runs pick up the new code.
            client.connectors.dev_publish("<entity-id>", replace=True)
        """
        resp = self.client.post(
            f"{self._DEV_BASE}/{entity_id}/publish/",
            data={"replace": replace, "discard": discard},
        )
        if refresh:
            self.clear_cache()
        return InstalledConnector.model_validate(resp if isinstance(resp, dict) else {})

    def dev_delete(self, entity_id: str, *, refresh: bool = True) -> None:
        """Delete a dev-workspace connector twin (Studio *discard*).

        ``DELETE .../entity/{id}/``. Use to tear down an orphaned ``_dev``
        workspace left by a failed :meth:`dev_publish` -- an unreadable file in
        an orphaned ``_dev`` dir can wedge DAS's HA file-sync, so cleanup matters.

        .. warning::
            **Broken on 8.0.0** (live-verified): the route answers
            ``405 Method "DELETE" not allowed`` -- the twin teardown the UI uses
            was never captured. Until the working request is found, a leftover
            twin can only be cleared by a successful
            :meth:`dev_publish` (``discard=True`` destroys it server-side) --
            which itself can fail (see that warning).

        Example::

            client.connectors.dev_delete("<entity-id>")  # discards an orphaned _dev workspace
        """
        self.client.delete(f"{self._DEV_BASE}/{entity_id}/")
        if refresh:
            self.clear_cache()

    # ------------------------------------------------------------- export
    def export(self, connector: str, dest: str | None = None) -> str:
        """Download an installed connector's ``.tgz`` (the Connectors page *Download*).

        ``GET /api/integration/connector/development/entity/{install_id}/export/?format=json``
        -- the same call the UI makes; the response body is the raw gzip archive.
        The numeric id in the path is the connector's **integer install id**
        (:meth:`resolve_connector_id`), the same id the Connector Studio dev
        workspace uses. The server does not negotiate binary ``Accept`` values
        here (``application/octet-stream`` answers 406), so no ``Accept``
        override is sent.

        Args:
            connector: the connector's machine name as installed (e.g.
                ``fortinet-fortiguard-outbreak``).
            dest: filesystem path to write the ``.tgz`` to. A directory gets
                the archive appended to it. ``None`` (or an empty string)
                defaults to ``<name>-<version-with-underscores>.tgz`` in the
                current directory -- the one-dot filename convention
                :meth:`install_from_file` needs to re-install the bundle.

        Returns:
            The path the archive was written to.

        Raises:
            ValueError: ``connector`` is not installed on the appliance.

        Example::

            path = client.connectors.export("fortinet-fortiguard-outbreak", dest="./bundles")
            print(path)
        """
        connector_id = self.resolve_connector_id(connector)
        if connector_id is None:
            raise ValueError(f"{connector!r} is not installed")
        response = self.client.request(
            "GET",
            f"{self._DEV_BASE}/{connector_id}/export/",
            params={"format": "json"},
        )
        version = self.resolve_version(connector)
        default_name = f"{connector}-{version.replace('.', '_')}.tgz" if version else f"{connector}.tgz"
        dest_path = Path(dest) if dest else Path(default_name)
        if dest_path.is_dir():
            dest_path = dest_path / default_name
        dest_path.write_bytes(response.content)
        return str(dest_path)

    def republish(self, connector: str, *, replace: bool = True, discard: bool = True) -> RepublishResult:
        """Recycle the integrations workers onto a connector's installed code.

        A same-version ``$replace`` tgz install (only reachable with the unsafe
        ``on_existing_version="allow"``; see :meth:`install_from_file`) writes the
        new files but does **not** refresh the long-lived integrations uwsgi
        workers, so they keep serving the previously-imported module object
        from ``sys.modules`` (the "ghost bytecode" bug: a request randomly hits a
        stale worker and same-named-module edits silently don't take). This is the
        supported, SSH-free recycle: open the installed connector in the Connector
        Studio dev workspace (cloning the current installed state), then publish
        that twin back -- which copies it into the live dir **and** touches the dev
        config ini, recycling every worker within ~5s.

        ``discard`` makes a *successful* publish destroy the dev twin server-side
        so no orphan ``_dev`` dir is left; on a publish failure the twin is
        deleted explicitly here (an unreadable file in an orphaned ``_dev`` can
        wedge HA file-sync). ``replace`` overwrites the same name+version.

        Not part of a release flow. A release installs a new version (see
        :meth:`install_from_file`, ``on_existing_version="bump_patch"``). This
        recycle only exists for the unsafe ``on_existing_version="allow"`` install.
        Returns a typed
        :class:`~pyfsr.models.RepublishResult` (``ok``/``dev_id``;
        dict-compatible).

        Raises ``ValueError`` if ``connector`` isn't installed, or re-raises the
        publish error (after cleaning up the twin) if the publish itself fails.

        Warning: the Connector Studio publish rewrites the installed info.json
        without ``publisher``, ``cs_approved`` and ``ingestion_supported``, so a
        connector that supports Data Ingestion drops out of the wizard's
        connector list (:meth:`ingestion_sources`). A ``RuntimeWarning`` is
        emitted when ``connector`` is currently an ingestion source. Ship a
        new version with :meth:`install_from_file` or :meth:`install_from_dir`
        instead.

        Example::

            # Only after an unsafe on_existing_version="allow" install (not a release step)
            client.connectors.republish("code-snippet", replace=True)
        """
        connector_id = self.resolve_connector_id(connector)
        if connector_id is None:
            raise ValueError(f"{connector!r} is not installed")
        if self._is_ingestion_source(connector):
            warnings.warn(
                f"republish({connector!r}) removes ingestion_supported, publisher and cs_approved from the "
                "installed connector, so it disappears from the Data Ingestion connector list. Install a "
                "patch-bumped version with install_from_file() instead, or file-install again afterwards.",
                RuntimeWarning,
                stacklevel=2,
            )
        # Entering edit mode clones the installed tree into the dev workspace.
        dev = self.dev_edit(connector_id)
        dev_id = dev.get("id")
        # Defensive: edit-mode sometimes echoes the installed id rather than the
        # twin's -- find the real dev twin (development=true) by name.
        if dev_id == connector_id or not dev.get("development"):
            twin = next(
                (m for m in self.dev_list() if m.get("name") == connector and m.get("development")),
                None,
            )
            dev_id = (twin or {}).get("id", dev_id)
        if not dev_id:
            raise RuntimeError(f"could not resolve the dev-workspace twin for {connector!r}")
        try:
            self.dev_publish(dev_id, replace=replace, discard=discard)
        except Exception:
            # Publish didn't run its discard (failed/timed out) -- delete the twin
            # explicitly so no `_dev` dir is left to wedge HA file-sync.
            try:
                self.dev_delete(dev_id)
            except Exception:  # noqa: BLE001 -- best-effort teardown
                pass
            raise
        return RepublishResult(ok=True, dev_id=dev_id)

    def _is_ingestion_source(self, connector: str) -> bool:
        """True when ``connector`` is in :meth:`ingestion_sources`; False if the
        list can't be read (the check only decides whether to warn)."""
        try:
            return any(getattr(row, "name", None) == connector for row in self.ingestion_sources())
        except Exception:  # noqa: BLE001 -- advisory check, never blocks a republish
            return False

    def _find_configuration_by_name(
        self, connector: str, name: str, *, agent: str | None = None
    ) -> dict[str, Any] | None:
        """The connector's configuration row matching ``name`` (carrying
        ``config_id`` + ``agent``), or ``None``.

        Reads :meth:`connector_detail` first. That view only lists the
        configurations of the appliance's OWN install of the connector: a
        configuration bound to a remote agent lives under the agent's install,
        which has a different connector id, so it is invisible there. Missing it
        made :meth:`upsert_configuration` re-create an agent-bound config and
        fail on the uniqueness check. So a miss falls back to the configuration
        endpoint's name filter, keeping only rows whose install id resolves to
        this connector (and, when given, this ``agent``).
        """
        try:
            detail = self.connector_detail(connector)
        except ValueError:
            detail = {}
        for row in detail.get("configuration") or []:
            if row.get("name") == name and (agent is None or row.get("agent") == agent):
                return row
        # Walk every page of the name filter: a config past page 1 (more than
        # ``page_size`` configs share the name across agents) must still be found.
        page_size = 100
        page = 1
        while True:
            rows = self.list_configurations(name=name, page=page, page_size=page_size)
            for cfg in rows:
                row = cfg.model_dump() if hasattr(cfg, "model_dump") else dict(cfg)
                if agent is not None and row.get("agent") != agent:
                    continue
                if row.get("connector") is not None and self._install_name(row["connector"]) == connector:
                    return row
            if len(rows) < page_size:
                return None
            page += 1

    def _own_agent(self, connector: str) -> str | None:
        """The appliance's own agentId as its install of ``connector`` reports it
        (``connector_detail``'s top-level ``agent``), or ``None``."""
        try:
            return self.connector_detail(connector).get("agent")
        except ValueError:
            return None

    def _install_name(self, install_id: int) -> str | None:
        """The connector name of an install id -- an agent's install included."""
        try:
            resp = self.client.post(f"/api/integration/connectors/{install_id}/", data={})
        except Exception:  # noqa: BLE001 -- an unreadable install is simply not a match
            return None
        return resp.get("name") if isinstance(resp, dict) else None

    def code_snippet_allow_imports(
        self, name: str = "code-snippet-imports", *, default: bool = False
    ) -> ConnectorConfig:
        """Save a Code Snippet configuration that allows ``import`` in snippets.

        The default configuration blocks every import but ``json`` ("Import of 're' is not
        allowed. Only modules permitted are: json"). Ticking *Allow Imports* hides
        ``restrict_imports``, which the platform then drops, so only ``allow_imports`` is
        sent. Idempotent (an existing configuration of that ``name`` is updated).

        Example::

            client.connectors.code_snippet_allow_imports("code-snippet-imports")
        """
        return self.upsert_configuration(
            "code-snippet", {"allow_imports": True}, name=name, default=default, autofill=False
        )

    def upsert_configuration(
        self,
        connector: str,
        config: dict[str, Any],
        *,
        name: str,
        version: str | None = None,
        default: bool | None = None,
        agent: str | None = None,
        teams: list[str] | None = None,
        validate: bool = True,
        autofill: bool = True,
        refuse_unknown: bool | None = None,
        healthcheck: bool = False,
    ) -> ConnectorConfig:
        """Create a named configuration, or update it in place if one already
        exists with the same ``name`` -- the idempotent write the UI's *Save*
        button performs, safe to re-run from a deploy script.

        Finds an existing config by ``name`` (via :meth:`connector_detail`) and
        ``PUT``s to its ``config_id`` (preserving the existing ``agent`` unless
        ``agent`` is given), else ``POST``s a new one. Unlike calling
        :meth:`create_configuration` twice -- which 400s on
        ``"name, connector, agent must be unique"`` -- this updates the second
        time. Re-sending the encrypted secrets a read returned is safe -- see
        :meth:`update_configuration`.

        Tolerates the platform's *persisted-despite-500* case: a connector's own
        ``on_add_config`` / ``on_update_config`` hook can raise **after** the row
        is written (e.g. a post-save warmup), surfacing a 500 even though the
        config saved. On a write error this re-fetches by ``name`` and returns the
        row if it landed, rather than failing a re-runnable deploy.

        Args:
            connector: connector name.
            config: the connector's configuration field values.
            name: a label for this configuration (required).
            version: connector version (resolved if omitted).
            default: ``True`` marks it the connector's default configuration;
                ``False`` explicitly clears the flag on an existing row (a
                default-holding configuration losing it breaks ``config: ""``
                steps with ``INTEGRATION-12``). ``None`` (default) preserves
                what is stored when updating an existing configuration; a NEW
                configuration is created non-default.
            agent: run the connector on a remote agent -- name, ``agentId`` or
                uuid (omit for self-agent).
            teams: owner teams (names, uuids or IRIs) that make it Private; see
                :meth:`create_configuration`. Omit to keep an existing row's teams.
            validate: structurally check ``config`` against the schema first
                (default ``True``).
            autofill: fill any schema-defaulted fields ``config`` omits,
                including onchange-revealed sub-fields (default ``True``).
            refuse_unknown: unknown-key guard, forwarded to
                :meth:`create_configuration` / :meth:`update_configuration`.
                ``None`` (default) defers to ``validate``: validated writes
                refuse keys no schema branch declares, warn on inactive
                ``onchange``-branch keys. ``True``/``False`` imply
                ``validate=True``.
            healthcheck: run :meth:`healthcheck` on the saved configuration. An OAuth connector
                (for example ``azure-active-directory``) only mints and stores its token on the
                first healthcheck, so every action fails "Unauthorized" until one has run.
                The verdict is not raised on; read it with :meth:`healthcheck`.

        Returns:
            The persisted :class:`~pyfsr.models.ConnectorConfig`.

        Raises:
            ValueError: if the connector isn't installed or version can't be resolved.
            ConfigValidationError: when ``validate=True`` and the configuration
                fails structural validation.

        Example::

            cfg = client.connectors.upsert_configuration(
                "fortinet-fortisiem",
                {"server": "siem.example.com", "username": "api-user", "password": "<password>"},
                name="prod",
                default=True,
            )  # safe to re-run: updates the "prod" configuration in place
        """
        version = version or self.resolve_version(connector)
        agent = self._agent_id(agent)
        existing = self._find_configuration_by_name(connector, name, agent=agent)
        keep_agent = agent
        if existing and agent is None:
            keep_agent = existing.get("agent")
            # Every configuration on the appliance's own install carries the
            # appliance's agentId. It is not a registered remote agent, so
            # passing it on made update_configuration raise "no agent named
            # ..." -- and the except below then returned the old row as if the
            # update had landed. Omitted, the row stays on the appliance.
            if keep_agent and keep_agent == self._own_agent(connector):
                keep_agent = None

        def _write() -> ConnectorConfig:
            if existing:
                return self.update_configuration(
                    connector,
                    existing.get("config_id") or existing.get("id"),
                    config,
                    name=name,
                    version=version,
                    default=default,
                    agent=keep_agent,
                    teams=teams,
                    validate=validate,
                    autofill=autofill,
                    refuse_unknown=refuse_unknown,
                )
            return self.create_configuration(
                connector,
                config,
                name=name,
                version=version,
                default=False if default is None else default,
                agent=agent,
                teams=teams,
                validate=validate,
                autofill=autofill,
                refuse_unknown=refuse_unknown,
            )

        try:
            saved = _write()
            if healthcheck:
                self._healthcheck_saved(connector, name, version)
            return saved
        except (ValueError, ConfigValidationError):
            # Raised before anything was sent (unresolvable agent, bad config).
            # Re-finding the row would report the OLD config as written.
            raise
        except Exception:
            # The write may have persisted before a post-save hook raised -- verify
            # by re-fetch rather than trusting the status code.
            confirmed = self._find_configuration_by_name(connector, name, agent=agent)
            if confirmed is not None:
                self.clear_cache()
                return ConnectorConfig.model_validate(confirmed)
            raise

    def _healthcheck_saved(self, connector: str, name: str, version: str | None) -> None:
        """One healthcheck of a just-saved configuration; a failing check is the caller's to read."""
        try:
            self.healthcheck(connector, version=version, config=name)
        except Exception:  # noqa: BLE001 - the check's verdict is not the save's
            pass

    def ensure_configured(
        self,
        connector: str,
        config: dict[str, Any],
        *,
        config_name: str,
        version: str | None = None,
        default: bool = True,
        agent: str | None = None,
        validate: bool = True,
        autofill: bool = True,
        wait: bool = True,
        interval: float = 3.0,
        timeout: float = 300.0,
    ) -> ConnectorConfig:
        """Make sure ``connector`` is installed and its named configuration exists, as the connector's default.

        Consolidates the common setup sequence -- "install from Content Hub if it
        isn't here yet, then create-or-update the config" -- into one idempotent
        call, joining the existing :meth:`ensure_version` in the ``ensure_*``
        family. Re-running it is safe: an already-installed connector is not
        reinstalled, and :meth:`upsert_configuration` updates the named config in
        place rather than duplicating it.

        ``version`` is only needed to *install* a missing connector (it is passed
        to :meth:`install`); when the connector is already installed it may be
        omitted and the configuration is applied against the installed version. If
        the connector is absent and ``version`` is ``None``, a clear ``ValueError``
        is raised rather than guessing.

        ``config_name`` is the configuration's display name (passed through as
        ``name=`` to :meth:`upsert_configuration`); ``default=True`` (the default)
        makes it the connector's default config so a config-less connector step
        picks it up. Returns the resulting :class:`~pyfsr.models.ConnectorConfig`.

        Example::

            cfg = client.connectors.ensure_configured(
                "servicenow",
                {"server_url": "...", "username": "...", "password": "..."},
                config_name="pilot",
                version="1.0.0",
            )
        """
        if self.resolve_connector_id(connector) is None:
            if not version:
                raise ValueError(
                    f"connector {connector!r} is not installed; pass version= to install it from the Content Hub"
                )
            self.install(connector, version, wait=wait, interval=interval, timeout=timeout)
        return self.upsert_configuration(
            connector,
            config,
            name=config_name,
            version=version,
            default=default,
            agent=agent,
            validate=validate,
            autofill=autofill,
        )

    # ------------------------------------------------------------- execute
    def execute(
        self,
        connector: str,
        operation: str,
        *,
        version: str | None = None,
        config: str | None = None,
        params: dict[str, Any] | None = None,
        config_id: str | None = None,
        config_name: str | None = None,
        agent: str | None = None,
        timeout: float = 120,
        raise_on_error: bool = False,
    ) -> ExecuteResult:
        """Run a single connector operation with its input params.

        ``config`` selects which connector configuration to run against. It
        accepts either a configuration **UUID** or a display **name** -- the
        FortiSOAR server resolves both in the wire ``config`` field
        (live-verified on 8.0.0). Omit it to use the connector's *default*
        hub configuration (resolved client-side from the cached connector listing).

        ``agent`` runs the operation on a remote automation agent: give the
        agent's name or agentId and the configuration is picked from the ones
        on that agent (``config`` narrows it). A configuration that lives on an
        agent is detected the same way, so ``config=`` alone is enough for it.
        Hub configurations are sent to ``POST /api/integration/execute/``
        directly. Agent-bound operations run through a temporary one-step
        playbook (see ``_execute_on_agent``); ``timeout`` bounds that run.
        The result then carries ``agent``, ``via_playbook`` and ``playbook_removed``.

        .. deprecated::
           ``config_id=`` and ``config_name=`` are deprecated aliases for
           ``config=``. They still work (and emit a warning) but gain nothing --
           ``config=`` accepts both a UUID and a name. Passing more than one
           raises.

        ``version`` is resolved from the configured connector when omitted.

        Returns a typed :class:`~pyfsr.models.ExecuteResult` -- dict-compatible
        (``result["data"]`` still works), with a ``.ok`` property for the
        recurring ``status == "Success"`` check.

        A failing operation does **not** raise: the call returns a result whose ``status`` is empty
        and whose reason is in :attr:`~pyfsr.models.ExecuteResult.error`. Check ``result.ok``, or pass
        ``raise_on_error=True`` to get an :class:`~pyfsr.exceptions.APIError` instead.

        See the module-level warning: for agent-bound connectors this call is
        fire-and-forget and ``data`` comes back empty -- that is not a failure.

        Live-verified on FortiSOAR 8.0.0-6034 against ``cisa-advisory``'s
        ``get_known_exploited_vulnerability_cves`` (a public, read-only,
        parameter-less feed lookup -- safe to demo against a real connector,
        no side effect beyond an outbound GET to CISA's public catalog):

            >>> client = demo_client()
            >>> result = client.connectors.execute(
            ...     "cisa-advisory", "get_known_exploited_vulnerability_cves"
            ... )
            >>> result.ok
            True
            >>> result.data["title"]
            'CISA Catalog of Known Exploited Vulnerabilities'
            >>> result.data["vulnerabilities"][0]["cveID"]
            'CVE-2026-45659'
        """
        config = _resolve_config_kwarg(config, config_id, config_name)
        target = self._agent_bound_target(connector, config, agent)
        if target is not None:
            return self._execute_on_agent(connector, operation, target, params or {}, timeout=timeout)
        version = version or self.resolve_version(connector)
        if config is None and self._configured is not None:
            config = self.resolve_config(connector)
        body = {
            "connector": connector,
            "operation": operation,
            "version": version or "",
            "config": config or "",
            "params": params or {},
        }
        resp = self.client.post("/api/integration/execute/", data=body)
        result = ExecuteResult.model_validate(resp if isinstance(resp, dict) else {"result": resp})
        if raise_on_error and result.error:
            raise APIError(f"{connector}.{operation} failed: {result.error}")
        return result

    def _agent_bound_target(
        self, connector: str, config: str | None, agent: str | None
    ) -> ConfigurationLocation | None:
        """The agent-bound configuration an ``execute`` call must run on, or ``None`` for the direct call.

        ``None`` when no ``agent`` is given and ``config`` is absent (the hub
        default) or names a hub configuration. Otherwise the configuration comes
        from :meth:`configurations_by_location`. A UUID is exact; a name must
        match one agent configuration, else the call is refused rather than
        guessing which agent to act on.
        """
        if config is None and not agent:
            # No configuration named: the server runs the connector's default. When that default is agent-bound the
            # direct call reaches the agent without its verification key and the agent refuses it (8.0.1), so it
            # goes through the agent path. A hub default keeps the direct call; the location lookup is only paid
            # when the hub has no default of its own.
            if any(c.default for c in self.configurations(connector)):
                return None
            rows = self.configurations_by_location(connector)
            agent_rows = [r for r in rows if r.agent]
            if not agent_rows or any(not r.agent for r in rows):
                return None
            defaults = [r for r in agent_rows if r.default]
            return defaults[0] if defaults else agent_rows[0]
        if not agent:
            # A hub configuration keeps the direct call; the hub list is cached, so
            # the common case skips the location scan (a catalog GET, one POST per
            # installed version and a listing of every configuration on the box).
            hub = self.configurations(connector)
            if any(r.config_id == config for r in hub) or any(r.name == config for r in hub):
                return None
        rows = self.configurations_by_location(connector)
        if agent:
            from .agents import resolve_agent_id

            agent_id = resolve_agent_id(self.client, agent)
            here = [r for r in rows if r.agent == agent_id]
            if config is not None:
                here = [r for r in here if r.config_id == config] or [r for r in here if r.name == config]
            if not here:
                scope = f"on agent {agent!r}" + (f" named {config!r}" if config is not None else "")
                names = sorted({str(r.name) for r in rows}) or ["none"]
                raise ValueError(f"{connector} has no configuration {scope}; configurations: {', '.join(names)}")
            if config is None:
                defaults = [r for r in here if r.default]
                if len(here) > 1 and not defaults:
                    raise ValueError(
                        f"{connector} has {len(here)} configurations on agent {agent!r}; pass config= (name or UUID)"
                    )
                return defaults[0] if defaults else here[0]
            if len({r.config_id for r in here}) > 1:
                raise ValueError(f"several configurations named {config!r} on agent {agent!r}; pass its UUID")
            return here[0]
        # config only: agent-bound only when every match lives on an agent; a hub match keeps the direct call
        matches = [r for r in rows if r.config_id == config] or [r for r in rows if r.name == config]
        if not matches or any(not r.agent for r in matches):
            return None
        if len({r.config_id for r in matches}) > 1:
            raise ValueError(
                f"{len(matches)} agent configurations are named {config!r}; pass agent= or the configuration's UUID"
            )
        return matches[0]

    def _agent_name(self, agent_id: str) -> str:
        """The display name of the agent with ``agent_id`` (the id itself when the agent is not listed)."""
        for agent in self.client.agents.list():
            if agent.agentId == agent_id:
                return agent.name or agent_id
        return agent_id

    def _execute_on_agent(
        self,
        connector: str,
        operation: str,
        target: ConfigurationLocation,
        params: dict[str, Any],
        *,
        timeout: float,
    ) -> ExecuteResult:
        """Run one operation on an agent-bound configuration through a temporary one-step playbook.

        The direct execute call is fire-and-forget for agents, and 8.0.1 agents
        reject it for the missing verification key. A playbook run carries the
        key and returns the step's result, so the operation runs as a manual
        playbook: ``Start`` -> connector step bound to the configuration's UUID
        -> ``End``. The playbook sits in a collection of its own, under a unique
        name, so removing it cannot touch anything else. Both are deleted
        afterwards, also when the run fails or times out; ``playbook_removed``
        reports the outcome.
        """
        name = f"pyfsr-agent-exec-{uuid.uuid4().hex[:12]}"
        step = "Run On Agent"
        agent_name = self._agent_name(target.agent)
        run_pk: str | None = None
        try:
            self.client.workflow_collections.import_from_yaml(
                _agent_exec_yaml(name, step, connector, operation, target.config_id, params)
            )
            res = self.client.playbooks.run_and_wait(name, env={"force_debug": True}, timeout=timeout)
            run_pk = res.pk
            env = self.client.playbooks.run_env(run_pk) if run_pk else None
            found = env.steps.get(step) if env is not None else None
            if found is None or found.result is None:
                failure = res.failure.error_message if res.failure is not None else None
                detail = f"; {failure}" if failure else ""
                raise RuntimeError(
                    f"{connector}.{operation} on agent {agent_name!r} gave no step result "
                    f"(run {run_pk}, status {res.status}{detail})"
                )
            raw = found.result if isinstance(found.result, dict) else {"data": found.result}
        finally:
            removed = self._remove_temp_playbook(name)
        return ExecuteResult.model_validate(
            {
                **raw,
                "agent": agent_name,
                "agent_id": target.agent,
                "via_playbook": name,
                "run_pk": run_pk,
                "playbook_removed": removed,
            }
        )

    def _remove_temp_playbook(self, name: str) -> bool:
        """Delete the temporary playbook and collection called ``name``; ``True`` when none is left."""
        playbooks = self.client.playbooks
        collections = self.client.workflow_collections
        for pb in playbooks.find(name=name) or []:
            if pb.name == name:
                playbooks.delete(pb.uuid)
        for coll in collections.list(name=name) or []:
            if coll.name == name:
                collections.delete(coll.uuid)
        left_pb = [pb for pb in playbooks.find(name=name) or [] if pb.name == name]
        left_coll = [c for c in collections.list(name=name) or [] if c.name == name]
        return not left_pb and not left_coll

    def get_agent_action_result(self, run: str | int | ExecuteResult) -> ExecuteResult:
        """Read the result of an operation that ran on an agent, by its run pk.

        ``execute(..., agent=...)`` runs the operation through a temporary playbook
        and returns the run pk as ``ExecuteResult.run_pk``. The temp playbook is
        removed afterwards, but the run stays, so its connector step still holds
        the agent's answer. This reads that run with ``step_detail`` and returns the
        connector step's result as an :class:`~pyfsr.models.ExecuteResult`, the same shape
        :meth:`execute` returns.

        ``run`` is a run pk (``"8881"`` or ``8881``) or the ``ExecuteResult`` from
        an agent-run ``execute``; the agent fields of an ``ExecuteResult`` are kept.
        A hub or local execute has no run pk, so it is refused. Raises
        :class:`LookupError` when the run has no connector step, or the step has no
        result yet (the run may still be running).

        Example:
            >>> res = client.connectors.execute("cyops_utilities", "no_op", agent="edge-agent")  # doctest: +SKIP
            >>> client.connectors.get_agent_action_result(res).status  # doctest: +SKIP
            'Success'
        """
        if isinstance(run, ExecuteResult):
            source, run_pk = run, run.run_pk
        else:
            source, run_pk = None, run
        if run_pk is None or not str(run_pk).strip():
            raise ValueError(
                "get_agent_action_result() needs a run pk: only an agent-run execute (execute(agent=...)) has one"
            )
        run_pk = str(run_pk).strip()
        full = self.client.playbooks.get_execution(run_pk, step_detail=True)
        connector_steps = [s for s in (full.get("steps") or []) if isinstance(s, dict) and s.get("func") == "connector"]
        if not connector_steps:
            raise LookupError(f"run {run_pk} has no connector step to read an action result from")
        step = connector_steps[-1]  # the connector step that ran last, as execute() reads its step
        result = step.get("result")
        if result is None:
            raise LookupError(f"run {run_pk}: the connector step has no result yet (status {step.get('status')!r})")
        if not isinstance(result, dict):
            result = {"data": result}
        args = step.get("args") if isinstance(step.get("args"), dict) else {}
        raw = dict(result)
        if raw.get("operation") is None:
            raw["operation"] = args.get("operation")
        return ExecuteResult.model_validate(
            {
                **raw,
                "run_pk": run_pk,
                "agent": getattr(source, "agent", None),
                "agent_id": getattr(source, "agent_id", None),
                "via_playbook": getattr(source, "via_playbook", None),
                "playbook_removed": getattr(source, "playbook_removed", None),
            }
        )

    # ------------------------------------------------------- dependencies
    def dependencies_status(self, connector: str, *, version: str | None = None) -> DependencyStatus:
        """Whether a connector's Python dependencies finished installing.

        ``GET /api/integration/connectors/dependencies_check/<name>/<version>/``.
        The connector card's *Requirements* badge reads this: a false
        ``dependencies_installed`` is the ``Failed`` state, and is a common
        reason a freshly installed connector's operations blow up at runtime
        even though its configuration health is green.

        Example:
            >>> client = demo_client()
            >>> client.connectors.dependencies_status("mitre-attack").dependencies_installed
            True
        """
        version = version or self.resolve_version(connector)
        if not version:
            raise ValueError(f"{connector!r} is not installed (cannot resolve a version)")
        resp = self.client.get(f"/api/integration/connectors/dependencies_check/{connector}/{version}/")
        return DependencyStatus.model_validate(resp if isinstance(resp, dict) else {"result": resp})

    def install_dependencies(
        self,
        connector: str,
        *,
        version: str | None = None,
        agent: str | None = None,
    ) -> DependencyInstallResult:
        """Retry the Python-dependency install for a connector.

        ``POST`` to the same URL :meth:`dependencies_status` reads -- the
        *Retry* button next to a failed *Requirements* badge. Pass ``agent`` to
        install the dependencies on a remote agent instead of the appliance.

        Returns a typed :class:`~pyfsr.models.DependencyInstallResult`
        (``{"message": "Dependencies installation completed"}`` -- the
        live-captured shape); poll :meth:`dependencies_status` for the outcome.

        Example::

            client.connectors.install_dependencies("fortinet-fortisiem", agent="<agent-name>")
        """
        version = version or self.resolve_version(connector)
        if not version:
            raise ValueError(f"{connector!r} is not installed (cannot resolve a version)")
        params = {"format": "json"}
        if agent:
            params["agent"] = agent
        resp = self.client.post(
            f"/api/integration/connectors/dependencies_check/{connector}/{version}/",
            data={},
            params=params,
        )
        return DependencyInstallResult.model_validate(resp if isinstance(resp, dict) else {})

    # ------------------------------------------------------ misc surfaces
    def ingestion_sources(self) -> list[InstalledConnector]:
        """Installed connectors that support data ingestion.

        ``POST /api/integration/connector_details/?ingestion_supported=true`` --
        the list backing the *Data Ingestion* page's connector picker. These are
        the connectors :meth:`data_ingest_wizard` can meaningfully target.

        Example::

            for connector in client.connectors.ingestion_sources():
                print(connector.name)
        """
        resp = self.client.post(
            "/api/integration/connector_details/",
            data={},
            params={
                "format": "json",
                "exclude": "operation",
                "ingestion_supported": "true",
                "ordering": "label",
            },
        )
        return [InstalledConnector.model_validate(row) for row in IntegrationListEnvelope.parse(resp).data]

    def output_schema(
        self,
        connector: str,
        operation: str,
        *,
        version: str | None = None,
        config: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> OutputSchemaResult:
        """Infer an operation's output schema.

        ``POST /api/integration/connector_output_schema/<name>/<version>/`` --
        what the playbook editor calls to populate step-output pickers. Note the
        UI resolves this endpoint's *failures* as successes too (it returns
        whatever body came back), so check the payload rather than trusting a 2xx.

        Returns a typed :class:`~pyfsr.models.OutputSchemaResult` --
        ``status`` (``"Success"``) plus :attr:`~pyfsr.models.OutputSchemaResult.output_schema`
        unwrapping the nested ``data.output_schema`` block (live-captured shape).

        Example::

            schema = client.connectors.output_schema("fortinet-fortisiem", "<operation>", config="prod")
            print(schema.output_schema)
        """
        version = version or self.resolve_version(connector)
        if not version:
            raise ValueError(f"{connector!r} is not installed (cannot resolve a version)")
        body = {
            "operation": operation,
            "config": config if config else self.resolve_config(connector),
            "params": params or {},
        }
        resp = self.client.post(
            f"/api/integration/connector_output_schema/{connector}/{version}/",
            data=body,
            params={"format": "json"},
        )
        return OutputSchemaResult.model_validate(resp if isinstance(resp, dict) else {})

    def set_operation_roles(
        self,
        operation_id: str,
        roles: list[str],
        *,
        replace: bool = True,
    ) -> Operation:
        """Restrict a connector operation to a set of roles.

        ``POST`` (first assignment) or ``PUT`` (replacing an existing one) to
        ``/api/integration/connectors/operations/<operation_id>/roles/``. The UI
        picks the verb by whether the operation already has roles -- mirror that
        with ``replace``.

        Args:
            operation_id: the operation's ``id`` from :meth:`operations`.
            roles: role uuids allowed to run the operation.
            replace: ``True`` (default) sends ``PUT``; ``False`` sends ``POST``
                for an operation that currently has no roles.

        Returns:
            The updated operation record as a typed
            :class:`~pyfsr.models.Operation` (live-verified on 8.0.0: the
            roles ``PUT`` answers the full operation, whose ``roles`` extra
            reflects the new assignment).

        Example::

            client.connectors.set_operation_roles(
                "<operation-id>",
                ["<role-uuid>"],
                replace=True,  # PUT: replace the roles the operation already has
            )
        """
        path = f"/api/integration/connectors/operations/{operation_id}/roles/"
        body = {"roles": list(roles)}
        resp = self.client.put(path, data=body) if replace else self.client.post(path, data=body)
        return Operation.model_validate(resp if isinstance(resp, dict) else {})

    # -------------------------------------------------- ingestion metadata
    def ingestion_metadata(self, config_id: str) -> list[IngestionMetadata]:
        """The ``data-import`` records for a connector configuration.

        ``GET /api/integration/data-import/?configuration=<config_id>``. This is
        how the UI re-finds an existing ingestion schedule for a configuration
        (via ``metadata.scheduleId``) -- an ingestion set up without one of these
        looks unconfigured in the UI even though the schedule runs fine.

        Example:
            >>> client = demo_client()
            >>> meta = client.connectors.ingestion_metadata(
            ...     "01e4e6b4-c34e-4fc1-b692-bb08591f1fe5")[0]
            >>> meta.metadata["scheduleStatus"]
            True
        """
        resp = self.client.get("/api/integration/data-import/", params={"configuration": config_id})
        env = IntegrationListEnvelope.parse(resp)
        return [IngestionMetadata.model_validate(row) for row in env.data]

    def _ingestion_metadata_with_orphans(self, config_id: str) -> list[IngestionMetadata]:
        """:meth:`ingestion_metadata` plus orphaned records whose name carries ``config_id``.

        A configuration deleted and re-created under the same ``config_id`` gets a new
        internal row; its earlier ``data-import`` record still points at the old row, so
        the ``?configuration=`` filter misses it while its name still blocks a new one.
        """
        found = {m.id: m for m in self.ingestion_metadata(config_id) if m.id is not None}
        resp = self.client.get("/api/integration/data-import/")  # pyfsr-gap: this IS pyfsr's data-import listing
        for row in IntegrationListEnvelope.parse(resp).data:
            meta = IngestionMetadata.model_validate(row)
            if meta.id is not None and meta.id not in found and config_id in (meta.name or ""):
                found[meta.id] = meta
        return list(found.values())

    def save_ingestion_metadata(
        self,
        config_id: str,
        *,
        connector: str,
        version: str,
        name: str,
        schedule_id: str | None = None,
        schedule_name: str = "",
        schedule_enabled: bool = False,
        sample_data: Any = None,
        actor: str | None = None,
        created: bool = True,
    ) -> IngestionMetadata:
        """Write the ``data-import`` record that links a config to its schedule.

        ``POST /api/integration/data-import/``. Called twice by the UI: once
        with ``sample_data`` after the fetch step, and once with the
        ``metadata.scheduleId`` after the schedule is saved.

        Args:
            config_id: the connector configuration's ``config_id``.
            connector: connector name.
            version: connector version.
            name: record name -- the UI uses the schedule name, falling back to
                the ``config_id``.
            schedule_id: the periodic task's id, once it exists.
            schedule_name: display name of that schedule.
            schedule_enabled: whether ingestion is scheduled to run.
            sample_data: parsed sample payload to store alongside the mapping.
            actor: ``people`` uuid to stamp as creator/modifier; resolved from
                the current actor when omitted.
            created: include ``created_by`` (the UI only sets it on first write).

        Returns:
            The created ``data-import`` record as a typed
            :class:`~pyfsr.models.IngestionMetadata` (live-captured shape),
            so ``record.schedule_id`` reads back what was written.

        Example::

            client.connectors.save_ingestion_metadata(
                "<config-id>",
                connector="fortinet-fortisiem",
                version="6.1.0",
                name="prod ingestion",
            )
        """
        if actor is None:
            actor = self._current_actor_uuid()
        body: dict[str, Any] = {
            "name": name,
            "description": f"Metadata for {name}",
            "modified_by": actor,
            "owners": [],
            "connector": {"name": connector, "version": version},
            "configuration": config_id,
            "metadata": {
                "scheduleId": schedule_id,
                "scheduleName": schedule_name,
                "scheduleStatus": bool(schedule_enabled),
            },
        }
        if created:
            body["created_by"] = actor
        if sample_data is not None:
            body["sample_data"] = sample_data
        resp = self.client.post("/api/integration/data-import/", data=body)
        return IngestionMetadata.model_validate(resp if isinstance(resp, dict) else {})

    def _current_actor_uuid(self) -> str | None:
        """The current user's ``people`` uuid, for ``created_by``/``modified_by``."""
        try:
            actor = self.client.get("/api/3/actors/current")
        except Exception:  # pragma: no cover - identity is best-effort metadata
            return None
        if not isinstance(actor, dict):
            return None
        uuid = actor.get("uuid")
        if isinstance(uuid, str) and uuid:
            return uuid
        iri = actor.get("@id")
        return iri.rstrip("/").split("/")[-1] if isinstance(iri, str) and iri else None

    # ------------------------------------------------ ingestion playbooks
    def _ingestion_query(self, collection_uuid: str, connector: str) -> list[Workflow]:
        """Playbooks in ``collection_uuid`` tagged for ``connector``.

        Reproduces the wizard's sample-playbook query: scope to one collection,
        then match either the ``#<connector>`` hashtag on ``tag.uuid`` or the
        connector name inside ``recordTags.uuid``.
        """
        body = {
            "limit": 256,
            "logic": "AND",
            "filters": [
                {"field": "collection.uuid", "operator": "eq", "value": collection_uuid, "type": "primitive"},
                {
                    "logic": "OR",
                    "filters": [
                        {"field": "tag.uuid", "operator": "like", "value": f"%#{connector}%", "type": "primitive"},
                        {
                            "field": "recordTags.uuid",
                            "operator": "like",
                            "value": f"%{connector}%",
                            "type": "primitive",
                        },
                    ],
                },
            ],
        }
        resp = self.client.post(
            "/api/query/workflows?$relationships=true&$export=true&$limit=256",
            data=body,
        )
        return [Workflow.model_validate(row) for row in extract_members(resp)]

    def _dataingestion_playbooks(self, collection_uuid: str, connector: str) -> list[Workflow]:
        """Every ``#dataingestion``-tagged playbook for ``connector`` in a collection.

        The four *roles* (fetch/ingest/create/update) are not the whole set -- a
        connector's ingestion often includes helper playbooks that carry only
        ``#dataingestion`` (FortiSIEM ships a *Fetch Associated events for
        Incident* that the ingest playbook calls). The UI clones **all** of
        them; cloning only the roles leaves the copies calling shared sample
        playbooks that are bound to no configuration.
        """
        out = []
        for pb in self._ingestion_query(collection_uuid, connector):
            tags = {str(t).strip().lower() for t in (pb.recordTags or []) if t}
            if "dataingestion" in tags or "#dataingestion" in str(pb.tag or "").lower():
                out.append(pb)
        return out

    @staticmethod
    def _bucket_by_tag(playbooks: list[Workflow]) -> IngestionPlaybooks:
        """Sort playbooks into the fetch/ingest/create/update ingestion roles.

        Matches on ``recordTags`` (and the ``#tag`` string) case-insensitively.
        A playbook may fill several roles at once -- FortiSIEM's
        *FortiSIEM > Ingest* is tagged both ``ingest`` and ``create``.
        """
        buckets: dict[str, Workflow | None] = {"fetch": None, "ingest": None, "create": None, "update": None}
        for pb in playbooks:
            tags = {str(t).strip().lower() for t in (pb.recordTags or []) if t}
            raw = str(pb.tag or "").lower()
            for role in buckets:
                if buckets[role] is None and (role in tags or f"#{role}" in raw):
                    buckets[role] = pb
        return IngestionPlaybooks.model_validate(buckets)

    def find_sample_ingestion_collection(self, connector: str, *, version: str | None = None) -> str | None:
        """Locate the connector's bundled ``Sample - <Label> - <version>`` collection.

        Installing a connector that ships playbooks creates one of these; it is
        the source :meth:`data_ingest_wizard` clones from. Returns its uuid, or
        ``None`` when the connector ships no sample playbooks (in which case
        there is nothing to ingest with and the wizard cannot proceed).

        When SEVERERal sample-named collections match the label+version --
        live-caught on 8.0.1: a connector release that ships an operational
        companion collection (``... Use Cases - <version>``) whose name embeds
        the same label and version suffix -- the content decides: the wizard's
        source is the candidate whose playbooks carry the ingestion tags (the
        deliberate reason the companion collection is without them). Only when
        no candidate has them does the first name match win, preserving the
        pre-companion behaviour.

        Example::

            uuid = client.connectors.find_sample_ingestion_collection("fortinet-fortisiem")
            if uuid is None:
                print("connector ships no sample ingestion playbooks")
        """
        version = version or self.resolve_version(connector)
        resp = self.client.get(
            "/api/3/workflow_collections",
            params={"$limit": 2147483647, "__selectFields": "name,uuid"},
        )
        rows = list(extract_members(resp))
        label = None
        hit = self._find_configured(connector)
        if hit is not None:
            label = hit.label
        matched: list[dict[str, Any]] = []
        candidates: list[dict[str, Any]] = []
        for row in rows:
            name = str(row.get("name") or "")
            if not name.lower().startswith("sample - "):
                continue
            if version and name.rstrip().endswith(f"- {version}"):
                if label and label.lower() in name.lower():
                    matched.append(row)
                else:
                    candidates.append(row)
            elif label and label.lower() in name.lower():
                candidates.append(row)
        if len(matched) == 1:
            return str(matched[0]["uuid"])
        if matched:
            for row in matched:
                uuid = str(row.get("uuid"))
                try:
                    if self._dataingestion_playbooks(uuid, connector):
                        return uuid
                except Exception:  # noqa: BLE001 -- a candidate's playbooks unreadable; try the next
                    continue
            return str(matched[0]["uuid"])
        # No collection carries this connector's label. A collection of another connector can share the version
        # suffix ("Sample - <other> - 1.0.0"), so a candidate counts only when it holds this connector's ingestion
        # playbooks; otherwise the connector ships none and the answer is None.
        for row in candidates:
            uuid = str(row.get("uuid"))
            try:
                if self._dataingestion_playbooks(uuid, connector):
                    return uuid
            except Exception:  # noqa: BLE001 -- unreadable candidate; try the next
                continue
        return None

    def ingestion_playbooks(
        self,
        connector: str,
        *,
        collection: str | None = None,
        version: str | None = None,
    ) -> IngestionPlaybooks:
        """The connector's ingestion playbooks, bucketed by role.

        Looks inside ``collection`` (defaulting to the connector's bundled
        ``Sample - …`` collection) for playbooks tagged with the connector name
        and sorts them into ``fetch`` / ``ingest`` / ``create`` / ``update``.

        Example:
            >>> client = demo_client()
            >>> pbs = client.connectors.ingestion_playbooks("mitre-attack")
            >>> pbs.ingest.name              # a typed Workflow, not a dict
            'MITRE ATT&CK > Ingest'
            >>> pbs.ingest.uuid == pbs.create.uuid   # one playbook, two roles
            True
            >>> pbs.missing()
            ['update']
        """
        collection = collection or self.find_sample_ingestion_collection(connector, version=version)
        if not collection:
            return IngestionPlaybooks()
        return self._bucket_by_tag(self._ingestion_query(collection, connector))

    # ------------------------------------------------------- the wizard
    def data_ingest_wizard(
        self,
        connector: str,
        *,
        config: str | None = None,
        version: str | None = None,
        cron: str | None = None,
        schedule_name: str | None = None,
        enabled: bool = True,
        timezone: str = "UTC",
        exit_if_running: bool = True,
        source_collection: str | None = None,
        agent: str | None = None,
        require_health: bool = True,
        activate: bool = True,
        reuse_existing: bool = True,
        dry_run: bool = False,
    ) -> IngestionSetupResult:
        """Set up data ingestion for a connector configuration -- the whole wizard.

        Reproduces every write the UI's *Configure Data Ingestion* wizard makes,
        in the order it makes them:

        1. resolve the configuration and (unless ``require_health=False``)
           refuse to proceed on anything but ``Available`` health -- the UI gates
           the wizard behind a green health check;
        2. find-or-create the per-configuration playbook collection, whose
           **uuid is the ``config_id``** and whose name follows the UI's
           ``"<label> <version> <config>Ingestion(<config_id>)"`` convention;
        3. clone the connector's sample ingestion playbooks into it, rewriting
           each clone the way the UI does -- ``arguments.config`` stamped with
           the ``config_id`` on that connector's own steps, ``globalVars``
           suffixed with the config id so two configurations of the same
           connector don't share variables, cross-playbook references remapped
           onto the clones, and ``params.create_pb_id`` on the *Fetch and
           Create* step pointed at the cloned ``create`` playbook;
        4. activate the clones;
        5. create the periodic task that fires the ``ingest`` playbook;
        6. write the ``data-import`` metadata record that links configuration →
           schedule, so the UI shows the ingestion as configured.

        Args:
            connector: connector name (e.g. ``"fortinet-fortisiem"``).
            config: which configuration to set ingestion up for -- a config
                **name** or a ``config_id`` uuid. Defaults to the connector's
                default configuration.
            version: connector version; resolved from the install when omitted.
            cron: 5-field cron expression for the ingestion schedule (e.g.
                ``"*/15 * * * *"``). Omit to build the playbooks without
                scheduling anything.
            schedule_name: schedule display name. Defaults to the platform's
                own convention, ``"Ingestion_<connector>_<config>_<config_id>"``
                -- the UI matches on this string, so overriding it makes the
                ingestion look unconfigured in the *Data Ingestion* screen.
            enabled: create the schedule enabled (default ``True``).
            timezone: IANA timezone for the crontab.
            exit_if_running: skip a fire while the previous run is still going.
            source_collection: uuid of the collection to clone sample playbooks
                from. Defaults to the connector's bundled ``Sample - …``.
            agent: stamp ``arguments.agent`` on the connector's steps so the
                cloned playbooks run the connector on a remote agent.
            require_health: refuse to run unless configuration health is
                ``Available`` (default, matching the UI). Set ``False`` to build
                the ingestion pipeline against a connector you know is
                unreachable -- useful when staging a box before credentials exist.
            activate: set ``isActive`` on the cloned playbooks (default ``True``).
            reuse_existing: if the per-config collection already holds ingestion
                playbooks, reuse them instead of re-cloning (default ``True``).
                Set ``False`` to rebuild from the samples.
            dry_run: resolve and report what *would* be written without making
                any change.

        Returns:
            :class:`~pyfsr.models.IngestionSetupResult` describing the
            collection, playbooks, schedule, and health at the end of the run.

        Raises:
            ValueError: the connector isn't installed, the configuration can't
                be resolved, health isn't ``Available`` (with ``require_health``),
                or the connector ships no ``ingest``-tagged playbook.
        Example::

            result = client.connectors.data_ingest_wizard(
                "fortinet-fortisiem",
                config="prod",
                cron="*/15 * * * *",
                dry_run=True,  # report what would be written; drop for a real run
            )
            print(result.scheduled)
        """
        version = version or self.resolve_version(connector)
        if not version:
            raise ValueError(f"{connector!r} is not installed (cannot resolve a version)")

        summaries = self.configurations(connector)
        if not summaries or (config and not any(config in (c.config_id, c.name) for c in summaries)):
            summaries = self._configurations_anywhere(connector)
        if not summaries:
            raise ValueError(f"{connector!r} has no configuration -- create one before setting up ingestion")
        chosen = None
        if config:
            chosen = next((c for c in summaries if c.config_id == config or c.name == config), None)
            if chosen is None:
                names = ", ".join(f"{c.name!r}" for c in summaries)
                raise ValueError(f"no configuration named or identified by {config!r} on {connector!r} (have: {names})")
        else:
            chosen = next((c for c in summaries if c.default), None) or summaries[0]
        config_id = chosen.config_id
        if not config_id:
            raise ValueError(f"configuration {chosen.name!r} on {connector!r} has no config_id")

        result = IngestionSetupResult(
            connector=connector,
            version=version,
            config_id=config_id,
            config_name=chosen.name,
            dry_run=dry_run,
        )

        health = self.healthcheck(connector, version=version, config=config_id)
        result.health_status = health.status
        if require_health and str(health.status or "").strip().lower() != "available":
            raise ValueError(
                f"configuration {chosen.name!r} on {connector!r} is {health.status!r}, not 'Available'. "
                "The UI gates data ingestion on a green health check; pass require_health=False to override."
            )

        installed = self._find_configured(connector)
        label = (installed.label if installed else None) or connector
        collection_name = f"{label} {version} {chosen.name or ''}Ingestion({config_id})"
        result.collection_name = collection_name
        result.collection_uuid = config_id

        source_collection = source_collection or self.find_sample_ingestion_collection(connector, version=version)
        if not source_collection:
            raise ValueError(
                f"{connector!r} ships no 'Sample - …' playbook collection to clone ingestion playbooks from"
            )

        existing = self._ingestion_query(config_id, connector) if self._collection_exists(config_id) else []
        if existing and reuse_existing:
            buckets = self._bucket_by_tag(existing)
            result.playbooks = existing
            # Reused playbooks keep whatever state an earlier (perhaps failed) setup left:
            # a half-finished UI wizard leaves them inactive, so activate them here as the
            # clone path does.
            if activate and not dry_run:
                for pb in existing:
                    if not pb.isActive:
                        self.client.playbooks.update(str(pb.uuid), isActive=True)
                        pb.isActive = True
        else:
            source_playbooks = self._dataingestion_playbooks(source_collection, connector)
            samples = self._bucket_by_tag(source_playbooks)
            if samples.ingest is None:
                raise ValueError(
                    f"no 'ingest'-tagged playbook for {connector!r} in collection {source_collection!r} -- "
                    "the connector's sample playbooks must carry the #ingest and #dataingestion tags"
                )
            if dry_run:
                result.playbooks = source_playbooks
                return result
            self._ensure_ingestion_collection(config_id, collection_name)
            buckets, cloned = self._clone_ingestion_playbooks(
                source_playbooks,
                samples,
                connector=connector,
                config_id=config_id,
                collection_uuid=config_id,
                # A step's arguments.agent must be the hex agentId: a name there
                # fails every run with "No agent found with provided agent id".
                agent=self._agent_id(agent),
                activate=activate,
                version=version,
            )
            result.playbooks = cloned
            result.cloned = True

        if dry_run:
            return result

        ingest = buckets.ingest
        if ingest is None:
            raise ValueError(f"the ingestion collection for {connector!r}/{config_id} has no 'ingest' playbook")
        ingest_iri = ingest.id_iri or f"/api/3/workflows/{ingest.uuid}"
        result.ingest_playbook_iri = ingest_iri

        # The UI's _getSchedularName(): "Ingestion_<connector>_<config name>_<config_id>".
        # Match it exactly -- the ingestion screen and the data-import record find each
        # other by this string, so a differently-named schedule reads as "not configured".
        schedule_name = schedule_name or f"Ingestion_{connector}_{chosen.name or ''}_{config_id}"
        result.schedule_name = schedule_name
        if cron:
            # A schedule of this name may already exist (an earlier run, or a UI wizard that
            # stopped half way -- the box refuses a second one with "periodic task with this
            # Name already exists"). Update it in place: that also repairs a wf_iri the UI
            # wrote doubled ("/api/3/workflows//api/3/workflows/<uuid>").
            task, _created = self.client.schedules.get_or_create(
                schedule_name,
                ingest_iri,
                cron,
                timezone=timezone,
                enabled=enabled,
                exit_if_running=exit_if_running,
                update_if_exists=True,
            )
            result.schedule_id = str(task.id) if task is not None and task.id else None
            result.scheduled = bool(enabled)
        else:
            # No cron: keep an existing schedule rather than recording "not scheduled" over it.
            existing_task = self.client.schedules.get(schedule_name)
            if existing_task is not None:
                result.schedule_id = str(existing_task.id) if existing_task.id else None
                result.scheduled = bool(existing_task.enabled)

        self.save_ingestion_metadata(
            config_id,
            connector=connector,
            version=version,
            name=schedule_name,
            schedule_id=result.schedule_id,
            schedule_name=schedule_name if (cron or result.schedule_id) else "",
            schedule_enabled=result.scheduled,
            created=not self.ingestion_metadata(config_id),
        )
        return result

    def ensure_ingestion(
        self, connector: str, *, config: str | None = None, **wizard_kwargs: Any
    ) -> IngestionSetupResult:
        """Set up data ingestion only if it isn't already -- "make it or get it".

        The idempotent front door to :meth:`data_ingest_wizard`, mirroring the
        ``get_or_create`` pattern elsewhere in pyfsr: it calls
        :meth:`ingestion_status` first and, when ingestion is already
        ``configured`` (per-config collection + an ``ingest``-tagged playbook),
        returns an :class:`~pyfsr.models.IngestionSetupResult` describing the
        existing setup **without writing anything** (``existed=True``).
        Otherwise it delegates to the wizard (``existed=False``), forwarding any
        ``**wizard_kwargs`` (``cron``, ``schedule_name``, ``agent``,
        ``require_health``, ``dry_run``, ...).

        Safe to call repeatedly -- the common "set ingestion up if it's not
        there" line becomes one call instead of a status-check-then-branch. It
        does **not** reconcile drift: an already-configured setup is returned
        as-is even if it has no schedule and you passed ``cron`` -- call
        :meth:`data_ingest_wizard` directly to add or change a schedule on an
        existing setup.

        The get path is as descriptive as the make path: ``collection_name``
        reads off the per-configuration collection's record and ``version``
        off the installed connector, so inspecting a pre-existing setup never
        shows ``None`` for fields that exist (live-observed: a verification
        driver printed the collection name on this path and got ``None``).

        Args:
            connector: connector name.
            config: config name or ``config_id``; defaults to the default
                configuration.
            **wizard_kwargs: forwarded verbatim to :meth:`data_ingest_wizard`
                when a setup is actually built.

        Returns:
            :class:`~pyfsr.models.IngestionSetupResult`; ``existed`` distinguishes
            the "get" path (already configured) from the "make" path.
        Example::

            result = client.connectors.ensure_ingestion(
                "fortinet-fortisiem",
                config="prod",
                cron="*/15 * * * *",
            )
            print("already configured" if result.existed else "created")
        """
        status = self.ingestion_status(connector, config=config)
        if not status.configured:
            result = self.data_ingest_wizard(connector, config=config, **wizard_kwargs)
            result.existed = False
            return result

        # Already configured -- describe it without writing. Dedup the role
        # buckets by uuid (one playbook can fill several roles, e.g. ingest+create).
        seen: set[str] = set()
        playbooks: list[Workflow] = []
        for pb in (status.playbooks.fetch, status.playbooks.ingest, status.playbooks.create, status.playbooks.update):
            if pb is None:
                continue
            key = str(pb.uuid)
            if key not in seen:
                seen.add(key)
                playbooks.append(pb)
        ingest = status.playbooks.ingest
        # Describe it as fully as the make path would: the collection's uuid
        # is the config_id (the wizard's identity convention), and its name
        # comes off that same collection record -- a live verification driver
        # prints these fields, and a None there reads like a broken lookup.
        collection_name: str | None = None
        if status.collection_exists:
            record = self.client.get(f"/api/3/workflow_collections/{status.config_id}")
            if isinstance(record, dict):
                collection_name = record.get("name")
        return IngestionSetupResult(
            connector=connector,
            version=self.resolve_version(connector),
            config_id=status.config_id,
            config_name=(status.metadata.name if status.metadata else None),
            collection_uuid=status.config_id,
            collection_name=collection_name,
            playbooks=playbooks,
            ingest_playbook_iri=(ingest.id_iri or f"/api/3/workflows/{ingest.uuid}") if ingest else None,
            schedule_id=status.schedule_id,
            schedule_name=status.schedule_name,
            scheduled=bool(status.schedule_enabled),
            existed=True,
        )

    def remove_ingestion(
        self,
        connector: str,
        *,
        config: str | None = None,
        delete_collection: bool = True,
        dry_run: bool = False,
    ) -> IngestionTeardownResult:
        """Tear down a configuration's data ingestion -- the inverse of the wizard.

        Reverses :meth:`data_ingest_wizard`'s writes in dependency order:

        1. delete the periodic task (by the name recorded in the metadata), so
           nothing fires mid-teardown;
        2. delete the ``data-import`` metadata record(s) that linked the config
           to that schedule;
        3. (when ``delete_collection``) hard-delete the per-configuration
           collection, which **cascades** the cloned ingestion playbooks.

        Idempotent and partial-safe: a missing schedule / metadata / collection
        is simply skipped (the corresponding ``*_deleted`` stays ``False``), so
        re-running after a half-done teardown finishes the job rather than
        erroring. Built entirely on verified primitives -- ``schedules.delete``
        and ``workflow_collections.delete`` (hard).

        Args:
            connector: connector name.
            config: config name or ``config_id``; defaults to the default
                configuration.
            delete_collection: also hard-delete the per-config collection and
                its cloned playbooks (default). ``False`` removes only the
                schedule + metadata, leaving the playbooks in place -- useful to
                keep hand-edited clones while detaching the schedule.
            dry_run: report what *would* be removed without deleting anything.

        Returns:
            :class:`~pyfsr.models.IngestionTeardownResult` recording what was
            (or, under ``dry_run``, would be) removed.

        Raises:
            ValueError: the configuration can't be resolved.

        Example::

            # Tears down the schedule, metadata and per-config playbooks; dry_run previews it.
            client.connectors.remove_ingestion("fortinet-fortisiem", config="prod", dry_run=True)
        """
        config_id = self.resolve_config(connector, config)
        if not config_id:
            raise ValueError(f"cannot resolve a configuration for {connector!r}")

        status = self.ingestion_status(connector, config=config)
        result = IngestionTeardownResult(connector=connector, config_id=config_id, dry_run=dry_run)

        # A configuration deleted and re-created under the same config_id gets a new
        # internal row, so its old data-import record (filtered by that row) and the
        # schedule named in it are orphaned: ingestion_status no longer sees them, yet
        # the record's name still blocks a fresh ensure_ingestion ("data import with
        # this name already exists"). The wizard puts the config_id in both names, so
        # orphans are found by name as well.
        schedule_names = [status.schedule_name] if status.schedule_name else []
        for task in self.client.schedules.list():
            task_name = getattr(task, "name", None) or ""
            if config_id in task_name and task_name not in schedule_names:
                schedule_names.append(task_name)
        if schedule_names:
            result.schedule_name = schedule_names[0]
            if not dry_run:
                for task_name in schedule_names:
                    try:
                        self.client.schedules.delete(task_name)
                        result.schedule_deleted = True
                    except ValueError:
                        pass  # already gone -- leave schedule_deleted False

        for meta in self._ingestion_metadata_with_orphans(config_id):
            if meta.id is None:
                continue
            result.metadata_ids.append(meta.id)
            if not dry_run:
                # Trailing slash is required: without it the appliance's APPEND_SLASH
                # redirect re-issues the DELETE and the retry fails HMAC validation (403).
                self.client.delete(f"/api/integration/data-import/{meta.id}/")
                result.metadata_deleted += 1

        if delete_collection and status.collection_exists:
            result.collection_uuid = config_id
            if not dry_run:
                try:
                    self.client.workflow_collections.delete(config_id, hard=True)
                    result.collection_deleted = True
                except ResourceNotFoundError:
                    # Deleting the data-import record cascades the per-config
                    # collection (and its cloned playbooks) on the appliance, so
                    # by this point it may already be gone. Idempotent: fine.
                    pass

        return result

    def ingestion_status(
        self, connector: str, *, config: str | None = None, live_schedule: bool = False
    ) -> IngestionStatus:
        """Report a configuration's current data-ingestion state -- read-only.

        The inverse-lens of :meth:`data_ingest_wizard`: it inspects the four
        pieces the wizard builds and reports whether each is present, **without
        writing anything**. Use it to answer "is ingestion set up for this
        config, and is its schedule running?" before setting up, tearing down,
        or triggering.

        The per-configuration ingestion collection has the ``config_id`` as its
        uuid (the wizard's own convention), so this looks there -- not in the
        connector's shared ``Sample - …`` collection -- for the cloned
        ``ingest``-tagged playbook. The schedule id / name / enabled state come
        from the ``data-import`` metadata record the wizard writes; pass
        ``live_schedule=True`` to re-read the periodic task itself so a schedule
        toggled off since setup reports ``schedule_enabled=False`` rather than
        the recorded write-time value.

        Args:
            connector: connector name.
            config: config name or ``config_id``; defaults to the default
                configuration.
            live_schedule: re-read the periodic task named in the metadata
                record for its current ``enabled`` state, instead of trusting
                the ``scheduleStatus`` the metadata recorded at setup time. One
                extra request; off by default.

        Returns:
            :class:`~pyfsr.models.IngestionStatus`. When nothing is set up,
            ``.configured`` is ``False`` and the playbook buckets are empty --
            not an error.

        Raises:
            ValueError: the configuration can't be resolved.

        Example:
            >>> client = demo_client()
            >>> status = client.connectors.ingestion_status("mitre-attack")
            >>> status.configured          # no per-config collection in the demo box
            False
        """
        config_id = self.resolve_config(connector, config)
        if not config_id:
            raise ValueError(f"cannot resolve a configuration for {connector!r}")

        status = IngestionStatus(connector=connector, config_id=config_id)
        if self._collection_exists(config_id):
            status.collection_exists = True
            status.playbooks = self._bucket_by_tag(self._ingestion_query(config_id, connector))

        metas = self.ingestion_metadata(config_id)
        if metas:
            meta = metas[0]
            md = meta.metadata or {}
            status.metadata = meta
            status.schedule_id = meta.schedule_id
            status.schedule_name = md.get("scheduleName") or None
            recorded = md.get("scheduleStatus")
            status.schedule_enabled = bool(recorded) if recorded is not None else None
            if live_schedule and status.schedule_name:
                task = self.client.schedules.get(status.schedule_name)
                if isinstance(task, ScheduledTask):
                    status.schedule_enabled = bool(task.enabled)
        return status

    def trigger_ingestion(
        self,
        connector: str,
        *,
        config: str | None = None,
        playbook: str | None = None,
    ) -> TriggerResponse:
        """Run a configuration's ingestion right now -- the *Trigger Ingestion Now* button.

        ``POST /api/triggers/1/notrigger/<ingest playbook uuid>``. Note this is
        **not** the scheduler's trigger
        (:meth:`~pyfsr.api.schedules.SchedulesAPI.trigger_now`, which posts to
        ``/api/wf/api/scheduled/trigger-now/``): the UI's ingestion button
        bypasses the periodic task entirely and fires the playbook named by the
        schedule's ``kwargs.wf_iri``. That distinction matters -- the ingestion
        button works on a configuration whose schedule is disabled, or that has
        no schedule at all.

        Resolves the ``ingest``-tagged playbook inside the configuration's own
        ingestion collection, so it fires the per-config clone rather than the
        shared sample playbook.

        Args:
            connector: connector name.
            config: config name or ``config_id``; defaults to the default
                configuration.
            playbook: fire this playbook uuid/IRI instead of resolving one
                (escape hatch for a non-standard ingestion layout).

        Returns:
            A typed :class:`~pyfsr.models.TriggerResponse` carrying the async
            ``task_id`` (the same notrigger route :meth:`playbooks.trigger
            <pyfsr.api.playbooks.PlaybooksAPI.trigger>` fires; ``resp.task_id``
            and ``resp["task_id"]`` both work). The fire is asynchronous --
            poll ``client.playbooks.execution_history(...)`` or watch the
            target module's record count to see the result.

        Raises:
            ValueError: the configuration can't be resolved, or its ingestion
                collection holds no ``ingest``-tagged playbook (i.e. ingestion
                was never set up -- run :meth:`data_ingest_wizard` first).

        Example:
            >>> client = demo_client()
            >>> client.connectors.trigger_ingestion("mitre-attack")
            TriggerResponse(task_id='9e7df03a-29d9-4b90-a4a7-6e61810efd88', url=None)
            >>> client.connectors.trigger_ingestion("mitre-attack")["task_id"]
            '9e7df03a-29d9-4b90-a4a7-6e61810efd88'
        """
        if playbook:
            uuid = playbook.rstrip("/").split("/")[-1]
        else:
            config_id = self.resolve_config(connector, config)
            if not config_id:
                raise ValueError(f"cannot resolve a configuration for {connector!r}")
            buckets = self._bucket_by_tag(self._ingestion_query(config_id, connector))
            if buckets.ingest is None:
                raise ValueError(
                    f"no ingestion playbook for {connector!r}/{config_id} -- "
                    "run data_ingest_wizard() to set ingestion up first"
                )
            uuid = str(buckets.ingest.uuid)
        resp = self.client.post(f"/api/triggers/1/notrigger/{uuid}", data={})
        assert isinstance(resp, dict)
        return TriggerResponse(**resp)

    def _collection_exists(self, uuid: str) -> bool:
        """Whether a workflow collection with ``uuid`` already exists."""
        try:
            self.client.get(f"/api/3/workflow_collections/{uuid}")
            return True
        except Exception:
            return False

    def _ensure_ingestion_collection(self, config_id: str, name: str) -> dict[str, Any]:
        """Find-or-create the per-configuration ingestion collection.

        Its ``uuid`` is deliberately the ``config_id`` -- that identity is how
        the UI locates a configuration's ingestion playbooks, so it must not be
        left to the server to generate. Created ``visible=False`` so the
        collection doesn't clutter the playbook list.
        """
        try:
            existing = self.client.get(f"/api/3/workflow_collections/{config_id}")
            if isinstance(existing, dict):
                return existing
        except Exception:
            pass
        created = self.client.post(
            "/api/3/workflow_collections",
            data={"name": name, "uuid": config_id, "visible": False},
        )
        return created if isinstance(created, dict) else {"uuid": config_id, "name": name}

    def _clone_ingestion_playbooks(
        self,
        source_playbooks: list[Workflow],
        samples: IngestionPlaybooks,
        *,
        connector: str,
        config_id: str,
        collection_uuid: str,
        agent: str | None,
        activate: bool,
        version: str | None = None,
    ) -> tuple[IngestionPlaybooks, list[Workflow]]:
        """Clone the sample ingestion playbooks and apply the wizard's rewrites.

        Two passes, because the rewrites reference the *clones*: first clone
        every ``#dataingestion`` playbook into the per-config collection
        (remapping owned uuids via
        :meth:`~pyfsr.api.playbooks.PlaybooksAPI.clone`), then patch
        cross-playbook references -- the old→new uuid map and the ``create``
        playbook's new uuid aren't known until every clone exists.

        The second pass re-reads each clone with ``get_definition(...,
        relationships=True)``. A clone's POST *response* carries its steps as
        IRIs rather than inlined objects, so patching the response finds no
        references to rewrite and silently leaves the copies pointing at the
        shared sample playbooks.
        """
        suffix = config_id.replace("-", "_")
        uuid_map: dict[str, str] = {}
        clones: dict[str, Workflow] = {}

        for source in source_playbooks:
            source_uuid = str(source.uuid)
            if source_uuid in uuid_map:
                continue
            created = self.client.playbooks.clone(
                source_uuid,
                str(source.name or source_uuid),
                collection=collection_uuid,
                is_active=False,
                # Ingestion discovery is tag-based; carry the sample's functional
                # tags (fetch/ingest/create/dataingestion/<connector>) onto the
                # clone, which clone() would otherwise strip.
                record_tags=[str(t) for t in (source.recordTags or []) if t],
                transform=lambda body: _rewrite_ingestion_playbook(body, connector, config_id, suffix, agent, version),
            )
            uuid_map[source_uuid] = str(created.get("uuid"))
            clones[source_uuid] = Workflow.model_validate(created)

        create_uuid = None
        if samples.create is not None:
            create_uuid = uuid_map.get(str(samples.create.uuid))

        for source_uuid, clone in list(clones.items()):
            clone_uuid = str(clone.uuid)
            # Re-read with relationships so the steps are inlined objects; the
            # clone response's steps are bare IRIs and carry no references.
            definition = self.client.playbooks.get_definition(clone_uuid, relationships=True).to_dict(by_alias=True)
            patched = _patch_clone_references(definition, uuid_map, create_uuid)
            if patched is not None:
                self.client.playbooks.update(clone_uuid, steps=patched)
            if activate:
                self.client.playbooks.update(clone_uuid, isActive=True)
            clones[source_uuid] = Workflow.model_validate(
                self.client.playbooks.get_definition(clone_uuid, relationships=True).to_dict(by_alias=True)
            )

        def _clone_for(pb: Workflow | None) -> Workflow | None:
            return clones.get(str(pb.uuid)) if pb else None

        buckets = IngestionPlaybooks.model_validate(
            {role: _clone_for(getattr(samples, role)) for role in ("fetch", "ingest", "create", "update")}
        )
        return buckets, list(clones.values())


def _import_job_id(resp: dict[str, Any]) -> str | None:
    """Pull the import-job id out of a Content-Hub install response.

    The install reply is the ``SolutionPack`` record; its async install job is
    the nested ``importJob`` object (``{"@id": "/api/3/import_jobs/<uuid>",
    "uuid": ...}``). Falls back to a top-level ``import_jobs`` IRI if present.
    Note: the response's *top-level* ``uuid`` is the solution pack's, not the
    job's -- don't use it.
    """
    job = resp.get("importJob")
    if isinstance(job, dict):
        uuid = job.get("uuid")
        if isinstance(uuid, str) and uuid:
            return uuid
        iri = job.get("@id")
        if isinstance(iri, str) and iri:
            return iri.rstrip("/").split("/")[-1]
    iri = resp.get("@id")
    if isinstance(iri, str) and "import_jobs" in iri:
        return iri.rstrip("/").split("/")[-1]
    return None


_GLOBAL_VAR_RE = re.compile(r"(globalVars\.)(\w+)")


def _rewrite_ingestion_playbook(
    body: dict[str, Any],
    connector: str,
    config_id: str,
    suffix: str,
    agent: str | None,
    version: str | None = None,
) -> dict[str, Any]:
    """Apply the wizard's per-configuration rewrites to a cloned playbook body.

    Two edits, both of which the UI makes before persisting a clone:

    * **Global-variable namespacing** -- every ``globalVars.X`` reference becomes
      ``globalVars.X_<config_id with dashes as underscores>``, and any bare
      string equal to a renamed variable is renamed with it. Without this, two
      configurations of the same connector silently share ingestion state (last
      pull time, cursors) and interleave their fetches.
    * **Connector binding** -- steps whose ``arguments.connector`` is *this*
      connector get ``arguments.config`` set to the configuration being wired
      up, plus ``arguments.agent`` when the connector runs on an agent. Steps
      calling other connectors (``cyops_utilities`` and friends) are left alone,
      which is exactly what a live ingestion collection looks like.
    """
    renamed: set[str] = set()

    def rename(match: re.Match[str]) -> str:
        renamed.add(match.group(2))
        return f"{match.group(1)}{match.group(2)}_{suffix}"

    serialized = _GLOBAL_VAR_RE.sub(rename, json.dumps(body))
    for name in renamed:
        serialized = serialized.replace(f'"{name}"', f'"{name}_{suffix}"')
    body = json.loads(serialized)

    for step in body.get("steps") or []:
        args = step.get("arguments")
        if isinstance(args, dict) and args.get("connector") == connector:
            args["config"] = config_id
            if agent:
                args["agent"] = agent
            if version:
                # The sample keeps the version it was authored against; an agent
                # runs only what it has installed, so pin the wired version.
                args["version"] = version
    return body


def _patch_clone_references(
    playbook: dict[str, Any],
    uuid_map: dict[str, str],
    create_uuid: str | None,
) -> list[dict[str, Any]] | None:
    """Repoint a clone's cross-playbook references at the other clones.

    Runs after every clone exists, because these references can't be resolved
    during the clone itself:

    * ``params.create_pb_id`` on the *Fetch and Create* step must name the
      **cloned** ``create`` playbook, not the sample one -- otherwise ingestion
      writes records through the shared sample playbook and ignores the
      per-configuration copy;
    * reference steps pointing at a sample playbook's uuid/IRI are remapped onto
      its clone.

    Returns the patched ``steps`` list, or ``None`` when nothing changed.
    """
    steps = playbook.get("steps")
    if not isinstance(steps, list):
        return None
    serialized = json.dumps(steps)
    patched = serialized
    for old, new in uuid_map.items():
        patched = patched.replace(old, new)
    steps = json.loads(patched)

    changed = patched != serialized
    if create_uuid:
        for step in steps:
            if str(step.get("name") or "").strip().lower() != "fetch and create":
                continue
            args = step.setdefault("arguments", {})
            params = args.setdefault("params", {})
            if params.get("create_pb_id") != create_uuid:
                params["create_pb_id"] = create_uuid
                changed = True
    return steps if changed else None
