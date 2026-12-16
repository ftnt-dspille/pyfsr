"""Coefficients for ``tune size`` presets and the advanced model, each with its source.

Pure data, no I/O. Every value names where it came from:

- ``bench:<label>``: a small-profile bench run on a 6 vCPU / 12 GB box (the run label is in the
  bench record kept outside this repository).
- ``docs:<name>``: a FortiSOAR document in the documentation corpus (the HA setup and hostnames
  reference, the OVA disk layout reference, or the sizing guide).
- ``model``: an assumption of this calculator, not measured. Treat it as a starting point.
- ``pending``: a placeholder that a bench run will replace. The ``tune_size`` basis reports it as
  ``model`` until then.
"""

from __future__ import annotations

from typing import Any

# --- UI latency and vCPU scaling (bench:vcpu-scaling-4, -6, -8, -12; 10/15/20 users, 2-minute holds) -
#: Joint fit of the p50 page time over the four vCPU sizes and 10, 15, 20 users (12 level means):
#: p50 = (UI_P50_BASE_MS + UI_P50_PER_USER_MS * users) * (UI_VCPU_REF / vcpu) ** UI_VCPU_EXPONENT.
#: RMSE 0.68 s on p50 values of 2 to 7 s: run-to-run spread at one level was about 1 s, so treat the
#: vCPU exponent as a fitted trend, not a tight law. Earlier 6 vCPU fit (bench:thr1, 10-25 users):
#: 1412 + 163 per user; the joint fit replaces it.
UI_P50_BASE_MS = 1650
UI_P50_PER_USER_MS = 185
UI_VCPU_REF = 6
UI_VCPU_EXPONENT = 0.55
UI_P50_RMSE_MS = 680
#: p95 over p50 for the same 12 level means: median 2.9, range 1.6 to 4.8 (bench:vcpu-scaling-*).
UI_P95_OVER_P50 = 2.9
#: The 5% error-rate rule (bench:thr1, bench:b15-rep, bench:exp-php12). 15 users held, 20 failed.
#: The vCPU scaling runs never exceeded 3.6% error at 20 users, and pyfsr's p95 rule stopped only the
#: 8 vCPU run (at 20 users). The user limit is therefore flat across 4 to 12 vCPU in the measured range.
UI_ERROR_LIMIT = 0.05
UI_SUPPORTED_USERS_6VCPU = 15  # planning limit; bench:thr1 (15 users at 4.4% error), 20 failed at 8.1%.
#: Standard install, the box's own tunables (php-fpm 24 workers), analysts pausing 15 to 45 s between
#: pages, 5-minute holds, sign-ins spread over 90 s (bench:e92-{8,12,16}v-think-ui-*). Per vCPU and users:
#: (p50 s, p95 s, error rate, box CPU peak). Capacity is flat from 8 to 16 vCPU: the 24 php-fpm workers and
#: a PostgreSQL connection per API request bind before the cores do (php-fpm hit max_children in every run).
UI_STANDARD_LEVELS: dict[int, dict[int, tuple[float, float, float, float]]] = {
    8: {20: (5.2, 8.0, 0.0, 1.00), 40: (6.4, 13.8, 0.017, 0.97), 60: (7.9, 34.4, 0.095, 0.98)},
    12: {20: (5.4, 8.3, 0.0, 0.72), 40: (6.1, 12.5, 0.006, 0.91), 60: (9.9, 35.0, 0.034, 0.91)},
    16: {40: (6.4, 14.8, 0.006, 0.71), 60: (13.4, 35.7, 0.020, 0.88), 80: (9.8, 80.4, 0.215, 0.95)},
    24: {40: (8.1, 18.6, 0.020, 0.78), 60: (11.5, 44.8, 0.062, 0.79), 80: (7.8, 38.4, 0.196, 0.76)},
    32: {40: (8.1, 22.0, 0.042, 0.65), 60: (11.0, 47.4, 0.079, 0.70), 80: (8.3, 51.5, 0.204, 0.67)},
}
#: Planning limit for the standard install: 40 analysts held under the 5% rule at 8, 12, 16, 24 and 32 vCPU;
#: 60 broke it at 8, 24 and 32 vCPU and put p95 over 30 s at every size. At 24 and 32 vCPU the box CPU peaked
#: at 65 to 79%: more cores do not add analysts. Raising php-fpm max_children does not lift it either: at
#: 16 vCPU with 48 workers 40 analysts gave 5.6% errors and with 64 workers 3.7% (24 workers: 0.6%), and 60
#: analysts 8.0% and 7.7% (bench:e92-16v-php48-ui-*, e92-16v-php64-ui-*).
#: Repeated on 8.0.1 at 8 vCPU with the scripted suite (fsr-bench e92 2026-12-16_0808, 8 load generators, box
#: CPU sampled): 20 analysts 5.9 / 9.3 s, 0% errors; 40: 14.6 / 28.3 s, 4.0%; 60: 19.9 / 57.1 s, 18.9%; 80:
#: 39.4% errors. The limit holds at 40; the page times at 40 and up are about twice the 8 vCPU row above, so
#: that row is kept as measured and this run is not averaged into it.
UI_SUPPORTED_USERS_STANDARD = 40


