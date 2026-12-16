# Appliance tuning and sizing

`pyfsr appliance tune` reads, sizes, applies and benchmarks the backend settings of a
FortiSOAR box over SSH: a `small` and a `full` profile, a sizing calculator that turns a
workload into a box and settings, a load and concurrent-user benchmark, and an HTML report.
Connection flags are the same as the rest of the {doc}`appliance-cli`.

## Commands

`pyfsr appliance tune` reads and sizes the services that set a box's load: celery,
uwsgi, php-fpm, tomcat, postgres, fsr-workflow and fsr-ai-celery. The `small` and
`full` profiles are data in `tune_profiles.py`, each value with its reason.

```bash
pyfsr appliance tune show                    # settings, service memory, risk flags (--json)
pyfsr appliance tune profile small           # dry run: the diff and the units it would restart
pyfsr appliance tune profile small --apply --diagnose-script ./fsr_diagnose.sh
pyfsr appliance tune profile full --apply    # back to stock 8.0.1
pyfsr appliance tune rollback --yes          # newest backup under /root/pyfsr-tune/
pyfsr appliance tune bench --no-load --label read-only   # API and UI checks, no writes
pyfsr appliance info --host fortisoar.example.com --ssh-jump bastion.example.com   # reach the box through a jump host (ssh -J)
pyfsr appliance tune report -o report.html fsr-tune-results
```

`--apply` backs up every file it edits under `/root/pyfsr-tune/<ts>/` first, then
restarts only the affected units and verifies. `--diagnose-script` uploads a local
copy of `fsr_diagnose.sh` for that run; without one, verification uses the built-in
checks. `--no-es` (small only) stops and masks Elasticsearch, which breaks global search
and the FortiAI knowledge base. `bench` creates tagged alerts, so it needs `--yes`
unless you pass `--no-load`. Its default rate is 100 alerts/hour, the small-profile
definition (a few playbooks per alert, no noticeable UI difference).
Its defaults are 100 alerts/hour (`--rate`) and a burst of 10 (`--burst`). The UI audit
uses Google Chrome when it is installed (`--browser-channel chrome`), otherwise Playwright's
bundled Chromium (`playwright install chromium`); pass `--browser-channel chromium` to force
the bundled one. The `tune` verbs are quiet: add `-v` to see each SSH command. The
php-fpm `pm.max_children` count is reported all time and as the hits since the apply, rollback
or bench started. An instance profile can also hold `diagnose_script`, a local copy of
`fsr_diagnose.sh` used by `diagnose`, `profile --apply` and `rollback` when no flag is given. The UI audit needs `pip install 'pyfsr[tune]'` and
`playwright install chromium`.

## The small profile

`profile small` sizes a box for **6 vCPU / 12 GB RAM**; the stock `full` profile
(`profile full`) is sized for **12 vCPU / 48 GB RAM**. Measured with `tune bench`
(definitions in the `tune bench` notes above):

| Load | Result (small profile) |
|---|---|
| 100 alerts/hour, a few playbooks per alert | supported |
| About 290 alerts/hour | backlog peak 14, drained within 60 s, 0 failed runs, 0 OOM, at least 2 GB available, API p50 about 450 ms |
| UI, warm (small vs full) | incidents and alerts about 2.4 s, alert open about 2.5 s, reload about 6.5 s (same level as full) |
| UI, cold login | 6.3 s small vs 4.8 s full |
| 6 concurrent playbooks | 16.4 s small vs 16.0 s full |

Concurrent UI users (`bench --ui-users`, browsers on two client hosts next to the box): 15 OK, 20 fails
on 6 vCPU. Run `thr1`: 15 users at 4.4% errors (p50 3.6 s, p95 11.6 s), 20 users at 8.1% errors and 4
failed sign-ins. Repeat run `b15-rep`: 15 users at 1.2% errors (p50 4.0 s, p95 13.6 s). The box CPU peaked at
92 to 100% from 15 users up.

Not covered yet:

- Elasticsearch off (`--no-es`) disables global search and the FortiAI org-context
  knowledge base;
- FortiAI investigations were not part of the pass criteria.

Settings changed by `profile small`, and why (the reasons are in `tune_profiles.py`):

