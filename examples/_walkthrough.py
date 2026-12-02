"""Shared driver for the guide walkthrough scripts.

A walkthrough proves one docs guide against a live appliance: each numbered
step mirrors one of the guide's code blocks and prints PASS / FAIL / SKIP.
Conventions every walkthrough keeps (they are the point of sharing this file):

* **Net-zero.** Every step that creates something on the box deletes it, and
  the run ends with an explicit comparison of whatever the guide touches
  against a snapshot taken before step one. A walkthrough that leaves state
  behind is a failed walkthrough even when every step says PASS.
* **SKIP-if-missing.** A feature the connected box does not have is a SKIP
  with a one-line reason, never a FAIL and never a crash.
* **Cost notes in the docstring.** The script's module docstring states what
  the run spends (FortiAI tokens, appliance reconfiguration) and what is
  skipped by design, so the next runner knows what they are about to spend.
* **One step failing stops nothing.** The driver catches everything a step
  raises, records it as a FAIL with a flattened traceback summary, and moves
  on; the exit code is nonzero only if something FAILED.

A walkthrough script uses it like this::

    from _walkthrough import Walkthrough, add_instance_arg, connect, quiet_ssl_warnings

    def main() -> int:
        parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
        add_instance_arg(parser)
        args = parser.parse_args()
        quiet_ssl_warnings()
        wt = Walkthrough(connect(args))
        wt.run([("label", step_fn), ...])      # step_fn(client) or step_fn(client, ctx)
        wt.netzero("registered servers", before, after)
        wt.flush_residue()
        return wt.finish()

Runs under ``python examples/<script>.py``: the driver is imported from the
same directory, no package needed.
"""

from __future__ import annotations

import argparse
import inspect
import warnings
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

PASS, FAIL, SKIP = "PASS", "FAIL", "SKIP"


@dataclass
class Result:
    label: str
    status: str
    note: str = ""


def flatten_exc(exc: BaseException) -> list[str]:
    """Flatten ExceptionGroup nesting (the MCP SDK raises through anyio)."""
    out: list[str] = []
    if hasattr(exc, "exceptions"):
        for sub in exc.exceptions:
            out.extend(flatten_exc(sub))
    else:
        out.append(f"{type(exc).__name__}: {exc}")
    return out


def note_first(exc: BaseException, limit: int = 2) -> str:
    """The first ``limit`` flattened exception lines, piped together."""
    return " | ".join(flatten_exc(exc)[:limit])


def add_instance_arg(parser: argparse.ArgumentParser) -> None:
    """Add the ``--instance`` flag every walkthrough shares."""
    parser.add_argument("--instance", help="registry alias (overrides FSR_* env)")
    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="per-request read timeout override in seconds (bulk scans on a loaded box can outlast the 30 s default)",
    )
    parser.add_argument("--traceback", action="store_true", help="print the full traceback when a step raises")


def connect(args: argparse.Namespace):
    """The client from ``--instance`` (registry alias) or the ``FSR_*`` environment."""
    if args.instance:
        from pyfsr.instances import InstanceRegistry

        client = InstanceRegistry.load().client(args.instance)
    else:
        from pyfsr.config import EnvConfig

        client = EnvConfig.from_env().client()
    timeout = getattr(args, "timeout", None)
    if timeout:
        client.timeout = timeout
    return client


def quiet_ssl_warnings() -> None:
    """Lab appliances run self-signed certs; the warning is noise here."""
    warnings.filterwarnings("ignore", message="Unverified HTTPS request.*")


def _takes_ctx(fn: Callable) -> bool:
    return len(inspect.signature(fn).parameters) > 1


class Walkthrough:
    """Step driver + result ledger shared by the guide walkthroughs.

    Steps are ``(label, fn)`` pairs. ``fn`` is called as ``fn(client)`` or
    ``fn(client, ctx)`` (whichever signature it has) and returns
    ``(PASS|FAIL|SKIP, note)``; anything it raises becomes a FAIL note and
    the run continues.
    """

    def __init__(self, client: Any, *, traceback: bool = False) -> None:
        self.c = client
        self.traceback = traceback
        self.ctx: dict[str, Any] = {}
        self.results: list[Result] = []

    def run(self, steps: list[tuple[str, Callable]]) -> None:
        import traceback as _tb

        print(f"target: {self.c.base_url}  ({len(steps)} steps)\n")
        for label, fn in steps:
            try:
                status, note = fn(self.c, self.ctx) if _takes_ctx(fn) else fn(self.c)
            except Exception as exc:  # noqa: BLE001 - a step failing must not stop the run
                status, note = FAIL, note_first(exc, limit=3)
                if self.traceback:
                    _tb.print_exception(type(exc), exc, exc.__traceback__)
            self.results.append(Result(label, status, note))
            print(f"[{status}] {label}" + (f"\n       {note}" if note else ""))

    def check(self, label: str, ok: bool, note: str = "") -> Result:
        """Append a verdict the step driver could not know on its own."""
        result = Result(label, PASS if ok else FAIL, note)
        self.results.append(result)
        return result

    def netzero(self, label: str, before: Iterable, after: Iterable) -> None:
        """Snapshots taken before step one and after the last step must match."""
        before_l, after_l = list(before), list(after)
        if before_l == after_l:
            self.check(f"net-zero: {label}", True, f"{len(after_l)} unchanged")
        else:
            self.check(f"net-zero: {label}", False, f"{before_l} -> {after_l}")

    def flush_residue(self) -> None:
        """Report everything steps could not clean up after themselves.

        Steps append to ``ctx["residue"]`` when a best-effort cleanup failed;
        each entry becomes its own FAIL so the summary names what is left.
        """
        for leftover in self.ctx.get("residue", []):
            self.check("cleanup residue", False, leftover)
        self.ctx["residue"] = []

    def finish(self) -> int:
        """Print the summary and return the process exit code."""
        print()
        failed = [r for r in self.results if r.status == FAIL]
        skipped = [r for r in self.results if r.status == SKIP]
        for r in failed:
            print(f"[FAIL] {r.label}: {r.note}")
        print(
            f"\n{len(self.results) - len(failed) - len(skipped)} passed, {len(skipped)} skipped, {len(failed)} failed"
        )
        return 1 if failed else 0
