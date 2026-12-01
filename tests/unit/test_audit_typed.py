"""Typed returns for the audit gateway: SpringPage[AuditActivity], AuditCount."""

from pyfsr.api.audit import AuditAPI
from pyfsr.models import AuditActivity, AuditCount, SpringPage

_ROW = {
    "id": 2187296,
    "operation": "Login Success",
    "transactionDate": 1785071460000,
    "user": "CS Admin",
    "userId": "user-uuid",
    "component": "das",
    "displayName": "CS Admin",
    "entitySingularName": "Person",
    "entityType": "people",
    "entityUuid": "entity-uuid-1",
    "source": "127.0.0.1",
    "title": "DB login success for user [csadmin]",
}


class _Fake:
    def __init__(self, pages=None):
        self.pages = pages or [dict(number=0, content=[dict(_ROW)], first=True)]

    def post(self, endpoint, data=None, params=None, **kw):
        if endpoint.endswith("/count"):
            return {"total": 4}
        page = (data or {}).get("page", 0)
        return self.pages[page] if page < len(self.pages) else {"number": page, "content": []}

    def get(self, endpoint, params=None, **kw):
        if endpoint.endswith("/operations"):
            return ["Create", "Update", "Link"]
        return dict(_ROW)


def test_activities_returns_a_typed_spring_page():
    api = AuditAPI(_Fake())
    page = api.activities(entity_uuid="entity-uuid-1")
    assert isinstance(page, SpringPage)
    assert page.number == 0
    row = page.content[0]
    assert isinstance(row, AuditActivity)
    assert row.operation == "Login Success"
    assert row.transaction_date == 1785071460000  # camelCase wire key aliased onto the field
    assert row.entity_type == "people"
    assert row.timestamp_iso.endswith("Z")
    assert page["content"][0]["operation"] == "Login Success"  # wire keys stay reachable


def test_count_returns_typed_envelope():
    count = AuditAPI(_Fake()).count(entity_uuid="entity-uuid-1")
    assert isinstance(count, AuditCount)
    assert count.total == 4
    assert count["total"] == 4


def test_get_returns_typed_activity():
    row = AuditAPI(_Fake()).get("2187296")
    assert isinstance(row, AuditActivity)
    assert row.id == 2187296
    assert row.display_name == "CS Admin"


def test_operations_returns_list_of_str():
    assert AuditAPI(_Fake()).operations() == ["Create", "Update", "Link"]


def test_all_activities_walks_pages_and_sorts_oldest_first():
    pages = [
        {"number": 0, "content": [{"id": 2, "operation": "Update", "transactionDate": 2000}]},
        {"number": 1, "content": [{"id": 1, "operation": "Create", "transactionDate": 1000}]},
        {"number": 2, "content": []},
    ]

    class _Pager:
        def post(self, endpoint, data=None, params=None, **kw):
            return pages[(data or {}).get("page", 0)]

    out = AuditAPI(_Pager()).all_activities(page_size=1)
    assert [r.id for r in out] == [1, 2]
    assert all(isinstance(r, AuditActivity) for r in out)
