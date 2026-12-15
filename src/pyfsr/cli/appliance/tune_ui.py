"""UI cache audit for ``pyfsr appliance tune bench --ui-audit N``.

Drives headless Chromium (Playwright) through: a cold login page, sign-in, warm navigation,
an alert opened twice (the second open is warm), and a full reload. Each phase reports wall
time, requests, wire bytes (CDP ``encodedDataLength``) and the share of requests served from
cache (``fromDiskCache``, ``fromMemoryCache`` or HTTP 304).

Playwright is an optional extra: ``pip install 'pyfsr[tune]'`` then ``playwright install chromium``.
Nothing here imports Playwright until an audit runs.
"""

from __future__ import annotations

import asyncio
import functools
import shutil
import statistics
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

# The dashboard is the root route ("/" lands on main.dashboard); "/dashboard" is a 404 on this build.
NAV_PATHS = ("/modules/incidents", "/modules/alerts", "/", "/modules/indicators")
USER_SELECTOR = "input#username, input[name='login_username'], input[name='username'], input[type='email']"
PASS_SELECTOR = "input#login_password, input[name='login_password'], input[name='password'], input[type='password']"
SUBMIT_SELECTOR = "#login_button, button[type='submit'], input[type='submit']"

MISSING_MESSAGE = (
    "the UI audit needs Playwright, which is not installed. "
    "Install the optional extra and the browser:\n"
    "  pip install 'pyfsr[tune]'\n"
    "  playwright install chromium"
)
#: Values for ``--browser-channel`` that mean "Playwright's bundled Chromium".
BUNDLED = ("chromium", "bundled")
_CHROME_PATHS = (
    "/Applications/Google Chrome.app",
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
)


def chrome_installed() -> bool:
    """True when Google Chrome is installed where Playwright's ``chrome`` channel looks for it."""
    if any(Path(p).exists() for p in _CHROME_PATHS):
        return True
    return shutil.which("google-chrome") is not None or shutil.which("google-chrome-stable") is not None


def resolve_channel(requested: str | None) -> str | None:
    """The Playwright channel for a ``--browser-channel`` value.

    ``None`` or ``"auto"`` picks Google Chrome when it is installed and the bundled Chromium
    otherwise. ``"chromium"`` / ``"bundled"`` always mean the bundled Chromium (returns ``None``).
    Any other value is passed to Playwright as the channel name.
    """
    if requested in BUNDLED:
        return None
    if requested in (None, "", "auto"):
        return "chrome" if chrome_installed() else None
    return requested


def browser_error(err: BaseException, channel: str | None) -> RuntimeError:
    """A plain-language error for a browser that would not start."""
    where = f"channel {channel!r}" if channel else "the bundled Chromium"
    fix = (
        "run `playwright install chromium`, or pass --browser-channel chrome (Google Chrome must be installed)"
        if channel is None
        else "install Google Chrome for --browser-channel chrome, or run `playwright install chromium` and pass "
        "--browser-channel chromium"
    )
    first = str(err).strip().splitlines()[0] if str(err).strip() else type(err).__name__
    return RuntimeError(f"the UI audit could not start {where}: {first}. To fix: {fix}.")


def available() -> bool:
    """True when Playwright can be imported (the audit can run)."""
    try:
        import playwright.async_api  # noqa: F401
    except ImportError:
        return False
    return True


def require() -> None:
    """Raise a clear error when the optional Playwright dependency is missing."""
    if not available():
        raise RuntimeError(MISSING_MESSAGE)


def _is_cached(resp: dict[str, Any]) -> bool:
    return bool(resp.get("fromDiskCache") or resp.get("fromMemoryCache") or resp.get("status") == 304)


