#!/usr/bin/env python3
"""Run every example from the Module Editor and Module & Field Schema guides, live.

Proof-of-life for ``docs/source/guides/module-admin.md`` and
``docs/source/guides/module-field-schema.md``: each numbered step mirrors code
blocks from the two guides and prints PASS / FAIL / SKIP. The run **nets to
zero**: three scratch modules (a heist tracker -- crew, heists, tracker) are
created, published, populated, edited and deleted again; the records the steps
create are deleted and every staged edit is reverted before the final
comparison against the pre-run snapshot.

What runs and what it costs:

* the typed builders and ``field()`` option checks are pure -- no network.
* **TWO appliance-wide publishes** (the create commit and the delete commit).
  Each blocks the whole API (``/api/3``) for ~30-60s while the backup + DB
  migrate runs. ``publish()`` commits *every* staged draft on the box, so when
  foreign staged drafts exist the run SKIPs the publish-dependent steps with
  the reason instead of committing someone else's work.
* one crew pair + one heist record, created and deleted again.
* an intentionally invalid draft (``9...probe``) is staged via the raw
  endpoint to prove ``publish()`` refuses to run with it present, then
  discarded. If its cleanup ever failed the run says so as residue -- an
  invalid draft left behind would wedge every future publish.

Skipped by design: the guide's "widgets" Additional-Settings example is proven
on the scratch modules instead (same flags); ``drop_orphan_tables=True`` is
not exercised (it needs appliance SSH access by design); the deleted modules'
orphan Postgres tables remain, exactly as the guide documents.

Usage:
    python examples/module_guide_walkthrough.py                  # FSR_* env
    python examples/module_guide_walkthrough.py --instance lab   # registry profile
"""

from __future__ import annotations

import argparse
import sys
import uuid as _uuid
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from _walkthrough import (
    FAIL,
    PASS,
    SKIP,
    Walkthrough,
    add_instance_arg,
    connect,
    note_first,
    quiet_ssl_warnings,
)

from pyfsr import Query
from pyfsr.exceptions import APIError, FortiSOARException

# The guide's walkthrough arc: a heist tracker. Two linked modules plus a third
# that exercises the lookup / custom-inverse / oneToMany relationship matrix.


def _prefix(ctx: dict) -> str:
    return ctx["prefix"]


def _modules(ctx: dict) -> dict[str, str]:
    """The three scratch module names for this run."""
    p = ctx["prefix"]
    return {"crew": f"{p}crew", "heists": f"{p}heists", "tracker": f"{p}tracker"}


FAMILY = "wtm"  # every module this walkthrough ever creates starts with this


def _sweep_leftovers(c, ctx: dict) -> None:
    """Remove scratch modules a previous crashed run left behind.

    Staged-only drafts are discarded; modules that reached the published store
    (auto-mirror boxes, or a completed publish) are deleted with one guarded
    publish. Raises if the box cannot be cleaned, so the run refuses to start
    rather than stacking a second layer of leftovers.
    """
    admin = c.modules_admin
    names = [m["type"] for m in c.modules.list(refresh=True) if m["type"].startswith(FAMILY)]
    staged = [n for n in names if admin.get_staging(n)]
    for name in staged:
        admin.discard_staging_draft(name)
    published = [n for n in names if admin.is_published(n)]
    for name in published:
        admin.delete_module(name, detach_relationships=True, publish=False)
    # A crashed run can also leave staged DELETIONS the module registry already
    # dropped (the list above never sees them) - they show up here as pending.
    pending_ours = [p for p in admin.pending_changes() if p.module.startswith(FAMILY)]
    if not published and not pending_ours:
        return
    foreign = [p.module for p in admin.pending_changes() if not p.module.startswith(FAMILY)]
    if foreign:
        raise SystemExit(
            f"cannot clean leftovers {published}: committing the delete needs an appliance-wide "
            f"publish and foreign staged drafts exist ({foreign}) - clean the box manually first"
        )
    # reset_stale_log: the publish-error log appends forever and the endpoint greps
    # the whole file, so one historical failure makes every later publish read as
    # Fail. Cleanup publishes must reset it to read the truth (guide-documented flag).
    result = admin.publish(reset_stale_log=True)
    status = (result or {}).get("status") if isinstance(result, dict) else None
    if status != "Success":
        raise SystemExit(f"the leftover-cleanup publish reported {status!r}: {result}")


