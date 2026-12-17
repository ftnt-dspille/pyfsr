# Automation: schedules and notifications

Two surfaces keep a FortiSOAR deployment working when nobody is watching:
**scheduled playbooks** (cron-driven workflow runs) and **system
notifications** (the per-user bell-icon feed the platform raises for record
events). This guide covers both client surfaces.

```{seealso}
Runnable examples:
[`examples/playbook_query_by_shape.py`](https://github.com/ftnt-dspille/pyfsr/blob/main/examples/playbook_query_by_shape.py)
and the playbook guides for triggering playbooks directly. Manual inputs
(a schedule's human-in-the-loop cousin) are covered in
{doc}`playbook-authoring`.
```

## Scheduled playbooks

`client.schedules` wraps the appliance's django-celery-beat scheduler
(`/api/wf/api/scheduled/`). Every scheduled task runs a **workflow**
(= playbook) either on a cron expression or on a fixed interval.

`list()` returns every task as a {class}`~pyfsr.models.ScheduledTask`. The
`id` field is a **per-request Fernet token that rotates on every call** --
never store it; look tasks up by their unique `name` instead:

```{doctest}
>>> client = demo_client()
>>> tasks = client.schedules.list()
>>> [(t.name, t.enabled) for t in tasks]
[('Hourly threat sync', True), ('Nightly ingest', False)]
```

`get()` finds one task by exact name (or `None`); cron schedules expose the
parsed {class}`~pyfsr.models.CrontabScheduleModel`:

```{doctest}
>>> nightly = client.schedules.get("Nightly ingest")
>>> nightly is None
False
>>> nightly.crontab.hour, nightly.crontab.minute
('2', '30')
>>> client.schedules.get("no-such-schedule") is None
True
```

### Creating a schedule

`create()` mirrors what the scheduler UI sends: a name, the workflow to run,
and a cron expression. `get_or_create()` is the idempotent form -- it reuses
the existing task with the same name (updating its cron) instead of failing
on the uniqueness constraint:

```{code-block} python
nightly = client.schedules.create(
    "Nightly feed ingest",
    workflow_iri="/api/3/workflows/8b41c7e2-90d4-4a15-ae3b-2c6f5d9e70a3",
    cron="30 2 * * *",
    timezone="UTC",
)
# or, safe to re-run:
nightly = client.schedules.get_or_create(
    "Nightly feed ingest",
    workflow_iri="/api/3/workflows/8b41c7e2-90d4-4a15-ae3b-2c6f5d9e70a3",
    cron="30 2 * * *",
)
```

### Enabling, firing and auditing

`enable()`/`disable()`/`set_enabled()` flip the scheduler flag; `delete()`
removes the task. `trigger_now()` fires the workflow immediately and
asynchronously -- it answers a "trigger accepted" result, not the playbook
run; track the run with `client.playbooks.wait_for_run`. It fires regardless
of the `enabled` flag, and prefers `name=` over `task_id=` because the Fernet
`task_id` captured from an earlier call can be stale:

```{code-block} python
res = client.schedules.trigger_now(name="Nightly ingest")
print(res.message)         # "The associated workflow is successfully triggered"
client.schedules.enable("Nightly ingest")
```

`audit()` returns the task's health report -- the cron expanded, the target
workflow resolved, and the recent run rows correlated from the workflow's
history. It is the quickest way to answer "is my schedule actually doing its
job?": `firing`/`pending`/`ever_fired` summarize the state and `problems`
lists every reason it may not be:

```{code-block} python
report = client.schedules.audit("Nightly ingest", run_limit=10)
print(report.firing, report.last_run_status)
for run in report.runs:
    print(run.created, run.status)     # recent run rows
for problem in report.problems:
    print("problem:", problem)
```

### Who started a run

A run row does not name its trigger, so `client.playbooks.run_origin(run)` infers
it: a person (Execute, or the API as a user), the appliance (a record trigger), another
playbook (`parent_wf`), or a schedule (a cron tick of an enabled schedule that targets the
run's playbook, within a few seconds of the run's `created`). `run_origins(runs)` does the
same for a list and fetches the schedules, playbook triggers and people once each:

```{code-block} python
runs = client.playbooks.execution_history(limit=50)
for origin in client.playbooks.run_origins(runs):
    print(origin.kind, origin.person_name or origin.schedule_name or "")
```

`kind` is `person`, `system_trigger`, `called`, `schedule` or `system`. A run resumed from an
approval link has no user and no tick, so it reads as `system_trigger` when its playbook is
triggered by a record, not as a schedule. The rules are in `pyfsr.run_origin`.

## System notifications

`client.notifications` reads (and prunes) the per-user notification feed the
platform raises for record events -- task assignments, approvals, SLA
breaches. The listing is fetched with **POST** (a `rule`-API quirk), which
the client handles for you:

```{doctest}
>>> notes = client.notifications.list()
>>> [(n.entity_type, n.event_type, n.read) for n in notes]
[('tasks', 'create', False), ('tasks', 'create', False)]
>>> notes[0].content
'<p>A task has been assigned to you!</p>'
```

`count()` is a cheap single-row fetch of just the envelope total -- the
unread-badge number:

```{doctest}
>>> client.notifications.count(read=False)
2
```

Both `list()` and `count()` accept the same filters: `read=` (unread/read),
`entity_type=` (one name or a sequence, e.g. `["alerts", "incidents"]`), and
`search=`.

`purge()` deletes notifications in bulk -- `read=True` clears everything
already read, `read=False` clears the unread ones, and no argument clears
everything. The purge runs asynchronously; the answer is an acknowledgement
({class}`~pyfsr.models.NotificationPurge` with a `status` like `"started"`
and a human-readable `result`):

```{code-block} python
ack = client.notifications.purge(read=True)
print(ack.status, ack.result)
```

## Related surfaces

- **Manual inputs** -- pause a playbook for human approval; see
  {doc}`playbook-authoring`.
- **Tasks and comments** -- records like any other; see {doc}`records`
  (`client.tasks`, `client.comments`).
- **Playbook triggers** -- the event side of automation; see
  {doc}`playbook-authoring`.
