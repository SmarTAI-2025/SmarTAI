from backend.api.admin import router
from backend.db.models import UserRecord
from backend.db.session import session_scope
from backend.services.frontier_demo import USER_PREFIX, is_frontier_user
from backend.tests.test_admin_business_config import client, headers


def test_account_filter_agrees_with_runtime_identity_and_precedes_pagination(client):
    client.app.include_router(router)
    with session_scope() as session:
        for user_id, role, email, password in [
            (USER_PREFIX + "guest", "teacher", None, ""),
            (USER_PREFIX + "empty_email", "teacher", "", ""),
            (USER_PREFIX + "normal", "teacher", "named@example.com", ""),
            (USER_PREFIX + "staff", "admin", None, ""),
            (USER_PREFIX + "password", "teacher", None, "hash"),
            (USER_PREFIX.upper() + "caps", "teacher", None, ""),
            ("ordinary_guest_name", "teacher", None, ""),
        ]:
            session.add(UserRecord(id=user_id, username=user_id + "_alias", role=role, email=email, password_hash=password))
        session.get(UserRecord, "other").username = "FinanceUser"
        session.get(UserRecord, "other").email = "finance@example.edu"
        session.flush()
        expected = {row.id: "demo" if is_frontier_user(row) else "registered" for row in session.query(UserRecord)}

    def rows(**params):
        response = client.get("/admin/users", params={"page": 1, **params}, headers=headers())
        assert response.status_code == 200, response.text
        return response.json()

    assert {row["id"]: row["account_type"] for row in rows()["items"]} == expected
    for account_type in ["registered", "demo"]:
        result = rows(account_type=account_type)
        assert {row["id"] for row in result["items"]} == {key for key, kind in expected.items() if kind == account_type}
        assert result["total"] == len(result["items"])
    assert not rows(account_type="demo", role="admin")["items"]
    assert rows(account_type="demo", search="empty")["total"] == 1
    assert [row["id"] for row in rows(account_type="registered", search="other")["items"]] == ["other"]

    for key in ["username", "email", "role", "account_type", "access", "created_at"]:
        for direction in ["asc", "desc"]:
            options = {"sort_by": key, "direction": direction}
            all_ids = [row["id"] for row in rows(**options)["items"]]
            paged = [row["id"] for p in range(1, 6) for row in rows(page=p, page_size=2, **options)["items"]]
            assert paged == all_ids

    result = rows(sort_by="username", direction="desc")
    names = [row["username"].lower() for row in result["items"]]
    assert names == sorted(names, reverse=True)
    for invalid in [{"sort_by": "password_hash"}, {"direction": "down"}, {"account_type": "teacher"}]:
        assert client.get("/admin/users", params=invalid, headers=headers()).status_code == 422
