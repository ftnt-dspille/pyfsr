#!/usr/bin/env python3
"""Run every example from the Records guide and the Querying guide, live.

Proof-of-life for ``docs/source/guides/records.md`` and
``docs/source/guides/querying.md``: each numbered step mirrors code blocks
from the two guides and prints PASS / FAIL / SKIP. The run **nets to zero**:
one scratch alert is created (and updated along the way), the bulk steps land
a few more scratch rows, and cleanup deletes everything carrying the run's
scratch prefix before a final count proves nothing survived.

What runs and what it costs: records reads/writes and structured queries
only -- no LLM, no appliance configuration. Every write is scoped to the
run's unique prefix (``pyfsr-wt-<timestamp>``); box data is only ever read.

Skipped by design: nothing. The querying guide's quick start assumes the box
has Critical/High open alerts; that step runs the same filter shape but
asserts only the response shape, not a count. Bulk steps run under either
auth (bulk_upsert decomposes for API-key clients); ``bulk_insert`` needs a
JWT client and SKIPs with the documented reason under an API key.

If a previous run crashed mid-way, its leftover scratch rows match the
family prefix ``pyfsr-wt-``; this run reports them and its own cleanup uses
only its own full prefix. Sweep leftovers manually with:
    client.records("alerts").delete_by_query(Query().like("name", "pyfsr-wt-"))

Usage:
    python examples/records_querying_walkthrough.py                  # FSR_* env
    python examples/records_querying_walkthrough.py --instance lab   # registry
"""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Callable

from _walkthrough import FAIL, PASS, SKIP, Walkthrough, add_instance_arg, connect, quiet_ssl_warnings

from pyfsr import Query
from pyfsr.exceptions import PicklistResolutionError

SCRATCH_FAMILY = "pyfsr-wt-"


# --- records guide: "Generic CRUD" + "Return shapes" -------------------------


def step_create(c, ctx: dict) -> tuple[str, str]:
    """records.md: create resolves friendly picklists and reads them back."""
    name = f"{ctx['prefix']} scratch one"
    alert = c.records("alerts").create({"name": name, "severity": "High"}, resolve_picklists=True)
    if getattr(alert, "name", None) != name:
        return FAIL, f"create returned name {getattr(alert, 'name', None)!r}"
    if alert.severity != "High":
        return FAIL, f"severity did not read back friendly: {alert.severity!r}"
    ctx["uuid"], ctx["name"] = alert.uuid, name
    return PASS, f"created {alert.uuid[:8]}; severity reads back 'High'"


def step_refs(c, ctx: dict) -> tuple[str, str]:
    """records.md: a reference is a uuid, ``module:uuid`` or a full IRI."""
    alerts = c.records("alerts")
    uuid = ctx["uuid"]
    forms = [alerts.get(uuid), alerts.get(f"alerts:{uuid}"), alerts.get(f"/api/3/alerts/{uuid}")]
    names = {getattr(r, "name", None) for r in forms}
    if names != {ctx["name"]}:
        return FAIL, f"the three reference forms disagree: {names}"
    return PASS, "uuid, alerts:<uuid> and /api/3/alerts/<uuid> all resolve to the same record"


def step_return_shapes(c, ctx: dict) -> tuple[str, str]:
    """records.md: typed model by default; raw=True + unresolved keeps the wire block."""
    alerts = c.records("alerts")
    uuid = ctx["uuid"]
    alert = alerts.get(uuid)
    if type(alert).__name__ != "Alert":
        return FAIL, f"get returned {type(alert).__name__}, expected the typed Alert"
    raw = alerts.get(uuid, raw=True, resolve_picklists=False)
    if not isinstance(raw, dict) or raw["severity"]["itemValue"] != "High":
        return FAIL, f"raw+unresolved get did not keep the expanded picklist block: {raw.get('severity')!r}"
    legacy = c.alerts.get(uuid)
    if type(legacy).__name__ != "Alert" or legacy["name"] != ctx["name"]:
        return FAIL, "the legacy client.alerts accessor is not the same typed, dict-compatible record"
    wire = c.get(f"/api/3/alerts/{uuid}")
    if not isinstance(wire, dict):
        return FAIL, "the REST layer did not return a plain dict"
    return PASS, "Alert model / raw expanded block / legacy accessor / REST dict all as documented"


