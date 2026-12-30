"""Main client class for FortiSOAR API"""

import logging
import os
import re
import sys
import time
import warnings
from collections import deque
from typing import TYPE_CHECKING, Any, Literal, overload
from urllib.parse import urljoin, urlparse, urlunparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .api.actors import ActorsAPI
from .api.agents import AgentsAPI
from .api.ai import AIApi
from .api.alerts import AlertsAPI
from .api.api_keys import ApiKeysAPI
from .api.api_users import ApiKeyUsersAPI
from .api.app_config import AppConfigAPI
from .api.app_settings import AppSettingsAPI
from .api.appliances import ApplianceAPI
from .api.attachments import AttachmentsAPI
from .api.audit import AuditAPI
from .api.auth_config import AuthConfigAPI
from .api.branding import BrandingAPI
from .api.comments import CommentsAPI
from .api.connectors import ConnectorsAPI
from .api.content_hub import ContentHubSearch
from .api.dashboards import DashboardsAPI
from .api.email_settings import EmailSettingsAPI
from .api.export_config import ExportConfigAPI
from .api.export_templates import ExportTemplatesAPI
from .api.feeds import IngestFeedsAPI
from .api.health_monitoring import HealthMonitoringAPI
from .api.import_config import ImportConfigAPI
from .api.incidents import IncidentsAPI
from .api.indicator_extraction import IndicatorExtractionAPI
from .api.ldap_config import LdapAPI
from .api.log_forwarding import LogForwardingAPI
from .api.manual_input import ManualInputAPI
from .api.mitre import MitreAPI
from .api.modules import ModulesAPI
from .api.modules_admin import ModulesAdminAPI
from .api.multitenancy import MultitenancyAPI
from .api.native_mcp import NativeMCPApi
from .api.notifications import NotificationsAPI
from .api.password_policy import PasswordPolicyAPI
from .api.picklists import PicklistsAPI
from .api.playbooks import PlaybooksAPI
from .api.proxy import ProxyAPI
from .api.reporting import ReportingAPI
from .api.retention import RetentionAPI
from .api.roles import RolesAPI
from .api.routers import RoutersAPI
from .api.rules import RulesAPI
from .api.saml import SamlAPI
from .api.saved_filters import SavedFiltersAPI
from .api.schedules import SchedulesAPI
from .api.search import SearchAPI
from .api.sla import SlaAPI
from .api.solution_packs import SolutionPackAPI
from .api.system import SystemAPI
from .api.system_queries import SystemQueriesAPI
from .api.system_settings import SystemSettingsAPI
from .api.tags import TagsAPI
from .api.tasks import TasksAPI
from .api.taxii import TaxiiAPI
from .api.teams import TeamsAPI
from .api.threat_intel import ThreatIntelAPI
from .api.user_settings import UserSettingsAPI
from .api.users import UsersAPI
from .api.view_templates import ViewTemplatesAPI
from .api.views import ViewsAPI
from .api.wf_tools import WfToolsAPI
from .api.widgets import WidgetsAPI
from .api.workflow_collections import WorkflowCollectionsAPI
from .api.workload import WorkloadAPI
from .auth.api_key import APIKeyAuth
from .auth.base import BaseAuth
from .auth.user_pass import UserPasswordAuth
from .exceptions import FortiSOARException, ResponseParseError, handle_api_error

if TYPE_CHECKING:
    from .appliance import Appliance
from .models import (
    AggregateRow,
    Alert,
    ApiKey,
    Comment,
    FileRecord,
    Incident,
    ModuleDescribe,
    ModuleEntry,
    Role,
    Task,
    Team,
    User,
    VersionInfo,
    Workflow,
    WorkflowCollection,
)
from .records import RecordSet, resolve_record_path
from .utils.file_operations import FileOperations

logger = logging.getLogger("pyfsr")

# Header names whose values are secrets and must never be logged in full.
_SENSITIVE_HEADERS = {"authorization", "x-api-key", "cookie", "csrf-token"}


def _mask_headers(headers: dict) -> dict:
    """Return a copy of ``headers`` with sensitive values masked for logging.

    Keeps a short, non-secret prefix (e.g. the ``API-KEY`` / ``Bearer`` scheme)
    so logs stay diagnosable without exposing the credential.
    """
    masked: dict = {}
    for key, value in headers.items():
        if key.lower() in _SENSITIVE_HEADERS and isinstance(value, str) and value:
            scheme = value.split(" ", 1)[0] if " " in value else ""
            masked[key] = f"{scheme} ***".strip() if scheme else "***"
        else:
            masked[key] = value
    return masked


_SENSITIVE_KEY_PARTS = ("password", "passwd", "secret", "token", "apikey", "api_key", "private_key", "credential")


def _mask_payload(value):
    """Return a copy of a request/response body with secret-looking values masked for logging.

    Any dict key whose lower-cased name contains a sensitive part (password,
    secret, token, ...) has its value replaced by ``"***"``, at any depth.
    """
    if isinstance(value, dict):
        return {
            k: (
                "***"
                if isinstance(k, str) and any(p in k.lower() for p in _SENSITIVE_KEY_PARTS) and v
                else _mask_payload(v)
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_mask_payload(v) for v in value]
    return value


#: Longest non-JSON response body (characters) written to the log.
_LOG_TEXT_LIMIT = 1000
# "Bearer <token>" / "API-KEY <token>" in a header or an echoed error message.
_SCHEME_TOKEN_RE = re.compile(r"(?i)\b(Bearer|API-KEY)\s+[A-Za-z0-9._~+/=-]+")
# key=value, key: value and "key": "value" where the key names a secret (any case, any prefix).
_SECRET_PAIR_RE = re.compile(
    r"""(?i)(["']?[\w-]*(?:password|passwd|secret|token|apikey|api_key|api-key|private_key|credential)[\w-]*["']?"""
    r"""\s*[:=]\s*["']?)([^\s"'&<,;}]+)"""
)
# A JWT: three base64url segments, the first a JSON header ("eyJ...").
_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}")
# A long opaque run (base64/hex-looking token) with no spaces or path separators.
_OPAQUE_RUN_RE = re.compile(r"[A-Za-z0-9_+-]{40,}")


def _mask_text(text: str, limit: int | None = _LOG_TEXT_LIMIT) -> str:
    """Return a non-JSON body (HTML, plain text, truncated garbage) masked for logging.

    Applies the same intent as ``_mask_payload`` to free text: bearer and API-key
    tokens, secret-named key/value pairs, JWTs and long opaque
    token-looking runs are replaced by ``***``. Masking runs before the length
    cap so a secret is never shown in part. Text longer than ``limit`` is cut and
    marked with ``...``.
    """
    masked = _SCHEME_TOKEN_RE.sub(lambda m: f"{m.group(1)} ***", text)
    masked = _SECRET_PAIR_RE.sub(lambda m: f"{m.group(1)}***", masked)
    masked = _JWT_RE.sub("***", masked)
    masked = _OPAQUE_RUN_RE.sub("***", masked)
    if limit is not None and len(masked) > limit:
        return masked[:limit] + "..."
    return masked


#: Bulk routes whose per-row sub-requests reject API keys ("Invalid credentials.").
_BULK_ROUTES = ("/api/3/bulkupsert/", "/api/3/insert/", "/api/3/update/", "/api/3/delete/")
# A create or update of an Actor: the collection or one record, not a sub-route.
_ACTOR_WRITE = re.compile(r"/api/3/(people|appliances|api_keys)(/[^/?]+)?/?(\?.*)?")


