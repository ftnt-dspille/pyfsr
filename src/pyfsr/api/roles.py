"""Role CRUD and module-permission management (``/api/3/roles``).

A FortiSOAR **role** bundles a set of ``ModulePermission`` records (one per module) that
together define what a user assigned that role can read, write, create, delete, and execute.
This API wraps the lifecycle operations that matter most for automation:

- **list / get / create** — discover roles by name or uuid, and create new ones.
- **grant_module_permissions** — the primary write operation. Module-level permissions
  live on ``/api/3/module_permissions`` but that collection is GET-only; the only write
  path is ``PUT /api/3/roles/{uuid}`` with a ``modulePermissions`` array. This method
  handles resolution (module type → IRI, role name → uuid) and merges new permissions
  with any that already exist on the role.
- **module_permissions** — list the ``ModulePermission`` records currently assigned to
  one role.

Typical use after creating a custom module::

    # Grant all CRUD+execute on a new module to all roles that need it
    client.roles.grant_module_permissions(
        "Full App Permissions",
        module="oguraly_test_processes",
    )

    # Or scope to specific permissions
    client.roles.grant_module_permissions(
        "SOC Analyst",
        module="oguraly_test_processes",
        can_read=True, can_create=False, can_update=False,
        can_delete=False, can_execute=False,
    )
"""

from __future__ import annotations

from typing import Any

from ..models import FieldPermissionRule, ModulePermission, Role
from ..models.base import NameUuidMap
from ..pagination import extract_members
from ..utils.iri import uuid_from_iri
from ..utils.validation import is_uuid as _is_uuid
from .base import BaseAPI

_BASE = "/api/3/roles"
_MODULE_PERMS = "/api/3/module_permissions"
_MODULES = "/api/3/modules"

# Keys that FSR assigns server-side and rejects (or misroutes) on write.
# Stripping these from existing perms before re-PUTting prevents accidental corruption.
_PERM_STRIP = frozenset({"@context", "@id", "id", "createDate", "modifyDate", "deletedAt", "uuid"})


def _clean_perm(perm: dict[str, Any]) -> dict[str, Any]:
    """Return a write-safe copy of a ModulePermission record.

    Strips server-assigned keys and normalises the ``module`` field to a bare IRI string
    so FSR accepts the object on PUT without treating it as an existing-resource reference.
    """
    cleaned = {k: v for k, v in perm.items() if k not in _PERM_STRIP}
    # module comes back as {"@id": "/api/3/modules/<uuid>", ...} — collapse to IRI string
    mod = cleaned.get("module")
    if isinstance(mod, dict):
        cleaned["module"] = mod.get("@id", mod)
    # fieldPermissions may contain server keys too; keep only the IRI if present
    fp = cleaned.get("fieldPermissions")
    if isinstance(fp, list):
        cleaned["fieldPermissions"] = [(f.get("@id") if isinstance(f, dict) else f) for f in fp]
    return cleaned


