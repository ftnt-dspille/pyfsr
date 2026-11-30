# Connector live-test harness

`pyfsr.connector_live` runs one connector repository's live test against one FortiSOAR box. Each repo
declares its test in `live.yaml` at the repo root. The harness does the rest.

```bash
python -m pyfsr.connector_live --instance <alias> [--only a,b] [--ops-only | --branches-only]
    [--no-install] [--no-deploy] [--no-record] [--strict] [--seed scratch/seed.json] [--fsrpb PATH]
```

`--instance` is required. There is no default box. `--repo` defaults to the current directory.
A partial run (`--only`, `--ops-only`, `--branches-only`) updates only the rows it ran in
`docs/live-record.json` and keeps the others, so re-running a few failed rows does not shrink the record.
A prior record for a different connector version is replaced, not merged.
The harness creates one pyfsr client per process, from the `pyfsr` instance registry, and reuses it for
every call. It never creates a client per operation and never retries by re-authenticating.

## What a run does

1. **Install, never replace.** It packs the repo (from a staged copy whose folder name matches
   `info.json`, because repos are not all named with the `-vN` suffix) and calls
   `connectors.install_from_file(replace=False)`. If the box already serves the staged version it skips the
   install. If the box serves another version, it fails unless, after the install, the box serves the staged
   version. `replace=False` either gets refused for an active name or installs alongside the old version
   while execution keeps routing to the old one. The harness refuses to test stale code. A reconcile is a
   human decision, not the harness's.
