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
    "all",
    "up",
    "new",
    "some",
    "any",
    "that",
    "this",
    "me",
    "please",
    "using",
    "via",
    "pyfsr",
    "fsr",
    "fortisoar",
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
    "look": ["find", "resolve", "lookup"],
    "lookup": ["find", "resolve", "lookup"],
    "schema": ["describe", "field", "schema"],
    "endpoint": ["request"],
    "rest": ["request"],
    "http": ["request"],
    "raw": ["request"],
    "action": ["operation", "action"],
    "actions": ["operation", "action"],
    "give": ["grant"],
    "allow": ["grant"],
    "permission": ["permission", "grant"],
    "permissions": ["permission", "grant"],
    "secret": ["plaintext", "secret"],
    "online": ["alive", "heartbeat"],
    "approval": ["manual", "input", "approval"],
    "approvals": ["manual", "input", "approval"],
    "failed": ["fail", "failure"],
    "fail": ["fail", "failure"],
    "stop": ["terminate", "stop"],
    "kill": ["terminate"],
    "find": ["search", "query", "find"],
    "run": ["run", "execute", "trigger"],
    # everyday words for the same things (from an independent eval of agent phrasings)
    "note": ["comment"],
    "notes": ["comment"],
    "build": ["version"],
    "release": ["version"],
    "newer": ["version"],
    "older": ["version"],
    "syslog": ["log", "forwarding"],
    "collector": ["forwarding"],
    "dataset": ["system", "query"],
    "datasets": ["system", "query"],
    "linked": ["related"],
    "related": ["related"],
    "preference": ["setting"],
    "preferences": ["setting"],
    "carry": ["grant"],
    "carries": ["grant"],
    "invoke": ["referencing"],
    "invokes": ["referencing"],
    "child": ["referencing", "child"],
    "regen": ["regenerate"],
    "uuid": ["get"],
    "row": ["record"],
    "rows": ["record"],
    "alive": ["healthcheck", "alive"],
    "reachable": ["healthcheck"],
    "bump": ["update"],
    "change": ["update"],
    "edit": ["update"],
    "layout": ["template", "view"],
    "push": ["upload"],
    "batch": ["many", "bulk"],
    "evidence": ["file", "attachment"],
    "file": ["file", "attachment"],
    "files": ["file", "upload"],
    "switched": ["active", "enable"],
    "enable": ["enable", "active"],
    "on": [],
    "manually": ["trigger", "manual"],
    "hand": ["trigger", "manual"],
    "kick": ["trigger", "start"],
    "exists": ["exist"],
    "exist": ["exist"],
    "yes": ["exist"],
    "operation": ["operation", "execute"],
    "map": ["map"],
    "box": ["system", "appliance"],
    "crit": ["critical"],
}
# Two-word phrases that mean one thing.
_PHRASES = {
    "kick off": "trigger",
    "by hand": "manual",
    "turn on": "enable",
    "switched on": "active",
    "yes or no": "exists",
    "name to uuid": "map",
    "single sign": "saml",
    "sso": "saml",
}


@dataclass(frozen=True)
class ApiMethod:
    group: str  # client attribute, e.g. "api_keys"
    name: str  # method name, e.g. "create"
    signature: str  # "(name: str, ...) -> ApiKey"
    summary: str  # first docstring line
    doc: str  # full docstring
    gdoc: str = ""  # the API group's class docstring (what the group is for)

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
    gdoc = (inspect.getdoc(cls) or "") if group else ""
    for name, fn in inspect.getmembers(cls, predicate=inspect.isfunction):
        if name.startswith("_"):
            continue
        try:
            sig = str(inspect.signature(fn)).replace("(self, ", "(").replace("(self)", "()")
        except (TypeError, ValueError):
            sig = "(...)"
        doc = inspect.getdoc(fn) or ""
        out.append(ApiMethod(group, name, sig, _first_line(doc), doc, gdoc))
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
    # fsr.records("<module>") returns a RecordSet: the generic CRUD/query path for any module.
    from pyfsr.records import RecordSet

    methods += [
        ApiMethod("records(module)", m.name, m.signature, m.summary, m.doc, "generic record crud for any module")
        for m in _members(RecordSet, "records(module)")
    ]
    return tuple(methods)