| Setting | Stock (full) | Small | Reason |
|---|---|---|---|
| celeryd pool `--autoscale` | 18,14 | 10,4 | 4,2 fell behind at about 10 alerts/min; enrichment is I/O-bound |
| fsr-workflow gunicorn `workers` | 8 | 2 | workers reduced to match the load |
| fsr-ai-celery `--autoscale` | 3,2 | 2,1 | fewer AI workers; slower AI investigations |
| uwsgi integrations `processes` | 14 | 10 | 4 made every connector call queue at medium volume |
| uwsgi sealab `processes` | 14 | 4 | reduced to match the load |
| php-fpm `pm.max_children` | 20 | 12 | 6 ran out under alert load; idle children are reaped |
| php-fpm `pm.start_servers` | 6 | 2 | smaller pool |
| php-fpm `pm.min_spare_servers` | 4 | 1 | reduced with the smaller pool |
| php-fpm `pm.max_spare_servers` | 8 | 3 | reduced with the smaller pool |
| tomcat `-Xmx` | 4096M | 1024M | reduced heap |
| tomcat `-XX:+Use…GC` | ParallelGC | SerialGC | SerialGC replaces ParallelGC for the smaller heap |
| tomcat SSL `maxThreads` | 150 | 50 | the Executor block is commented out, so this is the live limit |
| postgres `shared_buffers` | 1GB | 1024MB (unchanged) | every bench ran at the installer value, which lives in `postgresql.auto.conf` |
| postgres `max_connections` | 200 | 200 (unchanged) | same; 30 client sockets seen |

## Concurrent UI users

`bench --ui-users 10,25,50,100` ramps signed-in users. It creates `bench-NNN` accounts with
the SOC Analyst role on the first team, so it needs `--yes` and deletes the accounts again on
every exit, Ctrl-C included (the teardown reads each account back). Each level runs independent
browser contexts for `--ui-hold-minutes` (default 5): each session signs in, then loops over
incidents, alerts, an alert, and indicators with a short random pause between pages. Contexts
share browser processes, `--ui-browsers-per-process` per process (default 10). The results carry
per-page p50/p95/max, errors and timeouts, failed sign-ins, the sessions still signed in at the
end, the box's CPU, memory, php-fpm and max_children hits, and the client's CPU.

The ramp stops early when a level's p95 exceeds twice the first level's p95, or when more than
5% of requests or sign-ins fail or time out. The last level that held is the supported count.
"Signed in" is counted twice: in the browser at the end of each hold, and on the box from
`csadm user show-logged-in-users` (Concurrent list, capped at 30 names per read) during the hold.
Teardown deletes each People record, then removes the `bench-` auth logins with Fortinet's
`userDelete` script over SSH, and reads back the count. Leftover `bench-` logins from an
interrupted run are removed before the next run starts.

## Sizing a box for a workload

`tune size` turns a workload into a box size and a value for every setting `tune profile` manages:

```bash
pyfsr appliance tune size --alerts-per-hour 100 --playbooks-per-alert 4 --users 10
pyfsr appliance tune size --alerts-per-hour 300 --users 25 --elasticsearch --json
pyfsr appliance tune size --users 10 --instance lab --apply   # back up, set, restart, verify
```

| Input | Default | Meaning |
|---|---|---|
| `--alerts-per-hour` | 100 | sustained alert rate |
| `--playbooks-per-alert` | 4 | playbook runs each alert starts |
| `--users` | 5 | concurrent signed-in UI users |
| `--playbook-seconds` | 30 | average playbook run time |
| `--alert-days`, `--log-days`, `--audit-days` | 90, 15, 90 | retention of alerts, executed playbook logs and audit logs |
| `--mb-per-alert` | 0.1 | stored size per alert, attachments included (measured) |
| `--elasticsearch` | off | keep Elasticsearch (global search) on |

The output has four parts:

- **Box:** vCPU, RAM and disk. Disk is floored at the FortiSOAR 8.0.1 deployment guide's partition table total (1,298 GB; the guide text says 500 GB minimum / 1 TB recommended), with the guide's minimum and recommended vCPU/RAM lines alongside.
- **Settings:** values that `--apply` sets on the box.
- **Documented settings:** values that `tune profile` does not manage yet, to set by hand. These are `THREAD_POOL_WORKER`, playbook priority, log retention, pg_squeeze, autovacuum, the slow-query log and the playbook log level.
- **Warnings:** shown when the workload is outside what was measured, or the RAM is below the sizing guide.

