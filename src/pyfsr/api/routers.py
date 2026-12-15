"""Agent router records (``/api/3/routers``).

A *router* is a secure-message-exchange endpoint an execution agent dials into; an agent
record references one at create time (see :meth:`~pyfsr.api.agents.AgentsAPI.create`). On a
single-master appliance there is typically exactly one, created by
``sudo csadm secure-message-exchange enable``. Accessed as ``client.routers``.

Example::

    router = client.routers.first()          # the one configured router, or None
    client.agents.create("edge-1", router=router)
"""

from __future__ import annotations

from typing import Any

from ..models._agents import Router
from ..pagination import extract_members
from .base import BaseAPI

_BASE = "/api/3/routers"
# ``type`` is the system picklist "Secure Message Exchange Type"; External is what the
# Settings > Secure Message Exchange > Add form writes (live-verified on 8.0.1).
_TYPE_PICKLIST = "Secure Message Exchange Type"


class RoutersAPI(BaseAPI):
    """List the agent secure-message routers."""

    def list(self, *, limit: int = 2147483647) -> list[Router]:
        """Return router records (the ``hydra:member`` array) as typed
        :class:`~pyfsr.models.Router` rows. Each carries ``name``, ``address``,
        ``sni``, the agent ports (``api_port``/``intra_tcp_port``/``tcp_port``),
        the ``username``, and the broker ``certificate`` PEM; the record's IRI
        rides in ``@id`` (live-verified shape).

        Doctest:

            >>> from pyfsr._testing import demo_client
            >>> client = demo_client()
            >>> routers = client.routers.list()
            >>> len(routers)
            0
        """
        return [Router.model_validate(m) for m in extract_members(self.client.get(_BASE, params={"$limit": limit}))]

    def first(self) -> Router | None:
        """Return the first router by name (the usual single configured router), or None.

        Raises nothing if none exist — callers that require one (e.g. creating an agent)
        should check for ``None`` and prompt to enable the secure message exchange.

        Example::

            router = client.routers.first()
            if router is None:
                print("enable secure message exchange before creating agents")
        """
        members = [
            Router.model_validate(m)
            for m in extract_members(self.client.get(_BASE, params={"$limit": 1, "$orderby": "+name"}))
        ]
        return members[0] if members else None

    def create(
        self,
        name: str,
        *,
        address: str,
        username: str,
        password: str,
        certificate: str,
        sni: str | None = None,
        api_port: int = 15671,
        tcp_port: int = 5671,
        client_cert: str | None = None,
        client_key: str | None = None,
        router_type: str = "External",
    ) -> Router:
        """Add a secure message exchange (``POST /api/3/routers``), as the Settings >
        Connectivity Management > Secure Message Exchange > *Add* form does.

        ``address`` is the SME FQDN (it must match the SME certificate's CN/SAN); for an SME
        cluster behind a load balancer pass the LB name as ``address`` (``sni`` defaults to it).
        FortiSOAR keeps one router per ``address``: a second create for it answers 409.
        ``username``/``password`` are the RabbitMQ admin the SME Configuration Wizard set.
        ``certificate`` is the CA PEM that signed the SME certificate
        (``/opt/cyops/configs/rabbitmq/ssl/cyopsca/cacert.pem`` on a FortiSOAR SME).
        ``client_cert``/``client_key`` are the Exchange Event Listener pair, needed when the
        SME enforces mTLS (the 8.0.1 UI form asks for them either way).
        ``router_type`` is an item of the "Secure Message Exchange Type" picklist
        (default ``"External"``) or its full IRI. FortiSOAR configures the exchange
        asynchronously after the create; poll :meth:`list` until ``configstatus`` is
        ``Configured``.

        Example::

            ca = open("cacert.pem").read()
            client.routers.create("sme-cluster", address="sme.example.com",
                                  username="admin", password="<password>", certificate=ca)
        """
        if not isinstance(name, str) or not name.strip():
            raise ValueError("create() requires a non-empty router name")
        for label, value in (
            ("address", address),
            ("username", username),
            ("password", password),
            ("certificate", certificate),
        ):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"create() requires a non-empty {label}")
        type_iri = router_type
        if not router_type.startswith("/api/3/picklists/"):
            type_iri = self.client.picklists.resolve(router_type, picklist=_TYPE_PICKLIST)
            if not type_iri:
                raise ValueError(f"router_type {router_type!r} is not an item of {_TYPE_PICKLIST!r}")
        body: dict[str, Any] = {
            "name": name,
            "address": address,
            "sni": sni or address,
            "username": username,
            "password": password,
            "apiPort": int(api_port),
            "tcpPort": int(tcp_port),
            "intraTCPPort": int(tcp_port),
            "certificate": certificate,
            "type": type_iri,
        }
        if client_cert is not None:
            body["clientCert"] = client_cert
        if client_key is not None:
            body["clientKey"] = client_key
        resp = self.client.post(_BASE, data=body)
        return Router.model_validate(resp if isinstance(resp, dict) else {})

    def delete(self, router: str | dict[str, Any] | Router) -> None:
        """Delete a router by uuid, ``@id`` IRI or record. FortiSOAR refuses to delete an
        exchange that Access Nodes still use; move them to another exchange first.

        Example::

            client.routers.delete(client.routers.first())
        """
        if isinstance(router, Router):
            ref = (router.model_extra or {}).get("@id") or ""
        elif isinstance(router, dict):
            ref = router.get("@id") or router.get("uuid") or ""
        else:
            ref = router or ""
        uuid = str(ref).rstrip("/").rsplit("/", 1)[-1]
        if not uuid:
            raise ValueError("delete() requires a router uuid, IRI or record")
        self.client.delete(f"{_BASE}/{uuid}")
