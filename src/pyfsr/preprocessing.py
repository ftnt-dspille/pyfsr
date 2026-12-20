"""Builders for preprocessing-rule payloads (Application Builder > Pre-Processing Rules).

Pure helpers, no appliance needed. :class:`RuleCondition` builds the ``criteria`` a rule
carries and :func:`update_action` / :func:`drop_action` build its ``action``; the
:class:`~pyfsr.api.rules.RulesAPI` create methods take them. Shapes are exactly what the
UI saves (live-verified on 8.0.1).

    >>> cond = RuleCondition(days=1).exists("computerName").exists("sourceIp")
    >>> [f["operator"] for f in cond.to_dict()["condition"]["filters"]]
    ['exists', 'exists']
    >>> drop_action()
    {'link': False, 'update': []}
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

__all__ = ["RuleCondition", "update_action", "drop_action", "to_end_date"]

#: Operators the UI offers for a *known values* (incoming) condition. The server stores any
#: string without validating it, so an unknown operator silently never matches.
KNOWN_OPERATORS = ("eq", "neq", "like", "in", "isnull", "gt", "gte", "lt", "lte")


class RuleCondition:
    """The ``criteria`` of a preprocessing rule: a lookback window plus a filter group.

    Two matching modes share this shape (the rule's ``compare`` picks which):

    * **known values** (``applicableOn: "incoming"``, Drop rules): compare the incoming
      record's fields with literals: :meth:`eq`, :meth:`like`, :meth:`is_in`, ...
    * **existing** (``applicableOn: "existing"``, Update and Drop rules): :meth:`exists`
      ("Already Exists") matches when an existing record, created within ``days``, has the
      *same value* as the incoming record for that field. A field that is null on either
      side never matches.

    Args:
        days: lookback window for existing-record matching, 1 to 7 (the UI's "Created
            Within Last N Day"); stored as a string.
        logic: ``"AND"`` or ``"OR"`` over the filters.
        limit: the UI's constant result limit (30).

    Example::

        cond = RuleCondition(days=1).exists("computerName").exists("sourceIp")
        client.rules.create_update_rule("dedupe", "alerts", cond, update={"severity": "Critical"})
    """

    def __init__(self, days: int | str = 1, *, logic: str = "AND", limit: int = 30) -> None:
        days_i = int(days)
        if not 1 <= days_i <= 7:
            raise ValueError(f"days must be 1..7 (the UI's window), got {days!r}")
        if logic.upper() not in ("AND", "OR"):
            raise ValueError(f"logic must be 'AND' or 'OR', got {logic!r}")
        self.days = str(days_i)
        self.logic = logic.upper()
        self.limit = limit
        self.filters: list[dict[str, Any]] = []

    def add(self, field: str, operator: str, value: Any) -> RuleCondition:
        """Add a primitive filter (``type: primitive`` with ``operator`` and ``_operator``)."""
        self.filters.append(
            {"type": "primitive", "field": field, "value": value, "operator": operator, "_operator": operator}
        )
        return self

    def eq(self, field: str, value: Any) -> RuleCondition:
        """Field equals ``value`` (UI: Equals)."""
        return self.add(field, "eq", value)

    def neq(self, field: str, value: Any) -> RuleCondition:
        """Field does not equal ``value``."""
        return self.add(field, "neq", value)

    def like(self, field: str, value: str) -> RuleCondition:
        """Field matches ``value`` (UI: Contains; add ``%`` wildcards yourself, none means exact)."""
        return self.add(field, "like", value)

    def is_in(self, field: str, values: list[Any]) -> RuleCondition:
        """Field is one of ``values`` (UI: Is In List)."""
        return self.add(field, "in", list(values))

    def is_null(self, field: str) -> RuleCondition:
        """Field is null (UI: Is Null)."""
        return self.add(field, "isnull", True)

    def exists(self, field: str) -> RuleCondition:
        """UI "Already Exists": an existing record has the same ``field`` value as the incoming one.

        Stored as ``{"field": F, "value": None, "operator": "exists"}``; it carries no
        ``type`` or ``_operator`` key. Any other spelling ("Already Exists",
        "already_exists") is accepted by the server but never matches and logs a
        ``Pre-Processing(Fail)`` audit row.
        """
        self.filters.append({"field": field, "value": None, "operator": "exists"})
        return self

    def to_dict(self) -> dict[str, Any]:
        """The ``criteria`` value to store on the rule."""
        if not self.filters:
            raise ValueError("a rule condition needs at least one filter")
        return {
            "days": self.days,
            "condition": {"sort": [], "limit": self.limit, "logic": self.logic, "filters": list(self.filters)},
        }


def drop_action() -> dict[str, Any]:
    """The ``action`` a Drop rule saves: ``{"link": False, "update": []}`` (the empty list is the UI's)."""
    return {"link": False, "update": []}


def update_action(
    update: dict[str, Any] | None = None,
    *,
    link: bool = True,
    priority_weight: int | None = None,
) -> dict[str, Any]:
    """The ``action`` an Update rule saves.

    ``update`` is a **dict** of field to value. The list form ``[{"field", "value"}]`` links the
    record but updates nothing, so it is never produced here. Picklist values must be IRIs;
    :meth:`~pyfsr.api.rules.RulesAPI.create_update_rule` resolves friendly names for you
    before calling this. When ``update`` sets ``severity`` and no ``priorityWeight`` is
    given, the UI's ``priorityWeight: 1`` is added.

    Args:
        update: field -> value to write on the incoming record.
        link: link the incoming record to the matching existing record(s).
        priority_weight: explicit ``priorityWeight`` override.

    Example::

        update_action({"severity": "/api/3/picklists/...", "description": "grouped"})
    """
    body: dict[str, Any] = dict(update or {})
    if priority_weight is not None:
        body["priorityWeight"] = priority_weight
    elif "severity" in body and "priorityWeight" not in body:
        body["priorityWeight"] = 1
    return {"link": bool(link), "update": body}


def to_end_date(value: Any) -> int | None:
    """A rule ``endDate`` as epoch **seconds** (the stored form), or ``None`` for no end.

    Accepts epoch seconds, epoch milliseconds (values above 10**11), a ``datetime``
    (naive is UTC) or an ISO-8601 string.

    Example::

        to_end_date("2027-01-31")   # 1801...
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("endDate cannot be a bool")
    if isinstance(value, (int, float)):
        v = int(value)
        return v // 1000 if v > 10**11 else v
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    if isinstance(value, str):
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return to_end_date(dt)
    raise ValueError(f"{value!r} is not a date: pass epoch seconds, a datetime or ISO-8601")
