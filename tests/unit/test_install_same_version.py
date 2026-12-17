"""install_from_file's ghost-connector guard (live proof: test_connector_ghost_integration.py)."""

import io
import json
import tarfile

import pytest

from pyfsr.api import connectors as mod
from pyfsr.api.connectors import ConnectorPackageError, ConnectorsAPI, _tgz_identity


def _info(version="1.0.0", description="Does a thing."):
    return {
        "name": "demo",
        "label": "Demo",
        "version": version,
        "configuration": {"fields": []},
        "operations": [{"operation": "ping", "title": "Ping", "description": description}],
    }


def _bundle(tmp_path, version="1.0.0", info=None, name="demo.tgz"):
    tgz = tmp_path / name
    info = _info(version) if info is None else info
    with tarfile.open(tgz, "w:gz") as tar:
        for member, data in (
            ("demo/info.json", json.dumps(info).encode()),
            ("demo/operations.py", b"x = 1\n"),
        ):
            ti = tarfile.TarInfo(member)
            ti.size = len(data)
            tar.addfile(ti, io.BytesIO(data))
    return tgz


@pytest.fixture
def api(monkeypatch):
    sent = []

    def upload(client, path, **kw):
        sent.append((path, kw["replace"]))
        return {"name": "demo"}

    monkeypatch.setattr(mod, "upload_solutionpack", upload)
    a = ConnectorsAPI.__new__(ConnectorsAPI)
    a.client = None
    a.clear_cache = lambda: None
    a.installed = None
    a.resolve_version = lambda name: a.installed
    # The configuration snapshot needs a live client; these tests cover the version bump, so take none.
    a._snapshot_configurations = lambda name: []
    return a, sent


def test_same_version_is_bumped_in_a_copy(api, tmp_path):
    a, sent = api
    a.installed = "1.0.0"
    src = _bundle(tmp_path)
    out = a.install_from_file(str(src), replace=True)
    assert out["bumped"] == "1.0.1"
    [(path, replace)] = sent
    assert _tgz_identity(path) == ("demo", "1.0.1") and replace is True  # a bump replaces the installed version
    assert _tgz_identity(src) == ("demo", "1.0.0")  # the source bundle is untouched
    with tarfile.open(path) as tar:
        assert tar.extractfile("demo/operations.py").read() == b"x = 1\n"


def test_same_version_can_be_refused(api, tmp_path):
    a, sent = api
    a.installed = "1.0.0"
    with pytest.raises(ConnectorPackageError, match="already installed"):
        a.install_from_file(str(_bundle(tmp_path)), on_existing_version="error")
    assert sent == []


def test_allow_keeps_the_old_behaviour(api, tmp_path):
    a, sent = api
    a.installed = "1.0.0"
    out = a.install_from_file(str(_bundle(tmp_path)), replace=True, on_existing_version="allow")
    assert "bumped" not in out and sent[0][1] is True


@pytest.mark.parametrize("installed", [None, "0.9.0"])
def test_a_new_version_goes_up_unchanged(api, tmp_path, installed):
    a, sent = api
    a.installed = installed
    src = _bundle(tmp_path)
    assert "bumped" not in a.install_from_file(str(src))
    assert sent[0][0] == str(src)


def test_unknown_mode_is_refused(api, tmp_path):
    with pytest.raises(ValueError, match="on_existing_version"):
        api[0].install_from_file(str(_bundle(tmp_path)), on_existing_version="bump")


def test_replace_refuses_a_bundle_the_importer_rejects_before_upload(api, tmp_path):
    # A replace removes the active connector on the server before it reads the bundle,
    # so a rejectable bundle must be refused locally with nothing sent.
    a, sent = api
    a.installed = "1.0.0"
    bad = _bundle(tmp_path, version="1.0.1", info=_info("1.0.1", description="x" * 1100), name="bad.tgz")
    with pytest.raises(ConnectorPackageError, match="1000"):
        a.install_from_file(str(bad), replace=True, on_existing_version="allow")
    assert sent == []


def test_replace_refuses_an_unreadable_bundle_before_upload(api, tmp_path):
    a, sent = api
    junk = tmp_path / "junk.tgz"
    junk.write_bytes(b"not a tarball")
    with pytest.raises(ConnectorPackageError, match="not a readable connector bundle"):
        a.install_from_file(str(junk), replace=True)
    assert sent == []


def test_replace_refuses_a_bundle_whose_folder_does_not_match_its_name(api, tmp_path):
    a, sent = api
    tgz = tmp_path / "wrong.tgz"
    data = json.dumps(_info()).encode()
    with tarfile.open(tgz, "w:gz") as tar:
        ti = tarfile.TarInfo("other/info.json")
        ti.size = len(data)
        tar.addfile(ti, io.BytesIO(data))
    with pytest.raises(ConnectorPackageError, match="must match exactly"):
        a.install_from_file(str(tgz), replace=True)
    assert sent == []


def test_a_bad_bundle_without_replace_is_still_uploaded(api, tmp_path):
    # Without a replace nothing is removed on the box, so the server stays the judge.
    a, sent = api
    bad = _bundle(tmp_path, info=_info(description="x" * 1100), name="bad.tgz")
    a.install_from_file(str(bad))
    assert sent[0][0] == str(bad)


