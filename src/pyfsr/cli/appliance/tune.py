"""``pyfsr appliance tune`` -- read, plan, apply and roll back FortiSOAR backend tuning.

Everything runs over the appliance transport. Reads never change the box. ``profile --apply``
and ``rollback`` change it, and say so in their arguments (``--apply``, ``--yes``):

* apply: plan first (the same plan a dry run prints), back up every file it will edit to
  ``/root/pyfsr-tune/<ts>/`` with a manifest, then edit, restart only the affected units, wait
  for them to be active, ``restorecon`` the edited files, and verify with ``fsr_diagnose.sh``
  (or the built-in checks when no diagnoser is available). Verification never fails the apply.
* rollback: restore a backup directory, undo the Elasticsearch stop/mask if the profile made
  it, restart the same units, and verify the same way.
"""

from __future__ import annotations

import difflib
import json
import re
import shlex
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from . import diagnose as diagnose_cmds
from . import tune_above
from .transport import Transport, TransportError
from .tune_profiles import ES_UNIT, PROFILES, SERVICES, SETTINGS, SETTINGS_BY_KEY, UNIT_ORDER, Setting

BACKUP_ROOT = "/root/pyfsr-tune"
#: Below this, with no swap configured, the box is flagged.
LOW_AVAIL_MB = 2048
PHP_ERROR_LOG = "/var/log/php-fpm/error.log"
_TS = re.compile(r"^\d{8}-\d{6}$")

Sleep = Callable[[float], None]


# --- state ---------------------------------------------------------------------------------
@dataclass
class ServiceState:
    state: str
    mem_mb: int | None


@dataclass
class BoxState:
    """What one read of the box found. ``settings`` maps key -> current value (None when absent)."""

    settings: dict[str, str | None]
    files: dict[str, str | None]  # resolved path -> content (None if unreadable)
    resolved: dict[str, str]  # "systemd:<unit>" -> resolved unit file path
    services: dict[str, ServiceState]
    mem_used_mb: int | None = None
    mem_avail_mb: int | None = None
    swap_mb: int | None = None
    php_max_children_hits: int | None = None
    unlabeled_etc: list[str] = field(default_factory=list)
    es_enabled: str = ""

    def flags(self) -> list[dict[str, str]]:
        """Risky values, each as ``{"level": "warn", "what": "..."}``."""
        out: list[dict[str, str]] = []
        if (self.php_max_children_hits or 0) > 0:
            out.append(
                {
                    "level": "warn",
                    "what": f"php-fpm reached pm.max_children {self.php_max_children_hits} time(s) in total, "
                    f"all time ({PHP_ERROR_LOG}); bench and apply report the hits in their own window",
                }
            )
        if self.unlabeled_etc:
            out.append(
                {
                    "level": "warn",
                    "what": f"{len(self.unlabeled_etc)} file(s) under /etc are unlabeled_t "
                    f"(e.g. {self.unlabeled_etc[0]}); run restorecon -Rv /etc",
                }
            )
        if self.swap_mb == 0 and self.mem_avail_mb is not None and self.mem_avail_mb < LOW_AVAIL_MB:
            out.append(
                {
                    "level": "warn",
                    "what": f"no swap and only {self.mem_avail_mb} MB available; the OOM killer will pick a service",
                }
            )
        if self.es_enabled == "masked":
            out.append(
                {
                    "level": "info",
                    "what": "elasticsearch is masked: global search, POST /api/search "
                    "and the FortiAI org-context KB are off",
                }
            )
        return out


_SERVICE_STATE_SCRIPT = "\n".join(
    [
        f"for s in {' '.join(SERVICES)}; do m=$(systemctl show -p MemoryCurrent --value $s.service 2>/dev/null); "
        "a=$(systemctl is-active $s.service 2>/dev/null); "
        'case "$m" in \'\'|*[!0-9]*) m=0;; esac; echo "@@SVC $s $a $m"; done',
        'free -m | awk \'NR==2{print "@@MEM "$3" "$7}\'',
        "free -m | awk 'NR==3{print \"@@SWAP \"$2}'",
        f"echo \"@@PHP $(grep -c 'server reached pm.max_children' {PHP_ERROR_LOG} 2>/dev/null || echo 0)\"",
        "find /etc -xdev -context '*unlabeled_t*' 2>/dev/null | head -50 | sed 's/^/@@UNL /'",
        'echo "@@ES $(systemctl is-enabled elasticsearch 2>/dev/null)"',
    ]
)