class FortiSOAR:
    """
    Main FortiSOAR client class for interacting with the FortiSOAR API.
    """

    #: The instance-registry alias this client was built from, when created via
    #: :meth:`~pyfsr.instances.InstanceRegistry.client`. Lets appliance-backed
    #: APIs (e.g. ``delete_module(drop_orphan_tables=True)``) auto-resolve the
    #: matching ``[instances.<alias>.appliance]`` SSH profile. ``None`` for
    #: directly-constructed clients.
    _instance_alias: str | None = None

    def __init__(
        self,
        base_url: str,
        auth: str | tuple | None = None,
        *,
        username: str | None = None,
        password: str | None = None,
        token: str | None = None,
        api_key: str | None = None,
        verify_ssl: bool = True,
        suppress_insecure_warnings: bool = False,
        verbose: bool = False,
        port: int | None = None,
        timeout: int | float | None = 30,
        max_retries: int = 2,
        retry_backoff_factor: float = 0.5,
        retry_status_forcelist: tuple[int, ...] = (429, 500, 502, 503, 504),
        dry_run: bool = False,
        http_trace: bool = False,
        public: bool = False,
    ):
        """
        Initialize the FortiSOAR client.

        Args:
           base_url (str): The base URL for the FortiSOAR API.
           auth (str | tuple, optional): **Deprecated.** Legacy positional auth --
               an API-key ``str`` or a ``(username, password)`` tuple. Prefer the
               explicit keywords below.
           username (str, optional): Login user, paired with ``password`` for
               credential auth.
           password (str, optional): Login password. Given *without* ``username``
               it is treated as an API key (a lone secret is almost always a key).
           token (str, optional): API key for token auth. ``api_key`` is an alias.
           api_key (str, optional): Alias for ``token``.
           public (bool, optional): Build a no-auth client for FortiSOAR's
               *unauthenticated* endpoints only (``version``, and the public
               license API -- ``deploy_license_public`` / ``install_flex_license``
               / ``deploy_flex_license``). Takes no credentials and makes no auth
               call on construction, so it works on a fresh or license-locked
               appliance (``FSR-Auth-018`` duplicate-license lockout) where no
               credential authenticates. Authenticated calls are unsupported on
               such a client. Defaults to False.
           verify_ssl (bool, optional): Whether to verify SSL certificates. Defaults to True.
           suppress_insecure_warnings (bool, optional): Whether to suppress insecure request
               warnings. Defaults to False; they are always suppressed when ``verify_ssl`` is False.
           port (int, optional): Port to connect to. Overrides any port in base_url.
               Falls back to the ``FSR_PORT`` environment variable when omitted
               (same var :meth:`pyfsr.config.EnvConfig.from_env` reads), so a
               host-only ``base_url`` plus a separately-set ``FSR_PORT`` still
               connects to the right port instead of silently using the
               default.
               Defaults to None (uses 443 for HTTPS).
           timeout (int | float, optional): Per-request timeout in seconds applied
               to every call (individual requests may override via ``timeout=``).
               Defaults to 30; pass None to disable.
           max_retries (int, optional): Automatic retries for transient failures
               (connection errors and 429/5xx) on idempotent methods, with
               exponential backoff. Defaults to 2; pass 0 to disable.
           retry_backoff_factor (float, optional): urllib3 backoff factor between
               retries (delay ~= backoff_factor * (2 ** (retry_number - 1))).
               Defaults to 0.5 (0.5s, 1s, ...). Tune this for a chatty polling
               loop (e.g. a lower factor) or a box known to need longer
               recovery windows (a higher one) without hand-rolling your own
               retry adapter.
           retry_status_forcelist (tuple[int, ...], optional): HTTP status codes
               that trigger a retry. Defaults to ``(429, 500, 502, 503, 504)``.
           dry_run (bool, optional): When True, mutating requests (POST/PUT/PATCH/
               DELETE) are **not** sent -- they are logged and a synthetic success
               response is returned instead. Reads (GET/HEAD/OPTIONS) pass through
               normally. Lets callers exercise their write path without touching the
               appliance. Defaults to False.
           http_trace (bool, optional): When True, log full outgoing and incoming
               HTTP bodies to stderr for debugging. Defaults to False; no overhead
               when disabled.

        Raises:
            ValueError: If the provided authentication method is invalid.
        """
        # Private logging configuration
        self._log_level = logging.INFO
        self._log_file = "logs/fortisoar.log"
        self._max_log_size = 10 * 1024 * 1024  # 10MB
        self._backup_count = 5
        self.http_trace = http_trace

        # Setup logging if enabled
        self.verbose = verbose
        if verbose:
            # Create formatter
            formatter = logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")

            # Ensure log directory exists
            log_dir = os.path.dirname(os.path.abspath(self._log_file))
            os.makedirs(log_dir, exist_ok=True)

            # Create rotating file handler
            file_handler = logging.FileHandler(self._log_file)
            file_handler.setFormatter(formatter)
            logger.addHandler(file_handler)

            # Also add console handler
            console_handler = logging.StreamHandler()
            console_handler.setFormatter(formatter)
            logger.addHandler(console_handler)

            logger.setLevel(self._log_level)

        # Ensure base_url starts with https://
        if not base_url.startswith("https://"):
            base_url = f"https://{base_url}"
        base_url = base_url.rstrip("/")

        # Apply explicit port, overriding any port already in the URL. If no
        # port was passed, fall back to FSR_PORT from the environment -- the
        # same var EnvConfig.from_env() reads. Without this, a script that
        # builds FortiSOAR(base_url=os.environ["FSR_BASE_URL"], ...) by hand
        # (rather than going through EnvConfig) silently drops FSR_PORT when
        # it's set separately from the host, and gets a confusing auth
        # failure against the wrong port instead of a hint. Matches
        # EnvConfig's precedence: FSR_PORT wins over any port already in the
        # URL, since that's what EnvConfig.from_env().client() already does.
        if port is None:
            port_env = (os.environ.get("FSR_PORT") or "").strip()
            if port_env:
                try:
                    port = int(port_env)
                except ValueError:
                    port = None
        if port is not None:
            parsed = urlparse(base_url)
            netloc = f"{parsed.hostname}:{port}"
            base_url = urlunparse(parsed._replace(netloc=netloc))

        self.base_url: str = base_url

        if self.verbose:
            logger.info(f"Initializing FortiSOAR client for {self.base_url}")
            logger.info(f"Logging to file: {self._log_file}")

        self.timeout = timeout
        # Every request's wall time, newest last: {"method", "path", "status",
        # "seconds", "at" (time.monotonic() at completion)}; "status" is the exception name when no response came back.
        # A timed-out GET's entry spans all of urllib3's retries, so a call that
        # is quietly retried shows up as one very slow line, not a fast one.
        self.request_timings: deque[dict[str, Any]] = deque(maxlen=1000)
        self.dry_run = dry_run
        self._version_cache: str | dict[str, Any] | None = None
        self.session = requests.Session()
        self.session.verify = verify_ssl
        self.verify_ssl = verify_ssl

        # Retry transient failures (connect errors + 429/5xx) on idempotent
        # methods with exponential backoff; writes are never auto-retried.
        if max_retries:
            retry = Retry(
                total=max_retries,
                connect=max_retries,
                read=max_retries,
                status=max_retries,
                backoff_factor=retry_backoff_factor,
                status_forcelist=retry_status_forcelist,
                allowed_methods=frozenset({"GET", "HEAD", "OPTIONS"}),
                raise_on_status=False,
            )
            adapter = HTTPAdapter(max_retries=retry)
            self.session.mount("https://", adapter)
            self.session.mount("http://", adapter)
        # Verification was turned off on purpose: a warning on every request repeats that choice and buries the output.
        if suppress_insecure_warnings or not verify_ssl:
            requests.packages.urllib3.disable_warnings(requests.packages.urllib3.exceptions.InsecureRequestWarning)

        # Setup authentication. `public=True` builds a no-auth client for the
        # unauthenticated endpoints (version, /api/public/license) -- the only way
        # in on a fresh or license-locked appliance, where no credential works.
        if public:
            if auth is not None or username or password or token or api_key:
                raise ValueError("public=True takes no credentials (it is for unauthenticated endpoints).")
            from .auth.no_auth import NoAuth

            self.auth = NoAuth(self.base_url, verify_ssl)
        else:
            self.auth = self._resolve_auth(
                auth=auth,
                username=username,
                password=password,
                token=token or api_key,
            )

        # Apply authentication headers
        self.session.headers.update(self.auth.get_auth_headers())

        # Initialize API interfaces
        self.alerts: AlertsAPI = AlertsAPI(self)

        # Typed CRUD shortcuts for the common SOC record modules
        self.incidents: IncidentsAPI = IncidentsAPI(self)
        self.tasks: TasksAPI = TasksAPI(self)
        self.comments: CommentsAPI = CommentsAPI(self)

        # Initialize file operations utility
        self.files: FileOperations = FileOperations(self)

        # Attachment records (upload + link), and export templates
        self.attachments: AttachmentsAPI = AttachmentsAPI(self)
        self.export_templates: ExportTemplatesAPI = ExportTemplatesAPI(self)

        # Public content-repository downloads (standalone, unauthenticated):
        # client.repo.download_connector(...) etc. The module needs no client,
        # but exposing it here keeps discovery consistent with the rest of the API.
        from . import repo as _repo

        self.repo = _repo

        # Add solution packs API
        self.export_config: ExportConfigAPI = ExportConfigAPI(self)

        # Configuration import (re-apply an export .zip)
        self.import_config: ImportConfigAPI = ImportConfigAPI(self)

        # Content Hub search (solution packs, connectors, widgets)
        self.content_hub: ContentHubSearch = ContentHubSearch(self)

        # Module / field schema discovery
        self.modules: ModulesAPI = ModulesAPI(self)

        # Live published schema: one cache (memory + per-instance disk) behind every pre-write check
        from .schema import SchemaCache

        self.schema: SchemaCache = SchemaCache(self)

        # Module / field schema administration (create, alter fields, publish)
        self.modules_admin: ModulesAdminAPI = ModulesAdminAPI(self)

        # Active system view template (SVT) resolution per module/layout
        self.views: ViewsAPI = ViewsAPI(self)

        # Read/write system view templates + role/condition-based default assignment
        self.view_templates: ViewTemplatesAPI = ViewTemplatesAPI(self)

        # Application navigation and module-visibility configuration
        self.app_config: AppConfigAPI = AppConfigAPI(self)

        # Picklist discovery + friendly-value -> IRI resolution
        self.picklists: PicklistsAPI = PicklistsAPI(self)

        # Connector discovery / health / operation execution
        self.connectors: ConnectorsAPI = ConnectorsAPI(self)

        # Widget upload + publish
        self.widgets: WidgetsAPI = WidgetsAPI(self)

        # Playbook run history + manual-input resume
        self.playbooks: PlaybooksAPI = PlaybooksAPI(self)

        # Playbook (workflow) collection CRUD
        self.workflow_collections: WorkflowCollectionsAPI = WorkflowCollectionsAPI(self)

        # Workflow-engine authoring helpers (Jinja render, global variables)
        self.wf_tools: WfToolsAPI = WfToolsAPI(self)

        self.solution_packs: SolutionPackAPI = SolutionPackAPI(self)

        # Appliance tuning: system settings, DAS auth config, periodic schedules
        self.system_queries: SystemQueriesAPI = SystemQueriesAPI(self)
        self.system_settings: SystemSettingsAPI = SystemSettingsAPI(self)
        self.log_forwarding: LogForwardingAPI = LogForwardingAPI(self)
        self.user_settings: UserSettingsAPI = UserSettingsAPI(self)
        self.auth_config: AuthConfigAPI = AuthConfigAPI(self)
        self.ldap: LdapAPI = LdapAPI(self)
        self.proxy: ProxyAPI = ProxyAPI(self)
        self.email_settings: EmailSettingsAPI = EmailSettingsAPI(self)
        self.saml: SamlAPI = SamlAPI(self)
        self.schedules: SchedulesAPI = SchedulesAPI(self)
        self.notifications: NotificationsAPI = NotificationsAPI(self)
        self.manual_input: ManualInputAPI = ManualInputAPI(self)
        self.users: UsersAPI = UsersAPI(self)
        self.appliances: ApplianceAPI = ApplianceAPI(self)
        self.ai: AIApi = AIApi(self)
        self.mcp: NativeMCPApi = NativeMCPApi(self)

        # Tag names + execution-agent lifecycle (agents need a router at create time)
        self.tags: TagsAPI = TagsAPI(self)
        self.agents: AgentsAPI = AgentsAPI(self)
        self.roles: RolesAPI = RolesAPI(self)
        self.teams: TeamsAPI = TeamsAPI(self)
        self.routers: RoutersAPI = RoutersAPI(self)
        # Dedicated-tenant setup (master + tenant side); needs agents, routers and teams above
        self.multitenancy: MultitenancyAPI = MultitenancyAPI(self)

        # The actors union (people + appliances + API keys share one table)
        self.actors: ActorsAPI = ActorsAPI(self)

        # Report definitions (matched on displayName, not name)
        self.reporting: ReportingAPI = ReportingAPI(self)
        self.dashboards: DashboardsAPI = DashboardsAPI(self)

        # Delivery rules + channels (rule-engine app) and preprocessing rules (crudhub)
        self.rules: RulesAPI = RulesAPI(self)
        # Queues, shifts, leave and approvals (Workflow & Shift Management)
        self.workload: WorkloadAPI = WorkloadAPI(self)
        # SLA Management pack: templates, due dates, breach finder
        self.sla: SlaAPI = SlaAPI(self)
        # The calling user's saved grid filters (user_queries)
        self.saved_filters: SavedFiltersAPI = SavedFiltersAPI(self)

        # Threat-intel / bulk ingest, TAXII sharing, audit log
        self.feeds: IngestFeedsAPI = IngestFeedsAPI(self)
        self.taxii: TaxiiAPI = TaxiiAPI(self)
        self.retention: RetentionAPI = RetentionAPI(self)
        self.app_settings: AppSettingsAPI = AppSettingsAPI(self)
        self.health_monitoring: HealthMonitoringAPI = HealthMonitoringAPI(self)
        self.indicator_extraction: IndicatorExtractionAPI = IndicatorExtractionAPI(self)
        self.threat_intel: ThreatIntelAPI = ThreatIntelAPI(self)
        self.mitre: MitreAPI = MitreAPI(self)
        self.password_policy: PasswordPolicyAPI = PasswordPolicyAPI(self)
        self.branding: BrandingAPI = BrandingAPI(self)
        self.audit: AuditAPI = AuditAPI(self)

        # API-key user lifecycle, appliance introspection/licensing, global search
        self.api_users: ApiKeyUsersAPI = ApiKeyUsersAPI(self)
        self.api_keys: ApiKeysAPI = ApiKeysAPI(self)
        self.system: SystemAPI = SystemAPI(self)
        self.search: SearchAPI = SearchAPI(self)

    def _log_request(
        self,
        method: str,
        url: str,
        params: dict | None,
        data: dict | list | None,
        headers: dict | None,
    ) -> None:  # pragma: no cover
        """Log request details when verbose mode is enabled."""
        if not self.verbose:
            return

        logger.info(f"\n{'=' * 50}\nRequest:")
        logger.info(f"Method: {method}")
        logger.info(f"URL: {url}")

        if headers:
            logger.info("Headers:")
            for key, value in _mask_headers(headers).items():
                logger.info(f"  {key}: {value}")

        if params:
            logger.info("Query Parameters:")
            for key, value in params.items():
                logger.info(f"  {key}: {value}")

        if data:
            logger.info("Request Data:")
            logger.info(f"  {_mask_payload(data)}")

    def _log_response(self, response: requests.Response, elapsed: float) -> None:  # pragma: no cover
        """Log response details when verbose mode is enabled."""
        if not self.verbose:
            return

        logger.info("\nResponse:")
        logger.info(f"Status Code: {response.status_code}")
        logger.info(f"Elapsed Time: {elapsed:.2f} seconds")

        content_type = response.headers.get("Content-Type", "")
        if "application/json" in content_type:
            try:
                logger.info("Response JSON:")
                logger.info(f"  {_mask_payload(response.json())}")
            except ValueError:
                logger.info("Response Text:")
                logger.info(f"  {_mask_text(response.text)}")
        elif len(response.content) < 1000:
            logger.info("Response Text:")
            logger.info(f"  {_mask_text(response.text)}")
        else:
            logger.info(f"Response Content Length: {len(response.content)} bytes")

        logger.info("=" * 50)

    def _resolve_auth(
        self,
        *,
        auth: str | tuple | None,
        username: str | None,
        password: str | None,
        token: str | None,
    ) -> BaseAuth:
        """Pick the auth strategy from the (several) ways it can be supplied.

        Preferred form is explicit keywords -- ``username``/``password`` for
        credential auth, ``token`` (or ``api_key``) for API-key auth. As a
        convenience, **a lone ``password`` with no ``username`` is read as an API
        key** -- passing a single secret almost always means a key, not half of a
        login. The legacy positional ``auth`` (``str`` key or ``(user, pass)``
        tuple) is still accepted but deprecated.
        """
        # Legacy positional form -- keep working, nudge toward keywords.
        if auth is not None:
            if username or password or token:
                raise ValueError("Pass auth either positionally or via username/password/token keywords -- not both.")
            warnings.warn(
                "Passing auth positionally is deprecated; use "
                "FortiSOAR(url, username=..., password=...) or "
                "FortiSOAR(url, token=...).",
                DeprecationWarning,
                stacklevel=3,
            )
            if isinstance(auth, str):
                token = auth
            elif isinstance(auth, tuple) and len(auth) == 2:
                username, password = auth
            else:
                raise ValueError("Positional auth must be an API-key str or a (username, password) tuple.")

        # Explicit API key wins.
        if token:
            if username:
                raise ValueError("Provide either token/api_key or username/password, not both.")
            if self.verbose:
                logger.info("Using API key authentication")
            return APIKeyAuth(self.base_url, token, self.verify_ssl)

        # Username + password → credential login.
        if username and password:
            if self.verbose:
                logger.info("Using username/password authentication")
            return UserPasswordAuth(self.base_url, username, password, self.verify_ssl)

        # A lone secret with no username → treat it as an API key.
        if password and not username:
            if self.verbose:
                logger.info("No username given; treating the lone secret as an API key")
            return APIKeyAuth(self.base_url, password, self.verify_ssl)

        if username and not password:
            raise ValueError("username was given without a password.")

        raise ValueError("No authentication provided -- pass token=<api-key> or username=<user>, password=<pass>.")

    @classmethod
    def from_config_file(cls, path: str, **overrides: Any) -> "FortiSOAR":
        """Build a client from a TOML config file (the ``[fortisoar]`` layout).

        Convenience wrapper over ``EnvConfig.from_config_file(path).client()``;
        see :meth:`pyfsr.config.EnvConfig.from_config_file`. ``overrides`` pass
        straight through to the constructor.
        """
        from .config import EnvConfig

        return EnvConfig.from_config_file(path).client(**overrides)

    @classmethod
    def from_env_file(cls, path: str, *, override: bool = False, **overrides: Any) -> "FortiSOAR":
        """Build a client from a ``KEY=VALUE`` env file plus ``os.environ``.

        Convenience wrapper over ``EnvConfig.from_env_file(path).client()``.
        """
        from .config import EnvConfig

        return EnvConfig.from_env_file(path, override=override).client(**overrides)

    @classmethod
    def from_env(cls, **overrides: Any) -> "FortiSOAR":
        """Build a client from ``FSR_*`` environment variables.

        Convenience wrapper over ``EnvConfig.from_env().client()``.
        """
        from .config import EnvConfig

        return EnvConfig.from_env().client(**overrides)

    def request(
        self,
        method: str,
        endpoint: str,
        params: dict | None = None,
        data: dict | list | None = None,
        files: dict | None = None,
        headers: dict | None = None,
        *,
        raise_on_status: bool = True,
        **kwargs: Any,
    ) -> requests.Response:
        """
        Make a request to the FortiSOAR API.

        Args:
            method: HTTP method (GET, POST, PUT, DELETE)
            endpoint: API endpoint path
            params: Query parameters
            data: Request body data
            files: Files to upload
            headers: Additional headers
            raise_on_status: When True (default) a non-2xx response is converted
                to a typed exception (``AuthenticationError`` / ``PermissionError`` /
                ``ResourceNotFoundError`` / ``APIError``). Pass ``False`` to get the
                raw :class:`requests.Response` back instead -- for access-control
                probes and "is this identity allowed to do X?" checks that need the
                status code (200 vs 401/403) rather than a raised exception. The
                reauth-retry for refreshable auth still runs first, so a refreshed
                token can still turn a 401 into a 200; non-refreshable (API-key) auth
                returns the raw denial status. Transport errors (connection,
                timeout) always raise regardless of this flag.
            **kwargs: Additional arguments passed to requests

        Returns:
            requests.Response: Response from the API

        Raises:
            ValidationError: When request data validation fails
            AuthenticationError: When authentication fails
            PermissionError: When user lacks required permissions
            ResourceNotFoundError: When requested resource is not found
            UnsupportedAuthOperationError: When operation is not supported with current
                authentication method
            APIError: For other API errors
        """
        # pyfsr builds the JSON body itself from `data` (it passes json=data to
        # requests), so a caller's json= kwarg would collide inside requests with
        # a confusing "got multiple values for keyword argument 'json'". Name the
        # real mistake instead.
        if "json" in kwargs:
            raise TypeError("pyfsr serializes the body itself: pass the payload as data=, not json=")
        # Check operation support based on endpoint
        if endpoint.startswith("/api/auth/"):
            self.auth.check_operation_supported(BaseAuth.OPERATION_AUTH)
        # The bulk routes (/api/3/bulkupsert|insert|update|delete/*) reject
        # API-key auth on 8.0.0 and 8.0.1: each row runs as a sub-request, and
        # every one fails with a misleading `Invalid credentials.` (product bug
        # -- see troubleshooting/BUG-bulkupsert-api-key-invalid-credentials.md).
        # Fail fast with an actionable message rather than forwarding that
        # 500, which is especially treacherous for playbook creation:
        # upsert_playbooks routes NEW rows through bulkupsert and silently
        # creates nothing while reporting success. JWT is unaffected.
        bulk = endpoint if endpoint.startswith("/") else f"/{endpoint}"
        if not bulk.startswith("/api/"):
            bulk = f"/api/3{bulk}"
        if bulk.startswith(_BULK_ROUTES) and BaseAuth.OPERATION_BULKUPSERT in getattr(
            self.auth, "unsupported_operations", set()
        ):
            # The bulk routes reject API-key auth (product bug: each row runs as
            # a sub-request and re-auth of the forwarded key dies with a
            # misleading "Invalid credentials." 500 -- see
            # troubleshooting/BUG-bulkupsert-api-key-invalid-credentials.md).
            # Rather than fail, decompose the batch into the single-record
            # routes (POST/PUT/DELETE /api/3/<module>[/<uuid>], and the
            # natural-key POST /api/3/upsert/<module>), which DO accept an API
            # key, and rebuild the same {"success": [...], "failure": [...]}
            # envelope the bulk endpoint would have returned. A JWT client never
            # reaches this branch and hits the real bulk route unchanged.
            return self._bulk_via_single_routes(bulk, method, data)

        unsupported = getattr(self.auth, "unsupported_operations", set())
        if (
            method.upper() in ("POST", "PUT")
            and _ACTOR_WRITE.fullmatch(bulk)
            and BaseAuth.OPERATION_ACTOR_WRITE in unsupported
        ):
            from .exceptions import UnsupportedAuthOperationError

            raise UnsupportedAuthOperationError(
                BaseAuth.OPERATION_ACTOR_WRITE,
                self.auth.auth_type,
                message=(
                    f"{method.upper()} {endpoint} cannot be called with API-key auth: FortiSOAR "
                    "refuses an API key's create/update of people, appliances and api_keys "
                    "(403 whatever the key's role; live-verified on 8.0.0 and 8.0.1). Use a "
                    "username/password (JWT) client -- FortiSOAR(base_url, username=..., password=...)."
                ),
            )
        if f"/{endpoint.lstrip('/')}".startswith("/ai/") and BaseAuth.OPERATION_AI_DIRECT in unsupported:
            from .exceptions import UnsupportedAuthOperationError

            raise UnsupportedAuthOperationError(
                BaseAuth.OPERATION_AI_DIRECT,
                self.auth.auth_type,
                message=(
                    f"{endpoint} cannot be called with API-key auth: /ai/... goes straight to "
                    "fsr-ai, which accepts only a Bearer JWT or HMAC (401 for an API key). Use "
                    "the /api/ai/... route (it takes an API key, but drops multipart uploads) "
                    "or a username/password (JWT) client."
                ),
            )

        # Ensure endpoint starts with /
        if not endpoint.startswith("/"):
            endpoint = f"/{endpoint}"

        # Add API version prefix if not present. A handful of fsr-ai routes
        # (connector-backed MCP server wiring) live at the appliance root
        # rather than under /api/3 -- e.g. POST /mcp/config/export,
        # /mcp/add/tools, /mcp/tools/{uuid}, /mcp/servers/connector -- so are
        # excluded from the default prefixing, same as /auth/ and /api/public/.
        # The rule-engine app (delivery rules / channels) is served from its own
        # /rule/api/ root, likewise outside /api/3. /ai/ is fsr-ai itself (nginx
        # proxies it straight through, bypassing the /api gateway), needed for
        # multipart uploads the gateway would drop.
        if not endpoint.startswith(("/api/3/", "/auth/", "/api/public/", "/api/", "/mcp/", "/rule/", "/ai/")):
            endpoint = f"/api/3{endpoint}"

        url = urljoin(self.base_url, endpoint)

        # Merge any additional headers
        request_headers = self.session.headers.copy()
        if files is not None:
            # The auth headers pin Content-Type to JSON on the session; a multipart
            # upload needs requests to set its own (with the boundary), or the server
            # sees no file. requests merges session headers back in, so None (which
            # it drops) is the only way to remove one per request.
            request_headers["Content-Type"] = None
        if headers:
            request_headers.update(headers)

        self._log_request(method, url, params, data, request_headers)

        # Dry-run: never send mutating requests. Log the intent and hand back a
        # synthetic 200 so the caller's write path runs without touching the box.
        if self.dry_run and method.upper() in ("POST", "PUT", "PATCH", "DELETE"):
            return self._dry_run_response(method, url, params, data)

        # Apply the default timeout unless the caller passed one explicitly.
        kwargs.setdefault("timeout", self.timeout)

        # Internal marker: set on the single auth-refresh replay so it can't leak
        # into session.request (which would TypeError) and bounds the retry to one.
        reauthed = kwargs.pop("_reauthed", False)

        start_time = time.time()
        try:
            response = self.session.request(
                method=method.upper(),
                url=url,
                params=params,
                json=data if files is None else None,
                data=data if files is not None else None,
                files=files,
                headers=request_headers,
                **kwargs,
            )
            elapsed = time.time() - start_time
            self._record_timing(method, url, response.status_code, elapsed)

            # HTTP trace: log request/response bodies if enabled
            if self.http_trace:
                import json as _json

                print(f"[HTTP] {method.upper()} {url}", file=sys.stderr)
                if params:
                    print(f"  params: {params}", file=sys.stderr)
                if data:
                    try:
                        print(f"  request body: {_json.dumps(_mask_payload(data))}", file=sys.stderr)
                    except (TypeError, ValueError):
                        print(f"  request body: {_mask_payload(data)}", file=sys.stderr)
                print(f"  response: {response.status_code}", file=sys.stderr)
                if response.content:
                    try:
                        print(f"  response body: {_mask_payload(response.json())}", file=sys.stderr)
                    except (TypeError, ValueError):
                        print(f"  response body: {_mask_text(response.text, 500)}", file=sys.stderr)

            self._log_response(response, elapsed)

            # Recover from an expired session token: a long-lived client that
            # authenticated once at construction can outlive its token and start
            # getting 401/403 ("HMAC signature has expired"). Re-authenticate
            # once and replay the request. Guarded so it fires at most once and
            # only for refreshable (token) auth; file uploads aren't replayed
            # because the stream is already consumed.
            if (
                response.status_code in (401, 403)
                and not reauthed
                and files is None
                and getattr(self.auth, "can_refresh", False)
            ):
                fresh = None
                try:
                    fresh = self.auth.refresh()
                except Exception as exc:  # noqa: BLE001 -- fall through to normal error handling
                    # Log the actual refresh failure instead of discarding it: without
                    # this, a broken refresh (network error, rotated creds, bug) was
                    # invisible and only the original 401/403 ever surfaced, sending
                    # callers debugging the wrong thing.
                    logger.warning("auth refresh after %d failed: %s", response.status_code, exc)
                    fresh = None
                if fresh:
                    self.session.headers.update(fresh)
                    if logger.isEnabledFor(logging.INFO):
                        logger.info("auth token refreshed after %d; retrying request", response.status_code)
                    return self.request(
                        method,
                        endpoint,
                        params=params,
                        data=data,
                        files=files,
                        headers=headers,
                        raise_on_status=raise_on_status,
                        _reauthed=True,
                        **kwargs,
                    )

            if raise_on_status:
                response.raise_for_status()
            return response

        except requests.exceptions.RequestException as e:
            elapsed = time.time() - start_time
            if getattr(e, "response", None) is None:
                self._record_timing(method, url, type(e).__name__, elapsed)
            if hasattr(e, "response") and e.response is not None:
                self._log_response(e.response, elapsed)
                handle_api_error(e.response)
            if self.verbose:
                logger.error(f"Request failed: {str(e)}")  # pragma: no cover
            raise

    def _record_timing(self, method: str, url: str, status: int | str, elapsed: float) -> None:
        self.request_timings.append(
            {
                "method": method.upper(),
                "path": urlparse(url).path,
                "status": status,
                "seconds": round(elapsed, 2),
                "at": time.monotonic(),
            }
        )

    @staticmethod
    def _safe_json(response: requests.Response) -> Any:
        """``response.json()`` that raises :class:`ResponseParseError` on a bad body.

        A 2xx status with an unparseable body (HTML from a proxy/LB in front of
        the appliance, a truncated stream, an unexpectedly empty body) used to
        surface as a bare ``json.JSONDecodeError`` from deep inside this module.
        That error looked like a client bug, not what it actually is -- the
        response never carried the JSON the caller expected.
        """
        try:
            return response.json()
        except ValueError:
            raise ResponseParseError(response, preview=response.text) from None

    def _dry_run_response(
        self,
        method: str,
        url: str,
        params: dict | None,
        data: dict | list | None,
    ) -> requests.Response:
        """Build a synthetic 200 response for a suppressed dry-run write.

        The body echoes the would-be request so callers that read ``.json()``
        (e.g. to pull a new record's ``@id``/``uuid``) still get a usable shape.
        """
        import io
        import json as _json

        if self.verbose:
            logger.info(f"[dry-run] suppressed {method.upper()} {url} (params={params}, data={_mask_payload(data)})")

        body = {
            "dryRun": True,
            "method": method.upper(),
            "url": url,
            "params": params,
            "data": data,
        }
        # DELETE returns no body in normal flow; echo the envelope anyway so the
        # method is uniform and callers can detect the dry-run.
        response = requests.Response()
        response.status_code = 200
        response.url = url
        response.headers["Content-Type"] = "application/json"
        response.raw = io.BytesIO(_json.dumps(body).encode())
        response.encoding = "utf-8"
        return response

    @staticmethod
    def _synth_json_response(url: str, body: dict | list, status: int = 200) -> requests.Response:
        """Wrap an already-computed JSON ``body`` as a :class:`requests.Response`.

        Lets an internal code path (e.g. the API-key bulk fallback) return
        through the same ``request() -> _safe_json()`` pipeline a real HTTP call
        would, so callers that read ``.json()`` or expect a parsed dict are
        unaffected.
        """
        import io
        import json as _json

        response = requests.Response()
        response.status_code = status
        response.url = url
        response.headers["Content-Type"] = "application/json"
        response.raw = io.BytesIO(_json.dumps(body).encode())
        response.encoding = "utf-8"
        return response

    @staticmethod
    def _bulk_rows(data: dict | list | None) -> tuple[list[dict], list[str]]:
        """Pull the rows and uniqueness keys out of a bulk-route payload.

        The bulk endpoints are called with three shapes:

        - a bare ``list`` of rows (``bulkupsert/<module>``, ``bulkupsert/workflows``),
        - ``{"__data": [...], "__unique": [...]}`` (``bulkupsert/system_view_templates``),
        - ``{"data": [...]}`` (``insert/<module>``).

        Returns ``(rows, unique_fields)``; ``unique_fields`` defaults to
        ``["uuid"]`` (the platform's natural match key) when the payload does not
        specify ``__unique``.
        """
        if isinstance(data, list):
            return [r for r in data if isinstance(r, dict)], ["uuid"]
        if isinstance(data, dict):
            if isinstance(data.get("__data"), list):
                unique = data.get("__unique") or ["uuid"]
                return [r for r in data["__data"] if isinstance(r, dict)], list(unique)
            if isinstance(data.get("data"), list):
                return [r for r in data["data"] if isinstance(r, dict)], ["uuid"]
            # A lone record dict -- treat as a one-row batch.
            return [data], ["uuid"]
        return [], ["uuid"]

    @staticmethod
    def _bulk_failure_line(index: int, exc: Exception) -> str:
        """Format one failed row to match FortiSOAR's bulk ``failure`` strings.

        The real endpoint reports a failed row as
        ``"POST method for object at index #N in the request payload failed with
        error: {json}"``; :class:`~pyfsr.records.BulkUpsertFailure.from_raw` and
        :func:`~pyfsr.exceptions._rollup_bulk_failures` both parse that shape, so
        the fallback emits it too (with the real exception type/message in the
        embedded JSON) and partial-failure handling keeps working.
        """
        import json as _json

        inner = _json.dumps({"type": type(exc).__name__, "message": str(exc)})
        return f"POST method for object at index #{index} in the request payload failed with error: {inner}"

    def _bulk_via_single_routes(self, endpoint: str, method: str, data: dict | list | None) -> requests.Response:
        """API-key fallback for a ``/api/3/{bulkupsert,insert,update,delete}/<module>`` call.

        Decomposes the batch into the single-record routes the API key *can*
        use and rebuilds the ``{"success": [...], "failure": [...]}`` envelope.
        A per-row error is captured (never raised) so one bad row fails exactly
        that row, matching the bulk endpoint's own partial-failure behaviour.
        """
        parts = endpoint.strip("/").split("/")  # ['api', '3', '<family>', '<module>']
        family = parts[2] if len(parts) > 2 else ""
        module = parts[3] if len(parts) > 3 else ""
        rows, unique = self._bulk_rows(data)

        # workflows carry nested step/route children; bulkupsert/workflows is
        # create-only and a naive per-row upsert leaves broken playbooks (the
        # reason playbooks.upsert_playbooks exists). Route there instead -- it
        # creates/updates through single-record routes that accept an API key.
        if module in ("workflows",) and family in ("bulkupsert", "insert"):
            from .exceptions import APIError

            success: list[Any] = []
            failure: list[str] = []
            for i, row in enumerate(rows):
                try:
                    res = self.playbooks.upsert_playbooks([row])
                    got = res.get("success") if isinstance(res, dict) else None
                    success.extend(got if isinstance(got, list) else [res])
                except APIError as exc:
                    failure.append(self._bulk_failure_line(i, exc))
                except Exception as exc:  # noqa: BLE001
                    failure.append(self._bulk_failure_line(i, exc))
            return self._synth_json_response(endpoint, {"success": success, "failure": failure})

        success = []
        failure = []
        for i, row in enumerate(rows):
            try:
                rec = self._single_record_write(family, module, row, unique)
                if rec is not None:
                    success.append(rec)
            except Exception as exc:  # noqa: BLE001
                failure.append(self._bulk_failure_line(i, exc))
        return self._synth_json_response(endpoint, {"success": success, "failure": failure})

    def _single_record_write(self, family: str, module: str, row: dict, unique: list[str]) -> Any:
        """Perform the single-record equivalent of one bulk row for ``family``.

        - ``bulkupsert`` -> natural-key ``POST /api/3/upsert/<module>`` (or a
          get-or-create+update when ``unique`` is a non-uuid field set),
        - ``insert`` -> ``POST /api/3/<module>`` (pure create),
        - ``update`` -> ``PUT /api/3/<module>/<uuid>``,
        - ``delete`` -> ``DELETE /api/3/<module>/<uuid>`` (returns ``None``).

        Picklist values are already resolved by the calling bulk method, so no
        further resolution happens here.
        """
        if family == "bulkupsert":
            if unique and unique != ["uuid"]:
                # Non-uuid uniqueness: find-by-key then update, else create.
                return self.records(module).upsert(row, key=unique, raw=True, resolve_picklists=False)
            return self.post(f"/api/3/upsert/{module}", data=row)
        if family == "insert":
            return self.post(f"/api/3/{module}", data=row)
        if family == "update":
            ref = row.get("uuid") or row.get("@id") or row.get("id")
            if not ref:
                raise ValueError(f"update of {module} needs a uuid/@id on the row")
            return self.put(resolve_record_path(module, str(ref)), data=row)
        if family == "delete":
            ref = row.get("uuid") or row.get("@id") or row.get("id")
            if not ref:
                raise ValueError(f"delete of {module} needs a uuid/@id on the row")
            self.delete(resolve_record_path(module, str(ref)))
            return None
        raise ValueError(f"unsupported bulk family: {family!r}")

    @overload
    def get(
        self,
        endpoint: str,
        params: dict | None = ...,
        *,
        raise_on_status: Literal[True] = ...,
        **kwargs: Any,
    ) -> dict[str, Any] | bytes: ...
    @overload
    def get(
        self,
        endpoint: str,
        params: dict | None = ...,
        *,
        raise_on_status: Literal[False],
        **kwargs: Any,
    ) -> requests.Response: ...
    def get(
        self,
        endpoint: str,
        params: dict | None = None,
        *,
        raise_on_status: bool = True,
        **kwargs: Any,
    ) -> dict[str, Any] | bytes | requests.Response:
        """
        Perform GET request and return response based on content type.

        Returns JSON for application/json responses and bytes for binary responses.
        With ``raise_on_status=False`` returns the raw :class:`requests.Response`
        (so the caller can read ``.status_code`` on a denial).
        """
        response = self.request("GET", endpoint, params=params, raise_on_status=raise_on_status, **kwargs)
        if not raise_on_status:
            return response
        content_type = response.headers.get("Content-Type", "")

        if "application/json" in content_type:
            return self._safe_json(response)
        elif any(binary_type in content_type for binary_type in ["application/zip", "application/octet-stream"]):
            return response.content
        else:
            # Default to JSON if content type is not explicitly specified
            return self._safe_json(response)

    @overload
    def post(
        self,
        endpoint: str,
        data: dict | list | None = ...,
        files: dict | None = ...,
        params: dict | None = ...,
        *,
        raise_on_status: Literal[True] = ...,
        **kwargs: Any,
    ) -> dict[str, Any]: ...
    @overload
    def post(
        self,
        endpoint: str,
        data: dict | list | None = ...,
        files: dict | None = ...,
        params: dict | None = ...,
        *,
        raise_on_status: Literal[False],
        **kwargs: Any,
    ) -> requests.Response: ...
    @overload
    def post(
        self,
        endpoint: str,
        data: dict | list | None = ...,
        files: dict | None = ...,
        params: dict | None = ...,
        *,
        raise_on_status: bool,
        **kwargs: Any,
    ) -> dict[str, Any] | requests.Response: ...
    def post(
        self,
        endpoint: str,
        data: dict | list | None = None,
        files: dict | None = None,
        params: dict | None = None,
        *,
        raise_on_status: bool = True,
        **kwargs: Any,
    ) -> dict[str, Any] | requests.Response:
        """Perform POST request and return JSON response.

        With ``raise_on_status=False`` returns the raw :class:`requests.Response`
        instead of parsing JSON -- use it for fire-and-observe-status probes.
        """
        response = self.request(
            "POST",
            endpoint,
            params=params,
            data=data,
            files=files,
            raise_on_status=raise_on_status,
            **kwargs,
        )
        return response if not raise_on_status else self._safe_json(response)

    @overload
    def put(
        self,
        endpoint: str,
        data: dict | None = ...,
        params: dict | None = ...,
        *,
        raise_on_status: Literal[True] = ...,
        **kwargs: Any,
    ) -> dict[str, Any]: ...
    @overload
    def put(
        self,
        endpoint: str,
        data: dict | None = ...,
        params: dict | None = ...,
        *,
        raise_on_status: Literal[False],
        **kwargs: Any,
    ) -> requests.Response: ...
    def put(
        self,
        endpoint: str,
        data: dict | None = None,
        params: dict | None = None,
        *,
        raise_on_status: bool = True,
        **kwargs: Any,
    ) -> dict[str, Any] | requests.Response:
        """Perform PUT request and return JSON response.

        With ``raise_on_status=False`` returns the raw :class:`requests.Response`.
        """
        response = self.request(
            "PUT",
            endpoint,
            params=params,
            data=data,
            raise_on_status=raise_on_status,
            **kwargs,
        )
        return response if not raise_on_status else self._safe_json(response)

    @overload
    def delete(
        self,
        endpoint: str,
        params: dict | None = ...,
        *,
        raise_on_status: Literal[True] = ...,
        **kwargs: Any,
    ) -> None: ...
    @overload
    def delete(
        self,
        endpoint: str,
        params: dict | None = ...,
        *,
        raise_on_status: Literal[False],
        **kwargs: Any,
    ) -> requests.Response: ...
    def delete(
        self,
        endpoint: str,
        params: dict | None = None,
        *,
        raise_on_status: bool = True,
        **kwargs: Any,
    ) -> None | requests.Response:
        """Perform DELETE request.

        With ``raise_on_status=False`` returns the raw :class:`requests.Response`
        instead of ``None``.
        """
        response = self.request("DELETE", endpoint, params=params, raise_on_status=raise_on_status, **kwargs)
        return response if not raise_on_status else None

    def query(self, module: str, query_data: dict) -> dict[str, Any]:
        """
        Execute a query against a module

        Args:
            module: Name of the module to query
            query_data: Query parameters and filters

        Returns:
            Query results
        """
        return self.post(f"/api/query/{module}", data=query_data)

    def appliance(
        self,
        *,
        user: str = "csadmin",
        password: str | None = None,
        port: int = 22,
        key_path: str | None = None,
        sudo_password: str | None = None,
        insecure_skip_host_key_check: bool = False,
    ) -> "Appliance":
        """Open an :class:`~pyfsr.appliance.Appliance` against this client's host.

        The REST client and the appliance use **different** transports: this client
        talks to ``/api/3`` with an API key/credentials, while the appliance reaches
        the same box over **SSH** (or locally when on-box). The host is reused from
        this client's ``base_url``; SSH credentials must still be supplied here.

        Resolution order:

        1. Explicit SSH kwargs (any of ``user``/``password``/``port``/``key_path``/
           ``sudo_password``/``insecure_skip_host_key_check`` passed) — used as given
           against the ``base_url`` host.
        2. Otherwise, when this client was built from an
           :class:`~pyfsr.instances.InstanceRegistry` alias that carries an
           ``[instances.<alias>.appliance]`` SSH profile, that profile wins: it may
           point at a different user/port than the REST ``base_url`` implies
           (live case: REST on ``:13000``, SSH on ``:11000``).
        3. Fallback: the ``base_url`` host with the ``csadmin`` defaults.

        >>> box = client.appliance(key_path="~/.ssh/id_rsa")   # doctest: +SKIP
        >>> box.service.status()                               # doctest: +SKIP
        """
        from .appliance import Appliance

        explicit = (
            user != "csadmin"
            or password is not None
            or port != 22
            or key_path is not None
            or sudo_password is not None
            or insecure_skip_host_key_check
        )
        alias = getattr(self, "_instance_alias", None)
        if not explicit and alias:
            from .instances import InstanceRegistry

            if alias in InstanceRegistry.load().appliance_specs:
                return Appliance(instance=alias)

        host = urlparse(self.base_url).hostname
        return Appliance(
            host=host,
            user=user,
            password=password,
            port=port,
            key_path=key_path,
            sudo_password=sudo_password,
            insecure_skip_host_key_check=insecure_skip_host_key_check,
        )

    @overload
    def records(self, module: Literal["alerts"]) -> RecordSet[Alert]: ...
    @overload
    def records(self, module: Literal["incidents"]) -> RecordSet[Incident]: ...
    @overload
    def records(self, module: Literal["tasks"]) -> RecordSet[Task]: ...
    @overload
    def records(self, module: Literal["comments"]) -> RecordSet[Comment]: ...
    @overload
    def records(self, module: Literal["workflows"]) -> RecordSet[Workflow]: ...
    @overload
    def records(self, module: Literal["workflow_collections"]) -> RecordSet[WorkflowCollection]: ...
    @overload
    def records(self, module: Literal["files"]) -> RecordSet[FileRecord]: ...
    @overload
    def records(self, module: Literal["people"]) -> RecordSet[User]: ...
    @overload
    def records(self, module: Literal["teams"]) -> RecordSet[Team]: ...
    @overload
    def records(self, module: Literal["roles"]) -> RecordSet[Role]: ...
    @overload
    def records(self, module: Literal["api_keys"]) -> RecordSet[ApiKey]: ...
    @overload
    def records(self, module: str) -> RecordSet[Any]: ...
    def records(self, module: str) -> RecordSet[Any]:
        """Return a :class:`~pyfsr.records.RecordSet` for generic CRUD on ``module``.

        Reads come back as typed models (Alert/Incident/Task/Comment, else a
        dict-compatible ``BaseRecord``); pass ``raw=True`` on an individual read
        for a plain dict.

        Example:
            >>> incidents = client.records("incidents")
            >>> page = incidents.query(Query().eq("status.itemValue", "Open").limit(50))
            >>> for inc in incidents.iterate():
            ...     print(inc.uuid, inc["name"])
        """
        return RecordSet(self, module)

    def aggregate_many(
        self, specs: dict[str, dict[str, Any]], *, max_workers: int = 8
    ) -> dict[str, list[AggregateRow]]:
        """Run several modules' aggregations **concurrently**, keyed by module.

        ``specs`` maps a module name to the keyword arguments for that module's
        :meth:`RecordSet.aggregate <pyfsr.records.RecordSet.aggregate>` call --
        e.g. ``{"alerts": {"group_by": "severity.itemValue", "count": True},
        "incidents": {"count": True}}``. Each aggregation is an independent
        ``POST /api/query/<module>``, so they run in a bounded thread pool
        instead of one-after-another; the dashboard-style sweep that was N
        round-trips becomes roughly one. A module whose aggregation raises lands
        as an empty ``[]`` so one failure never sinks the whole sweep.

        Returns a dict mapping each module to its list of
        :class:`~pyfsr.models._system.AggregateRow` results.
        """
        from ._concurrency import map_threaded

        items = list(specs.items())

        def _one(item: tuple[str, dict[str, Any]]) -> tuple[str, list[AggregateRow]]:
            module, kwargs = item
            try:
                return module, self.records(module).aggregate(**kwargs)
            except Exception:  # noqa: BLE001 - report empty, don't abort the sweep
                return module, []

        return dict(map_threaded(_one, items, max_workers=max_workers, on_error="raise"))

    def list_modules(self, *, refresh: bool = False) -> list[ModuleEntry]:
        """List every module on the appliance as typed :class:`~pyfsr.models.ModuleEntry` rows.

        Discovery shortcut for :meth:`ModulesAPI.list <pyfsr.api.modules.ModulesAPI.list>`
        -- learn the right module ``type`` (and plural name) before a record lookup.

        Note:
            Solution-pack modules (e.g. ``scenario``) may not appear here even
            when published. Use :meth:`client.modules_admin.get_published
            <pyfsr.api.modules_admin.ModulesAdminAPI.get_published>` to check if
            a specific module exists.
        """
        return self.modules.list(refresh=refresh)

    def describe_module(self, module: str, *, refresh: bool = False) -> ModuleDescribe:
        """Describe one module's fields (name/type/required/picklist).

        Shortcut for
        :meth:`ModulesAPI.describe <pyfsr.api.modules.ModulesAPI.describe>`.
        """
        return self.modules.describe(module, refresh=refresh)

    def version(self, *, refresh: bool = False) -> str | dict[str, Any]:
        """Get the FortiSOAR product version (tries multiple endpoints), cached.

        The result of the first successful probe is cached on the client, so
        repeated calls (including internal ones from :meth:`version_tuple` /
        :meth:`supports_native_mcp`) cost one network round-trip per client
        lifetime, not one per call. Pass ``refresh=True`` to bypass the cache
        (e.g. after an appliance upgrade you know happened mid-session).

        Attempts to retrieve the FortiSOAR build version via a fallback chain
        of endpoints, returning the first successful response as a version
        string or a dict with build details:

        1. ``GET /cyops_version.json`` -- the canonical version file, e.g.
           ``{"version": "8.0.0-6034"}``. Live-verified across releases.
        2. ``GET /api/3/appliances`` (reads ``@version`` / ``build`` if present)
        3. License details endpoint (``GET /api/auth/license``, via system API)
        4. Public version endpoint (``GET /api/version``, via system API)

        Returns:
            str | dict[str, Any]: A clean version string (e.g., ``"7.4.2"``),
            or a dict like ``{"version": "7.4.2", "build": "..."}`` if
            multiple fields are present.

        Raises:
            FortiSOARException: If all fallback endpoints return 404 or other
                failures; the message names every endpoint that was tried.

        Example:
            >>> v = client.version()                       # doctest: +SKIP
            >>> print(v)                                   # doctest: +SKIP
            7.4.2
            >>> v = client.version()                       # doctest: +SKIP
            >>> print(v["version"] if isinstance(v, dict) else v)  # doctest: +SKIP
            7.4.2
        """
        if not refresh and self._version_cache is not None:
            return self._version_cache
        result = self._version_uncached()
        self._version_cache = result
        return result

    def _version_uncached(self) -> str | dict[str, Any]:
        """The actual fallback-chain probe behind :meth:`version` -- see there
        for the endpoint order. Split out so :meth:`version` only has to
        reason about the cache, not the probe chain."""
        errors = []

        # Primary: /cyops_version.json -- canonical version file, served at the
        # root of the configured base URL (outside /api/3).
        cyops_url = urljoin(self.base_url, "/cyops_version.json")
        try:
            resp = self.session.get(cyops_url, timeout=self.timeout, verify=self.verify_ssl)
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict) and data.get("version"):
                    return data["version"]
        except Exception as e:  # noqa: BLE001 - tolerate and fall through
            errors.append(f"/cyops_version.json: {type(e).__name__}")

        # Fallback 1: /api/3/appliances
        try:
            resp = self.get("/api/3/appliances")
            if isinstance(resp, dict) and resp:
                # Try to extract version/build from appliance record
                for key in ("@version", "version", "build"):
                    if key in resp:
                        return resp[key]
                # If appliances dict has data, return it
                if any(k for k in resp if k != "@type"):
                    return resp
        except Exception as e:
            errors.append(f"/api/3/appliances: {type(e).__name__}")

        # Fallback 2: license endpoint (via system API)
        try:
            license_info = self.system.license()
            if isinstance(license_info, dict):
                # Extract version/build if present
                for key in ("version", "build", "@version"):
                    if key in license_info:
                        return license_info[key]
                # Return whole dict if it has useful content
                if any(k for k in license_info if k != "@type"):
                    return license_info
        except Exception as e:
            errors.append(f"/api/auth/license: {type(e).__name__}")

        # Fallback 3: public version endpoint (via system API)
        try:
            version_info = self.system.version()
            # system.version() returns the typed VersionInfo (live-verified
            # shape: {"version": "..."}); unwrap it, then keep the legacy
            # dict handling for anything else the endpoint might answer.
            if isinstance(version_info, VersionInfo):
                if version_info.version:
                    return version_info.version
                if version_info.get("build"):
                    return version_info["build"]
            elif isinstance(version_info, dict):
                # Extract version string if present
                for key in ("version", "build", "@version"):
                    if key in version_info:
                        return version_info[key]
                # Return whole dict if it has useful content
                if version_info and any(k for k in version_info if k != "@type"):
                    return version_info
        except Exception as e:
            errors.append(f"/api/version: {type(e).__name__}")

        # All fallbacks exhausted
        endpoint_list = ", ".join(["/cyops_version.json", "/api/3/appliances", "/api/auth/license", "/api/version"])
        error_detail = "; ".join(errors) if errors else "all endpoints returned empty"
        raise FortiSOARException(
            f"Could not retrieve FortiSOAR version from any fallback endpoint ({endpoint_list}): {error_detail}"
        )

    def version_tuple(self, *, refresh: bool = False) -> tuple[int, int, int] | None:
        """``(major, minor, patch)`` parsed from :meth:`version`, or ``None`` if
        the version string/dict can't be parsed as a dotted version.

        Handles the shapes :meth:`version` actually returns: a plain string
        (``"8.0.0"``), a build-qualified string (``"8.0.0-6034"``), or a dict
        with a ``version``/``@version``/``build`` key holding either. Missing
        trailing components default to 0 (``"8.0"`` -> ``(8, 0, 0)``). ``None``
        on a network failure too (:meth:`version` exhausting every fallback
        endpoint) -- capability checks shouldn't raise, just report unknown.
        """
        try:
            version_result = self.version(refresh=refresh)
        except FortiSOARException:
            return None
        raw: Any = version_result
        if isinstance(raw, dict):
            raw = raw.get("version") or raw.get("@version") or raw.get("build")
        if not isinstance(raw, str):
            return None
        match = re.match(r"(\d+)\.(\d+)(?:\.(\d+))?", raw.strip())
        if not match:
            return None
        major, minor, patch = match.groups()
        return (int(major), int(minor), int(patch or 0))

    def supports_native_mcp(self, *, refresh: bool = False) -> bool | None:
        """Whether this appliance's native MCP gateway (``/mcp/*``, ``client.mcp``)
        is available -- shipped starting FortiSOAR 8.0.0. Returns ``None`` if the
        version can't be determined (network failure, unparseable string) rather
        than guessing; check for ``None`` explicitly if that distinction matters
        to the caller (vs. treating it as "unsupported").
        """
        v = self.version_tuple(refresh=refresh)
        if v is None:
            return None
        return v >= (8, 0, 0)
