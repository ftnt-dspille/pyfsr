"""The HTML calculator (``tune size --html``): payload, rendering, and parity with the Python model.

The parity test runs the page's calc.js under node (skipped when node is not installed) on 11 input
sets, the four presets and seven custom ones, at the coefficient defaults, and compares every figure
with ``tune_model.advanced``: value, basis and reason strings, the binding constraint and the warnings.
"""

import json
import re
import shutil
import subprocess
from dataclasses import asdict
from pathlib import Path

import pytest

from pyfsr.cli.appliance import tune_html as H
from pyfsr.cli.appliance import tune_model as M
from pyfsr.cli.appliance import tune_size as S
from pyfsr.cli.appliance import tune_size_data as D

CALC = Path(H.__file__).with_name("tune_html_assets") / "calc.js"

CUSTOM = [
    M.Advanced(
        alerts_per_day=7200,
        users=10,
        steps_per_playbook=20,
        ai_per_day=200,
        ha="ha3",
        rtt_ms=30,
        vcpu=8,
        ram_gb=16,
        connectors=5,
    ),
    M.Advanced(alerts_per_day=2400, users=3, vcpu=6, ram_gb=12),
    M.Advanced(alerts_per_day=0, users=0),
    M.Advanced(alerts_per_day=5000, users=30, vcpu=4, ram_gb=8, incidents_per_day=50, ha="ha2", rtt_ms=0),
    M.Advanced(
        alerts_per_day=2400,
        playbooks_per_day=20000,
        steps_per_playbook=3,
        rtt_ms=100,
        ha="ha2",
        vcpu=16,
        ram_gb=64,
        elasticsearch=True,
        connectors=20,
        polls_per_hour=60,
    ),
    M.Advanced(
        alerts_per_day=10000,
        users=12,
        vcpu=12,
        ram_gb=48,
        mb_per_alert=0.5,
        alert_days=365,
        log_days=30,
        audit_days=180,
        rtt_ms=50,
    ),
    M.Advanced(alerts_per_day=1000, users=8, sla_run_p95_s=10, steps_per_playbook=12, ha="ha3", rtt_ms=30),
]
CUSTOM += [
    # Lab disk mode: measured use plus growth, floored at the Lab size's disk (parity covers it too).
    M.Advanced(disk_mode="lab", alerts_per_day=2400, users=3, connectors=2, alert_days=30, log_days=7, audit_days=30),
    M.Advanced(disk_mode="lab", alerts_per_day=20000, users=3, incidents_per_day=50, alert_days=365, log_days=30),
]
CASES = [M.PRESETS[k][1] for k in M.PRESETS] + CUSTOM

node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


