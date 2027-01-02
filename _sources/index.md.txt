---
hide-toc: false
---

# pyfsr

A modern, typed Python client for the **FortiSOAR** REST API -- record CRUD, a
fluent query DSL, Pydantic models, and a framework-agnostic tool registry for
driving FortiSOAR from an LLM agent.

```{code-block} bash
pip install pyfsr
```

```{code-block} python
from pyfsr import FortiSOAR

client = FortiSOAR("soar.example.com", "your-api-token")
alerts = client.alerts.list()
```

---

::::{grid} 1 2 2 2
:gutter: 3

:::{grid-item-card} Getting Started
:link: getting-started
:link-type: doc

Install pyfsr, connect to an appliance, and make your first calls.
:::

:::{grid-item-card} Authentication
:link: guides/authentication
:link-type: doc

API keys vs. username/password, SSL options, and environment config.
:::

:::{grid-item-card} Working with Records
:link: guides/records
:link-type: doc

Generic CRUD over any module, typed models, and picklist resolution.
:::

:::{grid-item-card} Querying
:link: guides/querying
:link-type: doc

Build FortiSOAR queries fluently with the `Query` DSL and paginate results.
:::

:::{grid-item-card} Audit trail
:link: guides/audit
:link-type: doc

Query the audit log, build record histories, and audit the context of a playbook run.
:::

:::{grid-item-card} Module Administration
:link: guides/module-admin
:link-type: doc

Create modules, add and alter fields, track pending changes, and publish.
:::

:::{grid-item-card} Field Schema Reference
:link: guides/module-field-schema
:link-type: doc

Every field type, its properties, and how relationship fields wire to other modules.
:::

:::{grid-item-card} Connectors
:link: guides/connectors
:link-type: doc

Discover, configure, execute, and install connectors; manage remote agents.
:::

:::{grid-item-card} Config Export & Import
:link: guides/export-import
:link-type: doc

Bundle schema, records, connectors, and more into a `.zip` and re-apply it safely.
:::

:::{grid-item-card} Finding Playbooks
:link: guides/playbook-discovery
:link-type: doc

Search by trigger, module, step type, or connector -- server-side where possible.
:::

:::{grid-item-card} Playbook Authoring
:link: guides/playbook-authoring
:link-type: doc

Author playbooks in YAML, compile them, and deploy through the API or CLI.
:::

:::{grid-item-card} AI & Agents
:link: guides/ai-agents
:link-type: doc

Expose FortiSOAR as tools to Claude, OpenAI, or the bundled MCP server.
:::

:::{grid-item-card} fsr-agentic-toolkit docs
:link: https://ftnt-dspille.github.io/fsr-agentic-toolkit/

The agent layer built on pyfsr: an MCP server for Claude Code, Codex, Copilot and others, its tools and skills,
and a hosted server for a team.
:::

:::{grid-item-card} Appliance CLI
:link: guides/appliance-cli
:link-type: doc

Administer the appliance over SSH: services, DB, queues, logs, HA, certs.
:::

:::{grid-item-card} Appliance tuning and sizing
:link: guides/appliance-tuning
:link-type: doc

Size a box for a workload, apply small or full profiles, benchmark load and concurrent users.
:::

:::{grid-item-card} Content Repository CLI
:link: guides/repo-cli
:link-type: doc

Discover and download connectors, widgets, and solution packs from Fortinet's
public content repo -- no appliance needed.
:::

:::{grid-item-card} API Reference
:link: reference
:link-type: doc

The complete, auto-generated reference for every module and class.
:::

::::

```{toctree}
:hidden:
:caption: Guides

getting-started
packages
guides/authentication
guides/records
guides/querying
guides/errors
guides/audit
guides/quiet-notifications
guides/automation
guides/administration
guides/module-admin
guides/module-field-schema
guides/connectors
guides/export-import
guides/playbook-discovery
guides/playbook-authoring
guides/playbook-yaml-reference
guides/multitenancy
guides/agent-workflows
guides/ai-agents
guides/mcp
guides/appliance-cli
guides/appliance-tuning
guides/repo-cli
guides/content-hub-mirror
```

```{toctree}
:hidden:
:caption: Reference

reference
reference-models
```

```{toctree}
:hidden:
:caption: Project

contributing
```
