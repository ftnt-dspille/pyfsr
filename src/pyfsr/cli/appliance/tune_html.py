"""``tune size --html``: one self-contained sizing calculator page (no CDN, inline CSS, JS and SVG).

The page carries three things, all generated here:

- every coefficient of :mod:`pyfsr.cli.appliance.tune_size_data`
  (and the ``tune_size`` constants the settings table uses),
  with its basis and source read from the comment above each constant;
- the presets of :mod:`pyfsr.cli.appliance.tune_model`;
- the benchmark runs in ``tune_bench_data.json``, sanitised (no addresses, host names or accounts).

The page's calculator (``tune_html_assets/calc.js``) ports ``tune_model.advanced`` and the settings of
``tune_size.size``; ``tests/unit/test_appliance_tune_html.py`` checks the two agree.

Regenerate the bench data from a folder of result files with
``python -m pyfsr.cli.appliance.tune_html import DIR`` (it reads ``results-ui-ramp*.json``,
``capacity/*/*-merged.json`` and ``capacity/netem/rtt*.json`` under DIR).
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import asdict
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from . import tune_model as M
from . import tune_size as S
from . import tune_size_data as D

ASSETS = Path(__file__).with_name("tune_html_assets")
BENCH_FILE = Path(__file__).with_name("tune_bench_data.json")
GUIDE_URL = "https://docs.fortinet.com/document/fortisoar/8.0.1/deployment-guide"

#: The tune_size constants the calculator's settings port reads. The rest of that module (disk and the
#: basic-mode workload) is not part of the page.
SIZE_KEYS = (
    "VCPU_BASE",
    "VCPU_PER_USER",
    "VCPU_PER_BUSY_WORKER",
    "CELERY_HEADROOM",
    "CELERY_WORKER_MB",
    "INTEGRATIONS_PROC_MB",
    "USER_MB",
    "USED_MB_AT_SMALL",
    "MEMORY_HEADROOM",
    "ES_MB",
    "GUIDE_MIN_VCPU",
    "GUIDE_MIN_RAM_GB",
)

_BASIS_WORDS = (
    ("measured", "measured"),
    ("bench", "measured"),
    ("docs", "docs"),
    ("fortinet", "docs"),
    ("model", "model"),
    ("pending", "model"),
)

_GROUP_RULES: tuple[tuple[str, Any], ...] = (
    (
        "Targets",
        lambda n: (
            n.endswith("_TARGET_UTILISATION")
            or n in {"UI_ERROR_LIMIT", "UI_SUPPORTED_USERS_6VCPU", "UI_SUPPORTED_USERS_STANDARD"}
            or n.startswith(("GUIDE_MIN_", "GUIDE_REC_"))
            or n in {"ENVELOPE_ANALYSTS", "ENVELOPE_ALERTS_PER_HOUR"}
        ),
    ),
    (
        "Disk",
        lambda n: (
            n
            in {
                "ROOT_GB",
                "ES_TO_PGSQL_RATIO",
                "MB_PER_ALERT",
                "RUN_LOG_KB",
                "DISK_HEADROOM",
                "OS_AND_APPS_GB",
                "LAB_DISK_GB",
                "LAB_CURRENT_USE_GB",
                "GUIDE_ES_PARTITION_GB",
                "GUIDE_PGSQL_PARTITION_GB",
                "GUIDE_FIXED_PARTITIONS_GB",
                "GUIDE_TABLE_TOTAL_GB",
            }
            or n.startswith(("OPT_GB_", "AUDIT_GB_"))
        ),
    ),
    (
        "RAM",
        lambda n: (
            n
            in {
                "USED_MB_AT_SMALL",
                "WORKER_RSS_MB",
                "CELERY_WORKER_MB",
                "INTEGRATIONS_PROC_MB",
                "USER_MB",
                "LAB_RAM_GB",
                "LAB_MIN_FREE_MB",
                "MEMORY_HEADROOM",
                "ES_MB",
                "ES_MB_PROCESS",
            }
        ),
    ),
    (
        "Latency",
        lambda n: (
            n.startswith(("UI_P50", "UI_P95", "UI_VCPU_"))
            or n
            in {
                "NEAR_SECONDS_PER_STEP",
                "NEAR_SECONDS_PER_STEP_DOCS",
                "UI_15_BASELINE",
                "UI_STANDARD_LEVELS",
                "UI_STANDARD_PAGE_LEVELS",
            }
        ),
    ),
    ("Workload", lambda n: n in {"WORKLOAD_TIERS", "WORKLOAD_LAB", "PLAYBOOK_SIZE_STEPS", "BOX_LADDER"}),
    (
        "Measured range",
        lambda n: (
            n
            in {
                "MEASURED_ALERTS_PER_HOUR_STANDARD",
                "COMBINED_MEASURED_ANALYSTS",
                "COMBINED_MEASURED_ALERTS_PER_HOUR",
                "STANDARD_RUN_CPU_SCALE",
            }
        ),
    ),
    ("Settings", lambda n: n in {"STANDARD_STOCK_SETTINGS", "PG_SHARED_BUFFERS_MB_PER_GB"}),
    ("HA", lambda n: n.startswith(("ROUND_TRIPS_", "FAR_NODE_"))),
    (
        "CPU",
        lambda n: n.startswith("VCPU_") or n in {"CELERY_HEADROOM", "LAB_VCPU", "LAB_TESTED_VCPU", "STANDARD_MIN_VCPU"},
    ),
)


def _constants(mod: Any) -> dict[str, Any]:
    return {
        n: v
        for n, v in vars(mod).items()
        if n.isupper() and isinstance(v, (int, float, dict, tuple)) and not isinstance(v, bool)
    }


def _source_comment(src_lines: list[str], name: str) -> str:
    idx = next(i for i, line in enumerate(src_lines) if re.match(rf"{name}(\s*:[^=]*)?\s*=", line))
    out: list[str] = []
    for line in reversed(src_lines[:idx]):
        s = line.strip()
        if not s.startswith("#"):
            break
        out.append(s.lstrip("#:").strip())
    return " ".join(reversed(out))


def _basis(text: str) -> str:
    """The basis the comment names first: measured (bench), docs (a FortiSOAR document) or model."""
    best: tuple[int, str] | None = None
    for word, basis in _BASIS_WORDS:
        m = re.search(rf"\b{word}", text, re.IGNORECASE)
        if m and (best is None or m.start() < best[0]):
            best = (m.start(), basis)
    return best[1] if best else "model"


def _group(ns: str, name: str) -> str:
    if ns == "size":
        return "Settings"
    for group, rule in _GROUP_RULES:
        if rule(name):
            return group
    return "Other"


def _json_value(v: Any) -> Any:
    if isinstance(v, dict):
        return {str(k): _json_value(x) for k, x in v.items()}
    if isinstance(v, (tuple, list)):
        return [_json_value(x) for x in v]
    return v


def _coefficients() -> list[dict[str, Any]]:
    model_src = Path(M.__file__).read_text(encoding="utf-8")
    data_lines = Path(D.__file__).read_text(encoding="utf-8").splitlines()
    size_lines = Path(S.__file__).read_text(encoding="utf-8").splitlines()
    out: list[dict[str, Any]] = []
    for ns, mod, lines, names in (
        ("data", D, data_lines, sorted(_constants(D))),
        ("size", S, size_lines, [k for k in SIZE_KEYS]),
    ):
        consts = _constants(mod)
        for name in names:
            value = consts[name]
            text = _source_comment(lines, name)
            scalar = isinstance(value, (int, float))
            used = bool(re.search(rf"\bD\.{name}\b", model_src)) if ns == "data" else True
            entry: dict[str, Any] = {
                "key": f"{ns}.{name}",
                "ns": ns,
                "name": name,
                "group": _group(ns, name),
                "value": _json_value(value),
                "default": _json_value(value),
                "basis": _basis(text),
                "source": text,
                "used": used,
                "editable": scalar,
            }
            if scalar:
                entry["t"] = "f" if isinstance(value, float) else "i"
            out.append(entry)
    return out


def calc_defaults(coeffs: list[dict[str, Any]]) -> dict[str, Any]:
    """The calculator's coefficient set at the defaults: ``{"data": {...}, "size": {...}, "t": {...}}``."""
    out: dict[str, Any] = {"data": {}, "size": {}, "t": {}}
    for c in coeffs:
        out[c["ns"]][c["name"]] = c["default"]
        if "t" in c:
            out["t"][c["key"]] = c["t"]
    return out