def _js_results(inputs_list):
    """calc() under node at the coefficient defaults; one result per input set."""
    coeffs = H.calc_defaults(H._coefficients())
    cases = [{"inputs": asdict(i), "coeffs": coeffs} for i in inputs_list]
    script = (
        "const c=require(process.argv[1]);"
        "const cases=JSON.parse(require('fs').readFileSync(0,'utf8'));"
        "console.log(JSON.stringify(cases.map(x=>c.calc(x.inputs,x.coeffs))));"
    )
    proc = subprocess.run(
        ["node", "-e", script, str(CALC)],
        input=json.dumps(cases),
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def _item(py, js, where):
    mine = (py.value, py.basis, py.reason)
    theirs = (js["value"], js["basis"], js["reason"])
    assert mine == theirs, f"{where}: python {mine!r} != js {theirs!r}"


@node
def test_js_port_matches_python_model_on_defaults():
    js_all = _js_results(CASES)
    for n, (adv, js) in enumerate(zip(CASES, js_all)):
        r = M.advanced(adv)
        where = f"case {n}"
        for field, key in (
            ("cpu", "cpu"),
            ("ram", "ram"),
            ("disk", "disk"),
            ("growth", "growth"),
            ("p50_ui", "p50Ui"),
            ("p95_ui", "p95Ui"),
            ("p50_run", "p50Run"),
            ("p95_run", "p95Run"),
        ):
            _item(getattr(r, field), js[key], f"{where} {field}")
        assert set(r.partitions) == set(js["partitions"]), where
        for k, item in r.partitions.items():
            _item(item, js["partitions"][k], f"{where} partition {k}")
        assert set(r.headroom) == set(js["headroom"]), where
        for k, item in r.headroom.items():
            _item(item, js["headroom"][k], f"{where} headroom {k}")
        assert set(r.settings) == set(js["settings"]), where
        for k, item in r.settings.items():
            _item(item, js["settings"][k], f"{where} setting {k}")
        assert r.binding == js["binding"], where
        assert r.warnings == js["warnings"], where


@node
def test_js_recommend_returns_a_box_the_python_model_accepts():
    coeffs = H.calc_defaults(H._coefficients())
    script = (
        "const c=require(process.argv[1]);"
        "const x=JSON.parse(require('fs').readFileSync(0,'utf8'));"
        "console.log(JSON.stringify(c.recommend(x.inputs,x.coeffs)));"
    )
    adv = M.Advanced(alerts_per_day=7200, users=10, steps_per_playbook=20, ha="ha3", rtt_ms=30)
    proc = subprocess.run(
        ["node", "-e", script, str(CALC)],
        input=json.dumps({"inputs": asdict(adv), "coeffs": coeffs}),
        capture_output=True,
        text=True,
        check=True,
    )
    box = json.loads(proc.stdout)
    assert box is not None
    r = M.advanced(M.Advanced(**{**asdict(adv), "vcpu": box["vcpu"], "ram_gb": box["ram_gb"]}))
    # The binding constraint of the recommended box is within its target limit.
    assert int(re.search(r"\((\d+)% of its target", r.binding).group(1)) <= 100


def test_every_tune_size_data_constant_is_in_the_page():
    names = {c["name"] for c in H._coefficients() if c["ns"] == "data"}
    expected = {n for n in vars(D) if n.isupper()}
    assert names == expected


def test_settings_constants_match_the_size_module():
    for c in H._coefficients():
        if c["ns"] == "size":
            assert c["name"] in vars(S), c["name"]


def test_basis_comes_from_the_comments():
    by = {c["key"]: c for c in H._coefficients()}
    assert by["data.UI_P50_BASE_MS"]["basis"] == "measured"
    assert by["data.ROOT_GB"]["basis"] == "docs"
    assert by["data.VCPU_PER_USER"]["basis"] == "measured"
    assert by["data.GUIDE_MIN_VCPU"]["basis"] == "docs"
    assert by["data.ROUND_TRIPS_PER_STEP"]["basis"] == "measured"


def test_every_group_is_named():
    groups = {c["group"] for c in H._coefficients()}
    assert "Other" not in groups


def test_page_is_self_contained():
    html = H.render_html()
    assert "<!DOCTYPE html>" in html
    assert not re.search(r"(src|href)=[\"']https?://", html)
    assert "/*__" not in html


def test_page_carries_no_host_or_account_details():
    html = H.render_html()
    assert not re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", html)
    assert not re.search(r"\b(?:svc-01|admin@|dspille)", html, re.IGNORECASE)


def test_bench_file_is_sanitised():
    text = H.BENCH_FILE.read_text(encoding="utf-8")
    assert not re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text)
    assert not re.search(r"\b(?:svc|mac|admin)\b", text, re.IGNORECASE)
    bench = json.loads(text)
    assert any(r["label"] == "thr1" for r in bench["ramp"])
    assert {n["rtt_ms"] for n in bench["netem"]} >= {0, 30, 60}


def test_presets_come_from_the_model():
    p = H.payload()
    assert [x["key"] for x in p["presets"]] == list(M.PRESETS)
    assert p["inputs"]["vcpu"] == M.Advanced().vcpu


