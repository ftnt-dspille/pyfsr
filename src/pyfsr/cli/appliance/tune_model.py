"""Advanced sizing model and the presets for ``tune size``: workload in, box, latency, growth and limits out.

Pure, no I/O. Coefficients come from :mod:`pyfsr.cli.appliance.tune_size_data`, and each figure carries its basis:
``measured`` (bench run), ``docs`` (a FortiSOAR document), or ``model`` (an assumption).

Steady-state rates use Little's law: busy playbook workers = runs per second x run seconds. A far
HA node adds ``steps x round trips x RTT`` to a run it executes (linear, no knee: the corpus has no
25-30 ms threshold). The UI page time comes from the bench fit at 6 vCPU.
"""

from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from . import tune_size
from . import tune_size_data as D


@dataclass(frozen=True)
class Advanced:
    alerts_per_day: float = 2400
    incidents_per_day: float = 0
    playbooks_per_day: float | None = None  # default: playbooks_per_alert per alert
    playbooks_per_alert: float = 4
    steps_per_playbook: float = 12  # D.PLAYBOOK_SIZE_STEPS: simple 5, typical 12, heavy 25
    # Optional steps of each type per playbook (keys of D.VCPU_SECONDS_PER_STEP_TYPE); replaces the step
    # count for CPU on the standard install. A for-each loop counts its iterations as loop_iteration.
    step_mix: tuple[tuple[str, float], ...] | None = None
    users: int = 3
    ai_per_day: float = 0
    connectors: int = 2
    polls_per_hour: float = 12  # per connector
    alert_days: int = 90
    log_days: int = 15
    audit_days: int = 90
    mb_per_alert: float = D.MB_PER_ALERT
    elasticsearch: bool = False
    ha: str = "single"  # single | ha2 | ha3
    rtt_ms: float = 0.0
    vcpu: int = 6
    ram_gb: int = 12
    sla_run_p95_s: float = 60.0  # model: the playbook p95 a team expects
    disk_floor_gb: int = D.GUIDE_MIN_DISK_GB  # the guide partition table total; lab uses LAB_DISK_GB
    disk_mode: str = "guide"  # guide: the guide partition layout | lab: measured use plus growth (lab_disk_need_gb)

    def runs_per_day(self) -> float:
        if self.playbooks_per_day is not None:
            return self.playbooks_per_day
        return self.alerts_per_day * self.playbooks_per_alert


def advanced_from_scenario(path: str) -> Advanced:
    """The workload in a scenario JSON exported by the sizing page (format pyfsr-tune-scenario, version 1)."""
    import json
    from dataclasses import fields

    with open(path, encoding="utf-8") as f:
        doc = json.load(f)
    if doc.get("format") != "pyfsr-tune-scenario" or doc.get("version") != 1:
        raise ValueError(f"{path}: not a sizing scenario (format pyfsr-tune-scenario, version 1)")
    names = {f.name for f in fields(Advanced)}
    kw = {k: v for k, v in (doc.get("inputs") or {}).items() if k in names}
    if kw.get("step_mix") is not None:
        mix = kw["step_mix"]
        kw["step_mix"] = tuple((str(k), float(n)) for k, n in (mix.items() if isinstance(mix, dict) else mix))
    return Advanced(**kw)


@dataclass
class Item:
    value: str
    basis: str  # measured | docs | model
    reason: str


@dataclass
class Result:
    inputs: Advanced
    cpu: Item
    ram: Item
    disk: Item
    growth: Item
    partitions: dict[str, Item]
    p50_ui: Item
    p95_ui: Item
    p50_run: Item
    p95_run: Item
    headroom: dict[str, Item]
    settings: dict[str, tune_size.Item]
    binding: str
    warnings: list[str] = field(default_factory=list)
    numbers: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _ram_step(gb: float) -> int:
    return tune_size._ram_step(gb)


def _pct(x: float) -> str:
    """Whole percent, half up on the exact value (matches the page's toFixed rounding)."""
    return f"{Decimal(x * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP)}%"


