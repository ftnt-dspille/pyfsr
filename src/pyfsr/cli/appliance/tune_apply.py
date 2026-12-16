"""``tune apply --from``: take a sizing from the calculator page, recompute it, plan it on a box, check the box.

The page's "Copy for pyfsr" button copies its share link; the ``#s=`` part is base64url JSON holding the
inputs, the assumptions edited on the page (``coeff``) and the box the page shows with its settings
(``rec``). A scenario file from the page's Export button works too. The settings are recomputed here with
the Python model under the same edited assumptions; the page's own figures are only compared against.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

from . import tune_model as M
from . import tune_size as S
from . import tune_size_data as D

_NAMESPACES = {"data": D, "size": S}


@dataclass
class PageSizing:
    inputs: dict[str, Any]
    coeff: dict[str, Any]  # "data.NAME" / "size.NAME" -> value, as edited on the page
    use: str  # prod | lab
    box: dict[str, Any] | None  # {"vcpu", "ram_gb", "disk_gb"} the page showed
    page_settings: dict[str, str] | None  # setting -> value as the page computed it


def _b64json(blob: str) -> dict[str, Any]:
    s = blob.strip().replace("-", "+").replace("_", "/")
    s += "=" * (-len(s) % 4)
    try:
        return json.loads(base64.b64decode(s).decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ValueError(f"not a sizing link or blob: {e}") from None


def decode(source: str) -> PageSizing:
    """A share link, its ``#s=`` blob, a scenario JSON's text, or a path to a scenario JSON file."""
    text = source.strip()
    if not text.startswith(("{", "http", "file:", "#")) and "#s=" not in text and len(text) < 4096:
        p = Path(text).expanduser()
        try:
            is_path = p.suffix == ".json" or p.is_file()
        except OSError:  # a bare blob longer than the OS name limit (Linux raises ENAMETOOLONG)
            is_path = False
        if is_path:
            text = p.read_text(encoding="utf-8").strip()
    if text.startswith("{"):
        doc = json.loads(text)
        if doc.get("format") != "pyfsr-tune-scenario" or doc.get("version") != 1:
            raise ValueError("not a sizing scenario (format pyfsr-tune-scenario, version 1)")
        rec = doc.get("rec") or {}
        return PageSizing(
            inputs=doc.get("inputs") or {},
            coeff=doc.get("coefficients") or {},
            use="lab" if doc.get("use") == "lab" else "prod",
            box=rec.get("box"),
            page_settings=rec.get("settings"),
        )
    m = re.search(r"#s=([A-Za-z0-9_\-]+)", text)
    obj = _b64json(m.group(1) if m else text)
    if obj.get("v") != 1 or not isinstance(obj.get("s"), dict):
        raise ValueError("not a sizing link (expected version 1 state)")
    rec = obj.get("rec") or {}
    return PageSizing(
        inputs=obj["s"].get("inputs") or {},
        coeff=obj["s"].get("coeff") or {},
        use="lab" if obj.get("use") == "lab" else "prod",
        box=rec.get("box"),
        page_settings=rec.get("settings"),
    )


@contextlib.contextmanager
def overrides(coeff: dict[str, Any]) -> Iterator[None]:
    """Set the page's edited assumptions on the model modules for the duration; unknown keys are refused."""
    saved: list[tuple[Any, str, Any]] = []
    try:
        for key, value in coeff.items():
            ns, _, name = key.partition(".")
            mod = _NAMESPACES.get(ns)
            if mod is None or not hasattr(mod, name):
                raise ValueError(f"unknown assumption {key!r}")
            old = getattr(mod, name)
            if not isinstance(old, (int, float)) or isinstance(old, bool):
                raise ValueError(f"assumption {key!r} is not editable")
            saved.append((mod, name, old))
            setattr(mod, name, type(old)(value))
        yield
    finally:
        for mod, name, old in reversed(saved):
            setattr(mod, name, old)


def workload(ps: PageSizing, box: dict[str, Any] | None = None) -> M.Advanced:
    """The page's inputs on ``box`` (default: the box the page showed)."""
    names = {f.name for f in fields(M.Advanced)}
    kw = {k: v for k, v in ps.inputs.items() if k in names and k != "step_mix"}
    box = box or ps.box
    if box:
        kw.update(vcpu=box["vcpu"], ram_gb=box["ram_gb"], disk_floor_gb=box["disk_gb"])
    kw["disk_mode"] = "lab" if ps.use == "lab" else "guide"
    return M.Advanced(**kw)


def recommended_box(ps: PageSizing) -> dict[str, Any]:
    """pyfsr's own choice of box for the page's inputs (the page's chooseBox, in Python)."""
    large = M.PRESETS["large-ha"][1]
    fallback = {"vcpu": large.vcpu, "ram_gb": large.ram_gb, "disk_gb": large.disk_floor_gb}
    a = workload(ps)
    return M.choose_box(a, M.page_floor(ps.use), fallback)


def recompute(ps: PageSizing) -> tuple[M.Result, list[str]]:
    """pyfsr's box and settings under the page's edits, and every point where the page said otherwise."""
    notes = []
    with overrides(ps.coeff):
        box = recommended_box(ps)
        if ps.box and any(ps.box[k] != box[k] for k in ("vcpu", "ram_gb", "disk_gb")):
            notes.append(
                f"box: page {ps.box['vcpu']} vCPU / {ps.box['ram_gb']} GB / {ps.box['disk_gb']} GB, pyfsr recommends "
                f"{box['vcpu']} vCPU / {box['ram_gb']} GB / {box['disk_gb']} GB (pyfsr's box is used)"
            )
        r = M.advanced(workload(ps, box))
    for k, v in (ps.page_settings or {}).items():
        mine = r.settings.get(k)
        if mine is None or str(mine.value) != str(v):
            notes.append(f"{k}: page {v}, pyfsr {mine.value if mine else 'absent'} (pyfsr's value is used)")
    return r, notes


