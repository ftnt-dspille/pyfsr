import pytest

from pyfsr.api.auth_config import AuthConfigRow
from pyfsr.api.ldap_config import LdapAPI

_USER_MAP = '[{"ldapAttribute":"mail","csAttribute":"email"}]'


def _stored(**over):
    value = {
        "ou": None,
        "use_ssl": True,
        "user_map": _USER_MAP,
        "container": "Users",
        "page_size": 30,
        "search_base": "",
        "ldap_enabled": False,
        "min_query_len": 3,
        "servers_ports": "",
        "reader_bind_name": "",
        "search_recursive": False,
        "allow_user_import": False,
        "domain_components": "TEST, LOCAL",
        "search_attributes": "",
    }
    value.update(over)
    return value


class _AuthConfig:
    """Serves the LDAP section and records ``set`` calls; a set replaces the composite row."""

    def __init__(self, value=None):
        self.value = dict(value if value is not None else _stored())
        self.sets = []
        self.refuse = False

    def get_raw(self, section):
        assert section == "LDAP"
        return [
            AuthConfigRow(id=72, section="LDAP", key="ldap_config", dataType="json", value=dict(self.value)),
            AuthConfigRow(
                id=35, section="LDAP", key="ldap_enabled", dataType="boolean", value=self.value["ldap_enabled"]
            ),
        ]

    def set(self, option, value):
        assert option == "ldap_config"
        self.sets.append(dict(value))
        if not self.refuse:
            self.value = dict(value)


class _Client:
    def __init__(self, value=None):
        self.auth_config = _AuthConfig(value)


def test_get_parses_the_composite_row():
    cfg = LdapAPI(_Client()).get()
    assert cfg.enabled is False
    assert (cfg.host, cfg.port) == ("", "")
    assert cfg.use_ssl is True and cfg.user_map == _USER_MAP


def test_get_splits_host_and_port():
    cfg = LdapAPI(_Client(_stored(servers_ports="dc1.example.com:636"))).get()
    assert (cfg.host, cfg.port) == ("dc1.example.com", "636")


def test_set_writes_the_full_object_with_only_the_changed_keys():
    c = _Client()
    cfg = LdapAPI(c).set(host="ldap.example.com", port="389", enabled=False)
    sent = c.auth_config.sets[0]
    assert sent["servers_ports"] == "ldap.example.com:389"
    assert sent["ldap_enabled"] is False
    # keys the page's own save drops are kept
    assert sent["container"] == "Users" and sent["page_size"] == 30 and sent["domain_components"] == "TEST, LOCAL"
    assert (cfg.host, cfg.port, cfg.enabled) == ("ldap.example.com", "389", False)


def test_set_search_fields_maps_to_stored_keys():
    c = _Client()
    LdapAPI(c).set(search_bind_user="svc-reader", search_base="DC=example,DC=com", search_recursive=True)
    sent = c.auth_config.sets[0]
    assert sent["reader_bind_name"] == "svc-reader"
    assert sent["search_base"] == "DC=example,DC=com"
    assert sent["search_recursive"] is True


def test_empty_host_and_port_clear_the_server():
    c = _Client(_stored(servers_ports="dc1.example.com:636"))
    cfg = LdapAPI(c).set(host="", port="")
    assert c.auth_config.sets[0]["servers_ports"] == ""
    assert (cfg.host, cfg.port) == ("", "")


def test_no_op_when_already_set():
    c = _Client()
    LdapAPI(c).set(enabled=False, use_ssl=True)
    assert c.auth_config.sets == []


def test_read_back_mismatch_raises():
    c = _Client()
    c.auth_config.refuse = True
    with pytest.raises(RuntimeError, match="did not stick"):
        LdapAPI(c).set(host="ldap.example.com")


def test_set_requires_a_field():
    with pytest.raises(ValueError):
        LdapAPI(_Client()).set()
