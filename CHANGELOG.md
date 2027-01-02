# Changelog

All notable changes to this project will be documented in this file.

## [Unreleased]

## [0.38.24] - 2027-01-02

### Added
- `import_config.discard_job()` deletes an import job that was created but never triggered.
- `views.grid_columns()` and `views.update_grid_columns()` read and rewrite the signed-in user's saved grid-column record, where the list view takes its column labels from.

## [0.38.23] - 2026-12-30

### Fixed
- `workload.handover(..., module="incidents")` assigns the incoming shift's lead to `incidentLead`, the field the Incidents module uses for its lead, not `assignedTo`: incidents were reassigned to the wrong field, so the handover's reassignment did not show on the incident. Alerts and tasks keep `assignedTo`.
- Passing `json=` to `client.request()` (and every call built on it) now fails with `TypeError: pyfsr serializes the body itself: pass the payload as data=, not json=` instead of requests' opaque "got multiple values for argument 'json'" - the mistake is named, with the kwarg to use.

## [0.38.22]

### Added
- `modules_admin.set_field_title()` relabels a staged field without touching its data.
- `playbooks.set_step_config()` pins or clears a step's connector configuration, and `playbooks.update_step_arguments()` rebinds step arguments, without re-importing the playbook.

### Fixed
- `records(module).list(params={"$filter": ...})` (and the typed `client.incidents.list(...)`) no longer sends a `$filter` string to `GET /api/3/<module>`: the endpoint has no such parameter and silently ignores it, so a caller trusting it got silent false results (even `$filter=uuid eq '<a real uuid>'` returned every row; live-verified on 8.0.x). pyfsr now refuses the param with the two working filters named: `records(module).query(Query()...)` (the POST `/api/query` DSL, full AND/OR) and the GET-native URL-param grammar `field$op=value` (AND-only, `eq` the default operator, `like` SQL LIKE with explicit `%` wildcards and a lowercased value), e.g. `list(params={"name$like": "%case-000%"})`. Both `list()` docstrings document the grammar.
- `connectors.update_configuration()` no longer clears the connector's default-configuration flag when written without `default=`: `default` now defaults to `None` -- the current record is read first and its flag re-sent, so a plain credential rotation cannot strip the default (the live failure mode: playbooks addressing the connector by `config: ""` then failed INTEGRATION-12 until the default was restored). Explicit `default=True`/`False` skips the read and behaves exactly as before. `upsert_configuration()` passes the same `None` through (a NEW configuration is still created non-default), and `create_configuration()`'s docstring warns that its `config_id` upsert path with the `default=False` default clears the flag (use `update_configuration`/`upsert_configuration` to keep it).

### Changed
- `pyfsr appliance tune size` now sizes disk from the FortiSOAR 8.0.1 deployment guide's partition table (1,298 GB total), not its text: the guide says 500 GB minimum / 1 TB recommended in prose, but its partition rows sum to 1,298 GB, and the table is the sizing basis (decision 2026-12-15, lab-task #51). `GUIDE_MIN_DISK_GB` and `GUIDE_REC_DISK_GB` are the table total (`GUIDE_TABLE_TOTAL_GB`, derived from the partition rows); the guide's text/table split is stated in the calculator's output, presets, warnings and the HTML page, which also say which rows shrink on a lab or small install (pgsql from actual retention, Elasticsearch to zero when search is off).

## [0.38.21]

### Added
- `examples/sla_extend_module.py` ends every run with a summary table of what it did (object | added/updated/unchanged | detail; a dry run says "would be") and a "Check these now" list: the SLA Templates page, the module's detail/form view SLA section, the schedule, the playbook collection and a test record to create. `--json` prints both as one JSON document on stdout (progress goes to stderr).
- `--escalate` (off by default) makes the breach playbook `[04] Mark breached` also comment on the record and email its owner (`--owner-field`, default the first of assignedTo, assignee, incidentLead, launchedBy, else createUser). `--mail-config NAME` (and `--mail-agent NODE`) sends that mail through an SMTP connector configuration instead of the platform's Send Email step; the script resolves the configuration to its id because the compiler cannot find an access-node configuration by name.
- `connectors.install_from_dir()` and `install_from_file()` are the one install command for a connector, with or without access nodes. Pass `agent=` (an access node name). An agent that already holds an older version is moved over the tenant API alone: pyfsr snapshots the configurations and ingestion, removes the agent's configurations, installs the new version on the tenant and, as a fresh install, on the agent beside the old one, removes the old tenant version, re-creates the configurations under their old `config_id`, imports the packaged playbooks, rebuilds ingestion and health checks. The old version's files stay on that agent (the tenant cannot uninstall an uploaded connector from an agent, Mantis 1381267); pass `agent_host=AgentHost.ssh(...)` to upgrade it in place over SSH instead, which also removes them. With no agent the connector installs on the tenant only. A bumped replace through the low-level path over agent-bound configurations is refused with the call to use instead. `connectors.delete_configuration()` now waits for an agent-bound configuration to disappear (the box removes it asynchronously) instead of reporting a failure. `agents.install_connector()` still refuses a different version beside one the agent holds, and no public call can skip that refusal: only `install_from_dir` does, in the one order that is safe. `connectors.uninstall()` now refuses a version an access node still holds (it would leave the node's copy and the tenant's per-agent record behind, Mantis 1382323, 1381267), naming the way to remove it from the node; `ensure_version`'s uninstall fallback is refused the same way.
- `AgentHost.ssh(...)` runs the access node's own `manage.py deleteconnector` as the only working way to remove or recover a connector on an access node today (Mantis 1381266, 1381267).

### Fixed
- `connectors.execute(..., config=<hub configuration>)` runs the action directly again. The agent lookup listed the box's own install under its node id, so a hub configuration looked agent-bound and every call went through a temporary playbook: a code-snippet run took 14.5s instead of 0.5s on an 8.0.1 box. A configuration found in the hub list now skips the agent scan entirely.
- `playbooks.run_and_wait(name, collection=...)` and `playbooks.resolve(..., collection=...)` no longer list every collection with its playbooks inline to find one by name: that single request took 42s on a busy 8.0.1 box, so a run that finished in under 2s took about 45s to report. The collection is now looked up with a server-side `name` filter (under 1s). `workflow_collections.list()` gains a `name=` filter, and the other by-name collection lookups (playbook import, connector cleanup, `connector_live`) use it too.
- By-name lookups ask the server for the name instead of downloading every row and matching in Python. `workflow_collections.list(name=)` now backs the collection lookup in `export_to_yaml()` and `get`-by-name (`_resolve_collection`, about 1.6s to 0.5s on an 8.0.1 box with 91 collections) and the replace path of `import_export()`, which looked the copy up once per collection. `widgets.list(name=)` sends a server-side `name` filter (`widgets.get(name)` too): 0.9s to 0.2s on a box with 73 widgets. `connectors.list_configured(name=)` asks the server for one connector and skips the cache: 0.8s to 0.2s per call, where `import_config` re-listed every installed connector for each connector in a bundle. Each filtered result keeps an exact-name re-check.
- `connectors.configurations_by_location()` labels hub configurations as hub (`agent=""`). The appliance reports its own node id as the `agent` of every hub install and configuration, so they were all listed as agent-bound; the hub catalog row carries that id, so no extra call is needed. `_configurations_anywhere()` now also keeps hub rows of another installed version.

