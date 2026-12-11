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
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

NAV_PATHS = ("/dashboard", "/modules/alerts", "/modules/incidents", "/modules/indicators")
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
        out.append(
            {
                "phase": name,
                "total_requests": total,
                "wire_bytes": sum(int(r.get("bytes") or 0) for r in rows),
                "cache_hit_ratio": round(cached / total, 3) if total else None,
            }
        )
    return out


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
                "cache_hit_ratio": round(statistics.median(ratios), 3) if ratios else None,
            }
        )
    return {"runs": len(runs), "phases": phases}


PHASES = ("cold_login_page", "sign_in", *(f"warm:{p}" for p in NAV_PATHS), "alert_open", "alert_reopen", "full_reload")


async def _one_audit(
    base_url: str, user: str, password: str, alert_path: str | None, *, channel: str | None, verify_tls: bool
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
                rec["cached"] = _is_cached(resp)

        def on_finished(ev: dict[str, Any]) -> None:
            rec = records.get(ev["requestId"])
            if rec is not None:
                rec["bytes"] = ev.get("encodedDataLength", 0)

        cdp.on("Network.requestWillBeSent", on_request)
        cdp.on("Network.responseReceived", on_response)
        cdp.on("Network.loadingFinished", on_finished)

        async def timed(name: str, step: Callable[[], Awaitable[Any]]) -> None:
            state["phase"] = name
            t = asyncio.get_event_loop().time()
            await step()
            await asyncio.sleep(0.2)  # let trailing CDP events land
            phase_rows.append({"phase": name, "wall_ms": round((asyncio.get_event_loop().time() - t) * 1000)})

        async def goto(url: str) -> None:
            await page.goto(url, wait_until="networkidle")

        async def sign_in() -> None:
            if await page.locator(PASS_SELECTOR).count() == 0:
                return  # already signed in
            await page.fill(USER_SELECTOR, user)
            await page.fill(PASS_SELECTOR, password)
            await page.click(SUBMIT_SELECTOR)
            await page.wait_for_load_state("networkidle")

        await timed("cold_login_page", functools.partial(goto, base_url + "/"))
        await timed("sign_in", sign_in)
        for path in NAV_PATHS:
            await timed(f"warm:{path}", functools.partial(goto, base_url + path))
        if alert_path:
            await timed("alert_open", functools.partial(goto, base_url + alert_path))
            await timed("alert_reopen", functools.partial(goto, base_url + alert_path))
        await timed("full_reload", functools.partial(page.reload, wait_until="networkidle"))
        await browser.close()

    recs = list(records.values())
    phases = [p["phase"] for p in phase_rows]
    summary = summarize_phases(recs, phases)
    for row, s in zip(phase_rows, summary, strict=True):
        s["wall_ms"] = row["wall_ms"]
    return summary


def audit(
    base_url: str,
    user: str,
    password: str,
    *,
    repeats: int,
    alert_uuid: str | None = None,
    channel: str | None = None,
    verify_tls: bool = True,
) -> dict[str, Any]:
    """Run the audit ``repeats`` times, each in a fresh browser profile, and return medians.

    ``channel`` is the requested browser (see :func:`resolve_channel`).
    """
    require()
    channel = resolve_channel(channel)
    alert_path = f"/modules/alerts/{alert_uuid}" if alert_uuid else None
    runs = [
        asyncio.run(
            _one_audit(base_url.rstrip("/"), user, password, alert_path, channel=channel, verify_tls=verify_tls)
        )
        for _ in range(repeats)
    ]
    return aggregate(runs)