def _file_script(paths: list[str]) -> str:
    lines = []
    for lp in paths:
        lines.append(f"echo '@@FILE {lp}'")
        if lp.startswith("systemd:"):
            unit = shlex.quote(lp.split(":", 1)[1])
            lines.append(f'P=$(systemctl show -p FragmentPath --value {unit}); [ -n "$P" ] && cat "$P" 2>/dev/null')
        else:
            lines.append(f"cat {shlex.quote(lp)} 2>/dev/null")
        # A file without a trailing newline would glue the marker onto its last line, so the
        # marker is printed after a newline of its own; _parse_files drops exactly that newline.
        lines.append("printf '\\n@@END\\n'")
    return "\n".join(lines)


def _logical_paths() -> list[str]:
    seen: list[str] = []
    for s in SETTINGS:
        for path in (s.path, s.override[0] if s.override else None):
            if path and path not in seen:
                seen.append(path)
    return seen


def effective_location(setting: Setting, files: dict[str, str | None], resolved: dict[str, str]) -> tuple[str, str]:
    """The (resolved path, pattern) that holds the live value: the override file when it sets the key."""
    if setting.override:
        opath, opattern = setting.override
        content = files.get(resolved.get(opath, opath))
        if content is not None and re.search(opattern, content):
            return resolved.get(opath, opath), opattern
    return resolved.get(setting.path, setting.path), setting.pattern


def _parse_files(out: str) -> dict[str, str]:
    """Split the ``@@FILE <logical>`` ... ``@@END`` blocks. Keys are logical paths.

    Content comes back byte-for-byte: the one newline printed just before the ``@@END``
    marker is removed, nothing else.
    """
    files: dict[str, str] = {}
    current: str | None = None
    buf: list[str] = []
    for line in out.splitlines(keepends=True):
        if line.startswith("@@FILE "):
            current = line[len("@@FILE ") :].strip()
            buf = []
        elif line.rstrip("\r\n") == "@@END" and current is not None:
            text = "".join(buf)
            files[current] = text[:-1] if text.endswith("\n") else text
            current = None
        elif current is not None:
            buf.append(line)
    return files


def _resolve_systemd_unit_paths(transport: Transport) -> dict[str, str]:
    out = {}
    for lp in _logical_paths():
        if lp.startswith("systemd:"):
            unit = lp.split(":", 1)[1]
            r = transport.run(["systemctl", "show", "-p", "FragmentPath", "--value", unit], sudo=True)
            if r.ok and r.stdout.strip():
                out[lp] = r.stdout.strip()
    return out


