"""Independent eval set for the pyfsr method-search feature.

Each case is (query, acceptable_paths, category).

Paths use three forms:
  fsr.<group>.<method>          e.g. fsr.alerts.create
  fsr.<method>                  client-level, e.g. fsr.version_tuple
  fsr.records(module).<method>  generic RecordSet, e.g. fsr.records(module).upsert

acceptable_paths lists every method that genuinely performs the task.
Negative cases (category "negative") have an empty set: pyfsr has no method
for the task.
"""

CASES = [
    # --- records, alerts, tasks, comments, attachments, files, feeds, search ---
    (
        "open a new alert for the suspicious PowerShell on host ws-14",
        {"fsr.alerts.create", "fsr.records(module).create"},
        "alerts",
    ),
    ("pull up the alert with this uuid from the webhook", {"fsr.alerts.get", "fsr.records(module).get"}, "alerts"),
    (
        "creat a new alrt for the phishng email my user reported",
        {"fsr.alerts.create", "fsr.records(module).create"},
        "typo:alerts",
    ),
    (
        "how many incidents are still open at high severity",
        {"fsr.records(module).count", "fsr.records(module).aggregate"},
        "incidents",
    ),
    ("close out task 42 and mark it done", {"fsr.tasks.update", "fsr.records(module).update"}, "tasks"),
    ("drop a note on this incident saying the handover is done", {"fsr.comments.create"}, "comments"),
    (
        "show me what people have commented on the alert",
        {"fsr.comments.list", "fsr.records(module).comments"},
        "comments",
    ),
    (
        "attach the forensic zip I exported to the case",
        {"fsr.attachments.create_from_file", "fsr.attachments.create"},
        "attachments",
    ),
    ("push this csv onto the box so a playbook can read it", {"fsr.files.upload", "fsr.files.upload_many"}, "files"),
    (
        "bulk insrt 2000 indicators wihout firing their triggers",
        {"fsr.feeds.insert", "fsr.feeds.indicators", "fsr.records(module).bulk_insert"},
        "typo:feeds",
    ),
    ("ingest the STIX bundle our TI vendor sent", {"fsr.feeds.stix_bundle"}, "feeds"),
    (
        "create the incident and wait until its on-create playbook finishes",
        {"fsr.records(module).create_and_wait"},
        "records",
    ),
    (
        "restore the record I accidentally deleted from the recycle bin",
        {"fsr.records(module).restore", "fsr.records(module).restore_if_deleted"},
        "records",
    ),
    ("search every module at once for the word ransomware", {"fsr.search.search"}, "search"),
    (
        "run the saved dataset called Critical Alerts and show me the matches",
        {"fsr.system_queries.run"},
        "system_queries",
    ),
    # --- client-level and schema ---
    ("list the modules on the box", {"fsr.list_modules", "fsr.modules.list"}, "modules"),
    (
        "describe the fields of the incidents module",
        {"fsr.describe_module", "fsr.modules.describe", "fsr.modules.fields"},
        "modules",
    ),
    ("which module has a field named cve_id", {"fsr.modules.find_field"}, "modules"),
    ("what FortiSOAR version is this box running", {"fsr.version", "fsr.system.version"}, "system"),
    ("is this box on 8.0.1 or newer, I want it as a numeric tuple", {"fsr.version_tuple"}, "system"),
    ("is native MCP switched on for this appliance", {"fsr.supports_native_mcp"}, "client"),
    ("check my payload against the live schema before I send it, without posting", {"fsr.schema.check"}, "schema"),
    # --- modules_admin, picklists, views, navigation, user settings ---
    (
        "add a text field called device_owner to our custom module in staging",
        {"fsr.modules_admin.add_field", "fsr.modules_admin.ensure_field"},
        "modules_admin",
    ),
    ("publish the staged schema changes live", {"fsr.modules_admin.publish"}, "modules_admin"),
    ("which modules still have unpublished changes", {"fsr.modules_admin.pending_changes"}, "modules_admin"),
    (
        "what are the allowed values for the severity dropdown",
        {"fsr.picklists.options", "fsr.picklists.values"},
        "picklists",
    ),
    ("convert the friendly value High into the IRI the API wants", {"fsr.picklists.resolve"}, "picklists"),
    (
        "add an option called Quarantined to the status picklist",
        {"fsr.picklists.add_option", "fsr.picklists.get_or_create_option"},
        "picklists",
    ),
    ("which list layout is active for alerts", {"fsr.views.listing"}, "views"),
    (
        "add a Threat Intel item to the sidebar navigation",
        {"fsr.app_config.add_navigation_item", "fsr.app_config.ensure_navigation_item"},
        "app_config",
    ),
    ("set my alerts detail page to use the compact template", {"fsr.user_settings.set_view_template"}, "user_settings"),
    # --- connectors ---
    (
        "install the FortiEDR connector from the hub at 2.1.0",
        {"fsr.connectors.install", "fsr.connectors.ensure_version"},
        "connectors",
    ),
    ("upload a connector tgz I built and install it", {"fsr.connectors.install_from_file"}, "connectors"),
    ("is the VirusTotal configuration reachable right now", {"fsr.connectors.healthcheck"}, "connectors"),
    ("run the lookup operation on the Okta connector against this user", {"fsr.connectors.execute"}, "connectors"),
    (
        "creat a new config for the splnk connector using these creds",
        {"fsr.connectors.create_configuration", "fsr.connectors.upsert_configuration"},
        "typo:connectors",
    ),
    (
        "turn on data ingestion for the Splunk config, run the whole wizard",
        {"fsr.connectors.data_ingest_wizard", "fsr.connectors.ensure_ingestion"},
        "connectors",
    ),
    (
        "kick off the ingestion right now instead of waiting for the schedule",
        {"fsr.connectors.trigger_ingestion"},
        "connectors",
    ),
    ("is ingestion healthy for this configuration, read only", {"fsr.connectors.ingestion_status"}, "connectors"),
    (
        "export an installed connector as a zip, configs included",
        {"fsr.connectors.export", "fsr.export_config.export_connector"},
        "connectors",
    ),
    (
        "publish my edited connector from the dev workspace onto the appliance",
        {"fsr.connectors.dev_publish"},
        "connectors",
    ),
    # --- widgets ---
    ("upload and deploy my custom widget tgz", {"fsr.widgets.deploy"}, "widgets"),
    ("deploy the widgte only if that version isn't already live", {"fsr.widgets.ensure_deployed"}, "typo:widgets"),
    ("export the SOC dashboard with every widget it needs", {"fsr.widgets.export_dashboard"}, "widgets"),
    # --- playbooks, manual input, workflow collections, wf tools ---
    ("fire the enrichment playbook and wait for it to finish", {"fsr.playbooks.run_and_wait"}, "playbooks"),
    (
        "why did the last phishing playbook run fail",
        {"fsr.playbooks.why_failed", "fsr.playbooks.run_failure"},
        "playbooks",
    ),
    ("retry the failed run from the step that broke", {"fsr.playbooks.retry"}, "playbooks"),
    ("kill a run that is stuck waiting", {"fsr.playbooks.terminate"}, "playbooks"),
    (
        "approve the manul input the playbok is waiting on",
        {"fsr.manual_input.approve", "fsr.manual_input.answer", "fsr.playbooks.resume"},
        "typo:manual_input",
    ),
    ("which playbooks call the FortiMail connector", {"fsr.playbooks.find_using_connector"}, "playbooks"),
    ("list the playbooks that start on an alert trigger", {"fsr.playbooks.find_by_trigger_type"}, "playbooks"),
    (
        "history of executions for the phishing playbook, newest first",
        {"fsr.playbooks.execution_history", "fsr.playbooks.search_executions"},
        "playbooks",
    ),
    ("when did the enrich playbook last run", {"fsr.playbooks.last_run"}, "playbooks"),
    ("create a playbook definition from this json", {"fsr.playbooks.create_playbook"}, "playbooks"),
    ("give the connector step a 120 second timeout", {"fsr.playbooks.set_step_timeout"}, "playbooks"),
    ("make sure the scheduled playbook is actve again", {"fsr.playbooks.ensure_active"}, "typo:playbooks"),
    ("per-step timing for run 9981, slow steps flagged", {"fsr.playbooks.step_timeline"}, "playbooks"),
    ("push my playbook yaml onto the box", {"fsr.workflow_collections.import_from_yaml"}, "workflow_collections"),
    (
        "turn a live collection back into authored yaml",
        {"fsr.workflow_collections.export_to_yaml"},
        "workflow_collections",
    ),
    (
        "render this jinja template against a sample record context",
        {"fsr.wf_tools.render", "fsr.playbooks.render_jinja"},
        "wf_tools",
    ),
    ("set the global variable SOC_MAILBOX", {"fsr.wf_tools.set_dynamic_variable"}, "wf_tools"),
    ("read the value of the global variable API_BASE", {"fsr.wf_tools.dynamic_variable"}, "wf_tools"),
    # --- solution packs and content hub ---
    (
        "install the Phishing Response solution pack at 2.0",
        {"fsr.solution_packs.install", "fsr.solution_packs.ensure_installed"},
        "solution_packs",
    ),
    ("package my solution pack as a zip export", {"fsr.solution_packs.export_pack"}, "solution_packs"),
    ("which hub items have newer versions waiting", {"fsr.content_hub.updates"}, "content_hub"),
    ("apply every available hub update", {"fsr.content_hub.update_all"}, "content_hub"),
    ("is an import job running on the box right now", {"fsr.content_hub.running_installs"}, "content_hub"),
    (
        "find the Cisco ASA connector in the hub catalog",
        {"fsr.content_hub.find_available_connector", "fsr.content_hub.find_uninstalled_connector"},
        "content_hub",
    ),
    ("uninstal the solution pack named Legacy Ticket Sync", {"fsr.solution_packs.uninstall"}, "typo:solution_packs"),
    # --- users, roles, teams ---
    ("onboard a new analyst account for jane.doe@corp.example", {"fsr.users.create"}, "users"),
    ("disable the account of someone who left", {"fsr.users.deactivate"}, "users"),
    ("who am i logged in as rigth now", {"fsr.users.whoami", "fsr.users.identify"}, "typo:users"),
    (
        "create a role called SOC Tier 2 and give it module permissions",
        {"fsr.roles.create", "fsr.roles.grant_module_permissions"},
        "roles",
    ),
    (
        "create the Threat Hunting team under the SOC parent team",
        {"fsr.teams.create", "fsr.teams.add_parents"},
        "teams",
    ),
    # --- AI, API keys, system settings, SAML, multitenancy ---
    ("start an AI investigation of alert 77 and return immediately", {"fsr.ai.start_alert_investigation"}, "ai"),
    ("list the LLM reasoning profiles that are configured", {"fsr.ai.list_llm_configs"}, "ai"),
    ("retrieve the plaintext of an existing API key", {"fsr.api_keys.get_plaintext"}, "api_keys"),
    (
        "turn on development mode so I can edit custom connectors",
        {"fsr.system_settings.set_development_mode"},
        "system_settings",
    ),
    ("map the IdP's Analyst role to our Tier1 role", {"fsr.saml.set_role_mapping"}, "saml"),
    ("create a dedicated tenant for customer X", {"fsr.multitenancy.add_dedicated_tenant"}, "multitenancy"),
]

NEGATIVE_CASES = [
    ("generate a PDF report of this incident for the customer", set(), "negative"),
    ("text the on-call analyst's phone when a critical alert lands", set(), "negative"),
    ("set up a Kanban board showing tasks in columns by status", set(), "negative"),
    ("open a support case with Fortinet TAC about the box", set(), "negative"),
    ("screenshot the SOC overview dashboard as a PNG", set(), "negative"),
    ("register the analyst's phone for mobile push approvals", set(), "negative"),
    ("pull the browser JavaScript console errors from an analyst's session", set(), "negative"),
    ("point a custom domain at the customer login page", set(), "negative"),
    ("translate the step names of this playbook into Spanish", set(), "negative"),
    ("draw a network topology diagram of the devices our connectors talk to", set(), "negative"),
    ("email the weekly SOC dashboard as a PDF to management", set(), "negative"),
    ("build a Grafana panel from SOC metrics", set(), "negative"),
]

CASES = CASES + NEGATIVE_CASES
