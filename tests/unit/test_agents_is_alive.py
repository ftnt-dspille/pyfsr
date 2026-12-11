from pyfsr.api.agents import AgentsAPI

AID = "a" * 32


class _Box:
    """Agent list whose healthCheckLastSync moves only if the agent answers."""

    def __init__(self, answers: bool):
        self.answers, self.sync, self.heartbeats = answers, 1000, 0

    def get(self, path, params=None):
        if path.startswith("/api/integration/agent-heartbeat/"):
            self.heartbeats += 1
            if self.answers:
                self.sync += 1
            return {"id": 1, "action": "health-check", "remote_status": {"status": "in-progress"}}
        return {
            "hydra:member": [
                {
                    "name": "edge-1",
                    "uuid": "u-1",
                    "agentId": AID,
                    "healthCheckLastSync": self.sync,
                    "configurationHealth": {"itemValue": "Remote Node Connected"},
                }
            ]
        }


def test_live_agent_answers():
    box = _Box(answers=True)
    assert AgentsAPI(box).is_alive("edge-1", timeout=1, interval=0.01) is True
    assert box.heartbeats == 1


def test_dead_agent_with_online_badge_is_not_alive():
    assert AgentsAPI(_Box(answers=False)).is_alive("edge-1", timeout=0.05, interval=0.01) is False
