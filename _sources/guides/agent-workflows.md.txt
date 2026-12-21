# Agent workflows

:::{note}
The toolkit has its own documentation site: [fsr-agentic-toolkit docs](https://ftnt-dspille.github.io/fsr-agentic-toolkit/), with setup for each agent,
the [full tool reference](https://ftnt-dspille.github.io/fsr-agentic-toolkit/reference/tools/) and the [skills](https://ftnt-dspille.github.io/fsr-agentic-toolkit/reference/skills/).
:::

The **agent layer** lives in the separate
[`fsr-agentic-toolkit`](https://pypi.org/project/fsr-agentic-toolkit/) package
(`pip install fsr-agentic-toolkit`; pyfsr is the SDK underneath it,
{doc}`playbook-authoring`'s compiler is the domain layer). It ships one tool
registry and one safety gate, served three ways -- MCP server, CLI, and plain
Python -- so the same FortiSOAR agent skills reach Claude, OpenAI, the bundled
MCP server, or your own loop.

Its headline feature is **evidence-backed workflows**: ten coarse-grained
operations that wrap the low-level tools the way a careful operator would --
discover first, verify after writing, never sleep or poll by hand, and return
findings with citable evidence instead of raw JSON.

```{seealso}
{doc}`ai-agents` wires the registry to providers (Claude tool-use, OpenAI
function calling, MCP clients) and tours the low-level tool surface. This
guide is about the workflows and the gate that sit above them.
```

## Route your goal to a workflow first

Workflows are listed first in the tool catalog and are the recommended path.
Reach for a low-level tool only when no workflow fits:

| Your goal | Start with | Tier |
| --- | --- | --- |
| Understand a box, a goal's modules / access / connectors | `survey_box` (alias `orient`) | 1 |
| Create a usable custom module | `provision_module` | 3 |
| A playbook run misbehaved | `debug_playbook_run` → `repair_playbook` | 1 |
| Author a playbook | `build_playbook` → `publish_playbook` → `verify_write` | 1 |
| Run a playbook from its YAML | `run_playbook_yaml` -- one call | 2 |
| Build or fix a connector | `build_connector` | 1 |
| Configure a connector (credentials!) | `setup_connector` | 2 |
| Confirm a write actually landed | `verify_write` (alias `verify_effect`) | 1 |
| Gather an alert's evidence | `investigate_alert` | 1 |

```{warning}
**Do not hand-roll a workflow from primitives.** Creating a module is
`provision_module` -- not `create_module` + `publish_module_changes` + a role
grant + a probe write. The workflow waits out the post-publish settle window,
grants the role, and reads the box back to prove the module is usable. A module
left staged-but-unpublished, or published without a role grant, is not usable:
that is the trap the workflow exists to remove.
```

## How a workflow answers

Every workflow returns a `WorkflowResult`: a `status` (`ok` / `partial` /
`failed`), `findings` (each a claim with a confidence and the evidence ids that
back it), an `evidence` map (each entry a `kind` + a `ref` you can open -- an
IRI, a run pk, a step name), `unknowns` (what it could *not* verify), and
`next` -- concrete next calls, e.g. `repair_playbook(follow_up=<result id>)`.
Results hand off to each other by result id, so a debug → repair → run →
verify chain stays traceable:

```{code-block} python
from fsr_agentic_toolkit.verbs.tools import dispatch

dbg = dispatch(client, "debug_playbook_run", {"playbook_or_id": 4471})
print(dbg["findings"][0]["claim"])            # e.g. the failing step + why
fix = dispatch(client, "repair_playbook",
               {"follow_up": dbg["id"], "yaml_text": yaml_text})
```

Working rules the workflows bake in (and that the MCP server advertises as its
`instructions`):

- **Trust the workflow's waiting.** Right after a schema publish the box
  rejects record writes for a few seconds; workflows wait that out. Never add
  your own `sleep`/poll around a publish.
- **Cite evidence.** Separate what was verified from what was assumed, and
  name the evidence for a claim.
- **Confirm high-impact calls.** Tier-3 tools need `confirm: true`; tell the
  user exactly what will change before you set it.

## The workflows in detail

### `survey_box` — orient before you act

One call answers "what does this box have for my goal": the real field names
and picklist values of each module you name, whether the caller can read them
(and if not, *which* break -- unpublished module, missing role, team membership
-- with the fix), and the configured connectors matching the goal. Results are
cached for two minutes; pass `fresh=true` after you changed the box.

### `debug_playbook_run` → `repair_playbook` — the failure loop

`debug_playbook_run` takes a playbook name (its latest failed run) or a run pk
and explains why the run did what it did: the failing step and its error, plus
every step argument that does not render against the run's own variables (the
first such argument is the likely root cause). `repair_playbook` then applies
the mechanical fixes from that diagnosis and re-validates; publishing the fix
stays a separate, deliberate call.

### `run_playbook_yaml` — compile, publish, trigger, wait, read back

The whole deploy-and-run cycle in one gated call. A failed compile deploys
nothing; a failed run comes back with its diagnosis attached. For a playbook
with a manual-input or approval gate, pass `answers={<prompt title>: <value>}`;
`cleanup=true` deletes only the collection and playbooks this call created
(never ones that already existed), which makes throwaway probes net-zero.

### `setup_connector` — credentials never pass through the model

Plain values (server URL, port, `verify_ssl`) go in `fields`; every secret
field gets a *reference* in `secrets` -- `{"env": "FSR_SECRET_VIRUSTOTAL__API_KEY"}`
or `{"file": "<connector>/<name>"}` -- and the operator sets that variable
where the server runs. A literal secret value is refused; only variables named
`FSR_SECRET_<CONNECTOR>__*` resolve, and only for that connector. The result
says where each secret came from and never contains it. `check_only=true`
validates without writing; `install=true` needs the explicit
`confirm_install=true` (installing runs third-party code on the box).

### `provision_module` — a usable module in one call

Create, publish (waiting out anything already in flight), grant roles, then
prove the caller can actually read and create there. `check_only=true` writes
nothing and names the break and its fix. Tier 3: it changes schema, so it
always asks for `confirm: true`.

### The rest

`build_playbook` orients on the modules a YAML touches and checks it before
anything is published; `build_connector` scaffolds and statically validates a
connector directory against the domain gates (deploy stays a separate pyfsr
call, and it needs no box until then); `verify_write` reads the box back after
any write and names the field when reality disagrees; `investigate_alert`
gathers an alert's evidence -- record, indicators, configured enrichment
lookups -- without judging (that is `run_fortiai_investigation`'s job).

## The safety gate

Every call through `dispatch()` -- MCP, CLI, or Python -- passes one gate:

- **Tiers.** 1 = read, 2 = write, 3 = destructive or privileged. Tier-3 tools
  (`provision_module`, `delete_record`, `publish_module_changes`,
  `install_connector`, `create_user`, widget deploys, ...) refuse without
  `confirm: true`.
- **Errors as data.** A failure never raises; it comes back as a structured
  `{"error": {...}}` with a next-action hint, so an agent loop can read it and
  self-correct.
- **Environment knobs** (set in the MCP server's `env`):

```{code-block} bash
FSR_MCP_READONLY=1            # hide and refuse every mutating tool
FSR_MCP_TOOL_TIMEOUT=120      # wall-clock ceiling per call (0 disables)
FSR_MCP_ALLOW_TOOLS=survey_*,query_*   # or FSR_MCP_DENY_TOOLS=...
FSR_MCP_OUTPUT_CAP=4000       # per-call output cap (chars), paged via offset
```

A timed-out call returns a `ToolTimeout` error and *may still finish on the
appliance* -- read state back before retrying a mutating tool.

- **Approval is the client's job.** The server does not prompt: every tool is
  advertised with `readOnlyHint` / `destructiveHint` and the client asks the
  user from those. (`fsr-agentic-toolkit permissions` prints matching Claude
  Code allow/ask rules generated from the registry.)

## Serving the registry three ways

```{code-block} bash
# MCP stdio server -- the whole registry, with the operating guide as instructions
fsr-agentic-toolkit mcp

# ...or over HTTP with a bearer token and optional TLS
fsr-agentic-toolkit mcp --http --token-file ~/.config/fsr-agentic-toolkit/mcp-token

# CLI: one subcommand per workflow, plus generic dispatch
fsr-agentic-toolkit survey-box --goal "triage phishing alerts"
fsr-agentic-toolkit call get_record '{"module": "alerts", "ref": "<uuid>"}'

# First-run setup: verify creds, print client config snippets, install skills
fsr-agentic-toolkit init
```

`init` verifies credentials (the password never goes on the command line),
prints MCP config snippets for Claude Code, OpenCode, Copilot, and Codex, and
`skills --install` drops the nine bundled SKILL.md files (playbook authoring,
debug-and-repair, connector secrets, box onboarding, ...) into `.claude/skills`
or an `AGENTS.md` block. Multi-instance setups read
`~/.pyfsr/instances.toml`: every tool gains an `instance` argument and a
`list_instances` meta-tool. From Python, `tool_schemas()` /
`to_anthropic_tools()` / `to_openai_tools()` feed any home-grown loop -- see
{doc}`ai-agents` for the provider wiring.

Also on the registry: `find_widgets` / `deploy_widget` / `verify_widget` for
Content-Hub widgets, and `plan_use_case` -- a deterministic (no-LLM) use-case
classifier that maps a goal to starter playbook archetypes.
