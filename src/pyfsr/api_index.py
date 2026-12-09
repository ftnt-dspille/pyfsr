"""Search pyfsr's own API: which ``fsr.<group>.<method>`` does a task.

Offline (no appliance): reads the API groups the ``FortiSOAR`` client attaches and their
public methods, with signature and the first docstring line. Use it before writing any
HTTP call by hand -- if a search finds nothing, that is a gap to report, not a reason to
build the request yourself.

    >>> from pyfsr.api_index import find
    >>> [h.path for h in find("api key create")][:1]
    ['fsr.api_keys.create']
"""

from __future__ import annotations

import inspect
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

__all__ = ["ApiMethod", "index", "find"]

# Words that say nothing about the task; dropping them keeps "how do I list the alerts" useful.
_STOP = {
    "a",
    "an",
    "the",
    "to",
    "of",
    "for",
    "on",
    "in",
    "and",
    "or",
    "how",
    "do",
    "i",
    "can",
    "with",
    "by",
    "is",
    "it",
    "my",
    "from",
    "get_all",
}
# A few FortiSOAR words agents use for the same thing.
_SYN = {
    "apikey": ["api", "key"],
    "token": ["key", "token"],
    "playbook": ["playbook", "workflow"],
    "workflow": ["workflow", "playbook"],
    "user": ["user", "people", "person"],
    "remove": ["delete"],
    "add": ["create"],
    "make": ["create"],
    "fetch": ["get", "list"],
    "show": ["get", "list"],
    "find": ["search", "query", "find"],
    "run": ["run", "execute", "trigger"],
}


@dataclass(frozen=True)
class ApiMethod:
    group: str  # client attribute, e.g. "api_keys"
    name: str  # method name, e.g. "create"
    signature: str  # "(name: str, ...) -> ApiKey"
    summary: str  # first docstring line
    doc: str  # full docstring

    @property
    def path(self) -> str:
        return f"fsr.{self.group}.{self.name}" if self.group else f"fsr.{self.name}"


def _first_line(doc: str) -> str:
    for line in (doc or "").strip().splitlines():
        if line.strip():
            return line.strip()
    return ""


def _members(cls: type, group: str) -> list[ApiMethod]:
    out = []
    for name, fn in inspect.getmembers(cls, predicate=inspect.isfunction):
        if name.startswith("_"):
            continue
        try:
            sig = str(inspect.signature(fn)).replace("(self, ", "(").replace("(self)", "()")
        except (TypeError, ValueError):
            sig = "(...)"
        doc = inspect.getdoc(fn) or ""
        out.append(ApiMethod(group, name, sig, _first_line(doc), doc))
    return out


@lru_cache(maxsize=1)
def index() -> tuple[ApiMethod, ...]:
    """Every public method on every API group of the client (plus the client's own)."""
    from pyfsr import client as client_mod

    src = Path(client_mod.__file__).read_text()
    methods: list[ApiMethod] = []
    seen: set[str] = set()
    for group, cls_name in re.findall(r"self\.(\w+)\s*:\s*(\w+)\s*=\s*\w+\(", src):
        cls = getattr(client_mod, cls_name, None)
        if group in seen or not inspect.isclass(cls) or group.startswith("_"):
            continue
        seen.add(group)
        methods += _members(cls, group)
    methods += _members(client_mod.FortiSOAR, "")
    return tuple(methods)


def _terms(query: str) -> list[str]:
    words = [w for w in re.findall(r"[a-z0-9]+", query.lower()) if w not in _STOP]
    out: list[str] = []
    for w in words:
        out += _SYN.get(w, [w])
    return out


def find(query: str, limit: int = 15) -> list[ApiMethod]:
    """Rank methods for a plain-words task ("create an api key", "hard delete a record")."""
    terms = _terms(query)
    if not terms:
        return []
    scored = []
    for m in index():
        name = f"{m.group} {m.name}".replace("_", " ").lower()
        summary, doc = m.summary.lower(), m.doc.lower()
        score = 0.0
        for t in terms:
            if re.search(rf"\b{re.escape(t)}", name):
                score += 3
            elif t in name:
                score += 2
            if t in summary:
                score += 1.5
            elif t in doc:
                score += 0.5
        if score and all(t in f"{name} {doc}" for t in terms[:1]):
            scored.append((score, m))
    scored.sort(key=lambda sm: (-sm[0], sm[1].path))
    return [m for _, m in scored[:limit]]
