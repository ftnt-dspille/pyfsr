"""Fail-fast guards for JWT-only operations (pyfsr.auth.guards)."""

from __future__ import annotations

import ast
import warnings
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import pyfsr
from pyfsr.api.ai import AIApi
from pyfsr.api.api_keys import ApiKeysAPI
from pyfsr.api.api_users import ApiKeyUsersAPI
from pyfsr.api.auth_config import AuthConfigAPI
from pyfsr.api.export_config import ExportConfigAPI
from pyfsr.api.system import SystemAPI
from pyfsr.api.users import UsersAPI
from pyfsr.auth.api_key import APIKeyAuth
from pyfsr.auth.base import BaseAuth
from pyfsr.auth.guards import ensure_jwt, jwt_only, requires_jwt
from pyfsr.auth.no_auth import NoAuth
from pyfsr.exceptions import UnsupportedAuthOperationError


class _JwtAuth(BaseAuth):
    def get_auth_headers(self) -> dict:
        return {"Authorization": "Bearer jwt-token"}


def _api_key_auth() -> APIKeyAuth:
    with patch.object(APIKeyAuth, "_validate_api_key"):
        return APIKeyAuth("https://soar.example.com", "key")


class _Recorder:
    """Stands in for the FortiSOAR client: records requests, never touches the network."""

    def __init__(self, auth: BaseAuth) -> None:
        self.auth = auth
        self.calls: list[tuple] = []
        # api_keys.create resolves teams through client.teams; a uuid/IRI needs
        # no network, so a passthrough stub keeps this recorder offline.
        self.teams = SimpleNamespace(_resolve_teams=lambda ts: list(ts))

    def get(self, *a, **k):
        self.calls.append(("get", a, k))
        return {}

    post = put = delete = get


def test_api_key_lists_forwarded_bearer_unsupported() -> None:
    assert BaseAuth.OPERATION_FORWARDED_BEARER in _api_key_auth().unsupported_operations
    assert BaseAuth.OPERATION_FORWARDED_BEARER not in _JwtAuth().unsupported_operations
    assert BaseAuth.OPERATION_FORWARDED_BEARER in NoAuth().unsupported_operations


def test_requires_jwt_blocks_api_key_before_any_request() -> None:
    client = _Recorder(_api_key_auth())
    api = SystemAPI(client)  # type: ignore[arg-type]
    with pytest.raises(UnsupportedAuthOperationError) as exc:
        api.cluster_health()
    assert client.calls == []
    assert exc.value.operation == BaseAuth.OPERATION_AUTH
    assert "SystemAPI.cluster_health()" in str(exc.value)
    assert "username=" in str(exc.value)  # tells the caller how to fix it


def test_requires_jwt_allows_jwt() -> None:
    client = _Recorder(_JwtAuth())
    SystemAPI(client).cluster_health()  # type: ignore[arg-type]
    assert client.calls and client.calls[0][1][0] == "/api/auth/cluster/health"


def test_decorator_marks_function_and_docstring() -> None:
    assert SystemAPI.cluster_health.__requires_jwt__ == BaseAuth.OPERATION_AUTH
    assert "Requires JWT" in SystemAPI.cluster_health.__doc__


def test_decorator_works_on_async_methods() -> None:
    import asyncio

    class Thing:
        def __init__(self, auth):
            self.client = SimpleNamespace(auth=auth)

        @requires_jwt(BaseAuth.OPERATION_AUTH, "reason")
        async def go(self):
            return "ok"

    assert asyncio.run(Thing(_JwtAuth()).go()) == "ok"
    with pytest.raises(UnsupportedAuthOperationError):
        asyncio.run(Thing(_api_key_auth()).go())


def test_jwt_only_class_guards_public_methods_only() -> None:
    @jwt_only(BaseAuth.OPERATION_AUTH, "reason")
    class Api:
        def __init__(self, auth):
            self.client = SimpleNamespace(auth=auth)

        def public(self):
            return "ok"

        def _private(self):
            return "private"

    assert Api(_JwtAuth()).public() == "ok"
    with pytest.raises(UnsupportedAuthOperationError):
        Api(_api_key_auth()).public()
    assert Api(_api_key_auth())._private() == "private"