def step_update(c, ctx: dict) -> tuple[str, str]:
    """records.md: update returns the updated record the same way."""
    updated = c.records("alerts").update(ctx["uuid"], {"severity": "Low"}, resolve_picklists=True)
    if updated.severity != "Low":
        return FAIL, f"update did not read back 'Low': {updated.severity!r}"
    ctx["severity"] = "Low"
    return PASS, f"updated {ctx['uuid'][:8]} -> severity reads back 'Low'"


def step_picklists(c, ctx: dict) -> tuple[str, str]:
    """records.md: resolve / reverse_resolve / strict raise with the valid options."""
    iri = c.picklists.resolve("Low", picklist="Severity")
    if not str(iri).startswith("/api/3/picklists/"):
        return FAIL, f"resolve returned {iri!r}, expected a picklist IRI"
    info = c.picklists.reverse_resolve(iri)
    if not (info.get("picklist") == "Severity" and info.get("itemValue") == "Low"):
        return FAIL, f"reverse_resolve did not round-trip: {info}"
    # The tip's IRI pass-through: a bare picklist field compared by IRI.
    row = c.records("alerts").first(Query().eq("severity", iri).eq("name", ctx["name"]))
    if row is None or row.uuid != ctx["uuid"]:
        return FAIL, "the IRI pass-through query did not find the scratch record"
    try:
        c.picklists.resolve_record_fields("alerts", {"severity": "Nope"}, strict=True)
        return FAIL, "strict=True did not raise on a bad picklist value"
    except PicklistResolutionError as exc:
        if exc.field != "severity" or "Low" not in exc.valid_values:
            return FAIL, f"the strict raise is missing field/valid_values: {exc.field}, {exc.valid_values}"
    return PASS, "resolve -> reverse_resolve round trip; IRI query; strict raise carries valid options"


# --- records guide: pages, streaming, conveniences ---------------------------


def step_pages(c, ctx: dict) -> tuple[str, str]:
    """records.md: list/query return a HydraPage; total/len/has_next/page(2)."""
    alerts = c.records("alerts")
    page = alerts.list()
    if type(page).__name__ != "HydraPage" or page.total < 1 or len(page) < 1:
        return FAIL, f"list did not return a populated HydraPage (total={getattr(page, 'total', None)})"
    qpage = alerts.query(Query().eq("name", ctx["name"]))
    if [m.uuid for m in qpage.members] != [ctx["uuid"]] or qpage.total != 1 or qpage.has_next:
        return FAIL, "the name-filtered query is not exactly the one scratch record"
    page2 = alerts.query(Query().eq("name", ctx["name"]).page(2))
    if len(page2) != 0:
        return FAIL, f"page(2) of a one-record query returned {len(page2)} rows"
    return PASS, f"HydraPage introspection OK (box total {page.total}); page(2) empty as expected"


def step_iterate(c, ctx: dict) -> tuple[str, str]:
    """records.md + querying.md: iterate() streams; max_records caps."""
    alerts = c.records("alerts")
    rows = [a for a in alerts.iterate(Query().eq("name", ctx["name"]))]
    if [a.uuid for a in rows] != [ctx["uuid"]]:
        return FAIL, f"iterate over the scratch filter yielded {len(rows)} rows"
    capped = list(alerts.iterate(Query(), max_records=1))
    if len(capped) != 1:
        return FAIL, f"max_records=1 yielded {len(capped)} rows"
    return PASS, "iterate streams the filtered record; max_records caps at 1"


def step_conveniences(c, ctx: dict) -> tuple[str, str]:
    """records.md: first / count / exists one-liners."""
    alerts = c.records("alerts")
    first = alerts.first(Query().eq("name", ctx["name"]))
    if first is None or first.uuid != ctx["uuid"]:
        return FAIL, "first() did not return the scratch record"
    n = alerts.count(Query().eq("name", ctx["name"]))
    if n != 1:
        return FAIL, f"count() returned {n!r}, expected 1"
    if alerts.exists(Query().eq("name", ctx["name"])) is not True:
        return FAIL, "exists() is not True for the scratch record"
    if alerts.exists(Query().eq("name", f"{ctx['prefix']} no-such-record")) is not False:
        return FAIL, "exists() is not False for a nonexistent name"
    return PASS, "first/count/exists behave on a deterministic filter"


