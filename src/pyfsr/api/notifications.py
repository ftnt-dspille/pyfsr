"""System (bell-icon) notifications -- ``/api/rule/api/system-notification/notifications/``.

The per-user notifications the platform raises for record events (task
assignments, approvals, SLA breaches, ...). Accessed as ``client.notifications``.

This is a ``rule`` API entity, not a ``/api/3`` module: the listing is fetched
with ``POST`` (the UI posts to the endpoint), returns a hydra envelope
(``hydra:member`` + ``hydra:totalItems`` + paging links), and each row is a
:class:`~pyfsr.models.Notification`. ``id_iri``/``record_type`` stay ``None`` --
use ``uuid`` as the identity.

Example:
    >>> unread = client.notifications.list(read=False)
    >>> unread[0].content
    '<p>A task, Notify asset owner ...</p>'
    >>> client.notifications.count(read=False)
    18206
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from ..models._rules import NotificationPreferences
from ..models._system import Notification, NotificationPurge
from ..pagination import paginate_offset
from .base import BaseAPI

_ENDPOINT = "/api/rule/api/system-notification/notifications/"
_PURGE = "/api/rule/api/system-notification/purge/"


def _entity_filter(entity_type: str | Sequence[str] | None) -> str | None:
    """Normalize ``entity_type`` to the endpoint's comma-joined ``__in`` value."""
    if entity_type is None:
        return None
    if isinstance(entity_type, str):
        return entity_type
    return ",".join(entity_type)


class NotificationsAPI(BaseAPI):
    """List, count, and page through the caller's system notifications."""

    def list(
        self,
        *,
        read: bool | None = None,
        entity_type: str | Sequence[str] | None = None,
        search: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[Notification]:
        """Return the caller's notifications, newest first.

        Args:
            read: filter by read state -- ``False`` for unread only, ``True`` for
                read only, ``None`` (default) for all.
            entity_type: restrict to one or more source entity types (the
                endpoint's ``entity_type__in`` filter), e.g. ``"comments"`` or
                ``["approvals", "manualinput"]``. ``None`` (default) for all types.
            search: free-text filter over the notification ``content`` (the
                endpoint's ``search`` query param); ``None`` (default) for no filter.
            limit: page size. ``None`` (default) fetches every page (following
                ``hydra:nextPage`` until exhausted); pass an int for a single page.
            offset: starting offset for a single-page fetch (ignored when
                ``limit`` is ``None`` and all pages are pulled).

        Example:
            >>> client.notifications.list(read=False, entity_type="comments")
            >>> client.notifications.list(entity_type=["approvals", "manualinput"])

        Doctest:

            >>> from pyfsr._testing import demo_client
            >>> client = demo_client()
            >>> notifications = client.notifications.list(limit=10)
            >>> len(notifications)
            2
            >>> notifications[0].entity_type
            'tasks'
        """
        params: dict[str, Any] = {"format": "json"}
        if read is not None:
            params["read"] = str(read).lower()
        entity_in = _entity_filter(entity_type)
        if entity_in is not None:
            params["entity_type__in"] = entity_in
        if search is not None:
            params["search"] = search

        if limit is not None:
            params["limit"] = limit
            params["offset"] = offset
            members = self._members(self.client.post(_ENDPOINT, params=params))
        else:
            members = paginate_offset(
                lambda page_offset: self.client.post(_ENDPOINT, params=dict(params, offset=page_offset)),
                offset=offset,
            )

        return [Notification.model_validate(m) for m in members]

    def count(
        self,
        *,
        read: bool | None = None,
        entity_type: str | Sequence[str] | None = None,
        search: str | None = None,
    ) -> int:
        """Total notification count (``hydra:totalItems``) for the given filters.

        A single-row fetch -- only the envelope total is used, not the members.

        Example::

            unread = client.notifications.count(read=False)
            print(unread)
        """
        params: dict[str, Any] = {"format": "json", "limit": 1, "offset": 0}
        if read is not None:
            params["read"] = str(read).lower()
        entity_in = _entity_filter(entity_type)
        if entity_in is not None:
            params["entity_type__in"] = entity_in
        if search is not None:
            params["search"] = search
        resp = self.client.post(_ENDPOINT, params=params)
        if isinstance(resp, dict):
            return int(resp.get("hydra:totalItems") or 0)
        return 0

    # ----------------------------------------------- calling user's preferences

    #: ``user_settings`` keys behind the profile's Notification preferences.
    _PREF_KEYS = {
        "email": "email",
        "web": "web",
        "sms": "sms",
        "comment_mention_email": "commentMentionEmailNotifications",
        "comment_mention": "enableCommentMentionNotifications",
    }

    def preferences(self) -> NotificationPreferences:
        """The calling user's notification preferences (``user/notifications`` in the settings blob).

        Keys: ``email``, ``web`` (in-app bell), ``sms``, ``commentMentionEmailNotifications``,
        ``enableCommentMentionNotifications``. Only the user themselves can read or write these
        (the settings API has no path for another user), so a script that must silence another
        user logs in as that user or relies on :meth:`pyfsr.api.rules.RulesAPI.mute_email`.

        Example::

            client.notifications.preferences().email
        """
        return NotificationPreferences.model_validate(
            self.client.user_settings.get("user/notifications", default={}) or {}
        )

    def set_preferences(self, **prefs: bool) -> NotificationPreferences:
        """Change preferences and read them back.

        Names: ``email``, ``web``, ``sms``, ``comment_mention_email``, ``comment_mention``.

        Raises:
            ValueError: for an unknown name, or when the box keeps the old value.

        Example::

            client.notifications.set_preferences(email=False, web=True)
        """
        for name, value in prefs.items():
            if name not in self._PREF_KEYS:
                raise ValueError(f"unknown notification preference {name!r}; use {sorted(self._PREF_KEYS)}")
            self.client.user_settings.set(f"user/notifications/{self._PREF_KEYS[name]}", bool(value))
        now = self.preferences()
        for name, value in prefs.items():
            if getattr(now, name) != bool(value):
                raise ValueError(f"preference {name!r} did not change (box returned {getattr(now, name)!r})")
        return now

    def use_in_app_only(self) -> NotificationPreferences:
        """Calling user: email off, in-app bell on. Returns the previous preferences.

        Example::

            old = client.notifications.use_in_app_only()
            client.notifications.set_preferences(email=old.email)
        """
        old = self.preferences()
        self.set_preferences(email=False, web=True, comment_mention_email=False)
        return old

    mute_email = use_in_app_only

    def purge(self, *, read: bool | None = None) -> NotificationPurge:
        """Bulk-delete notifications (``POST .../system-notification/purge/``).

        Kicks off an **asynchronous** server-side purge and returns immediately
        with a :class:`~pyfsr.models.NotificationPurge` ack (``result`` +
        ``status``); the rows are removed in the background, so a following
        :meth:`count` may still report the old total briefly.

        Args:
            read: scope the purge by read state -- ``True`` purges only already-read
                notifications (the safe default the UI's "clear read" uses),
                ``False`` purges unread, ``None`` purges all. **There is no undo.**

        Example:
            >>> client.notifications.purge(read=True)
            {'result': 'System Notification purge started', 'status': 'started'}
        """
        params: dict[str, Any] = {"format": "json"}
        if read is not None:
            params["read"] = str(read).lower()
        return NotificationPurge.model_validate(self.client.post(_PURGE, params=params))

    @staticmethod
    def _members(resp: Any) -> list[dict[str, Any]]:
        if isinstance(resp, dict):
            return resp.get("hydra:member") or resp.get("results") or []
        return resp or []
