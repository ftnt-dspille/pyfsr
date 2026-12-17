"""Roles and teams of users and appliances: read, add, remove, set, read-back, guards."""

import copy
from types import SimpleNamespace

import pytest

from pyfsr.api import memberships
from pyfsr.api.appliances import ApplianceAPI
from pyfsr.api.users import UsersAPI
from pyfsr.auth.base import BaseAuth
from pyfsr.exceptions import UnsupportedAuthOperationError
from pyfsr.exceptions import ValidationError as PyfsrValidationError
from pyfsr.field_values import membership_hint, unknown_fields_problem
from pyfsr.models import MembershipChange
from pyfsr.records import RecordSet

ROLES = {
    "SOC Analyst": "7b56d139-0000-0000-0000-000000000001",
    "Read-Only User": "7b56d139-0000-0000-0000-000000000002",
    "Security Administrator": "17562d60-0000-0000-0000-000000000003",
    "Application Administrator": "c5ff8174-0000-0000-0000-000000000009",
}
TEAMS = {"SOC Team": "6e569c09-0000-0000-0000-000000000004", "Tier 1 SOC": "6e569c09-0000-0000-0000-000000000005"}
PERSON = "3451141c-0000-0000-0000-000000000006"
PLAYBOOK = "57545210-0000-0000-0000-000000000007"


def _iri(kind, uuid):
    return f"/api/3/{kind}/{uuid}"


class FakeBox:
    """Enough of a FortiSOAR client for the membership helpers.

    Stores each subject record (people, appliances) with its ``roles``/``teams`` as
    IRIs, the way ``$relationships=true`` returns them. ``put`` replaces the list
    it is sent; ``ignore_put`` makes the box silently keep the old list.
    """

    def __init__(self, subjects, *, ignore_put=False, auth=None):
        self.store = copy.deepcopy(subjects)
        self.puts = []
        self.ignore_put = ignore_put
        self.auth = auth
        self.roles = SimpleNamespace(list=lambda **kw: self._catalog("roles"))
        self.teams = SimpleNamespace(list=lambda params=None: self._catalog("teams"))

    def _catalog(self, kind):
        table = ROLES if kind == "roles" else TEAMS
        return [SimpleNamespace(uuid=u, name=n) for n, u in table.items()]

    def get(self, path, params=None, **kw):
        if path == "/api/3/appliances":
            members = [self._with_iris(p) for p in self.store.values() if p.get("record_type") == "Appliance"]
            return {"hydra:member": members}
        return self._with_iris(self.store[path])

    def _with_iris(self, rec):
        out = {k: v for k, v in rec.items() if k not in ("roles", "teams", "record_type")}
        for kind in ("roles", "teams"):
            if kind in rec:
                out[kind] = [_iri(kind, u) for u in rec[kind]]
        return out

    def put(self, path, data=None, **kw):
        self.puts.append((path, copy.deepcopy(data)))
        if self.ignore_put:
            return self._with_iris(self.store[path])
        for kind in ("roles", "teams"):
            if kind in (data or {}):
                self.store[path][kind] = [iri.rsplit("/", 1)[-1] for iri in data[kind]]
        return self._with_iris(self.store[path])


def _person(roles=("SOC Analyst",), teams=("SOC Team",)):
    return {
        f"/api/3/people/{PERSON}": {
            "@id": _iri("people", PERSON),
            "uuid": PERSON,
            "firstname": "Jane",
            "lastname": "Smith",
            "roles": [ROLES[r] for r in roles],
            "teams": [TEAMS[t] for t in teams],
        }
    }


def _playbook(roles=("Security Administrator",), teams=("SOC Team",)):
    return {
        f"/api/3/appliances/{PLAYBOOK}": {
            "@id": _iri("appliances", PLAYBOOK),
            "record_type": "Appliance",
            "uuid": PLAYBOOK,
            "name": "Playbook",
            "roles": [ROLES[r] for r in roles],
            "teams": [TEAMS[t] for t in teams],
        }
    }


def _names(records):
    return sorted(r.name for r in records)


# --------------------------------------------------------------- name resolution


def test_resolve_accepts_names_uuids_iris_and_records():
    box = FakeBox({})
    got = memberships.resolve(
        box,
        "roles",
        [
            "SOC Analyst",
            ROLES["Read-Only User"],
            _iri("roles", ROLES["Security Administrator"]),
            {"name": "SOC Analyst"},
        ],
    )
    assert got == [ROLES["SOC Analyst"], ROLES["Read-Only User"], ROLES["Security Administrator"]]


def test_resolve_is_case_sensitive_and_suggests_the_close_name():
    with pytest.raises(ValueError) as exc:
        memberships.resolve(FakeBox({}), "roles", ["soc analyst"])
    message = str(exc.value)
    assert "no role named 'soc analyst'" in message
    assert "case-sensitive" in message
    assert "'SOC Analyst'" in message


