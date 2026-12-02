"""Every `````yaml`` block in the playbook YAML reference compiles.

``docs/source/guides/playbook-yaml-reference.md`` is the authoring contract: an
LLM (or a human) copies its blocks verbatim. A block that stops compiling is a
silent docs regression, so this test compiles each fenced block on every CI
run -- no network, no appliance: :func:`pyfsr.authoring.compile_playbook_yaml`
resolves the stable token set against the packaged slim catalog.

Shape of the harness:

* a block that already carries the full envelope (a ``collection:`` mapping)
  compiles verbatim;
* any other block is a *fragment* (step items excerpted from a collection), so
  each top-level item becomes its own playbook behind a synthetic ``start``
  step -- a reference doc shows independent examples, and wiring them into one
  flow would fabricate obligations the doc does not state;
* excerpt artifacts are stubbed and the compile retried: a ``next:`` target the
  excerpt does not show, a jinja reference to a step shown in another section,
  and a ``workflow_reference`` target playbook defined elsewhere each get a
  minimal stand-in. Whatever the block *actually shows* is still validated.

Two-tier outcome:

* codes naming **per-install catalog knowledge** (connector names, modules,
  picklist values, operation params -- the slim catalog cannot know them)
  SKIP with that reason, so they stay visible in CI without failing it;
* every other code (``unknown_step_type``, ``unknown_shape*``, malformed YAML,
  structural errors) FAILs -- those are doc bugs regardless of box.

Set ``PYFSR_TEST_CATALOG_DB`` to a warmed reference DB (the
``~/.cache/pyfsr`` catalog cache) for a strict diagnostic pass: skips become
hard failures there. A strict failure is either a doc bug or a token that
particular appliance lacks (connectors/operations vary per box) -- cross-check
the guide before editing either side.
"""

from __future__ import annotations

import os
import re
import textwrap
from pathlib import Path

import pytest
import yaml

from pyfsr.authoring import PlaybooksExtraNotInstalled, compile_playbook_yaml

REFERENCE = Path(__file__).resolve().parents[2] / "docs" / "source" / "guides" / "playbook-yaml-reference.md"

# Codes whose resolution needs the LIVE appliance catalog (teams, picklists,
# connectors, operations, module/field names). The packaged slim catalog cannot
# resolve them offline; a block failing ONLY on these is skipped, not failed.
PER_INSTALL_CODES = frozenset(
    {
        "unknown_param",
        "unknown_tokens",
        "unknown_connector",
        "unknown_connector_config",
        "unknown_config",
        "unknown_operation",
        "unknown_module",
        "unknown_picklist",
        "unknown_playbook",
        "unknown_field",
        "unknown_fields",
        "unknown_filter",
        "unknown_filter_field",
        "unknown_sort_field",
        "unknown_record",
        "unknown_record_field",
    }
)

# Step types that ARE triggers: a fragment item starting with one of these must
# not get a synthetic start step before it (that would be two triggers in one
# playbook).
_TRIGGER_PREFIXES = ("start", "api_endpoint")


def _blocks() -> list[tuple[str, str]]:
    """(heading, yaml text) for every `````yaml`` fence, in document order."""
    if not REFERENCE.exists():
        return []
    blocks: list[tuple[str, str]] = []
    heading = ""
    inside = False
    buf: list[str] = []
    for line in REFERENCE.read_text(encoding="utf-8").splitlines():
        if line.startswith("## ") or line.startswith("### "):
            heading = line.lstrip("#").strip()
        if line.startswith("```yaml"):
            inside, buf = True, []
            continue
        if inside and line.startswith("```"):
            blocks.append((heading, "\n".join(buf)))
            inside = False
            continue
        if inside:
            buf.append(line)
    return blocks


def _slug(heading: str, text: str) -> str:
    """A readable pytest id: the section plus the first step/type in the block."""
    step = next((ln.strip() for ln in text.splitlines() if re.match(r"\s*-\s+name:", ln)), "")
    return f"{heading[:40]} {step[:30]}".strip().replace(" ", "-")[:70]


BLOCKS = [(_slug(h, t), h, t) for h, t in _blocks()]