### Changed
- A version bump re-pins the packaged playbooks to the new version, and only a replace install imports `playbooks/playbooks.json`.
- An agent healthcheck polls its one configuration by id instead of paging the list of every configuration every 2s.
- `client.api_keys.get_or_create()` and `ensure_usable()` look the key up by name with the server filter (`?name=`) instead of listing every API key.
- `client.system_queries.list(name=...)` filters by exact name on the server, and `find_by_name()` uses it, so a dataset past the first 200 is no longer missed.
- `client.schedules.get(name)` and the schedule write paths (`set_enabled`, `delete`, `trigger_now`) fetch the one schedule with the server name filter instead of every schedule.
- `client.ai.traces.llm_calls(trace_id)` reads the trace's spans in one request instead of one request per LLM span; `duration_ms` is filled from the start and end times as before.
- `RecordSet.where_body()` (and `where=` queries) read picklist fields from the shared `client.schema` cache instead of downloading the module metadata a second time.
- Export-config building looks an export template up by name with the server filter instead of listing every template once per name.
- `playbooks.upsert_playbooks()` (and so `workflow_collections.deploy()`) reads each playbook once and writes only what differs: unchanged steps, routes, scalars and trigger are no longer re-sent, and the steps/routes not yet attached are checked with one query per type instead of two GETs per row. On a 6-playbook, 40-step collection on an 8.0.1 box: first deploy 206 calls / 35.8s to 84 / 19.6s; unchanged redeploy 112 / 26.6s to 15 / 5.2s; one renamed step 112 / 26.6s to 17 / 5.9s.
- `manual_input.list()` (the inbox) takes `workflow=`, `type=` and `record=`. Its docs said the inbox ignores those filters; it applies them (read from the workflow service's view on an 8.0.1 box, and `workflow`/`type` confirmed over HTTP: 18 pending inputs narrowed to the one of a run). The docs now also say there is no title filter: the server stores no title column.
- New `manual_input.get(input_id)`: one pending input by id with a plain GET (no side effect, unlike `retrieve()`), `None` once it is answered. The submit-timeout check uses it instead of listing the whole inbox, which also no longer misses inputs that accept unauthenticated answers.
- `modules_admin.find_invalid_drafts(deep=True)` reads every draft's attributes from one staging list instead of one GET per module: 13.0s and 50 calls to 4.5s and one call on an 8.0.1 box with 49 modules.
- `playbooks.run_origins()` reads the playbook definitions in one query instead of one GET each (falling back per playbook for any the query does not return): 50 runs went from 47 calls / 12.0s to 39 / 10.0s, same result.
- `playbooks.wait_for_task()` looks the run up once instead of on every poll, and a plain running poll reads only the run; the child runs are fetched for `detailed=True`, an `on_poll` callback, a settling run and the tree it returns. A parent with a 15s child run on an 8.0.1 box: 50 calls to 21, same tree.
- `RecordSet.wait_for()` takes `fields=` (poll only those fields: 30 alerts went from 205 KB / 1.25s to 6.8 KB / 0.24s per poll on an 8.0.1 box) and `new_only=True` (only records created after the wait began, with a minute of margin). Both are opt-in; the default behaviour is unchanged.

## [0.38.20]

### Added
- Preprocessing rules can be created, changed and deleted without hand-built JSON. `client.rules.create_drop_rule`, `create_update_rule` and `create_preprocessing_rule` save a rule as the Pre-Processing Rules editor does; `update_preprocessing_rule`, `set_preprocessing_rule_active` and `delete_preprocessing_rule` take a uuid, IRI, record or name; `resolve_action_type("Drop"|"Update")` reads the `Preprocessing Action Types` picklist. `pyfsr.preprocessing.RuleCondition` builds the `criteria` (`eq`, `like`, `is_in`, `is_null`, `days` 1 to 7, and `exists`, the UI's "Already Exists": `{"field", "value": null, "operator": "exists"}` with no `type`/`_operator`, which any other spelling silently fails to match). `update_action` builds the `action` as a dict (the list form links but updates nothing), turns picklist names into IRIs and adds the UI's `priorityWeight`. `end_date` takes epoch seconds, a datetime or ISO-8601.
- `client.rules.preprocessing_hits(outcome="Drop"|"Update"|"Fail", start_date=, end_date=, rule=)` reads the `Pre-Processing(...)` audit rows (the dropped record's fields in `data["data"]`, the rule in `data["rule"]`); they carry no record uuid, so they are found by operation.
- `client.workload` (new): queues, shifts, leave, handover and approvals. `create_queue` with `QueueRule` filters (picklist names to IRIs; `method` must be `round_robin`, `queue_lead` or `none` because any other string is stored and then never assigns), `get/list/update/set_queue_active/delete_queue`; `create_shift`, `create_shift_series` (start time, hours, weekdays, weeks, timezone), `current_shifts`; `create_leave`, `list_leave`, `on_leave`; `available_analysts` and `eligible_members(queue)` (members minus leave, and off-shift for shift-based queues); `handover(from_shift, to_shift, assign=shift_lead|round_robin|nobody, criteria=, comment=)`, which does what Initiate Shift Handover does (reassign, one linked comment) and returns a `HandoverResult`; `list_approvals` and `reassign_approvals` to move a person's pending approvals.
- `client.sla` (new, needs the SLA Management pack): `list_templates`, `get_template`, `set_template(severity, module=, ack_minutes=, resp_minutes=, ack_tracked_on=, resp_tracked_on=)` (reads back and raises when the box keeps the old value), `minutes`, `due_dates`, `breached(module, "ack"|"resp")` (server-side filter, no 30-row cap) and `mark_missed`. `examples/sla_extend_module.py` extends the pack to another module and uses them.
- `playbooks.trigger_action(..., record_uuids=[...])` runs a record-action playbook on several records like the grid's bulk Execute (`singleRecordExecution: false`); pass exactly one of `record_uuid` and `record_uuids`.
- `modules_admin.set_ownable(module, True|False, publish=True)` toggles Team Ownable and publishes; its docstring records what ownership does to old and new records, admins and playbook-created records.
- `client.saved_filters` (new): `create(name, module, query)`, `list(module=)` and `delete(name|uuid)` for the calling user's saved grid filters (`user_queries`).
- `view_templates.widget_types(kind)` lists the widget types the default detail/list/form templates use and on which modules (`slaCountDownClock`, `recordSummary`, `timeline`, `visualCorrelation`, ...), to copy a tile onto another module with `update_layout`.
- `ExecuteResult.error` and `connectors.execute(..., raise_on_error=True)`: a connector action that fails (bad token, unreachable server) returns no `status`/`data` and only an `Error message` key; `.error` reads it and `raise_on_error` raises an `APIError`.
- `connectors.upsert_configuration(..., healthcheck=True)` runs the healthcheck after saving, which OAuth connectors need once to mint their token.
- `ai.investigation_error(task_id)` returns the provider's error text of a failed investigation (for example an exhausted API key); `ai.mcp_tool_playbooks()` and `playbooks.tags(name)` read the "MCP Tool" tag.
- `examples/sla_extend_module.py` now also edits the views (idempotent, `--dry-run`, template backups, `--remove-views`): a "<Module> SLA" section on the SLA Templates detail and form views, and the alert detail's SLA block (due dates, actual dates, status, native SLA countdown clocks) on the module's detail view.
- `client.roles.get_field_permissions`, `set_field_permissions` and `clear_field_permissions` read and write a role's field-level rules (`read_write`, `read`, `hidden`), the UI's Set Field Permissions. New models `FieldPermissionRule` and `HandoverResult`.
- `client.records(module).set_owners`, `add_owners` and `remove_owners` change the teams that own a record (read back with `owners`). Replacing the owners with teams the caller is not in hides the record from the caller.
- `client.dashboards.url(name)` gives the UI address (`/dashboard?module=<uuid>`; `/dashboard/<uuid>` redirects to the default dashboard). `client.connectors.code_snippet_allow_imports(name)` saves a Code Snippet configuration that allows `import`.

- Delivery rules (Settings > Delivery Rules) are writable. `client.rules.set_delivery_rule_channel(rule, "email"|"in_app", enabled)` flips one column and changes nothing else in the rule (a rule with no in-app action gets one that notifies the assignee the email goes to); `create_delivery_rule`, `update_delivery_rule`, `delete_delivery_rule`, `delivery_action`. `email_rules()` reports which rules email and on which event. `use_in_app_only(rules=None, module=)` (alias `email_to_in_app`) and `mute_email(...)` return a snapshot, `restore_delivery_rules(snapshot)` puts it back, and `with client.rules.quiet_notifications():` runs a block with emails off and restores the state it found on exit, even on error (approval and manual-input rules are left alone). `assert_no_email_on_assignment(*modules)` raises while an active rule emails the assignee; call it before a run that assigns records. Alert/Case "Notify Updates" mail once per reassigned record: an SLA escalation that reassigns 80 records sends 80 mails.
- `client.notifications.preferences()`, `set_preferences(email=, web=, sms=, comment_mention_email=)` and `use_in_app_only()` read and write the calling user's own notification preferences (only the user can; the settings API has no path for another user).
- `pyfsr notifications email-rules | quiet | restore FILE` on the command line.

### Fixed
- `playbooks.run_and_wait(answers=...)` and `manual_input.pending_for_run` now find an approval gate that the run-scoped `workflow=<pk>` query misses on 8.0.1 (a team-assigned gate that links no record), and `answers` match the gate's rendered title.
- `content_hub.connector_versions` no longer fails on a connector whose `category` is a list.
- `roles.grant_module_permissions` no longer wipes the module's field-level rules when it re-grants the module; it replaces the CRUD flags and keeps the field permissions.
- A non-admin user's record calls no longer fail on picklist resolution: the picklist field map falls back to the published metadata, and to sending values as given when no schema is readable.
- `manual_input.answer`/`approve`/`reject` on a gate the user cannot see now say so ("assigned to another user or team") instead of "exposes no response options".
- `records(m).aggregate(...)` returns `avg`/`sum`/`min`/`max`/`median` metrics as numbers (the box sends strings), and warns when a filter names a picklist field without `.itemValue`, which the box ignores for aggregates and answers with unfiltered counts.

## [0.38.19]

### Added
- `client.system.api_docs()` reads the appliance's own API contract (`GET /api/3/docs.jsonld`, API Platform's JSON-LD) and returns a list with one `ApiCollectionDoc` per collection, sorted by name: its HTTP `verbs` and its `readable`/`writable` field names. It describes the box it runs against, not the 8.0.1 guide, so it matches that box's version and installed modules. Read-only.
- `client.playbooks.historical_run(run_id)` reads one archived run (`GET /api/wf/api/historical-workflows/<id>/`) as a typed `ArchivedRun`: `name`, `status`, `task_id`, `result` and the timing fields. A blank id raises `ValueError`; an id the box does not have raises `ResourceNotFoundError`. Read-only; verified against an 8.0.1 box.
- `client.records("<module>").owners(ref, select_fields=[...])` lists the teams that own a record (`POST /api/3/<module>/<uuid>/owners/query`, FortiSOAR 8.0.1 API guide "Get Owners of an Entity"). It returns the team rows as dicts, and `select_fields` sends `__selectFields`. Only team-ownable modules answer (on an 8.0.1 box `tasks` does; `alerts`, `incidents` and `indicators` are refused with "does not support ownership"). Read-only; verified against an 8.0.1 box.
- Roles and teams of an existing user or appliance can be read and changed without the UI or a hand-written call. `client.users` gains `get_roles(user)`, `add_roles`, `remove_roles`, `set_roles` and the same four for teams (`get_teams`, `add_teams`, `remove_teams`, `set_teams`). `client.appliances` (new) gains `list()`, `get(ref)` (uuid, IRI or name), and the same role and team methods for appliances, such as the built-in `Playbook` appliance that runs scheduled playbooks. A user is named by login ID or People UUID; an appliance by uuid, IRI or name. Names are matched case-sensitively, and an unknown name fails before anything is written with the close matches listed.
- Each write is a read-modify-write: `add_*` and `remove_*` keep every value they were not asked to change, `set_*` replaces the whole list, and the box is read back afterwards. The result is a typed `MembershipChange` (`before`, `after`, `added`, `removed`, `changed`) built from that read-back, so it reports what FortiSOAR holds. A write the box accepts but does not keep raises `MembershipVerificationError`.
- Guard rail: removing the last role or team of a user or appliance (including `set_*([])`) is refused unless `force=True`. Writes need a username/password client, as the other People and appliance writes do.

### Changed
- `records("appliances").update(...)` and `records("people").update(...)` still refuse a `roles` or `teams` key (it is a relationship list, not a column, so `records().update()` cannot write it), but the refusal now names the method that does: `client.appliances.set_roles(...)` / `add_roles` / `remove_roles`, or `client.users.*` for people.

### Fixed
- `connectors.create_configuration` / `update_configuration` (and the upsert and default paths that use them) refuse a configuration whose secret was encrypted by another FortiSOAR. A read returns secrets as ciphertext (`AK<7>.0x<8 hex>.<data>`) encrypted with that appliance's key; written to a different box, the appliance stored it as-is and could never decrypt it. That configuration then could not be updated or deleted (both decrypt first), and every connector export on the box failed with HTTP 500, which broke Content Hub installs. The check runs only when a value looks like ciphertext: it reads the box's own key ids from its configurations and raises `ValueError` naming each foreign field, before anything is sent. Re-sending a box's own ciphertext (a read-modify-write on the same box) still works.

## [0.38.18]

### Added
- `client.picklists.first_name()` reads one picklist name with a single-row request (`picklist_names?$limit=1`) and returns it, or `None` on an empty catalog. Unlike `list()` it downloads no values and caches nothing, so a caller can check that it may read the picklist catalog (a refusal raises the usual `PermissionError`) without the full bulk load (about 1.3 s on an 8.0.1 box with 91 picklists).

## [0.38.17]

### Added
- `playbooks.wait_for_task` / `run_and_wait` raise `NoRunCreatedError` (in `pyfsr.exceptions`) when a trigger was accepted but no run is ever created for its task. The error says the playbook's trigger may be invalid, and it fires after `no_run_grace` seconds (default 60; `None` disables) instead of polling to the full timeout. It subclasses `TimeoutError`, so existing `except TimeoutError` handlers still catch it.

## [0.38.16]

### Added
- `client.system_settings.get_playbook_log_config()` reads the playbook execution-log settings (`publicValues.workflow_log_config`) as a typed `PlaybookLogConfig`: `debug`, `failed_workflow` and `allow_pb_to_override`.
- `client.system_settings.set_playbook_log_config(debug=, failed_runs=, allow_playbook_override=)` sets any of them independently (`failed_runs` is `failed_workflow`: DEBUG logging for failed runs only). Only the given keys are written, the others are kept, and a value already stored is not written again. It returns the stored settings.

### Fixed
- Compiling a playbook whose steps bind to an agent (`on_remote:` / `agent:`) no longer trusts a stale box catalog: an agent deleted and recreated under the same name kept its old `agentId` in the catalog's `agents` table (the warm's freshness signals miss an agent that carries no connector configs), and the step compiled to the dead id and failed "No agent found" at run time. The compile now reconciles the agents the playbook binds to against the live box (one `GET /api/3/agents`) and rewrites the table from the live listing when a bound name is missing or cached under an id the box no longer has; a failed check only logs and never blocks the compile. The workaround was deleting `~/.cache/fsr_playbooks/boxes/catalog-<hash>.db` by hand.

### Changed

## [0.38.15] - 2026-12-16

### Added
- `client.dashboards.build(name, widgets, layout=..., rows=..., if_exists=..., strict=...)` makes a dashboard (or report) from widget names and a named row layout, the layout editor's Structure buttons: `one-column` to `four-columns`, `narrow-left`/`narrow-right` (25/75, 75/25) and `split-left`/`split-right` (the narrow pane collapsible). A plain name takes the newest installed version; `config_from=True` copies the settings of a tile already configured on the box (never from the record being built). `plan(...)` is the dry run: the rows, a text wireframe and `needs_config` (tiles missing required settings, or a widget built for another page); `strict=True` refuses to save them. `configured_tiles(widget)` lists configured copies.
- `client.widgets.config_fields(name)` reads a widget's edit form: every setting (`config.<name>`), which are required, the control and label, and the pages its `info.json` says it is built for.
- `Layout.wireframe()` draws any dashboard, report or view-template layout as text boxes sized by column width, marking collapsible panes.
- `client.workflow_collections.list/get/exists(show_deleted=True)` also read recycled collections.
- `pyfsr appliance diagnose` runs built-in slowness checks (php-fpm pool saturation, swap, memory, load) and applies the report's fixes after approval (`--fix`, `--yes`); `appliance php-fpm status|set-max-children`; `appliance service restart-workers` restarts playbook workers safely (drain, then a stuck unit is killed and started).
- `client.system.deploy_flex_license` waits for this deployment's status and checks the serial.
- `client.routers.create(name, address=, username=, password=, certificate=, ...)` adds a secure message exchange, as the Settings > Secure Message Exchange > Add form does: the SME CA, the Exchange Event Listener client pair (`client_cert`/`client_key`), API/TCP ports and the "Secure Message Exchange Type" picklist (default `External`). FortiSOAR keeps one router per address, so a second create for it answers 409. `client.routers.delete(router)` removes one by uuid, IRI or record. Together they script an external SME cluster for Access Nodes with no UI step.
- Docs: new "Appliance tuning and sizing" guide with every FortiSOAR tunable: managed by `tune`, documented by Fortinet and set by hand, or found on the box only.
- `pyfsr appliance tune size`: sizing calculator. It takes alerts/hour, playbooks per alert, concurrent users and retention, and gives vCPU, RAM, disk and every managed setting, each labelled with its basis (measured, extrapolated or Fortinet sizing guide). `--apply` sets the values on a box.
- `pyfsr appliance tune` tunes a FortiSOAR box's backend: `show` (settings, per-service memory, risk flags), `profile small|full` (dry run by default; `--apply` backs up, edits, restarts only the affected units, verifies), `rollback --yes`, `bench` (API, playbook-probe and load checks with an alert-state proof, optional UI cache audit via `pyfsr[tune]`; writes results JSON) and `report` (HTML from results). The profiles are data, with the reason for each value.
- `tune bench` records the guest every 30 s (memory, CPU, iowait, queued messages, php-fpm, celery and integration process counts, per-service memory) and the report charts them over time with per-run peaks. `--browser-channel` picks the UI audit browser (Google Chrome when installed, else the bundled Chromium); `--burst` defaults to 10 and `--rate` to 100 alerts/hour.
- The `tune` verbs are quiet by default; `-v` (or `--debug`) shows each SSH command. php-fpm `pm.max_children` hits are reported as the all-time total and as the hits since the apply, rollback or bench started. An instance profile can hold `diagnose_script` (or `PYFSR_APPLIANCE_DIAGNOSE_SCRIPT`), a local path used by `diagnose`, `profile --apply` and `rollback` when no flag is given.
- `pyfsr appliance diagnose --local-script <path>` uploads a local copy of `fsr_diagnose.sh` for one run (temp file on the box, removed afterwards).

### Fixed
- `playbooks.diagnose_run(run)` accepts a `RunSummary` (or pk) passed positionally instead of raising a validation error.
- STIX models accept `kill_chain_phases` given as plain strings (FortiSOAR's TAXII feed sends `"Exploitation"`), so `taxii.objects()` no longer fails on them.
- `tune` decode accepts a share-link blob longer than the OS file-name limit on Linux.

## [0.38.14] - 2026-12-14

### Added
- `client.connectors.get_agent_action_result(run)` reads the result of an operation that ran on an agent. Pass the run pk, or the `ExecuteResult` from an agent-run `execute(agent=...)` (its agent fields are kept). It reads the run's connector step (the run outlives the temporary playbook) and returns it as an `ExecuteResult`. It raises `ValueError` for a missing run pk (hub and local executes have none) and `LookupError` when the run has no connector step or the step has no result yet.

## [0.38.13] - 2026-12-14

### Fixed
- Verbose and HTTP-trace logging masks non-JSON response bodies (HTML error pages, plain text, truncated output) the same way JSON bodies are masked: bearer and API-key tokens, `secret=`/`token=`/`password=` style pairs, JWTs and long token-like runs are replaced by `***` before the body is capped at 1000 characters (500 in the HTTP trace).

## [0.38.12] - 2026-12-13

### Added
- `connectors.execute(..., agent=...)` runs an operation on a remote automation agent, and an agent-bound configuration (`config=` a UUID or a name on an agent) is detected the same way. The direct `/api/integration/execute/` call is fire-and-forget for agents (and 8.0.1 agents reject it for the missing verification key), so these run through a temporary one-step playbook in its own collection: the step's result comes back in the same `ExecuteResult`, and the playbook and collection are deleted afterwards, also on failure or timeout. The result carries `agent`, `agent_id`, `via_playbook`, `run_pk` and `playbook_removed`. Hub configurations keep the direct call. Each `execute` with a `config` now reads the connector's configurations once to tell hub from agent (`configurations_by_location`).
- `client.retention` reads and sets the purge and log-retention settings on Application Configuration (`get()`, `update(...)`): playbook execution-log purge (days), storage reclamation (on, and the frequency `"0"` Weekly / `"1"` Daily, which also sets the `Reclaim Disk Space (Playbook Logs)` schedule the way the page does), recycle-bin purge (on, days, restrict permanent delete; the on/off flag also sets `Recycle Bin Cleanup`), log movement (minutes), audit-log purge (days), AI-agent log purge, and the playbook logging level. `update()` writes only changed values, reads back and raises if a value did not stick. `client.system_settings.update(..., unset=[...])` removes dotted `publicValues` paths, which a merge cannot do.
- `client.app_settings` reads and sets playbook recovery (`playbook_autosave_enabled`, `playbook_autosave_seconds`, the "Save Drafts Every" interval) and comment soft delete (`comment_soft_delete`). Each write reads back and raises if it did not stick.
- `client.health_monitoring` reads and sets System & Cluster Health Monitoring on System Configuration > General: the "Enable Notification" switch (`set_notifications_enabled`, which needs an email address, as the page does), the email, the service (`service="smtp"` or `"exchange"`, the page's Service select), the monitoring interval and the memory, CPU, disk, workflow-queue and WAL thresholds. These live in the DAS `HA` auth-config section; `update()` writes the whole section once, keeps the keys the page does not show, and reads back.
- `client.auth_config.set_section(section, value)` replaces a whole DAS config section (`PUT /api/auth/config` with `section` and `value`), the write the Health Monitoring page sends.
- `client.schedules.configure(name, enabled=..., crontab={...})` changes a schedule's enabled flag and/or crontab fields with the whole-record PUT the Application Configuration page uses; no-op when the values already hold.
- `client.indicator_extraction` reads and edits indicator extraction per type: `config()`, `get(type)`, `add_excluded_ioc` / `remove_excluded_ioc`, `add_pattern` / `remove_pattern` (each reads back and is a no-op when already in the wanted state), and read-only `regex_mapping()`.
- `client.password_policy` (`get()` / `set(...)`): the DAS password and lockout values. Lockout is `max_failed_logins` and `lock_minutes` (Authentication > Account: Maximum Failed Login Attempts, Account Unlock Time); `history`, `min_password_age`, `max_reset_attempts` and `reset_locktime` are the `PASSWORD` section (no UI control found on 8.0.1, so API-only). `set()` writes only changed values and raises if one does not read back.
- `client.branding` (`get()` / `set(product_name=, company_name=)`): the Application Builder > Branding text fields in the root settings record (`authentication.branding.product`). Logos and the favicon are reported as present or absent, not written.
- `client.mitre` (`status()` / `ensure(cron=, load=)`): the `mitre-attack` connector, its ingestion, and whether the data is loaded (last `Ingest` run finished). `ensure()` repairs ingestion only when it is not ready and, with `load=True`, runs `Ingest` and waits for it.
- `pyfsr connector scaffold --template vault` writes a Password Vault Manager provider: `tags: ["vault"]`, `category: "Vault"`, the three hidden contract operations (`get_credentials`, `get_credentials_details`, `get_credential`), an `operations.py` whose only backend code is a `VaultClient` class with TODOs, `check_health`, a package `__init__.py` and offline contract tests under `tests/` (they pass on the skeleton). The skeleton passes `validate_connector_source` strictly. `scaffold_connector(..., template="vault")` is the same switch in Python.
- `pyfsr appliance host os-password status|set <account>` and `pyfsr appliance logs forward`: CLI verbs for the existing `set_os_password` / `os_password_status` wrappers and `csadm log forward show-config`. The new password comes from `PYFSR_NEW_OS_PASSWORD` or a prompt, never argv; `set` needs `--yes`. The OS account (`csadmin` over SSH) is a separate credential from the application login of the same name, which `client.users.reset_password` / `change_password` change.

### Fixed
- `system.deploy_flex_license` no longer reports the previous deployment's status (it returned `ok` / `finished` after a deploy that failed with FSR-Auth-021). A status counts as this deployment's only when it showed `in_progress`, differs from the status read before the install, or the appliance serial changed (a deploy that starts and ends between two polls). It polls every second for the first 30 s. The result adds `confirmed`, `serial_before`, `serial_after` and `reason`; `reason` carries the box's message, or says the box gave none. The serial is advisory: a new entitlement changes it, and the no-auth client cannot read it.

### Changed
- `connectors.install_from_file(on_existing_version="bump_patch")` (the default) installs the bumped copy as a **replace** of the installed connector, so the box holds one version. It used to install a second copy beside the old one (the 1.2.4/1.2.5 duplicate). Configurations and the ingestion flags (`publisher`, `cs_approved`, `ingestion_supported`) carry over; live-proved on a box with a cross-version replace (1.2.6 to 1.2.7).
- `connectors.install_from_dir()` writes a bumped version back into `source_dir/info.json` after the install succeeds (only the top-level `version` value changes), so the source matches the box. A failed install leaves the source alone.
- The same-version refusal (`on_existing_version="error"`) names the fix (`bump_patch`) instead of suggesting `"allow"` plus `republish()`.
- `on_existing_version="allow"` is documented as an unsafe escape hatch. `connectors.republish()` is documented as not part of a release flow; the install docstrings no longer recommend it.
- `connectors.republish()` warns (`RuntimeWarning`) when the connector is a Data Ingestion source: the Connector Studio publish strips `ingestion_supported`, `publisher` and `cs_approved` from the installed info.json, so the connector drops out of the Data Ingestion list. Ship a patch-bumped version with `install_from_file()` instead.
- `api_users.query` renamed to `api_users.bulk_get` — "query" everywhere else in pyfsr means the query DSL (`fsr.query`, `records(module).query`), not a fetch by uuid list. `api_users.query` remains as a deprecated alias (emits `DeprecationWarning`, same endpoint and behaviour) and will be removed in a future release.

### Documentation
- Clearer first-line summaries (what `pyfsr api find` shows) for `comments.create` (the internal note analysts leave on a record), `connectors.execute` (input goes in `params`), `connectors.ensure_configured` ("make sure … exists"), `roles.role_map`/`users.role_map` ("map every role's display name to its UUID"), `api_users.regenerate` (the old key stops working), `content_hub.updates` ("update available"), `view_templates.set_default_template`, `user_settings.set` ("save a preference"), `log_forwarding.create` ("send appliance logs to a syslog collector"), and `system_queries.create`/`ensure` ("saved dataset … stored query with filter criteria"). Lifts the independent wide search eval from 0.90 to 0.99 top-3; the held-out fresh eval is unchanged at 0.80.

## [0.38.11] - 2026-12-10

### Added
- `client.playbooks.run_origin(run)` / `run_origins(runs)` say who or what started a run: `person` (a user), `system_trigger` (the appliance: a record trigger, or an approval-resumed run), `called` (another playbook, with the parent pk), `schedule` (a cron tick of an enabled schedule that targets the playbook, with the schedule name and tick), or `system`. The pure rules are `pyfsr.run_origin.classify_run_origin`; the batch form fetches schedules, playbook triggers and people once each. `RunOrigin` is the typed result.
- `schedules.cron_matches(cron, when)`: the cron expansion behind `next_fire` as a predicate, shared with the run-origin tick check.

### Fixed
- `tune profile` / `tune show`: PostgreSQL `shared_buffers` and `max_connections` are read from and written to `postgresql.auto.conf` when it sets them (it overrides `postgresql.conf`). Before, the edit landed in `postgresql.conf` and never took effect. The small profile now keeps the installer values (1024MB, 200), which are what every bench ran with.
- `playbooks.run_and_wait(answers=...)` never answered a prompt raised by the run itself when its Manual Input step links a record (`record:`, the Teams approval card pattern), so the wait timed out. The run-scoped pending lookup filters the GET by run and does not list record-linked prompts. `pending_for_run` / `pending_for_pk` now also find them through the inbox and `retrieve`, which reports the run. A row that cannot be opened is skipped.

## [0.38.10] - 2026-12-09

### Documentation
- Clearer first-line summaries (what `pyfsr api find` shows) for `api_keys.create` (it creates the key; make the API-key user first), `export_config.create_export_template`, `picklists.options`/`values`, and `records(module).list`/`query`.

## [0.38.9] - 2026-12-09

### Added
- `pyfsr api find <words>` / `show <path>` / `groups` and `pyfsr.api_index.find()`: offline search of the client's own methods and `fsr.records(module)` (path, signature, first docstring line): synonyms, stems and typo correction, plus a weak-match signal when pyfsr has no method for the task; covered by an accuracy test over 175 task phrasings, so an agent finds `fsr.api_keys.create` instead of hand-building the HTTP call.

## [0.38.8] - 2026-12-08

### Documentation
- `connectors.execute()` notes that 8.0.1 agents reject a direct execute (it sends an empty
  `secret_key`: "missing integrations verification key"); prove an agent-bound operation with a
  playbook run.

## [0.38.7] - 2026-12-08

### Fixed
- Connector configurations created on a remote agent are found by `resolve_config`,
  `ingestion_status`, `trigger_ingestion` and `data_ingest_wizard` (the hub listing omits
  them, so these raised "has no configuration"). `resolve_config` also accepts a config UUID.
- `data_ingest_wizard(agent=...)` stamps the agent's hex agentId on the cloned steps (a name
  failed every run with "No agent found with provided agent id") and pins the wired
  connector version on them.
- `update_configuration(agent=...)` refuses to move an existing configuration onto another
  agent: the PUT left the row attached to no install. Create a configuration on the agent.

## [0.38.6] - 2026-12-07

### Fixed
- A client with `verify_ssl=False` no longer prints an `InsecureRequestWarning` on every request
  (verification was turned off on purpose; the warnings buried CLI output such as `pyfsr instances check`).

### Added
- `agents.is_alive(agent, timeout=60)`: real liveness. Sends a heartbeat and waits for the
  record's `healthCheckLastSync` to move; the Online badge (`configurationHealth`) is stale.

### Changed
- `resolve_connector_version` is now `resolve_installed_connector_version` (the old name
  still works). Docs and errors say what it checks: connectors installed on the appliance,
  which is the only place an agent gets connectors from. It was never a catalog check.

## [0.38.5] - 2026-12-05

### Added
- `users.delete(user, *, hard=True)`: deletes a user's People record by login ID or People UUID. The login is deactivated first, so the account cannot sign in; the das login row itself survives (`DELETE /api/auth/users` is refused by the API; removing it needs the appliance's `userDelete` script). `hard=True` purges the People row instead of leaving it in the recycle bin.
- `projection` summary (`summary=True`) keeps `sourceId`, the common dedup key of an ingested record.

### Changed
- `agents.install_connector` / `upgrade_connector` check the connector name and version against the catalog before sending. `version="latest"` (or no version) resolves to the highest catalog version; other non-numeric versions, unknown names, and versions the catalog doesn't list are refused. A `'latest'` version used to leave a placeholder connector record that breaks every later connector import on the box.
- `connectors.install` and `ensure_version` require a numeric version.
- New `agents.resolve_connector_version(client, name, version=None)`.

## [0.38.4] - 2026-12-05

### Fixed
- `InstanceRegistry.load` honours `FSR_ENV_FILE`. A process started with `FSR_ENV_FILE=<file>` and a `~/.pyfsr/instances.toml` present used to answer for the registry's default alias -- another box -- because nothing read the variable. It now wins over the implicit registry file, like `FSR_BASE_URL`; a missing file is an error.
- The summary projection keeps `sourceId`, a common de-duplication key.

### Added
- `users.delete(login)`: blocks the login, then deletes the user's People record.

## [0.38.3] - 2026-12-04

### Fixed
- `schedules.audit` reports a schedule whose playbook is switched off. FortiSOAR keeps firing such a schedule and counts the fire, but starts no run, so the audit said "firing" with no problems while nothing ran. It now returns `workflow_active` and adds a problem naming the inactive playbook.

## [0.38.2] - 2026-12-04

### Changed
- `connectors.install_from_file` (and `install_from_dir`) work with an API key. The solution-pack installer stalls at Draft for an API-key caller, so these refused API keys outright; an API-key client now uploads through the route the UI's Upload Connector button uses (`POST /api/integration/import-connector/<name>/`), which installs in one call. A user (JWT) login keeps the solution-pack path. A Content Hub install by name still needs a JWT. Verified on a FortiSOC tenant and on 8.0.1.
- `project(..., summary=True)`: a record with no standard name field (a custom module's record) also keeps up to 8 of its own simple fields. List tools used to show such records as ids and dates only, so an agent could not see the values it had just written. A named record's summary is unchanged.
- `ConnectorInfo`: `cs_compatible` may also be the word `true`/`false` (any case), which the importer accepts.

### Fixed
- `connector_live.install_repo` accepts the import job's `Completed` status as success, not only `Import Complete`.

## [0.38.1] - 2026-12-03

### Added
- `pyfsr.models.ConnectorInfo`: the typed info.json manifest (ApiResult-based, extra keys preserved). Three validators (the importer-block list, the toolkit linter, the scaffolder) each parsed raw dicts and drifted apart — the annotation rule the importer enforces was checked nowhere. The model carries the empirical blocking rules as validators: required keys, the three-part version, per-operation annotation tokens, the 1000-character description cap, duplicate operations; keys the importer accepts loosely (tags as a string, empty description, unknown keys) stay loose so the model cannot block a build the box allows. `validate_connector_source` parses through it and reports the same house messages as before.

### Changed
- `validate_connector_source` blocks a prose operation annotation locally, instead of letting a replace install remove the active connector before the real `ValidationError` surfaces only in the UI import log: an annotation, when present and non-empty, must be a name token (letters, digits, underscores; capitals are fine — shipped connectors carry `create_SIR`). An empty annotation is treated as absent.
- The importer's info.json rules are now encoded from a 54-mutation install sweep plus a boundary sweep, live on 8.0.1 — they differ from what the validator claimed on both sides. New blocking rules, each probe-proven: `name` takes no spaces or dots and caps at exactly 100 characters; capitals and hyphens install, so the old 'uppercase or spaces' advisory is corrected to capitals-only, advisory. `version`'s regex is anchored (`1.0.0-beta`, `1.0.0_dev`, `1.0.0.dev1` rejected; leading zeros install). `label` caps near 200, operation `title` near 100, `annotation` at exactly 100. `cs_compatible` must be a boolean. Loosened to match the importer, which type-checks far less than assumed: label/title/description/publisher accept non-strings, `parameters` accepts a dict, `annotation` accepts a leading digit. Corpus re-scan: zero violations across 1085 real manifests.
- `connector_dev` refuses a doomed manifest before packaging or deploying: `package_connector` runs the blocking validation at pack time (the CLI package path too) and `deploy_connector` before any box contact — previously a bundle the importer would reject cost a wasted round-trip and left the active connector one step from a replace upload. `ConnectorOperation.handler_method`/`endpoint` loosen to `Any`: shipped generic-dispatch connectors (FortiEDR v2, MS Graph Mail, MISP, Zabbix) carry the sentinel `"handler_method": false` and `"parameters": "list"`, which the strict typing refused to install.
- `deploy_connector` without `config=` names the skipped configuration step in its result, with a next-step pointing at `config={...}` (or `setup_connector`) — an agent that stops after install now knows the connector is installed but unconfigured.
- A non-string info.json `name` (`"name": 42`) is reported by `validate_connector_source` instead of crashing the folder-mismatch and name-shape checks with `AttributeError`.

### Fixed
- `records(module).where_body` (and so `count_records`, `find_records` and bulk updates in the toolkit) now compares picklist fields on `itemValue` again. `modules.describe()` returns `ModuleField` models, and the picklist check read only plain dicts, so `status=Open` compared the raw field and matched nothing, and `status!=Resolved` matched every record.
- A terse `in` list may be wrapped in `()` or `[]` (`status in (Open, In Progress)`). The brackets used to stay on the first and last values, so the clause matched nothing.

## [0.38.0] - 2026-12-03

### Added
- `client.dashboards` (`DashboardsAPI`): `list`, `get`, `create`, `update`, `delete`, `layout` and `place_widget` for `/api/3/dashboard`, returning the new `Dashboard` model. A dashboard is rows of columns of tiles, each tile carrying a `wid`; `update` takes actions (`rename`, `add_row`, `remove_row`, `move_row`, `set_widget_config`, `remove_widget`), applies them to a copy of the stored record, and writes once, so a bad action writes nothing and keys the API does not know about survive. Live-verified on 8.0.1, including that a PUT of the whole stored record is accepted.
- `pyfsr.layout.Layout`: the rows, columns, tiles tree behind dashboards, reports and detail/list view templates, as a pure in-place editor (`add_row`, `remove_row`, `move_row`, `set_tile_config`, `remove_tile`, `apply`, `tiles`, `find`, `summary`). `set_tile_config` merges and can never change or drop a tile's `wid`, the key the platform matches a saved setting by.
- `client.reporting` gains `create`, `update`, `delete`, `layout` and `place_widget` (same actions, same engine; `/api/3/reporting`).
- `client.view_templates.update_layout(name_or_uuid, actions, module=, view=)` edits a detail or list template's layout through `/api/3/system_view_templates/<uuid>`, keeping `actionButtons`, `workspace` and the rest of its config. Template names repeat across modules and views, so an ambiguous name raises and asks for `module` and `view` or the uuid.

### Changed
- `pyfsr instances add` and `check` print paths under your home as `~/...`.
- The name-based view-template routes (`/api/views/1/<name>`) answer 404 for `get_template` and `create_template` on an 8.0.1 appliance; the new layout editing uses the collection route and is not affected. (Those two methods are unchanged.)

## [0.37.0] - 2026-12-02

### Added
- `playbooks.list()` / `find(..., relationships=True)` paginate relationship-expanded scans internally at 250 rows per page (`_REL_SCAN_PAGE`): expanded pages beyond ~250 rows run ~90 s and get cut by the gateway, and multi-thousand-row expanded queries can wedge the appliance (live-verified on 8.0). Same rows, same order — `match()` and `match_across()` therefore survive big corpora instead of failing with 500s/timeouts.
- `modules_admin.wait_for_settle(modules=None, *, timeout=120, poll_interval=3)` waits out the post-publish materialization window by reading live signals, returning the moment they settle (not by sleeping a fixed duration): the modules it names (default: every currently-pending module) must drain out of `pending_changes()` and — per named module — its record endpoint (`GET /api/3/<module>`) must stop answering 404 (a brand-new module's route comes up last; a module the publish deleted counts as settled immediately). `timeout` is only a watchdog for a wedged box (`None` = wait on the signals with no deadline); it raises `TimeoutError` naming what is still pending and/or unrouted. Call it after a publish triggered elsewhere (the UI, another process).
- `modules_admin.publish(..., settle=True, settle_timeout=120)` — publish now waits out that materialization window by default before returning (measured on 8.0: the migrate reports Success ~15-30 s before the published copies' fields and the pending diff settle, and a brand-new module's record endpoints only route after that). Settle detection is signal-based (`wait_for_settle`); `settle_timeout` is a watchdog only (`None` = no deadline), and `settle=False` returns at migrate-success as before. The no-op publish (nothing pending) skips the wait. Note: a newly created module's record endpoints still answer `403 Access Denied` until the module is granted to a role — `create_module(..., grant_to=...)` or `roles.grant_module_permissions()`; that is permissions, not settle.
- Connector live harness: a failed or refused operation row carries a scrubbed `error` field (HTTP status, error code, first 200 characters of the message) in the local and tracked records. Hosts, IPs, UUID-like values, e-mail addresses and token-like strings are replaced before it is stored.
- `picklists.all()` returns the new `PicklistCatalog` model: a mapping-style view over the bulk catalog (`catalog["AlertState"]`, `len(catalog)`, iteration over the picklist names, `.keys()`/`.items()`); `model_dump()` gives the plain `{name: [item, ...]}` dict.
- `picklists.reverse_resolve()` returns the new `PicklistResolution` model (`picklist`, `itemValue`, `iri`), and `picklists.validate_record_fields()` - and the `report=` list of `resolve_record_fields` - collect the new `PicklistFieldMiss` rows (`field`, `value`, `picklist`, `valid_values`). Both models keep dict-style access.
- `HydraCollection` (generic over the member record) models the JSON-LD/hydra page envelope of the `GET /api/3/<module>` list endpoints: `page.members`, `page.total_items`, wire keys (`page["hydra:member"]`) still reachable, the rest of the envelope (``@context``, ``hydra:view``) preserved in `extra`.
- `NameUuidMap`, a mapping-style `{name: uuid}` view (key access, `len`, iteration, `.keys()`/`.items()`/`.get()`), returned by `roles.role_map()`, `teams.team_map()` and the `users` delegates; `UserIdentity` (lookup), `WhoAmI` (whoami) and `CallerIdentity` (identify) model the identity helpers. All keep dict-style access.

### Changed
- **Breaking:** `import_config.set_options()` returns the `ImportJobResult` job record and `import_config.trigger()` returns the new `ImportTriggerResult` (`status.result == "Started import"`, `status.progress`) -- live-verified on 8.0.1 by running the whole lifecycle against a self-produced config-export zip (export a tiny `tags` template, `create_job` -> `generate_options` -> `wait_for_options` -> `set_options` -> `trigger`, polled to `Import Complete`; the identical config re-imported is a net-zero merge, template and file deleted after). The allowlist's old premise ("needs a solution-pack upload") was wrong -- any config-export zip works. `wait_for_options()` stays on the allowlist: its options dict is job-generated and import-specific (arbitrary by design).
- The Family-2 allowlist rationales were re-investigated on 8.0.1 with live probes: `submit_feedback`'s stay now records the root cause read from the fsr-ai journal (the acceptance handler crashes on `len(settings.apikey)` for fortisoar-provider profiles, whatever body you send); `verify_llm_config`/`test_llm_config` note that the verification configuration path (POST verify, model catalog) is refused for API principals and the LLM-config write path silently drops `modelname`/`baseurl`/`apikey`; `dev_list` is HMAC-gated (not a plain REST surface) on both builds; the agents connector trio needs an agent framework the reference appliance lacks entirely (no agent records, no SME routers). `span_lineage` and the license group are unchanged FortiSOAR-side gaps.
- **Breaking:** the FortiAI surface (`client.ai`) returns typed models (live-verified on 8.0.1 against a fully configured AI stack; writes probed only where net-zero -- same-value write-backs and throwaway rows removed after): `llm_assignments()`/`assign_llm()` return the mapping-style `LLMAssignmentMap` (`{agent: LLMAssignment}`), `mcp_server_names()`/`mcp_tool_catalog()` return the mapping-style `MCPServerNameMap`/`MCPToolCatalog`, `create_llm_config()` returns `list[LLMConfig]`, `enable_features()` returns the updated `SystemSettings`, `activate_agent()` returns `AgentActivateResult`, `register_and_verify()` returns `RegisteredMCPServer` (derived merge of the saved record and the validation probe's tool list), `export_mcp_server_tools()` returns `list[MCPToolsExport]`, `describe_agent_mcp_servers()` returns `list[AgentMCPServerRef]`, `import_agent()` returns `ImportedAgent` (the import echo: the agent record plus the raw parsed manifest under `data`), `agent_input_schema()` returns the mapping-style `AgentInputSchema`, `insights.templates()` returns `list[InsightTemplate]` (`insight_templates` now has a curated model, so the records hydrate typed), `find_investigations()` returns `list[InvestigationRunRef]`, `tokens()`/`session_tokens()` return `TokenUsage` (`None` when the totals are absent), `span_children()` returns `list[TraceSpan]`, `traces.purge_older_than()` returns `None` (the endpoint answers no body), and `hypothesis_evidence()` returns the derived `HypothesisEvidence`. `verify_llm_config()`/`test_llm_config()`/`submit_feedback()`/`span_lineage()` stay on the allowlist with the live failure evidence in the allowlist comments (server-side verify only implements OpenAI-provider profiles and 500s on the configured ones; the test route is refused for the API principal; no investigation task exists to feed feedback; the lineage endpoint is broken in fsr-ai).
- **Fixed:** FastAPI-style validation errors -- the fsr-ai `/api/ai/*` routes carry `detail` as a LIST of `{loc, msg}` items -- crashed error handling with `AttributeError` (`'list' object has no attribute 'lower'`) instead of raising the real `APIError`; they now roll up to `query.model_id: Field required`-style messages (live-hit on the LLM-config verify endpoint).
- **Fixed:** fsr-ai error bodies carrying the message under a lowercase `"error"` key (the LLM-config verify endpoint's 500 `{"error": "Internal server error"}`) degraded to "Unknown error occurred"; `_extract_message` now surfaces it.
- **Fixed:** `traces.purge_older_than()`'s docstring claimed a `{"task_id", "success"}` body; the endpoint answers no body (live on 8.0.0 and 8.0.1) and the method now says so.
- **Fixed:** `import_agent()`'s docstring claimed the uploaded agent lands inactive; on 8.0.1 it is imported already active (the import response and `list_agents()` both report `active=True`).
- **Fixed:** `delete_llm_config()`'s warning now covers 8.0.1: the same DELETE route that no-ops with a 200 on 8.0.0 answers 400 `{"type": "TypeError"}` there, so profile deletion is broken server-side on both reference builds (remove via the `venom.llm_configuration` table with root, or overwrite with `upsert_llm_config()`).
- **Breaking:** the system-introspection returns are typed (live-verified on 8.0.0): `system.version()` returns `VersionInfo` (`{"version": "8.0.1-6095"}`), `system.permissions()` returns `PermissionMap` (mapping-style `module -> EffectivePermission`; `perms["alerts"]["read"]` and `.get(module)` keep working), `system.cluster_health()` returns `list[ClusterNodeHealth]`, `system.flex_license_status()` returns `FlexLicenseStatus` (`{"depl_status": "finished", "depl_message": null}`), and `system.deploy_flex_license()` returns the derived, dict-compatible `FlexDeployResult`. The `system.license()`/`license_info_public()` reads and the license-deploy writes stay on the allowlist (`license()`/`license_info_public()` 400 on the reference appliance; the deploy methods need real license material -- a failed FortiFlex redemption spends the token).
- **Fixed:** `system.feature_access()`'s docstring claimed every key is a boolean feature flag; the live shape is `{productType, restricted_url_states, restricted_feature}` (the lists name the UI areas the tier does NOT unlock), now modeled as `FeatureAccess`.
- **Fixed:** DAS-style error bodies carrying the message under a capital `"Error"` key (the `/api/auth/*` license endpoints) degraded to "Unknown error occurred"; `_extract_message` now surfaces it.
- **Fixed:** `client.version()`'s last-resort fallback (`/api/version` via `system.version()`) stopped unwrapping once that call became typed -- the dict-only path skipped the model, so a box whose earlier fallbacks fail raised "Could not retrieve FortiSOAR version" even though `/api/version` answered; the fallback now unwraps `VersionInfo`.
- **Breaking:** the generic legacy module accessors (`client.incidents`, `client.tasks`, and every other `RecordModuleAPI` shortcut) return typed records, matching the `client.alerts` shortcut (live-verified create/get/update/list/delete round-trip on 8.0.0 with a throwaway record, deleted after): `create()`/`get()`/`update()` return the module's own model (`Incident`, `Task`, ...; modules without a curated model parse as the dict-compatible `BaseRecord`), and `list()` returns the `HydraCollection` envelope parsed with the module's model (`page["hydra:member"]` stays reachable). `resolve_bulk()` stays on the allowlist: it returns a transformed copy of the caller's own records, so the shape mirrors the input by design.
- **Breaking:** `view_templates.bulk_upsert_templates()` and `view_templates.set_default_template()` return `HydraCollection[SystemViewTemplate]` -- the bulkupsert endpoint answers the standard JSON-LD collection whose `hydra:member` rows are the full upserted records, not a `{"upserted": N}` counter as the docstring claimed (live-verified on 8.0.0: a bulkupsert-created throwaway template, promoted to default for `alerts`/`detail` -- which demoted the previous default server-side -- then reverted and deleted, net zero).
- `multitenancy.playbook_alias()` returns the derived, dict-compatible `PlaybookAlias` (`uuid`, `name`, mapped tenant ids; live-verified on 8.0.0 against an existing alias, miss still raises `MultitenancyError`). `multitenancy.push_playbooks()` stays on the allowlist: it deploys playbooks to real tenant appliances.
- `users.change_password()` returns the new `ChangePasswordResult` (live-verified on 8.0.0 with a scratch user, deleted after -- net zero: `{"message": "Password Changed successfully, mail not sent due to smtp connector failure"}`; the change succeeds even when the trailing notification-mail clause reports the SMTP failure -- the new password authenticated and the old one was rejected afterwards).
- `native_mcp.call_tool()`/`call_tool_at()` stay on the allowlist with the rationale spelled out: they return the called tool's own JSON-decoded payload, arbitrary by design; `call_tool_result()` is the typed wrapper.
- `agents.heartbeat(agentId)` returns the new `AgentHeartbeat` model -- the queued health-check **request row**, not an immediate pong (`remote_status` starts at `in-progress`; live-re-verified on 8.0.0 against an existing agent). The agent-side connector mutations (`install_connector`/`uninstall_connector`/`upgrade_connector`) stay on the allowlist: they mutate real connector installs on a remote appliance.
- **Breaking:** the `modules_admin` staging round-trip returns typed models (live-verified on 8.0.1 with a throwaway module -- created, fields staged/edited/removed, published, then deleted via `delete_module`, net zero): `create_module()`/`add_field()`/`set_field_type()`/`set_module_settings()`/`remove_field()` return the `StagingModelMetadata` staging row, `field_from_spec()`/`fields_from_specs()` return the `AttributeMetadata` field builder (dict-compatible at the staging boundary), `get_view_templates()` returns `list[SystemViewTemplate]`, `create_view_templates()` returns `HydraCollection[SystemViewTemplate]`, `publish()`/`revert()` return the new `PublishResult` (`status` `Success`/`reverted` plus `last_publish_time`), and `delete_module()` returns the derived `DeleteModuleReport` (its `published` key carries a `PublishResult`). `ensure_field()`'s annotation is corrected to `StagingModelMetadata | None` (it always returned `add_field()`'s result).
- **Fixed:** `modules_admin.create_view_templates()` claimed to be an idempotent upsert but a full re-post 500s on the server's `(module, viewOptions, name)` uniqueness constraint (live-verified on 8.0.1); it now posts only the missing layouts, so a re-run after a partial create completes the set and a fully-covered module returns the existing rows without touching the server.
- **Breaking:** `export_config.create_template()`/`create_simplified_template()`/`create_export_template()` return the typed `ExportTemplate` row (`options` as the typed `ExportOptions` manifest; live-verified on 8.0.0 with a throwaway template -- created, then deleted via `delete_template`, net zero). `import_config.set_options()`/`trigger()`/`wait_for_options()` stay on the allowlist: they operate on an import JOB, which only exists after a solution-pack file upload (installing it).
- **Fixed:** `playbooks.get_definition` accepts a **name** (uuid/IRI/name, like `validate_jinja` and the versions methods already did) — previously a name was URL-appended verbatim into `GET /api/3/workflows/WT%20Stamp...` and 404'd confusingly. The uuid-only operations (`update`, `clone`, `delete`, `set_step_timeout`) now reject a non-uuid reference with an actionable `ValueError` ("resolve a name first …") instead of letting it into the URL (found live via the authoring walkthrough's versions step).
- **Fixed:** `modules_admin.publish(settle=True)` (the default) actually waits again — the settle parameters were plumbed through `publish()` → `_publish()` but the `wait_for_settle` call was dropped, so a publish returned while the published copies' fields were still materializing. The call is restored (typed `PublishResult` return kept).
- **Fixed:** `ai.update_agent_config(agent, version, {…})` with the documented bare inner-dict shape POSTs `config_id: NULL` for an agent without its own config row and the DB rejects the insert (`NotNullViolation`, 500; live-verified on 8.0.0). The method now forks the default config with a client-minted `config_id` and merges the caller's keys over it — what `allow_mcp_server_for_agent` already did via `_own_agent_config` — and reuses an existing row's `name`/`config_id` when one exists, so the POST updates in place instead of duplicating.
- **Breaking:** the public `*API` methods return one precise type. The `typed=` argument is removed from `users` (`create`, `find_by_email`, `list`, `get`, `update`, `activate`, `deactivate`), `actors` (`list`, `find_by_title`, `get`), `reporting` (`list`, `get`), `rules` (the `list_*`/`get_*` methods), `notifications.list`, `schedules` (`list`, `get`, `create`, `get_or_create`), `manual_input` (`list`, `find`, `pending_for_record`, `pending_for_run`, `pending_for_pk`, `retrieve`), `views.app`, and `modules_admin.get_staging` / `get_published` / `get_field`. Each returns the typed model; the raw dict is `model.model_dump(by_alias=True, exclude_unset=True)`. Models keep dict-style access (`rec["x"]`, `.get`) and every server field (`extra="allow"`), so most dict-reading callers keep working. Callers that compared the result to a dict, passed it to `json.dumps`, or used `isinstance(x, dict)` need the `model_dump` form. `modules_admin.get_staging` / `get_published` / `get_field` now default to the model (they defaulted to a dict before).
- **Breaking:** `search()` returns `GlobalSearchResult` in every case. `hydrate=False` (default `True`) skips the per-hit fetch and still returns `GlobalSearchResult`: `.records` is empty, `.hits`, `.total` and `.raw` (the full `{totalItems, results, context_code}` envelope) are filled. Before this, `hydrate=False` returned a bare dict. `search_raw()` was never released and is not part of the API.
- **Breaking:** `playbooks.trigger_by_name()` always returns `TriggerResponse` and no longer raises on an error status (a missing route, a 400, a 5xx). Authentication and permission errors (401/403) and transport failures still raise. Call `.raise_for_status()` to get the exception back: it raises the same class and message the call raised before. Callers that caught the 4xx from `trigger_by_name` need `trigger_by_name(...).raise_for_status()` inside their `try`. `trigger_by_name_probe()` was never released and is not part of the API.
- **Breaking:** the playbook-definition reads and writes return typed `Workflow` records (dict-compatible, so `pb["name"]` keeps working): `playbooks.list()`, `find()` and the `find_with_step_type`/`find_by_trigger_type`/`find_using_connector`/`find_referencing`/`find_by_route` shortcuts, `match()`/`match_across()`, and `create_playbook()`/`clone()`/`update()`/`ensure_active()`. `ensure_active()` now also accepts a typed record, not just a dict. `manual_on_module()` returns the new `ManualTriggerInfo` rows (`name`/`uuid` plus the derived `label`/`execute_button_text`/`resources`). Callers that compared results to dicts or passed them to `json.dumps` need `model_dump()`/`to_dict()`.
- `TriggerResponse.ok` (`True` when the trigger was accepted) and `TriggerResponse.raise_for_status()` are new. `trigger_action` raises on an error status as before, so it has no split.
- `search()` returns `GlobalSearchResult` only; `SearchAPI.__call__` follows.
- `playbooks.manual_inputs()` and `playbooks.retrieve_manual_input()` (deprecated delegates) return the typed `ManualInput` rows.
- **Breaking:** `picklists.values()` returns typed `PicklistItem` rows instead of plain dicts. Rows read the same by key (`item["itemValue"]`, `item["iri"]`, `item["ordinal"]`); callers that compared rows to dicts or passed them to `json.dumps` need `model_dump()`.
- Dict-style access (`rec["x"]`, `.get()`, `in`) on API results and records now also resolves derived properties (`rec["iri"]`, `item["ordinal"]`, `item["list_name_iri"]`), after field names, aliases and extras.
- **Breaking:** `alerts.create`/`get`/`update` return the typed `Alert` model and `alerts.list` returns a typed `HydraCollection[Alert]` page; `comments.create`/`get`/`update` return the typed `Comment` model and `comments.list` returns a `HydraCollection[Comment]` page. All are dict-compatible, so key-reading callers keep working (`alert["name"]`, `page["hydra:member"]`); expanded picklist refs collapse to their IRI on str-annotated fields; callers that compared results to dicts or passed them to `json.dumps` need `model_dump()`.
- **Breaking:** `roles.role_map()`, `teams.team_map()` and the `users` delegates return `NameUuidMap`; `users.lookup()` returns `UserIdentity`, `users.whoami()` returns `WhoAmI`, `users.identify()` returns `CallerIdentity`, and `users.reset_password()` is typed as returning the server's `str` acknowledgement. Key-reading callers keep working; equality-against-dict callers need `model_dump()`. `users.change_password()` stays on the return-type allowlist until its response shape is captured against a scratch user.
- **Breaking:** `audit.activities()` returns a typed `RecordPage[AuditActivity]` (the gateway's page envelope `{"number", "content"}` — `page.content`, `page.number`, wire key `page["content"]` still reachable), `audit.all_activities()` a `list[AuditActivity]`, `audit.count()` an `AuditCount` (`count["total"]` keeps working), `audit.get()` an `AuditActivity`, and `audit.operations()` a `list[str]` (live-verified shape). `AuditActivity` gained camelCase aliases (`transactionDate`, `playbookName`, `entityType`, …), so attribute access now carries the wire values, and `lifecycle()`/`execution_context()` build their `raw` payloads with `to_dict()`.
- **Breaking:** `set_step_timeout()`/`clear_step_timeout()` return the typed `WorkflowStep` (new model: the `GET`/`PUT /api/3/workflow_steps/<uuid>` record -- `arguments`, `step_type`, canvas `top`/`left`, ...; a `PUT` of `{"arguments": ...}` answers the full updated record, live-verified on 8.0.0). With this the **playbooks API is fully typed** -- its return-type allowlist is empty.
- **Breaking:** the remaining untyped playbook surfaces return typed models: `create_playbooks()` returns a `HydraCollection` of `Workflow` records (the bulkupsert success envelope, live-verified on 8.0.0); `upsert_playbooks()` returns `UpsertSummary` (`created`/`updated` uuid lists); `historical_steps()` returns `list[HistoricalStep]` (its `task_id`/`status`/`name` filters verified live -- unknown query params are silently ignored, not rejected); `query()` returns `list[Workflow]`, `HydraPage[Workflow]` with `raw=True`, or a typed `Projection` envelope with `fields`/`summary`; `diagnose_run()` returns `DiagnoseReport`.
- **Breaking:** the connectors API returns typed models: `install()`/`install_from_file()`/`install_from_dir()` return `InstalledConnector` (the install response -- the connector record carrying the import-job id; `bumped` appears when `on_existing_version="bump_patch"` re-versioned the bundle) or `InstallJobStatus` with `wait=True`; `ensure_version()` returns `EnsureVersionResult`; `connector_detail()` returns `ConnectorDefinition`; `config_schema()` returns `list[ConfigSchemaField]`; `configurations_by_location()` returns `list[ConfigurationLocation]` (new model: `name`/`config_id`/`default` plus `agent`, the owning install's hex agentId, `""` for the hub); `healthcheck_all()` returns `HealthcheckReport` (new mapping view keyed by connector name over `HealthcheckResult`, with a `.failures` property for the non-green entries); `install_dependencies()` returns `DependencyInstallResult`; `output_schema()` returns `OutputSchemaResult` (`.output_schema` unwraps the nested `data.output_schema` block); `set_operation_roles()` returns `Operation` (the roles PUT answers the full operation record, live-verified on 8.0.0); `save_ingestion_metadata()` returns `IngestionMetadata` (now carries the record's stable keys -- `id`, `metadata`, `created_at`/`modified_at`, ...); `trigger_ingestion()` returns `TriggerResponse`. Live-verified on 8.0.0: a `publish` with `discard=True` can fail with an ini-parse error *after* already replacing the install, and `dev_delete`'s DELETE is refused (405) -- so a failed publish can leave the dev twin behind despite the discard intent.
- `dev_edit()` returns `DevWorkspace` (new model: the twin's connector record plus the editor `data` bundle and the workspace `tree` whose `xpath` values feed `dev_read_file`), `dev_read_file()` returns `DevFileContent` (`fileContent`), `dev_write_file()` returns `DevFileWriteResult` (`status` + refreshed `tree`), and `dev_publish()` returns `InstalledConnector`. `dev_list()` stays on the return-type allowlist: the workspace-list route answers 405 (GET) / 500 (POST) on 8.0.0 (live-verified), so its shape can't be verified.
- **Breaking:** `schedules.set_enabled()`/`enable()`/`disable()` return the updated `ScheduledTask` (the full-record PUT answers the stored row; live-verified on 8.0.0 with a throwaway schedule). `schedules.trigger_now()` returns `TriggerNowResult` (the `{"message": ...}` acknowledgement). `schedules.audit()` returns `ScheduleAudit` with `ScheduleAuditRun` rows (the derived health report, dict-compatible; its `pending`/`first_fire_due` verdicts are now documented fields). The full-record PUT is workflow-schedule-only: the stock celery-beat schedules reject it (`kwargs` reads back as a dict but validates as a string on write) -- noted in `set_enabled`'s docstring.
- **Breaking:** `workflow_collections.create_collections()` returns a `HydraCollection` of `WorkflowCollection` records (the bulkupsert success envelope, live-verified on 8.0.0); `deploy()` returns `DeployReport` and `import_export_zip()` returns `ImportZipReport` (both derived client-side reports, dict-compatible).
- **Breaking:** the log-forwarding CRUD returns typed models: `list()`/`get()`/`create()`/`update()` return `SyslogConfig` rows (new model; live-verified stored shape on 8.0.0 -- the store keeps `port` as a string but it reads as int, the empty cert fields are absent from the stored row, and **create stores `enabled: true` regardless of what was sent**; the PUT answers an empty body so `update()` re-reads the row, and the UI's disable is a DELETE, not a PUT); `delete()` returns `None`. For `tcp`/`relp` targets the appliance connection-validates at create time (a refused target 400s with the validation transcript as the body); `udp` skips the check.
- `handle_api_error` no longer crashes with `AttributeError` when an error body is a bare JSON string (the syslog config store returns its validation transcript quoted) -- the string becomes the error message.
- The small catalog surfaces return typed models: `routers.list()`/`first()` return `Router` (live-verified shape on 8.0.0: name/address/sni, the agent ports `apiPort`/`intraTCPPort`/`tcpPort`, `username`, broker `certificate` PEM); `tags.map_names()` returns `TagIriMap` (the same mapping view as `role_map()`); `api_keys.grants()`/`ensure_team()` return `ApiKeyGrants` (the derived `{uuid, teams, roles}` name map, dict-compatible). `agents.create(router=...)` accepts a `Router` record directly.
- **Breaking:** the system-settings surfaces return the new `SystemSettings` model (root/child record: `publicValues`/`privateValues` stay free-form JSON dicts; the root's `name`/`parent` are `None`): `get_root()`, `get_named()`, `update()`, `set_development_mode()`, `set_custom_code_execution()`, `allow_agent_upload()`, `set_workflow_log_filter()`, `set_playbook_debug_logging()` (the PUTs answer the full record, live-verified on 8.0.0 with same-value write-backs); `get_development_mode()` returns the new `DevelopmentMode` (dict-compatible `{connectors, widgets, agents}`). `get_public_values()` stays a plain dict (free-form settings JSON by design).
- `user_settings.delete()`/`clear_view_template()` return `None` (the DELETE answers no body). Live-verified quirk now documented: deleting a **leaf** key leaves an empty `[]` husk at its parent node -- delete the parent key afterwards to tidy up. `all()`/`get()`/`set()`/`get_direct()` stay on the allowlist (the per-user settings blob is free-form JSON by design; `set()` answers the full merged blob).
- **Breaking:** `auth_config.set()` and the `set_*` helpers return the new `AuthConfigSetResult` (live-verified on 8.0.0: a real change answers `{"response": "Success"}`; writing a value the option already has answers HTTP 200 with `{"status": "WARN", "message": "Option [x] already set to [y]"}` -- the docstring previously claimed only the Success shape). `auth_config.get()` stays on the allowlist (the section's `{key: value}` map is arbitrary by design).
- **Breaking:** the app-config surfaces return `SystemViewTemplate` -- the "app config" is stored as a system view-template row (`type="app"`, navigation under `config.navigation`; live-verified on 8.0.0, and there is **no** `id` key as the old docstring claimed): `get()`, `update_navigation()`, `add_navigation_item()`, `ensure_navigation_item()`, `remove_navigation_item()`, `set_navigation_visibility()`. The writes PUT the raw document and validate the answered row (a same-value `update_navigation` write-back round-trips stably). `get_navigation()`/`find_navigation_item()` keep returning `NavItem`.
- **Breaking:** the module-schema discovery returns typed models (all derived client-side from the staging-model metadata, dict-compatible; live-verified on 8.0.0 against the 79-module catalog): `modules.list()`/`search()` return `list[ModuleEntry]`, `describe()` returns `ModuleDescribe` (on a miss it carries `error` + the `available` module types), `fields()` returns `list[ModuleField]`, `find_field()` returns `list[FieldHit]`; `client.list_modules()`/`describe_module()` follow.
- **Breaking:** the query-engine surfaces return `HydraPage` (the standard JSON-LD envelope, live-verified on 8.0.0: `search.run_persisted()`, `search.query_related()`, `system_queries.run()` -- members stay dicts because the record type follows the queried collection; `page.total`/`page.members` typed, `page.raw["hydra:totalItems"]` keeps the wire envelope). `picklists.resolve_record_fields()`/`reverse_resolve_record_fields()` stay on the allowlist: they return a transformed copy of the caller's own dict, so the shape mirrors the input by design.
- **Breaking:** `pyfsr.projection.project()` returns a typed `Projection` envelope (new model; `members`/`total`/`page`/`has_next`, dict-compatible) for page inputs instead of a bare dict -- `RecordSet`'s projected reads (`query`/`search` with `fields`/`summary`) return the same dict-compatible shape, so `out["members"]` code keeps working.
- **Breaking:** the playbook run-control and log surfaces return typed models: `start()` returns `TriggerResponse` (gaining a `url` field) and **re-queues an existing run** -- its argument is the run's numeric pk (a definition uuid answers 404; to start a *new* run use `trigger()`/`trigger_by_name()`); `retry()` returns `RetryResult` (`task_id` + `result`); `resume()` returns `ManualInputResume`; `terminate()` returns `TerminateResult`; `count()` returns `RunCount`; `log_list()`/`query_logs()` return a typed `HydraCollection` of `RunSummary` rows (the numeric id in a log row's `@id` is the run pk -- `get_execution()` accepts it); `update_manual_input()` returns `ManualInput`. Live-verified on 8.0.0: `start` answers `{task_id, url}` (the demo fixture's `{"status": "started"}` was never a real appliance answer), the manual-input PUT is a **full-record replace** (a partial field dict 400s with `workflow: required`), and its write serializer rejects the `assignment_type: "none"` value that reads back -- drop that key from the PUT body.
- **Breaking:** `views.resolve()`/`detail()`/`listing()`/`form()` return the typed `SystemViewTemplate` (already used by `view_templates`); `svt["config"]` keeps working.
- **Breaking:** `wf_tools.dynamic_variables()` returns `list[DynamicVariable]`, `dynamic_variable_record()` a `DynamicVariable | None`, `set_dynamic_variable()` a `DynamicVariable` (synthesized when the server answers without a record), and `render_raw()` a `JinjaRender` envelope. `render()` stays the unwrapped value and remains on the return-type allowlist (a Jinja result is any JSON shape by design).
- A pre-flight refusal that is exactly one picklist miss now raises `PicklistResolutionError` (a `ValidationError` subclass) from `raise_for_problems()`, carrying `field`, `value`, `picklist` and the full `valid_values` list as attributes; the message text is unchanged. A refusal that contains anything else (a missing required field, an unknown field) still raises the aggregated plain `ValidationError` naming every problem. This is the shape agent/tool callers already see from the MCP write tools' `strict_picklists` errors, and it is the difference between picking a valid value programmatically and parsing the message string. `Problem` rows with `code="picklist"` carry the same `picklist`/`value`/`valid_values` extras. Callers that catch `ValidationError`, or match on the message text, are unaffected.

### Added
- `connectors.clear_default_configuration(connector, config_id=None, *, name=None, version=None, refresh=True)` unsets a configuration's default flag with the same read-then-re-send as `set_default_configuration`: only `default` changes on the PUT. Clearing a configuration that is not the default sends nothing.
- `connectors.find_default_conflicts(connector=None)` (read-only) lists connectors with two or more default-flagged configurations, across installed versions or within one. Those are the `INTEGRATION-13` precondition.
- `connectors.resolve_default_conflict(connector, keep_version, *, keep_config=None, dry_run=True)` keeps one configuration as the default and clears the others. It returns a `DefaultConflictPlan` and applies it only with `dry_run=False`.
- `set_default_configuration()` and `clear_default_configuration()` take `version=` to select within one installed version, since two versions can carry a configuration of the same name.
- Connector live harness (`pyfsr.connector_live`, see `docs/connector-live-harness.md`):
  - Chained values: an operation's `save:` takes values from its result (a dotted path, or JMESPath when the optional `jmespath` package is installed), read back by later operations and branches as `${saved:name}`. A step whose saved value was never set is `skipped`, not run.
  - `setup:` and `teardown:` top-level operation lists. Setup runs once first and skips the rest of the run when it does not finish; teardown runs last and every step runs even after a failure.
  - Per-operation `config:` and `auth_failure: 401|403` (a typed refusal under a bad-secret configuration). A branch's `config:` is inherited by its before/after operations and passed to the playbook as the `config` input. The preflight refuses a run that names a configuration flagged default alongside another default (`INTEGRATION-13`).
  - Typed refusals: `expect_error` may be a mapping of `status`, `code` and/or `contains`, all of which must match; `status` is the HTTP status of the error only, never a number in its message. The older string and `true` forms still pass and are reported as untyped (`error_match: "untyped"`, listed in the output).
  - `answers:` keys may be `"re:<pattern>"` to match a prompt title by regular expression.
  - `expect_not_steps:` on a branch fails when one of the named steps ran in the run or its child runs.
  - Transport retries: a `ConnectionError` or `ReadTimeout` on an operation is retried on the same client with a short backoff, at most `transport_retries` times. The default is 2, or 0 for an operation whose name starts with a write verb (`create_`, `delete_`, `run_`…). Other errors are not retried.
- `ManualInputAPI.pending_for_pk(run_pk)` lists the prompts one run is paused on, by its primary key.

### Fixed
- `playbooks.run_and_wait(answers=...)` never answered a prompt raised by a child run: the auto-answer looked up a child through its task id, which a child does not have, and a parent paused on an unlisted prompt hid the child entirely. It now walks the whole run tree.
- `set_default_configuration(connector, config_id)` with a configuration UUID raised `ConnectorConfigNotFoundError` on any connector that already had configurations, because the positional id was resolved as a name. It now matches the id against the connector's configurations first.
- The configuration PUT's `connector_version` comes from the install the record belongs to. It used to fall back to the newest installed version, which mislabels an older version's configuration when two versions are installed.
- `ai.start_alert_investigation()` works again when given a record reference, and now also accepts a typed `Alert`: the batch-4 typing made `client.alerts.get()` return the `Alert` model, which leaked through `_fetch_alert`, so the triage POST carried the model instead of the alert JSON and the task-id link-back could not read the record's uuid. Both paths unwrap to the wire dict (`to_dict(exclude_none=True)`) before the POST.
- `Query.page(n)` reached the wire: `_page` was set and never read, so the documented `records("alerts").filter(Query().limit(30).page(2))` pagination silently returned page 1. `records.query()` / `records.filter()` now send the query's page as the `$page` param; an explicit `page=` argument there still wins, and `iterate()` keeps walking pages itself (a `.page(n)` on the query no longer pins the stream).
- `bulk_upsert(parse=True)` no longer reports an all-success batch as zero succeeded. FortiSOAR answers a bare `hydra:Collection` (no `success`/`failure` keys) when every row lands, and unlike `bulk_insert`, `bulk_upsert` did not normalize that shape: rows were created on the box but `.succeeded` came back empty, so a caller's follow-up cleanup missed them. Both methods normalize now.

## [0.36.1] - 2026-11-28

### Fixed
- `connectors.install_from_dir()` and `pack_connector()` leave out the dev-only folders the ConnectorsV2 `package.sh` leaves out: a root-level `reference/`, `scripts/`, `tools/`, `fixtures/` and `mocks/`, plus top-level `README.md` and `release_notes.md`, and `playbooks/*.yaml` / `playbooks/*.py` sources. A bundled `reference/stock-*/info.json` made the importer reject the install with the misleading "Connector with same name is already active." `pyfsr connector deploy` (`package_connector`) gets the same exclusions. Folders of the same name nested inside the package are still shipped.

## [0.36.0] - 2026-11-27

### Fixed
- `connectors.install_from_file(path, replace=True)` checks the bundle against the importer's blocking rules (for example an operation description over 1000 characters) before any server call. The server removes the active connector and its configurations before it validates a replace upload, so a bundle it rejects used to leave the connector gone behind a catch-all "Connector with same name is already active." Such a bundle now raises `ConnectorPackageError` and the box is untouched. Applies with the default `on_existing_version` and with `"allow"`.

### Changed
- `workflow_collections.deploy()` and `import_export()` no longer drop connector step parameters named `id` (or `createDate`, `modifyDate`, `@context`, `deletedAt`, `importedBy`). The identity and audit strip now applies to the collection, workflow and step records only; a step's `arguments` (its parameters) is copied through unchanged.
- `playbooks.execution_history()` now includes async sub-playbook runs by default (`top_level_only=True` restores the old top-level-only list). A playbook that only ever runs as a child (a poll loop, a render helper) used to look as if it had never run; `last_run()` follows the same default.
- `playbooks.search_executions()` now also searches the archived (historical) run table by default (`include_historical=False` restores the live-only listing). `log_list` alone returned nothing for runs the platform had already archived.
- A write refused as "module is not team-ownable" refetches the cached schema once before refusing, so a module made ownable by another process is no longer refused from a stale disk cache.

### Added
- `client.multitenancy.add_shared_tenant(name, owners=...)`: creates a shared tenant (a tenant on the manager itself, no tenant node) with `POST /api/3/tenants` and `isDedicated: false`, as Multi Tenancy > Tenants > Add > Shared does. Live-verified: the server generates the `tenantId`, and only the owner team (or its parent teams) can read the tenant.

## [0.35.0] - 2026-11-20

### Added
- `pyfsr instances add [alias]`: register a box under an alias, guided. It asks for what is missing (URL, API key or username and password, whether to verify TLS), connects and makes an authenticated read before saving, and saves nothing if that fails. The secret goes to a 0600 `<alias>.env` beside the registry and `instances.toml` only points at it, so a coding agent's MCP config needs no `FSR_*` values. Works for FortiSOC with an API key. Secrets are prompted without echo, read from `$FSR_API_KEY` / `$FSR_PASSWORD`, or piped on stdin, never taken as arguments. `--env-file` registers an env file you already have; `--default`, `--insecure`, `--no-check`, `--no-input` and `--config` as named.
- `client.ai.investigation_report(task_id)` returns an `InvestigationReport`: status, verdict, confidence, the tool calls (traces on 8.0.1+, `llm_activity_logs` on 8.0.0), and the run's LLM-span health (count, tokens, models, failed spans; from the `LLM` trace spans on 8.0.1+, else `llm_activity_logs`). On 8.0.0 the trace records only LLM-selected calls, so playbook hunts and MCP calls made by code-driven specialists can be missing; 8.0.1+ traces record every call with its agent and server.
- `appliance.ai.allowed_tools(agent)` and `appliance.ai.allow_mcp_tools(agent, mcp_uuid, tools, restart=, yes=)`: read and extend an agent's MCP tool allow-list in `/opt/fsr-ai/ai-agents/<agent>/config/memory.yaml`. Binding an MCP server to an agent over REST is not enough; an agent never calls a server that is missing from this file, and the investigation completes without saying so. Idempotent, only ever adds tools, keeps a one-time `.orig` backup. Live-verified on 8.0.0 and 8.0.1.


## [0.34.1] - 2026-11-18

### Fixed

- **`multitenancy.configure_master` now sends the UI's body**, the only one that connects on 8.0.1: the fixed
  `Master` router/agent uuids (the same on every tenant, not derived), router status `Not Configured`, the agent's
  `router` as the bare uuid, owners as full team objects, `role: "master"`, and the `Master` tenant inline, which is
  then activated. The earlier body was accepted but the tenant's routing agent never connected (`ACCESS_REFUSED`).
  `role` is now a plain string defaulting to `"master"`.
- A tenant node's `Master` agent, router and tenant are hidden from the list endpoints. `status("Master")` and the
  leftover check in `configure_master` now find them through the query API, so `replace_leftover=True` also
  replaces records the UI made (random uuids) and the `Master` tenant, deleting agents before routers before tenants.
- `delete_tenant` uses the UI's bulk route (`DELETE /api/3/delete/tenants`), which also removes the tenant's
  message-exchange vhost on the masters (the per-row delete left it behind); it falls back to the per-row delete if
  the tenant is still listed (API-key auth), and no longer fails when the master removes the agent itself first.
- `add_dedicated_tenant` sends the UI's bodies: owners as full team objects, `agentType` as the bare uuid, `authType`
  as the picklist object, and `tenants` as a single IRI.

### Added

- `multitenancy.remove_master()` detaches a tenant node: deletes its `Master` agent, router and tenant record.

### Changed

- **Widgets bundled into a pack are always in the ready (published) form.**
  `Pack.add_installer("widgets", ...)` (and so `pyfsr pack add-widget` and the dashboard
  export) now writes the widget with plain `Ctrl` controller names and
  `development: false` via the new `pyfsr.widget_dev.to_published_form()`. A
  development-form package (`DevCtrl`, `development: true`) imports as a draft that must
  be published by hand; the published form imports live. The caller's source tgz is not
  modified.
- The bundled-widget bootstrap check (`WidgetWontBootstrap`) follows the package's
  `development` flag: `DevCtrl` names for a development package, `Ctrl` for a published one.

## [0.34.0] - 2026-11-18

### Added

- **Master -> tenant playbooks** on `client.multitenancy`: `push_playbooks(collections,
  tenants, replace=True)` (Tenant Manager > Push Playbooks; the push also creates the
  playbook alias), `playbook_alias(name)` (uuid + mapped tenants, the
  `playbook_alias_id` a Trigger Tenant Playbook step takes) and `tenant_id(name)`.
  Example: `examples/multitenancy_remote_playbook.py` with the two playbooks in
  `examples/playbooks/mt_health/`.

- **`client.multitenancy`** wraps dedicated-tenant setup: on the master,
  `add_dedicated_tenant`, `wait_for_health`, `export_config`, `encryption_key`,
  `delete_tenant`; on the tenant, `configure_master` (leftover-router detection,
  `replace_leftover=True` to clear it) and `status`. `export_config` returns a dict
  whose repr masks secrets.
- **`examples/relicense_from_fortiflex.py`** licenses (or re-licenses) a FortiSOAR
  from FortiFlex, unifying pyfortiflex and pyfsr: the login acts as the license
  oracle, `pyfortiflex.mint_token` allocates the owner's entitlement and mints the
  single-use token, pyfsr redeems it on the unauthenticated license API
  (`system.deploy_flex_license`), and the result is proven by a real login whose
  license details show the redeemed serial (`get_status` can read `finished` left
  over from a previous deployment). Reports the per-device FortiAI token pool,
  which is keyed to the license serial and can lag the deployment by minutes.

### Changed

- `pyfsr[playbooks]` now needs `fsr_playbooks>=0.12.1,<0.13` for the playbook-level
  `remote_executable` flag.

### Fixed

- `pyfsr appliance es health|shards` called Elasticsearch over http; 8.x appliances
  serve it only over TLS, so every call got an empty reply. They now use https
  (live-verified on 8.0.1).
- The device UUID (the DB/ES password) is read with sudo when the SSH login cannot
  read `/home/csadmin/device_uuid` (e.g. `admin`), before falling back to
  `csadm license --get-device-uuid`, which can return a drifted UUID that the
  databases reject.

## [0.33.0] - 2026-11-09

### Added

- **`pyfsr appliance doctor`** checks the SSH path one read-only step at a time
  (configuration, reach host, ssh login, FortiSOAR appliance, sudo, csadm), stops at
  the first failure and says what to fix. `--json` for scripts; exits 1 on a failure.
- **SSH debug logging**, off by default: `--debug` on any appliance verb,
  `PYFSR_SSH_DEBUG=1`, or `debug = true` (or `PYFSR_SSH_DEBUG=1` in the `env_file`) in
  an instance's `[appliance]` subtable. Each command is logged to stderr with its
  exit code, time, stderr tail and reason, and ssh reports its own connection steps.
- **Failures say why**: `CommandResult.diagnosis` names the cause when it is SSH or
  sudo rather than the command (host does not resolve, port refused, unreachable,
  host key changed, login rejected, sudo password rejected, sudo not allowed), and
  `check()` and the device-UUID error lead with it.

### Changed

- **Playbook compiles warm only what the playbook uses** (requires
  `fsr_playbooks>=0.11`): `compile_playbook_yaml(text, client=...)` warms the
  connectors, modules and picklists that playbook refers to through the library's
  per-box catalog; a failed compile retries once after a full warm, and a warm the
  library cannot complete falls back to pyfsr's section warm. One catalog file per
  box whatever the URL spelling. On soar-ga a first compile went from 81 HTTP calls
  to 19, and a repeat inside the recheck window makes none.
- **Bulk writes and the pre-write check**: with `parse=True`, `bulk_upsert` /
  `bulk_insert` list a row the schema check refuses as a failed row (input index and
  reason) and still send the rest; server failure indexes map back to the caller's
  rows. Without `parse` a refusal raises.

### Fixed

- Environment values passed to an appliance command (database passwords) are masked
  in `CommandResult.argv` and in error messages; they were echoed for sudo commands.
  The device UUID (the DB/ES password) and the SSH/sudo passwords are always masked,
  and the ES checks send the elastic credentials as a curl config on stdin instead
  of `-u` in the command line.
- A `model_metadatas` member with no field list no longer becomes a schema with zero
  fields (which refused every field).
- Replay/demo clients keep schemas in memory only and never read or clear the
  user's schema cache.
- The section warm force-refreshes picklists when that section is due, and an
  `fsr_playbooks` without agent warming is reported as unsupported, not as a failure.

- **Connector configuration owner teams can no longer silently go public**:
  the appliance accepts bare uuids in `teams` on `PUT /api/integration/configuration/`
  but stores `[]`. `update_configuration` / `upsert_configuration` now accept
  names, uuids, IRIs or team records, always send `/api/3/teams/<uuid>` IRIs,
  refuse `teams=[]` on a private configuration unless `allow_public=True`, and
  raise if the saved teams differ from what was sent. `set_default_configuration`
  re-sends the row's owner teams.

### Added

- **Content Hub updates**: `client.content_hub.updates(types=None)` lists installed
  solution packs, connectors and widgets with a newer version, using the Content
  Hub page's *Update available* filter (development connectors excluded unless
  `include_development=True`). `update(name_or_label)` applies one the way the
  *Update* button does (`POST /api/3/solutionpacks/update`) and waits for the
  import job; it refuses while a module publish is running and for a pack whose
  update needs a newer FortiSOAR (compared as real versions, not the GUI's
  digit concatenation). No backup is taken; for a connector the result reports its configuration
  count before and after and says so if the update dropped any. Refusals from the
  Content Hub service ("Content not available", premium, not allowed) are
  reported as `unavailable` with a plain explanation. `update_all()` applies everything
  in order: packs (each after the packs it depends on), then connectors, then
  widgets, re-reading the list after the packs so bundled items are not updated
  twice; `dry_run=True` returns the plan. Strictly one install at a time: each
  update first waits for any import already running on the box (GUI, Import
  Wizard, another session; `running_installs()`), then waits for its own job;
  `update_all` rejects `wait=False` and stops if a job is still running at its
  timeout instead of starting the next. `types` takes one or several of
  `solutionpack`/`connector`/`widget` (CLI: repeat `--type`). New CLI: `pyfsr hub updates` and
  `pyfsr hub update NAME... | --all [--type ...] [--dry-run] [--yes]`.
- **Live schema cache and one pre-write check** (`pyfsr.schema`, `client.schema`):
  every record write is checked against the module's *published* schema before
  anything is sent, and all problems are reported at once: `owners` on a module
  that is not team-ownable (FortiSOAR answers 200 and drops it, which reads like
  a permission problem), unknown fields, required fields on create, max length,
  read-only fields, picklist values not in the list (with the valid ones), and
  relationship IRIs pointing at the wrong module, plus the existing value rules.
  Schemas are fetched one module at a time (~0.3s vs ~2.3s for the whole
  catalog) and cached in memory and on disk per instance
  (`~/.cache/pyfsr/schema/`, `PYFSR_SCHEMA_TTL`, default 600s), so a loop of
  creates or separate processes fetch once. The cache is cleared after every
  publish, when switching to another instance (that box is cleared and
  re-warmed), and refetched once when a cached schema doesn't know a field or
  picklist value. `ModuleSchema.record_model()` builds a pydantic model of the
  module as it exists on the box. New CLI: `pyfsr schema show|warm|check|status|clear`.
  `scripts/bench_schema.py` measures it against the old full-catalog fetch,
  including switching between two instances.
- **Faster `modules.describe`**: fetches only the requested module instead of
  every module's metadata.
- **Content Hub install refuses a pack that bundles connectors/widgets**:
  `solution_packs.install_from_file` raises `BundledInstallersSkipped` before
  uploading, listing each bundled installer it would skip and pointing to
  `client.import_config.import_file(path)` (the Import Wizard). `force=True`
  installs without them.
- **Export every widget a dashboard needs**: `client.widgets.export_dashboard(uuid, dest_dir)`
  and `pyfsr widget export-dashboard <uuid> <dir>`. Exports each widget the
  dashboard places, then scans each archive's code for widgets it loads at
  runtime (e.g. FortiGuard Threat Landscape renders `killchainphases` inside
  itself) and exports those too. Also reports the installed connectors the
  widgets call, widgets the box is missing, and version mismatches. Pure
  scanners `dashboard_widget_refs` / `widget_code_refs` live in `widget_dev`.
  It also finds widgets that provide a custom element another widget uses: the
  platform loads every installed widget's scripts globally, so FortiGuard
  Threat Analytics renders `<progress-card-component>` from the `utilities`
  widget without naming it. The other installed widgets are exported one at a
  time to find the one that registers each such component; any left unfound
  are reported in `unresolved_components` (CLI exits 1).
- **`pyfsr pack add-dashboard` bundles the dashboard's dependencies**: every
  widget it needs (nested included) and every installed connector those
  widgets call, as tgz installers. `--no-dependencies` keeps the old
  dashboard-only behavior; exits 1 when the box lacks a widget the dashboard places.
- **`pyfsr pack set-compat <versions...> --pack <dir>`** (`Pack.set_widget_compatibility`,
  `widget_dev.set_widget_compatibility`): rewrite `metadata.compatibility` in every
  bundled widget tgz, e.g. `7.6.0` so 8.0-tagged widgets install on 7.6.
- **Widget upload/deploy works with an API key** (FortiSOC tenants). The
  Content-Hub installer route answers an API key with 401, so an API-key client
  now uploads through `POST /api/3/widgets/import` (the Import Wizard's own
  route), which installs the widget live in one step; `deploy` then skips the
  publish. Live-verified with `pyfsr widget deploy` on a FortiSOC 7.6.6 tenant.
- **`import_file` re-versions bundled installers the box would skip**
  (`bump_existing=True`, default). The importer skips a tgz widget whose exact
  name+version is installed, and a tgz connector unless the pack's version beats
  the installed one with the dots dropped (`1.0.10` beats `1.1.0`). So a
  re-import of changed code at the same version used to keep the old code
  silently. Such a widget or connector now gets the next free patch version
  first, starting from the newest version on the box and skipping dotless
  collisions (`1.0.11` vs `10.1.1`). Widgets are rewritten with the widget
  harness's rules: `<name><digits>[Dev]Ctrl` / `edit<Name><digits>[Dev]Ctrl`
  in every case form (the `Dev` suffix kept as found), `<name>-X.Y.Z` paths and
  bare ids (extensions such as `.tgz` kept, which the harness regex dropped), and
  info.json. A controller check (the harness's `validateControllers`) refuses a
  re-versioned widget whose registrations still carry other digits. Every other
  JSON file in the zip that names `<name>-<old>`, such as a dashboard's widget
  type, follows. The source zip is not modified; `result.bumpedInstallers` lists
  what changed. New helpers in `widget_dev`: `rewrite_widget_text`,
  `rewrite_widget_version`, `rebundle_widget_with_version`, `next_free_version`,
  `widget_controller_problems`.
- **`import_file` retires superseded widget versions** (`retire_superseded=True`).
  After a bumped widget is confirmed installed, every other installed version of
  it is removed unless a dashboard still names it. Every installed version's
  scripts load on every page and register their directives/services globally,
  so the old copies kept running.
- **Widget compatibility fail-fast.** `widget_dev.widget_compatibility_error`
  mirrors the appliance's `WidgetController::checkCompatibilityVersion`: the
  **highest** version in `metadata.compatibility` must be >= 7.0.2 and <= the
  box's version, so `["8.0.0", "8.0.1"]` is refused by an 8.0.0 box (a list is
  not "any of these"). `widgets.upload` now raises `WidgetIncompatible` before
  sending, and `import_config.import_file` checks every bundled tgz widget
  before creating the job. Through the Import Wizard the appliance swallows the
  refusal and still reports "Import Complete".
- **`import_file` verifies bundled widgets landed.** With `verify=True` (the
  default), a tgz widget the job was told to install that is not on the box
  afterwards raises `WidgetNotInstalled`, naming it.

### Fixed

- **`pack_widget` creates a missing output folder** instead of failing to open the archive.
- **`Pack.sync_contents` widget claims.** `info.json` `contents.widgets` is now
  `{apiName, name: <title>}`; the bare `{name}` it wrote left the importer's
  widget list empty.

### Added (earlier)

- **`widget_dev.pack_widget` + `pyfsr widget pack DIR` + folder support in
  `widgets.upload` / `widgets.deploy` / `widgets.ensure_deployed`.** Bundles a
  widget source folder into a SOAR-importable ``.tgz`` the way the Content Hub
  ships them: one top-level ``<name>-<version>/`` directory (name+version from
  the folder's ``info.json``, not the folder's own name), the five required
  files validated up front (``info.json``, ``view.html``, ``edit.html``,
  ``view.controller.js``, ``edit.controller.js``), junk excluded, and every
  entry normalized to uid/gid 0. The exclusion list exists because the widget
  importer walks the extracted tree looking for ``info.json``: a stray macOS
  AppleDouble ``._<dir>/`` entry makes it resolve the wrong root and the upload
  fails with a 500 whose ``prod.log`` reads ``max(): Argument #1 ($value) must
  contain at least one element`` (live-verified on 8.0.0). ``deploy`` /
  ``ensure_deployed`` now take a widget folder or a ``.tgz`` interchangeably.

### Fixed

- **`connectors.export` + `pyfsr connector export NAME [DEST]`.** Downloads an
  installed connector's `.tgz` off the appliance -- the Connectors page
  *Download*, `GET /api/integration/connector/development/entity/{install_id}/export/?format=json`
  (the numeric id is the connector's integer install id, the same id the
  Connector Studio dev workspace uses). The response body is the raw gzip
  archive; the endpoint does not negotiate binary `Accept` values
  (`application/octet-stream` answers 406), so no `Accept` override is sent.
  The default destination is `<name>-<version-with-underscores>.tgz` in the
  current directory -- the one-dot filename `install_from_file` needs to
  re-install the bundle -- and a directory destination gets that name appended.
  Widget parity already existed (`client.widgets.export` / `pyfsr widget
  export`); note the box-exported connector archive is the *runtime-shaped*
  package (`.so` sets under `binaries/py<ver>/`, no `tests/`), which differs
  from the Content Hub distribution tgz for the same version.

### Fixed

- **`playbooks.wait_for_task` settles a run that ENDS in `finished with
  error`.** A run can wear that status while still executing (the
  `_TERMINAL_STATUSES` note records the 8.0.0 pass-through), but a run can
  also END in it -- live-caught on 8.0.1: a degradation-wrapped evidence run
  (offline collector, retrieval wrapped in its audit comment) completed in
  13s and sat at `finished with error` stably while the wait burned its
  whole 900s and raised "did not finish ... currently 'finished with
  error'". With `steps=True` and `detailed=True` the tree's content is
  observable, so the wait now settles on it: returns once every visible
  status (the run's, each child's, each step's) holds still for
  `_SETTLE_SECONDS` -- the tree-side stand-in for the run-table `modified`
  stamp `wait()` settles on, since `RunNode` carries none. A run genuinely
  still executing keeps flipping something observable, so the wait still
  never returns mid-flight; without both flags the old polling behavior
  stands.

- **`manual_input.pending_for_run` resolves the TOP-LEVEL run, not the child.**
  Child playbook runs share their parent's task_id and the workflow log lists
  newest-first, so resolving with `log_list(limit=1)` picked the child's pk
  whenever the trigger's run had referenced children -- the run-scoped
  ``workflow`` filter then read the child's (empty) queue and the parent's
  paused manual-input/approval gate never surfaced. The resolver now pulls
  enough rows and takes the row with no ``parent_wf`` (the discrimination the
  playbooks-side task->pk mapping already uses). Live-caught on 8.0.1: a
  workflow_reference child sorted first, its pk was resolved, and a 180s
  gate poll timed out while the parent's approval sat pending.

- **`connectors.find_sample_ingestion_collection` disambiguates sibling sample
  collections by content.** A connector release that ships an operational
  companion collection (``Sample - <Label> Use Cases - <version>``) puts TWO
  sample-named collections in the list -- both embed the same label and version
  suffix, and the locator returned whichever the listing served first
  (live-caught on 8.0.1: it settled on the Use Cases companion, which has no
  fetch-tagged playbook to clone, so ``ensure_ingestion``/``data_ingest_wizard``
  could not proceed). Among label+version-matching candidates the one whose
  playbooks carry the ingestion tags -- the deliberate reason the companion
  collection is shipped without them -- now wins; with no content match the
  first name match still does.

- **`connectors.ensure_ingestion` hydrates the get-path result.** When ingestion
  already exists, the returned `IngestionSetupResult` carried
  `collection_name=None` and `version=None` -- dead fields on exactly the path
  a verification script prints (live-observed while driving a deployed
  ingestion chain: the "already configured" result printed its collection as
  None). The uuid convention was already right (the per-config collection's
  uuid IS the config_id, how the UI locates a configuration's ingestion
  playbooks); the name now reads off that collection's record and the version
  off the installed connector.

- **`models.Workflow.lastModifyDate` accepts fractional epochs.** The workflow
  listing can return the last-modify stamp with a fractional part
  (live-observed via `playbooks.get_definition` on 8.0.1: the float failed the
  field's `int` annotation and raised a pydantic `ValidationError` on every
  definition read). The field now mirrors its epoch siblings
  `createDate`/`modifyDate`, which are already `float`; whole-second ints still
  validate.

### Changed

- **`playbooks.trigger_action` documents two live-observed 8.0.1 facts.** The
  action route refuses a body without `__uuid` (`playbook_uuid`) --
  `Workflow UUID Not Found In Request` -- so pass it whenever the playbook is
  known. And `env` keys merged into the body do NOT populate `vars.request`,
  so wizard-preview conditions (`vars.request.env_setup`) cannot be entered
  through this route -- only the UI's own delivery reaches those branches.

- **`playbooks.search_executions` documents a live-observed 8.0.1 gap.** The
  underlying `log_list` route returned no rows for a playbook whose every run
  had been archived to the historical run table, while
  `execution_history`/`last_run` (which merge the live and historical run
  tables through `/api/wf/api/workflows/`) saw them. The docstring now points
  exhaustive listings at those.

### Added

- **`validate_connector_source` names the importer's 1000-character
  operation-description cap.** Over the cap the importer's serializer rejects
  the WHOLE package upload -- and reports it only as the meaningless
  "Connector with same name is already active.", because the import pipeline's
  own formatting of the DRF ValidationError crashes first
  (`ValueError: cannot switch from manual field specification to automatic
  field numbering` wrapping `Ensure this field has no more than 1000
  characters`; live-established on 8.0.1, `connectors.log`). The new blocking
  check names the operation and its length before the upload. Parameter-level
  strings on the same path are NOT capped -- stock connectors ship
  ~3000-character parameter tooltips and import fine.

## [0.32.0] - 2026-11-02

pyfsr now refuses values and requests that FortiSOAR accepts and then mishandles.
Each rule below was observed on a live 8.0.1 appliance; the opt-in integration
tests under `tests/integration/` reproduce them.

### Changed

- **`connectors.install_from_file` no longer reinstalls the same version in place by default.**
  Reinstalling a connector at an installed version leaves the integrations workers
  serving the old code: minutes later most calls still ran it, and uninstalling
  first did not help. A new version takes effect on the first call. The new
  `on_existing_version` argument (also on `install_from_dir`) defaults to
  `"bump_patch"`: a copy of the bundle is installed with the patch version bumped,
  and the result carries `bumped`. `"error"` refuses; `"allow"` keeps the old
  behaviour (follow it with `republish()`). `deploy_connector` can now bump a
  prebuilt `.tgz` too.
- **Record writes refuse a field the module does not have.** FortiSOAR answers
  200 and drops the key, so a misspelt field (`descriptoin`) looked written.
  `RecordSet.create`/`update`/`upsert`/bulk writes raise `ValidationError`
  naming the field and the closest real one. System keys (`uuid`, `recordTags`,
  `owners`, `@`/`__` keys) pass.
- **`users.create` checks the password before creating anything.** das sets the
  password after the People record exists, so a password it refused left an
  account that could not log in. Needs a capital letter and one of `~!@#$%^&*|?_-`.
- **Audit date filters reject what they cannot read.** An epoch passed as a
  string reached the API as no filter at all, so a "since" query returned the
  whole history. Digit strings are now parsed, a date without a zone is UTC, and
  anything else raises `ValueError`.
- **`schedules.audit` no longer reports a new schedule as broken.** It adds
  `pending` and `first_fire_due` (from the cron, plus the time beat takes to
  record a fire), counts a run as a fire, and ignores runs of the target playbook
  from before the schedule existed.

### Added

- `pyfsr.field_values` (`check_value`, `check_record`, `unknown_fields_problem`):
  values FortiSOAR would corrupt are converted (ISO dates and epoch milliseconds to
  epoch seconds, `"yes"`/`"no"` to booleans) or refused (a 64-bit integer, which
  answers 500; a malformed IP, email, URL or JSON value, which is stored as given).
  `RecordSet.prepare_values` runs them before every write; `last_conversions` lists
  what changed.
- `RecordSet.verify_write`, `where_body` (predicate strings such as
  `"status=Open"`, lowered to `status.itemValue` because a bare picklist `eq`
  matches nothing) and `restore_if_deleted`.
- `pyfsr.predicate` (`parse_predicate`, `parse_sort`).
- `query_models.check_filter_body`: query bodies missing a `field` or `logic`
  (silently dropped by the box, so they returned every record) or using an
  unknown operator (500) are fixed or refused before sending.
- `ModulesAdminAPI.field_from_spec` / `fields_from_specs`: build fields from
  simple specs (`{"name", "type": "string"|"date"|"picklist", "picklist": [...]}`),
  creating the picklist from its values.
- `users.identify()` (works under a JWT or an API key), `users.generate_password()`
  and `password_problem()`.
- `schedules.next_fire(cron, after)`.

### Fixed

- **A field's default length rule broke every non-text field.** `maxlength`
  10485760 added a string rule, so date, integer and checkbox fields refused
  every value. The default is now 10485761, the platform's "no limit", and a
  length rule on a non-string field is refused.
- **Datetime fields store epoch seconds,** not milliseconds (milliseconds landed
  in 2008); the docs and checks say so.
- **A picklist field whose list name was a list** made every publish on the box
  fail; it is refused before staging.
- **`create_module` refuses a module whose delete has not been published**,
  which made every later publish fail on duplicate keys.
- **`roles.grant_module_permissions` finds a module published after the client
  first listed modules** (the list was cached for the client's life).

## [0.31.1] - 2026-10-30

### Fixed

- **`upsert_playbooks` restores soft-deleted steps and routes instead of colliding on them.**
  Deleting a playbook leaves its deterministic step uuids (notably the trigger step) in the
  recycle bin, where a plain GET 404s. Shipping the playbook again treated them as new and
  POSTed a duplicate uuid, so the publish failed. They are now restored (`deletedAt` cleared)
  and adopted in place, like a soft-deleted playbook already was.

## [0.30.1] - 2026-10-27

### Added

- **Content Hub install (solution pack and connector) now requires a JWT.**
  The async connector-import step forwards the caller's credential to the
  integrations service as a `Bearer` token; an API-key (HMAC) session is not a
  JWT, so the import never runs and the install job sits at `Draft` with no
  error. `SolutionPacksAPI.install`, `ConnectorsAPI.install`,
  `install_from_file` and `install_from_dir` now raise a clear
  `UnsupportedAuthOperationError` up front when called on an API-key client,
  instead of stalling silently. Reads and search on solution packs and connectors are
  unaffected. Use a username/password (JWT) client to install. Live-verified on
  8.0.1.

## [0.30.0] - 2026-10-27

### Added

- **Global search results are hydrated into typed records by default.**
  `client.search("malware", index=["alerts"])` now returns a
  `GlobalSearchResult`: iterate it for typed `BaseRecord` objects
  (picklist fields resolved to friendly values), `.total` for the match
  count across all pages, `.hits` for the raw Elasticsearch hits,
  `.skipped`/`raw` for the full fidelity. Each hit's `_source['@id']`
  (the only reliable handle -- the `_source` projection varies between
  calls) is fetched concurrently via `RecordSet.get_many` (ordered,
  bounded thread pool); a hit whose record no longer resolves (deleted
  since indexing, or not permission-visible) is dropped from `.records`
  but stays in `.hits` instead of failing the search. Pass
  `hydrate=False` for the previous behavior -- the raw measured wire
  dict `{totalItems, results, context_code}`. Live-verified on 8.0.0:
  typed hydration with friendly picklists, mixed `Alert`/`Workflow`
  types from a multi-index search, stale-hit skip, and warm-pool timing
  (6 records in 0.55s pooled vs 1.58s serial; the first
  picklist-resolving read in a process warms the picklist catalog once).

### Changed

- **`SearchAPI` is callable and a missing `index` fails with a helpful
  error.** `client.search("malware", index=["alerts"])` works without the
  `.search` stutter, and omitting `index` raises a `ValueError` that
  explains what an index is (module api names, the same ones
  `client.records` takes) before the request is sent, instead of the
  server's cryptic multi-line 400.

## [0.29.0] - 2026-10-26

### Changed

- **`ApiKeysAPI.create`/`update` and `AIApi.import_agent` now require JWT.**
  Wire-verified under a real API key (admin-equivalent grants included):
  `POST`/`PUT /api/3/api_keys` answer 403 Access Denied, and
  `POST /ai/agent/import` answers 401 (same as a bogus credential). Both now
  fail fast client-side with `UnsupportedAuthOperationError` instead of
  forwarding the request. `ApiKeysAPI.delete` stays unguarded -- the probe can
  only show auth passing (404 from the handler on a bogus uuid), not whether a
  real deletion is RBAC-allowed.

### Changed

- **`UsersAPI.create` warns when no team is given.** das saves a teamless
  People record with `teams: []` (the wire does not require a team), but the
  UI's Add User wizard requires one and team-scoped RBAC may leave a teamless
  user unable to see or own records. The warning fires before any mutation and
  lists the tenant's available team names so the caller can add `teams=[...]`
  to the call (live-verified: team assignment accepts UUID, IRI and name forms
  and sticks in all three; a teamless user on 8.0.0 still logs in and sees
  role-visible records). Passing the legacy `team_uuids=` suppresses the
  warning. `teams` stays optional -- no silent default team is ever invented.

## [0.28.0]

### Changed

- **API-key clients now service the bulk routes.** `/api/3/{bulkupsert,insert,update,delete}/*`
  reject API-key auth on 8.0.0/8.0.1 with a misleading "Invalid credentials." 500
  (product bug). `FortiSOAR.request()` no longer fails these for an API-key
  client -- it transparently decomposes each batch into the single-record routes
  the key can use (`bulkupsert` -> per-row natural-key `POST /api/3/upsert/<module>`;
  `insert` -> `POST /api/3/<module>`; `update` -> `PUT /api/3/<module>/<uuid>`;
  `delete` -> `DELETE /api/3/<module>/<uuid>`; `bulkupsert/workflows` routes
  through `playbooks.upsert_playbooks` because nested step/route children break a
  naive upsert) and rebuilds the same `{"success": [...], "failure": [...]}`
  envelope. A JWT client still hits the real bulk route unchanged. This makes
  `records.bulk_upsert`, `create_playbooks`, `bulk_upsert_templates`,
  `modules_admin.create_view_templates` and full `provision_module` work under an
  API key (live-verified end-to-end on 8.0.0-6034). The `@requires_jwt(BULKUPSERT)`
  guards on `create_playbooks` / `bulk_upsert_templates` are dropped.

## [0.27.0]

### Changed

- **The agent layer moved to `fsr-agentic-toolkit`.** `pyfsr-mcp` is now a thin
  shim that hands off to the toolkit's MCP server.
- `modules_admin.publish()` waits out a publish already in flight and reports progress.
- `modules_admin` default plural no longer doubles a trailing `s`.
- An explicit `FSR_BASE_URL` beats the implicit `~/.pyfsr/instances.toml`.

### Security

- Deploy adopts only the auto-generated import stub; packaging never ships secrets.

### Fixed

- **`ai.delete_mcp_tools()` takes plain strings.** The wire validates
  `DELETE /mcp/tools/delete` as a JSON array of strings; the previously
  documented `[{"uuid": .., "name": ..}]` object shape answers
  `422 Input should be a valid string` (live-verified on 8.0.0-6034).
  On 8.0.0 the delete itself is a no-op (every string tried answers 204
  but leaves the tool catalog unchanged) -- the docstring now says so and
  points at `update_connector_mcp_server_tools()` (whose PUT does apply).
- **`playbooks.retry()` now uses GET.** The API guide documents POST, but 8.0.0
  answers 405 `Method "POST" not allowed.`; the working verb is GET and the
  response is a queue acknowledgement -- `{"task_id": "...", "result": "workflow
  retry queued"}` -- not the `{"status": "started"}` the doctest claimed.
  Live-verified on 8.0.0-6034.
- **`playbooks.resume()` sends `user`.** `wfinput_resume` 500s (HTML) on 8.0.0
  when the body carries no `user` people-IRI. `resume()` now accepts `user=`
  and resolves one automatically when omitted (prefers an admin, else the first
  people record) -- the same recipe `manual_input.resume()` already used, now
  shared via `pyfsr.api._people.resolve_user_iri()`. Live-verified: the
  no-user body 500s, the auto-resolved body answers
  `"Awaiting Playbook resumed successfully."`.
- **`agents.upgrade_connector()` / `agents.uninstall_connector()` send
  `rpm_full_name`.** On 8.0.0 the route rejects the old `{name, version,
  agent_id}` body with 400 `Invalid Input :: No connector rpm name ... was
  provided`. Both methods take `rpm_full_name=` now and default to
  `{name}-{version}.rpm`. Both proxy over SME and only complete against a
  **connected** agent -- a disconnected one answers a bare 500.
  Live-verified on 8.0.0-6034 (validation passes; disconnected proxy 500s).

### Changed

- **Docstring accuracy for the agent surface.** `agents.heartbeat()`: the key
  is the agent record's 32-hex `agentId` (the record uuid answers 500), and the
  200 body is the queued health-check request row
  (`{id, action: "health-check", remote_status: {status: "in-progress"}, ...}`)
  -- there is no top-level `"status": "alive"`. `agents.install_connector()`:
  the 8.0.0 response is
  `{"remote_status": {"status": "awaiting"}, "message": "Installing connector ..."}`,
  and the queue row is an upsert keyed on (connector, version, agent), so
  re-posting the same triple does not accumulate rows.
- **`manual_input.pending_for_run(task_id, wait=)`** absorbs the run-registration
  race: a run shows up in the log store a beat after `trigger()` returns
  (measured up to ~10s on 8.0.0), and the previous single-shot lookup answered
  an empty list that read as "no pending inputs". `wait=15` is the recommended
  value right after a trigger; the default `0` keeps the old behaviour.

## [0.26.0] - 2026-10-20

### Added

- **`run_and_wait(env=...)`** -- trigger values as top-level body keys, the shape
  that populates `vars.input.params.<name>` for a playbook whose start step declares
  `inputVariables` (the shape the UI Execute dialog produces). The `inputs=` parameter
  lands as `vars.inputs` and does not bind those playbooks; both parameters' docstrings
  now say so. Live-verified on 8.0.0: with `env=`, `vars.input.params.hostname` carried
  the passed value; with `inputs=`, `vars.input.params.hostname` stayed null while
  `vars.inputs.hostname` held it.
- **Team hierarchy writes: `teams.create/update(parents=, children=, siblings=)`, `teams.add_parents()`
  and `teams.hierarchy()`.** Names, uuids or IRIs. A parent team's members see and edit what its child
  teams own; child teams of one parent do not see each other. Live-verified on 8.0.0: with "SOC Team"
  as parent of per-student teams, the Playbook appliance can update a student's alert and instructors
  see students' Private connector configurations, while other students still get 403.
  `get_or_create(parents=)` adds a missing parent to an existing team.
- **`TeamRef` model; `Team.parents/children/siblings` typed** as `TeamRef | str` (expanded row or bare
  IRI), with `parent_names`/`child_names`/`sibling_names`. The `Team` docstring no longer claims a team
  carries only name/description. `ConnectorConfig.teams` is typed `list[str]` (owner team uuids).

- **`connectors.create_configuration(teams=...)`** (also `update_configuration` and
  `upsert_configuration`) -- owner teams by name, uuid or `/api/3/teams/<uuid>` IRI, which make a
  configuration *Private*: only those teams see it on the connector page and may run actions with it
  (others get `CS-INTEGRATION-5`). On an update, leaving `teams` out keeps the current owners; `[]`
  makes it public. Naming a team needs Security: Read, so the error says to pass a uuid when the
  user cannot list teams.

- **`search.query_related(collection, record_id, field, filters=..., logic="AND")`** -- query the
  records linked to one record (`POST /api/query/{collection}/{id}/{field}`, e.g. an alert's
  `indicators`). The server needs both `logic` and `filters` in the body; an empty body is a 400.
  Live-verified on 8.0.0 and 8.0.1 with a JWT and with an API key.

- **`pyfsr connector icon <svg> --connector DIR`** (and `pyfsr.connector_icon.make_connector_icons`) -- build
  a connector's large (80x80) and small (32x32) icon PNGs from an SVG, e.g. one from icons.fortinet.com,
  laid out like the stock Fortinet connector icons. Draws the SVG with whichever of `rsvg-convert`,
  `cairosvg`, macOS Quick Look or headless Chrome is installed. The FORTINET wordmark is copied from the
  connector's existing icons (or `--wordmark-from DIR`), not bundled; `--no-wordmark` leaves it off.
  New `pyfsr[icons]` extra (Pillow).

- **`api_keys.grants(name)` / `api_keys.ensure_team(name, team="SOC Team")`** -- read a key's team and
  role *names* (the binding returns IRIs only with `$relationships=true`) and put it on a team without
  regenerating it.

- **`Agent.owners` and `agents.create(teams=..., ensure_team="SOC Team")`.** The agent model now has
  the `owners` (team) field. `create` checks the owners it gets back and, when the SOC Team is missing,
  deletes and recreates the record with it added (keeping the creator's teams): the appliance's message
  router reads the owners at creation, so adding the team later does not unstick a record. Verified
  live: a key on another team stuck at `Configuration In Progress`; `[SOC Team, <its team>]` configured.
  `teams=` sets the owners explicitly; `ensure_team=None` opts out.

### Changed
- **mcp 2.x only (`mcp>=2,<3`).** mcp 2.0 renamed the client transport
  (`streamablehttp_client` -> `streamable_http_client`, `httpx` -> `httpx2`, the caller now builds and
  closes the HTTP client, and the yield is `(read, write)` without the session-id callback) and the
  lowlevel server API (constructor `on_list_tools=`/`on_call_tool=` handlers taking
  `(context, params)` instead of the `@server.list_tools()` decorators; `Tool.input_schema` and
  `InitializeResult.server_info` are snake_case). `client.mcp` and `pyfsr.agent.mcp` are written
  against the 2.x APIs. The scheduled latest-deps CI run caught this the week mcp 2.x hit PyPI.
- **`api_keys.ensure_usable` prefers `SOC Team`** over "the first team on the box" when no `teams=` is
  given. Agent records are linked to the SOC Team and the appliance's message router configures them as
  its own user; an API key on any other team creates agents that stick at `Configuration In Progress`
  (the router logs `404 .../api/3/agents/<uuid>`), while the same call works with a username/password.
  It warns when `SOC Team` does not exist. Documented on `agents.create` and in the `api_keys` module docs.

### Fixed
- **API-key clients now fail fast on three more routes FortiSOAR refuses them on**, with an
  `UnsupportedAuthOperationError` that says to use a JWT client instead of the server's bare error.
  Each was measured on 8.0.0 and 8.0.1 with an API key that has the JWT user's roles and teams:
  - create/update of `people`, `appliances` and `api_keys` (`users.create/update`,
    `api_keys.create/update`, or any `POST`/`PUT` to those paths): the server answers 403 "Access
    Denied." whatever the key's role (`OPERATION_ACTOR_WRITE`, checked in `client.request`);
  - any direct `/ai/...` call, e.g. `ai.import_agent`: fsr-ai takes only a Bearer JWT or HMAC and
    answers 401 (`OPERATION_AI_DIRECT`);
  - config import (`import_config.import_file`, `dry_run`, `generate_options`, `trigger`): the job's
    options are never generated and the import never runs, the same product bug as export. API-key
    clients now list `OPERATION_CONFIG_IMPORT` as unsupported.
- **`search.run_persisted` / `system_queries.run` called a route that does not exist.**
  `POST /api/query/{collection}/{query_id}` 404s on 8.0.0 and 8.0.1. They now load the saved query
  (`/api/3/user_queries`, then `/api/3/system_queries`) and post its body to `POST
  /api/query/{collection}`, as the UI does. `limit`/`page` go out as `$limit`/`$page` (the server
  ignores them in the body); `orderby` replaces the stored `sort` (`$orderby` is ignored too).
- **`api_keys.ensure_usable` no longer logs "key ... has NO roles or teams bound".** The warning is
  for a bare `api_users.create`; `ensure_usable` binds the key straight after. New
  `api_users.create(warn_unbound=False)` turns it off.
- **Config export no longer polls forever.** `export_by_template_uuid` / `export_by_template_name` /
  `export_connector` / `export_record_data` gave up never: a job that fails or never starts left the
  caller spinning. The poll now raises `APIError` on the job's `errorMessage` and `TimeoutError` after
  600s, naming a job that never left 0%. Live-verified on 8.0.0: an API-key export job is created and
  never runs (the `requires_jwt` guard is right; its message now says so).
- **`client.ai.traces` on an appliance older than 8.0.1** said "Access Denied." (a permission error) for
  every call; the tracer store only exists from 8.0.1. It now raises `APIError("AI traces need FortiSOAR
  8.0.1+; this appliance is 8.0.0")`. Live-verified on 8.0.0.
- **Role and team IRIs** (`/api/3/roles/<uuid>`, `/api/3/teams/<uuid>`) are accepted wherever a role or team
  uuid or name is, as `api_keys.create` already documented. A person's `roles` / `teams` come back as IRIs, so
  passing them straight to `api_keys.ensure_usable(roles=..., teams=...)` raised "role not found" -- after it
  had already created the API-key user, leaving an unbound key behind.
- **`playbooks.trigger_by_name(name, deferred=True)`** on 8.0.0: the deferred route 404s for every
  endpoint name, before authentication (a bogus credential gets the same 404; the plain route answers the
  same name). The `ResourceNotFoundError` now says so and points at `deferred=False`. Live-verified on 8.0.0.
- **API-key guard covers the whole bulk family.** `/api/3/insert`, `/api/3/update` and `/api/3/delete`
  have bulkupsert's sub-request bug: every row fails with `Invalid credentials.` under an API key, while
  the single-record routes work. `records(...).bulk_insert`, `widgets.remove` and any raw call to those
  routes now raise `UnsupportedAuthOperationError` up front, as bulkupsert already did. Live-verified on
  8.0.0 and 8.0.1.

## [0.25.1] - 2026-10-14

### Added
- **`@requires_jwt` / `@jwt_only` / `ensure_jwt` (`pyfsr.auth.guards`) -- fail fast on
  JWT-only operations.** An API-key client now gets an `UnsupportedAuthOperationError`
  that names the method, the reason and the fix *before* any request is sent, instead of
  a 401/500 from deep in the product. Applied to everything under `/api/auth/*`
  (`system.cluster_health/license/license_identity/deploy_license`, `api_users`,
  `auth_config`), the config exports and `create_export_template`, and the `bulkupsert` callers
  (`playbooks.create_playbooks`, `view_templates.bulk_upsert_templates`).
- **`BaseAuth.OPERATION_FORWARDED_BEARER`** (unsupported for API-key and no-auth): fsr-ai's
  built-in `FSR`-auth MCP servers replay the *caller's JWT*, so an API key has nothing to
  forward. `ai.list_registered_tools` / `call_registered_tool` raise up front for such a
  server (a JWT client sends its own bearer; `token=` still overrides), and
  `ai.mcp_status()` warns when an API-key client sees their 401s, which are not real outages.
  The JWT is only ever sent to the appliance: the built-in servers' `localhost` URL is rewritten to the
  client's address (so they now work off-box), any other host is refused without an explicit `token=`, and
  the record's own `verify=False` is ignored while a JWT is attached.

## [0.25.0] - 2026-10-09

### Added
- **`system.license_identity()` -- durable appliance identity, typed.** Parses
  the license details (`GET /api/auth/license?param=license_details`) into a
  `LicenseIdentity` model: the per-appliance **license serial** (the one
  identity that survives URL / port / proxy changes -- exactly what
  provenance and drift tooling needs when a base_url comparison would read
  one box's two listeners as two different boxes), the cluster's primary
  `node_id`, edition, product name and build. Cluster-safe: prefers the
  primary-role node. The models reference page is regenerated to match.

### Fixed
- **`run_env()` / `run_failure()` / `child_runs()` / `step_status()` accept
  the `RunSummary` object `last_run()` returns.** Passing the summary back
  used to die with ``could not resolve a run pk from RunSummary(...)`` -- the
  model's ``str()`` looks like neither a pk nor an IRI -- forcing callers to
  remember ``.pk``. The run resolvers now unwrap ``pk`` / ``task_id`` / ``@id``
  from a ``RunSummary`` themselves.
- **`update_configuration` now documents that read-modify-write of secret
  fields is safe** (the appliance re-encrypts on save; ciphertext may differ,
  plaintext does not) -- and that *scrubbing* secrets to placeholders, the
  intuitive "safety" move, is what actually destroys live credentials. Same
  note added to `upsert_configuration`.
- **Config writes no longer silently drop unknown keys.** Three stacked
  silent-drops conspired to make a typo'd config field name an invisible
  no-op (seen live: a `verify: false` that persisted `true` - root cause was
  a mix-up between this connector's `verify` field and FortiSIEM's
  `verify_ssl`, and nothing anywhere said the key was being dropped):
  `_materialize_config` (the `autofill` step) *stripped* undeclared keys from
  the payload before validation ever saw them; `validate_config` classified
  unknowns without making them invalid; and the appliance itself drops
  undeclared keys on save. `_materialize_config` now passes unknown keys
  through verbatim, and every validated config write runs an unknown-key
  gate: keys no schema branch declares are **refused by default**
  (`ConfigValidationError` with a did-you-mean of the closest declared name,
  before any wire traffic); keys declared under inactive `onchange` branches
  (stale fields from before a select was switched) only warn, so
  read-modify-write of real rows keeps working. When nothing is refused at
  least a `UserWarning` is emitted. The stance is
  `refuse_unknown: bool | None = None` on `create_configuration`,
  `update_configuration`, and `upsert_configuration`: `None` defers to
  `validate` (default calls refuse; explicit `validate=False` keeps the
  legacy silent path untouched), while an explicit `True`/`False` implies
  `validate=True` (the gate needs the schema) and sets the policy. An empty
  or unreadable schema disables the gate rather than blocking the write.
- **`update_configuration` detects swapped positional args.** The signature
  is `(connector, config_id, config)`; passing the dict and the uuid the
  other way round previously failed with an opaque
  `'str' object has no attribute 'get'` deep in `_collect_field_problems`.
  It now raises a `TypeError` that names the likely swap before any wire
  traffic.

- **`upsert(..., key=...)` on an existing record no longer sends unresolved
  picklist values.** The find-then-update path passed `resolve_picklists=False`
  to the inner `update()` while `data` still held friendly values
  (`"High"`), so the PUT went over the wire unresolved and the box rejected
  it. The update now applies the same resolution the create path uses.

### Changed
- `examples/playbooks/contrib/` holds real copies of the contributed playbooks
  instead of links to other local projects, which did not resolve outside one
  machine.
- **`solution_packs.wait_for_install` drives an install job left in `Draft`**
  instead of waiting on a job that never started.
- **`exports`: a pack that bundles its own connector/widget tgz is told to
  use the Import Wizard** -- the flow that can actually stage the bundled
  binary, instead of a zip import that cannot.
- **`upsert_configuration` really updates a config on the appliance's own
  install** (the update path no longer duplicates on a same-name config).
- **Library: `scheduled-hunt-summarize-notify` counted zero forever.** The
  severity counts queried `vars.steps.<find_record step>.data | json_query`,
  but a find_record's output IS the bare list -- `.data` renders empty, so
  every count fired as 0 on every scheduled run. Fixed to query the step
  reference directly. Also, the platform-generated `dynamicallySelected`
  enumeration param (present on every live op, never in public RPM-derived
  packaged defs) is treated as catalog-cold offline -- a *different*
  unknown_param, a real typo, still fails hard.
- **`fsr_playbooks` pin widened to `<0.8`** -- the 0.7 series is verified
  compatible (compiler entry points unchanged).

## [0.24.0] - 2026-10-07

### Added
- **Reads speak friendly picklist names.** Picklist fields now resolve in both
  directions by default: `create`/`update`/`upsert` already mapped friendly
  values (`"High"`) to the IRIs the API stores on the way out; now every read
  (`get`, `get_many`, `list`, `search`, `query`/`filter`, `first`, `iterate`,
  and the record that comes back from a write) maps picklist values back to
  friendly values on the way in -- whether the box returns a bare IRI string
  or the expanded `{"itemValue": "High", ...}` object. `client.alerts` /
  `client.incidents` / `client.tasks` and the generic `client.records(module)`
  surface all behave the same. Pass `resolve_picklists=False` on any of them
  to keep the raw wire shape (the flag now governs both directions of a call).
  Records that carry no picklist values skip the module-metadata lookup
  entirely, so plain reads cost nothing extra.

## [0.23.1] - 2026-10-06

### Fixed
- **The source distribution builds again.** 0.23.0 was tagged but never reached
  PyPI: its sdist carried symlinks to absolute local paths under
  `examples/playbooks/contrib/`, which `python -m build` refuses to unpack.
  That folder is now left out of the sdist. 0.23.1 contains everything listed
  under 0.23.0.

## [0.23.0] - 2026-10-06 (not published)

### Fixed
- **Prompts with only buttons can be answered.** On a manual input with no
  fields (an approval, or a message with buttons), `manual_input.answer(value)`
  now presses the button that `value` names (label or index), as the
  `run_and_wait(answers=...)` docs already said. Before, it tried to put the
  value in a field and raised `ValueError`. `answers=` also takes
  `{"option": "<button>", "inputs": {...}}` to press a specific button and fill
  fields in one answer.
- **Updating an existing playbook with `playbooks.upsert_playbooks()` (and
  `workflow_collections.deploy()`) now changes its flow.** Before, new steps
  were created but never attached to the playbook, and routes were never
  written. The playbook kept running the old flow, the call still reported
  `updated`, and the next update failed with a 409 on the leftover step. The
  update now goes through the playbook itself, so new steps attach, routes
  are rewired, and removed steps and routes are deleted. Steps left over by
  the old behaviour are reused instead of re-created. The playbook is read
  back after the update, and an update that did not take effect raises
  `APIError` (`PlaybookUpdateMismatch`) instead of reporting success.
- **`deploy()` brings back a playbook or collection that is in the recycle
  bin.** It used to try to create it again and fail with a 400, 500 or 409.
- **`deploy()` creates a playbook even when an earlier copy left step rows
  behind.** Hard-deleting a collection while one of its playbooks is in the
  recycle bin removes the playbook but leaves its steps, and those steps
  blocked every new create with a uniqueness error. New playbooks are now
  created empty and then filled the same way an update is, so leftover steps
  are reused. This also means `deploy()` no longer uses `bulkupsert`, so it
  works with API-key auth.
- `deploy()` no longer reports an unchanged playbook as `changed`.
- `run_and_wait()`, `run_tree()` and `run_env()` given a task id now return the
  run that was triggered. When that playbook called a child playbook, they
  returned the child's run instead.

### Added
- `tests/integration/test_deploy_edge_cases_integration.py`: a live matrix of
  27 deploy cases (structure edits, decision and trigger changes, collection
  and recycle-bin states, leftovers, the safety guards). Each case deploys,
  checks the playbook's steps and routes, and runs it to check which steps
  execute.

## [0.22.0] - 2026-10-01

### Added
- **`client.playbooks.run_and_wait(..., answers={...})`** answers
  manual_input and approval prompts while it polls. A key can be the prompt's
  title (the step's `title:`) or an input variable name. Child runs are
  checked as well. The `pyfsr playbook` CLI also gains this support.
- **`connectors.uninstall(..., version=)`** removes one install when several
  versions of a connector are installed side by side. pyfsr refuses a name
  that matches more than one install.
- `examples/playbooks/all_step_types.yaml`: one playbook that uses every
  friendly step type.

### Changed
- When several versions of a connector are installed side by side, pyfsr uses
  the newest active one.
- Example files now have descriptive names, and the examples README is
  organized by task.
- The playbook authoring, discovery, YAML reference, connectors,
  module-admin and ai-agents guides are expanded. The ai-agents guide has a
  live-verified FortiSIEM MCP server example.

### Fixed
- A response from a third-party MCP server that wasn't wrapped in the
  standard envelope is no longer silently dropped.
- Pre-push hooks now run on every push (`always_run: true`). CI uses the
  locked ruff version.

## [0.21.0] - 2026-09-27

### Added
- **`client.ai.uninstall_agent(name)`** deletes an installed agent (record,
  config and files). fsr-ai answers 200 for an unknown name and deletes
  built-in agents unless a server setting blocks it, so pyfsr checks that the
  agent exists and refuses built-in agents unless `force=True`.
- **Investigation tool table:** `client.ai.investigation_tools()`,
  `set_investigation_tool()`, `remove_investigation_tool()`,
  `reset_investigation_tools()` and `DEFAULT_INVESTIGATION_TOOLS`.
  - The 8.0.1 planner writes one question per active row of this table before
    it picks agents, so a custom `Triage` agent only gets questions when a row
    names it.
  - The table is the Organization Context record `INFRA_INFO/TOOL_LIST`, which
    replaces the built-in rows. `set_investigation_tool` seeds it with them.
  - FortiSOAR re-indexes the record on create and update, and removes it from
    the index on delete (live-verified).
- **AI Insights: `client.ai.insights`** (`AIInsightsAPI`) wraps the Insight
  cards widget's flow: `chain_of_thought`, `plan`, `execute` (waits for the
  result), `save` (the `insights` record), `create` (all four, refusing an
  infeasible plan), `list`, `get`, `delete`, `trigger` (re-run a saved insight
  now), `templates` and `run_template` (execute a shipped template's plan
  without the planning LLM calls). New models are `InsightPlan`,
  `InsightExecution` and `InsightRecord`. Live-verified on 8.0.1: a create took
  45 s and 8,243 FortiAI tokens.
- **Playbook and connector assistants:** `client.ai.playbook_assistant()` and
  `connector_assistant()`, plus `AgentSession.generate_steps()`, which sends
  "generate steps" with the outline's `playbook_context` the way the playbook
  designer does. `AgentTurn` gains `playbook_context`, `playbook_steps` and
  `is_user_input_needed`.

## [0.20.0] - 2026-09-27

### Added
- **`pyfsr.ai_eval` / `pyfsr ai-eval` -- scored, repeatable FortiAI
  investigation runs (8.0.1).**
  - A suite defines stub MCP servers with known answers and scenarios. Each
    scenario has an alert, the expected calls including pivots, the facts to
    surface and the right verdict. The bundled suite has five evidence servers,
    two distractors and three scenarios.
  - `deploy()` hosts the stubs on the appliance through the bundled
    `fsr-ai-eval-stub` connector: a local stdlib MCP listener on 127.0.0.1,
    started like the Teams connector's bot listener. It then registers each
    stub as an MCP server and allowlists it for the suite's agents.
  - `run_suite()` scores every run from its trace: verdict, tool recall, query
    accuracy, pivot recall, precision, fact retrieval, fact use and lost facts.
    `aggregate()` reports the spread over repeated runs and how often each
    expected call and fact was hit.
  - Each run records its tokens and cost. When FortiAI is the LLM, it also
    records the FortiAI balance drop (`metered_tokens`). `TokenPricing`
    defaults to FortiAI's 5M free tokens/month and $100 per 500k. `aggregate()`
    adds a `budget`: tokens and USD per investigation, and how many
    investigations fit the free allowance. `pyfsr ai-eval cost <task_id>`
    prices any finished investigation per agent, and `pyfsr ai-eval balance`
    shows the allowance.
- **`pyfsr llm status|setup|assign|restore`: swap FortiAI's LLM for a
  third-party one.**
  - `client.ai.setup_connector_llm()` installs the LLM connector from Content
    Hub and configures it with the key and model. It then health-checks the
    connector and sends a one-line test completion, which catches an account
    with no credits. Only then does it create the reasoning profile. It raises
    `LLMSetupError` on failure.
  - `client.ai.assign_llm()` switches agents to a profile by setting each
    agent's config `llm_provider`, and returns the previous state. The agent
    record write (`POST /api/ai/agent/llm/config`) is best-effort, because the
    8.0.1 gateway returns 403 for it on API sessions.
  - `client.ai.restore_llm_assignments()` puts the previous state back.
  - `client.ai.llm_assignments()` shows each agent's profile.
- **`client.ai.token_balance()`** returns the FortiAI token allowance and what
  is left (`FortiAITokenBalance`). It uses the `fortinet-fortiai-proxy`
  connector behind an LLM profile.
- **`InvestigationTrace.tokens_by_agent()`**, plus a per-run `AgentRun.tokens`.
  The root run keeps only its own share, because the root trace's totals
  already include every sub-agent run.
- **`client.ai.traces` -- agent traceability (FortiSOAR 8.0.1).** Wraps the
  fsr-ai tracer store behind the Trace Flow panel: `health`, `list`/`iter`,
  `get` (span tree), `execution_tree` (a run plus every sub-agent run it
  submitted), `spans`, `span`, `span_subtree`, `span_children`, `span_lineage`,
  `tokens`, `session_tokens`, `llm_calls` (every LLM call with provider/model/
  usage) and `purge_older_than`. Typed as `TraceSummary`, `TraceSpan`,
  `TraceNode` (`walk()`/`find()`) and `ExecutionTree` (`total_steps`,
  `count_by_type()`). Works around two 8.0.1 server defects: cursor paging
  (`iter` stops after page 1 with a warning) and `/spans/{id}/tree` 404ing on
  non-root spans (`span_subtree` falls back to the trace tree).
- **`client.ai.traces.investigation(task_id)` / `agent_run(trace_id)` (8.0.1).**
  Rebuilds an alert investigation from its traces: an `InvestigationTrace` of
  `AgentRun`s (question, answer, evidence, confidence, errors, TOOL/LLM step
  order), each tool call a `TracedToolCall` with its MCP server, output, error
  and `selected_by` (`code` = the agent's own fixed lookup, `llm` = a blind
  one-shot pick, `llm-chained` = picked after reading an earlier tool result).
  `InvestigationTrace.metrics()` summarises tool use per question. Live-verified
  on 8.0.1: an alert investigation made 41 calls (24 code, 17 blind LLM picks,
  0 chained) where the chat agent does chain.
- **`client.ai.chat()` / `client.ai.orchestrate()` -- multi-turn agent sessions
  (8.0.1).** `AgentSession.ask/reply/approve/deny` drive the Conversation Agent
  or the Orchestrator exactly as the in-app assistant does (agent trigger +
  `X-CHAT-SESSION-ID`, `previous_response_id`/`request_id` carried between
  turns). Each turn is an `AgentTurn`; a paused turn exposes `PendingInput`
  (`needs_clarification` / `awaiting_approval` / `is_paused`).
- **`client.playbooks.set_step_timeout` / `clear_step_timeout` (8.0.1).**
  Writes a connector step's `arguments.timeout` (`operation_timeout` + `retry`),
  enforcing the designer's rules client-side because the appliance stores any
  value. Live-verified: retries fire on timeout only, not on an operation error.
- **OAuth2 for direct MCP calls (8.0.1).** `build_mcp_auth_headers` (and so
  `list_registered_tools` / `call_registered_tool`) handles `OAUTH2` servers:
  a `client_credentials` mint in the form fsr-ai 8.0.1 uses, cached per
  process until `expires_in`. A passed `token=` skips the mint. FortiSIEM
  allows one mint per credential, so give pyfsr its own credential or pass
  a token.
- **`AgentToolResult` + `TraceSpan.tool_result`.** Typed view of a TOOL span's
  output, including 8.0.1's `mcp_server_id`/`mcp_server_name`/`tool_call_id`/
  `cached`.
- **`validate_agent_package` checks `requirements.txt`** against fsr-ai
  8.0.1's import rules (`REQUIREMENTS_BLOCKED_PATTERNS`, copied verbatim:
  custom index/trusted-host/find-links, `git+`, http(s)/ftp URLs), so a package
  the box would refuse fails locally. `requirements_problems(text)` is exported.
- **Live AI integration tests** (`tests/integration/test_ai_integration.py`):
  agents and their configs, agent export + package validation, reasoning
  profiles and LLM assignment (one round trip, restored), FortiAI balance, MCP
  servers, the native `/mcp/*` gateway, Organization Context and trace reads.
  None starts an investigation or chat, so they spend no LLM tokens. The
  integration `client` fixture now also takes `FSR_INSTANCE` (an alias from
  `~/.pyfsr/instances.toml`).
- **`ai_eval` scenarios can carry raw `sourcedata`** (a mapping is sent as
  JSON). fsr-ai only classifies an alert, and so only picks a type-specific
  SOP, from its `sourcedata`; without it every alert is "Other/Unknown" and
  gets the DEFAULT SOP. The bundled scenarios now include vendor-style raw
  events, and internal scenario hosts moved to `10.0.0.x`.
- **`client.ai.install_agent(path)`: upload a custom AI agent in one call.**
  It turns on agent upload if it is off, imports the package (a source folder
  or a `.zip`, replacing the same name and version in place), activates it,
  and returns the installed agent. The new code runs without restarting fsr-ai.
  `client.system_settings.allow_agent_upload()` / `agent_upload_allowed()`
  set and read the *Advanced Development Settings* agent toggle
  (`allow_ai_agent`), like the connector and widget toggles. As with those,
  the toggle only gates the UI; the API import works either way (8.0.1).
- **Package validation catches the manifest gaps fsr-ai can't recover from.**
  `info.json` must have `label`, `agentclass`, `category` and `publisher`.
  With one missing, the 8.0.1 import fails half-way. It leaves
  `ai-agents/<name>_<version>/` on disk, and every later import of that name
  then fails with "File exists", even with `replace=true`.
- A live, token-free integration test builds a no-LLM echo agent, installs it,
  runs it and deactivates it.

### Fixed
- **Custom agent upload never worked on 8.0.1.** Three separate faults:
  - The upload sent `Content-Type: application/json`, so the multipart body
    was never parsed. File uploads now drop the session's JSON content type.
  - The `/api/ai` gateway drops multipart bodies (fsr-ai answered 422 "file:
    Field required"). `import_agent` now posts to `/ai/agent/import`, the
    route nginx sends straight to fsr-ai. `client.request` passes `/ai/...`
    through without the `/api/3` prefix.
  - fsr-ai unpacks to `temp/<info.json name>`. `pack_agent` named the zip's top
    folder after the source folder, so a folder such as `my-agent_1_0_0`
    failed with "No such file or directory". The top folder is now the
    manifest `name`.
- **One custom agent could break `ai.list_agents()`.** fsr-ai stores a key the
  manifest omits (`outputformat`, `additional_information`, ...) as NULL, and
  `AgentRecord` rejected the null. It now reads as empty.
- **Direct MCP calls to a built-in server said `KeyError: 'value'`.** Built-in
  servers (auth type `FSR`) store no token: they use the caller's FortiSOAR
  session. `list_registered_tools` / `call_registered_tool` now raise a
  `ValueError` pointing to `client.mcp` (the native `/mcp/*` gateway).
- **`ai-eval run` lost the whole suite on one slow trace read.** Trace reads
  retry on network errors, a run that still fails is recorded as an error, and
  `--out` is written after every run. (On 8.0.1 the tracer API times out once
  fsr-ai's DB pool is exhausted.)
- **`get_agent_config` / `allow_mcp_server_for_agent` failed for an agent that
  was never configured.**
  - fsr-ai answers `500` for an agent with no config row. `get_agent_config`
    now returns the default config, which is what the agent runs with.
  - Forking the default config into the agent's own row now sends a minted
    `config_id` (the column is `NOT NULL`) and the UI's
    `"Custom Configuration"` name and `config_type: "custom"`.
  - Live-verified on 8.0.1, where 10 of 23 agents had no config row.
- **`investigation_tool_calls`, `attribute_tool_calls` and `find_investigations`
  returned nothing on 8.0.1.** They read `llm_activity_logs`, which 8.0.1 no
  longer writes for investigations. They now read the traces when the box has
  them (`ToolCall.source == "traces"`, with new `agent`/`question`/
  `selected_by`/`output`/`error`/`cached`/`span_id` fields) and fall back to the
  logs on 8.0.0. `find_investigations` matches the alert uuid in each
  `Alert Investigation` trace's root input (newest 500 traces only, because of
  the 8.0.1 cursor defect).
- **`ai.register_mcp_server` sends `type: "external"` by default.** 8.0.1
  rejects a create without it ("type: This value should not be blank."). An
  explicit `type` is kept.
- **`ai.update_default_agent_config` now warns that it does nothing.** fsr-ai
  (8.0.0 and 8.0.1) saves the default config but never reads it back: the GET
  and the agents at run time use `app_config.yaml`. The old docstring said it
  granted the server to every agent. Use `allow_mcp_server_for_agent`.
- **`ai.verify_llm_config` always 422'd.** fsr-ai (8.0.0 and 8.0.1 alike)
  binds `GET /api/ai/llm/config/{uuid}/verify` to a required `?model_id=`
  query parameter (the path `{uuid}` is ignored), so the path-only call never
  worked. It now tries the path-only form first and, on a 422 naming
  `model_id`, retries with `?model_id=<config uuid>`. The docstring notes that
  only OpenAI profiles implement the connection test; FortiAI proxy, Anthropic
  and Gemini profiles 500 server-side.
- **`ai.enable_features` now stamps `lastModifiedDate`** (`MM/dd/yyyy`, as the
  UI does). Without it the System Settings page shows no "acknowledged and
  enabled" line.

## [0.19.2] - 2026-08-24

### Fixed
- **Doctest for `bulk_upsert`** used an API-key client (`demo_client()`) but the
  auth fix in 0.19.1 made `bulkupsert` raise `UnsupportedAuthOperationError`
  for API-key clients. Switched to `demo_client_jwt()` (JWT replay fixture).
- **`ensure_usable` auto-discovery** for teams and roles: when `teams` is
  `None`, the first available team is auto-assigned (with a warning). When
  `roles` is `None`, `"Full App Permissions"` is used if it exists. Pass
  explicit `teams`/`roles` to override.
- **`api_users.create` warning**: logs that the returned key is non-functional
  until roles and teams are bound via `api_keys.create` or `ensure_usable`.

### CI
- Added `docs-doctest` to pre-push hooks: catches broken `>>>` examples locally
  (~30s) instead of waiting for CI's `make doctest` step (~10 min).
- Added `uv-lock-check` to pre-push hooks: catches `uv.lock` drift before
  CI's `--locked` install fails.
- Merged dependabot #52: `mcp>=1.0,<3`.

## [0.19.1] - 2026-08-21

### Added
- **`workflow_collections.deploy()`** -- non-destructive collection deploy that
  replaces `import_export(replace=True)`. The old path hard-deleted the whole
  collection then re-POSTed it atomically, so a single failure (e.g. a workflow
  uuid that already lives in another collection) left the collection GONE and
  discarded live UI edits. `deploy()` resolves the target collection by name,
  backs it up first, aborts on cross-collection uuid ownership, and upserts each
  workflow IN PLACE via `upsert_playbooks` (the editor's save flow). A
  directional divergence guard fails closed when the live playbook has steps the
  source YAML lacks (a UI edit the in-place upsert would delete), unless
  `overwrite_changed=True`. `build_and_deploy` routes through it;
  `replace=`/`import_export(replace=True)` are deprecated.
- **`playbooks.find(trigger_module=...)`** -- filter playbooks by the module their
  start step is bound to (composes with `trigger_type` to answer "what runs when
  an asset is created?").
- **`schedules.audit()` + `schedule_audit` tool** -- is this schedule actually
  firing? Cross-checks schedule definitions against recent run history.

### Changed
- **Two dependency floors raised to versions that actually work.** Both were
  declared and never exercised -- CI always resolves the newest -- so both
  claims were false for as long as they had been made.
  - `pydantic>=2` -> **`pydantic>=2.1`**. At exactly pydantic 2.0, four
    `diagnose_run` tests fail (`not_reached` returns empty); 2.1 through 2.11
    are clean.
  - `pyyaml>=6` -> **`pyyaml>=6.0.1`**. PyYAML 6.0's sdist cannot build against
    Cython 3 (`'build_ext' object has no attribute 'cython_sources'`), so `>=6`
    admitted a version that fails to install wherever no prebuilt wheel is
    available. 6.0.1 is the first release that builds.

### Fixed
- **`pack_agent()` / `AgentPackage.from_dir()` now work on a plain
  `pip install pyfsr`.** Both are core exports (`pyfsr.__all__`) and both read
  `prompt.yaml` / `config/memory.yaml`, but PyYAML was never declared as a core
  dependency -- it arrived only transitively via the unrelated
  `pyfsr[playbooks]` extra. Installing without that extra left a documented
  public API raising `ModuleNotFoundError: No module named 'yaml'`. **PyYAML
  (`>=6.0.1`) is now a core dependency**, so a default install gains one
  requirement.
- **`create_playbooks` ensures the parent collection exists** before the
  bulkupsert, so a workflow no longer fails with an opaque foreign-key error on
  `collection`. Bulk endpoint (`/api/3/bulkupsert/*`) failures are unwrapped into
  one readable message (the embedded JSON type/message) instead of a raw index
  dump.
- **`build_and_deploy` passes `skip` + `client` to `compile_playbook_yaml`**, so
  the compile gate uses the warmed catalog and honours suppressed diagnostics.

## [0.19.0] - 2026-08-15

### Added
- **`connectors.set_default_configuration()`** -- mark an existing configuration
  the connector's default without changing anything else, plus a
  `set_default_connector_config` agent tool. A connector whose configuration
  isn't default fails its healthcheck with `Could not find a configuration
  matching the id get_default_config or the default configuration`, and there is
  no flag-only route to fix it: `PUT /api/integration/configuration/{id}/`
  replaces the whole record. Doing that by hand wipes credentials, because the
  connector *listing* returns `config: null` while only the *single-record GET*
  carries the real field map. This reads the record first and re-sends it
  verbatim with `default=True`, skipping `validate`/`autofill` (which would
  rewrite encrypted secrets) and preserving any remote-agent binding. Refuses
  outright when the appliance returns the `"NULL"` secret sentinel in place of a
  stored value. Verified on a live 8.0.0 appliance.

### Changed
- **`connectors.resolve_config()` raises `ConnectorConfigNotFoundError` instead
  of falling back to the connector's default configuration.** Asking for a
  config name that does not exist used to silently return the default one, so a
  caller that typo'd (or forgot) `config=` talked to the wrong tenant and failed
  much later as something unrelated -- a DNS error, an auth error, an empty
  result set. The error names the connector, the config that was asked for, and
  the ones that exist. Callers relying on the old fallback must now omit
  `config=` explicitly to get the default.

### Fixed
- **`manual_input.resume()` / `answer()` no longer fail a slow gate answer.**
  `wfinput_resume` is not fire-and-forget: FortiSOAR runs the resumed branch
  inline and answers only when the run next yields -- at another gate, a delay,
  or the end of the branch. Answering a gate whose branch runs straight through
  therefore held the connection for the whole branch and routinely outran the
  30s client default, surfacing as a failure when the answer had in fact landed.
  Both methods now take `timeout=` and default to `max(client.timeout, 180)`,
  rather than raising the client-wide default and slowing every genuinely-hung
  call in the session. A read timeout is no longer treated as a failure by
  default: the submit reached the server, so the input is checked for
  consumption and a normal result reports the branch as still running. It is
  re-raised only if the input is genuinely still pending. The request is never
  retried -- a second POST could resume the run twice -- and an ambiguous lookup
  reports "still pending" so the original timeout surfaces instead of a false
  all-clear.

## [0.18.8] - 2026-08-02

### Fixed
- **`RunStep.is_slow` / `RunStepSnapshot.is_slow` now honour a configurable
  threshold.** Both were declared as `@property def is_slow(self,
  threshold_ms=30000)`. A property getter is only ever invoked as `fget(self)`,
  so `threshold_ms` could never be supplied by anyone -- the signature advertised
  a knob that did not exist and the flag was permanently pinned to 30s. Nothing
  raised, because the default filled the parameter in on every call, so it read
  as working. The threshold now lives in a `slow_threshold_ms` field (default
  `30_000`, excluded from serialization -- it is a client-side view setting, not
  appliance data) and `is_slow` compares against it.
- **`playbooks.step_timeline(slow_threshold_ms=...)` applies the argument it
  documents.** It was accepted, documented as being "baked into the flag", and
  then never used -- it had nowhere to go, given the above. It is now set on each
  returned snapshot, so `is_slow` reflects the threshold that was asked for.
  Passing `slow_threshold_ms=5_000` previously left every step flagged against
  30s, silently under-reporting slow steps.

## [0.18.7] - 2026-08-01

### Added
- **`client.export_templates.update()`** -- change an export template that
  already exists. The API covered create/get/list/find_by_name/get_or_create/
  delete, but `get_or_create` deliberately leaves an existing template's
  `options` alone, so editing them meant hand-PUTting
  `/api/3/export_templates/<uuid>`. `options` is sent whole and **replaces**
  the stored value (the server does not deep-merge it), so the docstring shows
  the read-edit-write shape. Live-verified on 8.0.0: options replaced and
  re-read, a nested `connectors[].install_mode` round-tripped, and a plain
  field updated.

### Fixed
- **`workflow_collections._resolve_collection` no longer times out.** Resolving
  a collection *by name* listed every collection with `$relationships=true` --
  inlining every workflow of every collection -- then matched on the name and
  discarded the rest. Measured against a live appliance with 209 collections,
  the relationship-free listing takes 2.8s while expansion costs 0.5-1.1s per
  collection, projecting 105-240s against a 30s read timeout: `export_to_yaml(
  <name>)` could not complete at all, and it degraded as content grew. It now
  matches against a relationship-free listing and then fetches the single
  collection with relationships, exactly as the by-uuid branch already did.

## [0.18.6] - 2026-07-31

### Added
- **Typed STIX 2.1 object models** -- `StixObject` base with typed subclasses
  (`StixIndicator`, `StixMalware`, `StixThreatActor`, `StixCampaign`,
  `StixAttackPattern`, `StixIntrusionSet`, `StixTool`, `StixVulnerability`,
  `StixReport`) and a `StixBundle` container. `parse_stix_object()` dispatches
  on the STIX `type` field; unknown types fall back to the lenient base.
  All are dict-compatible (`.get()`, `obj["key"]`, `"key" in obj`).
- **Typed TAXII 2.1 response models** -- `TaxiiDiscovery`,
  `TaxiiCollection`, `TaxiiManifest`/`TaxiiManifestEntry`,
  `TaxiiObjectsEnvelope`. `client.taxii` now returns typed models instead of
  raw dicts. Objects in the envelope are parsed into typed STIX subclasses.
- **`StixBundleResult`** -- `client.feeds.stix_bundle()` now returns a typed
  result (`status`, `message`, `objects_processed`, `.ok`) instead of an
  unparsed `Any`.
- **`validate_connector_source()` + `ConnectorPackageError`** -- offline
  validation of connector `info.json` before a package is built, wired into
  `pack_connector()`. The FortiSOAR importer reports every rejection with the
  same opaque string ("Connector with same name is already active.") even when
  no connector of that name exists, so a failed import cannot be diagnosed from
  the response. Blocking rules (folder name matches `info.json` name, non-empty
  name/label/version, three-part numeric version, non-null operations, every
  operation has `operation`+`title` with no duplicates) were established
  empirically by installing 51 one-at-a-time `info.json` mutations against a
  live 8.0.0 appliance. Non-blocking advisories cover wrong types the importer
  accepts and operations declared in `info.json` with no `operations.py`
  implementation. Also coerces `InstalledConnector.tags` from a bare string
  (the platform accepts one; the model required a list, so such a connector
  made `list_configured()` raise).
- **Audit tools in the agent registry** -- `record_lifecycle`,
  `execution_context`, and `audit_activities` exposed as agent-callable tools.
  The audit API was the headline 0.18.0 investment but had no surface in the
  tool registry; an agent could run a playbook and see that a run failed but
  could not ask "what happened to this record?" or "what else was running when
  this playbook failed?". Each tool returns a one-line summary alongside the
  full typed data.

### Fixed
- **`OperationParam.apiOperation`/`apiOnchange` promoted to declared fields.**
  Previously left in `__pydantic_extra__` (undocumented, only reachable via
  `param['apiOperation']`). Now declared typed fields, matching
  `ConfigSchemaField`. Live-grounded across ~30 connectors (cisco-threatgrid,
  salesforce, symantec-mss, fortinet-fortimanager, misp, sap-rfc, ...) that
  use `apiOperation` for dynamic dropdowns on operation parameters.
- **STIX model docstrings split `first_seen`/`last_seen` onto separate lines**
  to avoid Napoleon rendering `first_seen` as a `py:class` xref that failed
  the nitpicky `-W` docs build.

### Documentation
- **Dynamic operation parameters (`apiOperation`) guide section** -- documents
  how to discover and resolve dynamic connector params that use `apiOperation`:
  detecting them via `action_ui_schema()`, calling the populating operation via
  `execute()`, and handling cascading dropdowns with `apiOnchange`.

## [0.18.5] - 2026-07-31

### Added
- **`pyfsr.exports` module** -- read and validate FortiSOAR Export Wizard
  bundles offline (no appliance needed). `Export.open()`, `Finding`, the
  `Installer` dataclass, and structural `problems()`/`validate()` checks.
- **`AIApi.upsert_llm_config()`** -- idempotent create-or-update an LLM
  reasoning profile by name. Looks up existing configs, reuses the found
  UUID (or generates one), then `POST /api/ai/llm/config`; safe to re-run any
  number of times. Avoids the 500 name-collision `create_llm_config` hits when
  re-POSTing a duplicate name with a different UUID.
- **`AIApi.test_llm_config()`** -- pre-save verification
  (`POST /api/ai/llm/config/verify`) that sends a full `LLMConfigDTO` body so
  the appliance builds a client and pings the provider before you commit the
  profile.
- **`pack_connector` excludes non-deployment artifacts** -- virtualenvs
  (`.venv`/`venv`/`.env`/`env`), test suites (`tests`/`test`/`.pytest_cache`/
  `.tox`), caches (`__pycache__`/`.mypy_cache`/`.ruff_cache`), VCS/IDE
  metadata (`.git`/`.hg`/`.svn`/`.idea`/`.vscode`), build output (`dist`/`build`/
  `.eggs`/`node_modules`), and OS/editor cruft (`.DS_Store`/`*.pyc`/`*.swp`).
  Previously only `__pycache__` and `*.pyc` were skipped, so a stray `.venv`
  could add hundreds of MB to the connector tgz.

### Fixed
- **`AIApi.verify_llm_config()` no longer sends `model_id` as a query param.**
  On fsr-ai 8.0.0 the `GET .../{uuid}/verify` handler declares `model_id` as a
  *path* parameter (same slot as `uuid`), so passing it as a query triggered a
  422. The appliance tests the config's own `modelname`; the `model_id` arg is
  retained for backward compatibility but ignored.

## [0.18.4] - 2026-07-28

### Added
- **`MCPServerStatus` model + `AIApi.mcp_status()`** -- the runtime health
  probe for registered MCP servers (`GET /api/ai/mcp/status`). Returns one
  entry per server with a green/red liveness verdict (`valid` / `error`),
  the same probe the agent UI uses. Complements `list_mcp_servers()`
  (id+name only) and `mcp_configs()` (full records). Live-verified on 8.0.0.
- **FortiAI agent catalog** -- 11 example playbooks (one per on-appliance
  FortiAI agent) packaged as a single importable collection. Each playbook
  triggers a named agent via `POST /api/ai/agents/<name>/trigger`, waits for
  completion, fetches the result, and writes it back as a comment. Covers
  both result families: verdict agents (`answer`/`confidence`/`evidence`)
  and structured agents (`data`).
- **`probe_fortiai_agents.py`** -- discovery script that documents each
  agent's `inputformat` schema and probes the trigger endpoint with an empty
  payload to reveal undocumented required fields.
- **`fortiai-agent-ioc-enrichment.yaml`** -- standalone example playbook
  calling a named FortiAI agent (not the raw chat-completions proxy).
- `fortinet-fortiai-proxy` added to the library fixture connectors with its
  `agent_chat_completions` operation.

### Fixed
- **Em-dash / en-dash purge** -- replaced all U+2013/U+2014 characters in
  source, docstrings, and example YAMLs with ASCII equivalents (`-` / `--`).
  These characters break FortiSOAR's latin-1 connector HTTP encoding at
  runtime (`'latin-1' codec can't encode character`).

## [0.18.3] - 2026-07-27

### Fixed
- **Raw field dicts can no longer stage metadata that breaks the appliance UI.**
  A hand-built field dict passed to `create_module()` / `add_field()` reached
  staging unvalidated -- only the typed builders (`field()`, `text_field()`, …)
  ever set `descriptions`. FortiSOAR's API accepts the malformed attribute
  without complaint, so pyfsr could write an attribute whose `descriptions` is
  `[]`.

  That is not cosmetic. The UI normalizes every attribute of every module
  *before* it populates its metadata store, reading `descriptions.singular`
  unguarded. One such attribute throws a `TypeError` there, so **no** module gets
  metadata and every route in the product fails with `"<type> metadata not
  found"` until the record is repaired and republished -- and the error names
  whichever route loaded first, not the broken module.

  `_to_field_dict()` is the single chokepoint every field crosses on its way to
  staging, so the guard lives there:
  - missing / `None` / `[]` / `{}` `descriptions` → coerced to the platform
    default `{"singular": <name>}`, matching what the typed builders emit
  - structurally wrong `descriptions` (a string, a populated list) → `ValueError`
  - blank or missing `name` / `type` → `ValueError`; non-dict field → `TypeError`

  The module-level `descriptions` on the `create_module` payload -- which `opts`
  could override -- is guarded the same way. Typed-builder output is unchanged.

## [0.18.2] - 2026-07-26

### Added
- **`connectors.remove_ingestion()`** -- the inverse of `data_ingest_wizard`:
  tears down a configuration's ingestion (periodic task → `data-import` metadata
  record → per-config collection, which cascades the cloned playbooks) in
  dependency order. Idempotent and partial-safe (missing pieces are skipped),
  `dry_run` reports what would go, `delete_collection=False` keeps the playbooks.
  Returns the new `IngestionTeardownResult`. Full teardown→rebuild cycle
  live-verified on FortiSOAR 8.0.0.
- **`connectors.ensure_ingestion()`** -- idempotent "make it or get it" front
  door to `data_ingest_wizard`, mirroring the `get_or_create` pattern: returns
  the existing setup without writing when ingestion is already configured
  (`existed=True`), else runs the wizard (`existed=False`), forwarding
  `cron`/`agent`/etc. Safe to call repeatedly; does not reconcile drift (call
  the wizard directly to change a schedule on an existing setup). Adds an
  `existed` flag to `IngestionSetupResult`. The get-path is live-verified on
  FortiSOAR 8.0.0 (returns the existing setup with zero writes).
- **`connectors.ingestion_status()`** -- the read-only counterpart to
  `data_ingest_wizard`: reports whether a configuration's data ingestion is set
  up (per-config collection + `ingest` playbook), the `data-import` metadata
  record, and the schedule (id / name / enabled). `.configured` is a one-line
  "is ingestion set up?" check. `live_schedule=True` re-reads the periodic task
  for its current enabled state instead of the value the metadata recorded at
  setup. Returns the new `IngestionStatus` model. Live-verified on FortiSOAR
  8.0.0, where `live_schedule=True` caught a real case of the metadata's
  recorded `scheduleStatus` being stale (enabled) versus a schedule that had
  since been disabled.
- **`HydraPage` full sequence protocol** -- added `__getitem__` (index +
  slice), `__bool__`, and `__repr__` to complete the sequence behaviour begun
  with `__iter__`/`__len__`, so a query page indexes, slices, truthiness-tests,
  and reprs like the list it wraps.
- **`playbooks.clone(record_tags=...)`** -- clone otherwise strips `recordTags`;
  this opt-in sets them on the clone (see the fix below).

### Fixed
- **`data_ingest_wizard` dropped the ingestion playbooks' functional tags** --
  `clone()` strips `recordTags`, so the cloned `fetch`/`ingest`/`create`
  playbooks landed untagged and tag-based discovery (`ingestion_status`,
  `trigger_ingestion`, the UI's *Data Ingestion* screen) couldn't find them: a
  wizard-built pipeline read back as "not configured". The wizard now carries
  each sample playbook's `recordTags` onto its clone via the new
  `clone(record_tags=...)`. Found and fixed by a live teardown→rebuild cycle on
  FortiSOAR 8.0.0.

## [0.18.1] - 2026-07-26

### Added
- **Connector ingestion API + `data_ingest_wizard`** -- the ingestion surface
  for driving a connector's data-ingestion playbooks (scheduled pulls),
  doctested against replay fixtures.
- **`ai.verify_llm_config`** -- replaces the removed dead `list_models` /
  `test_llm_config` methods.

### Fixed
- **Ingestion clones now target the cloned playbooks**, not the originating
  SAMPLE playbooks.
- **`connectors.ingest()` returns typed pydantic `Workflow` models** instead of
  bare dicts.
- **21 library YAMLs migrated to the friendly form** (+ 3 data fixes).
- **CI:** exclude Markdown from `ruff format` (ruff 0.16 added experimental
  Markdown formatting); fix two Sphinx warnings that failed the docs build.

## [0.18.0] - 2026-07-26

### Added
- **`playbooks.run_and_wait()`** -- trigger a playbook, poll to terminal status,
  and return a typed result with per-step introspection (`slow_steps`,
  `step_timeline`); step models now carry `start_time` / `end_time` /
  `duration_ms` timing.
- **`WorkflowCollectionsAPI`** -- collection-level operations including
  Import-Wizard module round-trip (bundle import).
- **`audit.execution_context()`** -- cross-references a playbook run against
  concurrent record changes for race-condition debugging; the audit API was
  redesigned around per-record lifecycle tracking.
- **`RecordSet.wait_for()`** -- poll a query until records match a predicate.
- **D4 static Jinja validation** of playbook Jinja before deploy, plus
  `picklists.jinja_picklist_expr()` and a `jinja` CLI subcommand for
  filter/global/test reference lookup.
- **`publish(reset_stale_log=...)`** -- opt-in clearing of a poisoned
  publish-error log.
- **Compact, list-aware MCP tool output** so agent tool results stop
  truncating.
- **`AGENTS.md`** agent reference for pyfsr development.

### Fixed
- **`list_modules()` documents the `modules_admin.get_published` gap** --
  solution-pack modules may not appear in the module list view.
- **Restored required connector params** dropped by the friendly-forms sweep;
  migrated 30 example playbooks to friendly forms.

## [0.17.0] - 2026-07-23

### Changed
- **Unified `config=` param on `connectors.execute()` / `healthcheck()`** --
  live-verified on FortiSOAR 8.0.0 that the server resolves both a configuration
  UUID and a display name in the wire `config` field, so one param replaces two:
  - `config=` is canonical -- accepts either a config UUID or a name, passed
    straight to the wire (the server resolves both).
  - `config_id=` and `config_name=` are deprecated aliases that warn and funnel
    into `config=`. They still work but gain nothing.
  - Passing more than one raises `ValueError`; passing a dict (the field-map
    sense on `create_configuration`/`upsert_configuration`/`validate_config`)
    raises `TypeError` -- catches the footgun that motivated the original
    `config_id` split.
  - Default-config fallback still works: `execute(conn, op)` with no `config`
    resolves the connector's default configuration from the cached listing.
  - Agent tool schema/handler updated to use `config=` instead of `config_name=`.

## [0.16.1] - 2026-07-22

### Added
- **`playbooks.manual_on_module`** + server-side resource filtering for
  playbook-step resource lookups.

### Fixed
- **74 mypy errors** across the pydantic-converted modules -- the typed CLI
  surface now passes `mypy` clean.

## [0.16.0] - 2026-07-22

### Added
- **FortiSOAR 8.0 AI service** -- agent config, LLM config, triage, enrichment,
  insight, and MCP gateway support across the `ai` API surface.

### Fixed
- **`content-hub-mirror` setup-appliance.sh `--revert`** now actually completes
  (was leaving the appliance in a half-reverted state).

### Changed
- **README examples synced** with actual scripts -- removed 6 deleted, added 5
  missing.

## [0.15.1] - 2026-07-21

### Added
- **Export/import doctests** (P3 of the doctests-for-api-docs plan): the four
  `ExportConfigAPI` methods that previously had only a fake-host or `+SKIP`
  doctest now carry CI-runnable `>>>` examples wired to `demo_client_jwt()`
  (config export needs JWT -- API keys are rejected by `OPERATION_CONFIG_EXPORT`):
  - `create_template` -- `POST /api/3/export_templates` (was `+SKIP`; rewritten
    to use `demo_client()` and offline-only `ExportTemplate` categories so no
    live lookups fire).
  - `export_by_template_uuid` -- `PUT /api/export` (was fake-host; now builds a
    tempfile, runs the trigger→poll→download flow, asserts the archive bytes).
  - `export_by_template_name` -- same (the name lookup hits the new
    `GET /api/3/export_templates` list fixture).
  - `export_record_data` -- same (exercises the full create→export→download→
    cleanup lifecycle).
- **Widget + file upload doctests** (P4 of the same plan):
  - `WidgetsAPI.upload` -- `POST /api/3/solutionpacks/install?$type=widget`
    (the module docstring's illustrative `::` block is now backed by a runnable
    `>>>` doctest that builds a minimal `jinjaEditorWidget-1.1.3.tgz` in a
    tempfile and asserts the staged dev-workspace record).
  - `FileOperations.upload` -- `POST /api/3/files` (the upload primitive
    import/export/widgets all build on; new doctest writes a `report.csv` in a
    tempfile, uploads it, asserts the `FileRecord`).
- **`UsersAPI.list` doctest now CI-enforced** -- `pyfsr.api.users` added to the
  doctest WHITELIST. The `list()` doctest (the natural pyfsr sample for
  `GET /api/3/people`) was already runnable via `demo_client()`; it is now
  executed by `tests/unit/test_docstring_doctests.py` so it can't drift.
- **Replay fixtures** for the export/file surface: `FILE_UPLOAD_RESPONSE`
  (multipart POST reply shaped as a `FileRecord`), `EXPORT_TEMPLATE_CREATE_
  RESPONSE` + `EXPORT_TEMPLATE_LIST_RESPONSE` (the create + name-lookup
  replies), `EXPORT_TRIGGER_RESPONSE` (the `PUT /api/export` jobUuid), and
  `EXPORT_JOB_COMPLETE_RESPONSE` (the polled job with `status: "Export
  Complete"` + the file IRI). The download fixture `EXPORT_FILE_BYTES`
  carries raw bytes with `Content-Type: application/octet-stream` so
  `client.get()` returns bytes (matching the live wire).
- **Replay session binary support** -- `replay_http._entry` and `_build_response`
  now accept a `content_type` parameter (default `application/json`); a bytes
  body is passed through untouched. The octet-stream file-download fixture is
  the first consumer. New `_path_and_match` collapse rules for
  `/api/3/export_jobs/<uuid>`, `/api/3/files/<uuid>`, and
  `/api/3/export_templates/<uuid>` so the export flow resolves regardless of
  the uuids the trigger/create step returned.
- **`ModulesAdminAPI` pretty-printers** -- `format_condition`,
  `format_module_record`, `format_module`, and `print_module` render a module's
  fields with the full REQUIRED/VISIBLE picture (incl. "Required/Visible by
  condition" payloads as `cond: <field> <op> <value> ...`), not just the bool
  collapse that `ModulesAPI.format_module` gives. `examples/describe_module.py`
  drives both an offline tour (synthetic record, no appliance) and a live tour
  (`--module SUBSTRING`, `--staging`).

### Changed
- **`ExportConfigAPI.create_simplified_template` docstring** -- the illustrative
  `>>>` block (which constructed a live `FortiSOAR('fortisoar.company.com', ...)`
  client and would fail in doctest CI) is now a `::` literal block, matching the
  pattern `pyfsr.api.connectors` uses for its illustrative examples. The method
  is a convenience wrapper, not a direct spec-op wrapper; the canonical
  `POST /api/3/export_templates` sample is `create_template`'s doctest.
- **`pyfsr.api.widgets` module docstring** -- the note that `upload`/`deploy`
  both need a live appliance is corrected: `upload` is now runnable against
  the replay fixture (it builds a `.tgz` in a tempfile), while `deploy` still
  needs the published widget to land in the live list (the settle-poll isn't
  exercised offline).

### Fixed
- **P5 path-mismatch investigation (Category D)** -- both items reconciled as
  "pyfsr is correct; spec needs fixing" (no pyfsr code change required):
  - `UsersAPI.list` (`/api/3/people` vs `/api/auth/users`): confirmed the two
    are genuinely different endpoints, not aliases. `/api/3/people` is the
    People module collection (Hydra `hydra:member` of Person records -- human
    profiles); `/api/auth/users` is the API-key user surface
    (`{"usersresp": [...]}` envelope with key material), already wrapped by
    `ApiKeyUsersAPI` (`client.api_users`) with P2's doctests. The spec's
    `/api/auth/users` op correctly describes API-key users; the gap is that
    the spec doesn't document `GET /api/3/people` as a collection op at all
    (it only references `/api/3/people/<uuid>` as an IRI format in response
    schemas). Added a `.. note::` to `users.py`'s module docstring
    distinguishing the two surfaces, mirroring the existing `feeds.py:170`
    note pattern.
  - `FeedsAPI.insert` (`/api/ingest-feeds/` vs `/api/insert-feeds/`): the
    spec documents `/api/insert-feeds/{recordType}` (no "g") as the generic
    feed insert, but `feeds.py:170` (already in the code) live-verifies that
    path 404s at the router level on 8.0.0-6034. pyfsr uses
    `/api/ingest-feeds/{record_type}` (with "g") which works; the spec is
    inconsistent (specific paths use "g", the generic path doesn't). The
    fix is spec-side: rename `/api/insert-feeds/{recordType}` to
    `/api/ingest-feeds/{recordType}`.

## [0.15.0] - 2026-07-21

### Added
- **Three `+SKIP` doctests converted to runnable** (P2 of the doctests-for-
  api-docs plan):
  - `AlertsAPI.delete` -- the `DELETE /api/3/alerts/{uuid}` replay fixture
    already existed; the doctest was `+SKIP` for no reason. Un-skipped, wired
    to `demo_client()`.
  - `ManualInputAPI.delete` -- added a `DELETE /api/wf/api/manual-wf-input/2/`
    replay fixture (204); un-skipped, wired to `demo_client()`.
  - `ApiKeyUsersAPI.create` / `lifecycle` -- rewrote from `demo_client()` +
    `+SKIP` to `demo_client_jwt()` (JWT-only); the `POST /api/auth/users` and
    `PUT /api/auth/users` replay fixtures already existed. This also unlocks
    four `api-docs` ops that had no pyfsr sample (`GET/POST/PUT /api/auth/users`
    and `POST /api/auth/query/users`).

### Fixed
- **`ApiKeyUsersAPI.create` and `lifecycle` didn't unwrap the `usersresp`
  envelope.** Both methods passed the raw `{"usersresp": [user]}` response
  to `ApiKeyUser.model_validate()`, so the returned model had every field
  as `None` (the user dict was nested inside `usersresp`, not at the top
  level). The `get()` and `query()` methods already unwrapped via
  `_members()`; `create()` and `lifecycle()` now do the same. The `+SKIP`
  on their doctests had been hiding this bug -- the unit-test mock returned
  the user directly (without the `usersresp` wrapper), so the unit tests
  passed while the real wire shape (captured in the replay fixture) would
  have produced an empty model.

## [0.14.0] - 2026-07-21

### Added
- **Connector lifecycle doctests** for the six `ConnectorsAPI` operations the
  FortiSOAR API docs site documents but had no CI-proven pyfsr sample for:
  `install_from_file` (multipart `.tgz` upload -- the regression that motivated
  this release), `list_configured`, `healthcheck`, `connector_detail`,
  `uninstall`, and `list_configurations`. Each method now carries a runnable
  `>>>` doctest wired to `demo_client()` so the replay fixture fires in pyfsr's
  CI; the api-docs site extracts these straight from the docstrings as the
  `pyfsr` code-sample tab on the matching OpenAPI op. Closes the
  `install_from_file` incident (the `POST /api/3/solutionpacks/install` op was
  rendering the by-name `SolutionPackAPI.install` sample -- a different use of
  the same endpoint -- and was dropped rather than shipped misleading).
- **Replay fixtures** for the connector lifecycle surface: a synthesized
  `CONNECTOR_INSTALL_RESPONSE` (connector-shaped record for the multipart
  upload) and `CONNECTOR_CONFIGURATIONS_LIST_RESPONSE` (the dedicated
  `/api/integration/configuration/` envelope), plus a `DELETE` fixture for
  `uninstall`. The replay session now disambiguates
  `POST /api/3/solutionpacks/install` by the `$type` query param so the
  by-name SP install, the connector `.tgz` upload, and the widget `.tgz`
  upload each land on their own fixture (the three callers share one path).

### Fixed
- **`replay_http._path_and_match` never collapsed `/api/integration/connectors/<id>/`**
  to the recorded id. The rule counted 6 path segments assuming a trailing
  empty string, but `rstrip("/")` strips the trailing slash first, leaving 5
  segments -- so the rule never fired and the fixture only matched when a
  doctest happened to name a connector whose install id was already 3. Fixed
  to count 5 segments (with a `healthcheck` guard so the 7-segment healthcheck
  path still resolves to its own fixture); the `connector_detail` and
  `uninstall` doctests now resolve any connector name to the recorded fixture.

## [0.13.0] - 2026-07-21

### Removed
- **`pyfsr playbook check-fresh` CLI command and the `pyfsr.playbook_freshness`
  module.** The probe (compare a cached compile catalog's provenance against a
  live SOAR) was a script concern, not SDK surface -- it read
  `fsr_playbooks._catalog_meta` (another package's private table) and its
  fresh/drift success path had never been exercised live since the pass-2
  pydantic migration (the CLI tests mocked `compare`, so a real
  `FreshnessProbe`→`FreshnessReport` round-trip raised `ValidationError`
  unnoticed). Removed: the `check-fresh` subcommand, `cmd_check_fresh`/
  `_catalog_conn` handlers, `src/pyfsr/playbook_freshness.py`
  (`FreshnessProbe`/`FreshnessReport`/`probe_live`/`compare`), and its unit
  tests; the README/authoring-guide sections; the `autoapi` reference page; the
  offline `exec_cli_examples.py` check-fresh entry. The probe logic survives
  as a runnable example script, `scripts/check_fresh.py`, for whoever wants
  the Level-1 freshness check against a stamped catalog -- it uses the pyfsr
  client + `fsr_playbooks._catalog_meta` directly, without pyfsr hosting the
  cross-package surface.

### Changed
- **23 dataclasses converted to pydantic v2 `BaseModel`** (pass 1 + pass 2 of
  the migration plan), bringing the public data shapes in line with the
  existing pydantic-based record/model layer. Pass 1 covered 19 high+medium-fit
  dataclasses across 14 source files; pass 2 converted the 4 public-return-type
  dataclasses skipped in pass 1 (`ConcurrencyResult`, `ConnectorRef`,
  `LintFinding`, `StepInfo`, `ParsedPlaybook`, `LibraryEntry`). Frozen
  dataclasses → `ConfigDict(frozen=True)`; dataclass field defaults →
  `Field(default_factory=...)`. Stateful dataclasses (`InstanceRegistry`,
  `LocalTransport`/`SSHTransport`, auth services, `Facts`, `ToolSpec`,
  `HydraPage`, exceptions) are deliberately kept as stdlib dataclasses. Callers
  must now use keyword-only construction (pydantic v2 rejects positional args).
  No behavior change; `.to_dict()` aliases kept where tests call them.

### Fixed
- **`concurrency.compute_overlap` crashed on a malformed end timestamp.** A
  non-None but unparseable end value appended `(None, -1, ...)` into the events
  list, crashing the later `event_time.isoformat()` call. The gate now checks
  `end_dt is not None` (the parsed result) instead of `end_val is not None`
  (the raw input); the run is correctly treated as ongoing and gets an implicit
  end at `max_time + 1s`. Regression test added.

### Added
- **mypy gate widened** from the CLI + appliance (23 files) to also cover the 7
  pydantic-converted modules (now 30 files).
- **Pydantic round-trip regression tests** (`tests/unit/test_pydantic_roundtrip.py`):
  6 live-grounded probes that pull real captured wire shapes from the replay
  fixture table and run each pass-2 model through `model_validate` + `model_dump`
  round-trip, locking the conversions against future pydantic tightening or
  field-type narrowing.

## [0.12.0] - 2026-07-20

### Added
- **Connector action UI schema -- `client.connectors.action_ui_schema(connector,
  operation)`** returns the input params a UI or agent must render to stage one
  connector action: the operation's **visible** params, ordered **required-first**
  then declared order, **deduped by name** across conditional `onchange` groups
  (so a param repeated under each `method` option reads as one form field). Each
  returned `OperationParam` now models its `select` choices (new `options` field
  + `OperationParam.select_options()` normalizing both wire shapes -- plain string
  and `{value,title}` dict -- to the new typed `ParamOption`), and `Operation`
  grows an `ui_params(required_only=…)` method. Closes the last new gap in the
  agent-friction sweep (#8): the fsr-playbook-framework MCP discovery tool's
  hand-rolled `_param_sig`/`_required_params` now has a first-class pyfsr home,
  so widget/tooling authors stop re-deriving it from the raw definition.
  **Conditional reveal:** pass `selections={param: value}` (what the user has
  picked so far) and the schema also includes the sub-params those choices
  reveal via each `select`'s `onchange` map -- recursively, deduped, still
  required-first -- so you render only the fields the current state needs. Without
  it, only the base form is returned. Live-verified on box 206 (8.0.0-6034): a
  full sweep of all 21 configured connectors ran clean -- 280 operations, 179
  select params, 585 options normalized, zero errors; and `smtp/send_email_new`'s
  `type` selection reveals `to`/`cc`/`bcc` (with 19 recursive-reveal ops
  confirmed across the box).

### Fixed
- **A connector operation whose `parameters` is an empty `{}` (dict) no longer
  sinks the whole `definition()`/`operations()` parse.** Surfaced live on box
  206: `fortinet-fortiai-proxy`'s `get_token_balance_info` ships `parameters:
  {}` (a dict, not a list), which failed the `Operation` model's `list[...]`
  validation and raised for the *entire connector* -- dropping all 5 of its
  operations (and the connector) out of a warmed catalog. `Operation` now
  coerces an empty `{}` to `[]` (FortiSOAR's own "no parameters" meaning); a
  non-empty malformed dict is still rejected loudly.

- **Content Hub mirror now proxies what it doesn't host -- widget `.tgz`, SP
  `.zip`, connector `.tgz` long tails via the public Fortinet repo (no FDN
  cert needed).** `deploy/content-hub-mirror/entrypoint.sh` reverse-proxies
  `/fsr-widgets/`, `/widgets/`, `/xf-widgets/`, `/xf/solutions/solutionpacks/`,
  and `/xf/solutions/connectors/` to `repo.fortisoar.fortinet.com` (open HTTPS).
  The `/content-hub/<name>-<ver>/...` upstream proxy also now works **without**
  the FDN cert -- plain HTTPS to a no-cert upstream (the public repo, or another
  mirror). New env vars `PUBLIC_PROXY` (default 1), `PUBLIC_FORTINET_HOST`,
  `UPSTREAM_TLS_VERIFY`; `CONNECTORS_PROXY` now defaults to follow `PUBLIC_PROXY`.
  A snapshot catalog + this proxy get "both Fortinet's store and mine" with no
  FDN cert on the mirror at all. Verified locally by the new
  `smoke-test-proxy.sh` against the live public repo (no appliance, no cert).
- **`setup-appliance.sh` now installs AND verifies TLS trust.** The 2026-07-13
  live run noted the content-hub sync skipped TLS verify (so a missing trust
  was invisible until a SP install failed with a misleading "network
  connection" error). The rewrite closes that: the mirror's cert is installed
  into the OS trust store, then **verified** with a real `openssl s_client`
  handshake *before* anything else is touched (hard-fail on a bad install with
  the actual cause, not the runtime symptom). A post-sync verified HTTPS GET
  of the catalog + one per-item `info.json` gates success -- the exact code path
  the SP install endpoint uses. New flags: `--cert-file <path>` (trust a
  provided cert), `--check` (read-only verification of trust + env + connector
  repo, re-runnable any time), `--insecure` (skip TLS checks for a quick
  reachability probe), `--no-verify`.

## [0.11.1] - 2026-07-18

### Added
- **Multi-box SSH profiles for the `pyfsr appliance` CLI (C4).** Each
  `[instances.<alias>]` table in `~/.pyfsr/instances.toml` (or `$PYFSR_INSTANCES`)
  can now carry an optional `[instances.<alias>.appliance]` subtable with SSH
  transport fields, so `pyfsr appliance --instance <alias>` resolves a full SSH
  profile (host/user/password/port/key/sudo) from one config file -- the SSH
  counterpart of the MCP server's `--instance` flag. `--instance` takes precedence
  over `--host`/`--user`/`--password` (the named profile wins), and an alias
  without an appliance subtable raises a clear error instead of silently
  falling back. `host` defaults to the hostname parsed from the instance's
  `base_url`, so a box whose REST and SSH endpoints share an IP needs no
  repetition. SSH creds can stay out of the TOML by pointing at a
  `PYFSR_APPLIANCE_*` env file (`env_file = ".env.206.ssh"`, relative to the
  toml's dir). The SDK counterpart is `Appliance(instance="206")` via
  `InstanceRegistry.transport(alias)`.

### Documentation
- **9 more read-only endpoints now have offline doctested `list()` examples.**
  Live-captured `roles`, `teams`, `users` (people), `tags`, `comments`,
  `reporting`, `routers`, `rules` (preprocessing), and system `notifications` --
  none previously had a replay fixture -- so each module's `list()` docstring now
  runs and output-matches under `demo_client()` with no appliance.
- **More docstring examples now run offline instead of `doctest: +SKIP`.** Converted
  read-only examples whose endpoints already have replay captures (playbook
  `list_versions`/`last_run`/`why_failed`; and, via a new JWT-auth replay fixture
  `demo_client_jwt()`, `system.cluster_health`/`system.license`, `auth_config.get`,
  and `api_users.get`/`query`). The JWT fixture unblocks endpoints that
  `APIKeyAuth` marks unsupported. Write/mutating and live-only examples remain
  correctly skipped. Docstring-doctest gate stays green (26/26 modules).

### Added
- **Idempotent `get_or_create_*` / `ensure_*` helpers across the resource surface** --
  check-then-create methods returning `(obj, created)` so callers can converge
  state without pre-checking existence. An existing record is returned unchanged
  (`created=False`); an absent one is created (`created=True`); re-running is a
  safe no-op. Covers teams, roles, agents, users, schedules, picklist options,
  module fields, navigation items, playbook activation, solution packs, widgets,
  and (keyed by name) export templates and view templates. Append-only resources
  (alerts, attachments, comments) are intentionally excluded -- they have no
  natural unique key. Backed by fake-client unit tests, no appliance required.
- **Author a solution pack from Python** -- `SolutionPackBuilder` (subclasses the
  `ExportTemplate` content builder, so every `add_*` content method chains the same
  way) plus pack metadata: `.tags()`, `.category()`, and `.post_install_widget()`
  (the *Configure post-install action* -- widget name/version, launch button label,
  and "launch automatically the first time"). `client.solution_packs.create(builder,
  publish=)` POSTs `/api/3/solutionpacks` with a nested `SolutionPack Export`
  template -- the same shape the Content Hub *Create Solution Pack* wizard sends.
  Live-verified on 8.0.0: creating the pack auto-creates its export template with the
  `solutionPack` back-reference that scopes a later export.
- **`client.solution_packs.install_from_file(path, *, replace=, wait=)`** -- install a
  pack from a local `.zip`/`.tgz` (`POST /api/3/solutionpacks/install` multipart,
  `$type` defaults to `solutionpack`), the file counterpart of `install()`. Returns
  the same typed `SolutionPackInstallResponse`.
- **`PostInstallConfig` / `PostInstallWidget` models** typing a pack's
  `infoContent.postInstallConfig` (`{enabled, widgets:[{name, label, version,
  buttonLabel, autoLaunch}]}`), now also on `SolutionPackInfo`. Captured from a live
  `info.json` and the 8.0.0 editor's pack-metadata wizard.
- `examples/solution_pack_full_lifecycle.py` -- end-to-end: create-from-content →
  publish → export → uninstall → reinstall from file.

### Fixed
- **`solution_packs.export_pack()` now works when the pack's export template isn't
  expanded in the catalog lookup** (it re-fetches with `$relationships=true`) and
  **defaults the output filename to `.zip`** -- the payload is a zip archive, not the
  `.json` the old default implied.
- **The install poll tolerates the transient `503` a pack import triggers.** A larger
  pack import runs a schema migrate that briefly restarts the API; `install_status()`
  now reports that as a non-terminal `"Importing"` status so `wait_for_install()` (and
  `install()` / `install_from_file()` with `wait=True`) keep polling instead of
  aborting the wait. Live-verified end to end on 8.0.0.

## [0.11.0] - 2026-07-17

### Fixed
- **`connectors.list_configurations(name=...)` filtered the wrong thing, silently.**
  The docstring said `name` filters by *connector* name; live-checking showed it
  filters the **configuration** name. Passing a connector name returned `[]` rather
  than raising -- the endpoint ignores filters it doesn't understand, and this one
  simply matched nothing -- so "list this connector's configurations" reported none
  and looked like an empty result, not a mistake. The docs now state what it does,
  and the existing test no longer encodes the wrong belief: it passed
  `name="virustotal"` (a connector name) while only asserting param passthrough, so
  it could never have caught this.

### Added
- **`client.system_queries`** -- saved **datasets** (`/api/3/system_queries`), typed via
  the new `SystemQuery` / `QueryDefinition` / `QueryFilter` models. `list(module=...)`,
  `get`, `find_by_name`, `create`, `ensure` (idempotent), `update`, `delete`, and `run`
  (delegates to `search.run_persisted`, resolving the dataset's module for you).
  `create`/`ensure` take a module **slug** and resolve the `model_metadatas` IRI
  themselves.

  This exists because **a dataset on `threat_intel_feeds` *is* a TAXII collection** --
  the id served at `/api/taxii/1/collections/<id>/objects` is the dataset's uuid. So
  `client.system_queries` defines a collection and the read-only `client.taxii` serves
  it; together they're how FortiSOAR publishes an outgoing threat feed that a FortiGate
  can pull. See `examples/taxii_threat_feed_to_fortigate.py`.

  The filter builders are the point: **FortiSOAR silently ignores a filter that omits
  `type`, and every filter when the body omits `logic`** -- returning *all* records
  instead of erroring, which turns "delete what matched" into "delete the module".
  `SystemQueriesAPI.filter()` infers `type` (IRI → `object`, else `primitive`) and
  `.query()` always sets `logic`, so the shape can't be got wrong by accident.
- **`connectors.list_configurations(connector=...)`** -- the filter the docs used to
  promise, done properly: takes a machine name or an install id and resolves a name
  to its id first, because the endpoint's `connector` filter is numeric and a name
  passed through errors ("Unknown error occurred"). A not-installed connector
  returns `[]`; a `bool` is rejected (it is an `int` subclass, so `connector=True`
  would otherwise query id 1).

### Deprecated
- **`config=` on `connectors.execute()` / `connectors.healthcheck()` is deprecated in
  favour of `config_id=`.** `config` named two different types across one API -- a
  configuration **UUID** here, but the configuration **field map** on
  `create_configuration` / `update_configuration` / `upsert_configuration` /
  `validate_config`. Nothing caught the mix-up: a dict passed where a UUID belonged
  just became a bad query param. `config=` still works and still sends the same wire
  body (the rename is client-side only); passing both raises `ValueError`.

### Documentation
- **The 130 public `pyfsr.models` classes are now documented** (`reference-models.md`).
  They are re-exported from private submodules that autoapi does not page, so
  `pyfsr.models.X` had no doc target and ~52 `:class:`~pyfsr.models.X`` references
  across the docstrings resolved to nothing. That was invisible because
  `nitpick_ignore_regex` masked the whole namespace; the strict `-W -n` build was
  green *over* the dead links. The mask is gone, so the build now proves they
  resolve -- 85 model links render from the API pages. The page is generated from
  `__all__` by `scripts/gen_models_reference.py` and a unit test fails in both
  directions if it drifts.
- Documenting the models rendered their docstrings for the first time, which
  surfaced real errors the mask had hidden: `run_env` / `get_execution` /
  `diff_versions` were written as bare relative references to methods that live on
  `PlaybooksAPI`; a docstring pointed at `ContentHubSearch.find_installed_ai_agent`,
  **a method that does not exist** (the shipped name is `get_installed_ai_agent`);
  and two docstrings had prose parsed as a *type* because their first line contained
  a colon (`SystemViewTemplate.viewOptions`, `WidgetRecord.published`). All fixed.
- `docs/source/conf.py` now imports `fsr_playbooks.compiler` up front. This is
  load-bearing, not tidying: sphinx resolves autodoc at read time, before any
  doctest runs, and inspecting 130 pydantic models perturbs the state pydantic uses
  to resolve string annotations -- so a later `import fsr_playbooks` inside a doctest
  failed with `PydanticSchemaGenerationError: The type annotation for
  `__pydantic_extra__` must be `dict[str, ...]``. `conf.py` runs first, so importing
  there builds those schemas while the state is clean.

### Fixed
- **`manual_input.answer(by_title=)` matches the prompt's *schema title*, not the
  step name** -- the docstrings, the `LookupError` text, the shipped example, and the
  authoring guide all claimed the opposite. Live-proven on 8.0.0: a step named
  `AskNumber` with `title: Enter a six digit number` produces a pending row whose
  `.title` is `Enter a six digit number`. The old claim was true only by accident:
  fsr_playbooks <0.4.11 silently dropped a step's `title:` and defaulted the schema
  title to the step name, so the two strings always coincided. Once the compiler was
  fixed the accident ended, and `examples/playbook_do_until_loop.py` (which filtered
  on the step name) could no longer find its own prompt. The two coincide only when a
  step declares no `title:`.
- **`answer()` no longer posts a null `step_iri`.** A response option's `step_iri` is
  wired at author time from the step's `next:`, so a Manual Input step with no next
  step yields an option without one. `ManualInputOption.step_iri` defaults to `None`
  and `ApiResult.__getitem__` returns `None` rather than raising, so the old code
  silently sent `step_iri: null` and `wfinput_resume` answered with an opaque HTTP
  500 (live-verified: the server rejects a null *and* an omitted `step_iri`). It now
  raises up front, naming the cause -- the run is unresumable as authored.
- **Corrected the `ManualInput` model's wire notes.** `input` / `response_mapping` /
  `custom_fields` do **not** appear on `list_wfinput/` rows (the model claimed they
  did); they are present on `pending_for_run()` and `retrieve()`, which also carry the
  numeric run id instead of the encrypted Fernet token. The test fixtures invented a
  single merged shape that no endpoint returns -- carrying `input` and a
  `/api/wf/api/workflows/<id>/steps/<id>` style `step_iri` on a list row, and pairing
  a step-name `title` with a different schema title. They are now captured from a live
  8.0.0 box, and the real `step_iri` is an `/api/3/workflow_steps/<uuid>` IRI.
- **`pending_for_run()` no longer mis-describes approval gates.** An approval gate is a
  `manual_input` step with `is_approval: true` (the wire reports
  `type: "ApprovalManualInput"`), not the legacy `approval` step type -- that one writes
  to the `approvals` module and never reaches this queue.
- **`uv.lock` pinned `fsr-playbooks==0.4.8`, below the `>=0.4.11` floor** declared in
  `pyproject.toml`, so a local `uv sync` silently installed a compiler the project
  rejects (CI is unaffected -- it resolves the extra with pip). The lock could not be
  regenerated because `pyfsr[docs]` required `sphinx>=9.1`, which needs Python >=3.12
  while the project supports >=3.10, making the dependency set unresolvable. The docs
  pin is now marker-gated to `python_version >= '3.12'` (docs build on 3.12 in CI), and
  the lock is regenerated at 0.4.27.

### Changed
- **`answer(by_title=)` now raises on an ambiguous match** instead of silently taking
  the newest. Titles are not unique -- the same step paused in two runs yields two
  identically-titled rows -- so the old behavior could resume an arbitrary run. Pass
  `input_id=`, or use `pending_for_run(task_id)` to scope to one run.

### Deprecated
- **`playbooks.manual_inputs()` and `playbooks.retrieve_manual_input()`** -- they hit
  the exact same endpoints as `client.manual_input.list()` / `.retrieve()`
  (`POST .../manual-wf-input/list_wfinput/` and `.../{id}/retrieve_wfinput/`), but in
  a raw-dict form with no typing, filtering, paging, or scoping. They are now thin
  delegates to `client.manual_input` and emit a `DeprecationWarning`; return shapes
  are unchanged (verified payload-identical against a live appliance). `client.manual_input`
  is the single interface for this surface -- a direction already begun by
  `playbooks.approval()`, which delegates to it.
- Migration note for `manual_inputs()`: pass `assigned_to="all"`. The old method sent
  a bare body, which the server reads as *all*; `ManualInputAPI.list()` defaults to
  `"me"`. Live-verified on the same queue: `{}` and `"all"` each returned 3 rows while
  `"me"` returned 0 -- so a mechanical migration to the default silently returns
  nothing. The delegate passes `"all"` explicitly and a test pins it.
- Not consolidated: `playbooks.resume()` and `manual_input.resume()` share the
  `wfinput_resume/` endpoint but are **not** interchangeable -- they build different
  bodies (`playbooks.resume` takes optional `step_iri`/`step_id` plus an `approved=`
  approval shortcut and sends no `user`; `manual_input.resume` requires
  `step_iri`/`step_id`/`user` and has no `approved`). Collapsing either direction
  would drop a capability, so both remain.

### Changed
- **`playbooks.trigger(records=...)` now raises `ValueError` instead of starting a
  silently record-blind run.** It posts to the manual-execute (`notrigger`) route,
  which cannot deliver record context: the appliance's `noTriggerExecuteAction`
  only `array_merge`s the POST body into the trigger step's arguments and
  interprets a fixed key set (`env`/`priority`/`parent_wf`/`step_id`/
  `runtime_tags`/`force_debug`/`_eval_input_params_from_env`/`inputVariables`) --
  `records` is not among them and nothing fetches a record. So `vars.input.records`
  stayed empty and any step reading `{{ vars.input.records[0]['@id'] }}` died with
  `CS-WF-35: Record IRI is empty`, while the trigger call itself returned a valid
  `task_id` and looked successful. Verified as a property of the route, not the
  body: posting the full action envelope
  (`singleRecordExecution`/`__resource`/`__uuid`) to `notrigger` changes nothing.
  Use `trigger_action(route_uuid, module=..., record_uuid=...)` for a record-scoped
  run -- the route uuid is the trigger step's `arguments.route`. Nothing in the SDK
  used the old path: the only callers were a fake-client unit test and a
  `# doctest: +SKIP` example, and the AI investigation surface does not go through
  `trigger()` at all (it POSTs the alert to `/api/ai/triage/alert`).

### Fixed
- **`trigger_action` callers could not reach the run they had just started.** The
  record-action route answers `{"task_ids": [...]}` -- plural, a list -- where
  `notrigger` answers a scalar `{"task_id": ...}` (the appliance fans out one task
  per record and returns `JsonResponse(['task_ids' => $taskIds])` in its
  `singleRecordExecution` branch, which `TriggerActionRequest` always requests).
  `TriggerResponse` declared only `task_id`, so the plural key landed in
  `model_extra` while the `task_ids` *property* -- which normalizes `task_id` --
  shadowed it and returned `[]`. Both accessors therefore reported nothing.
  `TriggerResponse` now folds the plural wire key into `task_id` before validation.
- The `TRIGGER_ACTION_RESPONSE` replay fixture claimed a scalar `task_id` that no
  appliance ever sends, which is why the shadowing survived: the doctest asserting
  `.task_id` passed against a fixture that did not match the live wire. The fixture
  is corrected to the captured shape.
- `trigger(inputs=...)` is documented accurately: it arrives as top-level
  `vars.inputs`, and does **not** populate `vars.input.params` (which stays `{}` on
  this route). A trigger declaring `inputVariables` expects those values as
  top-level body keys, not nested under `inputs`.

## [0.10.1] - 2026-07-16

### Fixed
- **A self-hosted mirror built by `content_catalog.write_tree` could not install any
  solution pack.** The artifact and icon were copied only into the numbered build
  dir, while `info.json` / `build.json` went to both it and `latest/`. That asymmetry
  is fatal: the appliance defaults `buildNumber` to the literal `"latest"` when an
  install request omits it, so it fetched `{name}-{ver}/latest/{name}-{ver}.zip` and
  got a 404. `write_tree` now copies the artifact and icon into `latest/` as well,
  matching what the appliance actually fetches. The module contract is corrected --
  it previously specified a `latest/` copy for `info.json` only, and the tests
  asserted the artifact only under the numbered build, which is why this survived.
- The download 404 surfaces as `Unable to download <name> file. Please check the
  network connection to <repo>` -- the appliance catches connection and client errors
  in one block, so a missing artifact is reported as a connectivity problem. That
  message sends you debugging the network, the repo host, and TLS trust; none of it
  is the cause. This is now documented on `solution_packs.install`.

### Added
- `solution_packs.install(build_number=)` -- send an explicit `buildNumber` instead
  of letting the appliance fall back to the repo's `latest` path. Useful against a
  repo whose `latest` alias is missing or stale.

## [0.10.0] - 2026-07-16

### Added
- **Multi-instance MCP server + instance registry.** `pyfsr.instances.InstanceRegistry`
  maps a short alias (`"206"`, `"ga"`) to a resolved `EnvConfig` and hands out
  cached clients, so one agent process can reach several appliances without
  re-wiring host/auth. Config lives in `~/.pyfsr/instances.toml` (or
  `$PYFSR_INSTANCES`); each entry either points at an existing `FSR_*` env file
  (credentials stay there) or inlines the same `[fortisoar]` shape
  `EnvConfig.from_config_file` already understands. The bundled MCP server takes
  an optional `instance` argument per tool and gains a `list_instances`
  meta-tool; with no config file it falls back to a single `"default"` instance
  from the `FSR_*` environment, so existing single-box callers are unaffected.
  New `pyfsr-mcp` entrypoint (needs the `mcp` extra).
- `EnvConfig.from_mapping()` -- build config from an already-parsed `[fortisoar]`
  mapping (the full document or the inner table), reusing the same auth/host
  parsing as `from_config_file` without re-reading a file.
- Agent tools `list_agent_sessions` / `get_agent_session` -- read the FortiAI
  Agentic Assistant chat store. The assistant connector's machine name varies by
  deployment, so both accept a `connector` override.
- **`client.actors`** -- the actors *union* (`/api/3/actors`), spanning the
  `Person` / `Appliance` / `ApiKey` subtypes that share the single `actors`
  table. `list()` parses each record into its concrete model per `@type`;
  `get(title)` resolves by exact title. Because titles are **not unique** on a
  live box, `find_by_title(title)` returns every match so the ambiguity `get()`
  hides is inspectable.
- **`client.reporting`** -- report definitions (`/api/3/reporting`) as typed
  `Report` records. Lookups match on `displayName`; the entity has no `name`.
- **`client.rules`** -- delivery rules and channels from the rule-engine app
  (`list_delivery_rules()`, `list_channels()`, `get_delivery_rule()`,
  `get_channel()`) plus crudhub preprocessing rules
  (`list_preprocessing_rules()`, `get_preprocessing_rule()`). The rule engine's
  dual proxy root (`/rule/api/` vs `/api/rule/api/`, build-dependent) is probed
  and cached internally, so callers never see it.
- **`client.views.app()` / `.navigation_sections()`** -- the left-hand
  navigation view as a typed `NavigationView`, with `section_titles` instead of
  hand-walking `config["navigation"]`.
- **Content Hub AI agents (8.0.0+)** -- `ContentType.AI_AGENT` plus
  `search_installed_ai_agents()`, `search_available_ai_agents()`, and
  `get_installed_ai_agent(name_or_label)` (exact match, unlike the fuzzy
  `search_*`/`find_*` methods).
- **`client.ai.get_mcp_config(name_or_uuid)`** -- resolve one registered MCP
  server in a single filtered round-trip (vs scanning `mcp_configs()`).
- New typed models: `AIAgent`, `Report`, `NavigationView`, `DeliveryRule`,
  `RuleChannel`, `PreprocessingRule` -- every field set transcribed from live
  8.0.0 responses.

### Changed
- **Config-export resolution now routes through typed SDK APIs** instead of raw
  `client.get`/`post` calls: the actor, report, delivery-rule, rule-channel,
  preprocessing-rule, AI-agent, navigation, MCP-config, and export-template
  resolvers all use the surfaces above. Live-verified byte-identical wire output
  against the previous raw path -- no behavior change. `_get_picklist_iri` is
  deliberately left raw (the typed path costs 3+ GETs vs one).
- `Appliance` and `ApiKey` now declare `title` (always `None` -- only `Person`
  rows populate the shared `actors` table's title column), so reading `.title`
  across the `Actor` union no longer raises `AttributeError`.

### Fixed
- `client.ai.get_mcp_config()` no longer mistakes an empty response for a match:
  the collection GET uses `extract_members`, not `_as_list` (which coerces a bare
  `{}` into a phantom one-element list).
- **Docs: the solution-pack picklist merge rule was wrong.** The export/import
  guide said picklists are "left as-is" under `whenExists="keep"` and that "a pack
  that renames or reorders items will not change them unless you overwrite". Both
  are false. `"keep"` preserves your **additions** -- locally-added items survive
  and nothing is deleted -- but the pack's own items are still **upserted by uuid**,
  so a local edit to a pack-shipped item is overwritten. Verified two ways on
  8.0.0: live (a recoloured pack item reverted to the pack's colour) and in the
  appliance source (`PicklistNameConfig::import` points the bundle's payload at
  the matching existing row's `@id`, re-appending only items the bundle doesn't
  ship). The records (`replace`, uuid-matched) and modules (additive merge) rows
  were confirmed correct.

## [0.9.0] - 2026-07-15

### Added
- **Playbook version control** -- `client.playbooks` now exposes the
  `workflow_versions` snapshot history (the editor's "Versions" tab):
  `list_versions()`, `get_version()`, `create_version()`,
  `restore_version()`, `delete_version()`, and `diff_versions()`. The diff
  is client-side (FortiSOAR has no diff endpoint); it compares two
  snapshots' step graphs by uuid, surfacing added/removed/changed steps,
  routes, and groups. New typed models: `PlaybookVersion`, `VersionDiff`,
  `VersionStepDelta`, `CreateVersionRequest`. CLI mirrors all six verbs
  under `pyfsr playbook versions` (`list` / `get` / `create` / `restore` /
  `delete` / `diff`).
- **`pyfsr appliance content-hub sync`** -- pull the Content Hub catalog +
  artifacts from REPOSERVER via `csadm package content-hub sync` (forced
  by default; `--no-force` for a scheduled sync). Gated by `--yes`.
- `--sudo-password` CLI flag (and `PYFSR_APPLIANCE_SUDO_PASSWORD` env) for
  key-auth boxes that still need sudo creds for `csadm`.

### Changed
- **Transport is hidden from the public API.** `Appliance` now accepts only
  connection kwargs (`host`, `user`, `key_path`, …) -- the `transport=` and
  `facts=` constructor params and the `.transport` / `.facts` properties are
  removed. `box.run(argv)` is the escape hatch for arbitrary commands;
  `box.db.resolve_db()` exposes DB resolution. Transport classes
  (`Transport`, `SSHTransport`, `make_transport`, …) are no longer
  re-exported from `pyfsr.cli.appliance`; import from
  `pyfsr.cli.appliance.transport` directly only when needed.
- `PlaybookVersion.json` property renamed to `.snapshot` (avoid shadowing
  pydantic v2's `BaseModel.json()` method, which confused mypy).
- README: fixed stale MCP module path (`pyfsr.mcp` → `pyfsr.agent.mcp`),
  dev install (`uv sync --extra dev` → `uv sync`), and documented all six
  CLI groups (was "two").

## [0.6.7] - 2026-06-22

### Added
- `FortiSOAR(..., dry_run=False)` is now a real constructor parameter (stored as
  `client.dry_run`). When True, mutating requests (POST/PUT/PATCH/DELETE) are not
  sent -- they are logged and a synthetic 200 whose body echoes the would-be request
  (`{dryRun, method, url, params, data}`) is returned, so a caller's write path runs
  without touching the appliance. Reads pass through unchanged. Previously callers
  (e.g. alertforge) set `dry_run` as an ad-hoc attribute the client silently ignored.
- `client.picklists.validate_record_fields(module, fields)`: dry-run picklist
  resolution that returns the misses (`[{field, value, picklist, valid_values}, ...]`)
  without mapping or writing -- empty list means every picklist field resolves cleanly.
  Lets a caller validate friendly-value mappings before committing a write.
- `pyfsr appliance` gained three csadm/RabbitMQ verbs (all live-validated against a
  FortiSOAR appliance -- FSR 7.6.x / RabbitMQ 3.13.2):
  - `appliance db getsize` -- `csadm db --getsize`, the database footprint broken
    out by data class (primary / audit / workflow / archived). Parsed from csadm's
    `<class> : <size>` report into a structured table (`db getsize --json/--csv`
    supported); `db_cmds.getsize_raw()` exposes the unparsed text. Distinct from
    `db list`, which sizes each Postgres DB via `pg_database_size`.
  - `appliance mq permissions --all-vhosts` -- the per-vhost permission matrix
    (enumerates vhosts and runs `list_permissions -p <vhost>` for each, with a
    `vhost` column). The bare `mq permissions` still covers only the default `/`.
  - `appliance certs regenerate <hostname>` -- regenerate the self-signed TLS cert
    via `csadm certs --generate <hostname>` (the documented fix for the expired-cert
    "Unable to load API credentials from cache or DAS" failure). Gated by `--yes`;
    restart services afterwards. New `pyfsr.cli.appliance.certs` module.
- `pyfsr.cli.appliance.host` -- typed OS resource metrics over SSH (no sudo):
  `meminfo`/`loadavg`/`process_rss(regex)`/`disk`, plus `snapshot()` which gathers
  mem/swap/load/per-process RSS/disk in one round-trip and returns a typed
  `HostSnapshot` (with `.summary()`). CLI: `appliance host snapshot|mem|rss`.
- `appliance mq purge <queue>` and `appliance mq purge-workflows` -- the latter
  releases a stuck-worker backlog by purging the `fsr-cluster/celery` queue and
  recycling `celeryd` (SIGKILL by default so systemd respawns a clean pool against
  the empty queue; `--graceful` for the csadm warm-stop path), then restarting
  `cyops-integrations-agent`. Returns a typed `WorkflowPurgeReport`. Also
  `mq.queue_depth`/`nonempty_queues`/`purge_queue`. All gated by `--yes`.
- `appliance service stop|start|systemctl` -- `csadm` stop/start plus a direct
  `systemctl <action> <unit>` escape hatch (`--signal` for `kill`); mutating
  actions gated by `--yes`, read-only ones (`is-active`/`status`) ungated.

### Changed
- Appliance command return types are now typed dataclasses instead of loose
  `str` / `(headers, rows)` tuples, so inputs and outputs are clear from the docs:
  - `service.services()` → `list[ServiceState]` (parsed `csadm services --status`,
    ANSI-stripped, `running: bool`); `service.restart/stop/start/systemctl` →
    `ServiceActionResult` (`.ok`); `service.listeners()` → `list[Listener]`.
  - `mq.queues/consumers/permissions` → `list[QueueInfo|Consumer|Permission]`;
    `mq.vhosts` → `list[str]`.
  - `ha.nodes()` → `list[HaNode]`, `ha.health()` → `HaHealth` (typed mem/swap/disk);
    `ha.nodes_raw`/`health_raw` keep the unparsed text.
  - `license.details()` → `LicenseDetails` (typed `total_users`/`remaining_days`);
    `license.show()` stays raw.
  - `db.list_databases()` → `list[DatabaseInfo]`; `db.getsize()` →
    `list[DataClassSize]` (adds `size_mb` normalising mixed kB/MB units).

### Fixed
- `appliance mq` listings (`vhosts`/`permissions`/`queues`/`consumers`) leaked
  RabbitMQ's column-header row as a bogus data record on modern RabbitMQ (≥3.8):
  `-q` alone no longer suppresses headers (confirmed live on 3.13.2 -- `list_vhosts`
  emitted a vhost literally named `name`). Listings now pass `--no-table-headers`.
- `client.playbooks.clone(uuid, new_name, *, collection=None, is_active=False)`:
  clone a playbook definition under a new name. Fetches the source with its
  steps/routes/groups inlined, regenerates **every** owned UUID (workflow + steps
  + routes + groups) and rewires all internal references (route
  `sourceStep`/`targetStep`, `triggerStep`, step `group`) via a single global
  UUID substitution, drops server-managed fields, and POSTs the copy. Defaults the
  clone to inactive so it can't fire on triggers before review; optionally re-homes
  it into a different collection.

## [0.6.6] - 2026-06-21

### Added
- Typed CRUD shortcuts for the common SOC record modules, mirroring the
  `client.alerts` pattern so callers stop hand-rolling raw `client.post(...)`:
  - `client.incidents` (`IncidentsAPI`) and `client.tasks` (`TasksAPI`):
    full `create`/`list`/`get`/`update`/`delete` with friendly picklist-value
    resolution (e.g. `status="Open"`, `severity="High"`) and a `record=` link
    that attaches the new record to a parent (e.g. a task linked to its alert);
    the relationship field is derived from the parent record's IRI.
  - `client.comments` (`CommentsAPI`): `create(content, record=...)` posts an
    analyst comment linked to one or more parent records of any module.
  Shared base `pyfsr.api._record_module.RecordModuleAPI`. 6 unit tests; live
  round-trip (create + link + delete for all three modules) validated on the dev box.
- `RecordSet.delete_by_query(query, hard=)`: bulk-delete every record matching a
  structured filter in one call via `DELETE /api/3/delete-with-query/<module>`
  (the route is DELETE-only and carries the filter as its body). Accepts a `Query`
  or raw `{logic, filters}` dict; rejects an empty filter so it can't wipe a whole
  module; `hard=True` purges via `$hardDelete`. 3 unit tests; live validated on the
  dev box (deleted 3 throwaway alerts by filter → `{"total_records_deleted": 3}`).
- `client.modules_admin.revert()`: discard **all** pending staged schema changes via
  `PUT /api/publish/revert` (the inverse of `publish()`) -- use it to abandon a
  half-built change or clear a wedged staged draft. Appliance-wide, like publish;
  synchronous (no DB-migrate 503 window). 1 unit test; live validated (reverted a
  pending staged change → `{"status": "reverted"}`, staging back to 0 pending).
- `client.views` (`ViewsAPI`): resolve a module's **active** system view template
  (SVT) layout via `GET /api/views/1/modules-<module>-<kind>` -- `views.detail(module)`,
  `views.listing(module)`, `views.form(module)`, plus generic `views.resolve(module,
  kind=)`. A module can carry duplicate `isDefault: true` SVT rows, so the live layout
  must be resolved through this endpoint, never picked by name/flag. 4 unit tests; live
  validated on the dev box (resolved detail UUID confirmed among the raw SVT rows).

## [0.6.4] - 2026-06-20

### Added
- `client.user_settings`: per-user preferences API (`UserSettingsAPI`). `all()` /
  `get(key, default=)` read the calling user's `@settings` blob via
  `GET /api/3/actors/current` (with `/`-separated key traversal); `set(key, value)`
  writes via the only path that persists, `PUT /api/3/user_settings/current/<key>`.
  The module docstring encodes the known footguns (the `/current/`-only write path,
  500/405 on `…/<uuid>`, 404 on `/api/3/settings`, and the silent no-op when writing
  `@settings` on `actors/current`). Live read+write validated.
- `pyfsr playbook check-fresh`: Level-1 catalog freshness probe. Compares the cached
  `fsr_playbooks` reference catalog's provenance (`_catalog_meta`) against a live SOAR
  via cheap GETs (`/api/version`, `/api/publish/error`, `$limit=0` row counts) and reports
  publish/version/add-delete drift. Exit 0 = fresh, 2 = drift, 1 = unstamped/error. New
  `pyfsr.playbook_freshness` module holds the unit-testable comparison logic.

### Fixed
- `pyfsr appliance logs`: corrected the service→log-path map for FortiSOAR 7.6.x -- the
  auth log is `cyops-auth/das.log` (not `cyops-auth.log`), the api app log is `prod.log`,
  the workflow engine is `fsr-workflow.log`, and postman moved under `cyops-routing-agent/`;
  added `gateway`/`notifier`/`connectors`/`celery` aliases and corrected the `logs scan`
  systemd unit names. `logs tail` now raises `FileNotFoundError` on a missing path instead
  of returning an empty string. Validated live against FSR 7.6.5.
- `pyfsr appliance` device-UUID resolution: read the install-time `/home/csadmin/device_uuid`
  file (the value the `cyberpgsql`/`elastic` passwords were provisioned with) **before**
  falling back to `csadm license --get-device-uuid`. On an entitlement-drifted box the latter
  returns a different UUID that fails Postgres auth, which broke every `db` verb and content-DB
  discovery. Fixes DB access on drifted appliances; validated live.

## [0.6.3] - 2026-06-20

### Added
- Author playbooks in YAML and deploy them to FortiSOAR. New `pyfsr.authoring.compile_playbook_yaml()`
  bridges the `fsr_playbooks` compiler (YAML → FSR import envelope), and
  `client.workflow_collections.compile_yaml()` / `import_from_yaml()` compile + push via the
  existing `import_export` write path.
- `pyfsr playbook` CLI group: `compile` (offline), `validate` (offline), and `deploy`
  (`--replace`, `--dry-run`) over the API client.
- Optional extra `pyfsr[playbooks]` pulling in the `fsr_playbooks` compiler; the core
  library never imports it.

## [0.6.2] - 2026-06-20

### Added
- `pyfsr appliance service`: status, liveness (wedge detection via endpoint probes), restart, and listeners.
- `pyfsr appliance mq`: RabbitMQ diagnostics -- queue health (messages, consumers, backlogs), consumers, vhosts, and permissions.
- `pyfsr appliance logs`: tail (service aliases + raw paths) and error scanning (journalctl rollup).
- Comprehensive validation suite: 45 unit tests covering all appliance CLI families, offline demo, and live example script.

## [0.6.0] - 2026-06-20

### Added
- `pyfsr` console CLI with an `appliance` command group (`db` / `facts` / `transport` /
  `info`) for SSH-driven appliance operations, including a write-guarded `db` verb.
- `modules_admin`: verified `delete_module()` (discard-staging + relationship-referrer
  detach, then publish) and `remove_field()`, plus a relationship-referrer scan; correct
  `uniqueConstraint` object shape on field create. `delete_module(drop_orphan_tables=...)`
  reclaims the physical tables the API leaves orphaned, via the appliance CLI.
- `import_config` / `export_config`: treat config import as a publish -- 503 tolerance
  during migrate, refusal on risky (table-rename) changes, and post-import verification.
- Typed `solution_packs` install/uninstall, an `Appliance` actor, and picklist IRI
  tightening; semantic IRI NewTypes (`PicklistIRI` / `RecordIRI`) across the records
  surface.
- Roles + import-config APIs and an expanded connector/playbook/collection surface;
  `find_installed_connectors()` partial-match search; `pack_connector` bundler with
  connector-config validation.
- Query DSL: pydantic-backed `QueryBody`/`FilterLeaf`/`FilterGroup`/`SortSpec` models
  (`Query.model()` returns the typed body), an operator knowledge base
  (`OPERATOR_SPECS` with per-operator arity/category) that validates value shape and
  suggests fixes for unsupported operators (e.g. `isnotnull` → `isnull value=False`),
  and a shipped field/relationship KB (`pyfsr.fields`) so `Query(module=...)` can
  validate field paths and relationship dot-walks.
- `PlaybooksAPI.get_definition()` / `bulk_upsert()` / `query()` for the playbook-definition
  surface at `/api/3/workflows`, including the bulk re-push path and body-filter queries.
- `client.ai` (`AIApi`): drive the FortiAI agentic investigation service.
  - `investigate_alert()` / `start_alert_investigation()` / `wait_for_result()` /
    `get_status()` / `get_result()` -- trigger and poll the triage pipeline
    (normalize → hypothesize → plan → gather over MCP → verdict).
  - `enable_features()` / `features_enabled()` -- the AI features / terms-acceptance
    gate (`publicValues.ai_feature` in System Settings).
  - `list_providers()` / `list_llm_configs()` / `create_llm_config()` /
    `test_llm_config()` / `delete_llm_config()` -- LLM reasoning-profile management.
  - `list_mcp_servers()` / `validate_mcp_server()` / `register_mcp_server()` /
    `delete_mcp_server()` -- MCP-server registration for the investigation agents.
- Agent tool registry (`pyfsr.tools`, also exposed via `python -m pyfsr.mcp`):
  `investigate_alert`, `get_investigation_result`, and `list_ai_config` tools.

## [0.4.0] - 2026-06-15

### Added
- `Query.changed()` / `Query.in_all()` and the `changed` / `in_all` trigger-condition
  operators.
- `RecordSet.upsert()` and `RecordSet.bulk_upsert()` (insert-or-update via
  `/api/3/upsert/<module>` and `/api/3/bulkupsert/<module>`).
- `WorkflowCollectionsAPI.upsert()` / `bulk_upsert()` / `restore()` for the
  collection-specific re-push and recycle-bin lifecycle.
- `PlaybooksAPI.get(step_detail=True)` and `PlaybooksAPI.run_env()` for the per-step
  execution trace + Jinja run-context.
- `ConnectorsAPI.definition()` / `operations()` / `files()` for connector
  operation-definition and source-file discovery.
- `client.wf_tools` (`WfToolsAPI`): server-side Jinja rendering (`render` / `render_raw`)
  and global ("dynamic") variables (`dynamic_variables` / `dynamic_variable`).
- `PicklistsAPI.options(name)` -- the valid friendly values of a picklist.
- `PicklistsAPI.resolve_record_fields(..., strict=, report=)` -- actionable feedback
  on a friendly value that isn't in the picklist: `strict=True` raises
  `PicklistResolutionError` (new) naming the field/value/valid options; `report=[]`
  collects misses as `{field, value, picklist, valid_values}` without raising.
- `ModulesAPI.describe(with_values=)`, `format_module()` / `print_module()`,
  `search()`, `fields()`, `find_field()` -- module/field schema discovery, including
  each picklist field's accepted friendly vocabulary.
- `client.modules_admin` (`ModulesAdminAPI`): create modules, add/alter fields, and
  `publish()` staged schema changes (synchronous by default -- tolerates the transient
  migrate-cycle states and polls until the appliance is ready).

### Changed
- Error parsing now surfaces Symfony validation bodies (`detail` / `violations` /
  `title`), not just `message` -- previously these collapsed to "Unknown error occurred",
  hiding the real cause of a 400.

## [0.2.3] - 2024-01-03

### Added
- Created a `CHANGELOG.md` file.
- APIKey Validation logic in `APIKeyAuth`.

### Changed
- Pytest fixture to use both APIKey and User/Pass Auth
- Moved order of params in Auth initialization

### Fixed
- Issue with `APIKeyAuth` not validating the API Key correctly.