def test_resolve_lists_known_names_when_nothing_is_close():
    with pytest.raises(ValueError, match="Known roles on this box"):
        memberships.resolve(FakeBox({}), "roles", ["zzzz-not-a-role"])


def test_resolve_names_an_unknown_uuid():
    with pytest.raises(ValueError, match="no role with uuid"):
        memberships.resolve(FakeBox({}), "roles", ["00000000-0000-0000-0000-00000000ffff"])


# ------------------------------------------------------------------- user roles


def test_user_get_roles_and_teams_are_typed_records():
    users = UsersAPI(FakeBox(_person(roles=("SOC Analyst", "Read-Only User"))))
    roles = users.get_roles(PERSON)
    assert _names(roles) == ["Read-Only User", "SOC Analyst"]
    assert all(getattr(r, "uuid", None) for r in roles)
    assert _names(users.get_teams(PERSON)) == ["SOC Team"]


def test_add_roles_keeps_every_role_already_held():
    box = FakeBox(_person(roles=("SOC Analyst",)))
    change = UsersAPI(box).add_roles(PERSON, ["Read-Only User"])
    assert isinstance(change, MembershipChange)
    assert change.changed is True
    assert change.before == ["SOC Analyst"]
    assert change.after == ["SOC Analyst", "Read-Only User"]
    assert change.added == ["Read-Only User"] and change.removed == []
    path, data = box.puts[0]
    assert path == f"/api/3/people/{PERSON}"
    assert set(data) == {"roles"}  # only the list this method owns is sent
    assert sorted(data["roles"]) == sorted(
        [_iri("roles", ROLES["SOC Analyst"]), _iri("roles", ROLES["Read-Only User"])]
    )


def test_add_roles_with_an_existing_role_is_a_no_op_with_no_write():
    box = FakeBox(_person(roles=("SOC Analyst",)))
    change = UsersAPI(box).add_roles(PERSON, ["SOC Analyst"])
    assert change.changed is False
    assert box.puts == []


def test_remove_roles_keeps_the_other_roles_and_reports_the_removed_one():
    box = FakeBox(_person(roles=("SOC Analyst", "Read-Only User")))
    change = UsersAPI(box).remove_roles(PERSON, ["Read-Only User"])
    assert change.after == ["SOC Analyst"]
    assert change.removed == ["Read-Only User"]


def test_remove_refuses_to_leave_a_user_with_no_role_unless_forced():
    box = FakeBox(_person(roles=("SOC Analyst",)))
    with pytest.raises(ValueError, match="refusing to remove every role"):
        UsersAPI(box).remove_roles(PERSON, ["SOC Analyst"])
    assert box.puts == []  # refused before any write

    change = UsersAPI(box).remove_roles(PERSON, ["SOC Analyst"], force=True)
    assert change.after == [] and change.removed == ["SOC Analyst"]


def test_set_roles_replaces_the_whole_list():
    box = FakeBox(_person(roles=("SOC Analyst", "Read-Only User")))
    change = UsersAPI(box).set_roles(PERSON, ["Security Administrator"])
    assert change.after == ["Security Administrator"]
    assert sorted(change.removed) == ["Read-Only User", "SOC Analyst"]


def test_set_roles_to_the_same_list_writes_nothing():
    box = FakeBox(_person(roles=("SOC Analyst",)))
    change = UsersAPI(box).set_roles(PERSON, ["SOC Analyst"])
    assert change.changed is False and box.puts == []


def test_add_and_replace_together_are_refused():
    with pytest.raises(ValueError, match="replace= on its own"):
        memberships.change(
            FakeBox(_person()),
            subject_kind="user",
            path=f"/api/3/people/{PERSON}",
            kind="roles",
            add=["Read-Only User"],
            replace=["SOC Analyst"],
        )


def test_a_box_that_drops_the_write_is_reported_not_claimed():
    box = FakeBox(_person(roles=("SOC Analyst",)), ignore_put=True)
    with pytest.raises(memberships.MembershipVerificationError, match="reads back"):
        UsersAPI(box).add_roles(PERSON, ["Read-Only User"])


def test_user_team_guard_refuses_removing_the_last_team():
    box = FakeBox(_person(teams=("SOC Team",)))
    with pytest.raises(ValueError, match="refusing to remove every team"):
        UsersAPI(box).remove_teams(PERSON, ["SOC Team"])
    change = UsersAPI(box).add_teams(PERSON, ["Tier 1 SOC"])
    assert change.after == ["SOC Team", "Tier 1 SOC"]


def test_a_login_id_is_resolved_through_lookup(monkeypatch):
    box = FakeBox(_person(roles=("SOC Analyst",)))
    users = UsersAPI(box)
    monkeypatch.setattr(UsersAPI, "lookup", lambda self, loginid: {"person_uuid": PERSON})
    assert _names(users.get_roles("jsmith")) == ["SOC Analyst"]


