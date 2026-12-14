from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

share = ModuleType("app.subscription.share")
share.generate_v2ray_links = lambda *args, **kwargs: []
sys.modules.setdefault(share.__name__, share)

from app.db.base import Base
from app.db.models import Bot, BotSettings, User
from app.models.user import UserStatus

spec = importlib.util.spec_from_file_location(
    "user_transfer_router", Path(__file__).parents[1] / "app/routers/user_transfer.py"
)
assert spec is not None and spec.loader is not None
routes = importlib.util.module_from_spec(spec)
spec.loader.exec_module(routes)


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        source = Bot(username="old_bot", settings=BotSettings(data={"sub_subscription_domain": "old.example.test"}))
        target = Bot(username="new_bot", settings=BotSettings(data={"sub_subscription_domain": "new.example.test"}))
        session.add_all([source, target])
        session.add_all(
            [
                User(username="100_1", status=UserStatus.active, bot=source, subscription_token="original-token"),
                User(username="100_2", status=UserStatus.active, bot=target, subscription_token="existing-token"),
            ]
        )
        session.commit()
        yield session
    engine.dispose()


def test_batch_transfer_preserves_exact_url_and_record_on_retry(db):
    user = db.query(User).filter_by(username="100_1").one()
    issued = user.subscription_url
    assert issued.startswith("https://old.example.test/")
    operation = routes.BotUserTransfer(
        operation_id=uuid4(),
        source_username="old_bot",
        target_username="new_bot",
        users={"100_1": True},
    )
    for _ in range(2):
        assert routes.transfer_user_bot(operation, db, SimpleNamespace(username="sudo")) == {"usernames": ["100_1"]}
        assert user.bot.username == "new_bot"
        assert user.subscription_url == issued
        assert user.subscription_token == "original-token"


def test_batch_conflict_does_not_change_any_vpn_record(db):
    operation = routes.BotUserTransfer(
        operation_id=uuid4(),
        source_username="old_bot",
        target_username="new_bot",
        users={"100_1": True, "100_2": True},
    )
    with pytest.raises(HTTPException) as exc:
        routes.transfer_user_bot(operation, db, SimpleNamespace(username="sudo"))
    assert exc.value.status_code == 409
    assert db.query(User).filter_by(username="100_1").one().bot.username == "old_bot"