def stepBuilders(c, ctx: dict) -> tuple[str, str]:
    """module-field-schema.md: the typed builders pair type/formType correctly."""
    admin = c.modules_admin
    want = [  # (builder call, expected storage type, expected display type)
        (admin.text_field("name", required=True), "string", "text"),
        (admin.text_field("summary", area=True), "string", "textarea"),
        (admin.text_field("writeup", rich=True), "string", "richtext"),
        (admin.integer_field("score"), "integer", "integer"),
        (admin.datetime_field("detectedOn"), "integer", "datetime"),
        (admin.checkbox_field("isExternal"), "boolean", "checkbox"),
        (admin.email_field("reporter"), "string", "email"),
        (admin.url_field("reference"), "string", "url"),
        (admin.object_field("rawPayload"), "object", "object"),
        (admin.picklist_field("status", "AlertStatus"), "picklists", "picklist"),
        (admin.lookup_field("owner", "people"), "people", "lookup"),
        (admin.relationship_field("relatedAlerts", "alerts"), "alerts", "manyToMany"),
    ]
    bad = [
        f"{f['name']}: got ({f['type']}, {f['formType']}), want ({t}, {ft})"
        for f, t, ft in want
        if (f["type"], f["formType"]) != (t, ft)
    ]
    if bad:
        return FAIL, "; ".join(bad)
    # The guide's "no text storage type" trap: the low-level escape hatch refuses it.
    for bad_call in (lambda: admin.field("x", db_type="text"), lambda: admin.field("x", db_type="json")):
        try:
            bad_call()
            return FAIL, "field() accepted a display type as a storage type"
        except ValueError:
            pass
    return PASS, "12 builders match the guide's table; field() rejects db_type text/json"


def stepFieldOptions(c, ctx: dict) -> tuple[str, str]:
    """module-admin.md: field() mirrors the editor's Properties panel."""
    f = c.modules_admin.field(
        "secret",
        label="API Secret",
        editable=True,
        searchable=False,
        grid_column=False,
        encrypted=True,
        required=True,
        visibility=True,
        default_value="",
        tooltip="Stored encrypted",
        minlength=0,
        maxlength=1024,
        enable_range=True,
        bulk_edit=True,
    )
    got = (f["name"], f["encrypted"], f["searchable"], f["grid_column"])
    if got != ("secret", True, False, False):
        return FAIL, f"option row mismatch: {got}"
    if (f["validation"]["required"], f["validation"]["maxlength"], f["bulkAction"]["allow"]) != (True, 1024, True):
        return FAIL, f"validation/bulkAction mismatch: {f['validation']}, {f['bulkAction']}"
    # The guide's grid_column defaults: scalar visible, password and object never.
    if (
        c.modules_admin.password_field("apiKey")["grid_column"],
        c.modules_admin.object_field("payload")["grid_column"],
        c.modules_admin.text_field("summary")["grid_column"],
    ) != (False, False, True):
        return FAIL, "grid_column defaults do not match the guide"
    return PASS, "full Properties panel round-trips; grid_column defaults as documented"


def stepConditionalRequired(c, ctx: dict) -> tuple[str, str]:
    """module-field-schema.md: a Query bound to a module renders the filter shape."""
    f = c.modules_admin.email_field("emailFrom", required=Query(module="alerts").eq("type", "Phishing"))
    cond = f["validation"]["required"]
    filters = cond.get("filters") if isinstance(cond, dict) else None
    if not filters or "logic" not in cond:
        return FAIL, f"the Query did not render a FortiSOAR filter shape: {cond!r}"
    first = filters[0]
    if not (
        isinstance(first, dict)
        and first.get("value") == "Phishing"
        and str(first.get("field", "")).endswith("type.itemValue")
    ):
        return FAIL, f"the rendered condition lost the picklist-friendly comparison: {first!r}"
    return PASS, "module-bound Query renders the condition dict with the friendly picklist name"