def _stem(w: str) -> str:
    """Crude plural/verb trim so 'records', 'alerts', 'installs' match 'record', 'alert', 'install'."""
    for suf in ("ies", "es", "s"):
        if len(w) > 4 and w.endswith(suf) and not w.endswith("ss"):
            return w[: -len(suf)] + ("y" if suf == "ies" else "")
    return w


@lru_cache(maxsize=1)
def _vocab() -> frozenset[str]:
    words: set[str] = set()
    for m in index():
        words |= set(re.findall(r"[a-z]{3,}", f"{m.group} {m.name} {m.summary}".replace("_", " ").lower()))
    return frozenset(words)


def _terms(query: str) -> list[list[str]]:
    """One alternatives-list per query word: synonyms, stem, and a spelling fix for typos."""
    import difflib

    q = query.lower()
    for ph, rep_ in _PHRASES.items():
        q = q.replace(ph, rep_)
    vocab = _vocab()
    out = []
    for w in re.findall(r"[a-z0-9]+", q):
        if w in _STOP:
            continue
        alts = set(_SYN.get(w, [w])) | {w}
        if not _SYN.get(w, True) and w in _SYN:  # a synonym entry of [] means "ignore this word"
            continue
        if w not in vocab and _stem(w) not in vocab and w not in _SYN and len(w) >= 4:
            alts |= set(difflib.get_close_matches(w, vocab, n=2, cutoff=0.75))
        out.append(sorted({_stem(x) for x in alts}))
    return out


@dataclass(frozen=True)
class Hit:
    method: ApiMethod
    score: float
    coverage: float  # share of the task's words that matched this method

    @property
    def weak(self) -> bool:
        """A best match this thin usually means pyfsr has no method for the task."""
        return self.score < 9


def search(query: str, limit: int = 15) -> list[Hit]:
    """Like :func:`find`, with scores; ``hits[0].weak`` means "probably no method: report the gap"."""
    terms = _terms(query)
    if not terms:
        return []
    scored = []
    for m in index():
        name = f"{m.group} {m.name}".replace("_", " ").replace("(", " ").replace(")", " ").lower()
        summary, doc, gdoc = m.summary.lower(), m.doc.lower(), m.gdoc.lower()
        score, matched = 0.0, 0
        for alts in terms:
            best = 0.0
            for t in alts:
                if re.search(rf"\b{re.escape(t)}", name):
                    best = max(best, 3 + (1 if re.search(rf"\b{re.escape(t)}\w*$", name) else 0))
                elif t in name:
                    best = max(best, 2)
                if t in summary:
                    best = max(best, 1.5) if best < 1.5 else best + 1
                elif t in doc:
                    best = max(best, 0.5)
                elif t in gdoc:
                    best = max(best, 0.4)
            score += best
            matched += best > 0
        # group noun + method verb both asked for ("list agents" -> fsr.agents.list): the direct hit
        g, n = _stem(m.group.split("(")[0].split("_")[-1]), m.name.split("_")[0]
        if any(g in alts for alts in terms) and any(n in alts for alts in terms):
            score += 3
        if any(m.name in alts for alts in terms):  # the whole method name is a word of the task
            score += 2
        if matched and matched * 2 >= len(terms):
            scored.append(Hit(m, score + matched, matched / len(terms)))
    scored.sort(key=lambda h: (-h.score, h.method.path))
    return scored[:limit]


def find(query: str, limit: int = 15) -> list[ApiMethod]:
    """Rank methods for a plain-words task ("create an api key", "hard delete a record")."""
    return [h.method for h in search(query, limit)]
