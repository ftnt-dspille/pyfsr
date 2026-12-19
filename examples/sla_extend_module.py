"""Extend the SLA Management solution pack to another module (tasks, a custom module, ...).

The SLA Management pack (Content Hub, 2.0.0) only knows ``alerts`` and ``incidents``:
its playbooks, its ``sla_template`` fields (``alertAckTime``, ``incAckTime`` ...) and the
SLA fields on the two modules are hard-wired to them. There is no "module" parameter, so
supporting another module means cloning the pattern. This script does that, idempotently:

1. Adds six SLA fields to ``--module``: ``slaAckDueDate``, ``slaRespDueDate``,
   ``slaAckDate``, ``slaRespDate`` (epoch datetimes) and ``slaAckStatus`` /
   ``slaRespStatus`` (the pack's ``SLAState`` picklist: Awaiting Action, Met, Missed ...).
2. Adds four per-module fields to the ``sla_template`` module (``<module>_ackTime``,
   ``<module>_resTime`` in minutes, ``<module>_ackTrackedOn`` / ``<module>_resTrackedOn``
   picklists bound to the module's status picklist), so one SLA Templates row per
   severity carries the numbers for alerts, cases and your module.
3. Fills those fields on the existing templates (``--template Critical=60,240`` or, by
   default, a copy of the pack's alert times).
4. Imports one playbook collection ``SLA - <module>`` with four playbooks:
   * ``[01] Set due dates (Upon Create)``: reads the severity's template, sets the ack and
     response due dates (create time + minutes) and both statuses to Awaiting Action.
   * ``[02] Capture ack/response (Upon Update)``: when the status changes to the template's
     "tracked on" value, stamps the ack / response date and sets Met or Missed.
   * ``[03] Check for SLA violations``: finds records whose due date has passed and still
     Awaiting Action (server-side filter, so no 30-row cap), and calls
   * ``[04] Mark breached``: sets the status to Missed. Add your escalation (notify,
     reassign, raise severity) to this one.
5. Creates a schedule that runs ``[03]`` (default every 5 minutes).
6. Shows it in the UI (skip with ``--no-views``): the SLA Templates detail and form views get a
   "<Module> SLA" section beside "Case SLA" / "Alert SLA", and the module's detail view gets the
   alert detail's SLA block (due dates, actual dates, status, countdown clocks). Each default template
   is saved under ``--backup-dir`` before it changes (once; a rerun keeps the original) and a rerun
   changes nothing. ``--remove-views`` takes the sections out again.

7. Ends with a summary table of every change (object | added/updated/unchanged | detail) and a
   "Check these now" list (SLA Templates page, the module's detail/form view, the schedule, the
   playbook collection, a test record to create). ``--json`` prints both as one JSON document on
   stdout (progress goes to stderr).
8. ``--escalate`` (off by default) makes ``[04] Mark breached`` also comment on the record and email
   its owner (``--owner-field``, default the first of assignedTo, assignee, incidentLead,
   launchedBy that the module has, else createUser). The mail uses the platform's Send Email step;
   ``--mail-config NAME`` sends it through that SMTP connector configuration instead (needed when the
   system email settings are not the relay you want, for example an agent-bound configuration).

Differences from the pack, on purpose: business hours / holidays (the pack calls the SLA
Calculator connector) are not used, due = create time + minutes; pause/resume on a
"pause" status and multi-tenant templates are not copied. Add them to ``[01]``/``[02]``
following the pack's ``Alert - [02] Capture Acknowledge SLA`` playbook if needed.

``--module`` needs a status picklist field (``--status-field``) and a ``Severity`` picklist
field (``--severity-field``; added if missing). Publishing the schema is appliance-wide, so
``--dry-run`` first and read what is pending.

Usage::

    python examples/sla_extend_module.py --module tasks \\
        --ack-status "In progress" --resp-status Completed --dry-run
    python examples/sla_extend_module.py --module my_module \\
        --ack-status "In Progress" --resp-status Done \\
        --template Critical=1,2 --template High=30,120

Known platform quirk (box 8.0.1): a field added to ``sla_template`` accepts its first value
but silently ignores later changes, so pick ``--template`` values on the first run.

Connection: ``--env-file`` (see ``FortiSOAR.from_env_file``) or the ``FSR_*`` environment.
"""

# ruff: noqa: E501  (the embedded playbook YAML has long Jinja lines)
from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path

from pyfsr import FortiSOAR
from pyfsr.authoring import compile_playbook_yaml, format_diagnostic

SEVERITIES = ("Minimal", "Low", "Medium", "High", "Critical")


_JSON = False  # --json: progress goes to stderr so stdout stays one JSON document


def log(text: str = "") -> None:
    print(text, file=sys.stderr if _JSON else sys.stdout)


def say(dry: bool, text: str) -> None:
    log(("[dry-run] would " if dry else "") + text)