def stepCreateCrew(c, ctx: dict) -> tuple[str, str]:
    """module-admin.md: create_module posts to staging; nothing is live yet."""
    admin = c.modules_admin
    m = _modules(ctx)
    mod = admin.create_module(
        m["crew"],
        label=f"Crew Member {ctx['tag']}",
        plural=f"Crew {ctx['tag']}",
        fields=[
            admin.text_field("alias", required=True),
            admin.picklist_field("specialty", "AlertType"),
            admin.checkbox_field("trustworthy"),
        ],
        record_uniqueness=["alias"],
        create_view_templates=False,
        add_to_nav=False,
    )
    if mod["@type"] != "StagingModelMetadata":
        return FAIL, f"create returned {mod.get('@type')!r}, not the staging draft"
    if admin.is_published(m["crew"]):
        # The guide's auto-mirror note: some builds re-sync staging into the
        # published store on every write, so is_published() reads True early.
        return PASS, f"staged {m['crew']}; already visible in the published store (auto-mirror box, as the guide notes)"
    return PASS, f"staged {m['crew']} (StagingModelMetadata); is_published() False"


def stepCreateHeists(c, ctx: dict) -> tuple[str, str]:
    """module-admin.md: declare the relationship once; the reverse side auto-stages."""
    admin = c.modules_admin
    m = _modules(ctx)
    mod = admin.create_module(
        m["heists"],
        label=f"Heist {ctx['tag']}",
        plural=f"Heists {ctx['tag']}",
        fields=[
            admin.text_field("codename", required=True),
            admin.text_field("target"),
            admin.integer_field("takeUsd"),
            admin.datetime_field("goTime"),
            admin.relationship_field("crew", m["crew"], label="Crew"),
        ],
        create_view_templates=False,
        add_to_nav=False,
    )
    if mod["@type"] != "StagingModelMetadata":
        return FAIL, "heists did not stage"
    crew_attrs = [a["name"] for a in admin.get_staging(m["crew"])["attributes"]]
    if m["heists"] not in crew_attrs:
        return FAIL, f"the reverse field {m['heists']!r} did not appear on {m['crew']}: {crew_attrs}"
    return PASS, f"heists staged; reverse field '{m['heists']}' auto-appeared on crew"


def stageTracker(c, ctx: dict) -> tuple[str, str]:
    """module-field-schema.md: lookup / custom-inverse manyToMany / oneToMany."""
    admin = c.modules_admin
    m = _modules(ctx)
    p = ctx["prefix"]
    admin.create_module(
        m["tracker"],
        label=f"Tracker {ctx['tag']}",
        plural=f"Trackers {ctx['tag']}",
        fields=[admin.text_field("name", required=True)],
        create_view_templates=False,
        add_to_nav=False,
    )
    admin.add_field(m["tracker"], admin.lookup_field("owner", "people", label="Owner"))
    admin.add_field(m["tracker"], admin.relationship_field("crewlink", m["crew"], inversed_field=f"{p}jobs"))
    admin.add_field(
        m["tracker"], admin.relationship_field("members", m["crew"], many=False, inversed_field=f"{p}wteam")
    )
    crew_attrs = {a["name"]: a["formType"] for a in admin.get_staging(m["crew"])["attributes"]}
    missing = [n for n in (f"{p}jobs", f"{p}wteam") if n not in crew_attrs]
    if missing:
        return FAIL, f"add_field did not stage the reverse sides on crew: missing {missing}"
    if crew_attrs[f"{p}wteam"] != "lookup":
        return FAIL, f"the oneToMany target side is {crew_attrs[f'{p}wteam']!r}, not a lookup"
    return PASS, "tracker staged; custom-inverse mirror + oneToMany target lookup on crew"


def stepPendingChanges(c, ctx: dict) -> tuple[str, str]:
    """module-admin.md: pending_changes() diffs staging against published."""
    m = _modules(ctx)
    pending = [(p.module, p.change) for p in c.modules_admin.pending_changes()]
    pending_names = {name for name, _ in pending}
    missing = [n for n in m.values() if n not in pending_names]
    if missing:
        return FAIL, f"our creations are not all pending: {sorted(pending)}"
    changes = {name: ch for name, ch in pending if name in set(m.values())}
    note = f"our modules pending as {changes}"
    if set(changes.values()) != {"created"}:
        # The guide's auto-mirror note: some builds re-sync staging into the
        # published store on every write, so a fresh draft diffs as 'modified'.
        note += " (auto-mirror box: staged drafts mirror into the published store, so they diff as 'modified')"
    baseline = set(ctx["baseline_pending"])
    foreign = [pc for pc in pending if pc[0] not in changes and pc not in baseline]
    if foreign:
        note += f"; foreign staged changes also present: {foreign}"
    return PASS, note


