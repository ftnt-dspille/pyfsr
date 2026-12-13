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

# --- UI latency at 6 vCPU, signed-in users (bench:thr1, bench:b15-rep, bench:exp-*) ---------------
#: Linear fit of the p50 page time against signed-in users, 10 to 25 users (bench:thr1). Residuals
#: are about +-300 ms. p95 is not fitted: it moved between runs by up to 3x at the same level.
UI_P50_BASE_MS = 1412
UI_P50_PER_USER_MS = 163.1
#: The 5% error-rate rule (bench:thr1, bench:b15-rep, bench:exp-php12). 15 users held, 20 failed.
UI_ERROR_LIMIT = 0.05
UI_SUPPORTED_USERS_6VCPU = 15  # bench:thr1 (15 users at 4.4% error), 20 users at 8.1% failed.
#: Measured at 15 users on the baseline (bench:b15-rep): p50, p95, error rate, failed sign-ins.
UI_15_BASELINE = {"p50_ms": 4049, "p95_ms": 13611, "error_rate": 0.0119, "failed_sign_ins": 1}

# --- Box resources (bench:thr1 guest samples) ---------------------------------------------------
#: Guest memory in use at the small profile with no extra users (bench:thr1, 10-user level).
USED_MB_AT_SMALL = 9600
#: Resident memory per extra celery worker and per integrations uwsgi process (bench:thr1 svc_mb).
CELERY_WORKER_MB = 250
INTEGRATIONS_PROC_MB = 240
#: Resident memory per signed-in UI user (model: the 10-to-25 user ramp moved used memory by
#: about 65 MB per user; bench:thr1).
USER_MB = 65
#: Background CPU of the small profile with no playbooks and no users (bench:thr1, 1-2 vCPU).
VCPU_BASE = 1.5
#: CPU per signed-in active UI user. pending: the vCPU 4 and 8 runs were not completed (the VM was
#: stopped during the attempt); they would replace this value.
#: Until then the 15-user peak (97 to 100% of 6 vCPU) bounds it at about 0.3.
VCPU_PER_USER = 0.3
#: CPU per busy playbook worker (model; the playbook probe ran on 6 vCPU without saturating).
VCPU_PER_BUSY_WORKER = 0.25
#: vCPU-seconds per AI investigation (model; pending a measured AI run).
VCPU_SECONDS_PER_AI_INVESTIGATION = 60.0
#: vCPU-seconds per connector poll that returns records (model).
VCPU_SECONDS_PER_POLL = 0.5
#: Celery pool head-room over the average busy workers (bench:thr1; 4 workers fell behind at 100
#: alerts/hour with about 30 s enrichment runs).
CELERY_HEADROOM = 3.0
MEMORY_HEADROOM = 1.2
#: Utilisation the calculator treats as the limit for CPU and RAM headroom (model).
CPU_TARGET_UTILISATION = 0.8
RAM_TARGET_UTILISATION = 0.85

# --- Playbook run time (docs:HA setup reference, measured on the 8.0.1 cluster) -----------------
#: Near-node cost per persisted step, seconds (docs: 20 set_variable steps took 4.5 to 4.9 s).
NEAR_SECONDS_PER_STEP = 0.23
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

# --- Disk (docs:OVA disk layout reference; the sizing guide) ----------------------------------
#: Root (OS, /var, logs) partition, GB (docs: 100 GiB OVA disk).
ROOT_GB = 100
#: Elasticsearch partition is about 1/6 of the PostgreSQL partition (docs: OVA layout ratio).
ES_TO_PGSQL_RATIO = 6
#: /opt (connector venvs and binaries), GB (docs: 29.8 GiB OVA; 150 GiB in the 4 TB scaling table).
OPT_GB_SMALL = 30
OPT_GB_LARGE = 150
#: Stored MB per alert (measured: a production SOC tenant's FortiSIEM alerts average about 25 KB as API
#: records, sampled over 23k alerts; x4 for indexes, history, audit and search copies). Raise it
#: with --mb-per-alert when alerts carry attachments.
MB_PER_ALERT = 0.1
#: Executed playbook log per run, KB (docs: sizing guide).
RUN_LOG_KB = 5
#: Audit log per week at 5040 alerts/day, GB (docs: sizing guide).
AUDIT_GB_PER_WEEK_AT_5040_ALERTS_DAY = 7.0
OS_AND_APPS_GB = 40
DISK_HEADROOM = 2.0
