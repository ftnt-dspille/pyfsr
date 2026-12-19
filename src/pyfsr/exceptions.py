"""Custom exceptions for the FortiSOAR API client."""

from typing import Any

import requests


class FortiSOARException(Exception):
    """Base exception for FortiSOAR API errors.

    Carries the originating ``response`` plus, when available, the HTTP
    ``status_code`` and the FortiSOAR error ``error_type`` (the ``type`` field
    of the error body) so callers -- and agents -- can branch on them without
    re-parsing the response.
    """

    def __init__(self, message: str = None, response=None, *, error_type: str | None = None):
        self.message = message
        self.response = response
        self.error_type = error_type
        self.status_code = getattr(response, "status_code", None)
        super().__init__(self.message)


class NoRunCreatedError(TimeoutError):
    """A trigger was accepted (it returned a task_id) but no run was ever created for it.

    Raised by ``playbooks.wait_for_task`` / ``run_and_wait`` once no run has appeared
    for the task after the no-run grace period. It usually means the playbook's trigger
    is invalid: FortiSOAR accepted the call and dropped it, so the run never starts
    and the playbook looks like it hangs. Subclasses :class:`TimeoutError`, so existing
    ``except TimeoutError`` handlers still catch it.
    """

    def __init__(self, task_id: str, grace_s: float):
        self.task_id = task_id
        self.grace_s = grace_s
        super().__init__(
            f"trigger accepted but no run was created for task {task_id!r} within {grace_s:g}s; "
            "the playbook's trigger may be invalid (check the start step: stepType and arguments, "
            "and the trigger type). Run debug_playbook_run or inspect the stored start step."
        )


class ValidationError(FortiSOARException):
    """Raised when API request validation fails."""

    pass


class ConfigValidationError(ValidationError):
    """Raised when a connector configuration fails structural validation.

    Carries field-level problems from :meth:`~pyfsr.api.connectors.ConnectorsAPI.validate_config`
    so callers see exactly which field failed and why, without needing a server roundtrip.
    """

    def __init__(
        self,
        message: str = None,
        response=None,
        *,
        error_type: str | None = None,
        errors: list[dict[str, Any]] | None = None,
    ):
        self.errors = errors or []
        super().__init__(message, response, error_type=error_type)


class ConfigurationExistsError(FortiSOARException):
    """Raised when creating a configuration with a name that already exists.

    Raised by :meth:`~pyfsr.api.connectors.ConnectorsAPI.create_configuration`
    when ``exist_ok=False`` (the default) and the server rejects the write with
    a unique constraint violation on ``(name, connector, agent)``. Includes a
    helpful hint about using ``exist_ok=True`` or ``upsert_configuration()``.
    """

    def __init__(self, connector: str, name: str, message: str = None, response=None, *, error_type: str | None = None):
        self.connector = connector
        self.name = name
        msg = message or (
            f"a configuration named {name!r} already exists for this connector -- "
            f"use upsert_configuration(...) or create_configuration(..., exist_ok=True)"
        )
        super().__init__(msg, response, error_type=error_type)


class PicklistResolutionError(ValidationError):
    """Raised when a friendly picklist value can't be mapped to an IRI.

    Carries the offending field/value, the picklist name, and the valid options
    so callers (and AIs) get an actionable message instead of a server 400.
    """

    def __init__(self, field: str, value, picklist: str, valid_values: list[str], *, message: str | None = None):
        self.field = field
        self.value = value
        self.picklist = picklist
        self.valid_values = valid_values
        if message is None:
            shown = ", ".join(valid_values[:25]) + ("  …" if len(valid_values) > 25 else "")
            message = f"{field}={value!r} is not a valid '{picklist}' value. Valid ({len(valid_values)}): {shown}"
        super().__init__(message)