def stepInvalidDraftRefusal(c, ctx: dict) -> tuple[str, str]:
    """module-field-schema.md: a bad draft anywhere wedges publish; publish() refuses."""
    admin = c.modules_admin
    bad = f"9{ctx['prefix']}probe"
    # Stage the invalid draft the way the guide says it happens in practice:
    # outside pyfsr (the builders refuse invalid names client-side). Clone the
    # published 'alerts' record's shape and rename it.
    src = admin.get_published("alerts")
    body = src.model_dump(by_alias=True, exclude_unset=True) if src else {}
    if not body:
        return SKIP, "could not read a published record to clone a draft from"
    for k in ("@id", "@type", "@context", "uuid", "createDate", "modifyDate", "createdBy", "modifiedBy"):
        body.pop(k, None)
    body.update(
        {
            "type": bad,
            "module": bad,
            "descriptions": {"singular": bad, "plural": bad},
            "displayName": "{{ name }}",
            "attributes": [],
        }
    )
    try:
        c.post("/api/3/staging_model_metadatas", data=body)
    except APIError as exc:
        return SKIP, f"the appliance itself rejected the invalid staging POST ({exc}); refusal path untestable"
    ctx["invalid_draft"] = bad
    try:
        admin.publish()
        return FAIL, "publish() ran with an invalid staged draft present"
    except ValueError as exc:
        if bad not in str(exc):
            return FAIL, f"the refusal does not name the offender: {exc}"
    finally:
        ok = admin.discard_staging_draft(bad)
        if not ok:
            raw = admin.get_staging(bad)
            if raw:
                c.delete(f"/api/3/staging_model_metadatas/{raw['uuid']}")
            else:
                ctx["residue"].append(f"invalid staged draft {bad!r} could not be discarded - it will wedge publishes")
    return PASS, f"publish() refused naming {bad!r}; draft discarded, publish path clean again"


def _foreign_pending(c, ctx: dict) -> list[str]:
    """Staged changes that are neither this walkthrough's family nor the baseline."""
    baseline = set(ctx["baseline_pending"])
    return [
        f"{p.module}#{p.change}"
        for p in c.modules_admin.pending_changes()
        if not p.module.startswith(FAMILY) and f"{p.module}#{p.change}" not in baseline
    ]


def stepPublish(c, ctx: dict) -> tuple[str, str]:
    """module-admin.md: publish commits; blocks ~30-60s; reports Success."""
    foreign = _foreign_pending(c, ctx)
    if foreign:
        return SKIP, f"appliance-wide publish would also commit foreign drafts {foreign}; skipping publish steps"
    admin = c.modules_admin
    result = admin.publish()
    status = (result or {}).get("status") if isinstance(result, dict) else None
    if status != "Success":
        return FAIL, f"publish reported {status!r}: {result}"
    m = _modules(ctx)
    not_live = [name for name in m.values() if not admin.is_published(name)]
    if not_live:
        return FAIL, f"modules still not published after the commit: {not_live}"
    # Measured on 8.0: publish() returns when the DB migrate finishes, but the
    # published copies' attributes and the pending diff settle another ~15-30s
    # later, and a brand-new module's record endpoints only route after that.
    lag = _settle_after_publish(c, ctx)
    if lag:
        return FAIL, lag
    return PASS, "publish committed (status Success); all three modules live and settled"


def _settle_after_publish(c, ctx: dict, timeout: float = 150.0) -> str | None:
    """Wait out the post-publish materialization window via ``wait_for_settle``.

    ``publish()`` already waits for the pending diff to drain (``settle=True``
    default); this adds the per-module record-route check for the walkthrough's
    modules, so the records step cannot race a brand-new module's routing.
    """
    try:
        c.modules_admin.wait_for_settle(modules=set(_modules(ctx).values()), timeout=timeout)
    except TimeoutError as exc:
        return str(exc)
    return None


