"""Typed models round-trip the server body: ``model.model_dump(by_alias=True, exclude_unset=True) == body``.

Models returned by methods that used to hand back raw dicts must keep every
field the server sent (``extra="allow"``), so callers that serialise the model
get the body back. Each fixture is a body in the shape the existing unit tests
use for that endpoint; ``exclude_unset`` drops the model's declared-but-absent
defaults, so only what the server sent is compared.
"""

from __future__ import annotations

from typing import Any

import pytest

from pyfsr.models import (
    ApiKey,
    Appliance,
    DeliveryRule,
    PreprocessingRule,
    Report,
    RuleChannel,
    ScheduledTask,
    User,
)

_PERSON: dict[str, Any] = {
    "@id": "/api/3/people/3451141c-bac6-467c-8d72-85e0fab569ce",
    "@type": "Person",
    "firstname": "CS",
    "lastname": "Admin",
    "email": "admin@example.com",
    "csActive": True,
    "accessType": "Named",
    "uuid": "3451141c-bac6-467c-8d72-85e0fab569ce",
    "id": 3,
}

_TASK: dict[str, Any] = {
    "id": "fernet-token-1",
    "name": "Purge System Notifications",
    "crontab": {"id": 1, "minute": "0", "hour": "0", "day_of_month": "*", "month_of_year": "*", "day_of_week": "*"},
    "task": "workflow.tasks.purge_system_notifications",
    "enabled": True,
    "total_run_count": 14,
}

_APPLIANCE: dict[str, Any] = {"@id": "/api/3/appliances/ccc", "@type": "Appliance", "name": "Playbook", "uuid": "ccc"}
_API_KEY: dict[str, Any] = {"@id": "/api/3/api_keys/ddd", "@type": "ApiKey", "name": "svc-key", "uuid": "ddd"}

_REPORT: dict[str, Any] = {
    "@id": "/api/3/reporting/r1",
    "@type": "Reporting",
    "uuid": "r1",
    "displayName": "Weekly Alert Report",
    "templateType": "system",
    "type": "report",
    "config": {"a": 1},
    "filterArray": [],
}

_CHANNEL: dict[str, Any] = {"uuid": "c1", "name": "In-App Notifications", "type": "system", "is_active": True}

_PREPROCESSING: dict[str, Any] = {
    "@id": "/api/3/preprocessing_rules/p1",
    "@type": "PreprocessingRule",
    "uuid": "p1",
    "name": "Enforce Files",
    "entityType": "indicators",
    "isActive": True,
}


@pytest.mark.parametrize(
    ("model", "body"),
    [
        (User, _PERSON),
        (Appliance, _APPLIANCE),
        (ApiKey, _API_KEY),
        (ScheduledTask, _TASK),
        (Report, _REPORT),
        (RuleChannel, _CHANNEL),
        (PreprocessingRule, _PREPROCESSING),
    ],
    ids=lambda v: getattr(v, "__name__", None),
)
def test_model_round_trips_server_body(model: type, body: dict[str, Any]) -> None:
    dumped = model.model_validate(body).model_dump(by_alias=True, exclude_unset=True)
    assert dumped == body


def test_dict_style_access_still_works() -> None:
    task = ScheduledTask.model_validate(_TASK)
    assert task["name"] == _TASK["name"]
    assert task.get("total_run_count") == 14
    assert "enabled" in task


def test_delivery_rule_keeps_unknown_fields() -> None:
    body = {"uuid": "d1", "name": "Notify SOC", "is_active": True, "unknown_server_field": {"x": 1}}
    dumped = DeliveryRule.model_validate(body).model_dump(by_alias=True, exclude_unset=True)
    assert dumped == body


_NAV: dict[str, Any] = {
    "uuid": "nav-1",
    "type": "app",
    "name": "app",
    "owner": "/api/3/people/aaa",
    "system": True,
    "config": {
        "navigation": [
            {"title": "Dashboard", "mergeType": "merge"},
            {"title": "Security Operations", "items": [{"title": "Alerts"}]},
            {"icon": "icon-x"},
        ]
    },
}


def test_navigation_view_round_trips_server_body() -> None:
    from pyfsr.models import NavigationView

    assert NavigationView.model_validate(_NAV).model_dump(by_alias=True, exclude_unset=True) == _NAV


@pytest.mark.parametrize("fixture", ["retrieve_multi.json", "retrieve_button.json"])
def test_manual_input_round_trips_recorded_body(fixture: str) -> None:
    import json
    from pathlib import Path

    from pyfsr.models import ManualInput

    body = json.loads((Path(__file__).parent.parent / "fixtures" / "manual_input" / fixture).read_text())
    dumped = ManualInput.model_validate(body).model_dump(by_alias=True, exclude_unset=True)
    assert dumped == body
