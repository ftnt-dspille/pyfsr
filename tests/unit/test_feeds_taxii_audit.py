"""Unit tests for the feeds / TAXII / audit / api-users / system / search wrappers."""

import pytest

from pyfsr.api.api_keys import ApiKeysAPI, _api_key_plaintext
from pyfsr.api.api_users import ApiKeyUsersAPI
from pyfsr.api.audit import AuditAPI
from pyfsr.api.feeds import FeedIngestResult, IngestFeedsAPI
from pyfsr.api.search import GlobalSearchResult, SearchAPI
from pyfsr.api.system import SystemAPI
from pyfsr.api.taxii import TaxiiAPI
from pyfsr.models import (
    ApiKeyUser,
    ClusterNodeHealth,
    FeatureAccess,
    LicenseIdentity,
    PermissionMap,
    StixBundleResult,
    StixIndicator,
    StixMalware,
    StixObject,
    TaxiiCollection,
    TaxiiDiscovery,
    TaxiiManifest,
    TaxiiObjectsEnvelope,
    VersionInfo,
)
from pyfsr.models._stix import parse_stix_object


class FakeClient:
    def __init__(self, *, get_resp=None, post_resp=None, put_resp=None, get_many_resp=None):
        self.calls = []
        self._get = get_resp
        self._post = post_resp
        self._put = put_resp
        self._get_many = get_many_resp
        self.get_many_calls = []  # (module, refs) per records(module).get_many()

    def get(self, endpoint, params=None, **kw):
        self.calls.append(("GET", endpoint, params))
        return {} if self._get is None else self._get

    def post(self, endpoint, data=None, params=None, **kw):
        self.calls.append(("POST", endpoint, data, params))
        return {} if self._post is None else self._post

    def put(self, endpoint, data=None, params=None, **kw):
        self.calls.append(("PUT", endpoint, data))
        return {} if self._put is None else self._put

    def delete(self, endpoint, params=None, **kw):
        self.calls.append(("DELETE", endpoint, kw.get("data"), params))

    def records(self, module):
        return _FakeRecordSet(module, self)


class _FakeRecordSet:
    """Stand-in for RecordSet: records get_many() fan-out without touching calls."""

    def __init__(self, module, client):
        self.module = module
        self._client = client

    def get_many(self, refs, **kw):
        self._client.get_many_calls.append((self.module, tuple(refs)))
        resp = self._client._get_many
        if resp is None:
            return [None] * len(refs)
        if isinstance(resp, list):
            assert len(resp) == len(refs), "canned get_many list must align with refs"
            return list(resp)
        return [resp] * len(refs)


# --------------------------------------------------------------------- feeds
def test_feeds_indicators_wraps_rows_in_data_envelope():
    c = FakeClient(post_resp={"status": "success", "uuids": ["u1"]})
    result = IngestFeedsAPI(c).indicators([{"value": "8.8.8.8"}])
    assert c.calls[-1][:3] == ("POST", "/api/ingest-feeds/indicators", {"data": [{"value": "8.8.8.8"}]})
    assert isinstance(result, FeedIngestResult)
    assert result.ok is True
    assert result.uuids == ["u1"]


def test_feeds_stix_bundle_posts_dict_unwrapped():
    c = FakeClient(post_resp={"status": "success", "message": "ok", "objects_processed": 3})
    result = IngestFeedsAPI(c).stix_bundle({"type": "bundle", "objects": []})
    assert c.calls[-1][1] == "/api/ingest-feeds/stix-bundle"
    assert c.calls[-1][2] == {"type": "bundle", "objects": []}
    assert isinstance(result, StixBundleResult)
    assert result.ok is True
    assert result.objects_processed == 3
    assert result.message == "ok"


def test_feeds_insert_generic_record_type_wraps_data_envelope():
    c = FakeClient(post_resp={"status": "success", "uuids": []})
    result = IngestFeedsAPI(c).insert("events", [{"a": 1}])
    assert c.calls[-1][:3] == ("POST", "/api/ingest-feeds/events", {"data": [{"a": 1}]})
    assert isinstance(result, FeedIngestResult)


def test_feeds_insert_rejects_blank():
    with pytest.raises(ValueError):
        IngestFeedsAPI(FakeClient()).insert("  ", [])


# --------------------------------------------------------------------- taxii
def test_taxii_discovery_returns_typed():
    c = FakeClient(get_resp={"title": "FortiSOAR TAXII Server", "max_content_length": 10485760})
    d = TaxiiAPI(c).discovery()
    assert isinstance(d, TaxiiDiscovery)
    assert d.title == "FortiSOAR TAXII Server"
    assert d.max_content_length == 10485760
    assert d["title"] == "FortiSOAR TAXII Server"
    assert c.calls[-1][1] == "/api/taxii/1/"


def test_taxii_collections_unwraps():
    c = FakeClient(get_resp={"collections": [{"id": "c1", "title": "Col 1", "can_read": True}]})
    cols = TaxiiAPI(c).collections()
    assert len(cols) == 1
    assert isinstance(cols[0], TaxiiCollection)
    assert cols[0].id == "c1"
    assert cols[0].title == "Col 1"
    assert cols[0].can_read is True
    assert cols[0]["id"] == "c1"
    assert c.calls[-1][1] == "/api/taxii/1/collections"


