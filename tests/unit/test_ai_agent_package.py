"""Tests for the AI agent *package* surface: parse/validate, pack, import, export."""

from __future__ import annotations

import json
import zipfile
from types import SimpleNamespace

import pytest

from pyfsr import pack_agent
from pyfsr.api.ai import AIApi
from pyfsr.models import AgentPackage

# ------------------------------------------------------------------ fixtures

_INFO = {
    "name": "widget-counter",
    "label": "Widget Counter",
    "agentclass": "WidgetCounterAgent",
    "version": "1.0.0",
    "description": "Counts things.",
    "publisher": "ACME",
    "category": "Custom",
    "icon_small_name": "small.png",
    "icon_large_name": "large.png",
    "tags": ["Insight"],
    "fsrMinCompatibility": "8.0.0",
}

_PROMPT_UUID = "d63013a4-8e06-4d87-beba-ef0a2e6d51f5"
_PROMPT_YAML = f"""\
prompts:
  "{_PROMPT_UUID}":
    name: Count things
    system_instruction: "You count. {{data}}"
    user_instruction: "{{query}}"
    validation_instruction: null
    response_format: null
    description: counting
"""

_MEMORY_YAML = """\
allowed_tools:
  "2e541107-0b55-4623-b297-dfac495a863e": ['query_records']
  "c8ef6eb0-3d0e-4c5b-b98c-6d03a23148d6": []
"""

_AGENT_PY = f"""\
from agents.base_agent import BaseAgent


class WidgetCounterAgent(BaseAgent):
    def act(self, input_data):
        self.prompt = self.get_prompt_by_uuid('{_PROMPT_UUID}')
        return {{"status": "success"}}
"""


def _make_agent_dir(tmp_path, *, info=None, agent_py=_AGENT_PY, with_icons=True):
    root = tmp_path / (info or _INFO)["name"]
    (root / "config").mkdir(parents=True)
    (root / "images").mkdir()
    (root / "info.json").write_text(json.dumps(info or _INFO))
    (root / "prompt.yaml").write_text(_PROMPT_YAML)
    (root / "config" / "memory.yaml").write_text(_MEMORY_YAML)
    (root / "agent.py").write_text(agent_py)
    (root / "__init__.py").write_text("")
    if with_icons:
        (root / "images" / "small.png").write_bytes(b"\x89PNG")
        (root / "images" / "large.png").write_bytes(b"\x89PNG")
    # cruft that packing must exclude
    (root / "__pycache__").mkdir()
    (root / "__pycache__" / "agent.cpython-313.pyc").write_bytes(b"x")
    return root


# ------------------------------------------------------------------ parsing


def test_from_dir_parses_manifest_prompts_and_memory(tmp_path):
    pkg = AgentPackage.from_dir(str(_make_agent_dir(tmp_path)))
    assert pkg.info.name == "widget-counter"
    assert pkg.info.agentclass == "WidgetCounterAgent"
    assert _PROMPT_UUID in pkg.prompts.prompts
    assert pkg.memory.mcp_configuration_uuids() == [
        "2e541107-0b55-4623-b297-dfac495a863e",
        "c8ef6eb0-3d0e-4c5b-b98c-6d03a23148d6",
    ]


def test_missing_info_json_raises(tmp_path):
    (tmp_path / "empty").mkdir()
    with pytest.raises(FileNotFoundError):
        AgentPackage.from_dir(str(tmp_path / "empty"))


def test_missing_required_manifest_fields_fail(tmp_path):
    info = {k: v for k, v in _INFO.items() if k not in ("category", "publisher")}
    with pytest.raises(ValueError, match="required field.*category, publisher"):
        AgentPackage.from_dir(str(_make_agent_dir(tmp_path, info=info)))


def test_bad_agentclass_fails_consistency(tmp_path):
    info = {**_INFO, "agentclass": "NotDefinedAgent"}
    with pytest.raises(ValueError, match="agentclass"):
        AgentPackage.from_dir(str(_make_agent_dir(tmp_path, info=info)))


def test_referenced_prompt_uuid_missing_fails(tmp_path):
    bad = _AGENT_PY.replace(_PROMPT_UUID, "00000000-0000-0000-0000-000000000000")
    with pytest.raises(ValueError, match="prompt uuid"):
        AgentPackage.from_dir(str(_make_agent_dir(tmp_path, agent_py=bad)))


