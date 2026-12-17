"""The API coverage matrix: the route matcher, and the committed docs match the generator.

``tools/api_coverage.py`` reads the pyfsr source (no network) and the curated catalogue; these
tests pin the matcher's rules and fail when ``docs/api-coverage.{json,md}`` are stale.
"""

import importlib.util
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("api_coverage", REPO / "tools" / "api_coverage.py")
api_coverage = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(api_coverage)


@pytest.mark.parametrize(
    ("endpoint", "op", "code", "expected"),
    [
        ("/api/3/alerts/{uuid}", "GET", "/api/3/*/*", True),
        ("/api/3/alerts/{uuid}", "GET", "/api/3/alerts/*", True),
        ("/api/3/alerts/{uuid}", "GET", "/api/3/incidents/*", False),
        ("/api/3/alerts/{uuid}", "GET", "/api/3/alerts", False),
        ("/api/rule/api/rules/{uuid}/", "PUT", "GET /api/rule/api/rules/*/", False),
        ("/api/rule/api/rules/{uuid}/", "GET", "GET /api/rule/api/rules/*/", True),
        ("/api/wf/api/workflows/{pk}/start/", "POST", "/api/wf/api/workflows/*/start", True),
    ],
)
def test_path_matches(endpoint, op, code, expected):
    assert api_coverage.path_matches(endpoint, op, code) is expected


def test_collection_wide_routes_are_generic():
    assert api_coverage._is_generic("/api/3/*")
    assert api_coverage._is_generic("/api/query/*")
    assert api_coverage._is_generic("/api/3/*/*")
    assert not api_coverage._is_generic("/api/3/picklists")
    # a literal suffix is a named capability, not the generic CRUD route
    assert not api_coverage._is_generic("/api/3/*/*/owners/query")


def test_collection_wide_catalogue_row_is_not_named_coverage():
    # A named collection method reaching a {collection} row is generic reach, not coverage.
    surface = {"fsr.agents.create": {"paths": ["/api/3/agents/*"], "summary": ""}}
    named, generic = api_coverage._match_methods("PUT", "/api/3/{collection}/{uuid}", surface)
    assert named == []
    assert generic == ["fsr.agents.create"]


def test_committed_docs_match_the_generator():
    assert api_coverage.main(["--check"]) == 0