def test_taxii_collection_single():
    c = FakeClient(get_resp={"id": "c1", "title": "Col 1", "can_write": False})
    col = TaxiiAPI(c).collection("c1")
    assert isinstance(col, TaxiiCollection)
    assert col.id == "c1"
    assert col.can_write is False
    assert c.calls[-1][1] == "/api/taxii/1/collections/c1"


def test_taxii_manifest_returns_typed():
    c = FakeClient(
        get_resp={
            "objects": [
                {
                    "id": "malware--123",
                    "date_added": "2026-01-01T00:00:00Z",
                    "version": "2026-01-01T00:00:00Z",
                    "media_type": "application/stix+json;version=2.1",
                },
            ]
        }
    )
    man = TaxiiAPI(c).manifest("c1")
    assert isinstance(man, TaxiiManifest)
    assert len(man.objects) == 1
    assert man.objects[0].id == "malware--123"
    assert man.objects[0].media_type == "application/stix+json;version=2.1"


def test_taxii_objects_passes_paging():
    c = FakeClient(get_resp={"totalItems": 0, "objects": []})
    env = TaxiiAPI(c).objects("c1", limit=50, added_after="2026-01-01T00:00:00Z")
    method, endpoint, params = c.calls[-1]
    assert endpoint == "/api/taxii/1/collections/c1/objects"
    assert params == {"limit": 50, "added_after": "2026-01-01T00:00:00Z"}
    assert isinstance(env, TaxiiObjectsEnvelope)
    assert env.total_items == 0


def test_taxii_objects_parses_stix_types():
    c = FakeClient(
        get_resp={
            "totalItems": 2,
            "objects": [
                {"type": "malware", "id": "malware--123", "name": "evil", "is_family": False},
                {"type": "indicator", "id": "indicator--456", "value": "8.8.8.8", "pattern": None},
            ],
        }
    )
    env = TaxiiAPI(c).objects("c1")
    assert isinstance(env, TaxiiObjectsEnvelope)
    assert env.total_items == 2
    assert len(env.objects) == 2
    assert isinstance(env.objects[0], StixMalware)
    assert env.objects[0].name == "evil"
    assert env.objects[0].is_family is False
    assert env.objects[1].type == "indicator"
    assert env.objects[1]["value"] == "8.8.8.8"


def test_taxii_objects_unknown_type_falls_back_to_base():
    c = FakeClient(
        get_resp={"totalItems": 1, "objects": [{"type": "x-custom-type", "id": "x-custom--abc", "foo": "bar"}]}
    )
    env = TaxiiAPI(c).objects("c1")
    obj = env.objects[0]
    assert isinstance(obj, StixObject)
    assert obj.type == "x-custom-type"
    assert obj["foo"] == "bar"


def test_taxii_object_single():
    c = FakeClient(
        get_resp={
            "totalItems": 1,
            "objects": [{"type": "malware", "id": "malware--123", "name": "example-malware"}],
        }
    )
    env = TaxiiAPI(c).object("c1", "malware--123")
    assert isinstance(env, TaxiiObjectsEnvelope)
    assert len(env.objects) == 1
    assert env.objects[0].name == "example-malware"


def test_taxii_envelope_raw_totalitem_key_survives_aliasing():
    # Regression: the server serves {totalItems, objects}; the model aliases
    # totalItems -> total_items, which consumed the raw key and broke the
    # documented dict-compat promise (.get("totalItems") returned None and
    # ["totalItems"] raised KeyError on a healthy response).
    c = FakeClient(get_resp={"totalItems": 3, "objects": []})
    env = TaxiiAPI(c).objects("c1")
    assert env.total_items == 3
    assert env.get("totalItems") == 3
    assert env["totalItems"] == 3
    assert "totalItems" in env
    assert "total_items" in env


def test_taxii_manifest_raw_totalitem_key_survives_aliasing():
    c = FakeClient(
        get_resp={
            "totalItems": 2,
            "objects": [
                {"id": "indicator--1", "date_added": "d", "version": "v", "media_type": "m"},
            ],
        }
    )
    man = TaxiiAPI(c).manifest("c1")
    assert man.total_items == 2
    assert man.get("totalItems") == 2
    assert man["totalItems"] == 2


# --------------------------------------------------------------- stix models
def test_parse_stix_object_dispatches_by_type():
    obj = parse_stix_object({"type": "threat-actor", "id": "threat-actor--1", "name": "APT28"})
    assert obj.type == "threat-actor"
    assert obj.name == "APT28"
    assert obj["name"] == "APT28"


def test_parse_stix_object_unknown_type_preserves_fields():
    obj = parse_stix_object({"type": "x-foo", "id": "x-foo--1", "custom_field": 42})
    assert isinstance(obj, StixObject)
    assert obj.type == "x-foo"
    assert obj["custom_field"] == 42
    assert "custom_field" in obj


