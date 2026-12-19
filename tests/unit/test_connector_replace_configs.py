"""A replace-install with a version bump keeps the connector's configurations (hub and agent-bound).

The fake box below keeps configurations in memory. Its upload path models the worst case the server is documented
to allow: a ``$replace=true`` upload removes the connector's configurations before it validates the bundle. The
install must still leave every configuration in place, under its original ``config_id``.
"""

import io
import json
import os
import tarfile

import pytest

from pyfsr.api import connectors as mod
from pyfsr.api.connectors import ConnectorPackageError, ConnectorsAPI
from pyfsr.models._integration import ConfigurationLocation, ConnectorConfig


def _bundle(tmp_path, version):
    info = {
        "name": "demo",
        "label": "Demo",
        "version": version,
        "configuration": {"fields": []},
        "operations": [{"operation": "ping", "title": "Ping", "description": "Does a thing."}],
    }
    tgz = tmp_path / f"demo-{version}.tgz"
    with tarfile.open(tgz, "w:gz") as tar:
        for member, data in (
            ("demo/info.json", json.dumps(info).encode()),
            ("demo/operations.py", b"x = 1\n"),
        ):
            ti = tarfile.TarInfo(member)
            ti.size = len(data)
            tar.addfile(ti, io.BytesIO(data))
    return tgz


class FakeBox:
    """Holds the installed version and the configurations; records every create call."""

    def __init__(self, version, configs, *, replace_deletes=True):
        self.version = version
        self.configs = [dict(c) for c in configs]
        self.replace_deletes = replace_deletes
        self.created = []
        self.fail_create_for = set()


def _config(config_id, name, *, default=False, agent=None, teams=None, config=None):
    return {
        "config_id": config_id,
        "name": name,
        "default": default,
        "agent": agent,
        "teams": teams or [],
        "config": config or {"marker": name, "password": "enc:9f2c"},
    }


def _wire(api, box, monkeypatch):
    """Point the API's server calls at the fake box."""

    def upload(client, path, **kw):
        # The bundle's version becomes the installed version; a replace removes the configs first (worst case).
        with tarfile.open(path, "r:gz") as tar:
            info = json.loads(tar.extractfile("demo/info.json").read())
        if kw["replace"] and box.replace_deletes:
            box.configs = []
        box.version = info["version"]
        return {"name": "demo", "version": info["version"]}

    monkeypatch.setattr(mod, "upload_solutionpack", upload)
    api.resolve_version = lambda name: box.version
    api.clear_cache = lambda: None

    def locations(name):
        out = []
        for c in box.configs:
            out.append(
                ConfigurationLocation(
                    name=c["name"],
                    config_id=c["config_id"],
                    default=c["default"],
                    agent=c["agent"] or "",
                )
            )
        return out

    def list_configurations(*, page=1, page_size=100, **kw):
        if page > 1:
            return []
        return [
            ConnectorConfig.model_validate(
                {
                    "id": 500 + i,
                    "config_id": c["config_id"],
                    "name": c["name"],
                    "default": c["default"],
                    "connector": 1,
                    "agent": c["agent"],
                    "teams": c["teams"],
                    "config": c["config"],
                    "status": 1,
                }
            )
            for i, c in enumerate(box.configs)
        ]

    def create_configuration(connector, config, *, name, version, default, config_id, agent, teams, **kw):
        box.created.append({"config_id": config_id, "version": version, "agent": agent, "default": default})
        if config_id in box.fail_create_for:
            raise ConnectorPackageError("refused by the box")
        box.configs.append(
            {
                "config_id": config_id,
                "name": name,
                "default": default,
                "agent": agent,
                "teams": teams or [],
                "config": config,
            }
        )

    api.configurations_by_location = locations
    api.list_configurations = list_configurations
    api.create_configuration = create_configuration


@pytest.fixture
def api():
    a = ConnectorsAPI.__new__(ConnectorsAPI)
    a.client = None
    return a


CONFIGS = [
    _config("25fa896f-0000-4000-8000-000000000001", "probe-default", default=True, teams=["team-uuid-1"]),
    _config("b4a6b3c8-0000-4000-8000-000000000002", "probe-second", config={"marker": "b", "password": "enc:77aa"}),
]
AGENT_CONFIG = _config(
    "33d7169a-0000-4000-8000-000000000003",
    "probe-agent",
    agent="0123456789abcdef0123456789abcdef",
    config={"marker": "agent-gamma", "password": "enc:77aa"},
)


