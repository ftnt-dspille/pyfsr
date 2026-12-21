# Audit trail

{class}`~pyfsr.api.audit.AuditAPI` (reached as `client.audit`) reads the
appliance's audit log (the gateway audit store behind the UI's audit-log
widget): who changed which record, when, through which playbook -- plus the
record history and playbook-run context views built on top of it.

```{seealso}
Runnable example:
[`examples/audit_walkthrough.py`](https://github.com/ftnt-dspille/pyfsr/blob/main/examples/audit_walkthrough.py)
-- read-only by design (retention surgery is skipped).
```

## Querying audit activities

The primary filter is `entity_uuid` -- the record to trace. Time windows accept
epoch seconds, epoch milliseconds, or ISO-8601 strings. `activities()` returns
one page; `all_activities()` walks every page for you:

```python
page = client.audit.activities(
    entity_uuid=alert.uuid,                       # one record's history
    operation="updated",                          # see operations() for valid values
    start_date="2026-11-01T00:00:00Z",
    limit=10,
)
for row in page.content:
    print(row.transaction_date, row.user, row.operation, row.display_name)

everything = client.audit.all_activities(entity_uuid=alert.uuid)  # pagination handled
print(client.audit.count(entity_uuid=alert.uuid))   # total, no rows fetched
print(client.audit.operations())                    # valid `operation` values
client.audit.get("<audit-id>")                      # one raw audit record
```

Filters compose: `component`, `user_id`, `entity_type`, and a free-text
`search` all narrow the same store, so
`all_activities(entity_uuid=..., component="playbooks")` reads as "everything
playbooks did to this record".

## A record's life story

```python
story = client.audit.lifecycle(alert.uuid)   # audit entries + playbook executions
story.entries            # one sorted timeline: field changes, links, comments, runs
story.audit_count, story.execution_count
```

`lifecycle` answers "what happened to this alert, in what order, and which
playbooks did what?" -- audit-log entries and playbook executions merged into a
single sorted timeline. Pass `include_executions=False` for audit entries only.

## The context around a playbook run

```python
ctx = client.audit.execution_context(run_pk, window_seconds=60)
ctx.concurrent_changes   # other writes to the same record during (and just before) the run
ctx.concurrent_runs      # other playbooks running at the same time
```

`execution_context` cross-references the audit log with a run's time window --
the fastest answer to "why did this playbook see state X when I expected state
Y?" when another playbook or an analyst touched the record mid-run.

## Retention and purge

```{warning}
Both calls here destroy audit history. `purge` is destructive and effectively
irreversible; its exact body-filter semantics are unverified -- prefer a narrow
filter and test on a lab box. `disable_ttl` removes the appliance's automatic
audit-log expiry, which grows the store unboundedly -- re-enable it in the UI
when you no longer need indefinite retention.
```

```python
client.audit.disable_ttl()                    # stop the TTL auto-purge (Fortinet recipe)
client.audit.purge({"entity_type": "alerts"}) # mass-delete matching audit records
```