#: Analyst levels whose page times feed the standard-install estimate. 80 is left out: at 80 analysts 20% of
#: requests failed at every size, so its p50 reads low.
UI_STANDARD_PAGE_LEVELS = (20, 40, 60)


def _median(xs: list[float]) -> float:
    xs = sorted(xs)
    n = len(xs)
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2


def ui_standard_page_s(users: float) -> tuple[float, float, str]:
    """Measured page time (p50 s, p95 s, source) for a standard box at this many analysts.

    Page time did not fall with more vCPU (8 to 32), so each analyst level is the median over every measured
    size; between levels it is interpolated, below the lowest it holds the lowest, above the highest it holds
    the highest (the analyst limit warning covers that range).
    """
    pts = []
    for lvl in UI_STANDARD_PAGE_LEVELS:
        rows = [v[lvl] for v in UI_STANDARD_LEVELS.values() if lvl in v]
        pts.append((lvl, _median([r[0] for r in rows]), _median([r[1] for r in rows]), len(rows)))
    if users <= pts[0][0]:
        lvl, p50, p95, n = pts[0]
        return p50, p95, f"{lvl} analysts (median of {n} sizes)"
    for (l0, a50, a95, _), (l1, b50, b95, _) in zip(pts, pts[1:], strict=False):
        if users <= l1:
            f = (users - l0) / (l1 - l0)
            return a50 + f * (b50 - a50), a95 + f * (b95 - a95), f"between {l0} and {l1} analysts"
    lvl, p50, p95, n = pts[-1]
    return p50, p95, f"{lvl} analysts (median of {n} sizes)"


def ui_supported_users(vcpu: float) -> int:
    """Measured analyst planning limit: the small-profile figure below 8 vCPU, the standard install's above."""
    return UI_SUPPORTED_USERS_STANDARD if vcpu >= 8 else UI_SUPPORTED_USERS_6VCPU


#: Measured at 15 users on the baseline (bench:b15-rep): p50, p95, error rate, failed sign-ins.
UI_15_BASELINE = {"p50_ms": 4049, "p95_ms": 13611, "error_rate": 0.0119, "failed_sign_ins": 1}