def test_writes_are_refused_before_sending_with_an_api_key_client():
    auth = SimpleNamespace(unsupported_operations={BaseAuth.OPERATION_ACTOR_WRITE}, auth_type="api_key")
    box = FakeBox(_person(), auth=auth)
    with pytest.raises(UnsupportedAuthOperationError):
        UsersAPI(box).add_roles(PERSON, ["Read-Only User"])
    assert box.puts == []


# -------------------------------------------------------------- appliance roles


def test_appliance_lookup_by_name_uuid_and_iri():
    api = ApplianceAPI(FakeBox(_playbook()))
    assert api.get("Playbook").uuid == PLAYBOOK
    assert api.get(PLAYBOOK).name == "Playbook"
    assert api.get(_iri("appliances", PLAYBOOK)).name == "Playbook"


def test_appliance_name_is_case_sensitive():
    with pytest.raises(ValueError, match="names are case-sensitive"):
        ApplianceAPI(FakeBox(_playbook())).get("playbook")


def test_appliance_name_matching_two_appliances_asks_for_the_uuid():
    box = FakeBox(_playbook())
    other = "76571b96-0000-0000-0000-000000000008"
    box.store[f"/api/3/appliances/{other}"] = {
        "@id": _iri("appliances", other),
        "record_type": "Appliance",
        "uuid": other,
        "name": "Playbook",
        "roles": [],
        "teams": [],
    }
    with pytest.raises(ValueError, match="pass the uuid"):
        ApplianceAPI(box).get("Playbook")


def test_appliance_get_roles_and_teams():
    api = ApplianceAPI(FakeBox(_playbook(roles=("Security Administrator", "Read-Only User"))))
    assert _names(api.get_roles("Playbook")) == ["Read-Only User", "Security Administrator"]
    assert _names(api.get_teams("Playbook")) == ["SOC Team"]


def test_appliance_add_and_remove_write_the_appliance_record():
    box = FakeBox(_playbook(roles=("Security Administrator",)))
    api = ApplianceAPI(box)
    added = api.add_roles("Playbook", ["Read-Only User"])
    assert added.after == ["Security Administrator", "Read-Only User"] and added.added == ["Read-Only User"]
    assert box.puts[0][0] == f"/api/3/appliances/{PLAYBOOK}"
    removed = api.remove_roles("Playbook", ["Read-Only User"])
    assert removed.after == ["Security Administrator"] and removed.removed == ["Read-Only User"]


def test_appliance_remove_guard_and_set_replace():
    box = FakeBox(_playbook(roles=("Security Administrator",)))
    api = ApplianceAPI(box)
    with pytest.raises(ValueError, match="refusing to remove every role from appliance 'Playbook'"):
        api.remove_roles("Playbook", ["Security Administrator"])
    change = api.set_roles("Playbook", ["Application Administrator"])
    assert change.after == ["Application Administrator"]
    assert change.removed == ["Security Administrator"]


def test_appliance_team_writes():
    box = FakeBox(_playbook(teams=("SOC Team",)))
    api = ApplianceAPI(box)
    assert api.add_teams("Playbook", ["Tier 1 SOC"]).after == ["SOC Team", "Tier 1 SOC"]
    assert api.set_teams("Playbook", ["Tier 1 SOC"]).after == ["Tier 1 SOC"]
    with pytest.raises(ValueError, match="refusing to remove every team"):
        api.remove_teams("Playbook", ["Tier 1 SOC"])


def test_appliance_writes_refused_with_an_api_key_client():
    auth = SimpleNamespace(unsupported_operations={BaseAuth.OPERATION_ACTOR_WRITE}, auth_type="api_key")
    box = FakeBox(_playbook(), auth=auth)
    with pytest.raises(UnsupportedAuthOperationError):
        ApplianceAPI(box).set_roles("Playbook", ["SOC Analyst"])
    assert box.puts == []


# ----------------------------------------------- records().update refusal hint


def test_membership_hint_names_the_method_for_appliances_and_people():
    hint = membership_hint("appliances", "roles")
    assert "client.appliances.set_roles" in hint and "add_roles" in hint and "remove_roles" in hint
    assert "client.users.set_teams" in membership_hint("people", "teams")


def test_membership_hint_is_silent_for_other_modules_and_keys():
    assert membership_hint("alerts", "roles") is None
    assert membership_hint("appliances", "name") is None


def test_unknown_fields_problem_uses_the_hint_for_a_membership_key():
    problem = unknown_fields_problem({"name": "text"}, {"roles": ["x"]}, "appliances")
    assert "client.appliances.set_roles" in problem
    assert problem.endswith("FortiSOAR would drop it silently")


class _Modules:
    def describe(self, module):
        return {"fields": [{"name": "name", "form_type": "text"}]}


class _Client:
    modules = _Modules()


def test_records_update_still_refuses_roles_on_an_appliance_and_names_the_method():
    with pytest.raises(PyfsrValidationError, match="client.appliances.set_roles"):
        RecordSet(_Client(), "appliances").prepare_values({"roles": ["SOC Analyst"]}, op="update")
