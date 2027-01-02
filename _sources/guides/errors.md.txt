# Errors & Exceptions

Every error pyfsr raises is a subclass of one base, carries the HTTP context it
has, and - for the structured ones - the fields an agent needs to fix the call
without re-querying the box. This page is the map: what the hierarchy looks
like, what each class carries, and what to catch when.

Everything here is readable the same way an LLM reads it: catch the base, branch
on attributes, never parse strings.

## The hierarchy

```
FortiSOARException                      everything pyfsr raises (API-side)
├── ValidationError                     request validation failed client-side
│   ├── ConfigValidationError           connector config failed structural validation (.problems)
│   ├── PicklistResolutionError         a friendly picklist value has no IRI (.field/.value/.picklist/.valid_values)
│   ├── ConnectorConfigNotFoundError   a named connector configuration doesn't exist (.available)
│   └── OwnershipNotSupported           owners sent to a non-team-ownable module (pyfsr.schema)
├── AuthenticationError                 login/auth failed
├── ResourceNotFoundError               the requested record/object does not exist
├── PermissionError                     the principal lacks the required permission
├── APIError                            generic server error (carries status_code/error_type)
│   └── ApikeyCreateUnavailable         the retrievable_mode encrypt() product bug
├── ResponseParseError                  a 2xx body wasn't valid JSON (proxy/truncation)
├── ConfigurationExistsError            create_configuration() name collision (.connector/.name)
├── MultitenancyError                   a dedicated-tenant step failed (.leftover_router)
├── UnsupportedAuthOperationError       the auth mode can't do this (.operation/.auth_type)
├── RepoError                           content-repository download failures
│   ├── RepoUnreachableError           no FDN route (air-gapped box) vs...
│   └── RepoArtifactNotFoundError      ...a genuine 404 for that name/version
└── WidgetError                         client.widgets upload/publish failures
    ├── WidgetUploadConflict           same name+version already staged (retry with replace=True)
    ├── WidgetIncompatible             compatibility range refused, detected before upload
    ├── WidgetWontBootstrap            static lint rules say it would not render
    ├── WidgetNotInstalled             publish/operate on a widget that isn't installed
    └── WidgetPublishError             the publish pipeline failed mid-way
```

Two families live outside `pyfsr.exceptions` because they belong to their
modules: `OwnershipNotSupported` (in `pyfsr.schema`, raised by team-ownership
writes) and `MultitenancyError` (in `pyfsr.api.multitenancy`). Both still
subclass `FortiSOARException`, so `except FortiSOARException` catches them.

## What every exception carries

`FortiSOARException` attaches the HTTP context at raise time, so callers never
re-parse a response:

```{doctest}
>>> from pyfsr.exceptions import APIError
>>> err = APIError("the server refused it", error_type="FSR_CH_0000001")
>>> err.message
'the server refused it'
>>> err.status_code is None        # None when no response backed the raise
True
>>> err.error_type
'FSR_CH_0000001'
```

| Attribute | Meaning |
| --- | --- |
| `message` | the human-readable text (also the `str()` of the exception) |
| `response` | the originating `requests.Response`, when one exists |
| `status_code` | `response.status_code` when a response backed the raise, else `None` |
| `error_type` | the `type` field of the server's error body, when it sent one |

A 5xx with no parseable body still raises an `APIError` carrying the status
code -- branch on `status_code`, not on exception class alone.

## Structured errors: fix the call, don't re-query

These carry the exact data a corrective retry needs:

```{doctest}
>>> from pyfsr.exceptions import PicklistResolutionError
>>> err = PicklistResolutionError("severity", "Criticall", "Severity", ["Low", "High"])
>>> err.field, err.value, err.picklist
('severity', 'Criticall', 'Severity')
>>> err.valid_values
['Low', 'High']
```

