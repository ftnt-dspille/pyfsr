"""Additional workflow-collection coverage: resolution, import validation,
file import, exists(), make-public, and the YAML source helper."""

import pytest

from pyfsr.api.workflow_collections import WorkflowCollectionsAPI, _read_yaml_source
from pyfsr.exceptions import ResourceNotFoundError


class RecordingClient:
    def __init__(self, responses=None, get_raises=False):
        self.calls = []
        self.responses = responses or {}
        self.get_raises = get_raises

    def get(self, endpoint, params=None, **kw):
        self.calls.append(("GET", endpoint, params))
        if self.get_raises:
            raise RuntimeError("boom")
        if endpoint in self.responses:
            return self.responses[endpoint]
        return {"hydra:member": [], "hydra:totalItems": 0}

    def post(self, endpoint, data=None, params=None, **kw):
        self.calls.append(("POST", endpoint, data))
        return {"ok": True}

    def put(self, endpoint, data=None, params=None, **kw):
        self.calls.append(("PUT", endpoint, data))
        return {"ok": True}

    def delete(self, endpoint, params=None, **kw):
        self.calls.append(("DELETE", endpoint, params))


UUID = "46a177c6-200c-425a-b16d-c52ebb915d6b"


# -- _resolve_collection -----------------------------------------------------
def test_resolve_by_uuid_fetches_directly():
    c = RecordingClient(responses={f"/api/3/workflow_collections/{UUID}": {"uuid": UUID, "name": "Pack"}})
    a = WorkflowCollectionsAPI(c)
    coll = a._resolve_collection(UUID)
    assert coll["uuid"] == UUID


def test_resolve_by_name_matches_single():
    """Name resolution is two cheap calls, not one huge one.

    Listing with `$relationships=true` inlines every workflow of every
    collection so that all but one can be discarded -- on a box with 209
    collections that is 105-240s against a 30s read timeout. So the name is
    matched against a relationship-free listing, then the single collection is
    fetched with relationships, exactly as the uuid branch does.
    """
    c = RecordingClient(
        responses={
            "/api/3/workflow_collections": {"hydra:member": [{"uuid": "c-1", "name": "Pack"}]},
            "/api/3/workflow_collections/c-1": {"uuid": "c-1", "name": "Pack", "workflows": []},
        }
    )
    a = WorkflowCollectionsAPI(c)
    assert a._resolve_collection("Pack")["uuid"] == "c-1"

    listing = [call for call in c.calls if call[1] == "/api/3/workflow_collections"]
    assert listing, c.calls
    assert "$relationships" not in (listing[0][2] or {}), "the name listing must not expand relationships"
    # The detail fetch is what carries `workflows` back to the caller.
    assert any(
        call[1] == "/api/3/workflow_collections/c-1" and (call[2] or {}).get("$relationships") == "true"
        for call in c.calls
    ), c.calls


def test_resolve_by_name_not_found_raises():
    a = WorkflowCollectionsAPI(RecordingClient())
    with pytest.raises(ResourceNotFoundError):
        a._resolve_collection("Nope")


def test_resolve_by_name_ambiguous_raises():
    members = [{"uuid": "c-1", "name": "P"}, {"uuid": "c-2", "name": "P"}]
    dupes = {"/api/3/workflow_collections": {"hydra:member": members}}
    a = WorkflowCollectionsAPI(RecordingClient(responses=dupes))
    with pytest.raises(ValueError, match="disambiguate"):
        a._resolve_collection("P")


def test_resolve_empty_string_raises():
    a = WorkflowCollectionsAPI(RecordingClient())
    with pytest.raises(ValueError):
        a._resolve_collection("  ")


# -- import_export validation ------------------------------------------------
def test_import_export_rejects_non_dict():
    a = WorkflowCollectionsAPI(RecordingClient())
    with pytest.raises(ValueError, match="export envelope"):
        a.import_export(["not", "a", "dict"])


def test_import_export_requires_data_key():
    a = WorkflowCollectionsAPI(RecordingClient())
    with pytest.raises(ValueError, match="'data' key"):
        a.import_export({"type": "workflow_collections"})


# -- import_from_file --------------------------------------------------------
def test_import_from_file_missing_raises():
    a = WorkflowCollectionsAPI(RecordingClient())
    with pytest.raises(FileNotFoundError):
        a.import_from_file("/nope/export.json")