class RolesAPI(BaseAPI):
    """Role discovery and module-permission management."""

    # ------------------------------------------------------------------ cache
    _role_cache: dict[str, Role] | None = None  # name -> record
    _module_cache: dict[str, dict[str, Any]] | None = None  # type -> record

    def _role_by_name(self) -> dict[str, Role]:
        if self._role_cache is None:
            self._role_cache = {r["name"]: r for r in self.list() if r.get("name")}
        return self._role_cache

    def _module_by_type(self) -> dict[str, dict[str, Any]]:
        if self._module_cache is None:
            resp = self.client.get(_MODULES, params={"$limit": 2147483647})
            self._module_cache = {m["type"]: m for m in (resp or {}).get("hydra:member", []) if m.get("type")}
        return self._module_cache

    def invalidate_module_cache(self) -> None:
        """Drop the cached ``/api/3/modules`` map so the next module resolution
        re-fetches. Call after creating/deleting/re-publishing a module within a
        long-lived client — otherwise a stale module→uuid mapping (e.g. a module
        deleted and recreated with a new uuid) makes grants fail with a
        ``module_uuid`` foreign-key violation against the fresh registry.

        Example::

            # After a module is deleted and recreated, grants need the new module uuid.
            client.roles.invalidate_module_cache()
        """
        self._module_cache = None

    def _resolve_role_uuid(self, role: str) -> str:
        """Accept a role uuid, IRI (``/api/3/roles/<uuid>``) or name and return the uuid."""
        if role.startswith("/api/3/roles/"):
            role = uuid_from_iri(role) or role
        if _is_uuid(role):
            return role.strip()
        record = self._role_by_name().get(role)
        if not record:
            raise ValueError(f"role {role!r} not found; call list() to see available roles")
        return record["uuid"]

    def _resolve_module_iri(self, module: str) -> str:
        """Accept a module type (e.g. ``'alerts'``) and return its ``/api/3/modules/<uuid>`` IRI."""
        if module.startswith("/api/"):
            return module
        rec = self._module_by_type().get(module)
        if not rec:
            # The map is cached for the client's lifetime, so a module published
            # after the first lookup is missing from it: re-fetch once before
            # calling it absent. Retrying a grant used to hit the same stale map.
            self.invalidate_module_cache()
            rec = self._module_by_type().get(module)
        if not rec:
            raise ValueError(
                f"module {module!r} not found in /api/3/modules; "
                "it may not be published yet — call modules_admin.publish() first"
            )
        return rec["@id"]

    # ------------------------------------------------------ name/uuid resolution
    def role_map(self) -> NameUuidMap:
        """Map every role's display name to its UUID (a ``{name: uuid}`` view of all roles on the box).

        The map is cached for the instance lifetime. Returns a
        :class:`~pyfsr.models.NameUuidMap` - a mapping-style view
        (``roles["Full App Permissions"]``, iteration over the names).

        Example::

            roles = client.roles.role_map()
            print(roles["Full App Permissions"])
        """
        return NameUuidMap(root={name: r["uuid"] for name, r in self._role_by_name().items()})

    def role_uuid_by_name(self, name: str) -> str | None:
        """Look up a role UUID by display name (case-sensitive); ``None`` if absent.

        Example::

            uuid = client.roles.role_uuid_by_name("SOC Analyst")
            if uuid is None:
                print("no such role")
        """
        return self.role_map().get(name)

    def _resolve_roles(self, roles: list[str]) -> list[str]:
        """Accept role UUIDs, IRIs or names; return UUIDs. Raises ``ValueError`` for unknown names."""
        return [self._resolve_role_uuid(r) for r in roles]

    # ------------------------------------------------------------------- read
    def list(self, *, limit: int = 2147483647, params: dict[str, Any] | None = None) -> list[Role]:
        """List all roles (``GET /api/3/roles``) as typed :class:`~pyfsr.models.Role` records.

        ``params`` adds/overrides query params (e.g. ``{"$page": 1}``); ``$limit``
        defaults to ``limit`` unless ``params`` supplies one.

        Doctest:

            >>> from pyfsr._testing import demo_client
            >>> client = demo_client()
            >>> roles = client.roles.list()
            >>> len(roles)  # doctest: +ELLIPSIS
            3
            >>> roles[0].name
            'Agentic AI'
            >>> roles[1].name
            'SOC Analyst'
        """
        query = dict(params or {})
        query.setdefault("$limit", limit)
        return [Role.model_validate(m) for m in extract_members(self.client.get(_BASE, params=query))]

    def get(self, role: str, *, relationships: bool = False) -> Role:
        """Fetch one role by uuid or name as a :class:`~pyfsr.models.Role`.

        ``relationships=True`` inlines ``modulePermissions`` (parsed into
        :class:`~pyfsr.models.ModulePermission`) — useful for inspecting what
        a role currently has before modifying it.

        Example::

            role = client.roles.get("SOC Analyst", relationships=True)
            print(role.name, len(role.modulePermissions or []))
        """
        uuid = self._resolve_role_uuid(role)
        params = {"$relationships": "true"} if relationships else None
        return Role.model_validate(self.client.get(f"{_BASE}/{uuid}", params=params))

    def module_permissions(self, role: str) -> list[ModulePermission]:
        """Return the :class:`~pyfsr.models.ModulePermission` records on ``role``.

        ``role`` may be a uuid or friendly name. Equivalent to
        ``roles.get(role, relationships=True).modulePermissions`` but returns
        ``[]`` (not ``None``) when the role has none.

        Example::

            for perm in client.roles.module_permissions("SOC Analyst"):
                print(perm)
        """
        return self.get(role, relationships=True).modulePermissions or []

    def _module_permissions_raw(self, role: str) -> list[dict[str, Any]]:
        """Raw (untyped) ``modulePermissions`` dicts for ``role``.

        Used internally by :meth:`grant_module_permissions` where the records are
        re-PUT and must stay as plain dicts — :meth:`module_permissions` returns
        typed ``ModulePermission`` models, which :func:`_clean_perm` can't walk
        (it expects ``.items()`` / ``isinstance(.., dict)``).
        """
        uuid = self._resolve_role_uuid(role)
        record = self.client.get(f"{_BASE}/{uuid}", params={"$relationships": "true"})
        return record.get("modulePermissions") or []

    # ------------------------------------------------------------------ write
    def create(self, name: str, *, description: str | None = None) -> Role:
        """Create a role (``POST /api/3/roles``).

        Only ``name`` is required; ``description`` is optional. The returned
        :class:`~pyfsr.models.Role` starts with an empty ``modulePermissions``
        list — use :meth:`grant_module_permissions` to attach module grants.

        Args:
            name: Role name (must be unique).
            description: Optional role description.

        Example::

            role = client.roles.create("SOC Analyst", description="Triage and close alerts")
            print(role.uuid)  # starts with no module permissions
        """
        body: dict[str, Any] = {"name": name}
        if description is not None:
            body["description"] = description
        role_rec = Role.model_validate(self.client.post(_BASE, data=body))
        self._role_cache = None  # name→record cache is now stale
        return role_rec

    def get_or_create(
        self,
        name: str,
        *,
        description: str | None = None,
    ) -> tuple[Role, bool]:
        """Idempotently ensure role ``name`` exists; return ``(role, created)``.

        If a role with that name already exists, it is returned unchanged (its
        ``description`` is **not** modified — only presence is ensured). Returns
        ``created=True`` only when the role was newly created.

        Example::

            role, created = client.roles.get_or_create("SOC Analyst")
            # An existing role keeps its description.
        """
        existing = self.role_uuid_by_name(name)
        if existing is not None:
            return self.get(name), False
        return self.create(name, description=description), True

    def update(self, role: str, *, name: str | None = None, description: str | None = None) -> Role:
        """Update a role's ``name`` and/or ``description`` (``PUT /api/3/roles/<uuid>``).

        ``role`` is a uuid or current name. Pass at least one of ``name`` /
        ``description``; only the given fields are sent (a partial update that
        leaves ``modulePermissions`` untouched), and the full updated
        :class:`~pyfsr.models.Role` is returned. To change module grants use
        :meth:`grant_module_permissions` instead.

        Example::

            client.roles.update("SOC Analyst", description="Triage, close and escalate alerts")
        """
        uuid = self._resolve_role_uuid(role)
        body: dict[str, Any] = {}
        if name is not None:
            body["name"] = name
        if description is not None:
            body["description"] = description
        if not body:
            raise ValueError("update() needs at least one of name= or description=")
        updated = Role.model_validate(self.client.put(f"{_BASE}/{uuid}", data=body))
        self._role_cache = None  # a renamed role invalidates the name→record cache
        return updated

    def delete(self, role: str) -> None:
        """Delete a role (``DELETE /api/3/roles/<uuid>``). ``role`` is a uuid or name.

        Example::

            client.roles.delete("Old Role")  # destructive: removes the role
        """
        uuid = self._resolve_role_uuid(role)
        self.client.delete(f"{_BASE}/{uuid}")
        self._role_cache = None

    # -------------------------------------------------------- field permissions
    _FIELD_LEVELS = {
        "read_write": (True, True),
        "read": (True, False),
        "hidden": (False, False),
    }

    def get_field_permissions(self, role: str, module: str) -> list[FieldPermissionRule]:
        """The field-level permissions a role sets on ``module``.

        Returns one :class:`~pyfsr.models.FieldPermissionRule` per listed field; a field not
        listed follows the module permission. Empty when the role has no module permission or
        sets no field rules.

        Example::

            for rule in client.roles.get_field_permissions("SOC Analyst", "alerts"):
                print(rule.field, rule.can_read, rule.can_write)
        """
        perm = self._perm_for(self._resolve_role_uuid(role), module)
        return [
            FieldPermissionRule(field=f["field"], canRead=bool(f.get("canRead")), canWrite=bool(f.get("canWrite")))
            for f in ((perm or {}).get("fieldPermissions") or [])
            if isinstance(f, dict) and f.get("field")
        ]

    def set_field_permissions(
        self,
        role: str,
        module: str,
        fields: dict[str, Any],
        *,
        replace: bool = False,
    ) -> list[FieldPermissionRule]:
        """Set field-level permissions on a role's existing module permission.

        The UI's Roles > Set Field Permissions. ``fields`` maps a field name to a level:
        ``"read_write"``, ``"read"`` (visible, not editable), ``"hidden"`` (not visible,
        not editable), a ``(can_read, can_write)`` tuple, or ``{"canRead":..,"canWrite":..}``.
        Existing field rules are kept unless ``replace=True`` (which drops every rule not
        in ``fields``). The role must already have a permission on ``module``
        (:meth:`grant_module_permissions`). The change is read back and returned.

        Raises:
            ValueError: the role has no permission on ``module``, or an unknown level.

        Example::

            client.roles.grant_module_permissions("Analyst L1", module="alerts", can_delete=False)
            client.roles.set_field_permissions("Analyst L1", "alerts",
                                               {"sourceIp": "hidden", "description": "read"})
        """
        role_uuid = self._resolve_role_uuid(role)
        module_iri = self._resolve_module_iri(module)
        raw = self._module_permissions_raw(role_uuid)
        target = None
        for perm in raw:
            mod = perm.get("module") or {}
            if (mod.get("@id") if isinstance(mod, dict) else mod) == module_iri:
                target = perm
        if target is None:
            raise ValueError(
                f"role {role!r} has no permission on module {module!r}; call grant_module_permissions first"
            )
        merged: dict[str, tuple[bool, bool]] = {}
        if not replace:
            for rule in self.get_field_permissions(role_uuid, module):
                merged[rule.field] = (rule.can_read, rule.can_write)
        for name, level in fields.items():
            merged[name] = self._field_level(level)
        body_perms = []
        for perm in raw:
            if perm is target:
                clean = _clean_perm(perm)
                clean["fieldPermissions"] = [
                    {"@type": "FieldPermission", "field": n, "canRead": r, "canWrite": w}
                    for n, (r, w) in merged.items()
                ]
                body_perms.append(clean)
            else:
                body_perms.append(_clean_perm(perm))
        self.client.put(f"{_BASE}/{role_uuid}", data={"modulePermissions": body_perms})
        return self.get_field_permissions(role_uuid, module)

    def clear_field_permissions(self, role: str, module: str) -> None:
        """Remove every field-level rule a role sets on ``module`` (all fields follow the module permission).

        Example::

            client.roles.clear_field_permissions("Analyst L1", "alerts")
        """
        self.set_field_permissions(role, module, {}, replace=True)

    def _perm_for(self, role_uuid: str, module: str) -> dict[str, Any] | None:
        module_iri = self._resolve_module_iri(module)
        for perm in self._module_permissions_raw(role_uuid):
            mod = perm.get("module") or {}
            if (mod.get("@id") if isinstance(mod, dict) else mod) == module_iri:
                return perm
        return None

    @classmethod
    def _field_level(cls, level: Any) -> tuple[bool, bool]:
        if isinstance(level, str):
            if level not in cls._FIELD_LEVELS:
                raise ValueError(f"unknown field level {level!r}; use one of {sorted(cls._FIELD_LEVELS)}")
            return cls._FIELD_LEVELS[level]
        if isinstance(level, dict):
            return bool(level.get("canRead")), bool(level.get("canWrite"))
        read, write = level
        return bool(read), bool(write)

    def grant_module_permissions(
        self,
        role: str,
        *,
        module: str,
        can_read: bool = True,
        can_create: bool = True,
        can_update: bool = True,
        can_delete: bool = True,
        can_execute: bool = True,
    ) -> Role:
        """Add or replace module-level permissions on a role.

        Resolves ``role`` (uuid or name) and ``module`` (module type like ``'alerts'`` or
        a full ``/api/3/modules/<uuid>`` IRI), then PUTs the role with a merged
        ``modulePermissions`` array — the only write path the FSR API exposes
        (``POST /api/3/module_permissions`` is GET-only).

        If the role already has a permission record for ``module``, its CRUD flags are replaced and
        its field-level rules (:meth:`set_field_permissions`) are kept; otherwise the new record is
        appended. Returns the updated role record.

        Args:
            role: Role uuid or friendly name (e.g. ``"Full App Permissions"``).
            module: Module type (e.g. ``"oguraly_test_processes"``) or full module IRI.
            can_read: Read permission flag (defaults to ``True``).
            can_create: Create permission flag (defaults to ``True``).
            can_update: Update permission flag (defaults to ``True``).
            can_delete: Delete permission flag (defaults to ``True``).
            can_execute: Execute permission flag (defaults to ``True``).

        Note:
            This works under API-key auth too (live-verified on 8.0.0): a key
            carrying the roles module grant can rewrite role permissions -- as
            can ``POST``/``DELETE`` on ``/api/3/roles`` -- including
            potentially the role the key itself belongs to. Treat API-key
            custody accordingly.

        Example::

            # Replaces this module's permission record on the role; other modules are untouched.
            client.roles.grant_module_permissions(
                "SOC Analyst",
                module="alerts",
                can_delete=False,
            )
        """
        role_uuid = self._resolve_role_uuid(role)
        module_iri = self._resolve_module_iri(module)

        existing = self._module_permissions_raw(role_uuid)
        new_perm: dict[str, Any] = {
            "@type": "ModulePermission",
            "module": module_iri,
            "canRead": can_read,
            "canCreate": can_create,
            "canUpdate": can_update,
            "canDelete": can_delete,
            "canExecute": can_execute,
            "fieldPermissions": [],
        }

        # Replace the existing record for this module (if any), else append.
        # Existing perms are cleaned before re-PUT to strip server-side keys
        # (@context, @id, uuid, timestamps) that FSR rejects or misroutes on write.
        merged: list[dict[str, Any]] = []
        replaced = False
        for perm in existing:
            perm_mod = perm.get("module") or {}
            existing_iri = perm_mod.get("@id") if isinstance(perm_mod, dict) else perm_mod
            if existing_iri == module_iri:
                # keep the field-level rules (Set Field Permissions): a re-grant changes only the CRUD flags
                kept = [
                    {
                        "@type": "FieldPermission",
                        "field": f["field"],
                        "canRead": f.get("canRead"),
                        "canWrite": f.get("canWrite"),
                    }
                    for f in (perm.get("fieldPermissions") or [])
                    if isinstance(f, dict) and f.get("field")
                ]
                merged.append({**new_perm, "fieldPermissions": kept})
                replaced = True
            else:
                merged.append(_clean_perm(perm))
        if not replaced:
            merged.append(new_perm)

        return Role.model_validate(self.client.put(f"{_BASE}/{role_uuid}", data={"modulePermissions": merged}))