def test_taxii_objects_parse_fortisoc_module_record_shape():
    # Live shape on an unpatched tenant (FortiSOC cloud): the served "objects"
    # are the raw threat_intel_feeds MODULE records -- bare-uuid id (no
    # indicator-- prefix), camelCase STIX keys, pattern set when the record
    # carries one. The typed fields must populate from the camelCase forms
    # while the originals stay reachable as raw keys.
    c = FakeClient(
        get_resp={
            "totalItems": 1,
            "objects": [
                {
                    "@id": "/api/3/threat_intel_feeds/abc",
                    "@type": "ThreatIntel",
                    "type": "indicator",
                    "id": "7f3c2a91-5b8e-4d24-9a10-3c6e88f2b701",
                    "specVersion": "2.1",
                    "patternType": "stix",
                    "patternVersion": "2.1",
                    "pattern": "[ipv4-addr:value = '192.0.2.123']",
                    "validFrom": "2026-01-01T00:00:00.000000Z",
                    "value": "192.0.2.123",
                    "name": "192.0.2.123",
                    "sourceData": {"id": "indicator--7f3c2a91", "pattern": "[ipv4-addr:value = '192.0.2.123']"},
                },
            ],
        }
    )
    env = TaxiiAPI(c).objects("c1")
    obj = env.objects[0]
    assert isinstance(obj, StixIndicator)
    assert obj.type == "indicator"
    assert obj.value == "192.0.2.123"
    assert obj.pattern == "[ipv4-addr:value = '192.0.2.123']"
    assert obj.spec_version == "2.1"
    assert obj.pattern_type == "stix"
    assert obj.valid_from == "2026-01-01T00:00:00.000000Z"
    # the originals stay reachable raw
    assert obj["specVersion"] == "2.1"
    assert obj["validFrom"] == "2026-01-01T00:00:00.000000Z"
    assert obj.get("sourceData")["id"] == "indicator--7f3c2a91"


def test_parse_stix_object_snake_case_wins_over_camel():
    # A patched appliance serves snake_case; when both forms arrive the typed
    # snake_case value must win.
    obj = parse_stix_object({"type": "indicator", "specVersion": "9.9", "spec_version": "2.1"})
    assert obj.spec_version == "2.1"


# --------------------------------------------------------------------- audit
def test_audit_activities_builds_filter_body():
    c = FakeClient(post_resp={"content": []})
    AuditAPI(c).activities(operation="login", limit=100, user_id="u1")
    method, endpoint, data, params = c.calls[-1]
    assert endpoint == "/api/gateway/audit/activities"
    assert data == {
        "page": 0,
        "limit": 100,
        "operation": "login",
        "userId": "u1",
    }


def test_audit_count_omits_paging():
    c = FakeClient()
    AuditAPI(c).count()
    assert c.calls[-1][2] == {}
    assert c.calls[-1][1] == "/api/gateway/audit/activities/count"


def test_audit_activities_with_entity_uuid():
    c = FakeClient(post_resp={"content": []})
    AuditAPI(c).activities(entity_uuid="abc-123")
    method, endpoint, data, params = c.calls[-1]
    assert data == {"page": 0, "limit": 10, "entityUuid": "abc-123"}


def test_audit_count_with_entity_uuid():
    c = FakeClient(post_resp={"total": 5})
    AuditAPI(c).count(entity_uuid="abc-123")
    assert c.calls[-1][2] == {"entityUuid": "abc-123"}


def test_audit_disable_ttl_and_operations():
    c = FakeClient()
    AuditAPI(c).disable_ttl()
    assert c.calls[-1][:2] == ("DELETE", "/api/gateway/audit/activities/ttl")
    AuditAPI(c).operations()
    assert c.calls[-1][1] == "/api/gateway/audit/operations"


# ----------------------------------------------------------------- api_users
def test_api_users_create_defaults():
    c = FakeClient(post_resp={"uuid": "u-1"})
    out = ApiKeyUsersAPI(c).create(api_key_validity=365)
    assert out["uuid"] == "u-1"
    assert c.calls[-1][2] == {"type": 9, "status": 1, "api_key_validity": 365}


def test_api_users_get_show_key():
    c = FakeClient(get_resp={"uuid": "u-1"})
    ApiKeyUsersAPI(c).get("u-1", show_api_key=True)
    assert c.calls[-1] == ("GET", "/api/auth/users", {"uuid": "u-1", "show_api_key": "true"})


def test_api_users_revoke_uses_put_operation():
    c = FakeClient()
    ApiKeyUsersAPI(c).revoke("u-1")
    method, endpoint, data = c.calls[-1]
    assert method == "PUT" and endpoint == "/api/auth/users"
    assert data == {"uuid": "u-1", "key_type": "API_KEY", "operation": "REVOKE"}


def test_api_users_reset_validity_includes_days():
    c = FakeClient()
    ApiKeyUsersAPI(c).reset_validity("u-1", 90)
    assert c.calls[-1][2]["operation"] == "RESET_VALIDITY"
    assert c.calls[-1][2]["api_key_validity"] == 90


