# MCP

FortiSOAR 8.0+ speaks MCP (Model Context Protocol) in **two directions**, and
pyfsr covers both:

| Direction | What it means | pyfsr surface |
|---|---|---|
| **SOAR as an MCP server** | The appliance's native `mcp-server` gateway exposes SOAR's own functions (records, playbooks, SOC operations, connectors) as MCP tools. Any MCP client -- Claude Code, Cursor, FortiAgent, your own agent -- connects to it. | `client.mcp` (`NativeMCPApi`) + the `pyfsr mcp` CLI |
| **SOAR as an MCP client** | FortiSOAR's FortiAI agents call *external* MCP servers that an admin registers on the appliance (a FortiManager wrapper, FortiSIEM's MCP, ...). | `client.ai.*_mcp_*` methods (register, validate, allowlist per agent) |
| **The SDK as an MCP server** | Expose pyfsr's tool registry over stdio to an external agent. | Moved to [`fsr-agentic-toolkit`](https://pypi.org/project/fsr-agentic-toolkit/); `pyfsr-mcp` hands off to it |

```{seealso}
End-to-end example:
[`fortisiem_mcp_setup_and_test.py`](https://github.com/ftnt-dspille/pyfsr/blob/main/examples/fortisiem_mcp_setup_and_test.py)
registers an external MCP server on the appliance and exercises it. For the
agentic pipeline itself (trigger an investigation, poll, read the trace), see
[AI & Agents](ai-agents.md).
```

One boundary to keep straight: the FortiAI agents themselves are **not** MCP
endpoints. They *consume* MCP internally (through the registered servers and
their per-agent tool allowlists); externally they are driven over the
`/api/ai/*` REST surface (Bearer JWT or CS HMAC only -- API keys are rejected
there). See [AI & Agents](ai-agents.md).

## SOAR as an MCP server: `client.mcp`

FortiSOAR's native gateway answers at `https://<soar>/mcp/<family>/` -- one
MCP server per family, **no combined endpoint**:

| `server` argument | Family | Typical tools |
|---|---|---|
| `"soc"` | `/mcp/soc/` | `get_alert`, `get_indicators`, `enrich_indicator`, `block_indicator`, `escalate_to_case`, `hunt_ioc_siem`, ... |
| `"modules"` | `/mcp/modules/` | `query_records`, `get_module_schema`, `create_record`, `update_record`, `get_picklists`, ... |
| `"playbooks"` | `/mcp/playbooks/` | `get_available_playbooks`, `execute_playbook`, `get_playbook_execution_result` |
| `"utility"` | `/mcp/utility/` | `get_current_datetime`, `global_search`, `get_installed_connectors`, ... |
| `"connector:<name>"` | `/mcp/connector/<name>/` | One auto-generated server per published connector (8.0.1+) |

Tool **names differ between appliance builds** -- always enumerate with
`list_tools` rather than hard-coding a list.

Requirements:

```bash
pip install 'pyfsr[mcp]'
```

Auth is the client's own FortiSOAR credential: the gateway validates the
`Authorization` header and every tool call runs with that identity's real
RBAC -- no service account, no separate credential. `client.mcp` reuses the
client's auth object, including its 401/403 refresh-and-retry, so a long-lived
script survives a stale session the same way its REST calls already do.

```python
client = FortiSOAR("soar.example.com", token=api_key)

# Discover what the appliance exposes
for tool in client.mcp.list_tools("soc"):
    print(tool.name, "-", tool.description)

# Call a tool. Each MCP content block is JSON-encoded text; call_tool
# concatenates the blocks and JSON-decodes the result for you.
alert = client.mcp.call_tool("soc", "get_alert", {"uuid": ["<alert-uuid>"]})

# Typed envelope: {"status", "result", "error"} -> .ok / .result / .error
res = client.mcp.call_tool_result("soc", "get_alert", {"uuid": ["<alert-uuid>"]})
if not res.ok:
    print(res.error)
```

`call_tool` returns the raw decoded payload -- the appliance's own
`{"status", "result", "error"}` envelope, so rows live at
`result["data"]["hydra:member"]` (query_records) or
`result["hydra:member"]` (get_alert). `call_tool_result` always
returns an `MCPToolResult` (with dict-style access, `res["result"]`), even
when an in-band failure comes back as a bare string: a failed tool call does
not necessarily raise -- check `res.ok`.

