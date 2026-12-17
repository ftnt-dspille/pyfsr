"""Appliance introspection + licensing (version, permissions, features, license, cluster).

Read-only probes the UI uses for gating, plus license deploy/inspect. Accessed
as ``client.system``.

Example:
    >>> client = demo_client()
    >>> client.system.version().version
    '8.0.0-6034'
    >>> client.system.feature_access().product_type
    'FortiSOAR Enterprise'
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..auth.base import BaseAuth
from ..auth.guards import ensure_jwt, requires_jwt
from ..models._system import (
    ClusterNodeHealth,
    DailyActionCount,
    FeatureAccess,
    FlexDeployResult,
    FlexLicenseStatus,
    LicenseIdentity,
    PermissionMap,
    VersionInfo,
)
from .base import BaseAPI

# API Platform's JSON-LD description of the appliance's own API (every collection, its verbs and fields).
_API_DOCS = "/api/3/docs.jsonld"


@dataclass(frozen=True)
class ApiCollectionDoc:
    """One collection in the appliance's own API contract (see :meth:`SystemAPI.api_docs`)."""

    collection: str
    verbs: tuple[str, ...] = ()
    readable: tuple[str, ...] = field(default=())
    writable: tuple[str, ...] = field(default=())


class SystemAPI(BaseAPI):
    """Version, permissions, feature flags, cluster health, and licensing."""

    def version(self) -> VersionInfo:
        """Build version (``GET /api/version``). Public - no auth required.

        Returns a typed :class:`~pyfsr.models.VersionInfo` (live-verified
        shape: ``{"version": "8.0.1-6095"}``).

        Example:
            >>> client = demo_client()
            >>> client.system.version().version
            '8.0.0-6034'
        """
        return VersionInfo.model_validate(self.client.get("/api/version"))

    def permissions(self) -> PermissionMap:
        """The caller's effective permissions (``GET /api/permissions/current``).

        A typed :class:`~pyfsr.models.PermissionMap`: ``module ->
        :class:`~pyfsr.models.EffectivePermission`` (the five CRUD/execute
        booleans plus ``fields``). Mapping-style -- ``perms["alerts"]["read"]``
        and ``perms.get(module)`` keep working (live-verified value shape).

        Example:
            >>> client = demo_client()
            >>> perms = client.system.permissions()
            >>> perms["alerts"]["read"]
            True
            >>> perms["people"]["create"]
            False
        """
        return PermissionMap.model_validate(self.client.get("/api/permissions/current"))

    def feature_access(self) -> FeatureAccess:
        """The license-tier feature map (``GET /api/product/feature-access``).

        Returns a typed :class:`~pyfsr.models.FeatureAccess` -- live-verified
        on 8.0.0 (the historical "every key is a boolean flag" reading was
        wrong): ``product_type`` names the licensed edition and
        ``restricted_url_states``/``restricted_feature`` list the UI areas the
        tier does NOT unlock (empty when nothing is restricted). Gate paths
        off this instead of hard-coding tiers.

        Example:
            >>> client = demo_client()
            >>> client.system.feature_access().product_type
            'FortiSOAR Enterprise'
        """
        return FeatureAccess.model_validate(self.client.get("/api/product/feature-access"))

    def api_docs(self) -> list[ApiCollectionDoc]:
        """The appliance's own API contract: each collection with its verbs and fields.

        Reads ``GET /api/3/docs.jsonld`` (API Platform's JSON-LD description, served by the
        box itself, so it matches that box's version and installed modules, not the
        8.0.1 guide). Returns one :class:`ApiCollectionDoc` per collection, sorted by
        ``collection`` (its title: ``Alert``, ``Workflow``, ...). ``verbs`` are the HTTP
        methods the collection supports; ``readable`` and ``writable`` are its field
        names. Read-only.

        Example::

            alert = next(c for c in client.system.api_docs() if c.collection == "Alert")
            alert.verbs                    # ('DELETE', 'GET', 'PUT')
            "severity" in alert.writable
        """
        resp = self.client.get(_API_DOCS)
        classes = resp.get("hydra:supportedClass") or resp.get("@graph") or [] if isinstance(resp, dict) else []
        out: list[ApiCollectionDoc] = []
        for cls in classes:
            if not isinstance(cls, dict) or cls.get("@type") != "hydra:Class":
                continue
            title = str(cls.get("hydra:title") or cls.get("@id", "")).lstrip("#")
            if not title or title == "The API entrypoint":
                continue
            ops = cls.get("hydra:supportedOperation")
            verbs = (
                tuple(
                    sorted({str(op["hydra:method"]) for op in ops if isinstance(op, dict) and op.get("hydra:method")})
                )
                if isinstance(ops, list)
                else ()
            )
            readable: list[str] = []
            writable: list[str] = []
            for prop in cls.get("hydra:supportedProperty") or []:
                if not isinstance(prop, dict) or not prop.get("hydra:title"):
                    continue
                if prop.get("hydra:readable"):
                    readable.append(str(prop["hydra:title"]))
                if prop.get("hydra:writeable"):
                    writable.append(str(prop["hydra:title"]))
            out.append(ApiCollectionDoc(title, verbs, tuple(readable), tuple(writable)))
        return sorted(out, key=lambda doc: doc.collection)

    @requires_jwt(BaseAuth.OPERATION_AUTH, "the DAS /api/auth routes reject API keys")
    def cluster_health(self) -> list[ClusterNodeHealth]:
        """Per-node HA cluster health (``GET /api/auth/cluster/health``).

        One typed :class:`~pyfsr.models.ClusterNodeHealth` row per node
        (status, services, connectivity, cpu/memory/disk, replication, ...;
        live-verified key set). JWT auth only on tested appliances.

        Example:
            >>> client = demo_client_jwt()
            >>> health = client.system.cluster_health()
            >>> health[0]["status"]
            'Active'

        .. note::
            Requires JWT auth - raises ``UnsupportedAuthOperationError`` under
            ``demo_client()``'s ``APIKeyAuth`` (hence ``demo_client_jwt()`` here).
        """
        resp = self.client.get("/api/auth/cluster/health")
        rows = resp if isinstance(resp, list) else []
        return [ClusterNodeHealth.model_validate(r) for r in rows]

    # ----------------------------------------------------------------- license
    @requires_jwt(BaseAuth.OPERATION_AUTH, "the DAS /api/auth routes reject API keys")
    def license(self, *, node_id: str | None = None, param: str | None = None) -> dict[str, Any]:
        """Current license state (``GET /api/auth/license``).

        Reports the deployed license for the cluster, or one node with
        ``node_id``. Authenticated equivalent of the public ``get_info`` flow.

        Example:
            >>> client = demo_client_jwt()
            >>> lic = client.system.license()
            >>> lic["license_type"]
            'FortiFlex'

        .. note::
            Requires JWT auth - raises ``UnsupportedAuthOperationError`` under
            ``demo_client()``'s ``APIKeyAuth`` (hence ``demo_client_jwt()`` here).
        """
        params: dict[str, Any] = {}
        if node_id is not None:
            params["node_id"] = node_id
        if param is not None:
            params["param"] = param
        return self.client.get("/api/auth/license", params=params or None)

    @requires_jwt(BaseAuth.OPERATION_AUTH, "the DAS /api/auth routes reject API keys")
    def license_identity(self) -> LicenseIdentity:
        """Durable appliance identity parsed from the license details.

        ``GET /api/auth/license?param=license_details`` carries the
        per-appliance **serial number** (e.g. ``FSRVMTEST260001``) and, on
        clusters, a per-node registry id. The serial is the one identity that
        survives URL / port / proxy changes -- unlike a base_url comparison,
        which is the whole reason catalog-provenance stamping prefers it when
        present. Cluster-safe: prefers the ``primary`` node's serial.

        Returns a typed :class:`~pyfsr.models.LicenseIdentity` (fields
        ``None`` when the license payload omits them). Raises whatever
        :meth:`license` raises when the endpoint is unreachable; callers
        treat identity as advisory.

        Example::

            ident = client.system.license_identity()
            print(ident.serial_no, ident.fsr_version)
        """
        payload = self.license(param="license_details")
        if not isinstance(payload, dict):
            return LicenseIdentity()
        details = payload.get("details") or {}
        nodes = payload.get("nodes") or {}
        pick = None
        for nd in nodes.values():
            if not isinstance(nd, dict):
                continue
            meta = nd.get("node") or {}
            if meta.get("role") == "primary" or meta.get("nodeName") == "primary":
                pick = nd
                break
            if pick is None:
                pick = nd
        if pick is None:
            pick = {}
        node_meta = pick.get("node") or {}
        node_details = pick.get("details") or {}
        return LicenseIdentity(
            serial_no=node_details.get("serial_no") or details.get("serial_no"),
            node_id=node_meta.get("nodeId") or node_meta.get("node_id"),
            edition=payload.get("edition") or details.get("edition"),
            product_name=payload.get("product_name"),
            fsr_version=(node_meta.get("nodeMetadata") or {}).get("fsrVersion"),
        )

    def daily_action_count(self) -> DailyActionCount:
        """Daily action-count license usage (``GET /api/wf/workflow/config/?section=license``).

        Returns a typed :class:`~pyfsr.models.DailyActionCount` (dict-compatible)
        with the workflow engine's decrypted license counters:
        ``daily_action_limit``, ``remaining_actions``, ``reset_time``,
        ``last_update_time``, plus ``.enforced`` and ``.used_today`` helpers.

        ``daily_action_limit`` is the per-day cap (e.g. 10000 on FortiFlex Starter;
        ``-1`` means unlimited/unenforced). Counted steps are Create/Update Record,
        Connector Action, Set Variable, etc.; Wait/Approval/Loops/Reference-a-
        Playbook are not counted. This is the endpoint the UI's
        ``getDailyActionCount`` calls.

        Example:
            >>> client = demo_client()
            >>> dac = client.system.daily_action_count()
            >>> dac.daily_action_limit
            10000
            >>> dac.enforced
            True
        """
        resp = self.client.get("/api/wf/workflow/config/", params={"section": "license"})
        return DailyActionCount.model_validate(resp if isinstance(resp, dict) else {})

    @requires_jwt(BaseAuth.OPERATION_AUTH, "the DAS /api/auth routes reject API keys")
    def deploy_license(self, license_key: str) -> dict[str, Any]:
        """Deploy a license over an already-active one (``POST /api/auth/license``).

        Authenticated renewal/replacement - requires a previously valid license
        to be active. For first-time activation on a fresh appliance use
        :meth:`deploy_license_public`.

        Example::

            # Replaces the active license; needs a currently valid license.
            client.system.deploy_license("<license-jwt>")
        """
        return self.client.post("/api/auth/license", data={"license_key": license_key})

    def deploy_license_public(self, license_key: str, *, node_id: str | None = None) -> dict[str, Any]:
        """First-time license activation (``POST /api/public/license``, no auth).

        Installs a license on a fresh/unlicensed appliance (``action:
        deploy_license``). Public since 7.0.0.

        Example::

            # First-time activation on an unlicensed appliance; no login needed.
            client.system.deploy_license_public("<license-jwt>")
        """
        body: dict[str, Any] = {"action": "deploy_license", "license_key": license_key}
        if node_id is not None:
            body["nodeId"] = node_id
        return self.client.post("/api/public/license", data=body)

    def license_info_public(self, *, node_id: str | None = None) -> dict[str, Any]:
        """Public license status/info (``POST /api/public/license`` ``get_info``).

        Example::

            info = client.system.license_info_public()
            print(info)
        """
        body: dict[str, Any] = {"action": "get_info"}
        if node_id is not None:
            body["nodeId"] = node_id
        return self.client.post("/api/public/license", data=body)

    # -- FortiFlex ---------------------------------------------------------

    def install_flex_license(self, license_token: str, *, node_id: str | None = None) -> dict[str, Any]:
        """Submit a FortiFlex token for redemption (``POST /api/public/license``
        ``install_flex_license``). Unauthenticated - works under the
        ``FSR-Auth-018`` duplicate-license lockout.

        Unlike :meth:`deploy_license` / :meth:`deploy_license_public`, which take
        a *signed license JWT*, this takes the short FortiFlex entitlement token
        and has the appliance redeem it against the licensing server (token →
        license, server-side). Redemption is asynchronous - poll
        :meth:`flex_license_status`, or use :meth:`deploy_flex_license` which
        does both. **FortiFlex tokens are single-use**: a failed redemption
        spends the token; mint a fresh one (from an ACTIVE entitlement) to retry.

        Example::

            # FortiFlex tokens are single-use: a failed redemption spends the token.
            client.system.install_flex_license("<flex-token>")
        """
        body: dict[str, Any] = {"action": "install_flex_license", "data": {"license_token": license_token}}
        if node_id is not None:
            body["nodeId"] = node_id
        return self.client.post("/api/public/license", data=body)

    def flex_license_status(self, *, node_id: str | None = None) -> FlexLicenseStatus:
        """Current FortiFlex deployment status (``POST /api/public/license``
        ``get_status``). Returns a typed :class:`~pyfsr.models.FlexLicenseStatus`
        -- ``depl_status`` (``in_progress`` / ``finished`` / ``failed``) and
        ``depl_message`` (live-verified on 8.0.0: ``{"depl_status": "finished",
        "depl_message": null}``).

        Example::

            status = client.system.flex_license_status()
            print(status["depl_status"], status["depl_message"])
        """
        body: dict[str, Any] = {"action": "get_status"}
        if node_id is not None:
            body["nodeId"] = node_id
        resp = self.client.post("/api/public/license", data=body)
        return FlexLicenseStatus.model_validate(resp if isinstance(resp, dict) else {})

    def deploy_flex_license(
        self, license_token: str, *, node_id: str | None = None, timeout: float = 600, poll_interval: float = 5
    ) -> FlexDeployResult:
        """Redeem a FortiFlex token and wait for *this* deployment to resolve.

        Reads the deployment status before the token is submitted, submits it
        (:meth:`install_flex_license`), then polls :meth:`flex_license_status`.
        A status only counts as this deployment's when it showed
        ``in_progress`` during the poll loop, differs from the status read before
        the install, or the appliance serial changed (a deploy can start and end
        between two polls). Anything else is the previous deployment's leftover
        and polling continues. ``ok`` is True on this deployment's ``finished``.
        ``serial_before`` / ``serial_after`` are advisory: a new entitlement
        changes the serial, a renewed one keeps it, and a no-auth client cannot
        read it at all. The result's ``depl_message`` is the box's own message.

        Returns a typed :class:`~pyfsr.models.FlexDeployResult` (dict-compatible).
        Never raises on a ``failed`` redemption; the failure is reported in
        the result (the token is spent regardless - mint a fresh one to retry).
        If no status for this deployment resolves before ``timeout``,
        ``confirmed`` is False and ``reason`` says so.

        On a license-locked appliance no credential authenticates, so build the
        client with ``public=True`` (a no-auth client for the unauthenticated
        ``/api/public/license`` endpoint):

        Example:
            >>> client = FortiSOAR("https://soar.example.com", public=True, verify_ssl=False)  # doctest: +SKIP
            >>> res = client.system.deploy_flex_license("<token>")  # doctest: +SKIP
            >>> res["ok"], res["depl_status"]  # doctest: +SKIP
            (True, 'finished')
        """
        import time

        def read_serial() -> str | None:
            # advisory: an unreadable license (no auth, API key) is "no serial", not a deploy error
            try:
                ensure_jwt(self, BaseAuth.OPERATION_AUTH, "the DAS /api/auth routes reject API keys")
                return self.license_identity().serial_no
            except Exception:  # noqa: BLE001
                return None

        baseline = self.flex_license_status(node_id=node_id)
        baseline_key = (baseline.depl_status, baseline.depl_message)
        serial_before = read_serial()
        install = self.install_flex_license(license_token, node_id=node_id)
        start = time.monotonic()
        deadline = start + timeout
        polls = 0
        seen_running = False
        confirmed = False
        depl_status = None
        depl_message = None
        serial_after = None
        while time.monotonic() < deadline:
            polls += 1
            status = self.flex_license_status(node_id=node_id)
            depl_status = status.depl_status
            depl_message = status.depl_message
            if depl_status == "in_progress":
                seen_running = True
            elif depl_status in ("finished", "failed"):
                if seen_running or (depl_status, depl_message) != baseline_key:
                    confirmed = True
                    break
                # same terminal status as before: a deploy that finished between polls shows only as a new serial
                serial_after = read_serial()
                if depl_status == "finished" and serial_before and serial_after and serial_after != serial_before:
                    confirmed = True
                    break
            # poll fast while the redemption is starting, so its in_progress is not missed
            time.sleep(min(poll_interval, 1.0) if time.monotonic() - start < 30 else poll_interval)
        if confirmed:
            serial_after = read_serial()
        if not confirmed:
            reason = (
                "no status for this deployment resolved before the timeout; "
                "the shown status may be an earlier deployment's"
            )
        elif depl_status != "finished":
            reason = depl_message or "the deployment failed and the appliance gave no reason"
        else:
            reason = None
        return FlexDeployResult(
            ok=confirmed and depl_status == "finished",
            confirmed=confirmed,
            depl_status=depl_status,
            depl_message=depl_message,
            serial_before=serial_before,
            serial_after=serial_after,
            reason=reason,
            install=install,
            polls=polls,
        )