def test_import_from_file_invalid_json_raises(tmp_path):
    f = tmp_path / "bad.json"
    f.write_text("{not json")
    a = WorkflowCollectionsAPI(RecordingClient())
    with pytest.raises(ValueError, match="not valid JSON"):
        a.import_from_file(f)


def test_import_from_file_valid_imports(tmp_path):
    f = tmp_path / "export.json"
    f.write_text('{"type": "workflow_collections", "data": [{"uuid": "c-1", "name": "Pack"}]}')
    c = RecordingClient()
    WorkflowCollectionsAPI(c).import_from_file(f)
    assert c.calls[-1] == ("POST", "/api/3/workflow_collections", {"uuid": "c-1", "name": "Pack"})


# -- exists() ----------------------------------------------------------------
def test_exists_rejects_bad_uuid():
    a = WorkflowCollectionsAPI(RecordingClient())
    with pytest.raises(ValueError):
        a.exists("not-a-uuid")


def test_exists_true_when_get_succeeds():
    c = RecordingClient(responses={f"/api/3/workflow_collections/{UUID}": {"uuid": UUID}})
    assert WorkflowCollectionsAPI(c).exists(UUID) is True


def test_exists_false_when_get_raises():
    assert WorkflowCollectionsAPI(RecordingClient(get_raises=True)).exists(UUID) is False


# -- _make_playbooks_public (via replace import) -----------------------------
def test_replace_makes_private_playbooks_public_before_delete():
    detail = {
        "uuid": UUID,
        "name": "Pack",
        "workflows": [
            {"uuid": "wf-priv", "isPrivate": True},
            {"uuid": "wf-pub", "isPrivate": False},
            {"isPrivate": True},  # no uuid -- skipped
        ],
    }
    c = RecordingClient(responses={f"/api/3/workflow_collections/{UUID}": detail})
    a = WorkflowCollectionsAPI(c)
    a.import_export({"type": "workflow_collections", "data": [{"uuid": UUID, "name": "Pack"}]}, replace=True)
    # only the private workflow with a uuid gets a PUT flipping isPrivate False
    puts = [call for call in c.calls if call[0] == "PUT"]
    assert puts == [("PUT", "/api/3/workflows/wf-priv", {"isPrivate": False, "owners": []})]


def test_make_public_swallows_get_failure():
    a = WorkflowCollectionsAPI(RecordingClient(get_raises=True))
    # should not raise even though the detail GET fails
    a._make_playbooks_public(UUID)


def test_make_public_swallows_put_failure():
    detail = {"uuid": UUID, "workflows": [{"uuid": "wf-priv", "isPrivate": True}]}

    class PutFailsClient(RecordingClient):
        def put(self, endpoint, data=None, params=None, **kw):
            raise RuntimeError("put denied")

    c = PutFailsClient(responses={f"/api/3/workflow_collections/{UUID}": detail})
    # best-effort: the failing PUT is swallowed, no exception propagates
    WorkflowCollectionsAPI(c)._make_playbooks_public(UUID)


def test_replace_skips_delete_when_collection_absent():
    # uuid present in the export but not on the appliance: exists()->False, no delete
    c = RecordingClient()
    a = WorkflowCollectionsAPI(c)
    a.exists = lambda uuid: False
    a.list = lambda **kw: [{"uuid": "other", "name": "Other"}]
    a.import_export({"type": "workflow_collections", "data": [{"uuid": UUID, "name": "Pack"}]}, replace=True)
    assert not any(call[0] == "DELETE" for call in c.calls)
    assert c.calls[-1][0] == "POST"


def test_replace_deletes_same_name_collection_with_other_uuid():
    # a UI import gives the collection a new uuid; replace must still clear it by name
    c = RecordingClient()
    a = WorkflowCollectionsAPI(c)
    a.exists = lambda uuid: False
    a.list = lambda **kw: [{"uuid": "ui-imported", "name": "Pack"}]
    deleted = []
    a._make_playbooks_public = lambda uuid: None
    a.delete = deleted.append
    a.import_export({"type": "workflow_collections", "data": [{"uuid": UUID, "name": "Pack"}]}, replace=True)
    assert deleted == ["ui-imported"]
    assert c.calls[-1][0] == "POST"


