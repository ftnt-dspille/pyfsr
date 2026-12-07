import pytest

from pyfsr.api.agents import resolve_connector_version
from pyfsr.api.connectors import _require_numeric_version


class _Catalog:
    def __init__(self, rows):
        self.rows, self.calls = rows, 0

    def get(self, path, params=None):
        self.calls += 1
        return {"data": [r for r in self.rows if r["name"] == (params or {}).get("name")]}


ROWS = [
    {"name": "x", "version": "latest"},  # placeholder row left by a failed agent install
    {"name": "x", "version": "3.7.2"},
    {"name": "x", "version": "3.10.0"},
    {"name": "y", "version": "9.9.9"},
]


@pytest.mark.parametrize("v", [None, "", "latest"])
def test_latest_resolves_to_highest_numeric_catalog_version(v):
    assert resolve_connector_version(_Catalog(ROWS), "x", v) == "3.10.0"


def test_listed_numeric_version_passes():
    assert resolve_connector_version(_Catalog(ROWS), "x", "3.7.2") == "3.7.2"


def test_unlisted_numeric_version_is_refused():
    with pytest.raises(ValueError, match="not installed on this appliance; installed: 3.7.2, 3.10.0"):
        resolve_connector_version(_Catalog(ROWS), "x", "1.2.3")


def test_unknown_name_is_refused():
    # The FortiSOC placeholders used names like "code_snippet" (real: "code-snippet").
    with pytest.raises(ValueError, match="not installed on this appliance"):
        resolve_connector_version(_Catalog(ROWS), "code_snippet", "latest")


def test_other_strings_are_refused_without_a_request():
    c = _Catalog(ROWS)
    with pytest.raises(ValueError, match="numeric"):
        resolve_connector_version(c, "x", "newest")
    assert c.calls == 0


def test_only_placeholders_in_catalog_is_an_error():
    with pytest.raises(ValueError, match="not installed on this appliance"):
        resolve_connector_version(_Catalog([{"name": "x", "version": "latest"}]), "x")


class _Recorder:
    """Fails the test if anything is sent."""

    def __init__(self):
        self.client = self

    def post(self, *a, **k):
        raise AssertionError("request sent")

    put = request = post


@pytest.mark.parametrize("v", ["latest", "", None, "3.7", "3.x.1"])
def test_appliance_install_refuses_non_numeric(v):
    if v == "3.7":
        _require_numeric_version(v, "install")  # two-part numeric is still numeric
        return
    with pytest.raises(ValueError, match="numeric"):
        _require_numeric_version(v, "install")


def test_agent_install_with_bad_name_sends_nothing():
    from pyfsr.api import agents as ag

    class Client(_Catalog):
        def post(self, *a, **k):
            raise AssertionError("install request sent")

    c = Client(ROWS)
    api = ag.AgentsAPI.__new__(ag.AgentsAPI)
    api.client = c
    orig = ag.resolve_agent_id
    ag.resolve_agent_id = lambda client, ref: "a" * 32
    try:
        with pytest.raises(ValueError):
            api.install_connector("edge", name="fortigate", version="latest")
    finally:
        ag.resolve_agent_id = orig
    assert c.calls == 1  # only the catalog lookup; the install POST would have raised


def test_agent_uninstall_still_allows_placeholder_versions():
    from pyfsr.api import agents as ag

    sent = {}

    class Resp:
        def json(self):
            return {"ok": True}

    class Client:
        def request(self, method, path, data=None):
            sent.update(data)
            return Resp()

    api = ag.AgentsAPI.__new__(ag.AgentsAPI)
    api.client = Client()
    orig = ag.resolve_agent_id
    ag.resolve_agent_id = lambda client, ref: "a" * 32
    try:
        assert api.uninstall_connector("edge", name="whois-rdap", version="latest") == {"ok": True}
        with pytest.raises(ValueError):
            api.uninstall_connector("edge", name="whois-rdap", version="")
    finally:
        ag.resolve_agent_id = orig
    assert sent["version"] == "latest"


def test_old_name_is_the_installed_resolver():
    from pyfsr.api.agents import resolve_installed_connector_version

    assert resolve_connector_version is resolve_installed_connector_version
