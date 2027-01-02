# Playbook Authoring & Deployment

pyfsr can author FortiSOAR playbooks from **YAML** and deploy them through the
same import path the UI uses. You write a collection as readable YAML, an
optional compiler turns it into the FortiSOAR export envelope, and pyfsr pushes
it to the appliance -- no hand-building of workflow/step/route JSON.

```{seealso}
Runnable examples:
[`examples/deploy_playbook_from_yaml.py`](https://github.com/ftnt-dspille/pyfsr/blob/main/examples/deploy_playbook_from_yaml.py)
(YAML → compile → deploy),
[`examples/create_safe_playbook.py`](https://github.com/ftnt-dspille/pyfsr/blob/main/examples/create_safe_playbook.py)
(hand-built JSON), and the sample
[`examples/playbooks/yaml_demo.yaml`](https://github.com/ftnt-dspille/pyfsr/blob/main/examples/playbooks/yaml_demo.yaml).
A complete runnable walkthrough of this guide lives in
[`examples/playbook_authoring_walkthrough.py`](https://github.com/ftnt-dspille/pyfsr/blob/main/examples/playbook_authoring_walkthrough.py).
```

## The compiler is an optional extra

The YAML→JSON compiler ships separately from core pyfsr. Install it with the
`playbooks` extra:

```bash
pip install "pyfsr[playbooks]"
```

Core pyfsr never imports it. Until it's installed, the compile/deploy entry
points raise {class}`~pyfsr.authoring.PlaybooksExtraNotInstalled` with that exact
hint. The non-authoring collection methods
({meth}`~pyfsr.api.workflow_collections.WorkflowCollectionsAPI.import_from_file`,
`list`, `delete`, …) work without it.

## Writing a playbook in YAML

A playbook file describes one collection and its workflows. The smallest useful
shape (see the sample for the full file):

```yaml
collection: pyfsr YAML Demo
description: Authored in YAML, deployed with pyfsr.
visible: true

playbooks:
  - name: pyfsr YAML Demo - Stamp Result
    is_active: false
    steps:
      - name: Start
        type: start
        next: Set Result

      - name: Set Result
        type: set_variable
        vars:
          greeting: hello from pyfsr
          source: yaml
```

The YAML schema (step types, their arguments, routing) is owned by the
`fsr_playbooks` compiler. The compiler validates every step against a reference
catalog of FortiSOAR step types and emits diagnostics (with `code`, `path`,
`message`, and often a `suggestion`) when something won't import.

```{tip}
For the **full DSL** -- every top-level key, every step `type`, the friendly
fields each accepts, and the `start_on_create` / `start_on_update` record
triggers -- see the {doc}`playbook-yaml-reference`.
```

## Deploying from Python

The high-level path lives on `client.workflow_collections`. Compile and import
in one call:

```python
from pyfsr import FortiSOAR

client = FortiSOAR(base_url="https://fortisoar.example.com", auth="<api-key>")

created = client.workflow_collections.import_from_yaml(
    "alert_triage.yaml",
    replace=True,            # hard-delete + recreate a same-uuid collection
)
for col in created:
    print(col["name"], col["uuid"])
```

To inspect diagnostics before pushing anything, compile first (offline, no
network) and check the result:

```python
result = client.workflow_collections.compile_yaml("alert_triage.yaml")
if not result.ok:
    from pyfsr.authoring import format_diagnostic
    for diag in result.blocking:
        print(format_diagnostic(diag))
else:
    print("collections:", result.collection_names)
    print("playbooks:", result.playbook_names)
    client.workflow_collections.import_export(result.fsr_json, replace=True)
```

The `CompiledPlaybook` shape is doctested (compilation is offline, no network).
`ok` is `True` only when there are no blocking errors; `collection_names` and
`playbook_names` read off the produced envelope:

```{doctest}
>>> from pyfsr.authoring import compile_playbook_yaml
>>> yaml = '''
... name: demo-triage
... description: Doctested example playbook
... playbooks:
...   - name: Triage Alert
...     description: one step
...     steps:
...       - name: Start
...         type: start
...         next: Set Note
...       - name: Set Note
...         type: set_variable
...         manual_input:
...           - name: note
...             type: text
...             value: hello
... '''
>>> result = compile_playbook_yaml(yaml)
>>> result.ok, result.collection_names, result.playbook_names
(True, ['00 - FSR Studio'], ['Triage Alert'])
```

A blocking error keeps `ok` `False` and leaves `fsr_json` `None` -- `errors`
holds every diagnostic so you can surface *why* before anything is deployed:

```{doctest}
>>> bad = compile_playbook_yaml("name: x\nplaybooks:\n  - name: P\n    steps: []")
>>> bad.ok, bad.fsr_json
(False, None)
>>> [e["code"] for e in bad.errors]
['no_trigger']
```

{meth}`~pyfsr.api.workflow_collections.WorkflowCollectionsAPI.import_from_yaml`
options:

| Option | Effect |
|---|---|
| `replace=True` | Hard-delete any existing collection whose uuid matches, then recreate (the UI's "Replace existing playbook collection" flow). Without it a duplicate uuid raises `409 UniqueConstraintViolationException`. |
| `strict_warnings=True` | Treat compiler **warnings** as blocking, not just errors. |
| `db_path=...` | Override the reference catalog (defaults to the packaged one). |
| `refresh_catalog=True` | Re-warm the local reference catalog from this appliance before compiling, so connector/operation/team/picklist tokens resolve against what is currently installed (default `True`; set `False` to compile offline). |
| `lax_codes={"unknown_param"}` | Downgrade the given diagnostic codes from error to warning so they don't block emission -- for known false-positives. |

Compilation that produces blocking errors raises `ValueError` with the formatted
diagnostics; a missing compiler raises `PlaybooksExtraNotInstalled`.

### The compile result

{meth}`~pyfsr.api.workflow_collections.WorkflowCollectionsAPI.compile_yaml`
returns a {class}`~pyfsr.authoring.CompiledPlaybook`:

| Attribute | Meaning |
|---|---|
| `ok` | True only when there are no blocking errors and an envelope was produced. |
| `fsr_json` | The `{"type": "workflow_collections", "data": [...]}` envelope, ready for `import_export` (`None` on blocking errors). |
| `errors` | Every diagnostic (errors **and** warnings) as dicts. |
| `blocking` / `warnings` | The error-only and warning-only subsets. |
| `collection_names` / `playbook_names` | Convenience name lists from the envelope. |

## Deploying from the CLI

The `pyfsr playbook` command group offers the same flow without writing Python.
Unlike `pyfsr appliance` (which uses SSH), these talk to the FortiSOAR **API**
and read connection details from the `FSR_*` environment (see
{class}`~pyfsr.config.EnvConfig`), with optional flag overrides.

```bash
# Compile only -- emit the envelope JSON, diagnostics to stderr (no network)
pyfsr playbook compile alert_triage.yaml -o envelope.json

# Validate -- compile and report a diagnostics summary; nonzero exit on errors
pyfsr playbook validate alert_triage.yaml

# Deploy -- compile then import via the API client
pyfsr playbook deploy alert_triage.yaml --replace

# See what deploy would create without posting anything
pyfsr playbook deploy alert_triage.yaml --dry-run
```

Connection overrides (any omitted value falls back to `FSR_*` env):

```bash
pyfsr playbook deploy alert_triage.yaml --replace \
    --server fortisoar.example.com --username csadmin --password '...' \
    --port 13002 --no-verify-ssl
```

## The pre-submit gate: verify

`compile`/`validate` catch syntax and shape errors. *Verify* is the deep
pre-submit gate: it runs compile → a typed walk of the whole graph → per-step
schema checks (→ optionally live-probing safe connector ops for their real
output shapes) and returns one structured punch list, never raising. Run it
before every deploy or publish:

```{code-block} python
from fsr_playbooks import verify          # lazy re-export; the pyfsr[playbooks] extra

report = verify(yaml_text, live_probe=True)   # dict: findings, per-step shapes, evidence
blocking = [f for f in report["findings"] if f.get("severity") == "error"]
```

```{code-block} bash
fsrpb verify alert_triage.yaml --live-probe --verbose
```

Every check belongs to a named group, so a deliberate exception can disable a
family in Python instead of one code at a time --
`verify(yaml_text, disable_checks=["graph"])`. The groups: `jinja`, `shape`,
`type`, `record`, `op`, `connector`, `graph` (unknown/unreachable step
references), `vars`, `value`, `picklist` (drift between your YAML and the
box's picklist), `param_type`, `snippet`, `effect`, `structure`. The CLI
`fsrpb verify` always runs the full gate.

Every check, with its stage, severity, what it reads (offline, the reference
store, a box-warmed catalog, or a live call) and the source it comes from, is
listed in the fsrpb checks catalogue:
[docs/CHECKS.md](https://github.com/ftnt-dspille/fsr-playbook-framework/blob/main/docs/CHECKS.md).
It is generated from the source, and the framework's test suite fails when a
new check is not listed there.

The same gate backs the higher-level entry points: the
{doc}`agent-workflows` authoring workflows call it, and
`pyfsr playbook validate` is its compile-only prefix.

## What the compiler knows: the reference store

The compiler validates against a SQLite reference store it ships
(`fsr_reference.db`): every step type and its typed arguments, Jinja filters
and macros, the connector/operation corpus with parameter schemas, step
examples, and -- once refreshed against your box -- its modules, fields and
picklists.

The published wheel carries a **slim** catalog: step types, Jinja, and the
connector-operation corpus. Instance-specific knowledge (your modules, your
picklist values, your installed connectors) arrives when you refresh against a
box:

```{code-block} bash
fsrpb refresh            # rebuild the store from a live appliance's probes
fsrpb warm --full        # or warm just what a playbook needs / stale sections
fsrpb inventory summary  # what the store knows right now
```

A connector you are *developing* has never been installed anywhere, so no
probe can see it -- until you teach the store, the compiler refuses every step
that names it with `unknown_connector`. `fsrpb provision` warms exactly one
connector, from a local source directory or from one installed on a box, and
because the compiler reads the store directly, the upsert takes effect on the
very next compile:

```{code-block} bash
fsrpb provision ~/src/my-connector/                  # local source (or its info.json)
fsrpb provision --from-instance fortinet-fortisiem   # or what the box already has
```

`fsrpb picklist list|for-field|resolve` and `fsrpb jinja-filter` inspect the
store directly when you need the exact values the compiler will accept.

## Discovering step types

You don't have to memorize the friendly `type:` keywords or their keys. The
`pyfsr playbook` group is the authoring index -- `pyfsr playbook --help` lists
every affordance, and two offline commands enumerate the step catalog:

```bash
# List every friendly step type with its canonical FSR name + purpose
pyfsr playbook steps

# Keys, pitfalls, the typed-args schema, and a real compiling example for one type
pyfsr playbook step-help manual_input
pyfsr playbook step-help decision --schema
```

The same data is available from Python via `pyfsr.playbook_catalog.list_step_types`
and `pyfsr.playbook_catalog.step_help`.

## Worked examples -- the foundational library

`step-help` shows one *atom* (one step type). The **foundational playbook library**
shows whole *molecules*: complete, compiling, use-case-shaped playbooks you retrieve
by intent and adapt -- the layer an agent few-shots on when translating a goal to
SOAR operations. It lives at `examples/playbooks/library/`, grouped by SOC stage
(triggers / enrichment / decision / action / notify / control).

```bash
# List every library playbook with its stage, intent, step types, and compile status
pyfsr playbook examples

# Filter by intent or stage
pyfsr playbook examples --intent incident
pyfsr playbook examples --stage action

# Print one playbook's metadata + the full friendly YAML to adapt
pyfsr playbook show create-incident-from-alert

# Emit the retrieval manifest (intent + facets per playbook) for NL->playbook tooling
pyfsr playbook examples --manifest
```

Every library playbook compiles and carries a `goal` / `trigger` / `inputs` /
`outputs` / `connectors` / `adapts-to` front-matter block. `cold*` in the compile
column means it compiles but references connectors the offline slim catalog
doesn't carry -- run `pyfsr playbook deploy <file> --refresh-catalog` to resolve
them against a live instance.

```{note}
The library ships in the **source repo**, not the installed wheel. If you
`pip install pyfsr`, the `pyfsr playbook examples` / `show` commands return
empty. Clone the
[repo](https://github.com/ftnt-dspille/pyfsr) and run from the working copy
to browse the library, or browse it
[on GitHub](https://github.com/ftnt-dspille/pyfsr/tree/main/examples/playbooks/library).
```

The manifest and listing are available from Python via
`pyfsr.playbook_library.list_library`, `pyfsr.playbook_library.library_manifest`,
and `pyfsr.playbook_library.library_show` (repo-internal, not part of the
installed-package API).

## Testing interactive playbooks & inspecting runs

For a **fire-and-forget** trigger, use
{meth}`~pyfsr.api.playbooks.PlaybooksAPI.run_and_wait` -- it triggers the
playbook and polls until it finishes (or times out), returning a
{class}`~pyfsr.models.RunResult` with `.status`, `.succeeded`, `.steps`,
and `.failure`:

```python
result = client.playbooks.run_and_wait("My Playbook", timeout=60)
if result.succeeded:
    for step in result.steps:
        print(f"  {step.name:30} {step.status:10} {step.duration_ms}ms")
    for child in result.children:          # sub-playbook runs
        print(f"  child: {child.name} ({child.status})")
    for slow in result.slow_steps:         # steps over 30s
        print(f"  SLOW: {slow.name} ({slow.duration_ms}ms)")
else:
    print(f"failed at: {result.failure.failing_step}")
    print(f"  error: {result.failure.error_message}")
```

A playbook that pauses on a **Manual Input** / **Approval** step needs the raw
trigger plus a separate resume. Use
{meth}`~pyfsr.api.playbooks.PlaybooksAPI.trigger` to fire it, then
{meth}`~pyfsr.api.manual_input.ManualInputAPI.answer` finds the pending prompt,
resolves the numeric run id / submit option / user, and resumes -- in one call:

```python
client.playbooks.trigger("Loop Until Six Digits")
# by_title matches the prompt's *schema title* -- the step's `title:` -- and NOT
# the step name, which here is "AskNumber":
client.manual_input.answer(654321, by_title="Enter a six digit number")
```

`trigger()` returns a {class}`~pyfsr.models.TriggerResponse` -- use
`.task_id` for the single run uuid, or `.task_ids` (a list) when the trigger
starts multiple runs (e.g. a record-action route):

```python
resp = client.playbooks.trigger("My Playbook")
# resp.task_id  -> "a0afba58-..."  (scalar)
# resp.task_ids -> ["a0afba58-..."] (always a list)
```

To trigger and then act mid-flight (answer an approval gate, patch a record to
unblock an SLA), use
{meth}`~pyfsr.api.playbooks.PlaybooksAPI.wait_for_task` with an `on_poll`
callback:

```python
resp = client.playbooks.trigger("Approval Playbook")
tree = client.playbooks.wait_for_task(
    resp.task_id,
    on_poll=lambda p: client.manual_input.answer(option=0) if p.tree.status == "awaiting"
    else None,
)
```

Returning `False` from `on_poll` stops the wait early and returns the current
tree.

:::{note}
A pending prompt's `.title` is the manual_input step's `title:`, mirrored from
`input.schema.title` -- **not** the step name. The two coincide only when the step
declares no `title:`, in which case the schema title defaults to the step name.

Titles are also not unique: the same step paused in two runs yields two
identically-titled rows, and `answer()` refuses an ambiguous match rather than
resuming an arbitrary run. When you hold the trigger's `task_id`, prefer the
run-scoped {meth}`~pyfsr.api.manual_input.ManualInputAPI.pending_for_run`, whose
rows carry the full prompt and the numeric run id.
:::

To inspect what ran, {meth}`~pyfsr.api.playbooks.PlaybooksAPI.run_tree` resolves a
`task_id` to the run **plus its child runs** (no finding the parent by name), and
{meth}`~pyfsr.api.playbooks.PlaybooksAPI.step_status` reads a step's outcome:

```python
resp = client.playbooks.trigger("Loop Until Six Digits")
tree = client.playbooks.run_tree(resp["task_id"])   # parent + child runs, with pks
client.playbooks.step_status(tree.pk, "StampResult")  # -> "finished"
```

```{note}
FortiSOAR only records runtime `set_variable` / jinja values in the retrievable
run record when **global workflow debug logging is enabled**; with it off (the
default) `run_env(...).env` is empty for them. Either enable debug logging on the
appliance to inspect env, or assert on a step's **status** (via `step_status`),
which is always recorded.
```

### The run debugger: history, failure analysis, retry

`run_tree` answers "what did this run do?". The debugger surface answers "what
happened across all runs, and why did this one fail?":

```python
# history and search -- both return typed RunSummary rows, newest first:
client.playbooks.execution_history(playbook="Enrich IOC", limit=20)
client.playbooks.execution_history(playbook="Enrich IOC", top_level_only=True)
client.playbooks.search_executions("phishing", status="failed", limit=10)
client.playbooks.search_executions(tags_include=["enrichment", "tier1"],
                                   tags_exclude=["noisy"])

# wait for the most recent run of a playbook to finish, without holding a
# trigger task id (useful after an external system fired the playbook):
summary = client.playbooks.wait_for_run("Enrich IOC", timeout=120)

# why did the latest run fail?
failure = client.playbooks.why_failed("Enrich IOC")
if failure:
    print(failure.failing_step, failure.error_message)

# diff the playbook *definition* against what a run actually executed --
# catches the "the run used the old definition" class of confusion:
report = client.playbooks.diagnose_run("Enrich IOC")
print(report.verdict, "--", report.summary)
print(report.executed_not_defined)   # run drift: steps executed but not in the definition
print(report.not_reached)            # defined steps the engine never reached

# per-step timeline with durations and slow flags (default threshold 30s):
for step in client.playbooks.step_timeline(summary.pk):
    print(f"  {step.name:30} {step.status:10} {step.duration_ms}ms")

# remediation, as the UI's buttons do:
client.playbooks.retry(summary.pk)                # resume from the failed step
client.playbooks.terminate(summary.pk)            # stop a running/awaiting run
```

`search_executions` also accepts `tags_include`/`tags_exclude` (comma-separated
strings or lists), `playbook`/`playbook_uuid` scoping, and
`include_historical=False` to limit to live runs.

Record-context **action routes** (a playbook whose trigger is a record action)
are fired with `trigger_action`, which takes the route uuid plus the record it
runs against:

```python
client.playbooks.trigger_action(
    "<route-uuid>", module="alerts", record_uuid=alert.uuid,
)
```

Pending prompts can also be found from the record side --
{meth}`~pyfsr.api.manual_input.ManualInputAPI.pending_for_record` lists the
manual inputs linked to one record (approval or not), and
{meth}`~pyfsr.api.manual_input.ManualInputAPI.resume` submits a prompt by its
ids directly when you already resolved them (the low-level twin of
`answer()`), while
{meth}`~pyfsr.api.manual_input.ManualInputAPI.retrieve` opens one pending
input's full payload.

A complete worked example lives in `examples/playbook_do_until_loop.py`.

## Playbook version control (saved snapshots)

FortiSOAR keeps a **snapshot history** for each playbook -- the editor's
"Versions" tab -- backed by the `workflow_versions` module. (This is *not* a
revision/diff resource; the word "revision" appears nowhere on the wire.) Each
snapshot freezes the playbook definition at a point in time into a stringified
`json` field, capped at 20 per playbook. pyfsr exposes it as
{meth}`~pyfsr.api.playbooks.PlaybooksAPI.list_versions` /
`get_version` / `create_version` / `restore_version` / `delete_version` /
`diff_versions`:

```{doctest}
>>> client = demo_client()
>>> vers = client.playbooks.list_versions("Block IP (test fixture)")
>>> [v.note for v in vers]                        # doctest: +ELLIPSIS
['v2', 'v1']
>>> v1, v2 = vers[1], vers[0]
>>> v1.note, v1.autosave
('v1', False)
```

`create_version` captures the playbook as it is now (the server doesn't echo the
large `json` blob back on the POST -- re-`get_version` to read it):

```python
client.playbooks.create_version("Block IP", note="before-change")
```

`diff_versions` is **client-side** (FortiSOAR has no diff endpoint) -- it compares
two snapshots' step graphs by `uuid`, surfacing added/removed/changed steps:

```{doctest}
>>> d = client.playbooks.diff_versions(v1, v2)
>>> d.is_clean, [(c.step[:8], c.field) for c in d.changed]   # doctest: +ELLIPSIS
(False, [('bbbb2222', 'arguments')])
```

`restore_version` overwrites the live playbook with a snapshot's content (the
editor's flow: fetch the snapshot, parse its `json`, PUT it back) -- call
`create_version` first if you want a rollback point. It's destructive, so the
CLI gates it behind `--yes`:

```python
client.playbooks.restore_version("Block IP", "<version-uuid>")
```

The CLI mirrors all six verbs under `pyfsr playbook versions` (`list` / `get` /
`create` / `restore` / `delete` / `diff`):

```sh
pyfsr playbook versions list "Block IP"
pyfsr playbook versions diff <v1-uuid> <v2-uuid>
pyfsr playbook versions restore "Block IP" <version-uuid> --yes
```

## Code-snippet sandbox: writing Python that runs

The `code_snippet` step runs a Python snippet through the `code-snippet`
connector. The source goes at the step top level as `code:` (a friendly shorthand
the compiler maps to the canonical `params.python_function`). Two sandbox
constraints shape every snippet you write -- both confirmed against a live box --
so they're worth knowing up front:

1. **The connector execs the snippet at module level.** A top-level `return` is a
   `SyntaxError`. Put logic inside `def` functions and call them, or run
   statements inline -- but never `return` from the top level of the snippet.
2. **`open` (and the other filesystem builtins) are restricted.** A snippet
   cannot read or write files. To produce a document a later step emails, embed
   the content inline in that step's `body:` rather than writing a file the
   snippet can't open.

### Surfacing output: `print(json.dumps(...))` → `code_output`

There's no `return` to receive a result. Instead, `print` a JSON document: the
connector captures stdout and auto-deserializes the JSON into a structured
`code_output` dict. Downstream steps read it at
`vars.steps.<name>.data.code_output.*` -- note `data.code_output`, not
`output.data`, and it's already a dict, so **no `| from_json` filter** is needed.

```yaml
- name: Reconcile
  type: code_snippet
  code: |
    import json
    take = int("{{ vars.take }}" or 0)
    crew = int("{{ vars.crew_count }}" or 1)
    if crew < 1:
        crew = 1
    print(json.dumps({
        "cut_per_member": take // crew,
        "risk": "high" if take > 1000000 else "low",
    }))
  next: Decide

- name: Decide
  type: decision
  conditions:
    - condition: "{{ vars.steps.Reconcile.data.code_output.risk == 'high' }}"
      next: Alert
    - default: true
      next: Log
```

### Reading upstream step output

A connector step's result lives at `vars.steps.<name>.data` -- that IS the
step-result dict (`{data, status, ...}`); there is no separate `.output` level.
For a `code_snippet`, `.data.code_output` is the deserialized dict; for a
`connector` step, `.data` holds the operation's response (e.g.
`vars.steps.FetchServiceNow.data.result`). You can render these inline in the
snippet as Python literals, which is how a code_snippet consumes upstream
connector data without an API call:

```yaml
- name: Diff
  type: code_snippet
  code: |
    import json
    a = {{ vars.steps.FetchFortiCloud.data.assets }}
    b = {{ vars.steps.FetchServiceNow.data.result }}
    # ...diff a vs b by join key...
    print(json.dumps({"findings": findings, "matched": matched}))
```

```{note}
A step's display name with spaces is referenced in Jinja with the spaces
replaced by underscores: a step named `Apply Quarantine on FGT` is
`vars.steps.Apply_Quarantine_on_FGT.status`. Use a single-word step name (as
above) to avoid the rewrite entirely.
```

### Imports and the connector config

By default the sandbox restricts imports. To `import` from a package, the
`code-snippet` connector's configuration must allow it -- set `allow_imports` on
the config (true, or a restrictive list):

```python
client.connectors.upsert_configuration(
    "code-snippet",
    {"allow_imports": True},
    name="default", default=True, validate=False,
)
```

{meth}`~pyfsr.api.connectors.ConnectorsAPI.default_config` shows the config
schema for any connector (for `code-snippet` it surfaces `allow_imports` /
`restrict_imports`). The whole step is also gated by the appliance's *Custom Code
Execution* system setting
({meth}`~pyfsr.api.system_settings.SystemSettingsAPI.set_custom_code_execution`)
-- with it off, a `code_snippet` step won't run at all.

```{tip}
If a snippet genuinely needs a top-level `return`, unrestricted file access, or
imports the sandbox forbids, **escape the sandbox**: run the Python through a
custom unrestricted-python connector (a `connector` step pointing at, e.g., a
`code-runner` connector) instead of the stock `code_snippet` step. The trade-off
is a connector you must install and configure separately.
```

## Global (dynamic) variables & server-side Jinja

Playbook steps reference global ("dynamic") variables as `{{ variables.<name> }}`.
`client.wf_tools` manages them, and renders Jinja through the workflow engine's
**own** renderer — so what you test is what a run would produce:

```python
client.wf_tools.dynamic_variables()                    # every global variable
client.wf_tools.set_dynamic_variable("soc_tier", "1")  # upsert by name
client.wf_tools.delete_dynamic_variable("soc_tier", missing_ok=True)

# the engine's jinja-editor endpoint -- scalar/list/dict results, unwrapped:
client.wf_tools.render("{{ vars.name | upper }}", {"vars": {"name": "soc"}})
client.wf_tools.render("{{ [1, 2, 3] | sum }}")        # any template a step could use
```

`render()` pairs naturally with
{meth}`~pyfsr.api.playbooks.PlaybooksAPI.run_env`: pull the env from a real run,
edit the template, and re-render it server-side to see the fixed output without
re-running the playbook.

## Importing an existing export

If you already have a `*.json` export from the UI's **Export** button (no
compiler needed), import it directly:

```python
client.workflow_collections.import_from_file("exported_playbooks.json", replace=True)
```
