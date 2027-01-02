# Authentication

pyfsr supports two authentication methods, selected by the type of the `auth`
argument you pass to {class}`~pyfsr.client.FortiSOAR`.

```{seealso}
Runnable example:
[`examples/authentication_walkthrough.py`](https://github.com/ftnt-dspille/pyfsr/blob/main/examples/authentication_walkthrough.py)
-- net-zero: mints one transient API key, exercises it, deletes it.
```

## API token

Pass the token as a string. This is the recommended method for automation:

```{code-block} python
from pyfsr import FortiSOAR

client = FortiSOAR("soar.example.com", "your-api-token")
```

Constructing a client resolves the host and an `APIKeyAuth` credential you can
inspect — `demo_client()` builds the same shape offline (it skips the one live
validation call construction would otherwise make):

```{doctest}
>>> client = demo_client()                       # token auth: the key as a string
>>> client.base_url, type(client.auth).__name__, client.timeout
('https://demo.fortisoar.example', 'APIKeyAuth', 30)
```

## Username & password

Pass a `(username, password)` tuple. pyfsr exchanges these for a session token:

```{code-block} python
client = FortiSOAR("soar.example.com", ("admin", "password"))
```

## Transport options

```{code-block} python
client = FortiSOAR(
    "soar.example.com",
    "your-api-token",
    verify_ssl=False,                  # self-signed appliances
    suppress_insecure_warnings=True,   # silence urllib3 warnings
    port=8443,                         # non-standard port
    timeout=60,                        # per-request timeout (seconds)
    max_retries=3,                     # transient-failure retries
    verbose=True,                      # debug logging (secrets masked)
)
```

```{note}
Authorization headers, API keys, cookies, and CSRF tokens are masked in logs
even when `verbose=True`, so debug output stays safe to share.
```

## Environment-based config

For apps and the bundled MCP server, drive configuration from `FSR_*`
environment variables via {class}`~pyfsr.config.EnvConfig` instead of hard-wiring
host and credentials:

```{code-block} python
from pyfsr import EnvConfig

client = EnvConfig.from_env().client()
```

`from_env` reads `FSR_*` from the environment (or a dict you pass) and resolves
a plain config object — no network, so the resolved shape is safe to doctest:

```{doctest}
>>> from pyfsr import EnvConfig
>>> cfg = EnvConfig.from_env({
...     "FSR_BASE_URL": "https://soar.example.com",
...     "FSR_API_KEY": "key-123",
... })
>>> cfg.base_url, cfg.auth, cfg.verify_ssl, cfg.timeout
('https://soar.example.com', 'key-123', True, 30)
>>> type(cfg.auth).__name__          # a lone key resolves to a str
'str'
>>> user_pw = EnvConfig.from_env({
...     "FSR_BASE_URL": "https://soar.example.com",
...     "FSR_USERNAME": "admin", "FSR_PASSWORD": "secret",
... })
>>> type(user_pw.auth).__name__      # user+password resolves to a tuple
'tuple'
```

When required variables are missing it raises `ValueError` with an actionable
message — pass an explicit `env` dict to make the failure deterministic:

```{doctest}
>>> try:
...     EnvConfig.from_env({})                     # no host
... except ValueError as e:
...     str(e)
'missing required configuration: FSR_BASE_URL (or FSR_HOST); FSR_API_KEY, or both FSR_USERNAME and FSR_PASSWORD'
>>> try:
...     EnvConfig.from_env({"FSR_BASE_URL": "https://soar.example.com"})  # no auth
... except ValueError as e:
...     str(e)
'missing required configuration: FSR_API_KEY, or both FSR_USERNAME and FSR_PASSWORD'
```

| Variable | Purpose |
| --- | --- |
| `FSR_BASE_URL` | Appliance host or URL (required; `FSR_HOST` also accepted) |
| `FSR_API_KEY` | API-key auth |
| `FSR_USERNAME` / `FSR_PASSWORD` | Username/password auth (alternative to `FSR_API_KEY`) |
| `FSR_PORT` | Optional port override |
| `FSR_VERIFY_SSL` | `false`/`0`/`no`/`off` disables TLS verification |
| `FSR_SUPPRESS_INSECURE_WARNINGS` | Silence urllib3 warnings when SSL is off |
| `FSR_TIMEOUT` | Per-request timeout in seconds (default 30) |

```{note}
`EnvConfig.from_env()` itself never touches the network — it only resolves
config. The live validation call happens later, inside
{class}`~pyfsr.client.FortiSOAR`, when you call `.client()` (or
construct `FortiSOAR(...)` directly): constructing the client validates the
credential against the appliance.
```

## API keys