def test_api_users_regenerate_sends_uppercase_key_type_and_validity():
    # Server requires key_type "API_KEY" (uppercase) AND api_key_validity for a
    # REGENERATE -- both verified live on 7.6.5; a missing validity errors.
    c = FakeClient()
    ApiKeyUsersAPI(c).regenerate("u-1", api_key_validity=1)
    method, endpoint, data = c.calls[-1]
    assert method == "PUT" and endpoint == "/api/auth/users"
    assert data == {
        "uuid": "u-1",
        "key_type": "API_KEY",
        "operation": "REGENERATE",
        "api_key_validity": 1,
    }


def test_api_users_bad_operation_raises():
    with pytest.raises(ValueError):
        ApiKeyUsersAPI(FakeClient()).lifecycle("u-1", "BOGUS")


# ------------------------------------------------------------------ api_keys
class _FakeUsers:
    """Stand-in for ``client.roles`` / ``client.teams`` -- resolves known names
    to fake IRIs and passes IRIs through (mirrors the real
    :class:`~pyfsr.api.roles.RolesAPI` / :class:`~pyfsr.api.teams.TeamsAPI`)."""

    _TEAMS = {"TeamB": "/api/3/teams/t-1"}
    _ROLES = {"Admin": "/api/3/roles/r-1", "Full App Permissions": "/api/3/roles/r-full"}

    def _resolve_roles(self, roles):
        return [self._ROLES.get(r, r) for r in roles]

    def _resolve_teams(self, teams):
        return [self._TEAMS.get(t, t) for t in teams]

    def role_map(self):
        return dict(self._ROLES)

    def list(self):
        from pyfsr.models import Team

        return [Team.model_validate({"name": name, "uuid": "fake"}) for name in self._TEAMS]


def _api_keys_client(*, get_resp=None, post_resp=None, put_resp=None):
    c = FakeClient(get_resp=get_resp, post_resp=post_resp, put_resp=put_resp)
    # api_keys delegates role/team resolution to client.roles / client.teams.
    c.roles = _FakeUsers()
    c.teams = _FakeUsers()
    return c


def test_api_keys_create_resolves_team_names_to_iris():
    c = _api_keys_client(post_resp={"uuid": "k-1"})
    out = ApiKeysAPI(c).create(name="repro-teamb", user_uuid="u-1", teams=["TeamB"])
    assert out["uuid"] == "k-1"
    assert c.calls[-1][:3] == (
        "POST",
        "/api/3/api_keys",
        {"name": "repro-teamb", "userId": "u-1", "teams": ["/api/3/teams/t-1"]},
    )


def test_api_keys_create_passes_iris_through():
    c = _api_keys_client(post_resp={"uuid": "k-1"})
    ApiKeysAPI(c).create(
        name="k",
        user_uuid="u-1",
        roles=["/api/3/roles/r-1"],
        teams=["/api/3/teams/t-1"],
    )
    body = c.calls[-1][2]
    assert body["roles"] == ["/api/3/roles/r-1"]
    assert body["teams"] == ["/api/3/teams/t-1"]


def test_api_keys_create_refuses_without_a_team():
    """A key with no team is 403 on every write, so create() refuses before the POST."""
    c = _api_keys_client(post_resp={"uuid": "k-1"})
    with pytest.raises(ValueError, match="no team"):
        ApiKeysAPI(c).create(name="k", user_uuid="u-1")
    assert not any(call[0] == "POST" for call in c.calls)  # no mutation


def test_api_keys_create_omits_empty_roles_but_posts_team():
    c = _api_keys_client(post_resp={"uuid": "k-1"})
    ApiKeysAPI(c).create(name="k", user_uuid="u-1", teams=["TeamB"])
    body = c.calls[-1][2]
    assert body["name"] == "k" and body["userId"] == "u-1"
    assert "roles" not in body  # empty roles still omitted
    assert body["teams"]  # team is always posted


def test_api_keys_list_unwraps_hydra_members():
    c = _api_keys_client(get_resp={"hydra:member": [{"name": "k1"}, {"name": "k2"}]})
    assert [k["name"] for k in ApiKeysAPI(c).list()] == ["k1", "k2"]


def test_api_keys_get_or_create_reuses_existing_by_name():
    c = _api_keys_client(get_resp={"hydra:member": [{"name": "repro-teamb", "uuid": "k-9"}]})
    binding, created = ApiKeysAPI(c).get_or_create(name="repro-teamb", user_uuid="u-1")
    assert created is False and binding["uuid"] == "k-9"
    assert not any(call[0] == "POST" for call in c.calls)


def test_api_keys_get_or_create_creates_when_absent():
    c = _api_keys_client(
        get_resp={"hydra:member": [{"name": "other"}]},
        post_resp={"uuid": "k-new"},
    )
    binding, created = ApiKeysAPI(c).get_or_create(
        name="repro-teamb",
        user_uuid="u-1",
        teams=["TeamB"],
    )
    assert created is True and binding["uuid"] == "k-new"
    assert c.calls[-1][0] == "POST"


def test_api_keys_update_resolves_and_puts():
    c = _api_keys_client(put_resp={"uuid": "k-1"})
    ApiKeysAPI(c).update("k-1", teams=["TeamB"])
    method, endpoint, data = c.calls[-1]
    assert method == "PUT" and endpoint == "/api/3/api_keys/k-1"
    assert data == {"teams": ["/api/3/teams/t-1"]}


