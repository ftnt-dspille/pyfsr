"""Search-quality regression for pyfsr api find: realistic agent tasks -> the method they need.

CASES tuned the ranking; HELD_OUT were written after tuning and never used to tune it. A miss
here means a rename or a new method hurt discoverability: improve the docstring's first line or
the synonyms in pyfsr.api_index, don't just edit the case.
"""

from pyfsr.api_index import find

CASES = [
    ("create an api key", {"fsr.api_keys.create", "fsr.api_keys.get_or_create", "fsr.api_keys.ensure_usable"}),
    ("get an api key's secret", {"fsr.api_keys.get_plaintext", "fsr.api_keys.ensure_usable"}),
    ("create a user", {"fsr.users.create", "fsr.users.get_or_create"}),
    ("reset a user's password", {"fsr.users.reset_password", "fsr.users.change_password"}),
    ("who am i", {"fsr.users.whoami"}),
    ("create an alert", {"fsr.alerts.create", "fsr.records(module).create"}),
    ("create a record in a custom module", {"fsr.records(module).create"}),
    ("update a record", {"fsr.records(module).update"}),
    ("hard delete a record", {"fsr.records(module).delete"}),
    ("query records with a filter", {"fsr.records(module).query", "fsr.query", "fsr.records(module).search"}),
    ("bulk upsert records", {"fsr.records(module).upsert", "fsr.records(module).bulk_upsert"}),
    ("add a comment to an alert", {"fsr.comments.create"}),
    ("upload an attachment", {"fsr.attachments.create_from_file", "fsr.attachments.create"}),
    ("run a playbook on a record", {"fsr.playbooks.trigger", "fsr.playbooks.run_and_wait"}),
    (
        "why did my playbook fail",
        {"fsr.playbooks.why_failed", "fsr.playbooks.run_failure", "fsr.playbooks.diagnose_run"},
    ),
    (
        "wait for a playbook run to finish",
        {"fsr.playbooks.wait_for_run", "fsr.playbooks.wait", "fsr.playbooks.run_and_wait"},
    ),
    ("terminate a running playbook", {"fsr.playbooks.terminate"}),
    (
        "import playbooks",
        {
            "fsr.playbooks.upsert_playbooks",
            "fsr.playbooks.create_playbooks",
            "fsr.import_config.import_file",
            "fsr.workflow_collections.import_export_zip",
            "fsr.workflow_collections.import_from_yaml",
        },
    ),
    ("healthcheck a connector", {"fsr.connectors.healthcheck"}),
    (
        "configure a connector",
        {
            "fsr.connectors.create_configuration",
            "fsr.connectors.upsert_configuration",
            "fsr.connectors.ensure_configured",
        },
    ),
    (
        "install a connector",
        {"fsr.connectors.install", "fsr.connectors.install_from_file", "fsr.connectors.ensure_version"},
    ),
    ("list connector actions", {"fsr.connectors.operations"}),
    ("install a connector on an agent", {"fsr.agents.install_connector"}),
    ("is the agent online", {"fsr.agents.is_alive", "fsr.agents.heartbeat"}),
    ("picklist values", {"fsr.picklists.values", "fsr.picklists.options"}),
    ("module fields", {"fsr.modules.fields", "fsr.modules.describe", "fsr.describe_module"}),
    ("create a schedule", {"fsr.schedules.create", "fsr.schedules.get_or_create"}),
    ("run a schedule now", {"fsr.schedules.trigger_now"}),
    ("license info", {"fsr.system.license", "fsr.system.license_info_public"}),
    ("fortisoar version", {"fsr.version", "fsr.system.version"}),
    ("create a role", {"fsr.roles.create", "fsr.roles.get_or_create"}),
    ("give a role module permissions", {"fsr.roles.grant_module_permissions"}),
    ("create a team", {"fsr.teams.create", "fsr.teams.get_or_create"}),
    (
        "pending manual input approvals",
        {"fsr.manual_input.list", "fsr.playbooks.manual_inputs", "fsr.manual_input.pending_for_record"},
    ),
    ("audit log of a record", {"fsr.audit.activities", "fsr.audit.lifecycle"}),
    (
        "install a connector from the content hub",
        {
            "fsr.connectors.install",
            "fsr.connectors.ensure_version",
            "fsr.content_hub.find_available_connector",
            "fsr.content_hub.search_available_connectors",
        },
    ),
    ("deploy a widget", {"fsr.widgets.publish", "fsr.widgets.upload", "fsr.widgets.deploy"}),
    (
        "export configuration",
        {"fsr.export_config.export_by_template_name", "fsr.export_config.export_by_template_uuid"},
    ),
    ("create a dashboard", {"fsr.dashboards.create"}),
    ("cluster health", {"fsr.system.cluster_health"}),
]