def _load_bench() -> dict[str, Any]:
    if BENCH_FILE.exists():
        return json.loads(BENCH_FILE.read_text(encoding="utf-8"))
    return {"ramp": [], "netem": []}


def _half_up(x: float) -> float:
    """One decimal, rounding halves up (7.25 gives 7.3, as the bench figures are quoted)."""
    return float(Decimal(str(x)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))


#: The workload fields a fill sets (the box fields, vcpu / RAM / disk, are not part of a fill).
WORKLOAD_KEYS = (
    "users",
    "alerts_per_day",
    "incidents_per_day",
    "playbooks_per_day",
    "playbooks_per_alert",
    "steps_per_playbook",
    "ai_per_day",
    "connectors",
    "polls_per_hour",
    "alert_days",
    "log_days",
    "audit_days",
    "mb_per_alert",
    "elasticsearch",
    "ha",
    "rtt_ms",
    "sla_run_p95_s",
)
_NODES = {1: "single", 2: "ha2", 3: "ha3"}


def _fill(spec: dict[str, Any]) -> dict[str, Any]:
    """A workload fill from a WORKLOAD_TIERS or WORKLOAD_LAB entry: the Advanced fields the page shows."""
    base = asdict(M.Advanced())
    nodes = int(spec["nodes"])
    out = {k: base[k] for k in WORKLOAD_KEYS}
    out.update(
        {
            "users": spec["users"],
            "alerts_per_day": spec["alerts_per_day"],
            "incidents_per_day": spec["incidents_per_day"],
            "playbooks_per_day": None,
            "playbooks_per_alert": spec["runs_per_alert"],
            "steps_per_playbook": spec["steps_per_playbook"],
            "ai_per_day": spec["ai_per_day"],
            "connectors": spec["connectors"],
            "elasticsearch": spec["elasticsearch"],
            "ha": _NODES[nodes],
            "rtt_ms": float(spec["rtt_ms"]) if nodes > 1 else 0.0,
            "alert_days": spec["alert_days"],
            "log_days": spec["log_days"],
            "audit_days": spec["audit_days"],
        }
    )
    return out