# --- Box resources (bench:thr1 guest samples) ---------------------------------------------------
#: Guest memory in use at the small profile with no extra users (bench:thr1, 10-user level).
USED_MB_AT_SMALL = 9600
#: Resident memory per extra celery worker and per integrations uwsgi process (bench:thr1 svc_mb).
CELERY_WORKER_MB = 250
INTEGRATIONS_PROC_MB = 240
#: Resident memory per signed-in UI user: slope of guest used memory on users over the 12 vCPU-scaling
#: level means (bench:vcpu-scaling-*): 46 MB per user. Replaces the 65 MB of bench:thr1.
USER_MB = 46
#: Background CPU of the small profile with no playbooks and no users (bench:thr1, 1-2 vCPU).
VCPU_BASE = 1.5
#: CPU per signed-in active UI user: mean of guest busy vCPU over users across the 12 vCPU-scaling
#: level means (bench:vcpu-scaling-*): 0.23 vCPU per user (median 0.18, spread 0.09 to 0.54).
VCPU_PER_USER = 0.23
#: Analysts and playbooks together, 8 vCPU, all driven from the bench host (bench:e92-8v-combo-ui20 and
#: e92-8v-combo-ui20-mix): 20 analysts alone gave p50 5.4 s, p95 7.3 s, 0% errors, CPU peak 77%; adding the
#: 12-step triage playbook at 1,200 alerts/hour gave 5.8 s, 7.5 s, 5.0% errors, CPU peak 85%, and the
#: playbooks cost 6.6 vCPU-s per run on top of the analysts against 19.2 alone. The loads do not add up
#: linearly; the model adds them, which over-states CPU (conservative), and the error rate is the limit to watch.
#: Playbook CPU, measured on 6 vCPU at a sustained alert-triggered rate (bench:pb200, pb600, pb1200 at
#: 3 steps; bench:pb600s9 at 9 steps; one run per alert, baseline tunables). CPU above idle per run.
#: Through-origin fit to the 9-step run (14.5 vCPU-s per run = 1.6 per step, the closest to the 10-step
#: presets). The 3-step runs measured 2.7 to 3.3 vCPU-s per run; this constant gives 4.8, so small
#: playbooks are over-predicted (conservative). Two step counts cannot separate a base from the step cost.
VCPU_SECONDS_PER_STEP = 1.6
#: Standard install (8 vCPU and up, the box's own tunables): CPU per alert-triggered run, by step type. Each
#: type ran as its own playbook (trigger, 5 steps of the type, end; the loop is one for-each of 20 updates)
#: at 1,200 alerts/hour for 3 minutes, 61 runs, at 12, 16, 24 and 32 vCPU (bench:e92-{12,16,24,32}v-mix-*).
#: Cost per step = (run - trigger-only run) / steps, averaged over the four sizes; run totals agreed within
#: about 20% across sizes with no trend, except create_record (below). A realistic 12-step triage playbook
#: using every type measured 23.0, 24.1 and 24.3 vCPU-s per run at 16, 24 and 32 vCPU; these figures
#: predict 21.7 (9% under). The same playbook measured 19.2 at 8 vCPU and 22.5 at 12 vCPU, driven from the
#: bench host (bench:e92-8v-mix-mix, e92-12v-mix-mix); 23.8 is kept as the planning figure (conservative
#: below 16 vCPU). Starting the runs from another host changed the cost by 1 to 4% (update and find at
#: 12 vCPU, bench:e92-12v-mix-{update,find} against the earlier runs).
#: Cross-check on 8.0.1 at 8 vCPU with the scripted suite (fsr-bench e92 2026-12-16_1119, 71 runs per type, no
#: errors): trigger-only run 5.4, the 12-step playbook 14.8 per run (planning figure 23.8), create_record 2.35
#: per step (fits its rise with size). Lower than the figures here at every type, so these stay (conservative).
VCPU_SECONDS_PER_RUN_STANDARD = 5.7  # the trigger and end alone (mean of 6.3, 4.1, 6.5, 5.8)
VCPU_SECONDS_PER_STEP_TYPE: dict[str, float] = {
    "set_variable": 0.24,  # Jinja-heavy: list filters, a dict built and serialised
    "decision": 0.15,
    "delay": 0.20,  # 1 s delay
    "code_snippet": 0.58,  # 300-row group-by in the sandbox
    "connector_utility": 0.68,  # cyops_utilities extract_artifacts
    "aggregate_query": 0.72,  # make_cyops_request group-by/count on alerts
    "child_playbook": 0.65,  # workflow_reference, synchronous, child sets a variable
    "update_record": 0.88,
    "loop_iteration": 0.63,  # one iteration of a for-each update_record
    "find_record": 1.23,  # up to 50 alerts
    "delete_record": 0.28,
    # Creating an alert also runs the box's own alert on-create playbooks; it rose with size (2.8, 4.0,
    # 4.3, 5.1 at 12, 16, 24, 32 vCPU), the only type with a trend.
    "create_record": 4.04,
}
#: CPU per persisted step of the realistic mix: (23.8 - 5.7) / 12 steps. Used when only a step count is known.
VCPU_SECONDS_PER_STEP_STANDARD = 1.5
#: CPU of one alert created through the API with no playbook of its own (the box's own on-create work and
#: indexing included), standard install, bench:e92-8v-ingest-1200, e92-8v-ingest-3600 and e92-12v-ingest-3600:
#: 4.7, 3.7 and 4.2 vCPU-s per alert, mean 4.2. Every run measured above created its own alert, so the
#: base per run is VCPU_SECONDS_PER_RUN_STANDARD - VCPU_SECONDS_PER_ALERT, and each alert costs this once.
VCPU_SECONDS_PER_ALERT = 4.2
#: Playbook size in plain words: persisted steps per run. "typical" is the measured 12-step triage playbook
#: (every step type once or more); simple and heavy are priced at the same measured cost per step.
PLAYBOOK_SIZE_STEPS = {"simple": 5, "typical": 12, "heavy": 25}
#: Below this vCPU count the small-profile figures above apply; from it up, the standard install's.
STANDARD_MIN_VCPU = 8
#: Busy workers still size the celery pool (Little's law), not the CPU.
VCPU_PER_BUSY_WORKER = 0.25  # simple path only (tune_size.size); the advanced model uses the measured per-run cost
#: vCPU-seconds per AI investigation (model). An 8.0.1 run through a lab OpenAI-compatible LLM was
#: inconclusive: one batch of 3 concurrent investigations measured 16.2 each, the one completed single run
#: 0.5, and 2 of 3 single runs failed on the model's output (investigation planning lacked a field). Kept at
#: the model value until a repeat with a model whose output the planner accepts.
VCPU_SECONDS_PER_AI_INVESTIGATION = 60.0
#: vCPU-seconds per connector poll: one scheduled run (the measured base per run, 5.7 - 4.2 for its alert)
#: plus one connector step (cyops_utilities, 0.68 measured), from the bench:e92 runs. Records a poll creates
#: count as alerts.
VCPU_SECONDS_PER_POLL = 2.2
#: Celery pool head-room over the average busy workers (bench:thr1; 4 workers fell behind at 100
#: alerts/hour with about 30 s enrichment runs).
CELERY_HEADROOM = 3.0
MEMORY_HEADROOM = 1.2
#: Utilisation the calculator treats as the limit for CPU and RAM headroom (model).
CPU_TARGET_UTILISATION = 0.8
RAM_TARGET_UTILISATION = 0.85

