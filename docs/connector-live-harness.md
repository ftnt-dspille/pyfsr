# Connector live-test harness

`pyfsr.connector_live` runs one connector repository's live test against one FortiSOAR box. Each repo
declares its test in `live.yaml` at the repo root. The harness does the rest.

```bash
python -m pyfsr.connector_live --instance <alias> [--only a,b] [--ops-only | --branches-only]
    [--no-install] [--no-deploy] [--no-record] [--strict] [--seed scratch/seed.json] [--fsrpb PATH]
```

`--instance` is required. There is no default box. `--repo` defaults to the current directory.
The harness creates one pyfsr client per process, from the `pyfsr` instance registry.

## What a run does

1. **Install, never replace.** It packs the repo (from a staged copy whose folder name matches
   `info.json`, because repos are not all named with the `-vN` suffix) and calls
   `connectors.install_from_file(replace=False)`. If the box already serves the staged version it skips the
   install. If the box serves another version, it fails unless, after the install, the box serves the staged
   version. `replace=False` either gets refused for an active name or installs alongside the old version
   while execution keeps routing to the old one. The harness refuses to test stale code. A reconcile is a
   human decision, not the harness's.
2. **Operations.** Each `ops:` entry runs through `connectors.execute` against the connector version the box
   serves. `expect: error` marks a refusal that must happen. `retry_seconds` re-issues a call while Graph or
   another service makes a new object visible.
3. **Playbooks.** If `playbooks.source` is declared, the harness compiles the YAML with `fsrpb` (passing
   `fsrpb_db` when the repo keeps a warmed catalog copy), runs `workflow_collections.deploy(dry_run=True,
   prune=False)`, then deploys with `prune=False`. The deploy never prunes and never replaces a collection.
4. **Branches.** Each `branches:` entry runs through `playbooks.run_and_wait`. `answers` auto-answers manual-input
   and approval gates by prompt title or input name, or by button label or index. `expect_status` defaults to
   `finished`. `expect_step`, when set, must finish.
5. **Records.** The tracked record `docs/live-record.json` holds op ids, statuses, branch results, refs and the
   not-live list. It holds no timestamps, box names, primary keys or secrets. Refs are sequence labels
   (`op:3`, `run:2`). The local record `scratch/live-record.json` (gitignored) holds the box alias, the run
   primary keys, the timestamp and failure details.
6. **Output.** One table per phase, the not-live list, a summary, and `RESULT: PASS|FAIL`. Exit status is 1 on any
   failing op or branch. A tracked-record difference fails the run only with `--strict`.

`needs-provisioning` is a status, not a failure. It means the box or the lab lacks the object the test needs: an
unset environment variable, an unresolved `${seed:...}` value, or a configuration that is not on the box.

## live.yaml

```yaml
connector: microsoft-office-365-feed-v2     # name the box knows the connector by
config: "Office 365 Feed Lab"               # optional configuration name
playbooks:
  source: playbooks/playbooks.yaml          # compiled with fsrpb
  fsrpb_db: .cache/fsr_reference_<alias>.db # optional warmed catalog copy
ops:
  - op: fetch_indicator
    id: fetch_indicator_ip                  # optional; defaults to op
    params: {indicator_type: IP, limit: 5}
    expect: ok                              # ok | error
    config: "Lab bad secret"                # optional: this operation runs under another configuration
    expect_error: "404"                     # optional: with expect: error, the refusal must carry this text
    retry_seconds: 0
    note: "IP indicators, first pull"
    requires: [SOME_ENV]                    # env names that must be set
branches:
  - name: incremental_pull_fetches
    playbook: "Office 365 feed - Incremental indicator pull"
    collection: "SOC Use Cases - Microsoft Office 365 feed v2 (lab)"
    env: {indicator_type: IP, limit: 5}     # trigger inputs
    inputs: {}
    answers: {"Approve": 0}                 # gate title or input name -> answer
    expect_status: finished
    expect_step: "Indicators Fetched"
    expect_outcome: indicators_fetched      # informational label
    timeout: 300
not_live_testable:
  - item: "HTTP 401 from a bad secret"
    reason: "why it cannot run live, and which script covers it instead"
```

Placeholders are `${NAME}` (environment) and `${seed:key}` (the seed file). Placeholders are resolved in `params`,
`env`, `inputs` and `answers`. An unresolved placeholder makes the item `needs-provisioning`. The harness never
prints secret values.

## Where each piece belongs

- `make seed` writes `scratch/seed.json`: placeholder values produced by the repo's seed script (for example
  a test mailbox name). Placeholders only in tracked files.
- `make live INSTANCE=<alias>` runs the harness, usually through `envrun` for credentials.
- `make test` is offline and never calls the harness.

## Not covered

The harness does not chain one operation's output into a later one. Setup and teardown go in a branch's
`before:` and `after:` lists (`after` runs even when the branch fails). An operation can name its own
`config:` (for example a configuration with a wrong secret, to capture a 401); otherwise it uses the run's.
Anything else (an object created per run whose id feeds later calls) stays in a small repo script. The
`not_live_testable` list must name each such gap.