def _f2(x: float) -> str:
    """Two decimals, half up on the exact binary value (matches the page's toFixed)."""
    return str(Decimal(x).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _signed_pct(x: float) -> str:
    return ("+" if x >= 0 else "") + _pct(x)


def _far_share(ha: str) -> float:
    return {"single": 0.0, "ha2": 0.5, "ha3": D.FAR_NODE_SHARE_THREE_NODES}[ha]


def _run_vcpu_seconds(a: Advanced) -> float:
    """Measured CPU per playbook run: the standard install's fit from 8 vCPU up, the small profile's below."""
    if a.vcpu >= D.STANDARD_MIN_VCPU:
        return D.STANDARD_RUN_CPU_SCALE * _isolated_run_vcpu_seconds(a)
    return a.steps_per_playbook * D.VCPU_SECONDS_PER_STEP


def _isolated_run_vcpu_seconds(a: Advanced) -> float:
    """Standard-install cost of one run measured on its own (per step type when given)."""
    steps = (
        sum(D.VCPU_SECONDS_PER_STEP_TYPE[kind] * n for kind, n in a.step_mix)
        if a.step_mix
        else a.steps_per_playbook * D.VCPU_SECONDS_PER_STEP_STANDARD
    )
    return D.VCPU_SECONDS_PER_RUN_STANDARD - D.VCPU_SECONDS_PER_ALERT + steps


def _run_cpu_basis(a: Advanced) -> str:
    if a.vcpu >= D.STANDARD_MIN_VCPU:
        return (
            ("per step type" if a.step_mix else "per-step")
            + f" cost x {D.STANDARD_RUN_CPU_SCALE} (the per-run margin: 8.45 vCPU-s for the 12-step playbook "
            "once the box's fixed active work is counted apart), bench, standard install"
        )
    return f"{D.VCPU_SECONDS_PER_STEP} vCPU-s per step, bench, small profile"


def _analyst_cpu(a: Advanced) -> float:
    """Analysts' CPU: the standard install's measured line, flat past the page-throughput limit; small: per user."""
    if a.vcpu < D.STANDARD_MIN_VCPU:
        return a.users * D.VCPU_PER_USER
    return min(a.users, D.ui_supported_users(a.vcpu)) * D.VCPU_PER_ANALYST_STANDARD


def _active_cpu(a: Advanced) -> float:
    """The fixed work of a box that is serving anything (standard install), counted once."""
    busy = a.users > 0 or a.alerts_per_day > 0 or a.runs_per_day() > 0
    return D.VCPU_ACTIVE_STANDARD if a.vcpu >= D.STANDARD_MIN_VCPU and busy else 0.0


def _alert_cpu(a: Advanced) -> float:
    """CPU of creating the alerts themselves (standard install; inside the per-step fit below it)."""
    if a.vcpu < D.STANDARD_MIN_VCPU:
        return 0.0
    return a.alerts_per_day / 86400 * D.VCPU_SECONDS_PER_ALERT_STANDARD


def _largest_load(parts: dict[str, float]) -> str:
    """The CPU load that dominates, in words: 'mostly playbooks (62% of the CPU)'."""
    total = sum(parts.values()) or 1.0
    name = max(parts, key=lambda k: parts[k])
    return f"mostly {name} ({_pct(parts[name] / total)} of the CPU)"


def _workflow_cpu_and_busy(a: Advanced) -> tuple[float, float, float, float]:
    runs_s = a.runs_per_day() / 86400
    near_run_s = a.steps_per_playbook * D.NEAR_SECONDS_PER_STEP
    busy = runs_s * near_run_s  # Little's law: average busy workers (sizes the celery pool)
    # CPU per run, measured on alert-triggered runs: base per run plus per persisted step.
    run_cpu = runs_s * _run_vcpu_seconds(a)
    ai_cpu = a.ai_per_day / 86400 * D.VCPU_SECONDS_PER_AI_INVESTIGATION
    poll_cpu = a.connectors * a.polls_per_hour / 3600 * D.VCPU_SECONDS_PER_POLL
    return busy, run_cpu, ai_cpu, poll_cpu


def _setting_numbers(v: str) -> list[float] | None:
    out = []
    for part in str(v).split(","):
        m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(GB|MB|M|G)?\s*", part, re.I)
        if not m:
            return None
        n = float(m.group(1))
        unit = (m.group(2) or "").upper()
        out.append(n * 1024 if unit in ("G", "GB") else n)
    return out


def _at_least(value: str, floor: str) -> bool:
    a, b = _setting_numbers(value), _setting_numbers(floor)
    if a is None or b is None or len(a) != len(b):
        return str(value) == str(floor)
    return all(x >= y for x, y in zip(a, b, strict=True))


STOCK_REASON = "stock standard-install value (read on the 8 vCPU bench box); never lowered"


def standard_floor(settings: dict[str, tune_size.Item], ram_gb: float) -> dict[str, tune_size.Item]:
    """Settings for a standard box: never below the stock install; above it only with a measured basis."""
    out = {}
    for k, it in settings.items():
        stock = D.STANDARD_STOCK_SETTINGS.get(k)
        if k == "pg.shared_buffers":
            stock = f"{int(ram_gb * D.PG_SHARED_BUFFERS_MB_PER_GB)}MB"
        if stock is None:
            out[k] = it
        elif it.basis == "measured" and _at_least(it.value, stock) and str(it.value) != stock:
            out[k] = it
        else:
            out[k] = tune_size.Item(stock, STOCK_REASON, "stock")
    return out


def lab_disk_need_gb(a: Advanced) -> float:
    """Lab disk: the measured use of a lab box plus growth over retention (alerts, incidents, playbook logs)."""
    mb = (
        a.alerts_per_day * D.MB_PER_ALERT * a.alert_days
        + a.incidents_per_day * 2 * D.MB_PER_ALERT * a.alert_days
        + a.runs_per_day() * D.RUN_LOG_KB * a.log_days / 1024
    )
    return D.LAB_CURRENT_USE_GB + mb / 1024


def advanced(a: Advanced) -> Result:
    if min(a.alerts_per_day, a.users, a.steps_per_playbook, a.connectors, a.vcpu, a.ram_gb) < 0:
        raise ValueError("workload values must not be negative")
    if a.ha not in ("single", "ha2", "ha3"):
        raise ValueError("ha must be single, ha2 or ha3")
    warnings: list[str] = []
    runs = a.runs_per_day()
    busy, run_cpu, ai_cpu, poll_cpu = _workflow_cpu_and_busy(a)

    # CPU demand in vCPU, summed.
    alert_cpu = _alert_cpu(a)
    parts = {
        "background": (D.VCPU_BASE_STANDARD + _active_cpu(a)) if a.vcpu >= D.STANDARD_MIN_VCPU else D.VCPU_BASE,
        "playbooks": run_cpu,
        # Each load measured on its own and summed (standard install: VCPU_PER_ANALYST_STANDARD).
        "analysts": _analyst_cpu(a),
        "alert ingestion": alert_cpu,
        "connector polling": poll_cpu,
        "AI": ai_cpu,
    }
    demand = sum(parts.values())
    cpu_util = demand / a.vcpu
    largest = _largest_load(parts)
    cpu = Item(
        f"{demand:.1f} of {a.vcpu} vCPU ({_pct(cpu_util)}), {largest}",
        "measured",
        (
            f"base {_f2(parts['background'])} (idle + the active box's fixed work)"
            if a.vcpu >= D.STANDARD_MIN_VCPU
            else f"base {D.VCPU_BASE}"
        )
        + f" + runs {_f2(run_cpu)} ({_run_cpu_basis(a)}) "
        + (
            f"+ alerts {_f2(alert_cpu)} ({D.VCPU_SECONDS_PER_ALERT_STANDARD} vCPU-s each, bench) "
            f"+ analysts {_f2(parts['analysts'])} ({D.VCPU_PER_ANALYST_STANDARD} x up to "
            f"{D.ui_supported_users(a.vcpu)} analysts, bench, 8 vCPU) "
            if a.vcpu >= D.STANDARD_MIN_VCPU
            else f"+ alerts 0 + {a.users} users x {D.VCPU_PER_USER} (bench) "
        )
        + f"+ AI {ai_cpu:.2f} (model) + polls {poll_cpu:.2f} (bench runs); average over the day, "
        "no peak-hour factor (none was measured)",
    )

    # RAM: measured base, plus users and the celery and integrations pools (both model-sized).
    celery_max = max(4, math.ceil(busy * D.CELERY_HEADROOM))
    integrations = max(10, celery_max)
    used_mb = (
        D.USED_MB_AT_SMALL
        + (celery_max - 10) * D.CELERY_WORKER_MB
        + (integrations - 10) * D.INTEGRATIONS_PROC_MB
        + a.users * D.USER_MB
        + (D.ES_MB_PROCESS if a.elasticsearch else 0)
    )
    ram_need = used_mb * D.MEMORY_HEADROOM / 1024
    ram_fit = max(12, _ram_step(ram_need))
    ram_util = used_mb / (a.ram_gb * 1024)
    ram = Item(
        f"{used_mb / 1024:.1f} GB used of {a.ram_gb} GB ({_pct(ram_util)}); needs {ram_fit} GB",
        "measured",
        f"{D.USED_MB_AT_SMALL} MB at the small profile (bench) + pools and users; x{D.MEMORY_HEADROOM} head-room",
    )

    # Disk: retention of alerts, incidents (two alert-sizes each, model), run logs and audit. The
    # guide's partition table sets the floor: the fixed partitions and the Elasticsearch row are the
    # table's, and pgsql is the table's pgsql row grown to the workload if needed, so the total stays
    # the table's 1,298 GB until the workload needs more. The text says 500 GB / 1 TB; the table wins.
    alerts_gb = a.alerts_per_day * a.alert_days * a.mb_per_alert / 1024
    incidents_gb = a.incidents_per_day * a.alert_days * a.mb_per_alert * 2 / 1024
    logs_gb = runs * a.log_days * D.RUN_LOG_KB / 1024 / 1024
    audit_gb = D.AUDIT_GB_PER_WEEK_AT_5040_ALERTS_DAY * a.alerts_per_day / 5040 * a.audit_days / 7
    db_need_gb = math.ceil((alerts_gb + incidents_gb + logs_gb + audit_gb) * D.DISK_HEADROOM)
    fixed_gb = sum(D.GUIDE_FIXED_PARTITIONS_GB.values())
    es_need_gb = math.ceil(db_need_gb * D.ES_TO_PGSQL_RATIO)
    es_gb = max(D.GUIDE_ES_PARTITION_GB, es_need_gb) if a.elasticsearch else 0
    pg_gb = math.ceil(max(db_need_gb, a.disk_floor_gb - fixed_gb - es_gb))
    disk_total = math.ceil(fixed_gb + es_gb + pg_gb)
    if disk_total <= a.disk_floor_gb and db_need_gb <= a.disk_floor_gb - fixed_gb - es_gb:
        if a.disk_floor_gb == D.GUIDE_TABLE_TOTAL_GB:
            disk_why = f"guide partition table total {a.disk_floor_gb} GB; pgsql takes the rest"
        else:
            disk_why = f"guide floor {a.disk_floor_gb} GB; pgsql takes the rest"
    else:
        disk_why = f"workload needs more than the {a.disk_floor_gb} GB floor; partitions grown"
    disk = Item(
        f"{disk_total} GB",
        "docs",
        f"fixed partitions {fixed_gb:g} + ES {es_gb} + pgsql {pg_gb} ({disk_why})",
    )
    partitions = {
        "fixed (guide table)": Item(
            f"{fixed_gb:g} GB", "docs", "/, /boot, /tmp, /opt, /var, rabbitmq, /var/log, audit, coredump, /home"
        ),
        "/var/lib/pgsql": Item(
            f"{pg_gb} GB",
            "model",
            f"alerts {alerts_gb:.0f} + incidents {incidents_gb:.0f} + logs {logs_gb:.1f} + audit "
            f"{audit_gb:.0f} GB x{D.DISK_HEADROOM}; guide table lists 1000 GB",
        ),
        "/var/lib/elasticsearch": Item(
            f"{es_gb} GB" if a.elasticsearch else "0 (off)",
            "docs",
            f"guide table 150 GB, or the index size ({es_need_gb} GB, ratio {D.ES_TO_PGSQL_RATIO:g} to pgsql)"
            if a.elasticsearch
            else "global search off",
        ),
    }

    # Growth per month while the retention fills, and the steady state.
    growth_gb_month = (
        (a.alerts_per_day * 30 * a.mb_per_alert / 1024)
        + (a.incidents_per_day * 30 * a.mb_per_alert * 2 / 1024)
        + (runs * 30 * D.RUN_LOG_KB / 1024 / 1024)
    )
    steady_db_gb = alerts_gb + incidents_gb + logs_gb + audit_gb
    growth = Item(
        f"{growth_gb_month:.1f} GB/month ({steady_db_gb:.0f} GB at steady state)",
        "model",
        "alerts, incidents, run logs and audit rows per day x 30; steady state = retention window",
    )
    if a.disk_mode == "lab":
        lab_gb = max(math.ceil(lab_disk_need_gb(a)), D.LAB_DISK_GB)
        fixed_gb, es_gb, pg_gb, disk_total = 0, 0, lab_gb, lab_gb
        disk = Item(
            f"{lab_gb} GB",
            "model",
            f"lab: measured use {D.LAB_CURRENT_USE_GB} GB + growth over retention, floor {D.LAB_DISK_GB} GB",
        )
        partitions = {
            "lab disk (measured use + growth)": Item(
                f"{lab_gb} GB",
                "model",
                f"measured use {D.LAB_CURRENT_USE_GB} GB; growth = alerts, incidents and logs over retention",
            )
        }
    months_to_fill = (pg_gb / growth_gb_month) if growth_gb_month else float("inf")

    if a.vcpu >= D.STANDARD_MIN_VCPU:
        # Standard install: measured at 8 to 32 vCPU with 15 to 45 s think time (UI_STANDARD_LEVELS).
        p50_s, p95_s, src = D.ui_standard_page_s(a.users)
        p50_ui_ms = p50_s * 1000
        ui_basis = "measured" if a.users <= D.UI_STANDARD_PAGE_LEVELS[-1] else "model"
        why = f"measured standard install, 8 to 32 vCPU, {src}; flat across vCPU"
        p50_ui = Item(f"{p50_s:.1f} s", ui_basis, why)
        p95_ui = Item(f"{p95_s:.1f} s", ui_basis, why)
    else:
        # Small profile: joint fit over 4, 6, 8 and 12 vCPU at 10, 15 and 20 users (bench:vcpu-scaling-*).
        p50_ui_ms = (D.UI_P50_BASE_MS + D.UI_P50_PER_USER_MS * a.users) * (D.UI_VCPU_REF / a.vcpu) ** D.UI_VCPU_EXPONENT
        ui_basis = "measured" if (4 <= a.vcpu <= 12 and 10 <= a.users <= 20) else "model"
        p50_ui = Item(
            f"{p50_ui_ms / 1000:.1f} s",
            ui_basis,
            f"fit: ({D.UI_P50_BASE_MS} + {D.UI_P50_PER_USER_MS} x users) x (6 / vCPU)^{D.UI_VCPU_EXPONENT}; "
            f"RMSE {D.UI_P50_RMSE_MS / 1000:.2f} s; measured at 4 to 12 vCPU, 10 to 20 users",
        )
        p95_ui = Item(
            f"{p50_ui_ms * D.UI_P95_OVER_P50 / 1000:.1f} s",
            ui_basis,
            f"p50 x {D.UI_P95_OVER_P50} (median p95/p50 of the vCPU-scaling level means, range 1.6 to 4.8)",
        )
    near_run_s = a.steps_per_playbook * D.NEAR_SECONDS_PER_STEP
    far_extra_s = a.steps_per_playbook * D.ROUND_TRIPS_PER_STEP * a.rtt_ms / 1000
    share = _far_share(a.ha)
    if share and a.rtt_ms:
        far_run_s = near_run_s + far_extra_s
        p50_run = Item(
            f"{near_run_s:.1f} s near; {far_run_s:.1f} s far",
            "docs",
            f"near {D.NEAR_SECONDS_PER_STEP} s/step (bench); far + steps x {D.ROUND_TRIPS_PER_STEP} "
            "round trips x RTT (linear, measured)",
        )
        p95_run_s = far_run_s
    else:
        p50_run = Item(f"{near_run_s:.1f} s", "measured", f"{D.NEAR_SECONDS_PER_STEP} s per step (bench, near node)")
        p95_run_s = near_run_s
    p95_run = Item(f"{p95_run_s:.1f} s", "docs", "far node value when a far share exists; else near")

    # Headroom, and the binding constraint: the highest utilisation of the limits.
    # The user limit is flat within each measured range (4-12 vCPU small profile, 8-16 standard install).
    ui_limit = D.ui_supported_users(a.vcpu)
    ui_util = a.users / ui_limit if ui_limit else float("inf")
    utils = {
        "CPU": cpu_util / D.CPU_TARGET_UTILISATION,
        "RAM": ram_util / D.RAM_TARGET_UTILISATION,
        "UI users (5% error rule)": ui_util,
        "run latency (p95 vs SLA)": p95_run_s / a.sla_run_p95_s,
    }
    binding = max(utils, key=lambda k: utils[k])
    headroom = {
        "CPU": Item(
            f"{_signed_pct(1 - cpu_util / D.CPU_TARGET_UTILISATION)} to the {_pct(D.CPU_TARGET_UTILISATION)} target",
            "model",
            "CPU limit",
        ),
        "RAM": Item(f"{a.ram_gb - used_mb / 1024:.1f} GB free", "measured", "RAM at the bench figure"),
        "UI users": Item(
            f"{ui_limit:.0f} users supported ({a.users} now)",
            "measured" if 4 <= a.vcpu <= 32 else "model",
            (
                f"{D.UI_SUPPORTED_USERS_STANDARD} planning limit, standard install (flat across 8 to 32 vCPU: "
                "php-fpm and PostgreSQL bind first)"
                if a.vcpu >= D.STANDARD_MIN_VCPU
                else "15 planning limit, small profile (flat across 4 to 12 vCPU)"
            ),
        ),
        "DB partition fill": Item(
            f"{months_to_fill:.0f} months to fill at this growth", "model", "pgsql partition over monthly growth"
        ),
    }
    if demand / a.vcpu > 1:
        warnings.append("CPU demand exceeds the vCPU count: the box is saturated.")
    if a.users > 15 and a.vcpu <= 6:
        warnings.append("Above 15 users at 6 vCPU the bench failed the 5% error rule.")
    if a.users > D.UI_SUPPORTED_USERS_STANDARD and a.vcpu >= D.STANDARD_MIN_VCPU:
        warnings.append(
            f"Above {D.UI_SUPPORTED_USERS_STANDARD} analysts more vCPU does not help on the standard tunables "
            "(8 to 32 vCPU measured the same, and 48 or 64 php-fpm workers did worse): add nodes, not cores."
        )
    if a.rtt_ms and share == 0:
        warnings.append("RTT is set but the box is single-node: it has no far node, so RTT does not apply.")
    if not a.elasticsearch:
        warnings.append("Elasticsearch off: global search and the FortiAI knowledge base are off.")
    if ram_fit > a.ram_gb:
        warnings.append(f"RAM {a.ram_gb} GB is below the {ram_fit} GB this workload needs.")
    if a.vcpu < D.GUIDE_MIN_VCPU or a.ram_gb < D.GUIDE_MIN_RAM_GB or a.disk_floor_gb < D.GUIDE_MIN_DISK_GB:
        warnings.append(
            f"Below the FortiSOAR 8.0.1 guide minimum ({D.GUIDE_MIN_VCPU} vCPU, {D.GUIDE_MIN_RAM_GB} GB RAM, "
            f"{D.GUIDE_MIN_DISK_GB} GB disk, the partition table total; the guide text says 500 GB / 1 TB): "
            "the guide lists masked Elasticsearch data, restricted audit logs and failing services. "
            "Lab and small-profile use only."
        )

    base = tune_size.size(
        tune_size.Workload(
            alerts_per_hour=a.alerts_per_day / 24,
            playbooks_per_alert=a.runs_per_day() / a.alerts_per_day if a.alerts_per_day else 4,
            users=a.users,
            playbook_seconds=near_run_s,
            alert_days=a.alert_days,
            log_days=a.log_days,
            audit_days=a.audit_days,
            mb_per_alert=a.mb_per_alert,
            elasticsearch=a.elasticsearch,
        )
    )
    if a.vcpu >= D.STANDARD_MIN_VCPU:
        per_hour = a.alerts_per_day / 24
        if per_hour > D.MEASURED_ALERTS_PER_HOUR_STANDARD:
            warnings.append(
                f"{per_hour:,.0f} alerts an hour is above the "
                f"{D.MEASURED_ALERTS_PER_HOUR_STANDARD:,} an hour measured; "
                "the CPU figure is extrapolated."
            )
        if (
            a.users > D.COMBINED_MEASURED_ANALYSTS
            and per_hour * a.playbooks_per_alert >= D.COMBINED_MEASURED_ALERTS_PER_HOUR
        ):
            warnings.append(
                f"{a.users} analysts with {per_hour * a.playbooks_per_alert:,.0f} playbook runs an hour is beyond the "
                f"measured combination ({D.COMBINED_MEASURED_ANALYSTS} analysts with "
                f"{D.COMBINED_MEASURED_ALERTS_PER_HOUR:,} runs an hour on 8 vCPU reached 5% errors); "
                "confirm with tune bench."
            )
    return Result(
        inputs=a,
        cpu=cpu,
        ram=ram,
        disk=disk,
        growth=growth,
        partitions=partitions,
        p50_ui=p50_ui,
        p95_ui=p95_ui,
        p50_run=p50_run,
        p95_run=p95_run,
        headroom=headroom,
        settings=standard_floor(base.settings, a.ram_gb) if a.vcpu >= D.STANDARD_MIN_VCPU else base.settings,
        numbers={
            "utils": utils,
            "ram_fit": ram_fit,
            "disk_total": disk_total,
            "demand": demand,
            "p95_run_s": p95_run_s,
        },
        binding=f"{binding} ({_pct(utils[binding])} of its target limit)",
        warnings=warnings + [w for w in base.warnings if not _duplicate_of_advanced(w, a)],
    )


#: Box sizes follow the FortiSOAR 8.0.1 deployment guide (Planning, "Recommended Resource Requirements").
PRESETS: dict[str, tuple[str, Advanced]] = {
    "lab": (
        "Lab size, BELOW the guide minimum (4 vCPU, 12 GB, 80 GB disk, small profile, Elasticsearch off): 3 users, "
        "100 alerts/hour. Labs and demos only, not production.",
        Advanced(
            alerts_per_day=2400,
            users=3,
            steps_per_playbook=D.PLAYBOOK_SIZE_STEPS["simple"],
            connectors=2,
            vcpu=D.LAB_VCPU,
            ram_gb=D.LAB_RAM_GB,
            alert_days=90,
            log_days=15,
            disk_floor_gb=D.LAB_DISK_GB,
        ),
    ),
    "standard": (
        f"Standard install, the guide minimum (8 vCPU, 32 GB; disk is the guide partition table total, "
        f"{D.GUIDE_MIN_DISK_GB:,} GB; its text says 500 GB): 5 users, 100 alerts/hour, Elasticsearch on.",
        Advanced(
            alerts_per_day=2400,
            users=5,
            connectors=2,
            vcpu=D.GUIDE_MIN_VCPU,
            ram_gb=D.GUIDE_MIN_RAM_GB,
            elasticsearch=True,
            alert_days=90,
            log_days=15,
            disk_floor_gb=D.GUIDE_MIN_DISK_GB,
        ),
    ),
    "recommended": (
        f"Guide recommendation (12 vCPU, 48 GB, SSD; disk is the same table total, {D.GUIDE_REC_DISK_GB:,} GB; "
        f"its text says 1 TB): 10 users, 200 alerts/hour, 6 connectors, Elasticsearch on.",
        Advanced(
            alerts_per_day=4800,
            users=10,
            connectors=6,
            vcpu=D.GUIDE_REC_VCPU,
            ram_gb=D.GUIDE_REC_RAM_GB,
            elasticsearch=True,
            alert_days=90,
            log_days=15,
            disk_floor_gb=D.GUIDE_REC_DISK_GB,
        ),
    ),
    "large-ha": (
        f"Large HA pair: active-active, two nodes, 16 vCPU, 64 GB each, {D.GUIDE_REC_DISK_GB:,} GB floor "
        f"(the guide partition table), 40 ms RTT between them. "
        "Sized by the model above the guide recommendation.",
        Advanced(
            alerts_per_day=24000,
            users=20,
            connectors=12,
            vcpu=16,
            ram_gb=64,
            elasticsearch=True,
            alert_days=180,
            log_days=30,
            ha="ha2",
            rtt_ms=40,
            disk_floor_gb=D.GUIDE_REC_DISK_GB,
        ),
    ),
}


# --- the box the page recommends (calc.js recommend and chooseBox) ----------------------------------
def _fits(r: Result, box_vcpu: int, box_ram: int) -> bool:
    u = r.numbers["utils"]
    keys = ["CPU", "RAM", "run latency (p95 vs SLA)"]
    # More cores do not add analysts on the standard install (measured flat at 40 from 8 to 32 vCPU): the
    # analyst limit decides the box only below it, and above 40 the answer is a warning, not a bigger box.
    if box_vcpu < D.STANDARD_MIN_VCPU:
        keys.append("UI users (5% error rule)")
    return all(u[k] <= 1 for k in keys) and r.numbers["ram_fit"] <= box_ram


def recommend(a: Advanced) -> dict[str, Any] | None:
    """Smallest box of BOX_LADDER that keeps every measured limit within target and fits the RAM need."""
    from dataclasses import replace

    for v, g in D.BOX_LADDER:
        r = advanced(replace(a, vcpu=v, ram_gb=g))
        if _fits(r, v, g):
            return {"vcpu": v, "ram_gb": g, "disk_gb": r.numbers["disk_total"]}
    return None


def why_above(a: Advanced, floor: dict[str, Any]) -> list[str]:
    """What a box at ``floor`` cannot hold, each with its number: the reason to go above it."""
    from dataclasses import replace

    r = advanced(replace(a, vcpu=floor["vcpu"], ram_gb=floor["ram_gb"]))
    n, u, out = r.numbers, r.numbers["utils"], []
    if u["CPU"] > 1:
        out.append(
            f"CPU: the workload needs {n['demand']:.1f} vCPU on average; {floor['vcpu']} vCPU at the "
            f"{D.CPU_TARGET_UTILISATION:.0%} target gives {floor['vcpu'] * D.CPU_TARGET_UTILISATION:.1f}"
        )
    if u["RAM"] > 1 or n["ram_fit"] > floor["ram_gb"]:
        out.append(f"RAM: needs {n['ram_fit']} GB; the box has {floor['ram_gb']} GB")
    if u["run latency (p95 vs SLA)"] > 1:
        out.append(f"playbook p95 {n['p95_run_s']:.0f} s is over the {a.sla_run_p95_s:.0f} s target")
    if floor["vcpu"] < D.STANDARD_MIN_VCPU and u["UI users (5% error rule)"] > 1:
        out.append(f"analysts: {a.users} is over the {D.ui_supported_users(floor['vcpu'])} measured on this box")
    return out


def choose_box(a: Advanced, floor: dict[str, Any], fallback: dict[str, Any]) -> dict[str, Any]:
    """The box the page's answer shows: recommend(), never below ``floor``; ``fallback`` flagged beyond."""
    from dataclasses import replace

    need = advanced(replace(a, disk_floor_gb=0)).numbers["disk_total"]
    rec = recommend(a)
    why = why_above(a, floor)
    if rec is None:
        return {**fallback, "need_gb": need, "floored": False, "beyond": True, "why": why}
    vcpu = max(rec["vcpu"], floor["vcpu"])
    ram = max(rec["ram_gb"], floor["ram_gb"])
    disk = max(need, floor["disk_gb"]) if floor["disk_model"] else max(math.ceil(lab_disk_need_gb(a)), floor["disk_gb"])
    return {
        "vcpu": vcpu,
        "ram_gb": ram,
        "disk_gb": disk,
        "need_gb": need,
        "floored": vcpu != rec["vcpu"] or ram != rec["ram_gb"],
        "beyond": False,
        "why": why if (vcpu, ram) != (floor["vcpu"], floor["ram_gb"]) else [],
    }


def page_floor(use: str) -> dict[str, Any]:
    """The page's floorFor(): the Lab size for a lab, else the guide minimum with the guide disk model."""
    if use == "lab":
        return {"vcpu": D.LAB_VCPU, "ram_gb": D.LAB_RAM_GB, "disk_gb": D.LAB_DISK_GB, "disk_model": False}
    return {"vcpu": D.GUIDE_MIN_VCPU, "ram_gb": D.GUIDE_MIN_RAM_GB, "disk_gb": D.GUIDE_MIN_DISK_GB, "disk_model": True}


def _duplicate_of_advanced(w: str, a: Advanced) -> bool:
    """Warnings the advanced model already states, and the small profile's range warnings on a standard box."""
    if a.vcpu >= D.STANDARD_MIN_VCPU and (w.startswith("Workload is outside") or w.startswith("Above 10 users")):
        return True
    return w.startswith("Elasticsearch off") or w.startswith("RAM ") or "Fortinet" in w


def preset(name: str) -> Result:
    if name not in PRESETS:
        raise ValueError(f"unknown preset {name!r}; choose one of {', '.join(PRESETS)}")
    return advanced(PRESETS[name][1])


def render(r: Result) -> str:
    rows = [
        ("CPU demand", r.cpu.value, r.cpu),
        ("RAM", r.ram.value, r.ram),
        ("Disk", r.disk.value, r.disk),
        ("Growth", r.growth.value, r.growth),
        ("p50 UI page", r.p50_ui.value, r.p50_ui),
        ("p95 UI page", r.p95_ui.value, r.p95_ui),
        ("p50 playbook run", r.p50_run.value, r.p50_run),
        ("p95 playbook run", r.p95_run.value, r.p95_run),
    ]
    lines = [f"{'figure':<22}{'value':<46}{'basis':<10}why"]
    lines += [f"{k:<22}{v:<46}{i.basis:<10}{i.reason}" for k, v, i in rows]
    lines += ["", "Partitions:"] + [f"  {k:<18}{i.value:<12}{i.basis:<8}{i.reason}" for k, i in r.partitions.items()]
    lines += ["", "Headroom:"] + [f"  {k:<26}{i.value}  ({i.basis})" for k, i in r.headroom.items()]
    lines += ["", f"Binding constraint: {r.binding}"]
    lines += ["", "Settings (tune size --apply):"] + [f"  {k:<30}{i.value:<10}{i.basis}" for k, i in r.settings.items()]
    if r.warnings:
        lines += ["", *(f"! {w}" for w in r.warnings)]
    return "\n".join(lines)
