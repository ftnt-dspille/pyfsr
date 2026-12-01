"""Public ``*API`` methods return one precise type: no bare dicts, no unions with dict.

A public method (every non-underscore method of an ``*API`` / ``*Api`` class in
``pyfsr.api``) must not return:

* a bare ``dict`` / ``dict[...]`` / ``Any`` / ``list[dict...]`` (a dict the caller
  indexes by string key with no type behind it), or a union of a model with such a
  dict (``Model | dict``), so the caller cannot tell which it got;
* a ``typed=`` parameter: a switch that changes the return type. Methods return the
  typed model and accept the removed argument only through ``**legacy`` with a
  DeprecationWarning (see ``pyfsr.api.base.legacy_typed``).

``ALLOWLIST`` holds the ``file.py:Class.method`` keys still waiting for a model
or a single return type. It can only shrink: a fixed key must be removed, and a
stale key (renamed, removed, or already precise) fails the second test.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

API_DIR = Path(__file__).resolve().parents[2] / "src" / "pyfsr" / "api"

_DICT_LIKE = {"dict", "Dict", "Any"}


def _members(node: ast.expr) -> list[ast.expr]:
    """Flatten a ``A | B | None`` annotation into its members."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _members(node.left) + _members(node.right)
    return [node]


def _head(node: ast.expr) -> str:
    if isinstance(node, ast.Subscript):
        return _head(node.value)
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return ast.unparse(node)


def _is_dict_like(member: ast.expr) -> bool:
    """``dict``, ``dict[...]``, ``Any``, or ``list[dict...]`` / ``list[Any]``."""
    head = _head(member)
    if head in _DICT_LIKE:
        return True
    if head == "list" and isinstance(member, ast.Subscript):
        inner = member.slice
        return isinstance(inner, ast.expr) and _is_dict_like(inner)
    return False


def return_problem(returns: ast.expr | None) -> str | None:
    """Return ``"bare"``, ``"union"`` or ``None`` (precise) for a return annotation."""
    if returns is None:
        return None
    members = [m for m in _members(returns) if not (isinstance(m, ast.Constant) and m.value is None)]
    dict_members = [m for m in members if _is_dict_like(m)]
    if not dict_members:
        return None
    if len(members) == len(dict_members):
        return "bare"
    return "union"