# ------------------------------------------------------------- api_keys.ensure_usable
class _FakeApiUsers:
    """Stand-in for ``client.api_users`` -- records lifecycle calls and serves
    configurable plaintext on ``get(show_api_key=True)``. Returns the
    *unwrapped* user dict (the real :meth:`ApiKeyUsersAPI.get` unwraps the
    ``usersresp`` envelope), with ``api_key.retrievable`` set per case."""

    def __init__(self, create_resp=None, get_resps=None, regen_resp=None):
        self._create = create_resp or {"uuid": "u-1", "api_key": {"key": "plain"}}
        # Sequence of responses returned by successive get() calls.
        self._gets = list(get_resps or [{"api_key": {"key": "plain", "retrievable": True}}])
        # regenerate echoes the fresh plaintext in its response body.
        self._regen = regen_resp if regen_resp is not None else {"uuid": "u-1", "api_key": {"key": "fresh"}}
        self.calls = []  # (op, uuid-ish)

    def create(self, *, api_key_validity, warn_unbound=True):
        self.calls.append(("create", api_key_validity))
        return self._create

    def get(self, uuid, *, show_api_key=False):
        self.calls.append(("get", uuid, show_api_key))
        return self._gets.pop(0) if self._gets else {}

    def regenerate(self, uuid, *, api_key_validity=365, key_type="API_KEY"):
        self.calls.append(("regenerate", uuid, api_key_validity))
        return self._regen


class _FakeAuthConfig:
    def __init__(self, retrievable=True):
        self._retrievable = retrievable
        self.toggled = False

    def is_api_key_retrievable(self):
        return self._retrievable

    def set_api_key_retrievable(self, enabled):
        self.toggled = True
        self._retrievable = bool(enabled)
        return {}


def _ensure_client(*, list_members=None, post_resp=None, put_resp=None, api_users=None, auth_config=None):
    c = _api_keys_client(
        get_resp={"hydra:member": list_members or []},
        post_resp=post_resp or {"uuid": "k-1", "name": "k"},
        put_resp=put_resp or {"uuid": "k-1"},
    )
    c.api_users = api_users or _FakeApiUsers()
    c.auth_config = auth_config or _FakeAuthConfig()
    return c


def test_ensure_usable_creates_user_and_binding_and_reads_plaintext_from_response():
    au = _FakeApiUsers()
    c = _ensure_client(list_members=[], api_users=au)  # no existing binding
    binding, plaintext = ApiKeysAPI(c).ensure_usable(name="k", teams=["TeamB"])
    assert plaintext == "plain"  # straight from the create response
    assert binding["uuid"] == "k-1"
    # Created the api-key user, then bound it with the resolved team IRI.
    assert ("create", 365) in au.calls
    assert c.calls[-1][:3] == (
        "POST",
        "/api/3/api_keys",
        {"name": "k", "userId": "u-1", "teams": ["/api/3/teams/t-1"], "roles": ["/api/3/roles/r-full"]},
    )
    # Plaintext came from the create response -- no show_api_key GET, no regenerate.
    ops = [op for op, *_ in au.calls]
    assert "get" not in ops
    assert "regenerate" not in ops


def test_ensure_usable_reuse_regenerates_and_reads_plaintext_from_response():
    # A reused binding can't recover its original plaintext, so it regenerates
    # and reads the fresh key straight from the regenerate response body.
    au = _FakeApiUsers(regen_resp={"uuid": "u-1", "api_key": {"key": "fresh"}})
    c = _ensure_client(
        list_members=[{"name": "k", "uuid": "k-9", "userId": "u-1"}],
        api_users=au,
    )
    binding, plaintext = ApiKeysAPI(c).ensure_usable(name="k")
    assert plaintext == "fresh"
    ops = [op for op, *_ in au.calls]
    assert ops == ["regenerate"]  # no show_api_key GET round-trips


def test_ensure_usable_reuses_existing_and_reconciles_teams():
    au = _FakeApiUsers(regen_resp={"uuid": "u-1", "api_key": {"key": "fresh"}})
    c = _ensure_client(
        list_members=[{"name": "k", "uuid": "k-9", "userId": "u-1"}],
        api_users=au,
    )
    binding, plaintext = ApiKeysAPI(c).ensure_usable(name="k", teams=["TeamB"])
    assert plaintext == "fresh" and binding["uuid"] == "k-9"
    # Reused binding -> reconcile teams via PUT (no POST create).
    assert not any(call[0] == "POST" for call in c.calls)
    method, endpoint, data = c.calls[-1]
    assert method == "PUT" and endpoint == "/api/3/api_keys/k-9"
    assert data == {"teams": ["/api/3/teams/t-1"], "roles": ["/api/3/roles/r-full"]}


def test_ensure_usable_raises_when_regenerate_response_has_no_plaintext():
    au = _FakeApiUsers(regen_resp={"uuid": "u-1", "api_key": {"key": ""}})
    c = _ensure_client(
        list_members=[{"name": "k", "uuid": "k-9", "userId": "u-1"}],
        api_users=au,
    )
    with pytest.raises(RuntimeError, match="plaintext"):
        ApiKeysAPI(c).ensure_usable(name="k")


