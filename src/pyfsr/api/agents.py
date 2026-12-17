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
import re
from typing import Any, Literal

from pydantic import BaseModel

from ..exceptions import APIError, FortiSOARException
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
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

#: The host-side checks :meth:`AgentsAPI.doctor` cannot make over the API. Taken from the lab agent provisioner
#: (``_ensure_verification_key``, ``_run_write_secret_key``, ``_sync_encryption_key``).
HOST_CHECKLIST: tuple[str, ...] = (
    "db_config.yml on the agent host (/opt/cyops/configs/database/db_config.yml; inside the container for a "
    "docker agent) exists, is non-empty, and carries the verification_key. Recreating it breaks the Django secret "
    "key derivation, so only create it when it is missing.",
    "write_secret_key ran after db_config.yml existed: manage.py write_secret_key (in /opt/cyops-integrations) "
    "derives INTEGRATIONS_SECRET_KEY from that verification_key. The installer runs it too early on a fresh host, "
    "so re-run it once db_config.yml is in place.",
    "PASSWORD_ENCRYPTION_KEY holds the appliance's peerwise encryptionKey as its Active Key "
    "(manage_passwords.py). The appliance encrypts connector secrets with that key; a docker image's baked key "
    "or a stale one makes every operation fail with 'Invalid secret key provided'.",
)


class AgentFinding(BaseModel):
    """One check :meth:`AgentsAPI.doctor` made: ``ok``, ``warn`` or ``fail``, with what it saw."""

    check: str
    status: Literal["ok", "warn", "fail"]
    detail: str