def _has_typed_param(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    return any(arg.arg == "typed" for arg in fn.args.args + fn.args.kwonlyargs)


def _public_methods() -> Iterator[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    for path in sorted(API_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for cls in tree.body:
            if not isinstance(cls, ast.ClassDef) or not cls.name.endswith(("API", "Api")):
                continue
            for node in cls.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.name.startswith("_"):
                    yield f"{path.name}:{cls.name}.{node.name}", node


def violations() -> dict[str, str]:
    """Map each public ``*API`` method that breaks the rules to its problem."""
    found: dict[str, str] = {}
    for key, fn in _public_methods():
        problem = return_problem(fn.returns)
        if problem:
            found[key] = f"{problem}: returns {ast.unparse(fn.returns)}"
        elif _has_typed_param(fn):
            found[key] = "typed= parameter (the return type must not depend on it)"
    return found


ALLOWLIST: frozenset[str] = frozenset(
    {
        "_record_module.py:RecordModuleAPI.create",
        "_record_module.py:RecordModuleAPI.get",
        "_record_module.py:RecordModuleAPI.list",
        "_record_module.py:RecordModuleAPI.resolve_bulk",
        "_record_module.py:RecordModuleAPI.update",
        "agents.py:AgentsAPI.heartbeat",
        "agents.py:AgentsAPI.install_connector",
        "agents.py:AgentsAPI.uninstall_connector",
        "agents.py:AgentsAPI.upgrade_connector",
        "ai.py:AIApi.activate_agent",
        "ai.py:AIApi.agent_input_schema",
        "ai.py:AIApi.assign_llm",
        "ai.py:AIApi.create_llm_config",
        "ai.py:AIApi.describe_agent_mcp_servers",
        "ai.py:AIApi.enable_features",
        "ai.py:AIApi.export_mcp_server_tools",
        "ai.py:AIApi.find_investigations",
        "ai.py:AIApi.hypothesis_evidence",
        "ai.py:AIApi.import_agent",
        "ai.py:AIApi.llm_assignments",
        "ai.py:AIApi.mcp_server_names",
        "ai.py:AIApi.mcp_tool_catalog",
        "ai.py:AIApi.register_and_verify",
        "ai.py:AIApi.submit_feedback",
        "ai.py:AIApi.test_llm_config",
        "ai.py:AIApi.verify_llm_config",
        "ai.py:AIInsightsAPI.templates",
        "ai.py:AITracesAPI.purge_older_than",
        "ai.py:AITracesAPI.session_tokens",
        "ai.py:AITracesAPI.span_children",
        "ai.py:AITracesAPI.span_lineage",
        "ai.py:AITracesAPI.tokens",
        "alerts.py:AlertsAPI.create",
        "alerts.py:AlertsAPI.get",
        "alerts.py:AlertsAPI.list",
        "alerts.py:AlertsAPI.update",
        "api_keys.py:ApiKeysAPI.ensure_team",
        "api_keys.py:ApiKeysAPI.grants",
        "app_config.py:AppConfigAPI.add_navigation_item",
        "app_config.py:AppConfigAPI.ensure_navigation_item",
        "app_config.py:AppConfigAPI.get",
        "app_config.py:AppConfigAPI.remove_navigation_item",
        "app_config.py:AppConfigAPI.set_navigation_visibility",
        "app_config.py:AppConfigAPI.update_navigation",
        "audit.py:AuditAPI.activities",
        "audit.py:AuditAPI.all_activities",
        "audit.py:AuditAPI.count",
        "audit.py:AuditAPI.get",
        "audit.py:AuditAPI.operations",
        "auth_config.py:AuthConfigAPI.get",
        "auth_config.py:AuthConfigAPI.set",
        "auth_config.py:AuthConfigAPI.set_api_key_retrievable",
        "auth_config.py:AuthConfigAPI.set_idle_timeout",
        "auth_config.py:AuthConfigAPI.set_max_session",
        "auth_config.py:AuthConfigAPI.set_token_lifetime",
        "comments.py:CommentsAPI.create",
        "comments.py:CommentsAPI.get",
        "comments.py:CommentsAPI.list",
        "comments.py:CommentsAPI.update",
        "connectors.py:ConnectorsAPI.config_schema",
        "connectors.py:ConnectorsAPI.configurations_by_location",
        "connectors.py:ConnectorsAPI.connector_detail",
        "connectors.py:ConnectorsAPI.default_config",
        "connectors.py:ConnectorsAPI.dev_edit",
        "connectors.py:ConnectorsAPI.dev_list",
        "connectors.py:ConnectorsAPI.dev_publish",
        "connectors.py:ConnectorsAPI.dev_read_file",
        "connectors.py:ConnectorsAPI.dev_write_file",
        "connectors.py:ConnectorsAPI.ensure_version",
        "connectors.py:ConnectorsAPI.healthcheck_all",
        "connectors.py:ConnectorsAPI.install",
        "connectors.py:ConnectorsAPI.install_dependencies",
        "connectors.py:ConnectorsAPI.install_from_dir",
        "connectors.py:ConnectorsAPI.install_from_file",
        "connectors.py:ConnectorsAPI.output_schema",
        "connectors.py:ConnectorsAPI.republish",
        "connectors.py:ConnectorsAPI.save_ingestion_metadata",
        "connectors.py:ConnectorsAPI.set_operation_roles",
        "connectors.py:ConnectorsAPI.trigger_ingestion",
        "export_config.py:ExportConfigAPI.create_export_template",
        "export_config.py:ExportConfigAPI.create_simplified_template",
        "export_config.py:ExportConfigAPI.create_template",
        "import_config.py:ImportConfigAPI.set_options",
        "import_config.py:ImportConfigAPI.trigger",
        "import_config.py:ImportConfigAPI.wait_for_options",
        "log_forwarding.py:LogForwardingAPI.create",
        "log_forwarding.py:LogForwardingAPI.delete",
        "log_forwarding.py:LogForwardingAPI.get",
        "log_forwarding.py:LogForwardingAPI.list",
        "log_forwarding.py:LogForwardingAPI.update",
        "modules.py:ModulesAPI.describe",
        "modules.py:ModulesAPI.fields",
        "modules.py:ModulesAPI.find_field",
        "modules.py:ModulesAPI.list",
        "modules.py:ModulesAPI.search",
        "modules_admin.py:ModulesAdminAPI.add_field",
        "modules_admin.py:ModulesAdminAPI.create_module",
        "modules_admin.py:ModulesAdminAPI.create_view_templates",
        "modules_admin.py:ModulesAdminAPI.delete_module",
        "modules_admin.py:ModulesAdminAPI.field_from_spec",
        "modules_admin.py:ModulesAdminAPI.fields_from_specs",
        "modules_admin.py:ModulesAdminAPI.get_view_templates",
        "modules_admin.py:ModulesAdminAPI.publish",
        "modules_admin.py:ModulesAdminAPI.remove_field",
        "modules_admin.py:ModulesAdminAPI.revert",
        "modules_admin.py:ModulesAdminAPI.set_field_type",
        "modules_admin.py:ModulesAdminAPI.set_module_settings",
        "multitenancy.py:MultitenancyAPI.playbook_alias",
        "multitenancy.py:MultitenancyAPI.push_playbooks",
        "native_mcp.py:NativeMCPApi.call_tool",
        "native_mcp.py:NativeMCPApi.call_tool_at",
        # resolve_record_fields / reverse_resolve_record_fields return the caller's
        # own arbitrary field dict with picklist IRIs substituted - a module's
        # fields have no model, so these two stay until the guard learns a
        # passthrough shape.
        "picklists.py:PicklistsAPI.resolve_record_fields",
        "picklists.py:PicklistsAPI.reverse_resolve_record_fields",
        "playbooks.py:PlaybooksAPI.clear_step_timeout",
        "playbooks.py:PlaybooksAPI.clone",
        "playbooks.py:PlaybooksAPI.count",
        "playbooks.py:PlaybooksAPI.create_playbook",
        "playbooks.py:PlaybooksAPI.create_playbooks",
        "playbooks.py:PlaybooksAPI.diagnose_run",
        "playbooks.py:PlaybooksAPI.ensure_active",
        "playbooks.py:PlaybooksAPI.find",
        "playbooks.py:PlaybooksAPI.find_by_route",
        "playbooks.py:PlaybooksAPI.find_by_trigger_type",
        "playbooks.py:PlaybooksAPI.find_referencing",
        "playbooks.py:PlaybooksAPI.find_using_connector",
        "playbooks.py:PlaybooksAPI.find_with_step_type",
        "playbooks.py:PlaybooksAPI.historical_steps",
        "playbooks.py:PlaybooksAPI.list",
        "playbooks.py:PlaybooksAPI.log_list",
        "playbooks.py:PlaybooksAPI.manual_inputs",
        "playbooks.py:PlaybooksAPI.manual_on_module",
        "playbooks.py:PlaybooksAPI.match",
        "playbooks.py:PlaybooksAPI.match_across",
        "playbooks.py:PlaybooksAPI.query",
        "playbooks.py:PlaybooksAPI.query_logs",
        "playbooks.py:PlaybooksAPI.resume",
        "playbooks.py:PlaybooksAPI.retrieve_manual_input",
        "playbooks.py:PlaybooksAPI.retry",
        "playbooks.py:PlaybooksAPI.set_step_timeout",
        "playbooks.py:PlaybooksAPI.start",
        "playbooks.py:PlaybooksAPI.terminate",
        "playbooks.py:PlaybooksAPI.update",
        "playbooks.py:PlaybooksAPI.update_manual_input",
        "playbooks.py:PlaybooksAPI.upsert_playbooks",
        "playbooks.py:PlaybooksAPI.validate_jinja",
        "roles.py:RolesAPI.role_map",
        "routers.py:RoutersAPI.first",
        "routers.py:RoutersAPI.list",
        "rules.py:RulesAPI.rule_engine_get",
        "schedules.py:SchedulesAPI.audit",
        "schedules.py:SchedulesAPI.disable",
        "schedules.py:SchedulesAPI.enable",
        "schedules.py:SchedulesAPI.set_enabled",
        "schedules.py:SchedulesAPI.trigger_now",
        "search.py:SearchAPI.query_related",
        "search.py:SearchAPI.run_persisted",
        "system.py:SystemAPI.cluster_health",
        "system.py:SystemAPI.deploy_flex_license",
        "system.py:SystemAPI.deploy_license",
        "system.py:SystemAPI.deploy_license_public",
        "system.py:SystemAPI.feature_access",
        "system.py:SystemAPI.flex_license_status",
        "system.py:SystemAPI.install_flex_license",
        "system.py:SystemAPI.license",
        "system.py:SystemAPI.license_info_public",
        "system.py:SystemAPI.permissions",
        "system.py:SystemAPI.version",
        "system_queries.py:SystemQueriesAPI.run",
        "system_settings.py:SystemSettingsAPI.allow_agent_upload",
        "system_settings.py:SystemSettingsAPI.get_development_mode",
        "system_settings.py:SystemSettingsAPI.get_named",
        "system_settings.py:SystemSettingsAPI.get_public_values",
        "system_settings.py:SystemSettingsAPI.get_root",
        "system_settings.py:SystemSettingsAPI.set_custom_code_execution",
        "system_settings.py:SystemSettingsAPI.set_development_mode",
        "system_settings.py:SystemSettingsAPI.set_playbook_debug_logging",
        "system_settings.py:SystemSettingsAPI.set_workflow_log_filter",
        "system_settings.py:SystemSettingsAPI.update",
        "tags.py:TagsAPI.map_names",
        "teams.py:TeamsAPI.team_map",
        "user_settings.py:UserSettingsAPI.all",
        "user_settings.py:UserSettingsAPI.clear_view_template",
        "user_settings.py:UserSettingsAPI.delete",
        "user_settings.py:UserSettingsAPI.get",
        "user_settings.py:UserSettingsAPI.get_direct",
        "user_settings.py:UserSettingsAPI.get_view_template",
        "user_settings.py:UserSettingsAPI.get_view_template_name",
        "user_settings.py:UserSettingsAPI.set",
        "user_settings.py:UserSettingsAPI.set_view_template",
        "users.py:UsersAPI.change_password",
        "users.py:UsersAPI.identify",
        "users.py:UsersAPI.lookup",
        "users.py:UsersAPI.reset_password",
        "users.py:UsersAPI.role_map",
        "users.py:UsersAPI.team_map",
        "users.py:UsersAPI.whoami",
        "view_templates.py:ViewTemplatesAPI.bulk_upsert_templates",
        "view_templates.py:ViewTemplatesAPI.set_default_template",
        "views.py:ViewsAPI.detail",
        "views.py:ViewsAPI.form",
        "views.py:ViewsAPI.listing",
        "views.py:ViewsAPI.resolve",
        "wf_tools.py:WfToolsAPI.dynamic_variable_record",
        "wf_tools.py:WfToolsAPI.dynamic_variables",
        "wf_tools.py:WfToolsAPI.render",
        "wf_tools.py:WfToolsAPI.render_raw",
        "wf_tools.py:WfToolsAPI.set_dynamic_variable",
        "workflow_collections.py:WorkflowCollectionsAPI.create_collections",
        "workflow_collections.py:WorkflowCollectionsAPI.deploy",
        "workflow_collections.py:WorkflowCollectionsAPI.import_export_zip",
    }
)


def test_public_api_methods_return_one_precise_type() -> None:
    bad = {key: problem for key, problem in violations().items() if key not in ALLOWLIST}
    assert not bad, (
        "public *API methods returning a bare dict / Any, a `Model | dict` union, "
        "or taking a typed= switch (fix the return type, or allowlist the key in "
        "tests/unit/test_return_types.py):\n  "
        + "\n  ".join(f"{key}: {problem}" for key, problem in sorted(bad.items()))
    )


def test_allowlist_has_no_stale_entries() -> None:
    current = violations()
    stale = sorted(key for key in ALLOWLIST if key not in current)
    assert not stale, (
        "allowlisted methods that now return a precise type (or were removed); "
        "drop them from ALLOWLIST in tests/unit/test_return_types.py:\n  " + "\n  ".join(stale)
    )