def test_a_valid_replace_is_uploaded_unchanged(api, tmp_path):
    a, sent = api
    src = _bundle(tmp_path)
    assert "bumped" not in a.install_from_file(str(src), replace=True)
    assert sent == [(str(src), True)]


def test_a_stale_cached_listing_does_not_bump(api, tmp_path):
    # A long-lived client cached 1.0.0, then another process uninstalled it: the install must re-read the box,
    # not bump to 1.0.1 (seen live from an MCP server's client after a lab reset).
    a, sent = api
    box = {"now": None}
    cache = {"listing": "1.0.0"}
    a.clear_cache = lambda: cache.update(listing=box["now"])
    a.resolve_version = lambda name: cache["listing"]
    out = a.install_from_file(str(_bundle(tmp_path)), replace=True)
    assert "bumped" not in out or out["bumped"] is None
    [(path, _)] = sent
    assert _tgz_identity(path) == ("demo", "1.0.0")


def test_a_bump_is_a_replace_of_the_installed_version(api, tmp_path):
    # One version on the box: the bumped bundle replaces the installed one, and the precheck runs on that bundle.
    a, sent = api
    a.installed = "1.0.0"
    prechecked = []
    real = mod._precheck_replace_bundle
    mod._precheck_replace_bundle = lambda p: (prechecked.append(_tgz_identity(p)), real(p))
    try:
        out = a.install_from_file(str(_bundle(tmp_path)))  # default replace=False, default bump_patch
    finally:
        mod._precheck_replace_bundle = real
    assert out["bumped"] == "1.0.1"
    assert sent[0][1] is True
    assert prechecked == [("demo", "1.0.1")]


def test_dir_install_writes_the_bumped_version_back(api, tmp_path):
    a, sent = api
    a.installed = "1.0.0"
    src = tmp_path / "demo"
    src.mkdir()
    info = _info("1.0.0")
    text = json.dumps(info, indent=2) + "\n"
    (src / "info.json").write_text(text, encoding="utf-8")
    (src / "operations.py").write_text("x = 1\n", encoding="utf-8")
    out = a.install_from_dir(str(src))
    assert out["bumped"] == "1.0.1" and sent[0][1] is True
    after = (src / "info.json").read_text(encoding="utf-8")
    assert json.loads(after) == dict(info, version="1.0.1")
    assert after == text.replace('"version": "1.0.0"', '"version": "1.0.1"')  # formatting kept, only the value changed


def test_dir_install_leaves_the_source_alone_for_a_new_version(api, tmp_path):
    a, sent = api
    a.installed = "0.9.0"
    src = tmp_path / "demo"
    src.mkdir()
    text = json.dumps(_info("1.0.0"), indent=2) + "\n"
    (src / "info.json").write_text(text, encoding="utf-8")
    out = a.install_from_dir(str(src))
    assert "bumped" not in out
    assert (src / "info.json").read_text(encoding="utf-8") == text


def test_dir_install_does_not_write_back_when_the_upload_fails(api, tmp_path, monkeypatch):
    a, sent = api
    a.installed = "1.0.0"
    src = tmp_path / "demo"
    src.mkdir()
    text = json.dumps(_info("1.0.0"), indent=2) + "\n"
    (src / "info.json").write_text(text, encoding="utf-8")

    def boom(client, path, **kw):
        raise ConnectorPackageError("connector upload did not complete: nope")

    monkeypatch.setattr(mod, "upload_solutionpack", boom)
    with pytest.raises(ConnectorPackageError):
        a.install_from_dir(str(src))
    assert (src / "info.json").read_text(encoding="utf-8") == text


def test_dir_install_reports_a_waited_install_that_did_not_complete(api, tmp_path, monkeypatch):
    from pyfsr.models import InstallJobStatus

    a, sent = api
    a.installed = "1.0.0"
    src = tmp_path / "demo"
    src.mkdir()
    text = json.dumps(_info("1.0.0"), indent=2) + "\n"
    (src / "info.json").write_text(text, encoding="utf-8")
    monkeypatch.setattr(mod, "upload_solutionpack", lambda client, path, **kw: {"id": "job-1"})
    monkeypatch.setattr(mod, "_import_job_id", lambda resp: "job-1")
    a.wait_for_install = lambda job, interval, timeout: InstallJobStatus(status="Failed", errorMessage="bad")
    a.install_from_dir(str(src), wait=True)
    assert (src / "info.json").read_text(encoding="utf-8") == text  # a failed install does not touch the source


def test_write_back_warns_when_the_version_line_is_not_found(tmp_path):
    src = tmp_path / "info.json"
    src.write_text(json.dumps({"name": "demo", "version": "2.0.0"}), encoding="utf-8")
    with pytest.warns(RuntimeWarning, match="could not write version"):
        mod._write_back_version(tmp_path, "1.0.0", "1.0.1")
    assert json.loads(src.read_text(encoding="utf-8"))["version"] == "2.0.0"


def test_same_version_error_names_the_bump_not_the_republish(api, tmp_path):
    a, _ = api
    a.installed = "1.0.0"
    with pytest.raises(ConnectorPackageError) as err:
        a.install_from_file(str(_bundle(tmp_path)), on_existing_version="error")
    msg = str(err.value)
    assert "never installed at the same version" in msg
    assert "on_existing_version='bump_patch'" in msg
    assert "unsafe" in msg and "not a release step" in msg
    assert "call republish" not in msg and "'allow' and then" not in msg
