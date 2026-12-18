"""``pyfsr notifications`` -- see and quiet which delivery rules send email.

- ``email-rules`` -- every delivery rule with an email action and whether in-app is on.
- ``quiet [--rule NAME ...] [--module alerts] [--snapshot FILE]`` -- email off, in-app on; approval and
  manual-input rules stay as they are. The old actions go to FILE (default ``delivery_rules_snapshot.json``).
- ``restore FILE`` -- put a snapshot back.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .ai_eval import _client as _ai_client  # reuse --instance / connection flags
from .playbook import add_connection_args


def _common(p: argparse.ArgumentParser) -> None:
    add_connection_args(p)
    p.add_argument("--instance", help="alias from ~/.pyfsr/instances.toml (overrides the connection flags)")


def cmd_email_rules(args: argparse.Namespace) -> int:
    client = _ai_client(args)
    for r in client.rules.email_rules():
        print(f"{r.name:<45} {r.entity_type}/{r.event_type:<7} email={r.email!s:<5} in_app={r.in_app}")
    return 0


def cmd_quiet(args: argparse.Namespace) -> int:
    client = _ai_client(args)
    snap = client.rules.use_in_app_only(args.rule or None, module=args.module)
    Path(args.snapshot).write_text(json.dumps(snap, indent=1))
    print(f"{len(snap)} rule(s) switched to in-app only; snapshot in {args.snapshot}")
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    client = _ai_client(args)
    client.rules.restore_delivery_rules(json.loads(Path(args.snapshot).read_text()))
    print("restored")
    return 0


def build_subparser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("email-rules", help="delivery rules that send email")
    _common(p)
    p.set_defaults(func=cmd_email_rules)
    p = sub.add_parser("quiet", help="switch delivery rules from email to in-app only")
    _common(p)
    p.add_argument(
        "--rule", action="append", help="rule name (repeatable; default: every emailing rule except approvals)"
    )
    p.add_argument("--module", help="only rules of this module, e.g. alerts")
    p.add_argument("--snapshot", default="delivery_rules_snapshot.json")
    p.set_defaults(func=cmd_quiet)
    p = sub.add_parser("restore", help="put back a snapshot written by quiet")
    _common(p)
    p.add_argument("snapshot")
    p.set_defaults(func=cmd_restore)