class Summary:
    """What the run did, one row per object: added, updated or unchanged (in a dry run: would be)."""

    CHANGES = ("added", "updated", "unchanged")

    def __init__(self, module: str, dry: bool) -> None:
        self.module, self.dry = module, dry
        self.rows: list[dict[str, str]] = []
        self.checks: list[dict[str, str]] = []

    def add(self, obj: str, change: str, detail: str = "") -> None:
        if change not in self.CHANGES:
            raise ValueError(f"change must be one of {self.CHANGES}, got {change!r}")
        self.rows.append({"object": obj, "change": change, "detail": detail})

    def counts(self) -> dict[str, int]:
        return {c: sum(1 for r in self.rows if r["change"] == c) for c in self.CHANGES}

    def table(self) -> str:
        head = ("object", "change (dry run: would be)" if self.dry else "change", "detail")
        width = [
            max(len(str(r)) for r in col) for col in zip(head, *[tuple(r.values()) for r in self.rows], strict=True)
        ]
        fmt = " | ".join(f"{{:<{w}}}" for w in width)
        lines = [fmt.format(*head), "-+-".join("-" * w for w in width)]
        lines += [fmt.format(*r.values()) for r in self.rows]
        c = self.counts()
        lines.append(f"{c['added']} added, {c['updated']} updated, {c['unchanged']} unchanged")
        return "\n".join(lines)

    def check_list(self) -> str:
        return "\n".join(f"  {i}. {c['where']}: {c['what']}" for i, c in enumerate(self.checks, 1))

    def to_json(self) -> str:
        doc = {
            "module": self.module,
            "dry_run": self.dry,
            "changes": self.rows,
            "counts": self.counts(),
            "check_now": self.checks,
        }
        return json.dumps(doc, indent=2)

    def finish(self, as_json: bool) -> None:
        if as_json:
            print(self.to_json())
            return
        log("\nSummary" + (" (dry run, nothing was changed)" if self.dry else ""))
        log(self.table())
        log("\nCheck these now")
        log(self.check_list())


