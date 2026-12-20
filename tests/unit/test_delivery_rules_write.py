"""Offline tests for delivery-rule writes (email/in-app channel toggles, snapshot, quiet block)."""

import copy

import pytest

from pyfsr.api.notifications import NotificationsAPI
from pyfsr.api.rules import RulesAPI

EMAIL = {
    "type": "email",
    "enabled": True,
    "channel_uuid": "e1",
    "params": {"to_recipients": "{{vars.input.record.assignedTo}}"},
}
BELL = {"type": "system", "enabled": False, "channel_uuid": "b1", "owner_detail": {"assignedToField": "assignedTo"}}


def _rule(name, entity="alerts", actions=None):
    return {
        "uuid": f"u-{name}",
        "name": name,
        "entity_type": entity,
        "event_type": "update",
        "is_active": True,
        "actions": copy.deepcopy(actions if actions is not None else [EMAIL, BELL]),
    }


class FakeClient:
    def __init__(self, rules):
        self.rules = {r["uuid"]: r for r in rules}
        self.puts = []
        self.user_settings = FakeSettings()

    def get(self, path, params=None, **kw):
        if path.endswith("rules/"):
            return {"hydra:member": [copy.deepcopy(r) for r in self.rules.values()]}
        if path.endswith("channel/"):
            return {"hydra:member": [{"uuid": "e1", "name": "Email"}, {"uuid": "b1", "name": "In-App Notifications"}]}
        raise AssertionError(path)

    def put(self, path, data=None, **kw):
        self.puts.append((path, copy.deepcopy(data)))
        self.rules[data["uuid"]] = copy.deepcopy(data)
        return data


class FakeSettings:
    def __init__(self):
        self.blob = {"email": True, "web": False, "sms": False, "commentMentionEmailNotifications": True}

    def get(self, key, default=None):
        return self.blob

    def set(self, key, value):
        self.blob[key.rsplit("/", 1)[1]] = value


def _api(*rules):
    c = FakeClient(rules)
    return RulesAPI(c), c


def test_set_channel_changes_only_actions():
    api, c = _api(_rule("A"))
    before = c.rules["u-A"]
    api.set_delivery_rule_channel("A", "email", False)
    after = c.rules["u-A"]
    assert [a["enabled"] for a in after["actions"]] == [False, False]
    assert {k: v for k, v in after.items() if k != "actions"} == {k: v for k, v in before.items() if k != "actions"}
    assert c.puts[0][0].endswith("rules/u-A/")


def test_noop_when_already_set():
    api, c = _api(_rule("A"))
    api.set_delivery_rule_channel("A", "email", True)
    assert c.puts == []


def test_in_app_added_when_missing():
    api, c = _api(_rule("A", actions=[EMAIL]))
    api.set_delivery_rule_channel("A", "in_app", True)
    system = [a for a in c.rules["u-A"]["actions"] if a["type"] == "system"][0]
    assert system["enabled"] and system["channel_uuid"] == "b1"
    assert system["owner_detail"]["assignedToField"] == "assignedTo"


def test_bad_channel():
    api, _ = _api(_rule("A"))
    with pytest.raises(ValueError):
        api.set_delivery_rule_channel("A", "sms", True)


def test_use_in_app_only_and_restore_roundtrip():
    api, c = _api(_rule("A"), _rule("Approve", entity="approvals"))
    original = copy.deepcopy(c.rules)
    snap = api.use_in_app_only()
    assert list(snap) == ["u-A"]  # approvals excluded
    assert [a["enabled"] for a in c.rules["u-A"]["actions"]] == [False, True]
    api.restore_delivery_rules(snap)
    assert c.rules == original


def test_named_unknown_rule_raises():
    api, _ = _api(_rule("A"))
    with pytest.raises(ValueError):
        api.mute_email(["nope"])


def test_quiet_notifications_restores_on_error():
    api, c = _api(_rule("A"))
    original = copy.deepcopy(c.rules)
    with pytest.raises(RuntimeError):
        with api.quiet_notifications():
            assert c.rules["u-A"]["actions"][0]["enabled"] is False
            raise RuntimeError("boom")
    assert c.rules == original


def test_quiet_restores_entry_baseline_not_all_on():
    muted = _rule("A", actions=[dict(EMAIL, enabled=False), dict(BELL, enabled=True)])
    api, c = _api(muted, _rule("B"))
    with api.quiet_notifications():
        pass
    assert c.rules["u-A"]["actions"][0]["enabled"] is False
    assert c.rules["u-B"]["actions"][0]["enabled"] is True


def test_email_rules_and_assert():
    api, _ = _api(_rule("A"))
    assert api.email_rules()[0].email is True
    with pytest.raises(RuntimeError):
        api.assert_no_email_on_assignment()
    api.mute_email()
    api.assert_no_email_on_assignment()


def test_user_preferences():
    n = NotificationsAPI(FakeClient([]))
    old = n.use_in_app_only()
    assert old.email is True
    assert n.preferences().email is False and n.preferences().web is True
    with pytest.raises(ValueError):
        n.set_preferences(nope=True)
