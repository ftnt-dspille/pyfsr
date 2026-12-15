"""System proxy -- the appliance's outbound HTTP / HTTPS proxy and no-proxy list.

The UI page is System > System Configuration > Environment Variables (route
``/system/system-configuration/proxy-config``, "Proxy Settings" card). It reads
``GET /api/3/proxy`` and saves with ``PUT /api/3/proxy/{uuid}`` whose body is
the full record: ``toggle``, ``proxies`` (``HTTP_PROXY`` / ``HTTPS_PROXY``, each
with ``url``, ``is_enabled``, ``port``, ``username``), ``noProxy`` (list) and
``other`` (list), plus ``uuid``.

The password is write-only: the server always answers ``password: null`` and
the page leaves the key out when the field is untouched. This module sends
``password`` only when one is passed in, and never reads or prints one back.

The page warns that saving restarts the services that pick up environment
variables, so changes made here are not free on a busy appliance.

Accessed as ``client.proxy``.

Example::

    >>> client.proxy.get().no_proxy            # doctest: +SKIP
    ['127.0.0.1', 'localhost']
    >>> client.proxy.set(
    ...     http=ProxyServer(url="proxy.example.com", port=3128, is_enabled=True),
    ...     no_proxy=["127.0.0.1", "localhost", ".corp.example.com"],
    ... )                                                 # doctest: +SKIP
    >>> client.proxy.clear()                             # doctest: +SKIP
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .base import BaseAPI

_ENDPOINT = "/api/3/proxy"
_PROTOCOLS = (("http", "HTTP_PROXY"), ("https", "HTTPS_PROXY"))


class ProxyServer(BaseModel):
    """One protocol's proxy (``HTTP_PROXY`` or ``HTTPS_PROXY``).

    ``password`` is an input only: it is sent when set and is never returned
    by the server, so it is excluded from reprs and from read results.
    """

    model_config = ConfigDict(extra="ignore")

    url: str = ""
    port: int | None = None
    username: str = ""
    is_enabled: bool = False
    password: str | None = Field(default=None, repr=False, exclude=True)


class ProxySettings(BaseModel):
    """The appliance proxy record as read back from ``GET /api/3/proxy``."""

    model_config = ConfigDict(extra="allow")

    uuid: str | None = None
    toggle: bool = False
    http: ProxyServer = Field(default_factory=ProxyServer)
    https: ProxyServer = Field(default_factory=ProxyServer)
    no_proxy: list[str] = Field(default_factory=list)
    other: list[Any] = Field(default_factory=list)


def _server_public(server: ProxyServer) -> dict[str, Any]:
    """The per-protocol fields the page sends (password left out)."""
    return {"url": server.url, "is_enabled": server.is_enabled, "port": server.port, "username": server.username}


class ProxyAPI(BaseAPI):
    """Read and set the appliance outbound proxy record (``/api/3/proxy``)."""

    def get(self) -> ProxySettings:
        """Return the proxy record (``GET /api/3/proxy``).

        Example::

            settings = client.proxy.get()
            print(settings.toggle, settings.http.url, settings.no_proxy)
        """
        return self._parse(self.client.get(_ENDPOINT))

    def set(
        self,
        *,
        toggle: bool | None = None,
        http: ProxyServer | None = None,
        https: ProxyServer | None = None,
        no_proxy: list[str] | None = None,
    ) -> ProxySettings:
        """Change any of the proxy fields and return the read-back record.

        Only the arguments you pass change; the rest are sent as they are now.
        When the record already holds the requested values nothing is written.
        After the PUT the record is read again and a mismatch raises
        :class:`RuntimeError`. Passwords (``ProxyServer.password``) are sent but
        cannot be verified, because the server never returns them.

        Args:
            toggle: the page's master "Enabled" switch.
            http: the ``HTTP_PROXY`` entry (replaces the current one).
            https: the ``HTTPS_PROXY`` entry (replaces the current one).
            no_proxy: the bypass list, written in the order given.

        Raises:
            ValueError: nothing was passed to change.
            RuntimeError: the read-back does not hold the requested values.

        Example::

            client.proxy.set(no_proxy=["127.0.0.1", "localhost", ".corp.example.com"])
        """
        if toggle is None and http is None and https is None and no_proxy is None:
            raise ValueError("proxy.set() needs at least one field to change")

        current = self._raw()
        body = self._body(current)
        if toggle is not None:
            body["toggle"] = bool(toggle)
        requested: list[tuple[str, ProxyServer]] = []
        for key, server in (("http", http), ("https", https)):
            if server is None:
                continue
            proxy_key = dict(_PROTOCOLS)[key]
            body["proxies"][proxy_key] = _server_public(server)
            requested.append((key, server))
        if no_proxy is not None:
            body["noProxy"] = [entry.strip() for entry in no_proxy if entry.strip()]
        password_given = any(s.password is not None for _, s in requested)

        if body == self._body(current) and not password_given:
            return self._parse(current)

        if password_given:
            for key, server in requested:
                if server.password is not None:
                    body["proxies"][dict(_PROTOCOLS)[key]]["password"] = server.password
        self.client.put(f"{_ENDPOINT}/{current.get('uuid')}", data=body)

        after = self.get()
        if toggle is not None and after.toggle != bool(toggle):
            raise RuntimeError(f"proxy toggle did not stick: wanted {bool(toggle)}, read {after.toggle}")
        for key, server in requested:
            got = getattr(after, key)
            want = _server_public(server)
            have = {"url": got.url, "is_enabled": got.is_enabled, "port": got.port, "username": got.username}
            if have != want:
                raise RuntimeError(f"{key} proxy did not stick: wanted {want}, read {have}")
        if no_proxy is not None and after.no_proxy != body["noProxy"]:
            raise RuntimeError(f"no-proxy list did not stick: wanted {body['noProxy']}, read {after.no_proxy}")
        return after

    def clear(self) -> ProxySettings:
        """Turn the proxy off and blank both protocol entries.

        The master toggle goes off, both ``HTTP_PROXY`` and ``HTTPS_PROXY``
        lose their URL, port and username, and the no-proxy list is kept.

        Example::

            client.proxy.clear()
        """
        blank = ProxyServer(url="", port=None, username="", is_enabled=False)
        return self.set(toggle=False, http=blank, https=blank.model_copy())

    # ------------------------------------------------------------- internals
    def _raw(self) -> dict[str, Any]:
        return self.client.get(_ENDPOINT)

    @staticmethod
    def _body(raw: dict[str, Any]) -> dict[str, Any]:
        proxies = raw.get("proxies") or {}
        out: dict[str, Any] = {"toggle": bool(raw.get("toggle")), "proxies": {}}
        for _, proxy_key in _PROTOCOLS:
            entry = proxies.get(proxy_key) or {}
            out["proxies"][proxy_key] = {
                "url": entry.get("url") or "",
                "is_enabled": bool(entry.get("is_enabled")),
                "port": entry.get("port"),
                "username": entry.get("username") or "",
            }
        out["noProxy"] = list(raw.get("noProxy") or [])
        out["other"] = list(raw.get("other") or [])
        out["uuid"] = raw.get("uuid")
        return out

    @staticmethod
    def _parse(raw: dict[str, Any]) -> ProxySettings:
        proxies = raw.get("proxies") or {}
        return ProxySettings(
            uuid=raw.get("uuid"),
            toggle=bool(raw.get("toggle")),
            http=ProxyServer.model_validate(proxies.get("HTTP_PROXY") or {}),
            https=ProxyServer.model_validate(proxies.get("HTTPS_PROXY") or {}),
            no_proxy=list(raw.get("noProxy") or []),
            other=list(raw.get("other") or []),
        )