def summarize_phases(records: list[dict[str, Any]], phases: list[str]) -> list[dict[str, Any]]:
    """Per-phase totals from request records (``phase``, ``cached``, ``bytes`` keys)."""
    out = []
    for name in phases:
        rows = [r for r in records if r.get("phase") == name]
        total = len(rows)
        cached = sum(1 for r in rows if r.get("cached"))
        ok = sum(1 for r in rows if r.get("status") is not None and 200 <= int(r["status"]) < 400)
        out.append(
            {
                "phase": name,
                "total_requests": total,
                "successful_request_count": ok,
                "failed_request_count": sum(1 for r in rows if r.get("status") is not None and int(r["status"]) >= 400),
                "wire_bytes": sum(int(r.get("bytes") or 0) for r in rows),
                "wire_mb": round(sum(int(r.get("bytes") or 0) for r in rows) / 1048576, 2),
                "cache_hit_ratio": round(cached / total, 3) if total else None,
            }
        )
    return out


def _median_of(rows: list[dict[str, Any]], key: str) -> float | None:
    vals = [r[key] for r in rows if r.get(key) is not None]
    return round(statistics.median(vals), 2) if vals else None


def aggregate(runs: list[list[dict[str, Any]]]) -> dict[str, Any]:
    """Median wall time and request stats per phase across repeats (the report's table)."""
    if not runs:
        return {"runs": 0, "phases": []}
    names = [p["phase"] for p in runs[0]]
    phases = []
    for name in names:
        rows = [p for run in runs for p in run if p["phase"] == name]
        walls = [p["wall_ms"] for p in rows if p.get("wall_ms") is not None]
        ratios = [p["cache_hit_ratio"] for p in rows if p.get("cache_hit_ratio") is not None]
        reqs = [p["total_requests"] for p in rows]

        phases.append(
            {
                "phase": name,
                "wall_ms": round(statistics.median(walls)) if walls else None,
                "wall_all": walls,
                "total_requests": round(statistics.median(reqs)) if reqs else None,
                "successful_request_count": _median_of(rows, "successful_request_count"),
                "failed_request_count": _median_of(rows, "failed_request_count"),
                "wire_mb": _median_of(rows, "wire_mb"),
                "cache_hit_ratio": round(statistics.median(ratios), 3) if ratios else None,
            }
        )
    return {"runs": len(runs), "phases": phases}


PHASES = (
    "cold_login_page",
    "login_auth",
    "post_login_bootstrap",
    *(f"warm:{p}" for p in NAV_PATHS),
    "alert_click",
    "alert_reopen",
    "full_reload",
)
ALERT_ROW_SELECTOR = (
    "[role='row'].ng-isolate-scope .ui-grid-cell-contents, [role='row'].ng-isolate-scope a.btn-link, "
    "table tbody tr td a, .ag-center-cols-container .ag-row a, .ag-center-cols-container .ag-row, "
    "[ui-sref*='alerts.detail'], a[href*='/alerts/']"
)
AUTH_PATH = "/auth/authenticate"
SIGN_IN_TIMEOUT_MS = 30_000
NAV_TIMEOUT_MS = 60_000

# Non-login ui-router state, on the given path prefix (or the alert detail page when `detail`).
# Same signal as docubot's soarSessionAlive: $state.current.name, not a login state.
_APP_STATE_JS = r"""(arg) => {
  if (document.querySelector('#login_password')) return false;
  const ng = window.angular;
  if (!ng) return false;
  let st;
  try { st = ng.element(document.body).injector().get('$state'); } catch (e) { return false; }
  const name = st && st.current && st.current.name;
  if (!name || /login/i.test(name)) return false;
  const path = location.pathname;
  if (arg.prefix && (arg.exact ? path !== arg.prefix : !path.startsWith(arg.prefix))) return false;
  if (arg.detail && !/^\/modules\/view-panel\/alerts\/[^\/]+/.test(path)) return false;
  return name;
}"""


class SignInError(RuntimeError):
    """The sign-in did not reach an application page; the audit stops here."""


