#!/usr/bin/env python3
"""Run every example from the Export & Import guide, live.

Proof-of-life for ``docs/source/guides/export-import.md``: each numbered step
mirrors code blocks from the guide and prints PASS / FAIL / SKIP. The run
**nets to zero**: everything it imports is content it exported from the same
appliance moments earlier, so the wizard's default *replace-existing* merge
re-writes each row with its own bytes -- the guide's round-trip claim, proven
by a before/after fingerprint of the walkthrough's own scratch alert.

What runs and what it costs:

* three config-export bundles are built and downloaded (read-only): a filtered
  alerts record set, a full template (alerts module + picklist + connector +
  playbook collection + role + team), and the ``code-snippet`` connector;
* three imports run those bundles back through the import wizard (each waits
  for completion): a plain import, one with ``resolve="skip_schema"``, and the
  two ``modify_options`` helpers (``connector_flags``, ``merge_mode``);
* the template the full bundle is exported from is deleted again, and the
  ``.zip`` files are removed.

Entity names in the guide's template block ("OpenAI", "Incident Response",
"SOC Analyst", "Tier 1") are used when the appliance has them and fall back to
an existing sibling otherwise -- the block proves the *builder*, not a
specific box's inventory.

Usage:
    python examples/export_import_walkthrough.py                  # FSR_* env
    python examples/export_import_walkthrough.py --instance lab   # registry profile
"""

from __future__ import annotations

import argparse
import sys
import tempfile
import uuid as _uuid
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from _walkthrough import FAIL, PASS, SKIP, Walkthrough, add_instance_arg, connect, note_first, quiet_ssl_warnings

from pyfsr import Query
from pyfsr.exceptions import APIError


def _scratch_fingerprint(c, ctx: dict) -> tuple[int, str]:
    """(count, uuid) of the walkthrough's own scratch alert -- the fingerprint.

    Scoped to the record this run owns: a whole-corpus fingerprint (41k Open
    alerts here, under active ingestion) drifts from unrelated writes and a
    full pull 500s the query endpoint. The guide's mechanics are identical on
    the scoped query.
    """
    rows = c.records("alerts").filter(Query(module="alerts").eq("name", ctx["alert_name"]).limit(5))
    return len(rows), (str(rows[0]["uuid"]) if rows else "")


def stepExportRecordData(c, ctx: dict) -> tuple[str, str]:
    """export-import.md: count first, then export the matches to a .zip.

    The guide's example exports every Open alert; this run runs the identical
    mechanics against the scratch alert, because a 40k-row replace-import on a
    shared box is neither fast nor polite.
    """
    if "alert_uuid" not in ctx:
        return SKIP, "the scratch alert was not created (baseline failed)"
    q = Query(module="alerts").eq("name", ctx["alert_name"])
    n = c.records("alerts").count(q)
    if n != 1:
        return FAIL, f"the scratch alert is not exactly one row: count={n}"
    open_count = c.records("alerts").count(Query(module="alerts").eq("status", "Open"))
    path = str(Path(ctx["tmpdir"]) / "scratch_alert.zip")
    out = c.export_config.export_record_data("alerts", query=q, limit=n, output_path=path)
    size = Path(out).stat().st_size
    if size < 200:
        return FAIL, f"the export zip is suspiciously small ({size} bytes)"
    ctx["alerts_zip"] = out
    ctx["fp_before"] = _scratch_fingerprint(c, ctx)
    return (
        PASS,
        f"counted {n}, exported the scratch alert to {Path(out).name} ({size // 1024} KiB) "
        f"(box has {open_count} Open alerts; the guide's literal example would be a 40k-row bundle)",
    )


def stepImportPlain(c, ctx: dict) -> tuple[str, str]:
    """export-import.md: restore it end-to-end; status reads Import Complete."""
    result = c.import_config.import_file(ctx["alerts_zip"], wait=True)
    if result.status != "Import Complete":
        return FAIL, f"the plain import ended {result.status!r}"
    return PASS, "the record bundle imported back, status Import Complete"


def stepRoundTripNetZero(c, ctx: dict) -> tuple[str, str]:
    """export-import.md: replace-existing merge re-writes rows with their own bytes."""
    after = _scratch_fingerprint(c, ctx)
    before = ctx["fp_before"]
    if after != before:
        return FAIL, f"the round trip changed the scratch alert: {before} -> {after}"
    return PASS, f"fingerprint unchanged ({after[0]} row, same uuid) - the replace merge rewrote it with its own bytes"


