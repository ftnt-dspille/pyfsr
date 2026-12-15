"""``pyfsr appliance tune bench`` -- load, API and playbook checks, and the UI audit.

One run:

1. settings and service state at the start (``tune.read_state``);
2. API checks: 20 GETs per endpoint, p50 and p95;
3. load (unless ``--no-load``): a burst, then a sustained rate of alerts that carry a
   run tag. Their names and indicators are real public values, so the box's own on-create
   playbooks run. A sampler reads the guest over SSH every 30 s.
4. drain: wait until the playbook backlog is back to its start level;
5. proof: count the alerts' own ``state`` ("Indicator Extracted"), never run history, which
   the box prunes;
6. playbook probe: a CPU loop plus a query, 3 runs in sequence and 6 at once;
7. cleanup: hard-delete only the alerts this run created, then the indicators created after
   the run started with the pool's values, then the probe collection;
8. UI audit (``--ui-audit N``, needs ``pyfsr[tune]``);
9. settings and service state at the end, then one results JSON.

Writes are explicit: the CLI requires ``--yes`` unless ``--no-load``.
"""

from __future__ import annotations

import datetime as _dt
import json
import pathlib
import random
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from concurrent import futures
from typing import Any

from . import tune as tune_state
from . import tune_ramp, tune_ui
from .transport import Transport
from .tune_profiles import SERVICES

API_CHECKS: dict[str, str] = {
    "alerts_list": "/api/3/alerts?$limit=30&$orderby=-createDate",
    "indicators_list": "/api/3/indicators?$limit=30",
    "incidents_list": "/api/3/incidents?$limit=30",
    "playbooks_list": "/api/3/workflows?$limit=30",
    "picklists": "/api/3/picklist_names?$limit=30",
    "alerts_count": "/api/3/alerts?$limit=1&$export=false",
}
RUNS_PATH = "/api/wf/api/workflows/?format=json"
PROCESSED_STATE = "Indicator Extracted"
#: Public indicators only. Unknown values make FortiGuard hang about 60 s, which skews the test.
POOL_IPS = [
    "8.8.8.8",
    "8.8.4.4",
    "1.1.1.1",
    "1.0.0.1",
    "9.9.9.9",
    "208.67.222.222",
    "4.2.2.2",
    "185.220.101.1",
    "185.220.101.33",
    "185.220.100.240",
    "45.33.32.156",
    "93.184.215.14",
]
POOL_DOMAINS = [
    "google.com",
    "microsoft.com",
    "github.com",
    "cloudflare.com",
    "wikipedia.org",
    "amazon.com",
    "dropbox.com",
    "pastebin.com",
    "ngrok.io",
    "duckdns.org",
    "anydesk.com",
    "mega.nz",
]
POOL_VALUES = frozenset(POOL_IPS) | frozenset(POOL_DOMAINS)
PROBE_YAML = """\
collection: {collection}
description: Tune bench probe (deleted at the end of the run)
visible: true
playbooks:
  - name: {name}
    description: CPU loop then a query
    steps:
      - name: Start
        type: start
        requires_record: false
        next: Compute
      - name: Compute
        type: code_snippet
        code: |
          total = 0
          i = 0
          while i < 30000000:
              total += i % 7
              i += 1
          print({{"total": total}})
        next: Query Alerts
      - name: Query Alerts
        type: find_record
        module: alerts
        filters:
          - field: name
            operator: like
            value: "%{tag}%"
        limit: 5
        next: Done
      - name: Done
        type: end
"""


# --- pure helpers (unit-tested) -----------------------------------------------------------
def pct(xs: list[float], p: float) -> float | None:
    xs = sorted(x for x in xs if x is not None)
    return round(xs[min(len(xs) - 1, int(len(xs) * p))], 1) if xs else None


def to_epoch(value: Any) -> float | None:
    """A FortiSOAR timestamp (ISO string or epoch number) as epoch seconds."""
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value:
        text = value.replace("Z", "+00:00")
        try:
            dt = _dt.datetime.fromisoformat(text)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_dt.timezone.utc)
        return dt.timestamp()
    return None


