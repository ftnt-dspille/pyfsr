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

ALLOWLIST: frozenset[str] = frozenset(
    {
        "manual_input.py:ManualInputAPI.approve",
        "manual_input.py:ManualInputAPI.count",
        "manual_input.py:ManualInputAPI.pending_for_pk",
        "manual_input.py:ManualInputAPI.pending_for_record",
        "manual_input.py:ManualInputAPI.reject",
        "playbooks.py:PlaybooksAPI.child_runs",
        "playbooks.py:PlaybooksAPI.clear_step_timeout",
        "playbooks.py:PlaybooksAPI.clone",
        "playbooks.py:PlaybooksAPI.create_playbook",
        "playbooks.py:PlaybooksAPI.create_playbooks",
        "playbooks.py:PlaybooksAPI.delete",
        "playbooks.py:PlaybooksAPI.delete_version",
        "playbooks.py:PlaybooksAPI.diagnose_run",
        "playbooks.py:PlaybooksAPI.ensure_active",
        "playbooks.py:PlaybooksAPI.find",
        "playbooks.py:PlaybooksAPI.find_by_route",
        "playbooks.py:PlaybooksAPI.find_by_trigger_type",
        "playbooks.py:PlaybooksAPI.find_referencing",
        "playbooks.py:PlaybooksAPI.find_using_connector",
        "playbooks.py:PlaybooksAPI.find_with_step_type",
        "playbooks.py:PlaybooksAPI.get_definition",
        "playbooks.py:PlaybooksAPI.has_async_children",
        "playbooks.py:PlaybooksAPI.historical_steps",
        "playbooks.py:PlaybooksAPI.list",
        "playbooks.py:PlaybooksAPI.manual_inputs",
        "playbooks.py:PlaybooksAPI.match_across",
        "playbooks.py:PlaybooksAPI.query",
        "playbooks.py:PlaybooksAPI.resolve_iri",
        "playbooks.py:PlaybooksAPI.retrieve_manual_input",
        "playbooks.py:PlaybooksAPI.run_env",
        "playbooks.py:PlaybooksAPI.run_failure",
        "playbooks.py:PlaybooksAPI.search_executions",
        "playbooks.py:PlaybooksAPI.set_step_timeout",
        "playbooks.py:PlaybooksAPI.status",
        "playbooks.py:PlaybooksAPI.step_status",
        "playbooks.py:PlaybooksAPI.step_timeline",
        "playbooks.py:PlaybooksAPI.terminate",
        "playbooks.py:PlaybooksAPI.trigger",
        "playbooks.py:PlaybooksAPI.update",
        "playbooks.py:PlaybooksAPI.update_manual_input",
        "playbooks.py:PlaybooksAPI.upsert_playbooks",
        "playbooks.py:PlaybooksAPI.wait",
    }
)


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
