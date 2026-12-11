"""Execution-agent lifecycle + installer (``/api/3/agents`` and ``/api/integration``).

FortiSOAR *agents* are the remote/tenant execution nodes that proxy connector actions. This
wraps the agent **lifecycle** (list/get/create/delete), the **agent-installer** bundle
download, and **pushing a connector onto a specific agent**. The ``agentId`` of an active
agent is what feeds agent-scoped connector lookups
(``/api/integration/connector_details/?agent=<id>&active=true``). Accessed as
``client.agents``; the sibling **router** records an agent needs at create time are
``client.routers`` (see :class:`~pyfsr.api.routers.RoutersAPI`).

Creating a working agent is a two-step dance, mirroring the product:

1. ``create()`` registers the agent record (returns its ``uuid``/``agentId``).
2. ``installer()`` downloads the per-agent install bundle (a binary ``.bin``) that you then
   run on the agent host. Connectors can be baked into that bundle, or pushed later with
   ``install_connector()``.

**Teams.** An agent record is owned by team(s) (``owners``), by default the creator's. The
appliance's message router configures a new agent as its own user, one second after it is
created, and can only read records owned by the **SOC Team**. A record whose owners lack it
sticks at ``Configuration In Progress`` (the router logs ``404 .../api/3/agents/<uuid>``);
this is how an API key on another team fails while a username/password works. The owners are
read at creation, so adding the team later does **not** unstick it: delete and recreate.
:meth:`AgentsAPI.create` therefore checks the owners it gets back and, when the SOC Team is
missing, recreates the record with it added (``ensure_team``); pass ``teams=[...]`` to set the
owners yourself. Keep the creator on a team in ``owners`` too, or it cannot read what it made.

Example:
    >>> client = demo_client()
    >>> router = "/api/3/routers/3a2b1c0d-9e8f-4a7b-6c5d-4e3f2a1b0c9d"
    >>> agent = client.agents.create("edge-1", router=router, installer_type="docker")
    >>> agent.agentId
    'edge-1'
    >>> client.agents.install_connector(agent.agentId, name="cyops_utilities", version="3.7.1")  # doctest: +SKIP
    {'result': 'Success'}
    >>> client.agents.delete(agent.uuid)
"""

from __future__ import annotations

import logging
from typing import Any

from ..models._agents import Agent, AgentConnectorStatus, AgentHeartbeat, Router
from ..pagination import extract_members
from .api_keys import DEFAULT_TEAM
from .base import BaseAPI

_logger = logging.getLogger(__name__)

_BASE = "/api/3/agents"
_AGENT_INSTALLER = "/api/integration/agent-installer/?format=json"
_INSTALL_CONNECTOR = "/api/integration/install-connector/?format=json"

# ``installerType`` is a system picklist; these are the stable fixture IRIs the in-product
# editor and the lab provisioner both rely on. Pass one of these keys ("bash"/"docker") to
# :meth:`AgentsAPI.create`, or a full ``/api/3/picklists/<uuid>`` IRI to override.
_INSTALLER_PICKLISTS = {
    "bash": "/api/3/picklists/a8181039-30a0-4807-b470-50de69d37561",
    "docker": "/api/3/picklists/d9f874be-3068-4282-9aed-100eba51e61b",
}

_ALL_LIMIT = 2147483647