| Exception | Carries | Typical fix |
| --- | --- | --- |
| `PicklistResolutionError` | `field`, `value`, `picklist`, `valid_values` | pick a value from `valid_values` and resend |
| `ConnectorConfigNotFoundError` | `connector`, `config_name`, `available` | correct the typo'd `config=` name |
| `ConfigurationExistsError` | `connector`, `name` | `upsert_configuration(...)` or `exist_ok=True` |
| `UnsupportedAuthOperationError` | `operation`, `auth_type` | switch auth mode or skip the operation (e.g. `whoami()` under an API key) |
| `ConfigValidationError` | `problems` (field-level list) | fix the named fields in the connector config |
| `MultitenancyError` | `leftover_router` | re-run with `replace_leftover=True` when set |

`PicklistResolutionError` is raised by strict picklist resolution -- when *one*
friendly value in a write payload cannot be mapped to its IRI. Non-strict
resolution leaves the value untouched instead (and the server then answers with
its own 400); see [Records](records.md#picklist-resolution) for the two modes.

## What to catch when

```python
from pyfsr.exceptions import FortiSOARException

try:
    client.records("alerts").create(payload)
except PicklistResolutionError as exc:            # most specific first
    payload[exc.field] = exc.valid_values[0]     # or ask the user
    client.records("alerts").create(payload)
except FortiSOARException as exc:                # everything pyfsr raises
    log.error("%s failed: %s (status=%s type=%s)", op, exc, exc.status_code, exc.error_type)
```

Decision table for agents:

| You saw | It means | Do |
| --- | --- | --- |
| `AuthenticationError` | the credentials/token stopped working | re-authenticate; do not retry blindly |
| `PermissionError` | authenticated, but not allowed | request access; do not retry |
| `ResourceNotFoundError` | the uuid/name has no record | verify the reference; treat as empty, not as failure-to-run |
| `ValidationError` family | pyfsr refused the request client-side | fix the payload from the carried fields; safe to retry immediately |
| `APIError` with `status_code >= 500` | server-side trouble | retry with backoff -- or check the migrate note below |
| `APIError` with `status_code == 400` | the server rejected the payload | read the message; fix before resending |
| `ResponseParseError` | a proxy/load balancer answered, not FortiSOAR | check the URL/port and network path first |
| `UnsupportedAuthOperationError` | the auth mode cannot do this at all | don't retry; change auth mode or skip |

Two API-side shapes are worth knowing because they are *not* exceptions:

- `client.playbooks.trigger_by_name()` (and the other trigger verbs) turn
  server errors into a `TriggerResponse` with `ok=False` --
  `response.raise_for_status()` raises from there if you want one. Only
  401/403 and transport failures raise directly.
- A lone picklist miss used to raise as a generic `pydantic.ValidationError`;
  it now raises the structured `PicklistResolutionError` above.

## Transient 5xx during a publish/import migrate

A publish, or any import that carries schema changes, drives the appliance
through a full backup + DB migrate + cache-rebuild cycle. During that window
the API briefly answers 5xx with state strings ("System Backup", "Clearing
Cache", "Schema Update", ...) instead of real errors. pyfsr ships a classifier
so pollers wait instead of failing:

```{doctest}
>>> from pyfsr.exceptions import APIError, is_migrate_transient
>>> is_migrate_transient(APIError("System Backup in progress"))
True
>>> is_migrate_transient(APIError("column does not exist"))
False
```

`is_migrate_transient(exc)` returns True for any 5xx status, any connection
error or timeout mid-migrate, and any message matching a known migrate-cycle
marker. `describe_migrate_failure(status, message)` builds the actionable
message for a *failed* migrate -- including the half-applied-migration wedge
(Postgres `42P07` / "already exists"), which cannot be repaired over the API
and needs the orphaned relation dropped on the appliance's Postgres node.

## See also

- [Authentication](authentication.md) -- the auth modes and the operations each refuses
- [Records](records.md) -- strict vs non-strict picklist resolution
- [Connectors](connectors.md) -- configuration validation and the `exist_ok`/upsert flow