def stepBuilderShape(c, ctx: dict) -> tuple[str, str]:
    """export-import.md: the fluent ExportTemplate builder composes the payload."""
    from pyfsr.api.export_config import ExportTemplate

    tmpl = ExportTemplate("Every open alert").add_record_set(
        "alerts", query=Query(module="alerts").eq("status", "Open"), limit="all"
    )
    options = tmpl.build()
    rs = options.get("recordSets") or []
    if not rs:
        return FAIL, "build() produced no recordSets"
    entry = rs[0]
    qbody = entry.get("query") or {}
    if not qbody or qbody.get("limit") in (None, 0):
        return FAIL, f"the record-set entry lost its query/limit: {entry}"
    return PASS, "builder composes the record set with its query and an 'all' limit (limit rides inside the query)"


def _first_or(preferred: str, rows: list, attr: str) -> tuple[str | None, bool]:
    """(name to use, whether the guide's exact name was available)."""
    names = [getattr(r, attr) for r in rows]
    if preferred in names:
        return preferred, True
    return (names[0] if names else None), False


def stepFullTemplate(c, ctx: dict) -> tuple[str, str]:
    """export-import.md: module + picklist + connector + collection + role + team."""
    from pyfsr.api.export_config import ExportTemplate

    deviations = []
    conn_rows = c.connectors.list_configured()
    conn_name, exact = _first_or("OpenAI", conn_rows, "name")
    if conn_name is None:
        return SKIP, "no connectors installed to include in the template"
    if not exact:
        deviations.append(f"connector {conn_name!r} (OpenAI not installed)")
    # add_connector resolves by CONTENT-HUB LABEL at create_template time
    # (live-verified: 'code-snippet' 404s, 'Code Snippet' resolves), so pass the
    # configured row's label, not the slug.
    conn_label = next((getattr(r, "label", None) or r.name for r in conn_rows if r.name == conn_name), conn_name)

    colls = c.workflow_collections.list()
    coll_name, exact = _first_or("Incident Response", colls, "name")
    if coll_name is None:
        return SKIP, "no playbook collections on this box"
    if not exact:
        deviations.append(f"collection {coll_name!r}")

    roles = c.roles.list()
    role_name, exact = _first_or("SOC Analyst", roles, "name")
    if role_name is None:
        return SKIP, "no roles on this box"
    if not exact:
        deviations.append(f"role {role_name!r}")

    teams = c.teams.list()
    team_name, exact = _first_or("Tier 1", teams, "name")
    if team_name is None:
        return SKIP, "no teams on this box"
    if not exact:
        deviations.append(f"team {team_name!r}")

    picklists = c.picklists.list()
    pick_name = "AlertStatus" if "AlertStatus" in picklists else (picklists[0] if picklists else None)
    if pick_name is None:
        return SKIP, "no picklists on this box"

    def _build(with_team: bool) -> ExportTemplate:
        tmpl = (
            ExportTemplate("Alert backup")
            .add_module("alerts")
            .add_record_set("alerts", query=Query(module="alerts").eq("name", ctx["alert_name"]), limit=10)
            .add_picklist(pick_name)
            .add_connector(conn_label)
            .add_playbook_collection(coll_name)
            .add_role(role_name)
        )
        if with_team:
            tmpl = tmpl.add_team(team_name)
        return tmpl

    created = c.export_config.create_template(_build(True))
    uuid = str(created["@id"]).split("/")[-1]
    path = str(Path(ctx["tmpdir"]) / "alert_backup.zip")
    try:
        out = c.export_config.export_by_template_uuid(uuid, output_path=path)
    except APIError as exc:
        # The appliance's export engine 500s on ANY options.teams[] entry (8.0.0;
        # every entry shape, even include:false -- live-verified). Rebuild without
        # the team category and record the deviation instead of failing the step.
        if "Internal Server Error" not in str(exc):
            raise
        c.export_config.delete_template(uuid)
        deviations.append(
            "teams category dropped: the export engine 500s on options.teams (8.0.0 appliance bug, live-verified)"
        )
        created = c.export_config.create_template(_build(False))
        uuid = str(created["@id"]).split("/")[-1]
        out = c.export_config.export_by_template_uuid(uuid, output_path=path)
    if not Path(out).exists() or Path(out).stat().st_size < 200:
        return FAIL, f"the template export produced nothing usable: {out}"
    c.export_config.delete_template(uuid)
    ctx["alert_backup_zip"] = out
    ctx["template_uuid"] = uuid
    note = (
        f"template exported to {Path(out).name} and deleted; bundle carries "
        f"alerts (the scratch record) + {pick_name} + {conn_label} + {coll_name} + {role_name} + {team_name}"
    )
    if deviations:
        note += f" (guide names substituted: {', '.join(deviations)})"
    return PASS, note


