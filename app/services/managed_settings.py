from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

from app.models.managed import ManagedBotSettingsPayload
from app.models.settings import PANEL_SETTING_KEYS, SUBSCRIPTION_MESSAGE_KEYS

if TYPE_CHECKING:
    # Отложенный импорт: app.db тянет SQLAlchemy-модели и подключение к БД,
    # которые не нужны чистой функции validate_managed_payload и не должны
    # тянуться при импорте модуля (см. crud-функции ниже — там app.db
    # импортируется лениво, внутри функций, которым реально нужна db).
    from app.db import Session

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ManagedSection:
    key: str
    scope: str
    validate: Callable[[dict[str, Any]], dict[str, Any]]


MANAGED_SECTIONS: dict[str, ManagedSection] = {}

BOT_SETTINGS_KEY = "bot_settings"
BOT_MANAGED_IDENTITY_FIELDS = frozenset({"username", "title", "web_url"})
BOT_MANAGED_JSON_FIELDS = frozenset(
    {
        "bot_url",
        "web_url",
        "sub_support_url",
        "sub_subscription_domain",
        "sub_pay_url",
        "chat_base_url",
        "chat_website_token",
        "chat_identity_url",
        "show_ads",
        "sub_profile_url",
        # Заголовок профиля задаётся только в панели, отдельно на каждого бота.
        # Старый пуш ещё может прислать public_name — поле принимается схемой, но не пишется.
        # Интервал обновления профиля теперь принадлежит настройкам панели.
        # Поле по-прежнему принимается схемой старого managed-пуша, но не пишется.
        "bs_extra_reset_pool_on_prolong",
    }
)
BOT_MANAGED_SETTINGS_FIELDS = BOT_MANAGED_IDENTITY_FIELDS | BOT_MANAGED_JSON_FIELDS


def _validate_bot_settings(data: dict[str, Any]) -> dict[str, Any]:
    # Старые клиенты ещё шлют panel-wide тексты; extra=forbid иначе роняет весь синк.
    cleaned = {key: value for key, value in data.items() if key not in SUBSCRIPTION_MESSAGE_KEYS}
    normalized = ManagedBotSettingsPayload.model_validate(cleaned).model_dump()
    normalized["web_url"] = _normalize_web_url(normalized["web_url"])
    return normalized


MANAGED_BOT_SECTIONS: dict[str, ManagedSection] = {
    BOT_SETTINGS_KEY: ManagedSection(key=BOT_SETTINGS_KEY, scope="bot", validate=_validate_bot_settings),
}


class AdminSyncDisabledError(Exception):
    pass


class ManagedBotConflictError(Exception):
    pass


class ManagedFieldChangeError(Exception):
    pass


def _normalize_web_url(value: Any) -> str:
    domain = str(value or "").strip().replace("https://", "").replace("http://", "").strip("/")
    return f"https://{domain}" if domain else ""


def bot_managed_state_key(source_bot_id: int) -> str:
    return f"{BOT_SETTINGS_KEY}:{source_bot_id}"


def validate_managed_payload(key: str, data: dict[str, Any]) -> dict[str, Any]:
    section = MANAGED_SECTIONS[key]  # KeyError для неизвестного ключа
    return section.validate(data)


def apply_managed_push(db: Session, key: str, *, data: dict[str, Any], version: str, source: str) -> dict[str, Any]:
    from app.db import crud

    section = MANAGED_SECTIONS[key]
    normalized = section.validate(data)
    crud.upsert_global_setting(db, key, normalized)
    return _as_state(crud.upsert_managed_setting(db, key, scope=section.scope, source=source, version=version))


def read_managed_state(db: Session, key: str) -> dict[str, Any] | None:
    from app.db import crud

    row = crud.get_managed_setting(db, key)
    return _as_state(row) if row else None


def unlink_managed(db: Session, key: str) -> bool:
    from app.db import crud

    return crud.delete_managed_setting(db, key)