# --- querying guide ----------------------------------------------------------


def step_field_paths(c, ctx: dict) -> tuple[str, str]:
    """querying.md: module= auto-resolves bare picklist fields to .itemValue."""
    q = Query(module="alerts").eq("severity", ctx["severity"])
    field = q.to_body()["filters"][0]["field"]
    if field != "severity.itemValue":
        return FAIL, f"module= did not auto-suffix the picklist field: {field!r}"
    rows = [m for m in c.records("alerts").query(q.eq("name", ctx["name"]))]
    if [m.uuid for m in rows] != [ctx["uuid"]]:
        return FAIL, "the auto-suffixed query did not find the scratch record on the wire"
    try:
        Query(module="alerts").eq("typo_field", "value")
        return FAIL, "a typo'd field was accepted with module= validation on"
    except ValueError as exc:
        if "typo_field" not in str(exc) or "did you mean" not in str(exc):
            return FAIL, f"the typo error is not the documented shape: {exc}"
    return PASS, "bare 'severity' -> 'severity.itemValue' on the wire; typo'd fields refused with suggestions"


def step_leaf_operators(c, ctx: dict) -> tuple[str, str]:
    """querying.md: the leaf operator table, executed against the scratch record."""
    alerts = c.records("alerts")
    name, sev = ctx["name"], ctx["severity"]
    hour_ago = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3600))
    hour_ahead = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600))

    def n(q: Query) -> int:
        return len(alerts.query(q).members)

    checks = [
        ("eq", n(Query().eq("name", name)) == 1),
        ("neq", n(Query().eq("name", name).neq("severity.itemValue", sev)) == 0),
        ("like", n(Query().like("name", f"%{ctx['prefix']}%")) == 1),
        ("notlike", n(Query().eq("name", name).notlike("name", "%zzz-no-match%")) == 1),
        ("in_", n(Query().eq("name", name).in_("severity.itemValue", [sev, "Critical"])) == 1),
        ("nin", n(Query().eq("name", name).nin("severity.itemValue", [sev, "Critical"])) == 0),
        ("gt", n(Query().eq("name", name).gt("createDate", hour_ago)) == 1),
        ("gte", n(Query().eq("name", name).gte("createDate", hour_ahead)) == 0),
        ("lt", n(Query().eq("name", name).lt("createDate", hour_ahead)) == 1),
        ("lte", n(Query().eq("name", name).lte("createDate", "2000-01-01T00:00:00Z")) == 0),
        # isnull uses resolveddate, not assignedTo: this box auto-assigns new
        # alerts ~45s after create (live-verified), so assignedTo is only
        # transiently null -- resolveddate stays null on a fresh alert.
        ("isnull", n(Query().eq("name", name).isnull("resolveddate")) == 1),
        ("where", n(Query().where("name", "eq", name)) == 1),
    ]
    # The box mirrors writes into the published store asynchronously (publish
    # ~60s after the write); inside that window an operator can transiently
    # mis-select (observed live: isnull on a freshly updated row). Re-run only
    # the disagreeing checks until the store settles.
    builders = {
        "eq": lambda: Query().eq("name", name),
        "neq": lambda: Query().eq("name", name).neq("severity.itemValue", sev),
        "like": lambda: Query().like("name", f"%{ctx['prefix']}%"),
        "notlike": lambda: Query().eq("name", name).notlike("name", "%zzz-no-match%"),
        "in_": lambda: Query().eq("name", name).in_("severity.itemValue", [sev, "Critical"]),
        "nin": lambda: Query().eq("name", name).nin("severity.itemValue", [sev, "Critical"]),
        "gt": lambda: Query().eq("name", name).gt("createDate", hour_ago),
        "gte": lambda: Query().eq("name", name).gte("createDate", hour_ahead),
        "lt": lambda: Query().eq("name", name).lt("createDate", hour_ahead),
        "lte": lambda: Query().eq("name", name).lte("createDate", "2000-01-01T00:00:00Z"),
        "isnull": lambda: Query().eq("name", name).isnull("resolveddate"),
        "where": lambda: Query().where("name", "eq", name),
    }
    retried: list[str] = []
    for attempt in range(4):
        bad = [op for op, ok in checks if not ok]
        if not bad:
            break
        if attempt:
            retried.extend(bad)
        time.sleep(20)
        checks = [(op, n(builders[op]()) == 1) for op in bad]
    bad = [op for op, ok in checks if not ok]
    if bad:
        return FAIL, f"operators that did not select as expected: {', '.join(bad)}"
    # contains/exists are JSON-column operators (the guide says so): accepted on
    # a workflow's parameters column, refused on regular record fields.
    wf = c.records("workflows")
    wf.query(Query().contains("parameters", "input").limit(1))
    wf.query(Query().exists("parameters", True).limit(1))
    # Trigger-only operators: the guide marks them so; assert the builder shape only.
    body = Query().changed("status").in_all("tags", ["a", "b"]).to_body()
    if {f["field"] for f in body["filters"]} != {"status", "tags"}:
        return FAIL, "changed/in_all did not land in the wire body as documented"
    return PASS, (
        "12 operators selective as documented; contains/exists accepted on a JSON column; "
        "changed/in_all builder-only (trigger-only)"
        + (f"; {', '.join(sorted(set(retried)))} needed a re-check inside the box's publish window" if retried else "")
    )


