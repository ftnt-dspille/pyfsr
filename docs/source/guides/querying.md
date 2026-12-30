# Querying

{class}`~pyfsr.query.Query` is a fluent builder for FortiSOAR's structured query
endpoint (`POST /api/query/{module}`). Every method returns `self` so calls chain
naturally. Results come back as typed {class}`~pyfsr.pagination.HydraPage` objects
that you can iterate, slice, or introspect.

```{note}
This guide covers the pyfsr `Query` **builder** (the Python ergonomics). For the underlying
**wire protocol** -- every filter/aggregation operator, OR/AND nesting, `$search`, Elasticsearch
global search, pagination, and source-verified quirks -- see the canonical FortiSOAR Query API
reference: the canonical FortiSOAR Query API doc (`<fortisoar-docs>/FortiSOAR_Query_Aggregation_and_Filter_Options.md`).
```

```{seealso}
A runnable, guided tour of every builder feature lives in
[`examples/query_dsl_tour.py`](https://github.com/ftnt-dspille/pyfsr/blob/main/examples/query_dsl_tour.py).
```

## Quick start

```python
from pyfsr import FortiSOAR, Query

client = FortiSOAR("https://your-fsr", token="...")

# Fetch the 50 most recent open Critical/High alerts
alerts = client.records("alerts").filter(
    Query()
    .in_("severity.itemValue", ["Critical", "High"])
    .eq("status.itemValue", "Open")
    .sort("createDate", "DESC")
    .limit(50)
)

for alert in alerts:
    print(alert.name, alert.severity)
```

## Field path syntax

FortiSOAR field paths follow a consistent pattern:

| Field type | Path to filter by display value | Path to filter by IRI/UUID |
|---|---|---|
| Picklist (severity, status…) | `severity.itemValue` | `severity` (IRI) |
| Single relationship (assignedTo…) | `assignedTo.name` | `assignedTo.uuid` |
| Scalar (name, sourceId…) | `name` | -- |
| Date/epoch | `createDate` | -- |

The `.itemValue` suffix is the most common pattern -- it lets you write
`"Critical"` instead of `/api/3/picklists/<uuid>`:

```python
Query().eq("severity.itemValue", "Critical")
Query().eq("status.itemValue", "Open")
Query().eq("type.itemValue", "Brute Force Attack")
```

:::{tip}
**Bind the query to a module and pyfsr fills in `.itemValue` for you.** When you
pass `module=`, a bare picklist field is auto-resolved to its `.itemValue` path,
so you can drop the suffix entirely:

```{doctest}
>>> Query(module="alerts").eq("severity", "Critical").to_body()["filters"][0]["field"]
'severity.itemValue'
```

If you pass an IRI or UUID value instead (e.g. `eq("severity", "/api/3/picklists/…")`),
pyfsr leaves the field bare so the comparison is by IRI. This only applies to
picklist fields; module relationships like `assignedTo` stay explicit (you choose
`.name` vs `.uuid`).
:::

## Leaf operators

Each method adds one condition. All conditions in the same `Query` are joined by
its `logic` (default `"AND"`):

```python
# Records open AND created in the last 24 hours AND named "phishing*"
from datetime import datetime, timedelta, timezone
Query()
    .eq("status.itemValue", "Open")
    .gt("createDate", (datetime.now(timezone.utc) - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    .like("name", "%phishing%")
```

Date comparisons (`lt`/`lte`/`gt`/`gte`) take ISO 8601 strings. Epoch numbers --
even passed as strings -- are answered with a server 500, and `like`/`notlike`
lowercase the value before matching, so `%Phishing%` and `%phishing%` are the same
pattern.

