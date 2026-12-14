import pytest

from pyfsr.api.email_settings import EmailSettingsAPI

FAKE_PW = "<test-password>"

_CFG_ID = "9470014e-0000-4000-8000-000000000001"


class _Channel:
    uuid = "ch1"
    is_active = True
    config = {"label": "SMTP", "config": _CFG_ID, "version": "2.6.0", "connector": "smtp", "operation": "send_email"}


class _Row:
    def __init__(self, config):
        self.id = 382
        self.config_id = _CFG_ID
        self.name = "resend"
        self.default = True
        self.agent = "agent-1"
        self.teams = []
        self.config = config


class _Rules:
    def get_channel(self, name):
        assert name == "Email Notification"
        return _Channel()


class _Connectors:
    def __init__(self, config):
        self.row = _Row(dict(config))
        self.updates = []
        self.refuse = False

    def list_configurations(self, *, page=1, **_):
        return [self.row] if page == 1 else []

    def update_configuration(self, connector, config_id, config, *, name, default=False, **kw):
        assert connector == "smtp" and config_id == _CFG_ID and name == "resend" and default is True
        self.updates.append(dict(config))
        if not self.refuse:
            self.row.config = dict(config)
        return self.row


def _config(**over):
    cfg = {
        "host": "smtp.example.com",
        "port": "587",
        "useTLS": True,
        "timeout": 20,
        "password": "<stored-ciphertext>",
        "username": "svc-mail",
        "default_from": "FortiSOAR SOC <soc@example.com>",
    }
    cfg.update(over)
    return cfg


class _Client:
    def __init__(self, config=None):
        self.rules = _Rules()
        self.connectors = _Connectors(config if config is not None else _config())


def test_get_reads_channel_and_smtp_fields_without_password():
    s = EmailSettingsAPI(_Client()).get()
    assert s.smtp_config_name == "resend" and s.smtp_config_default is True
    assert s.default_from == "FortiSOAR SOC <soc@example.com>"
    assert (s.host, s.port, s.use_tls, s.timeout, s.username) == ("smtp.example.com", "587", True, 20, "svc-mail")
    assert "stored-ciphertext" not in repr(s)


def test_set_default_from_keeps_every_other_field():
    c = _Client()
    s = EmailSettingsAPI(c).set(default_from="FortiSOAR SOC Test <soc@example.com>")
    sent = c.connectors.updates[0]
    assert sent["default_from"] == "FortiSOAR SOC Test <soc@example.com>"
    assert sent["password"] == "<stored-ciphertext>" and sent["host"] == "smtp.example.com"
    assert s.default_from == "FortiSOAR SOC Test <soc@example.com>"


def test_set_port_is_stored_as_string():
    c = _Client()
    s = EmailSettingsAPI(c).set(port=465, use_tls=True)
    assert c.connectors.updates[0]["port"] == "465"
    assert s.port == "465"


def test_no_op_when_already_set():
    c = _Client()
    EmailSettingsAPI(c).set(default_from="FortiSOAR SOC <soc@example.com>")
    assert c.connectors.updates == []


def test_password_is_sent_and_not_echoed():
    c = _Client()
    s = EmailSettingsAPI(c).set(password=FAKE_PW)
    assert c.connectors.updates[0]["password"] == FAKE_PW
    assert FAKE_PW not in repr(s)


def test_read_back_mismatch_raises():
    c = _Client()
    c.connectors.refuse = True
    with pytest.raises(RuntimeError, match="did not stick"):
        EmailSettingsAPI(c).set(default_from="Other <x@example.com>")


def test_channel_without_smtp_config_raises():
    class _NoSmtp(_Client):
        def __init__(self):
            super().__init__()
            self.rules = type("R", (), {"get_channel": lambda self, n: type("C", (), {"config": {}})()})()

    with pytest.raises(ValueError, match="no SMTP configuration"):
        EmailSettingsAPI(_NoSmtp()).get()


def test_set_requires_a_field():
    with pytest.raises(ValueError):
        EmailSettingsAPI(_Client()).set()