def step_or_groups(c, ctx: dict) -> tuple[str, str]:
    """querying.md: nested .group() and inline .and_() OR groups, live."""
    alerts = c.records("alerts")
    sev_or = Query("OR").in_("severity.itemValue", [ctx["severity"], "Critical"])
    rows = alerts.query(Query().eq("name", ctx["name"]).group(sev_or))
    if [m.uuid for m in rows.members] != [ctx["uuid"]]:
        return FAIL, "the nested (Low OR Critical) AND name group did not match the scratch record"
    # Inline form: the chain ends at to_body() (the guide's doctest shape) --
    # a bare inline proxy is a builder, not something query() accepts.
    body = (
        Query("OR")
        .eq("name", f"{ctx['prefix']} no-such")
        .and_()
        .eq("name", ctx["name"])
        .eq("severity.itemValue", ctx["severity"])
        .to_body()
    )
    if body["logic"] != "OR" or body["filters"][1]["logic"] != "AND":
        return FAIL, "the inline .and_() group built a different wire body than documented"
    if [f["field"] for f in body["filters"][1]["filters"]] != ["name", "severity.itemValue"]:
        return FAIL, f"inline sub-group fields drifted: {body['filters'][1]['filters']}"
    # The guide's "equivalent with a pre-built group" form is the runnable one.
    inner = Query("AND").eq("name", ctx["name"]).eq("severity.itemValue", ctx["severity"])
    rows2 = alerts.query(Query("OR").eq("name", f"{ctx['prefix']} no-such").and_(inner))
    if [m.uuid for m in rows2.members] != [ctx["uuid"]]:
        return FAIL, "the pre-built OR group did not find the scratch record on the wire"
    return PASS, "nested group and inline .and_() both build the documented body; the group form matches live"


def step_quick_start(c) -> tuple[str, str]:
    """querying.md quick start: in_ + eq + sort + limit, box-wide (shape only)."""
    page = c.records("alerts").filter(
        Query()
        .in_("severity.itemValue", ["Critical", "High"])
        .eq("status.itemValue", "Open")
        .sort("createDate", "DESC")
        .limit(50)
    )
    if type(page).__name__ != "HydraPage":
        return FAIL, f"the quick-start filter returned {type(page).__name__}"
    return PASS, f"quick-start filter ran; {page.total} open Critical/High alert(s) on this box"


