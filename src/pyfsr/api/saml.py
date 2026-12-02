"""SAML single sign-on configuration (``/api/saml/config``).

FortiSOAR's SSO settings (Settings > Authentication > SSO in the UI) are served by
the platform gateway and proxied under ``/api/saml/*``. The UI reads the whole
config with ``GET /api/saml/config``, edits it, and saves it back with
``POST /api/saml/config`` (the full object, not a patch). This wrapper does the
same: every write is read → merge → post, so fields you do not pass keep their
current values.

The config has these sections::

    samlEnabled, autoRedirect
    idpSettings       idpEntityid, idpSsoUrl, idpSlorequestUrl, idpX509Cert
    spSettings        spEntityid, spAcsUrl, spSloPostUrl, spSloRedirectUrl,
                      spX509Cert, spPublicKey, spPrivateKey (write-only), refreshHostname
    securitySettings  authnrequestSigned, logoutrequestSigned,
                      wantMessagesSigned, wantAssertionsEncrypted
    userSettings      attributeMappings {firstName, lastName, email, roles},
                      roleMapping {<IdP role>: [role UUIDs]},
                      teamMapping {<IdP role>: [team UUIDs]},
                      defaultRoles, defaultTeams, preProvisionUsers,
                      overrideRbac, overrideUserAttribute

**High availability** (live-verified on 8.0.1). The config is stored once for
the whole cluster (one SP certificate, one entity ID); the last save from any
member wins. Each member's gateway serves an in-memory copy (what
:meth:`SamlAPI.get_config` returns); a save makes FortiSOAR restart ``cyops-tomcat`` on
every other member automatically, so the others pick it up about a minute
later and their SSO is briefly down meanwhile. Per-member entity IDs are not
possible; use one shared entity ID and ACS (a DNS name or load balancer) with
``refreshHostname`` false (true makes each member rebuild its URLs from its own
hostname when its gateway starts).

Accessed as ``client.saml``. Needs a user with Security read (and update to save).

Example:
    >>> cfg = client.saml.get_config()  # doctest: +SKIP
    >>> client.saml.configure_idp(  # doctest: +SKIP
    ...     entity_id="https://fac.example.com/saml-idp/soar/metadata/",
    ...     sso_url="https://fac.example.com/saml-idp/soar/login/",
    ...     x509_cert=open("fac-idp.pem").read(),
    ... )
    >>> client.saml.set_role_mapping(  # doctest: +SKIP
    ...     "soar-admins", roles=["Full App Permissions"], teams=["SOC Team"]
    ... )
    >>> client.saml.enable()  # doctest: +SKIP
"""

from __future__ import annotations

import copy
from typing import Any

from pydantic import BaseModel, Field

from .base import BaseAPI

_CONFIG = "/api/saml/config"
_METADATA = "/api/saml/metadata"


class SamlSpUrls(BaseModel):
    """The service-provider URLs one node presents to the IdP."""

    entity_id: str | None = None
    acs_url: str | None = None
    slo_post_url: str | None = None
    slo_redirect_url: str | None = None


class SamlIdpSettings(BaseModel):
    """The identity-provider side of the config (``idpSettings``)."""

    model_config = {"extra": "allow"}

    entity_id: str | None = Field(default=None, alias="idpEntityid")
    sso_url: str | None = Field(default=None, alias="idpSsoUrl")
    slo_request_url: str | None = Field(default=None, alias="idpSlorequestUrl")
    x509_cert: str | None = Field(default=None, alias="idpX509Cert")


class SamlSpSettings(BaseModel):
    """The service-provider side of the config (``spSettings``, shared cluster-wide).

    ``private_key`` is write-only: the gateway never returns it, and a save drops
    it unless the caller passes one (as the UI does).
    """

    model_config = {"extra": "allow"}

    entity_id: str | None = Field(default=None, alias="spEntityid")
    acs_url: str | None = Field(default=None, alias="spAcsUrl")
    slo_post_url: str | None = Field(default=None, alias="spSloPostUrl")
    slo_redirect_url: str | None = Field(default=None, alias="spSloRedirectUrl")
    x509_cert: str | None = Field(default=None, alias="spX509Cert")
    public_key: str | None = Field(default=None, alias="spPublicKey")
    private_key: str | None = Field(default=None, alias="spPrivateKey")
    refresh_hostname: bool | None = Field(default=None, alias="refreshHostname")


