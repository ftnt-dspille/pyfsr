"""``pyfsr appliance diagnose`` — built-in checks, plus ``fsr_diagnose.sh`` when present.

:func:`checks` runs pyfsr's own checks over SSH, so a box needs nothing installed:
the API's php-fpm pool hitting its cap (the usual cause of "everything is slow" while
CPU and memory look idle), memory, swap and load. Each finding names its fix; the
php-fpm one is :func:`pyfsr.cli.appliance.php_fpm.set_max_children`.

By default the script must already be on the box at ``/opt/cyops/scripts/fsr_diagnose.sh``
(instrumented boxes). ``local_script`` uploads a copy from this machine for one run instead:
it is written to a private temp file on the box, run with sudo, and deleted again. pyfsr
does not ship the script; pass the path of a copy you already have.
"""

from __future__ import annotations

import re
from pathlib import Path

from pydantic import BaseModel

from . import host, php_fpm
from .transport import CommandResult, Transport, TransportError

# Standard install path on an instrumented appliance.
_ON_BOX_PATH = "/opt/cyops/scripts/fsr_diagnose.sh"
# fsr_diagnose.sh exit status: 0 no findings, 1 warnings, 2 hard failures. Each one is a
# finished report; any other status means the script itself did not run to the end.
_REPORT_STATUSES = (0, 1, 2)
# The full triage runs for minutes on a loaded box; a shorter timeout kills it mid-report.
_DIAGNOSE_TIMEOUT = 900.0


def push(transport: Transport, local_path: str, dest: str = "/tmp/fsr_diagnose.sh") -> str:
    """Copy a local ``fsr_diagnose.sh`` to the appliance (root-only, 0700); returns ``dest``.

    The script is distributed privately, so pyfsr does not bundle it: point this at
    your copy (``FSR_DIAGNOSE_SCRIPT``).
    """
    from pathlib import Path

    text = Path(local_path).expanduser().read_text()
    transport.run(["sh", "-c", f"umask 077; cat > {dest} && chmod 700 {dest}"], input_text=text, sudo=True).check()
    return dest


class Fix(BaseModel):
    """A fix the script offered: ``[id] title (impact: none|service|manual)``."""

    id: str
    impact: str
    title: str
    command: str = ""


_FIX_LINE = re.compile(r"^\s*fix\s+\[([a-z0-9-]+)\]\s+(.*)\s+\(impact:\s*([a-z]+)\)\s*$")


def parse_fixes(report: str) -> list[Fix]:
    """The fixes a report offers, in order, with the command shown under each."""
    clean = re.sub(r"\x1b\[[0-9;]*m", "", report).splitlines()
    out: list[Fix] = []
    for i, line in enumerate(clean):
        m = _FIX_LINE.match(line)
        if not m:
            continue
        cmd = clean[i + 1].strip() if i + 1 < len(clean) else ""
        out.append(Fix(id=m.group(1), title=m.group(2), impact=m.group(3), command=cmd.removeprefix("$ ").strip()))
    # one entry per id (a check can register the same fix twice)
    seen: dict[str, Fix] = {}
    for f in out:
        seen.setdefault(f.id, f)
    return list(seen.values())


def apply_fixes(transport: Transport, ids: list[str], *, path: str, timeout: float = 600.0) -> str:
    """Re-run the script with ``--fix=<ids> --yes`` so only the approved fixes apply.

    The script re-tests each fix's precondition right before applying it and runs a
    postcheck after, so a fix whose problem is already gone is skipped.
    """
    if not ids:
        return ""
    argv = ["bash", path, f"--fix={','.join(ids)}", "--yes"]
    res = transport.run(argv, sudo=True, timeout=timeout)
    if not res.stdout.strip():
        res.check()
    return res.stdout


def run(
    transport: Transport,
    *,
    path: str = _ON_BOX_PATH,
    timeout: float = _DIAGNOSE_TIMEOUT,
    local_script: str | None = None,
) -> str:
    """Run the diagnoser on the appliance and return its output.

    With ``local_script`` the file is uploaded to a temp path on the box, run, and removed
    (even when the run fails). Otherwise ``path`` must exist on the box.
    Raises ``FileNotFoundError`` when neither is available.
    """
    if local_script is not None:
        return _run_uploaded(transport, Path(local_script), timeout=timeout)
    if transport.run(["test", "-f", path], sudo=False).returncode != 0:
        raise FileNotFoundError(
            f"diagnose script not found at {path!r}; deploy fsr_diagnose.sh there, "
            "or upload a copy for this run with --local-script <path>"
        )
    return _report(transport.run(["bash", path], sudo=True, timeout=timeout))


