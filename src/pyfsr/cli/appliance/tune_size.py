"""Sizing calculator for ``pyfsr appliance tune size``: workload in, box size and settings out.

Pure, no I/O. Give the workload (alerts per hour, playbooks per alert, concurrent UI users, how
long a playbook run takes, retention); get vCPU, RAM, disk and a value for every setting that
``tune profile`` manages, plus the documented FortiSOAR settings it does not manage yet.

Every number carries its basis:

- ``measured``: taken from the small-profile bench runs (6 vCPU / 12 GB, Elasticsearch off,
  100 alerts/hour with about 4 playbooks per alert, and a 10/25 concurrent-user ramp).
- ``extrapolated``: a straight-line extension of a measured figure past the range that was run.
- ``fortinet``: from the FortiSOAR sizing guide or the administration and playbook guides.

Outside the measured range (roughly up to 100 alerts/hour and 10 users on one node) treat the
result as a starting point and confirm it with ``tune bench``.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Any

from . import tune_size_data as D

# Coefficients live in tune_size_data (each with its run label or source).
USED_MB_AT_SMALL = D.USED_MB_AT_SMALL
CELERY_WORKER_MB = D.CELERY_WORKER_MB
INTEGRATIONS_PROC_MB = D.INTEGRATIONS_PROC_MB
USER_MB = D.USER_MB
VCPU_BASE = D.VCPU_BASE
VCPU_PER_USER = D.VCPU_PER_USER
VCPU_PER_BUSY_WORKER = D.VCPU_PER_BUSY_WORKER  # celery sizing note only; CPU demand uses the measured per-run cost
CELERY_HEADROOM = D.CELERY_HEADROOM
MEMORY_HEADROOM = D.MEMORY_HEADROOM
ES_MB = D.ES_MB_PROCESS
GUIDE_MIN_VCPU = D.GUIDE_MIN_VCPU
GUIDE_MIN_RAM_GB = D.GUIDE_MIN_RAM_GB
GUIDE_TABLE_TOTAL_GB = D.GUIDE_TABLE_TOTAL_GB
RUN_LOG_KB = D.RUN_LOG_KB
AUDIT_GB_PER_WEEK_AT_5040_ALERTS_DAY = D.AUDIT_GB_PER_WEEK_AT_5040_ALERTS_DAY
OS_AND_APPS_GB = D.OS_AND_APPS_GB
DISK_HEADROOM = D.DISK_HEADROOM


@dataclass(frozen=True)
class Workload:
    alerts_per_hour: float = 100
    playbooks_per_alert: float = 4
    users: int = 5
    playbook_seconds: float = 30
    alert_days: int = 90
    log_days: int = 15
    audit_days: int = 90
    mb_per_alert: float = 0.1
    elasticsearch: bool = False


@dataclass
class Item:
    value: str
    reason: str
    basis: str  # measured | extrapolated | fortinet


@dataclass
class Sizing:
    workload: Workload
    vcpu: Item
    ram_gb: Item
    disk_gb: Item
    fortinet_tier: Item
    settings: dict[str, Item] = field(default_factory=dict)  # keys of tune_profiles.SETTINGS
    documented: dict[str, Item] = field(default_factory=dict)  # not applied by tune profile
    warnings: list[str] = field(default_factory=list)

    def profile_table(self) -> dict[str, tuple[str, str]]:
        """``key -> (value, reason)`` in the shape ``tune.build_plan`` takes."""
        return {k: (i.value, f"sized: {i.reason}") for k, i in self.settings.items()}

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _even_up(x: float, floor: int) -> int:
    n = max(floor, math.ceil(x))
    return n + (n % 2)


def _ram_step(gb: float) -> int:
    for step in (8, 12, 16, 24, 32, 48, 64, 96, 128):
        if gb <= step:
            return step
    return math.ceil(gb / 32) * 32


def size(w: Workload) -> Sizing:
    if w.alerts_per_hour < 0 or w.playbooks_per_alert < 0 or w.users < 0 or w.playbook_seconds <= 0:
        raise ValueError("workload values must be positive")
    runs_per_hour = w.alerts_per_hour * w.playbooks_per_alert
    runs_per_day = runs_per_hour * 24
    busy = runs_per_hour / 3600 * w.playbook_seconds
    warnings: list[str] = []

    # Celery and connector pools.
    celery_max = max(4, math.ceil(busy * CELERY_HEADROOM))
    celery_min = max(2, math.ceil(celery_max / 3))
    integrations = max(4, celery_max)
    sealab = min(14, max(4, math.ceil(celery_max / 2)))
    php_max = max(12, w.users + 4)

    # CPU.
    vcpu_raw = VCPU_BASE + busy * VCPU_PER_BUSY_WORKER + w.users * VCPU_PER_USER
    vcpu_need = _even_up(vcpu_raw, 4)
    # A standard install is never below the 8.0.1 guide minimum; the computed need is kept in the reason.
    vcpu = max(D.GUIDE_MIN_VCPU, vcpu_need)

    # Memory.
    used = (
        USED_MB_AT_SMALL
        + (celery_max - 10) * CELERY_WORKER_MB
        + (integrations - 10) * INTEGRATIONS_PROC_MB
        + w.users * USER_MB
        + (ES_MB if w.elasticsearch else 0)
    )
    ram_need = max(12, _ram_step(used * MEMORY_HEADROOM / 1024))
    ram_gb = max(D.GUIDE_MIN_RAM_GB, ram_need)

    # Disk.
    alerts_day = w.alerts_per_hour * 24
    alerts_gb = alerts_day * w.alert_days * w.mb_per_alert / 1024
    logs_gb = runs_per_day * w.log_days * RUN_LOG_KB / 1024 / 1024
    audit_gb = AUDIT_GB_PER_WEEK_AT_5040_ALERTS_DAY * alerts_day / 5040 * w.audit_days / 7
    # The 8.0.1 guide's partition-table total (1,298 GB) is the disk floor for a standard install;
    # the workload need (alerts, playbook logs, audit, head-room, OS and apps) only raises it.
    # The guide text says 500 GB minimum / 1 TB recommended; the table is the sizing basis.
    disk_gb = max(D.GUIDE_MIN_DISK_GB, math.ceil(OS_AND_APPS_GB + (alerts_gb + logs_gb + audit_gb) * DISK_HEADROOM))

    # The 8.0.1 guide's sizes for a standard install: vCPU and RAM from its text, disk from its
    # partition table (whose total is both the "minimum" and the "recommended" figure).
    tier_item = Item(
        f"{D.GUIDE_MIN_VCPU} vCPU, {D.GUIDE_MIN_RAM_GB} GB, {D.GUIDE_MIN_DISK_GB:,} GB minimum",
        f"8.0.1 deployment guide; disk is the partition table total {GUIDE_TABLE_TOTAL_GB:g} GB "
        f"(the text says 500 GB minimum / 1 TB recommended); recommended {D.GUIDE_REC_VCPU} vCPU, "
        f"{D.GUIDE_REC_RAM_GB} GB, SSD (this workload: {runs_per_day:,.0f} runs/day)",
        "docs",
    )
    if runs_per_day > 150_000:
        warnings.append(
            "Above 150,000 playbook runs/day the guide sizes an HA cluster; one node is outside what was measured."
        )

    if not w.elasticsearch:
        warnings.append("Elasticsearch off: global search and the FortiAI org-context knowledge base do not work.")
    measured_range = w.alerts_per_hour <= 100 and w.users <= 10 and w.playbooks_per_alert <= 4
    basis_cpu = "measured" if measured_range else "extrapolated"
    if not measured_range:
        warnings.append("Workload is outside the measured range (100 alerts/hour, 4 playbooks each, 10 users).")
    if w.users > 10:
        warnings.append("Above 10 users the bench saw p95 page times over 30 s at 6 vCPU; confirm with tune bench.")

    if ram_gb <= 16:
        shared_buffers, xmx, gc = "1024MB", "1024M", "SerialGC"
    elif ram_gb <= 32:
        shared_buffers, xmx, gc = "2GB", "2048M", "ParallelGC"
    else:
        shared_buffers, xmx, gc = "4GB", "4096M", "ParallelGC"
    conns = celery_max + integrations + sealab + php_max + 20
    max_connections = min(300, max(200, math.ceil(conns / 100) * 100))
    workflow_workers = 2 if vcpu <= 6 else 4 if vcpu <= 8 else 8

    b_pool = "measured" if celery_max <= 10 else "extrapolated"
    settings = {
        "celery.autoscale": Item(
            f"{celery_max},{celery_min}",
            f"{busy:.1f} busy playbook workers on average x{CELERY_HEADROOM:g} head-room",
            b_pool,
        ),
        "uwsgi.integrations.processes": Item(
            str(integrations), "one connector process per celery worker (4 queued every call)", b_pool
        ),
        "uwsgi.sealab.processes": Item(str(sealab), "half the celery pool, 4 to 14", b_pool),
        "fsr_workflow.workers": Item(
            str(workflow_workers), f"{vcpu} vCPU", "measured" if vcpu <= 6 else "extrapolated"
        ),
        "fsr_ai_celery.autoscale": Item(
            "2,1" if vcpu <= 8 else "3,2", "one AI investigation at a time on small boxes", "measured"
        ),
        "php.max_children": Item(
            str(php_max),
            f"{w.users} users + 4 for API and playbook calls; 12 hit the cap at 10 users",
            "measured" if w.users <= 10 else "extrapolated",
        ),
        "php.start_servers": Item("2" if php_max <= 16 else "4", "idle children are reaped", "measured"),
        "php.min_spare_servers": Item("1" if php_max <= 16 else "2", "with the pool size", "measured"),
        "php.max_spare_servers": Item("3" if php_max <= 16 else "6", "with the pool size", "measured"),
        "tomcat.xmx": Item(xmx, f"{ram_gb} GB RAM", "measured" if ram_gb <= 16 else "fortinet"),
        "tomcat.gc": Item(gc, f"{ram_gb} GB RAM", "measured" if ram_gb <= 16 else "fortinet"),
        "tomcat.ssl_max_threads": Item(str(min(150, max(50, w.users * 4))), "4 per user, 50 to 150", "extrapolated"),
        "pg.shared_buffers": Item(shared_buffers, f"{ram_gb} GB RAM", "measured" if ram_gb <= 16 else "fortinet"),
        "pg.max_connections": Item(str(max_connections), f"{conns} pooled clients + 20", "measured"),
    }

    documented = {
        "THREAD_POOL_WORKER": Item(
            str(min(8, vcpu)),
            "sealab config.ini, default 8; lower it when the box has fewer cores",
            "fortinet",
        ),
        "ENABLE_PRIORITY": Item(
            "false" if w.alerts_per_hour > 50 else "true",
            "playbook priority queuing; Fortinet suggests turning it off when queuing slows the box",
            "fortinet",
        ),
        "Executed playbook log retention": Item(
            f"{w.log_days} days", "Purge Logs schedule (default 15 days)", "fortinet"
        ),
        "Audit log retention": Item(f"{w.audit_days} days", "Purge Logs; off by default", "fortinet"),
        "USE_PG_SQUEEZE": Item("true", "reclaims space after purges; off on upgraded boxes", "fortinet"),
        "autovacuum_max_workers": Item("4", "best-practice guide (default 3)", "fortinet"),
        "log_min_duration_statement": Item("300", "slow-query log in ms, for diagnosis", "fortinet"),
        "Playbook log level": Item("INFO", "DEBUG fills storage quickly", "fortinet"),
    }

    return Sizing(
        workload=w,
        vcpu=Item(
            str(vcpu),
            f"{vcpu_raw:.1f} needed (base {VCPU_BASE:g} + busy workers + {w.users} users x {VCPU_PER_USER}); "
            f"guide minimum {D.GUIDE_MIN_VCPU}",
            basis_cpu,
        ),
        ram_gb=Item(
            str(ram_gb),
            f"{used / 1024:.1f} GB in use x{MEMORY_HEADROOM:g}; guide minimum {D.GUIDE_MIN_RAM_GB}",
            basis_cpu,
        ),
        disk_gb=Item(
            str(disk_gb),
            f"alerts {alerts_gb:.0f} GB + playbook logs {logs_gb:.1f} GB + audit {audit_gb:.0f} GB, "
            f"x{DISK_HEADROOM:g}, + {OS_AND_APPS_GB} GB; floor is the guide partition table total "
            f"{D.GUIDE_MIN_DISK_GB:,} GB (its text says 500 GB minimum / 1 TB recommended)",
            "fortinet",
        ),
        fortinet_tier=tier_item,
        settings=settings,
        documented=documented,
        warnings=warnings,
    )


def render(s: Sizing) -> str:
    w = s.workload
    lines = [
        f"Workload: {w.alerts_per_hour:g} alerts/hour x {w.playbooks_per_alert:g} playbooks "
        f"({w.alerts_per_hour * w.playbooks_per_alert * 24:,.0f} runs/day, {w.playbook_seconds:g} s each), "
        f"{w.users} concurrent users, Elasticsearch {'on' if w.elasticsearch else 'off'}",
        "",
        f"{'Box':<34}{'value':<22}{'basis':<14}why",
    ]
    for name, item in (
        ("vCPU", s.vcpu),
        ("RAM (GB)", s.ram_gb),
        ("Disk (GB)", s.disk_gb),
        ("FortiSOAR 8.0.1 guide", s.fortinet_tier),
    ):
        lines.append(f"{name:<34}{item.value:<22}{item.basis:<14}{item.reason}")
    lines += ["", f"{'Setting (tune size --apply)':<34}{'value':<22}{'basis':<14}why"]
    for k, item in s.settings.items():
        lines.append(f"{k:<34}{item.value:<22}{item.basis:<14}{item.reason}")
    lines += ["", f"{'Documented, set by hand':<34}{'value':<22}{'basis':<14}why"]
    for k, item in s.documented.items():
        lines.append(f"{k:<34}{item.value:<22}{item.basis:<14}{item.reason}")
    if s.warnings:
        lines += ["", *(f"! {m}" for m in s.warnings)]
    return "\n".join(lines)