def apply_managed_bot_push(
    db: Session,
    key: str,
    source_bot_id: int,
    *,
    data: dict[str, Any],
    version: str,
    source: str,
    access_token: str | None = None,
    rotation_id: str | None = None,
) -> dict[str, Any]:
    section = MANAGED_BOT_SECTIONS[key]
    normalized = section.validate(data)
    # Older senders issued this token before they sent the explicit flag.
    # A token is only used for third-party API access, so fail closed here.
    if access_token:
        normalized["external_bot"] = True
    logger.info(
        "managed bot push: key=%s source_bot_id=%s username=%s version=%s source=%s",
        key,
        source_bot_id,
        normalized.get("username"),
        version,
        source,
    )

    from app.db import crud

    # Тот же лок, что у ручного создания: два первых сервиса не должны оба
    # увидеть пустую панель и пропустить перенос привязок хостов.
    with crud._lock_bot_creation(db) as existing_bots:
        return _apply_locked_managed_bot_push(
            db,
            source_bot_id,
            normalized=normalized,
            existing_bots=existing_bots,
            data=data,
            version=version,
            source=source,
            section=section,
            access_token=access_token,
            rotation_id=rotation_id,
        )


def _apply_locked_managed_bot_push(
    db: Session,
    source_bot_id: int,
    *,
    normalized: dict[str, Any],
    existing_bots: list,
    data: dict[str, Any],
    version: str,
    source: str,
    section: Any,
    access_token: str | None = None,
    rotation_id: str | None = None,
) -> dict[str, Any]:
    from app.db import crud
    from app.db.models import Bot, BotAccessRevokedSource, BotSettings, ManagedSetting, ProxyHost, User

    if db.query(BotAccessRevokedSource).filter_by(source_bot_id=source_bot_id).with_for_update().first() is not None:
        raise ManagedBotConflictError("bot_access_revoked")

    # Serialize token state with promotion in require_bot_access as well as
    # managed pushes. Refresh an identity already present in this session.
    bot = db.query(Bot).filter(Bot.source_bot_id == source_bot_id).populate_existing().with_for_update().first()
    username_match = (
        db.query(Bot).filter(Bot.username == normalized["username"]).populate_existing().with_for_update().first()
    )
    if bot is not None and normalized["external_bot"] and not bot.external_bot:
        raise ManagedBotConflictError("bot_identity_type_conflict")
    if bot is None:
        bot = username_match
        if bot is not None and normalized["external_bot"] and bot.source_bot_id is None:
            raise ManagedBotConflictError("bot_username_conflict")
        if bot is not None:
            logger.info(
                "managed bot push: bound existing bot by username=%s panel_bot_id=%s "
                "current_source_bot_id=%s admin_sync_enabled=%s",
                bot.username,
                bot.id,
                bot.source_bot_id,
                bot.admin_sync_enabled,
            )
        if bot is not None and bot.source_bot_id not in (None, source_bot_id):
            logger.warning(
                "managed bot push conflict: username=%s already bound to source_bot_id=%s",
                bot.username,
                bot.source_bot_id,
            )
            raise ManagedBotConflictError("source_bot_id_conflict")
    elif username_match is not None and username_match.id != bot.id:
        logger.warning(
            "managed bot push conflict: source_bot_id=%s maps to panel_bot_id=%s "
            "but username=%s belongs to panel_bot_id=%s",
            source_bot_id,
            bot.id,
            normalized["username"],
            username_match.id,
        )
        raise ManagedBotConflictError("bot_username_conflict")

    access_token_hash = None
    if access_token:
        access_token_hash = hashlib.sha256(access_token.encode("utf-8")).hexdigest()
        # Do a current, locking read rather than relying on this transaction's
        # earlier snapshot.  Otherwise a token committed by another bot can be
        # missed before the unique index rejects it at flush.
        token_match = (
            db.query(Bot)
            .filter(
                (Bot.api_token_hash == access_token_hash)
                | (
                    (Bot.api_token_pending_hash == access_token_hash)
                    & (Bot.api_token_pending_expires_at > datetime.utcnow())
                )
            )
            .populate_existing()
            .with_for_update()
            .first()
        )
        if token_match is not None and (bot is None or token_match.id != bot.id):
            logger.warning(
                "managed bot push conflict: access token already belongs to panel_bot_id=%s",
                token_match.id,
            )
            raise ManagedBotConflictError("bot_access_token_conflict")
        if bot is not None and bot.api_token_hash and access_token_hash != bot.api_token_hash:
            if not rotation_id:
                raise ManagedBotConflictError("bot_access_rotation_id_required")
            if (
                bot.api_token_pending_hash
                and bot.api_token_pending_expires_at
                and bot.api_token_pending_expires_at > datetime.utcnow()
                and (bot.api_token_rotation_id != rotation_id or bot.api_token_pending_hash != access_token_hash)
            ):
                raise ManagedBotConflictError("bot_access_rotation_pending")

    if bot is None:
        is_first_bot = not existing_bots
        crud.bind_all_hosts_to_only_bot(db, existing_bots=existing_bots)
        bot = Bot(
            username=normalized["username"],
            title=normalized["title"],
            source_bot_id=source_bot_id,
            admin_sync_enabled=True,
            external_bot=normalized["external_bot"],
        )
        db.add(bot)
        db.flush()
        if is_first_bot and not normalized["external_bot"]:
            db.query(User).update({User.bot_id: bot.id}, synchronize_session=False)
        elif is_first_bot and normalized["external_bot"]:
            db.query(User).filter(User.bot_id.is_(None)).update(
                {User.legacy_panel_access: True}, synchronize_session=False
            )
            db.query(ProxyHost).update({ProxyHost.legacy_panel_access: True}, synchronize_session=False)
        logger.info(
            "managed bot push: created panel bot id=%s username=%s source_bot_id=%s",
            bot.id,
            bot.username,
            source_bot_id,
        )
    elif not bot.admin_sync_enabled:
        logger.warning(
            "managed bot push rejected: admin_sync_disabled panel_bot_id=%s username=%s source_bot_id=%s",
            bot.id,
            bot.username,
            source_bot_id,
        )
        raise AdminSyncDisabledError

    bot_row = cast(Any, bot)
    bot_row.source_bot_id = source_bot_id
    if normalized["external_bot"]:
        bot_row.external_bot = True
    bot_row.username = normalized["username"]
    bot_row.title = normalized["title"]
    if access_token_hash:
        if not bot_row.api_token_hash:
            bot_row.api_token_hash = access_token_hash
        elif access_token_hash != bot_row.api_token_hash and not (
            bot_row.api_token_pending_hash == access_token_hash and bot_row.api_token_rotation_id == rotation_id
        ):
            bot_row.api_token_pending_hash = access_token_hash
            bot_row.api_token_rotation_id = rotation_id
            bot_row.api_token_pending_expires_at = datetime.utcnow() + timedelta(minutes=15)

    settings = db.query(BotSettings).filter(BotSettings.bot_id == bot.id).first()
    if settings is None:
        settings = BotSettings(bot_id=bot.id, data={})
        db.add(settings)
    merged = dict(settings.data or {})
    for key in PANEL_SETTING_KEYS:
        merged.pop(key, None)
    for field in BOT_MANAGED_JSON_FIELDS:
        if field not in data:
            continue
        merged[field] = normalized[field]
    cast(Any, settings).data = merged

    state_key = bot_managed_state_key(source_bot_id)
    state = db.query(ManagedSetting).filter(ManagedSetting.key == state_key).first()
    if state is None:
        state = ManagedSetting(key=state_key, scope=section.scope, source=source, version=version)
        db.add(state)
    else:
        state_row = cast(Any, state)
        state_row.scope = section.scope
        state_row.source = source
        state_row.version = version
        state_row.applied_at = datetime.utcnow()

    db.commit()
    db.refresh(state)
    logger.info(
        "managed bot push applied: panel_bot_id=%s source_bot_id=%s state_key=%s version=%s",
        bot.id,
        source_bot_id,
        state.key,
        state.version,
    )
    return _as_state(
        {
            "key": state.key,
            "version": state.version,
            "source": state.source,
            "applied_at": state.applied_at,
        }
    )