def read_state(transport: Transport) -> BoxState:
    """One read of every tuned file and the per-service state. Never writes."""
    resolved = _resolve_systemd_unit_paths(transport)
    # Read each logical path once; the resolved path is what gets edited.
    file_out = transport.run(["bash", "-s"], input_text=_file_script(_logical_paths()), sudo=True, timeout=120)
    logical = _parse_files(file_out.stdout)
    files: dict[str, str | None] = {}
    for lp in _logical_paths():
        content = logical.get(lp) or None
        files[resolved.get(lp, lp)] = content
    settings: dict[str, str | None] = {}
    for s in SETTINGS:
        path, pattern = effective_location(s, files, resolved)
        settings[s.key] = _current_value(pattern, files.get(path))

    svc_out = transport.run(["bash", "-s"], input_text=_SERVICE_STATE_SCRIPT, sudo=True, timeout=120).stdout
    services: dict[str, ServiceState] = {}
    st = BoxState(settings=settings, files=files, resolved=resolved, services=services)
    for line in svc_out.splitlines():
        if line.startswith("@@SVC "):
            _, name, state, mem = (line.split(None, 3) + ["0"])[:4]
            services[name] = ServiceState(state=state, mem_mb=int(mem) // 1048576 if mem.isdigit() else None)
        elif line.startswith("@@MEM "):
            used, _, avail = line[len("@@MEM ") :].partition(" ")
            st.mem_used_mb = int(used) if used.isdigit() else None
            st.mem_avail_mb = int(avail) if avail.isdigit() else None
        elif line.startswith("@@SWAP "):
            v = line[len("@@SWAP ") :].strip()
            st.swap_mb = int(v) if v.isdigit() else None
        elif line.startswith("@@PHP "):
            v = line[len("@@PHP ") :].strip()
            st.php_max_children_hits = int(v) if v.isdigit() else None
        elif line.startswith("@@UNL "):
            st.unlabeled_etc.append(line[len("@@UNL ") :].strip())
        elif line.startswith("@@ES "):
            st.es_enabled = line[len("@@ES ") :].strip()
    return st


def _current_value(pattern: str, content: str | None) -> str | None:
    if content is None:
        return None
    m = re.search(pattern, content)
    return m.group(1) if m else None


# --- profile plan --------------------------------------------------------------------------
@dataclass
class Change:
    key: str
    path: str  # resolved file path
    old: str | None
    new: str
    unit: str
    reason: str


@dataclass
class Plan:
    profile: str
    changes: list[Change]  # only settings whose value differs
    unchanged: list[str]
    new_files: dict[str, tuple[str, str]]  # resolved path -> (old content, new content)
    units: list[str]
    daemon_reload: bool
    es_disable: bool
    errors: list[str]
    above: list[dict[str, Any]] = field(default_factory=list)  # kept: the box is above the table's value

    def diff_text(self) -> str:
        out = []
        for path, (old, new) in self.new_files.items():
            out.append(f"--- {path}\n+++ {path} (planned)")
            out.extend(difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=0))
            out.append("")
        return "\n".join(out)


def _replace_group1(text: str, pattern: str, value: str) -> str:
    m = re.search(pattern, text)
    if not m:  # guarded by the caller; kept for safety
        raise ValueError(f"pattern {pattern!r} not found")
    start, end = m.span(1)
    return text[:start] + value + text[end:]


def build_plan(
    state: BoxState,
    profile: str,
    *,
    no_es: bool = False,
    table: dict[str, tuple[str, str]] | None = None,
    raise_only: bool = False,
) -> Plan:
    """What ``profile`` (or an explicit ``table``, e.g. from ``tune size``) would change on this box.

    Pure: takes a :class:`BoxState`. ``raise_only`` (sizing): a value the box holds above the table's is
    never lowered; it is kept and reported in ``Plan.above`` with its evidence.
    """
    if table is None and profile not in PROFILES:
        raise ValueError(f"unknown profile {profile!r}; choose one of {', '.join(PROFILES)}")
    if no_es and profile != "small":
        raise ValueError("--no-es is only for the small profile")
    if table is None:
        table = PROFILES[profile]
    errors: list[str] = []
    changes: list[Change] = []
    unchanged: list[str] = []
    working: dict[str, str] = {}
    above: list[dict[str, Any]] = []
    for key, (value, reason) in table.items():
        s = SETTINGS_BY_KEY[key]
        path, pattern = effective_location(s, state.files, state.resolved)
        content = working.get(path, state.files.get(path))
        if content is None:
            errors.append(f"{key}: {path} not readable")
            continue
        current = _current_value(pattern, content)
        if current is None:
            errors.append(f"{key}: pattern not found in {path}")
            continue
        if current == value:
            unchanged.append(key)
            continue
        if raise_only and tune_above.is_above(current, value):
            above.append(tune_above.note(key, current, value))
            continue
        working[path] = _replace_group1(content, pattern, value)
        changes.append(Change(key=key, path=path, old=current, new=value, unit=s.unit, reason=reason))
    new_files = {p: (state.files[p] or "", new) for p, new in working.items()}
    units = _ordered_units({c.unit for c in changes})
    daemon_reload = any(p.startswith(("/etc/systemd", "/usr/lib/systemd", "/lib/systemd")) for p in working)
    # ES is stopped and masked, not restarted, so it is not in ``units``.
    es_disable = bool(no_es) and state.es_enabled != "masked"
    return Plan(profile, changes, unchanged, new_files, units, daemon_reload, es_disable, errors, above)