# --- Playbook run time (docs:HA setup reference, measured on the 8.0.1 cluster) -----------------
#: Near-node run time per persisted step, seconds (bench:pb600s9: 1.23 s mean over 9 steps = 0.14 per
#: step, through the origin; bench:pb200: 0.31 s for 3 steps, so small playbooks are over-predicted).
#: The docs figure (0.23 s per step, HA cluster, set_variable steps) is kept for comparison.
NEAR_SECONDS_PER_STEP = 0.14
NEAR_SECONDS_PER_STEP_DOCS = 0.23
#: Sequential database round trips per find_record step, fitted from the RTT sweep (bench:rtt0,
#: bench:rtt30, bench:rtt60: 10 steps, 3 runs each, linear fit 2.45 s + 0.552 s per RTT-ms per run).
ROUND_TRIPS_PER_STEP = 55
#: Sequential round trips per persisted set_variable step (docs: 7.3 s per step at about 300 ms RTT,
#: 20 steps; about 24 round trips). Kept for comparison with the bench figure.
ROUND_TRIPS_PER_SET_VARIABLE_STEP_DOCS = 24
#: Connector list round trips, sequential (docs: about 35 s at 300 ms RTT, over a hundred queries).
ROUND_TRIPS_CONNECTOR_LIST = 117
#: Fraction of runs that land on a far HA node (docs: about a third with three nodes).
FAR_NODE_SHARE_THREE_NODES = 1 / 3

