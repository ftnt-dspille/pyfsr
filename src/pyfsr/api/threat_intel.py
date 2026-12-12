"""Threat Intel Management (TIM) setup state.

Accessed as ``client.threat_intel``.

The Intelligence > Feed Configurations page shows the "Setup Threat Intel
Management" wizard until TIM is configured. The page decides that from one
record in the ``keys`` module: ``key == "threat-intel-management-configuration"``
with ``value == "Configured"`` (``"Not Configured"`` until then). Its
``jSONValue`` holds the TIM options (feed-to-indicator linking, unstructured
feeds and so on) and is left as it is.

Feed ingestion itself is set up per connector with
:meth:`pyfsr.api.connectors.ConnectorsAPI.data_ingest_wizard`; this API only
reads and sets the flag the wizard's Finish step sets.

Example:
    >>> client.threat_intel.setup_status()          # doctest: +SKIP
    'Not Configured'
    >>> client.threat_intel.mark_configured()        # doctest: +SKIP
    'Configured'
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..client import FortiSOAR

TIM_CONFIG_KEY = "threat-intel-management-configuration"
CONFIGURED = "Configured"
NOT_CONFIGURED = "Not Configured"


class ThreatIntelAPI:
    """Threat Intel Management setup flag (``client.threat_intel``)."""

    def __init__(self, client: FortiSOAR) -> None:
        self.client = client

    def _config_record(self) -> dict[str, Any] | None:
        query = {"logic": "AND", "filters": [{"field": "key", "operator": "eq", "value": TIM_CONFIG_KEY}]}
        page = self.client.records("keys").query(query, raw=True)
        members = page.get("hydra:member", []) if isinstance(page, dict) else list(page)
        return members[0] if members else None

    def setup_status(self) -> str | None:
        """The TIM configuration key's value: ``"Configured"``, ``"Not Configured"``,
        or ``None`` when the key does not exist (TIM content not installed)."""
        rec = self._config_record()
        return rec.get("value") if rec else None

    def is_configured(self) -> bool:
        """True when the Feed Configurations page no longer offers the setup wizard."""
        return self.setup_status() == CONFIGURED

    def mark_configured(self, configured: bool = True) -> str:
        """Set the TIM configuration key to ``"Configured"`` (or back to
        ``"Not Configured"``), read it back, and return the stored value.

        Raises:
            LookupError: the key record does not exist on this box.
            RuntimeError: the read-back does not hold the requested value.
        """
        rec = self._config_record()
        if rec is None:
            raise LookupError(
                f"no {TIM_CONFIG_KEY!r} record in the keys module (is Threat Intel Management installed?)"
            )
        want = CONFIGURED if configured else NOT_CONFIGURED
        if rec.get("value") != want:
            self.client.records("keys").update(rec.get("uuid") or rec["@id"].rsplit("/", 1)[-1], {"value": want})
        got = self.setup_status()
        if got != want:
            raise RuntimeError(f"{TIM_CONFIG_KEY!r} reads back {got!r} after setting {want!r}")
        return got