def test_manifest_icon_missing_fails(tmp_path):
    with pytest.raises(ValueError, match="icon"):
        AgentPackage.from_dir(str(_make_agent_dir(tmp_path, with_icons=False)))


# ------------------------------------------------------------------ packing


def test_pack_agent_layout_and_excludes_pyc(tmp_path):
    root = _make_agent_dir(tmp_path)
    out = pack_agent(str(root))
    with zipfile.ZipFile(out) as zf:
        names = zf.namelist()
    assert {n.split("/")[0] for n in names} == {"widget-counter"}
    assert "widget-counter/info.json" in names
    assert not any(n.endswith(".pyc") for n in names)
    assert not any("__pycache__" in n for n in names)


def test_pack_agent_top_folder_is_manifest_name(tmp_path):
    """fsr-ai unpacks to temp/<name>; a versioned source folder must not leak into the zip."""
    root = _make_agent_dir(tmp_path)
    versioned = root.rename(root.with_name("widget-counter_1_0_0"))
    with zipfile.ZipFile(pack_agent(str(versioned))) as zf:
        assert {n.split("/")[0] for n in zf.namelist()} == {"widget-counter"}


def test_pack_agent_validates_before_packing(tmp_path):
    info = {**_INFO, "agentclass": "Nope"}
    with pytest.raises(ValueError):
        pack_agent(str(_make_agent_dir(tmp_path, info=info)))


# ------------------------------------------------------------------ import/export


class FakeResponse:
    def __init__(self, *, payload=None, content=b""):
        self._payload = payload
        self.content = content

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class RecordingClient:
    def __init__(self, response=None):
        self.requests = []
        self._response = response or FakeResponse(payload={"uuid": "a-1", "active": False})

    def request(self, method, endpoint, *, files=None, params=None, headers=None, data=None):
        self.requests.append(
            {
                "method": method,
                "endpoint": endpoint,
                "files": files,
                "params": params,
                "headers": headers,
            }
        )
        return self._response


def test_import_agent_from_source_dir_packs_and_posts_multipart(tmp_path):
    root = _make_agent_dir(tmp_path)
    client = RecordingClient()
    api = AIApi(client)

    result = api.import_agent(str(root), replace=True)

    assert result.model_dump(exclude_unset=True) == {"uuid": "a-1", "active": False}
    (call,) = client.requests
    assert call["method"] == "POST"
    assert call["endpoint"] == "/ai/agent/import"
    assert call["params"] == {"replace": "true"}
    assert "file" in call["files"]
    # the on-the-fly zip is cleaned up (only a source dir remains)
    assert not (root.with_suffix(".zip")).exists()


class _DevSettings:
    def __init__(self, allowed):
        self.allowed = allowed
        self.set_to = []

    def agent_upload_allowed(self):
        return self.allowed

    def allow_agent_upload(self, enabled=True):
        self.set_to.append(enabled)


@pytest.mark.parametrize("allowed", [False, True])
def test_install_agent_allows_imports_activates_and_returns_row(tmp_path, monkeypatch, allowed):
    client = RecordingClient(FakeResponse(payload={"uuid": "a-1", "name": "widget-counter", "version": "1.0.0"}))
    client.system_settings = _DevSettings(allowed)
    api = AIApi(client)
    activated = []
    monkeypatch.setattr(api, "activate_agent", lambda uuids, **kw: activated.append(uuids))
    row = SimpleNamespace(uuid="a-1", name="widget-counter")
    monkeypatch.setattr(api, "list_agents", lambda **kw: [SimpleNamespace(uuid="other"), row])

    assert api.install_agent(str(_make_agent_dir(tmp_path))) is row
    assert client.system_settings.set_to == ([] if allowed else [True])
    assert client.requests[0]["params"] == {"replace": "true"}
    assert activated == [["a-1"]]


def test_install_agent_rejects_a_response_without_uuid(tmp_path):
    client = RecordingClient(FakeResponse(payload={"detail": "nope"}))
    client.system_settings = _DevSettings(True)
    with pytest.raises(ValueError, match="no name/uuid"):
        AIApi(client).install_agent(str(_make_agent_dir(tmp_path)))


