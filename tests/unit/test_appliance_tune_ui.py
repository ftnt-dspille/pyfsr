"""Browser choice for the UI audit: Google Chrome when installed, else bundled Chromium, and a
launch error that says what to run."""

from __future__ import annotations

import pytest

from pyfsr.cli.appliance import tune_ui


@pytest.mark.parametrize("requested", ["chromium", "bundled"])
def test_bundled_names_mean_playwright_chromium(requested):
    assert tune_ui.resolve_channel(requested) is None


def test_explicit_channel_is_passed_through():
    assert tune_ui.resolve_channel("msedge") == "msedge"


def test_auto_picks_chrome_when_installed(monkeypatch):
    monkeypatch.setattr(tune_ui, "chrome_installed", lambda: True)
    assert tune_ui.resolve_channel(None) == "chrome"
    assert tune_ui.resolve_channel("auto") == "chrome"


def test_auto_falls_back_to_bundled_chromium(monkeypatch):
    monkeypatch.setattr(tune_ui, "chrome_installed", lambda: False)
    assert tune_ui.resolve_channel(None) is None


def test_launch_error_names_the_fix_for_the_bundled_browser():
    msg = str(tune_ui.browser_error(RuntimeError("Executable doesn't exist at /x/chromium_headless_shell"), None))
    assert "playwright install chromium" in msg
    assert "--browser-channel chrome" in msg
    assert "chromium_headless_shell" in msg  # the first line of the real error is kept


def test_launch_error_for_a_named_channel_says_how_to_fix_it():
    msg = str(tune_ui.browser_error(RuntimeError("not found"), "chrome"))
    assert "channel 'chrome'" in msg and "Google Chrome" in msg


def test_audit_resolves_the_channel_before_launching(monkeypatch):
    seen = {}

    async def fake_one(base_url, user, password, *, channel, verify_tls):
        seen["channel"] = channel
        return []

    monkeypatch.setattr(tune_ui, "require", lambda: None)
    monkeypatch.setattr(tune_ui, "chrome_installed", lambda: True)
    monkeypatch.setattr(tune_ui, "_one_audit", fake_one)
    tune_ui.audit("https://fortisoar.example.com", "u", "p", repeats=1, channel=None)
    assert seen["channel"] == "chrome"


class _Resp:
    def __init__(self, status: int, url: str) -> None:
        self.status = status
        self.url = url
        self.request = type("R", (), {"method": "POST"})()


class _ExpectCtx:
    def __init__(self, resp: _Resp) -> None:
        self._resp = resp
        self.value = self._get()

    async def _get(self) -> _Resp:
        return self._resp

    async def __aenter__(self) -> _ExpectCtx:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _Page:
    def __init__(self, status: int, has_form: bool = True) -> None:
        self.url = "https://fortisoar.example.com/login"
        self._status = status
        self._has_form = has_form

    async def wait_for_selector(self, selector: str, timeout: int) -> None:
        if not self._has_form:
            raise TimeoutError("no form")

    def expect_response(self, predicate, timeout: int) -> _ExpectCtx:
        return _ExpectCtx(_Resp(self._status, "https://fortisoar.example.com/auth/authenticate"))

    async def fill(self, selector: str, value: str, timeout: int) -> None:
        return None

    async def click(self, selector: str, timeout: int) -> None:
        return None


def test_sign_in_failure_is_a_clear_error_not_a_timing():
    import asyncio

    with pytest.raises(tune_ui.SignInError, match="HTTP 401"):
        asyncio.run(tune_ui.sign_in(_Page(401), "u", "p"))


def test_sign_in_without_a_form_says_the_page_is_not_the_login_screen():
    import asyncio

    with pytest.raises(tune_ui.SignInError, match="no sign-in form"):
        asyncio.run(tune_ui.sign_in(_Page(200, has_form=False), "u", "p"))


def test_sign_in_accepts_a_200_auth_response():
    import asyncio

    asyncio.run(tune_ui.sign_in(_Page(200), "u", "p"))


def test_app_state_script_matches_the_alert_detail_path_with_a_real_slash_regex():
    # alert detail is the view panel route: /modules/view-panel/alerts/<uuid>
    assert r"/^\/modules\/view-panel\/alerts\/[^\/]+/" in tune_ui._APP_STATE_JS
    assert "$state" in tune_ui._APP_STATE_JS and "login" in tune_ui._APP_STATE_JS
