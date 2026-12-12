"""Outbound e-mail for system notifications (the SMTP side of FortiSOAR).

FortiSOAR sends its notification e-mail through the *Email Notification*
channel (Alerting & Notifications > Notification Channels). That channel's
``config`` names an SMTP connector configuration by ``config`` (its
``config_id`` UUID); the sender and server details are the fields of that
SMTP configuration, as the Connectors page edits them:

* ``host``, ``port``, ``useTLS``, ``timeout``, ``username``, ``password``
* ``default_from`` -- the From header, e.g. ``"FortiSOAR SOC <noreply@example.com>"``

The channel page reads ``GET /rule/api/channel/`` and, in its *Integrations*
step, picks the SMTP configuration. Saving the configuration itself goes through
``PUT /api/integration/configuration/{config_id}/``, which is what
:meth:`pyfsr.api.connectors.ConnectorsAPI.update_configuration` sends.

:meth:`EmailSettingsAPI.set` edits the SMTP configuration the channel points at.
It does not re-point the channel to another configuration. Passwords are sent
only when passed in and are never read back or printed.

Accessed as ``client.email_settings``.

Example::

    >>> client.email_settings.get().default_from        # doctest: +SKIP
    'FortiSOAR SOC <noreply@example.com>'
    >>> client.email_settings.set(default_from="FortiSOAR <soc@example.com>")  # doctest: +SKIP
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict

from .base import BaseAPI

CHANNEL_NAME = "Email Notification"
_SMTP_CONNECTOR = "smtp"
# Typed setter argument -> key in the SMTP configuration object.
_KEYS = {
    "host": "host",
    "port": "port",
    "use_tls": "useTLS",
    "timeout": "timeout",
    "username": "username",
    "default_from": "default_from",
}


class EmailSettings(BaseModel):
    """The notification e-mail setup: the channel and the SMTP configuration it uses.

    ``password`` is never part of this model.
    """

    model_config = ConfigDict(extra="ignore")

    channel_uuid: str | None = None
    channel_active: bool = False
    smtp_config_id: str
    smtp_config_name: str = ""
    smtp_config_default: bool = False
    host: str = ""
    port: str = ""
    use_tls: bool = False
    timeout: int | None = None
    username: str = ""
    default_from: str = ""


class EmailSettingsAPI(BaseAPI):
    """Read and set the SMTP configuration behind the Email Notification channel."""

    def get(self) -> EmailSettings:
        """Return the channel, the SMTP configuration it points at, and its sender fields.

        Raises:
            ValueError: there is no Email Notification channel, or it has no SMTP configuration.

        Example::

            settings = client.email_settings.get()
            print(settings.smtp_config_name, settings.default_from)
        """
        channel = self._channel()
        row = self._smtp_row(channel)
        return self._parse(channel, row)

    def set(
        self,
        *,
        default_from: str | None = None,
        host: str | None = None,
        port: int | str | None = None,
        use_tls: bool | None = None,
        timeout: int | None = None,
        username: str | None = None,
        password: str | None = None,
    ) -> EmailSettings:
        """Change fields of the SMTP configuration the Email Notification channel uses.

        Only the arguments you pass change. Nothing is written when the
        configuration already holds the requested values. A password is sent
        when given, but cannot be verified, because it is never read back.
        After the write the configuration is read again and a mismatch raises
        :class:`RuntimeError`.

        Args:
            default_from: the From header, e.g. ``"FortiSOAR SOC <soc@example.com>"``.
            host: SMTP server host name.
            port: SMTP port (stored as a string, as the Connectors page does).
            use_tls: STARTTLS / TLS on the connection.
            timeout: seconds before the SMTP connection gives up.
            username: SMTP login name.
            password: SMTP password (write-only).

        Raises:
            ValueError: nothing was passed to change.
            RuntimeError: the read-back does not hold the requested values.

        Example::

            client.email_settings.set(default_from="FortiSOAR SOC <soc@example.com>")
        """
        given = {
            "default_from": default_from,
            "host": host,
            "port": None if port is None else str(port),
            "use_tls": use_tls,
            "timeout": timeout,
            "username": username,
        }
        given = {k: v for k, v in given.items() if v is not None}
        if not given and password is None:
            raise ValueError("email_settings.set() needs at least one field to change")

        channel = self._channel()
        row = self._smtp_row(channel)
        current = dict(row.config or {})
        desired = dict(current)
        for name, value in given.items():
            desired[_KEYS[name]] = value
        if password is not None:
            desired["password"] = password

        if desired == current:
            return self._parse(channel, row)

        self.client.connectors.update_configuration(
            _SMTP_CONNECTOR,
            row.config_id,
            desired,
            name=row.name,
            default=bool(row.default),
        )

        after_channel = self._channel()
        after = self._parse(after_channel, self._smtp_row(after_channel))
        for name, value in given.items():
            got = getattr(after, name)
            if got != value:
                raise RuntimeError(f"email {name} did not stick: wanted {value!r}, read {got!r}")
        return after

    # ------------------------------------------------------------- internals
    def _channel(self) -> Any:
        return self.client.rules.get_channel(CHANNEL_NAME)

    def _smtp_row(self, channel: Any) -> Any:
        cfg = channel.config or {}
        config_id = cfg.get("config")
        if not config_id:
            raise ValueError(f"the {CHANNEL_NAME!r} channel has no SMTP configuration")
        if cfg.get("connector") not in (None, _SMTP_CONNECTOR):
            raise ValueError(f"the {CHANNEL_NAME!r} channel uses {cfg.get('connector')!r}, not SMTP")
        page = 1
        while True:
            rows = self.client.connectors.list_configurations(page=page)
            hit = next((r for r in rows if getattr(r, "config_id", None) == config_id), None)
            if hit is not None:
                return hit
            if len(rows) < 100:
                raise ValueError(f"SMTP configuration {config_id!r} not found")
            page += 1

    @staticmethod
    def _parse(channel: Any, row: Any) -> EmailSettings:
        config = row.config or {}
        port = config.get("port")
        timeout = config.get("timeout")
        return EmailSettings(
            channel_uuid=getattr(channel, "uuid", None),
            channel_active=bool(getattr(channel, "is_active", False)),
            smtp_config_id=row.config_id,
            smtp_config_name=row.name or "",
            smtp_config_default=bool(row.default),
            host=config.get("host") or "",
            port="" if port is None else str(port),
            use_tls=bool(config.get("useTLS")),
            timeout=int(timeout) if timeout not in (None, "") else None,
            username=config.get("username") or "",
            default_from=config.get("default_from") or "",
        )