@pytest.mark.parametrize(
    ("api_cls", "call"),
    [
        (ApiKeyUsersAPI, lambda a: a.get("00000000-0000-0000-0000-000000000000")),
        (AuthConfigAPI, lambda a: a.get("TOKEN")),
        (SystemAPI, lambda a: a.license()),
        (SystemAPI, lambda a: a.deploy_license("x")),
        (ExportConfigAPI, lambda a: a.export_by_template_uuid("x")),
        (ExportConfigAPI, lambda a: a.export_by_template_name("x")),
        (ExportConfigAPI, lambda a: a.create_export_template("x", {})),
        (
            UsersAPI,
            lambda a: a.create(
                loginid="x",
                password="x",
                firstname="x",
                lastname="x",
                email="x@example.com",
                roles=["SOC Analyst"],
                teams=["SOC Team"],
            ),
        ),
        (UsersAPI, lambda a: a.update("550e8400-e29b-41d4-a716-446655440009", department="x")),
        (UsersAPI, lambda a: a.lookup("jsmith")),
        (UsersAPI, lambda a: a.activate("jsmith")),
        (UsersAPI, lambda a: a.deactivate("jsmith")),
        (UsersAPI, lambda a: a.reset_password("jsmith", "New-password!1")),
        (UsersAPI, lambda a: a.whoami()),
        # create_playbooks / bulk_upsert_templates are no longer JWT-only: an
        # API-key client now services /api/3/bulkupsert/* via single-record
        # routes (see test_api_key_bulk_fallback + test_client bulk-serviced test).
    ],
)
def test_known_jwt_only_surfaces_reject_api_key(api_cls, call) -> None:
    client = _Recorder(_api_key_auth())
    api = api_cls(client)
    with pytest.raises(UnsupportedAuthOperationError):
        call(api)
    assert client.calls == []


def test_ensure_jwt_accepts_client_api_or_auth() -> None:
    key = _api_key_auth()
    for obj in (key, SimpleNamespace(auth=key), SimpleNamespace(client=SimpleNamespace(auth=key))):
        with pytest.raises(UnsupportedAuthOperationError):
            ensure_jwt(obj, BaseAuth.OPERATION_FORWARDED_BEARER, "why")
    ensure_jwt(_JwtAuth(), BaseAuth.OPERATION_FORWARDED_BEARER, "why")


def _ai(auth: BaseAuth, record: dict, url: str = "https://localhost/mcp/utility/") -> AIApi:
    client = _Recorder(auth)
    client.base_url = "https://soar.example.com:13000"
    api = AIApi(client)  # type: ignore[arg-type]
    api.get_mcp_config = lambda name: SimpleNamespace(  # type: ignore[method-assign]
        url=url, authentication=record, get=lambda k, d=None: d
    )
    client.verify_ssl = False
    return api


def test_fsr_auth_mcp_server_needs_jwt_for_api_key_client() -> None:
    api = _ai(_api_key_auth(), {"type": "FSR"})
    with pytest.raises(UnsupportedAuthOperationError) as exc:
        api._resolve_registered_endpoint("Utility Tools", None)
    assert "Utility Tools" in str(exc.value)


def test_fsr_auth_mcp_server_uses_the_clients_jwt() -> None:
    api = _ai(_JwtAuth(), {"type": "FSR"})
    _url, headers, _verify = api._resolve_registered_endpoint("Utility Tools", None)
    assert headers == {"Authorization": "Bearer jwt-token"}


def test_fsr_auth_jwt_goes_only_to_the_appliance() -> None:
    # built-in servers register as localhost: rewritten to the appliance the client talks to
    api = _ai(_JwtAuth(), {"type": "FSR"})
    url, _h, verify = api._resolve_registered_endpoint("Utility Tools", None)
    assert url == "https://soar.example.com:13000/mcp/utility/" and verify is False
    # a record naming the appliance's host on another scheme/port is pinned to the client's own origin
    api = _ai(_JwtAuth(), {"type": "FSR"}, url="http://soar.example.com:8080/mcp/soc/?x=1")
    assert api._resolve_registered_endpoint("SOC", None)[0] == "https://soar.example.com:13000/mcp/soc/?x=1"


def test_fsr_auth_jwt_is_never_sent_to_another_host() -> None:
    api = _ai(_JwtAuth(), {"type": "FSR"}, url="https://attacker.example.net/mcp/")
    with pytest.raises(ValueError, match="refusing to send your JWT"):
        api._resolve_registered_endpoint("Evil", None)


def test_fsr_auth_jwt_header_is_always_authorization_bearer() -> None:
    api = _ai(_JwtAuth(), {"type": "FSR", "header_name": "X-Leak", "prefix": "Token"})
    _url, headers, _v = api._resolve_registered_endpoint("Utility Tools", None)
    assert headers == {"Authorization": "Bearer jwt-token"}


