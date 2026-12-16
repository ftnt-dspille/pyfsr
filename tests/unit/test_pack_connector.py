"""Unit tests for pack_connector and validate_connector_source.

No appliance required.
"""

import json
import tarfile
from pathlib import Path

import pytest

from pyfsr import ConnectorPackageError, pack_connector, validate_connector_source
from pyfsr.api.connectors import _PACK_EXCLUDE_DIRS, _PACK_EXCLUDE_SUFFIXES

SAMPLE = Path(__file__).parent.parent / "resources" / "sample_connector" / "result-probe"


def test_single_top_level_dir_and_info_json(tmp_path):
    out = pack_connector(str(SAMPLE), output=str(tmp_path / "probe.tgz"))
    with tarfile.open(out) as tar:
        names = tar.getnames()
    assert {n.split("/")[0] for n in names} == {"result-probe"}
    assert "result-probe/info.json" in names


def test_excludes_bytecode(tmp_path):
    # Plant a __pycache__ dir + .pyc next to a real source folder.
    src = tmp_path / "demo"
    src.mkdir()
    (src / "info.json").write_text('{"name": "demo", "version": "1.0.0", "label": "Demo", "operations": []}')
    (src / "connector.py").write_text("# x\n")
    cache = src / "__pycache__"
    cache.mkdir()
    (cache / "connector.cpython-312.pyc").write_bytes(b"\x00")
    (src / "stale.pyc").write_bytes(b"\x00")

    out = pack_connector(str(src), output=str(tmp_path / "demo.tgz"))
    with tarfile.open(out) as tar:
        names = tar.getnames()
    assert not any("__pycache__" in n or n.endswith(".pyc") for n in names)
    assert "demo/connector.py" in names


def test_excludes_venv_tests_caches_and_cruft(tmp_path):
    """pack_connector must skip .venv, tests, .DS_Store, .pytest_cache, etc."""
    src = tmp_path / "demo"
    src.mkdir()
    (src / "info.json").write_text('{"name": "demo", "version": "1.0.0", "label": "Demo", "operations": []}')
    (src / "connector.py").write_text("# x\n")

    # Plant every artifact that should NOT end up in the tgz.
    for d in (".venv", "tests", ".pytest_cache", ".git", "__pycache__", "build"):
        dpath = src / d
        dpath.mkdir()
        (dpath / "junk.py").write_text("# junk\n")
    (src / ".DS_Store").write_bytes(b"\x00")
    (src / "stale.pyc").write_bytes(b"\x00")
    (src / ".gitignore").write_text("*.pyc\n")

    out = pack_connector(str(src), output=str(tmp_path / "demo.tgz"))
    with tarfile.open(out) as tar:
        names = tar.getnames()
    bad = [n for n in names if any(p in _PACK_EXCLUDE_DIRS for p in Path(n).parts)]
    bad += [n for n in names if n.endswith(_PACK_EXCLUDE_SUFFIXES)]
    bad += [n for n in names if Path(n).name == ".DS_Store" or Path(n).name == ".gitignore"]
    assert bad == [], f"these should have been excluded: {bad}"
    assert "demo/connector.py" in names
    assert "demo/info.json" in names


def test_default_output_path(tmp_path):
    src = tmp_path / "demo"
    src.mkdir()
    (src / "info.json").write_text('{"name": "demo", "version": "1.0.0", "label": "Demo", "operations": []}')
    out = pack_connector(str(src))
    assert Path(out) == src.with_suffix(".tgz")
    assert Path(out).exists()


def test_missing_folder_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        pack_connector(str(tmp_path / "nope"))


def test_not_a_connector_raises(tmp_path):
    src = tmp_path / "plain"
    src.mkdir()
    (src / "readme.txt").write_text("hi")
    with pytest.raises(ValueError, match="info.json"):
        pack_connector(str(src))


# --- validate_connector_source -------------------------------------------
# Every check below is a real import failure. FortiSOAR reports all of them
# as "Connector with same name is already active." -- even when no connector
# of that name exists -- so none of them can be diagnosed server-side.


