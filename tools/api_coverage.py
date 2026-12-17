"""Regenerate the FortiSOAR API coverage matrix (docs/api-coverage.json + docs/api-coverage.md).

The FortiSOAR side is a curated catalogue in ``docs/api-coverage.json``: one entry per
documented endpoint, with its source (the 8.0.1 API guide, soardocs, a box's hydra entrypoint,
or ``unverified``). This script fills in the pyfsr side from the code: it walks every public
method on the client's API groups (``pyfsr.api_index.index()``), reads the URL paths each method
builds (string literals and f-strings, following ``self._helper()`` calls inside the same class),
and matches them to the catalogue, ``tools/api_coverage_catalog.json`` (edited by hand). The
two outputs are generated. Re-run after adding a method::

    uv run python tools/api_coverage.py            # rewrite both docs files
    uv run python tools/api_coverage.py --check    # exit 1 if the committed files are stale

It never touches a box: the matrix is a static read of the source plus the catalogue.
"""

from __future__ import annotations

import argparse
import ast
import inspect
import json
import re
import sys
import textwrap
from collections import defaultdict
from functools import cache
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
CATALOG = REPO / "tools" / "api_coverage_catalog.json"  # the FortiSOAR side, curated (input)
OUTPUT_JSON = REPO / "docs" / "api-coverage.json"  # generated
MATRIX = REPO / "docs" / "api-coverage.md"  # generated

_PATH_RE = re.compile(r"^/(api|auth)(/|$)")
_PATH_SHAPE = re.compile(r"^/(api|auth)(/[^\s]*)?$")
_PLACEHOLDER = "*"


def _norm(path: str) -> str:
    """Canonical form: no query string, no trailing slash, every placeholder is ``*``.

    A leading ``VERB `` is kept (``GET /api/...``) when a hint names one.
    """
    verb = ""
    m = re.match(r"^(GET|POST|PUT|PATCH|DELETE) (.*)$", path)
    if m:
        verb, path = m.group(1) + " ", m.group(2)
    path = path.split("?", 1)[0]
    path = re.sub(r"<[^>/]+>|\{[^}/]*\}", _PLACEHOLDER, path)
    path = re.sub(r"\\\{|\\\}", "", path)
    return verb + (path.rstrip("/") or "/")


def _docstring_ids(node: ast.AST) -> set[int]:
    """ids of the docstring constants, which document a route but do not build one."""
    ids: set[int] = set()
    for sub in ast.walk(node):
        if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)):
            body = sub.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                ids.add(id(body[0].value))
    return ids


def _literal_paths(node: ast.AST) -> list[str]:
    """Every URL-looking string a node builds; f-string holes become ``*``."""
    out: list[str] = []
    skip = _docstring_ids(node)
    for sub in ast.walk(node):
        if id(sub) in skip:
            continue
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str) and _PATH_SHAPE.match(sub.value):
            out.append(sub.value)
        elif isinstance(sub, ast.JoinedStr):
            text = "".join(part.value if isinstance(part, ast.Constant) else "{x}" for part in sub.values)
            if _PATH_RE.match(text) and not re.search(r"\s", text):
                out.append(text)
    return out


@cache
def _module_ast(modname: str) -> tuple[dict[str, str], dict[str, ast.FunctionDef]]:
    """Top-level string constants and functions of a module, so a path held in a
    constant (``_SYSLOG = "/api/..."``) or built by a module helper still counts."""
    mod = sys.modules[modname]
    tree = ast.parse(Path(inspect.getsourcefile(mod)).read_text())
    consts: dict[str, str] = {}
    funcs: dict[str, ast.FunctionDef] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    consts[tgt.id] = node.value.value
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            funcs[node.name] = node
    return consts, funcs


class _Ctx:
    """Name resolution for one class: its module's constants and helpers, plus class constants."""

    def __init__(self, cls: type, methods: dict[str, ast.FunctionDef]):
        self.consts, self.funcs = _module_ast(cls.__module__)
        self.methods = methods
        tree = ast.parse(textwrap.dedent(inspect.getsource(cls)))
        cdef = next(n for n in tree.body if isinstance(n, ast.ClassDef))
        for node in cdef.body:
            if (
                isinstance(node, ast.Assign)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        self.consts[tgt.id] = node.value.value


def _docstring_ids(node: ast.AST) -> set[int]:
    """ids of the docstring constants, which document a route but do not build one."""
    ids: set[int] = set()
    for sub in ast.walk(node):
        if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)):
            body = sub.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                ids.add(id(body[0].value))
    return ids