def _await_module_gone(c, ctx: dict, timeout: float = 120.0) -> str | None:
    """Wait for a delete-commit publish to finish materializing (same lag family).

    ``wait_for_settle`` handles it end to end: the deletions must drain out of
    ``pending_changes()``, and a module that is no longer published counts as
    settled without probing its (gone) record route.
    """
    try:
        c.modules_admin.wait_for_settle(modules=set(_modules(ctx).values()), timeout=timeout)
    except TimeoutError as exc:
        return str(exc)
    return None


def _caller_role_names(c) -> list[str]:
    """The role names the connected principal holds (JWT principals only)."""
    me = c.users.whoami()
    person = c.get(f"/api/3/people/{me['person_uuid']}", params={"$relationships": "true"})
    role_iris = person.get("roles") or []
    uuids = {str(r).rstrip("/").split("/")[-1] for r in role_iris}
    return [r.name for r in c.roles.list() if str(getattr(r, "uuid", "")) in uuids and r.name]


def stepGrantRoles(c, ctx: dict) -> tuple[str, str]:
    """roles guide: a fresh module 403s its record endpoints until a role is granted."""
    if ctx.get("publish_result") == SKIP:
        return SKIP, "needs the published modules"
    role_names = _caller_role_names(c)
    if not role_names:
        return SKIP, "could not resolve the caller's roles (API-key principal?)"
    role = role_names[0]  # a user's effective permissions are the union of their roles
    m = _modules(ctx)
    for name in m.values():
        try:
            c.roles.grant_module_permissions(role, module=name)
        except Exception as exc:  # transient FK lag right after a publish
            return FAIL, f"grant_module_permissions({role!r}, module={name!r}) failed: {note_first(exc, limit=2)}"
    return PASS, f"granted role {role!r} full permissions on all three modules (the guide's post-create step)"


def stepReverseFields(c, ctx: dict) -> tuple[str, str]:
    """module-field-schema.md: reverse_field(published=True) confirms what landed."""
    if ctx.get("publish_result") == SKIP:
        return SKIP, "needs the publish step"
    admin = c.modules_admin
    m = _modules(ctx)
    p = ctx["prefix"]
    checks = [
        (m["heists"], "crew", m["heists"], "manyToMany"),  # default inverse: named after the source module
        (m["tracker"], "crewlink", f"{p}jobs", "manyToMany"),  # custom inverse: the mirror we asked for
        (m["tracker"], "members", f"{p}wteam", "lookup"),  # oneToMany target side
    ]
    bad = []
    for src_mod, src_field, want_name, want_form in checks:
        rev = admin.reverse_field(src_mod, src_field, published=True)
        if rev is None or rev["name"] != want_name or rev["formType"] != want_form:
            got = None if rev is None else (rev["name"], rev["formType"])
            bad.append(f"{src_mod}.{src_field}: reverse {got}, want ({want_name!r}, {want_form!r})")
    owner_rev = admin.reverse_field(m["tracker"], "owner", published=True)
    if owner_rev is not None:
        bad.append(f"lookup 'owner' grew a reverse field: {owner_rev['name']}")
    if bad:
        return FAIL, "; ".join(bad)
    return PASS, "default-inverse, custom-inverse, oneToMany reverse fields live; lookup has none"


def stepRecordsRoundTrip(c, ctx: dict) -> tuple[str, str]:
    """module-admin.md: populate the link and read it both ways."""
    if ctx.get("publish_result") == SKIP:
        return SKIP, "needs published tables"
    m = _modules(ctx)
    danny = c.records(m["crew"]).create({"alias": "The Brains", "trustworthy": True})
    linus = c.records(m["crew"]).create({"alias": "Light Fingers", "trustworthy": True})
    job = c.records(m["heists"]).create(
        {
            "codename": "Operation Cannoli",
            "target": "Bellagio Vault",
            "takeUsd": 150_000_000,
            "crew": [danny["@id"], linus["@id"]],
        }
    )
    crew_side = c.records(m["heists"]).get(job["uuid"], relationships=True)["crew"]
    aliases = sorted(r["alias"] for r in crew_side) if isinstance(crew_side, list) else []
    if aliases != ["Light Fingers", "The Brains"]:
        ctx["residue"].append(f"heist {job.get('uuid')} and its crew records may remain")
        return FAIL, f"heist -> crew did not read back both members: {crew_side!r}"
    heist_side = c.records(m["crew"]).get(danny["uuid"], relationships=True)[m["heists"]]
    codes = [r["codename"] for r in heist_side] if isinstance(heist_side, list) else []
    if "Operation Cannoli" not in codes:
        ctx["residue"].append(f"heist {job.get('uuid')} and its crew records may remain")
        return FAIL, f"crew member -> heists did not read back the job: {heist_side!r}"
    for rec, module in ((job, m["heists"]), (danny, m["crew"]), (linus, m["crew"])):
        c.records(module).delete(rec["uuid"])
    return PASS, "crew linked into a heist; the relationship reads both ways; records deleted"