# --- FortiSOAR 8.0.1 deployment guide (docs:deployment-guide, Planning, "Recommended Resource
# Requirements"; the disk table is introduced by "Following is a table that contains the recommended
# disk sizes" and Procedure step 2 re-quotes it) ----------------------------------------
#: vCPU and RAM from the guide's text: minimum 8 vCPU / 32 GB (below it the guide lists masked
#: Elasticsearch data, restricted audit logs and failing services), recommended 12 vCPU / 48 GB,
#: SSD preferred. Disk comes from the partition table below, not the text: the text says 500 GB
#: minimum and 1 TB recommended, but the table's rows sum to 1,298 GB, and the table is the sizing
#: basis (decision 2026-12-15, lab-task #51).
GUIDE_MIN_VCPU = 8
GUIDE_MIN_RAM_GB = 32
GUIDE_REC_VCPU = 12
GUIDE_REC_RAM_GB = 48
#: The guide's partition table (GB), Planning, "Recommended Resource Requirements".
#: Fixed partitions are everything except pgsql and Elasticsearch.
GUIDE_FIXED_PARTITIONS_GB = {
    "/": 30,
    "/boot": 1.5,
    "/tmp": 5,
    "/opt": 20,
    "/var": 10,
    "/var/lib/rabbitmq": 11.5,
    "/var/log": 10,
    "/var/log/audit": 1,
    "/var/log/cyops/coredump": 49,
    "/home": 10,
}
#: /var/lib/elasticsearch and /var/lib/pgsql rows of the guide table (GB). These are the rows that
#: shrink on a lab or small install: the pgsql row is sized from the actual retention (disk_mode
#: "lab", measured use plus growth) and the Elasticsearch row drops to zero when search is off;
#: the 148 GB of system partitions keeps the installer's layout.
GUIDE_ES_PARTITION_GB = 150
GUIDE_PGSQL_PARTITION_GB = 1000
#: Total of the partition table, GB (docs:deployment-guide, "Recommended Resource Requirements"):
#: the fixed rows plus the Elasticsearch and pgsql rows. The guide text says 500 GB minimum /
#: 1 TB recommended for the disk; the table is the sizing basis, so both disk totals below are
#: this sum.
GUIDE_TABLE_TOTAL_GB = int(sum(GUIDE_FIXED_PARTITIONS_GB.values())) + GUIDE_ES_PARTITION_GB + GUIDE_PGSQL_PARTITION_GB
#: Minimum disk for a standard install (docs:deployment-guide): the partition table's total,
#: not the text's 500 GB.
GUIDE_MIN_DISK_GB = GUIDE_TABLE_TOTAL_GB
#: Recommended disk for a standard install (docs:deployment-guide): the same table total,
#: not the text's 1 TB.
GUIDE_REC_DISK_GB = GUIDE_TABLE_TOTAL_GB
#: Lab size (below the guide minimum, labs and demos only): the bare minimum that runs FortiSOAR in a lab.
#: Small-profile figure from the bench; NOT proven by a fresh build. Lab disk is the small profile's use
#: (about 12 GB) plus headroom.
LAB_DISK_GB = 80
#: Lab disk in use: measured on a lab box after the benches (df total, 2026-12-13). The lab disk is this
#: plus growth over retention (MB_PER_ALERT and the playbook log size), and never below LAB_DISK_GB.
LAB_CURRENT_USE_GB = 21
#: Lab size vCPU and RAM. 4 vCPU is the bench:vcpu4f box (10, 15 and 20 users held, CPU at 100%).
#: 12 GB is the smallest tested box (small profile, Elasticsearch off). Below 12 GB is untested.
LAB_VCPU = 4
LAB_RAM_GB = 12
#: The lab profile the bench tested in full (6 vCPU). Boxes up to it are named Lab.
LAB_TESTED_VCPU = 6
#: Lowest guest memory available over the bench:vcpu4f run (merged file, 20-user level): measured.
LAB_MIN_FREE_MB = 2723

