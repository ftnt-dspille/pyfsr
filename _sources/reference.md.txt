# API Reference

The complete, auto-generated reference for every pyfsr module and class.

## Module overview

- **Client** -- main FortiSOAR client ({class}`pyfsr.client.FortiSOAR`)
- **Records** -- generic CRUD over any module ({class}`pyfsr.records.RecordSet`)
- **Query** -- fluent query DSL ({class}`pyfsr.query.Query`)
- **Pagination** -- Hydra page helpers ({class}`pyfsr.pagination.HydraPage`, {func}`pyfsr.pagination.paginate`)
- **Models** -- typed Pydantic records (`Alert`, `Incident`, …)
- **Config** -- environment-driven setup ({class}`pyfsr.config.EnvConfig`)
- **Instances** -- named multi-appliance client registry ({class}`pyfsr.instances.InstanceRegistry`)
- **Agent tools and MCP** -- live in the separate `fsr-agentic-toolkit`
  package (`pyfsr-mcp` hands off to it); setup and usage in
  [AI & Agents](guides/ai-agents.md)

## Typed vs raw returns

One precise type per surface: record reads return the module's Pydantic model,
list/query return a `HydraPage` of models, and every model keeps dict-style
access (`rec["name"]`, `.get(...)`) so key-reading callers keep working. The
untouched wire shape is one `raw=True` away on the surfaces that offer it.

This table is the **contract**: `tests/unit/test_documented_contracts.py`
executes every row against fakes, so a change to a return type fails CI until
this table is updated in the same commit. Add a row only together with its
verifier.