| Method | Meaning | Example |
|---|---|---|
| `eq(field, value)` | equals | `.eq("status.itemValue", "Open")` |
| `neq(field, value)` | not equals | `.neq("status.itemValue", "Closed")` |
| `lt(field, value)` | less than | `.lt("createDate", "2026-01-01T00:00:00Z")` |
| `lte(field, value)` | ≤ | `.lte("id", 1000)` |
| `gt(field, value)` | greater than | `.gt("createDate", "2026-01-01T00:00:00Z")` |
| `gte(field, value)` | ≥ | `.gte("id", 500)` |
| `in_(field, values)` | any of list | `.in_("severity.itemValue", ["Critical", "High"])` |
| `nin(field, values)` | none of list | `.nin("status.itemValue", ["Closed", "Resolved"])` |
| `like(field, pattern)` | SQL LIKE -- use `%` / `_` wildcards; the value is lowercased | `.like("name", "%phishing%")` |
| `notlike(field, pattern)` | SQL NOT LIKE, same wildcards as `like` | `.notlike("name", "%test%")` |
| `contains(field, value)` | JSON containment -- JSON/object columns only (e.g. a workflow's `parameters`); the server refuses it on regular record fields | `.contains("parameters", "malware")` |
| `exists(field, bool)` | JSON path existence -- JSON/object columns only, same scope as `contains` | `.exists("parameters", True)` |
| `isnull(field, bool)` | field null/non-null | `.isnull("resolvedDate")` |
| `changed(field)` | field changed (trigger only) | `.changed("status")` |
| `in_all(field, values)` | contains all (trigger only) | `.in_all("tags", ["a", "b"])` |

The escape hatch `where(field, operator, value)` works for any operator string.

## OR logic and nested groups

The top-level `Query` joins its conditions with `AND` by default. To express OR,
either change the top-level logic or nest a sub-group:

```python
# Match Open OR In Progress (top-level OR)
Query("OR").eq("status.itemValue", "Open").eq("status.itemValue", "In Progress")

# Match (Critical OR High) AND Open  (nested group)
severity_filter = Query("OR").in_("severity.itemValue", ["Critical", "High"])

client.records("alerts").filter(
    Query()
    .eq("status.itemValue", "Open")
    .group(severity_filter)
)
```

### Inline grouping with `.or_()` and `.and_()`

`.group()` is explicit but verbose. `.or_()` and `.and_()` build the same nested
groups inline -- pass a pre-built `Query`, or call with no argument to open an
inline context that collects the following leaf filters:

```python
# (status == Open) OR (type == phishing AND severity == High)
(Query("OR")
 .eq("status.itemValue", "Open")
 .and_()                              # opens an AND sub-group
 .eq("type.itemValue", "phishing")
 .eq("severity.itemValue", "High"))

# Equivalent with a pre-built group:
inner = Query("AND").eq("type.itemValue", "phishing").eq("severity.itemValue", "High")
Query("OR").eq("status.itemValue", "Open").and_(inner)
```

Inside an inline context, leaf methods (`.eq()`, `.in_()`, …) apply to the
sub-group, while shaping methods (`.sort()`, `.select()`, `.limit()`) and the
terminal `.to_body()` / `.model()` apply to and close out the parent query:

```python
(Query("OR")
 .eq("status.itemValue", "Open")
 .and_().eq("type.itemValue", "phishing").eq("severity.itemValue", "High")
 .sort("createDate", "DESC")          # applies to the parent query
 .limit(50))
```

The wire body these build is exactly what you'd hand-assemble -- an `AND`
sub-group nested under the parent's filters:

```{doctest}
>>> body = (Query("OR")
...     .eq("status.itemValue", "Open")
...     .and_().eq("type.itemValue", "phishing").eq("severity.itemValue", "High")
...     .to_body())
>>> body["logic"]
'OR'
>>> body["filters"][1]["logic"]
'AND'
>>> [f["field"] for f in body["filters"][1]["filters"]]
['type.itemValue', 'severity.itemValue']
```

Arbitrary depth is reachable by nesting `.group()` inside a pre-built sub-group --
e.g. `(A AND (B OR C)) OR (D AND E)`:

```python
(Query("OR")
 .and_(Query("AND")
       .eq("status.itemValue", "Open")
       .group(Query("OR").eq("type.itemValue", "A").eq("type.itemValue", "B")))
 .and_(Query("AND")
       .eq("severity.itemValue", "High")
       .eq("owner.itemValue", "alice")))
```

## Sorting and shaping results

```python
Query().sort("createDate", "DESC")      # newest first (default direction)
Query().sort("name", "ASC")             # alphabetical
Query().sort("createDate").sort("name") # multi-field sort

Query().select("uuid", "name", "severity", "status")  # return only these fields
Query().ignore("description", "sourcedata")            # strip large fields

Query().limit(100)        # page size (default 30)
Query().search("lateral movement")  # full-text search alongside filters
```

## Working with pages

`filter()` and `query()` return a {class}`~pyfsr.pagination.HydraPage`:

```python
page = client.records("alerts").filter(Query().eq("status.itemValue", "Open").limit(30))

print(f"{page.total} total open alerts")   # hydra:totalItems
print(f"Got {len(page)} on this page")     # records on this page

for alert in page:                          # iterable
    print(alert.name)

if page.has_next:
    next_page = client.records("alerts").filter(Query().eq("status.itemValue", "Open").limit(30).page(2))
```

The executed shape against a recorded response (no network -- `demo_client()`
replays a captured `/api/query/alerts` page):

```{doctest}
>>> client = demo_client()
>>> page = client.records("alerts").filter(Query().eq("status.itemValue", "Open"))
>>> type(page).__name__
'HydraPage'
>>> page.total, len(page), page.has_next     # hydra:totalItems, on-page count, more?
(1, 1, False)
>>> page.members[0].name                     # index members directly
'Response Capture Test Alert'
>>> [a.name for a in page]                    # or iterate
['Response Capture Test Alert']
```

## Listing records without the query DSL

`list()` fetches one page of a module **unfiltered** (`GET /api/3/<module>`) --
filtering belongs to `query()`/`filter()` above. The GET endpoint does accept
its own lightweight filter grammar as plain query params, `field$op=value`
(AND-only, `eq` is the default operator, and `like` is SQL LIKE: explicit `%`
wildcards with the value lowercased):

```python
# GET-native filters travel through params=
page = client.records("incidents").list(params={"name$like": "%case-000%"})

# several parts are ANDed; association paths use dots
page = client.records("alerts").list(params={"severity.itemValue$in": "high,critical"})
```

There is **no `$filter` parameter** on this endpoint: a string filter sent as
`params={"$filter": "name like 'CASE-000%'"}` is silently ignored by the
appliance (every row comes back, live-verified on 8.0.x -- even
`uuid eq <a real uuid>` matches everything). pyfsr refuses that param instead
of passing the trap through, and points at the two working filters
(`query()`/`filter()` with a {class}`~pyfsr.query.Query`, or the
`field$op=value` grammar above).

## Streaming all results with `iterate()`

For processing more records than fit on one page, `iterate()` pages automatically:

```python
# Stream every open alert -- pages fetched on demand, no manual pagination
for alert in client.records("alerts").iterate(Query().eq("status.itemValue", "Open")):
    print(alert.uuid, alert.name)

# Cap at 500 records
for alert in client.records("alerts").iterate(Query(), max_records=500):
    ...
```

## Convenience methods

For common one-liners, {class}`~pyfsr.records.RecordSet` provides shortcuts:

```python
alerts = client.records("alerts")

# First matching record (or None)
latest = alerts.first(Query().eq("status.itemValue", "Open").sort("createDate", "DESC"))

# Total count without fetching records
n = alerts.count(Query().eq("status.itemValue", "Open"))
print(f"{n} open alerts")

# Boolean existence check
if alerts.exists(Query().eq("sourceId", event_id)):
    print("already ingested")
```

## Inspecting the raw query body

Call `to_body()` to see the exact dict sent to the API -- useful for debugging or
passing to lower-level calls:

```{doctest}
>>> q = Query().eq("status.itemValue", "Open").sort("createDate").limit(50)
>>> q.to_body()
{'logic': 'AND', 'filters': [{'field': 'status.itemValue', 'operator': 'eq', 'value': 'Open'}], 'sort': [{'field': 'createDate', 'direction': 'DESC'}], 'limit': 50}
```

Pass `module=` to enable field-path validation against the shipped field
knowledge base:

```{doctest}
>>> Query(module="alerts").eq("severity.itemValue", "Critical").to_body()["filters"][0]
{'field': 'severity.itemValue', 'operator': 'eq', 'value': 'Critical'}

>>> Query(module="alerts").eq("typo_field", "value")  # doctest: +ELLIPSIS
Traceback (most recent call last):
    ...
ValueError: 'alerts' has no field 'typo_field' (in path 'typo_field'); did you mean one of: ...
```

## Global search

For free-text search across modules (the box the UI search bar uses), call
{func}`client.search() <pyfsr.api.search.SearchAPI.search>` with the search
terms and the module *api names* to search (the same names
`client.records()` takes; list yours with `client.modules.list()`):

```{code-block} python
# Cross-module text search -- alerts and incidents mentioning "phishing"
res = client.search(["phishing"], index=["alerts", "incidents"])
```

The result is a {class}`~pyfsr.api.search.GlobalSearchResult`. By default each hit
is hydrated into its typed record (an extra `GET` per hit, batched), so
`.records` holds real `Alert`/`Incident` objects you can use directly:

```{doctest}
>>> client = demo_client()
>>> res = client.search(["response"], index=["alerts"])
>>> res.total, len(res.hits), len(res.records)
(1, 1, 1)
>>> res.records[0].name, res.records[0].severity
('Response Capture Test Alert', 'Low')
```

Each raw hit in `.hits` carries the Elasticsearch fields (`_index`, `_id`,
`_score`, `_source`). Pass `hydrate=False` to skip the per-hit fetch for a
cheap "just the matches" call -- `.hits` is still filled from the response,
`.records` stays empty, and `.raw` holds the full
`{totalItems, results, context_code}` envelope:

```{doctest}
>>> cheap = client.search(["response"], index=["alerts"], hydrate=False)
>>> cheap.hits[0]["_source"]["name"]
'Response Capture Test Alert'
>>> len(cheap.records), sorted(cheap.raw)
(0, ['context_code', 'results', 'totalItems'])
```

`search()` also takes `size`/`offset` for paging, `sort`, `search_type`
(`"phrase_prefix"` by default), and `modify_date_gte`/`modify_date_lte` to
bound the search window.

## Querying playbooks

Everything above queries *records* in any module. Playbooks get their own
purpose-built query layer on top of the same server-side search:
{class}`~pyfsr.api.playbooks.PlaybooksAPI` answers the questions you actually
ask about playbooks -- which ones fire on a trigger
({meth}`~pyfsr.api.playbooks.PlaybooksAPI.find_by_trigger_type`), which use a
step type ({meth}`~pyfsr.api.playbooks.PlaybooksAPI.find_with_step_type`) or a
connector ({meth}`~pyfsr.api.playbooks.PlaybooksAPI.find_using_connector`),
which reference a given playbook
({meth}`~pyfsr.api.playbooks.PlaybooksAPI.find_referencing`), which serve an
HTTP route ({meth}`~pyfsr.api.playbooks.PlaybooksAPI.find_by_route`) -- plus
client-side structural matching
({meth}`~pyfsr.api.playbooks.PlaybooksAPI.match`,
{meth}`~pyfsr.api.playbooks.PlaybooksAPI.match_across`) for shapes server-side
search cannot express. See {doc}`playbook-discovery`; inspecting runs and
versions lives in {doc}`playbook-authoring`.
