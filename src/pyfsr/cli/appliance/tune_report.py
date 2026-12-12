"""``pyfsr appliance tune report`` -- one self-contained HTML page from bench results.

Reads every ``*.json`` with ``kind == "bench"`` in a folder, oldest first, and shows: the runs,
the settings matrix (cells that differ between runs are highlighted), what changed between
consecutive runs and how the outcomes moved, per-service memory peaks, the alert backlog over
time, and the UI cache audit medians. Charts are inline SVG; nothing is fetched.
"""

from __future__ import annotations

import html
import json
import pathlib
from typing import Any

from .tune_profiles import SETTINGS


def load_runs(folder: str | pathlib.Path) -> list[dict[str, Any]]:
    runs = []
    for p in sorted(pathlib.Path(folder).glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("kind") == "bench":
            data["_file"] = p.name
            runs.append(data)
    runs.sort(key=lambda r: r.get("started", ""))
    return runs


def _esc(x: Any) -> str:
    return html.escape("" if x is None else str(x))


def _setting_values(run: dict[str, Any], which: str = "settings_end") -> dict[str, Any]:
    return (run.get(which) or {}).get("settings") or {}


def _outcome(run: dict[str, Any]) -> dict[str, Any]:
    load = run.get("load") or {}
    ui = (run.get("ui") or {}).get("phases") or []
    api = run.get("api_ms") or {}
    return {
        "alerts": load.get("alerts"),
        "processed": load.get("processed"),
        "backlog_max": load.get("backlog_max"),
        "drain_s": load.get("drain_s"),
        "api_p95_alerts_list": (api.get("alerts_list") or {}).get("p95"),
        "probe_seq_s": [x[0] for x in (load.get("probe") or {}).get("sequential", [])] or None,
        "php_hits_end": (run.get("settings_end") or {}).get("php_max_children_hits"),
        "ui_medians": {p["phase"]: p.get("wall_ms") for p in ui},
    }


def _svg_line(
    series: list[tuple[str, list[tuple[float, float]]]], title: str, unit: str, w: int = 560, h: int = 180
) -> str:
    pts = [p for _, s in series for p in s]
    if not pts:
        return f"<p class='muted'>{_esc(title)}: no samples</p>"
    x0, x1 = min(p[0] for p in pts), max(p[0] for p in pts)
    y1 = max(p[1] for p in pts) or 1
    span = (x1 - x0) or 1
    colors = ["#2563eb", "#dc2626", "#16a34a", "#9333ea", "#ea580c"]
    lines = []
    for i, (name, s) in enumerate(series):
        if not s:
            continue
        d = " ".join(f"{(x - x0) / span * (w - 40) + 30:.1f},{h - 20 - (y / y1) * (h - 40):.1f}" for x, y in s)
        lines.append(
            f"<polyline fill='none' stroke='{colors[i % len(colors)]}' stroke-width='2' points='{d}'/>"
            f"<text x='34' y='{14 + 14 * i}' fill='{colors[i % len(colors)]}' font-size='12'>{_esc(name)}</text>"
        )
    return (
        f"<figure><figcaption>{_esc(title)} ({_esc(unit)}, max {round(y1)})</figcaption>"
        f"<svg width='{w}' height='{h}' viewBox='0 0 {w} {h}' role='img'>"
        f"<line x1='30' y1='{h - 20}' x2='{w - 10}' y2='{h - 20}' stroke='#999'/>{''.join(lines)}</svg></figure>"
    )


GUEST_METRICS = (
    ("used_mb", "memory used", "MB"),
    ("cpu_busy", "CPU busy", "%"),
    ("iowait", "iowait", "%"),
    ("queued", "queued RabbitMQ messages", "messages"),
    ("php_procs", "php-fpm processes", "count"),
    ("celery_procs", "celery processes", "count"),
    ("integ_procs", "integration processes", "count"),
)


def _ui_ramp_section(h: list[str], runs: list[dict[str, Any]]) -> None:
    """Concurrent UI users (``bench --ui-users``): ramp table, p95 against users, client CPU, guest peaks."""
    ramps = [(r, r["ui_ramp"]) for r in runs if r.get("ui_ramp")]
    if not ramps:
        return
    h.append("<h2>UI ramp: concurrent signed-in users</h2>")
    for run, ramp in ramps:
        levels = ramp.get("levels") or []
        h.append(
            f"<p><b>{_esc(run.get('label'))}</b>: supported "
            f"<b>{_esc(ramp.get('supported_users') if ramp.get('supported_users') is not None else 'none')}</b> users"
            f" (baseline p95 {_esc(ramp.get('baseline_p95_ms'))} ms, hold {_esc(ramp.get('hold_minutes'))} min,"
            f" {_esc(ramp.get('browsers_per_process'))} contexts per browser)"
            + (
                f"; stopped at {_esc(ramp['stopped']['at_users'])} users: {_esc(ramp['stopped']['reason'])}"
                if ramp.get("stopped")
                else "; no stop reached"
            )
            + "</p>"
        )
        h.append(
            "<table><tr><th>users</th><th>p50 ms</th><th>p95 ms</th><th>max ms</th><th>requests</th>"
            "<th>errors + timeouts</th><th>error rate</th><th>failed sign-ins</th><th>active at end</th>"
            "<th>client CPU mean / max %</th><th>box CPU peak %</th><th>box avail MB min</th>"
            "<th>box logged-in bench peak</th>"
            "<th>php max_children hits</th></tr>"
        )
        for lv in levels:
            g = lv.get("guest") or {}
            c = lv.get("client_cpu") or {}
            h.append(
                f"<tr><td>{_esc(lv.get('users'))}</td><td>{_esc(lv.get('p50_ms'))}</td>"
                f"<td>{_esc(lv.get('p95_ms'))}</td><td>{_esc(lv.get('max_ms'))}</td>"
                f"<td>{_esc(lv.get('requests'))}</td><td>{_esc(lv.get('errors_and_timeouts'))}</td>"
                f"<td>{_esc(round((lv.get('error_rate') or 0) * 100, 1))}%</td>"
                f"<td>{_esc(lv.get('failed_sign_ins'))}</td><td>{_esc(lv.get('active_at_end'))}"
                f" / {_esc(lv.get('sessions'))}</td>"
                f"<td>{_esc(c.get('mean_pct'))} / {_esc(c.get('max_pct'))} (of {_esc(c.get('cpus'))} cores)</td>"
                f"<td>{_esc(g.get('cpu_busy_peak'))}</td><td>{_esc(g.get('avail_mb_min'))}</td>"
                f"<td>{_esc(g.get('logged_bench_peak'))}</td>"
                f"<td>{_esc(g.get('php_max_children_hits'))}</td></tr>"
            )
        h.append("</table>")
        pts = [
            (float(lv["users"]), float(lv["p95_ms"]))
            for lv in levels
            if lv.get("p95_ms") is not None and lv.get("users") is not None
        ]
        if pts:
            h.append(_svg_line([(str(run.get("label")), pts)], "p95 page time against concurrent users", "ms"))
        teardown = ramp.get("teardown") or {}
        h.append(
            f"<p class='muted'>Bench accounts: {_esc(teardown.get('people_deleted'))} of "
            f"{_esc(teardown.get('requested'))} People records deleted, "
            f"{_esc(teardown.get('logins_removed'))} logins removed; still present: "
            f"{_esc(teardown.get('still_present'))}.</p>"
        )


def _guest_section(h: list[str], runs: list[dict[str, Any]]) -> None:
    """Guest samples (every 30 s during load): charts over time, per-service memory, peaks."""
    load_runs = [r for r in runs if (r.get("load") or {}).get("samples")]
    h.append("<h2>Guest over time (sampled every 30 s during load)</h2>")
    if not load_runs:
        h.append("<p class='muted'>No guest samples: these runs have no load phase.</p>")
        return
    for key, title, unit in GUEST_METRICS:
        series = []
        for r in load_runs:
            pts = [
                (float(x["t"]), float(x[key]))
                for x in r["load"]["samples"]
                if x.get(key) is not None and x.get("t") is not None
            ]
            if pts:
                series.append((str(r.get("label")), pts))
        if series:
            h.append(_svg_line(series, title, unit))
    for r in load_runs:
        per_svc: dict[str, list[tuple[float, float]]] = {}
        for x in r["load"]["samples"]:
            if x.get("t") is None:
                continue
            for svc, mb in (x.get("svc_mb") or {}).items():
                per_svc.setdefault(svc, []).append((float(x["t"]), float(mb)))
        top = sorted(per_svc, key=lambda k: max(v for _, v in per_svc[k]), reverse=True)[:6]
        if top:
            h.append(_svg_line([(k, per_svc[k]) for k in top], f"per-service memory, {r.get('label')}", "MB"))

    h.append("<h2>Guest peaks per run</h2>")
    cols = [
        ("memory used MB", "used_mb"),
        ("CPU busy %", "cpu_busy"),
        ("iowait %", "iowait"),
        ("queued max", "queued"),
        ("php-fpm procs max", "php_procs"),
        ("celery procs max", "celery_procs"),
        ("integration procs max", "integ_procs"),
    ]
    h.append("<table><tr><th>run</th>" + "".join(f"<th>{c}</th>" for c, _ in cols) + "</tr>")
    for r in load_runs:
        samples = r["load"]["samples"]
        cells = []
        for _, key in cols:
            vals = [x[key] for x in samples if x.get(key) is not None]
            cells.append(f"<td>{_esc(round(max(vals), 1) if vals else 'n/a')}</td>")
        h.append(f"<tr><td>{_esc(r.get('label'))}</td>" + "".join(cells) + "</tr>")
    h.append("</table>")


def build(runs: list[dict[str, Any]]) -> str:
    h: list[str] = [
        "<!doctype html><meta charset='utf-8'><title>pyfsr appliance tune report</title>",
        "<style>body{font:14px system-ui;margin:24px;color:#111}table{border-collapse:collapse;margin:8px 0}"
        "td,th{border:1px solid #ddd;padding:4px 8px;text-align:left;vertical-align:top}"
        ".diff{background:#fef3c7}.muted{color:#666}figure{display:inline-block;margin:8px 16px 8px 0}"
        "</style><h1>pyfsr appliance tune report</h1>",
    ]
    if not runs:
        h.append("<p>No bench results found.</p>")
        return "\n".join(h)

    h.append(
        "<h2>Runs</h2><table><tr><th>#</th><th>label</th><th>started (UTC)</th><th>load</th>"
        "<th>alerts</th><th>processed</th><th>backlog max</th><th>drain s</th><th>php hits in run</th>"
        "<th>errors</th></tr>"
    )
    for i, r in enumerate(runs, 1):
        ld = r.get("load") or {}
        err = len(r.get("errors") or []) + (ld.get("errors") or 0)
        h.append(
            f"<tr><td>{i}</td><td>{_esc(r.get('label'))}</td><td>{_esc(r.get('started'))}</td>"
            f"<td>{'yes' if r.get('load_enabled') else 'no'}</td><td>{_esc(ld.get('alerts'))}</td>"
            f"<td>{_esc(ld.get('processed'))}</td><td>{_esc(ld.get('backlog_max'))}</td>"
            f"<td>{_esc(ld.get('drain_s'))}</td>"
            f"<td>{_esc((r.get('php_max_children') or {}).get('since_start', 'n/a'))}</td><td>{err}</td></tr>"
        )
    h.append("</table>")

    h.append(
        "<h2>Settings per run</h2><p class='muted'>Settings at the end of each run. Yellow = differs from "
        "the first run.</p><table><tr><th>setting</th>"
    )
    h.extend(f"<th>{_esc(r.get('label'))}</th>" for r in runs)
    h.append("</tr>")
    for s in SETTINGS:
        cells = []
        for r in runs:
            v = _setting_values(r).get(s.key)
            cls = " class='diff'" if v != _setting_values(runs[0]).get(s.key) else ""
            cells.append(f"<td{cls}>{_esc(v if v is not None else 'n/a')}</td>")
        h.append(f"<tr><td>{_esc(s.label)}</td>{''.join(cells)}</tr>")
    h.append("</table>")

    h.append("<h2>What changed between runs</h2>")
    if len(runs) < 2:
        h.append("<p class='muted'>Need two runs to compare.</p>")
    for a, b in zip(runs, runs[1:], strict=False):
        changed = [s.label for s in SETTINGS if _setting_values(a).get(s.key) != _setting_values(b).get(s.key)]
        oa, ob = _outcome(a), _outcome(b)
        h.append(f"<h3>{_esc(a.get('label'))} &rarr; {_esc(b.get('label'))}</h3>")
        h.append("<p>Settings changed: " + (_esc(", ".join(changed)) if changed else "none") + "</p>")
        rows = []
        for key in ("alerts", "processed", "backlog_max", "drain_s", "api_p95_alerts_list", "php_hits_end"):
            rows.append(f"<tr><td>{_esc(key)}</td><td>{_esc(oa.get(key))}</td><td>{_esc(ob.get(key))}</td></tr>")
        ui_keys = sorted(set(oa["ui_medians"]) | set(ob["ui_medians"]))
        for key in ui_keys:
            rows.append(
                f"<tr><td>UI {_esc(key)} (ms)</td><td>{_esc(oa['ui_medians'].get(key))}</td>"
                f"<td>{_esc(ob['ui_medians'].get(key))}</td></tr>"
            )
        h.append("<table><tr><th>outcome</th><th>before</th><th>after</th></tr>" + "".join(rows) + "</table>")

    h.append("<h2>Per-service memory (MB, peak during load)</h2>")
    peaks: dict[str, dict[str, int]] = {}
    for r in runs:
        samples = (r.get("load") or {}).get("samples") or []
        for smp in samples:
            for svc, mb in (smp.get("svc_mb") or {}).items():
                cur = peaks.setdefault(svc, {})
                cur[r.get("label", "?")] = max(cur.get(r.get("label", "?"), 0), mb)
    if peaks:
        labels = [str(r.get("label")) for r in runs]
        h.append("<table><tr><th>service</th>" + "".join(f"<th>{_esc(x)}</th>" for x in labels) + "</tr>")
        for svc in sorted(peaks):
            h.append(
                f"<tr><td>{_esc(svc)}</td>"
                + "".join(f"<td>{_esc(peaks[svc].get(x, ''))}</td>" for x in labels)
                + "</tr>"
            )
        h.append("</table>")
    else:
        h.append("<p class='muted'>No load samples recorded.</p>")

    h.append("<h2>Alert backlog over time</h2>")
    series = []
    for r in runs:
        pts = [(float(t), float(n)) for t, n in ((r.get("load") or {}).get("backlog") or [])]
        if pts:
            series.append((str(r.get("label")), pts))
    h.append(_svg_line(series, "playbook backlog", "runs not final"))
    _guest_section(h, runs)

    _ui_ramp_section(h, runs)

    h.append("<h2>UI cache audit (median wall ms per step)</h2>")
    ui_runs = [r for r in runs if (r.get("ui") or {}).get("phases")]
    if ui_runs:
        phases = [p["phase"] for p in ui_runs[0]["ui"]["phases"]]
        h.append("<table><tr><th>step</th>" + "".join(f"<th>{_esc(r.get('label'))}</th>" for r in ui_runs) + "</tr>")
        for ph in phases:
            cells = []
            for r in ui_runs:
                x: dict[str, Any] = next((p for p in r["ui"]["phases"] if p["phase"] == ph), {})
                ratio = x.get("cache_hit_ratio")
                extra = f" <span class='muted'>{x.get('total_requests')} req"
                extra += f", {round(ratio * 100)}% cache</span>" if ratio is not None else "</span>"
                cells.append(f"<td>{_esc(x.get('wall_ms'))} ms{extra}</td>")
            h.append(f"<tr><td>{_esc(ph)}</td>{''.join(cells)}</tr>")
        h.append("</table>")
    else:
        h.append("<p class='muted'>No UI audit in these runs (--ui-audit 0).</p>")

    h.append("<h2>Notes</h2><ul>")
    for r in runs:
        for e in r.get("errors") or []:
            h.append(f"<li>{_esc(r.get('label'))}: {_esc(e)}</li>")
    h.append("</ul>")
    return "\n".join(h)


def write(folder: str | pathlib.Path, output: str | pathlib.Path) -> pathlib.Path:
    out = pathlib.Path(output)
    out.write_text(build(load_runs(folder)), encoding="utf-8")
    return out
