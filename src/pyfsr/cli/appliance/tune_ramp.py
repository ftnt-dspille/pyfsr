"""Concurrent UI users for ``tune bench --ui-users``: a ramp of signed-in browser sessions.

Creates tagged bench accounts (``bench-001`` ...) with the SOC Analyst role, runs each ramp level as
independent browser contexts (several per browser process), times the pages each session loops over,
samples the box and the client, and deletes the accounts on every exit path (including Ctrl-C).

The ramp stops early when a level's p95 exceeds twice the first level's p95, or when more than
:data:`ERROR_LIMIT` of the requests fail or time out. The last level that held is the supported count.
Passwords are generated per run and kept in memory only; they are never printed or written.
"""

from __future__ import annotations

import asyncio
import math
import os
import random
import secrets
import statistics
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import tune_ui
from .facts import Facts
from .transport import Transport
from .users import delete_logins, logged_in

BENCH_PREFIX = "bench-"
ROLE = "SOC Analyst"
DEFAULT_LEVELS: tuple[int, ...] = (10, 25, 50, 100)
DEFAULT_HOLD_MINUTES = 5.0
DEFAULT_BROWSERS_PER_PROCESS = 10
P95_LIMIT = 2.0  # stop when a level's p95 exceeds this multiple of the first level's p95
ERROR_LIMIT = 0.05  # stop when more than this share of requests failed or timed out
SAMPLE_EVERY_S = 15.0
MAC_SAMPLE_EVERY_S = 5.0
PAGE_STEPS = ("incidents", "alerts", "alert_open", "indicators")
NAV_TIMEOUT_MS = 60_000


@dataclass
class BenchUser:
    login: str
    password: str = field(repr=False)


#: Seconds over which a level's sign-ins are spread (uniformly at random).
SIGN_IN_SPREAD_S = 3.0
#: Pause between one page and the next (seconds, uniform). The default is a busy click-through;
#: analysts reading records pause for tens of seconds.
THINK_S = (0.5, 2.0)


@dataclass
class LevelTally:
    """Per-level measurements, filled by the session coroutines."""

    timings: dict[str, list[float]] = field(default_factory=dict)
    errors: dict[str, int] = field(default_factory=dict)
    timeouts: dict[str, int] = field(default_factory=dict)
    sign_in_ms: list[float] = field(default_factory=list)
    failed_sign_ins: int = 0
    sign_in_retries: int = 0
    sign_in_errors: list[str] = field(default_factory=list)
    sessions: int = 0
    active_at_end: int = 0
    session_errors: list[str] = field(default_factory=list)

    def ok(self, step: str, ms: float) -> None:
        self.timings.setdefault(step, []).append(ms)

    def fail(self, step: str, *, timed_out: bool) -> None:
        bucket = self.timeouts if timed_out else self.errors
        bucket[step] = bucket.get(step, 0) + 1


# --- accounts ------------------------------------------------------------------------------


def _bench_team(client: Any) -> str:
    """A team for the bench accounts: FortiSOAR refuses a teamless user (403 on record writes)."""
    names = [t.name for t in client.users.list_teams()]
    if not names:
        raise RuntimeError("no team exists on the box; create one, then re-run")
    return "SOC Team" if "SOC Team" in names else names[0]


def make_users(client: Any, n: int, created: list[BenchUser]) -> None:
    """Create ``n`` bench accounts; each success is appended to ``created`` so teardown can find it."""
    team = _bench_team(client)
    for i in range(1, n + 1):
        login = f"{BENCH_PREFIX}{i:03d}"
        password = secrets.token_urlsafe(12) + "Aa1!"
        client.users.create(
            loginid=login,
            password=password,
            firstname="Bench",
            lastname=f"User {i:03d}",
            email=f"{login}@example.com",
            roles=[ROLE],
            teams=[team],
        )
        created.append(BenchUser(login, password))


def _das_ids(client: Any, logins: list[str]) -> list[str]:
    """Login UUIDs of the given login IDs that still exist (das lookups through the API)."""
    ids = []
    for login in logins:
        rows = client.users._das_users(loginid=login)
        if rows:
            ids.append(rows[0]["uuid"])
    return ids


