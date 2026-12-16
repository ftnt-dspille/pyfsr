"""Stale agent ids in the box catalog: a recreated agent must compile to its new id.

An agent deleted and recreated under the same name keeps its old ``agentId`` in
the catalog's ``agents`` table when the warm's freshness signals miss it (the
connector-config fingerprint does not move for an agent that carries no
configs, and pyfsr's own section warm skips a section inside its max age). The
compiler resolves ``on_remote: <name>`` straight from that table, so the step
would fly to a dead id and fail "No agent found" at run time.

``authoring._warm_cache`` now reconciles the agents a playbook binds to against
the live box before compiling. These tests reproduce the recreate scenario with
a fake client whose ``/api/3/agents`` returns the new id, and pin the helpers
around it.
"""

from __future__ import annotations

import shutil
import sqlite3
from types import SimpleNamespace

import pytest

from pyfsr import authoring
from pyfsr.models._agents import Agent

requires_compiler = pytest.mark.requires_extra("playbooks")

OLD_ID = "a" * 32
NEW_ID = "b" * 32

#: A connector step bound to an agent by name: the wire ``agent`` must be the
#: agentId of the agent the box actually has.
PLAYBOOK = """\
playbooks:
  - name: stale agent probe
    trigger:
      type: manual
    steps:
      - type: connector
        name: call the node
        connector: http
        operation: get
        params:
          url: "http://example.internal/ping"
          method: GET
        on_remote: Access Node
"""


class _AgentsFake:
    """``client.agents`` stand-in: records calls, returns rows or raises."""

    def __init__(self, rows=None, error=None):
        self.rows = list(rows or [])
        self.error = error
        self.calls = 0

    def list(self, **kw):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return [Agent(**r) for r in self.rows]


def _client(agents) -> SimpleNamespace:
    return SimpleNamespace(base_url="https://box.example.com:443", agents=agents)


def _seeded_catalog(tmp_path, agents: dict[str, str]):
    """A reference catalog that knows a connector and (stale) agent ids."""
    from fsr_playbooks import warmup
    from fsr_playbooks._db import default_db_path

    db = tmp_path / "catalog.db"
    shutil.copy(default_db_path(), db)
    conn = sqlite3.connect(db)
    try:
        warmup.ensure_schema(conn)
        conn.execute(
            "INSERT OR IGNORE INTO connectors(name, version, label, source) VALUES ('http', '1.0.0', 'http', 'fixture')"
        )
        conn.execute("INSERT OR IGNORE INTO operations(connector_name, op_name, title) VALUES ('http', 'get', 'get')")
        warmup.write_agents(conn, agents, None)
        conn.commit()
    finally:
        conn.close()
    return db


def _cached_agents(db):
    conn = sqlite3.connect(db)
    try:
        return {
            n: aid for n, aid, self_row in conn.execute("SELECT name, agent_id, is_self FROM agents WHERE is_self = 0")
        }
    finally:
        conn.close()


def _bound_agent(result) -> str:
    """The wire ``agent`` of the playbook's connector step."""
    assert result.ok, result.errors
    steps = result.fsr_json["data"][0]["workflows"][0]["steps"]
    bound = [st["arguments"]["agent"] for st in steps if "agent" in st.get("arguments", {})]
    assert len(bound) == 1, bound
    return bound[0]


def _offline_warm(monkeypatch, db):
    """Point the pyfsr warm branch at ``db`` without touching a live box."""
    monkeypatch.setattr(authoring, "_library_box_catalog", lambda: None)
    monkeypatch.setattr(authoring, "_default_cache_db", lambda client: db)
    monkeypatch.setattr(authoring, "warm_catalog", lambda *a, **k: {"teams": 1})


class TestReferencedAgentNames:
    def test_finds_on_remote_and_agent_keys(self):
        text = """
        steps:
          - name: a
            on_remote: Access Node
          - name: b
            agent: 'Branch Node'
        """
        assert authoring._referenced_agent_names(text) == ["Access Node", "Branch Node"]

    def test_skips_magic_jinja_and_bare_ids(self):
        text = """
        steps:
          - name: a
            on_remote: pick_from_record
          - name: b
            on_remote: "Pick From Record Ownership"
          - name: c
            agent: "{{ vars.node }}"
          - name: d
            agent: aaaabbbbccccddddeeeeffff00001111
          - name: e
            agentId: not-an-agent-key
          - name: f
            on_remote: ""
        """
        assert authoring._referenced_agent_names(text) == []

    def test_no_agents_no_names(self):
        assert authoring._referenced_agent_names("steps: []") == []
        assert authoring._referenced_agent_names(None) == []


