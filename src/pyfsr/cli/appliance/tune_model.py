"""Advanced sizing model and the presets for ``tune size``: workload in, box, latency, growth and limits out.

Pure, no I/O. Coefficients come from :mod:`tune_size_data`, and each figure carries its basis:
``measured`` (bench run), ``docs`` (a FortiSOAR document), or ``model`` (an assumption).

Steady-state rates use Little's law: busy playbook workers = runs per second x run seconds. A far
HA node adds ``steps x round trips x RTT`` to a run it executes (linear, no knee: the corpus has no
25-30 ms threshold). The UI page time comes from the bench fit at 6 vCPU.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Any

from . import tune_size
from . import tune_size_data as D


@dataclass(frozen=True)
class Advanced:
    alerts_per_day: float = 2400
    incidents_per_day: float = 0
    playbooks_per_day: float | None = None  # default: 4 per alert
    steps_per_playbook: float = 6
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

    def runs_per_day(self) -> float:
        return self.playbooks_per_day if self.playbooks_per_day is not None else self.alerts_per_day * 4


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

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _ram_step(gb: float) -> int:
    return tune_size._ram_step(gb)


def _far_share(ha: str) -> float:
    return {"single": 0.0, "ha2": 0.5, "ha3": D.FAR_NODE_SHARE_THREE_NODES}[ha]


def _workflow_cpu_and_busy(a: Advanced) -> tuple[float, float, float]:
    runs_s = a.runs_per_day() / 86400
    near_run_s = 1 + a.steps_per_playbook * D.NEAR_SECONDS_PER_STEP
    busy = runs_s * near_run_s  # Little's law: average busy workers
    ai_cpu = a.ai_per_day / 86400 * D.VCPU_SECONDS_PER_AI_INVESTIGATION
    poll_cpu = a.connectors * a.polls_per_hour / 3600 * D.VCPU_SECONDS_PER_POLL
    return busy, ai_cpu, poll_cpu


def advanced(a: Advanced) -> Result:
    if min(a.alerts_per_day, a.users, a.steps_per_playbook, a.connectors, a.vcpu, a.ram_gb) < 0:
        raise ValueError("workload values must not be negative")
    if a.ha not in ("single", "ha2", "ha3"):
        raise ValueError("ha must be single, ha2 or ha3")
    warnings: list[str] = []
    runs = a.runs_per_day()
    busy, ai_cpu, poll_cpu = _workflow_cpu_and_busy(a)

    # CPU demand in vCPU, summed.
    demand = D.VCPU_BASE + busy * D.VCPU_PER_BUSY_WORKER + a.users * D.VCPU_PER_USER + ai_cpu + poll_cpu
    cpu_util = demand / a.vcpu
    cpu = Item(
        f"{demand:.1f} of {a.vcpu} vCPU ({cpu_util:.0%})",
        "model",
        f"base {D.VCPU_BASE} + {busy:.2f} busy workers x {D.VCPU_PER_BUSY_WORKER} + {a.users} users x "
        f"{D.VCPU_PER_USER} (pending the vCPU runs) + AI {ai_cpu:.2f} + polls {poll_cpu:.2f}",
    )

    # RAM: measured base, plus users and the celery and integrations pools (both model-sized).
    celery_max = max(4, math.ceil(busy * D.CELERY_HEADROOM))
    integrations = max(10, celery_max)
    used_mb = (
        D.USED_MB_AT_SMALL
        + (celery_max - 10) * D.CELERY_WORKER_MB
        + (integrations - 10) * D.INTEGRATIONS_PROC_MB
        + a.users * D.USER_MB
        + (tune_size.ES_MB if a.elasticsearch else 0)
    )
    ram_need = used_mb * D.MEMORY_HEADROOM / 1024
    ram_fit = max(12, _ram_step(ram_need))
    ram_util = used_mb / (a.ram_gb * 1024)
    ram = Item(
        f"{used_mb / 1024:.1f} GB used of {a.ram_gb} GB ({ram_util:.0%}); needs {ram_fit} GB",
        "measured",
        f"{D.USED_MB_AT_SMALL} MB at the small profile (bench) + pools and users; x{D.MEMORY_HEADROOM} head-room",
    )

    # Disk: retention of alerts, incidents (two alert-sizes each, model), run logs and audit.
    alerts_gb = a.alerts_per_day * a.alert_days * a.mb_per_alert / 1024
    incidents_gb = a.incidents_per_day * a.alert_days * a.mb_per_alert * 2 / 1024
    logs_gb = runs * a.log_days * D.RUN_LOG_KB / 1024 / 1024
    audit_gb = D.AUDIT_GB_PER_WEEK_AT_5040_ALERTS_DAY * a.alerts_per_day / 5040 * a.audit_days / 7
    db_gb = math.ceil((alerts_gb + incidents_gb + logs_gb + audit_gb) * D.DISK_HEADROOM)
    es_gb = math.ceil(db_gb / D.ES_TO_PGSQL_RATIO) if a.elasticsearch else 0
    opt_gb = D.OPT_GB_SMALL if a.connectors <= 5 else D.OPT_GB_LARGE
    disk_total = D.ROOT_GB + db_gb + es_gb + opt_gb
    disk = Item(
        f"{disk_total} GB",
        "model",
        f"root {D.ROOT_GB} + pgsql {db_gb} + ES {es_gb} + /opt {opt_gb}",
    )
    partitions = {
        "root": Item(f"{D.ROOT_GB} GB", "docs", "OVA layout: 100 GiB OS disk"),
        "/var/lib/pgsql": Item(
            f"{db_gb} GB",
            "model",
            f"alerts {alerts_gb:.0f} + incidents {incidents_gb:.0f} + logs {logs_gb:.1f} + audit "
            f"{audit_gb:.0f} GB x{D.DISK_HEADROOM} (docs: the database disk needs the most volume)",
        ),
        "Elasticsearch": Item(
            f"{es_gb} GB" if a.elasticsearch else "0 (off)",
            "docs",
            f"pgsql/{D.ES_TO_PGSQL_RATIO} (OVA ratio)" if a.elasticsearch else "masked; global search off",
        ),
        "/opt": Item(f"{opt_gb} GB", "docs", "connector venvs; 30 GiB OVA, 150 GiB in the 4 TB table"),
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
    months_to_fill = (db_gb / growth_gb_month) if growth_gb_month else float("inf")

    # Latency. The UI fit is for 6 vCPU; other sizes are not measured yet.
    p50_ui_ms = D.UI_P50_BASE_MS + D.UI_P50_PER_USER_MS * a.users
    ui_basis = "measured" if (a.vcpu == 6 and 10 <= a.users <= 25) else "model"
    p50_ui = Item(
        f"{p50_ui_ms / 1000:.1f} s",
        ui_basis,
        "bench fit at 6 vCPU, 10 to 25 users (p50); extrapolated outside that range or off 6 vCPU",
    )
    p95_ui = Item(
        f"{p50_ui_ms * 4.2 / 1000:.1f} s",
        ui_basis,
        "p50 x 4.2, the median of the ramp's p95/p50 ratios (3.2 to 6.9, noisy)",
    )
    near_run_s = 1 + a.steps_per_playbook * D.NEAR_SECONDS_PER_STEP
    far_extra_s = a.steps_per_playbook * D.ROUND_TRIPS_PER_STEP * a.rtt_ms / 1000
    share = _far_share(a.ha)
    if share and a.rtt_ms:
        far_run_s = near_run_s + far_extra_s
        p50_run = Item(
            f"{near_run_s:.1f} s near; {far_run_s:.1f} s far",
            "docs",
            f"near 0.23 s/step; far + steps x {D.ROUND_TRIPS_PER_STEP} round trips x RTT (linear, measured)",
        )
        p95_run_s = far_run_s
    else:
        p50_run = Item(f"{near_run_s:.1f} s", "docs", "1 s trigger + 0.23 s per step (docs, near node)")
        p95_run_s = near_run_s
    p95_run = Item(f"{p95_run_s:.1f} s", "docs", "far node value when a far share exists; else near")

    # Headroom, and the binding constraint: the highest utilisation of the limits.
    ui_limit = D.UI_SUPPORTED_USERS_6VCPU * a.vcpu / 6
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
            f"{1 - cpu_util / D.CPU_TARGET_UTILISATION:+.0%} to the {D.CPU_TARGET_UTILISATION:.0%} target",
            "model",
            "CPU limit",
        ),
        "RAM": Item(f"{a.ram_gb - used_mb / 1024:.1f} GB free", "measured", "RAM at the bench figure"),
        "UI users": Item(
            f"{ui_limit:.0f} users supported ({a.users} now)",
            "measured" if a.vcpu == 6 else "model",
            "15 OK, 20 fails at 6 vCPU",
        ),
        "DB partition fill": Item(
            f"{months_to_fill:.0f} months to fill at this growth", "model", "pgsql partition over monthly growth"
        ),
    }
    if demand / a.vcpu > 1:
        warnings.append("CPU demand exceeds the vCPU count: the box is saturated.")
    if a.users > 15 and a.vcpu <= 6:
        warnings.append("Above 15 users at 6 vCPU the bench failed the 5% error rule.")
    if a.rtt_ms and share == 0:
        warnings.append("RTT is set but the box is single-node: it has no far node, so RTT does not apply.")
    if a.elasticsearch is False:
        warnings.append("Elasticsearch off: global search and the FortiAI knowledge base are off.")
    if ram_fit > a.ram_gb:
        warnings.append(f"RAM {a.ram_gb} GB is below the {ram_fit} GB this workload needs.")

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
        settings=base.settings,
        binding=f"{binding} ({utils[binding]:.0%} of its target limit)",
        warnings=warnings + base.warnings,
    )


PRESETS: dict[str, tuple[str, Advanced]] = {
    "lab": (
        "Lab and small business: 3 users, the bench box (6 vCPU, 12 GB, measured).",
        Advanced(alerts_per_day=2400, users=3, connectors=2, vcpu=6, ram_gb=12, alert_days=90, log_days=15),
    ),
    "medium": (
        "Medium team: 10 users, 200 alerts/hour, 8 vCPU, 16 GB.",
        Advanced(alerts_per_day=4800, users=10, connectors=6, vcpu=8, ram_gb=16, alert_days=90, log_days=15),
    ),
    "enterprise": (
        "Enterprise: 25 users, 1,000 alerts/hour, Elasticsearch on, 16 vCPU, 64 GB.",
        Advanced(
            alerts_per_day=24000,
            users=25,
            connectors=12,
            vcpu=16,
            ram_gb=64,
            elasticsearch=True,
            alert_days=180,
            log_days=30,
        ),
    ),
    "large-ha": (
        "Large HA pair: active-active, two nodes, 16 vCPU, 64 GB each, 40 ms RTT between them.",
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
        ),
    ),
}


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