def stepStagedEdits(c, ctx: dict) -> tuple[str, str]:
    """module-admin.md: add_field / set_field_type / remove_field / ensure_field."""
    if ctx.get("publish_result") == SKIP:
        return SKIP, "needs a published module to edit"
    admin = c.modules_admin
    m = _modules(ctx)
    published_names = [a["name"] for a in admin.get_published(m["crew"])["attributes"]]

    staged = admin.ensure_field(m["crew"], admin.email_field("reporter"))
    if staged is None or "reporter" not in [a["name"] for a in admin.get_staging(m["crew"])["attributes"]]:
        return FAIL, "ensure_field did not add the missing field on first call"
    again = admin.ensure_field(m["crew"], admin.email_field("reporter"))
    if again is not None:
        return FAIL, "ensure_field was not a no-op the second time"

    admin.add_field(m["crew"], admin.text_field("payload", area=True))
    admin.set_field_type(m["crew"], "payload", db_type="object", form_type="object")
    triple = [(a["name"], a["type"], a["formType"]) for a in admin.get_staging(m["crew"])["attributes"]]
    if ("payload", "object", "object") not in triple:
        return FAIL, f"set_field_type did not retarget the staged field: {triple}"

    admin.remove_field(m["crew"], "payload")
    admin.remove_field(m["crew"], "reporter")
    admin.remove_field(m["crew"], "definitely_not_there", missing_ok=True)  # guide: no error
    staged_names = [a["name"] for a in admin.get_staging(m["crew"])["attributes"]]
    if sorted(staged_names) != sorted(published_names):
        return FAIL, f"staged edits did not clean up: {sorted(staged_names)} vs {sorted(published_names)}"
    return PASS, "ensure/add/set_type/remove all staged; staging back to == published (no second publish)"


def stepModuleSettings(c, ctx: dict) -> tuple[str, str]:
    """module-admin.md: set_module_settings edits Additional Settings, confirmed by re-read."""
    if ctx.get("publish_result") == SKIP:
        return SKIP, "needs a published module to edit"
    admin = c.modules_admin
    m = _modules(ctx)
    admin.set_module_settings(m["crew"], taggable=True, display_template="{{ alias }}")
    staged = admin.get_staging(m["crew"])
    if staged.get("taggable") is not True or staged.get("displayName") != "{{ alias }}":
        return (
            FAIL,
            f"the settings edit did not take: taggable={staged.get('taggable')}, name={staged.get('displayName')!r}",
        )
    admin.set_module_settings(m["crew"], taggable=False)  # restore (display_template was created as {{ alias }})
    staged = admin.get_staging(m["crew"])
    if staged.get("taggable") is not False or staged.get("displayName") != "{{ alias }}":
        return FAIL, "the restore did not take"
    return PASS, "settings edit confirmed by re-reading staging; restored; staging == published again"


def stepGetOrCreateExisting(c, ctx: dict) -> tuple[str, str]:
    """module-admin.md: get_or_create_module returns (existing, created=False), no changes."""
    if ctx.get("publish_result") == SKIP:
        return SKIP, "needs the published module"
    admin = c.modules_admin
    m = _modules(ctx)
    meta, created = admin.get_or_create_module(m["crew"])
    if created or meta.get("type") != m["crew"]:
        return FAIL, f"get_or_create on an existing module returned created={created}"
    return PASS, "existing module returned untouched (created=False)"


