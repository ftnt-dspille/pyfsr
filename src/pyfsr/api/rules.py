"""The rules module — ``client.rules``.

FortiSOAR splits "rules" across **two applications**, and this API hides the seam:

- **Delivery rules** (``list_delivery_rules``) and **channels** (``list_channels``)
  live in the standalone *rule engine*, reached through a front-door proxy.
- **Preprocessing rules** (``list_preprocessing_rules``) are ordinary crudhub
  records at ``/api/3/preprocessing_rules``.

Two rule-engine quirks are absorbed here so callers never meet them:

1. **Dual proxy root.** The rule engine answers at ``/rule/api/`` on some builds and
   ``/api/rule/api/`` on others; the wrong one falls through to the SPA and returns
   HTML that fails JSON parsing. :meth:`RulesAPI.rule_engine_get` tries both and
   caches whichever answers.
2. **No server-side name filter.** The rule-engine collections ignore a ``name``
   param, so name lookups fetch the (small) list once and match client-side. The
   crudhub preprocessing collection *does* filter server-side, so it does.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ..models import AuditActivity, DeliveryRule, PreprocessingRule, RuleChannel
from ..pagination import extract_members
from ..preprocessing import RuleCondition, drop_action, to_end_date, update_action
from .base import BaseAPI

if TYPE_CHECKING:
    from ..client import FortiSOAR

#: Front-door roots the rule engine may be proxied at, in probe order.
_RULE_ROOTS = ("/rule/api/", "/api/rule/api/")

#: Rule-engine collections take no paging params; ask for everything at once.
_ALL = 2147483647

_PREPROCESSING = "/api/3/preprocessing_rules"
_ACTION_TYPE_PICKLIST = "Preprocessing Action Types"
#: Audit operations preprocessing writes (component ``crudhub``, user SYSTEM).
PREPROCESSING_AUDIT_OPERATIONS = ("Pre-Processing(Drop)", "Pre-Processing(Update)", "Pre-Processing(Fail)")


class RulesAPI(BaseAPI):
    """Read delivery rules, rule channels, and preprocessing rules.

    Example:
        .. code-block:: python

            # Delivery rules (rule engine)
            for rule in client.rules.list_delivery_rules():
                print(rule.name, rule.entity_type, rule.is_active)

            # The channel a rule action delivers through
            channel = client.rules.get_channel("In-App Notifications")

            # Preprocessing rules (crudhub)
            pre = client.rules.get_preprocessing_rule(
                "Enforcing File Attachments for File Indicators"
            )
    """

    def __init__(self, client: FortiSOAR) -> None:
        super().__init__(client)
        # Which of _RULE_ROOTS answered, remembered per client so repeated calls
        # don't re-pay the failed-probe round-trip.
        self._root: str | None = None

    def rule_engine_get(self, subpath: str) -> Any:
        """GET a rule-engine collection, tolerating either front-door root.

        Tries ``/rule/api/`` then ``/api/rule/api/`` and caches whichever answers
        with JSON. The unmatched root falls through to the SPA (an HTML body that
        fails to parse), which is why a failure here is retried rather than raised.

        Args:
            subpath: collection path below the root (e.g. ``"rules/"``).

        Raises:
            RuntimeError: if neither root yields JSON.

        Example::

            rules = client.rules.rule_engine_get("rules/")  # tries both front-door roots
        """
        roots = (self._root,) if self._root else _RULE_ROOTS
        last_exc: Exception | None = None
        for root in roots:
            try:
                result = self.client.get(f"{root}{subpath}", params={"limit": _ALL})
            except Exception as exc:  # SPA fallthrough / 404 on the wrong route
                last_exc = exc
                continue
            self._root = root
            return result
        # A cached root that later fails (e.g. re-probe after an upgrade) should
        # fall back to a full probe rather than stay stuck.
        if self._root:
            self._root = None
            return self.rule_engine_get(subpath)
        raise RuntimeError(f"rule-engine app not reachable at {' or '.join(_RULE_ROOTS)} ({last_exc})")

    def list_delivery_rules(self) -> list[DeliveryRule]:
        """List every delivery rule (``GET <rule-engine>/rules/``).

        Args:

        Example::

            for rule in client.rules.list_delivery_rules():
                print(rule.name)
        """
        members = [m for m in extract_members(self.rule_engine_get("rules/")) if isinstance(m, dict)]
        return [DeliveryRule.model_validate(m) for m in members]

    def get_delivery_rule(self, name: str) -> DeliveryRule:
        """Resolve a delivery rule by exact ``name`` (matched client-side).

        Raises:
            ValueError: if no delivery rule carries that name.

        Example::

            rule = client.rules.get_delivery_rule("Notify SOC on Critical")
            print(rule.name)
        """
        return self._by_name(self.list_delivery_rules(), name, "delivery rule")

    def list_channels(self) -> list[RuleChannel]:
        """List every rule channel (``GET <rule-engine>/channel/``).

        Note the collection is singular (``channel/``), unlike ``rules/``.
        Besides the notification transports, this registry drives **manual-input
        delivery**: the ``Microsoft Teams`` / ``Slack`` / ``Email`` channels here
        are what a Manual Input step's ``inline_channel_list`` resolves to --
        ``config`` carries the connector + operation the prompt is dispatched
        through (live-verified 8.0.1).

        Example::

            for channel in client.rules.list_channels():
                print(channel.name)  # e.g. Email, Slack, Microsoft Teams
        """
        members = [m for m in extract_members(self.rule_engine_get("channel/")) if isinstance(m, dict)]
        return [RuleChannel.model_validate(m) for m in members]

    def get_channel(self, name: str) -> RuleChannel:
        """Resolve a rule channel by exact ``name`` (matched client-side).

        Raises:
            ValueError: if no channel carries that name.

        Example::

            slack = client.rules.get_channel("Slack")
            print(slack.config)
        """
        return self._by_name(self.list_channels(), name, "rule channel")

    def list_preprocessing_rules(self, params: dict[str, Any] | None = None) -> list[PreprocessingRule]:
        """List preprocessing rules (``GET /api/3/preprocessing_rules``).

        Doctest:

            >>> from pyfsr._testing import demo_client
            >>> client = demo_client()
            >>> rules = client.rules.list_preprocessing_rules()
            >>> len(rules)
            1
            >>> rules[0].name
            'Enforcing File Attachments for File Indicators'
        """
        members = [m for m in extract_members(self.client.get(_PREPROCESSING, params=params)) if isinstance(m, dict)]
        return [PreprocessingRule.model_validate(m) for m in members]

    def get_preprocessing_rule(self, name: str) -> PreprocessingRule:
        """Resolve a preprocessing rule by exact ``name``.

        Unlike the rule-engine collections this one filters server-side.

        Raises:
            ValueError: if no preprocessing rule carries that name.

        Example::

            rule = client.rules.get_preprocessing_rule("Drop test alerts")
            print(rule.name)
        """
        for record in extract_members(self.client.get(_PREPROCESSING, params={"name": name})):
            if isinstance(record, dict):
                return PreprocessingRule.model_validate(record)
        raise ValueError(f"preprocessing rule {name!r} not found")

    # ------------------------------------------------------- preprocessing: write

    def resolve_action_type(self, name: str) -> str:
        """The IRI of a preprocessing action type by name (``"Drop"`` or ``"Update"``).

        Reads the ``Preprocessing Action Types`` picklist of this box, so no uuid is
        hard-coded.

        Raises:
            ValueError: if the box has no such action type.

        Example::

            drop_iri = client.rules.resolve_action_type("Drop")
        """
        iri = self.client.picklists.resolve(name, picklist=_ACTION_TYPE_PICKLIST)
        if not iri:
            raise ValueError(f"preprocessing action type {name!r} not found (expected Drop or Update)")
        return iri

    def create_preprocessing_rule(
        self,
        name: str,
        module: str,
        action_type: str,
        condition: RuleCondition | dict[str, Any],
        *,
        compare: str = "existing",
        action: dict[str, Any] | None = None,
        priority: int = 3,
        skip_playbook: bool | None = None,
        end_date: Any = None,
        active: bool = True,
        description: str | None = None,
    ) -> PreprocessingRule:
        """Create a preprocessing rule (``POST /api/3/preprocessing_rules``), as the UI saves it.

        Prefer :meth:`create_drop_rule` / :meth:`create_update_rule`.

        Args:
            name: unique rule name (a duplicate is refused by the box).
            module: the module the rule watches (``"alerts"``).
            action_type: ``"Drop"``, ``"Update"`` or an action-type IRI.
            condition: a :class:`~pyfsr.preprocessing.RuleCondition` or a ready ``criteria`` dict.
            compare: ``"existing"`` ("Compare incoming record with an existing system record")
                or ``"incoming"`` ("Take decision based on known values in the incoming record").
            action: the ``action`` dict (see :func:`~pyfsr.preprocessing.update_action`).
            priority: 1 to 5; 1 wins and only the winning rule runs. Equal priorities: the
                rule created first wins.
            skip_playbook: skip the record's on-create playbooks when the rule matches.
            end_date: stop matching after this date (epoch seconds, ``datetime`` or ISO-8601).
            active: rule enabled.

        Example::

            cond = RuleCondition().exists("computerName").exists("sourceIp")
            rule = client.rules.create_preprocessing_rule(
                "group-by-host", "alerts", "Update", cond, action=update_action({"description": "x"})
            )
        """
        if compare not in ("existing", "incoming"):
            raise ValueError(f"compare must be 'existing' or 'incoming', got {compare!r}")
        if not 1 <= int(priority) <= 5:
            raise ValueError(f"priority must be 1..5, got {priority!r}")
        criteria = condition.to_dict() if isinstance(condition, RuleCondition) else dict(condition)
        iri = action_type if action_type.startswith("/api/") else self.resolve_action_type(action_type)
        body: dict[str, Any] = {
            "name": name,
            "entityType": module,
            "applicableOn": compare,
            "priority": int(priority),
            "isActive": active,
            "actionType": iri,
            "action": action if action is not None else drop_action(),
            "criteria": criteria,
            "skipPlaybookExecution": skip_playbook,
            "endDate": to_end_date(end_date),
        }
        if description is not None:
            body["description"] = description
        return PreprocessingRule.model_validate(self.client.post(_PREPROCESSING, data=body))

    def create_drop_rule(
        self,
        name: str,
        module: str,
        condition: RuleCondition | dict[str, Any],
        *,
        compare: str = "incoming",
        priority: int = 3,
        end_date: Any = None,
        active: bool = True,
        description: str | None = None,
    ) -> PreprocessingRule:
        """Create a **Drop** rule: matching records are refused at create (``FSR_CH_0000018``).

        ``compare="incoming"`` drops on known values (eq / like / in / isnull);
        ``compare="existing"`` drops an incoming record that repeats an existing one
        (:meth:`~pyfsr.preprocessing.RuleCondition.exists`). The playbook ``Create Record`` step
        and the REST create are subject to it; ``client.feeds.insert`` (ingest-feeds) is not.
        Each drop is audited as ``Pre-Processing(Drop)`` (see :meth:`preprocessing_hits`).

        Example::

            client.rules.create_drop_rule(
                "drop-test-hosts", "alerts", RuleCondition().eq("computerName", "lab-host")
            )
        """
        return self.create_preprocessing_rule(
            name,
            module,
            "Drop",
            condition,
            compare=compare,
            action=drop_action(),
            priority=priority,
            skip_playbook=None,
            end_date=end_date,
            active=active,
            description=description,
        )

    def create_update_rule(
        self,
        name: str,
        module: str,
        condition: RuleCondition | dict[str, Any],
        *,
        update: dict[str, Any] | None = None,
        link: bool = True,
        skip_playbook: bool = True,
        priority: int = 3,
        end_date: Any = None,
        active: bool = True,
        description: str | None = None,
    ) -> PreprocessingRule:
        """Create an **Update** rule (always compares with existing records).

        When an existing record matches, the incoming record is linked to it (``link``) and
        gets the ``update`` fields. Friendly picklist values (``{"severity": "Critical"}``)
        become IRIs, and ``priorityWeight`` is added when severity is set, as the UI does.
        An alert matching several existing ones is linked to all of them.

        Avoid updating a field the condition matches on (a 500 was seen once with a
        ``sourceIp`` update).

        Example::

            cond = RuleCondition(days=2).exists("computerName").exists("processName")
            client.rules.create_update_rule(
                "group-same-process", "alerts", cond, update={"severity": "Critical", "description": "grouped"}
            )
        """
        resolved = self.client.picklists.resolve_record_fields(module, dict(update or {}))
        return self.create_preprocessing_rule(
            name,
            module,
            "Update",
            condition,
            compare="existing",
            action=update_action(resolved, link=link),
            priority=priority,
            skip_playbook=skip_playbook,
            end_date=end_date,
            active=active,
            description=description,
        )

    def update_preprocessing_rule(self, rule: str | PreprocessingRule, **fields: Any) -> PreprocessingRule:
        """Change fields of a rule (``PUT``): ``priority``, ``isActive``, ``endDate``, ``criteria``, ...

        ``rule`` is a uuid, IRI, record or exact name. ``endDate`` is normalised to epoch
        seconds; a :class:`~pyfsr.preprocessing.RuleCondition` passed as ``criteria`` is
        converted.

        Example::

            client.rules.update_preprocessing_rule("drop-test-hosts", priority=1, endDate="2027-06-01")
        """
        uuid = self._rule_uuid(rule)
        if "endDate" in fields:
            fields["endDate"] = to_end_date(fields["endDate"])
        if isinstance(fields.get("criteria"), RuleCondition):
            fields["criteria"] = fields["criteria"].to_dict()
        return PreprocessingRule.model_validate(self.client.put(f"{_PREPROCESSING}/{uuid}", data=fields))

    def set_preprocessing_rule_active(self, rule: str | PreprocessingRule, active: bool) -> PreprocessingRule:
        """Enable or disable a rule.

        Example::

            client.rules.set_preprocessing_rule_active("drop-test-hosts", False)
        """
        return self.update_preprocessing_rule(rule, isActive=active)

    def delete_preprocessing_rule(self, rule: str | PreprocessingRule) -> None:
        """Delete a rule by uuid, IRI, record or exact name.

        Example::

            client.rules.delete_preprocessing_rule("drop-test-hosts")
        """
        self.client.delete(f"{_PREPROCESSING}/{self._rule_uuid(rule)}")

    def _rule_uuid(self, rule: str | PreprocessingRule) -> str:
        if isinstance(rule, PreprocessingRule):
            if rule.uuid:
                return rule.uuid
            rule = rule.name or ""
        if not isinstance(rule, str) or not rule:
            raise ValueError("a preprocessing rule uuid, IRI, record or name is required")
        if rule.startswith("/api/"):
            return rule.rstrip("/").rsplit("/", 1)[-1]
        if len(rule) == 36 and rule.count("-") == 4:
            return rule
        return self.get_preprocessing_rule(rule).uuid  # type: ignore[return-value]

    def preprocessing_hits(
        self,
        *,
        outcome: str | None = None,
        start_date: Any = None,
        end_date: Any = None,
        rule: str | None = None,
        max_pages: int = 50,
    ) -> list[AuditActivity]:
        """Audit rows preprocessing wrote: records dropped, updated, or a rule that failed.

        The rows carry no record uuid or display name (search text finds nothing), so they
        are found by operation: ``Pre-Processing(Drop)``, ``Pre-Processing(Update)`` and
        ``Pre-Processing(Fail)``. ``row.data["rule"]`` is the full rule (``name``, ``uuid``,
        ``priority``) and ``row.data["data"]`` holds the submitted record fields. The rule
        record itself has no hit counter. Rule-engine rows of ``Fail`` mean a rule's criteria
        are broken (for example a misspelt operator).

        Args:
            outcome: ``"Drop"``, ``"Update"`` or ``"Fail"``; default all three.
            start_date, end_date: window (epoch s/ms, ``datetime`` or ISO-8601).
            rule: keep only rows of the rule with this exact name.

        Example::

            for hit in client.rules.preprocessing_hits(outcome="Drop", start_date="2026-12-17"):
                print(hit.data["rule"]["name"], hit.data["data"].get("computerName"))
        """
        if outcome is None:
            operations = PREPROCESSING_AUDIT_OPERATIONS
        else:
            wanted = f"Pre-Processing({outcome})"
            if wanted not in PREPROCESSING_AUDIT_OPERATIONS:
                raise ValueError(f"outcome must be Drop, Update or Fail, got {outcome!r}")
            operations = (wanted,)
        rows: list[AuditActivity] = []
        for op in operations:
            rows.extend(
                self.client.audit.all_activities(
                    operation=op, start_date=start_date, end_date=end_date, max_pages=max_pages
                )
            )
        if rule is not None:
            rows = [r for r in rows if ((r.data or {}).get("rule") or {}).get("name") == rule]
        rows.sort(key=lambda r: r.transaction_date or 0)
        return rows

    @staticmethod
    def _by_name(records: list[Any], name: str, kind: str) -> Any:
        """Exact-match ``name`` over already-fetched records (typed or dict)."""
        for record in records:
            found = record.get("name") if isinstance(record, dict) else getattr(record, "name", None)
            if found == name:
                return record
        raise ValueError(f"{kind} {name!r} not found")