# -- export_to_yaml / import_from_yaml (compiler mocked) ---------------------
def test_export_to_yaml_decompiles_resolved_collection(monkeypatch):
    import pyfsr.authoring as authoring

    captured = {}

    def fake_decompile(envelope, client=None, db_path=None):
        captured["envelope"] = envelope
        return "name: Pack\n"

    monkeypatch.setattr(authoring, "decompile_playbook_yaml", fake_decompile)
    c = RecordingClient(responses={f"/api/3/workflow_collections/{UUID}": {"uuid": UUID, "name": "Pack"}})
    out = WorkflowCollectionsAPI(c).export_to_yaml(UUID)
    assert out == "name: Pack\n"
    assert captured["envelope"]["type"] == "workflow_collections"
    assert captured["envelope"]["data"][0]["uuid"] == UUID


def test_import_from_yaml_strict_warnings_blocks(monkeypatch):
    a = WorkflowCollectionsAPI(RecordingClient())

    class FakeResult:
        blocking = []
        warnings = ["w1"]
        fsr_json = {"type": "workflow_collections", "data": []}

    monkeypatch.setattr(a, "compile_yaml", lambda *args, **kw: FakeResult())
    monkeypatch.setattr("pyfsr.authoring.format_diagnostic", lambda d: str(d))
    with pytest.raises(ValueError, match="failed to compile"):
        a.import_from_yaml("name: x\n", strict_warnings=True)


# -- _read_yaml_source -------------------------------------------------------
def test_read_yaml_from_path_object(tmp_path):
    f = tmp_path / "pb.yaml"
    f.write_text("name: x\n")
    assert _read_yaml_source(f) == "name: x\n"


def test_read_yaml_from_yaml_path_string(tmp_path):
    f = tmp_path / "pb.yaml"
    f.write_text("name: y\n")
    assert _read_yaml_source(str(f)) == "name: y\n"


def test_read_yaml_missing_path_string_raises():
    with pytest.raises(FileNotFoundError):
        _read_yaml_source("/nope/pb.yaml")


def test_read_yaml_raw_text_returned_as_is():
    raw = "name: z\nsteps: []\n"
    assert _read_yaml_source(raw) == raw


def test_read_yaml_bad_type_raises():
    with pytest.raises(TypeError):
        _read_yaml_source(123)


def _build_bundle_zip(tmp_path):
    """Minimal UI-export zip: one collection + one custom module definition."""
    import json
    import zipfile

    root = tmp_path / "Bundle"
    coll = root / "playbooks" / "Coll"
    coll.mkdir(parents=True)
    (coll / "collection.metadata.json").write_text(json.dumps({"uuid": "c-1", "name": "Coll"}))
    (coll / "pb1.json").write_text(json.dumps({"name": "PB1"}))
    mod = root / "modules" / "scenario"
    mod.mkdir(parents=True)
    (mod / "mmd.json").write_text(json.dumps({"type": "scenario", "attributes": []}))
    zip_path = tmp_path / "bundle.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        for p in root.rglob("*"):
            if p.is_file():
                zf.write(p, p.relative_to(tmp_path))
    return zip_path


class _FakeModulesAdmin:
    def __init__(self):
        self.calls = []

    def get_or_create_module_from_metadata(self, mmd, **kw):
        self.calls.append(mmd)
        return {"type": mmd["type"]}, True


def test_import_export_zip_create_modules_true(tmp_path, monkeypatch):
    zip_path = _build_bundle_zip(tmp_path)
    c = RecordingClient()
    c.modules_admin = _FakeModulesAdmin()
    a = WorkflowCollectionsAPI(c)
    monkeypatch.setattr(a, "import_export", lambda envelope, **k: [{"name": "Coll", "uuid": "c-1"}])

    res = a.import_export_zip(zip_path, create_modules=True, create_records=False)

    assert res["modules_created"] == ["scenario"]
    assert c.modules_admin.calls[0]["type"] == "scenario"


def test_import_export_zip_create_modules_default_off(tmp_path, monkeypatch):
    zip_path = _build_bundle_zip(tmp_path)
    c = RecordingClient()
    c.modules_admin = _FakeModulesAdmin()
    a = WorkflowCollectionsAPI(c)
    monkeypatch.setattr(a, "import_export", lambda envelope, **k: [])

    res = a.import_export_zip(zip_path, create_records=False)  # create_modules defaults False

    assert res["modules_created"] == []
    assert c.modules_admin.calls == []