async def wait_app_state(
    page: Any,
    *,
    prefix: str | None = None,
    detail: bool = False,
    exact: bool = False,
    timeout_ms: int = NAV_TIMEOUT_MS,
) -> str:
    """Wait until the app is in a non-login state (on ``prefix`` or an alert detail). Returns the state name."""
    try:
        handle = await page.wait_for_function(
            _APP_STATE_JS, arg={"prefix": prefix, "detail": detail, "exact": exact}, timeout=timeout_ms
        )
    except Exception as exc:  # noqa: BLE001 - a timed-out wait is an audit failure, named below
        want = "alert detail" if detail else (prefix or "an application page")
        raise RuntimeError(
            f"the UI audit did not reach {want} within {timeout_ms // 1000}s "
            f"(now at {page.url}): {str(exc).splitlines()[0]}"
        ) from exc
    return str(await handle.json_value())


#: Gateway answers a person would retry: the single-process auth service drops a sign-in burst with 502.
RETRY_STATUSES = (502, 503, 504)
SIGN_IN_ATTEMPTS = 4


async def sign_in(page: Any, user: str, password: str) -> int:
    """Sign in through the login form; retry a gateway error (502/503/504) with back-off, as a person would.

    Returns the number of retries it took (0 = first try). Any other failure raises at once.
    """
    for attempt in range(SIGN_IN_ATTEMPTS):
        status = await _sign_in_once(page, user, password)
        if status == 200:
            return attempt
        if status not in RETRY_STATUSES or attempt == SIGN_IN_ATTEMPTS - 1:
            raise SignInError(
                f"sign-in failed: POST {AUTH_PATH} returned HTTP {status}"
                + (f" after {attempt + 1} attempts" if status in RETRY_STATUSES else " (check the user and password)")
            )
        await asyncio.sleep(2 ** (attempt + 1))
        await page.goto(page.url.split("#")[0], wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
    raise AssertionError("unreachable")


async def _sign_in_once(page: Any, user: str, password: str) -> int:
    try:
        await page.wait_for_selector(PASS_SELECTOR, timeout=NAV_TIMEOUT_MS)
    except Exception as exc:  # noqa: BLE001
        raise SignInError(f"no sign-in form on {page.url}; is the box reachable and on the login page?") from exc
    async with page.expect_response(
        lambda r: AUTH_PATH in r.url and r.request.method.upper() == "POST", timeout=SIGN_IN_TIMEOUT_MS
    ) as info:
        await page.fill(USER_SELECTOR, user, timeout=15_000)
        await page.fill(PASS_SELECTOR, password, timeout=15_000)
        await page.click(SUBMIT_SELECTOR, timeout=15_000)
    response = await info.value
    return int(response.status)


async def _one_audit(
    base_url: str, user: str, password: str, *, channel: str | None, verify_tls: bool
) -> list[dict[str, Any]]:
    from playwright.async_api import async_playwright

    records: dict[str, dict[str, Any]] = {}
    state: dict[str, str | None] = {"phase": None}
    phase_rows: list[dict[str, Any]] = []
    async with async_playwright() as pw:
        try:
            browser = await pw.chromium.launch(channel=channel) if channel else await pw.chromium.launch()
        except Exception as exc:  # noqa: BLE001 - re-raised with the fix spelled out
            raise browser_error(exc, channel) from exc
        context = await browser.new_context(ignore_https_errors=not verify_tls)
        page = await context.new_page()
        cdp = await context.new_cdp_session(page)
        await cdp.send("Network.enable")

        def on_request(ev: dict[str, Any]) -> None:
            records[ev["requestId"]] = {
                "phase": state["phase"],
                "url": ev["request"]["url"],
                "cached": False,
                "status": None,
                "bytes": 0,
            }

        def on_response(ev: dict[str, Any]) -> None:
            rec = records.get(ev["requestId"])
            if rec is not None:
                resp = ev.get("response", {})
                rec["status"] = resp.get("status")
                rec["cached"] = bool(rec["cached"]) or _is_cached(resp)  # the cache event may come first

        def on_finished(ev: dict[str, Any]) -> None:
            rec = records.get(ev["requestId"])
            if rec is not None:
                rec["bytes"] = ev.get("encodedDataLength", 0)

        def on_from_cache(ev: dict[str, Any]) -> None:
            rec = records.get(ev["requestId"])
            if rec is not None:
                rec["cached"] = True

        cdp.on("Network.requestWillBeSent", on_request)
        cdp.on("Network.requestServedFromCache", on_from_cache)
        cdp.on("Network.responseReceived", on_response)
        cdp.on("Network.loadingFinished", on_finished)

        async def timed(name: str, step: Callable[[], Awaitable[Any]]) -> None:
            """Time one step; the step itself waits on conditions and fails if they are not met."""
            state["phase"] = name
            t = time.perf_counter()
            await step()
            phase_rows.append({"phase": name, "wall_ms": round((time.perf_counter() - t) * 1000)})
            state["phase"] = None

        async def settle() -> None:
            await page.wait_for_load_state("networkidle", timeout=NAV_TIMEOUT_MS)

        async def goto(url: str, prefix: str, exact: bool = False) -> None:
            await page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
            await wait_app_state(page, prefix=prefix, exact=exact)
            await settle()

        async def cold_login() -> None:
            # Cold cache, login page: the one phase that is meant to be the login screen.
            await page.goto(base_url + "/login", wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
            await settle()

        async def auth() -> None:
            # the phase is the sign-in request alone; sign_in raises SignInError unless the POST returned 200
            await sign_in(page, user, password)

        async def bootstrap() -> None:
            # the first real app load; the session check is here: the SPA must be on a non-login state
            await goto(base_url + "/", "/", exact=True)

        async def open_alert() -> None:
            await goto(base_url + "/modules/alerts", "/modules/alerts")
            # The grid has many empty cells; open the first visible row that carries text.
            await page.wait_for_function(
                """(sel) => [...document.querySelectorAll(sel)].some(
                    (e) => e.offsetParent !== null && e.innerText.replace(/\\u00a0/g, '').trim() !== '')""",
                arg=ALERT_ROW_SELECTOR,
                timeout=NAV_TIMEOUT_MS,
            )
            rows = page.locator(ALERT_ROW_SELECTOR)
            for i in range(await rows.count()):
                row = rows.nth(i)
                if await row.is_visible() and (await row.inner_text()).replace("\u00a0", "").strip():
                    await row.click(timeout=NAV_TIMEOUT_MS)
                    break
            else:
                raise RuntimeError("the alerts list shows no visible row to open")
            await wait_app_state(page, detail=True)
            await settle()

        async def reopen_alert() -> None:
            await open_alert()

        async def reload() -> None:
            await page.reload(wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
            await wait_app_state(page)
            await settle()

        await timed("cold_login_page", cold_login)
        await timed("login_auth", auth)
        await timed("post_login_bootstrap", bootstrap)
        for path in NAV_PATHS:
            await timed(f"warm:{path}", functools.partial(goto, base_url + path, path, exact=path == "/"))
        await timed("alert_click", open_alert)
        await timed("alert_reopen", reopen_alert)
        await timed("full_reload", reload)
        await browser.close()

    recs = list(records.values())
    summary = summarize_phases(recs, [p["phase"] for p in phase_rows])
    for row, s_row in zip(phase_rows, summary, strict=True):
        s_row["wall_ms"] = row["wall_ms"]
    return summary


def audit(
    base_url: str,
    user: str,
    password: str,
    *,
    repeats: int,
    channel: str | None = None,
    verify_tls: bool = True,
) -> dict[str, Any]:
    """Run the audit ``repeats`` times, each in a fresh browser profile, and return medians.

    ``channel`` is the requested browser (see :func:`resolve_channel`).
    """
    require()
    channel = resolve_channel(channel)
    runs = [
        asyncio.run(_one_audit(base_url.rstrip("/"), user, password, channel=channel, verify_tls=verify_tls))
        for _ in range(repeats)
    ]
    return aggregate(runs)