| Surface | Returns | Raw escape |
|---|---|---|
| `client.records(module).get(ref)` | the module's model (`Alert` for alerts) | `raw=True` → plain dict |
| `client.records(module).list()` | `HydraPage` of models | `raw=True` → page of dicts |
| `client.records(module).query(q)` | `HydraPage` of models | `raw=True` → page of dicts |
| `client.records(module).iterate(q)` | iterator of models | `raw=True` → iterator of dicts |
| `client.records(module).first(q)` | model or `None` | `raw=True` → dict or `None` |
| `client.records(module).count(q)` | `int` (`None` when the server omits the total) | -- |
| `client.records(module).exists(q)` | `bool` | -- |
| `client.records(module).create(data)` | the module's model | -- |
| `client.records(module).update(ref, data)` | the module's model | -- |
| `client.records(module).delete(ref)` | `None` | -- |
| `client.alerts.get(ref)` -- every legacy module accessor | the same typed model, dict-compatible (`raw["name"]` works) | -- |
| `client.alerts.list()` | `HydraCollection` page of models | -- |
| `client.comments.get(ref)` | `Comment` | -- |
| `client.picklists.values(name)` | `list[PicklistItem]` | -- |
| `client.picklists.reverse_resolve(iri)` | `PicklistResolution` | -- |
| `client.search(term)` | `GlobalSearchResult` | -- |
| `client.playbooks.trigger_by_name(name)` | `TriggerResponse` | -- |
| `client.playbooks.list(...) / find(...)` | `list[Workflow]` (dict-compatible records) | -- |
| `client.playbooks.match(pred) / match_across(...)` | `list[Workflow]` | -- |
| `client.playbooks.manual_on_module(module)` | `list[ManualTriggerInfo]` (derived rows, not wire entities) | -- |
| `client.playbooks.create_playbook(...) / clone(...) / update(...) / ensure_active(...)` | the created/updated `Workflow` | -- |
| `client.playbooks.manual_inputs() / retrieve_manual_input(pk)` | `list[ManualInput]` / `ManualInput` (deprecated delegates) | -- |
| `client.playbooks.start(run) / retry(run)` | `TriggerResponse` (+`url`) / `RetryResult` | -- |
| `client.playbooks.resume(...)` | `ManualInputResume` | -- |
| `client.playbooks.terminate(run)` | `TerminateResult` | -- |
| `client.playbooks.count()` | `RunCount` | -- |
| `client.playbooks.log_list(...) / query_logs(...)` | `HydraCollection` of `RunSummary` | -- |
| `client.playbooks.update_manual_input(pk, fields)` | `ManualInput` (full-record PUT) | -- |
| `client.playbooks.create_playbooks(rows) / upsert_playbooks(rows)` | `HydraCollection` of `Workflow` / `UpsertSummary` | -- |
| `client.playbooks.historical_steps(task_id)` | `list[HistoricalStep]` | -- |
| `client.playbooks.query(query)` | `list[Workflow]` / `HydraPage` / `Projection` (dict-compatible) | -- |
| `client.playbooks.diagnose_run(...)` | `DiagnoseReport` | -- |
| `client.playbooks.run_origin(run) / run_origins(runs)` | `RunOrigin` / `list[RunOrigin]` (derived: person, system_trigger, called, schedule, system) | -- |
| `client.playbooks.set_step_timeout(step) / clear_step_timeout(step)` | `WorkflowStep` | -- |
| `client.audit.activities()` | `RecordPage[AuditActivity]` | -- |
| `client.audit.lifecycle(uuid)` | `RecordLifecycle` | -- |
| `client.users.whoami()` | `WhoAmI` | -- |
| `client.users.get_roles(user) / get_teams(user)` | `list[Role]` / `list[Team]` | -- |
| `client.users.add_roles(user, ...) / remove_roles(...) / set_roles(...)` (and `*_teams`) | `MembershipChange` (read back from the box) | -- |
| `client.appliances.list() / get(ref)` | `list[Appliance]` / `Appliance` | -- |
| `client.appliances.get_roles(ref) / get_teams(ref)` | `list[Role]` / `list[Team]` | -- |
| `client.appliances.add_roles(ref, ...) / remove_roles(...) / set_roles(...)` (and `*_teams`) | `MembershipChange` (read back from the box) | -- |
| `client.roles.role_map()` | `NameUuidMap` | -- |
| `client.views.resolve(module)` | `SystemViewTemplate` | -- |
| `client.wf_tools.render(expr)` | the Jinja result value itself -- any JSON shape by design (allowlisted) | `render_raw()` → `JinjaRender` |
| `client.connectors.install(...) / install_from_file(...) / install_from_dir(...)` | `InstalledConnector` (`wait=True` → `InstallJobStatus`) | -- |
| `client.connectors.connector_detail(name)` | `ConnectorDefinition` | -- |
| `client.connectors.config_schema(name)` | `list[ConfigSchemaField]` | -- |
| `client.connectors.healthcheck_all([...])` | `HealthcheckReport` (mapping view keyed by name; `.failures`) | -- |
| `client.connectors.configurations_by_location(name)` | `list[ConfigurationLocation]` | -- |
| `client.connectors.install_dependencies(name)` | `DependencyInstallResult` | -- |
| `client.connectors.output_schema(name, op)` | `OutputSchemaResult` | -- |
| `client.connectors.set_operation_roles(op_id, roles)` | `Operation` | -- |
| `client.connectors.save_ingestion_metadata(...) / trigger_ingestion(...)` | `IngestionMetadata` / `TriggerResponse` | -- |
| `client.connectors.dev_edit(id) / dev_read_file / dev_write_file / dev_publish` | `DevWorkspace` / `DevFileContent` / `DevFileWriteResult` / `InstalledConnector` | -- |
| `client.connectors.republish(name)` | `RepublishResult` | -- |
| `client.schedules.set_enabled(name, b) / enable(name) / disable(name)` | `ScheduledTask` (full-record PUT) | -- |
| `client.schedules.trigger_now(...)` | `TriggerNowResult` | -- |
| `client.schedules.audit(name)` | `ScheduleAudit` (derived health report) | -- |
| `client.workflow_collections.create_collections(rows)` | `HydraCollection` of `WorkflowCollection` | -- |
| `client.workflow_collections.deploy(...)` | `DeployReport` (derived; `dry_run=True` plans without changes) | -- |
| `client.workflow_collections.import_export_zip(...)` | `ImportZipReport` (derived) | -- |
| `client.log_forwarding.list() / get(ref) / create(...) / update(...) / delete(ref)` | `list[SyslogConfig]` / `SyslogConfig \| None` / `SyslogConfig` / `SyslogConfig` / `None` | -- |
| `client.routers.list() / first()` | `list[Router]` / `Router \| None` | -- |
| `client.tags.map_names()` | `TagIriMap` (`{name: IRI}` mapping view) | -- |
| `client.api_keys.grants(name) / ensure_team(name)` | `ApiKeyGrants` (derived names) / `ApiKeyGrants` | -- |
| `client.system_settings.get_root() / get_named(name) / update(...)` | `SystemSettings` (PUT answers the full record) | -- |
| `client.system_settings.set_development_mode(...) / get_development_mode()` | `SystemSettings` / `DevelopmentMode` | -- |
| `client.system_settings.get_playbook_log_config() / set_playbook_log_config(...)` | `PlaybookLogConfig` / `PlaybookLogConfig` (returns the stored settings) | -- |
| `client.user_settings.delete(key) / clear_view_template(module)` | `None` (DELETE answers no body) | -- |
| `client.auth_config.set(...) and the set_* helpers` | `AuthConfigSetResult` (`{"response": "Success"}` on change, HTTP-200 WARN on same value) | -- |
| `client.modules.list() / search(q) / describe(m) / fields(m) / find_field(...)` | `list[ModuleEntry]` / `list[ModuleEntry]` / `ModuleDescribe` / `list[ModuleField]` / `list[FieldHit]` (derived schema summaries) | -- |
| `client.search.run_persisted(...) / query_related(...) / system_queries.run(uuid)` | `HydraPage` (query-engine JSON-LD envelope; members stay dicts) | -- |
| `client.app_config.get() / update_navigation(...) and the nav helpers` | `SystemViewTemplate` (the app-config row; `remove`/`ensure` return `None` on no-op) | -- |
| `client.system.version() / permissions() / feature_access() / cluster_health()` | `VersionInfo` / `PermissionMap` / `FeatureAccess` / `list[ClusterNodeHealth]` | -- |
| `client.system.flex_license_status() / deploy_flex_license(...)` | `FlexLicenseStatus` / `FlexDeployResult` (deploy report is derived) | -- |
| `client.view_templates.bulk_upsert_templates(rows) / set_default_template(row)` | `HydraCollection[SystemViewTemplate]` (the full upserted/promoted row in `hydra:member`) | -- |
| `client.multitenancy.playbook_alias(name) / users.change_password(old, new)` | `PlaybookAlias` (derived) / `ChangePasswordResult` | -- |
| `client.export_config.create_template(tmpl) and the simplified/internal creators` | `ExportTemplate` row (typed; `options` as `ExportOptions`) | -- |
| `client.agents.heartbeat(agentId)` | `AgentHeartbeat` (the queued health-check row, not an immediate pong) | -- |
| `client.modules_admin.create_module(...)` | `StagingModelMetadata` (the staged module row) | -- |
| `client.modules_admin.add_field(...) / set_field_type(...)` | `StagingModelMetadata` (the staged row after the edit) | -- |
| `client.modules_admin.set_module_settings(...) / remove_field(...)` | `StagingModelMetadata` (the staged row after the edit) | -- |
| `client.modules_admin.field_from_spec(spec) / fields_from_specs(...)` | `AttributeMetadata` (derived builder, dict-compatible at the staging boundary) | -- |
| `client.modules_admin.get_view_templates(module) / create_view_templates(module)` | `list[SystemViewTemplate]` / `HydraCollection[SystemViewTemplate]` | -- |
| `client.modules_admin.publish() / revert()` | `PublishResult` (`status` `Success`/`reverted`, `last_publish_time`) | -- |
| `client.modules_admin.delete_module(...)` | `DeleteModuleReport` (derived client-side report; `published` carries a `PublishResult`) | -- |
| `client.ai.tokens(tid) / session_tokens(sid) / span_children(spid)` | `TokenUsage \| None` (None when the totals are absent) / `list[TraceSpan]` | -- |
| `client.ai.traces().purge_older_than(...)` | `None` (the endpoint answers no body) | -- |
| `client.ai.llm_assignments() / assign_llm(...) / create_llm_config(...)` | `LLMAssignmentMap` (`{agent: LLMAssignment}`, mapping-style) / `list[LLMConfig]` | -- |
| `client.ai.enable_features(...) / activate_agent(...)` | `SystemSettings` (the updated root record) / `AgentActivateResult` | -- |
| `client.ai.mcp_server_names() / mcp_tool_catalog()` | `MCPServerNameMap` / `MCPToolCatalog` (both mapping-style) | -- |
| `client.ai.register_and_verify(cfg) / export_mcp_server_tools(...)` | `RegisteredMCPServer` (derived merge) / `list[MCPToolsExport]` | -- |
| `client.ai.describe_agent_mcp_servers(...)` | `list[AgentMCPServerRef]` | -- |
| `client.ai.insights.templates() / find_investigations(alert)` | `list[InsightTemplate]` / `list[InvestigationRunRef]` | -- |
| `client.ai.hypothesis_evidence(task) / agent_input_schema(...)` | `HypothesisEvidence` (derived) / `AgentInputSchema` (mapping-style) | -- |
| `client.ai.import_agent(path)` | `ImportedAgent` (the import echo: agent record + raw manifest under `data`) | -- |
| `client.import_config.set_options(...) / trigger(...)` | `ImportJobResult` / `ImportTriggerResult` (`status.result` `Started import`) | -- |