2. **Configuration preflight.** When the spec names a configuration (the run's `config:`, or any operation's or
   branch's `config:`), the harness checks the box for two configurations of the connector flagged default
   (`INTEGRATION-13`). It refuses the run when a named configuration is one of the flagged ones. See
   [Configurations](#configurations).
3. **Setup.** The `setup:` operations run once, in order, before anything else. If one does not finish
   (`error`, `needs-provisioning` or `skipped`), the selected operations and branches are recorded as
   `skipped` with the reason `setup did not finish`, and nothing else runs.
4. **Operations.** Each `ops:` entry runs through `connectors.execute` against the connector version the box
   serves. `expect: error` marks a refusal that must happen (see [Typed refusals](#typed-refusals)).
   `retry_seconds` re-issues a call while Graph or another service makes a new object visible.
5. **Playbooks.** If `playbooks.source` is declared, the harness compiles the YAML with `fsrpb` (passing
   `fsrpb_db` when the repo keeps a warmed catalog copy), runs `workflow_collections.deploy(dry_run=True,
   prune=False)`, then deploys with `prune=False`. The deploy never prunes and never replaces a collection.
6. **Branches.** Each `branches:` entry runs through `playbooks.run_and_wait`. `answers` auto-answer manual-input
   and approval gates, in the triggered run and in its child runs. `expect_status` defaults to `finished`.
   `expect_step`, when set, must finish. `expect_not_steps`, when set, must not finish.
7. **Teardown.** The `teardown:` operations run last, every one of them, even when setup, an operation or a
   branch failed. A teardown step whose saved value was never set is `skipped`, not an error.
8. **Records.** The tracked record `docs/live-record.json` holds op ids, statuses, branch results, refs and the
   not-live list. It holds no timestamps, box names, primary keys or secrets. Refs are sequence labels
   (`op:3`, `run:2`). The local record `scratch/live-record.json` (gitignored) holds the box alias, the run
   primary keys, the timestamp and failure details.
9. **Output.** One table per phase, the not-live list, the untyped refusals, a summary, and `RESULT: PASS|FAIL`.
   Exit status is 1 on any failing op or branch. A tracked-record difference fails the run only with `--strict`.

`needs-provisioning` is a status, not a failure. It means the box or the lab lacks the object the test needs: an
unset environment variable, an unresolved `${seed:...}` value, or a configuration that is not on the box.

`skipped` is also not a failure. It means a chained value (`${saved:...}`) was never produced, because the
step that should have saved it did not finish or found nothing. A step that depends on a value it does not
have is not run.

## Error text in the records

A failed (`error`) or refused (`expected-error`) operation row carries an `error` field: `HTTP <status>`, the
connector or server error code when the text shows one, and the first 200 characters of the message. Before it is
stored, hosts and URLs, IP addresses, UUID-like values, e-mail addresses and long token-like strings are replaced with
`<host>`, `<url>`, `<ip>`, `<uuid>`, `<email>` and `<token>`. The same field is in the tracked record, so read it before
you commit a changed `docs/live-record.json`: other identifiers in the message (a short tenant name, for example) are
not scrubbed.

## live.yaml

```yaml
connector: microsoft-office-365-feed-v2     # name the box knows the connector by
config: "Office 365 Feed Lab"               # optional configuration name
playbooks:
  source: playbooks/playbooks.yaml          # compiled with fsrpb
  fsrpb_db: .cache/fsr_reference_<alias>.db # optional warmed catalog copy
setup:                                      # once, before everything else
  - op: create_scratch_group
    save: {group_id: id}                    # values from the result: ${saved:group_id}
teardown:                                   # once, last, even on failure
  - op: delete_scratch_group
    params: {group_id: "${saved:group_id}"}
ops:
  - op: fetch_indicator
    id: fetch_indicator_ip                  # optional; defaults to op
    params: {indicator_type: IP, limit: 5}
    expect: ok                              # ok | error
    config: "Lab bad secret"                # optional: this operation runs under another configuration
    expect_error: {status: 404, contains: "not found"}   # typed refusal (see below)
    transport_retries: 2                    # ConnectionError / ReadTimeout retries; 0 for a write
    retry_seconds: 0
    note: "IP indicators, first pull"
    requires: [SOME_ENV]                    # env names that must be set
  - op: list_users
    config: "Lab bad secret"
    auth_failure: 401                       # shorthand: needs config; expects a 401 refusal
branches:
  - name: incremental_pull_fetches
    playbook: "Office 365 feed - Incremental indicator pull"
    collection: "SOC Use Cases - Microsoft Office 365 feed v2 (lab)"
    config: "Office 365 Feed Lab"           # optional, see Configurations
    env: {indicator_type: IP, limit: 5}     # trigger inputs
    inputs: {}
    answers:                                # exact title or input name -> answer
      "Approve": 0
      "re:^Review export of case .*": "Approve"   # regex on the title (key prefix re:)
    expect_status: finished
    expect_step: "Indicators Fetched"
    expect_not_steps: ["Notify analyst"]    # must not finish (skipped or absent is fine)
    expect_outcome: indicators_fetched      # informational label
    timeout: 300
not_live_testable:
  - item: "HTTP 401 from a bad secret"
    reason: "why it cannot run live, and which script covers it instead"
```

Placeholders are `${NAME}` (environment), `${seed:key}` (the seed file) and `${saved:name}` (a value an
earlier operation saved). Placeholders are resolved in `params`, `config`, `env`, `inputs` and `answers`. An
unresolved environment or seed placeholder makes the item `needs-provisioning`. An unset saved value makes it
`skipped`. The harness never prints secret values.

## Chained values

An operation can `save:` values from its result. The value is a path into the connector's `data`, under a name:

```yaml
- op: create_vm
  save: {vm_id: id, first_nic: "networkInterfaces[0].id"}
- op: power_on
  params: {vm_id: "${saved:vm_id}"}
```

- A dotted path (`value[0].id`, `properties.0.name`) needs nothing else. Any other expression is a JMESPath
  expression and needs the optional `jmespath` package; `live.yaml` is refused at load time without it.
- A whole placeholder (`"${saved:ids}"`) passes the saved object through, so a list stays a list. Inside a
  longer string it is written as text.
- A path that finds nothing does not fail the operation. The operation stays `ok` and its row says which name
  was not saved. A later step that needs the name is `skipped`.
- Saved values live only in the run's memory and are never written to a record.
- `setup:` and `teardown:` operations save and read values the same way, and so do the operations of a branch's
  `before:` and `after:` lists.

## Configurations

`config:` on an operation selects a connector configuration by name (or by UUID); the call passes it as
`connectors.execute(config=...)`. An operation without it uses the run's configuration. An unknown name is
`needs-provisioning`.

A branch's `config:` does two things. The branch's `before:` and `after:` operations inherit it unless they set
their own, and the playbook receives it as the run input `config` (unless `env` already sets one). A playbook
uses it when a connector step takes `config: "{{ vars.input.params.config }}"`. Otherwise the playbook's own
configuration choices apply.

**A second configuration must not be a default.** A connector with two configurations flagged default fails
every operation that names no configuration (`INTEGRATION-13`). Keep the lab configuration as the only default,
and create the bad-secret or reduced-scope configuration with the default flag off. The harness refuses a run when
a configuration it names is flagged default and another configuration of the connector is flagged too. Clear the
extra flag with `pyfsr connectors.resolve_default_conflict(...)` (dry run first), then rerun.

`auth_failure` is a shorthand for the common case: a bad-secret configuration that must answer 401 (or 403).

```yaml
- op: list_users
  config: "Lab bad secret"
  auth_failure: 401        # true means 401; 403 for a reduced-scope configuration
```

It requires `config:`, sets `expect: error`, and matches `expect_error: {status: 401}` unless you give an
`expect_error` yourself.

## Typed refusals

`expect: error` marks an operation that must be refused. `expect_error` says what the refusal must be:

```yaml
expect_error: {status: 404, code: Request_ResourceNotFound}   # every key given must match
expect_error: {contains: AuthorizationFailed}
```

- `status` is the HTTP status code of the error, from the error the call raised. A number in the message does not
  count: `status: 404` against a 500 whose text says "404" is a mismatch. A connector that reports a failure as a
  `Failure` result (no HTTP status) can match `code` or `contains`, never `status`.
- `code` is a case-insensitive substring of the error text, for example a Graph or ARM error code.
- `contains` is a case-insensitive substring of the error text.

The operation passes only when every declared key matches. A refusal that matches none of them, or a different
one, is an `error` with a reason naming the keys that did not match (`refused, but not as declared (status)`).
The reason never carries the error text.

The older forms still work: `expect_error: "404"` (the text must appear) and `expect_error: true` (any refusal).
They are reported as **untyped**. The row carries `error_match: "untyped"`, the output lists the untyped refusals,
and the summary counts them as `untyped-refusal=N`. A typed row carries `error_match: "typed"`. Move each untyped
declaration to the mapping form when you touch its `live.yaml`.

## Prompts in child runs

`answers:` auto-answers every manual-input and approval gate the run pauses on: in the triggered run and in each
child run (a sub-playbook started with `workflow_reference` or a loop). Keys match in this order:

1. the exact prompt title (the step's `title:`);
2. the exact input variable name;
3. a key written as `"re:<pattern>"`, matched against the title with a regular expression search. The first
   matching `re:` key in the order written wins.

Use the `re:` form for a title that changes per run (for example one that embeds a case name or an item count).
Anchor the pattern (`re:^Review export of case .*`) so it cannot match another prompt. A pattern that is not a
valid regular expression fails the branch.

An answer that raises is retried on a later poll, at most three times, and then fails the branch. Polling runs at
the usual interval and is bounded by the branch's `timeout`.

The branch row records `answered`: the `answers:` keys that answered a prompt, in order, one per prompt. It keeps the
key from `live.yaml`, never the prompt text, because prompt text can carry box data. A branch that declares
`answers:` but answers no prompt fails with "answers declared but no prompt was answered". Without that check, a
branch whose gate never fired could pass on its terminal step alone.

## Negative step assertions

`expect_not_steps:` lists step names that must not run. The branch fails when one of them finished (any
status other than not-run). A step that is `skipped`, or that the run never reached, passes. The check covers
the triggered run and its child runs. If the run reports no step detail, the check cannot pass, and the branch
says so.

```yaml
expect_not_steps: ["Revoke exposures"]
```

## Transport retries

An operation is retried on the same client when the call raises a `ConnectionError` or a `ReadTimeout`. It
retries at most `transport_retries` times, with a 2 s and then a 5 s pause. A server error, a `Failure` result
and any other exception are not retried. A `ReadTimeout` does not prove the call did not run, so the default
depends on the operation's name:

- an operation whose first name token is a write verb (`create_`, `update_`, `delete_`, `add_`, `remove_`, `set_`,
  `send_`, `start_`, `run_`, `block_`, `isolate_`, `execute_`… see `WRITE_VERBS` in the module) defaults to `0`;
- any other operation defaults to `2`.

An explicit `transport_retries:` in `live.yaml` always wins. A read that should not be retried sets `0`; a write
that is known to be idempotent sets `2`. The operation's `info.json` category is not used: connector categories
name the product area (Firewall, Analytics and SIEM…), not read or write.

## Setup and teardown

`setup:` and `teardown:` take the same operation entries as `ops:`. Setup runs once, before the operations and
branches, and the selected operations and branches are skipped when it does not finish. Teardown runs once, last,
after everything else. Every teardown step runs, even when an earlier one fails or nothing else ran. A teardown
failure fails the run. Setup and teardown run in every mode (`--ops-only`, `--branches-only`) and under `--only`,
because they are the fixture for what the run tests.

A branch's `before:` and `after:` lists stay for setup and teardown that belong to one branch. `after:` runs even
when the branch fails.

## Where each piece belongs

- `make seed` writes `scratch/seed.json`: placeholder values produced by the repo's seed script (for example
  a test mailbox name). Placeholders only in tracked files.
- `make live INSTANCE=<alias>` runs the harness, usually through `envrun` for credentials.
- `make test` is offline and never calls the harness.

## Not covered

The harness chains values only as described above. A value that needs a script (a computed signature, a value
from a second connector, a wait for a state the box does not report) stays in a small repo script. The
`not_live_testable` list must name each such gap, with the reason and the script that covers it.