def test_import_agent_from_zip_does_not_validate_or_delete(tmp_path):
    root = _make_agent_dir(tmp_path)
    zip_path = tmp_path / "prebuilt.zip"
    pack_agent(str(root), output=str(zip_path))
    client = RecordingClient()
    api = AIApi(client)

    api.import_agent(str(zip_path))

    (call,) = client.requests
    assert call["params"] is None  # replace defaults off
    assert zip_path.exists()  # caller's file is never removed


def test_import_agent_missing_path_raises(tmp_path):
    api = AIApi(RecordingClient())
    with pytest.raises(FileNotFoundError):
        api.import_agent(str(tmp_path / "nope"))


def test_export_agent_writes_bytes_to_dest(tmp_path):
    client = RecordingClient(FakeResponse(content=b"PK\x03\x04zipbytes"))
    api = AIApi(client)
    dest = tmp_path / "exported.zip"

    out = api.export_agent(99, str(dest))

    assert out == str(dest)
    assert dest.read_bytes() == b"PK\x03\x04zipbytes"
    (call,) = client.requests
    assert call["method"] == "POST"
    assert call["endpoint"] == "/api/ai/agent/export/99"


def test_export_agent_resolves_a_uuid_or_name_to_the_numeric_id(tmp_path, monkeypatch):
    # the endpoint looks agents up by numeric id; a uuid fails with a bigint error on 8.0.1
    client = RecordingClient(FakeResponse(content=b"PK"))
    api = AIApi(client)
    agent = SimpleNamespace(id=7, uuid="29268022-e7dd-45d8-b9a2-3ce8bd828fef", name="siem")
    monkeypatch.setattr(api, "list_agents", lambda **kw: [agent])
    api.export_agent(agent.uuid, str(tmp_path / "a.zip"))
    api.export_agent("siem", str(tmp_path / "b.zip"))
    assert [c["endpoint"] for c in client.requests] == ["/api/ai/agent/export/7"] * 2
    with pytest.raises(ValueError, match="no installed agent"):
        api.export_agent("ghost", str(tmp_path / "c.zip"))


def test_export_agent_requires_uuid(tmp_path):
    api = AIApi(RecordingClient())
    with pytest.raises(ValueError):
        api.export_agent("  ", str(tmp_path / "x.zip"))


# ------------------------------------------------------- requirements.txt (8.0.1)


def test_requirements_txt_blocked_lines_fail_validation(tmp_path):
    root = _make_agent_dir(tmp_path)
    (root / "requirements.txt").write_text(
        "# private mirror\n"
        "requests==2.32.0\n"
        "--extra-index-url https://pypi.example.com/simple\n"
        "mylib @ git+https://git.example.com/mylib.git\n"
    )
    with pytest.raises(ValueError) as exc:
        AgentPackage.from_dir(str(root))
    msg = str(exc.value)
    assert "Custom index URL is not allowed" in msg
    assert "Git repository URLs are not allowed" in msg
    assert "requests==2.32.0" not in msg


def test_requirements_txt_plain_pins_pass(tmp_path):
    root = _make_agent_dir(tmp_path)
    (root / "requirements.txt").write_text("requests==2.32.0\npyyaml>=6\n\n# a comment with https://x\n")
    pkg = AgentPackage.from_dir(str(root))
    assert pkg.requirements.startswith("requests")


def test_requirements_problems_matches_server_rules_verbatim():
    from pyfsr.models import requirements_problems

    assert requirements_problems("-i https://mirror/simple") != []
    assert requirements_problems("--TRUSTED-HOST mirror") != []  # case-insensitive, like fsr-ai
    # The server's pattern is --find-link\s+, so pip's real --find-links slips through; mirror that.
    assert requirements_problems("--find-links ./wheels") == []
    assert requirements_problems("numpy==2.0") == []


def test_agent_record_accepts_null_collections():
    """fsr-ai stores a custom agent's omitted manifest keys as NULL."""
    from pyfsr.models import AgentRecord

    rec = AgentRecord.model_validate(
        {"name": "x", "outputformat": None, "additional_information": None, "tags": None, "inputformat": None}
    )
    assert rec.outputformat == {} and rec.inputformat == {}
    assert rec.additional_information == [] and rec.tags == []