HELD_OUT = [
    ("make a new person account", {"fsr.users.create", "fsr.users.get_or_create"}),
    ("remove an incident", {"fsr.records(module).delete", "fsr.incidents.delete"}),
    ("look up a playbook by name", {"fsr.playbooks.find", "fsr.playbooks.resolve"}),
    ("list all agents", {"fsr.agents.list"}),
    (
        "get connector configuration",
        {"fsr.connectors.configurations", "fsr.connectors.list_configurations", "fsr.connectors.resolve_config"},
    ),
    (
        "count records",
        {"fsr.records(module).aggregate", "fsr.playbooks.count", "fsr.audit.count", "fsr.records(module).query"},
    ),
    ("disable a schedule", {"fsr.schedules.disable", "fsr.schedules.set_enabled"}),
    ("tasks on an incident", {"fsr.tasks.list", "fsr.records(module).list"}),
    ("approve a manual input", {"fsr.manual_input.approve", "fsr.manual_input.answer"}),
    ("set the default connector config", {"fsr.connectors.set_default_configuration"}),
    ("delete a team", {"fsr.teams.delete"}),
    (
        "playbook execution log",
        {
            "fsr.playbooks.log_list",
            "fsr.playbooks.query_logs",
            "fsr.playbooks.execution_history",
            "fsr.playbooks.get_execution",
        },
    ),
    ("stop a playbook", {"fsr.playbooks.terminate"}),
    ("module schema", {"fsr.modules.describe", "fsr.modules.fields", "fsr.describe_module"}),
    ("rest call to an endpoint pyfsr lacks", {"fsr.request", "fsr.get", "fsr.post"}),
]


def _top3(cases):
    hits = 0
    for q, want in cases:
        got = [m.path for m in find(q, limit=3)]
        hits += any(p in want for p in got)
    return hits / len(cases)


def test_tuned_cases_top3():
    assert _top3(CASES) >= 0.95


def test_held_out_top3():
    assert _top3(HELD_OUT) >= 0.85


def test_wide_independent_set():
    """120 cases written by an independent author (no view of the ranker), incl. typos and
    no-method tasks. NOTE: the synonym table was extended from this set's misses, so it is no
    longer held out; write a fresh set to measure generalisation."""
    from tests.unit.api_search_cases_wide import CASES as WIDE

    from pyfsr.api_index import search

    pos = [(q, w) for q, w, _ in WIDE if w]
    neg = [q for q, w, _ in WIDE if not w]
    assert _top3(pos) >= 0.85
    flagged = sum((not (h := search(q, 3))) or h[0].weak for q in neg)
    assert flagged >= len(neg) // 2
    wrongly_weak = sum(bool(h := search(q, 3)) and h[0].weak and any(x.method.path in w for x in h) for q, w in pos)
    assert wrongly_weak == 0


def test_fresh_untuned_set():
    """92 cases by a second independent author. Never tune the ranker on these: this is the honest
    accuracy figure (80% top-3 when written). If a change lifts it, check it didn't drop elsewhere."""
    from tests.unit.api_search_cases_fresh import CASES as FRESH

    assert _top3([(q, w) for q, w, _ in FRESH if w]) >= 0.78