# --------------------------------------------------------------------------- playbooks
YAML = """\
collection: SLA - __MODULE__
uuid: __COLL_UUID__
description: SLA due dates, ack/response capture and breach check for __MODULE__ (generated by sla_extend_module.py)
visible: true
playbooks:
- name: __MODULE__ - SLA [01] Set due dates (Upon Create)
  uuid: __PB1__
  tags: [SLA, PostCreate]
  is_active: true
  trigger_step_id: start
  steps:
  - type: start_on_create
    name: Start
    module: __MODULE__
    next: get_sla_template
  - type: find_record
    name: Get SLA Template
    module: sla_template?$limit=1
    filters:
    - field: incSeverity
      operator: eq
      type: object
      value: "{{vars.input.records[0].__SEVFIELD__['@id']}}"
    next: sla_template_found
  - type: decision
    name: SLA Template Found
    conditions:
    - display: Found
      when: "{{vars.steps.Get_SLA_Template | length > 0}}"
      next: set_due_dates
    - display: Not found
      default: true
      next: no_sla
  - type: end
    name: No SLA
  - type: update_record
    name: Set Due Dates
    module: __MODULE__
    operation: Overwrite
    record: "{{vars.input.records[0]['@id']}}"
    fields:
      slaAckDueDate: "{{vars.input.records[0].createDate + (vars.steps.Get_SLA_Template[0]['__MODULE___ackTime'] | int * 60)}}"
      slaRespDueDate: "{{vars.input.records[0].createDate + (vars.steps.Get_SLA_Template[0]['__MODULE___resTime'] | int * 60)}}"
      slaAckStatus: '__AWAIT__'
      slaRespStatus: '__AWAIT__'
- name: __MODULE__ - SLA [02] Capture ack/response (Upon Update)
  uuid: __PB2__
  tags: [SLA, PostUpdate]
  is_active: true
  trigger_step_id: start
  steps:
  - type: start_on_update
    name: Start
    module: __MODULE__
    trigger_filter:
      logic: AND
      limit: 30
      sort: []
      filters:
      - type: object
        field: __STATUSFIELD__
        operator: changed
        _value: {display: '', itemValue: ''}
    next: get_sla_template
  - type: find_record
    name: Get SLA Template
    module: sla_template?$limit=1
    filters:
    - field: incSeverity
      operator: eq
      type: object
      value: "{{vars.input.records[0].__SEVFIELD__['@id']}}"
    next: capture_ack
  - type: update_record
    name: Capture Ack
    module: __MODULE__
    operation: Overwrite
    record: "{{vars.input.records[0]['@id']}}"
    when: "{{vars.steps.Get_SLA_Template | length > 0 and not vars.input.records[0].slaAckDate and vars.input.records[0].__STATUSFIELD__.itemValue == vars.steps.Get_SLA_Template[0]['__MODULE___ackTrackedOn'].itemValue}}"
    fields:
      slaAckDate: "{{vars.input.records[0].modifyDate}}"
      slaAckStatus: '{% if vars.input.records[0].modifyDate <= vars.input.records[0].slaAckDueDate %}__MET__{% else %}__MISSED__{% endif %}'
    next: capture_response
  - type: update_record
    name: Capture Response
    module: __MODULE__
    operation: Overwrite
    record: "{{vars.input.records[0]['@id']}}"
    when: "{{vars.steps.Get_SLA_Template | length > 0 and not vars.input.records[0].slaRespDate and vars.input.records[0].__STATUSFIELD__.itemValue == vars.steps.Get_SLA_Template[0]['__MODULE___resTrackedOn'].itemValue}}"
    fields:
      slaRespDate: "{{vars.input.records[0].modifyDate}}"
      slaRespStatus: '{% if vars.input.records[0].modifyDate <= vars.input.records[0].slaRespDueDate %}__MET__{% else %}__MISSED__{% endif %}'
- name: __MODULE__ - SLA [03] Check for SLA violations
  uuid: __PB3__
  tags: [SLA, Scheduled]
  is_active: true
  trigger_step_id: start
  steps:
  - type: start
    name: Start
    next: find_ack_breaches
  - type: find_record
    name: Find Ack Breaches
    module: __MODULE__?$limit=200
    logic: AND
    filters:
    - field: slaAckStatus
      operator: eq
      type: object
      value: '__AWAIT__'
    - field: slaAckDueDate
      operator: lt
      type: datetime
      value: "{{globalVars.Current_Date}}"
    next: mark_ack_breaches
  - type: workflow_reference
    name: Mark Ack Breaches
    workflowReference: __PB4IRI__
    apply_async: false
    for_each:
      item: "{{vars.steps.Find_Ack_Breaches}}"
      condition: ''
    child_args:
      record_iri: "{{vars.item['@id']}}"
      kind: ack
#ESC#      owner_email: "{{vars.item['__OWNERFIELD__'].email if vars.item['__OWNERFIELD__'] else ''}}"
#ESC#      record_name: "{{vars.item.title or vars.item.name or vars.item.uuid}}"
    next: find_response_breaches
  - type: find_record
    name: Find Response Breaches
    module: __MODULE__?$limit=200
    logic: AND
    filters:
    - field: slaRespStatus
      operator: eq
      type: object
      value: '__AWAIT__'
    - field: slaRespDueDate
      operator: lt
      type: datetime
      value: "{{globalVars.Current_Date}}"
    next: mark_response_breaches
  - type: workflow_reference
    name: Mark Response Breaches
    workflowReference: __PB4IRI__
    apply_async: false
    for_each:
      item: "{{vars.steps.Find_Response_Breaches}}"
      condition: ''
    child_args:
      record_iri: "{{vars.item['@id']}}"
      kind: resp
#ESC#      owner_email: "{{vars.item['__OWNERFIELD__'].email if vars.item['__OWNERFIELD__'] else ''}}"
#ESC#      record_name: "{{vars.item.title or vars.item.name or vars.item.uuid}}"
- name: __MODULE__ - SLA [04] Mark breached
  uuid: __PB4__
  tags: [SLA, Subroutine]
  is_active: true
#STD#  parameters: [record_iri, kind]
#ESC#  parameters: [record_iri, kind, owner_email, record_name]
  trigger_step_id: start
  steps:
  - type: start
    name: Start
    next: mark_ack_missed
  - type: update_record
    name: Mark Ack Missed
    module: __MODULE__
    operation: Overwrite
    record: "{{vars.input.params.record_iri}}"
    when: "{{vars.input.params.kind == 'ack'}}"
    fields:
      slaAckStatus: '__MISSED__'
    next: mark_response_missed
  - type: update_record
    name: Mark Response Missed
    module: __MODULE__
    operation: Overwrite
    record: "{{vars.input.params.record_iri}}"
    when: "{{vars.input.params.kind == 'resp'}}"
    fields:
      slaRespStatus: '__MISSED__'
#ESC#    next: comment_breach
#ESC#  - type: create_record
#ESC#    name: Comment Breach
#ESC#    module: comments
#ESC#    fields:
#ESC#      content: "SLA breach: the {{'acknowledge' if vars.input.params.kind == 'ack' else 'response'}} SLA of {{vars.input.params.record_name}} was missed."
#ESC#      __MODULE__:
#ESC#      - "{{vars.input.params.record_iri}}"
#ESC#    next: notify_owner
#MAIL#  - type: send_email
#MAIL#    name: Notify Owner
#MAIL#    when: "{{vars.input.params.owner_email}}"
#MAIL#    to: ["{{vars.input.params.owner_email}}"]
#MAIL#    subject: "SLA breach: {{vars.input.params.record_name}}"
#MAIL#    body: "The {{'acknowledge' if vars.input.params.kind == 'ack' else 'response'}} SLA of {{vars.input.params.record_name}} was missed. Open it: {{vars.input.params.record_iri}}"
#CONN#  - type: connector
#CONN#    name: Notify Owner
#CONN#    connector: smtp
#CONN#    operation: send_email
#CONN#    config: __MAILCONFIG__
#AGENT#    on_remote: __MAILAGENT__
#CONN#    when: "{{vars.input.params.owner_email}}"
#CONN#    params:
#CONN#      to_recipients: "{{vars.input.params.owner_email}}"
#CONN#      subject: "SLA breach: {{vars.input.params.record_name}}"
#CONN#      body: "The {{'acknowledge' if vars.input.params.kind == 'ack' else 'response'}} SLA of {{vars.input.params.record_name}} was missed. Open it: {{vars.input.params.record_iri}}"
"""