class SamlSecuritySettings(BaseModel):
    """The signing/encryption options (``securitySettings``)."""

    model_config = {"extra": "allow"}

    authn_request_signed: bool | None = Field(default=None, alias="authnrequestSigned")
    logout_request_signed: bool | None = Field(default=None, alias="logoutrequestSigned")
    want_messages_signed: bool | None = Field(default=None, alias="wantMessagesSigned")
    want_assertions_encrypted: bool | None = Field(default=None, alias="wantAssertionsEncrypted")


class SamlUserSettings(BaseModel):
    """How assertion attributes become FortiSOAR users (``userSettings``)."""

    model_config = {"extra": "allow"}

    attribute_mappings: dict[str, str] | None = Field(default=None, alias="attributeMappings")
    role_mapping: dict[str, list[str]] = Field(default_factory=dict, alias="roleMapping")
    team_mapping: dict[str, list[str]] = Field(default_factory=dict, alias="teamMapping")
    default_roles: list[str] = Field(default_factory=list, alias="defaultRoles")
    default_teams: list[str] = Field(default_factory=list, alias="defaultTeams")
    pre_provision_users: bool | None = Field(default=None, alias="preProvisionUsers")
    override_rbac: bool | None = Field(default=None, alias="overrideRbac")
    override_user_attribute: str | None = Field(default=None, alias="overrideUserAttribute")


class SamlConfig(BaseModel):
    """The full SAML SSO config as the UI sees it (``GET /api/saml/config``).

    Unknown keys the gateway adds are kept (``extra="allow"``) so a
    round-trip through :meth:`SamlAPI.update_config` loses nothing.
    """

    model_config = {"extra": "allow", "populate_by_name": True}

    enabled: bool | None = Field(default=None, alias="samlEnabled")
    auto_redirect: bool | None = Field(default=None, alias="autoRedirect")
    idp_settings: SamlIdpSettings | None = Field(default=None, alias="idpSettings")
    sp_settings: SamlSpSettings | None = Field(default=None, alias="spSettings")
    security_settings: SamlSecuritySettings | None = Field(default=None, alias="securitySettings")
    user_settings: SamlUserSettings | None = Field(default=None, alias="userSettings")


