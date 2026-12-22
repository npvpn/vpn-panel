"""Subscription-token generations must survive repeated same-second revocations."""

import sys
import types
from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

_share_stub = types.ModuleType("app.subscription.share")
_share_stub.generate_v2ray_links = lambda *args, **kwargs: []
sys.modules.setdefault("app.subscription.share", _share_stub)

from app.db import crud
from app.db.base import Base
from app.db.models import Proxy, User, UserDevice
from app.dependencies import get_validated_sub
from app.models.proxy import ProxyTypes
from app.utils import jwt

if sys.modules.get("app.subscription.share") is _share_stub:
    del sys.modules["app.subscription.share"]


def test_two_same_second_revocations_invalidate_all_previous_links(monkeypatch: pytest.MonkeyPatch):
    frozen = datetime(2023, 11, 14, 22, 13, 20)

    class FrozenDatetime(datetime):
        @classmethod
        def utcnow(cls):
            return frozen

    monkeypatch.setattr(jwt.time, "time", lambda: 1_700_000_000)
    monkeypatch.setattr(crud, "datetime", FrozenDatetime)
    monkeypatch.setattr(jwt, "get_secret_key", lambda: "test-secret")
    monkeypatch.setattr(
        "app.services.panel_settings.get_cached_legacy_subscription_secret_keys",
        lambda: (),
    )
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as db:
            first = jwt.create_subscription_token("same_second")
            user = User(username="same_second", created_at=datetime(2020, 1, 1), subscription_token=first)
            db.add(user)
            db.flush()
            db.add(
                Proxy(
                    user_id=user.id,
                    type=ProxyTypes.VLESS,
                    settings={"id": "35e4e39c-7d5c-4f4b-8b71-558e4f37ff53", "flow": ""},
                )
            )
            db.commit()

            # A lazy token backfill is not a revoke: previously issued signed
            # links must stay usable until an explicit subscription reset.
            backfilled = jwt.create_subscription_token("same_second")
            user.subscription_token = backfilled
            db.commit()
            assert get_validated_sub(first, db).username == "same_second"

            # The admin saw a legacy account before another request populated its token.
            user.subscription_token = None
            db.commit()
            assert user.subscription_token is None
            with Session(engine) as concurrent:
                current = concurrent.get(User, user.id)
                current.subscription_token = first
                concurrent.commit()
            assert user.subscription_token is None
            devices = [
                UserDevice(user_id=user.id, hwid=status, status=status)
                for status in ("active", "limited", "unlinked", "revoked")
            ]
            db.add_all(devices)
            db.flush()
            device_ids = {device.id for device in devices}
            user = crud.revoke_user_sub(db, user)
            with Session(engine) as fresh:
                assert fresh.get(User, user.id).subscription_token is None
                with pytest.raises(Exception) as exc:
                    get_validated_sub(first, fresh)
                assert getattr(exc.value, "status_code", None) == 404
            devices = db.query(UserDevice).filter_by(user_id=user.id).all()
            assert {device.id for device in devices} == device_ids
            assert {device.status for device in devices} == {"revoked"}
            second = crud.ensure_subscription_token(db, user).subscription_token
            user = crud.revoke_user_sub(db, user)
            third = crud.ensure_subscription_token(db, user).subscription_token
            assert len({first, second, third}) == 3

            assert get_validated_sub(third, db).username == "same_second"
            for revoked_link in (first, second):
                with pytest.raises(Exception) as exc:
                    get_validated_sub(revoked_link, db)
                assert getattr(exc.value, "status_code", None) == 404
    finally:
        engine.dispose()