def _build_module_only_zip(tmp_path):
    """Export-Wizard-style bundle with a module + record but NO playbooks/ dir."""
    import json
    import zipfile

    root = tmp_path / "Backup"
    mod = root / "modules" / "scenario"
    mod.mkdir(parents=True)
    (mod / "mmd.json").write_text(json.dumps({"type": "scenario", "attributes": []}))
    recs = root / "records" / "scenario"
    recs.mkdir(parents=True)
    (recs / "r.json").write_text(json.dumps([{"name": "demo-1"}]))
    zip_path = tmp_path / "backup.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        for p in root.rglob("*"):
            if p.is_file():
                zf.write(p, p.relative_to(tmp_path))
    return zip_path


def test_import_export_zip_module_only_no_playbooks(tmp_path):
    """A module/record-only bundle imports without a playbooks/ dir (no raise)."""
    zip_path = _build_module_only_zip(tmp_path)
    c = RecordingClient()
    c.modules_admin = _FakeModulesAdmin()
    a = WorkflowCollectionsAPI(c)

    res = a.import_export_zip(zip_path, create_modules=True, create_records=False)

    assert res["collections"] == []  # nothing to import, no error
    assert res["modules_created"] == ["scenario"]


# -- deploy(): non-destructive, ownership pre-flight -------------------------
class _DeployClient(RecordingClient):
    """Adds the surface deploy() touches: query members + a playbooks stub."""

    def __init__(self, query_members):
        super().__init__()
        self._query_members = query_members

        class _PB:
            def __init__(self, parent):
                self.parent = parent
                self.upserted = None

            def upsert_playbooks(self, rows):
                self.upserted = rows
                return {"created": [r["uuid"] for r in rows], "updated": []}

            def delete(self, uuid, hard=True):
                self.parent.calls.append(("PB_DELETE", uuid, hard))

        self.playbooks = _PB(self)

    def post(self, endpoint, data=None, params=None, **kw):
        self.calls.append(("POST", endpoint, data))
        if endpoint == "/api/query/workflows":
            return {"hydra:member": self._query_members, "hydra:totalItems": len(self._query_members)}
        return {"ok": True}


def test_deploy_aborts_when_uuid_lives_in_another_collection():
    """The exact fault that could wipe a collection under replace=True: a workflow
    uuid already living in a DIFFERENT collection must abort BEFORE any change."""
    wf_uuid = "11111111-1111-1111-1111-111111111111"
    envelope = {
        "type": "workflow_collections",
        "data": [
            {
                "uuid": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
                "name": "Target Coll",
                "workflows": [{"uuid": wf_uuid, "name": "Shared WF", "steps": []}],
            }
        ],
    }
    # the box says that workflow lives in some OTHER collection
    c = _DeployClient(
        query_members=[
            {
                "uuid": wf_uuid,
                "name": "Shared WF",
                "collection": "/api/3/workflow_collections/bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
            }
        ]
    )
    a = WorkflowCollectionsAPI(c)
    with pytest.raises(ValueError, match="DIFFERENT collection"):
        a.deploy(envelope)
    # nothing was upserted or deleted
    assert a.client.playbooks.upserted is None


def test_deploy_upserts_in_place_and_never_hard_deletes(tmp_path):
    """A clean deploy upserts workflows in place and writes a backup; it never
    calls the destructive collection delete."""
    wf_uuid = "22222222-2222-2222-2222-222222222222"
    col_uuid = "cccccccc-cccc-cccc-cccc-cccccccccccc"
    envelope = {
        "type": "workflow_collections",
        "data": [
            {
                "uuid": col_uuid,
                "name": "Fresh Coll",
                "workflows": [{"uuid": wf_uuid, "name": "New WF", "steps": []}],
            }
        ],
    }
    # no live rows -> nothing owned elsewhere; collection resolves as absent (fresh create)
    c = _DeployClient(query_members=[])
    a = WorkflowCollectionsAPI(c)
    rep = a.deploy(envelope, backup_dir=str(tmp_path))
    assert rep["created"] == [wf_uuid]
    assert a.client.playbooks.upserted[0]["uuid"] == wf_uuid
    # the collection was never hard-deleted
    assert not any(call[0] == "DELETE" for call in c.calls)


