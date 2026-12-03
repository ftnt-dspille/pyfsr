"""Unit tests for structured exception metadata from FSR error bodies."""

import pytest

from pyfsr.exceptions import (
    APIError,
    PermissionError,
    ResourceNotFoundError,
    ValidationError,
    handle_api_error,
)


class FakeResponse:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body
        self.text = str(body)

    def json(self):
        return self._body


def test_validation_error_carries_type_and_status():
    resp = FakeResponse(400, {"type": "ValidationException", "message": "bad field"})
    with pytest.raises(ValidationError) as exc:
        handle_api_error(resp)
    assert exc.value.status_code == 400
    assert exc.value.error_type == "ValidationException"
    assert exc.value.message == "bad field"


def test_not_found_carries_status():
    resp = FakeResponse(404, {"type": "NotFound", "message": "gone"})
    with pytest.raises(ResourceNotFoundError) as exc:
        handle_api_error(resp)
    assert exc.value.status_code == 404
    assert exc.value.error_type == "NotFound"


def test_generic_400_without_validation_type():
    resp = FakeResponse(400, {"message": "nope"})
    with pytest.raises(APIError) as exc:
        handle_api_error(resp)
    assert exc.value.status_code == 400
    assert exc.value.error_type == ""


def test_fastapi_validation_detail_list_rolls_up_instead_of_crashing():
    """FastAPI 422 bodies (the fsr-ai /api/ai/* routes) carry ``detail`` as a LIST of
    {loc, msg} items. Returning it raw crashed handle_api_error's own guardrail
    check (``message.lower()`` on a list -> AttributeError) instead of raising the
    real APIError -- live-hit on ``GET /api/ai/llm/config/{uuid}/verify``."""
    resp = FakeResponse(
        422,
        {"detail": [{"type": "missing", "loc": ["query", "model_id"], "msg": "Field required", "input": None}]},
    )
    with pytest.raises(APIError) as exc:
        handle_api_error(resp)
    assert exc.value.status_code == 422
    assert "model_id" in str(exc.value) and "Field required" in str(exc.value)


def test_fsr_ai_error_key_surfaces_message():
    """fsr-ai routes answer failures with ``{"error": "..."}`` (the LLM-config
    verify endpoint's 500); without this the message degraded to "Unknown
    error occurred"."""
    resp = FakeResponse(500, {"error": "Internal server error"})
    with pytest.raises(APIError) as exc:
        handle_api_error(resp)
    assert exc.value.status_code == 500
    assert "Internal server error" in str(exc.value)


def test_teamless_actor_message_becomes_permission_error_with_hint():
    """FSR's 'must be on at least one team' 403 is translated to an actionable hint."""
    resp = FakeResponse(
        403,
        {"type": "AccessDenied", "message": "A user must be on at least one team in order to create records."},
    )
    with pytest.raises(PermissionError) as exc:
        handle_api_error(resp)
    assert exc.value.status_code == 403
    text = str(exc.value)
    assert "must be on at least one team" in text.lower()  # original message preserved
    assert "team" in text.lower() and "API key" in text  # hint names the fix


def test_teamless_hint_fires_regardless_of_type_field():
    """The team hint keys off the message, not the error type (FSR omits a useful type here)."""
    resp = FakeResponse(403, {"message": "Access Denied: a user must be on at least one team."})
    with pytest.raises(PermissionError) as exc:
        handle_api_error(resp)
    assert "username/password" in str(exc.value) or "JWT" in str(exc.value)


def test_non_json_body_degrades_gracefully():
    class Bad(FakeResponse):
        def json(self):
            raise ValueError("not json")

    with pytest.raises(APIError) as exc:
        handle_api_error(Bad(500, "boom"))
    assert exc.value.status_code == 500


def test_json_string_body_degrades_gracefully():
    """Some gateways answer errors with a bare JSON string (the syslog config
    store returns the TCP-validation transcript quoted). Used to crash with
    AttributeError inside handle_api_error instead of raising the APIError."""
    resp = FakeResponse(400, "Validating TCP connection ... Connection refused")
    with pytest.raises(APIError) as exc:
        handle_api_error(resp)
    assert exc.value.status_code == 400
    assert "Connection refused" in exc.value.message


def test_das_error_key_is_surfaced():
    """DAS (/api/auth/*) bodies carry the message under a capital 'Error' key;
    without recognizing it the license endpoints degraded to 'Unknown error
    occurred' (live body from GET /api/auth/license on a failing appliance)."""
    resp = FakeResponse(400, {"Error": "The server encountered an error while handling the request."})
    with pytest.raises(APIError) as exc:
        handle_api_error(resp)
    assert "server encountered an error" in exc.value.message


def test_das_reason_key_is_surfaced():
    """DAS answers some failures with a lowercase 'reason' key -- e.g. the
    user-administration route's 400 {"reason": "Invalid credentials or account
    locked"}; without recognizing it the error degraded to 'Unknown error
    occurred' (live body from GET /api/auth/users on a failing appliance)."""
    resp = FakeResponse(400, {"reason": "Invalid credentials or account locked"})
    with pytest.raises(APIError) as exc:
        handle_api_error(resp)
    assert "Invalid credentials or account locked" in exc.value.message
