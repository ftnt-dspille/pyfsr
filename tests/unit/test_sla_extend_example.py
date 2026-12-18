"""``examples/sla_extend_module.py``: the end-of-run summary, the check list and ``--escalate``."""

import importlib.util
import json
from argparse import Namespace
from pathlib import Path

import pytest

from pyfsr.authoring import compile_playbook_yaml

_PATH = Path(__file__).resolve().parents[2] / "examples" / "sla_extend_module.py"
_spec = importlib.util.spec_from_file_location("sla_extend_module", _PATH)
assert _spec and _spec.loader
sla = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sla)

IRIS = {
    "Awaiting Action": "/api/3/picklists/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
    "Met": "/api/3/picklists/bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
    "Missed": "/api/3/picklists/cccccccc-cccc-4ccc-8ccc-cccccccccccc",
}


def _args(**kw):
    base = {
        "ack_status": "Live",
        "resp_status": "Closed",
        "no_views": False,
        "no_schedule": False,
        "cron": "*/5 * * * *",
        "escalate": False,
    }
    return Namespace(**{**base, **kw})


def test_summary_counts_table_and_json():
    s = sla.Summary("warrooms", dry=False)
    s.add("field warrooms.slaAckDate", "added")
    s.add("template Critical", "updated", "ack 1 min, response 2 min")
    s.add("schedule x", "unchanged", "cron */5 * * * *")
    assert s.counts() == {"added": 1, "updated": 1, "unchanged": 1}
    text = s.table()
    assert text.splitlines()[0].split("|")[0].strip() == "object"
    assert "template Critical" in text and text.endswith("1 added, 1 updated, 1 unchanged")
    s.checks = [{"where": "SLA Templates", "what": "open a row"}]
    doc = json.loads(s.to_json())
    assert doc["module"] == "warrooms" and doc["dry_run"] is False
    assert [r["change"] for r in doc["changes"]] == ["added", "updated", "unchanged"]
    assert doc["check_now"] == [{"where": "SLA Templates", "what": "open a row"}]
    assert s.check_list() == "  1. SLA Templates: open a row"


def test_summary_rejects_unknown_change_and_marks_dry_run():
    s = sla.Summary("m", dry=True)
    with pytest.raises(ValueError):
        s.add("x", "deleted")
    s.add("x", "added")
    assert "would be" in s.table().splitlines()[0]


def test_finish_json_goes_to_stdout_and_progress_to_stderr(capsys):
    sla._JSON = True
    try:
        sla.log("progress")
        s = sla.Summary("m", dry=False)
        s.add("x", "added")
        s.finish(as_json=True)
    finally:
        sla._JSON = False
    out, err = capsys.readouterr()
    assert json.loads(out)["counts"]["added"] == 1
    assert err.strip() == "progress"


def test_pick_owner_field():
    assert sla.pick_owner_field({"title", "launchedBy"}) == "launchedBy"
    assert sla.pick_owner_field({"assignedTo", "launchedBy"}) == "assignedTo"
    assert sla.pick_owner_field({"title"}) == "createUser"
    assert sla.pick_owner_field({"title", "custom"}, "custom") == "custom"
    with pytest.raises(SystemExit):
        sla.pick_owner_field({"title"}, "nope")


@pytest.mark.skipif(importlib.util.find_spec("fsr_playbooks") is None, reason="needs the fsr_playbooks extra")
def test_default_yaml_has_no_escalation_and_compiles():
    text = sla.render_yaml("warrooms", "status", "severity", IRIS)
    assert "Comment Breach" not in text and "Notify Owner" not in text
    assert "parameters: [record_iri, kind]" in text and "#ESC#" not in text and "#STD#" not in text
    assert compile_playbook_yaml(text).ok


@pytest.mark.skipif(importlib.util.find_spec("fsr_playbooks") is None, reason="needs the fsr_playbooks extra")
def test_escalate_yaml_comments_and_mails_the_owner_and_compiles():
    text = sla.render_yaml("warrooms", "status", "severity", IRIS, escalate=True, owner_field="launchedBy")
    assert "parameters: [record_iri, kind, owner_email, record_name]" in text
    assert "name: Comment Breach" in text and "name: Notify Owner" in text
    assert "vars.item['launchedBy'].email" in text
    assert "warrooms:" in text  # the comment links to the record through the module's own field
    assert "#ESC#" not in text and "#STD#" not in text
    result = compile_playbook_yaml(text)
    assert result.ok, result.errors


def test_check_list_covers_templates_view_schedule_playbooks_and_a_test_record():
    wheres = [c["where"] for c in sla.check_list("warrooms", "War Room", _args(), "launchedBy")]
    assert wheres[0].startswith("SLA Templates")
    assert any("detail view" in w for w in wheres)
    assert any("Schedules" in w for w in wheres)
    assert any("Playbooks" in w for w in wheres)
    assert wheres[-1] == "a test War Room"


def test_check_list_adapts_to_flags():
    plain = sla.check_list("m", "M", _args(no_views=True, no_schedule=True), "createUser")
    text = json.dumps(plain)
    assert "--no-views" in text and "none created" in text
    esc = sla.check_list("m", "M", _args(escalate=True), "launchedBy")
    assert "launchedBy" in json.dumps(esc) and len(esc) == len(sla.check_list("m", "M", _args(), "x")) + 1


def test_mail_config_swaps_the_send_email_step_for_a_connector_step():
    text = sla.render_yaml("warrooms", "status", "severity", IRIS, True, "launchedBy", "lab-mailsink")
    assert "type: connector" in text and "config: lab-mailsink" in text
    assert "type: send_email" not in text and "#CONN#" not in text and "#MAIL#" not in text
    assert "to_recipients" in text
    plain = sla.render_yaml("warrooms", "status", "severity", IRIS, True, "launchedBy")
    assert "type: send_email" in plain and "type: connector" not in plain
    off = sla.render_yaml("warrooms", "status", "severity", IRIS, False, "launchedBy", "lab-mailsink")
    assert "Notify Owner" not in off


def test_mail_agent_adds_on_remote():
    text = sla.render_yaml("m", "status", "severity", IRIS, True, "launchedBy", "cfg", "edge-1")
    assert "on_remote: edge-1" in text
    assert "on_remote" not in sla.render_yaml("m", "status", "severity", IRIS, True, "launchedBy", "cfg")