class AgentsAPI(BaseAPI):
    """List, create, delete execution agents; download installers; push connectors."""

    def list(self, *, active_only: bool = False, limit: int = _ALL_LIMIT) -> list[Agent]:
        """Return agent records (the ``hydra:member`` array).

        ``active_only=True`` filters to agents whose ``active`` flag is truthy. Each record
        carries at least ``uuid``, ``agentId``, and ``active``.

        Example:
            >>> client = demo_client()
            >>> agents = client.agents.list()
            >>> agents[0].agentId
            'edge-1'
        """
        members = extract_members(self.client.get(_BASE, params={"$limit": limit}))
        agents = [Agent.model_validate(a) for a in members if isinstance(a, dict)]
        if active_only:
            agents = [a for a in agents if a.active]
        return agents

    def resolve(self, ref: str) -> str:
        """The ``agentId`` for an agent's name, ``agentId`` or ``uuid``.

        See :func:`resolve_agent_id`. Example:
            >>> client = demo_client()
            >>> client.agents.resolve("edge-1")
            'edge-1'
        """
        return resolve_agent_id(self.client, ref)

    def get(self, uuid: str) -> Agent:
        """Fetch a single agent record by ``uuid`` (``GET /api/3/agents/{uuid}``).

        Example:
            >>> client = demo_client()
            >>> client.agents.get("6f5e4d3c-2b1a-4c9d-8e7f-1a2b3c4d5e6f").name
            'edge-1'
        """
        uuid = _require_uuid(uuid, "get")
        resp = self.client.get(f"{_BASE}/{uuid}")
        return Agent.model_validate(resp if isinstance(resp, dict) else {"uuid": uuid})

    def create(
        self,
        name: str,
        *,
        router: str | dict[str, Any] | Router,
        installer_type: str = "docker",
        description: str = "",
        teams: list[str] | None = None,
        ensure_team: str | None = DEFAULT_TEAM,
    ) -> Agent:
        """Register a new agent (``POST /api/3/agents``); returns the created record.

        ``router`` is the secure-message-exchange router the agent connects through - pass a
        router record (from :meth:`~pyfsr.api.routers.RoutersAPI.first`/``list``), its ``@id``
        IRI, or its bare uuid. ``installer_type`` is ``"docker"`` (default) or ``"bash"``, or a
        full picklist IRI. Creating the record does **not** install anything; follow with
        :meth:`installer`.

        ``teams`` sets the record's ``owners`` (team names or IRIs). Left as ``None`` the
        server uses the creator's teams, and ``ensure_team`` (default ``"SOC Team"``, the team
        the appliance's message router can read) is then enforced: if the owners that come back
        lack it, the record is deleted and recreated with it added, keeping the creator's own
        teams so the creator can still read it. Without that team the record sticks at
        ``Configuration In Progress`` and the router logs a 404 for it (typical for an API key
        on another team; a username/password client is usually on the SOC Team). Adding the
        team afterwards does not help: the router acts on the create. Pass
        ``ensure_team=None`` to opt out; an explicit ``teams`` is used as given.

        Example:
            >>> client = demo_client()
            >>> router = "/api/3/routers/3a2b1c0d-9e8f-4a7b-6c5d-4e3f2a1b0c9d"
            >>> client.agents.create("edge-1", router=router).agentId
            'edge-1'
        """
        if not isinstance(name, str) or not name.strip():
            raise ValueError("create() requires a non-empty agent name")
        body = {
            "name": name,
            "router": _as_router_iri(router),
            "installerType": _INSTALLER_PICKLISTS.get(installer_type, installer_type),
            "description": description,
        }
        if teams is not None:
            body["owners"] = self.client.teams._resolve_teams(list(teams))
        resp = self.client.post(_BASE, data=body)
        agent = Agent.model_validate(resp if isinstance(resp, dict) else {})
        if teams is not None or not ensure_team:
            return agent
        owners = [o if isinstance(o, str) else o.get("@id", "") for o in agent.owners or []]
        if not owners:
            return agent  # the server did not say who owns it; nothing to compare
        try:
            wanted = self.client.teams._resolve_teams([ensure_team])[0]
        except Exception:
            _logger.warning(
                "agents.create: team %r does not exist here; the message router will not be able to configure agent %r",
                ensure_team,
                name,
            )
            return agent
        if wanted in owners:
            return agent
        _logger.warning(
            "agents.create: %r was created owned by %s, without %r; recreating it with "
            "that team added (the router configures an agent only if it can read it)",
            name,
            owners,
            ensure_team,
        )
        self.delete(agent.uuid)
        resp = self.client.post(_BASE, data={**body, "owners": [*owners, wanted]})
        return Agent.model_validate(resp if isinstance(resp, dict) else {})

    def get_or_create(
        self,
        name: str,
        *,
        router: str | dict[str, Any] | Router,
        installer_type: str = "docker",
        description: str = "",
    ) -> tuple[Agent, bool]:
        """Idempotently ensure agent ``name`` exists; return ``(agent, created)``.

        If an agent with that ``name`` already exists, it is returned unchanged
        (its router/installer_type/description are **not** modified - only
        presence is ensured). Returns ``created=True`` only when the agent was
        newly created. ``router`` is required for the create path but ignored
        when the agent already exists.

        Example:
            >>> client = demo_client()
            >>> router = "/api/3/routers/3a2b1c0d-9e8f-4a7b-6c5d-4e3f2a1b0c9d"
            >>> agent, created = client.agents.get_or_create("edge-1", router=router)
            >>> created
            False
        """
        for agent in self.list():
            if agent.name == name:
                return agent, False
        return self.create(name, router=router, installer_type=installer_type, description=description), True

    def delete(self, uuid: str) -> None:
        """Delete an agent record (``DELETE /api/3/agents/{uuid}``). Sends no body.

        Example:
            >>> client = demo_client()
            >>> client.agents.delete("6f5e4d3c-2b1a-4c9d-8e7f-1a2b3c4d5e6f")
        """
        uuid = _require_uuid(uuid, "delete")
        self.client.delete(f"{_BASE}/{uuid}")

    def installer(
        self,
        agent_id: str,
        *,
        connectors: list[Any] | None = None,
        include_last_known_configurations: bool = False,
    ) -> bytes:
        """Download the per-agent install bundle (a binary ``.bin``) as ``bytes``.

        ``POST /api/integration/agent-installer/?format=json``. ``agent_id`` is the agent's
        ``agentId`` (not its record uuid). ``connectors`` is an optional list of connectors to
        bake into the bundle; ``include_last_known_configurations`` ships the agent's last
        known connector configs. Returns the raw bytes - write them to a ``.bin`` and run it
        on the agent host.

        Example:
            >>> client = demo_client()
            >>> blob = client.agents.installer("edge-1")
            >>> isinstance(blob, bytes)
            True
        """
        if not isinstance(agent_id, str) or not agent_id.strip():
            raise ValueError("installer() requires a non-empty agent_id")
        body = {
            "agent": agent_id,
            "connectors": list(connectors or []),
            "include_last_known_configurations": bool(include_last_known_configurations),
        }
        resp = self.client.request("POST", _AGENT_INSTALLER, data=body)
        return resp.content

    def install_connector(
        self,
        agent_id: str,
        *,
        name: str,
        version: str | None = None,
        label: str | None = None,
        category: list[str] | None = None,
        description: str = "",
        publisher: str = "Fortinet",
        rpm_full_name: str = "",
    ) -> dict[str, Any]:
        """Register/activate a connector on a specific agent.

        ``POST /api/integration/install-connector/?format=json`` - the call the FSoC *Agents →
        Connectors* view makes so the connector shows as installed on ``agent_id``. ``agent_id``
        accepts the agent's name, hex ``agentId`` or record uuid (resolved via
        :func:`resolve_agent_id`; the raw endpoint only knows the hex id). ``name``
        and ``version`` **must be installed on the appliance itself** (see
        ``GET /api/integration/connectors/?name=<name>&format=json``); a version the catalog
        doesn't know returns a bare 500. Poll :meth:`connector_install_status` for progress.

        ``version`` omitted or ``"latest"`` resolves to the highest version installed
        on the appliance (:func:`resolve_installed_connector_version`): an agent can
        only get connectors installed there, at that version. Any other non-numeric version
        raises ``ValueError``: the server stores it as given, and a row with version
        ``latest`` is left ``install-in-progress`` even though the call 500s; every
        later import of that connector on the appliance then fails with
        ``invalid literal for int() with base 10: 'latest'``.

        The 8.0.0 response is a queue acknowledgement --
        ``{"remote_status": {"status": "awaiting"}, "message": "Installing connector
        <name> version <ver>"}`` -- and the queue row is an **upsert** keyed on
        (connector, version, agent), so re-posting the same triple does not
        accumulate rows (live-verified on 8.0.0-6034).

        Example:
            >>> client = demo_client()
            >>> client.agents.install_connector("edge-1", name="cyops_utilities", version="3.7.1")  # doctest: +SKIP
            {'result': 'Success'}
        """
        if not isinstance(agent_id, str) or not agent_id.strip():
            raise ValueError("install_connector() requires a non-empty agent_id")
        # The endpoint wants the integration-side hex agentId. Accept a name,
        # agentId or /api/3 uuid here (a bare record uuid 400s with
        # "Object with agent_id=<uuid> does not exist." otherwise).
        agent_id = resolve_agent_id(self.client, agent_id)
        version = resolve_installed_connector_version(self.client, name, version)
        body = {
            "name": name,
            "label": label or name,
            "version": version,
            "rpm_full_name": rpm_full_name,
            "category": list(category or []),
            "description": description,
            "publisher": publisher,
            "agent": [agent_id],
        }
        return self.client.post(_INSTALL_CONNECTOR, data=body)

    def upgrade_connector(
        self,
        agent_id: str,
        *,
        name: str,
        version: str | None = None,
        rpm_full_name: str | None = None,
    ) -> dict[str, Any]:
        """Upgrade an installed connector on a remote agent to ``version``.

        ``PUT /api/integration/install-connector/``. On 8.0.0 the route rejects a
        body without an rpm name -- 400 ``Invalid Input :: No connector rpm name
        or rpm_full_name was provided`` (live-verified on 8.0.0-6034) -- so
        ``rpm_full_name`` defaults to ``{name}-{version}.rpm``; pass the exact
        bundle name when you know it. The appliance proxies the upgrade to
        ``agent_id`` over SME, so this only completes against a **connected**
        agent: an agent that is merely a record (health "Awaiting Remote Node
        Connection") answers a bare 500. Poll :meth:`connector_install_status`
        for progress. To go the other way (downgrade/reinstall) pass the target
        ``version`` explicitly.

        Example:
            >>> client = demo_client()
            >>> client.agents.upgrade_connector("edge-1", name="cyops_utilities", version="3.8.0")  # doctest: +SKIP
            {'result': 'Success'}
        """
        if not isinstance(agent_id, str) or not agent_id.strip():
            raise ValueError("upgrade_connector() requires a non-empty agent_id")
        agent_id = resolve_agent_id(self.client, agent_id)
        version = resolve_installed_connector_version(self.client, name, version)
        body = {
            "name": name,
            "version": version,
            "agent_id": agent_id,
            "rpm_full_name": rpm_full_name if rpm_full_name is not None else f"{name}-{version}.rpm",
        }
        return self.client.put(_INSTALL_CONNECTOR, data=body)

    def uninstall_connector(
        self,
        agent_id: str,
        *,
        name: str,
        version: str,
        rpm_full_name: str | None = None,
    ) -> dict[str, Any]:
        """Uninstall a connector from a remote agent.

        ``DELETE /api/integration/install-connector/`` with ``{name, version,
        agent_id, rpm_full_name}``. On 8.0.0 the route rejects a body without an
        rpm name -- 400 ``Invalid Input :: No connector rpm name was provided``
        (live-verified on 8.0.0-6034) -- so ``rpm_full_name`` defaults to
        ``{name}-{version}.rpm``. Like :meth:`upgrade_connector`, this is
        proxied over SME and only completes against a **connected** agent.
        Distinct from the appliance-level
        :meth:`~pyfsr.api.connectors.ConnectorsAPI.uninstall`, which removes a
        connector from the appliance's self-agent by integer id.

        Example:
            >>> client = demo_client()
            >>> client.agents.uninstall_connector("edge-1", name="cyops_utilities", version="3.7.1")
            {'result': 'Success'}
        """
        if not isinstance(agent_id, str) or not agent_id.strip():
            raise ValueError("uninstall_connector() requires a non-empty agent_id")
        # Deliberately not catalog-checked: removing a placeholder row such as
        # version "latest" is exactly what this is for.
        if not isinstance(version, str) or not version.strip() or not name:
            raise ValueError("uninstall_connector() requires name and a non-empty version")
        agent_id = resolve_agent_id(self.client, agent_id)
        body = {
            "name": name,
            "version": version,
            "agent_id": agent_id,
            "rpm_full_name": rpm_full_name if rpm_full_name is not None else f"{name}-{version}.rpm",
        }
        resp = self.client.request("DELETE", _INSTALL_CONNECTOR, data=body)
        try:
            return resp.json()
        except ValueError:
            return {}

    def heartbeat(self, agent_id: str) -> AgentHeartbeat:
        """Probe a remote agent's liveness over the secure-message bus.

        ``GET /api/integration/agent-heartbeat/{agent}/`` - round-trips a
        heartbeat to the named agent and returns its response. ``agent_id`` is
        the agent record's ``agentId`` (the 32-hex bus identity) -- **not** the
        record uuid, which answers 500 (live-verified on 8.0.0-6034).

        This reflects the *current* SME-bus state, independent of the agent
        record's asynchronously updated ``configurationHealth.itemValue``
        field. The 200 body is the queued health-check **request row**, not an
        immediate pong -- ``remote_status`` starts at ``in-progress`` and even
        an unreachable agent records a row::

            {"id": 89, "result": {}, "action": "health-check",
             "remote_status": {"status": "in-progress"}, "request_payload": {},
             "created": "...", "modified": "...", "log_records": null,
             "connector": null, "configuration": null, "agent": "<agentId>"}

        Example:
            >>> client = demo_client()
            >>> row = client.agents.heartbeat("0123456789abcdef0123456789abcdef")
            >>> row["action"]
            'health-check'
        """
        if not isinstance(agent_id, str) or not agent_id.strip():
            raise ValueError("heartbeat() requires a non-empty agent_id")
        resp = self.client.get(f"/api/integration/agent-heartbeat/{agent_id}/")
        return AgentHeartbeat.model_validate(resp if isinstance(resp, dict) else {"result": resp})

    def is_alive(self, agent: str, *, timeout: float = 60.0, interval: float = 3.0) -> bool:
        """Whether the agent really answers right now.

        The record's Online badge (``configurationHealth``) is stale: a dead agent
        keeps "Remote Node Connected", and a brand-new one shows it before anything
        connected. This asks for a :meth:`heartbeat`, then waits up to ``timeout``
        seconds for the record's ``healthCheckLastSync`` to move. A live agent
        answers within seconds (live-verified on FortiSOC 7.6.6).

        ``agent`` is a name, ``agentId`` or record uuid.

        Example:
            >>> client = demo_client()
            >>> client.agents.is_alive("edge-1", timeout=0)  # doctest: +SKIP
            False
        """
        import time

        agent_id = resolve_agent_id(self.client, agent)

        def last_sync() -> Any:
            rows = extract_members(self.client.get(_BASE, params={"$limit": _ALL_LIMIT}))
            for r in rows:
                if isinstance(r, dict) and r.get("agentId") == agent_id:
                    return r.get("healthCheckLastSync")
            return None

        before = last_sync()
        self.heartbeat(agent_id)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            time.sleep(interval)
            now = last_sync()
            if now and now != before:
                return True
        return False

    def connector_install_status(
        self,
        connector: str,
        version: str,
        *,
        agent_id: str | None = None,
        active: bool = True,
    ) -> list[AgentConnectorStatus]:
        """Per-agent connector install status rows (awaiting → in-progress → Completed).

        ``POST /api/integration/connectors/agents/<connector>/<version>/?format=json`` - this
        endpoint is **POST-only** (a GET is forbidden) and an empty body is enough. Returns
        the list of agent×version rows; pass ``agent_id`` to keep only that agent's row.

        Example:
            >>> client = demo_client()
            >>> rows = client.agents.connector_install_status("cyops_utilities", "3.7.1")
            >>> rows[0].status
            'Completed'
        """
        path = f"/api/integration/connectors/agents/{connector}/{version}/?format=json"
        if active:
            path += "&active=true"
        rows = self.client.post(path, data={})
        if isinstance(rows, dict):
            rows = rows.get("data") or rows.get("hydra:member") or []
        rows = [r for r in (rows or []) if isinstance(r, dict)]
        if agent_id is not None:
            agent_id = resolve_agent_id(self.client, agent_id)
            rows = [r for r in rows if r.get("agent") == agent_id]
        return [AgentConnectorStatus.model_validate(r) for r in rows]


