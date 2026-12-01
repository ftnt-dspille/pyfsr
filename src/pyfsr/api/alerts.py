"""The alerts module - ``client.alerts``.

A typed shortcut over :class:`~pyfsr.records.RecordSet` for the alerts module:
create/read/update alerts with friendly picklist values (``severity``,
``status``, ``type``) resolved to IRIs automatically. Reads return raw Hydra
dicts rather than typed models - see :doc:`/guides/records` for the
dict-vs-model distinction and when to reach for each.
"""

from typing import Any

from ..models._generated import Alert
from ..models.base import HydraCollection
from .base import BaseAPI


class AlertsAPI(BaseAPI):
    """Typed shortcut for the alerts module.

    ``client.alerts`` returns the same typed, dict-compatible models as
    ``client.records("alerts")`` (:class:`~pyfsr.models.Alert`,
    :class:`~pyfsr.models.HydraCollection[Alert]`) -- see
    :doc:`/guides/records` for the dict-vs-model distinction.

    >>> client = demo_client()
    >>> alert = client.alerts.get("9f0eb603-ac1e-41c3-b47b-444589beed39")
    >>> (alert["@type"], alert["name"])
    ('Alert', 'Response Capture Test Alert')
    """

    def __init__(self, client):
        """
        Initialize the AlertsAPI.

        Args:
            client: The API client instance used for making requests
        """
        super().__init__(client)
        self.module = "alerts"

    def create(self, *, resolve_picklists: bool = True, **data: Any) -> Alert:
        """
        Create a new alert in FortiSOAR.

        Args:
            resolve_picklists (bool): When True (default), friendly picklist
                values (e.g. ``severity="High"``) are mapped to the IRIs the API
                stores before sending, and picklist fields in the created alert
                come back as friendly values. Pass ``resolve_picklists=False`` to
                skip that (and the metadata lookup it needs) when every value is
                already an IRI.
            **data (Any): Keyword arguments containing alert configuration.
                The following keys are expected:

                - **name** (*str*): Name of the alert.
                - **description** (*str, optional*): Description of the alert.
                - **severity** (*str*): Alert severity level, one of:
                    'Critical', 'High', 'Medium', or 'Low'.
        Returns:
            Alert: The created alert as a typed (dict-compatible) model.

        Example::

            alert = client.alerts.create(
                name="Test Alert",
                description="This is a test alert",
                severity="High",  # friendly picklist value, resolved to its IRI
            )
            print(alert["uuid"])
        """
        if resolve_picklists:
            data = self.client.picklists.resolve_record_fields(self.module, data)
        resp = self.client.post(f"/api/3/{self.module}", data=data)
        return Alert.model_validate(self._resolve_response(resp, resolve_picklists=resolve_picklists))

    def _resolve_response(self, data: dict[str, Any], *, resolve_picklists: bool) -> dict[str, Any]:
        """Map picklist IRIs in a response back to friendly values."""
        if resolve_picklists and isinstance(data, dict):
            return self.client.picklists.reverse_resolve_record_fields(self.module, data)
        return data

    def list(self, params: dict | None = None, *, resolve_picklists: bool = True) -> HydraCollection[Alert]:
        """
        List all alerts with optional filtering.

        Picklist fields (``severity``, ``status``) come back as friendly values
        (``"High"``) by default; pass ``resolve_picklists=False`` to keep the
        raw picklist IRIs.

        .. note::

            This returns the page as a typed (dict-compatible)
            :class:`~pyfsr.models.HydraCollection` envelope: ``page.members``
            lists the :class:`~pyfsr.models.Alert` rows and ``page.total_items``
            the match count, while the wire keys (``page["hydra:member"]``)
            stay reachable. Prefer the modern
            :meth:`client.records("alerts") <pyfsr.client.FortiSOAR.records>`
            surface, which unpacks the envelope and offers ``.first()`` /
            ``.list()`` / iteration::

                from pyfsr import Query

                latest = client.records("alerts").first(
                    Query().sort("createDate", "DESC")
                )

        Args:
            params: Optional query parameters for filtering results
            resolve_picklists: When True (default), map picklist IRIs in the
                returned alerts to friendly values.

        Returns:
            HydraCollection[Alert]: The page of alerts matching the criteria

        Example::

            for alert in client.alerts.list()["hydra:member"]:
                print(alert["name"])
            high = client.alerts.list({"severity": "High"}).members
        """
        resp = self.client.get(f"/api/3/{self.module}", params=params)
        if resolve_picklists and isinstance(resp, dict):
            members = resp.get("hydra:member")
            if isinstance(members, list):
                resp["hydra:member"] = [self._resolve_response(m, resolve_picklists=True) for m in members]
        return HydraCollection[Alert].model_validate(resp)

    def get(self, alert_id: str, *, resolve_picklists: bool = True) -> Alert:
        """
        Get a specific alert by ID.

        Args:
            alert_id: The unique identifier of the alert
            resolve_picklists: When True (default), map picklist IRIs in the
                returned alert to friendly values.

        Returns:
            Alert: The alert as a typed (dict-compatible) model.

        Example::

            alert = client.alerts.get("<alert-uuid>")
            print(alert["name"], alert["severity"])
        """

        resp = self.client.get(f"/api/3/{self.module}/{alert_id}")
        return Alert.model_validate(self._resolve_response(resp, resolve_picklists=resolve_picklists))

    def update(self, alert_id: str, data: dict[str, Any], *, resolve_picklists: bool = True) -> Alert:
        """
        Update an existing alert.

        Args:
            alert_id: The unique identifier of the alert
            data: Updated alert properties
            resolve_picklists: When True (default), friendly picklist values are
                mapped to IRIs before sending, and picklist fields in the
                updated alert come back as friendly values.

        Returns:
            Alert: The updated alert as a typed (dict-compatible) model.

        Examples:
            .. code-block:: python

                client.alerts.update("alert-123", {
                    "severity": "Critical",
                    "description": "Updated description",
                })

        Example::

            client.alerts.update("<alert-uuid>", {"severity": "Critical"})
        """
        if resolve_picklists:
            data = self.client.picklists.resolve_record_fields(self.module, data)
        resp = self.client.put(f"/api/3/{self.module}/{alert_id}", data=data)
        return Alert.model_validate(self._resolve_response(resp, resolve_picklists=resolve_picklists))

    def delete(self, alert_id: str) -> None:
        """
        Delete an alert.

        Args:
            alert_id: The unique identifier of the alert to delete

        Example:
            >>> client = demo_client()
            >>> client.alerts.delete("9f0eb603-ac1e-41c3-b47b-444589beed39")
        """
        self.client.delete(f"/api/3/{self.module}/{alert_id}")
