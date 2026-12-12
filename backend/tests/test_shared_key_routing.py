"""Exercise the production guard, scheduler, SDK auth, and both quota dimensions."""

import pytest
from sqlalchemy import select

from backend.db.model_quota_models import SharedModelChargeRecord
from backend.db.session import session_scope
from backend.db.shared_key_models import SharedKey
from backend.services.shared_weekly_budget import finish, reserve
from backend.tests.test_admin_business_config import client
from backend.tests.test_provider_response_deadlines import scheduler
from backend.tests.test_shared_weekly_budget import current_route, usage


@pytest.mark.parametrize("rejected, reset", [(True, False), (False, False), (False, True)])
def test_closure_drops_personal_ledger_and_reconciles_key_once(current_route, client, monkeypatch, tmp_path, rejected, reset):
    from backend.api.admin_accounts import router
    from backend.db.models import UserRecord
    from backend.db.shared_key_models import ClosedAccountKeyHold
    from backend.services.account_closure import process_one_closure
    from backend.services.model_quota import ModelQuotaError
    from backend.storage.local import LocalStorage
    from backend.tests.test_admin_business_config import headers
    client.app.include_router(router)
    monkeypatch.setattr("backend.services.account_closure.get_storage", lambda: LocalStorage(tmp_path))
    route = current_route
    charge, _ = reserve("teacher", "fixture", 1000, key_route=route)
    response = client.post("/admin/users/teacher/closure", headers=headers(), json={
        "mode": "normal", "reason": "test", "confirm_username": "teacher"})
    assert response.status_code == 202
    assert process_one_closure(raise_errors=True)
    with session_scope() as session:
        assert session.get(UserRecord, "teacher") is None and session.get(SharedModelChargeRecord, charge) is None
        hold = session.scalars(select(ClosedAccountKeyHold)).one()
        assert hold.id != charge and hold.key_id == route.id
        held = hold.reserved_nano_usd
    with pytest.raises(ModelQuotaError):
        finish("other", charge, rejected=True)
    with pytest.raises(ModelQuotaError):
        finish("teacher", charge)  # An ambiguous outcome keeps the full anonymous hold.
    with session_scope() as session:
        assert session.get(SharedKey, route.id).held_nano_usd == held > 0
    if reset:
        from backend.api.admin_shared_keys import router as keys_router
        from backend.tests.test_admin_shared_keys import change
        client.app.include_router(keys_router)
        assert change(client, {"action": "reset_billing", "id": route.id}, route.version).status_code == 200
        with session_scope() as session:
            assert session.scalars(select(ClosedAccountKeyHold)).first() is None
    for _ in range(2):
        with pytest.raises(ModelQuotaError, match="model_quota_owner_unavailable"):
            finish("teacher", charge, usage=None if rejected else usage(), rejected=rejected)
    with session_scope() as session:
        assert session.scalars(select(ClosedAccountKeyHold)).first() is None
        key = session.get(SharedKey, route.id)
        assert (key.held_nano_usd, key.spent_nano_usd) == (0, 0 if rejected or reset else 139500)
