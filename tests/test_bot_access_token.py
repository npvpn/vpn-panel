import hashlib
import json
import sys
import types

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

# Model imports reach app.subscription.share through app.models.user. This test
# only needs the managed bot tables, so avoid subscription rendering machinery.
_share_stub = types.ModuleType("app.subscription.share")
_share_stub.generate_v2ray_links = lambda *args, **kwargs: []
sys.modules.setdefault("app.subscription.share", _share_stub)

from app.db.base import Base
from app.db.models import Bot, BotSettings, ManagedSetting, User
from app.services import managed_settings as svc

MANAGED_DATA = {
    "username": "external_bot",
    "title": "External bot",
    "bot_url": "https://t.me/external_bot",
    "web_url": "panel.example.com",
    "sub_support_url": "https://t.me/support",
    "sub_subscription_domain": "sub.example.com",
}


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(
        engine,
        tables=[Bot.__table__, BotSettings.__table__, ManagedSetting.__table__, User.__table__],
    )
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()


def push(db, *, access_token: str | None = None):
    return svc.apply_managed_bot_push(
        db,
        svc.BOT_SETTINGS_KEY,
        2484,
        data=MANAGED_DATA,
        version="v1",
        source="telegram",
        access_token=access_token,
    )


def test_managed_push_hashes_access_token_without_storing_plaintext(db):
    state = push(db, access_token="secret-token")

    bot = db.query(Bot).filter(Bot.source_bot_id == 2484).one()
    settings = db.query(BotSettings).filter(BotSettings.bot_id == bot.id).one()
    assert bot.api_token_hash == hashlib.sha256(b"secret-token").hexdigest()
    assert "secret-token" not in json.dumps(settings.data)
    assert "secret-token" not in json.dumps(state, default=str)

    push(db)
    db.refresh(bot)
    assert bot.api_token_hash == hashlib.sha256(b"secret-token").hexdigest()

    push(db, access_token="")
    db.refresh(bot)
    assert bot.api_token_hash == hashlib.sha256(b"secret-token").hexdigest()

    push(db, access_token="replacement-token")
    db.refresh(bot)
    assert bot.api_token_hash == hashlib.sha256(b"replacement-token").hexdigest()


def test_managed_push_rejects_access_token_owned_by_another_bot(db):
    push(db, access_token="shared-token")
    first_bot = db.query(Bot).filter(Bot.source_bot_id == 2484).one()
    original_hash = first_bot.api_token_hash

    push(db, access_token="shared-token")

    second_bot_data = {
        **MANAGED_DATA,
        "username": "second_external_bot",
        "title": "Second external bot",
    }
    with pytest.raises(svc.ManagedBotConflictError, match="bot_access_token_conflict"):
        svc.apply_managed_bot_push(
            db,
            svc.BOT_SETTINGS_KEY,
            2485,
            data=second_bot_data,
            version="v1",
            source="telegram",
            access_token="shared-token",
        )

    db.refresh(first_bot)
    assert first_bot.api_token_hash == original_hash
