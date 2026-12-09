"""``pyfsr api``: search pyfsr's own methods before writing an HTTP call by hand (offline)."""

from __future__ import annotations

import argparse
import json

from pyfsr.api_index import index, search


def cmd_find(args: argparse.Namespace) -> int:
    hits = search(" ".join(args.query), limit=args.limit)
    if args.json:
        print(
            json.dumps(
                [
                    {
                        "path": h.method.path,
                        "signature": h.method.signature,
                        "summary": h.method.summary,
                        "score": round(h.score, 1),
                        "weak": h.weak,
                    }
                    for h in hits
                ],
                indent=2,
            )
        )
        return 0 if hits and not hits[0].weak else 1
    if not hits or hits[0].weak:
        print(
            "No strong match: pyfsr probably has no method for this. Report the gap; don't build the HTTP call by hand."
        )
        if not hits:
            return 1
        print("Weak candidates, only if one clearly fits:")
    for h in hits:
        print(f"{h.method.path}{h.method.signature}")
        if h.method.summary:
            print(f"    {h.method.summary}")
    print("\nFull docs: pyfsr api show <path>")
    return 0 if not hits[0].weak else 1


def cmd_show(args: argparse.Namespace) -> int:
    want = args.path.removeprefix("fsr.")
    for m in index():
        if m.path.removeprefix("fsr.") == want:
            print(f"{m.path}{m.signature}\n")
            print(m.doc or "(no docstring)")
            return 0
    print(f"no method {args.path}; try: pyfsr api find <words>")
    return 1


def cmd_groups(args: argparse.Namespace) -> int:
    groups: dict[str, int] = {}
    for m in index():
        groups[m.group or "(client)"] = groups.get(m.group or "(client)", 0) + 1
    for g, n in sorted(groups.items()):
        print(f"fsr.{g}  ({n} methods)" if g != "(client)" else f"fsr.*  client methods ({n})")
    return 0


def build_subparser(sub: argparse._SubParsersAction) -> None:
    """Register ``pyfsr api`` subcommands (find, show, groups)."""
    p = sub.add_parser("find", help="rank pyfsr methods for a task in plain words")
    p.add_argument("query", nargs="+", help="e.g. 'create api key', 'hard delete record'")
    p.add_argument("--limit", type=int, default=15)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_find)
    p = sub.add_parser("show", help="full signature and docstring of one method (fsr.<group>.<name>)")
    p.add_argument("path")
    p.set_defaults(func=cmd_show)
    p = sub.add_parser("groups", help="list the API groups on the client")
    p.set_defaults(func=cmd_groups)
