# Three packages, one story

The FortiSOAR Python ecosystem ships as three packages with a strict division
of labor. Knowing which one owns what is the difference between reaching for
the right guide and hand-rolling something a workflow already does:

| Package (pip name) | Owns | Documented in |
| --- | --- | --- |
| **pyfsr** | The SDK: the `FortiSOAR` client, typed models, every REST surface (records, query, connectors, playbooks, modules, audit, multitenancy, AI, MCP, appliance), the `pyfsr` CLI, and the replay-backed test fixtures | This whole site -- the [API reference](reference.md) covers this package |
| **fsr-playbooks** (`pip install "pyfsr[playbooks]"`) | The authoring brain: the YAML → playbook compiler, the `verify` pre-submit gate, the reference store, the `fsrpb` CLI, and the playbook-authoring MCP server | {doc}`guides/playbook-authoring`, {doc}`guides/playbook-yaml-reference` |
| **fsr-agentic-toolkit** | The agent layer: one tool registry behind one safety gate, served as an MCP server, a CLI, and plain Python -- including the ten evidence-backed workflows | {doc}`guides/agent-workflows`, {doc}`guides/ai-agents` |

A rule of thumb for where your problem lives:

- **Talk to the box** -- read or write records, run connectors, manage
  schedules, inspect the appliance → `pyfsr`.
- **Author or trust a playbook** -- write YAML, compile, verify it against the
  box's real shapes before shipping → `fsr-playbooks`.
- **Put an LLM in the loop** -- give a model tools to operate FortiSOAR safely,
  with discovery, trimming, and confirm-gates handled for it →
  `fsr-agentic-toolkit`.

The dependency direction is one-way: `fsr-agentic-toolkit` builds on both
`pyfsr` and `fsr-playbooks`, while core `pyfsr` never imports either. The
compiler rides along as an *optional* extra -- {mod}`pyfsr.authoring` is the
bridge that turns its output into pyfsr's import envelope, and until
`pyfsr[playbooks]` is installed it fails with a pointing error rather than a
half-compiled playbook. That is also why this site's API reference is
pyfsr-only: the other two packages are documented as curated guides, not
auto-generated stubs.