def state_counts(states: list[Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for s in states:
        counts[s] = counts.get(s, 0) + 1
    return counts


def is_own_indicator(row: dict[str, Any], start_epoch: float) -> bool:
    """Created after the run started, and its value is one of the pool's public values."""
    created = to_epoch(row.get("createDate"))
    return created is not None and created >= start_epoch and str(row.get("value", "")) in POOL_VALUES


def alert_body(tag: str, i: str, rng: random.Random) -> dict[str, Any]:
    ip = rng.choice(POOL_IPS)
    dom = rng.choice(POOL_DOMAINS)
    return {
        "name": f"{tag}-{i} outbound to {dom}",
        "sourceIp": "192.0.2.10",
        "destinationIp": ip,
        "description": f"Beacon from host to {ip} and https://{dom}/download (tune bench)",
    }


def backlog_drained(backlog: list[tuple[float, int]], base: int, load_end: float) -> bool:
    """True once a sample taken at least 30 s after the load ended is back within 2 of the start."""
    return bool(backlog) and backlog[-1][0] > load_end + 30 and backlog[-1][1] <= base + 2


PHP_LOG = "/var/log/php-fpm/error.log"
PHP_HIT = "server reached pm.max_children"


def parse_sample(out: str) -> dict[str, Any]:
    """Parse the guest sample script's ``key value...`` lines into one sample."""
    sample: dict[str, Any] = {"svc_mb": {}}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        key, nums = parts[0], parts[1:]
        if key == "used" and len(nums) >= 3 and nums[0].isdigit() and nums[2].isdigit():
            sample["used_mb"], sample["avail_mb"] = int(nums[0]), int(nums[2])
        elif key == "cpu" and len(nums) >= 2:
            sample["cpu_busy"], sample["iowait"] = _num(nums[0]), _num(nums[1])
        elif key == "load":
            sample["load1"] = _num(nums[0])
        elif key in ("queued", "oom", "failed", "php_hits") and nums[0].isdigit():
            sample[{"failed": "failed_units", "php_hits": "php_hits_total"}.get(key, key)] = int(nums[0])
        elif key == "procs" and len(nums) >= 6:  # procs php N celery N integ N
            sample["php_procs"], sample["celery_procs"], sample["integ_procs"] = (
                _int(nums[1]),
                _int(nums[3]),
                _int(nums[5]),
            )
        elif key == "phpbusy" and nums[0].isdigit():
            sample["php_busy"] = int(nums[0]) / 100
        elif key == "pg" and len(nums) >= 3 and all(n.isdigit() for n in nums[:3]):
            sample["pg_backends"], sample["pg_active"], sample["pg_new_per_s"] = (int(n) / 100 for n in nums[:3])
        elif key == "svc" and len(nums) >= 2 and nums[1].isdigit():
            sample["svc_mb"][nums[0]] = int(nums[1])
    return sample


def _num(text: str) -> float | None:
    try:
        return float(text)
    except ValueError:
        return None


def _int(text: str) -> int | None:
    return int(text) if text.isdigit() else None


_SAMPLE_SCRIPT = "\n".join(
    [
        'free -m | awk \'/Mem:/{print "used", $3, "avail", $7}\'',
        "echo \"load $(cut -d' ' -f1 /proc/loadavg)\"",
        "vmstat 1 2 | tail -1 | awk '{print \"cpu\", 100-$15, $16}'",
        "echo \"queued $(rabbitmqctl -q list_queues messages 2>/dev/null | awk '{s+=$1} END{print s+0}')\"",
        "echo \"oom $(journalctl -k --since '-2min' 2>/dev/null | grep -ci 'out of memory')\"",
        'echo "failed $(systemctl --failed --no-legend | wc -l)"',
        f"echo \"php_hits $(grep -c '{PHP_HIT}' {PHP_LOG} 2>/dev/null || echo 0)\"",
        "echo \"procs php $(pgrep -c php-fpm) celery $(pgrep -fc 'celery.* worker') "
        'integ $(pgrep -fc integrations_wsgi)"',
        # Over 20 reads in 2 s (each figure x100): php-fpm workers running or in uninterruptible wait;
        # PostgreSQL client backends from their process titles (no database login): all, not idle, and
        # started within the last second (new connections).
        "b=0; p=0; a=0; n=0; for i in $(seq 20); do "
        "b=$((b + $(ps -C php-fpm -o stat= | grep -c '^[RD]'))); "
        'set -- $(ps -C postgres -o etimes=,args= | awk \'/postgres: .*\\(/{t++; if ($NF!="idle" && '
        '$(NF-1)" "$NF!="in transaction") a++; if ($1<1) n++} END{print t+0, a+0, n+0}\'); '
        "p=$((p + $1)); a=$((a + $2)); n=$((n + $3)); sleep 0.1; done; "
        'echo "phpbusy $((b * 5))"; echo "pg $((p * 5)) $((a * 5)) $((n * 5))"',
        *(
            f'echo "svc {s} $(systemctl show -p MemoryCurrent --value {s}.service 2>/dev/null | '
            f"awk '{{print int($1/1048576)}}')\""
            for s in SERVICES
        ),
    ]
)


def _php_window(start: dict[str, Any], end: dict[str, Any]) -> dict[str, Any]:
    """php-fpm ``pm.max_children`` hits: the all-time total at each end, and what happened in between.

    The log is never rotated by the tool, so a total read on its own reads as a current problem. The
    delta says whether the run itself hit the limit.
    """
    before = start.get("php_max_children_hits")
    after = end.get("php_max_children_hits")
    since = after - before if isinstance(before, int) and isinstance(after, int) else None
    return {"start_total": before, "end_total": after, "since_start": since}


# --- run ----------------------------------------------------------------------------------
class _Load:
    """Background state for one load run: created alerts, latencies, backlog and samples."""

    def __init__(self, client: Any, tag: str, rng: random.Random) -> None:
        self.client = client
        self.tag = tag
        self.rng = rng
        self.created: list[tuple[str, float]] = []
        self.api_ms: list[float] = []
        self.backlog: list[tuple[float, int]] = []
        self.samples: list[dict[str, Any]] = []
        self.errors: list[str] = []
        self.lock = threading.Lock()
        self.stop = threading.Event()

    def make_alert(self, i: str) -> None:
        try:
            rec = self.client.post("/api/3/alerts", alert_body(self.tag, i, self.rng))
            with self.lock:
                self.created.append((rec["@id"], time.time()))
        except Exception as e:  # noqa: BLE001
            with self.lock:
                self.errors.append(f"create: {str(e)[:150]}")

    def watch_backlog(self) -> None:
        while not self.stop.is_set():
            try:
                rows = self.client.get(f"{RUNS_PATH}&limit=300&ordering=-modified").get("hydra:member", [])
                n = sum(
                    1
                    for x in rows
                    if x.get("status") in ("active", "incipient", "awaiting", "paused", "queued", "running")
                )
                self.backlog.append((time.time(), n))
            except Exception as e:  # noqa: BLE001
                self.errors.append(f"backlog: {str(e)[:120]}")
            self.stop.wait(30)

    def read_api(self) -> None:
        while not self.stop.is_set():
            for path in ("/api/3/alerts?$limit=30&$orderby=-createDate", "/api/3/indicators?$limit=30"):
                t = time.time()
                try:
                    self.client.get(path)
                    self.api_ms.append((time.time() - t) * 1000)
                except Exception as e:  # noqa: BLE001
                    self.errors.append(f"read: {str(e)[:120]}")
            self.stop.wait(2)

    def sample(self, transport: Transport) -> None:
        while not self.stop.is_set():
            try:
                out = transport.run(["bash", "-s"], input_text=_SAMPLE_SCRIPT, sudo=True, timeout=60).stdout
                self.samples.append({"t": round(time.time()), **parse_sample(out)})
            except Exception as e:  # noqa: BLE001
                self.errors.append(f"sample: {str(e)[:120]}")
            self.stop.wait(30)


def _summary(client: Any, since_epoch: float) -> dict[str, Any]:
    since = _dt.datetime.fromtimestamp(since_epoch, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    rows, off = [], 0
    while True:
        page = client.get(f"{RUNS_PATH}&limit=200&offset={off}&ordering=-created").get("hydra:member", [])
        rows += [x for x in page if x.get("created", "") >= since]
        off += len(page)
        if len(page) < 200 or (page and page[-1].get("created", "") < since):
            break
    by: dict[str, dict[str, Any]] = {}
    for x in rows:
        k = by.setdefault(x["name"], {"n": 0, "status": {}, "secs": []})
        k["n"] += 1
        k["status"][x["status"]] = k["status"].get(x["status"], 0) + 1
        c, m = to_epoch(x.get("created")), to_epoch(x.get("modified"))
        if c is not None and m is not None:
            k["secs"].append(m - c)
    return {
        n: {"n": v["n"], "status": v["status"], "p50_s": pct(v["secs"], 0.5), "p95_s": pct(v["secs"], 0.95)}
        for n, v in by.items()
    }


def _api_checks(client: Any) -> dict[str, dict[str, Any]]:
    out = {}
    for name, path in API_CHECKS.items():
        ms = []
        for _ in range(20):
            t = time.time()
            client.get(path)
            ms.append((time.time() - t) * 1000)
        out[name] = {"p50": pct(ms, 0.5), "p95": pct(ms, 0.95)}
    return out


def _probe(client: Any, tag: str) -> dict[str, Any]:
    """3 runs in sequence, then 6 at once, of a probe playbook in a tagged collection."""
    result: dict[str, Any] = {}
    name = f"{tag}-pb"
    with tempfile.TemporaryDirectory(prefix="pyfsr-tune-") as tmp:
        path = pathlib.Path(tmp) / "probe.yaml"
        path.write_text(PROBE_YAML.format(collection=tag, name=name, tag=tag), encoding="utf-8")
        cols = []
        try:
            cols = client.workflow_collections.import_from_yaml(path)
            time.sleep(5)

            def one(_: int) -> tuple[float, Any]:
                t = time.time()
                r = client.playbooks.trigger(name, follow=True, timeout=900, interval=1)
                return round(time.time() - t, 1), getattr(r, "status", None)

            result["sequential"] = [one(i) for i in range(3)]
            t = time.time()
            with futures.ThreadPoolExecutor(6) as ex:
                result["concurrent6"] = list(ex.map(one, range(6)))
            result["concurrent6_wall_s"] = round(time.time() - t, 1)
        except Exception as e:  # noqa: BLE001
            result["error"] = str(e)[:300]
        finally:
            for c in cols:
                try:
                    client.workflow_collections.delete(getattr(c, "uuid", None) or c["uuid"])
                except Exception as e:  # noqa: BLE001
                    result.setdefault("cleanup_errors", []).append(str(e)[:120])
    return result


def _load(
    client: Any,
    transport: Transport,
    *,
    label: str,
    rate_per_hour: int,
    minutes: float,
    burst: int,
    sleep: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    sleep = sleep or time.sleep
    tag = f"tune-{label}-{uuid.uuid4().hex[:5]}"
    load = _Load(client, tag, random.Random())
    threads = [
        threading.Thread(target=f, daemon=True)
        for f in (load.watch_backlog, load.read_api, lambda: load.sample(transport))
    ]
    for th in threads:
        th.start()
    t0 = time.time()
    interval = 3600.0 / max(rate_per_hour, 1)
    try:
        with futures.ThreadPoolExecutor(4) as ex:  # burst: about 1 alert/s
            for i in range(burst):
                ex.submit(load.make_alert, f"b{i}")
                sleep(1)
        burst_end = time.time()
        i = 0
        while time.time() - burst_end < minutes * 60:  # sustained
            load.make_alert(f"s{i}")
            i += 1
            sleep(interval)
    finally:
        load_end = time.time()
        base = load.backlog[0][1] if load.backlog else 0
        while time.time() - load_end < 1200 and not backlog_drained(load.backlog, base, load_end):
            sleep(15)
        drain_s = round(time.time() - load_end)
        load.stop.set()
        for th in threads:
            th.join(timeout=60)
    # Summary and proof before cleanup: deleting an alert fails its queued runs ("alert not found").
    runs = _summary(client, t0)
    states = []
    for iri, _ in load.created:
        try:
            st = client.get(iri).get("state")
            states.append(st.get("itemValue") if isinstance(st, dict) else (st or "none"))
        except Exception:  # noqa: BLE001
            states.append("unreadable")
    probe = _probe(client, tag)
    deleted = 0
    for iri, _ in load.created:
        try:
            client.delete(f"{iri}?$hardDelete=true")
            deleted += 1
        except Exception as e:  # noqa: BLE001
            load.errors.append(f"cleanup: {str(e)[:100]}")
    ind_deleted = 0
    seen: set[str] = set()
    for value in sorted(POOL_VALUES):
        try:
            rows = client.get(f"/api/3/indicators?value$like=%25{value}%25&$limit=1000").get("hydra:member", [])
            for row in rows:
                if row.get("@id") not in seen and is_own_indicator(row, t0):
                    seen.add(row["@id"])
                    client.delete(f"{row['@id']}?$hardDelete=true")
                    ind_deleted += 1
        except Exception as e:  # noqa: BLE001
            load.errors.append(f"cleanup-ind: {str(e)[:100]}")
    counts = state_counts(states)
    return {
        "tag": tag,
        "rate_per_hour": rate_per_hour,
        "minutes": minutes,
        "burst": burst,
        "seconds": round(time.time() - t0),
        "alerts": len(load.created),
        "processed": counts.get(PROCESSED_STATE, 0),
        "alert_states": counts,
        "backlog_start": base,
        "backlog_max": max((n for _, n in load.backlog), default=None),
        "backlog": [[round(t), n] for t, n in load.backlog],
        "drain_s": drain_s,
        "runs": runs,
        "probe": probe,
        "api_ms": {"n": len(load.api_ms), "p50": pct(load.api_ms, 0.5), "p95": pct(load.api_ms, 0.95)},
        "samples": load.samples,
        "cleanup": {"alerts_deleted": deleted, "indicators_deleted": ind_deleted},
        "errors": len(load.errors),
        "error_samples": load.errors[:15],
    }


def run(
    *,
    transport: Transport,
    env_file: str | None,
    label: str,
    rate_per_hour: int,
    minutes: float,
    burst: int,
    ui_repeats: int,
    load: bool,
    out_dir: str,
    client: Any = None,
    ui_runner: Callable[..., dict[str, Any]] | None = None,
    browser_channel: str | None = None,
    ui_users: list[int] | None = None,
    ui_hold_minutes: float = tune_ramp.DEFAULT_HOLD_MINUTES,
    ui_browsers_per_process: int = tune_ramp.DEFAULT_BROWSERS_PER_PROCESS,
) -> pathlib.Path:
    """Execute one bench run and write its results JSON. Returns the file path."""
    if (ui_repeats or ui_users) and not tune_ui.available():
        tune_ui.require()  # fail before any load is created
    from ...config import EnvConfig

    if client is None:
        cfg = EnvConfig.from_env_file(env_file) if env_file else EnvConfig.from_env()
        client = cfg.client()
    else:
        cfg = None
    started = _dt.datetime.now(_dt.timezone.utc)
    t0 = time.time()
    out: dict[str, Any] = {
        "label": label,
        "kind": "bench",
        "target": getattr(transport, "target", ""),
        "started": started.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "load_enabled": load,
        "errors": [],
    }
    out["settings_start"] = tune_state.settings_view(tune_state.read_state(transport))
    out["api_ms"] = _api_checks(client)
    if load:
        out["load"] = _load(client, transport, label=label, rate_per_hour=rate_per_hour, minutes=minutes, burst=burst)
    if ui_users:
        if cfg is None or not isinstance(cfg.auth, tuple):
            out["errors"].append("UI ramp skipped: it needs FSR_USERNAME and FSR_PASSWORD (not an API key)")
        else:
            try:
                out["ui_ramp"] = tune_ramp.run_ramp(
                    client=client,
                    transport=transport,
                    base_url=cfg.base_url.rstrip("/"),
                    verify_tls=cfg.verify_ssl,
                    levels=ui_users,
                    hold_minutes=ui_hold_minutes,
                    per_process=ui_browsers_per_process,
                    channel=browser_channel,
                    sample_fn=lambda: {
                        **parse_sample(
                            transport.run(["bash", "-s"], input_text=_SAMPLE_SCRIPT, sudo=True, timeout=60).stdout
                        ),
                        "logged_bench": tune_ramp.bench_logged_in(transport),
                    },
                )
            except Exception as e:  # noqa: BLE001 - the report keeps what was measured
                out["errors"].append(f"UI ramp failed: {str(e)[:300]}")
            else:
                if out["ui_ramp"].get("error"):
                    out["errors"].append(f"UI ramp stopped: {out['ui_ramp']['error']}")
    elif ui_repeats:
        if cfg is None or not isinstance(cfg.auth, tuple):
            out["errors"].append("UI audit skipped: it needs FSR_USERNAME and FSR_PASSWORD (not an API key)")
        else:
            runner = ui_runner or tune_ui.audit
            try:
                out["ui"] = runner(
                    cfg.base_url,
                    cfg.auth[0],
                    cfg.auth[1],
                    repeats=ui_repeats,
                    channel=browser_channel,
                    verify_tls=cfg.verify_ssl,
                )
            except Exception as e:  # noqa: BLE001
                out["errors"].append(f"UI audit failed: {str(e)[:300]}")
    out["settings_end"] = tune_state.settings_view(tune_state.read_state(transport))
    out["php_max_children"] = _php_window(out["settings_start"], out["settings_end"])
    out["seconds"] = round(time.time() - t0)
    folder = pathlib.Path(out_dir)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{label}-{started.strftime('%Y%m%d-%H%M%S')}.json"
    path.write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    return path
