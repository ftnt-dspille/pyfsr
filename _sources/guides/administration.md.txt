# Administration: users, teams, and roles

Provisioning automation -- creating analysts, mapping them to teams and
roles, and switching accounts off -- without touching the UI. All three
surfaces accept **names** where the UI shows names and resolve them to the
IRIs/uuids the wire needs.

```{seealso}
The auth side of administration (API keys, API users, SAML SSO) is covered
in {doc}`authentication`.
```

## Users

`client.users` reads and writes the People records behind every login:

```{doctest}
>>> client = demo_client()
>>> users = client.users.list()
>>> users[0].firstname, users[0].lastname, users[0].email
('CS', 'Admin', 'admin@example.com')
>>> admin = client.users.get(users[0].uuid)
>>> admin.csActive
True
```

`find_by_email()` is the lookup for the unique, filterable key; it returns
`None` when nobody has that address:

```{doctest}
>>> hit = client.users.find_by_email("admin@example.com")
>>> hit.lastname
'Admin'
```

`create()` takes role and team **names** (or IRIs) and resolves them; it
returns the created `User`. `get_or_create()` looks up by email first and
returns `(user, created)` -- the idempotent form for provisioning scripts:

```{code-block} python
analyst, created = client.users.get_or_create(
    loginid="jsmith",
    password="...",
    firstname="Jordan",
    lastname="Smith",
    email="jsmith@example.com",
    roles=["SOC Analyst"],
    teams=["SOC Team"],
)
```

`activate()`/`deactivate()` do what the UI's toggle does: a deactivated user
cannot log in again and their existing tokens stop working within seconds.
Setting `csActive=False` through `update()` instead only changes how the UI
shows the person -- it does not kill sessions. Both methods take the login
ID or the People uuid:

```{code-block} python
client.users.deactivate("jsmith")     # new logins refused, tokens die
client.users.activate("jsmith")
```

### Name → uuid maps

Several write APIs need role/team uuids; the maps are one call away and
shared by `users`, `teams`, and `roles`:

```{doctest}
>>> m = client.users.role_map()
>>> m["Application Administrator"]
'c5ff8174-b3fa-41c5-b781-2b890b426a80'
>>> t = client.users.team_map()
>>> t["SOC Team"]
'6e569c09-3bd4-40f1-98b0-cc994464c3c5'
```

## Teams

`client.teams` manages the org hierarchy -- teams can have parent teams:

```{doctest}
>>> teams = client.teams.list()
>>> [(t.name, t.description) for t in teams]
[('SOC Team', 'Management team')]
>>> t = client.teams.get("SOC Team")
>>> t.uuid
'6e569c09-3bd4-40f1-98b0-cc994464c3c5'
```

`create()`/`get_or_create()` work like their users counterparts (names
resolved for you), and teams form a hierarchy -- `parents=` on create (or
`add_parents()` later) places a team under another, which is what drives
what a team's members can see:

```{code-block} python
client.teams.get_or_create("Security", description="Top-level org unit")
# SOC Team under Security -- get_or_create adds missing parents in place:
child = client.teams.get_or_create("SOC Team", parents=["Security"])
up = client.teams.hierarchy(child)                  # walk the parents
# or on an existing team:
client.teams.add_parents("SOC Team", ["Security"])
```

## Roles

`client.roles` reads the RBAC roles and their per-module permission grants:

```{doctest}
>>> roles = client.roles.list()
>>> [r.name for r in roles]
['Agentic AI', 'SOC Analyst', 'Application Administrator']
>>> soc = client.roles.get("SOC Analyst")
>>> soc.description
'Alert triaging and false-positive filtering.'
```

`module_permissions()` expands a role into its per-module
{class}`~pyfsr.models.ModulePermission` rows (the five `can*` booleans plus
optional field-level permissions):

```{code-block} python
for perm in client.roles.module_permissions("SOC Analyst"):
    print(perm.module, perm.canRead, perm.canUpdate)
```

`create()`/`get_or_create()` make empty roles; granting modules is a
follow-up write (the UI's permission editor, or `update()` with the full
permission set). `delete()` removes a role -- destructive and permanent, so
resolve by name only when you mean it:

```{code-block} python
client.roles.get_or_create("Incident Responder", description="Read-only IR")
client.roles.delete("Old Role")   # destructive: removes the role
```
