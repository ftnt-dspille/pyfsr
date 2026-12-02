"""SAML SSO config wrapper (``client.saml``): read → merge → POST the whole object."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from pyfsr.api.saml import SamlAPI, SamlSpUrls

_ROLE = "/api/3/roles/550e8400-e29b-41d4-a716-446655440000"
_TEAM = "/api/3/teams/660e8400-e29b-41d4-a716-446655440000"

_CONFIG = {
    "id": "saml",
    "samlEnabled": False,
    "autoRedirect": False,
    "spSettings": {
        "refreshHostname": True,
        "spEntityid": "https://soar-1.example.com/api/saml/metadata",
        "spAcsUrl": "https://soar-1.example.com/api/public/saml/login",
        "spSloPostUrl": "https://soar-1.example.com/api/public/saml/logout",
        "spSloRedirectUrl": "https://soar-1.example.com/logout",
        "spX509Cert": "-----BEGIN CERTIFICATE-----\nX\n-----END CERTIFICATE-----\n",
        "spPublicKey": "-----BEGIN PUBLIC KEY-----\nY\n-----END PUBLIC KEY-----\n",
    },
    "userSettings": {
        "attributeMappings": {"email": "Email", "firstName": "First Name", "lastName": "Last Name", "roles": "Roles"},
        "overrideRbac": False,
    },
}


class _FakeClient:
    def __init__(self) -> None:
        self.config = copy.deepcopy(_CONFIG)
        self.posts: list[dict[str, Any]] = []

    def get(self, path: str, params: dict | None = None) -> Any:
        if path == "/api/saml/config":
            return copy.deepcopy(self.config)
        if path == "/api/saml/metadata":
            return {"spMetadata": "<md:EntityDescriptor/>"}
        if path == "/api/3/roles":
            return {"hydra:member": [{"@id": _ROLE, "name": "Full App Permissions"}]}
        if path == "/api/3/teams":
            return {"hydra:member": [{"@id": _TEAM, "name": "SOC Team"}]}
        raise AssertionError(path)

    def post(self, path: str, data: dict[str, Any] | None = None, raise_on_status: bool = True) -> Any:
        assert path == "/api/saml/config"
        assert raise_on_status is False  # the gateway answers 200 with an HTML body
        self.posts.append(copy.deepcopy(data))
        self.config = copy.deepcopy(data)
        return self.status_resp

    status_resp = type("R", (), {"status_code": 200, "text": "<html></html>", "raise_for_status": lambda self: None})()


def _api() -> tuple[SamlAPI, _FakeClient]:
    c = _FakeClient()
    return SamlAPI(c), c  # type: ignore[arg-type]


def test_reads():
    api, _ = _api()
    assert api.is_enabled() is False
    urls = api.sp_urls()
    assert isinstance(urls, SamlSpUrls)
    assert urls.acs_url.endswith("/api/public/saml/login")
    assert api.sp_metadata() == "<md:EntityDescriptor/>"
    assert api.sp_certificate().startswith("-----BEGIN CERTIFICATE-----")


def test_configure_idp_posts_full_object_and_keeps_other_sections():
    api, c = _api()
    api.configure_idp(entity_id="https://fac/idp", sso_url="https://fac/login", x509_cert="  PEM  ")
    body = c.posts[-1]
    assert body["idpSettings"] == {
        "idpEntityid": "https://fac/idp",
        "idpSsoUrl": "https://fac/login",
        "idpX509Cert": "PEM",
    }
    assert body["spSettings"]["spAcsUrl"] == _CONFIG["spSettings"]["spAcsUrl"]
    assert body["userSettings"]["attributeMappings"]["roles"] == "Roles"
    assert "spPrivateKey" not in body["spSettings"]


def test_nested_merge_keeps_sibling_fields():
    api, c = _api()
    api.configure_idp(entity_id="e", sso_url="s", x509_cert="c", slo_url="l")
    api.update_config({"idpSettings": {"idpSsoUrl": "s2"}})
    assert c.posts[-1]["idpSettings"] == {
        "idpEntityid": "e",
        "idpSsoUrl": "s2",
        "idpX509Cert": "c",
        "idpSlorequestUrl": "l",
    }


def test_role_mapping_resolves_names_and_removes():
    api, c = _api()
    api.set_role_mapping("soar-admins", roles=["Full App Permissions"], teams=["SOC Team"])
    us = c.posts[-1]["userSettings"]
    assert us["roleMapping"] == {"soar-admins": [_ROLE.rsplit("/", 1)[-1]]}
    assert us["teamMapping"] == {"soar-admins": [_TEAM.rsplit("/", 1)[-1]]}
    assert us["attributeMappings"]["email"] == "Email"
    api.remove_role_mapping("soar-admins")
    assert c.posts[-1]["userSettings"]["roleMapping"] == {}


def test_defaults_accept_uuid_and_iri():
    api, c = _api()
    api.set_defaults(roles=["550e8400-e29b-41d4-a716-446655440000"], teams=[_TEAM])
    us = c.posts[-1]["userSettings"]
    assert us["defaultRoles"] == [_ROLE.rsplit("/", 1)[-1]] and us["defaultTeams"] == [_TEAM.rsplit("/", 1)[-1]]


def test_unknown_name_raises():
    api, _ = _api()
    with pytest.raises(ValueError, match="no role named"):
        api.set_role_mapping("x", roles=["Nope"])


def test_enable_disable_and_security():
    api, c = _api()
    api.enable(auto_redirect=False)
    assert c.posts[-1]["samlEnabled"] is True and c.posts[-1]["autoRedirect"] is False
    api.set_security(authn_request_signed=True)
    assert c.posts[-1]["securitySettings"] == {"authnrequestSigned": True}
    api.disable()
    assert c.posts[-1]["samlEnabled"] is False


def test_failed_save_raises():
    api, c = _api()

    def boom(self):
        raise RuntimeError("HTTP 403")

    c.status_resp = type("R", (), {"status_code": 403, "raise_for_status": boom})()
    with pytest.raises(RuntimeError, match="403"):
        api.enable()