@requires_compiler
class TestRecreatedAgent:
    def test_compile_binds_the_new_id(self, tmp_path, monkeypatch):
        """THE bug: catalog says old id, the box says new id -- the compiled
        step must fly to the new id, and the catalog must be fixed."""
        db = _seeded_catalog(tmp_path, {"Access Node": OLD_ID})
        agents = _AgentsFake([{"uuid": "u-1", "name": "Access Node", "agentId": NEW_ID}])
        _offline_warm(monkeypatch, db)

        result = authoring.compile_playbook_yaml(PLAYBOOK, client=_client(agents))

        assert _bound_agent(result) == NEW_ID
        assert _cached_agents(db) == {"Access Node": NEW_ID}
        assert agents.calls == 1

    def test_the_same_compile_without_the_fix_binds_the_old_id(self, tmp_path, monkeypatch):
        """The control that shows the catalog was the binding source: with the
        reconcile switched off, the stale id flows to the wire untouched."""
        db = _seeded_catalog(tmp_path, {"Access Node": OLD_ID})
        agents = _AgentsFake([{"uuid": "u-1", "name": "Access Node", "agentId": NEW_ID}])
        _offline_warm(monkeypatch, db)
        monkeypatch.setattr(authoring, "_reconcile_referenced_agents", lambda *a, **k: None)

        result = authoring.compile_playbook_yaml(PLAYBOOK, client=_client(agents))

        assert _bound_agent(result) == OLD_ID
        assert _cached_agents(db) == {"Access Node": OLD_ID}

    def test_the_library_box_catalog_path_reconciles_too(self, tmp_path, monkeypatch):
        """fsr_playbooks' leveled catalog is the default compile path on a real
        box; the reconcile must run there as well (that file is
        ~/.cache/fsr_playbooks/boxes/catalog-<hash>.db)."""
        db = _seeded_catalog(tmp_path, {"Access Node": OLD_ID})
        agents = _AgentsFake([{"uuid": "u-1", "name": "Access Node", "agentId": NEW_ID}])
        seen = []

        def box_catalog(client, *, playbook=None, full=False):
            seen.append((playbook is not None, full))
            return db

        monkeypatch.setattr(authoring, "_library_box_catalog", lambda: box_catalog)

        result = authoring.compile_playbook_yaml(PLAYBOOK, client=_client(agents))

        assert _bound_agent(result) == NEW_ID
        assert _cached_agents(db) == {"Access Node": NEW_ID}
        assert seen == [(True, False)]

    def test_a_dead_agent_that_was_not_recreated_is_dropped(self, tmp_path, monkeypatch):
        """The name the playbook binds to vanishes from the box: the stale row
        goes, and the compile reports the unknown agent instead of silently
        aiming at a dead id."""
        db = _seeded_catalog(tmp_path, {"Access Node": OLD_ID})
        agents = _AgentsFake([{"uuid": "u-2", "name": "Other Node", "agentId": NEW_ID}])
        _offline_warm(monkeypatch, db)

        result = authoring.compile_playbook_yaml(PLAYBOOK, client=_client(agents))

        assert _cached_agents(db) == {"Other Node": NEW_ID}
        assert not result.ok
        assert any("Access Node" in e.get("message", "") for e in result.errors)


@requires_compiler
class TestReconcileGuardrails:
    def test_a_fresh_catalog_is_not_rewritten(self, tmp_path, monkeypatch):
        """Live agrees with the cache: no write, one cheap listing call."""
        import fsr_playbooks.warmup as fw

        db = _seeded_catalog(tmp_path, {"Access Node": OLD_ID})
        agents = _AgentsFake([{"uuid": "u-1", "name": "Access Node", "agentId": OLD_ID}])
        _offline_warm(monkeypatch, db)

        def boom(*a, **k):
            raise AssertionError("write_agents must not run for a fresh catalog")

        monkeypatch.setattr(fw, "write_agents", boom)
        result = authoring.compile_playbook_yaml(PLAYBOOK, client=_client(agents))

        assert _bound_agent(result) == OLD_ID
        assert _cached_agents(db) == {"Access Node": OLD_ID}
        assert agents.calls == 1

    def test_a_failed_live_fetch_never_blocks_the_compile(self, tmp_path, monkeypatch):
        """The box is unreachable for the check: compile with the cached ids,
        exactly as before the reconcile existed."""
        db = _seeded_catalog(tmp_path, {"Access Node": OLD_ID})
        agents = _AgentsFake(error=ConnectionError("box unreachable"))
        _offline_warm(monkeypatch, db)

        result = authoring.compile_playbook_yaml(PLAYBOOK, client=_client(agents))

        assert _bound_agent(result) == OLD_ID
        assert _cached_agents(db) == {"Access Node": OLD_ID}

    def test_a_playbook_without_agent_steps_never_calls_the_agents_api(self, tmp_path, monkeypatch):
        db = _seeded_catalog(tmp_path, {"Access Node": OLD_ID})
        agents = _AgentsFake()
        _offline_warm(monkeypatch, db)

        result = authoring.compile_playbook_yaml(
            "playbooks:\n  - name: plain\n    steps:\n      - type: start\n        name: Start\n",
            client=_client(agents),
        )

        assert agents.calls == 0
        assert result.ok, result.errors