## Full reference

The per-module pages below are auto-generated. They're listed flat (instead of
nested under the `pyfsr` package) so every module is one click from here.

```{toctree}
:maxdepth: 1
:caption: Core

autoapi/pyfsr/client/index
autoapi/pyfsr/records/index
autoapi/pyfsr/schema/index
autoapi/pyfsr/query/index
autoapi/pyfsr/pagination/index
autoapi/pyfsr/layout/index
autoapi/pyfsr/preprocessing/index
autoapi/pyfsr/fields/index
autoapi/pyfsr/config/index
autoapi/pyfsr/instances/index
autoapi/pyfsr/exceptions/index
autoapi/pyfsr/exports/index
```

```{toctree}
:maxdepth: 1
:caption: Endpoint APIs & models

autoapi/pyfsr/api/index
autoapi/pyfsr/models/index
autoapi/pyfsr/auth/index
```

```{toctree}
:maxdepth: 1
:caption: Playbook authoring

autoapi/pyfsr/authoring/index
```

```{toctree}
:maxdepth: 1
:caption: CLI, appliance & content

autoapi/pyfsr/cli/index
autoapi/pyfsr/api_index/index
autoapi/pyfsr/appliance/index
autoapi/pyfsr/repo/index
autoapi/pyfsr/content_catalog/index
autoapi/pyfsr/connector_dev/index
autoapi/pyfsr/widget_dev/index
```

```{toctree}
:maxdepth: 1
:caption: Advanced & internal

Advanced & internal <reference-advanced>
```
