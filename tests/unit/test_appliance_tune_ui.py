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

    async def fake_one(base_url, user, password, alert_path, *, channel, verify_tls):
        seen["channel"] = channel
        return []

    monkeypatch.setattr(tune_ui, "require", lambda: None)
    monkeypatch.setattr(tune_ui, "chrome_installed", lambda: True)
    monkeypatch.setattr(tune_ui, "_one_audit", fake_one)
    tune_ui.audit("https://fortisoar.example.com", "u", "p", repeats=1, channel=None)
    assert seen["channel"] == "chrome"