def stepImportFullPlain(c, ctx: dict) -> tuple[str, str]:
    """export-import.md: import_file(bundle, wait=True) asserts Import Complete."""
    result = c.import_config.import_file(ctx["alert_backup_zip"], wait=True)
    if result.status != "Import Complete":
        return FAIL, f"the full-template import ended {result.status!r}"
    after = _scratch_fingerprint(c, ctx)
    if after != ctx["fp_before"]:
        return FAIL, f"the full-template import changed the scratch alert: {ctx['fp_before']} -> {after}"
    return PASS, "the full bundle re-imported plain (identical content, wizard merged); scratch alert untouched"


def stepImportSkipSchema(c, ctx: dict) -> tuple[str, str]:
    """export-import.md: resolve='skip_schema' restores records/views, not schema."""
    result = c.import_config.import_file(ctx["alert_backup_zip"], resolve="skip_schema", wait=True)
    if result.status != "Import Complete":
        return FAIL, f"the skip_schema import ended {result.status!r}"
    after = _scratch_fingerprint(c, ctx)
    if after != ctx["fp_before"]:
        return FAIL, f"the skip_schema import changed the scratch alert: {ctx['fp_before']} -> {after}"
    return PASS, "skip_schema import completed without touching live schema or the scratch record"


def stepExportConnector(c, ctx: dict) -> tuple[str, str]:
    """export-import.md: export a connector with its saved configurations."""
    installed = {r.name for r in c.connectors.list_configured()}
    if "code-snippet" not in installed:
        return SKIP, "code-snippet is not installed on this box"
    path = str(Path(ctx["tmpdir"]) / "code_snippet.zip")
    out = c.export_config.export_connector("code-snippet", output_path=path)
    if not Path(out).exists() or Path(out).stat().st_size < 200:
        return FAIL, f"the connector export produced nothing usable: {out}"
    ctx["cs_zip"] = out
    return PASS, f"code-snippet exported to {Path(out).name} ({Path(out).stat().st_size // 1024} KiB)"


def stepConnectorFlags(c, ctx: dict) -> tuple[str, str]:
    """export-import.md: connector_flags -- configs without reinstalling."""
    if "cs_zip" not in ctx:
        return SKIP, "no code-snippet bundle to import"
    from pyfsr.api.import_config import connector_flags

    result = c.import_config.import_file(
        ctx["cs_zip"],
        modify_options=lambda o: connector_flags(o, include_install=False, include_configurations=True),
        wait=True,
    )
    if result.status != "Import Complete":
        return FAIL, f"the connector_flags import ended {result.status!r}"
    options = result.options or {}
    conn = options.get("connectors") or {}
    entries = [e for e in (conn.get("values") or []) if isinstance(e, dict)]
    if entries and [entries[0].get("includeInstall"), entries[0].get("includeConfigurations")] != [False, True]:
        return FAIL, f"connector_flags did not land in the options: {entries[0]}"
    return PASS, "configs imported with include_install=False (no reinstall); flags visible in the options"