Each value is labelled with its basis:

- `measured`: taken from the small-profile bench runs;
- `extrapolated`: a straight-line extension past the measured range;
- `fortinet`: from the FortiSOAR sizing guide or administration guides.

Outside the measured range (about 100 alerts/hour with 4 playbooks each, and 15 users on 6 vCPU: 15 OK, 20 fails, runs `thr1` and `b15-rep`), treat the result as a starting point and confirm it with `tune bench`.

## Sizing presets and calculator

`tune size --preset lab|standard|recommended|large-ha` prints a recommended size. `tune size --advanced`
models a detailed workload. Every figure carries its basis: **measured** (a bench run, run labels
below), **docs** (a FortiSOAR document), or **model** (an assumption of the calculator). Coefficients
and their sources are in `tune_size_data.py`.

### Presets

| Preset | Users | Load | vCPU / RAM | Disk (fixed / ES / pgsql, model output) |
|---|---|---|---|---|
| lab | 3 | 100 alerts/h, search off | 4 / 12 GB (measured) | 269 GB (148 / off / 121): below the guide table, sized from measured use and 90-day retention |
| standard | 5 | 100 alerts/h, ES on | 8 / 32 GB (guide minimum) | 1,298 GB (148 / 150 / 1,000): the guide partition table itself |
| recommended | 10 | 200 alerts/h, ES on | 12 / 48 GB (guide recommendation) | 1,298 GB (148 / 242 / 908): the workload raises the ES row, pgsql takes the rest of the table total |
| large-ha | 20 | 1,000 alerts/h, ES on, 2 active-active nodes, 40 ms RTT | 16 / 64 GB each | 3,268 GB (148 / 1,560 / 1,560): the table grown by 24,000 alerts/day at 180-day retention |

The disk comes from the FortiSOAR 8.0.1 deployment guide's partition table (Planning,
"Recommended Resource Requirements"): the system partitions (`/`, `/boot`, `/tmp`, `/opt`, `/var`,
rabbitmq, `/var/log`, audit, coredump, `/home`) are 148 GB, the Elasticsearch row 150 GB, the pgsql
row 1,000 GB, so a standard install needs the table's total, 1,298 GB. The guide's text says 500 GB
minimum and 1 TB recommended; its text and table disagree, and pyfsr follows the table (decision
2026-12-15). Only two rows shrink on a lab or small install: pgsql, which the model sizes from your
actual retention (lab disk mode: measured use plus growth, 80 GB floor), and Elasticsearch, which is
zero when search is off; the system partitions keep the installer's layout. The pgsql size is a
model output, driven by 0.08 MB per alert stored (a production SOC tenant's alerts average about
25 KB as records, plus indexes, history and search copies); raise `--mb-per-alert` when alerts carry
attachments.

### What drives each resource

- **Disk:** retention. Alerts, incidents, executed playbook logs and audit rows all grow every day
  until the retention window is full. Growth per month is the daily rate x 30 (model); the steady
  state is the rate x retention days. Halving retention halves the steady state. The playbook log
  per run (about 5 KB, docs) matters only at high run counts.