def _wrap(items: list[dict]) -> dict:
    """A fragment as a collection: one playbook per top-level step item."""
    playbooks = []
    for i, item in enumerate(items):
        name = item.get("name") if isinstance(item, dict) else None
        dtype = str(item.get("type", "")) if isinstance(item, dict) else ""
        steps: list[dict] = []
        if name and not dtype.startswith(_TRIGGER_PREFIXES):
            steps.append({"name": "Start", "type": "start", "next": name})
        steps.append(item if isinstance(item, dict) else {"name": f"Item {i}", "type": "delay"})
        playbooks.append({"name": f"Snippet {i}: {name or i}", "is_active": False, "steps": steps})
    return {
        "collection": "Doc Snippet",
        "description": "Compiled from the playbook YAML reference",
        "playbooks": playbooks,
    }


def _apply_stub(wrapper: dict, blocking: list[dict]) -> bool:
    """Patch the wrapper for one excerpt artifact; True if anything was patched."""
    playbooks = wrapper["playbooks"]
    for d in blocking:
        msg, path = d.get("message", ""), str(d.get("path") or "")
        m = re.search(r"playbooks\[(\d+)\]", path)
        idx = int(m.group(1)) if m else None
        m = re.search(r"(?:step\.next|branch target) '([^']*)' does not match any step id", msg)
        if m and idx is not None:
            playbooks[idx]["steps"].append({"name": m.group(1), "type": "delay", "seconds": 0})
            return True
        m = re.search(r"no step with jinja-key '([A-Za-z0-9_]+)' in this playbook", msg)
        if m and idx is not None:
            steps = playbooks[idx]["steps"]
            # The referenced step must run BEFORE the referrer in every path, so
            # the stub goes at the head of the chain, not appended at the end.
            stub = {"name": m.group(1), "type": "delay", "seconds": 0}
            if steps and steps[0].get("type") == "start" and steps[0].get("name") == "Start":
                head_target = steps[0].get("next")
                steps[0]["next"] = stub["name"]
                stub["next"] = head_target
                steps.insert(1, stub)
                return True
            return False  # trigger-headed playbook: nothing can front-run it
        m = re.search(r"target playbook '([^']+)' is not in this YAML", msg)
        if m:
            playbooks.append({"name": m.group(1), "is_active": False, "steps": [{"name": "Start", "type": "start"}]})
            return True
    return False


def _compile_doc_block(text: str):
    """Compile one doc block, stubbing excerpt artifacts and retrying."""
    db_path = os.environ.get("PYFSR_TEST_CATALOG_DB") or None
    text = textwrap.dedent(text)
    try:
        parsed = yaml.safe_load(text)
    except yaml.YAMLError:
        parsed = None
    if isinstance(parsed, dict):  # a full collection envelope: compile verbatim
        return compile_playbook_yaml(text, db_path=db_path)
    if isinstance(parsed, list) and parsed and all(isinstance(it, dict) for it in parsed):
        wrapper = _wrap(parsed)
        result = None
        for _ in range(5):
            result = compile_playbook_yaml(yaml.safe_dump(wrapper, sort_keys=False), db_path=db_path)
            if result.ok or not _apply_stub(wrapper, result.blocking):
                return result
        return result
    # Unparseable or exotic: compile verbatim so the compiler's own parse error
    # surfaces (a fence that does not parse is a doc bug, not a harness gap).
    return compile_playbook_yaml(text, db_path=db_path)


@pytest.mark.skipif(not BLOCKS, reason="the YAML reference is not present (wheel checkout?)")
@pytest.mark.parametrize("block", BLOCKS, ids=[b[0] for b in BLOCKS])
def test_yaml_reference_block_compiles(block: tuple[str, str, str]) -> None:
    _id, heading, text = block
    try:
        result = _compile_doc_block(text)
    except PlaybooksExtraNotInstalled:
        # The test-no-extras CI job installs pyfsr without the playbooks extra;
        # the compiler is a per-install dependency, not a doc property.
        pytest.skip("the playbook compiler (pyfsr[playbooks]) is not installed")
    strict = bool(os.environ.get("PYFSR_TEST_CATALOG_DB"))
    codes = {d.get("code") for d in result.blocking}
    if not strict and codes and codes <= PER_INSTALL_CODES | {"unknown_next_step"}:
        pytest.skip(
            f"resolves only against a live appliance catalog ({', '.join(sorted(codes))}); "
            "set PYFSR_TEST_CATALOG_DB to a warmed reference DB for the strict pass"
        )
    assert result.ok, f"the YAML block under {heading!r} does not compile: {[str(d) for d in result.blocking][:3]}"


def test_yaml_reference_has_blocks() -> None:
    """The extractor must keep finding the guide's blocks (guards refactors)."""
    assert len(BLOCKS) >= 20, f"only {len(BLOCKS)} yaml blocks found in {REFERENCE}"
