"""Every public method of an ``*API`` class in ``pyfsr.api`` has a usage example.

The API reference is generated from docstrings, and a method without an example
gives a reader nothing to copy. This guard walks the source (no import, no
server) and fails for any public method whose docstring lacks an
``Example::`` block (or a ``>>>`` doctest).

``ALLOWLIST`` holds the ``file.py:Class.method`` keys still waiting for an
example. It should be empty; when a method gains an example its key must be
removed, and a stale key (method renamed, removed, or already documented) fails
the second test, so the list can only shrink.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

API_DIR = Path(__file__).resolve().parents[2] / "src" / "pyfsr" / "api"

ALLOWLIST: frozenset[str] = frozenset()


def _is_overload(dec: ast.expr) -> bool:
    return (isinstance(dec, ast.Name) and dec.id == "overload") or (
        isinstance(dec, ast.Attribute) and dec.attr == "overload"
    )


def _public_api_methods() -> Iterator[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    for path in sorted(API_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for cls in tree.body:
            if not isinstance(cls, ast.ClassDef) or not cls.name.endswith(("API", "Api")):
                continue
            for node in cls.body:
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or node.name.startswith("_"):
                    continue
                if any(_is_overload(dec) for dec in node.decorator_list):
                    continue  # typing.overload stubs; the implementation carries the docstring
                yield f"{path.name}:{cls.name}.{node.name}", node


def _has_example(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    doc = ast.get_docstring(node) or ""
    if ">>>" in doc:
        return True
    _, marker, block = doc.partition("Example::")
    return bool(marker) and bool(block.strip())


def test_every_public_api_method_has_an_example() -> None:
    missing = [key for key, node in _public_api_methods() if not _has_example(node) and key not in ALLOWLIST]
    assert not missing, (
        "public *API methods without an `Example::` block (add one, or allowlist "
        "the key in tests/unit/test_docstring_examples.py):\n  " + "\n  ".join(missing)
    )


def test_allowlist_entries_are_still_undocumented() -> None:
    methods = dict(_public_api_methods())
    stale = sorted(key for key in ALLOWLIST if key not in methods or _has_example(methods[key]))
    assert not stale, "allowlist entries that no longer need allowlisting (remove them):\n  " + "\n  ".join(stale)
