"""The comments module — ``client.comments``.

Comments are the analyst notes attached to records. A comment is its own record
(``/api/3/comments``) linked to one or more parent records (alerts, incidents,
tasks, …) through the parent module's relationship field. ``create`` derives
that relationship field from the record IRI, so a comment attaches to any module
without per-module wiring.
"""

from __future__ import annotations

from typing import Any

from ..models._generated import Comment
from ..models.base import HydraCollection
from ..utils.iri import module_from_iri as _module_from_iri
from .base import BaseAPI


class CommentsAPI(BaseAPI):
    """Create and manage FortiSOAR comments (the analyst notes attached to records).

    A comment is its own record (``/api/3/comments``) linked to one or more parent
    records (alerts, incidents, tasks, ...) through the parent module's relationship
    field. ``create`` derives that relationship field from the record IRI, so a
    comment can be attached to any module without per-module wiring.

    Example:
        .. code-block:: python

            client.comments.create(
                "Triaged — false positive, closing.",
                record="/api/3/alerts/1234-...",
            )
    """

    def __init__(self, client):
        super().__init__(client)
        self.module = "comments"

    def create(
        self,
        content: str,
        *,
        record: str | list[str] | None = None,
        **data: Any,
    ) -> Comment:
        """Create a comment: the internal note analysts leave on an alert, incident or other record.

        The comment is optionally linked to one or more parent records.

        Args:
            content: The comment body text.
            record: A record IRI (``/api/3/<module>/<uuid>``) or list of IRIs to
                attach the comment to. All IRIs must belong to the same module;
                the relationship field is derived from that module name.
            **data: Extra fields merged into the payload (e.g. ``file`` for an
                attachment IRI).

        Returns:
            The created comment as a typed (dict-compatible) model.

        Example::

            comment = client.comments.create(
                "Looks malicious, escalating.",
                record="/api/3/incidents/<incident-uuid>",
            )
            print(comment["uuid"])
        """
        payload: dict[str, Any] = {"content": content, **data}
        if record is not None:
            iris = [record] if isinstance(record, str) else list(record)
            modules = {_module_from_iri(iri) for iri in iris}
            if len(modules) != 1:
                raise ValueError(f"All linked records must share one module, got: {sorted(modules)}")
            payload[modules.pop()] = iris
        return Comment.model_validate(self.client.post(f"/api/3/{self.module}", data=payload))

    def list(self, params: dict | None = None) -> HydraCollection[Comment]:
        """List comments, optionally filtered via query parameters.

        Returns the page as a typed (dict-compatible)
        :class:`~pyfsr.models.HydraCollection` envelope: ``page.members`` lists
        the :class:`~pyfsr.models.Comment` rows and ``page.total_items`` the
        match count; the wire keys (``page["hydra:member"]``) stay reachable.

        Doctest:

            >>> from pyfsr._testing import demo_client
            >>> client = demo_client()
            >>> result = client.comments.list()
            >>> len(result.members)
            2
            >>> result["hydra:totalItems"]
            2
        """
        resp = self.client.get(f"/api/3/{self.module}", params=params)
        return HydraCollection[Comment].model_validate(resp)

    def get(self, comment_id: str) -> Comment:
        """Get a single comment by ID.

        Example::

            comment = client.comments.get("<comment-uuid>")
            print(comment["content"])
        """
        return Comment.model_validate(self.client.get(f"/api/3/{self.module}/{comment_id}"))

    def update(self, comment_id: str, data: dict[str, Any]) -> Comment:
        """Update a comment (e.g. edit its ``content``).

        Returns:
            The updated comment as a typed (dict-compatible) model.

        Example::

            client.comments.update("<comment-uuid>", {"content": "Edited: false positive."})
        """
        return Comment.model_validate(self.client.put(f"/api/3/{self.module}/{comment_id}", data=data))

    def delete(self, comment_id: str) -> None:
        """Delete a comment.

        Example::

            client.comments.delete("<comment-uuid>")
        """
        self.client.delete(f"/api/3/{self.module}/{comment_id}")