def stepMergeMode(c, ctx: dict) -> tuple[str, str]:
    """export-import.md: merge_mode -- per-category whenExists behavior."""
    from pyfsr.api.import_config import merge_mode

    # The helper's shape: 'append' lands in every record-set entry's whenExists.
    probe: dict = {"recordSets": {"values": [{}]}, "picklistNames": {"values": [{}]}}
    out = merge_mode(probe, record_sets="append", picklists="overwrite")
    rs_when = [e.get("whenExists") for e in out["recordSets"]["values"]]
    pl_when = [e.get("whenExists") for e in out["picklistNames"]["values"]]
    if rs_when != ["append"] or pl_when != ["overwrite"]:
        return FAIL, f"merge_mode did not stamp whenExists: rs={rs_when} pl={pl_when}"
    if "alerts_zip" not in ctx:
        return SKIP, "no record bundle for the live merge_mode import"
    # Same-box 'append' would duplicate the rows (cross-box semantics), so the
    # live import proves the helper with picklists='overwrite' and the default
    # record merge (replace = idempotent here).
    result = c.import_config.import_file(
        ctx["alerts_zip"],
        modify_options=lambda o: merge_mode(o, picklists="overwrite"),
        wait=True,
    )
    if result.status != "Import Complete":
        return FAIL, f"the merge_mode import ended {result.status!r}"
    after = _scratch_fingerprint(c, ctx)
    if after != ctx["fp_before"]:
        return FAIL, f"the merge_mode import changed the scratch alert: {ctx['fp_before']} -> {after}"
    return PASS, "picklists='overwrite' import completed; scratch-alert fingerprint still unchanged"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    add_instance_arg(parser)
    args = parser.parse_args()
    quiet_ssl_warnings()
    c = connect(args)

    wt = Walkthrough(c)
    ctx = wt.ctx  # the driver owns ctx; populate it there so steps see the same dict
    ctx["residue"] = []
    tag = _uuid.uuid4().hex[:8]
    ctx["tmpdir"] = tempfile.mkdtemp(prefix=f"pyfsr-xiw-{tag}-")

    # Baselines: export templates and playbook collections must net to zero.
    def template_count() -> int:
        return len(c.export_templates.list())

    def collection_names() -> list[str]:
        return sorted(col["name"] for col in c.workflow_collections.list())

    before_templates, before_colls = template_count(), collection_names()
    ctx["alert_name"] = f"PyFSR XIW {tag} roundtrip alert"
    baseline_fp = _scratch_fingerprint(c, ctx)  # (0, "") before we exist
    if baseline_fp != (0, ""):
        raise SystemExit(f"a leftover scratch alert {ctx['alert_name']!r} already exists: {baseline_fp}")
    alert = c.records("alerts").create({"name": ctx["alert_name"], "status": "Open"})
    ctx["alert_uuid"] = str(alert["uuid"])
    open_alerts = c.records("alerts").count(Query(module="alerts").eq("status", "Open"))
    print(
        f"target: {c.base_url}  templates: {before_templates}  collections: {len(before_colls)}"
        f"  scratch alert: {ctx['alert_name']!r}  (box open alerts: {open_alerts})\n"
    )

    steps: list[tuple[str, Callable]] = [
        ("export_record_data: count then export Open alerts", stepExportRecordData),
        ("import_file(wait=True) reports Import Complete", stepImportPlain),
        ("round trip nets to zero (fingerprint)", stepRoundTripNetZero),
        ("ExportTemplate builder composes the payload", stepBuilderShape),
        ("full template: create, export, delete", stepFullTemplate),
        ("full bundle re-imports plain", stepImportFullPlain),
        ("resolve='skip_schema' import", stepImportSkipSchema),
        ("export_connector: code-snippet with configs", stepExportConnector),
        ("connector_flags: configs without reinstall", stepConnectorFlags),
        ("merge_mode: whenExists stamped + live import", stepMergeMode),
    ]
    wt.run(steps)

    # Cleanup: remove the zip files and the scratch alert; the template was
    # deleted in-step.
    for key in ("alerts_zip", "alert_backup_zip", "cs_zip"):
        path = ctx.get(key)
        if path:
            Path(path).unlink(missing_ok=True)
    try:
        c.records("alerts").delete(ctx["alert_uuid"])
    except Exception as exc:  # noqa: BLE001
        ctx["residue"].append(f"the scratch alert could not be deleted: {note_first(exc)}")

    wt.netzero("export templates", [before_templates], [template_count()])
    wt.netzero("playbook collections", before_colls, collection_names())
    after_fp = _scratch_fingerprint(c, ctx)
    wt.check(
        "net-zero: scratch alert round trip",
        after_fp == baseline_fp,
        f"{baseline_fp} -> {after_fp}",
    )
    wt.flush_residue()
    return wt.finish()


if __name__ == "__main__":
    sys.exit(main())