# alert SLA field -> the extended module's field, used when copying the alert detail "SLA Details" section
ALERT_TO_MODULE = {
    "dueBy": "slaAckDueDate",
    "respDueDate": "slaRespDueDate",
    "ackDate": "slaAckDate",
    "respDate": "slaRespDate",
    "ackSlaStatus": "slaAckStatus",
    "respSlaStatus": "slaRespStatus",
}


def module_label(pub: object, mod: str) -> str:
    """The module's singular display name ("War Room"), or its type name."""
    desc = getattr(pub, "descriptions", None)
    singular = desc.get("singular") if isinstance(desc, dict) else getattr(desc, "singular", None)
    return singular or mod


class _Found:
    def __init__(self, widget: dict, row: dict) -> None:
        self.widget, self.row = widget, row
        self.title = (widget.get("config") or {}).get("title")


def _tiles(template: object) -> list[_Found]:
    """Every widget in the template with the row it sits in, tabs and nested rows included."""
    out: list[_Found] = []

    def walk(node: object, row: dict | None) -> None:
        if isinstance(node, dict):
            if isinstance(node.get("columns"), list) and "wid" in node:
                row = node
            if "type" in node and isinstance(node.get("config"), dict) and row is not None:
                out.append(_Found(node, row))
            for v in node.values():
                walk(v, row)
        elif isinstance(node, list):
            for v in node:
                walk(v, row)

    walk(template["config"], None)  # type: ignore[index]
    return out


def _mentions(tile: object, field: str) -> bool:
    return f'"{field}"' in json.dumps(tile.widget)  # type: ignore[attr-defined]