def _version_key(v: str) -> tuple[int, ...]:
    return tuple(int(p) for p in v.split("."))


def _is_numeric_version(v: Any) -> bool:
    return isinstance(v, str) and bool(v) and all(p.isdigit() for p in v.split("."))


def resolve_installed_connector_version(client: Any, name: str, version: str | None = None) -> str:
    """Return a version of connector ``name`` that is **installed on the main box**.

    ``GET /api/integration/connectors/?name=<name>`` lists the connectors installed
    on the appliance itself, not a catalog: Content Hub (``/api/query/solutionpacks``)
    is the catalog. That installed list is the right check for agents, because an
    agent fetches every connector package from the main box at the main box's
    version. A connector only in Content Hub, or a newer version than the main box
    has, is registered but never installs: its record stays ``in-progress``
    (live-verified on FortiSOC 7.6.6). Install it on the appliance first.

    The agent install/upgrade endpoints also store ``name`` and ``version``
    verbatim: version ``"latest"`` answers 500 yet leaves an ``install-in-progress``
    row, and every later import of that connector on the appliance fails
    (``invalid literal for int() with base 10: 'latest'``). So:

    - ``None``/``""``/``"latest"`` resolves to the highest numeric version installed;
    - a numeric version (``"3.7.3"``) must be one that is installed;
    - anything else, or a connector not installed on the main box, raises ``ValueError``.

    Example:
        >>> resolve_installed_connector_version(client, "cyops_utilities")  # doctest: +SKIP
        '3.7.3'
    """
    if version not in (None, "", "latest") and not _is_numeric_version(version):
        raise ValueError(f"connector version must be numeric like '3.7.3' or 'latest', got {version!r}")
    resp = client.get("/api/integration/connectors/", params={"name": name, "format": "json"})
    rows = resp.get("data", []) if isinstance(resp, dict) else (resp or [])
    found = sorted(
        {r.get("version") for r in rows if r.get("name") == name and _is_numeric_version(r.get("version"))},
        key=_version_key,
    )
    if not found:
        raise ValueError(
            f"connector {name!r} is not installed on this appliance, so an agent can't get it "
            "(install it on the appliance first; check the exact name, e.g. 'code-snippet')"
        )
    if version in (None, "", "latest"):
        return found[-1]
    if version not in found:
        raise ValueError(
            f"connector {name!r} version {version!r} is not installed on this appliance; installed: {', '.join(found)}"
        )
    return version  # type: ignore[return-value]