### Reusing a session for a batch of calls

Each top-level call performs the MCP handshake (initialize, session id,
initialized notification). For a burst of calls, open one session:

```python
with client.mcp.session("modules") as mcp:
    for tool in mcp.list_tools():
        print(tool.name)
    row = mcp.call_tool("query_records", {"params": {...}})
```

### Per-connector servers

Installed connectors can be published as their own MCP servers (see
[Hosting a connector as an MCP server](#hosting-a-connector-as-an-mcp-server)).
Address them with the `connector:` prefix -- the connector's **install name**,
not its display label:

```python
for tool in client.mcp.list_tools("connector:fortisiem"):
    print(tool.name)
```

A connector that is not exposed as an MCP server answers the handshake with
`404 "Connector not found"`, which surfaces here as `McpError("Session
terminated")` -- the stream closes before the handshake completes. The four
fixed families are always present.

### Any other MCP server

`list_tools_at` / `call_tool_at` talk to **any** Streamable-HTTP MCP server
with explicit headers -- useful for testing a third-party server before
registering it on the appliance:

```python
tools = client.mcp.list_tools_at(
    "https://mcp.example.com/mcp/",
    headers={"Authorization": "Bearer <token>"},
)
```

## CLI: `pyfsr mcp`

The CLI wraps the same API for quick checks. With no flags it reads the
`FSR_*` env (`FSR_BASE_URL`, `FSR_API_KEY` or `FSR_USERNAME`/`FSR_PASSWORD`,
`FSR_VERIFY_SSL`); each flag overrides its env variable:

```bash
pyfsr mcp list-tools --mcp-server soc
pyfsr mcp call --mcp-server soc get_alert --args '{"uuid": ["<alert-uuid>"]}'
pyfsr mcp list-registered "Bridge: FortiSIEM"
pyfsr mcp call-registered "Bridge: FortiSIEM" get_incident --args '{"<arg>": "<value>"}'

# one-off against an appliance without env setup
pyfsr mcp list-tools --server https://<soar> --token <api-key> \
    --no-verify-ssl --mcp-server utility
```

## Managing registered MCP servers: `client.ai`

This is the *other* direction: MCP servers that FortiSOAR's own agents are
allowed to call. Registration is validate-then-persist, and the pyfsr methods
handle the wire quirks (e.g. `register_mcp_server` JSON-encodes the
`authentication` dict automatically -- sending it as a nested object poisons
the row and breaks `/api/ai/mcp/status` for *all* servers).

```python
# What is registered, and is it healthy?
for s in client.ai.list_mcp_servers():
    print(s.id, s.name)
for s in client.ai.mcp_status():
    if not s.valid:
        print(s.name, "-", s.error)

# Probe a new config before persisting: opens the connection and runs
# tools/list, returning the discovered tools.
config = {
    "name": "FortiManager",
    "description": "Device queries as MCP tools",
    "type": "external",
    "transport": "http",
    "url": "https://fmg-mcp.example.com/mcp/",
    "active": True,
    "timeout": 30,
    "authentication": {"type": "bearer", "value": "<long-lived-token>"},
}
check = client.ai.validate_mcp_server(config)
print(check.valid, check.tools)

# Persist (validate=True first), then re-read
saved = client.ai.register_mcp_server(config)
print(saved.uuid)

# Later: update, or remove
client.ai.update_mcp_server(saved.uuid, {**config, "active": False})
client.ai.delete_mcp_server(saved.uuid)
```

`save_mcp_server` / `upsert_mcp_server` wrap validate+register with
create-or-update semantics (`upsert` matches on name).

### Granting an agent access to a server

Each FortiAI agent carries a per-server tool allowlist (`memory.yaml`).
Through the API:

```python
print(client.ai.list_agent_mcp_servers("alert-investigation", "1.0.0"))
client.ai.allow_mcp_server_for_agent("alert-investigation", "1.0.0", saved.uuid)
client.ai.disallow_mcp_server_for_agent("alert-investigation", "1.0.0", saved.uuid)
```

## Hosting a connector as an MCP server

An installed connector's operations can be published as MCP tools -- that is
how a connector's API surface becomes callable by external MCP clients at
`/mcp/connector/<name>/`:

```python
hosted = client.ai.host_connector_as_mcp_server(
    "microsoft-sharepoint",
    operations=["list_recent_sites", "get_lists"],  # subset; omit for all enabled ops
)
print(hosted.uuid)

# What the server currently exposes
print(client.ai.export_mcp_server_tools([{"uuid": hosted.uuid, "name": hosted.name}]))

# Replace the exposed tool set later (the full desired list)
client.ai.update_connector_mcp_server_tools(
    hosted.uuid, connector_name="microsoft-sharepoint", operations=["list_recent_sites"],
)

# Unhost: delete_mcp_tools takes the SERVER's config uuid and removes its
# tools + in-memory server; delete_mcp_server then drops the config row.
client.ai.delete_mcp_tools([hosted.uuid])
client.ai.delete_mcp_server(hosted.uuid)
```

A worked example from 8.0.1: a configured `microsoft-sharepoint` was
converted with two read operations, then a client authenticating with only
an API key listed the tools and executed one -- the operation ran against
the connector configuration captured at registration, as the calling key's
identity (RBAC passthrough), and returned site data.

- **Any installed, non-restricted connector converts.** The only gate is
  the gateway's `connectors_registry.restricted` list.
  `mcp_connector_candidates()` gates nothing: its `available` field lists
  connector servers *already hosted* (in memory), not candidates.
- **External clients reach it with an API key only:**

  ```python
  external = FortiSOAR("https://<soar>", token=api_key, verify_ssl=False)
  tools = external.mcp.list_tools("connector:microsoft-sharepoint")
  sites = external.mcp.call_tool(
      "connector:microsoft-sharepoint", "list_recent_sites",
      {"params": {"created_after": "2026-11-01T00:00:00Z"}},
  )
  ```
- Each tool's `inputSchema` wraps the operation parameters in a single
  required `params` object, generated from the connector operation's
  parameter list.

## Gotchas

- **`params` must be an object, not a JSON string.** The generated tool
  schemas wrap arguments in a `params` object; models often stringify it and
  the server rejects it.
- **Tool names are not stable across appliance versions** -- enumerate with
  `list_tools`.
- **API keys work on `/mcp/*` but not on `/ai/*`.** The agentic REST surface
  accepts a Bearer JWT or CS HMAC only. Related: the built-in MCP servers
  authenticate with the caller's JWT, so `mcp_status()` from an API-key
  client reports their status as 401 -- check them with a user login.
- **A `0`-record result may be RBAC.** The gateway forwards the caller's
  identity; a key whose team cannot see a module returns empty results, not
  an error.
- **Big answers die at a 1 MB SSE cap.** The gateway streams each response
  as server-sent events and abandons a stream over ~1 MB
  (`MCPError: SSE stream failed: Server-sent event exceeded the 1048576
  byte limit`). An unfiltered `query_records` with no `select` easily
  exceeds it -- always pass `select` and a `limit`.
- **Tool failures often arrive in-band, not as exceptions.** A failed call
  can return a plain string ("An unexpected error occurred: 4 validation
  errors ...") -- prefer `call_tool_result` and check `.ok` over assuming
  `call_tool` raises.
- **`pyfsr-mcp` (stdio) moved.** Point MCP configs at
  `fsr-agentic-toolkit mcp`; the pyfsr entry point hands off when the toolkit
  is installed.

```{seealso}
Every code block in this guide is runnable as one proof-of-life script:
[`mcp_guide_walkthrough.py`](https://github.com/ftnt-dspille/pyfsr/blob/main/examples/mcp_guide_walkthrough.py)
(exercises all of the above against a real appliance and nets to zero
changes). For a leisurely tour of just the gateway:
[`native_mcp_gateway.py`](https://github.com/ftnt-dspille/pyfsr/blob/main/examples/native_mcp_gateway.py).
[AI & Agents](ai-agents.md) -- the tool registry and the FortiAI
investigation pipeline (trigger, wait, traces).
```
