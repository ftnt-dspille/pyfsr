"""Configuration *import* -- the other half of the Export Wizard.

Wraps FortiSOAR's ``/api/import`` + ``/api/3/import_jobs`` surface so callers can
re-apply a Configuration-Export ``.zip`` (the kind :class:`~pyfsr.api.export_config.ExportConfigAPI`
produces) without hand-driving the four-step job lifecycle. Accessed as
``client.import_config``.

The import is an **upsert keyed by ``config_id``**: re-importing a connector's
configs restores any that were deleted with their original UUIDs (so playbook
steps that reference a config by id keep working) and leaves existing ones in
place rather than duplicating them. Connector *secrets* travel in the export
encrypted with the appliance's key, so a same-appliance round-trip restores
them intact; importing onto a different appliance only decrypts if its
``PASSWORD_ENCRYPTION_KEY`` matches.

Lifecycle (each step verified live on 7.6.5):

1. ``POST /api/3/files`` -- upload the ``.zip`` (via ``client.files.upload``).
2. ``POST /api/3/import_jobs`` ``{status:"InProgress", file:"/api/3/files/<uuid>"}``.
3. ``GET /api/import/<job>`` -- kicks off **async** option generation; its body is
   a progress log, *not* the options. Poll ``GET /api/3/import_jobs/<job>`` until
   ``options`` is populated (status becomes ``"Reviewing"``).
4. Optionally ``PUT /api/3/import_jobs/<job>`` ``{options:...}`` to tweak, then
   ``PUT /api/import/<job>`` to trigger. Poll until ``status == "Import Complete"``.

An import that carries **module/schema** changes drives the appliance through the
same backup + DB migrate + cache-rebuild cycle a publish does, so -- like
:meth:`~pyfsr.api.modules_admin.ModulesAdminAPI.publish` -- the pollers here ride
through the transient 5xx / "System Backup" / "Clearing Cache" / "Schema Update"
states instead of failing on them, and :meth:`~ImportConfigAPI.import_file`
settles on a responsive schema cache before returning (see
:meth:`~ImportConfigAPI.wait_until_ready`).

Example:
    >>> client = demo_client()  # doctest: +SKIP
    >>> result = client.import_config.import_file("config-backup.zip", wait=False)  # doctest: +SKIP
    >>> result.status  # doctest: +SKIP
    'Import Complete'

    .. note::
        Requires file upload capability and complex state setup, so this example is ``+SKIP``.
"""

from __future__ import annotations

import json
import re
import tempfile
import time
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..auth.base import BaseAuth
from ..auth.guards import requires_jwt
from ..exceptions import (
    FortiSOARException,
    WidgetNotInstalled,
    WidgetWontBootstrap,
    describe_migrate_failure,
    is_migrate_transient,
)
from ..exports import Export, ExportKind, Finding
from ..models._integration import ImportJobResult, ImportTriggerResult
from .base import BaseAPI

#: Import-job statuses that mean the import run itself has finished.
_IMPORT_TERMINAL = frozenset({"import complete", "completed", "failed", "error"})

#: Terminal statuses that mean the import (and any schema migrate it triggered) failed.
#: The appliance surfaces a failed migrate right on the job -- ``status == "Error"`` with
#: the publish exception in ``errorMessage`` (e.g. the ``42P07`` duplicate-index wedge).
_IMPORT_FAILED = frozenset({"failed", "error"})

#: Module-level ``changes`` fields that rewrite a table's identity -- these drive a
#: destructive migrate (rename + index/constraint rebuild) that can fail or wedge the
#: appliance (e.g. a tableName rename whose ``CREATE INDEX`` collides with the old one).
_RISKY_MODULE_FIELDS = frozenset({"tablename", "name", "type"})


@dataclass
class DryRunResult:
    """What an import *would* do, without doing it.

    Combines the two things that can be known before committing: the offline
    structural findings from :mod:`pyfsr.exports`, and the appliance's own
    analysis of the bundle (the options the wizard's review screen renders,
    which is the only authority on whether the export's fields line up with
    *this* target's schema).
    """

    path: str
    kind: ExportKind
    findings: list[Finding] = field(default_factory=list)
    options: dict[str, Any] = field(default_factory=dict)
    risks: list[dict[str, Any]] = field(default_factory=list)
    sections: dict[str, dict[str, int]] = field(default_factory=dict)
    external_connectors: list[str] = field(default_factory=list)
    job_uuid: str | None = None

    @property
    def ok(self) -> bool:
        """True when nothing would block or endanger the import."""
        return not self.risks and not any(f.is_error for f in self.findings)

    def summary(self) -> str:
        """A short human-readable report."""
        lines = [f"{self.path} -- {self.kind.value}", f"  verdict     : {'OK' if self.ok else 'PROBLEMS'}"]
        for name, c in sorted(self.sections.items()):
            detail = f"{c['total']} item(s): {c['new']} new, {c['existing']} already present"
            if c["excluded"]:
                detail += f", {c['excluded']} excluded by default"
            lines.append(f"  {name:22}: {detail}")
        if self.external_connectors:
            lines.append("  requires    : " + ", ".join(self.external_connectors))
        for r in self.risks:
            lines.append(f"  RISK   [{r['module']}] {r['message']}")
        for f in self.findings:
            if f.is_error:
                lines.append(f"  ERROR  {f.code}: {f.message}")
        return "\n".join(lines)