#: Old name, kept so existing code keeps working. It always checked the installed list.
resolve_connector_version = resolve_installed_connector_version


def resolve_agent_id(client: Any, ref: str) -> str:
    """The ``agentId`` for ``ref`` -- an agent's **name**, ``agentId`` or ``uuid``.

    People name agents (``fsoc-automation-agent-07``); connector configurations
    and actions bind by ``agentId``. A name shared by two agents is an error, not
    a first-match pick: that is exactly the stale-agent case (a box re-imaged and
    re-registered under the same name), where binding to the wrong record sends
    every action to an agent that will never answer.

    Raises:
        ValueError: no agent matches, or the name is ambiguous.
    """
    members = extract_members(client.get(_BASE, params={"$limit": _ALL_LIMIT}))
    agents = [a for a in members if isinstance(a, dict)]
    for a in agents:
        if ref in (a.get("agentId"), a.get("uuid")):
            return a.get("agentId") or a["uuid"]
    named = [a for a in agents if a.get("name") == ref]
    if len(named) == 1:
        return named[0].get("agentId") or named[0]["uuid"]
    if not named:
        known = ", ".join(sorted(a.get("name") or "?" for a in agents)) or "none"
        raise ValueError(f"no agent named {ref!r} (known: {known})")
    raise ValueError(f"{len(named)} agents are named {ref!r}; pass its agentId instead")


def _require_uuid(uuid: str, op: str) -> str:
    if not isinstance(uuid, str) or not uuid.strip():
        raise ValueError(f"{op}() requires a non-empty agent uuid")
    return uuid.strip()


def _as_router_iri(router: str | dict[str, Any] | Router) -> str:
    """Normalize a router (record, ``@id`` IRI, or bare uuid) to its ``/api/3/routers``
    IRI for the agent create payload."""
    if not isinstance(router, str):
        iri = router.get("@id") or router.get("uuid")
        if not iri:
            raise ValueError("router record has neither '@id' nor 'uuid'")
        router = iri
    if not isinstance(router, str) or not router.strip():
        raise ValueError("create() requires a router (record, @id IRI, or uuid)")
    router = router.strip()
    return router if router.startswith("/api/") else f"/api/3/routers/{router}"