def _source(tmp_path, name="demo", folder=None, **info_extra):
    src = tmp_path / (folder or name or "unnamed")
    src.mkdir()
    info = {"name": name, "version": "1.0.0", "label": "Demo", "operations": []}
    info.update(info_extra)
    (src / "info.json").write_text(json.dumps(info))
    (src / "connector.py").write_text("# connector\n")
    (src / "operations.py").write_text("# operations\n")
    (src / "__init__.py").touch()
    return src


def test_clean_source_has_no_problems(tmp_path):
    assert validate_connector_source(str(_source(tmp_path)), strict=False) == []


def test_folder_name_must_match_info_json_name(tmp_path):
    # The appliance's installed layout is <name>_<version> (aws_3_1_2). Packing
    # a folder named that way fails, and the server names no cause.
    src = _source(tmp_path, name="aws-extended", folder="aws-extended_1_0_0")
    problems = validate_connector_source(str(src), strict=False)
    assert any("must match exactly" in p for p in problems)
    # It is blocking, so pack_connector refuses it.
    assert validate_connector_source(str(src), strict=False, blocking_only=True)
    with pytest.raises(ConnectorPackageError, match="must match exactly"):
        pack_connector(str(src), output=str(tmp_path / "out.tgz"))


def test_duplicate_operation_is_blocking(tmp_path):
    src = _source(tmp_path, operations=[{"operation": "run"}, {"operation": "run"}])
    assert any(
        "duplicate operation" in p for p in validate_connector_source(str(src), strict=False, blocking_only=True)
    )


def test_missing_init_py_is_advisory_not_blocking(tmp_path):
    src = _source(tmp_path)
    (src / "__init__.py").unlink()
    assert any("__init__.py" in p for p in validate_connector_source(str(src), strict=False))
    assert validate_connector_source(str(src), strict=False, blocking_only=True) == []
    # Advisories must not stop a rough working folder from packing.
    pack_connector(str(src), output=str(tmp_path / "out.tgz"))


def test_cs_approved_true_is_flagged(tmp_path):
    src = _source(tmp_path, cs_approved=True)
    assert any("cs_approved" in p for p in validate_connector_source(str(src), strict=False))


def test_invalid_json_is_blocking(tmp_path):
    src = _source(tmp_path)
    (src / "info.json").write_text("{not json")
    with pytest.raises(ConnectorPackageError, match="not valid JSON"):
        validate_connector_source(str(src))


def test_missing_source_dir_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        validate_connector_source(str(tmp_path / "nope"))


# --- probed against a live 8.0.0 appliance --------------------------------
# Each rule below was established by installing one info.json mutation at a
# time and recording whether the importer took it. See
# fortisoar/connectors/probe_info_json.py in the Miscellaneous repo.


@pytest.mark.parametrize("version", ["1.0", "banana", 1, "v1.0.0"])
def test_version_must_have_three_numeric_parts(tmp_path, version):
    src = _source(tmp_path, version=version)
    assert any(
        "three numeric parts" in p for p in validate_connector_source(str(src), strict=False, blocking_only=True)
    )


@pytest.mark.parametrize("version", ["1.0.0", "3.1.2", "01.02.03"])
def test_three_part_versions_are_accepted(tmp_path, version):
    # Leading zeros install (probe-proven); suffixes do not -- see the next test.
    src = _source(tmp_path, version=version)
    assert validate_connector_source(str(src), strict=False, blocking_only=True) == []


@pytest.mark.parametrize("key", ["name", "label", "version"])
def test_empty_required_key_is_blocking(tmp_path, key):
    src = _source(tmp_path, **{key: ""})
    assert any(
        f"{key!r} is missing or empty" in p
        for p in validate_connector_source(str(src), strict=False, blocking_only=True)
    )


def test_null_configuration_is_blocking_but_empty_dict_is_fine(tmp_path):
    bad = _source(tmp_path, folder="bad", name="bad", configuration=None)
    assert any(
        "configuration is null" in p for p in validate_connector_source(str(bad), strict=False, blocking_only=True)
    )
    ok = _source(tmp_path, folder="ok", name="ok", configuration={})
    assert validate_connector_source(str(ok), strict=False, blocking_only=True) == []