# --- Disk (docs:OVA disk layout reference; the sizing guide) ----------------------------------
#: Root (OS, /var, logs) partition, GB (docs: 100 GiB OVA disk). Kept for the OVA comparison.
ROOT_GB = 100
#: Elasticsearch disk use relative to the primary database (docs: 8.0.1 deployment guide, "ElasticSearch
#: disk usage would be the same as the primary database sizes"). The OVA layout gave 1/6; the guide wins.
#: Measured on 8.0.1 (8 vCPU, ES running): 2,000 alerts of 25 KB grew the ES indices by 47 MB (cyops_alerts
#: 34.6, cyops_indicators 12.5) against 44 MB of primary data: 1.07. The guide's 1.0 stands.
ES_TO_PGSQL_RATIO = 1.0
#: /opt (connector venvs and binaries), GB (docs: 29.8 GiB OVA; 150 GiB in the 4 TB scaling table).
OPT_GB_SMALL = 30
OPT_GB_LARGE = 150
#: Stored MB per alert, measured (bench:disk2000): 2,000 alerts of 25 KB each (FortiSIEM-shaped XML)
#: grew primary data (indexes included) by 35 MB, audit by 53 MB and workflow logs by 72 MB:
#: 0.080 MB per alert in total (primary 0.017, audit 0.027, workflow logs 0.036). The 0.1 MB assumption
#: was close. Elasticsearch index size is not measured (ES is masked on the bench box). Raise this with
#: --mb-per-alert when alerts carry attachments.
MB_PER_ALERT = 0.08
#: Executed playbook log per run, KB (docs: sizing guide).
#: Elasticsearch process and default 4 GB heap, MB. Measured (bench:es-onoff, 8 vCPU / 32 GB box): stopping
#: ES freed 5.0 GB of host memory; its unit held 5.4 GB. The index itself was too small there to size.
ES_MB_PROCESS = 5000
RUN_LOG_KB = 5
#: Audit log per week at 5040 alerts/day, GB (docs: sizing guide).
AUDIT_GB_PER_WEEK_AT_5040_ALERTS_DAY = 7.0
OS_AND_APPS_GB = 40
DISK_HEADROOM = 2.0

# --- Workload fills (model: typical values, not measured) ---------------------------------------
#: Model: typical SOC workloads for the Production tiers. Picking a tier fills every workload field with
#: these values; editing any field afterwards marks the tier Custom. steps_per_playbook is one of
#: PLAYBOOK_SIZE_STEPS (simple 5, typical 12). runs_per_alert is playbook runs per
#: alert; nodes is 1, 2 or 3; rtt_ms applies only with more than one node.
WORKLOAD_TIERS: dict[str, Any] = {
    "smb": {
        "label": "SMB",
        "rationale": "A small team on one box: a few analysts, a few thousand alerts a day, 90-day retention.",
        "users": 5,
        "alerts_per_day": 2000,
        "incidents_per_day": 20,
        "runs_per_alert": 4,
        "steps_per_playbook": 5,
        "ai_per_day": 20,
        "connectors": 2,
        "nodes": 1,
        "rtt_ms": 0,
        "elasticsearch": True,
        "alert_days": 90,
        "log_days": 15,
        "audit_days": 90,
    },
    "enterprise": {
        "label": "Enterprise",
        "rationale": "A large SOC with a two-node HA pair close together and 180-day retention.",
        "users": 25,
        "alerts_per_day": 20000,
        "incidents_per_day": 200,
        "runs_per_alert": 4,
        "steps_per_playbook": 12,
        "ai_per_day": 200,
        "connectors": 10,
        "nodes": 2,
        "rtt_ms": 2,
        "elasticsearch": True,
        "alert_days": 180,
        "log_days": 30,
        "audit_days": 180,
    },
    "hyperscale": {
        "label": "Hyperscale",
        "rationale": "A very large SOC: three nodes at 5 ms and a year of alerts. Past any single box measured.",
        "users": 100,
        "alerts_per_day": 200000,
        "incidents_per_day": 1000,
        "runs_per_alert": 3,
        "steps_per_playbook": 12,
        "ai_per_day": 1000,
        "connectors": 30,
        "nodes": 3,
        "rtt_ms": 5,
        "elasticsearch": True,
        "alert_days": 365,
        "log_days": 30,
        "audit_days": 365,
    },
}
#: Model: the Lab or demo fill, set when Lab or demo is picked (below the guide minimum, labs and demos).
WORKLOAD_LAB: dict[str, Any] = {
    "label": "Lab or demo",
    "rationale": "A lab or demo: a few analysts and a light load, search off, 30-day retention.",
    "users": 3,
    "alerts_per_day": 2400,
    "incidents_per_day": 5,
    "runs_per_alert": 4,
    "steps_per_playbook": 5,
    "ai_per_day": 5,
    "connectors": 2,
    "nodes": 1,
    "rtt_ms": 0,
    "elasticsearch": False,
    "alert_days": 30,
    "log_days": 7,
    "audit_days": 30,
}
#: One box's measured envelope: the planning limit for signed-in analysts (see UI_SUPPORTED_USERS_6VCPU) and
#: the sustained alert rate measured on one box at 3 steps (bench:pb1200, 6 vCPU). Beyond these, one box is
#: not the answer.
ENVELOPE_ANALYSTS = UI_SUPPORTED_USERS_6VCPU
ENVELOPE_ALERTS_PER_HOUR = 1200


