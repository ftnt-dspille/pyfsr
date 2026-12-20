"""SLA templates and breach finder for the SLA Management pack -- ``client.sla``.

SLA timers are **not** core FortiSOAR: they come from the *SLA Management* solution pack
(Content Hub), which adds the ``sla_template`` module (one row per severity: minutes to
acknowledge and to respond, the status that stops each clock, the status that pauses them),
SLA fields on alerts and incidents, and the playbooks that stamp and check them. This API
reads and writes the templates, computes due dates from them, and finds breached records.

A custom module joins in by carrying ``<module>_ackTime`` / ``<module>_resTime`` /
``<module>_ackTrackedOn`` / ``<module>_resTrackedOn`` fields on ``sla_template`` and the
``slaAck*`` / ``slaResp*`` fields on itself (see ``examples/sla_extend_module.py``).
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any

from ..models import BaseRecord
from ..query import Query
from .base import BaseAPI

__all__ = ["SlaAPI", "TEMPLATE_FIELDS", "BREACH_FIELDS"]

_SEVERITIES = ("Minimal", "Low", "Medium", "High", "Critical")

#: ``sla_template`` field names per module (pack 2.0.0). Any other module uses
#: ``<module>_ackTime`` etc. (the convention ``examples/sla_extend_module.py`` creates).
TEMPLATE_FIELDS: dict[str, dict[str, str]] = {
    "alerts": {
        "ack_minutes": "alertAckTime",
        "resp_minutes": "alertResTime",
        "ack_tracked_on": "alertAckTrackedOn",
        "resp_tracked_on": "alertResTrackedOn",
        "pause_on": "altPauseSLAOn",
    },
    "incidents": {
        "ack_minutes": "ackSlaTime",
        "resp_minutes": "resTime",
        "ack_tracked_on": "slaTrackedOn",
        "resp_tracked_on": "resSlaTrackedOn",
        "pause_on": "incPauseSLAOn",
    },
}

#: Due-date and status fields on the record, per kind. Alerts are the pack's; any other
#: module uses the ``sla*`` fields of ``examples/sla_extend_module.py``.
BREACH_FIELDS: dict[str, dict[str, tuple[str, str]]] = {
    "alerts": {"ack": ("dueBy", "ackSlaStatus"), "resp": ("respDueDate", "respSlaStatus")},
    "incidents": {"ack": ("ackDueDate", "slaState"), "resp": ("resDueBy", "resSla")},
    "_extended": {"ack": ("slaAckDueDate", "slaAckStatus"), "resp": ("slaRespDueDate", "slaRespStatus")},
}


def _template_fields(module: str) -> dict[str, str]:
    if module in TEMPLATE_FIELDS:
        return TEMPLATE_FIELDS[module]
    return {
        "ack_minutes": f"{module}_ackTime",
        "resp_minutes": f"{module}_resTime",
        "ack_tracked_on": f"{module}_ackTrackedOn",
        "resp_tracked_on": f"{module}_resTrackedOn",
    }


class SlaAPI(BaseAPI):
    """SLA templates (``sla_template``) and breach lookups. Accessed as ``client.sla``.

    Example::

        if client.sla.installed():
            client.sla.set_template("Critical", ack_minutes=15, resp_minutes=60)
            ack_due, resp_due = client.sla.due_dates("Critical", created=1797500000)
    """

    def installed(self) -> bool:
        """Is the SLA Management pack installed (does ``sla_template`` exist)?

        Example::

            if client.sla.installed():
                print("SLA Management is installed")
        """
        pack = self.client.content_hub.find_installed_pack("SLA Management")
        return pack is not None

    def _require(self) -> None:
        if not self.installed():
            raise RuntimeError(
                "the SLA Management pack is not installed; install it from Content Hub first "
                "(client.solution_packs.install('sLAManagement', '2.0.0'))"
            )

    def list_templates(self) -> list[BaseRecord]:
        """Every SLA template row (one per severity), picklists as friendly values.

        Example::

            for t in client.sla.list_templates():
                print(t["incSeverity"], t["alertAckTime"], t["alertResTime"])
        """
        self._require()
        return [
            BaseRecord.model_validate(r) for r in self.client.records("sla_template").list(raw=True, limit=200).members
        ]

    def get_template(self, severity: str) -> BaseRecord:
        """The template row for one severity (``Minimal`` .. ``Critical``).

        Raises:
            ValueError: unknown severity, or the box has no row for it.

        Example::

            row = client.sla.get_template("Critical")
            print(row["alertAckTime"], row["alertResTime"])
        """
        if severity not in _SEVERITIES:
            raise ValueError(f"severity must be one of {_SEVERITIES}, got {severity!r}")
        for row in self.list_templates():
            sev = row.get("incSeverity")
            if (sev.get("itemValue") if isinstance(sev, dict) else sev) == severity:
                return row
        raise ValueError(f"no SLA template for severity {severity!r}")

    def set_template(
        self,
        severity: str,
        *,
        module: str = "alerts",
        ack_minutes: int | None = None,
        resp_minutes: int | None = None,
        ack_tracked_on: str | None = None,
        resp_tracked_on: str | None = None,
        pause_on: list[str] | None = None,
    ) -> BaseRecord:
        """Set a module's SLA minutes and tracked statuses on one severity's template.

        ``module`` picks the field family: ``alerts`` and ``incidents`` are the pack's, any
        other module uses ``<module>_ackTime`` etc. Minutes are stored as text; statuses are
        friendly picklist values of the module's status list (``"Investigating"``). Only the
        given values are written, and the row is read back.

        Platform quirk (8.0.1): a field added to ``sla_template`` accepts its first value but can
        ignore later changes, so this raises if the read-back differs.

        Example::

            client.sla.set_template("High", ack_minutes=30, resp_minutes=120,
                                    ack_tracked_on="Investigating", resp_tracked_on="Closed")
        """
        names = _template_fields(module)
        row = self.get_template(severity)
        data: dict[str, Any] = {}
        if ack_minutes is not None:
            data[names["ack_minutes"]] = str(int(ack_minutes))
        if resp_minutes is not None:
            data[names["resp_minutes"]] = str(int(resp_minutes))
        for key, value in (("ack_tracked_on", ack_tracked_on), ("resp_tracked_on", resp_tracked_on)):
            if value is not None:
                data[names[key]] = value
        if pause_on is not None:
            if "pause_on" not in names:
                raise ValueError(f"{module!r} has no pause-on field on sla_template")
            data[names["pause_on"]] = pause_on
        if not data:
            return row
        records = self.client.records("sla_template")
        records.update(row["uuid"], data, raw=True)
        back = records.get(row["uuid"], raw=True)
        bad = {
            k: (v, back.get(k))
            for k, v in data.items()
            if _flat(back.get(k)) != _flat(v) and not (isinstance(v, str) and v.startswith("/api/"))
        }
        if bad:
            raise ValueError(f"SLA template did not keep: {bad} (field=(wanted, stored))")
        return BaseRecord.model_validate(back)

    def minutes(self, severity: str, *, module: str = "alerts") -> tuple[int, int]:
        """``(ack_minutes, resp_minutes)`` the template sets for a severity and module.

        Example::

            ack, resp = client.sla.minutes("High", module="incidents")
        """
        names = _template_fields(module)
        row = self.get_template(severity)
        return int(row.get(names["ack_minutes"]) or 0), int(row.get(names["resp_minutes"]) or 0)

    def due_dates(self, severity: str, *, created: Any, module: str = "alerts") -> tuple[int, int]:
        """``(ack_due, resp_due)`` epoch seconds: created + the template's minutes.

        This is the pack's rule without business hours or holidays (those need the SLA
        Calculator connector).

        Example::

            ack_due, resp_due = client.sla.due_dates("Critical", created=alert["createDate"])
        """
        ack, resp = self.minutes(severity, module=module)
        base = float(created)
        return int(base + ack * 60), int(base + resp * 60)

    def breached(
        self, module: str = "alerts", kind: str = "ack", *, fields: tuple[str, str] | None = None
    ) -> list[BaseRecord]:
        """Records whose ack or response due date has passed while still ``Awaiting Action``.

        The filter runs server-side (no 30-row cap). ``fields`` is ``(due_field, status_field)``;
        it defaults to the pack's alert fields, or ``slaAck*``/``slaResp*`` for any other
        module.

        Example::

            for alert in client.sla.breached("alerts", "resp"):
                print(alert["uuid"])
        """
        if kind not in ("ack", "resp"):
            raise ValueError("kind must be 'ack' or 'resp'")
        if fields is None:
            fields = BREACH_FIELDS.get(module, BREACH_FIELDS["_extended"])[kind]
        due, status = fields
        # the due fields are epoch datetimes but only an ISO-8601 string filters (an epoch number is a 500)
        now_iso = datetime.fromtimestamp(time.time(), timezone.utc).isoformat()
        query = Query().eq(f"{status}.itemValue", "Awaiting Action").lt(due, now_iso)
        return [BaseRecord.model_validate(r) for r in self.client.records(module).iterate(query, raw=True)]

    def mark_missed(
        self, module: str, record: str, kind: str = "ack", *, fields: tuple[str, str] | None = None
    ) -> BaseRecord:
        """Set a record's ack or response SLA status to ``Missed`` (the breach step).

        Example::

            client.sla.mark_missed("alerts", alert_uuid, "ack")
        """
        if fields is None:
            fields = BREACH_FIELDS.get(module, BREACH_FIELDS["_extended"])[kind]
        return BaseRecord.model_validate(self.client.records(module).update(record, {fields[1]: "Missed"}, raw=True))


def _flat(value: Any) -> Any:
    if isinstance(value, dict):
        return value.get("itemValue", value.get("@id"))
    if isinstance(value, list):
        return sorted(str(_flat(v)) for v in value)
    return str(value) if value is not None else None
