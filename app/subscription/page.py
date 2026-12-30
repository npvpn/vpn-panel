from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from app.db import Session, crud
from app.models.settings import CLIENT_APPS_KEY
from app.models.user import UserResponse, UserStatus
from app.subscription.bot_settings import resolve_bot_settings
from app.subscription.client_apps import build_client_apps_view
from app.subscription.support import build_support_context
from app.subscription.user_info import devices_json
from config import XRAY_SUBSCRIPTION_PATH, subscription_statics_url

_ALLOWED_PAY_URL_SCHEMES = ("http://", "https://")


def resolve_pay_url(bot_settings: dict) -> str:
    """Ссылка кнопки оплаты или пустая строка.

    Значение приходит из настроек бота, а шаблон подставляет его в href без
    экранирования (autoescape выключен на уровне общего jinja-Environment) —
    отсекаем всё, что не http(s)-ссылка. Та же причина, что и у home_url в
    app/subscription/not_found.py (NPVPN-1762).
    """
    value = str((bot_settings or {}).get("sub_pay_url") or "").strip()
    if not value.lower().startswith(_ALLOWED_PAY_URL_SCHEMES):
        return ""
    return value


def next_quota_reset_at(user) -> datetime | None:
    """Плановая дата сброса в UTC, если она наступит до окончания подписки."""
    days = {"day": 1, "week": 7, "month": 30, "year": 365}.get(user.data_limit_reset_strategy)
    if days is None or not user.last_traffic_reset_time:
        return None
    reset_at = user.last_traffic_reset_time + timedelta(days=days)
    if user.expire and reset_at.replace(tzinfo=UTC).timestamp() >= user.expire:
        return None
    return reset_at


def build_subscription_page_context(db: Session, dbuser, token: str, *, revoked: bool = False) -> dict:
    """Контекст jinja-шаблона страницы подписки (HTML-ветка)."""
    bot_settings = resolve_bot_settings(dbuser)
    devices = crud.get_user_registered_devices(db, dbuser)
    serialized_devices = devices_json(devices)
    if revoked or dbuser.status == UserStatus.disabled:
        # Кастомные шаблоны тоже получают только поля для отображения.
        page_user: SimpleNamespace | UserResponse = SimpleNamespace(
            username=dbuser.username,
            status=None if revoked else dbuser.status,
            used_traffic=dbuser.used_traffic,
            data_limit=dbuser.data_limit,
            expire=dbuser.expire,
            data_limit_reset_strategy=dbuser.data_limit_reset_strategy,
            device_limit=dbuser.device_limit,
            bs_monthly_used=dbuser.bs_monthly_used,
            bs_monthly_limit_total=dbuser.bs_monthly_limit_total,
        )
        page_devices = json.loads(serialized_devices)
    else:
        page_user = UserResponse.model_validate(dbuser)
        page_devices = devices
    return {
        "user": page_user,
        "next_quota_reset_at": next_quota_reset_at(dbuser) if not revoked and dbuser.status == "limited" else None,
        "devices": page_devices,
        "devices_json": serialized_devices,
        "token": token,
        "sub_path": XRAY_SUBSCRIPTION_PATH,
        "web_url": (bot_settings.get("web_url") or "").strip(),
        "bot_url": bot_settings["bot_url"],
        "service_name": ((dbuser.bot.title or "").strip() if dbuser.bot else "") or "VPN",
        "show_ads": bool(bot_settings.get("show_ads", True)),
        "pay_url": resolve_pay_url(bot_settings),
        "client_apps": build_client_apps_view(crud.get_global_setting(db, CLIENT_APPS_KEY)),
        "support": build_support_context(
            bot_settings,
            dbuser.bot.source_bot_id if dbuser.bot else None,
            token,
            allow_chat=not revoked,
        ),
        "sub_statics": subscription_statics_url(),
    }
