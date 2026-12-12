"""FortiFlex license deploy via the public (no-auth) client.

Covers the no-auth client construction (usable on a license-locked appliance
where no credential authenticates) and the install → poll → resolve flow of
``system.deploy_flex_license``.
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from pyfsr import FortiSOAR
from pyfsr.auth.no_auth import NoAuth


def test_public_client_builds_without_network_or_creds():
    """public=True constructs with no credentials and makes no auth call
    (so it works while the box blocks auth)."""
    c = FortiSOAR("https://soar.example.com", public=True, verify_ssl=False)
    assert isinstance(c.auth, NoAuth)
    assert c.auth.get_auth_headers() == {}
    assert "Authorization" not in c.session.headers


def test_public_rejects_credentials():
    with pytest.raises(ValueError):
        FortiSOAR("https://soar.example.com", public=True, token="k")


def _public_client():
    return FortiSOAR("https://soar.example.com", public=True, verify_ssl=False)


def test_install_and_status_shapes(monkeypatch):
    c = _public_client()
    seen = []
    monkeypatch.setattr(c, "post", lambda ep, data=None: seen.append((ep, data)) or {})
    c.system.install_flex_license("TOKEN123", node_id="n1")
    c.system.flex_license_status(node_id="n1")
    assert seen[0] == (
        "/api/public/license",
        {"action": "install_flex_license", "data": {"license_token": "TOKEN123"}, "nodeId": "n1"},
    )
    assert seen[1] == ("/api/public/license", {"action": "get_status", "nodeId": "n1"})


class _Fake:
    """Routes ``post`` by action: install ack, status replies from a queue, the serial stub."""

    def __init__(self, statuses, serials=("SN-1", "SN-1")):
        self.statuses = list(statuses)
        self.serials = list(serials)
        self.status_reads = 0

    def post(self, ep, data=None):
        action = (data or {}).get("action")
        if action == "install_flex_license":
            return {}
        if action == "get_status":
            self.status_reads += 1
            return self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        raise AssertionError(f"unexpected action {action}")

    def serial(self):
        return self.serials.pop(0) if len(self.serials) > 1 else self.serials[0]


def _wire(monkeypatch, fake):
    c = _public_client()
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    # the public client has no JWT, so the real guard would refuse the serial read; stub it out here
    monkeypatch.setattr("pyfsr.api.system.ensure_jwt", lambda *a, **k: None)
    monkeypatch.setattr(c, "post", fake.post)
    monkeypatch.setattr(c.system, "license_identity", lambda: SimpleNamespace(serial_no=fake.serial()))
    return c


def test_deploy_flex_license_polls_until_finished(monkeypatch):
    # baseline: previous deployment finished; then this one runs and finishes
    fake = _Fake(
        [
            {"depl_status": "finished", "depl_message": None},  # baseline
            {"depl_status": "in_progress"},
            {"depl_status": "finished", "depl_message": None},
        ]
    )
    c = _wire(monkeypatch, fake)
    res = c.system.deploy_flex_license("TOKEN123", poll_interval=0)
    assert res["ok"] is True and res["confirmed"] is True and res["reason"] is None
    assert res["depl_status"] == "finished"
    assert res["polls"] == 2


def test_stale_finished_status_is_not_this_deployment(monkeypatch):
    # the bug: the previous deployment's 'finished' came back on the first poll; the new one failed
    fake = _Fake(
        [
            {"depl_status": "finished", "depl_message": None},  # baseline
            {"depl_status": "finished", "depl_message": None},  # stale: still the previous deployment
            {"depl_status": "failed", "depl_message": "FSR-Auth-021"},
        ]
    )
    c = _wire(monkeypatch, fake)
    res = c.system.deploy_flex_license("TOKEN123", poll_interval=0)
    assert res["ok"] is False and res["confirmed"] is True
    assert res["depl_status"] == "failed"
    assert res["depl_message"] == "FSR-Auth-021"
    assert res["polls"] == 2


def test_deploy_flex_license_reports_failure_without_raising(monkeypatch):
    fake = _Fake(
        [
            {"depl_status": None, "depl_message": None},  # baseline: nothing deployed yet
            {"depl_status": "failed", "depl_message": "FSR-Auth-001"},
        ]
    )
    c = _wire(monkeypatch, fake)
    res = c.system.deploy_flex_license("TOKEN123", poll_interval=0)
    assert res["ok"] is False
    assert res["depl_status"] == "failed"
    assert "FSR-Auth-001" in (res["depl_message"] or "")
    assert res["reason"] == "the deployment failed"


def test_deploy_flex_license_times_out(monkeypatch):
    fake = _Fake([{"depl_status": "in_progress"}])
    c = _wire(monkeypatch, fake)
    # never resolves; the monotonic clock passes the deadline on the third read
    ticks = iter([0, 1, 2, 3, 100, 200])
    monkeypatch.setattr(time, "monotonic", lambda: next(ticks))
    res = c.system.deploy_flex_license("TOKEN123", timeout=10, poll_interval=0)
    assert res["ok"] is False and res["confirmed"] is False
    assert res["depl_status"] == "in_progress"
    assert "timeout" in res["reason"]


def test_finished_without_serial_match_is_not_ok(monkeypatch):
    fake = _Fake(
        [{"depl_status": None}, {"depl_status": "in_progress"}, {"depl_status": "finished"}],
        serials=("SN-1", "SN-2"),
    )
    c = _wire(monkeypatch, fake)
    res = c.system.deploy_flex_license("TOKEN123", poll_interval=0)
    assert res["depl_status"] == "finished" and res["confirmed"] is True
    assert res["ok"] is False
    assert res["reason"] == "the appliance serial changed during the deployment"


def test_finished_with_unreadable_serial_is_not_ok(monkeypatch):
    fake = _Fake([{"depl_status": None}, {"depl_status": "finished"}], serials=(None, None))
    c = _wire(monkeypatch, fake)
    res = c.system.deploy_flex_license("TOKEN123", poll_interval=0)
    assert res["ok"] is False
    assert "could not be read" in res["reason"]


def test_unreadable_serial_means_not_ok(monkeypatch):
    fake = _Fake([{"depl_status": None}, {"depl_status": "finished"}])
    c = _public_client()
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    monkeypatch.setattr(c, "post", fake.post)

    def boom():
        raise RuntimeError("401")

    monkeypatch.setattr(c.system, "license_identity", boom)
    res = c.system.deploy_flex_license("TOKEN123", poll_interval=0)
    assert res["ok"] is False and res["serial_before"] is None