def test_replace_refuses_a_connector_with_agent_configurations(api, tmp_path, monkeypatch):
    """A replace recreates the connector record, and an agent-bound configuration keeps pointing at the removed one
    (every action then fails with "Operation matching query does not exist"), so nothing is changed."""
    box = FakeBox("1.0.0", CONFIGS + [AGENT_CONFIG], replace_deletes=True)
    _wire(api, box, monkeypatch)
    with pytest.raises(ConnectorPackageError, match="agent.*0123456789abcdef0123456789abcdef"):
        api.install_from_file(str(_bundle(tmp_path, "1.0.0")), replace=True)
    assert box.version == "1.0.0" and box.created == []


def test_replace_bump_restores_every_configuration_under_its_config_id(api, tmp_path, monkeypatch):
    box = FakeBox("1.0.0", CONFIGS, replace_deletes=True)
    _wire(api, box, monkeypatch)
    out = api.install_from_file(str(_bundle(tmp_path, "1.0.0")), replace=True)
    assert out["bumped"] == "1.0.1"
    assert box.version == "1.0.1"
    # Every configuration is back, with its original id, name, default flag, agent, teams and field map.
    by_id = {c["config_id"]: c for c in box.configs}
    assert set(by_id) == {c["config_id"] for c in CONFIGS}
    for original in CONFIGS:
        restored = by_id[original["config_id"]]
        assert restored["name"] == original["name"]
        assert restored["default"] == original["default"]
        assert restored["agent"] == original["agent"]
        assert restored["teams"] == original["teams"]
        assert restored["config"] == original["config"]  # secrets go back as the box returned them (encrypted)
    # Each one was re-created against the new version.
    assert {c["config_id"] for c in box.created} == {c["config_id"] for c in CONFIGS}
    assert {c["version"] for c in box.created} == {"1.0.1"}


def test_replace_bump_that_keeps_the_configurations_creates_nothing(api, tmp_path, monkeypatch):
    box = FakeBox("1.0.0", CONFIGS, replace_deletes=False)
    _wire(api, box, monkeypatch)
    api.install_from_file(str(_bundle(tmp_path, "1.0.0")), replace=True)
    assert box.created == []
    assert {c["config_id"] for c in box.configs} == {c["config_id"] for c in CONFIGS}


def test_first_install_takes_no_snapshot(api, tmp_path, monkeypatch):
    box = FakeBox(None, [], replace_deletes=True)
    _wire(api, box, monkeypatch)
    calls = []
    api.configurations_by_location = lambda name: calls.append(name) or []
    api.install_from_file(str(_bundle(tmp_path, "1.0.0")), replace=True)
    assert calls == []
    assert box.version == "1.0.0"


def test_a_failed_restore_names_the_config_and_keeps_a_backup(api, tmp_path, monkeypatch):
    box = FakeBox("1.0.0", CONFIGS, replace_deletes=True)
    box.fail_create_for = {CONFIGS[1]["config_id"]}
    _wire(api, box, monkeypatch)
    with pytest.raises(ConnectorPackageError) as err:
        api.install_from_file(str(_bundle(tmp_path, "1.0.0")), replace=True)
    message = str(err.value)
    assert "probe-second" in message and "could not be restored" in message
    backup = message.rsplit("Backup: ", 1)[1].strip()
    try:
        saved = json.loads(open(backup, encoding="utf-8").read())
        assert {c["config_id"] for c in saved} == {c["config_id"] for c in CONFIGS}
        assert os.stat(backup).st_mode & 0o077 == 0  # private: the backup carries encrypted secrets
    finally:
        os.remove(backup)


def test_same_version_replace_with_allow_is_not_refused(api, tmp_path, monkeypatch):
    """Refreshing the playbooks at the installed version leaves agents working (proven live), so only a replace
    that CHANGES the version is refused."""
    box = FakeBox("1.0.0", CONFIGS + [AGENT_CONFIG], replace_deletes=True)
    _wire(api, box, monkeypatch)
    out = api.install_from_file(str(_bundle(tmp_path, "1.0.0")), replace=True, on_existing_version="allow")
    assert box.version == "1.0.0" and not out.get("bumped")
    assert {c["config_id"] for c in box.created} == {c["config_id"] for c in CONFIGS + [AGENT_CONFIG]}


def test_replace_to_a_different_version_is_refused_even_with_allow(api, tmp_path, monkeypatch):
    box = FakeBox("1.0.0", [AGENT_CONFIG], replace_deletes=True)
    _wire(api, box, monkeypatch)
    with pytest.raises(ConnectorPackageError, match=r"connectors\.upgrade"):
        api.install_from_file(str(_bundle(tmp_path, "1.0.1")), replace=True, on_existing_version="allow")
    assert box.version == "1.0.0" and box.created == []
