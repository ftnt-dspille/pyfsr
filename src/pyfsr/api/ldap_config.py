"""LDAP / Active Directory authentication configuration.

The UI page is Identity & Access Management > Authentication > LDAP (route
``/iam/authentication/ldap-config``). The page reads
``GET /api/auth/config?option=ldap_config`` and saves with
``PUT /api/auth/config`` carrying ``{"option": "ldap_config", "value": {...}}``.
The stored record is the composite ``ldap_config`` row in the ``LDAP`` section
(its ``value`` is one JSON object with ``servers_ports`` as ``host:port``,
``use_ssl``, ``reader_bind_name``, ``search_base``, ``search_attributes``,
``search_recursive``, ``allow_user_import``, ``user_map``, ``ldap_enabled`` and
a few more). The page's save does not send every key, so :meth:`LdapAPI.set`
always writes back the full stored object with only the requested keys changed.

Enabling LDAP changes how users sign in. Turning it on with a server that is
unreachable or misconfigured can lock accounts out, so ``set(enabled=True)`` is
an explicit argument and nothing here turns it on by default.

Accessed as ``client.ldap``. Requires username/password (or JWT) auth, like
``client.auth_config``, which this API wraps.

Example::

    >>> cfg = client.ldap.get()                              # doctest: +SKIP
    >>> cfg.enabled, cfg.host, cfg.port
    (False, '', '')
    >>> client.ldap.set(host="ldap.example.com", port="636", use_ssl=True,
    ...                 enabled=False)                       # doctest: +SKIP
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .base import BaseAPI

_SECTION = "LDAP"
_OPTION = "ldap_config"


class LdapSettings(BaseModel):
    """The LDAP configuration as stored (the composite ``ldap_config`` value)."""

    model_config = ConfigDict(extra="allow")

    enabled: bool = False
    host: str = ""
    port: str = ""
    use_ssl: bool = True
    search_bind_user: str = ""
    search_base: str = ""
    search_attributes: str = ""
    search_recursive: bool = False
    allow_user_import: bool = False
    user_map: str = ""
    raw: dict[str, Any] = Field(default_factory=dict, repr=False)


def _split_servers(servers_ports: str) -> tuple[str, str]:
    """``"host:port"`` -> ``("host", "port")``; an empty string is no server."""
    if not servers_ports:
        return "", ""
    host, sep, port = servers_ports.rpartition(":")
    if not sep:
        return servers_ports, ""
    return host, port


# UI-facing field name -> key in the stored ``ldap_config`` object.
_FIELDS = {
    "use_ssl": "use_ssl",
    "search_bind_user": "reader_bind_name",
    "search_base": "search_base",
    "search_attributes": "search_attributes",
    "search_recursive": "search_recursive",
    "allow_user_import": "allow_user_import",
    "user_map": "user_map",
}


class LdapAPI(BaseAPI):
    """Read and set the LDAP / AD authentication configuration."""

    def get(self) -> LdapSettings:
        """Return the stored LDAP configuration.

        Example::

            cfg = client.ldap.get()
            print(cfg.enabled, cfg.host, cfg.port)
        """
        return self._parse(self._stored())

    def set(
        self,
        *,
        enabled: bool | None = None,
        host: str | None = None,
        port: str | None = None,
        use_ssl: bool | None = None,
        search_bind_user: str | None = None,
        search_base: str | None = None,
        search_attributes: str | None = None,
        search_recursive: bool | None = None,
        allow_user_import: bool | None = None,
        user_map: str | None = None,
    ) -> LdapSettings:
        """Write the given LDAP fields and return the read-back configuration.

        Only the arguments you pass change. ``host=""`` and ``port=""`` clear the
        server. The bind password is not handled here: the page's save does not
        send one for a disabled configuration, so its storage was not captured.

        Args:
            enabled: LDAP authentication on or off. Passing ``True`` enables
                LDAP sign-in for every account the server covers.
            host: directory server host name or address.
            port: directory port as a string, e.g. ``"636"``.
            use_ssl: use TLS/SSL to the directory.
            search_bind_user: the search (reader) account, stored as ``reader_bind_name``.
            search_base: base DN to search.
            search_attributes: attributes to search on.
            search_recursive: search sub-containers.
            allow_user_import: import users from the directory on first sign-in.
            user_map: the attribute mapping, a JSON string as the page stores it.

        Raises:
            ValueError: nothing was passed to change.
            RuntimeError: the read-back does not hold the requested values.

        Example::

            client.ldap.set(host="ldap.example.com", port="389", enabled=False)
        """
        values: dict[str, Any] = {
            "use_ssl": use_ssl,
            "search_bind_user": search_bind_user,
            "search_base": search_base,
            "search_attributes": search_attributes,
            "search_recursive": search_recursive,
            "allow_user_import": allow_user_import,
            "user_map": user_map,
        }
        values = {k: v for k, v in values.items() if v is not None}
        server_given = host is not None or port is not None
        if enabled is None and not values and not server_given:
            raise ValueError("ldap.set() needs at least one field to change")

        stored = self._stored()
        desired = dict(stored)
        if server_given:
            cur_host, cur_port = _split_servers(str(stored.get("servers_ports") or ""))
            new_host = cur_host if host is None else host.strip()
            new_port = cur_port if port is None else str(port).strip()
            desired["servers_ports"] = f"{new_host}:{new_port}" if (new_host or new_port) else ""
        if enabled is not None:
            desired["ldap_enabled"] = bool(enabled)
        for name, value in values.items():
            desired[_FIELDS[name]] = value

        if desired == stored:
            return self._parse(stored)

        self.client.auth_config.set(_OPTION, desired)

        after = self.get()
        if enabled is not None and after.enabled != bool(enabled):
            raise RuntimeError(f"LDAP enabled did not stick: wanted {bool(enabled)}, read {after.enabled}")
        if server_given:
            want = _split_servers(str(desired.get("servers_ports") or ""))
            if (after.host, after.port) != want:
                raise RuntimeError(f"LDAP server did not stick: wanted {want}, read {(after.host, after.port)}")
        for name, value in values.items():
            got = getattr(after, name)
            if got != value:
                raise RuntimeError(f"LDAP {name} did not stick: wanted {value!r}, read {got!r}")
        return after

    # ------------------------------------------------------------- internals
    def _stored(self) -> dict[str, Any]:
        """The full stored ``ldap_config`` object (an empty dict when absent)."""
        for row in self.client.auth_config.get_raw(_SECTION):
            if row.key == _OPTION and isinstance(row.value, dict):
                return dict(row.value)
        return {}

    @staticmethod
    def _parse(stored: dict[str, Any]) -> LdapSettings:
        host, port = _split_servers(str(stored.get("servers_ports") or ""))
        return LdapSettings(
            enabled=bool(stored.get("ldap_enabled")),
            host=host,
            port=port,
            use_ssl=bool(stored.get("use_ssl", True)),
            search_bind_user=stored.get("reader_bind_name") or "",
            search_base=stored.get("search_base") or "",
            search_attributes=stored.get("search_attributes") or "",
            search_recursive=bool(stored.get("search_recursive")),
            allow_user_import=bool(stored.get("allow_user_import")),
            user_map=stored.get("user_map") or "",
            raw=stored,
        )