# --- Standard-install settings floor -------------------------------------------------------------
#: Stock settings of a standard install, read on the bench box at 8 vCPU / 32 GB before any tuning
#: (tune show; bench:e92 settings_start). On boxes of STANDARD_MIN_VCPU and up these are floors: the
#: small-profile formulas never lower them, and a sized value above one replaces it only with a measured
#: basis. The 40-analyst limit was measured on exactly these values.
STANDARD_STOCK_SETTINGS: dict[str, str] = {
    "celery.autoscale": "20,16",
    "uwsgi.integrations.processes": "16",
    "uwsgi.sealab.processes": "16",
    "fsr_workflow.workers": "8",
    "fsr_ai_celery.autoscale": "3,2",
    "php.max_children": "24",
    "php.start_servers": "8",
    "php.min_spare_servers": "6",
    "php.max_spare_servers": "12",
    "tomcat.xmx": "4096M",
    "tomcat.gc": "ParallelGC",
    "tomcat.ssl_max_threads": "150",
    "pg.max_connections": "300",
}
#: Resident memory per worker process, read on the 8 vCPU bench box at rest (ps RSS, shared pages counted
#: in each, so a ceiling): php-fpm 90 MB (12 workers), celery 202 MB (21), uwsgi 188 MB (43), integrations
#: wsgi 296 MB (17), workflow 143 MB (10), PostgreSQL client backend 35 MB (35).
WORKER_RSS_MB = {"php": 90, "celery": 202, "uwsgi": 188, "integrations": 296, "workflow": 143, "pg_backend": 35}

#: Stock pg shared_buffers scales with RAM: 7680MB on the 32 GB bench box (bench:e92 settings_start).
PG_SHARED_BUFFERS_MB_PER_GB = 240

