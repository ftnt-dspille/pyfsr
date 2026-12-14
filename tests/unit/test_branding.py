import copy

import pytest

from pyfsr.api.branding import BrandingAPI


class _Settings:
    """Fake root SystemSettings: update() deep-merges the patch into private values, like the server."""

    def __init__(self, branding):
        self.private = {"authentication": {"sitekey": "k", "branding": copy.deepcopy(branding)}}
        self.patches = []

    def get_root(self):
        return _Root(self.private)

    def update(self, public_values_patch=None, *, private_values_patch=None):
        self.patches.append(private_values_patch)
        _merge(self.private, private_values_patch)


class _Root:
    def __init__(self, private):
        self.private_values = private


def _merge(base, patch):
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v


class _Client:
    def __init__(self, branding):
        self.system_settings = _Settings(branding)


BRANDING = {
    "dark": {"largeLogo": "data:image/png;base64,AAA", "smallLogo": "data:image/png;base64,BBB"},
    "light": {"largeLogo": "data:image/png;base64,AAA", "smallLogo": "data:image/png;base64,BBB"},
    "favicon": "data:image/vnd.microsoft.icon;base64,CCC",
    "product": {"companyName": "Fortinet", "productName": "FortiSOAR<sup>TM</sup>", "allowCompanyBranding": True},
}


def test_get_reads_text_fields_and_logo_presence_only():
    api = BrandingAPI(_Client(BRANDING))
    b = api.get()
    assert b.company_name == "Fortinet" and b.product_name == "FortiSOAR<sup>TM</sup>"
    assert b.has_large_logo and b.has_small_logo and b.has_favicon


def test_set_patches_only_the_product_block_and_reads_back():
    c = _Client(BRANDING)
    api = BrandingAPI(c)
    b = api.set(company_name="Example Co")
    assert c.system_settings.patches == [{"authentication": {"branding": {"product": {"companyName": "Example Co"}}}}]
    assert b.company_name == "Example Co" and b.product_name == "FortiSOAR<sup>TM</sup>"
    assert c.system_settings.private["authentication"]["sitekey"] == "k"


def test_set_is_a_no_op_when_already_set():
    c = _Client(BRANDING)
    BrandingAPI(c).set(company_name="Fortinet", product_name="FortiSOAR<sup>TM</sup>")
    assert c.system_settings.patches == []


def test_set_raises_when_the_name_does_not_read_back():
    c = _Client(BRANDING)
    c.system_settings.update = lambda *a, **k: None  # server ignores the write
    with pytest.raises(RuntimeError, match="companyName"):
        BrandingAPI(c).set(company_name="Other")


def test_set_needs_a_name():
    with pytest.raises(ValueError):
        BrandingAPI(_Client(BRANDING)).set()