def _backup(template: object, module: str, kind: str, backup_dir: Path) -> None:
    """Save the template as it is now, once: a rerun never overwrites the original."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    path = backup_dir / f"{module}-{kind}-{template.uuid}.json"  # type: ignore[attr-defined]
    if not path.exists():
        path.write_text(json.dumps(dict(template), indent=2, default=str))  # type: ignore[call-overload]
        log(f"  backup: {path}")


def _tile_spec(widget: dict, rename: dict[str, str]) -> dict:
    """A widget copied for another module: fresh ``wid`` (the layout adds it), fields renamed."""
    text = json.dumps(widget)
    for old, new in rename.items():
        text = text.replace(f'"{old}"', f'"{new}"')
    out = json.loads(text)
    out["config"].pop("wid", None)
    for key in ("slapaused",):  # the alert pause fields do not exist on the module
        out["config"].pop(key, None)
    return out


def sla_views(
    fsr: FortiSOAR,
    mod: str,
    label: str,
    dry: bool,
    backup_dir: Path,
    remove: bool = False,
    summary: Summary | None = None,
) -> None:
    """Show the SLA fields in the UI: three edits, each skipped when already there, each backed up.

    * ``sla_template`` detail and form get a "<label> SLA" section with the four per-module fields,
      next to the pack's "Case SLA" / "Alert SLA" ones;
    * the module's detail view gets the alert detail's SLA block (due dates, actual dates, status,
      two countdown clocks) in a row under the header.

    Only each module's default template is edited. ``remove=True`` takes those sections out again.
    Each outcome is also recorded in ``summary`` when one is given.
    """
    summary = summary or Summary(mod, dry)
    vt = fsr.view_templates
    title = f"{label} SLA"
    ack, res = f"{mod}_ackTime", f"{mod}_resTime"
    ack_on, res_on = f"{mod}_ackTrackedOn", f"{mod}_resTrackedOn"

    def group(kind: str) -> dict:
        field = {"highlightMode": True, "linky": True, "readOnly": False}
        cols = [
            {"style": "col-lg-6", "fields": [{"name": ack_on, **field}, {"name": res_on, **field}]},
            {"style": "col-lg-6", "fields": [{"name": ack, **field}, {"name": res, **field}]},
        ]
        cfg = {"rows": [{"columns": cols, "style": "display-in-line"}], "title": title}
        return {"type": "formGroup" if kind == "form" else "editableFormGroup", "config": cfg}

    def edit(module: str, kind: str, mine, actions_add: list[dict]) -> None:
        tpl = vt.get_default_template(module, kind)
        if tpl is None:
            log(f"  {module} {kind}: no default template, skipped")
            summary.add(f"{module} {kind} view", "unchanged", "no default template, skipped")
            return
        present = [t for t in _tiles(tpl) if mine(t)]
        if remove:
            rows = {t.row["wid"] for t in present}
            if not rows:
                log(f"  {module} {kind}: nothing to remove")
                summary.add(f"{module} {kind} view", "unchanged", "no SLA section to remove")
                return
            say(dry, f"remove the SLA section from {module} {kind} template {tpl.name!r}")
            if not dry:
                _backup(tpl, module, kind, backup_dir)
                vt.update_layout(tpl.uuid, [{"action": "remove_row", "wid": w} for w in rows])
            summary.add(f"{module} {kind} view", "updated", f"SLA section removed from {tpl.name!r}")
            return
        if present:
            log(f"  {module} {kind}: SLA section already there")
            summary.add(f"{module} {kind} view", "unchanged", "SLA section already there")
            return
        say(dry, f"add the SLA section to {module} {kind} template {tpl.name!r}")
        if not dry:
            _backup(tpl, module, kind, backup_dir)
            vt.update_layout(tpl.uuid, actions_add)
        summary.add(f"{module} {kind} view", "added", f"SLA section added to {tpl.name!r}")

    for kind in ("detail", "form"):
        edit(
            "sla_template",
            kind,
            lambda t: t.widget.get("type") in ("formGroup", "editableFormGroup") and _mentions(t, ack),
            [{"action": "add_row", "columns": [{"style": "col-lg-12", "widgets": [group(kind)]}]}],
        )

    alert = vt.get_default_template("alerts", "detail")
    block = next((t for t in _tiles(alert) if t.title == "SLA Details"), None) if alert else None
    if block is None:
        log("  alerts detail has no 'SLA Details' section to copy; module view skipped")
        summary.add(f"{mod} detail view", "unchanged", "alerts detail has no 'SLA Details' section to copy")
        return
    columns = [
        {"style": c.get("style"), "widgets": [_tile_spec(w, ALERT_TO_MODULE) for w in c.get("widgets") or []]}
        for c in block.row["columns"]
    ]
    edit(
        mod,
        "detail",
        lambda t: t.title == "SLA Details" and _mentions(t, "slaAckDueDate"),
        [{"action": "add_row", "columns": columns, "index": 1}],
    )


OWNER_FIELDS = ("assignedTo", "assignee", "incidentLead", "launchedBy")


def pick_owner_field(fields: object, wanted: str | None = None) -> str:
    """The person field ``--escalate`` mails: ``--owner-field``, else the first usual one the module has."""
    names = set(fields)  # type: ignore[call-overload]
    if wanted:
        if wanted not in names:
            raise SystemExit(f"--owner-field {wanted!r} is not a field of the module")
        return wanted
    return next((f for f in OWNER_FIELDS if f in names), "createUser")


def resolve_mail_config(fsr: FortiSOAR, name: str, agent: str | None) -> str:
    """The SMTP configuration's id: the compiler cannot find an agent-bound configuration by name.

    ``name`` may already be an id. With ``agent`` (an access node name) only that node's configurations count.
    """
    if len(name) == 36 and name.count("-") == 4:
        return name
    agent_id = None
    if agent:
        agent_id = next(
            (a.get("agent_id") or a.get("agentId") for a in map(dict, fsr.agents.list()) if a.get("name") == agent),
            None,
        )
        if agent_id is None:
            raise SystemExit(f"--mail-agent {agent!r} is not a known access node")
    hits = [
        c for c in fsr.connectors.list_configurations() if c.name == name and (agent_id is None or c.agent == agent_id)
    ]
    if not hits:
        raise SystemExit(f"--mail-config {name!r} not found" + (f" on {agent!r}" if agent else ""))
    return str(hits[0].config_id)


def render_yaml(
    module: str,
    status_field: str,
    severity_field: str,
    iris: dict[str, str],
    escalate: bool = False,
    owner_field: str = "createUser",
    mail_config: str | None = None,
    mail_agent: str | None = None,
) -> str:
    ns = uuid.UUID("5d1c1d52-8c6b-4f7e-a0d6-2d5b0f0e7a10")  # fixed so re-runs map to the same ids
    subs = {
        "__COLL_UUID__": str(uuid.uuid5(ns, f"{module}:collection")),
        "__PB1__": str(uuid.uuid5(ns, f"{module}:pb1")),
        "__PB2__": str(uuid.uuid5(ns, f"{module}:pb2")),
        "__PB3__": str(uuid.uuid5(ns, f"{module}:pb3")),
        "__PB4__": str(uuid.uuid5(ns, f"{module}:pb4")),
        "__PB4IRI__": "/api/3/workflows/" + str(uuid.uuid5(ns, f"{module}:pb4")),
        "__STATUSFIELD__": status_field,
        "__SEVFIELD__": severity_field,
        "__AWAIT__": iris["Awaiting Action"],
        "__MET__": iris["Met"],
        "__MISSED__": iris["Missed"],
    }
    subs["__OWNERFIELD__"] = owner_field
    subs["__MAILCONFIG__"] = mail_config or ""
    keep = ["#ESC#", "#CONN#" if mail_config else "#MAIL#"] if escalate else ["#STD#"]
    subs["__MAILAGENT__"] = mail_agent or ""
    if escalate and mail_config and mail_agent:
        keep.append("#AGENT#")
    marks = ("#ESC#", "#STD#", "#MAIL#", "#CONN#", "#AGENT#")
    lines = []
    for ln in YAML.splitlines():
        mark = next((m for m in marks if ln.startswith(m)), None)
        if mark is None:
            lines.append(ln)
        elif mark in keep:
            lines.append(ln.removeprefix(mark))
    text = "\n".join(lines) + "\n"
    for k, v in sorted(subs.items(), key=lambda kv: -len(kv[0])):
        text = text.replace(k, v)
    return text.replace("__MODULE__", module)


# --------------------------------------------------------------------------- main
def check_list(mod: str, label: str, args: argparse.Namespace, owner_field: str) -> list[dict[str, str]]:
    """What to open in the UI after the run, in the order it is worth looking."""
    checks = [
        {
            "where": "SLA Templates (module list, one row per severity)",
            "what": f"open a row: the '{label} SLA' section shows ack/response minutes and 'tracked on' "
            f"({args.ack_status} / {args.resp_status})",
        },
        {
            "where": f"{label} detail view (and the SLA Templates form view)",
            "what": "the SLA Details block: due dates, actual dates, status, two countdown clocks"
            if not args.no_views
            else "views were left alone (--no-views): add the SLA block yourself or rerun without it",
        },
        {
            "where": "Automation > Schedules" if not args.no_schedule else "Automation > Schedules (none created)",
            "what": f"'SLA - {mod} - Check for SLA violations' is enabled, cron {args.cron}"
            if not args.no_schedule
            else "run '[03] Check for SLA violations' by hand or create your own schedule",
        },
        {
            "where": "Automation > Playbooks",
            "what": f"collection 'SLA - {mod}' with [01] to [04], all active"
            + (f"; [04] comments and mails the record's {owner_field}" if args.escalate else ""),
        },
        {
            "where": f"a test {label}",
            "what": "create one with Severity Critical: both statuses read Awaiting Action and the due dates are set; "
            f"move it to '{args.ack_status}' and the ack status turns Met",
        },
    ]
    if args.escalate:
        checks.append(
            {
                "where": "the mail sink or the owner's inbox",
                "what": "a breach mail arrives for an overdue record (the comment is on the record)",
            }
        )
    return checks


def parse_templates(items: list[str]) -> dict[str, tuple[int, int]]:
    out: dict[str, tuple[int, int]] = {}
    for item in items:
        try:
            sev, mins = item.split("=", 1)
            ack, res = (int(x) for x in mins.split(","))
        except ValueError:
            raise SystemExit(f"--template wants Severity=ackMinutes,respMinutes, got {item!r}") from None
        if sev not in SEVERITIES:
            raise SystemExit(f"--template severity must be one of {SEVERITIES}, got {sev!r}")
        out[sev] = (ack, res)
    return out


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--module", required=True, help="module type to extend (e.g. tasks, my_module)")
    p.add_argument("--status-field", default="status", help="status picklist field on the module (default: status)")
    p.add_argument("--severity-field", default="severity", help="Severity picklist field (added if missing)")
    p.add_argument("--ack-status", required=True, help="status value that counts as acknowledged")
    p.add_argument("--resp-status", required=True, help="status value that counts as responded/resolved")
    p.add_argument("--template", action="append", default=[], metavar="SEV=ACK,RESP", help="minutes per severity")
    p.add_argument("--cron", default="*/5 * * * *", help="schedule for the breach check (default every 5 min)")
    p.add_argument("--no-schedule", action="store_true", help="do not create the breach-check schedule")
    p.add_argument("--force", action="store_true", help="re-import the playbooks even if the collection exists")
    p.add_argument("--no-views", action="store_true", help="leave the view templates alone")
    p.add_argument("--remove-views", action="store_true", help="only take the SLA sections out of the view templates")
    p.add_argument("--backup-dir", default="sla_view_backups", help="where each template is saved before it changes")
    p.add_argument("--env-file", help="FortiSOAR.from_env_file path (default: process environment)")
    p.add_argument("--dry-run", action="store_true", help="print what would change; change nothing")
    p.add_argument("--json", action="store_true", help="print the summary and check list as JSON (progress on stderr)")
    p.add_argument(
        "--escalate",
        action="store_true",
        help="[04] Mark breached also comments on the record and emails its owner (off by default)",
    )
    p.add_argument(
        "--mail-config",
        help="SMTP connector configuration name for the --escalate mail (default: the platform's Send Email step)",
    )
    p.add_argument("--mail-agent", help="access node (agent) that holds --mail-config, when it is not on the hub")
    p.add_argument(
        "--owner-field",
        help="person field --escalate mails (default: assignedTo, assignee, incidentLead, launchedBy, createUser)",
    )
    args = p.parse_args()
    global _JSON
    _JSON = args.json
    dry, mod = args.dry_run, args.module
    summary = Summary(mod, dry)
    overrides = parse_templates(args.template)

    fsr = FortiSOAR.from_env_file(args.env_file) if args.env_file else FortiSOAR.from_env()
    admin = fsr.modules_admin
    if args.remove_views:
        pub = admin.get_published(mod)
        label = module_label(pub, mod)
        sla_views(fsr, mod, label, dry, Path(args.backup_dir), remove=True, summary=summary)
        summary.checks = [{"where": f"{label} detail view and SLA Templates", "what": "the SLA section is gone"}]
        summary.finish(args.json)
        return 0

    # 0. prerequisites ------------------------------------------------------------
    if not fsr.sla.installed():
        say(
            dry, "fail: the SLA Management pack is not installed (fsr.solution_packs.install('sLAManagement', '2.0.0'))"
        )
        return 2
    log("pack: SLA Management installed")
    desc = fsr.modules.describe(mod)
    fields = {f.name: f for f in desc.fields}
    status = fields.get(args.status_field)
    if status is None or not getattr(status, "picklist_name", None):
        raise SystemExit(f"{mod}.{args.status_field} is not a picklist field")
    values = set(fsr.picklists.options(status.picklist_name))
    for v in (args.ack_status, args.resp_status):
        if v not in values:
            raise SystemExit(f"status value {v!r} not in picklist {status.picklist_name!r}: {sorted(values)}")

    # 1. SLA fields on the module -------------------------------------------------
    wanted_mod = {
        "slaAckDueDate": admin.datetime_field("slaAckDueDate", label="SLA Ack Due Date"),
        "slaRespDueDate": admin.datetime_field("slaRespDueDate", label="SLA Response Due Date"),
        "slaAckDate": admin.datetime_field("slaAckDate", label="SLA Ack Date"),
        "slaRespDate": admin.datetime_field("slaRespDate", label="SLA Response Date"),
        "slaAckStatus": admin.picklist_field("slaAckStatus", "SLAState", label="SLA Ack Status"),
        "slaRespStatus": admin.picklist_field("slaRespStatus", "SLAState", label="SLA Response Status"),
    }
    if args.severity_field not in fields:
        wanted_mod[args.severity_field] = admin.picklist_field(args.severity_field, "Severity", label="Severity")
    staged = False
    for name, field in wanted_mod.items():
        if name in fields:
            continue
        say(dry, f"add field {mod}.{name}")
        summary.add(f"field {mod}.{name}", "added")
        if not dry:
            admin.ensure_field(mod, field)
            staged = True
    if all(n in fields for n in wanted_mod):
        summary.add(f"fields {mod}.sla*", "unchanged", "all six SLA fields already there")

    # 2. per-module fields on sla_template ----------------------------------------
    t_fields = {
        f"{mod}_ackTime": admin.text_field(f"{mod}_ackTime", label=f"{mod} Acknowledge Time (min)"),
        f"{mod}_resTime": admin.text_field(f"{mod}_resTime", label=f"{mod} Response Time (min)"),
        f"{mod}_ackTrackedOn": admin.picklist_field(
            f"{mod}_ackTrackedOn", status.picklist_name, label=f"{mod} Ack Tracked On"
        ),
        f"{mod}_resTrackedOn": admin.picklist_field(
            f"{mod}_resTrackedOn", status.picklist_name, label=f"{mod} Response Tracked On"
        ),
    }
    t_existing = {f.name for f in fsr.modules.describe("sla_template").fields}
    for name, field in t_fields.items():
        if name in t_existing:
            continue
        say(dry, f"add field sla_template.{name}")
        summary.add(f"field sla_template.{name}", "added")
        if not dry:
            admin.ensure_field("sla_template", field)
            staged = True
    if all(n in t_existing for n in t_fields):
        summary.add(f"fields sla_template.{mod}_*", "unchanged", "all four per-module fields already there")
    if staged:
        log("publishing schema (appliance-wide) ...")
        admin.publish()
        fsr.modules.clear_cache()

    # 3. template values -----------------------------------------------------------
    for row in fsr.sla.list_templates():
        sev = row.get("incSeverity")
        sev = sev.get("itemValue") if isinstance(sev, dict) else sev
        if sev is None:
            continue
        ack, res = overrides.get(sev, fsr.sla.minutes(sev, module="alerts"))
        if fsr.sla.minutes(sev, module=mod) == (ack, res) and row.get(f"{mod}_ackTrackedOn"):
            summary.add(f"template {sev}", "unchanged", f"ack {ack} min, response {res} min")
            continue
        had = bool(row.get(f"{mod}_ackTrackedOn"))
        say(
            dry,
            f"set template {sev}: ack {ack} min, response {res} min (tracked on {args.ack_status} / {args.resp_status})",
        )
        if not dry:
            try:
                fsr.sla.set_template(
                    sev,
                    module=mod,
                    ack_minutes=ack,
                    resp_minutes=res,
                    ack_tracked_on=args.ack_status,
                    resp_tracked_on=args.resp_status,
                )
            except ValueError as exc:  # the first-write-only quirk: later changes are silently ignored
                log(f"  warning: {sev} keeps its first values ({exc})")
                summary.add(f"template {sev}", "unchanged", "keeps its first values (first-write-only quirk)")
                continue
        summary.add(f"template {sev}", "updated" if had else "added", f"ack {ack} min, response {res} min")

    # 3b. views: the SLA sections in the UI -------------------------------------------
    if not args.no_views:
        pub = admin.get_published(mod)
        label = module_label(pub, mod)
        log("view templates:")
        sla_views(fsr, mod, label, dry, Path(args.backup_dir), summary=summary)
    else:
        label = module_label(admin.get_published(mod), mod)

    # 4. playbooks ------------------------------------------------------------------
    coll_name = f"SLA - {mod}"
    iris = {v: fsr.picklists.resolve(v, picklist="SLAState") for v in ("Awaiting Action", "Met", "Missed")}
    if not all(iris.values()):
        raise SystemExit(f"picklist SLAState lacks a value the pack ships: {iris}")
    owner_field = pick_owner_field(fields, args.owner_field)
    if args.escalate:
        log(f"escalation: [04] comments on the record and emails its {owner_field}")
    mail_config = (
        resolve_mail_config(fsr, args.mail_config, args.mail_agent) if args.escalate and args.mail_config else None
    )
    text = render_yaml(
        mod, args.status_field, args.severity_field, iris, args.escalate, owner_field, mail_config, args.mail_agent
    )
    result = compile_playbook_yaml(text)
    if not result.ok:
        for diag in result.errors:
            print(format_diagnostic(diag), file=sys.stderr)
        raise SystemExit("playbook YAML did not compile")
    exists = any(c.get("name") == coll_name for c in fsr.workflow_collections.list())
    esc = f", escalation on ({owner_field})" if args.escalate else ""
    if exists and not args.force:
        log(
            f"playbook collection {coll_name!r} exists (use --force to re-import{'; --escalate needs it' if args.escalate else ''})"
        )
        summary.add(f"playbook collection {coll_name}", "unchanged", "exists (--force re-imports)")
    else:
        say(dry, f"import playbook collection {coll_name!r}: {', '.join(result.playbook_names)}")
        summary.add(
            f"playbook collection {coll_name}",
            "updated" if exists else "added",
            f"{len(result.playbook_names)} playbooks{esc}",
        )
        if not dry:
            fsr.workflow_collections.import_from_yaml(text, replace=True)

    # 5. schedule -------------------------------------------------------------------
    if not args.no_schedule:
        sched_name = f"SLA - {mod} - Check for SLA violations"
        say(dry, f"ensure schedule {sched_name!r} ({args.cron})")
        if not dry:
            pb = fsr.playbooks.find(name=f"{mod} - SLA [03] Check for SLA violations")
            if not pb:
                raise SystemExit("breach-check playbook not found after import")
            _, created = fsr.schedules.get_or_create(sched_name, pb[0].id_iri, args.cron, update_if_exists=True)
            log(f"schedule {'created' if created else 'updated'}: {sched_name}")
        else:
            created = None if fsr.schedules.get(sched_name) is None else False
        summary.add(
            f"schedule {sched_name}",
            "added" if created or created is None else "unchanged",
            f"cron {args.cron}" + ("" if created is None or created else " (exists, cron re-applied)"),
        )
    summary.checks = check_list(mod, label, args, owner_field)
    log("done" if not dry else "dry-run complete, nothing changed")
    summary.finish(args.json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
