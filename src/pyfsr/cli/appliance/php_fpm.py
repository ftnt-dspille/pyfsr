"""``pyfsr appliance php-fpm`` -- the API's PHP worker pool: find saturation, raise the cap.

The FortiSOAR REST API (``/api/3``, ``/api/query``, the UI's own calls) is served by
the php-fpm pool defined in ``/etc/php-fpm.d/cyops-api.conf``. When every worker is
busy, php-fpm logs ``server reached pm.max_children setting`` and every further
request queues: the whole UI feels slow while CPU, memory and the database look idle.
A burst of UI automation (headless browser) or bulk record writes is enough to fill a
pool of 20-24 workers.

:func:`status` reads the cap, the live worker count and the saturation warnings from
the php-fpm error log. :func:`set_max_children` raises the cap the safe way: back up
the file, edit one line, test the config with ``php-fpm -t`` (restoring the backup on
failure), then ``systemctl reload`` -- a graceful reload, so in-flight requests finish
and the box stays up.
"""

from __future__ import annotations

import re

from pydantic import BaseModel

from .transport import Transport, TransportError

POOL_CONF = "/etc/php-fpm.d/cyops-api.conf"
ERROR_LOG = "/var/log/php-fpm/error.log"
# About 100 MB resident per API worker on a FortiSOAR box; used to keep a raised cap
# inside the memory that is actually available.
WORKER_MB = 100
_SATURATED = "reached pm.max_children"
_TS = re.compile(r"^\[([^\]]+)\]")
_CAP = re.compile(r"pm\.max_children setting \((\d+)\)")


class PhpFpmStatus(BaseModel):
    """The API pool's cap, current workers and saturation history."""

    conf: str
    max_children: int | None
    workers: int
    #: warnings at the current cap only (earlier caps are history, not a live problem)
    saturation_events: int
    last_saturation: str | None = None
    recent: list[str] = []

    @property
    def saturated(self) -> bool:
        """True when the pool hit its cap at least once in the current error log."""
        return self.saturation_events > 0


def _read_max_children(text: str) -> int | None:
    m = re.search(r"^\s*pm\.max_children\s*=\s*(\d+)\s*$", text, re.M)
    return int(m.group(1)) if m else None


def status(t: Transport, *, conf: str = POOL_CONF, log: str = ERROR_LOG) -> PhpFpmStatus:
    """Cap, live worker count and saturation warnings, in one SSH round-trip."""
    script = (
        f"cat {conf}; echo '@@WORKERS'; pgrep -c -f 'php-fpm: pool' || true; "
        f"echo '@@LOG'; grep -h '{_SATURATED}' {log} 2>/dev/null || true"
    )
    out = t.run(["sh", "-c", script], sudo=True).check().stdout
    conf_text, _, rest = out.partition("@@WORKERS")
    workers_text, _, log_text = rest.partition("@@LOG")
    cap = _read_max_children(conf_text)
    # Each warning names the cap it hit; count only those at the current cap, so a
    # warning logged before the cap was raised does not read as a live problem.
    lines = [
        ln
        for ln in log_text.splitlines()
        if _SATURATED in ln and ((m := _CAP.search(ln)) is None or int(m.group(1)) == cap)
    ]
    last = _TS.match(lines[-1]) if lines else None
    return PhpFpmStatus(
        conf=conf,
        max_children=cap,
        workers=int(workers_text.strip() or 0),
        saturation_events=len(lines),
        last_saturation=last.group(1) if last else None,
        recent=lines[-5:],
    )


def suggested_max_children(current: int, available_mb: int) -> int:
    """Double the cap, but keep the extra workers inside half of available memory."""
    room = max(0, available_mb // 2) // WORKER_MB
    return max(current, min(current * 2, current + room))


def set_max_children(t: Transport, value: int, *, conf: str = POOL_CONF, yes: bool = False) -> PhpFpmStatus:
    """Set ``pm.max_children`` and reload php-fpm gracefully. Refuses unless ``yes=True``.

    Backs the file up to ``<conf>.pyfsr-bak`` first, and puts it back if ``php-fpm -t``
    rejects the edit, so a bad value never reaches the running service.
    """
    if not yes:
        raise PermissionError("set_max_children changes the appliance config and reloads php-fpm; pass yes=True")
    if value < 1:
        raise ValueError("max_children must be at least 1")
    before = status(t, conf=conf)
    if before.max_children is None:
        raise TransportError(f"no pm.max_children line in {conf}")
    script = (
        "set -e; "
        f"cp -p {conf} {conf}.pyfsr-bak; "
        f"sed -i -E 's/^[[:space:]]*pm\\.max_children[[:space:]]*=.*$/pm.max_children = {int(value)}/' {conf}; "
        "if ! php-fpm -t >/dev/null 2>&1; then "
        f"cp -p {conf}.pyfsr-bak {conf}; echo 'php-fpm -t rejected the change; restored' >&2; exit 3; fi; "
        "systemctl reload php-fpm"
    )
    t.run(["sh", "-c", script], sudo=True, timeout=120).check()
    after = status(t, conf=conf)
    if after.max_children != value:
        raise TransportError(f"{conf} still reads pm.max_children={after.max_children} after the edit")
    return after