def _das_present(client: Any, uuids: list[str]) -> list[str]:
    """The login UUIDs among ``uuids`` that das still knows."""
    return [u for u in uuids if client.users._das_users(uuid=u)]


def teardown(client: Any, transport: Transport, users: list[BenchUser]) -> dict[str, Any]:
    """Remove the bench accounts and read the result back. Every step is tried; failures are reported.

    Deleting the People record leaves the auth login behind (the API refuses to remove it), so the
    logins are removed on the box with Fortinet's ``userDelete`` script. The login UUIDs are read
    through the API before the People records go, and the removal is checked the same way, so the
    box's database password is never needed.
    """
    out: dict[str, Any] = {"requested": len(users), "people_deleted": 0, "logins_removed": 0, "errors": []}
    try:
        ids = _das_ids(client, [u.login for u in users])
    except Exception as e:  # noqa: BLE001 - reported, the People records still get deleted
        ids = []
        out["errors"].append(f"login lookup: {str(e)[:160]}")
    for u in users:
        try:
            client.users.delete(u.login)
            out["people_deleted"] += 1
        except LookupError:
            pass  # People record already gone: nothing to delete
        except Exception as e:  # noqa: BLE001 - reported, the rest still get deleted
            out["errors"].append(f"people {u.login}: {str(e)[:120]}")
    try:
        if ids:
            delete_logins(Facts(transport), ids, yes=True, remaining=lambda u: _das_present(client, u))
            out["logins_removed"] = len(ids)
        out["still_present"] = len(_das_present(client, ids))
    except Exception as e:  # noqa: BLE001 - the results must still be written
        out["errors"].append(f"login cleanup: {str(e)[:200]}")
        out["still_present"] = None
    return out


def bench_logged_in(transport: Transport) -> int:
    """Bench sessions the box lists as logged in (``csadm``, capped at 30 names per call)."""
    return sum(1 for name in logged_in(transport, access_type="Concurrent", limit=30) if name.startswith(BENCH_PREFIX))


# --- client-side CPU -----------------------------------------------------------------------


def _is_client_process(comm: str) -> bool:
    return "Chrom" in comm or "chrome" in comm or comm.endswith("/node") or "playwright" in comm


class _MacCpu:
    """Sums the %CPU of browser and driver processes on this machine every few seconds."""

    def __init__(self) -> None:
        self.samples: list[float] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self) -> _MacCpu:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=10)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                out = subprocess.run(
                    ["ps", "-Ao", "pcpu=,comm="], capture_output=True, text=True, timeout=10, check=False
                ).stdout
                total = 0.0
                for line in out.splitlines():
                    parts = line.strip().split(None, 1)
                    if len(parts) == 2 and _is_client_process(parts[1]):
                        try:
                            total += float(parts[0])
                        except ValueError:
                            pass
                self.samples.append(round(total, 1))
            except Exception:  # noqa: BLE001 - the CPU reading is advisory
                pass
            self._stop.wait(MAC_SAMPLE_EVERY_S)

    def summary(self) -> dict[str, Any]:
        vals = self.samples
        return {
            "cpus": os.cpu_count(),
            "mean_pct": round(statistics.fmean(vals), 1) if vals else None,
            "max_pct": max(vals) if vals else None,
            "samples": len(vals),
        }