- **CPU:** users and playbooks. A playbook run costs about 0.23 s per step on a near node (docs)
  and holds a celery worker; busy workers come from runs per second x run seconds (Little's law).
  Each active UI user adds CPU (about 0.3 vCPU, bounded by the 15-user bench peak; pending a
  vCPU run).
- **RAM:** workers and Elasticsearch. The small profile uses about 9.6 GB (measured, 6 vCPU, ES
  off). Each celery worker adds about 250 MB, each integrations process about 240 MB, each UI user
  about 65 MB (model), and ES about 5 GB when on.
- **HA:** the round-trip time between nodes. A far node runs every persisted step as a set of
  database round trips over the link, so run time grows linearly with RTT (see the HA section).

### Advanced mode

```bash
pyfsr appliance tune size --advanced --users 10 --alerts-per-hour 300 --steps 20 \
    --ai-per-day 200 --ha ha3 --rtt-ms 30 --vcpu 8 --ram-gb 16
```

Inputs: alerts per hour (`--alerts-per-hour`), incidents per day, playbook runs per day
(default 4 per alert), steps per playbook, concurrent users, AI investigations per day, connectors
and their poll rate, retention (`--alert-days`, `--log-days`, `--audit-days`), MB per alert,
Elasticsearch, HA mode, RTT, and the vCPU and RAM of the box being sized.

Outputs: CPU demand, RAM, disk by partition, growth per month, p50 and p95 for a UI page and for a
playbook run, headroom for each limit, the settings to apply, and the binding constraint (the
limit with the highest utilisation). The binding constraint is one of CPU, RAM, UI users, or
run latency against its SLA.

Worked examples (model output, with the basis of each figure):

- **3-user lab** (`--preset lab`, 4 vCPU, 12 GB, search off): CPU 3.1 of 4 vCPU (77%, measured),
  RAM 8.0 of 12 GB (67%, measured), p50 UI 2.8 s (model: below the fitted 10 to 20 users range),
  p50 run 0.7 s (measured, 0.14 s per step). **Binding: CPU** (97% of its target). Disk 269 GB
  (model: the 148 GB of system partitions plus 121 GB of pgsql from 90-day retention; a lab stays
  below the guide partition table).
- **20-user HA pair at 40 ms** (`--preset large-ha`, 16 vCPU, 64 GB, Elasticsearch on): CPU 13.2 of
  16 vCPU (82%, measured), RAM 14.2 of 64 GB (22%), p50 run 1.7 s near and **28.1 s far** (measured
  round trips at 40 ms), p50 UI 5.3 s (measured standard install). **Binding: CPU** (103% of its
  target: the box is saturated, add nodes). Disk 3,268 GB (148 / 1,560 / 1,560, the guide partition
  table grown by the retention).
- **Advanced case** (`--users 10 --alerts-per-hour 300 --steps 20 --ai-per-day 200 --ha ha3 --rtt-ms 30`,
  8 vCPU, 16 GB): one far node in three gets 20 steps x 55 round trips x 30 ms, about 33 s extra per run,
  so the p95 run is 35.8 s far (model over the measured sweep). CPU 7.2 of 8 vCPU (89%).
  **Binding: CPU** (112% of its target). Disk 1,298 GB, the guide partition table total (its text
  says 500 GB minimum / 1 TB recommended).

### Measured limits (6 vCPU, 2 client hosts, 3-minute hold)

Concurrent signed-in users. The 5% error-rate rule decides the limit; p95 is noisy.

| Level | Runs | Error rate | Failed sign-ins | p50 | p95 |
|---|---|---|---|---|---|
| 10 | thr1 | 3.8% | 0 | 3.3 s | 17.1 s |
| 15 | thr1, b15-rep, exp-php45, exp-php12, exp-sealab10, exp-celery4, rerun-pg256 | 4.4%, 1.2%, 2.3%, 1.7%, 1.7%, 1.9%, 2.2% | 0 to 1 | 3.6 to 5.7 s | 11.6 to 17.2 s |
| 20 | thr1 (fail), rerun-b20 (pass) | 8.1%, 4.2% | 4, 0 | 4.5 to 5.6 s | 14.4 to 33.5 s |
| 25 | thr1 | 4.3% | 2 | 5.7 s | 39.4 s |

**15 users is the limit on 6 vCPU.** 20 users is borderline: one run failed the 5% rule at 8.1% and
the repeat passed at 4.2%. The 25-user level breaks the p95 rule (twice the first level's p95).

### Tunables, one at a time (15 users, 3-minute hold)

Control: `b15-rep` (p50 4.0 s, p95 13.6 s, 1.2% errors, 1 failed sign-in, CPU peak 99%). Each change
was restored to baseline after its run. Run-to-run noise is large (the p50 at baseline ranged 3.3
to 4.0 s across runs), so only the large differences are meaningful.

| Tunable | Baseline | Change | p50 | p95 | Errors | Effect |
|---|---|---|---|---|---|---|
| php-fpm `max_children` | 29 | 12 | 4.6 s | 17.2 s | 1.7% (1 max-children hit) | slower, within noise |
| php-fpm `max_children` | 29 | 45 | 4.0 s | 12.3 s | 2.3% | no change: the pool was not the limit |
| uwsgi `sealab` processes | 5 | 10 | 5.2 s | 16.1 s | 1.7% | no change: the UI path does not use connectors |
| celery autoscale | 10,4 | 4,2 | 3.8 s | 12.7 s | 1.9% | no change at UI load; matters for playbook runs |
| postgres `shared_buffers` (via postgresql.auto.conf) | 1024MB | 256MB | 5.7 s | 15.6 s | 2.2%, 1 failed sign-in | slower p50 (about 40%), CPU peak fell to 59%: the database becomes the path |
| vCPU | 6 | 4 and 8 | not measured | not measured | not measured | not completed in this run (the VM was stopped during the attempt) |

Notes: `pg shared_buffers` is set in `postgresql.auto.conf`, which overrides `postgresql.conf`;
the 256MB value was confirmed there and by the postgresql-16 restart. The uwsgi and celery changes
affect playbook runs, not UI pages, so the UI ramp cannot show their benefit.

### HA: round trips and latency

The HA setup reference (docs) measured: about 300 ms RTT made the connectors list take about 35 s
against about 3 s near the primary (over a hundred sequential queries); `select 1` took 103 ms at
about 103 ms RTT against 0.76 ms near the primary; a 20-step set_variable run took about 7.3 s per
step on a far node at about 300 ms RTT (about 24 round trips per persisted step).

Bench sweep, 10-step find_record playbook, 3 runs per RTT, the box's loopback shaped on TCP 5432
only (one-way delay = RTT/2, so RTT is the label):

| RTT | Median run | Runs |
|---|---|---|
| 0 ms | 2.63 s | 2.63, 2.65, 2.60 |
| 30 ms | 18.65 s | 18.86, 18.65, 18.56 |
| 60 ms | 35.73 s | 35.86, 35.73, 33.24 |

Linear fit: run time = 2.45 s + 0.552 s per RTT-ms, so **about 552 sequential round trips per run,
55 per find_record step** (measured). The docs figure for set_variable is about 24 per step; the
two figures are not the same step type and are not compared further. Three points cannot resolve a knee: **the corpus has no
25 to 30 ms threshold**, and the sweep is linear across 0 to 60 ms, so the model is linear
(extra time = round trips x RTT). Replication is asynchronous and every node's `pg_host` is the
primary, so each query on a far node pays the link.

## Checking a box

```bash
pyfsr appliance tune show
pyfsr appliance tune bench --rate 100 --minutes 60 --ui-audit 3
```

`bench` creates tagged alerts (it needs `--yes` unless you pass `--no-load`). It reports
these figures, and the box passes when they meet the criteria:

- every alert is processed (none left unprocessed);
- the playbook backlog drains back to its starting level;
- no php-fpm `max_children` hits during the run (the report shows the hits since the bench started);
- the UI page medians are in the range above.

`bench` does not print a pass/fail verdict; compare the figures against these criteria.

## Every tunable, and who sets it

What a FortiSOAR 8.0 box exposes, and whether `tune` manages it. "Fortinet" means the setting is
in the FortiSOAR administration, playbook or best-practice guides; the default is the 8.0.1
installer value.

### Managed by `tune profile` and `tune size --apply`

| Setting | File | Stock |
|---|---|---|
| celery pool `--autoscale` | `/etc/celery/celeryd.conf` | 18,14 |
| fsr-workflow `workers` | `/etc/fsr-workflow/fsr-workflow.conf.py` | 8 |
| fsr-ai-celery `--autoscale` | `/opt/fsr-ai/fsr-ai-celery.conf` | 3,2 |
| uwsgi integrations and sealab `processes` | `/etc/uwsgi.d/*_wsgi.ini` | 14, 14 |
| php-fpm `pm.*` pool | `/etc/php-fpm.d/cyops-api.conf` | 20 / 6 / 4 / 8 |
| tomcat heap and collector | `setenv.sh`, `cyops-tomcat.service` | 4096M, ParallelGC |
| tomcat SSL `maxThreads` | `/opt/cyops-tomcat/conf/server.xml` | 150 |
| postgres `shared_buffers`, `max_connections` | `postgresql.auto.conf`, else `postgresql.conf` | 1024MB, 200 |

PostgreSQL reads `postgresql.auto.conf` (written by `ALTER SYSTEM`, which the installer uses)
after `postgresql.conf`. A value set in both files is live from `auto.conf`, so `tune` edits that
file when it holds the key.

### Documented by Fortinet, set by hand (`tune size` prints a value)

| Setting | Where | Default | Note |
|---|---|---|---|
| `THREAD_POOL_WORKER` | `/opt/cyops-workflow/sealab/sealab/config.ini` | 8 | lower on boxes with fewer cores; fix for "too many connections" in parallel loops |
| `ENABLE_PRIORITY` | same | true | playbook priority queuing; turn off when queuing slows the box |
| `PARALLEL_PATH`, `SYNC_DELAY_LIMIT` | same | true, 60 s | parallel branches; loop delay before async |
| `CELERYD_TASK_SOFT_TIME_LIMIT` / `CELERYD_TASK_TIME_LIMIT` | same | 1800 / 2400 s | playbook timeouts |
| `LOG_PURGE_CHUNK_SIZE`, `WF_MAX_WAITING_DAYS` | same | 1000, 7 | purge batch; awaiting playbooks ended after |
| `USE_PG_SQUEEZE`, `USE_PG_REPACK`, `SQUEEZE_*` | same | true on fresh installs | space reclaim after purges; off on upgraded boxes |
| Executed playbook and audit log retention | Settings > System Configuration > Purge Logs | 15 days; audit not purged | the main driver of disk growth |
| Playbook log level | playbook designer | INFO | DEBUG fills storage quickly |
| `WORKFLOW_LOG_LEVEL`, `connector_logger_level`, `CELERYD_LOG_LEVEL`, monolog level | config.ini, celeryd.conf, `monolog.yaml` | INFO | diagnosis only |
| postgres `work_mem`, `maintenance_work_mem`, autovacuum (14 settings) | `postgresql.conf` / `auto.conf` | 8MB, 512MB, Fortinet's autovacuum set | best-practice guide values |
| postgres slow-query log `log_min_duration_statement` | same | off | 300 ms suggested for diagnosis |
| Elasticsearch heap `-Xms/-Xmx` | `/etc/elasticsearch/jvm.options` | 4g | a third of a 12 GB box if ES is on |
| `max_indexing_limit`, `minimum_should_match`, `max_query_terms` | `/opt/cyops/configs/cyops-search/config.yml` | 50000, 10%, 25 | reindex and similarity |
| `max_relation_count`, `response_max_relation_count` | `/opt/cyops-api/config/parameters_prod.yaml` | 100 | related records per response |
| Audit log forwarding detail | Settings > Log Forwarding | - | Detailed needs a bigger tomcat heap |

### On the box, not documented, not managed

Found on an 8.0.1 box, so a change here is untested:

| Setting | Where | Value |
|---|---|---|
| php `memory_limit` | `cyops-api.conf` / `php.ini` | 1024M per child / 2048M |
| php `pm.max_requests`, opcache memory | `cyops-api.conf`, `10-opcache.ini` | 1000, 256 MB |
| uwsgi archival and postman `processes` | `/etc/uwsgi.d/` | 2, 2 |
| uwsgi integrations `harakiri`, `max-requests` | `integrations_wsgi.ini` | 900 s, 5000 |
| postgres `effective_cache_size`, `max_wal_size`, `huge_pages` | `postgresql.auto.conf` | 4GB, 4GB, try |
| nginx `worker_processes`, `worker_connections` | `/etc/nginx/nginx.conf` | auto, 1024 |
| RabbitMQ memory high watermark, `disk_free_limit` | `/etc/rabbitmq/rabbitmq.conf` | 0.4, 512MB |
| Kernel: swap, `vm.swappiness`, transparent huge pages | sysctl | no swap, 10, always |
| systemd `MemoryMax` per service | unit files | none (unlimited) |

No swap and no per-service memory limit mean one runaway service can push the box into the
OOM killer; `tune show` flags low swap.