def _literal_paths(node: ast.AST, ctx: _Ctx) -> list[str]:
    """Every URL-looking string a node builds; f-string holes become ``*``, names resolve to constants."""
    out: list[str] = []
    skip = _docstring_ids(node)
    for sub in ast.walk(node):
        if id(sub) in skip:
            continue
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str) and _PATH_SHAPE.match(sub.value):
            out.append(sub.value)
        elif isinstance(sub, ast.Name) and sub.id in ctx.consts and _PATH_SHAPE.match(ctx.consts[sub.id]):
            out.append(ctx.consts[sub.id])
        elif (
            isinstance(sub, ast.Attribute)
            and isinstance(sub.value, ast.Name)
            and sub.value.id == "self"
            and sub.attr in ctx.consts
            and _PATH_SHAPE.match(ctx.consts[sub.attr])
        ):
            out.append(ctx.consts[sub.attr])
        elif isinstance(sub, ast.JoinedStr):
            parts = []
            for part in sub.values:
                if isinstance(part, ast.Constant):
                    parts.append(part.value)
                elif (
                    isinstance(part, ast.FormattedValue)
                    and isinstance(part.value, ast.Name)
                    and part.value.id in ctx.consts
                ):
                    parts.append(ctx.consts[part.value.id])
                elif (
                    isinstance(part, ast.FormattedValue)
                    and isinstance(part.value, ast.Attribute)
                    and isinstance(part.value.value, ast.Name)
                    and part.value.value.id == "self"
                    and part.value.attr in ctx.consts
                ):
                    parts.append(ctx.consts[part.value.attr])
                else:
                    parts.append("{x}")
            text = "".join(parts)
            if _PATH_RE.match(text) and not re.search(r"\s", text):
                out.append(text)
    return out


def _calls(fn: ast.AST) -> tuple[set[str], set[str]]:
    """Names of ``self.<m>(...)`` calls and of bare ``<f>(...)`` calls inside a function."""
    selfs, bare = set(), set()
    for sub in ast.walk(fn):
        if isinstance(sub, ast.Call):
            if (
                isinstance(sub.func, ast.Attribute)
                and isinstance(sub.func.value, ast.Name)
                and sub.func.value.id == "self"
            ):
                selfs.add(sub.func.attr)
            elif isinstance(sub.func, ast.Name):
                bare.add(sub.func.id)
    return selfs, bare


def _paths_for(ctx: _Ctx, fn: ast.AST, seen: set[str]) -> set[str]:
    """Paths a method builds, following ``self.<helper>()`` in the class and module-level helpers."""
    found = set(_literal_paths(fn, ctx))
    selfs, bare = _calls(fn)
    for name in selfs:
        if name in ctx.methods and name not in seen:
            seen.add(name)
            found |= _paths_for(ctx, ctx.methods[name], seen)
    for name in bare:
        if name in ctx.funcs and name not in seen:
            seen.add(name)
            found |= _paths_for(ctx, ctx.funcs[name], seen)
    return found


def _class_methods(cls: type) -> dict[str, ast.FunctionDef]:
    tree = ast.parse(textwrap.dedent(inspect.getsource(cls)))
    cdef = next(n for n in tree.body if isinstance(n, ast.ClassDef))
    return {n.name: n for n in cdef.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}


# Routes a method builds at run time from a parameter, which the scanner cannot follow
# (``f"{root}{subpath}"``). Keep each entry in step with its method; a stale entry shows up as a
# coverage change in the matrix.
RUNTIME_PATHS: dict[str, list[str]] = {
    "fsr.rules.list_delivery_rules": ["GET /api/rule/api/rules/"],
    "fsr.rules.get_delivery_rule": ["GET /api/rule/api/rules/*/"],
    "fsr.rules.list_channels": ["GET /api/rule/api/channel/"],
    "fsr.rules.get_channel": ["GET /api/rule/api/channel/*/"],
    "fsr.rules.rule_engine_get": ["GET /api/rule/api/*"],
    "fsr.records(module).owners": ["POST /api/3/*/*/owners/query"],
    "fsr.records(module).comments": ["GET /api/3/*/*/comments"],
}