class AgentDoctorReport(BaseModel):
    """What :meth:`AgentsAPI.doctor` found, plus the host-side checklist it cannot run."""

    agent: str
    name: str | None = None
    findings: list[AgentFinding]
    host_checklist: list[str]

    @property
    def ok(self) -> bool:
        """True when no finding failed (warnings do not count)."""
        return not any(f.status == "fail" for f in self.findings)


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

    def get(self, ref: str) -> Agent:
        """Fetch one agent record by its name, ``agentId`` or record ``uuid``.

        The record route (``GET /api/3/agents/{uuid}``) takes only the uuid, and the 32-hex ``agentId`` gets a 400
        there. So a name or ``agentId`` is first looked up in the agent list and its uuid is then read.

        Example:
            >>> client = demo_client()
            >>> client.agents.get("edge-1").name
            'edge-1'
        """
        ref = _require_uuid(ref, "get")
        if _UUID_RE.match(ref):
            uuid = ref
            record: dict[str, Any] = {"uuid": uuid}
        else:
            record = self._find_record(ref)
            uuid = record["uuid"]
        resp = self.client.get(f"{_BASE}/{uuid}")
        return Agent.model_validate(resp if isinstance(resp, dict) else record)

    def _find_record(self, ref: str) -> dict[str, Any]:
        """The raw agent-list row whose name, ``agentId`` or uuid is ``ref``. Raises when none or several match."""
        members = [
            a for a in extract_members(self.client.get(_BASE, params={"$limit": _ALL_LIMIT})) if isinstance(a, dict)
        ]
        for a in members:
            if a.get("uuid") == ref:
                return a
        matches = [a for a in members if ref in (a.get("agentId"), a.get("name"))]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            known = ", ".join(sorted(a.get("name") or "?" for a in members)) or "none"
            raise ValueError(f"no agent {ref!r} by name, agentId or uuid (known: {known})")
        raise ValueError(f"{len(matches)} agents match {ref!r}; pass its agentId or uuid")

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
        force: bool = False,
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

        The install is always queued. An agent that does not answer its heartbeat raises instead; ``force=True``
        queues the install for it anyway.

        Re-queueing a version whose row already reads ``Completed`` does NOT reach the agent on 8.0.1: the upsert
        only touches the row, nothing is sent (live-verified).

        A DIFFERENT version over one the agent already holds is refused (``APIError``): on 8.0.1 the tenant then
        keeps a per-agent record with no stored operations and drops the agent's configuration, so every action on
        that agent fails with "Operation matching query does not exist" (Mantis 1381266; reproduced on Docker 8.0.1
        and bash 7.6.6 agents). The error spells out the safe upgrade, proven on both: ``manage.py deleteconnector
        <name> <old>`` on the agent (it also removes the tenant's record), install the new version here, then
        re-create the configuration with ``connectors.create_configuration(..., agent=..., config_id=<old id>)``.
        A fresh install on an agent that never had the connector is unaffected.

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
        # The install row is an upsert keyed on (connector, version, agent), so queueing again is safe and is the
        # only way to be sure: a "Completed" row is often stale (left from before the agent was wiped or
        # re-registered, or written before the files landed). Only an agent that is down is refused, since the
        # install would sit in its queue; force=True queues it anyway.
        if not force and not self.is_alive(agent_id, timeout=30.0):
            raise APIError(
                f"agent {agent_id} does not answer its heartbeat, so the install of {name} {version} would only be "
                "queued. Bring the agent back, or pass force=True to queue it anyway."
            )
        self._refuse_in_place_upgrade(agent_id, name, version)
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

    def _refuse_in_place_upgrade(self, agent_id: str, name: str, version: str) -> None:
        """Refuse to put ``version`` of ``name`` on an agent that already has another version.

        On FortiSOC/FortiSOAR 8.0.1 (Mantis 1381266, reproduced on Docker 8.0.1 and bash 7.6.6
        agents) the tenant replaces its per-agent record for the connector but never stores the
        new record's operations, and drops the agent-bound configuration (or moves it to a new
        config_id). Every action on that agent then fails on the tenant with "Operation matching
        query does not exist", and playbooks naming the old config_id fail with INTEGRATION-12.
        The only recovery is removing the connector agent-side, so nothing here is allowed to
        start it.
        """
        try:
            rows = self.connector_install_status(name, version, agent_id=agent_id)
        except Exception:  # an unreadable status must not block a first install
            return
        # The row's own version is conn_version (the connector the agent holds); version echoes the query.
        held = {getattr(r, "conn_version", None) or r.version for r in rows}
        others = sorted(v for v in held if v and v != version)
        if others:
            raise APIError(
                f"agent {agent_id} already has {name} {', '.join(others)}; installing {version} over it breaks the "
                "connector on that agent (FortiSOC 8.0.1, Mantis 1381266): the tenant drops the agent's configuration "
                "and every action fails with 'Operation matching query does not exist'. Upgrade it this way instead: "
                f"(1) on the agent run `cd /opt/cyops-integrations/integrations && sudo -u fortisoar "
                f"../.env/bin/python "
                f"manage.py deleteconnector {name} {others[-1]}` (Docker agent: inside the agent container), which "
                f"also "
                "removes the tenant's record; (2) call install_connector() again for the new version; (3) re-create "
                "the "
                "configuration with connectors.create_configuration(..., agent=<agent>, config_id=<the old config_id>) "
                "so playbooks keep working. For a code-only fix, keep the version and replace the .py files in "
                f"/opt/cyops/configs/integrations/connectors/{name}_<version>/ on the agent, then restart "
                "cyops-integrations-agent."
            )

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
        self._refuse_in_place_upgrade(agent_id, name, version)
        body = {
            "name": name,
            "version": version,
            "agent_id": agent_id,
            "rpm_full_name": rpm_full_name if rpm_full_name is not None else f"{name}-{version}.rpm",
        }
        return _agent_call("upgrade", agent_id, name, version, lambda: self.client.put(_INSTALL_CONNECTOR, data=body))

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
        resp = _agent_call(
            "uninstall", agent_id, name, version, lambda: self.client.request("DELETE", _INSTALL_CONNECTOR, data=body)
        )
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

    def doctor(self, agent: str) -> AgentDoctorReport:
        """Check one agent from the appliance side and return the findings.

        Reads what the API can see: whether the record is active, whether the agent answers its heartbeat, the
        appliance build against the agent's reported version, every hub connector's install row on that agent (a
        ``Completed`` row for an agent that does not answer is stale; a row with an error message failed; any
        other row is pending), and the configurations bound to the agent. ``agent`` is a name, ``agentId`` or uuid.

        Host-side checks cannot be made over the API, so the report carries them as ``host_checklist``. Run them on
        the agent host when a finding points there (a heartbeat that never answers while the record looks right):

        - db_config.yml exists and carries the verification_key (inside the container for a docker agent);
        - write_secret_key has run after db_config.yml existed (INTEGRATIONS_SECRET_KEY is derived from it);
        - PASSWORD_ENCRYPTION_KEY's Active Key is the appliance's peerwise encryptionKey (manage_passwords.py).

        Example:
            >>> client = demo_client()
            >>> report = client.agents.doctor("edge-1")  # doctest: +SKIP
            >>> [(f.check, f.status) for f in report.findings]  # doctest: +SKIP
            [('record', 'ok'), ('heartbeat', 'ok'), ...]
        """
        record = self._find_record(_require_uuid(agent, "doctor"))
        agent_id = record.get("agentId") or record.get("uuid")
        findings: list[AgentFinding] = []
        active = bool(record.get("active"))
        findings.append(
            AgentFinding(
                check="record",
                status="ok" if active else "warn",
                detail=f"uuid {record.get('uuid')}, active={active}",
            )
        )
        alive = self.is_alive(agent_id, timeout=30.0)
        findings.append(
            AgentFinding(
                check="heartbeat",
                status="ok" if alive else "fail",
                detail=(
                    "answers its heartbeat"
                    if alive
                    else "does not answer its heartbeat: the agent is offline, or its keys no longer match the "
                    "appliance (see host_checklist)"
                ),
            )
        )
        hub_build = (self.client.system.version().version or "").strip()
        reported = record.get("version") or record.get("agentVersion")
        if reported:
            same = str(reported).split("-")[0] == hub_build.split("-")[0]
            findings.append(
                AgentFinding(
                    check="version",
                    status="ok" if same else "warn",
                    detail=f"agent reports {reported}, appliance is {hub_build or 'unknown'}",
                )
            )
        else:
            findings.append(
                AgentFinding(
                    check="version",
                    status="warn",
                    detail=f"the agent record reports no version; appliance is {hub_build or 'unknown'}",
                )
            )
        completed: list[str] = []
        stale: list[str] = []
        failed: list[str] = []
        pending: list[str] = []
        for conn in self.client.connectors.list_configured():
            if not conn.name or not conn.version:
                continue
            for row in self.connector_install_status(conn.name, conn.version, agent_id=agent_id):
                label = f"{conn.name} {conn.version}"
                if _is_completed(row.status):
                    (completed if alive else stale).append(label)
                elif row.errorMessage:
                    failed.append(f"{label}: {row.errorMessage}")
                else:
                    pending.append(f"{label} ({row.status or 'no status'})")
        if stale:
            findings.append(
                AgentFinding(
                    check="install_rows",
                    status="fail",
                    detail=f"{len(stale)} Completed row(s) on an agent that does not answer: {', '.join(stale)}",
                )
            )
        if failed:
            findings.append(AgentFinding(check="install_failures", status="fail", detail="; ".join(failed)))
        if pending:
            findings.append(AgentFinding(check="install_pending", status="warn", detail="; ".join(pending)))
        if not (stale or failed or pending):
            findings.append(
                AgentFinding(
                    check="install_rows",
                    status="ok",
                    detail=f"{len(completed)} connector install row(s) Completed" if completed else "no install rows",
                )
            )
        bound = [c for c in self._agent_configurations(agent_id, record.get("uuid"))]
        findings.append(
            AgentFinding(
                check="configurations",
                status="ok" if bound or not alive else "warn",
                detail=(
                    f"{len(bound)} configuration(s) bound to this agent: "
                    + ", ".join(f"{c.name} (install {c.connector})" for c in bound)
                    if bound
                    else "no configuration is bound to this agent"
                ),
            )
        )
        return AgentDoctorReport(
            agent=agent_id,
            name=record.get("name"),
            findings=findings,
            host_checklist=list(HOST_CHECKLIST),
        )

    def _agent_configurations(self, agent_id: str, uuid: str | None) -> list[Any]:
        """Every configuration bound to the agent (matched by agentId or record uuid), across all pages."""
        found: list[Any] = []
        page = 1
        while True:
            rows = self.client.connectors.list_configurations(page=page, page_size=500)
            found.extend(r for r in rows if r.agent in (agent_id, uuid))
            if len(rows) < 500:
                return found
            page += 1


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


def _is_completed(status: str | None) -> bool:
    """True for an install row that reads Completed (the server's casing varies)."""
    return (status or "").strip().lower() == "completed"


def _clean_error(err: FortiSOARException) -> str:
    """The server's message for an agent call, without an HTML error page (a bare 500 from an agent that is offline)."""
    message = (err.message or "").strip()
    if message.startswith("<") or not message:
        return "the appliance answered with an HTML error page, no message"
    return " ".join(message.split())[:300]


def _agent_call(op: str, agent_id: str, name: str, version: str, call: Any) -> Any:
    """Run one agent install call, turning the appliance's bare error into a message that names the likely cause."""
    try:
        return call()
    except FortiSOARException as err:
        status = err.status_code
        hint = ""
        if isinstance(status, int) and status >= 500 and op == "uninstall":
            # Live agents answer this too (FortiSOC 8.0.1, Mantis 1381267): an uploaded (non-rpm) connector cannot be
            # uninstalled through the tenant, and the UI's request reaches the agent with no name, never completing.
            hint = (
                " On 8.0.1 a connector uploaded as a .tgz cannot be uninstalled through the tenant, even from a live "
                "agent "
                f"(Mantis 1381267). Remove it on the agent instead: `cd /opt/cyops-integrations/integrations && sudo "
                f"-u "
                f"fortisoar ../.env/bin/python manage.py deleteconnector {name} {version}` (Docker agent: inside the "
                f"agent "
                "container); that also removes the tenant's record. If the agent is offline, agents.doctor(agent) "
                "says so."
            )
        elif isinstance(status, int) and status >= 500:
            hint = (
                " A 5xx from this route means the appliance could not reach the agent over the message bus: the agent "
                "is "
                "offline, or its record is stale. Check it with agents.doctor(agent) before retrying."
            )
        raise APIError(
            f"{op} of {name} {version} on agent {agent_id} failed (HTTP {status}): {_clean_error(err)}.{hint}",
            err.response,
        ) from err
