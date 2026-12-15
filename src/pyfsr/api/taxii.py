"""TAXII 2.1 threat-intel sharing server (``/api/taxii/1``).

Read access to FortiSOAR's TAXII collections -- the discovery descriptor, the
collection list, per-collection manifests, and the STIX objects themselves.
Accessed as ``client.taxii``.

Typed models are returned (:class:`~pyfsr.models.TaxiiDiscovery`,
:class:`~pyfsr.models.TaxiiCollection`, :class:`~pyfsr.models.TaxiiManifest`,
:class:`~pyfsr.models.TaxiiObjectsEnvelope`), but all stay dict-compatible
(``resp["key"]``, ``resp.get(...)``) so existing call sites keep working.

Note the object endpoints return a FortiSOAR-specific ``{totalItems, objects:[]}``
envelope, **not** the standard TAXII 2.1 ``more``/``next`` cursor -- paginate with
``limit`` + ``added_after``. The ``objects`` list is parsed into typed
:class:`~pyfsr.models.StixObject` subclasses when the STIX ``type`` is known
(indicator, malware, threat-actor, ...), falling back to the base
:class:`~pyfsr.models.StixObject` for unknown types.

Two serving shapes parse into the same models: an unpatched appliance (and
FortiSOC cloud) serves the raw ``threat_intel_feeds`` module records --
bare-uuid ``id``, camelCase STIX keys, ``pattern`` set when the record carries
one -- while the appliance-only TAXII 2.1 patch serves proper
``indicator--``-prefixed snake_case STIX objects. The models normalize the
camelCase keys into the typed snake_case fields either way.

Writing to a collection is not done through this API -- FortiSOAR's TAXII
server is read-only (``can_write`` is ``False``). To *publish* a feed, create
a dataset via ``client.system_queries.ensure(module="threat_intel_feeds", ...)``;
a dataset's uuid *is* the TAXII collection id. See
:class:`~pyfsr.models.SystemQuery` and the
``taxii_threat_feed_to_fortigate.py`` example.

Example:
    >>> client = demo_client()
    >>> client.taxii.discovery().title
    'FortiSOAR TAXII Server'
    >>> cols = client.taxii.collections()
    >>> cols[0].id
    'malware-samples'
    >>> env = client.taxii.objects(cols[0].id, limit=50)
    >>> env.total_items
    1
    >>> env.objects[0].type
    'malware'
"""

from __future__ import annotations

from typing import Any

from ..models._taxii import (
    TaxiiCollection,
    TaxiiDiscovery,
    TaxiiManifest,
    TaxiiObjectsEnvelope,
)
from .base import BaseAPI

_BASE = "/api/taxii/1"