class _GuestSampler:
    """Collects the box's guest samples (memory, CPU, php-fpm, queue) through the transport."""

    def __init__(self, sample_fn: Callable[[], dict[str, Any]], errors: list[str]) -> None:
        self.sample_fn = sample_fn
        self.errors = errors
        self.samples: list[dict[str, Any]] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self) -> _GuestSampler:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=90)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.samples.append({"t": round(time.time()), **self.sample_fn()})
            except Exception as e:  # noqa: BLE001
                self.errors.append(f"sample: {str(e)[:120]}")
            self._stop.wait(SAMPLE_EVERY_S)

    def summary(self) -> dict[str, Any]:
        s = self.samples
        if not s:
            return {"samples": 0}

        def peak(key: str) -> Any:
            vals = [x[key] for x in s if isinstance(x.get(key), (int, float))]
            return max(vals) if vals else None

        def mean(key: str) -> float | None:
            vals = [x[key] for x in s if isinstance(x.get(key), (int, float))]
            return round(sum(vals) / len(vals), 2) if vals else None

        avail = [x["avail_mb"] for x in s if isinstance(x.get("avail_mb"), int)]
        hits = [x["php_hits_total"] for x in s if isinstance(x.get("php_hits_total"), int)]
        return {
            "samples": len(s),
            "cpu_busy_peak": peak("cpu_busy"),
            "iowait_peak": peak("iowait"),
            "load1_peak": peak("load1"),
            "used_mb_peak": peak("used_mb"),
            "avail_mb_min": min(avail) if avail else None,
            "php_procs_peak": peak("php_procs"),
            "php_busy_mean": mean("php_busy"),
            "php_busy_peak": peak("php_busy"),
            "pg_backends_peak": peak("pg_backends"),
            "pg_active_mean": mean("pg_active"),
            "pg_active_peak": peak("pg_active"),
            "pg_backends_mean": mean("pg_backends"),
            "pg_new_per_s_mean": mean("pg_new_per_s"),
            "queued_peak": peak("queued"),
            "php_max_children_hits": (hits[-1] - hits[0]) if len(hits) >= 2 else None,
            "logged_bench_peak": peak("logged_bench"),
            "svc_mb_peak": _svc_peaks(s),
        }


def _svc_peaks(samples: list[dict[str, Any]]) -> dict[str, int]:
    peaks: dict[str, int] = {}
    for x in samples:
        for name, mb in (x.get("svc_mb") or {}).items():
            peaks[name] = max(peaks.get(name, 0), int(mb))
    return peaks


# --- sessions ------------------------------------------------------------------------------


async def _open_first_alert(page: Any) -> None:
    """Open the first alert row that carries text (the grid has many empty cells)."""
    await page.wait_for_function(
        """(sel) => [...document.querySelectorAll(sel)].some(
            (e) => e.offsetParent !== null && e.innerText.replace(/\\u00a0/g, '').trim() !== '')""",
        arg=tune_ui.ALERT_ROW_SELECTOR,
        timeout=NAV_TIMEOUT_MS,
    )
    rows = page.locator(tune_ui.ALERT_ROW_SELECTOR)
    for i in range(await rows.count()):
        row = rows.nth(i)
        if await row.is_visible() and (await row.inner_text()).replace(" ", "").strip():
            await row.click(timeout=NAV_TIMEOUT_MS)
            return
    raise RuntimeError("the alerts list shows no visible row to open")


