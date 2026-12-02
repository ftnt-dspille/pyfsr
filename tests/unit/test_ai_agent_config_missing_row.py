"""An agent with no config row: fsr-ai 500s on its config GET (live on 8.0.1)."""

from types import SimpleNamespace

import pytest

from pyfsr.api.ai import AIApi
from pyfsr.exceptions import APIError

DEFAULT = {"name": "Default", "config": {"config_type": "default", "mcp_server": ["soc"], "llm_provider": "llm-1"}}


class FakeClient:
    def __init__(self, responses):
        self.responses, self.posts = responses, []

    def get(self, endpoint, params=None, **kw):
        value = self.responses.get(endpoint, {})
        if isinstance(value, Exception):
            raise value
        return value

    def post(self, endpoint, data=None, **kw):
        self.posts.append((endpoint, data))
        return data


def _err(code):
    return APIError("Internal server error", SimpleNamespace(status_code=code))


def _client(config_error):
    return FakeClient(
        {
            "/api/ai/agent/config/endpoint-telemetry/1.0.0": config_error,
            "/api/ai/agent/endpoint-telemetry/1.0.0": {"name": "endpoint-telemetry", "version": "1.0.0"},
            "/api/ai/agent/config/default": DEFAULT,
        }
    )


def test_missing_config_row_reads_as_the_default_config():
    dto = AIApi(_client(_err(500))).get_agent_config("endpoint-telemetry", "1.0.0")
    assert (dto.agent_name, dto.default, dto.config_id) == ("endpoint-telemetry", True, None)
    assert dto.config.config_type == "default" and dto.config.mcp_server == ["soc"]


def test_allow_creates_the_row_from_the_default():
    c = _client(_err(500))
    AIApi(c).allow_mcp_server_for_agent("endpoint-telemetry", "1.0.0", "eval-edr")
    endpoint, body = c.posts[-1]
    assert endpoint == "/api/ai/agent/config"
    assert len(body["config_id"]) == 36  # minted: the column is NOT NULL (live on 8.0.1)
    assert body["name"] == body["config"]["name"] == "Custom Configuration"
    assert body["config"]["mcp_server"] == ["soc", "eval-edr"]
    assert body["config"]["config_type"] == "custom"


def test_bare_update_creates_the_row_from_the_default():
    """The documented call shape -- bare inner dict, no name/config_id kwargs.

    The appliance rejects the row-less POST with a NotNullViolation on
    config_id (live on 8.0.0); the method now forks the default config and
    merges the caller's keys over it, like allow_mcp_server_for_agent does.
    """
    c = _client(_err(500))
    AIApi(c).update_agent_config("endpoint-telemetry", "1.0.0", {"llm_provider": "llm-9"})
    endpoint, body = c.posts[-1]
    assert endpoint == "/api/ai/agent/config"
    assert len(body["config_id"]) == 36  # minted: the column is NOT NULL
    assert body["name"] == "Custom Configuration"
    assert body["config"]["llm_provider"] == "llm-9"  # the caller's key wins
    assert body["config"]["mcp_server"] == ["soc"]  # the seeded default survives
    assert body["config"]["config_type"] == "custom"


def test_bare_update_reuses_an_existing_rows_ids():
    existing = {
        "agent_name": "endpoint-telemetry",
        "agent_version": "1.0.0",
        "name": "cfg-77",
        "default": False,
        "config": {"config_type": "custom", "mcp_server": ["soc"], "llm_provider": "llm-1"},
        "config_id": "11111111-2222-4333-8444-555555555555",
    }
    c = FakeClient({"/api/ai/agent/config/endpoint-telemetry/1.0.0": existing})
    AIApi(c).update_agent_config("endpoint-telemetry", "1.0.0", {"llm_provider": "llm-9"})
    endpoint, body = c.posts[-1]
    assert endpoint == "/api/ai/agent/config"
    assert body["config_id"] == "11111111-2222-4333-8444-555555555555"  # updates in place
    assert body["name"] == "cfg-77"
    assert body["config"] == {"llm_provider": "llm-9"}  # bare dict replaces the inner config


def test_other_errors_still_raise():
    with pytest.raises(APIError):
        AIApi(_client(_err(403))).get_agent_config("endpoint-telemetry", "1.0.0")
