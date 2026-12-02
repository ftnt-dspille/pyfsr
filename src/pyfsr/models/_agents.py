"""Typed models for the FortiSOAR agent API (``/api/3/agents``)."""

from __future__ import annotations

from typing import Any

from pydantic import Field

from ._integration import ApiResult
from .base import BaseRecord
from .types import PicklistIRI, RecordIRI


class Agent(BaseRecord):
    """An agent record from ``GET /api/3/agents`` or ``POST /api/3/agents``.

    Core fields typed; operational metadata (installer bytes, SME config, etc.)
    preserved in ``extra``.
    """

    uuid: str | None = None
    agentId: str | None = None
    name: str | None = None
    active: bool | None = None
    description: str | None = None
    created: str | None = None
    modified: str | None = None
    router: RecordIRI | dict[str, Any] | None = None
    installerType: PicklistIRI | None = None
    configurationHealth: PicklistIRI | None = None
    #: Teams the record is linked to (IRIs, or dicts with ``@id``). Defaults to the creator's
    #: teams. The appliance's message router configures a new agent as its own user, so this
    #: must include the SOC Team; see :meth:`pyfsr.api.agents.AgentsAPI.create`.
    owners: list[RecordIRI | dict[str, Any]] | None = None


class AgentConnectorStatus(BaseRecord):
    """A single row from ``connector_install_status()``.

    Returned by ``POST /api/integration/connectors/agents/<name>/<version>/``.
    ``status`` progresses through ``"awaiting"`` → ``"in-progress"`` → ``"Completed"``.
    """

    agent: str | None = None
    agentId: str | None = None
    name: str | None = None
    version: str | None = None
    status: str | None = None
    label: str | None = None
    errorMessage: str | None = None
    progressPercent: int | None = None


class Router(ApiResult):
    """A secure-message-exchange router (``/api/3/routers``).

    The endpoint an execution agent dials into. Live-verified shape on 8.0.0:
    ``name`` (e.g. ``"Default (Embedded)"``), ``address``, ``sni``, the ports
    the agent uses (``apiPort``, ``intraTCPPort``, ``tcpPort``), the
    ``username`` it authenticates as, and the broker CA ``certificate`` PEM.
    The record's IRI rides in ``@id`` (extra).
    """

    name: str | None = None
    address: str | None = None
    sni: str | None = None
    api_port: int | None = Field(default=None, alias="apiPort")
    intra_tcp_port: int | None = Field(default=None, alias="intraTCPPort")
    tcp_port: int | None = Field(default=None, alias="tcpPort")
    username: str | None = None
    certificate: str | None = None
