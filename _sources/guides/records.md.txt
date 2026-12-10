# Working with Records

pyfsr offers two ways to work with FortiSOAR data: a generic
{class}`~pyfsr.records.RecordSet` that works for **any** module, and typed,
module-specific APIs like `client.alerts`.

```{seealso}
Runnable examples:
[`examples/create_and_list_alerts.py`](https://github.com/ftnt-dspille/pyfsr/blob/main/examples/create_and_list_alerts.py)
(a minimal create + read) and
[`examples/upload_attachment_record.py`](https://github.com/ftnt-dspille/pyfsr/blob/main/examples/upload_attachment_record.py)
(file upload + linking an attachment record).
```

## Generic CRUD

`client.records("<module>")` returns a {class}`~pyfsr.records.RecordSet` bound to that
module, so you never hand-build `/api/3/<module>` URLs or unwrap Hydra
envelopes:

```{code-block} python
incidents = client.records("incidents")

inc = incidents.get("0d2c...")                       # fetch by uuid
created = incidents.create(name="Breach", severity=...)
incidents.update("0d2c...", status=...)
incidents.delete("0d2c...")
```

A record reference can be a bare uuid, the `module:uuid` shorthand, or a full
`/api/3/<module>/<uuid>` IRI -- all resolve to the same record.

### Return shapes

`get` returns the bound model (here `Alert`); picklist fields come back as
friendly values (`"Low"`) by default. Pass `raw=True` for the plain decoded
dict, and `resolve_picklists=False` to keep the wire shape (IRI strings or the
full expanded `itemValue` block the box returns):

```{doctest}
>>> client = demo_client()
>>> alerts = client.records("alerts")
>>> alert = alerts.get("9f0eb603-ac1e-41c3-b47b-444589beed39")
>>> type(alert).__name__, alert.name
('Alert', 'Response Capture Test Alert')
>>> alert.severity                       # typed: friendly picklist value
'Low'
>>> raw = alerts.get("9f0eb603-ac1e-41c3-b47b-444589beed39", raw=True, resolve_picklists=False)
>>> raw["severity"]["itemValue"], raw["status"]["itemValue"]   # raw, unresolved: expanded picklist block
('Low', 'Open')
```

`create` and `update` return the created/updated record the same way;
`delete` returns `None`:

```{doctest}
>>> created = alerts.create({"name": "New Alert"}, resolve_picklists=False)
>>> type(created).__name__, created.name, created.uuid[:8]
('Alert', 'Response Capture Test Alert', '9f0eb603')
>>> updated = alerts.update(
...     "9f0eb603-ac1e-41c3-b47b-444589beed39", {"name": "Renamed"},
...     resolve_picklists=False)
>>> updated.name
'Response Capture Test Alert'
>>> alerts.delete("9f0eb603-ac1e-41c3-b47b-444589beed39")  # returns None
```

`list` and `query` return a {class}`~pyfsr.pagination.HydraPage` -- iterate it,
index `members`, or read `total` / `has_next`:

```{doctest}
>>> page = alerts.list()
>>> type(page).__name__, len(page), page.total, page.has_next
('HydraPage', 1, 1, False)
>>> [a.name for a in page]
['Response Capture Test Alert']
>>> qpage = alerts.query(Query().eq("status.itemValue", "Open"))
>>> qpage.members[0].name
'Response Capture Test Alert'
```

`iterate()` streams across pages (here one page, one record) and `first` /
`count` / `exists` are the one-liner conveniences:

```{doctest}
>>> [a.name for a in alerts.iterate(Query())]
['Response Capture Test Alert']
>>> alerts.first(Query()).name, alerts.count(Query()), alerts.exists(Query())
('Response Capture Test Alert', 1, True)
```

## Querying & iterating

Pass a {class}`~pyfsr.query.Query` to fetch a page, or `iterate()` to stream across
pages transparently:

```{code-block} python
from pyfsr import Query

page = incidents.query(Query().eq("status.itemValue", "Open").limit(50))

for rec in incidents.iterate(Query().gt("createDate", ts)):
    print(rec.name)
```

See {doc}`querying` for the full DSL.

## Typed models

`client.records("<module>")` parses each record into the module's Pydantic
model (here `Alert`) -- attribute access, validation, and picklist-IRI
flattening for free:

```{doctest}
>>> alert = client.records("alerts").get("9f0eb603-ac1e-41c3-b47b-444589beed39")
>>> type(alert).__name__, alert.name
('Alert', 'Response Capture Test Alert')
```

The legacy `client.alerts` accessor (and the other package-level module APIs)
return the same typed models now -- dict-compatible, so `raw["name"]` style
access still works:

```{doctest}
>>> raw = client.alerts.get("9f0eb603-ac1e-41c3-b47b-444589beed39")
>>> type(raw).__name__, raw["name"]
('Alert', 'Response Capture Test Alert')
```

Available typed models include `Alert`, `Incident`,
`Task`, `Comment`, `Workflow`, and
more. Look up the model class for any module with {func}`~pyfsr.models.model_for`.
When you want the untouched wire shape, pass `raw=True` on an individual read
(e.g. `client.records("alerts").get(uuid, raw=True)`) or call the REST layer
directly (`client.get("/api/3/alerts/<uuid>")`).

## Picklist resolution