def _fills() -> dict[str, Any]:
    tiers = {
        key: {"label": spec["label"], "rationale": spec["rationale"], "inputs": _fill(spec)}
        for key, spec in D.WORKLOAD_TIERS.items()
    }
    lab = {"label": D.WORKLOAD_LAB["label"], "rationale": D.WORKLOAD_LAB["rationale"], "inputs": _fill(D.WORKLOAD_LAB)}
    return {"tiers": tiers, "tier_order": list(D.WORKLOAD_TIERS), "lab": lab}


def _lab_facts(bench: dict[str, Any]) -> dict[str, Any]:
    """The Lab size's measured facts: the 4 vCPU run and the 6 vCPU run, both from the bench data."""

    def run(label: str) -> list[dict[str, Any]]:
        for r in bench.get("ramp", []):
            if r["label"] == label:
                return [
                    {
                        "users": lv["users"],
                        "p50_s": _half_up(lv["p50_ms"] / 1000),
                        "error_pct": _half_up(lv["error_rate"] * 100),
                        "cpu_peak": lv.get("cpu_peak"),
                        "failed_sign_ins": lv.get("failed_sign_ins"),
                    }
                    for lv in r["levels"]
                ]
        return []

    small: dict[str, Any] = next((r for r in bench.get("ramp", []) if r["label"] == "vcpu4f"), {})
    return {
        "vcpu": D.LAB_VCPU,
        "tested_vcpu": D.LAB_TESTED_VCPU,
        "ram_gb": D.LAB_RAM_GB,
        "disk_gb": D.LAB_DISK_GB,
        "current_gb": D.LAB_CURRENT_USE_GB,
        "mb_per_alert": D.MB_PER_ALERT,
        "min_free_mb": D.LAB_MIN_FREE_MB,
        "elasticsearch": False,
        "run_4vcpu": run("vcpu4f"),
        "run_6vcpu": run("vcpu6-ramp"),
        "tunables": small.get("settings", {}),
    }


def payload(bench: dict[str, Any] | None = None) -> dict[str, Any]:
    coeffs = _coefficients()
    base = M.Advanced()
    bench = bench if bench is not None else _load_bench()
    return {
        "lab": _lab_facts(bench),
        "fills": _fills(),
        "workload_keys": list(WORKLOAD_KEYS),
        "envelope": {"analysts": D.ENVELOPE_ANALYSTS, "alerts_per_hour": D.ENVELOPE_ALERTS_PER_HOUR},
        "coefficients": coeffs,
        "inputs": asdict(base),
        "box": {"vcpu": base.vcpu, "ram_gb": base.ram_gb, "disk_gb": D.LAB_DISK_GB},
        "presets": [{"key": key, "description": desc, "inputs": asdict(adv)} for key, (desc, adv) in M.PRESETS.items()],
        "bench": bench,
        "guide_url": GUIDE_URL,
    }