`client.api_keys` manages FortiSOAR's API-key bindings — the machine accounts
behind `Authorization: APIToken <key>`. `ensure_usable()` is the one-call
lifecycle: find the binding by name or create the API-key user plus binding,
and hand back the **plaintext key** (on a reused binding the old plaintext is
gone, so it regenerates — minting a fresh key — and reconciles teams/roles):

```python
binding, plaintext = client.api_keys.ensure_usable(
    name="soar-automation",
    teams=["SOC Team"],
    roles=["Full App Permissions"],   # omitted -> defaults to Full App Permissions
)
# build a second client that authenticates as the key:
key_client = FortiSOAR("soar.example.com", token=plaintext)
```

`get_or_create` is the idempotent binding primitive (returns `(binding,
created)`; matches on name only, so a stale binding is returned as-is), and
`grants` resolves a binding's team/role *names* — the list view omits them:

```python
binding, created = client.api_keys.get_or_create(
    name="soar-automation", user_uuid=binding["userId"],
    roles=["Full App Permissions"], teams=["SOC Team"],
)
print(client.api_keys.grants("soar-automation"))
# {'uuid': '...', 'teams': ['SOC Team'], 'roles': ['Full App Permissions']}
client.api_keys.ensure_team("soar-automation", "IR Team")   # add a team, keep the rest
```

A key's plaintext is only recoverable later if it was minted while the
`retrievable_mode` flag was on — `get_plaintext` returns `None` for masked
keys (the signal to regenerate, not "no key"):

```python
client.auth_config.is_api_key_retrievable()          # the global flag
client.api_keys.get_plaintext(binding["userId"])     # str | None
```

`client.api_users` runs the key-user lifecycle — all of it through one
`PUT /api/auth/users` route:

```python
client.api_users.deactivate(binding["userId"])   # suspend, keep the binding
client.api_users.activate(binding["userId"])
client.api_users.reset_validity(binding["userId"], 90)   # new validity window
client.api_users.regenerate(binding["userId"])   # new plaintext in the response
client.api_users.revoke(binding["userId"])       # permanent -- orphan-key cleanup
```

## What an API key cannot do

Some surfaces refuse API keys outright -- whatever grants the key carries.
pyfsr marks those methods so an API-key client raises
`UnsupportedAuthOperationError` before anything is sent, with the reason in
the message:

- **User administration**: `users.create()`/`update()`, `activate()`/
  `deactivate()`, `lookup()`, `whoami()`, `reset_password()`,
  `change_password()` -- People-record writes are refused for API-key
  principals, and the das user-administration route (`/api/auth/users`) is
  admin-only. The whole `client.api_users` surface reads and writes that
  same route. (`users.identify()` still works under both auth modes: it
  falls back to the key's `ApiKey` actor.)
- **API-key binding writes**: `api_keys.create()`/`update()`.
- **License operations and configuration export/import**: the DAS license
  routes refuse API keys, and the export/import jobs hand the caller's
  credential to a service that cannot follow it.
- **Content Hub installs** (`solution_packs.install()`,
  `connectors.install()`): the install forwards the caller's credential to
  the integrations service as a Bearer token, and an API key is not a JWT --
  the import would stall at Draft with no error.

Build those flows with a username/password client.

## Session & token policy

`client.auth_config` reads and writes the sign-in policy (JWT lifetime, idle
auto-logout, absolute session cap, API-key recoverability):

```python
client.auth_config.set_token_lifetime(3600)   # seconds before refresh; cap 7200
client.auth_config.set_idle_timeout(30)       # minutes; server cap 360
client.auth_config.set_max_session(480)       # absolute cap, minutes
```

## SAML SSO

`client.saml` drives the whole SAML sign-in configuration — the SP side first
(what you hand the IdP), then the IdP settings, mappings and the switch:

```python
print(client.saml.sp_urls())        # entity ID, ACS and logout URLs as served
metadata = client.saml.sp_metadata()  # the UI's Download button (XML)
cert = client.saml.sp_certificate()

client.saml.configure_idp(
    entity_id="https://idp.example.com/sso",
    sso_url="https://idp.example.com/sso/saml",
    x509_cert=open("idp-cert.pem").read(),
    slo_url="https://idp.example.com/sso/slo",   # optional
)
client.saml.set_role_mapping("SOC-Analyst", roles=["SOC Analyst"], teams=["Tier 1"])
client.saml.set_defaults(roles=["Analyst (Read-only)"], teams=["SOC Team"])
client.saml.set_attribute_mappings(userid="nameid", roles="groups")
client.saml.enable(auto_redirect=True)
print(client.saml.is_enabled(), client.saml.get_config())
```

```{note}
`configure_idp`/`enable` change how every user signs in — run them from a
change window, and keep a local password sign-in working until the first SAML
sign-in is confirmed.
```