class ConnectorConfigNotFoundError(ValidationError):
    """Raised when a named connector configuration doesn't exist.

    Falling back to the connector's *default* configuration on an unknown name
    is worse than failing: the default is frequently a stale or reclaimed
    instance, so a caller with a typo'd (or forgotten) ``config=`` silently
    talks to the WRONG tenant and fails much later with something unrelated --
    a DNS error, an auth error, an empty result set.

    Carries the connector, the requested name, and the names that do exist.
    """

    def __init__(self, connector: str, config_name: str, available: list[str]):
        self.connector = connector
        self.config_name = config_name
        self.available = available
        shown = ", ".join(repr(n) for n in available) or "(none)"
        super().__init__(
            f"{connector!r} has no configuration named {config_name!r}. Available ({len(available)}): {shown}"
        )


class AuthenticationError(FortiSOARException):
    """Raised when authentication fails."""

    pass


class ResourceNotFoundError(FortiSOARException):
    """Raised when a requested resource is not found."""

    pass


class PermissionError(FortiSOARException):
    """Raised when the user lacks required permissions."""

    pass


class APIError(FortiSOARException):
    """Generic API error."""

    pass


class ResponseParseError(FortiSOARException):
    """Raised when a 2xx response body isn't valid JSON.

    A success status code with an unparseable body (HTML from a proxy/load
    balancer, a truncated stream, an empty body where JSON was expected) used
    to surface as a raw ``json.JSONDecodeError`` pointing at ``client.py``, not
    at the caller's actual problem. This carries the status code and a text
    preview so the real cause -- usually "the request never reached FortiSOAR
    at all" -- is visible without re-running with a debugger.
    """

    def __init__(self, response=None, *, preview: str | None = None):
        status = getattr(response, "status_code", None)
        content_type = ""
        if response is not None:
            content_type = response.headers.get("Content-Type", "") if hasattr(response, "headers") else ""
        msg = f"response body is not valid JSON (status={status}, content-type={content_type!r})"
        if preview:
            msg += f"\nbody preview: {preview[:500]!r}"
        super().__init__(msg, response)


class ApikeyCreateUnavailable(APIError):
    """API-key creation/regeneration is blocked by the FortiSOAR
    ``encrypt(preserve_compatibility)`` bug.

    A 7.6.5 / 8.0.0 / 8.0.1 product bug: when the global ``API-KEYS.retrievable_mode``
    flag is on, the calls that mint key material (``POST /api/auth/users`` and
    the lifecycle PUT's ``REGENERATE``) hit a broken ``apikeys_helper.so``
    branch that calls ``PasswordModule.encrypt(..., preserve_compatibility=...)``,
    but the shipped ``PasswordModule.so`` has no such parameter → HTTP 400
    ``encrypt() got an unexpected keyword argument 'preserve_compatibility'``.
    pyfsr no longer toggles ``retrievable_mode`` on (the trigger), but it can
    still be on for other reasons (manual toggle, another tool, a prior pyfsr
    version) -- so the key-minting methods detect the signature and raise this
    so the caller gets the workaround instead of a cryptic encrypt traceback.

    Fix: ``client.auth_config.set_api_key_retrievable(False)``, then retry.
    """

    def __init__(self, response=None, original_message: str | None = None):
        msg = (
            "API-key creation/regeneration is blocked by the FortiSOAR "
            "'encrypt(preserve_compatibility)' product bug (7.6.5 / 8.0.0 / 8.0.1 "
            "with API-KEYS.retrievable_mode on). "
            "Fix: client.auth_config.set_api_key_retrievable(False), then retry."
        )
        if original_message:
            msg = f"{msg}\nServer error: {original_message}"
        super().__init__(msg, response)


class UnsupportedAuthOperationError(FortiSOARException):
    """Operation not supported with current authentication method"""

    def __init__(self, operation: str, auth_type: str, message: str | None = None):
        self.operation = operation
        self.auth_type = auth_type
        msg = message or f"Operation '{operation}' is not supported with {auth_type} authentication"
        super().__init__(msg)


class RepoError(FortiSOARException):
    """Base for content-repository (``repo.fortisoar.fortinet.com``) errors."""

    pass


