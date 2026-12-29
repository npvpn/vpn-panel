import sys
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

with patch.dict(sys.modules, {"app.subscription.share": MagicMock()}):
    from app.jobs import reset_user_data_usage as job
    from app.models.user import UserStatus


@pytest.mark.parametrize("days,expired,restore", [(29, False, False), (30, True, False), (30, False, True)])
def test_monthly_reset_restores_only_valid_limited_users(monkeypatch, days, expired, restore):
    user = SimpleNamespace(
        username="trial",
        status=UserStatus.limited,
        expire=1 if expired else None,
        last_traffic_reset_time=datetime.utcnow() - timedelta(days=days),
        data_limit_reset_strategy="month",
    )
    monkeypatch.setattr(job, "GetDB", MagicMock())
    monkeypatch.setattr(job, "get_users", lambda _db, **_kwargs: [user])

    def reset(_db, current):
        current.status = UserStatus.active
        return current

    monkeypatch.setattr(job.crud, "reset_user_data_usage", reset)
    operations = MagicMock()
    monkeypatch.setattr(job.xray, "operations", operations, raising=False)
    job.reset_user_data_usage()
    if restore:
        operations.add_user.assert_called_once_with(user)
    else:
        operations.add_user.assert_not_called()
        assert user.status == UserStatus.limited


def test_disabled_during_batch_is_not_reactivated(monkeypatch):
    user = SimpleNamespace(
        status=UserStatus.limited,
        expire=None,
        username="blocked",
        last_traffic_reset_time=datetime.utcnow() - timedelta(days=31),
        data_limit_reset_strategy="month",
    )
    factory = MagicMock()

    def refresh(current, *, with_for_update):
        assert with_for_update
        current.status = UserStatus.disabled

    factory.return_value.__enter__.return_value.refresh.side_effect = refresh
    monkeypatch.setattr(job, "GetDB", factory)
    monkeypatch.setattr(job, "get_users", lambda _db, **_kwargs: [user])
    reset = MagicMock()
    monkeypatch.setattr(job.crud, "reset_user_data_usage", reset)
    job.reset_user_data_usage()
    reset.assert_not_called()
    assert user.status == UserStatus.disabled