def test_ensure_usable_never_toggles_retrievable_mode():
    # The broken-branch trigger on 7.6.5/8.0.0 -- ensure_usable must not touch it.
    ac = _FakeAuthConfig(retrievable=False)
    c = _ensure_client(list_members=[], auth_config=ac)
    ApiKeysAPI(c).ensure_usable(name="k")
    assert ac.toggled is False


def test_ensure_usable_auto_discovers_teams_when_omitted():
    au = _FakeApiUsers()
    c = _ensure_client(list_members=[], api_users=au)
    binding, plaintext = ApiKeysAPI(c).ensure_usable(name="k")  # no teams, no roles
    assert plaintext == "plain"
    # teams auto-discovered: "TeamB" is the only fake team
    body = [call[2] for call in c.calls if call[0] == "POST" and call[1] == "/api/3/api_keys"][0]
    assert body["teams"] == ["/api/3/teams/t-1"]


def test_ensure_usable_auto_assigns_full_app_permissions_when_roles_omitted():
    au = _FakeApiUsers()
    c = _ensure_client(list_members=[], api_users=au)
    binding, plaintext = ApiKeysAPI(c).ensure_usable(name="k", teams=["TeamB"])
    assert plaintext == "plain"
    body = [call[2] for call in c.calls if call[0] == "POST" and call[1] == "/api/3/api_keys"][0]
    assert body["roles"] == ["/api/3/roles/r-full"]  # "Full App Permissions" resolved


def test_ensure_usable_explicit_roles_override_auto_discovery():
    au = _FakeApiUsers()
    c = _ensure_client(list_members=[], api_users=au)
    binding, plaintext = ApiKeysAPI(c).ensure_usable(name="k", teams=["TeamB"], roles=["Admin"])
    body = [call[2] for call in c.calls if call[0] == "POST" and call[1] == "/api/3/api_keys"][0]
    assert body["roles"] == ["/api/3/roles/r-1"]  # "Admin", not "Full App Permissions"


def test_ensure_usable_explicit_teams_override_auto_discovery():
    au = _FakeApiUsers()
    c = _ensure_client(list_members=[], api_users=au)
    binding, plaintext = ApiKeysAPI(c).ensure_usable(name="k", teams=["TeamB"], roles=["Admin"])
    body = [call[2] for call in c.calls if call[0] == "POST" and call[1] == "/api/3/api_keys"][0]
    assert body["teams"] == ["/api/3/teams/t-1"]


# -- wire shapes (real ApiKeyUsersAPI.get + _api_key_plaintext via FakeClient) --
def test_api_users_get_unwraps_usersresp_envelope():
    c = FakeClient(get_resp={"usersresp": [{"uuid": "u-1", "user_type": 9}]})
    c.api_users = ApiKeyUsersAPI(c)
    u = c.api_users.get("u-1", show_api_key=True)
    # Unwrapped + parsed into an ApiKeyUser (not the {"usersresp": [...]} envelope).
    assert isinstance(u, ApiKeyUser)
    assert u["uuid"] == "u-1" and u.user_type == 9
    assert "usersresp" not in u


def test_api_key_plaintext_returns_key_when_retrievable():
    c = FakeClient(get_resp={"usersresp": [{"api_key": {"key": "plainkey", "retrievable": True}}]})
    c.api_users = ApiKeyUsersAPI(c)
    assert _api_key_plaintext(c, "u-1") == "plainkey"


def test_api_key_plaintext_none_when_masked_even_though_key_nonempty():
    # A masked key is non-empty ("xxxx…d517") but retrievable=False → unrecoverable.
    c = FakeClient(get_resp={"usersresp": [{"api_key": {"key": "xxxxxxxxd517", "retrievable": False}}]})
    c.api_users = ApiKeyUsersAPI(c)
    assert _api_key_plaintext(c, "u-1") is None


# -------------------------------------------------------------------- system
_LICENSE_DETAILS = {
    "expired": False,
    "edition": "MT",
    "product_name": "FortiSOAR",
    "nodes": {
        "3e6b0f8f1234567890abcdef12345678": {
            "details": {
                "serial_no": "FSRVMTEST260001",
                "edition": "MT",
            },
            "node": {
                "nodeId": "3e6b0f8f1234567890abcdef12345678",
                "status": "active",
                "role": "primary",
                "nodeMetadata": {"mode": "operational", "fsrVersion": "8.0.0-6034"},
            },
        },
    },
}


def test_system_license_identity_reads_serial_and_node():
    """license_identity() returns a typed LicenseIdentity -- the serial is the
    one value that survives URL/port/proxy changes, which is why catalog
    provenance stamping prefers it."""
    c = FakeClient(get_resp=_LICENSE_DETAILS)
    ident = SystemAPI(c).license_identity()
    assert c.calls[-1][1] == "/api/auth/license"
    assert c.calls[-1][2] == {"param": "license_details"}
    assert ident.serial_no == "FSRVMTEST260001"
    assert ident.node_id == "3e6b0f8f1234567890abcdef12345678"
    assert ident.edition == "MT"
    assert ident.product_name == "FortiSOAR"
    assert ident.fsr_version == "8.0.0-6034"