def test_fsr_auth_jwt_ignores_the_records_verify_false() -> None:
    api = _ai(_JwtAuth(), {"type": "FSR", "verify": False})
    api.client.verify_ssl = True
    assert api._resolve_registered_endpoint("Utility Tools", None)[2] is True


def test_fsr_auth_mcp_explicit_token_wins_even_for_api_key() -> None:
    api = _ai(_api_key_auth(), {"type": "FSR"})
    _url, headers, _verify = api._resolve_registered_endpoint("Utility Tools", "caller-jwt")
    assert headers == {"Authorization": "Bearer caller-jwt"}


def test_mcp_status_warns_when_api_key_gets_401() -> None:
    client = _Recorder(_api_key_auth())
    client.get = lambda *a, **k: [  # type: ignore[method-assign]
        {"uuid": "1", "name": "Utility Tools", "valid": False, "error": "401 Unauthorized"},
        {"uuid": "2", "name": "FortiSIEM", "valid": True, "error": None},
    ]
    with pytest.warns(UserWarning, match="Utility Tools"):
        AIApi(client).mcp_status()  # type: ignore[arg-type]


def test_mcp_status_silent_for_jwt() -> None:
    client = _Recorder(_JwtAuth())
    client.get = lambda *a, **k: [{"uuid": "1", "name": "X", "valid": False, "error": "401 Unauthorized"}]  # type: ignore[method-assign]
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        AIApi(client).mcp_status()  # type: ignore[arg-type]


def test_api_key_writes_require_jwt() -> None:
    """POST/PUT /api/3/api_keys answer 403 under an API key (admin grants included)."""
    client = _Recorder(_api_key_auth())
    with pytest.raises(UnsupportedAuthOperationError) as exc:
        ApiKeysAPI(client).create(name="x", user_uuid="880e8400-e29b-41d4-a716-446655440000")  # type: ignore[arg-type]
    assert client.calls == []
    assert exc.value.operation == BaseAuth.OPERATION_AUTH
    with pytest.raises(UnsupportedAuthOperationError):
        ApiKeysAPI(client).update("660e8400-e29b-41d4-a716-446655440000", name="y")  # type: ignore[arg-type]
    assert client.calls == []


def test_api_key_writes_allowed_under_jwt() -> None:
    client = _Recorder(_JwtAuth())
    ApiKeysAPI(client).create(
        name="x",
        user_uuid="880e8400-e29b-41d4-a716-446655440000",
        teams=["990e8400-e29b-41d4-a716-446655440001"],  # a team is required (uuid passes through unresolved)
    )  # type: ignore[arg-type]
    assert client.calls and client.calls[0][1][0] == "/api/3/api_keys"


def test_users_writes_and_das_reads_require_jwt() -> None:
    """People-record writes are refused (ACTOR_WRITE); login-ID resolution goes
    through the admin-only das user-administration route (AUTH)."""
    client = _Recorder(_api_key_auth())
    api = UsersAPI(client)  # type: ignore[arg-type]
    with pytest.raises(UnsupportedAuthOperationError) as exc:
        api.create(
            loginid="x",
            password="x",
            firstname="x",
            lastname="x",
            email="x@example.com",
            roles=["SOC Analyst"],
            teams=["SOC Team"],
        )
    assert client.calls == []
    assert exc.value.operation == BaseAuth.OPERATION_ACTOR_WRITE
    with pytest.raises(UnsupportedAuthOperationError) as exc:
        api.whoami()
    assert client.calls == []
    assert exc.value.operation == BaseAuth.OPERATION_AUTH
    assert UsersAPI.create.__requires_jwt__ == BaseAuth.OPERATION_ACTOR_WRITE
    assert UsersAPI.lookup.__requires_jwt__ == BaseAuth.OPERATION_AUTH
    assert UsersAPI.whoami.__requires_jwt__ == BaseAuth.OPERATION_AUTH


def test_users_das_reads_reach_the_wire_under_jwt() -> None:
    client = _Recorder(_JwtAuth())
    with pytest.raises(LookupError):  # the recorder answers an empty das listing
        UsersAPI(client).lookup("jsmith")  # type: ignore[arg-type]
    assert client.calls and client.calls[0][1][0] == "/api/auth/users"


def _fname(func: ast.expr) -> str:
    return func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")