def test_deploy_blocks_only_when_box_has_steps_the_yaml_lacks():
    """Directional guard: YAML-ahead (our new step) deploys fine; box-ahead (the
    live playbook has a step our YAML lacks) fails closed -- upsert would delete
    it -- unless overwrite_changed=True."""
    wf_uuid = "33333333-3333-3333-3333-333333333333"
    col_uuid = "dddddddd-dddd-dddd-dddd-dddddddddddd"

    def _client(live_steps):
        live_coll = {
            "uuid": col_uuid,
            "name": "Drift Coll",
            "workflows": [{"uuid": wf_uuid, "name": "Drift WF", "steps": live_steps}],
        }

        class _C(_DeployClient):
            def get(self, endpoint, params=None, **kw):
                self.calls.append(("GET", endpoint, params))
                if endpoint.endswith(col_uuid):
                    return live_coll
                return super().get(endpoint, params=params, **kw)

        c = _C(
            query_members=[
                {"uuid": wf_uuid, "name": "Drift WF", "collection": f"/api/3/workflow_collections/{col_uuid}"}
            ]
        )
        c.responses["/api/3/workflow_collections"] = {"hydra:member": [{"uuid": col_uuid, "name": "Drift Coll"}]}
        return c

    # local source has steps A + B (B is our new update the box lacks)
    local_wf = {
        "uuid": wf_uuid,
        "name": "Drift WF",
        "steps": [
            {"uuid": "s1", "name": "A", "stepType": "t", "arguments": {}},
            {"uuid": "s2", "name": "B", "stepType": "t", "arguments": {}},
        ],
    }
    envelope = {
        "type": "workflow_collections",
        "data": [{"uuid": col_uuid, "name": "Drift Coll", "workflows": [local_wf]}],
    }

    # YAML-ahead: box has only A -> our extra step B deploys fine (no block)
    a = WorkflowCollectionsAPI(_client([{"uuid": "s1", "name": "A", "stepType": "t", "arguments": {}}]))
    rep = a.deploy(envelope)
    assert rep["diverged"] == {}
    assert a.client.playbooks.upserted[0]["uuid"] == wf_uuid

    # box-ahead: box has A + Z (Z not in YAML) -> deploying would delete Z -> block
    a2 = WorkflowCollectionsAPI(
        _client(
            [
                {"uuid": "s1", "name": "A", "stepType": "t", "arguments": {}},
                {"uuid": "sZ", "name": "Z-live-edit", "stepType": "t", "arguments": {}},
            ]
        )
    )
    with pytest.raises(ValueError, match="box-only step|has STEPS that"):
        a2.deploy(envelope)
    assert a2.client.playbooks.upserted is None  # nothing written

    # with overwrite_changed=True it proceeds (Z will be deleted)
    a3 = WorkflowCollectionsAPI(
        _client(
            [
                {"uuid": "s1", "name": "A", "stepType": "t", "arguments": {}},
                {"uuid": "sZ", "name": "Z-live-edit", "stepType": "t", "arguments": {}},
            ]
        )
    )
    rep3 = a3.deploy(envelope, overwrite_changed=True)
    assert "Drift WF" in rep3["diverged"]
    assert a3.client.playbooks.upserted[0]["uuid"] == wf_uuid


# -- _wf_fingerprint: a round-tripped workflow must not read as changed ------
def test_fingerprint_ignores_how_the_box_returns_the_same_definition():
    """A $relationships read inlines stepType as an object and stores an empty
    JSON object as [] -- neither is a change to the playbook."""
    from pyfsr.api.workflow_collections import _wf_fingerprint

    st = "04d0cf46-b6a8-42c4-8683-60a7eaa69e8f"
    local = {
        "name": "PB",
        "isActive": True,
        "steps": [{"name": "A", "stepType": f"/api/3/workflow_step_types/{st}", "arguments": {"params": {}}}],
    }
    live = {
        "name": "PB",
        "isActive": True,
        "steps": [
            {
                "name": "A",
                "stepType": {"@id": f"/api/3/workflow_step_types/{st}", "uuid": st},
                "arguments": {"params": []},
            }
        ],
    }
    assert _wf_fingerprint(local) == _wf_fingerprint(live)
    live["steps"][0]["arguments"] = {"params": {"x": 1}}
    assert _wf_fingerprint(local) != _wf_fingerprint(live)


