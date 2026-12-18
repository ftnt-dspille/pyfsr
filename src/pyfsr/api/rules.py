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

import copy
import re
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from ..models import AuditActivity, DeliveryRule, EmailRule, PreprocessingRule, RuleChannel
from ..pagination import extract_members
from ..preprocessing import RuleCondition, drop_action, to_end_date, update_action
from .base import BaseAPI

if TYPE_CHECKING:
    from ..client import FortiSOAR

#: Front-door roots the rule engine may be proxied at, in probe order.
_RULE_ROOTS = ("/rule/api/", "/api/rule/api/")

#: Rule-engine collections take no paging params; ask for everything at once.
_ALL = 2147483647

#: Delivery-rule action ``type`` per notification channel: the UI's "Email Notification" column
#: is an action of type ``email``, its "In-App Notifications" column one of type ``system``.
_ACTION_TYPE = {"email": "email", "in_app": "system"}
_CHANNEL_NAME = {"email": "Email", "in_app": "In-App Notifications"}
#: Entities whose emails carry approvals / manual input; ``quiet_notifications`` leaves them on.
APPROVAL_ENTITY_TYPES = ("approvals", "manualinput")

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

    # -------------------------------------------------- delivery rules: write

    def _rule_engine_call(self, method: str, subpath: str, body: Any = None) -> Any:
        """POST/PUT/DELETE below the rule-engine root that :meth:`rule_engine_get` found."""
        if not self._root:
            self.rule_engine_get("rules/")
        return (
            getattr(self.client, method)(f"{self._root}{subpath}", data=body)
            if body is not None
            else getattr(self.client, method)(f"{self._root}{subpath}")
        )

    def _delivery_raw(self) -> list[dict[str, Any]]:
        return [m for m in extract_members(self.rule_engine_get("rules/")) if isinstance(m, dict)]

    def _raw_rule(self, rule: str | DeliveryRule | dict[str, Any]) -> dict[str, Any]:
        """The rule's full stored JSON (a deep copy) from a name, uuid, model or dict."""
        key = rule.get("uuid") or rule.get("name") if isinstance(rule, dict) else getattr(rule, "uuid", None) or rule
        for raw in self._delivery_raw():
            if key in (raw.get("uuid"), raw.get("name")):
                return copy.deepcopy(raw)
        raise ValueError(f"delivery rule {key!r} not found")

    def create_delivery_rule(
        self,
        name: str,
        entity_type: str,
        event_type: str,
        actions: list[dict[str, Any]],
        *,
        trigger_condition: dict[str, Any] | None = None,
        priority: int = 10,
        is_active: bool = True,
        **extra: Any,
    ) -> DeliveryRule:
        """Create a delivery rule (``POST <rule-engine>/rules/``).

        ``actions`` are the stored action dicts (``type`` ``email`` or ``system`` plus
        ``enabled`` and ``channel_uuid``); build one per channel with :meth:`delivery_action`.

        Example::

            client.rules.create_delivery_rule("Notify high alerts", "alerts", "create",
                [client.rules.delivery_action("in_app")])
        """
        body = {
            "name": name,
            "entity_type": entity_type,
            "event_type": event_type,
            "event_source": "crudhub",
            "trigger_condition": trigger_condition,
            "actions": actions,
            "priority": priority,
            "is_active": is_active,
            "visible": True,
            "category": "generic",
            **extra,
        }
        created = self._rule_engine_call("post", "rules/", body)
        return DeliveryRule.model_validate(created if isinstance(created, dict) else body)

    def update_delivery_rule(self, rule: str | DeliveryRule, **fields: Any) -> DeliveryRule:
        """Change fields of a delivery rule (``PUT <rule-engine>/rules/<uuid>/``) and read it back.

        The rule's other fields are sent unchanged (read, change, write), so nothing else moves.

        Example::

            client.rules.update_delivery_rule("Alert - Notify Updates", priority=20)
        """
        raw = self._raw_rule(rule)
        raw.update(fields)
        self._rule_engine_call("put", f"rules/{raw['uuid']}/", raw)
        return self.get_delivery_rule(raw["name"])

    def delete_delivery_rule(self, rule: str | DeliveryRule) -> None:
        """Delete a delivery rule by name, uuid or model (``DELETE <rule-engine>/rules/<uuid>/``).

        Example::

            client.rules.delete_delivery_rule("Notify high alerts")
        """
        self._rule_engine_call("delete", f"rules/{self._raw_rule(rule)['uuid']}/")

    def delivery_action(self, channel: str, *, enabled: bool = True, **fields: Any) -> dict[str, Any]:
        """Build an action dict for ``channel`` (``"email"`` or ``"in_app"``), its id read from the channel list.

        Example::

            email = client.rules.delivery_action("email", enabled=False)
        """
        _check_channel(channel)
        uuid = self.get_channel(_CHANNEL_NAME[channel]).uuid
        return {"type": _ACTION_TYPE[channel], "enabled": enabled, "channel_uuid": uuid, **fields}

    def set_delivery_rule_channel(self, rule: str | DeliveryRule, channel: str, enabled: bool) -> DeliveryRule:
        """Switch one channel of a delivery rule on or off, as the Delivery Rules page checkboxes do.

        ``channel`` is ``"email"`` or ``"in_app"``. Turning in-app on for a rule that has no in-app
        action yet adds one that notifies the assignee the email goes to. Nothing else in the rule changes.

        Example::

            client.rules.set_delivery_rule_channel("Alert - Notify Updates", "email", False)
        """
        _check_channel(channel)
        raw = self._raw_rule(rule)
        actions = raw.get("actions") or []
        hit = [a for a in actions if a.get("type") == _ACTION_TYPE[channel]]
        if not hit and not enabled:
            return DeliveryRule.model_validate(raw)
        if hit:
            if all(bool(a.get("enabled")) == enabled for a in hit):
                return DeliveryRule.model_validate(raw)
            for a in hit:
                a["enabled"] = enabled
        else:
            actions.append(self._new_action(raw, channel))
        raw["actions"] = actions
        self._rule_engine_call("put", f"rules/{raw['uuid']}/", raw)
        return self.get_delivery_rule(raw["name"])

    def _new_action(self, raw: dict[str, Any], channel: str) -> dict[str, Any]:
        if channel == "email":
            raise ValueError("a missing email action needs recipients and a body: use update_delivery_rule")
        email = next((a for a in raw.get("actions") or [] if a.get("type") == "email"), {})
        to = str((email.get("params") or {}).get("to_recipients") or "")
        m = re.search(r"vars\.input\.record\.(\w+)", to)
        field = m.group(1) if m else None
        name = (raw.get("entity_type") or "record").rstrip("s")
        return self.delivery_action(
            "in_app",
            content=f"<p>A {name}, {{{{vars.input.record.name}}}}, has been assigned to you.</p>",
            owner_detail={"isAssigned": True, "assignedToTeam": [], "assignedToField": field, "assignedToPerson": []},
            params={},
        )

    def email_rules(self) -> list[EmailRule]:
        """Which delivery rules email, and on which event: as :class:`~pyfsr.models.EmailRule` rows
        (``email`` / ``in_app`` are the enabled flags, ``recipients`` the email's ``to_recipients``).

        Example::

            for r in client.rules.email_rules():
                print(r.name, r.entity_type, r.event_type, r.email, r.in_app)
        """
        out: list[EmailRule] = []
        for raw in self._delivery_raw():
            acts = raw.get("actions") or []
            if not any(a.get("type") == "email" for a in acts):
                continue
            out.append(
                EmailRule(
                    name=raw.get("name"),
                    entity_type=raw.get("entity_type"),
                    event_type=raw.get("event_type"),
                    email=any(a.get("type") == "email" and bool(a.get("enabled")) for a in acts),
                    in_app=any(a.get("type") == "system" and bool(a.get("enabled")) for a in acts),
                    active=raw.get("is_active"),
                    recipients=next(
                        ((a.get("params") or {}).get("to_recipients") for a in acts if a.get("type") == "email"), None
                    ),
                )
            )
        return out

    def _targets(
        self, rules: Iterable[str] | None, module: str | None, exclude_approvals: bool
    ) -> list[dict[str, Any]]:
        names = set(rules) if rules is not None else None
        picked = []
        for raw in self._delivery_raw():
            if names is not None and raw.get("name") not in names and raw.get("uuid") not in names:
                continue
            if names is None and exclude_approvals and raw.get("entity_type") in APPROVAL_ENTITY_TYPES:
                continue
            if module and raw.get("entity_type") != module:
                continue
            if any(a.get("type") == "email" and a.get("enabled") for a in raw.get("actions") or []):
                picked.append(raw)
        if names is not None:
            missing = names - {r.get("name") for r in picked} - {r.get("uuid") for r in picked}
            known = {r.get("name") for r in self._delivery_raw()} | {r.get("uuid") for r in self._delivery_raw()}
            unknown = missing - known
            if unknown:
                raise ValueError(f"delivery rule(s) not found: {sorted(unknown)}")
        return picked

    def mute_email(
        self,
        rules: Iterable[str] | None = None,
        *,
        module: str | None = None,
        in_app: bool = False,
        exclude_approvals: bool = True,
    ) -> dict[str, list[dict[str, Any]]]:
        """Turn the email channel off on delivery rules and return a snapshot for :meth:`restore_delivery_rules`.

        ``rules`` are names/uuids (default: every rule that emails, except approval and manual-input
        rules); ``module`` limits by entity type (``"alerts"``); ``in_app=True`` also switches the
        in-app bell on (this is :meth:`use_in_app_only`). Nothing is sent. Records the old ``actions``.

        Example::

            snap = client.rules.mute_email(module="alerts")
            client.rules.restore_delivery_rules(snap)
        """
        snapshot: dict[str, list[dict[str, Any]]] = {}
        for raw in self._targets(rules, module, exclude_approvals):
            snapshot[raw["uuid"]] = copy.deepcopy(raw.get("actions") or [])
            self.set_delivery_rule_channel(raw["uuid"], "email", False)
            if in_app:
                self.set_delivery_rule_channel(raw["uuid"], "in_app", True)
        return snapshot

    def use_in_app_only(
        self, rules: Iterable[str] | None = None, *, module: str | None = None, exclude_approvals: bool = True
    ) -> dict[str, list[dict[str, Any]]]:
        """Email off and in-app bell on for the chosen rules (see :meth:`mute_email`); returns the snapshot.

        Example::

            snap = client.rules.use_in_app_only(["Alert - Notify Updates", "Case - Notify Updates"])
        """
        return self.mute_email(rules, module=module, in_app=True, exclude_approvals=exclude_approvals)

    email_to_in_app = use_in_app_only

    def restore_delivery_rules(self, snapshot: dict[str, list[dict[str, Any]]]) -> None:
        """Put back the ``actions`` a :meth:`mute_email` snapshot recorded.

        Example::

            snap = client.rules.mute_email(module="alerts")
            client.rules.restore_delivery_rules(snap)
        """
        for uuid, actions in snapshot.items():
            raw = self._raw_rule(uuid)
            if raw.get("actions") != actions:
                raw["actions"] = actions
                self._rule_engine_call("put", f"rules/{uuid}/", raw)

    @contextmanager
    def quiet_notifications(
        self,
        rules: Iterable[str] | None = None,
        *,
        module: str | None = None,
        in_app: bool = True,
        exclude_approvals: bool = True,
    ) -> Iterator[dict[str, list[dict[str, Any]]]]:
        """Run a block with delivery-rule emails off (in-app on), then restore them, even on error.

        Wrap demo and test runs that assign many records so none of them sends mail. Approval and
        manual-input rules stay on by default.

        Example::

            with client.rules.quiet_notifications():
                reassign_everything()
        """
        snapshot = self.mute_email(rules, module=module, in_app=in_app, exclude_approvals=exclude_approvals)
        try:
            yield snapshot
        finally:
            self.restore_delivery_rules(snapshot)

    def assert_no_email_on_assignment(self, *modules: str) -> None:
        """Raise unless no active delivery rule emails on assignment of ``modules`` (default alerts, incidents, tasks).

        Call before any run that assigns records. Reads settings only.

        Example::

            client.rules.assert_no_email_on_assignment("alerts", "incidents")
        """
        mods = set(modules) or {"alerts", "incidents", "tasks"}
        fields = ("assignedTo", "incidentLead", "assignedToPerson", "owners")
        bad = [
            r.name
            for r in self.email_rules()
            if r.email and r.active and r.entity_type in mods and any(f in str(r.recipients) for f in fields)
        ]
        if bad:
            raise RuntimeError(
                f"assignment emails are on: {sorted(set(bad))}; run client.rules.mute_email() or quiet_notifications()"
            )

    @staticmethod
    def _by_name(records: list[Any], name: str, kind: str) -> Any:
        """Exact-match ``name`` over already-fetched records (typed or dict)."""
        for record in records:
            found = record.get("name") if isinstance(record, dict) else getattr(record, "name", None)
            if found == name:
                return record
        raise ValueError(f"{kind} {name!r} not found")


def _check_channel(channel: str) -> None:
    if channel not in _ACTION_TYPE:
        raise ValueError(f"channel must be 'email' or 'in_app', got {channel!r}")