#: Boxes the calculator recommends, smallest first: the four sizes on the page (Lab 4/12, Standard 8/32,
#: Medium 12/48, Large 16/64, from the 8.0.1 deployment guide), then custom boxes at the same 4 GB per vCPU.
#: Only these are offered, so a recommendation is always a named size or a clearly custom box.
BOX_LADDER = ((4, 12), (8, 32), (12, 48), (16, 64), (24, 96), (32, 128), (48, 192), (64, 256))
#: The measured range of the standard install: 8 to 32 vCPU, up to 80 analysts, alerts created through the
#: API at up to 3,600 an hour (bench:e92-*v-think-ui-*, e92-8v-ingest-3600, e92-12v-ingest-3600).
MEASURED_ALERTS_PER_HOUR_STANDARD = 3600
#: Per-load CPU model of the standard install (8 vCPU and up). Each load is measured on its own and the
#: loads are summed against the CPU target; the limit is the first resource to reach its target, so no
#: combination needs its own test. All at 8 vCPU, averages not peaks, net of idle (bench:e92-*):
#: - background: busy CPU in the 60 s before each playbook run with nothing running, 2.0% of 8 vCPU
#:   (playbook/e92-8v-mix-*.json idle windows) -> 0.16 vCPU;
#: - an active box: the 12-step triage playbook on its own at 600, 1,200 and 2,400 alerts an hour used 3.13,
#:   4.95 and 7.23 vCPU (playbook/e92-8v-mix-mix, e92-8v-mixalone-r1200, -r2400; the last at 92.5% busy,
#:   saturated). The line through the first two: 1.31 vCPU + 10.9 vCPU-s per alert and run. 20 and 40
#:   analysts alone used 2.84 and 4.40 vCPU (e92-8v-think-ui-20, e92-8v-combo-ui20, e92-8v-combo2-ui20-r0,
#:   e92-8v-think-ui-40): 1.26 + 0.079 per analyst. The two fixed parts agree: about 1.3 vCPU of work runs
#:   while the box serves anything, once, not per load. That fixed part made a run look like 19.2 vCPU-s
#:   at 600 an hour and 12.9 at 2,400, and like 6.6 to 12.2 next to analysts: it is not a per-run cost;
#: - alerts with no playbook: 1,200 and 3,600 an hour used 1.21 and 2.84 vCPU (e92-8v-ingest-1200,
#:   e92-8v-ingest-3600): 2.45 vCPU-s per alert at the margin;
#: - a run: 10.9 - 2.45 = 8.45 vCPU-s for the 12-step playbook, against 19.5 from the per-step figures
#:   below (measured at 1,200 an hour, fixed part included): those are scaled by 8.45 / 19.5;
#: - analysts past 40 add no CPU: the box serves about 1.1 to 1.2 pages a second at every size from 8 to
#:   32 vCPU and with 24, 48 or 64 php-fpm workers (300 to 356 pages in 5 minutes at 40 to 60 analysts),
#:   and 40 analysts pausing 15 to 45 s already ask for about that (40 / (30 s + 6 s) = 1.1). From 12 vCPU
#:   up that page throughput, not CPU, is the 40-analyst limit (box CPU peaked at 65 to 91%). At 8 vCPU the
#:   two coincide: on FortiSOAR 8.0.1 (fsr-bench e92 2026-12-16_0808, 8 load generators that stayed at or
#:   under 59% CPU, so the clients were not the limit) 40 analysts held the box at 99% peak and 74% mean CPU
#:   with 4.0% errors, and 60 at 89% mean with 18.9%.
#: Validation (predicted from the figures above, measured average busy %; no combination was fitted):
#: 20 analysts + 600/h 61% vs 62% (2.7% errors, passed; e92-8v-combo3-ui20-r600); 20 analysts + 1,200/h 84%
#: vs 74% and 87% (5.0%, 5.7% errors); 20 analysts + 2,400/h asked 129% vs 95% busy with 7.0% errors; the
#: playbook alone at 2,400/h 109% vs 92.5% busy (both saturated). Alerts with no playbook read 11 points high
#: (the fixed active work is smaller when only alerts arrive): conservative. See the tests.
#: At 20 analysts php-fpm had 2.6 busy workers on average (6.6 peak) and PostgreSQL 38 client backends, under
#: 1 active, about 2 new connections a second (e92-8v-combo3-ui20-r0, sampled from process state and titles):
#: neither is near a limit there.
VCPU_BASE_STANDARD = 0.16
VCPU_ACTIVE_STANDARD = 1.3
VCPU_PER_ANALYST_STANDARD = 0.079
VCPU_SECONDS_PER_ALERT_STANDARD = 2.45
STANDARD_RUN_CPU_SCALE = 0.433
#: The combined runs above, for the measured-range warning only (not a sizing rule).
COMBINED_MEASURED_ANALYSTS = 20
COMBINED_MEASURED_ALERTS_PER_HOUR = 1200