def stepGetOrCreateFresh(c, ctx: dict) -> tuple[str, str]:
    """module-admin.md: get_or_create_module creates; discard_staging_draft cleans up."""
    p = ctx["prefix"]
    admin = c.modules_admin
    extra = f"{p}extra"
    meta, created = admin.get_or_create_module(
        extra, label=f"Scratch {ctx['tag']}", fields=[admin.text_field("name", required=True)], publish=False
    )
    if not created:
        return FAIL, f"{extra} already existed - the run prefix is not unique"
    if admin.is_published(extra):
        return FAIL, "publish=False still published"
    templates = admin.get_view_templates(extra)
    options = sorted(t.get("viewOptions", "") for t in templates)
    if options != ["detail", "form", "list"]:
        return FAIL, f"the default layouts were not created: {options}"
    if not admin.discard_staging_draft(extra):
        ctx["residue"].append(f"staged draft {extra!r} could not be discarded")
        return FAIL, "discard_staging_draft returned False"
    if admin.get_view_templates(extra):
        ctx["residue"].append(f"view templates for {extra!r} survived the discard")
        return FAIL, "discard_staging_draft left the view templates behind"
    return PASS, "created unpublishable draft with its 3 layouts; discard removed draft + templates"


def stepRevert(c, ctx: dict) -> tuple[str, str]:
    """module-admin.md: revert() discards every staged draft appliance-wide."""
    if ctx.get("publish_result") == SKIP:
        return SKIP, "needs the published module"
    if ctx["baseline_pending"]:
        return SKIP, f"baseline already has staged drafts {ctx['baseline_pending']}; revert() would discard those too"
    admin = c.modules_admin
    m = _modules(ctx)
    admin.add_field(m["crew"], admin.text_field("revertme"))
    if "revertme" not in [a["name"] for a in admin.get_staging(m["crew"])["attributes"]]:
        return FAIL, "the throwaway edit did not stage"
    admin.revert()
    names = [a["name"] for a in admin.get_staging(m["crew"])["attributes"]]
    if "revertme" in names:
        return FAIL, "revert() left the staged edit in place"
    if [(p.module, p.change) for p in admin.pending_changes()] != ctx["baseline_pending"]:
        return FAIL, "pending_changes did not return to the baseline after revert()"
    return PASS, "staged edit discarded appliance-wide; pending back to the baseline"