def test_deploy_adopts_a_live_stub_collection_owning_the_uuid():
    """A bare upsert_playbooks leaves an auto-created "Imported collection
    <uuid8>" stub owning the envelope uuid (live-verified on 8.0.0). deploy()
    must adopt and rename that stub, not POST a duplicate (which 409s)."""
    wf_uuid = "33333333-3333-3333-3333-333333333333"
    col_uuid = "dddddddd-dddd-dddd-dddd-dddddddddddd"
    envelope = {
        "type": "workflow_collections",
        "data": [
            {
                "uuid": col_uuid,
                "name": "Agent Lab",
                "workflows": [{"uuid": wf_uuid, "name": "WF", "steps": []}],
            }
        ],
    }
    c = _DeployClient(query_members=[])
    # name search finds nothing, but GET by the envelope uuid returns the stub
    c.responses[f"/api/3/workflow_collections/{col_uuid}"] = {
        "uuid": col_uuid,
        "name": f"Imported collection {col_uuid[:8]}",
        "workflows": [],
    }
    a = WorkflowCollectionsAPI(c)
    rep = a.deploy(envelope)
    assert rep["created"] == [wf_uuid]
    # the stub was renamed to the envelope name...
    renames = [call for call in c.calls if call[0] == "PUT" and call[1].endswith(col_uuid)]
    assert renames and renames[0][2].get("name") == "Agent Lab"
    # ...and no duplicate collection was POSTed
    assert not any(call[0] == "POST" and call[1] == "/api/3/workflow_collections" for call in c.calls)


def _writes(c):
    """Calls that change the box (reads through POST /api/query do not count)."""
    return [
        call
        for call in c.calls
        if call[0] in ("PUT", "DELETE") or (call[0] == "POST" and not str(call[1]).startswith("/api/query"))
    ]


def _uuid_owner_case(live):
    wf_uuid = "33333333-3333-3333-3333-333333333333"
    col_uuid = "dddddddd-dddd-dddd-dddd-dddddddddddd"
    envelope = {
        "type": "workflow_collections",
        "data": [{"uuid": col_uuid, "name": "Agent Lab", "workflows": [{"uuid": wf_uuid, "name": "WF", "steps": []}]}],
    }
    c = _DeployClient(query_members=[])
    c.responses[f"/api/3/workflow_collections/{col_uuid}"] = {"uuid": col_uuid, **live(col_uuid)}
    return c, envelope, col_uuid


def test_deploy_refuses_to_adopt_a_named_collection_owning_the_uuid():
    """A collection with a real name is someone's, not the import stub."""
    c, env, col_uuid = _uuid_owner_case(lambda u: {"name": "Customer Playbooks", "workflows": []})
    with pytest.raises(ValueError, match=col_uuid):
        WorkflowCollectionsAPI(c).deploy(env)
    assert not _writes(c)


def test_deploy_refuses_a_stub_holding_other_workflows():
    c, env, col_uuid = _uuid_owner_case(
        lambda u: {
            "name": f"Imported collection {u[:8]}",
            "workflows": [{"uuid": "44444444-4444-4444-4444-444444444444", "name": "Other"}],
        }
    )
    with pytest.raises(ValueError, match="not in this source"):
        WorkflowCollectionsAPI(c).deploy(env, prune=True)
    assert not _writes(c)


def test_deploy_dry_run_reports_the_rename_without_doing_it():
    c, env, col_uuid = _uuid_owner_case(lambda u: {"name": f"Imported collection {u[:8]}", "workflows": []})
    rep = WorkflowCollectionsAPI(c).deploy(env, dry_run=True)
    assert rep["rename"] == {"from": f"Imported collection {col_uuid[:8]}", "to": "Agent Lab"}
    assert not _writes(c)