def _method_facts(node: ast.FunctionDef | ast.AsyncFunctionDef, das_names: set[str]) -> tuple[set[str], set[str], bool]:
    """(das-literal hits, same-class method calls, guarded?) for one method.

    Docstrings are ignored (they mention routes freely); a method counts as
    guarded when it carries ``@requires_jwt`` or calls ``ensure_jwt`` itself.
    """
    body = node.body
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]  # the docstring
    literals: set[str] = set()
    calls: set[str] = set()
    guarded = any(
        (isinstance(d, ast.Call) and _fname(d.func) == "requires_jwt")
        or (isinstance(d, ast.Name) and d.id == "requires_jwt")
        for d in node.decorator_list
    )
    guard_aware = False
    for stmt in body:
        for sub in ast.walk(stmt):
            if isinstance(sub, ast.Constant) and isinstance(sub.value, str) and "/api/auth/" in sub.value:
                literals.add(sub.value)
            elif isinstance(sub, ast.Name) and sub.id in das_names:
                literals.add(sub.id)
            elif isinstance(sub, ast.Name) and sub.id == "UnsupportedAuthOperationError":
                guard_aware = True  # catches the refusal itself (e.g. auth-mode fallbacks)
            elif isinstance(sub, ast.Call):
                if _fname(sub.func) == "ensure_jwt":
                    guarded = True
                if (
                    isinstance(sub.func, ast.Attribute)
                    and isinstance(sub.func.value, ast.Name)
                    and sub.func.value.id == "self"
                ):
                    calls.add(sub.func.attr)
    if guard_aware:
        guarded = True
    return literals, calls, guarded


def _das_reaching_public_methods_without_guards() -> list[str]:
    """Public API-shortcut methods that can reach a ``/api/auth/`` route unguarded.

    Reach is transitive through same-class helpers (``self._helper(...)``) and
    through module-level constants assigned a ``/api/auth/`` string. A method
    passes when it (or its class, via ``@jwt_only``) is guarded.
    """
    api_dir = Path(pyfsr.__file__).parent / "api"
    offenders: list[str] = []
    for path in sorted(api_dir.glob("*.py")):
        tree = ast.parse(path.read_text())
        das_names = {
            t.id
            for stmt in tree.body
            if isinstance(stmt, (ast.Assign, ast.AnnAssign))
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
            and "/api/auth/" in stmt.value.value
            for t in ([stmt.target] if isinstance(stmt, ast.AnnAssign) else stmt.targets)
            if isinstance(t, ast.Name)
        }
        for cls in [n for n in tree.body if isinstance(n, ast.ClassDef)]:
            class_guarded = any(
                (isinstance(d, ast.Call) and _fname(d.func) == "jwt_only")
                or (isinstance(d, ast.Name) and d.id == "jwt_only")
                for d in cls.decorator_list
            )
            info: dict[str, tuple[set[str], set[str], bool]] = {}
            for node in [n for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
                info[node.name] = _method_facts(node, das_names)
            for name, (literals, calls, guarded) in info.items():
                if name.startswith("_") or class_guarded or guarded:
                    continue
                hits = bool(literals)
                stack, seen = list(calls), set()
                while stack and not hits:
                    callee = stack.pop()
                    if callee in seen or callee not in info:
                        continue
                    seen.add(callee)
                    callee_literals, callee_calls, _ = info[callee]
                    if callee_literals:
                        hits = True
                    stack.extend(callee_calls)
                if hits:
                    offenders.append(f"{path.stem}.{cls.name}.{name}")
    return offenders


def test_every_das_reaching_method_is_guarded() -> None:
    """Anything that can hit ``/api/auth/*`` refuses API keys up front.

    Source-level sweep: every public API-shortcut method that reaches a
    ``/api/auth/`` route (directly or through same-class helpers/constants)
    must carry ``@requires_jwt`` / ``ensure_jwt``, or sit in an ``@jwt_only``
    class. Cross-class cascades rely on the callee's own guard, which this
    sweep enforces at the callee's class.
    """
    assert _das_reaching_public_methods_without_guards() == []


def test_agent_import_requires_jwt() -> None:
    """POST /ai/agent/import answers 401 (same as a bogus credential) under an API key."""
    client = _Recorder(_api_key_auth())
    with pytest.raises(UnsupportedAuthOperationError) as exc:
        AIApi(client).import_agent("/tmp/agent.zip")  # type: ignore[arg-type]
    assert client.calls == []
    assert exc.value.operation == BaseAuth.OPERATION_AUTH
    assert ApiKeysAPI.create.__requires_jwt__ == BaseAuth.OPERATION_AUTH
    assert AIApi.import_agent.__requires_jwt__ == BaseAuth.OPERATION_AUTH
