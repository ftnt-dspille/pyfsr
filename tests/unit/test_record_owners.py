"""Record owners: the 8.0.1 owners query (``POST /api/3/<module>/<uuid>/owners/query``).

Read-only. The wire shape is what a live 8.0.1 appliance answers with (tasks are
team-ownable there; alerts are refused).
"""

import pytest

TASK = "6c1f0e2a-6b3d-4a52-9f0e-2d6a7b1c9e10"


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


def test_owners_posts_select_fields_and_returns_team_rows(fsr, calls):
    calls.reply = {
        "@type": "hydra:Collection",
        "hydra:member": [{"@type": "Team", "uuid": "t-1", "name": "SOC Team"}],
    }
    teams = fsr.records("tasks").owners(TASK, select_fields=["name"])
    assert teams == [{"@type": "Team", "uuid": "t-1", "name": "SOC Team"}]
    method, url, body = calls.seen[-1]
    assert method == "POST"
    assert url.endswith(f"/api/3/tasks/{TASK}/owners/query")
    assert body == {"__selectFields": ["name"]}


def test_owners_without_select_fields_sends_empty_body(fsr, calls):
    calls.reply = {"hydra:member": []}
    assert fsr.records("tasks").owners(TASK) == []
    _, _, body = calls.seen[-1]
    assert body in ({}, None)


def test_owners_accepts_module_colon_shorthand(fsr, calls):
    calls.reply = {"hydra:member": []}
    fsr.records("tasks").owners(f"tasks:{TASK}")
    assert calls.seen[-1][1].endswith(f"/api/3/tasks/{TASK}/owners/query")


@pytest.mark.parametrize("ref", ["", "   "])
def test_owners_refuses_blank_reference(fsr, calls, ref):
    with pytest.raises(ValueError, match="non-empty record reference"):
        fsr.records("tasks").owners(ref)
    assert calls.seen == []