def stepDeleteModules(c, ctx: dict) -> tuple[str, str]:
    """module-admin.md: delete_module refuses while referrers exist; one publish commits all."""
    if ctx.get("publish_result") == SKIP:
        return SKIP, "needs published modules to delete"
    foreign = _foreign_pending(c, ctx)
    if foreign:
        return SKIP, f"the delete commit is an appliance-wide publish and foreign drafts exist: {foreign}"
    admin = c.modules_admin
    m = _modules(ctx)
    try:
        admin.delete_module(m["heists"], publish=False)
        return FAIL, "delete_module did not refuse while crew still points at heists"
    except (ValueError, FortiSOARException) as exc:
        if m["crew"] not in str(exc) and "referr" not in str(exc).lower():
            return FAIL, f"the refusal does not name the referrers: {exc}"
    first = admin.delete_module(m["heists"], publish=False, detach_relationships=True)
    second = admin.delete_module(m["tracker"], publish=False, detach_relationships=True)
    third = admin.delete_module(m["crew"], publish=False)
    for res, name in ((first, m["heists"]), (second, m["tracker"]), (third, m["crew"])):
        if not isinstance(res, dict) or res.get("module") != name or "detached" not in res or "orphan_table" not in res:
            return FAIL, f"delete_module returned an unexpected shape for {name}: {res!r}"
    result = admin.publish()
    status = (result or {}).get("status") if isinstance(result, dict) else None
    if status != "Success":
        ctx["residue"].append("the delete publish did not commit - staged deletions remain")
        return FAIL, f"delete publish reported {status!r}"
    lag = _await_module_gone(c, ctx)
    if lag:
        return FAIL, lag
    still_there = [name for name in m.values() if admin.is_published(name)]
    if still_there:
        return FAIL, f"modules survived the delete publish: {still_there}"
    return PASS, "refusal proven; 3 modules deleted (2 staged + 1 publish); is_published all False"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    add_instance_arg(parser)
    args = parser.parse_args()
    quiet_ssl_warnings()
    c = connect(args)
    admin = c.modules_admin

    wt = Walkthrough(c)
    ctx = wt.ctx  # the driver owns ctx; populate it there so steps see the same dict
    ctx["residue"] = []
    tag = _uuid.uuid4().hex[:8]
    ctx["prefix"] = f"wtm{tag}"
    ctx["tag"] = tag

    # Clean up any leftovers from a crashed earlier run BEFORE snapshotting.
    ctx["baseline_pending"] = [(p.module, p.change) for p in admin.pending_changes()]
    _sweep_leftovers(c, ctx)
    ctx["baseline_pending"] = [(p.module, p.change) for p in admin.pending_changes()]
    ctx["baseline_modules"] = sorted(m["type"] for m in c.modules.list(refresh=True))
    print(f"scratch prefix: {ctx['prefix']}*  baseline pending: {ctx['baseline_pending'] or 'none'}\n")

    def publishing(c, ctx: dict) -> tuple[str, str]:
        """The publish step's verdict gates every later publish-dependent step."""
        status, note = stepPublish(c, ctx)
        ctx["publish_result"] = status
        return status, note

    steps: list[tuple[str, Callable]] = [
        ("builders pair type/formType per the schema table", stepBuilders),
        ("field() mirrors the editor's Properties panel", stepFieldOptions),
        ("module-bound Query renders a conditional required", stepConditionalRequired),
        ("create_module stages the crew module (not live)", stepCreateCrew),
        ("relationship declared once; reverse side auto-stages", stepCreateHeists),
        ("lookup / custom-inverse / oneToMany all staged", stageTracker),
        ("pending_changes() names exactly what a publish would commit", stepPendingChanges),
        ("publish() refuses while an invalid draft exists", stepInvalidDraftRefusal),
        ("publish() commits appliance-wide and reports Success", publishing),
        ("grant_module_permissions: the caller's role gets the new modules", stepGrantRoles),
        ("reverse_field(published=True) confirms every relationship", stepReverseFields),
        ("records: link by IRI, read both ways, clean up", stepRecordsRoundTrip),
        ("add_field / set_field_type / ensure / remove on staging", stepStagedEdits),
        ("set_module_settings edits and confirms by re-read", stepModuleSettings),
        ("get_or_create_module: existing returns created=False", stepGetOrCreateExisting),
        ("get_or_create_module: fresh create + discard cleans templates", stepGetOrCreateFresh),
        ("revert() discards every staged draft (appliance-wide)", stepRevert),
        ("delete_module refuses, detaches, then one publish commits", stepDeleteModules),
    ]

    wt.run(steps)

    # Best-effort cleanup for whatever the run could not finish: a SKIP of the
    # publish steps leaves staged drafts behind, and a failed publish can leave
    # published modules. Everything here must be gone before the net-zero check.
    m = _modules(ctx)
    for name in (*m.values(), f"{ctx['prefix']}extra", f"9{ctx['prefix']}probe"):
        try:
            if admin.get_staging(name):
                admin.discard_staging_draft(name)
            if admin.is_published(name):
                admin.delete_module(name, detach_relationships=True, publish=False)
        except Exception as exc:  # noqa: BLE001 - cleanup is best-effort; residue reports it
            ctx["residue"].append(f"{name}: cleanup failed ({note_first(exc, limit=2)})")
    if any(admin.is_published(name) for name in m.values()):
        try:
            admin.publish(reset_stale_log=True)  # commit the staged deletions (foreign-checked above)
        except Exception as exc:  # noqa: BLE001
            ctx["residue"].append(f"the delete-commit publish failed: {note_first(exc, limit=2)}")
        else:
            lag = _await_module_gone(c, ctx)
            if lag:
                ctx["residue"].append(lag)

    # Net-zero: the module lists and pending queue must match the baseline, and
    # none of the scratch modules may survive anywhere.
    m = _modules(ctx)
    survivors = [
        name for name in (*m.values(), f"{ctx['prefix']}extra") if admin.is_published(name) or admin.get_staging(name)
    ]
    if survivors:
        wt.check("net-zero: scratch modules", False, f"still present: {survivors}")
    else:
        wt.check("net-zero: scratch modules", True, "none staged or published")
    wt.netzero("pending changes", ctx["baseline_pending"], [(p.module, p.change) for p in admin.pending_changes()])
    wt.netzero("module list", ctx["baseline_modules"], sorted(mod["type"] for mod in c.modules.list(refresh=True)))
    wt.flush_residue()
    return wt.finish()


if __name__ == "__main__":
    sys.exit(main())