def render_html(bench: dict[str, Any] | None = None) -> str:
    data = payload(bench)
    blob = json.dumps(data, separators=(",", ":"), ensure_ascii=True).replace("</", "<\\/")
    page = (ASSETS / "page.html").read_text(encoding="utf-8")
    return (
        page.replace("/*__CSS__*/", (ASSETS / "page.css").read_text(encoding="utf-8"))
        .replace("/*__CALC__*/", (ASSETS / "calc.js").read_text(encoding="utf-8"))
        .replace("/*__APP__*/", (ASSETS / "app.js").read_text(encoding="utf-8"))
        .replace("/*__DATA__*/", blob)
    )


# --- benchmark data -----------------------------------------------------------------------------


def _label(stem: str) -> str:
    s = stem.removeprefix("results-").removesuffix("-merged")
    s = re.sub(r"(^|-)(svc\d*|mac)(?=-|$)", "", s)
    return s.strip("-")


def _ramp_run(path: Path, d: dict[str, Any]) -> dict[str, Any]:
    u = d["ui_ramp"]
    return {
        "label": _label(path.stem),
        "date": str(d.get("started", ""))[:10],
        "client_hosts": len(d.get("split_hosts") or []) or 1,
        "hold_minutes": u.get("hold_minutes"),
        "stopped": (u.get("stopped") or {}).get("reason"),
        "settings": d["settings_start"]["settings"],
        "levels": [
            {
                "users": lv["users"],
                "requests": lv["requests"],
                "failed_sign_ins": lv["failed_sign_ins"],
                "error_rate": lv["error_rate"],
                "p50_ms": lv["p50_ms"],
                "p95_ms": lv["p95_ms"],
                "sign_in_p50_ms": lv.get("sign_in_p50_ms"),
                "cpu_peak": (lv.get("guest") or {}).get("cpu_busy_peak"),
            }
            for lv in u["levels"]
        ],
    }


def _netem_run(path: Path, d: dict[str, Any]) -> dict[str, Any]:
    m = re.search(r"rtt(\d+)", path.stem)
    return {
        "label": path.stem,
        "rtt_ms": int(m.group(1)) if m else None,
        "steps": d["steps"],
        "seconds": [r["seconds"] for r in d["runs"] if r.get("status") == "finished"],
    }


def import_bench(scratch: Path) -> dict[str, Any]:
    """Sanitised bench data from a result folder, found by pattern."""
    ramp: dict[str, dict[str, Any]] = {}
    for p in sorted([*scratch.glob("results-ui-ramp*.json"), *scratch.glob("capacity/*/*-merged.json")]):
        d = json.loads(p.read_text(encoding="utf-8"))
        if "ui_ramp" in d:
            run = _ramp_run(p, d)
            ramp[run["label"]] = run
    netem = [
        _netem_run(p, json.loads(p.read_text(encoding="utf-8")))
        for p in sorted(scratch.glob("capacity/netem/rtt*.json"))
    ]
    return {"ramp": sorted(ramp.values(), key=lambda r: (r["date"], r["label"])), "netem": netem}


_LEAK = re.compile(
    r"\b\d{1,3}(?:\.\d{1,3}){3}\b|\b(?:svc|mac|admin|dspille|bench-[ms]-)\w*|\.(?:lab|local)\b", re.IGNORECASE
)


def write_bench(scratch: Path, out: Path = BENCH_FILE) -> dict[str, Any]:
    bench = import_bench(scratch)
    text = json.dumps(bench, indent=2) + "\n"
    leaks = _LEAK.findall(text)
    if leaks:
        raise ValueError(f"bench data still carries host or account details: {sorted(set(leaks))}")
    out.write_text(text, encoding="utf-8")
    return bench


if __name__ == "__main__":  # python -m pyfsr.cli.appliance.tune_html import DIR
    if len(sys.argv) == 3 and sys.argv[1] == "import":
        b = write_bench(Path(sys.argv[2]))
        print(f"wrote {BENCH_FILE.name}: {len(b['ramp'])} ramp runs, {len(b['netem'])} netem sets")
    else:
        print("usage: python -m pyfsr.cli.appliance.tune_html import DIR", file=sys.stderr)
        raise SystemExit(2)