def test_null_operations_is_blocking_but_empty_list_is_fine(tmp_path):
    bad = _source(tmp_path, folder="bad", name="bad", operations=None)
    assert any("operations is null" in p for p in validate_connector_source(str(bad), strict=False, blocking_only=True))
    ok = _source(tmp_path, folder="ok", name="ok", operations=[])
    assert validate_connector_source(str(ok), strict=False, blocking_only=True) == []


def test_non_string_name_reports_not_crashes(tmp_path):
    # A non-string name used to crash the validator (AttributeError on .lower())
    # instead of reporting; the typed model must carry the report.
    src = _source(tmp_path, name=42, folder="demo")
    problems = validate_connector_source(str(src), strict=False, blocking_only=True)
    assert any("name" in p and "expected type" in p for p in problems)


def test_operation_without_title_is_blocking(tmp_path):
    src = _source(tmp_path, operations=[{"operation": "run"}])
    assert any("has no 'title'" in p for p in validate_connector_source(str(src), strict=False, blocking_only=True))


@pytest.mark.parametrize(
    "key,value",
    [
        ("description", ""),
        ("publisher", ""),
        ("cs_compatible", False),
        ("category", "Not A Real Category"),
        ("tags", "a-string"),
        ("ingestion_supported", None),
    ],
)
def test_keys_the_importer_does_not_enforce(tmp_path, key, value):
    # All of these installed cleanly when probed, so none may block a build.
    src = _source(tmp_path, **{key: value})
    assert validate_connector_source(str(src), strict=False, blocking_only=True) == []


def test_declared_operation_missing_from_operations_py_is_advisory(tmp_path):
    # The importer accepts this and it fails only at runtime, so it is worth
    # saying out loud but must not block the build.
    src = _source(tmp_path, operations=[{"operation": "ghost", "title": "Ghost"}])
    (src / "operations.py").write_text("def other(config, params):\n    return {}\n")
    assert any("does not appear" in p for p in validate_connector_source(str(src), strict=False))
    assert validate_connector_source(str(src), strict=False, blocking_only=True) == []


def test_operation_description_over_1000_chars_is_blocking(tmp_path):
    # The importer rejects an over-long operation description; the cap is
    # version-drifty (1001 characters installed on the 8.0.1 sweep box, 1024
    # did not; an earlier box rejected anything over 1000), so this blocks at
    # the conservative round 1000. Either way the answer is only the
    # meaningless "Connector with same name is already active.", so it cannot
    # be diagnosed from the response -- only pre-upload.
    src = _source(tmp_path, operations=[{"operation": "run", "title": "Run", "description": "d" * 1001}])
    problems = validate_connector_source(str(src), strict=False, blocking_only=True)
    assert any("description is 1001 characters" in p for p in problems)
    with pytest.raises(ConnectorPackageError, match="1000"):
        pack_connector(str(src), output=str(tmp_path / "over.tgz"))


def test_operation_description_at_1000_chars_clears(tmp_path):
    # At the cap exactly, the importer accepts -- only over it rejects.
    src = _source(tmp_path, operations=[{"operation": "run", "title": "Run", "description": "d" * 1000}])
    assert validate_connector_source(str(src), strict=False, blocking_only=True) == []


def test_annotation_must_be_a_name_token(tmp_path):
    # The importer's annotation model rejects prose annotations ('Fetch a
    # random dad joke') with only the catch-all "same name" error; the token
    # ('get_dad_joke') installs. Capitals are fine -- shipped connectors carry
    # 'create_SIR' -- and an empty annotation is treated as absent.
    bad = _source(
        tmp_path,
        name="dad",
        operations=[{"operation": "get_dad_joke", "title": "Get Dad Joke", "annotation": "Fetch a random dad joke"}],
    )
    problems = validate_connector_source(str(bad), strict=False, blocking_only=True)
    assert any("'Fetch a random dad joke'" in p for p in problems)
    with pytest.raises(ConnectorPackageError, match="annotation"):
        pack_connector(str(bad), output=str(tmp_path / "bad.tgz"))

    good = _source(
        tmp_path,
        name="ok",
        operations=[
            {"operation": "get_dad_joke", "title": "Get Dad Joke", "annotation": "get_dad_joke"},
            {"operation": "create_SIR", "title": "Create SIR", "annotation": "create_SIR"},
            {"operation": "no_annotation", "title": "No Annotation"},
            {"operation": "empty_annotation", "title": "Empty", "annotation": ""},
        ],
    )
    assert validate_connector_source(str(good), strict=False, blocking_only=True) == []


