"""Сбор данных для ручного выставления счёта партнёрам (NPVPN-2044).

Логика живёт в сервисе, а не в роутере: роутер тянет FastAPI-стек (app.db,
app.models.admin, app.utils.responses), из-за чего его нельзя импортировать в
тестовой песочнице панели, где пакет `app` заглушён (tests/conftest.py). Здесь
только SQLAlchemy — и сбор проверяется тестами без поднятия приложения.
"""

from collections.abc import Sequence
from datetime import datetime
from time import time
from typing import Any

from sqlalchemy import Row, and_, func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.db.models import Bot, BotBsDaily, ProxyHost, User, UserDevice, host_bot_association
from app.models.user import UserStatus
from app.xray.host_addresses import visible_nodes


class BillingPeriodError(ValueError):
    """Неверный расчётный период."""


def validate_period(period_from: datetime, period_to: datetime) -> None:
    """Период — полуинтервал [from, to); пустой или перевёрнутый недопустим.

    Молча вернуть пустой ответ нельзя: ноль трафика читается как «не жёг», и
    счёт уйдёт на меньшую сумму.
    """
    if period_from >= period_to:
        raise BillingPeriodError("'from' must be earlier than 'to'")


def _rent_bucket(host: ProxyHost) -> str:
    """Каждый арендованный хост попадает в разрез: БС либо обычный.

    Набор тот же, что у rented_hosts. Владелец ноды не отсекает хост.
    БС — если среди видимых нод есть is_bs, иначе хост обычный, в том числе
    когда нод нет.
    """
    if any(node.is_bs for node in visible_nodes(host)):
        return "bs"
    return "regular"


def collect_bot_usage(db: Session, period_from: datetime, period_to: datetime) -> list[dict[str, Any]]:
    """Четыре величины по каждому боту, у которого есть хоть что-то.

    Бот без данных в ответ НЕ попадает: отличить «ноль» от «нет записи» должен
    вызывающий — ноль, выданный за отсутствие данных, читается как «трафика не
    было» и даёт счёт на меньшую сумму.

    Хосты и устройства — срез на сейчас, трафик — накопление за [from, to).

    Выключенный на вкладке «Хосты» хост в число арендованных не входит: его
    чинят и пользователям не отдают. Отметку аренды и привязки сбор не снимает,
    чтобы включение после ремонта не заставляло проставлять их заново. NULL в
    is_disabled — старые строки, хост включён.
    """
    rented_rows: Sequence[Row[str, ProxyHost]] = (
        db.execute(
            select(Bot.username, ProxyHost)
            .select_from(host_bot_association)
            .join(Bot, Bot.id == host_bot_association.c.bot_id)
            .join(ProxyHost, ProxyHost.id == host_bot_association.c.host_id)
            .where(
                host_bot_association.c.rented_at.isnot(None),
                ProxyHost.is_placeholder.is_(False),
                ProxyHost.is_disabled.is_not(True),
                ProxyHost.is_hidden.is_(False),
            )
            .options(selectinload(ProxyHost.nodes), selectinload(ProxyHost.balancer_nodes))
        )
        .unique()
        .all()
    )

    subscription_rows = db.execute(
        select(Bot.username, Bot.source_bot_id, Bot.external_bot, func.count(User.id))
        .select_from(Bot)
        .outerjoin(
            User,
            and_(
                User.bot_id == Bot.id,
                User.status == UserStatus.active,
                or_(User.expire.is_(None), User.expire == 0, User.expire > int(time())),
            ),
        )
        .group_by(Bot.username, Bot.source_bot_id, Bot.external_bot)
    ).all()

    devices_rows = db.execute(
        select(Bot.username, func.count(UserDevice.id))
        .select_from(UserDevice)
        .join(User, User.id == UserDevice.user_id)
        .join(Bot, Bot.id == User.bot_id)
        .where(UserDevice.status == "active")
        .group_by(Bot.username)
    ).all()

    bs_rows = db.execute(
        select(Bot.username, func.coalesce(func.sum(BotBsDaily.used_bytes), 0))
        .select_from(BotBsDaily)
        .join(Bot, Bot.id == BotBsDaily.bot_id)
        .where(
            BotBsDaily.day >= period_from.date(),
            BotBsDaily.day < period_to.date(),
            # Трафик партнёрских БС-нод (billable=False зафиксировано в момент
            # записи, NPVPN-2044.1) в счёт не идёт — партнёр платит за такой
            # сервер сам.
            BotBsDaily.billable.is_(True),
        )
        .group_by(Bot.username)
    ).all()

    usage: dict[str, dict[str, Any]] = {}

    def row_for(username: str) -> dict[str, Any]:
        return usage.setdefault(
            username,
            {
                "bot_username": username,
                "source_bot_id": None,
                "external_bot": False,
                "rented_hosts": 0,
                "rented_host_remarks": [],
                "regular_rented_hosts": 0,
                "bs_rented_hosts": 0,
                "devices_active": 0,
                "subscriptions_active": 0,
                "bs_bytes": 0,
            },
        )

    for username, source_bot_id, external_bot, count in subscription_rows:
        row_for(username)["source_bot_id"] = source_bot_id
        row_for(username)["external_bot"] = bool(external_bot)
        row_for(username)["subscriptions_active"] = int(count)

    for username, host in rented_rows:
        row = row_for(username)
        row["rented_hosts"] += 1
        row["rented_host_remarks"].append(host.remark)
        row[f"{_rent_bucket(host)}_rented_hosts"] += 1

    for username, count in devices_rows:
        row_for(username)["devices_active"] = int(count or 0)

    for username, used in bs_rows:
        row_for(username)["bs_bytes"] = int(used or 0)

    for row in usage.values():
        row["rented_host_remarks"].sort()

    return [usage[name] for name in sorted(usage)]
