"""Settings a box holds above the recommendation: reported with the evidence, never lowered.

``tune apply`` and ``tune size`` with a box only raise settings. A value above the recommendation stays as
it is and gets a note: the current and recommended values, what was measured about going higher (only
file-backed bench results; where there is none the note says so), and what each extra unit costs in RAM.
"""

from __future__ import annotations

import re
from typing import Any

from . import tune_size_data as D

#: What was measured above the stock value, per setting. Only bench results that exist (bench:e92-*).
EVIDENCE: dict[str, str] = {
    "php.max_children": (
        "more workers measured more errors, not fewer: at 16 vCPU, 40 analysts gave 0.6% errors with 24 "
        "workers, 5.6% with 48 and 3.7% with 64; 60 analysts 2.2 to 4.6%, 8.0% and 7.7% "
        "(bench:e92-16v-think-ui-*, e92-16v-php48-ui-*, e92-16v-php64-ui-*), and pages served stayed at "
        "1.1 to 1.2 a second; at 20 analysts on 8 vCPU about 2.6 workers were busy on average "
        "(bench:e92-8v-combo3-ui20-r0)"
    ),
}

#: RAM each extra unit of a setting can take (ceiling: resident memory with shared pages counted).
UNIT_COST: dict[str, tuple[str, str]] = {
    "php.max_children": ("php", "worker"),
    "php.max_spare_servers": ("php", "idle worker kept"),
    "php.min_spare_servers": ("php", "idle worker kept"),
    "php.start_servers": ("php", "worker started"),
    "celery.autoscale": ("celery", "worker"),
    "fsr_ai_celery.autoscale": ("celery", "worker"),
    "uwsgi.integrations.processes": ("integrations", "process"),
    "uwsgi.sealab.processes": ("uwsgi", "process"),
    "fsr_workflow.workers": ("workflow", "worker"),
    "pg.max_connections": ("pg_backend", "connection in use"),
}


def _numbers(v: str) -> list[float] | None:
    out = []
    for part in str(v).split(","):
        m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(GB|MB|M|G)?\s*", part, re.I)
        if not m:
            return None
        n = float(m.group(1))
        out.append(n * 1024 if (m.group(2) or "").upper() in ("G", "GB") else n)
    return out


def is_above(current: str | None, recommended: str) -> bool:
    """True when ``current`` is at least ``recommended`` in every part and higher in one (numbers only)."""
    a, b = _numbers(current or ""), _numbers(recommended)
    if a is None or b is None or len(a) != len(b):
        return False
    return all(x >= y for x, y in zip(a, b, strict=True)) and any(x > y for x, y in zip(a, b, strict=True))


def _fmt_mb(mb: float) -> str:
    return f"{mb / 1024:.1f} GB" if mb >= 1024 else f"{mb:.0f} MB"


def note(key: str, current: str, recommended: str) -> dict[str, Any]:
    """One above-recommendation note: current, recommended, the evidence and the RAM cost."""
    evidence = EVIDENCE.get(key) or f"no measurement shows a benefit above {recommended}"
    a, b = _numbers(current) or [0.0], _numbers(recommended) or [0.0]
    extra = max(a) - max(b)
    if key in ("tomcat.xmx", "pg.shared_buffers"):
        cost = f"up to {_fmt_mb(extra)} more RAM reserved"
    elif key in UNIT_COST:
        proc, unit = UNIT_COST[key]
        mb = D.WORKER_RSS_MB[proc]
        cost = f"each {unit} about {mb} MB RAM (up to {_fmt_mb(extra * mb)} for the {extra:g} above)"
    else:
        cost = ""
    text = f"{key} {current}, recommended {recommended}: {evidence}" + (f"; {cost}" if cost else "")
    return {
        "key": key,
        "current": current,
        "recommended": recommended,
        "evidence": evidence,
        "cost": cost,
        "text": text,
    }


def notes(current: dict[str, str | None], recommended: dict[str, str]) -> list[dict[str, Any]]:
    """Notes for every setting the box holds above ``recommended``, in ``recommended``'s order."""
    return [note(k, str(current[k]), v) for k, v in recommended.items() if is_above(current.get(k), v)]


def stock_recommendation(ram_gb: float) -> dict[str, str]:
    """The standard install's stock values (the recommendation when no workload is given)."""
    return {
        **D.STANDARD_STOCK_SETTINGS,
        "pg.shared_buffers": f"{int(ram_gb * D.PG_SHARED_BUFFERS_MB_PER_GB)}MB",
    }


def render(rows: list[dict[str, Any]], *, title: str) -> str:
    if not rows:
        return f"{title}: none"
    return "\n".join([f"{title} (kept as they are; tune never lowers them):", *(f"  {r['text']}" for r in rows)])