class RepoUnreachableError(RepoError):
    """The public content repository could not be reached.

    Raised by the :mod:`pyfsr.repo` download helpers when a connectivity
    preflight (or the download itself) fails with a connection/timeout error --
    i.e. no FDN access, an air-gapped box, or a firewall -- as opposed to the
    repo being reachable but not having the requested artifact
    (:class:`RepoArtifactNotFoundError`). Callers can branch on the two to tell
    "can't reach the repo" from "that version doesn't exist".
    """

    def __init__(self, message: str | None = None, *, url: str | None = None):
        self.url = url
        super().__init__(message or f"content repository unreachable{f' ({url})' if url else ''}")


class RepoArtifactNotFoundError(RepoError):
    """The repo is reachable but has no artifact at the requested name/version.

    A genuine 404 -- the host answered, the path just doesn't exist (bad slug or
    a version that was never published / has been pulled).
    """

    def __init__(self, message: str | None = None, *, url: str | None = None):
        self.url = url
        super().__init__(message or f"no artifact at {url}" if url else (message or "artifact not found"))


class WidgetError(FortiSOARException):
    """Base for ``client.widgets`` upload/publish errors."""

    pass


class WidgetUploadConflict(WidgetError):
    """Upload rejected because that exact name+version is already staged.

    Raised when ``POST /api/3/solutionpacks/install?$type=widget`` 400s with
    ``"Widget with Name - <n> Version - <v> already exists in widget
    workspace."`` -- i.e. ``upload(..., replace=False)`` against a version
    that's already sitting in the development workspace. Retry with
    ``replace=True`` to overwrite it.
    """

    def __init__(self, message: str | None = None, *, name: str | None = None, version: str | None = None):
        self.name = name
        self.version = version
        super().__init__(message or f"widget {name!r} version {version!r} already exists in the workspace")


class WidgetIncompatible(WidgetError):
    """A widget's ``metadata.compatibility`` will be refused by the target box.

    Raised *before* anything is uploaded, from the same rule the appliance
    applies (``WidgetController::checkCompatibilityVersion``): the **highest**
    listed version must be >= 7.0.2 and <= the box's version. Through the Import
    Wizard the appliance swallows this rejection, so the import reports
    "Import Complete" with the widget silently missing -- hence the fail-fast.
    """

    def __init__(
        self,
        message: str,
        *,
        name: str | None = None,
        compatibility: list[str] | None = None,
        platform_version: str | None = None,
    ):
        self.name = name
        self.compatibility = compatibility
        self.platform_version = platform_version
        super().__init__(message)


class WidgetWontBootstrap(WidgetError):
    """A widget would upload cleanly but fail to render on the box.

    Raised *before* anything is uploaded, from the same static rules the widget
    harness linter enforces (controller must be in the ``DevCtrl`` form the
    platform publish derives the live ``Ctrl`` from; no bundled library may call
    ``define()`` on its UMD AMD branch). Unlike :class:`WidgetIncompatible` the
    appliance accepts the upload -- the widget just renders as raw template text
    ({{ }}) because its controller never registers under the name the platform
    looks up, or its bundled lib aborts widget bootstrap. ``problems`` carries the
    ``(code, message)`` pairs from :func:`pyfsr.widget_dev.widget_bootstrap_problems`.
    """

    def __init__(
        self,
        message: str,
        *,
        name: str | None = None,
        problems: list[tuple[str, str]] | None = None,
    ):
        self.name = name
        self.problems = problems or []
        super().__init__(message)


class BundledInstallersSkipped(FortiSOARException):
    """A Content Hub install of a pack whose bundled connectors/widgets it would skip.

    Raised by :meth:`pyfsr.api.solution_packs.SolutionPackAPI.install_from_file`
    *before* uploading. Content Hub imports a pack as a "SolutionPack Import",
    which installs bundled ``tgz`` connectors and widgets only from Fortinet's
    catalog, never from the zip. Import the same zip with
    ``client.import_config.import_file(path)`` (the Import Wizard), or pass
    ``force=True`` to install without them.
    """

    def __init__(self, message: str, *, path: str | None = None, installers: list[str] | None = None):
        self.path = path
        self.installers = installers or []
        super().__init__(message)