Picklist fields are stored as IRIs, not friendly strings -- but pyfsr speaks
friendly names in both directions by default. `create`, `update`, and `upsert`
resolve friendly values to IRIs before sending, and reads (including the
created/updated record that comes back) map picklist IRIs and expanded
picklist objects back to friendly values, so you can pass and read `"High"` /
`"Open"` directly:

```{code-block} python
alert = client.records("alerts").create({
    "name": "Test Alert",
    "severity": "High",     # → resolved to the severity IRI on the wire
    "status": "Open",       # → resolved to the status IRI on the wire
})
alert.severity               # → 'High' on the way back
```

Resolution only touches fields the module flags as picklist-backed, passes
already-resolved IRIs through untouched, and is cached per client. Pass
`resolve_picklists=False` to skip it -- both the friendly→IRI mapping on the
way out and the IRI→friendly mapping on the way back -- when you want the raw
wire shape:

```{code-block} python
client.records("alerts").create(data, resolve_picklists=False)
client.records("alerts").get(uuid, resolve_picklists=False)
```

Need to resolve a value yourself? `client.picklists` exposes the lower-level
{func}`~pyfsr.api.picklists.PicklistsAPI.resolve` (friendly→IRI),
`reverse_resolve` (IRI→friendly), and `resolve_record_fields` /
`reverse_resolve_record_fields` record-level helpers (including a `strict=True`
mode that raises with the valid options on a bad value).

## Bulk writes with per-row results

{meth}`~pyfsr.records.RecordSet.bulk_upsert` and
{meth}`~pyfsr.records.RecordSet.bulk_insert` write many rows in one request.
FortiSOAR answers with a multi-status envelope where a *partial* batch can
half-succeed: some rows land, others are rejected with a bare error string.
Pass `parse=True` to get a {class}`~pyfsr.records.BulkUpsertResult` instead of
that raw dict -- `.ok`, `.succeeded` (typed records), and `.failed` (one
{class}`~pyfsr.records.BulkUpsertFailure` per rejected row, with the input
`index` parsed out of FortiSOAR's raw message):

```{doctest}
>>> client = demo_client_jwt()
>>> alerts = client.records("alerts")
>>> alerts.check_values = False     # show the server's own per-row answer
>>> result = alerts.bulk_upsert(
...     [{"name": "good alert", "severity": "Low"},
...      {"name": "bad alert", "severity": "not-a-real-severity"}],
...     parse=True,
... )
>>> result.ok                       # False -- at least one row was rejected
False
>>> len(result.succeeded), len(result.failed)
(1, 1)
>>> result.failed[0].index          # 0-based index into the input rows
1
>>> "does not match any of the options" in result.failed[0].message
True
```

With the pre-write check on (the default), pyfsr refuses a row like `bad alert`
itself before sending: it appears in `.failed` with its input `index` and the
reason, and the other rows are still sent. Without `parse=True` the refusal raises
{class}`~pyfsr.exceptions.ValidationError` instead, as a single write does.

`.raw` keeps the untouched server response if you need a field the result
class doesn't surface. To delete a known set of records, the mirror of a bulk
write is {meth}`~pyfsr.records.RecordSet.delete_many` (by IRI/ref list) or
{meth}`~pyfsr.records.RecordSet.delete_by_query` (by filter).

## Attachments

`client.attachments.create_from_file` uploads a local file and creates its
attachment record in one call — the two-step (upload to `/api/3/files`, then
create the `attachments` record pointing at it) collapsed:

```python
attachment = client.attachments.create_from_file(
    "./report.pdf",
    name="IR report Q3",              # defaults to the file's name
    description="Final report for the Q3 incident review",
)
attachment.uuid          # the attachments record
attachment.file.href     # the backing file's IRI
```

Extra keyword arguments become fields on the attachment record, so the
record's own picklists (e.g. `type`) resolve through the same
`resolve_picklists` machinery as any other module. Attachments link back to
their parent record through the parent's attachment field — query the
`attachments` module like any other when you need to list what's attached.

## Actors by title

The `actors` module (people and groups) gets a small convenience API of its
own because titles are **not unique** — a live appliance can carry several
distinct actors under one title:

```python
matches = client.actors.find_by_title("Dylan Spille")   # exact match, all of them
if len(matches) > 1:
    # pick by uuid / email -- never assume the first row is the right one
    ...
```

`find_by_title` returns **every** exact match; it does no fuzzy matching. `list()`
and `get()` behave like any other module's.

## Tags

`client.tags` reads the appliance's tag vocabulary. FortiSOAR stores a tag's
name in its `uuid` column (there is no separate name field), and the list
endpoint answers nothing unless `$export=true` is sent -- the wrapper hides
both footguns and returns plain name strings:

```{doctest}
>>> client = demo_client()
>>> client.tags.list()
['2022 Annual Report', '3CX Supply Chain Attack', 'Agentic AI']
```

`list(prefix="mitre")` filters server-side (the `%` wildcard is appended and
URL-encoded for you).

`map_names()` returns the `{name: IRI}` lookup -- the IRI is what a writer
stores on a record's `tags` field (or what a query filter compares against):

```{doctest}
>>> m = client.tags.map_names()
>>> m["Agentic AI"]
'/api/3/tags/Agentic%20AI'
```