def _iter_option_items(options: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield ``(section, item)`` for every reviewable item in generated options.

    Sections are shaped ``{"values": ..., "include": bool}``, where ``values`` is
    either a list of items or a dict of named sub-sections that each hold their
    own ``values`` list (``playbooks -> collections -> values``).
    """
    for section, body in (options or {}).items():
        if not isinstance(body, dict):
            continue
        values = body.get("values")
        if isinstance(values, list):
            for item in values:
                if isinstance(item, dict):
                    yield section, item
        elif isinstance(values, dict):
            for sub, subbody in values.items():
                subvalues = subbody.get("values") if isinstance(subbody, dict) else None
                if isinstance(subvalues, list):
                    for item in subvalues:
                        if isinstance(item, dict):
                            yield f"{section}.{sub}", item


def _plan_sections(options: dict[str, Any]) -> dict[str, dict[str, int]]:
    """Per-section counts of what the import would create versus overwrite.

    The appliance marks each item ``exists`` after matching it against live
    content, which is what turns "8 playbook collections" into the far more
    useful "8 collections, all of which already exist and would be merged".
    """
    plan: dict[str, dict[str, int]] = {}
    for section, item in _iter_option_items(options):
        counts = plan.setdefault(section, {"total": 0, "new": 0, "existing": 0, "excluded": 0})
        counts["total"] += 1
        if not item.get("include", True):
            counts["excluded"] += 1
        if item.get("exists"):
            counts["existing"] += 1
        else:
            counts["new"] += 1
    return plan


def _job_uuid(resp: dict[str, Any]) -> str | None:
    """Pull the import-job uuid out of an ``/api/3/import_jobs`` POST reply."""
    if not isinstance(resp, dict):
        return None
    uuid = resp.get("uuid")
    if isinstance(uuid, str) and uuid:
        return uuid
    iri = resp.get("@id")
    if isinstance(iri, str) and iri:
        return iri.rstrip("/").split("/")[-1]
    return None


class ImportConfigAPI(BaseAPI):
    """Apply a Configuration-Export ``.zip`` back onto the appliance."""

    # ------------------------------------------------------------- low level
    def create_job(self, file_iri: str) -> str:
        """Create an import job for an already-uploaded file; return its uuid.

        ``file_iri`` is the ``@id`` of a ``/api/3/files`` record (what
        ``client.files.upload`` returns under ``@id``).

        Example:
            >>> client = demo_client()
            >>> job_uuid = client.import_config.create_job("/api/3/files/880e8400-e29b-41d4-a716-446655440010")
            >>> job_uuid
            'aa0e8400-e29b-41d4-a716-446655440013'
        """
        resp = self.client.post("/api/3/import_jobs", data={"status": "InProgress", "file": file_iri})
        uuid = _job_uuid(resp)
        if not uuid:
            raise ValueError(f"could not determine import-job uuid from response: {resp!r}")
        return uuid

    @requires_jwt(
        BaseAuth.OPERATION_CONFIG_IMPORT, "an API key's import job is created but its options are never generated"
    )
    def generate_options(self, job_uuid: str) -> None:
        """Trigger option generation for an import job (async; returns immediately).

        ``GET /api/import/<job>`` starts the server walking the bundle to build
        the per-section ``options``. The response is a progress log -- the options
        themselves land on the job record, so follow this with
        :meth:`wait_for_options`.

        Example::

            client.import_config.generate_options("<job-uuid>")  # async; then wait_for_options()
        """
        self.client.get(f"/api/import/{job_uuid}")

    def get_job(self, job_uuid: str) -> ImportJobResult:
        """Fetch the full import-job record (``options``, ``status``, ``log``).

        Example:
            >>> client = demo_client()
            >>> job = client.import_config.get_job("aa0e8400-e29b-41d4-a716-446655440013")
            >>> job.status
            'Import Complete'
        """
        resp = self.client.get(f"/api/3/import_jobs/{job_uuid}")
        return ImportJobResult.model_validate(resp if isinstance(resp, dict) else {"result": resp})

    def set_options(self, job_uuid: str, options: dict[str, Any]) -> ImportJobResult:
        """Overwrite an import job's ``options`` (``PUT /api/3/import_jobs/<job>``).

        Returns the refreshed job record (``ImportJobResult``).

        Example::

            options = client.import_config.wait_for_options("<job-uuid>")
            # edit options here, then write them back
            client.import_config.set_options("<job-uuid>", options)
        """
        resp = self.client.put(f"/api/3/import_jobs/{job_uuid}", data={"options": options})
        return ImportJobResult.model_validate(resp if isinstance(resp, dict) else {})

    def wait_for_options(self, job_uuid: str, *, interval: float = 2.0, timeout: float = 120.0) -> dict[str, Any]:
        """Poll the job until option generation has populated ``options``.

        Returns the populated ``options`` dict. Raises ``TimeoutError`` if the
        options never appear within ``timeout`` seconds. Migrate-cycle outages
        (5xx / "System Backup" / "Clearing Cache" / "Schema Update") are ridden
        through as "still working" rather than surfaced.

        Example::

            options = client.import_config.wait_for_options("<job-uuid>", timeout=120)
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                job = self.get_job(job_uuid)
            except Exception as exc:
                if not is_migrate_transient(exc):
                    raise
                time.sleep(interval)
                continue
            options = job.options or {}
            if options:
                return options
            time.sleep(interval)
        raise TimeoutError(f"import job {job_uuid} options not ready after {timeout}s")

    @requires_jwt(
        BaseAuth.OPERATION_CONFIG_IMPORT, "an API key's import job is created but its options are never generated"
    )
    def trigger(self, job_uuid: str) -> ImportTriggerResult:
        """Start the import run (``PUT /api/import/<job>``; async).

        Answers ``{"status": {"result": "Started import", "progress": 0}}``
        (modeled as :class:`~pyfsr.models.ImportTriggerResult`); follow with
        :meth:`wait_for_import`.

        Example::

            client.import_config.trigger("<job-uuid>")  # starts the import; wait_for_import() follows
        """
        resp = self.client.put(f"/api/import/{job_uuid}")
        return ImportTriggerResult.model_validate(resp if isinstance(resp, dict) else {})

    def wait_for_import(self, job_uuid: str, *, interval: float = 3.0, timeout: float = 600.0) -> ImportJobResult:
        """Poll the import run until it reaches a terminal status.

        Returns the latest job record; ``status == "Import Complete"`` means
        success. On timeout, returns the last (non-terminal) poll rather than
        raising.

        An import that carries **module/schema** changes puts the appliance
        through the same backup + DB migrate + cache-rebuild cycle a publish
        does, during which ``GET /api/3/import_jobs/<job>`` (and the API at
        large) briefly returns 503s and state strings like "System Backup",
        "Clearing Cache", or "Schema Update". Mirroring
        :meth:`~pyfsr.api.modules_admin.ModulesAdminAPI._wait_for_publish`, any
        such transient failure is treated as "still importing, keep waiting" --
        only a cleanly fetched job record is allowed to decide the outcome, so a
        mid-migrate outage never aborts a healthy import.

        Example::

            job = client.import_config.wait_for_import("<job-uuid>", timeout=600)
            print(job.status, job.errorMessage)
        """
        deadline = time.monotonic() + timeout
        job: ImportJobResult | None = None
        while True:
            try:
                job = self.get_job(job_uuid)
            except Exception as exc:
                # API down mid-migrate -- the outage is the signal the import is
                # still running; keep polling until it stabilises or we time out.
                if not is_migrate_transient(exc):
                    raise
            else:
                if str(job.status or "").strip().lower() in _IMPORT_TERMINAL:
                    return job
            if time.monotonic() >= deadline:
                break
            time.sleep(interval)
        if job is None:
            # Never got a single clean poll within the window (whole import ran
            # under a migrate outage) -- surface that rather than a bare None.
            raise TimeoutError(f"import job {job_uuid} never returned a readable status within {timeout}s")
        return job

    def wait_until_ready(self, *, interval: float = 3.0, timeout: float = 300.0) -> bool:
        """Block until the appliance schema layer answers cleanly again.

        After an import that carries module/schema changes reports ``Import
        Complete``, the appliance keeps rebuilding its schema cache *appliance-
        wide* for a while longer -- so the very next ``list_modules()`` / record
        query can still hit a 503 "Clearing Cache" or "Schema Update". This polls
        the schema-metadata endpoint (the one that surfaces those states),
        treating every transient failure as "not settled yet", and returns once
        it gets a clean response.

        Returns ``True`` when the schema layer is responsive, ``False`` if it was
        still settling when ``timeout`` elapsed (callers can retry their own
        verification with that in mind rather than crashing).

        Example::

            if not client.import_config.wait_until_ready(timeout=300):
                print("schema cache is still settling; retry the query later")
        """
        deadline = time.monotonic() + timeout
        while True:
            try:
                self.client.get("/api/3/staging_model_metadatas", params={"$limit": 1})
                return True
            except Exception as exc:
                if not is_migrate_transient(exc):
                    raise
            if time.monotonic() >= deadline:
                return False
            time.sleep(interval)

    # ------------------------------------------------------------- high level
    @requires_jwt(
        BaseAuth.OPERATION_CONFIG_IMPORT, "an API key's import job is created but its options are never generated"
    )
    def dry_run(
        self,
        zip_path: str,
        *,
        options_timeout: float = 120.0,
        cleanup: bool = True,
        target_version: str | None = None,
    ) -> DryRunResult:
        """Analyse an export ``.zip`` against this appliance **without importing it**.

        Runs the two halves of validation that can actually be known:

        1. **Offline** -- :class:`pyfsr.exports.Export` structural checks: manifest
           versus files, installers that resolve, categories that map to real
           directories, dangling icon/postInstall/dependency references.
        2. **On the target** -- upload → create job → generate options → read them
           back. That option set *is* the appliance's own analysis of the bundle
           (the wizard's review screen), so it answers the one question no local
           parser can: do these fields line up with **this** target's schema?
           :func:`inspect_changes` then flags anything that would drive a
           destructive migrate.

        The run stops before ``PUT /api/import/<job>``, so nothing is applied --
        the import job and its uploaded file are deleted again on the way out.

        Args:
            zip_path: the export ``.zip`` to analyse.
            options_timeout: give up waiting on option generation (default 120s).
            cleanup: delete the import job and uploaded file afterwards (default True).
                Pass False to keep the job for inspection in the UI.
            target_version: appliance version to check ``fsrMinCompatibility``
                against. Read from the appliance when omitted.

        Returns:
            A :class:`DryRunResult`; check ``.ok`` or print ``.summary()``.

        Example:
            >>> client = demo_client()  # doctest: +SKIP
            >>> report = client.import_config.dry_run("myPack-1.0.0.zip")  # doctest: +SKIP
            >>> report.ok  # doctest: +SKIP
            True
        """
        if target_version is None:
            try:
                raw = self.client.version()
                target_version = str(raw.get("version") if isinstance(raw, dict) else raw) or None
            except Exception:  # noqa: BLE001 -- version is a nicety, not a requirement
                target_version = None

        with Export.open(zip_path) as exp:
            result = DryRunResult(
                path=str(zip_path),
                kind=exp.kind,
                findings=exp.problems(target_version=target_version),
                external_connectors=sorted(exp.external_connectors()),
            )

        job_uuid = None
        file_iri = None
        try:
            uploaded = self.client.files.upload(zip_path)
            file_iri = uploaded.get("@id")
            if not file_iri:
                raise ValueError(f"file upload returned no @id: {uploaded!r}")
            job_uuid = self.create_job(file_iri)
            result.job_uuid = job_uuid
            self.generate_options(job_uuid)
            result.options = self.wait_for_options(job_uuid, timeout=options_timeout)
            result.risks = inspect_changes(result.options)
            result.sections = _plan_sections(result.options)
        finally:
            if cleanup:
                self._discard(job_uuid, file_iri)
        return result

    def _discard(self, job_uuid: str | None, file_iri: str | None) -> None:
        """Delete an untriggered import job and its upload. Best-effort."""
        for path in (f"/api/3/import_jobs/{job_uuid}" if job_uuid else None, file_iri):
            if not path:
                continue
            try:
                self.client.delete(path)
            except Exception:  # noqa: BLE001 -- leaving a stray job behind is not worth raising over
                pass

    def discard_job(self, job_uuid: str, *, fetch_file_iri: bool = True) -> bool:
        """Delete an import job that was created but never triggered.

        Use for cleaning up jobs whose options never generated (the API-key
        import defect) or that a crashed run left behind. Fetches the job to
        resolve its uploaded file IRI unless ``fetch_file_iri=False``.

        Returns ``True`` (deletion is best-effort by design: a job that was
        already gone still counts as cleaned up).

        Example:
            >>> client = demo_client()  # doctest: +SKIP
            >>> client.import_config.discard_job("dd8779aa-963e-4e59-83b9-4d9b1a242e3c")  # doctest: +SKIP
            True
        """
        file_iri: str | None = None
        if fetch_file_iri:
            try:
                f = self.get_job(job_uuid).file
                file_iri = f if isinstance(f, str) else (f or {}).get("@id") if isinstance(f, dict) else None
            except Exception:  # noqa: BLE001 -- a vanished job still wants its delete attempt
                file_iri = None
        self._discard(job_uuid, file_iri)
        return True

    @requires_jwt(
        BaseAuth.OPERATION_CONFIG_IMPORT, "an API key's import job is created but its options are never generated"
    )
    def import_file(
        self,
        zip_path: str,
        *,
        modify_options: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        resolve: str | None = None,
        allow_schema_changes: bool = False,
        verify: bool = True,
        wait: bool = True,
        interval: float = 3.0,
        timeout: float = 600.0,
        options_timeout: float = 120.0,
        settle: bool = True,
        settle_timeout: float = 300.0,
        bump_existing: bool = True,
        retire_superseded: bool = True,
    ) -> ImportJobResult:
        """Import a Configuration-Export ``.zip`` end-to-end.

        Runs the full lifecycle: upload → create job → generate & wait for
        options → resolve conflicts → trigger → wait → verify. The option step is
        the wizard's "Choose Modules and Views to Import" screen: the appliance
        diffs the bundle against live and reports per-field ``changes`` plus a
        per-field merge action (overwrite vs keep existing).

        **Refuse-by-default safety.** Some of those changes drive a *destructive*
        appliance-wide migrate -- a ``tableName`` rename, a field type change, or a
        change to a unique-constraint field -- which can fail outright or wedge the
        box (e.g. a rename whose ``CREATE INDEX`` collides with the old table's
        index: Postgres ``42P07``). If the generated options contain any such
        change and you haven't said how to handle it, this raises ``ValueError``
        *before* triggering -- mirroring :meth:`~pyfsr.api.modules_admin.ModulesAdminAPI.publish`'s
        precheck. Pick one of ``modify_options`` / ``resolve`` / ``allow_schema_changes``
        to proceed (see :func:`inspect_changes` to view the risks first).

        Args:
            zip_path: path to the export ``.zip`` to import.
            modify_options: callback given the generated ``options`` dict; return
                the (mutated) dict to ``PUT`` back before triggering. Full control;
                takes precedence over ``resolve``. See :func:`connectors_only`,
                :func:`connector_flags`, :func:`merge_mode`, :func:`overwrite_all`,
                :func:`keep_existing`, :func:`skip_schema_changes`.
            resolve: one-shot conflict strategy instead of a callback -- one of
                ``"overwrite"`` (apply all field changes), ``"keep_existing"``
                (keep every existing field, add only new ones), or ``"skip_schema"``
                (import records/views but do **not** apply schema changes -- the safe
                way past a risky rename). This is the "just do it" flag.
            allow_schema_changes: proceed with the server-default options even when
                risky changes are present, without resolving them (default False).
            verify: raise :class:`~pyfsr.exceptions.FortiSOARException` if the run
                finishes in a failure state (``status`` "Error"/"Failed") -- the
                appliance reports a failed schema migrate right on the job, with the
                publish exception in ``errorMessage`` (e.g. the ``42P07`` duplicate-
                index wedge). With ``verify=False`` the failed job is returned for
                the caller to inspect instead (default True).
            wait: block until the import reaches a terminal status (default True).
            interval: seconds between import-run polls (default 3).
            timeout: give up waiting on the import run after this many seconds.
            options_timeout: give up waiting on option generation after this many
                seconds (default 120).
            settle: after a successful wait, block until the appliance schema
                cache is responsive again (default True) so a follow-on
                ``list_modules()`` / query doesn't hit a "Clearing Cache" /
                "Schema Update" 503. See :meth:`wait_until_ready`. Ignored when
                ``wait=False``.
            settle_timeout: give up waiting on the schema cache to settle after
                this many seconds (default 300); does not raise.
            bump_existing: re-version bundled installers the box would skip
                (default True). The importer skips a tgz widget whose exact
                name+version is installed, and a tgz connector unless the pack's
                version beats the installed one (dots dropped, compared as
                integers) -- so a re-import of changed code at the same version
                silently keeps the old code. With this on, such a widget or
                connector gets the next free patch version first (the widget's
                controllers and ``<name>-X.Y.Z`` references are rewritten to
                match, and every other file in the zip that names
                ``<name>-<old>`` -- e.g. a dashboard's widget type -- follows).
                What changed is on the result's ``bumpedInstallers``. The
                source zip is never modified.
            retire_superseded: after a bumped widget is confirmed installed,
                remove the version it replaced (default True). Every installed
                version's scripts load on every page, and a widget's directives
                and services register globally, so the old and new copies would
                both run. Every other installed version of that widget is
                removed unless a dashboard on the box still names
                ``<name>-<version>``; each bump entry records ``retired`` (the
                versions removed) and ``kept`` (``{version: reason}``).

        Returns:
            With ``wait=True``, the final job record (check ``status ==
            "Import Complete"``). With ``wait=False``, the job record right after
            triggering. Carries ``jobUuid`` either way.

        Raises:
            ValueError: if ``resolve`` is unknown, or if risky schema changes are
                present and none of ``modify_options`` / ``resolve`` /
                ``allow_schema_changes`` was given.
            FortiSOARException: if ``verify`` is set and the underlying schema
                migrate failed (carries the appliance's error, with remediation
                guidance for the half-applied-migration wedge).

        Example::

            # resolve="skip_schema" imports records and views but skips risky schema changes
            job = client.import_config.import_file("./bundle.zip", resolve="skip_schema")
            print(job["status"])
        """
        if resolve is not None and resolve not in _RESOLVERS:
            raise ValueError(
                f"unknown resolve strategy {resolve!r}; choose one of {sorted(_RESOLVERS)} or pass modify_options=..."
            )

        # Fail fast on bundled widgets the box will refuse: through the Import
        # Wizard the appliance swallows that rejection and still reports
        # "Import Complete".
        self.check_bundled_widgets(zip_path)
        bumps: list[dict[str, Any]] = []
        if bump_existing:
            zip_path, bumps = self.bump_bundled_installers(zip_path)

        uploaded = self.client.files.upload(zip_path)
        file_iri = uploaded.get("@id")
        if not file_iri:
            raise ValueError(f"file upload returned no @id: {uploaded!r}")

        job_uuid = self.create_job(file_iri)
        self.generate_options(job_uuid)
        options = self.wait_for_options(job_uuid, timeout=options_timeout)

        # Resolve the wizard's conflict step. A caller-supplied strategy (callback
        # or named resolver) takes ownership; otherwise refuse on risky changes
        # unless explicitly allowed.
        if modify_options is not None:
            options = modify_options(options)
            self.set_options(job_uuid, options)
        elif resolve is not None:
            options = _RESOLVERS[resolve](options)
            self.set_options(job_uuid, options)
        elif not allow_schema_changes:
            risks = inspect_changes(options)
            if risks:
                listed = "\n  - ".join(f"[{r['module']}] {r['message']}" for r in risks)
                raise ValueError(
                    "refusing to import: the generated options contain schema "
                    "changes that can fail or wedge the appliance-wide migrate:\n  - "
                    f"{listed}\n"
                    "Choose how to proceed: resolve='keep_existing' or 'skip_schema' "
                    "to import without applying these changes, resolve='overwrite' to "
                    "apply them, a custom modify_options=..., or allow_schema_changes="
                    "True to bypass this check."
                )

        self.trigger(job_uuid)
        if not wait:
            job = self.get_job(job_uuid)
            # Record the polled job UUID on the typed model (the wire record
            # carries its own @id/uuid, but legacy dict-compat callers read
            # ``result["jobUuid"]`` -- declared field, not __pydantic_extra__).
            if job.jobUuid is None:
                job.jobUuid = job_uuid
            job.bumpedInstallers = bumps or None
            return job

        final = self.wait_for_import(job_uuid, interval=interval, timeout=timeout)
        if settle and str(final.status or "").strip().lower() in _IMPORT_TERMINAL:
            # Job reports done, but the appliance-wide schema/cache rebuild can
            # outlive it -- wait for the schema layer to answer cleanly so the
            # caller's next list_modules()/query doesn't hit a stray 503.
            self.wait_until_ready(interval=interval, timeout=settle_timeout)
        if verify and str(final.status or "").strip().lower() in _IMPORT_FAILED:
            # A failed schema migrate is reported right on the job -- status "Error"
            # with the publish exception in errorMessage (e.g. the 42P07 duplicate-
            # index wedge). Raise it with remediation guidance rather than handing
            # back a job the caller has to remember to inspect.
            raise FortiSOARException(describe_migrate_failure(final.status, final.errorMessage))
        if verify and str(final.status or "").strip().lower() in _IMPORT_TERMINAL:
            self._verify_bundled_widgets(final)
        if retire_superseded and bumps and str(final.status or "").strip().lower() in _IMPORT_TERMINAL:
            self._retire_superseded_widgets(bumps)
        if final.jobUuid is None:
            final.jobUuid = job_uuid
        final.bumpedInstallers = bumps or None
        return final

    def _retire_superseded_widgets(self, bumps: list[dict[str, Any]]) -> None:
        """Remove every other installed version of a bumped widget no dashboard names.

        Records ``retired`` (versions removed) and ``kept`` (``{version: reason}``)
        on each widget bump entry.
        """
        widget_bumps = [b for b in bumps if b.get("kind") == "widget"]
        if not widget_bumps:
            return
        resp = self.client.get("/api/3/dashboard", params={"$limit": 1000})
        dashboards = resp.get("hydra:member", []) if isinstance(resp, dict) else []
        configs = [(str(d.get("displayName") or d.get("uuid")), json.dumps(d.get("config"))) for d in dashboards]
        for b in widget_bumps:
            name, new = b["name"], b["to"]
            records = self.client.widgets.list(name=name)
            b["retired"], b["kept"] = [], {}
            if not any(r.version == new and r.installed for r in records):
                b["kept"] = {str(r.version): f"{name} {new} is not installed" for r in records}
                continue
            for r in records:
                if r.version == new or not r.uuid:
                    continue
                ref = re.compile(rf"\b{re.escape(name)}-{re.escape(str(r.version))}(?!\.?\d)")
                users = [title for title, cfg in configs if ref.search(cfg)]
                if users:
                    b["kept"][str(r.version)] = f"still used by dashboard(s): {', '.join(users)}"
                    continue
                self.client.widgets.remove(r.uuid)
                b["retired"].append(str(r.version))

    def bump_bundled_installers(self, zip_path: str) -> tuple[str, list[dict[str, Any]]]:
        """Copy of ``zip_path`` with every bundled installer the box would skip re-versioned.

        See ``bump_existing`` on :meth:`import_file`. Returns ``(path, bumps)``;
        ``path`` is ``zip_path`` itself when nothing needed a bump.

        Example::

            path, bumps = client.import_config.bump_bundled_installers("./bundle.zip")
            for bump in bumps:
                print(bump)  # what was re-versioned; the source zip is left unchanged
        """
        from ..widget_dev import next_free_version, rebundle_widget_with_version, widget_info_from_tgz
        from .connectors import _rebundle_with_version, _tgz_identity

        if not (Path(zip_path).is_file() and zipfile.is_zipfile(zip_path)):
            return zip_path, []
        replace: dict[str, tuple[str, bytes]] = {}  # old member -> (new member, bytes)
        manifests: dict[str, list[dict[str, Any]]] = {}
        renames: list[tuple[str, str, str]] = []  # (widget name, old, new)
        bumps: list[dict[str, Any]] = []
        work = Path(tempfile.mkdtemp(prefix="pyfsr-import-bump-"))
        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
            for manifest in names:
                kind = (
                    "widgets"
                    if manifest.endswith("widgets/data.json")
                    else ("connectors" if manifest.endswith("connectors/data.json") else None)
                )
                if kind is None:
                    continue
                rows = json.loads(zf.read(manifest))
                if not isinstance(rows, list):
                    continue
                base = manifest[: -len("data.json")]
                changed = False
                for row in rows:
                    member = base + str(row.get("installer_path") or "")
                    if row.get("install_mode") != "tgz" or member not in names:
                        continue
                    src = work / Path(member).name
                    src.write_bytes(zf.read(member))
                    if kind == "widgets":
                        info = widget_info_from_tgz(src)
                        name, old = str(info["name"]), str(info["version"])
                        on_box = [str(r.version) for r in self.client.widgets.list(name=name)]
                        if old not in on_box:
                            continue
                        new = next_free_version(old, on_box)
                        new_tgz = Path(rebundle_widget_with_version(src, new, work / f"out-{name}"))
                        new_member = base + new_tgz.name
                        renames.append((name, old, new))
                    else:
                        name, old = _tgz_identity(src)
                        # One server-side name lookup per bundled connector: the full
                        # listing (refresh=True) was re-downloaded for every row.
                        installed = [
                            str(c.version)
                            for c in self.client.connectors.list_configured(name=name)
                            if c.name == name and c.version
                        ]
                        old_n = _dotless_int(old)
                        if not installed or old_n is None or all((_dotless_int(v) or 0) < old_n for v in installed):
                            continue
                        new = next_free_version(old, installed, must_exceed=installed)
                        new_tgz = Path(_rebundle_with_version(src, new))
                        new_member = member  # the connector importer reads the version from the row
                    replace[member] = (new_member, new_tgz.read_bytes())
                    row["version"] = new
                    row["installer_path"] = Path(new_member).name
                    bumps.append({"kind": kind[:-1], "name": name, "from": old, "to": new})
                    changed = True
                if changed:
                    manifests[manifest] = rows
            if not bumps:
                return zip_path, []
            out = work / Path(zip_path).name
            with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
                for item in zf.infolist():
                    if item.filename in replace:
                        new_member, data = replace[item.filename]
                        zout.writestr(new_member, data)
                    elif item.filename in manifests:
                        zout.writestr(item.filename, json.dumps(manifests[item.filename], indent=2))
                    elif renames and item.filename.endswith(".json"):
                        text = zf.read(item.filename).decode("utf-8")
                        for wname, old, new in renames:
                            text = re.sub(rf"\b{re.escape(wname)}-{re.escape(old)}(?!\.?\d)", f"{wname}-{new}", text)
                        zout.writestr(item.filename, text)
                    else:
                        zout.writestr(item, zf.read(item.filename))
        return str(out), bumps

    def check_bundled_widgets(self, zip_path: str) -> None:
        """Fail fast on any bundled tgz widget this box would refuse or fail to render.

        Raises :class:`~pyfsr.exceptions.WidgetIncompatible` (box refuses the
        upload) or :class:`~pyfsr.exceptions.WidgetWontBootstrap` (box accepts it
        but it renders as raw template text). The Import Wizard swallows both and
        still reports "Import Complete", so they are caught here instead.

        Example::

            client.import_config.check_bundled_widgets("./bundle.zip")  # raises before any upload
        """
        from ..widget_dev import widget_bootstrap_problems_from_tgz, widget_info_from_tgz

        if not (Path(zip_path).is_file() and zipfile.is_zipfile(zip_path)):
            return  # files.upload reports a bad path
        with zipfile.ZipFile(zip_path) as zf:
            for manifest in (n for n in zf.namelist() if n.endswith("widgets/data.json")):
                rows = json.loads(zf.read(manifest))
                base = manifest[: -len("data.json")]
                for row in rows if isinstance(rows, list) else []:
                    if row.get("install_mode") != "tgz" or not row.get("installer_path"):
                        continue
                    member = base + row["installer_path"]
                    if member not in zf.namelist():
                        continue  # the export validator reports a missing installer
                    with tempfile.TemporaryDirectory() as tmp:
                        tgz = Path(tmp) / Path(member).name
                        tgz.write_bytes(zf.read(member))
                        self.client.widgets.check_compatible(tgz)
                        # A widget the box ACCEPTS can still fail to bootstrap
                        # (wrong controller form / a UMD lib that aborts the AMD
                        # loader) -- it then renders as raw template text. The
                        # Import Wizard swallows that too, so fail fast here.
                        problems = widget_bootstrap_problems_from_tgz(tgz)
                        if problems:
                            widget_name = widget_info_from_tgz(tgz).get("name")
                            raise WidgetWontBootstrap(
                                f"bundled widget {widget_name!r} would upload but not render on the box: "
                                + "; ".join(msg for _code, msg in problems),
                                name=widget_name,
                                problems=problems,
                            )

    def _verify_bundled_widgets(self, job: ImportJobResult) -> None:
        """Every tgz widget the job was told to install must be on the box afterwards."""
        section = (job.options or {}).get("widgets") if isinstance(job.options, dict) else None
        if not isinstance(section, dict) or not section.get("include"):
            return
        wanted = [
            v
            for v in section.get("values") or []
            if v.get("install_mode") == "tgz" and v.get("include") and not v.get("exists")
        ]
        missing = [
            f"{v.get('name')} {v.get('version')}"
            for v in wanted
            if not any(r.version == v.get("version") for r in self.client.widgets.list(name=v.get("name")))
        ]
        if missing:
            raise WidgetNotInstalled(
                "import finished but these bundled widgets are not on the box: "
                + ", ".join(missing)
                + ". The appliance skips a refused widget silently; upload it with "
                "client.widgets.upload(<tgz>) to see the reason.",
                names=missing,
            )


def _dotless_int(version: str) -> int | None:
    digits = str(version).split("-", 1)[0].replace(".", "")
    return int(digits) if digits.isdigit() else None


def connectors_only(options: dict[str, Any]) -> dict[str, Any]:
    """``modify_options`` callback: import only connector configs, nothing else.

    Forces ``includeConfigurations=True`` / ``includeInstall=False`` on every
    connector entry (restore configs, don't reinstall the connector) and clears
    the other top-level sections so a broad export only re-applies connector
    configuration. A connector-only export is already scoped this way; this is
    insurance when importing from a larger bundle.
    """
    conn = options.get("connectors")
    if isinstance(conn, dict):
        for entry in conn.get("values") or []:
            entry["includeConfigurations"] = True
            entry["includeInstall"] = False
        conn["include"] = True
    for key, val in list(options.items()):
        if key == "connectors":
            continue
        if isinstance(val, dict) and "include" in val:
            val["include"] = False
    return options


def connector_flags(
    options: dict[str, Any],
    *,
    include_install: bool | None = None,
    include_configurations: bool | None = None,
) -> dict[str, Any]:
    """``modify_options`` helper: set the two per-connector import toggles.

    Each connector in a bundle carries two independent levers, matching the
    import wizard's connector row:

    - ``includeInstall`` -- (re)install the connector RPM/package itself.
    - ``includeConfigurations`` -- restore the connector's saved configurations
      (upserted by ``config_id``, secrets and all).

    Pass either as a bool to force it on/off across every connector in the
    bundle; leave it ``None`` to keep whatever the generated options already
    have. Unlike :func:`connectors_only`, this does **not** touch the other
    top-level sections -- use it when you want, say, "import everything, but do
    not reinstall connectors, only restore their configs"::

        client.import_config.import_file(
            "bundle.zip",
            modify_options=lambda o: connector_flags(
                o, include_install=False, include_configurations=True
            ),
        )
    """
    conn = options.get("connectors")
    if isinstance(conn, dict):
        for entry in conn.get("values") or []:
            if not isinstance(entry, dict):
                continue
            if include_install is not None:
                entry["includeInstall"] = include_install
            if include_configurations is not None:
                entry["includeConfigurations"] = include_configurations
        if include_install is not None or include_configurations is not None:
            conn["include"] = True
    return options


#: Valid ``whenExists`` merge modes for the record-set category (live-verified 8.0.0).
_RECORD_SET_MERGE_MODES = ("replace", "append")
#: Valid ``whenExists`` merge modes for the picklist category (live-verified 8.0.0).
_PICKLIST_MERGE_MODES = ("keep", "overwrite")


def merge_mode(
    options: dict[str, Any],
    *,
    record_sets: str | None = None,
    picklists: str | None = None,
) -> dict[str, Any]:
    """``modify_options`` helper: set the per-category merge behavior for existing data.

    When a bundle's records or picklists already exist on the target, the import
    wizard offers a per-category "when it exists" choice. Each entry in the
    generated options carries a ``whenExists`` string that pyfsr sets here:

    - ``record_sets`` -- ``"replace"`` (default) overwrites matching records with
      the bundle's; ``"append"`` adds the bundle's records alongside the existing
      ones. Sets ``options.recordSets.values[].whenExists``.
    - ``picklists`` -- ``"keep"`` (default) leaves each already-present picklist as
      it is; ``"overwrite"`` replaces it with the bundle's version. Sets
      ``options.picklistNames.values[].whenExists``.

    Pass either to force it across every entry in that category; leave it ``None``
    to keep whatever the generated options already have. Both vocabularies and
    their round-trip persistence are live-verified on 8.0.0. Note the read-only
    ``moduleNotExists`` flag on a record-set entry (the target module is missing):
    the engine skips such a set regardless of ``record_sets``.

    Example -- import records without clobbering existing rows, and refresh
    picklists::

        client.import_config.import_file(
            "bundle.zip",
            modify_options=lambda o: merge_mode(o, record_sets="append", picklists="overwrite"),
        )
    """
    if record_sets is not None:
        if record_sets not in _RECORD_SET_MERGE_MODES:
            raise ValueError(f"record_sets must be one of {_RECORD_SET_MERGE_MODES}, not {record_sets!r}")
        rs = options.get("recordSets")
        if isinstance(rs, dict):
            for entry in rs.get("values") or []:
                if isinstance(entry, dict):
                    entry["whenExists"] = record_sets
    if picklists is not None:
        if picklists not in _PICKLIST_MERGE_MODES:
            raise ValueError(f"picklists must be one of {_PICKLIST_MERGE_MODES}, not {picklists!r}")
        pl = options.get("picklistNames")
        if isinstance(pl, dict):
            for entry in pl.get("values") or []:
                if isinstance(entry, dict):
                    entry["whenExists"] = picklists
    return options


# --------------------------------------------------------------- module options
# The generated ``options["modules"]["values"]`` mirror the wizard's "Choose Modules
# and Views" screen. Each attribute carries the merge action the UI shows as a
# dropdown: "Overwrite with new version" == ``include: true / _include: "yes"``,
# "Keep old version" == ``include: false / _include: "no"``. The per-module "Schema"
# checkbox is ``_schema``. The helpers below set those levers; ``inspect_changes``
# reports the changes that make applying them dangerous.


def _iter_modules(options: dict[str, Any]):
    """Yield each module entry under ``options["modules"]["values"]``."""
    mods = options.get("modules") if isinstance(options, dict) else None
    if isinstance(mods, dict):
        for m in mods.get("values") or []:
            if isinstance(m, dict):
                yield m


def _iter_attributes(module: dict[str, Any]):
    """Yield each attribute dict under a module's ``attributes`` list."""
    for a in module.get("attributes") or []:
        if isinstance(a, dict):
            yield a


def overwrite_all(options: dict[str, Any]) -> dict[str, Any]:
    """``modify_options`` helper: "Overwrite with new version" for every field.

    Sets ``include=True`` / ``_include="yes"`` on every module attribute, applying
    all field changes from the bundle. Note this *applies* schema changes too -- if
    a change is a risky rename/type change, prefer :func:`skip_schema_changes`.
    """
    for m in _iter_modules(options):
        for a in _iter_attributes(m):
            a["include"] = True
            a["_include"] = "yes"
    return options


def keep_existing(options: dict[str, Any], fields: list[str] | None = None) -> dict[str, Any]:
    """``modify_options`` helper: "Keep old version" for existing fields.

    Sets ``include=False`` / ``_include="no"`` on each *existing* field (one whose
    counterpart is already live), so its incoming change is not applied; brand-new
    fields are left included so they're still added. ``fields`` limits this to the
    named fields (matched on ``name`` or ``title``); ``None`` keeps every existing
    field.
    """
    want = set(fields) if fields is not None else None
    for m in _iter_modules(options):
        for a in _iter_attributes(m):
            if not a.get("exists"):
                continue  # new fields have no keep/overwrite choice -- leave them in
            if want is None or a.get("name") in want or a.get("title") in want:
                a["include"] = False
                a["_include"] = "no"
    return options


def skip_schema_changes(options: dict[str, Any]) -> dict[str, Any]:
    """``modify_options`` helper: import records/views but apply no schema changes.

    Clears each module's ``_schema`` flag (the wizard's per-module "Schema"
    checkbox), so the import does not run the schema migration -- no table rename,
    column type change, or index/constraint rebuild. This is the safe way past a
    risky change (see :func:`inspect_changes`) that would otherwise fail or wedge
    the appliance-wide migrate.
    """
    for m in _iter_modules(options):
        m["_schema"] = False
    return options


def inspect_changes(options: dict[str, Any]) -> list[dict[str, Any]]:
    """Report schema changes in generated import options that can break a migrate.

    Walks the included modules/attributes and flags the change classes that drive a
    *destructive* appliance-wide migrate: a module ``tableName``/identity change (a
    rename whose ``CREATE INDEX`` can collide → Postgres ``42P07``), an attribute
    type change (column rewrite), and any change to a unique-constraint field
    (constraint/index rebuild). Each item is
    ``{module, scope, field, kind, message}``. An empty list means the options are
    safe to import as-is.
    """
    risks: list[dict[str, Any]] = []
    for m in _iter_modules(options):
        if not m.get("include", True):
            continue
        mtype = m.get("type") or m.get("name")
        for ch in m.get("changes") or []:
            if not isinstance(ch, dict):
                continue
            field = ch.get("field")
            if isinstance(field, str) and field.lower() in _RISKY_MODULE_FIELDS:
                risks.append(
                    {
                        "module": mtype,
                        "scope": "module",
                        "field": field,
                        "kind": f"{field} change",
                        "message": ch.get("message") or f"{field} changed",
                    }
                )
        for a in _iter_attributes(m):
            if not a.get("include", True):
                continue  # field set to "keep existing" -- its change won't apply
            aname = a.get("name")
            entries: list[dict[str, Any]] = []
            changes = a.get("changes")
            if isinstance(changes, dict):
                for v in changes.values():
                    if isinstance(v, list):
                        entries.extend(e for e in v if isinstance(e, dict))
            if any(e.get("field") == "type" for e in entries):
                risks.append(
                    {
                        "module": mtype,
                        "scope": "attribute",
                        "field": aname,
                        "kind": "field type change",
                        "message": f"field {aname!r} changes type (column rewrite)",
                    }
                )
            if a.get("inUniqueConstraint") and entries:
                risks.append(
                    {
                        "module": mtype,
                        "scope": "attribute",
                        "field": aname,
                        "kind": "unique-constraint field change",
                        "message": f"field {aname!r} is in a unique constraint and changes (constraint/index rebuild)",
                    }
                )
    return risks


#: Named one-shot conflict strategies for ``import_file(resolve=...)``.
_RESOLVERS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "overwrite": overwrite_all,
    "keep_existing": keep_existing,
    "skip_schema": skip_schema_changes,
}
