# Multitenancy

FortiSOAR's multitenancy comes in two forms. A **shared tenant** segregates
records on the same node: its owner teams see only their tenant's records. A
**dedicated tenant** is a whole remote FortiSOAR node that this **master**
manages over an agent connection. `client.multitenancy` scripts both, plus
the playbook push that keeps tenants in sync.

```{seealso}
Runnable example:
[`examples/multitenancy_walkthrough.py`](https://github.com/ftnt-dspille/pyfsr/blob/main/examples/multitenancy_walkthrough.py)
-- net-zero by default (one transient shared tenant); pass `--tenant-alias`
to run the dedicated-tenant dance against a free node.
Runnable end-to-end:
[`examples/multitenancy_remote_playbook.py`](https://github.com/ftnt-dspille/pyfsr/blob/main/examples/multitenancy_remote_playbook.py)
runs a playbook on a dedicated tenant from the master and proves the round
trip. The teams and roles that own tenants are covered in
{doc}`administration`.
```

## Shared tenants

A shared tenant lives on the same node as the data it segregates -- no
separate node, no agent, no router. `add_shared_tenant()` sends what the UI's
*Multi Tenancy > Tenants > Add > Shared* sends: the name and the owner teams
(full team objects, names resolved for you):

```{doctest}
>>> client = demo_client()
>>> tenant = client.multitenancy.add_shared_tenant("FortiGate")
>>> tenant.name, tenant.isDedicated
('FortiGate', False)
```

Records are then assigned to the tenant (the record's `tenant` field), and
the owner teams see only what their tenant owns. Create the owner team first
with `client.teams.get_or_create` ({doc}`administration`); `owners=` defaults
to `["SOC Team"]`. A tenant with the same name raises
{class}`~pyfsr.api.multitenancy.MultitenancyError` before anything is sent.

## Dedicated tenants: the two-sided dance

A dedicated tenant is set up in steps that alternate between the two boxes --
the same calls the product's UI makes, wrapped so they can be scripted:

```{code-block} python
# --- on the MASTER ---
tenant, agent = client.multitenancy.add_dedicated_tenant(
    "branch-7",
    tenant_id,          # the tenant node's own 32-hex tenantId -- read it THERE
    sme="SME Router",   # optional: defaults to client.routers.first()
)
client.multitenancy.wait_for_health("branch-7", "Remote Node Connected", timeout=600)
config = client.multitenancy.export_config("branch-7")   # address, ports, credentials
key = client.multitenancy.encryption_key("branch-7")     # the agent record's key

# --- on the TENANT node, with its own client ---
tenant_client.multitenancy.configure_master(config, key)
tenant_client.multitenancy.status("Master").configstatus   # -> "Connection Verified"
```

Things that bite if learned the hard way:

- **`tenant_id` comes from the tenant node** -- the 32-hex `tenantId` of the
  remote node's own `Self` tenant. The master cannot know it; read it on the
  tenant node and pass it in.
- **The dance is not idempotent in the UI**: if the tenant-side agent create
  fails after the router was created, a retry collides with the leftover
  router. `configure_master(..., replace_leftover=True)` deletes the leftover
  and configures again; without it you get a
  {class}`~pyfsr.api.multitenancy.MultitenancyError` with `leftover_router`
  set.
- **A failure on the master's agent call leaves the tenant behind** --
  `delete_tenant("branch-7")` removes it (and its agent record with it).
- **Secrets stay masked**: the {class}`~pyfsr.api.multitenancy.ExportedConfig`
  returned by `export_config()` masks the password, certificate and key
  fields in `repr`/`str` (it remains a plain dict underneath), and returned
  agent/tenant records have their secret fields removed. Nothing here logs
  secret values.

## Health and status

On the master, `status()` is keyed by the tenant's name and reads the
master-side agent record; the health walks *Configuration In Progress* →
*Awaiting Remote Node Connection* → *Remote Node Connected*:

```{doctest}
>>> client.multitenancy.status("branch-7").configurationHealth
'Remote Node Connected'
>>> client.multitenancy.tenant_id("branch-7")   # the agentId IS the tenantId
'7e83db46a87b2ab7e06432c034e423c8'
```

`wait_for_health()` polls until the named state is reached and raises
{class}`~pyfsr.api.multitenancy.MultitenancyError` after `timeout` seconds,
naming the state it was last in:

```{doctest}
>>> client.multitenancy.wait_for_health("branch-7", "Remote Node Connected", timeout=600)
'Remote Node Connected'
```

On the tenant box the same call keys by `"Master"` instead: the
`configstatus` there reaches *Connection Verified* once the link works.

## Teardown

The master drops a tenant with `delete_tenant()`; the tenant node drops its
side with `remove_master()`:

```{code-block} python
client.multitenancy.delete_tenant("branch-7")   # master: tenant + its agent record

# on the tenant node, after the master side is gone:
removed = tenant_client.multitenancy.remove_master()   # agents before routers
```

`remove_master()` finds the records by name through the query API (the
tenant node's list endpoint hides its own `Master` records), and returns
`[]` when the node has none.

## Playbooks on tenants

`push_playbooks()` is the call behind *Tenant Manager > Push Playbooks*: each
tenant gets a copy of the collection with the same collection and playbook
uuids. A playbook pushed with `remoteExecutableFlag` set also gets a
**playbook alias** mapped on each tenant -- `playbook_alias(name).uuid` is
what a *Trigger Tenant Playbook* step takes as its `playbook_alias_id`:

```{code-block} python
client.multitenancy.push_playbooks(["MT Health - Tenant"], ["branch-7"])
alias = client.multitenancy.playbook_alias("MT Health Marker")
print(alias.uuid, alias.tenants)   # alias id, and the tenant ids it is mapped on
```

The full round trip -- authoring the remote-executable marker playbook,
pushing it, and triggering it from the master -- is walked live in
[`examples/multitenancy_remote_playbook.py`](https://github.com/ftnt-dspille/pyfsr/blob/main/examples/multitenancy_remote_playbook.py).
