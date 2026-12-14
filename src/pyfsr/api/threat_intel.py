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

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..client import FortiSOAR

TIM_CONFIG_KEY = "threat-intel-management-configuration"
CONFIGURED = "Configured"
NOT_CONFIGURED = "Not Configured"
DEFAULT_FEED_CONNECTORS = ("fortinet-fortiguard-threat-intelligence",)


@dataclass
class ThreatIntelSetupResult:
    """What :meth:`ThreatIntelAPI.setup` did and found, read back from the box."""

    taxii_enabled: bool | None = None
    feeds: dict[str, Any] = field(default_factory=dict)  # connector -> IngestionSetupResult
    skipped: dict[str, str] = field(default_factory=dict)  # connector -> reason
    status: str | None = None
    dry_run: bool = False

    @property
    def ok(self) -> bool:
        return not self.skipped and (self.dry_run or self.status == CONFIGURED)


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
        or ``None`` when the key does not exist (TIM content not installed).

        Example::

            client.threat_intel.setup_status()  # "Configured" or "Not Configured"
        """
        rec = self._config_record()
        return rec.get("value") if rec else None

    def is_configured(self) -> bool:
        """True when the Feed Configurations page no longer offers the setup wizard.

        Example::

            if not client.threat_intel.is_configured():
                client.threat_intel.setup()
        """
        return self.setup_status() == CONFIGURED

    def mark_configured(self, configured: bool = True) -> str:
        """Set the TIM configuration key to ``"Configured"`` (or back to
        ``"Not Configured"``), read it back, and return the stored value.

        Raises:
            LookupError: the key record does not exist on this box.
            RuntimeError: the read-back does not hold the requested value.

        Example::

            client.threat_intel.mark_configured()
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

    def setup(
        self,
        connectors: list[str] | tuple[str, ...] = DEFAULT_FEED_CONNECTORS,
        *,
        cron: str = "0 */6 * * *",
        taxii: bool | None = True,
        mark_configured: bool = True,
        dry_run: bool = False,
    ) -> ThreatIntelSetupResult:
        """Do what the "Setup Threat Intel Management" wizard does, in one call.

        For each feed connector: set up its data ingestion (ingestion collection,
        active playbooks, a schedule on ``cron``) with
        :meth:`~pyfsr.api.connectors.ConnectorsAPI.data_ingest_wizard`, which also
        repairs what a half-finished UI wizard leaves behind. Then switch the TAXII
        server on (``taxii=True``; ``None`` leaves it) and set the TIM flag so the
        Feed Configurations page stops offering the wizard.

        A connector that is not installed, has no configuration, or whose
        configuration is not healthy is skipped with its reason, and the flag is
        then not set (``result.ok`` is False). ``dry_run`` writes nothing.

        Example::

            result = client.threat_intel.setup(cron="0 */6 * * *")
            print(result.ok, result.status, result.skipped)
        """
        result = ThreatIntelSetupResult(dry_run=dry_run)
        for name in connectors:
            try:
                result.feeds[name] = self.client.connectors.data_ingest_wizard(
                    name, cron=cron, reuse_existing=True, dry_run=dry_run
                )
            except (ValueError, LookupError) as err:
                result.skipped[name] = str(err)
        if taxii is not None and not dry_run:
            result.taxii_enabled = self.client.taxii.set_server_enabled(taxii)
        else:
            result.taxii_enabled = self.client.taxii.server_enabled()
        if mark_configured and not dry_run and not result.skipped:
            result.status = self.mark_configured()
        else:
            result.status = self.setup_status()
        return result