# -- _clean_item: strip record keys, never step parameters ------------------
def _export_with_step(arguments):
    return {
        "@context": "/api/3/contexts/WorkflowCollection",
        "uuid": UUID,
        "name": "Pack",
        "createDate": "2026-01-01",
        "id": 7,
        "workflows": [
            {
                "uuid": "wf-1",
                "@id": "/api/3/workflows/wf-1",
                "id": 8,
                "steps": [
                    {
                        "uuid": "st-1",
                        "@id": "/api/3/workflow_steps/st-1",
                        "id": 9,
                        "modifyDate": "2026-01-02",
                        "name": "get_incident",
                        "arguments": arguments,
                    }
                ],
                "routes": [{"uuid": "rt-1", "id": 10, "sourceStep": "/api/3/workflow_steps/st-1"}],
            }
        ],
    }


def test_clean_item_keeps_connector_step_id_param():
    cleaned = WorkflowCollectionsAPI._clean_item(_export_with_step({"id": "123", "tenant": "t1"}))
    step = cleaned["workflows"][0]["steps"][0]
    assert step["arguments"] == {"id": "123", "tenant": "t1"}


def test_clean_item_keeps_identity_like_params_inside_arguments():
    args = {"createDate": "2026-03-01", "modifyDate": "x", "@context": "y", "deletedAt": None, "importedBy": "z"}
    cleaned = WorkflowCollectionsAPI._clean_item(_export_with_step(args))
    assert cleaned["workflows"][0]["steps"][0]["arguments"] == args


def test_clean_item_keeps_nested_params_under_arguments():
    args = {"filter": {"id": "5", "items": [{"id": "6"}]}}
    cleaned = WorkflowCollectionsAPI._clean_item(_export_with_step(args))
    assert cleaned["workflows"][0]["steps"][0]["arguments"] == args


def test_clean_item_still_strips_collection_workflow_step_and_route_record_keys():
    cleaned = WorkflowCollectionsAPI._clean_item(_export_with_step({"id": "123"}))
    assert "id" not in cleaned and "createDate" not in cleaned and "@context" not in cleaned
    wf = cleaned["workflows"][0]
    assert "id" not in wf
    step = wf["steps"][0]
    assert "id" not in step and "modifyDate" not in step
    assert "id" not in wf["routes"][0]
    assert step["uuid"] == "st-1" and step["name"] == "get_incident"


def test_clean_item_does_not_alias_input_arguments():
    export = _export_with_step({"id": "123"})
    cleaned = WorkflowCollectionsAPI._clean_item(export)
    cleaned["workflows"][0]["steps"][0]["arguments"]["id"] = "changed"
    assert export["workflows"][0]["steps"][0]["arguments"] == {"id": "123"}


def test_deploy_upserts_connector_step_id_param_unchanged(tmp_path):
    """End to end through deploy(): the step parameter reaches the upsert payload."""
    col_uuid = "cccccccc-cccc-cccc-cccc-cccccccccccc"
    envelope = {"type": "workflow_collections", "data": [_export_with_step({"id": "123"})]}
    envelope["data"][0]["uuid"] = col_uuid
    c = _DeployClient(query_members=[])
    a = WorkflowCollectionsAPI(c)
    a.deploy(envelope, backup_dir=str(tmp_path))
    upserted = a.client.playbooks.upserted[0]
    assert upserted["steps"][0]["arguments"] == {"id": "123"}
    assert "id" not in upserted["steps"][0]


# -- by-name lookups filter on the server ------------------------------------
def test_list_by_name_filters_on_the_server():
    c = RecordingClient()
    WorkflowCollectionsAPI(c).list(name="Pack")
    ((_, endpoint, params),) = c.calls
    assert endpoint == "/api/3/workflow_collections"
    assert params["name"] == "Pack"
    assert "$relationships" not in params


def test_playbook_resolve_with_collection_does_not_list_every_collection():
    """run_and_wait(name, collection=...) resolves the collection by name. Listing
    every collection with its playbooks inline took 42s on a busy 8.0.1 box (the
    other requests of the run took 0.2s each); the name filter answers in under 1s."""
    from pyfsr.api.playbooks import PlaybooksAPI

    c = RecordingClient(
        responses={
            "/api/3/workflow_collections": {"hydra:member": [{"uuid": "c-1", "name": "Pack"}]},
        }
    )
    c.workflow_collections = WorkflowCollectionsAPI(c)
    PlaybooksAPI(c).resolve("Some Playbook", collection="Pack")
    coll_calls = [p for (_, e, p) in c.calls if e == "/api/3/workflow_collections"]
    assert coll_calls and all(p.get("name") == "Pack" and "$relationships" not in p for p in coll_calls)