def read_managed_bot_state(db: Session, key: str, source_bot_id: int) -> dict[str, Any] | None:
    from app.db import crud

    bot = crud.get_bot_by_source_id(db, source_bot_id)
    if bot is None:
        return None
    if not bot.admin_sync_enabled:
        raise AdminSyncDisabledError
    return read_managed_state(db, bot_managed_state_key(source_bot_id))


def read_bot_managed_state(db: Session, bot: Any) -> dict[str, Any] | None:
    if bot.source_bot_id is None:
        return None
    return read_managed_state(db, bot_managed_state_key(int(bot.source_bot_id)))


def revoke_external_bot(db: Session, source_bot_id: int) -> bool:
    """Block late pushes and revoke both credentials for the stable identity."""
    from app.db import crud
    from app.db.models import Bot, BotAccessRevokedSource

    with crud._lock_bot_creation(db):
        bot: Any = db.query(Bot).filter(Bot.source_bot_id == source_bot_id).with_for_update().first()
        if bot is not None and not bot.external_bot:
            return False
        marker = db.query(BotAccessRevokedSource).filter_by(source_bot_id=source_bot_id).with_for_update().first()
        if marker is None:
            db.add(BotAccessRevokedSource(source_bot_id=source_bot_id))
        if bot is not None:
            bot.api_token_hash = None
            bot.api_token_pending_hash = None
            bot.api_token_pending_expires_at = None
            bot.api_token_rotation_id = None
            bot.admin_sync_enabled = False
        db.commit()
    return True