def test_sweep_found_annotation_shapes(tmp_path):
    # From the 54-probe install sweep (8.0.1): a leading digit installs
    # ('1_dad' was accepted), hyphens and non-ASCII are rejected, and the
    # annotation is capped at exactly 100 characters (the longest annotation
    # in the shipped corpus is exactly 100).
    ok = _source(
        tmp_path,
        name="ann-ok",
        operations=[
            {"operation": "a", "title": "A", "annotation": "1_dad"},
            {"operation": "b", "title": "B", "annotation": "a" * 100},
        ],
    )
    assert validate_connector_source(str(ok), strict=False, blocking_only=True) == []
    bad = _source(
        tmp_path,
        name="ann-bad",
        operations=[
            {"operation": "a", "title": "A", "annotation": "get-dad-joke"},
            {"operation": "b", "title": "B", "annotation": "get_däd_joke"},
            {"operation": "c", "title": "C", "annotation": "a" * 101},
        ],
    )
    problems = validate_connector_source(str(bad), strict=False, blocking_only=True)
    assert any("'get-dad-joke'" in p for p in problems)
    assert any("'get_däd_joke'" in p for p in problems)
    assert any("annotation is 101 characters" in p for p in problems)


def test_sweep_found_name_rules(tmp_path):
    # From the sweep: spaces ('pyfsr sweep') and dots ('pyfsr.sweep') are
    # rejected by the importer; capitals ('Pyfsr_Sweep') and hyphens
    # ('pyfsr-sweep') install; the name is capped at exactly 100 characters
    # (100 installs, 101 does not).
    ok = _source(tmp_path, name="Pyfsr_Sweep", folder="Pyfsr_Sweep")
    problems = validate_connector_source(str(ok), strict=False, blocking_only=True)
    assert problems == [] or all("uppercase" in p for p in problems)  # advisory only
    bad = _source(tmp_path, name="pyfsr sweep", folder="pyfsr sweep")
    problems = validate_connector_source(str(bad), strict=False, blocking_only=True)
    assert any("spaces and punctuation" in p for p in problems)
    bad = _source(tmp_path, name="pyfsr.sweep", folder="pyfsr.sweep")
    problems = validate_connector_source(str(bad), strict=False, blocking_only=True)
    assert any("spaces and punctuation" in p for p in problems)
    bad = _source(tmp_path, name="x" * 101, folder="x" * 101)
    problems = validate_connector_source(str(bad), strict=False, blocking_only=True)
    assert any("name is 101 characters" in p for p in problems)


def test_sweep_found_version_and_length_rules(tmp_path):
    # '1.0.0-beta', '1.0.0_dev' and '1.0.0.dev1' are each rejected by the
    # importer (probe-proven) even though they start with three numeric
    # parts; label caps near 200 and title near 100.
    bad = _source(tmp_path, name="sweep-ver", version="1.0.0-beta")
    assert any("'1.0.0-beta'" in p for p in validate_connector_source(str(bad), strict=False, blocking_only=True))
    bad = _source(tmp_path, name="sweep-ver2", version="1.0.0_dev")
    problems = validate_connector_source(str(bad), strict=False, blocking_only=True)
    assert any("'1.0.0_dev'" in p for p in problems)
    bad = _source(tmp_path, name="sweep-label", label="L" * 220)
    problems = validate_connector_source(str(bad), strict=False, blocking_only=True)
    assert any("label is 220 characters" in p for p in problems)
    ok = _source(tmp_path, name="sweep-label-ok", label="L" * 200)
    assert validate_connector_source(str(ok), strict=False, blocking_only=True) == []
    bad = _source(tmp_path, name="sweep-title", operations=[{"operation": "run", "title": "T" * 200}])
    problems = validate_connector_source(str(bad), strict=False, blocking_only=True)
    assert any("title is 200 characters" in p for p in problems)


