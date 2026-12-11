"""``pyfsr appliance diagnose`` — run ``fsr_diagnose.sh`` on the appliance.

By default the script must already be on the box at ``/opt/cyops/scripts/fsr_diagnose.sh``
(instrumented boxes). ``local_script`` uploads a copy from this machine for one run instead:
it is written to a private temp file on the box, run with sudo, and deleted again. pyfsr
does not ship the script; pass the path of a copy you already have.
"""

from __future__ import annotations

from pathlib import Path

from .transport import CommandResult, Transport, TransportError

# Standard install path on an instrumented appliance.
_ON_BOX_PATH = "/opt/cyops/scripts/fsr_diagnose.sh"
# fsr_diagnose.sh exit status: 0 no findings, 1 warnings, 2 hard failures. Each one is a
# finished report; any other status means the script itself did not run to the end.
_REPORT_STATUSES = (0, 1, 2)
# The full triage runs for minutes on a loaded box; a shorter timeout kills it mid-report.
_DIAGNOSE_TIMEOUT = 900.0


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