def set_bot_admin_sync(db: Session, bot: Any, enabled: bool) -> None:
    from app.db.models import ManagedSetting

    previous = bool(bot.admin_sync_enabled)
    bot.admin_sync_enabled = enabled
    if not enabled and bot.source_bot_id is not None:
        deleted = (
            db.query(ManagedSetting)
            .filter(ManagedSetting.key == bot_managed_state_key(int(bot.source_bot_id)))
            .delete(synchronize_session=False)
        )
        logger.info(
            "admin sync disabled for panel bot id=%s username=%s source_bot_id=%s unlinked=%s",
            bot.id,
            bot.username,
            bot.source_bot_id,
            deleted,
        )
    else:
        logger.info(
            "admin sync toggled for panel bot id=%s username=%s source_bot_id=%s %s -> %s",
            bot.id,
            bot.username,
            bot.source_bot_id,
            previous,
            enabled,
        )
    db.commit()
    db.refresh(bot)


def ensure_bot_identity_update_allowed(
    db: Session,
    bot: Any,
    *,
    username: str,
    title: str | None,
    web_url: str | None,
) -> None:
    if read_bot_managed_state(db, bot) is None:
        return
    from app.db import crud
    from app.models.bot import apply_bot_settings_fallback

    current_settings = apply_bot_settings_fallback(crud.get_bot_settings(db, bot))
    requested = {
        "username": username.strip().lstrip("@"),
        "title": title.strip() if isinstance(title, str) and title.strip() else None,
        "web_url": _normalize_web_url(current_settings.get("web_url") if web_url is None else web_url),
    }
    current = {
        "username": bot.username,
        "title": bot.title,
        "web_url": _normalize_web_url(current_settings.get("web_url")),
    }
    if requested != current:
        raise ManagedFieldChangeError


def ensure_bot_settings_update_allowed(db: Session, bot: Any, data: dict[str, Any]) -> None:
    if read_bot_managed_state(db, bot) is None:
        return
    from app.db import crud
    from app.models.bot import apply_bot_settings_fallback

    current = apply_bot_settings_fallback(crud.get_bot_settings(db, bot))
    for field in BOT_MANAGED_JSON_FIELDS:
        requested_value = _normalize_web_url(data[field]) if field == "web_url" else data[field]
        current_value = _normalize_web_url(current[field]) if field == "web_url" else current[field]
        if requested_value != current_value:
            raise ManagedFieldChangeError


def _as_state(row: dict[str, Any]) -> dict[str, Any]:
    return {"key": row["key"], "version": row["version"], "source": row["source"], "applied_at": row["applied_at"]}