def step_shaping(c, ctx: dict) -> tuple[str, str]:
    """querying.md: sort / select / ignore / limit (raw pages, deterministic filter)."""
    alerts = c.records("alerts")
    # Fresh Query per variant: builder methods mutate the object they're called on.
    newest = alerts.query(Query().eq("name", ctx["name"]).sort("createDate", "DESC").limit(5), raw=True)
    if len(newest.members) != 1:
        return FAIL, "the scoped sort query did not return the scratch record"
    picked = alerts.query(Query().eq("name", ctx["name"]).select("uuid", "name", "severity"), raw=True)
    row = picked.members[0]
    if "name" not in row or "description" in row:
        return FAIL, f"select() did not trim to the selected fields: {sorted(row)}"
    stripped = alerts.query(Query().eq("name", ctx["name"]).ignore("description", "sourcedata"), raw=True)
    if "description" in stripped.members[0] or "sourcedata" in stripped.members[0]:
        return FAIL, "ignore() left a stripped field in the response"
    limited = alerts.query(Query().eq("name", ctx["name"]).limit(1))
    if len(limited.members) != 1:
        return FAIL, f"limit(1) returned {len(limited.members)} rows"
    searched = alerts.query(Query().search(ctx["prefix"]).limit(10), raw=True)
    found = any(ctx["uuid"] in str(m.get("uuid", "")) for m in searched.members)
    return PASS, (
        f"sort/select/ignore/limit behave as documented; $search accepted "
        f"({len(searched.members)} hit(s), scratch {'found' if found else 'not in top 10 - index lag?'})"
    )


def step_to_body(c) -> tuple[str, str]:
    """querying.md: to_body() is the exact dict the API receives."""
    body = Query().eq("status.itemValue", "Open").sort("createDate").limit(50).to_body()
    expected = {
        "logic": "AND",
        "filters": [{"field": "status.itemValue", "operator": "eq", "value": "Open"}],
        "sort": [{"field": "createDate", "direction": "DESC"}],
        "limit": 50,
    }
    if body != expected:
        return FAIL, f"to_body drifted from the documented shape: {body}"
    return PASS, "to_body matches the guide's documented wire body exactly"


# --- records guide: bulk writes ----------------------------------------------


def step_bulk_upsert(c, ctx: dict) -> tuple[str, str]:
    """records.md: partial batch, per-row results, then the default pre-flight."""
    alerts = c.records("alerts")
    prefix = ctx["prefix"]
    saved_check = alerts.check_values
    alerts.check_values = False  # records.md: show the server's own per-row answer
    try:
        result = alerts.bulk_upsert(
            [
                {"name": f"{prefix} bulk ok", "severity": "Low"},
                {"name": f"{prefix} bulk bad", "severity": "not-a-real-severity"},
            ],
            parse=True,
        )
    finally:
        alerts.check_values = saved_check
    if result.ok:
        return FAIL, "a batch with a bad severity reported ok=True"
    if len(result.succeeded) != 1 or len(result.failed) != 1:
        return FAIL, f"expected 1 succeeded / 1 failed, got {len(result.succeeded)}/{len(result.failed)}"
    if result.failed[0].index != 1:
        return FAIL, f"failure index {result.failed[0].index}, expected the input row 1"
    note = "ok=False; good row landed, bad row rejected at index 1"
    if "does not match any of the options" in result.failed[0].message:
        note += " (server wording matches the guide)"
    else:
        note += f" (server wording: {result.failed[0].message[:100]!r})"
    ctx.setdefault("bulk_uuids", []).extend(r.uuid for r in result.succeeded)
    # With the pre-write check on (the default), pyfsr refuses the bad row itself.
    result2 = alerts.bulk_upsert(
        [
            {"name": f"{prefix} bulk ok 2", "severity": "Low"},
            {"name": f"{prefix} bulk bad 2", "severity": "not-a-real-severity"},
        ],
        parse=True,
    )
    if len(result2.succeeded) != 1 or len(result2.failed) != 1 or result2.failed[0].index != 1:
        return FAIL, (
            f"pre-flight check shape drifted: {len(result2.succeeded)} succeeded, "
            f"{len(result2.failed)} failed at index "
            f"{result2.failed[0].index if result2.failed else '-'})"
        )
    if not result2.failed[0].message:
        return FAIL, "the pre-flight refusal carried no reason"
    ctx["bulk_uuids"].extend(r.uuid for r in result2.succeeded)
    return PASS, note + "; pre-flight refusal keeps the good row flowing"


