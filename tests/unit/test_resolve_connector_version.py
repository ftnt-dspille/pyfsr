import pytest

from pyfsr.api.agents import resolve_connector_version


class _Catalog:
    def __init__(self, rows):
        self.rows, self.calls = rows, 0

    def get(self, path, params=None):
        self.calls += 1
        return {"data": self.rows}


ROWS = [
    {"name": "x", "version": "latest"},  # placeholder row left by a failed agent install
    {"name": "x", "version": "3.7.2"},
    {"name": "x", "version": "3.10.0"},
    {"name": "y", "version": "9.9.9"},
]


def test_numeric_version_passes_through_without_a_request():
    c = _Catalog(ROWS)
    assert resolve_connector_version(c, "x", "1.2.3") == "1.2.3"
    assert c.calls == 0


@pytest.mark.parametrize("v", [None, "", "latest"])
def test_latest_resolves_to_highest_numeric_catalog_version(v):
    assert resolve_connector_version(_Catalog(ROWS), "x", v) == "3.10.0"


def test_other_strings_are_refused():
    with pytest.raises(ValueError, match="numeric"):
        resolve_connector_version(_Catalog(ROWS), "x", "newest")


def test_only_placeholders_in_catalog_is_an_error():
    with pytest.raises(ValueError, match="no numeric version"):
        resolve_connector_version(_Catalog([{"name": "x", "version": "latest"}]), "x")