class SamlAPI(BaseAPI):
    """Read and write FortiSOAR's SAML SSO configuration."""

    # ------------------------------------------------------------------ reads
    def get_config(self) -> SamlConfig:
        """The full SAML config as the UI sees it (``GET /api/saml/config``).

        Example::

            cfg = client.saml.get_config()  # doctest: +SKIP
            cfg.enabled, cfg.sp_settings.acs_url
        """
        return SamlConfig.model_validate(self._raw_config())

    def is_enabled(self) -> bool:
        """Whether SAML sign-in is switched on.

        Example::

            if client.saml.is_enabled():  # doctest: +SKIP
                print("SSO is on; local accounts still work")
        """
        return bool(self.get_config().enabled)

    def sp_urls(self) -> SamlSpUrls:
        """The SP entity ID, ACS and logout URLs as this node currently serves them.

        Example::

            urls = client.saml.sp_urls()  # doctest: +SKIP
            print(urls.acs_url)           # the ACS/Reply URL to register with the IdP
        """
        sp = self.get_config().sp_settings or SamlSpSettings()
        return SamlSpUrls(
            entity_id=sp.entity_id,
            acs_url=sp.acs_url,
            slo_post_url=sp.slo_post_url,
            slo_redirect_url=sp.slo_redirect_url,
        )

    def sp_certificate(self) -> str | None:
        """The SP signing certificate (PEM); the same on every node of a cluster.

        Example::

            print(client.saml.sp_certificate())  # PEM, for IdPs that want SP signing certs
        """
        return (self.get_config().sp_settings or SamlSpSettings()).x509_cert

    def sp_metadata(self) -> str:
        """The SP metadata XML (the UI's Download button, ``GET /api/saml/metadata``).

        Example::

            xml = client.saml.sp_metadata()  # doctest: +SKIP
            Path("soar-sp.xml").write_text(xml)
        """
        resp = self.client.get(_METADATA)
        if isinstance(resp, dict):
            return resp.get("spMetadata") or ""
        return str(resp or "")

    # ----------------------------------------------------------------- writes
    def update_config(self, changes: dict[str, Any]) -> SamlConfig:
        """Merge ``changes`` into the current config and save it.

        ``changes`` uses the config's own shape; nested sections are merged one
        level deep (``{"idpSettings": {"idpSsoUrl": ...}}`` keeps the other IdP
        fields). The write-only ``spPrivateKey`` is dropped unless you pass one,
        as the UI does.

        Example::

            client.saml.update_config({"autoRedirect": True})  # rest of the config stays
        """
        cfg = copy.deepcopy(self._raw_config())
        for key, value in changes.items():
            if isinstance(value, dict) and isinstance(cfg.get(key), dict):
                cfg[key] = {**cfg[key], **value}
            else:
                cfg[key] = value
        sp = cfg.get("spSettings")
        if isinstance(sp, dict) and not sp.get("spPrivateKey"):
            sp.pop("spPrivateKey", None)
        # The gateway answers a successful save with HTTP 200 and an HTML body
        # (live-verified on 8.0.1), so do not parse it: check the status and
        # return the config as it now reads.
        resp = self.client.post(_CONFIG, data=cfg, raise_on_status=False)
        if not 200 <= resp.status_code < 300:
            resp.raise_for_status()
            raise RuntimeError(f"saving the SAML config failed: HTTP {resp.status_code}")
        return self.get_config()

    def configure_idp(
        self,
        *,
        entity_id: str,
        sso_url: str,
        x509_cert: str,
        slo_url: str | None = None,
    ) -> SamlConfig:
        """Set the identity provider (entity ID, SSO URL, signing certificate PEM).

        Example::

            client.saml.configure_idp(  # doctest: +SKIP
                entity_id="https://idp.example.com/saml/metadata",
                sso_url="https://idp.example.com/saml/login",
                x509_cert=Path("idp.pem").read_text(),
            )
        """
        idp: dict[str, Any] = {
            "idpEntityid": entity_id,
            "idpSsoUrl": sso_url,
            "idpX509Cert": x509_cert.strip(),
        }
        if slo_url is not None:
            idp["idpSlorequestUrl"] = slo_url
        return self.update_config({"idpSettings": idp})

    def set_security(
        self,
        *,
        authn_request_signed: bool | None = None,
        logout_request_signed: bool | None = None,
        want_messages_signed: bool | None = None,
        want_assertions_encrypted: bool | None = None,
    ) -> SamlConfig:
        """Set the signing/encryption options (only the ones you pass change).

        Example::

            client.saml.set_security(want_assertions_encrypted=True)  # doctest: +SKIP
        """
        names = {
            "authnrequestSigned": authn_request_signed,
            "logoutrequestSigned": logout_request_signed,
            "wantMessagesSigned": want_messages_signed,
            "wantAssertionsEncrypted": want_assertions_encrypted,
        }
        return self.update_config({"securitySettings": {k: v for k, v in names.items() if v is not None}})

    def set_attribute_mappings(self, **mappings: str) -> SamlConfig:
        """Map FortiSOAR user fields to IdP assertion attribute names.

        Keys are ``firstName``, ``lastName``, ``email`` and ``roles``; values are
        the attribute names the IdP sends (case-sensitive).

        Example::

            client.saml.set_attribute_mappings(email="mail", roles="memberOf")  # doctest: +SKIP
        """
        us = self.get_config().user_settings or SamlUserSettings()
        current = dict(us.attribute_mappings or {})
        current.update(mappings)
        return self.update_config({"userSettings": {"attributeMappings": current}})

    def set_role_mapping(self, saml_role: str, *, roles: list[str], teams: list[str] | None = None) -> SamlConfig:
        """Map one IdP role value to FortiSOAR roles and teams (names, UUIDs or IRIs).

        The IdP role value is matched exactly (case-sensitive) against the
        assertion's roles attribute.

        Example::

            client.saml.set_role_mapping(  # doctest: +SKIP
                "soar-admins", roles=["Full App Permissions"], teams=["SOC Team"]
            )
        """
        us = self.get_config().user_settings or SamlUserSettings()
        role_map = dict(us.role_mapping)
        team_map = dict(us.team_mapping)
        role_map[saml_role] = self._uuids("roles", roles)
        team_map[saml_role] = self._uuids("teams", teams or [])
        return self.update_config({"userSettings": {"roleMapping": role_map, "teamMapping": team_map}})

    def remove_role_mapping(self, saml_role: str) -> SamlConfig:
        """Drop the mapping for one IdP role value.

        Example::

            client.saml.remove_role_mapping("old-idp-role")  # doctest: +SKIP
        """
        us = self.get_config().user_settings or SamlUserSettings()
        role_map = {k: v for k, v in us.role_mapping.items() if k != saml_role}
        team_map = {k: v for k, v in us.team_mapping.items() if k != saml_role}
        return self.update_config({"userSettings": {"roleMapping": role_map, "teamMapping": team_map}})

    def set_defaults(self, *, roles: list[str], teams: list[str]) -> SamlConfig:
        """Fallback roles and teams for users whose IdP roles match no mapping.

        Example::

            client.saml.set_defaults(roles=["Analyst"], teams=["SOC Tier 1"])  # doctest: +SKIP
        """
        return self.update_config(
            {"userSettings": {"defaultRoles": self._uuids("roles", roles), "defaultTeams": self._uuids("teams", teams)}}
        )

    def enable(self, *, auto_redirect: bool | None = None) -> SamlConfig:
        """Switch SAML sign-in on (optionally sending users straight to the IdP).

        Example::

            client.saml.enable(auto_redirect=True)  # logins land on the IdP directly
        """
        changes: dict[str, Any] = {"samlEnabled": True}
        if auto_redirect is not None:
            changes["autoRedirect"] = auto_redirect
        return self.update_config(changes)

    def disable(self) -> SamlConfig:
        """Switch SAML sign-in off (local accounts keep working).

        Example::

            client.saml.disable()  # back to local sign-in
        """
        return self.update_config({"samlEnabled": False, "autoRedirect": False})

    # ---------------------------------------------------------------- helpers
    def _raw_config(self) -> dict[str, Any]:
        """The config dict as the gateway returns it (``get_config`` parses it)."""
        return self.client.get(_CONFIG)

    def _uuids(self, module: str, refs: list[str]) -> list[str]:
        """Role/team names, UUIDs or IRIs -> bare UUIDs.

        The mappings store bare UUIDs (the UI strips ``/api/3/<module>/``); IRIs there
        silently match nothing and SSO users get no role (live-verified on 8.0.1).
        """
        return [iri.rsplit("/", 1)[-1] for iri in self._iris(module, refs)]

    def _iris(self, module: str, refs: list[str]) -> list[str]:
        """Role/team names, UUIDs or IRIs -> IRIs (``/api/3/<module>/<uuid>``)."""
        out: list[str] = []
        names: dict[str, str] | None = None
        for ref in refs:
            if ref.startswith("/api/3/"):
                out.append(ref)
                continue
            if len(ref) == 36 and ref.count("-") == 4:
                out.append(f"/api/3/{module}/{ref}")
                continue
            if names is None:
                resp = self.client.get(f"/api/3/{module}", params={"$limit": 1000})
                names = {m.get("name"): m.get("@id") for m in (resp.get("hydra:member") or [])}
            if ref not in names:
                raise ValueError(f"no {module[:-1]} named {ref!r}")
            out.append(names[ref])
        return out