def test_system_license_identity_prefers_the_primary_node_on_clusters():
    nodes = {
        "secondary-node": {
            "details": {"serial_no": "SECONDARY-SERIAL"},
            "node": {"nodeId": "secondary-node", "role": "secondary"},
        },
        "primary-node": {
            "details": {"serial_no": "PRIMARY-SERIAL"},
            "node": {"nodeId": "primary-node", "role": "primary"},
        },
    }
    c = FakeClient(get_resp={**_LICENSE_DETAILS, "nodes": nodes})
    assert SystemAPI(c).license_identity().serial_no == "PRIMARY-SERIAL"


def test_system_license_identity_tolerates_a_missing_payload():
    c = FakeClient(get_resp="not a dict")
    ident = SystemAPI(c).license_identity()
    assert isinstance(ident, LicenseIdentity)
    assert (ident.serial_no, ident.node_id, ident.edition, ident.product_name, ident.fsr_version) == (None,) * 5


def test_system_simple_gets():
    class _Routed(FakeClient):
        def get(self, endpoint, params=None, **kw):
            self.calls.append(("GET", endpoint, params))
            if endpoint == "/api/auth/cluster/health":
                return [{"node_id": "n1", "node_name": "node-1", "status": "green"}]
            if endpoint == "/api/permissions/current":
                return {"alerts": {"read": True, "create": True}}
            return {"ok": True, "version": "8.0.0", "productType": "FortiSOAR Enterprise"}

    c = _Routed()
    s = SystemAPI(c)
    v = s.version()
    assert c.calls[-1][1] == "/api/version"
    assert isinstance(v, VersionInfo) and v.version == "8.0.0"
    perms = s.permissions()
    assert c.calls[-1][1] == "/api/permissions/current"
    assert isinstance(perms, PermissionMap) and perms["alerts"]["read"] is True
    fa = s.feature_access()
    assert c.calls[-1][1] == "/api/product/feature-access"
    assert isinstance(fa, FeatureAccess) and fa.product_type == "FortiSOAR Enterprise"
    health = s.cluster_health()
    assert c.calls[-1][1] == "/api/auth/cluster/health"
    assert isinstance(health, list) and isinstance(health[0], ClusterNodeHealth)
    assert health[0].status == "green"


def test_system_deploy_license_public_action():
    c = FakeClient()
    SystemAPI(c).deploy_license_public("KEY-123", node_id="n1")
    assert c.calls[-1][1] == "/api/public/license"
    assert c.calls[-1][2] == {"action": "deploy_license", "license_key": "KEY-123", "nodeId": "n1"}


# -------------------------------------------------------------------- search
def test_search_normalizes_string_q_to_list():
    # The controller requires q as an ARRAY (a bare string 400s with a PHP
    # TypeError), so the client always sends the list form.
    c = FakeClient(post_resp={"totalItems": 0, "results": [], "context_code": 200})
    SearchAPI(c).search("8.8.8.8", index=["alerts"], size=10)
    method, endpoint, data, params = c.calls[-1]
    assert endpoint == "/api/search"
    assert data == {"q": ["8.8.8.8"], "index": ["alerts"], "size": 10}


def test_search_accepts_term_list_verbatim():
    c = FakeClient(post_resp={"totalItems": 0, "results": [], "context_code": 200})
    SearchAPI(c).search(["malware", "ransomware"], index=["alerts", "incidents"])
    method, endpoint, data, params = c.calls[-1]
    assert data == {"q": ["malware", "ransomware"], "index": ["alerts", "incidents"]}


def test_search_rejects_empty_terms():
    # Mirrors the server 400 for an empty q list.
    with pytest.raises(ValueError):
        SearchAPI(FakeClient()).search([], index=["alerts"])
    with pytest.raises(ValueError):
        SearchAPI(FakeClient()).search("", index=["alerts"])


def test_search_api_instance_is_callable():
    # client.search("term", index=[...]) -- the alias for .search().
    c = FakeClient(post_resp={"totalItems": 0, "results": [], "context_code": 200})
    SearchAPI(c)("8.8.8.8", index=["alerts"])
    assert c.calls[-1] == ("POST", "/api/search", {"q": ["8.8.8.8"], "index": ["alerts"]}, None)


def test_search_missing_index_raises_helpful_error():
    # The server's 400 for a missing index is cryptic; the client explains
    # what an index IS (module api names) before the call is ever sent.
    with pytest.raises(ValueError, match="module api names"):
        SearchAPI(FakeClient()).search("malware")


def test_search_passes_search_type_through():
    c = FakeClient(post_resp={"totalItems": 0, "results": [], "context_code": 200})
    SearchAPI(c).search("malware", index=["alerts"], search_type="phrase_prefix")
    assert c.calls[-1][2]["searchType"] == "phrase_prefix"


_SEARCH_HITS = {
    "totalItems": 2,
    "context_code": 200,
    "results": [
        {
            "_index": "cyops_alerts",
            "_id": "a-1",
            "_score": 9.0,
            "_source": {"@id": "/api/3/alerts/a-1", "displayName": "A"},
        },
        {
            "_index": "cyops_incidents",
            "_id": "i-1",
            "_score": 8.0,
            "_source": {"@id": "/api/3/incidents/i-1", "displayName": "I"},
        },
    ],
}


