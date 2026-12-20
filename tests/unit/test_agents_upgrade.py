import pytest

from pyfsr.api.agents import _HEALTHY_PICKLIST, _INSTALLER_PICKLISTS, AgentsAPI
from pyfsr.exceptions import FortiSOARException

AID = "b" * 32


class _Box:
    """Agent list whose version moves to 8.0.1 once the upgrade POST arrived."""

    def __init__(self, installer="bash", health=_HEALTHY_PICKLIST, upgrades=True):
        self.installer, self.health, self.upgrades = installer, health, upgrades
        self.posts, self.version, self.sync = [], "7.6.6", 1

    def post(self, path, data=None, **kw):
        self.posts.append((path, data))
        if self.upgrades:
            self.version = "8.0.1"
        return {"message": "Agent upgrade initiated"}

    def get(self, path, params=None):
        if path.startswith("/api/integration/agent-heartbeat/"):
            self.sync += 1
            return {"id": 1, "action": "health-check"}
        return {
            "hydra:member": [
                {
                    "name": "edge-1",
                    "uuid": "u-1",
                    "agentId": AID,
                    "version": self.version,
                    "healthCheckLastSync": self.sync,
                    "installerType": _INSTALLER_PICKLISTS[self.installer],
                    "configurationHealth": self.health,
                }
            ]
        }


def test_upgrade_posts_what_the_ui_posts_and_waits_for_the_new_version():
    box = _Box()
    agent = AgentsAPI(box).upgrade("edge-1", interval=0.01, timeout=5)
    assert box.posts == [
        ("/api/integration/agent-installer/?format=json", {"agent": AID, "remote_upgrade": True, "config_only": False})
    ]
    assert agent.version == "8.0.1"


def test_upgrade_refuses_a_docker_node_without_posting():
    box = _Box(installer="docker")
    with pytest.raises(FortiSOARException, match="1381383"):
        AgentsAPI(box).upgrade("edge-1")
    assert box.posts == []


def test_upgrade_refuses_a_node_that_is_not_connected():
    box = _Box(health="/api/3/picklists/00000000-0000-0000-0000-000000000000")
    with pytest.raises(FortiSOARException, match="not Remote Node Connected"):
        AgentsAPI(box).upgrade("edge-1")
    assert box.posts == []


def test_upgrade_raises_when_the_version_never_changes():
    with pytest.raises(FortiSOARException, match="still reports version 7.6.6"):
        AgentsAPI(_Box(upgrades=False)).upgrade("edge-1", interval=0.01, timeout=0.05)