def test_first_view_is_simple_and_details_are_collapsed():
    html = (H.ASSETS / "page.html").read_text(encoding="utf-8")
    first_view = html[: html.index('<section class="stack"')]
    assert "How big is your SOC?" in first_view
    for jargon in ("p95", "binding", "celery", "basis", "p50"):
        assert jargon not in first_view.lower(), jargon
    titles = re.findall(r"<details class=\"section\"[^>]*>\s*<summary>([^<]+)<small>", html)
    assert titles == [
        "More workload detail",  # beside the SOC questions, so it sits in the inputs column
        "Use my own box",
        "Full breakdown",
        "Compare sizes",
        "Assumptions",
        "How we measured",
        "Sources",
    ]
    assert not re.search(r"<details[^>]*\sopen", html)


def _choose(adv, floor):
    """chooseBox under node: the box the page recommends for this workload and floor."""
    script = (
        "const c=require(process.argv[1]);"
        "const x=JSON.parse(require('fs').readFileSync(0,'utf8'));"
        "console.log(JSON.stringify(c.chooseBox(x.inputs,x.coeffs,x.floor)));"
    )
    proc = subprocess.run(
        ["node", "-e", script, str(CALC)],
        input=json.dumps({"inputs": asdict(adv), "coeffs": H.calc_defaults(H._coefficients()), "floor": floor}),
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


LAB_FLOOR = {"vcpu": D.LAB_VCPU, "ram_gb": D.LAB_RAM_GB, "disk_gb": D.LAB_DISK_GB, "disk_model": False}
PRODUCTION_FLOOR = {
    "vcpu": D.GUIDE_MIN_VCPU,
    "ram_gb": D.GUIDE_MIN_RAM_GB,
    "disk_gb": D.GUIDE_MIN_DISK_GB,
    "disk_model": True,
}


@node
def test_lab_mode_gives_a_lab_box_and_production_gives_standard_for_the_same_load():
    load = M.PRESETS["lab"][1]  # 3 analysts, 100 alerts an hour
    lab = _choose(load, LAB_FLOOR)
    prod = _choose(load, PRODUCTION_FLOOR)
    # Lab mode: the smallest of 4 and 6 vCPU that fits, at the Lab size's 12 GB and its 80 GB disk.
    assert lab["vcpu"] in (D.LAB_VCPU, D.LAB_TESTED_VCPU)
    assert lab["ram_gb"] == D.LAB_RAM_GB
    assert lab["disk_gb"] == D.LAB_DISK_GB
    assert lab["need_gb"] > lab["disk_gb"]  # the model's disk need is reported, not hidden
    # Production: the same load, never below the guide minimum, so it is the Standard box.
    assert (prod["vcpu"], prod["ram_gb"], prod["disk_gb"]) == (
        D.GUIDE_MIN_VCPU,
        D.GUIDE_MIN_RAM_GB,
        D.GUIDE_MIN_DISK_GB,
    )
    assert prod["floored"] is True


def test_lab_facts_come_from_the_bench_and_the_constants():
    lab = H.payload()["lab"]
    assert (lab["vcpu"], lab["ram_gb"], lab["disk_gb"]) == (D.LAB_VCPU, D.LAB_RAM_GB, D.LAB_DISK_GB)
    assert lab["elasticsearch"] is False
    assert [lv["users"] for lv in lab["run_4vcpu"]] == [10, 15, 20]
    assert [lv["p50_s"] for lv in lab["run_4vcpu"]] == [4.0, 6.1, 7.3]
    assert lab["min_free_mb"] == D.LAB_MIN_FREE_MB
    assert lab["tunables"]


def _node_run(script, payload):
    proc = subprocess.run(
        ["node", "-e", script, str(CALC)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


@node
def test_lab_disk_is_measured_use_plus_growth_floored_at_the_lab_size():
    import math

    def expected(a):
        runs = a.runs_per_day()
        mb = a.alerts_per_day * D.MB_PER_ALERT * a.alert_days + runs * D.RUN_LOG_KB * a.log_days / 1024
        return max(D.LAB_DISK_GB, math.ceil(D.LAB_CURRENT_USE_GB + mb / 1024))

    small = M.PRESETS["lab"][1]
    big = M.Advanced(alerts_per_day=20000, users=3, connectors=2, alert_days=365, log_days=30)
    coeffs = H.calc_defaults(H._coefficients())
    script = (
        "const c=require(process.argv[1]);"
        "const x=JSON.parse(require('fs').readFileSync(0,'utf8'));"
        "console.log(JSON.stringify(x.cases.map(a=>c.chooseBox(a,x.coeffs,x.floor).disk_gb)));"
    )
    got = _node_run(
        script,
        {"cases": [asdict(small), asdict(big)], "coeffs": coeffs, "floor": LAB_FLOOR},
    )
    assert got == [expected(small), expected(big)]
    assert got[0] == D.LAB_DISK_GB  # the Lab preset's workload stays at the 80 GB floor
    assert got[1] > D.LAB_DISK_GB  # a year of alerts grows the lab disk


@node
def test_lab_card_analyst_count_is_the_80_percent_cpu_limit_not_the_stress_run():
    coeffs = H.calc_defaults(H._coefficients())
    script = (
        "const c=require(process.argv[1]);"
        "const x=JSON.parse(require('fs').readFileSync(0,'utf8'));"
        "console.log(JSON.stringify(x.users.map(u=>{"
        "const r=c.calc(Object.assign({},x.inputs,{vcpu:x.vcpu,ram_gb:x.ram,disk_floor_gb:x.disk,users:u}),x.coeffs);"
        "return r.utils.CPU;})));"
    )
    base = asdict(M.PRESETS["lab"][1])
    users = list(range(0, 21))
    cpu = _node_run(
        script,
        {
            "inputs": base,
            "coeffs": coeffs,
            "vcpu": D.LAB_VCPU,
            "ram": D.LAB_RAM_GB,
            "disk": D.LAB_DISK_GB,
            "users": users,
        },
    )
    allowed = [u for u, c in zip(users, cpu) if c <= 1]
    assert allowed and allowed == users[: len(allowed)]  # monotonic: the first failure ends the count
    count = len(allowed) - 1
    assert 1 <= count < 15  # the 15-analyst stress run is not the supported count
    assert cpu[15] > 1  # 15 analysts are over the 80% target at 4 vCPU


def test_each_tier_fills_every_workload_field():
    fills = H.payload()["fills"]
    assert fills["tier_order"] == ["smb", "enterprise", "hyperscale"]
    for key, spec in D.WORKLOAD_TIERS.items():
        inputs = fills["tiers"][key]["inputs"]
        assert set(inputs) == set(H.WORKLOAD_KEYS), key
        assert inputs["users"] == spec["users"]
        assert inputs["alerts_per_day"] == spec["alerts_per_day"]
        assert inputs["incidents_per_day"] == spec["incidents_per_day"]
        assert inputs["playbooks_per_day"] is None
        assert inputs["playbooks_per_alert"] == spec["runs_per_alert"]
        assert inputs["steps_per_playbook"] in D.PLAYBOOK_SIZE_STEPS.values()
        assert inputs["steps_per_playbook"] == spec["steps_per_playbook"]
        assert inputs["ai_per_day"] == spec["ai_per_day"]
        assert inputs["connectors"] == spec["connectors"]
        assert inputs["ha"] == {1: "single", 2: "ha2", 3: "ha3"}[spec["nodes"]]
        assert inputs["rtt_ms"] == (spec["rtt_ms"] if spec["nodes"] > 1 else 0)
        assert inputs["elasticsearch"] is spec["elasticsearch"]
        assert (inputs["alert_days"], inputs["log_days"], inputs["audit_days"]) == (
            spec["alert_days"],
            spec["log_days"],
            spec["audit_days"],
        )
        assert fills["tiers"][key]["rationale"]


def test_lab_fill_is_the_lab_workload():
    lab = H.payload()["fills"]["lab"]["inputs"]
    assert (lab["users"], lab["alerts_per_day"], lab["incidents_per_day"]) == (3, 2400, 5)
    assert lab["playbooks_per_day"] is None and lab["playbooks_per_alert"] == 4
    assert (lab["steps_per_playbook"], lab["ai_per_day"], lab["connectors"]) == (D.PLAYBOOK_SIZE_STEPS["simple"], 5, 2)
    assert (lab["ha"], lab["elasticsearch"]) == ("single", False)
    assert (lab["alert_days"], lab["log_days"], lab["audit_days"]) == (30, 7, 30)


def _tier_choice(adv):
    """chooseBox for Production (guide floor) with the Large box as the fallback, and the envelope reasons."""
    prod = {"vcpu": D.GUIDE_MIN_VCPU, "ram_gb": D.GUIDE_MIN_RAM_GB, "disk_gb": D.GUIDE_MIN_DISK_GB, "disk_model": True}
    large = {"vcpu": 16, "ram_gb": 64, "disk_gb": D.GUIDE_REC_DISK_GB}
    script = (
        "const c=require(process.argv[1]);"
        "const x=JSON.parse(require('fs').readFileSync(0,'utf8'));"
        "console.log(JSON.stringify({box:c.chooseBox(x.inputs,x.coeffs,x.floor,x.large),"
        "env:c.envelopeReasons(x.inputs,x.env)}));"
    )
    return _node_run(
        script,
        {
            "inputs": asdict(adv),
            "coeffs": H.calc_defaults(H._coefficients()),
            "floor": prod,
            "large": large,
            "env": {"analysts": D.ENVELOPE_ANALYSTS, "alerts_per_hour": D.ENVELOPE_ALERTS_PER_HOUR},
        },
    )


def _tier_advanced(key):
    inputs = H.payload()["fills"]["tiers"][key]["inputs"]
    return M.Advanced(**inputs)


@node
def test_smb_gives_standard_with_no_warning():
    got = _tier_choice(_tier_advanced("smb"))
    assert (got["box"]["vcpu"], got["box"]["ram_gb"], got["box"]["disk_gb"]) == (
        D.GUIDE_MIN_VCPU,
        D.GUIDE_MIN_RAM_GB,
        D.GUIDE_MIN_DISK_GB,
    )
    assert got["box"]["beyond"] is False
    assert got["env"] == []


@node
def test_enterprise_needs_more_than_the_largest_measured_box():
    # 80,000 runs a day at the measured standard-install cost (5.5 + 0.79 x 10 vCPU-s) is about 12.4 vCPU of
    # playbooks alone; with 25 analysts at the 80% target that is past 16 vCPU, the largest size measured.
    got = _tier_choice(_tier_advanced("enterprise"))
    assert got["box"]["vcpu"] > 16
    assert got["box"]["why"] and got["box"]["why"][0].startswith("CPU:")


@node
def test_hyperscale_gives_large_with_the_beyond_envelope_warning():
    got = _tier_choice(_tier_advanced("hyperscale"))
    assert (got["box"]["vcpu"], got["box"]["ram_gb"]) == (16, 64)
    assert got["box"]["beyond"] is True
    assert any("analysts" in r for r in got["env"])
    assert any("alerts an hour" in r for r in got["env"])


def test_lab_disk_mode_gives_one_lab_partition_in_the_full_breakdown():
    import math

    lab = M.advanced(M.Advanced(disk_mode="lab", alerts_per_day=2400, users=3, alert_days=30, log_days=7))
    assert set(lab.partitions) == {"lab disk (measured use + growth)"}
    small = M.Advanced(alerts_per_day=2400, users=3, alert_days=30, log_days=7)
    assert lab.disk.value == f"{max(D.LAB_DISK_GB, math.ceil(M.lab_disk_need_gb(small)))} GB"
    assert lab.disk.value == f"{D.LAB_DISK_GB} GB"  # the preset-sized workload stays at the 80 GB floor
    guide = M.advanced(M.Advanced(alerts_per_day=2400, users=3, alert_days=30, log_days=7))
    assert "/var/lib/pgsql" in guide.partitions  # production keeps the guide partitions


def test_size_cards_use_the_model_analyst_limit():
    script = (
        "const c=require(process.argv[1]);const d=JSON.parse(require('fs').readFileSync(0,'utf8'));"
        "console.log(JSON.stringify([4,6,8,16,32].map(v=>c.uiSupportedUsers(v,d))));"
    )
    data = {
        "UI_SUPPORTED_USERS_STANDARD": D.UI_SUPPORTED_USERS_STANDARD,
        "UI_SUPPORTED_USERS_6VCPU": D.UI_SUPPORTED_USERS_6VCPU,
    }
    out = subprocess.run(
        ["node", "-e", script, str(H.ASSETS / "calc.js")],
        input=json.dumps(data),
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(out.stdout) == [D.ui_supported_users(v) for v in (4, 6, 8, 16, 32)]
    app = (H.ASSETS / "app.js").read_text(encoding="utf-8")
    assert "TuneCalc.uiSupportedUsers(p.vcpu" in app
    assert '"Good for " + p.users' not in app  # the preset's example user count is not a capacity


def test_lab_card_never_shows_zero_analysts():
    app = (H.ASSETS / "app.js").read_text(encoding="utf-8")
    body = app[app.index("function sizeCardAnalysts") : app.index("function renderSizeCards")]
    assert "fit > 0" in body and "Too small for your alert and playbook load" in body
    assert "Recommended for about" not in app


def test_size_cards_are_compact_and_detail_sits_under_the_row():
    app = (H.ASSETS / "app.js").read_text(encoding="utf-8")
    assert '"recommended": "Medium"' in app  # no clash with the RECOMMENDED tag
    assert "labFacts" not in app
    assert '$("#size-detail").innerHTML = sizeDetail(' in app
    assert 'id="size-detail"' in (H.ASSETS / "page.html").read_text(encoding="utf-8")


def test_measured_section_leads_with_the_standard_install():
    app = (H.ASSETS / "app.js").read_text(encoding="utf-8")
    body = app[app.index("function renderBench") :]
    assert body.index("standardSection()") < body.index("Small lab profile (6 vCPU) experiments")
    assert 'r.label + " p50"' not in app  # legends name the box size, not a run


@node
def test_scenario_table_js_matches_python():
    for d, u, p, st in [(2400, 26, 4, 12), (2400, 41, 4, 12), (20000, 26, 4, 12), (40000, 30, 4, 12), (100, 5, 1, 5)]:
        adv = M.Advanced(alerts_per_day=d, users=u, playbooks_per_alert=p, steps_per_playbook=st, connectors=2)
        js = _tier_choice(adv)["box"]
        floor = {
            "vcpu": D.GUIDE_MIN_VCPU,
            "ram_gb": D.GUIDE_MIN_RAM_GB,
            "disk_gb": D.GUIDE_MIN_DISK_GB,
            "disk_model": True,
        }
        py = M.choose_box(adv, floor, {"vcpu": 16, "ram_gb": 64, "disk_gb": D.GUIDE_REC_DISK_GB})
        assert (js["vcpu"], js["ram_gb"], js["beyond"]) == (py["vcpu"], py["ram_gb"], py["beyond"]), (d, u)
        assert js["why"] == py["why"], (d, u)