class TaxiiAPI(BaseAPI):
    """Read FortiSOAR's TAXII 2.1 collections and STIX objects."""

    def discovery(self) -> TaxiiDiscovery:
        """Fetch the TAXII server descriptor (``GET /api/taxii/1/``).

        Returns title, supported TAXII versions, and the max content length the
        server accepts -- clients call this first to confirm protocol compatibility.

        Example:
            >>> client = demo_client()
            >>> client.taxii.discovery().max_content_length
            10485760
        """
        return TaxiiDiscovery.model_validate(self.client.get(f"{_BASE}/"))

    def collections(self) -> list[TaxiiCollection]:
        """List TAXII collections the caller may see (``GET .../collections``).

        Each entry carries ``id``, ``can_read``/``can_write``, and accepted media
        types. Returns the ``collections`` array as typed
        :class:`~pyfsr.models.TaxiiCollection` objects.

        Example:
            >>> client = demo_client()
            >>> cols = client.taxii.collections()
            >>> [c.id for c in cols]
            ['malware-samples', 'threat-actors']
            >>> cols[0].can_read
            True
        """
        resp = self.client.get(f"{_BASE}/collections") or {}
        if isinstance(resp, dict):
            raw = resp.get("collections") or []
        else:
            raw = resp if isinstance(resp, list) else []
        return [TaxiiCollection.model_validate(c) for c in raw]

    def collection(self, uuid: str) -> TaxiiCollection:
        """Fetch one collection's metadata (``GET .../collections/{uuid}``).

        Example:
            >>> client = demo_client()
            >>> client.taxii.collection("malware-samples").title
            'Malware Samples'
        """
        return TaxiiCollection.model_validate(self.client.get(f"{_BASE}/collections/{uuid}"))

    def manifest(self, uuid: str, *, limit: int | None = None, added_after: str | None = None) -> TaxiiManifest:
        """Fetch a collection manifest -- one entry per object, no bodies.

        ``GET .../collections/{uuid}/manifest``. Cheap "what's new since X" poll:
        each entry has id, date added, version, media type. ``added_after`` is an
        ISO timestamp; ``limit`` caps the page.

        Example:
            >>> client = demo_client()
            >>> manifest = client.taxii.manifest("malware-samples")
            >>> manifest.objects[0].media_type
            'application/stix+json;version=2.1'
        """
        params = _page_params(limit, added_after)
        return TaxiiManifest.model_validate(
            self.client.get(f"{_BASE}/collections/{uuid}/manifest", params=params or None)
        )

    def objects(self, uuid: str, *, limit: int | None = None, added_after: str | None = None) -> TaxiiObjectsEnvelope:
        """Fetch STIX 2.1 objects from a collection.

        ``GET .../collections/{uuid}/objects``. Returns the FortiSOAR
        ``{totalItems, objects: []}`` envelope; paginate with ``limit`` +
        ``added_after`` (there is no TAXII ``more``/``next`` cursor here).
        Objects are parsed into typed :class:`~pyfsr.models.StixObject`
        subclasses (indicator, malware, ...) when the ``type`` is recognized.

        Example:
            >>> client = demo_client()
            >>> env = client.taxii.objects("malware-samples", limit=50)
            >>> env.total_items
            1
            >>> env.objects[0].type
            'malware'
        """
        params = _page_params(limit, added_after)
        return TaxiiObjectsEnvelope.model_validate(
            self.client.get(f"{_BASE}/collections/{uuid}/objects", params=params or None)
        )

    def object(self, uuid: str, stix_id: str) -> TaxiiObjectsEnvelope:
        """Fetch a single STIX object by id.

        ``GET .../collections/{uuid}/objects/{stix_id}`` -- same
        ``{totalItems, objects: []}`` envelope, filtered to the one object.

        .. note::
            Known issue on FSR 7.6.5: this route can return an empty envelope;
            fall back to :meth:`objects` and filter client-side if so.

        Example:
            >>> client = demo_client()
            >>> stix_id = "malware--31b7aa16-6a19-4d5e-9e1a-3a5c9f6a2b40"
            >>> env = client.taxii.object("malware-samples", stix_id)
            >>> env.objects[0].name
            'example-malware'
        """
        return TaxiiObjectsEnvelope.model_validate(self.client.get(f"{_BASE}/collections/{uuid}/objects/{stix_id}"))

    # ------------------------------------------------------------- server switch
    _SERVER_SETTINGS = "TAXII Server Details"

    def server_enabled(self) -> bool:
        """Whether the TAXII server is switched on (Intelligence > Feed Configurations > TAXII Server).

        Example::

            if not client.taxii.server_enabled():
                client.taxii.set_server_enabled(True)
        """
        rec = self.client.system_settings.get_named(self._SERVER_SETTINGS)
        return bool(((rec.public_values or {}).get("status") or {}).get("enabled"))

    def set_server_enabled(self, enabled: bool = True) -> bool:
        """Switch the TAXII server on or off and return the value read back.

        Raises:
            RuntimeError: the read-back does not hold the requested value.

        Example::

            client.taxii.set_server_enabled(True)
        """
        if self.server_enabled() != enabled:
            self.client.system_settings.update_named(self._SERVER_SETTINGS, {"status": {"enabled": enabled}})
        got = self.server_enabled()
        if got != enabled:
            raise RuntimeError(f"TAXII server reads back enabled={got} after setting {enabled}")
        return got


def _page_params(limit: int | None, added_after: str | None) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if limit is not None:
        params["limit"] = limit
    if added_after is not None:
        params["added_after"] = added_after
    return params
