"""При выключении между чтением и сбросом кабинет не теряет прежний ключ."""

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session


def test_web_reset_rechecks_disabled_after_lock():
    from app.db import crud
    from app.db.base import Base
    from app.db.models import User, UserDevice
    from app.models.user import UserStatus

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as db:
        user = User(username="owner", status=UserStatus.active, subscription_token="current")
        db.add(UserDevice(user=user, hwid="phone", status="active"))
        db.commit()
        with Session(engine) as admin:
            admin.query(User).filter_by(id=user.id).update({"status": UserStatus.disabled})
            admin.commit()

        assert user.status == UserStatus.active
        with pytest.raises(crud.SubscriptionDisabled):
            crud.revoke_user_sub(db, user, reject_disabled=True)
        db.expire_all()
        assert user.subscription_token == "current"
        assert user.sub_revoked_at is None
        assert db.query(UserDevice).one().status == "active"