def _ordered_units(units: set[str]) -> list[str]:
    ordered = [u for u in UNIT_ORDER if u in units]
    return ordered + sorted(u for u in units if u not in UNIT_ORDER)


# --- apply / rollback ----------------------------------------------------------------------
@dataclass
class VerifyResult:
    units_active: dict[str, str]
    php_max_children_hits: int | None
    failed_units: int | None
    restorecon_ok: bool
    diagnose_output: str | None
    diagnose_skipped: str | None  # why diagnose did not run
    warnings: list[str]
    #: php-fpm pm.max_children hits added during this apply or rollback (None if unknown).
    php_hits_since: int | None = None


@dataclass
class ApplyResult:
    ts: str
    backup_dir: str
    edited: list[str]
    units: list[str]
    es_disabled: bool
    verify: VerifyResult


def _now_ts() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


def _must(
    transport: Transport, argv: list[str], *, sudo: bool = True, input_text: str | None = None, timeout: float = 120
) -> str:
    return transport.run(argv, sudo=sudo, input_text=input_text, timeout=timeout).check().stdout


def wait_active(
    transport: Transport, unit: str, *, timeout: float = 180, interval: float = 5, sleep: Sleep = time.sleep
) -> str:
    """Poll ``systemctl is-active`` until active; returns the last state seen."""
    state = ""
    waited = 0.0
    while True:
        state = transport.run(["systemctl", "is-active", unit], sudo=False).stdout.strip()
        if state == "active" or waited >= timeout:
            return state
        sleep(interval)
        waited += interval


def _verify(
    transport: Transport,
    units: list[str],
    edited: list[str],
    *,
    diagnose_script: str | None,
    sleep: Sleep,
    timeout: float = 180,
    php_before: int | None = None,
) -> VerifyResult:
    warnings: list[str] = []
    active = {u: wait_active(transport, u, timeout=timeout, sleep=sleep) for u in units}
    for u, st in active.items():
        if st != "active":
            warnings.append(f"{u} is {st or 'unknown'} after restart")
    restorecon_ok = True
    if edited:
        r = transport.run(["restorecon", "-v", *edited], sudo=True)
        restorecon_ok = r.ok
        if not r.ok:
            warnings.append(f"restorecon failed: {r.stderr.strip()[:200]}")
    hits = _php_hits(transport)
    failed = _failed_units(transport)
    diag_out: str | None = None
    skipped: str | None = None
    try:
        if diagnose_script is not None:
            diag_out = diagnose_cmds.run(transport, local_script=diagnose_script)
        else:
            diag_out = diagnose_cmds.run(transport)
    except FileNotFoundError as e:
        skipped = str(e)
        warnings.append(
            "fsr_diagnose.sh not available; ran the built-in checks instead "
            "(pass --diagnose-script <path> to run the diagnoser)"
        )
    except (TransportError, OSError) as e:  # verification must not fail the apply
        skipped = f"fsr_diagnose.sh failed: {str(e)[:200]}"
        warnings.append(skipped)
    since = hits - php_before if hits is not None and php_before is not None else None
    return VerifyResult(active, hits, failed, restorecon_ok, diag_out, skipped, warnings, since)


def _php_hits(transport: Transport) -> int | None:
    r = transport.run(["grep", "-c", "server reached pm.max_children", PHP_ERROR_LOG], sudo=True)
    out = r.stdout.strip()
    return int(out) if out.isdigit() else 0 if r.returncode == 1 else None


def _failed_units(transport: Transport) -> int | None:
    r = transport.run(["bash", "-c", "systemctl --failed --no-legend | wc -l"], sudo=False)
    return int(r.stdout.strip()) if r.stdout.strip().isdigit() else None


