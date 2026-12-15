"""Branding: product name and company name (``client.branding``).

Application Builder > Branding keeps its values in the root ``SystemSettings``
record, under ``privateValues.authentication.branding`` (the UI saves the whole
block with a PUT on the root record). The text fields are typed here:

* ``product.productName`` (shown as the product name, e.g. ``FortiSOAR<sup>TM</sup>``)
* ``product.companyName``

Logos (``largeLogo``/``smallLogo`` for the dark and light themes), the favicon
and the login slides are base64 blobs that the UI uploads. They are reported
as present or absent only; this module does not write them.

Example:
    >>> client.branding.get().company_name            # doctest: +SKIP
    'Fortinet'
    >>> client.branding.set(company_name="Example Co")  # doctest: +SKIP
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..client import FortiSOAR


@dataclass(frozen=True)
class Branding:
    """The branding values the Application Builder > Branding page shows."""

    product_name: str | None = None
    company_name: str | None = None
    powered_by_name: str | None = None
    powered_by_text: str | None = None
    allow_company_branding: bool | None = None
    has_large_logo: bool = False
    has_small_logo: bool = False
    has_favicon: bool = False


def _block(root_private: dict[str, Any] | None) -> dict[str, Any]:
    auth = (root_private or {}).get("authentication") or {}
    return auth.get("branding") or {}


class BrandingAPI:
    """Read and set the product and company name (``client.branding``)."""

    def __init__(self, client: FortiSOAR) -> None:
        self.client = client

    def get(self) -> Branding:
        """Read the branding block from the root system settings record.

        Example::

            client.branding.get().company_name   # e.g. 'Fortinet'
        """
        root = self.client.system_settings.get_root()
        block = _block(root.private_values)
        product = block.get("product") or {}
        return Branding(
            product_name=product.get("productName"),
            company_name=product.get("companyName"),
            powered_by_name=product.get("poweredByName"),
            powered_by_text=product.get("poweredByText"),
            allow_company_branding=product.get("allowCompanyBranding"),
            has_large_logo=bool(block.get("dark", {}).get("largeLogo") or block.get("light", {}).get("largeLogo")),
            has_small_logo=bool(block.get("dark", {}).get("smallLogo") or block.get("light", {}).get("smallLogo")),
            has_favicon=bool(block.get("favicon")),
        )

    def set(self, *, product_name: str | None = None, company_name: str | None = None) -> Branding:
        """Set the product and/or company name, read them back, and return the branding.

        Values that already match are not written. Raises ``ValueError`` when
        neither name is given and ``RuntimeError`` when a name does not read
        back as set.

        Example:
            >>> client.branding.set(product_name="FortiSOAR<sup>TM</sup>")  # doctest: +SKIP
        """
        product_patch: dict[str, str] = {}
        if product_name is not None:
            product_patch["productName"] = product_name
        if company_name is not None:
            product_patch["companyName"] = company_name
        if not product_patch:
            raise ValueError("branding.set() needs product_name or company_name")

        current = self.get()
        current_values = {"productName": current.product_name, "companyName": current.company_name}
        changed = {k: v for k, v in product_patch.items() if current_values[k] != v}
        if changed:
            patch = {"authentication": {"branding": {"product": changed}}}
            self.client.system_settings.update(private_values_patch=patch)

        stored = self.get()
        read_back = {"productName": stored.product_name, "companyName": stored.company_name}
        for key, value in product_patch.items():
            if read_back[key] != value:
                raise RuntimeError(f"branding {key!r} reads back {read_back[key]!r} after setting {value!r}")
        return stored