def pyfsr_surface() -> dict[str, dict]:
    """Map ``fsr.<group>.<method>`` to ``{"paths": [...], "summary": ...}`` from the source."""
    from pyfsr import client as client_mod
    from pyfsr.api_index import index
    from pyfsr.records import RecordSet

    classes: dict[str, type] = {"": client_mod.FortiSOAR, "records(module)": RecordSet}
    src = Path(client_mod.__file__).read_text()
    for group, cls_name in re.findall(r"self\.(\w+)\s*:\s*(\w+)\s*=\s*\w+\(", src):
        cls = getattr(client_mod, cls_name, None)
        if inspect.isclass(cls) and not group.startswith("_"):
            classes.setdefault(group, cls)

    ctxs: dict[str, _Ctx] = {}
    surface: dict[str, dict] = {}
    for m in index():
        cls = classes.get(m.group)
        if cls is None:
            continue
        if m.group not in ctxs:
            ctxs[m.group] = _Ctx(cls, _class_methods(cls))
        ctx = ctxs[m.group]
        fn = ctx.methods.get(m.name)
        paths = _paths_for(ctx, fn, {m.name}) if fn is not None else set()
        paths |= set(RUNTIME_PATHS.get(m.path, []))
        surface[m.path] = {
            "paths": sorted({_norm(p) for p in paths}),
            "summary": m.summary,
        }
    return surface


def _segments(path: str) -> list[str]:
    return [s for s in path.strip("/").split("/") if s != ""]


def _seg_match(a: str, b: str) -> bool:
    return a == _PLACEHOLDER or b == _PLACEHOLDER or a == b


# The raw transport verbs reach any path, so they would "cover" everything. They are left out:
# the matrix measures the named methods.
_TRANSPORT = {"fsr.get", "fsr.post", "fsr.put", "fsr.delete", "fsr.request", "fsr.query"}

_CONFIDENCE = {
    "guide-8.0.1": "documented",
    "canonical-docs": "documented",
    "live-box-docs": "box-verified",
    "backend-inventory": "unverified",
    "pyfsr-only": "unverified",
}


def _is_generic(code: str) -> bool:
    """A bare collection route (``/api/3/<any>`` or ``/api/3/<any>/<uuid>``): the RecordSet's CRUD
    builds these for every module, so they cover any collection without naming a method. A
    route with a literal suffix (``/api/3/<any>/<uuid>/owners/query``) is a named capability."""
    segs = _segments(_norm(code))
    if len(segs) < 3 or segs[0] != "api" or segs[1] not in ("3", "query") or segs[2] != _PLACEHOLDER:
        return False
    return all(seg == _PLACEHOLDER for seg in segs[3:]) and len(segs) - 3 <= 1


def path_matches(endpoint: str, op: str, code: str) -> bool:
    """True when a catalogue route and a code route name the same request.

    Placeholders match any one segment. A code route with a verb (``GET /api/...``, from a
    RUNTIME_PATHS hint) must match the catalogue verb; a code route without one matches any verb.
    """
    code_verb = ""
    if re.match(r"^(GET|POST|PUT|PATCH|DELETE) ", code):
        code_verb, code = code.split(" ", 1)
        if code_verb != op:
            return False
    e, c = _segments(_norm(endpoint)), _segments(_norm(code))
    if not c or not e:
        return False
    return len(c) == len(e) and all(_seg_match(x, y) for x, y in zip(e, c, strict=True))


def _match_methods(op: str, endpoint: str, surface: dict[str, dict]) -> tuple[list[str], list[str]]:
    """(named, generic): methods that build this route themselves, and methods that reach it
    only through a collection-wide route."""
    named, generic = [], []
    for method, info in surface.items():
        if method in _TRANSPORT:
            continue
        codes = [c for c in info["paths"] if path_matches(endpoint, op, c)]
        if not codes:
            continue
        # A collection-wide catalogue row ({collection}) is served by the generic route
        # only; a named collection method reaching it does not make it "covered".
        if any(not _is_generic(c) for c in codes) and not _is_generic(endpoint):
            named.append(method)
        else:
            generic.append(method)
    return sorted(named), sorted(generic)