def _report(result: CommandResult) -> str:
    """The report text for a finished run (any findings); raises if the script did not finish."""
    if result.returncode not in _REPORT_STATUSES:
        result.check()
    return result.stdout


def _run_uploaded(transport: Transport, script: Path, *, timeout: float) -> str:
    if not script.is_file():
        raise FileNotFoundError(f"local diagnose script not found: {script}")
    body = script.read_text(encoding="utf-8")
    made = transport.run(["mktemp", "/tmp/fsr-diagnose.XXXXXX"], sudo=False).check()
    remote = made.stdout.strip()
    if not remote.startswith("/tmp/fsr-diagnose."):
        raise TransportError(f"unexpected temp path from mktemp: {remote!r}")
    try:
        transport.run(["tee", remote], input_text=body, sudo=False).check()
        transport.run(["chmod", "0700", remote], sudo=False).check()
        return _report(transport.run(["bash", remote], sudo=True, timeout=timeout))
    finally:
        transport.run(["rm", "-f", remote], sudo=False)


class Finding(BaseModel):
    """One check result: ``ok``, ``warn`` or ``fail``, with the fix when there is one."""

    check: str
    status: str
    detail: str
    fix: str = ""


def checks(transport: Transport) -> list[Finding]:
    """pyfsr's built-in appliance checks. Read-only; needs no script on the box."""
    out: list[Finding] = []
    mem = host.meminfo(transport)
    avail = max(0, mem.total_mb - mem.used_mb)
    pool = php_fpm.status(transport)
    if pool.max_children is None:
        out.append(Finding(check="php-fpm pool", status="warn", detail=f"no pm.max_children in {pool.conf}"))
    elif pool.saturated:
        want = php_fpm.suggested_max_children(pool.max_children, avail)
        out.append(
            Finding(
                check="php-fpm pool",
                status="fail",
                detail=(
                    f"API pool hit its cap of {pool.max_children} workers {pool.saturation_events}x "
                    f"(last {pool.last_saturation}); requests queue and the UI is slow"
                ),
                fix=(
                    f"Appliance(...).php_fpm.set_max_children({want}, yes=True)  "
                    f"# or: pyfsr appliance php-fpm set-max-children {want} --yes"
                ),
            )
        )
    else:
        out.append(
            Finding(
                check="php-fpm pool",
                status="ok",
                detail=f"cap {pool.max_children}, {pool.workers} workers, never saturated",
            )
        )
    if mem.swap_total_mb:
        pct = mem.swap_used_mb * 100 // mem.swap_total_mb
        status = "fail" if pct > 50 else "warn" if pct > 10 else "ok"
        out.append(
            Finding(
                check="swap",
                status=status,
                detail=f"{pct}% used ({mem.swap_used_mb}/{mem.swap_total_mb} MB)",
                fix="find the big resident processes: appliance host snapshot" if status != "ok" else "",
            )
        )
    free_pct = avail * 100 // mem.total_mb if mem.total_mb else 100
    out.append(
        Finding(
            check="memory",
            status="fail" if free_pct < 5 else "warn" if free_pct < 15 else "ok",
            detail=f"{free_pct}% available ({avail}/{mem.total_mb} MB)",
        )
    )
    load = host.loadavg(transport)
    vcpus = int(transport.run(["nproc"]).stdout.strip() or 1)
    out.append(
        Finding(
            check="load",
            status="fail" if load.load1 > vcpus * 2 else "warn" if load.load1 > vcpus else "ok",
            detail=f"load1 {load.load1} on {vcpus} vCPUs",
        )
    )
    return out


def render(findings: list[Finding]) -> str:
    mark = {"ok": "ok  ", "warn": "WARN", "fail": "FAIL"}
    lines = []
    for f in findings:
        lines.append(f"  {mark.get(f.status, f.status)} {f.check}: {f.detail}")
        if f.fix:
            lines.append(f"       -> {f.fix}")
    return "\n".join(lines)