def apply_plan(
    transport: Transport,
    plan: Plan,
    *,
    diagnose_script: str | None = None,
    sleep: Sleep = time.sleep,
    ts: str | None = None,
) -> ApplyResult:
    """Back up, edit, restart the affected units, verify. Refuses a plan with errors."""
    if plan.errors:
        raise TransportError("plan has errors; nothing changed:\n  " + "\n  ".join(plan.errors))
    if not plan.new_files and not plan.es_disable:
        raise TransportError("nothing to change: the box already matches this profile")
    ts = ts or _now_ts()
    bdir = f"{BACKUP_ROOT}/{ts}"
    edited = sorted(plan.new_files)
    php_before = _php_hits(transport)  # the window starts before anything changes
    # 1. backup before any edit, then the manifest that rollback reads
    _must(transport, ["mkdir", "-p", "-m", "700", bdir])
    for path in edited:
        _must(transport, ["mkdir", "-p", f"{bdir}{_parent(path)}"])
        _must(transport, ["cp", "-p", path, f"{bdir}{path}"])
    manifest = {
        "ts": ts,
        "profile": plan.profile,
        "files": edited,
        "units": plan.units,
        "daemon_reload": plan.daemon_reload,
        "es_disabled": plan.es_disable,
    }
    _must(transport, ["tee", f"{bdir}/manifest.json"], input_text=json.dumps(manifest, indent=1))
    # 2. edit (exact planned content), 3. ES off if asked, 4. units, 5. restart affected units only
    for path in edited:
        _must(transport, ["tee", path], input_text=plan.new_files[path][1])
    if plan.es_disable:
        _must(transport, ["systemctl", "stop", ES_UNIT])
        _must(transport, ["systemctl", "mask", ES_UNIT])
    if plan.daemon_reload:
        _must(transport, ["systemctl", "daemon-reload"])
    for unit in plan.units:
        _must(transport, ["systemctl", "restart", unit], timeout=300)
    verify = _verify(transport, plan.units, edited, diagnose_script=diagnose_script, sleep=sleep, php_before=php_before)
    return ApplyResult(ts, bdir, edited, plan.units, plan.es_disable, verify)


def _parent(path: str) -> str:
    return path.rsplit("/", 1)[0] or "/"


def latest_backup(transport: Transport) -> str:
    """Name of the newest backup directory under :data:`BACKUP_ROOT`."""
    out = transport.run(["ls", "-1", BACKUP_ROOT], sudo=True).stdout.split()
    stamps = sorted(x for x in out if _TS.match(x))
    if not stamps:
        raise TransportError(f"no tune backups under {BACKUP_ROOT}")
    return stamps[-1]


def rollback(
    transport: Transport, ts: str | None = None, *, diagnose_script: str | None = None, sleep: Sleep = time.sleep
) -> ApplyResult:
    """Restore the files a backup holds, undo the ES change, restart the same units, verify."""
    ts = ts or latest_backup(transport)
    php_before = _php_hits(transport)
    if not _TS.match(ts):
        raise ValueError(f"not a backup name: {ts!r} (expected YYYYMMDD-HHMMSS)")
    bdir = f"{BACKUP_ROOT}/{ts}"
    manifest = json.loads(_must(transport, ["cat", f"{bdir}/manifest.json"]))
    files = list(manifest["files"])
    for path in files:
        if not path.startswith("/"):
            raise TransportError(f"manifest path is not absolute: {path!r}")
        _must(transport, ["cp", "-p", f"{bdir}{path}", path])
    if manifest.get("es_disabled"):
        _must(transport, ["systemctl", "unmask", ES_UNIT])
        _must(transport, ["systemctl", "start", ES_UNIT], timeout=300)
    if manifest.get("daemon_reload"):
        _must(transport, ["systemctl", "daemon-reload"])
    units = list(manifest.get("units", []))
    for unit in units:
        _must(transport, ["systemctl", "restart", unit], timeout=300)
    verify = _verify(transport, units, files, diagnose_script=diagnose_script, sleep=sleep, php_before=php_before)
    return ApplyResult(ts, bdir, files, units, bool(manifest.get("es_disabled")), verify)