def test_sweep_found_cs_compatible_and_loose_fields(tmp_path):
    # cs_compatible must be a boolean or the word 'true'/'false': a version
    # string, an integer and a list are each rejected by the importer, while
    # 'true', 'false' and 'True' as strings install (probe-proven on 8.0.1).
    bad = _source(tmp_path, name="sweep-cs", cs_compatible="8.0.0")
    assert any(
        "cs_compatible is '8.0.0'" in p for p in validate_connector_source(str(bad), strict=False, blocking_only=True)
    )
    bad = _source(tmp_path, name="sweep-cs2", cs_compatible=["8.0.0"])
    assert any("cs_compatible" in p for p in validate_connector_source(str(bad), strict=False, blocking_only=True))
    ok = _source(
        tmp_path,
        name="sweep-cs-ok",
        cs_compatible="True",
        label=42,
        publisher=42,
        operations=[{"operation": "run", "title": 42, "description": 42, "parameters": {"a": 1}}],
    )
    assert validate_connector_source(str(ok), strict=False, blocking_only=True) == []


def test_excludes_dev_only_root_folders_that_break_the_import(tmp_path):
    """A stock copy under reference/ (with its own info.json) made the importer
    reject the whole bundle as "Connector with same name is already active."
    Root-level dev folders and docs must not ship; runtime files must.
    """
    src = tmp_path / "demo"
    src.mkdir()
    (src / "info.json").write_text('{"name": "demo", "version": "1.0.0", "label": "Demo", "operations": []}')
    (src / "connector.py").write_text("# x\n")
    (src / "operations.py").write_text("# x\n")
    (src / "requirements.txt").write_text("requests\n")
    (src / "README.md").write_text("docs\n")
    (src / "release_notes.md").write_text("notes\n")
    for folder in ("reference/stock-demo", "tools", "fixtures", "mocks", "scripts"):
        (src / folder).mkdir(parents=True)
        (src / folder / "helper.py").write_text("# dev\n")
    (src / "reference" / "stock-demo" / "info.json").write_text('{"name": "demo"}')
    (src / "playbooks").mkdir()
    (src / "playbooks" / "flow.yaml").write_text("x: 1\n")
    (src / "playbooks" / "flow.py").write_text("# src\n")
    (src / "playbooks" / "flow.json").write_text("{}\n")
    # Same folder names nested inside the package are real code and must stay.
    (src / "lib" / "tools").mkdir(parents=True)
    (src / "lib" / "tools" / "util.py").write_text("# runtime\n")

    out = pack_connector(str(src), output=str(tmp_path / "demo.tgz"), validate=False)
    with tarfile.open(out) as tar:
        names = set(tar.getnames())

    for gone in (
        "demo/reference/stock-demo/info.json",
        "demo/tools/helper.py",
        "demo/fixtures/helper.py",
        "demo/mocks/helper.py",
        "demo/scripts/helper.py",
        "demo/README.md",
        "demo/release_notes.md",
        "demo/playbooks/flow.yaml",
        "demo/playbooks/flow.py",
    ):
        assert gone not in names, gone
    for kept in (
        "demo/info.json",
        "demo/connector.py",
        "demo/operations.py",
        "demo/requirements.txt",
        "demo/playbooks/flow.json",
        "demo/lib/tools/util.py",
    ):
        assert kept in names, kept


def test_credentials_docubot_coverage_and_scratch_never_ship(tmp_path):
    # Dev and secret files a connector folder carries next to its code: none may reach a bundle.
    src = _source(tmp_path)
    (src / ".env").write_text("SECRET=1\n")
    (src / ".env.prod").write_text("FSR_PASSWORD='x'\n")
    (src / ".env.example").write_text("FSR_PASSWORD=\n")
    (src / ".coverage").write_text("db\n")
    (src / ".coverage.host.1234.567").write_text("db\n")
    (src / ".docubot").mkdir()
    (src / ".docubot" / "state.json").write_text("{}\n")
    (src / "scratch").mkdir()
    (src / "scratch" / "notes.py").write_text("# notes\n")
    out = pack_connector(str(src), output=str(tmp_path / "out.tgz"))
    with tarfile.open(out) as tar:
        names = tar.getnames()
    leaked = [
        n
        for n in names
        if any(part in (".env", ".docubot", "scratch") for part in n.split("/"))
        or n.split("/")[-1].startswith((".env", ".coverage"))
    ]
    assert leaked == []
    assert any(n.endswith("/info.json") for n in names)  # the connector itself still ships
