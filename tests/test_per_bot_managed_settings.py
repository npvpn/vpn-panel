import sys
import types

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

# Model imports reach app.subscription.share through app.models.user. The test
# only needs the bot tables, so avoid loading subscription rendering machinery.
_share_stub = types.ModuleType("app.subscription.share")
_share_stub.generate_v2ray_links = lambda *args, **kwargs: []
sys.modules.setdefault("app.subscription.share", _share_stub)

from app.db.base import Base
from app.db.models import Bot, BotSettings, ManagedSetting, User
from app.models.bot import apply_bot_settings_fallback
from app.services import managed_settings as svc

MANAGED_DATA = {
    "username": "synced_bot",
    "title": "Synced bot",
    "bot_url": "https://t.me/synced_bot",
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


def test_first_push_binds_by_username_and_preserves_panel_only_settings(db):
    bot = Bot(username="synced_bot", admin_sync_enabled=True)
    db.add(bot)
    db.flush()
    db.add(
        BotSettings(
            bot_id=bot.id,
            data={"show_ads": False, "sub_client_note": "legacy note", "panel_only": {"keep": True}},
        )
    )
    db.commit()

    state = svc.apply_managed_bot_push(
        db,
        svc.BOT_SETTINGS_KEY,
        42,
        data=MANAGED_DATA,
        version="v1",
        source="telegram",
    )

    db.refresh(bot)
    settings = db.query(BotSettings).filter(BotSettings.bot_id == bot.id).one().data
    assert bot.source_bot_id == 42
    assert bot.title == "Synced bot"
    assert settings["web_url"] == "https://panel.example.com"
    assert settings["panel_only"] == {"keep": True}
    assert settings["show_ads"] is False
    assert "sub_client_note" not in settings
    assert state["key"] == "bot_settings:42"
    assert state["version"] == "v1"


def test_full_push_overwrites_new_managed_fields(db):
    bot = Bot(username="synced_bot", admin_sync_enabled=True)
    db.add(bot)
    db.flush()
    db.add(
        BotSettings(
            bot_id=bot.id,
            data={"show_ads": True, "sub_client_note": "old", "sub_profile_title": "Panel title"},
        )
    )
    db.commit()

    svc.apply_managed_bot_push(
        db,
        svc.BOT_SETTINGS_KEY,
        42,
        data={
            **MANAGED_DATA,
            "show_ads": False,
            "sub_profile_title": "From admin",
            "sub_client_note": "new note",
            "sub_device_limit_hard_mode": True,
            "sub_revoked_server_text": ["one", "two"],
            "bs_extra_reset_pool_on_prolong": True,
        },
        version="v2",
        source="telegram",
    )

    settings = db.query(BotSettings).filter(BotSettings.bot_id == bot.id).one().data
    assert settings["show_ads"] is False
    assert settings["sub_profile_title"] == "Panel title"
    assert "sub_profile_title" not in svc.BOT_MANAGED_JSON_FIELDS
    assert "sub_client_note" not in settings
    assert "sub_revoked_server_text" not in settings
    assert "sub_device_limit_hard_mode" not in settings
    assert settings["bs_extra_reset_pool_on_prolong"] is True


def test_address_subset_fields_are_rejected_by_receiver():
    """NPVPN-2072: настройки сужения уехали на хост — приёмник их больше не принимает.

    Схема объявлена с extra="forbid", поэтому бот, который всё ещё шлёт эти ключи,
    уронит ВЕСЬ синк настроек этого бота в 422. Отсюда порядок выкатки: сначала бот
    (перестаёт слать), потом панель. Тест фиксирует именно это — чтобы порядок не
    выяснялся на проде.
    """
    import pytest
    from pydantic import ValidationError

    from app.models.managed import ManagedBotSettingsPayload

    with pytest.raises(ValidationError):
        ManagedBotSettingsPayload.model_validate(
            {
                "username": "testbot",
                "bot_url": "https://t.me/testbot",
                "sub_address_subset_enabled": True,
            }
        )


def test_first_push_creates_enabled_bot_and_later_uses_stable_source_id(db):
    svc.apply_managed_bot_push(
        db,
        svc.BOT_SETTINGS_KEY,
        73,
        data=MANAGED_DATA,
        version="v1",
        source="telegram",
    )
    changed = {**MANAGED_DATA, "username": "renamed_bot", "title": None}
    svc.apply_managed_bot_push(
        db,
        svc.BOT_SETTINGS_KEY,
        73,
        data=changed,
        version="v2",
        source="telegram",
    )

    bots = db.query(Bot).all()
    assert len(bots) == 1
    assert bots[0].username == "renamed_bot"
    assert bots[0].admin_sync_enabled is True


@pytest.mark.parametrize("external_bot", [True, False, None])
def test_only_first_platform_bot_claims_legacy_users(db, external_bot):
    legacy = User(username="legacy", bot_id=None)
    db.add(legacy)
    db.commit()
    data = dict(MANAGED_DATA)
    if external_bot is not None:
        data["external_bot"] = external_bot

    svc.apply_managed_bot_push(db, svc.BOT_SETTINGS_KEY, 42, data=data, version="v1", source="admin")
    # A retry has no access_token and must preserve the same ownership rule.
    svc.apply_managed_bot_push(db, svc.BOT_SETTINGS_KEY, 42, data=data, version="v1", source="admin")

    db.refresh(legacy)
    bot = db.query(Bot).filter(Bot.source_bot_id == 42).one()
    assert legacy.bot_id == (None if external_bot else bot.id)


def test_disabled_existing_bot_rejects_push(db):
    db.add(Bot(username="synced_bot", admin_sync_enabled=False))
    db.commit()

    with pytest.raises(svc.AdminSyncDisabledError):
        svc.apply_managed_bot_push(
            db,
            svc.BOT_SETTINGS_KEY,
            42,
            data=MANAGED_DATA,
            version="v1",
            source="telegram",
        )


def test_disabling_unlinks_state_without_changing_values(db):
    svc.apply_managed_bot_push(
        db,
        svc.BOT_SETTINGS_KEY,
        42,
        data=MANAGED_DATA,
        version="v1",
        source="telegram",
    )
    bot = db.query(Bot).filter(Bot.source_bot_id == 42).one()
    before = dict(db.query(BotSettings).filter(BotSettings.bot_id == bot.id).one().data)

    svc.set_bot_admin_sync(db, bot, False)

    assert svc.read_bot_managed_state(db, bot) is None
    assert db.query(BotSettings).filter(BotSettings.bot_id == bot.id).one().data == before
    with pytest.raises(svc.AdminSyncDisabledError):
        svc.read_managed_bot_state(db, svc.BOT_SETTINGS_KEY, 42)


def test_manual_full_settings_payload_allows_unchanged_managed_fields_only(db):
    svc.apply_managed_bot_push(
        db,
        svc.BOT_SETTINGS_KEY,
        42,
        data=MANAGED_DATA,
        version="v1",
        source="telegram",
    )
    bot = db.query(Bot).filter(Bot.source_bot_id == 42).one()
    full_payload = apply_bot_settings_fallback(db.query(BotSettings).filter(BotSettings.bot_id == bot.id).one().data)

    svc.ensure_bot_settings_update_allowed(db, bot, full_payload)
    svc.ensure_bot_settings_update_allowed(
        db,
        bot,
        {**full_payload, "sub_profile_title": "Panel title"},
    )
    with pytest.raises(svc.ManagedFieldChangeError):
        svc.ensure_bot_settings_update_allowed(
            db,
            bot,
            {**full_payload, "sub_support_url": "https://example.com/other"},
        )
    with pytest.raises(svc.ManagedFieldChangeError):
        svc.ensure_bot_settings_update_allowed(
            db,
            bot,
            {**full_payload, "show_ads": False},
        )


def test_manual_identity_payload_allows_unchanged_managed_fields_only(db):
    svc.apply_managed_bot_push(
        db,
        svc.BOT_SETTINGS_KEY,
        42,
        data=MANAGED_DATA,
        version="v1",
        source="telegram",
    )
    bot = db.query(Bot).filter(Bot.source_bot_id == 42).one()

    svc.ensure_bot_identity_update_allowed(
        db,
        bot,
        username=bot.username,
        title=bot.title,
        web_url="panel.example.com",
    )
    with pytest.raises(svc.ManagedFieldChangeError):
        svc.ensure_bot_identity_update_allowed(
            db,
            bot,
            username="other_bot",
            title=bot.title,
            web_url="panel.example.com",
        )


def test_parallel_managed_pushes_with_one_connection_do_not_require_second_checkout(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from sqlalchemy import event, text
    from sqlalchemy.pool import QueuePool

    # SQLite replaces only the advisory server functions; the real SQLAlchemy
    # connection/commit lifecycle and bounded pool remain in use.
    engine = create_engine(
        f"sqlite:///{tmp_path / 'managed-pool.db'}",
        connect_args={"check_same_thread": False},
        poolclass=QueuePool,
        pool_size=1,
        max_overflow=0,
        pool_timeout=0.2,
    )
    statements = []

    @event.listens_for(engine, "before_cursor_execute", retval=True)
    def mysql_lock_sql(_connection, _cursor, statement, parameters, _context, _many):
        statements.append(statement)
        # Translate just the MySQL singleton upsert at the database boundary.
        if "ON DUPLICATE KEY UPDATE" in statement:
            statement = statement.replace("ON DUPLICATE KEY UPDATE `key` = `key`", "ON CONFLICT (`key`) DO NOTHING")
        return statement, parameters

    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    engine.dialect.name = "mysql"
    barrier = Barrier(2)

    def push(index):
        barrier.wait(timeout=2)
        with sessions() as session:
            # Authentication/read already owns the only pool connection.
            session.execute(text("SELECT 1"))
            state = svc.apply_managed_bot_push(
                session,
                svc.BOT_SETTINGS_KEY,
                40 + index,
                data={**MANAGED_DATA, "username": f"external_{index}", "external_bot": True},
                version="v1",
                source="admin",
            )
            return state["key"]

    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            futures = [workers.submit(push, index) for index in range(2)]
            assert {future.result(timeout=5) for future in futures} == {"bot_settings:40", "bot_settings:41"}
        with sessions() as session:
            assert session.query(Bot).count() == 2
        assert sum("ON DUPLICATE KEY UPDATE" in sql for sql in statements) == 2
        assert not any("GET_LOCK" in sql for sql in statements)
        assert engine.pool.checkedout() == 0
    finally:
        engine.dispose()
