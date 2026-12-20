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
        # delivery-rule actions and snapshots are the rule engine's stored JSON, handed back to restore unchanged
        "rules.py:RulesAPI.delivery_action",
        "rules.py:RulesAPI.mute_email",
        "rules.py:RulesAPI.use_in_app_only",
        # resolve_bulk() returns a transformed copy of the caller's own records
        # (picklist values mapped) -- the shape mirrors the input by design, like
        # the picklists resolve/reverse pair below.
        "_record_module.py:RecordModuleAPI.resolve_bulk",
        # install/uninstall/upgrade_connector queue connector commands on an
        # agent; the reference appliance has no agent framework at all (0
        # agent records AND 0 secure-message-exchange router records, so
        # agents.create() has no router to attach one to -- creating the
        # router is real appliance configuration).
        "agents.py:AgentsAPI.install_connector",
        "agents.py:AgentsAPI.uninstall_connector",
        "agents.py:AgentsAPI.upgrade_connector",
        # fsr-ai surfaces where no success shape is observable -- root-caused
        # live on 8.0.1 (two real investigations were run against a throwaway
        # alert, deleted after, at zero FortiAI token spend):
        # test_llm_config: POST /api/ai/llm/config/verify is refused for API
        # principals (403 AccessDenied) while other LLM-config writes succeed.
        # verify_llm_config: same refusal family -- the model catalog
        # (/api/ai/llm/models) is 403, so a native-provider profile cannot be
        # completed; and the LLM-config write path silently drops
        # modelname/baseurl/apikey on 8.0.1 (the POST echoes them but a fresh
        # GET shows nulls), so the retried GET .../verify 500s on the
        # incomplete profile.
        "ai.py:AIApi.test_llm_config",
        "ai.py:AIApi.verify_llm_config",
        # submit_feedback: the acceptance endpoint 400s on every body because
        # fsr-ai's openai_client.init_client crashes on
        # len(self.settings.apikey) when the task's fortisoar-provider profile
        # has apikey None -- a server-side bug read from the fsr-ai journal
        # (the route parses bodies fine: a list body answers the FastAPI 422).
        "ai.py:AIApi.submit_feedback",
        # span_lineage: the endpoint 500s server-side ("TracerStoreService" has
        # no attribute 'get_lineage') -- broken in fsr-ai, nothing to model.
        "ai.py:AITracesAPI.span_lineage",
        # get() returns the section's {key: value} map -- the key set is
        # section-specific and the values heterogeneous, arbitrary-map by design.
        "auth_config.py:AuthConfigAPI.get",
        # default_config() returns the config field->value map itself -- arbitrary
        # keys derived from the connector's schema by design (like
        # resolve_record_fields, there is no fixed shape to name).
        "connectors.py:ConnectorsAPI.default_config",
        # dev_list() is unreachable for REST principals on both reference
        # builds (live-verified 8.0.0 and 8.0.1): the development-entity route
        # is HMAC-gated ("Could not validate HMAC fingerprint" on its GET
        # subpaths) and its collection POST 500s on every body shape tried --
        # the dev-studio channel is not a plain REST surface.
        "connectors.py:ConnectorsAPI.dev_list",
        # import_config.wait_for_options returns the job-generated options
        # dict -- arbitrary per import content (the section -> include tree
        # the wizard builds from the zip), edited by the caller and PUT back.
        # The rest of the lifecycle is live-verified on 8.0.1 with a
        # self-produced config-export zip (export a tiny template ->
        # create_job -> generate_options -> wait_for_options -> set_options ->
        # trigger -> "Import Complete"; the identical config re-imported is a
        # net-zero merge): create_job returns the job uuid, set_options the
        # ImportJobResult record, trigger an ImportTriggerResult.
        "import_config.py:ImportConfigAPI.wait_for_options",
        # push_playbooks() deploys playbooks to real tenant appliances; the
        # reference appliance's only tenant record ("Self", a sample) is not
        # reachable, so the push answers "Tenant system is not reachable" and
        # no success shape is verifiable without a live tenant pair.
        "multitenancy.py:MultitenancyAPI.push_playbooks",
        # call_tool()/call_tool_at() return the called tool's own payload
        # (JSON-decoded content blocks -- each tool defines its own shape),
        # arbitrary by design like wf_tools.render(). call_tool_result() is
        # the typed wrapper for callers who want one shape.
        "native_mcp.py:NativeMCPApi.call_tool",
        "native_mcp.py:NativeMCPApi.call_tool_at",
        # resolve_record_fields / reverse_resolve_record_fields return the caller's
        # own arbitrary field dict with picklist IRIs substituted - a module's
        # fields have no model, so these two stay until the guard learns a
        # passthrough shape.
        "picklists.py:PicklistsAPI.resolve_record_fields",
        "picklists.py:PicklistsAPI.reverse_resolve_record_fields",
        # rule_engine_get() returns whatever JSON the rule-engine collection holds
        # -- shape varies by subpath (rules/, channels/, ...) by design, like render().
        "rules.py:RulesAPI.rule_engine_get",
        # deploy_license/deploy_license_public/install_flex_license need real
        # license material to answer: garbage tokens/keys are rejected with a
        # 400 before anything happens (verified on two reference appliances,
        # including the MT-licensed one), and a failed redemption spends a
        # FortiFlex token.
        "system.py:SystemAPI.deploy_license",
        "system.py:SystemAPI.deploy_license_public",
        "system.py:SystemAPI.install_flex_license",
        # license()/license_info_public() 400 on both reference appliances,
        # every param variant included (node_id=<the real node_id> from
        # license_identity(): "Invalid param passed") -- no usable shape to
        # name yet.
        "system.py:SystemAPI.license",
        "system.py:SystemAPI.license_info_public",
        # get_public_values() returns the root record's publicValues -- free-form,
        # appliance-defined settings JSON by design (like default_config()).
        "system_settings.py:SystemSettingsAPI.get_public_values",
        # The user-settings surface is the per-user free-form JSON store:
        # get/get_direct/all/get_view_template* read the stored content back
        # as-is and set/set_view_template write caller-defined JSON -- arbitrary
        # by design (like auth_config.get's section maps).
        "user_settings.py:UserSettingsAPI.all",
        "user_settings.py:UserSettingsAPI.get",
        "user_settings.py:UserSettingsAPI.get_direct",
        "user_settings.py:UserSettingsAPI.get_view_template",
        "user_settings.py:UserSettingsAPI.get_view_template_name",
        "user_settings.py:UserSettingsAPI.set",
        "user_settings.py:UserSettingsAPI.set_view_template",
        # render() returns the Jinja result value itself - any JSON shape by
        # design (scalars, lists, dicts); render_raw() returns the typed
        # JinjaRender envelope for callers that need the wire response.
        "wf_tools.py:WfToolsAPI.render",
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