def test_search_hydrates_hits_into_records_by_default():
    # Default: each hit's @id is fetched via the module's RecordSet.get_many
    # and the response becomes a GlobalSearchResult.
    rec = object()
    c = FakeClient(post_resp=_SEARCH_HITS, get_many_resp=rec)
    result = SearchAPI(c).search("malware", index=["alerts", "incidents"])
    assert isinstance(result, GlobalSearchResult)
    assert result.total == 2
    assert result.records == [rec, rec]  # hit order preserved across modules
    assert result.hits == _SEARCH_HITS["results"]
    assert result.skipped == 0
    assert result.raw is _SEARCH_HITS
    # one fan-out per module, refs are the hit IRIs
    assert c.get_many_calls == [
        ("alerts", ("/api/3/alerts/a-1",)),
        ("incidents", ("/api/3/incidents/i-1",)),
    ]
    assert list(result) == result.records and len(result) == 2


def test_search_hydration_skips_unresolvable_hits():
    # A stale hit (deleted since indexing / not visible) slots as None in
    # get_many -- it is dropped from .records but stays in .hits.
    raw = {
        "totalItems": 2,
        "context_code": 200,
        "results": [
            {"_index": "cyops_alerts", "_id": "a-1", "_score": 9.0, "_source": {"@id": "/api/3/alerts/a-1"}},
            {"_index": "cyops_alerts", "_id": "a-2", "_score": 8.0, "_source": {"@id": "/api/3/alerts/a-2"}},
        ],
    }
    rec = object()
    c = FakeClient(post_resp=raw, get_many_resp=[None, rec])
    result = SearchAPI(c).search("malware", index=["alerts"])
    assert result.records == [rec]  # stale hit dropped, hit order kept
    assert result.skipped == 1
    assert len(result.hits) == 2
    assert c.get_many_calls == [("alerts", ("/api/3/alerts/a-1", "/api/3/alerts/a-2"))]


def test_search_hydration_falls_back_to_index_and_id():
    # A hit without _source.@id is hydrated via _index (cyops_ prefix
    # stripped) + _id.
    raw = {
        "totalItems": 1,
        "context_code": 200,
        "results": [
            {
                "_index": "cyops_incidents",
                "_id": "i-9",
                "_score": 1.0,
                "_source": {"uuid": "i-9", "displayName": "no iri"},
            },
        ],
    }
    rec = object()
    c = FakeClient(post_resp=raw, get_many_resp=rec)
    result = SearchAPI(c).search("x", index=["incidents"])
    assert result.records == [rec]
    assert c.get_many_calls == [("incidents", ("/api/3/incidents/i-9",))]


def test_search_hydrate_false_returns_the_same_type_without_fan_out():
    # hydrate=False is the no-fan-out opt-out: same GlobalSearchResult type, raw hits and envelope kept.
    c = FakeClient(post_resp=_SEARCH_HITS, get_many_resp=object())
    result = SearchAPI(c).search("malware", index=["alerts"], hydrate=False)
    assert isinstance(result, GlobalSearchResult)
    assert result.records == []
    assert result.skipped == 0
    assert result.total == 2
    assert result.hits == _SEARCH_HITS["results"]
    assert result.raw is _SEARCH_HITS
    assert c.get_many_calls == []


def test_search_run_persisted_replays_the_saved_body():
    # There is no "run saved query" route: load the query, post its body.
    saved = {"query": {"logic": "AND", "filters": [{"field": "name", "operator": "eq", "value": "x"}]}}
    c = FakeClient(get_resp=saved)
    SearchAPI(c).run_persisted("alerts", "q-1", limit=50, orderby="-name")
    assert c.calls[0][:2] == ("GET", "/api/3/user_queries/q-1")
    method, endpoint, data, params = c.calls[-1]
    assert endpoint == "/api/query/alerts"
    assert data["filters"] == saved["query"]["filters"]
    assert data["sort"] == [{"field": "name", "direction": "DESC"}]
    assert params == {"$limit": 50}


def test_search_run_persisted_falls_back_to_system_queries():
    from pyfsr.exceptions import ResourceNotFoundError

    class Client(FakeClient):
        def get(self, endpoint, params=None, **kw):
            self.calls.append(("GET", endpoint, params))
            if "user_queries" in endpoint:
                raise ResourceNotFoundError("not found")
            return {"query": {"logic": "AND", "filters": []}}

    c = Client()
    SearchAPI(c).run_persisted("threat_intel_feeds", "ds-1")
    assert [call[1] for call in c.calls] == [
        "/api/3/user_queries/ds-1",
        "/api/3/system_queries/ds-1",
        "/api/query/threat_intel_feeds",
    ]


def test_search_query_related_always_sends_logic_and_filters():
    c = FakeClient()
    SearchAPI(c).query_related("alerts", "a-1", "indicators", limit=5)
    assert c.calls[-1] == ("POST", "/api/query/alerts/a-1/indicators", {"logic": "AND", "filters": []}, {"$limit": 5})