def step_bulk_insert(c, ctx: dict) -> tuple[str, str]:
    """records.md: bulk_insert creates many rows in one request."""
    alerts = c.records("alerts")
    try:
        result = alerts.bulk_insert([{"name": f"{ctx['prefix']} bulk ins", "severity": "Low"}], parse=True)
    except Exception as exc:  # noqa: BLE001
        if type(c.auth).__name__ == "APIKeyAuth" and ("401" in str(exc) or "403" in str(exc)):
            return SKIP, "the insert route needs a JWT client (documented); this connection uses an API key"
        return FAIL, f"{type(exc).__name__}: {exc}"
    if not result.ok or len(result.succeeded) != 1:
        return FAIL, f"bulk_insert ok={getattr(result, 'ok', None)}, {len(result.succeeded)} succeeded"
    ctx.setdefault("bulk_uuids", []).extend(r.uuid for r in result.succeeded)
    return PASS, "one row created via the insert route"


def step_delete_claims(c, ctx: dict) -> tuple[str, str]:
    """records.md: delete_many by refs and delete_by_query by filter really delete."""
    alerts = c.records("alerts")
    uuids = ctx.get("bulk_uuids") or []
    if uuids:
        alerts.delete_many(uuids)
    alerts.delete_by_query(Query().like("name", ctx["prefix"]))
    left = alerts.count(Query().like("name", ctx["prefix"]))
    if left:
        return FAIL, f"{left} scratch row(s) survived delete_many + delete_by_query"
    return PASS, f"delete_many({len(uuids)}) + delete_by_query(prefix) -> 0 rows remain"


# --- driver ------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    add_instance_arg(parser)
    args = parser.parse_args()

    quiet_ssl_warnings()

    try:
        c = connect(args)
    except Exception as exc:  # noqa: BLE001
        print(f"connect failed: {exc}", file=sys.stderr)
        return 1

    wt = Walkthrough(c)
    wt.ctx["prefix"] = f"{SCRATCH_FAMILY}{int(time.time())}"

    # Informational: leftovers from a crashed earlier run of this family.
    try:
        stale = c.records("alerts").count(Query().like("name", SCRATCH_FAMILY)) or 0
        if stale:
            wt.check(
                "leftover scratch rows",
                True,
                f"{stale} row(s) match '{SCRATCH_FAMILY}' from earlier runs - "
                f"sweep with delete_by_query(like name '{SCRATCH_FAMILY}')",
            )
    except Exception as exc:  # noqa: BLE001
        wt.check("leftover scratch rows", True, f"could not count: {exc}")

    steps: list[tuple[str, Callable]] = [
        ("records: create + friendly picklist read-back", step_create),
        ("records: uuid / module:uuid / IRI all one record", step_refs),
        ("records: typed vs raw vs legacy accessor vs REST", step_return_shapes),
        ("records: update returns the updated record", step_update),
        ("records: picklist resolve / reverse / strict raise", step_picklists),
        ("records: list + query pages; page(2) empty", step_pages),
        ("records: iterate streams; max_records caps", step_iterate),
        ("records: first / count / exists", step_conveniences),
        ("querying: module= auto-resolves bare picklist fields", step_field_paths),
        ("querying: leaf operators", step_leaf_operators),
        ("querying: OR groups, nested and inline", step_or_groups),
        ("querying: quick-start filter (box-wide)", step_quick_start),
        ("querying: sort / select / ignore / limit / search", step_shaping),
        ("querying: to_body is the exact wire body", step_to_body),
        ("records: bulk_upsert partial batch + pre-flight", step_bulk_upsert),
        ("records: bulk_insert", step_bulk_insert),
        ("records: delete_many + delete_by_query", step_delete_claims),
    ]
    wt.run(steps)

    # Safety net: even if a step failed, nothing with this run's prefix survives.
    try:
        c.records("alerts").delete_by_query(Query().like("name", wt.ctx["prefix"]))
        left = c.records("alerts").count(Query().like("name", wt.ctx["prefix"]))
        wt.check("net-zero: scratch records", not left, f"{left or 0} row(s) remain after the sweep")
    except Exception as exc:  # noqa: BLE001
        wt.check("net-zero: scratch records", False, f"cleanup sweep failed: {exc}")

    return wt.finish()


if __name__ == "__main__":
    sys.exit(main())