class WidgetNotInstalled(WidgetError):
    """An import was told to install a bundled widget, finished, and the widget is not on the box."""

    def __init__(self, message: str, *, names: list[str] | None = None):
        self.names = names or []
        super().__init__(message)


class WidgetPublishError(WidgetError):
    """A widget publish did not settle live (``draft:false, installed:true``).

    Raised by :meth:`~pyfsr.api.widgets.WidgetsAPI.deploy` when the post-publish
    settle-poll times out without observing the target version live -- either
    the publish silently reverted or the asset extraction lagged past
    ``timeout``. Includes the target host and the last-observed record so
    callers can tell "never went live" from "stuck on an old version".
    """

    def __init__(
        self,
        message: str | None = None,
        *,
        host: str | None = None,
        name: str | None = None,
        version: str | None = None,
    ):
        self.host = host
        self.name = name
        self.version = version
        super().__init__(
            message
            or f"widget {name!r} version {version!r} did not settle live on {host!r} "
            "(still draft/uninstalled after publish)"
        )


# Substrings the appliance returns (as 5xx bodies / error messages) while it is
# mid-migrate -- a publish *or* a module-bearing import runs a full backup + DB
# migrate + cache-rebuild cycle, during which the API is briefly unavailable and
# surfaces transient state strings ("System Backup", "Clearing Cache", "Schema
# Update", "Decrypt Database", …) instead of real errors.
_MIGRATE_TRANSIENT_MARKERS = (
    "decrypt database",
    "encrypt database",
    "cleaning up old backups",
    "creating backup",
    "taking backup",
    "system backup",
    "restoring",
    "migrat",  # "migrating" / "migration in progress"
    "schema update",
    "clearing cache",
    "generating models",
    "backup",
    "service temporarily unavailable",
    "service unavailable",
    "bad gateway",
    "gateway time-out",
    "gateway timeout",
)


def is_migrate_transient(exc: Exception) -> bool:
    """True if ``exc`` is a transient state surfaced while a migrate is in flight.

    Both a publish and an import that carries schema changes drive the appliance
    through a backup + DB migrate + cache-rebuild cycle. During that window the
    API is briefly down, returning 5xx and/or state strings like "System Backup"
    / "Clearing Cache" / "Schema Update" rather than a real error. We treat any
    5xx, plus any error message matching a known migrate-cycle marker, as "still
    working" so pollers keep waiting instead of failing.
    """
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and status >= 500:
        return True
    # A read timeout or dropped connection during the migrate is the outage itself:
    # the appliance accepted the publish/import and is now mid-cycle (the PUT can
    # block past the client timeout). The poller confirms the real outcome via the
    # source-of-truth status endpoint, so treat these as "still working".
    if isinstance(exc, (requests.exceptions.Timeout, requests.exceptions.ConnectionError)):
        return True
    text = " ".join(str(getattr(exc, attr, "") or "") for attr in ("message", "error_type")).lower() or str(exc).lower()
    return any(marker in text for marker in _MIGRATE_TRANSIENT_MARKERS)


def describe_migrate_failure(status, message) -> str:
    """Build an actionable message for a failed publish/import migrate.

    ``status`` / ``message`` come from the failure's source of truth -- an import
    job record (``status``/``errorMessage``) or a ``/api/publish/error`` body
    (``status``/``message``). For the half-applied-migration wedge (Postgres
    ``42P07`` / "already exists" / "Duplicate table") it appends remediation
    guidance, since pyfsr cannot repair appliance DB state over the API.
    """
    raw = str(message or "")
    msg = f"publish/migrate failed: {status}"
    if raw:
        msg += f" ({raw})"
    low = raw.lower()
    if "already exists" in low or "42p07" in low or "duplicate" in low:
        msg += (
            "\nThis is a half-applied migration: a prior migrate created a DB object "
            "(often an index, e.g. from a tableName rename) without recording it, so the "
            "appliance's CREATE (no IF NOT EXISTS) now fails on every publish/import. "
            "pyfsr cannot fix appliance DB state over the API -- drop the orphaned relation "
            "named in the error on the FortiSOAR Postgres node (or restore a pre-migrate "
            "backup), then retry. To avoid re-triggering it, import the offending module "
            "with resolve='skip_schema' (don't re-apply the schema change)."
        )
    return msg


