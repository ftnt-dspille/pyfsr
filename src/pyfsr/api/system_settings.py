"""System Settings -- the single ``/api/3/system_settings`` configuration blob.

FortiSOAR keeps almost every appliance-wide UI/behaviour toggle in one root
``SystemSettings`` record whose ``publicValues`` is a deeply-nested dict
(playbook-log filters, recycle-bin TTL, workflow-log config, themes, …). The
GUI re-PUTs the *entire* object on every save; this wrapper instead does a
read / deep-merge / minimal-PUT so callers only specify the keys they want to
change.

Accessed as ``client.system_settings``.

Example:
    >>> # Exclude "test"-tagged runs from the playbook execution-log view
    >>> client.system_settings.set_workflow_log_filter(["test"])
    >>> # Or merge an arbitrary patch into publicValues
    >>> client.system_settings.update({"recycleBin": {"enabled": True}})
"""

from __future__ import annotations

import copy
from collections.abc import Sequence
from typing import Any

from ..models import DevelopmentMode, PlaybookLogConfig, SystemSettings
from ..pagination import extract_members
from .base import BaseAPI

_RELATIONSHIPS = {"$relationships": "true"}


def _deep_merge(base: dict, patch: dict) -> dict:
    """Recursively merge ``patch`` into a copy of ``base`` (patch wins).

    Nested dicts are merged key-by-key; every other value (including lists) is
    replaced wholesale, matching how FortiSOAR stores leaf settings.
    """
    out = copy.deepcopy(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _drop_path(data: dict, dotted: str) -> None:
    """Delete the dotted key path from ``data`` in place; missing parents are ignored."""
    *parents, leaf = dotted.split(".")
    node: Any = data
    for key in parents:
        node = node.get(key) if isinstance(node, dict) else None
    if isinstance(node, dict):
        node.pop(leaf, None)


class SystemSettingsAPI(BaseAPI):
    """Read and minimally update the root ``SystemSettings`` record."""

    _ENDPOINT = "/api/3/system_settings"

    def get_root(self) -> SystemSettings:
        """Return the root settings record (the one whose ``parent`` is null).

        ``GET /api/3/system_settings?$relationships=true`` returns the root plus
        its ``sections`` (TAXII, iframe, …); this picks out the root object.
        Returns a typed :class:`~pyfsr.models.SystemSettings` (live-verified
        shape on 8.0.0: ``name``/``parent`` are ``None`` on the root,
        ``sections`` inlines the child records; ``publicValues``/``privateValues``
        are free-form JSON and stay plain dicts).

        Example::

            root = client.system_settings.get_root()
            print(root["publicValues"].keys())
        """
        resp = self.client.get(self._ENDPOINT, params=_RELATIONSHIPS)
        members = extract_members(resp)
        for record in members:
            if record.get("parent") is None:
                return SystemSettings.model_validate(record)
        if members:
            return SystemSettings.model_validate(members[0])
        raise ValueError("No system_settings root record returned")

    def get_public_values(self) -> dict[str, Any]:
        """Return just the root record's ``publicValues`` dict.

        Free-form, appliance-defined JSON (arbitrary by design -- like the
        connector ``default_config`` map), so this stays a plain dict.

        Example::

            values = client.system_settings.get_public_values()
        """
        return self.get_root().public_values

    def get_named(self, name: str) -> SystemSettings:
        """Return a ``SystemSettings`` record by its ``name``.

        Some settings live in their own named records rather than the root blob
        (e.g. ``"Advanced Development Settings"``). Raises ``ValueError`` if no
        record with that name is returned. Returns a typed
        :class:`~pyfsr.models.SystemSettings`.

        Example::

            dev = client.system_settings.get_named("Advanced Development Settings")
        """
        resp = self.client.get(self._ENDPOINT, params=_RELATIONSHIPS)
        for record in extract_members(resp):
            if record.get("name") == name:
                return SystemSettings.model_validate(record)
        raise ValueError(f"No system_settings record named {name!r}")

    def update_named(
        self,
        name: str,
        public_values_patch: dict[str, Any] | None = None,
        *,
        private_values_patch: dict[str, Any] | None = None,
    ) -> SystemSettings:
        """Deep-merge patches into the named record ``name`` (e.g. ``"TAXII Server
        Details"``) and PUT the changed values. :meth:`update` writes only the root
        record; settings that live in their own named records go through here.
        Raises ``ValueError`` when no patch is given or no record has that name.

        Example::

            client.system_settings.update_named("TAXII Server Details", {"status": {"enabled": True}})
        """
        if not public_values_patch and not private_values_patch:
            raise ValueError("update_named() needs at least one patch")
        record = self.get_named(name)
        body: dict[str, Any] = {}
        if public_values_patch:
            body["publicValues"] = _deep_merge(record.public_values or {}, public_values_patch)
        if private_values_patch:
            body["privateValues"] = _deep_merge(record.private_values or {}, private_values_patch)
        resp = self.client.put(f"{self._ENDPOINT}/{record.uuid}", data=body, params=_RELATIONSHIPS)
        return SystemSettings.model_validate(resp)

    def update(
        self,
        public_values_patch: dict[str, Any] | None = None,
        *,
        private_values_patch: dict[str, Any] | None = None,
        unset: Sequence[str] = (),
    ) -> SystemSettings:
        """Deep-merge patches into the root record and PUT the minimal body.

        Only ``publicValues`` / ``privateValues`` are sent (not the bulky
        ``sections`` array), which is all the API needs. Returns the updated
        root record as a typed :class:`~pyfsr.models.SystemSettings` (the PUT
        answers the full record, live-verified on 8.0.0).

        Args:
            public_values_patch: keys to merge into ``publicValues``.
            private_values_patch: keys to merge into ``privateValues``.
            unset: dotted ``publicValues`` paths to delete after the merge (a merge
                cannot remove a key). A path that is absent is ignored.

        Example::

            # Deep-merged into publicValues; only the keys you pass change.
            client.system_settings.update({"<key>": "<value>"})
            # Remove a key the merge cannot drop.
            client.system_settings.update(unset=["<key>.<subkey>"])
        """
        if not public_values_patch and not private_values_patch and not unset:
            raise ValueError("update() needs at least one patch")

        root = self.get_root()
        body: dict[str, Any] = {}
        if public_values_patch or unset:
            merged = _deep_merge(root.public_values or {}, public_values_patch or {})
            for path in unset:
                _drop_path(merged, path)
            body["publicValues"] = merged
        if private_values_patch:
            body["privateValues"] = _deep_merge(root.private_values or {}, private_values_patch)
        resp = self.client.put(f"{self._ENDPOINT}/{root.uuid}", data=body, params=_RELATIONSHIPS)
        return SystemSettings.model_validate(resp)

    # ------------------------------------------------------------- convenience
    _DEV_SETTINGS_NAME = "Advanced Development Settings"
    _DEV_FLAGS = {
        "connectors": "allowCustomConnector",
        "widgets": "allowCustomWidget",
        "agents": "allow_ai_agent",
    }

    def get_development_mode(self) -> DevelopmentMode:
        """Return the current dev-edit toggles as a typed :class:`~pyfsr.models.DevelopmentMode`.

        Reads the *Advanced Development Settings* record (System Settings →
        Application Editor → *Advanced Development Settings* in the UI).
        Dict-compatible: ``modes["connectors"]`` keeps working.

        Example::

            modes = client.system_settings.get_development_mode()
            print(modes.connectors, modes.widgets, modes.agents)
        """
        entry = self._dev_entry(self.get_named(self._DEV_SETTINGS_NAME))
        return DevelopmentMode(
            connectors=bool(entry.get("allowCustomConnector")),
            widgets=bool(entry.get("allowCustomWidget")),
            agents=bool(entry.get("allow_ai_agent")),
        )

    def set_development_mode(
        self,
        *,
        connectors: bool | None = None,
        widgets: bool | None = None,
        agents: bool | None = None,
    ) -> SystemSettings:
        """Enable/disable editing custom connectors, widgets, and AI agents.

        Flips the *Advanced Development Settings* flags that gate the in-product
        editors -- ``allowCustomConnector`` / ``allowCustomWidget`` /
        ``allow_ai_agent`` -- which live in their own named ``SystemSettings``
        record (``privateValues.values[0]``), not the root blob. Each argument is
        tri-state: ``True``/``False`` to set, ``None`` (default) to leave as-is.

        Example:
            >>> client.system_settings.set_development_mode(
            ...     connectors=True, widgets=True, agents=True)

        Returns the updated record as a typed
        :class:`~pyfsr.models.SystemSettings` (the PUT answers the full
        record, live-verified on 8.0.0). Raises ``ValueError`` if no flag is
        given.
        """
        wanted = {"connectors": connectors, "widgets": widgets, "agents": agents}
        if all(v is None for v in wanted.values()):
            raise ValueError("set_development_mode() needs at least one flag")

        record = self._dev_settings_record()
        values = list((record.private_values or {}).get("values") or [{}])
        entry = dict(values[0])
        for arg, value in wanted.items():
            if value is not None:
                entry[self._DEV_FLAGS[arg]] = value
        values[0] = entry
        resp = self.client.put(
            f"{self._ENDPOINT}/{record.uuid}",
            data={"privateValues": {"values": values}},
            params=_RELATIONSHIPS,
        )
        return SystemSettings.model_validate(resp)

    def set_custom_code_execution(self, enabled: bool = True) -> SystemSettings:
        """Enable/disable *Custom Code Execution* (the ``code_snippet`` gate).

        Convenience wrapper over :meth:`set_development_mode`: in FortiSOAR the
        "Custom Code Execution" toggle in *System Settings → Advanced Development
        Features* is the SAME flag as the custom-**connector** toggle
        (``allowCustomConnector``) -- its in-product notice/risk strings are the
        ``..._CUSTOM_CODE_EXECUTION`` ones. With it off, a ``code_snippet`` step
        fails at runtime with *"Custom Code Execution is disabled. Enable this
        feature in Settings"*.

        Equivalent to ``set_development_mode(connectors=enabled)``; creates the
        *Advanced Development Settings* record on a fresh appliance where it has
        never been saved. Returns the updated record.

        Example::

            # Security-sensitive: lets code_snippet steps run arbitrary Python on the appliance.
            client.system_settings.set_custom_code_execution(False)
        """
        return self.set_development_mode(connectors=enabled)

    def allow_agent_upload(self, enabled: bool = True) -> SystemSettings:
        """Enable/disable custom AI agent upload (``allow_ai_agent``).

        The agent counterpart of the custom connector/widget toggles, and
        equivalent to ``set_development_mode(agents=enabled)``. Like those, it
        gates the *UI* (the agent import button); fsr-ai's import endpoint does
        not check it, so :meth:`~pyfsr.api.ai.AIApi.import_agent` works over the
        API either way (8.0.1). Returns the updated record.

        Example::

            client.system_settings.allow_agent_upload(True)  # UI agent import button only
        """
        return self.set_development_mode(agents=enabled)

    def agent_upload_allowed(self) -> bool:
        """Whether custom AI agent upload (``allow_ai_agent``) is enabled.

        Example::

            if not client.system_settings.agent_upload_allowed():
                print("custom AI agent upload is disabled in the UI")
        """
        return self.get_development_mode()["agents"]

    def _dev_settings_record(self) -> SystemSettings:
        """The *Advanced Development Settings* record, created if it doesn't exist.

        On a freshly-installed appliance this record (an 8.0 child of the root
        ``system_settings`` whose ``privateValues.values[0]`` holds the
        ``allowCustomConnector``/``allowCustomWidget`` flags) is absent until the
        page is first saved -- the UI lazily creates it. Mirror that: create it
        with all flags off so the caller's PUT then flips the requested one.
        """
        try:
            return self.get_named(self._DEV_SETTINGS_NAME)
        except ValueError:
            root_uuid = self.get_root().uuid
            body = {
                "name": self._DEV_SETTINGS_NAME,
                "publicValues": {"values": []},
                "privateValues": {
                    "values": [
                        {
                            "allowCustomConnector": False,
                            "allowCustomWidget": False,
                        }
                    ]
                },
                "parent": f"{self._ENDPOINT}/{root_uuid}",
            }
            return SystemSettings.model_validate(self.client.post(self._ENDPOINT, data=body))

    @staticmethod
    def _dev_entry(record: SystemSettings) -> dict[str, Any]:
        """The first ``privateValues.values`` entry holding the dev flags."""
        values = (record.private_values or {}).get("values") or []
        return values[0] if values else {}

    def set_workflow_log_filter(self, tags: list[str], operation: str = "exclude") -> SystemSettings:
        """Set the playbook execution-log tag filter (Settings → Playbooks → Logs).

        ``operation`` is ``"exclude"`` or ``"include"``. Note the FortiSOAR key
        is the (misspelled) ``filterOpration`` -- handled here so callers don't
        have to reproduce the typo.

        Example::

            client.system_settings.set_workflow_log_filter(["<tag>"], operation="exclude")
        """
        if operation not in ("exclude", "include"):
            raise ValueError("operation must be 'exclude' or 'include'")
        return self.update({"playbook": {"logs": {"tags": tags, "filterOpration": operation}}})

    _LOG_CONFIG_KEYS = {
        "debug": "debug",
        "failed_runs": "failed_workflow",
        "allow_playbook_override": "allow_pb_to_override",
    }

    def get_playbook_log_config(self) -> PlaybookLogConfig:
        """Return the playbook execution-log settings as a typed :class:`~pyfsr.models.PlaybookLogConfig`.

        Reads ``publicValues.workflow_log_config``: ``debug`` (DEBUG for every
        run), ``failed_workflow`` (DEBUG for failed runs only) and
        ``allow_pb_to_override`` (whether a playbook's own ``debug: true`` is
        honoured). Step error text is stored only at DEBUG, so a failed run has
        none while all three are false.

        Example::

            cfg = client.system_settings.get_playbook_log_config()
            if not (cfg.debug or cfg.failed_workflow):
                print("failed runs store no step errors")
        """
        raw = self.get_root().public_values.get("workflow_log_config") or {}
        return PlaybookLogConfig.model_validate(raw)

    def set_playbook_log_config(
        self,
        *,
        debug: bool | None = None,
        failed_runs: bool | None = None,
        allow_playbook_override: bool | None = None,
    ) -> PlaybookLogConfig:
        """Set any of the playbook execution-log settings; the others are left as they are.

        Each argument is tri-state: ``True``/``False`` to set, ``None`` (default)
        to leave as-is. ``failed_runs`` maps to ``failed_workflow`` (DEBUG logging
        for failed runs only, no full-debug storage cost for passing runs);
        ``debug`` turns DEBUG on for every run; ``allow_playbook_override`` lets a
        playbook's own ``debug: true`` take effect. Only the given keys are
        written (the merge keeps the rest). A value already stored is not written
        again. Raises ``ValueError`` when nothing is given, ``TypeError`` for a
        non-bool.

        Returns the stored settings as a :class:`~pyfsr.models.PlaybookLogConfig`.

        Example::

            # Keep step errors for failed runs, change nothing else.
            client.system_settings.set_playbook_log_config(failed_runs=True)
        """
        wanted = {"debug": debug, "failed_runs": failed_runs, "allow_playbook_override": allow_playbook_override}
        given = {name: value for name, value in wanted.items() if value is not None}
        if not given:
            raise ValueError("set_playbook_log_config() needs at least one setting")
        for name, value in given.items():
            if not isinstance(value, bool):
                raise TypeError(f"{name} must be a bool, not {type(value).__name__}")
        current = self.get_playbook_log_config()
        patch = {
            self._LOG_CONFIG_KEYS[name]: value
            for name, value in given.items()
            if getattr(current, self._LOG_CONFIG_KEYS[name]) != value
        }
        if not patch:
            return current
        stored = self.update({"workflow_log_config": patch}).public_values.get("workflow_log_config") or {}
        return PlaybookLogConfig.model_validate(stored)

    def set_playbook_debug_logging(
        self, enabled: bool = True, *, allow_playbook_override: bool = False
    ) -> SystemSettings:
        """Set the global playbook execution-log verbosity (Settings → Playbooks).

        ``enabled`` turns on full debug logging for every run;
        ``allow_playbook_override=False`` forces individual playbooks to use the
        global setting (they can't opt out). Maps to
        ``publicValues.workflow_log_config``.

        Example::

            client.system_settings.set_playbook_debug_logging(True)  # full debug logs for every run
        """
        return self.update(
            {
                "workflow_log_config": {
                    "debug": enabled,
                    "allow_pb_to_override": allow_playbook_override,
                }
            }
        )