# --- JSON-friendly view --------------------------------------------------------------------
def settings_view(state: BoxState) -> dict[str, Any]:
    return {
        "settings": state.settings,
        "services": {k: {"state": v.state, "mem_mb": v.mem_mb} for k, v in state.services.items()},
        "mem": {"used_mb": state.mem_used_mb, "avail_mb": state.mem_avail_mb, "swap_mb": state.swap_mb},
        "php_max_children_hits": state.php_max_children_hits,
        "unlabeled_etc": state.unlabeled_etc,
        "elasticsearch": state.es_enabled,
        "flags": state.flags(),
        "above_stock": above_stock(state),
    }


# --- text rendering ------------------------------------------------------------------------
def render_show(state: BoxState) -> str:
    lines: list[str] = []
    by_service: dict[str, list[Setting]] = {}
    for s in SETTINGS:
        by_service.setdefault(s.service, []).append(s)
    for service, items in by_service.items():
        lines.append(service)
        for s in items:
            value = state.settings.get(s.key)
            lines.append(f"  {s.key:<30} {value if value is not None else '(not found)'}")
    lines.append("")
    lines.append("services (state, memory MB)")
    for name in SERVICES:
        svc = state.services.get(name)
        if svc is None:
            continue
        mem = "-" if svc.mem_mb is None else str(svc.mem_mb)
        lines.append(f"  {name:<28} {svc.state:<10} {mem}")
    lines.append("")
    lines.append(f"memory used {state.mem_used_mb} MB, available {state.mem_avail_mb} MB, swap {state.swap_mb} MB")
    flags = state.flags()
    lines.append("flags: " + ("none" if not flags else ""))
    for f in flags:
        lines.append(f"  [{f['level']}] {f['what']}")
    lines.append("")
    lines.append(tune_above.render(above_stock(state), title="above the standard install's stock values"))
    return "\n".join(lines)


def box_ram_gb(state: BoxState) -> int:
    """The box's RAM to the nearest 4 GB (used + available reads a little under the size)."""
    total_mb = (state.mem_used_mb or 0) + (state.mem_avail_mb or 0)
    return max(4, int(round(total_mb / 1024 / 4)) * 4)


def above_stock(state: BoxState) -> list[dict[str, Any]]:
    """Settings this box holds above the standard install's stock values (``tune show``)."""
    return tune_above.notes(state.settings, tune_above.stock_recommendation(box_ram_gb(state)))


def render_plan(plan: Plan, *, dry_run: bool) -> str:
    head = f"profile {plan.profile}: {len(plan.changes)} change(s), {len(plan.unchanged)} already set"
    lines = [head + (" (dry run, nothing changed)" if dry_run else "")]
    for c in plan.changes:
        lines.append(f"  {c.key:<30} {c.old} -> {c.new}   ({c.reason})")
    for e in plan.errors:
        lines.append(f"  ERROR {e}")
    if plan.above:
        lines.append(tune_above.render(plan.above, title="above the recommendation"))
    if plan.units:
        lines.append("restart: " + ", ".join(plan.units))
    if plan.daemon_reload:
        lines.append("systemctl daemon-reload (unit file changes)")
    if plan.es_disable:
        lines.append(f"stop and mask {ES_UNIT} (--no-es): global search and the FortiAI KB stop working")
    if plan.new_files and dry_run:
        lines.append("")
        lines.append(plan.diff_text())
    return "\n".join(lines)


def render_result(result: ApplyResult, *, verb: str) -> str:
    v = result.verify
    lines = [f"{verb} done. backup: {result.backup_dir}"]
    lines.append("edited: " + (", ".join(result.edited) or "none"))
    lines.append(
        "units: " + ", ".join(f"{u}={st}" for u, st in v.units_active.items()) if v.units_active else "units: none"
    )
    lines.append(f"restorecon: {'ok' if v.restorecon_ok else 'FAILED'}")
    total = v.php_max_children_hits if v.php_max_children_hits is not None else "unknown"
    since = v.php_hits_since if v.php_hits_since is not None else "unknown"
    lines.append(f"php max_children hits: {total} all time, {since} since this {verb}")
    lines.append(f"failed units: {v.failed_units if v.failed_units is not None else 'unknown'}")
    if v.diagnose_output is not None:
        lines.append("--- fsr_diagnose ---")
        lines.append(v.diagnose_output.rstrip())
    for w in v.warnings:
        lines.append(f"WARNING {w}")
    return "\n".join(lines)