def _rollup_bulk_failures(failures: list) -> str | None:
    """Turn a bulk endpoint's ``failure`` array into one readable message.

    Each entry looks like::

        POST method for object at index #0 in the request payload failed with
        error: {"type":"ForeignKeyConstraintViolationException","message":"Foreign
        key violation on field 'collection' with data '<uuid>' is not a valid
        entry of type 'workflow_collections'."}

    The useful part is the embedded JSON, so unwrap it when present.
    """
    import json as _json

    parts: list[str] = []
    for entry in failures:
        text = entry if isinstance(entry, str) else str(entry)
        inner = None
        marker = "failed with error:"
        if marker in text:
            candidate = text.split(marker, 1)[1].strip()
            try:
                inner = _json.loads(candidate)
            except Exception:
                inner = None
        if isinstance(inner, dict):
            etype, emsg = inner.get("type"), inner.get("message")
            parts.append(f"{etype}: {emsg}" if etype and emsg else (emsg or etype or text))
        else:
            parts.append(text)
    rolled = "; ".join(p for p in parts if p)
    return rolled or None


def _extract_message(error_data):
    """Pull a human-readable message out of a FortiSOAR/Symfony error body.

    FortiSOAR returns at least two error shapes:

    - ``{"message": "..."}`` -- the simple form.
    - Symfony validation errors -- ``{"title": "Validation Failed", "detail": "...",
      "violations": [{"propertyPath": "...", "title": "..."}]}`` with **no** ``message``
      key. Reading only ``message`` collapsed these to "Unknown error occurred", hiding the
      real cause (e.g. an invalid attribute ``type`` rejected at ``/api/publish``).

    Prefer ``detail`` (most specific), then a rollup of ``violations``, then ``title``,
    then ``message``. Returns None if nothing usable is present.
    """
    if not isinstance(error_data, dict):
        return str(error_data) or None
    # Bulk endpoints (/api/3/bulkupsert/*) answer with {"success": [...],
    # "failure": ["POST method for object at index #N ... failed with error: {json}"]}
    # and carry NO top-level "message", so this used to collapse to "Unknown error
    # occurred" -- hiding, for example, a foreign-key violation naming the exact
    # missing collection. Unwrap the embedded JSON so the real cause survives.
    failures = error_data.get("failure")
    if isinstance(failures, list) and failures:
        rolled = _rollup_bulk_failures(failures)
        if rolled:
            return rolled
    if error_data.get("message"):
        return error_data["message"]
    if error_data.get("detail"):
        detail = error_data["detail"]
        if isinstance(detail, str):
            return detail
        if isinstance(detail, list):
            # FastAPI/Starlette validation errors (the fsr-ai /api/ai/* routes):
            # [{"loc": ["query", "model_id"], "msg": "Field required", ...}] --
            # returning the raw list crashed callers that str/lowers the message
            # (handle_api_error's guardrail check) with AttributeError instead of
            # raising the real APIError.
            parts = []
            for item in detail:
                if isinstance(item, dict) and item.get("msg"):
                    loc = ".".join(str(p) for p in item.get("loc", []) or [])
                    parts.append(f"{loc}: {item['msg']}" if loc else str(item["msg"]))
                else:
                    parts.append(str(item))
            rolled = "; ".join(p for p in parts if p)
            if rolled:
                return rolled
        return str(detail)
    # DAS (/api/auth/*) bodies carry the message under a capital "Error" key
    # (e.g. the license endpoints' {"Error": "The server encountered an error
    # ..."}); without this they degraded to "Unknown error occurred".
    if error_data.get("Error"):
        return error_data["Error"] if isinstance(error_data["Error"], str) else str(error_data["Error"])
    # fsr-ai routes answer failures with {"error": "..."} (e.g. the LLM-config
    # verify endpoint's 500 {"error": "Internal server error"}).
    if error_data.get("error"):
        return error_data["error"] if isinstance(error_data["error"], str) else str(error_data["error"])
    # das (/api/auth/*) answers some failures with {"reason": "..."} -- e.g. the
    # user-administration route's 400 {"reason": "Invalid credentials or account
    # locked"}; without this it degraded to "Unknown error occurred".
    if error_data.get("reason"):
        return error_data["reason"] if isinstance(error_data["reason"], str) else str(error_data["reason"])
    violations = error_data.get("violations")
    if isinstance(violations, list) and violations:
        parts = []
        for v in violations:
            if not isinstance(v, dict):
                continue
            path, title = v.get("propertyPath"), v.get("title") or v.get("message")
            parts.append(f"{path}: {title}" if path and title else (title or path or ""))
        rolled = "; ".join(p for p in parts if p)
        if rolled:
            return rolled
    return error_data.get("title")


