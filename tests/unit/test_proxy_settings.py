import pytest

from pyfsr.api.proxy import ProxyAPI, ProxyServer

FAKE_PW = "<test-password>"


def _raw(**over):
    raw = {
        "@id": "/api/3/proxies/p1",
        "uuid": "p1",
        "toggle": False,
        "proxies": {
            "HTTP_PROXY": {"url": "", "is_enabled": False, "port": None, "username": "", "password": None},
            "HTTPS_PROXY": {"url": "", "is_enabled": False, "port": None, "username": "", "password": None},
        },
        "noProxy": ["127.0.0.1", "localhost"],
        "other": [],
    }
    raw.update(over)
    return raw


class _Client:
    """Stands in for the client: ``GET /api/3/proxy`` serves ``state``; a PUT replaces it."""

    def __init__(self, state=None):
        self.state = state if state is not None else _raw()
        self.puts = []
        self.refuse_writes = False

    def get(self, endpoint, params=None):
        assert endpoint == "/api/3/proxy"
        return self.state

    def put(self, endpoint, data=None, params=None):
        assert endpoint == "/api/3/proxy/p1"
        self.puts.append(data)
        if not self.refuse_writes:
            # The server stores the body and echoes the password as null.
            self.state = {
                **data,
                "proxies": {k: {**v, "password": None} for k, v in data["proxies"].items()},
            }
        return self.state


def test_get_parses_the_record():
    api = ProxyAPI(_Client())
    s = api.get()
    assert s.toggle is False
    assert s.no_proxy == ["127.0.0.1", "localhost"]
    assert s.http.url == "" and s.https.is_enabled is False


def test_set_no_proxy_writes_the_full_body_and_reads_back():
    c = _Client()
    s = ProxyAPI(c).set(no_proxy=["127.0.0.1", "localhost", ".corp.example.com"])
    assert s.no_proxy == ["127.0.0.1", "localhost", ".corp.example.com"]
    body = c.puts[0]
    assert set(body) == {"toggle", "proxies", "noProxy", "other", "uuid"}
    assert body["proxies"]["HTTP_PROXY"] == {"url": "", "is_enabled": False, "port": None, "username": ""}


def test_set_is_a_no_op_when_already_set():
    c = _Client()
    ProxyAPI(c).set(no_proxy=["127.0.0.1", "localhost"])
    assert c.puts == []


def test_set_http_entry_and_password_is_sent_but_not_returned():
    c = _Client()
    entry = ProxyServer(url="proxy.example.com", port=3128, username="svc", is_enabled=True, password=FAKE_PW)
    s = ProxyAPI(c).set(toggle=True, http=entry)
    sent = c.puts[0]["proxies"]["HTTP_PROXY"]
    assert sent["password"] == FAKE_PW
    assert "password" not in repr(entry)
    assert s.http.url == "proxy.example.com" and s.http.port == 3128 and s.toggle is True
    assert FAKE_PW not in repr(s)


def test_password_alone_triggers_a_write():
    c = _Client()
    ProxyAPI(c).set(http=ProxyServer(url="", port=None, username="", is_enabled=False, password=FAKE_PW))
    assert c.puts and c.puts[0]["proxies"]["HTTP_PROXY"]["password"] == FAKE_PW


def test_read_back_mismatch_raises():
    c = _Client()
    c.refuse_writes = True
    with pytest.raises(RuntimeError, match="did not stick"):
        ProxyAPI(c).set(no_proxy=["127.0.0.1", "localhost", "x.example.com"])


def test_clear_disables_and_blanks_both_protocols_and_keeps_bypass_list():
    start = _raw(
        toggle=True,
        proxies={
            "HTTP_PROXY": {
                "url": "proxy.example.com",
                "is_enabled": True,
                "port": 3128,
                "username": "svc",
                "password": None,
            },
            "HTTPS_PROXY": {
                "url": "proxy.example.com",
                "is_enabled": True,
                "port": 3128,
                "username": "svc",
                "password": None,
            },
        },
        noProxy=["localhost"],
    )
    c = _Client(start)
    s = ProxyAPI(c).clear()
    assert s.toggle is False
    assert s.http.url == "" and s.http.is_enabled is False and s.http.port is None
    assert s.https.url == "" and s.https.username == ""
    assert s.no_proxy == ["localhost"]


def test_set_requires_a_field():
    with pytest.raises(ValueError):
        ProxyAPI(_Client()).set()


def test_logged_bodies_mask_secret_values():
    from pyfsr.client import _mask_payload

    body = {"proxy": {"user": "u", "password": "p"}, "items": [{"apiKey": "k", "name": "n"}], "token": ""}
    assert _mask_payload(body) == {
        "proxy": {"user": "u", "password": "***"},
        "items": [{"apiKey": "***", "name": "n"}],
        "token": "",
    }
