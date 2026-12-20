"""Archived playbook run detail: ``GET /api/wf/api/historical-workflows/<id>/`` (read-only).

The route is listed in the FortiSOAR 8.0.1 API guide (workflow execution history). A
live 8.0.1 appliance answers with the run row: ``name``, ``status``, ``task_id``, ``result``.
"""

import pytest


@pytest.fixture
def calls(monkeypatch, mock_response):
    """Record each request (method, url, body) and answer with ``calls.reply``."""
    from requests.sessions import Session

    class Recorder:
        reply: object = {}
        seen: list[tuple[str, str, object]] = []

    rec = Recorder()

    def fake_request(self, method, url, **kwargs):
        if "/auth/authenticate" in url:
            return mock_response(json_data={"token": "mock-token-123"})
        rec.seen.append((method, url, kwargs.get("json", kwargs.get("data"))))
        return mock_response(json_data=rec.reply)

    monkeypatch.setattr(Session, "request", fake_request)
    return rec


@pytest.fixture
def fsr(mock_client):
    return mock_client


def test_historical_run_reads_archived_run_by_id(fsr, calls):
    calls.reply = {"@id": "/api/wf/api/historical-workflows/29/", "name": "EVAL", "status": "finished"}
    run = fsr.playbooks.historical_run(29)
    assert run["status"] == "finished"
    method, url, _ = calls.seen[-1]
    assert method == "GET"
    assert url.endswith("/api/wf/api/historical-workflows/29/")


def test_historical_run_accepts_string_id(fsr, calls):
    calls.reply = {"name": "EVAL"}
    fsr.playbooks.historical_run(" 29 ")
    assert calls.seen[-1][1].endswith("/api/wf/api/historical-workflows/29/")


@pytest.mark.parametrize("bad", ["", "  ", True])
def test_historical_run_refuses_missing_id(fsr, calls, bad):
    with pytest.raises(ValueError, match="run id"):
        fsr.playbooks.historical_run(bad)
    assert calls.seen == []