# --- the box against the recommendation -----------------------------------------------------------


@dataclass
class BoxFacts:
    vcpu: int | None
    ram_gb: float | None
    disk_gb: float | None  # all mounted local filesystems
    disk_free_gb: float | None
    elasticsearch: bool | None
    version: str | None
    licence_users: int | None


_FACTS_SCRIPT = (
    "echo vcpu=$(nproc); "
    "echo memkb=$(awk '/^MemTotal/{print $2}' /proc/meminfo); "
    "df -BG --total --output=size,avail -x tmpfs -x devtmpfs -x overlay 2>/dev/null | tail -1 | "
    'awk \'{gsub("G",""); print "disk="$1" free="$2}\'; '
    "echo es=$(systemctl is-active elasticsearch 2>/dev/null); "
    "echo version=$(rpm -q --qf '%{VERSION}-%{RELEASE}' cyops-common 2>/dev/null)"
)


def parse_facts(out: str, licence: str) -> BoxFacts:
    kv: dict[str, str] = {}
    for tok in out.split():
        k, _, v = tok.partition("=")
        if v:
            kv[k] = v

    def num(k: str) -> float | None:
        try:
            return float(kv[k])
        except (KeyError, ValueError):
            return None

    m = re.search(r"Total Users\s*:\s*(\d+)", licence)
    memkb = num("memkb")
    vcpu = num("vcpu")
    version = kv.get("version")
    return BoxFacts(
        vcpu=int(vcpu) if vcpu is not None else None,
        ram_gb=round(memkb / 1024 / 1024, 1) if memkb is not None else None,
        disk_gb=num("disk"),
        disk_free_gb=num("free"),
        elasticsearch=(kv["es"] == "active") if "es" in kv else None,
        version=version if version and "not installed" not in version else None,
        licence_users=int(m.group(1)) if m else None,
    )


def read_facts(transport: Any) -> BoxFacts:
    out = transport.run(["bash", "-c", _FACTS_SCRIPT], sudo=False).stdout
    lic = transport.run(["csadm", "license", "--show-details"], sudo=True)
    return parse_facts(out, lic.stdout or "")


#: Guest RAM reads a little under the VM's size (kernel and firmware reservations).
_RAM_SLACK = 0.92


def check(facts: BoxFacts, r: M.Result) -> list[dict[str, str]]:
    """One row per item: what the box has, what the recommendation needs, OK or what to do."""
    a = r.inputs
    want_vcpu, want_ram, want_disk = a.vcpu, a.ram_gb, a.disk_floor_gb
    rows: list[dict[str, str]] = []

    def row(item: str, have: Any, want: Any, ok: bool | None, todo: str) -> None:
        rows.append(
            {
                "item": item,
                "box": "unknown" if have is None else str(have),
                "recommended": str(want),
                "status": "unknown" if ok is None else ("OK" if ok else "change"),
                "action": "" if ok else ("could not read it" if ok is None else todo),
            }
        )

    v = facts.vcpu
    row(
        "vCPU",
        v,
        want_vcpu,
        None if v is None else v >= want_vcpu,
        f"resize the VM to {want_vcpu} vCPU; tune cannot change this",
    )
    ram = facts.ram_gb
    row(
        "RAM (GB)",
        ram,
        want_ram,
        None if ram is None else ram >= want_ram * _RAM_SLACK,
        f"resize the VM to {want_ram} GB; tune cannot change this",
    )
    d = facts.disk_gb
    row(
        "Disk (GB)",
        d
        if d is None
        else f"{d:.0f} ({facts.disk_free_gb:.0f} free)"
        if facts.disk_free_gb is not None
        else f"{d:.0f}",
        want_disk,
        None if d is None else d >= want_disk,
        f"grow the disks to {want_disk} GB (see the guide's partition table)",
    )
    es = facts.elasticsearch
    row(
        "Elasticsearch",
        None if es is None else ("on" if es else "off"),
        "on" if a.elasticsearch else "off",
        None if es is None else es == a.elasticsearch,
        "the sizing assumes Elasticsearch "
        + ("on" if a.elasticsearch else "off")
        + "; change the page's Elasticsearch input or the box (tune profile)",
    )
    ver = facts.version
    row(
        "FortiSOAR version",
        ver,
        "8.0.x (measured on 8.0.1)",
        None if ver is None else ver.startswith("8.0"),
        "the figures were measured on 8.0.1; re-check the sizing on this version",
    )
    lic = facts.licence_users
    row(
        "Licence users",
        lic,
        f">= {a.users}",
        None if lic is None else lic >= a.users,
        f"the licence allows {lic} users, fewer than the {a.users} analysts sized for; raise the licence",
    )
    return rows


def render_check(rows: list[dict[str, str]]) -> str:
    lines = ["", "Box vs recommendation:"]
    for r in rows:
        tail = f"  {r['action']}" if r["action"] else ""
        lines.append(f"  {r['item']:<20}{r['box']:<22}{r['recommended']:<26}{r['status']:<8}{tail}".rstrip())
    return "\n".join(lines)
