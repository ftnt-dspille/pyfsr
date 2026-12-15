"""tune apply --from: decoding the page's link, blob and export, edited assumptions, and the box check."""

from __future__ import annotations

import base64
import json
import shutil
import subprocess
from dataclasses import asdict

import pytest

from pyfsr.cli.appliance import tune_apply as A
from pyfsr.cli.appliance import tune_html as H
from pyfsr.cli.appliance import tune_model as M
from pyfsr.cli.appliance import tune_size as S

INPUTS = asdict(M.Advanced(alerts_per_day=20000, users=25, steps_per_playbook=12, connectors=4))
BOX = {"vcpu": 16, "ram_gb": 64, "disk_gb": 1000}


def _blob(obj):
    return base64.b64encode(json.dumps(obj).encode()).decode().replace("+", "-").replace("/", "_").rstrip("=")


def _state(coeff=None, settings=None):
    return {
        "v": 1,
        "s": {"inputs": INPUTS, "coeff": coeff or {}},
        "use": "prod",
        "rec": {"box": BOX, "settings": settings},
    }


def test_decode_link_blob_and_export_agree(tmp_path):
    blob = _blob(_state())
    from_link = A.decode(f"https://preview.example/pyfsr/index.html#s={blob}")
    from_blob = A.decode(blob)
    export = {
        "format": "pyfsr-tune-scenario",
        "version": 1,
        "inputs": INPUTS,
        "coefficients": {},
        "use": "prod",
        "rec": {"box": BOX},
    }
    f = tmp_path / "fortisoar-sizing-scenario.json"
    f.write_text(json.dumps(export))
    from_file = A.decode(str(f))
    from_text = A.decode(json.dumps(export))
    for ps in (from_link, from_blob, from_file, from_text):
        assert ps.inputs == INPUTS and ps.box == BOX and ps.use == "prod"
    w = A.workload(from_link)
    assert (w.vcpu, w.ram_gb, w.disk_floor_gb, w.disk_mode) == (16, 64, 1000, "guide")


@pytest.mark.parametrize("bad", ["not a link", _blob({"v": 2}), '{"format": "other"}'])
def test_decode_refuses_other_input(bad):
    with pytest.raises(ValueError):
        A.decode(bad)


def test_edited_assumptions_change_the_settings_and_are_put_back():
    plain, _ = A.recompute(A.decode(_blob(_state())))
    edited, _ = A.recompute(A.decode(_blob(_state({"size.CELERY_HEADROOM": S.CELERY_HEADROOM * 20}))))
    assert edited.settings["celery.autoscale"].value != plain.settings["celery.autoscale"].value
    assert S.CELERY_HEADROOM == M.tune_size.CELERY_HEADROOM  # restored
    with pytest.raises(ValueError):
        A.recompute(A.decode(_blob(_state({"size.NOT_A_THING": 1}))))


def test_page_settings_that_differ_are_reported_not_used():
    r, notes = A.recompute(A.decode(_blob(_state(settings={"php.max_children": "999"}))))
    assert r.settings["php.max_children"].value != "999"
    assert notes and notes[0].startswith("php.max_children: page 999")


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
@pytest.mark.parametrize("coeff", [{}, {"size.CELERY_HEADROOM": 4.0, "size.USER_MB": 300}])
def test_python_settings_match_the_page_for_the_same_link(coeff):
    """The page's settings table (calc.js) and tune apply's (Python) agree, edited assumptions included."""
    coeffs = H.calc_defaults(H._coefficients())
    for key, v in coeff.items():
        ns, _, name = key.partition(".")
        coeffs[ns][name] = v
    page_inputs = dict(INPUTS, vcpu=BOX["vcpu"], ram_gb=BOX["ram_gb"], disk_floor_gb=BOX["disk_gb"], disk_mode="guide")
    script = (
        "const c=require(process.argv[1]);const x=JSON.parse(require('fs').readFileSync(0,'utf8'));"
        "const r=c.calc(x.i,x.c);const o={};Object.keys(r.settings).forEach(k=>o[k]=r.settings[k].value);"
        "console.log(JSON.stringify(o));"
    )
    out = subprocess.run(
        ["node", "-e", script, str(H.ASSETS / "calc.js")],
        input=json.dumps({"i": page_inputs, "c": coeffs}),
        capture_output=True,
        text=True,
        check=True,
    )
    page = json.loads(out.stdout)
    r, notes = A.recompute(A.decode(_blob(_state(coeff, settings=page))))
    assert {k: i.value for k, i in r.settings.items()} == page
    assert notes == []


def _result():
    return M.advanced(M.Advanced(**dict(INPUTS, vcpu=16, ram_gb=64, disk_floor_gb=1000)))


def test_box_check_marks_matches_ok_and_says_what_to_do():
    facts = A.BoxFacts(
        vcpu=8, ram_gb=31.1, disk_gb=41, disk_free_gb=27, elasticsearch=True, version="8.0.1-6095.el9", licence_users=22
    )
    rows = {r["item"]: r for r in A.check(facts, _result(), BOX)}
    assert rows["vCPU"]["status"] == "change" and "resize the VM to 16 vCPU" in rows["vCPU"]["action"]
    assert rows["RAM (GB)"]["status"] == "change"
    assert rows["Disk (GB)"]["status"] == "change" and rows["Disk (GB)"]["box"] == "41 (27 free)"
    assert rows["Elasticsearch"]["status"] == "change"  # the sizing has it off
    assert rows["FortiSOAR version"]["status"] == "OK"
    assert rows["Licence users"]["status"] == "change" and "22" in rows["Licence users"]["action"]
    ok = A.BoxFacts(
        vcpu=16, ram_gb=62.8, disk_gb=1100, disk_free_gb=900, elasticsearch=False, version="8.0.1-1", licence_users=50
    )
    assert all(r["status"] == "OK" and not r["action"] for r in A.check(ok, _result(), BOX))


def test_facts_parse_and_unknowns():
    f = A.parse_facts("vcpu=8 memkb=32599912 disk=41 free=27 es=active version=8.0.1-6095.el9", "Total Users    : 22\n")
    assert (f.vcpu, f.ram_gb, f.disk_gb, f.elasticsearch, f.licence_users) == (8, 31.1, 41.0, True, 22)
    blank = A.parse_facts("", "")
    rows = A.check(blank, _result(), BOX)
    assert all(r["status"] == "unknown" for r in rows)