def build(catalog: dict, surface: dict[str, dict]) -> dict:
    endpoints = []
    for ep in catalog["endpoints"]:
        named, generic = _match_methods(ep["op"], ep["path"], surface)
        if ep.get("status"):
            status = ep["status"]
        elif named:
            status = "covered"
        elif generic:
            status = "generic"
        else:
            status = "none"
        endpoints.append(
            {
                **ep,
                "confidence": _CONFIDENCE.get(ep["source"], "unverified"),
                "pyfsr_methods": named,
                "pyfsr_generic": generic,
                "coverage": status,
            }
        )
    areas = []
    for area in catalog["areas"]:
        rows = [e for e in endpoints if e["area"] == area["id"]]
        tally = defaultdict(int)
        for e in rows:
            tally[e["coverage"]] += 1
        areas.append({**area, "endpoints": len(rows), "counts": dict(sorted(tally.items()))})
    return {
        "generated_by": "tools/api_coverage.py",
        "sources": catalog["sources"],
        "findings": catalog.get("findings", []),
        "areas": areas,
        "endpoints": endpoints,
        "pyfsr_surface": surface,
    }


def render_markdown(doc: dict) -> str:
    lines = [
        "# FortiSOAR API coverage",
        "",
        "Generated by `tools/api_coverage.py` from `docs/api-coverage.json`. Do not edit by hand:",
        "change the catalogue, then re-run the script.",
        "",
        "Coverage: **covered** = a named pyfsr method builds that route; **partial** = a named method",
        "exists but does not reach every form of the endpoint (noted per row); **generic** = only the",
        "`records(module)` RecordSet reaches it (any module's CRUD/query, no named method); **none** = no",
        "pyfsr method reaches it (the raw `fsr.get`/`fsr.post`/`fsr.request` transport always can, and is",
        "not counted).",
        "",
        "Sources: " + "; ".join(f"`{k}` {v}" for k, v in doc["sources"].items()) + ".",
        "",
        "## Summary by area",
        "",
        "| Area | Priority | Endpoints | covered | partial | generic | none | Confidence |",
        "|---|---|---:|---:|---:|---:|---:|---|",
    ]
    tot = defaultdict(int)
    for a in doc["areas"]:
        c = a["counts"]
        for k, v in c.items():
            tot[k] += v
        lines.append(
            f"| {a['title']} | {a['priority']} | {a['endpoints']} | {c.get('covered', 0)} | "
            f"{c.get('partial', 0)} | {c.get('generic', 0)} | {c.get('none', 0)} | {a['confidence']} |"
        )
    total = sum(tot.values())
    lines.append(
        f"| **Total** | | **{total}** | **{tot['covered']}** | **{tot['partial']}** | "
        f"**{tot['generic']}** | **{tot['none']}** | |"
    )
    if doc.get("findings"):
        lines += ["", "## Findings and ranked gaps", ""]
        lines += [f"{i}. {item}" for i, item in enumerate(doc["findings"], 1)]
    lines += ["", "## Endpoints", ""]
    for a in doc["areas"]:
        lines += [
            f"### {a['title']}",
            "",
            a.get("note", ""),
            "",
            "| Endpoint | Source | Coverage | pyfsr method(s) | Note |",
            "|---|---|---|---|---|",
        ]
        for e in (x for x in doc["endpoints"] if x["area"] == a["id"]):
            methods = ", ".join(f"`{m}`" for m in e["pyfsr_methods"]) or "-"
            if e["pyfsr_generic"] and not e["pyfsr_methods"]:
                methods = "generic: " + ", ".join(f"`{m}`" for m in e["pyfsr_generic"][:2])
            note = (e.get("note") or "").replace("|", "\\|")
            lines.append(
                f"| `{e['op']} {e['path']}` | {e['source']} ({e['confidence']}) | "
                f"{e['coverage']} | {methods} | {note} |"
            )
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--check", action="store_true", help="exit 1 if the committed docs are stale")
    args = ap.parse_args(argv)
    catalog = json.loads(CATALOG.read_text())
    doc = build(catalog, pyfsr_surface())
    text_json = json.dumps(doc, indent=2, sort_keys=False) + "\n"
    text_md = render_markdown(doc)
    if args.check:
        ok = OUTPUT_JSON.read_text() == text_json and MATRIX.read_text() == text_md
        print("up to date" if ok else "stale: run tools/api_coverage.py")
        return 0 if ok else 1
    OUTPUT_JSON.write_text(text_json)
    MATRIX.write_text(text_md)
    print(f"wrote {OUTPUT_JSON.relative_to(REPO)} and {MATRIX.relative_to(REPO)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