def _extract_module_from_url(response) -> str | None:
    """Try to extract a module name from the request URL (best-effort).

    If the request was to an endpoint like /api/3/records/modulename/...,
    returns 'modulename'. Otherwise returns None.
    """
    url = getattr(response, "url", "")
    if not isinstance(url, str):
        return None
    # Attempt to extract module name from /api/3/records/<module>/ pattern
    import re

    match = re.search(r"/api/3/records/([a-z_][a-z0-9_]*)", url, re.IGNORECASE)
    if match:
        return match.group(1)
    return None


def handle_api_error(response):
    """Convert API error responses to appropriate exceptions."""
    try:
        error_data = response.json()
    except Exception:
        error_data = {"message": response.text}
    # Some gateways answer errors with a bare JSON string (e.g. the syslog
    # config store returns the validation transcript as a quoted string).
    if not isinstance(error_data, dict):
        error_data = {"message": str(error_data)}

    error_type = error_data.get("type", "")
    message = _extract_message(error_data) or "Unknown error occurred"

    # Teamless-actor guardrail. FortiSOAR refuses record create/update from a
    # principal that is on no team ("A user must be on at least one team in
    # order to create records"). For an API key this is silent misconfiguration
    # -- the key authenticates fine and reads work, but every write is rejected.
    # Surface the actual cause and the fix instead of the bare server string.
    # Matched on the message (the status varies: 400 on create, 403 on update).
    if "must be on at least one team" in message.lower():
        hint = (
            "The authenticated principal is not assigned to any team, so FortiSOAR "
            "refuses record create/update. If this is an API key, give the key a team "
            "(Settings > API Keys, or add it to a team's `actors`); a key with an empty "
            "`teams` cannot write. Otherwise use a username/password (JWT) client whose "
            "user is on a team -- FortiSOAR(base_url, username=..., password=...)."
        )
        raise PermissionError(f"{message}\n\n{hint}", response, error_type=error_type)

    if response.status_code == 400:
        if "ValidationException" in error_type:
            raise ValidationError(message, response, error_type=error_type)
        raise APIError(message, response, error_type=error_type)
    elif response.status_code == 401:
        raise AuthenticationError(message, response, error_type=error_type)
    elif response.status_code == 403:
        # Enrich 403 PermissionError with RBAC guidance for newly-created modules
        module_hint = _extract_module_from_url(response)
        hint = (
            "If this is a newly created module, it may have no role permissions yet -- "
            "grant with client.roles.grant_module_permissions(role, module='<module>') "
            "or pass grant_to=[...] to create_module()."
        )
        if module_hint:
            hint = (
                f"If this is a newly created module, it may have no role permissions yet -- "
                f"grant with client.roles.grant_module_permissions(role, module='{module_hint}') "
                f"or pass grant_to=[...] to create_module()."
            )
        enriched_message = f"{message}\n\n{hint}"
        raise PermissionError(enriched_message, response, error_type=error_type)
    elif response.status_code == 404:
        raise ResourceNotFoundError(message, response, error_type=error_type)
    else:
        raise APIError(message, response, error_type=error_type)