async def _visit(page: Any, base: str, path: str, prefix: str) -> None:
    await page.goto(base + path, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
    await tune_ui.wait_app_state(page, prefix=prefix)
    await page.wait_for_load_state("networkidle", timeout=NAV_TIMEOUT_MS)


async def _session(
    ctx: Any, user: BenchUser, base: str, tally: LevelTally, hold_until: float, rng: random.Random
) -> None:
    tally.sessions += 1
    await asyncio.sleep(rng.uniform(0.0, SIGN_IN_SPREAD_S))  # people do not all sign in at the same second
    page = await ctx.new_page()
    t0 = time.perf_counter()
    try:
        await page.goto(base + "/login", wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
        tally.sign_in_retries += await tune_ui.sign_in(page, user.login, user.password)
        await _visit(page, base, "/", "/")
    except Exception as e:  # noqa: BLE001 - a failed sign-in is counted with its reason, not timed
        tally.failed_sign_ins += 1
        if len(tally.sign_in_errors) < 5:
            tally.sign_in_errors.append(f"{type(e).__name__}: {str(e)[:160]}")
        return
    tally.sign_in_ms.append((time.perf_counter() - t0) * 1000)

    steps: list[tuple[str, Callable[[], Any]]] = [
        ("incidents", lambda: _visit(page, base, "/modules/incidents", "/modules/incidents")),
        ("alerts", lambda: _visit(page, base, "/modules/alerts", "/modules/alerts")),
        ("alert_open", lambda: _alert_open(page, base)),
        ("indicators", lambda: _visit(page, base, "/modules/indicators", "/modules/indicators")),
    ]
    while time.monotonic() < hold_until:
        for name, step in steps:
            t = time.perf_counter()
            try:
                await step()
                tally.ok(name, (time.perf_counter() - t) * 1000)
            except Exception as e:  # noqa: BLE001
                tally.fail(name, timed_out="Timeout" in type(e).__name__ or "Timeout" in str(e))
            await asyncio.sleep(rng.uniform(*THINK_S))  # think time between pages
    try:
        await tune_ui.wait_app_state(page, timeout_ms=5_000)
        tally.active_at_end += 1
    except Exception:  # noqa: BLE001 - the session fell back to the login page
        pass


async def _alert_open(page: Any, base: str) -> None:
    await _visit(page, base, "/modules/alerts", "/modules/alerts")
    await _open_first_alert(page)
    await tune_ui.wait_app_state(page, detail=True)
    await page.wait_for_load_state("networkidle", timeout=NAV_TIMEOUT_MS)


async def _run_level_async(
    base: str,
    users: list[BenchUser],
    hold_s: float,
    *,
    per_process: int,
    verify_tls: bool,
    channel: str | None,
    rng: random.Random,
) -> LevelTally:
    from playwright.async_api import async_playwright

    tally = LevelTally()
    hold_until = time.monotonic() + hold_s
    async with async_playwright() as pw:
        browsers: list[Any] = []
        try:
            for _ in range(math.ceil(len(users) / per_process)):
                try:
                    browsers.append(
                        await pw.chromium.launch(channel=channel) if channel else await pw.chromium.launch()
                    )
                except Exception as exc:  # noqa: BLE001 - re-raised with the fix spelled out
                    raise tune_ui.browser_error(exc, channel) from exc
            coros = []
            for i, user in enumerate(users):
                ctx = await browsers[i // per_process].new_context(ignore_https_errors=not verify_tls)
                coros.append(_session(ctx, user, base, tally, hold_until, random.Random(rng.random())))
            results = await asyncio.gather(*coros, return_exceptions=True)
            for r in results:
                if isinstance(r, BaseException):
                    tally.session_errors.append(f"{type(r).__name__}: {str(r)[:120]}")
        finally:
            for b in browsers:
                await b.close()
    return tally


def _flatten(tally: LevelTally) -> list[float]:
    return [ms for vals in tally.timings.values() for ms in vals]


def _level_summary(
    n: int, tally: LevelTally, hold_minutes: float, mac: dict[str, Any], guest: dict[str, Any]
) -> dict[str, Any]:
    pages: dict[str, Any] = {}
    for name in PAGE_STEPS:
        vals = tally.timings.get(name, [])
        pages[name] = {
            "count": len(vals),
            "p50_ms": _pct(vals, 0.5),
            "p95_ms": _pct(vals, 0.95),
            "max_ms": round(max(vals)) if vals else None,
            "errors": tally.errors.get(name, 0),
            "timeouts": tally.timeouts.get(name, 0),
        }
    pages_attempted = (
        sum(len(v) for v in tally.timings.values()) + sum(tally.errors.values()) + sum(tally.timeouts.values())
    )
    # a user who cannot sign in is a failed request too; sign-ins count in the denominator as well
    failed = sum(tally.errors.values()) + sum(tally.timeouts.values()) + tally.failed_sign_ins
    attempted = pages_attempted + tally.sessions
    flat = _flatten(tally)
    return {
        "users": n,
        "hold_minutes": hold_minutes,
        "sessions": tally.sessions,
        "failed_sign_ins": tally.failed_sign_ins,
        "sign_in_retries": tally.sign_in_retries,
        "sign_in_p50_ms": _pct(tally.sign_in_ms, 0.5),
        "active_at_end": tally.active_at_end,
        "requests": pages_attempted,
        "errors_and_timeouts": failed,
        "error_rate": round(failed / attempted, 4) if attempted else 1.0,
        "p50_ms": _pct(flat, 0.5),
        "p95_ms": _pct(flat, 0.95),
        "max_ms": round(max(flat)) if flat else None,
        "pages": pages,
        "sign_in_errors": tally.sign_in_errors,
        "session_errors": tally.session_errors[:20],
        "client_cpu": mac,
        "guest": guest,
    }


def _pct(xs: list[float], p: float) -> float | None:
    if not xs:
        return None
    ordered = sorted(xs)
    k = min(len(ordered) - 1, max(0, math.ceil(p * len(ordered)) - 1))
    return round(ordered[k])


def run_level(
    *,
    base: str,
    users: list[BenchUser],
    hold_minutes: float,
    per_process: int,
    verify_tls: bool,
    channel: str | None,
    sample_fn: Callable[[], dict[str, Any]],
    rng: random.Random,
) -> dict[str, Any]:
    """Run one ramp level with the box and client sampled alongside it."""
    guest_errors: list[str] = []
    with _MacCpu() as mac, _GuestSampler(sample_fn, guest_errors) as guest:
        tally = asyncio.run(
            _run_level_async(
                base,
                users,
                hold_minutes * 60,
                per_process=per_process,
                verify_tls=verify_tls,
                channel=channel,
                rng=rng,
            )
        )
    summary = _level_summary(len(users), tally, hold_minutes, mac.summary(), guest.summary())
    summary["guest"]["sample_errors"] = guest_errors[:5]
    summary["guest_samples"] = guest.samples
    return summary


def run_ramp(
    *,
    client: Any,
    transport: Transport,
    base_url: str,
    verify_tls: bool,
    levels: list[int],
    hold_minutes: float,
    per_process: int,
    channel: str | None,
    sample_fn: Callable[[], dict[str, Any]],
    seed: int | None = None,
) -> dict[str, Any]:
    """Create the bench accounts, ramp through ``levels``, and always delete the accounts afterwards."""
    if not levels or levels != sorted(levels) or levels[0] < 1:
        raise ValueError("--ui-users needs ascending levels, the first one the baseline (e.g. 10,25,50,100)")
    rng = random.Random(seed)
    created: list[BenchUser] = []
    result_pre = teardown(client, transport, [])  # clear logins an interrupted earlier run left behind
    result: dict[str, Any] = {
        "levels": [],
        "hold_minutes": hold_minutes,
        "browsers_per_process": per_process,
        "p95_limit_x": P95_LIMIT,
        "error_limit": ERROR_LIMIT,
        "supported_users": None,
        "stopped": None,
        "baseline_p95_ms": None,
        "pre_clean": result_pre,
    }
    try:
        make_users(client, max(levels), created)
        for n in levels:
            level = run_level(
                base=base_url,
                users=created[:n],
                hold_minutes=hold_minutes,
                per_process=per_process,
                verify_tls=verify_tls,
                channel=channel,
                sample_fn=sample_fn,
                rng=rng,
            )
            result["levels"].append(level)
            if result["baseline_p95_ms"] is None:
                result["baseline_p95_ms"] = level["p95_ms"]
            reason = _breach(level, result["baseline_p95_ms"])
            if reason:
                result["stopped"] = {"at_users": n, "reason": reason}
                break
            result["supported_users"] = n
    except Exception as e:  # noqa: BLE001 - reported in the results; the accounts are still deleted below
        result["error"] = str(e)[:300]
    finally:
        result["teardown"] = teardown(client, transport, created)
    return result


def _breach(level: dict[str, Any], baseline_p95: float | None) -> str | None:
    if level["error_rate"] > ERROR_LIMIT:
        return f"error rate {level['error_rate']:.1%} above {ERROR_LIMIT:.0%}"
    if baseline_p95 and level["p95_ms"] and level["p95_ms"] > P95_LIMIT * baseline_p95:
        return f"p95 {level['p95_ms']} ms above {P95_LIMIT:g}x the baseline {baseline_p95} ms"
    return None
