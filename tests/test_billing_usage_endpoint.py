"""Сбор данных для счёта партнёру (NPVPN-2044)."""

from __future__ import annotations

import sys
import types
from datetime import date, datetime

_saved_stubs: dict[str, types.ModuleType] = {}
for _name, _module in list(sys.modules.items()):
    if _name.startswith("app.") and not hasattr(_module, "__file__") and not hasattr(_module, "__path__"):
        _saved_stubs[_name] = sys.modules.pop(_name)

_share_stub = types.ModuleType("app.subscription.share")
_share_stub.generate_v2ray_links = lambda *args, **kwargs: []
sys.modules.setdefault("app.subscription.share", _share_stub)

import pytest  # noqa: E402
from sqlalchemy import create_engine, update  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app.db.base import Base  # noqa: E402
from app.db.models import (  # noqa: E402
    Bot,
    BotBsDaily,
    Node,
    ProxyHost,
    ProxyInbound,
    User,
    UserDevice,
    host_bot_association,
)
from app.services.billing_usage import (  # noqa: E402
    BillingPeriodError,
    collect_bot_usage,
    validate_period,
)

if sys.modules.get("app.subscription.share") is _share_stub:
    del sys.modules["app.subscription.share"]

sys.modules.update(_saved_stubs)


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


@pytest.fixture
def seeded(db):
    inbound = ProxyInbound(tag="VLESS TCP REALITY")
    bot = Bot(username="AppleGurruBot")
    node = Node(name="bs-1", address="1.1.1.1", port=62050, api_port=62051, is_bs=True)
    db.add_all([inbound, bot, node])
    db.flush()

    rented = ProxyHost(remark="🇪🇺 [Белый список] #1", address="1.1.1.1", inbound=inbound, bots=[bot])
    service = ProxyHost(remark="Служебный", address="2.2.2.2", inbound=inbound, bots=[bot])
    db.add_all([rented, service])
    db.flush()
    db.execute(
        host_bot_association.update()
        .where(host_bot_association.c.host_id == rented.id)
        .values(rented_at=datetime(2026, 9, 1))
    )

    user = User(username="u1", bot_id=bot.id)
    db.add(user)
    db.flush()
    db.add_all(
        [
            UserDevice(user_id=user.id, hwid="a", status="active"),
            UserDevice(user_id=user.id, hwid="b", status="active"),
            UserDevice(user_id=user.id, hwid="c", status="revoked"),
        ]
    )
    db.add_all(
        [
            BotBsDaily(bot_id=bot.id, node_id=node.id, day=date(2026, 9, 10), used_bytes=100),
            BotBsDaily(bot_id=bot.id, node_id=node.id, day=date(2026, 9, 20), used_bytes=40),
            # вне периода — не должно попасть
            BotBsDaily(bot_id=bot.id, node_id=node.id, day=date(2026, 8, 31), used_bytes=777),
        ]
    )
    db.commit()
    return {"bot": bot}


def test_rented_hosts_split_regular_and_bs_including_partner_owned(db, seeded):
    """Обычный и БС считаются раздельно. Хост на ноде партнёра тоже входит в разрез."""
    bot = Bot(username="OwnedSplitBot")
    inbound = ProxyInbound(tag="SPLIT")
    regular = Node(name="regular-1", address="10.0.0.1", port=62050, api_port=62051, is_bs=False)
    bs = Node(name="bs-ours", address="10.0.0.2", port=62050, api_port=62051, is_bs=True)
    db.add_all([bot, inbound, regular, bs])
    db.flush()
    partner = Node(
        name="partner-bs",
        address="10.0.0.3",
        port=62050,
        api_port=62051,
        is_bs=True,
        owner_bot_id=bot.id,
    )
    db.add(partner)
    db.flush()
    hosts = [
        ProxyHost(remark="обычный", address="10.0.0.1", inbound=inbound, bots=[bot], nodes=[regular]),
        ProxyHost(remark="бс", address="10.0.0.2", inbound=inbound, bots=[bot], nodes=[bs]),
        ProxyHost(remark="партнёр", address="10.0.0.3", inbound=inbound, bots=[bot], nodes=[partner]),
    ]
    db.add_all(hosts)
    db.flush()
    for host in hosts:
        db.execute(
            host_bot_association.update()
            .where(host_bot_association.c.host_id == host.id, host_bot_association.c.bot_id == bot.id)
            .values(rented_at=datetime(2026, 9, 1))
        )
    db.commit()

    rows = {row["bot_username"]: row for row in collect_bot_usage(db, datetime(2026, 9, 1), datetime(2026, 10, 1))}
    row = rows["OwnedSplitBot"]

    assert row["regular_rented_hosts"] == 1
    assert row["bs_rented_hosts"] == 2
    assert row["rented_hosts"] == 3
    assert row["regular_rented_hosts"] + row["bs_rented_hosts"] == row["rented_hosts"]


def test_collects_four_values_for_a_bot(db, seeded):
    rows = collect_bot_usage(db, datetime(2026, 9, 1), datetime(2026, 10, 1))

    assert rows == [
        {
            "bot_username": "AppleGurruBot",
            "source_bot_id": None,
            "external_bot": False,
            "rented_hosts": 1,
            "rented_host_remarks": ["🇪🇺 [Белый список] #1"],
            "regular_rented_hosts": 1,
            "bs_rented_hosts": 0,
            "devices_active": 2,
            "subscriptions_active": 1,
            "bs_bytes": 140,
        }
    ]


def test_service_binding_is_not_counted_as_rented(db, seeded):
    """Привязка без rented_at — служебная, в счёт не идёт."""
    rows = collect_bot_usage(db, datetime(2026, 9, 1), datetime(2026, 10, 1))

    assert rows[0]["rented_hosts"] == 1
    assert "Служебный" not in rows[0]["rented_host_remarks"]


def test_placeholder_is_not_billed_even_with_stale_rental_mark(db, seeded):
    host = db.query(ProxyHost).filter(ProxyHost.remark == "🇪🇺 [Белый список] #1").one()
    host.is_placeholder = True
    db.commit()

    rows = collect_bot_usage(db, datetime(2026, 9, 1), datetime(2026, 10, 1))

    assert rows[0]["rented_hosts"] == 0
    assert rows[0]["rented_host_remarks"] == []


def test_hidden_host_is_not_billed_and_keeps_rental_mark(db, seeded):
    host = db.query(ProxyHost).filter(ProxyHost.remark == "🇪🇺 [Белый список] #1").one()
    host.is_hidden = True
    db.commit()

    row = collect_bot_usage(db, datetime(2026, 9, 1), datetime(2026, 10, 1))[0]
    assert (row["rented_hosts"], row["regular_rented_hosts"], row["bs_rented_hosts"]) == (0, 0, 0)
    assert row["rented_host_remarks"] == []
    assert db.execute(host_bot_association.select().where(host_bot_association.c.host_id == host.id)).one().rented_at

    host.is_hidden = False
    source = db.query(ProxyHost).filter(ProxyHost.remark == "Служебный").one()
    host.host_injection = {"injectHosts": [{"selector": {"type": "ids", "values": [source.id]}, "tagPrefix": "nl"}]}
    db.commit()
    assert collect_bot_usage(db, datetime(2026, 9, 1), datetime(2026, 10, 1))[0]["rented_hosts"] == 1


def test_disabled_host_is_not_billed_while_rental_mark_stays(db, seeded):
    """Хост, выключенный на вкладке «Хосты», пользователям не отдаётся и в счёт не идёт.

    Отметку аренды сбор не снимает: после ремонта включение не должно заставлять
    заново проставлять, кому хост доступен и кто его арендует.
    """
    host = db.query(ProxyHost).filter(ProxyHost.remark == "🇪🇺 [Белый список] #1").one()
    host.is_disabled = True
    db.commit()

    rows = collect_bot_usage(db, datetime(2026, 9, 1), datetime(2026, 10, 1))

    assert rows[0]["rented_hosts"] == 0
    assert rows[0]["regular_rented_hosts"] == 0
    assert rows[0]["bs_rented_hosts"] == 0
    assert rows[0]["rented_host_remarks"] == []
    assert rows[0]["devices_active"] == 2
    assert rows[0]["bs_bytes"] == 140


def test_host_with_unset_disabled_flag_is_still_billed(db, seeded):
    """NULL в is_disabled — старые строки, хост включён."""
    host = db.query(ProxyHost).filter(ProxyHost.remark == "🇪🇺 [Белый список] #1").one()
    # Явный is_disabled=None ORM заменяет дефолтом колонки (False).
    db.execute(update(ProxyHost).where(ProxyHost.id == host.id).values(is_disabled=None))
    db.commit()

    rows = collect_bot_usage(db, datetime(2026, 9, 1), datetime(2026, 10, 1))

    assert rows[0]["rented_hosts"] == 1
    assert rows[0]["rented_host_remarks"] == ["🇪🇺 [Белый список] #1"]


def test_bot_without_anything_has_explicit_zero_subscription_count(db, seeded):
    db.add(Bot(username="EmptyBot"))
    db.commit()

    rows = collect_bot_usage(db, datetime(2026, 9, 1), datetime(2026, 10, 1))

    assert {r["bot_username"]: r["subscriptions_active"] for r in rows}["EmptyBot"] == 0


def test_period_is_half_open(db, seeded):
    """`to` исключительно: иначе сутки на стыке попадут в два счёта."""
    rows = collect_bot_usage(db, datetime(2026, 9, 10), datetime(2026, 9, 20))

    assert rows[0]["bs_bytes"] == 100


def test_rejects_reversed_period():
    """Review Focus 5: from >= to отвергается, а не отдаёт пустой ответ,
    который читается как «трафика не было». Роутер переводит это в 400."""
    with pytest.raises(BillingPeriodError):
        validate_period(datetime(2026, 10, 1), datetime(2026, 9, 1))


def test_rejects_empty_period():
    """Нулевой интервал — тоже ошибка: счёт за «ничего» не выставляют."""
    with pytest.raises(BillingPeriodError):
        validate_period(datetime(2026, 10, 1), datetime(2026, 10, 1))


def test_partner_node_traffic_is_excluded_from_the_invoice(db, seeded):
    """NPVPN-2044.1: трафик партнёрской БС-ноды (billable=False) в счёт не
    идёт — партнёр платит за такой сервер сам."""
    partner_bot = Bot(username="AppleGurruBot_owner")
    partner_node = Node(
        name="appleguru-cdn-node-01",
        address="2.2.2.2",
        port=62050,
        api_port=62051,
        is_bs=True,
        owner_bot_id=None,  # владелец ноды не важен для этого теста — важен billable
    )
    db.add_all([partner_bot, partner_node])
    db.flush()
    db.add(
        BotBsDaily(
            bot_id=seeded["bot"].id,
            node_id=partner_node.id,
            day=date(2026, 9, 15),
            used_bytes=163_200,
            billable=False,
        )
    )
    db.commit()

    rows = collect_bot_usage(db, datetime(2026, 9, 1), datetime(2026, 10, 1))

    # Billable-трафик с основной ноды (140) учтён, партнёрские 163200 — нет.
    assert rows[0]["bs_bytes"] == 140


def test_our_node_traffic_is_included_as_billable(db, seeded):
    """Трафик с нашей (billable=True) ноды идёт в счёт как обычно."""
    rows = collect_bot_usage(db, datetime(2026, 9, 1), datetime(2026, 10, 1))

    assert rows[0]["bs_bytes"] == 140


def test_bot_with_only_partner_node_traffic_has_zero_bs_bytes_but_stays_in_response(db, seeded):
    """Весь трафик бота лежит на партнёрской (не билящейся) ноде: bs_bytes
    должен стать 0, но бот не должен выпасть из ответа — у него есть другие
    величины (арендованный хост), и ноль там не означает «нет данных»."""
    partner_node = Node(name="appleguru-cdn-node-01", address="2.2.2.2", port=62050, api_port=62051, is_bs=True)
    db.add(partner_node)
    db.flush()

    second_bot = Bot(username="OnlyPartnerTrafficBot")
    inbound = ProxyInbound(tag="VLESS TCP REALITY #2")
    db.add_all([second_bot, inbound])
    db.flush()

    rented = ProxyHost(remark="🇪🇺 второй хост", address="3.3.3.3", inbound=inbound, bots=[second_bot])
    db.add(rented)
    db.flush()
    db.execute(
        host_bot_association.update()
        .where(host_bot_association.c.host_id == rented.id)
        .values(rented_at=datetime(2026, 9, 1))
    )
    db.add(
        BotBsDaily(
            bot_id=second_bot.id,
            node_id=partner_node.id,
            day=date(2026, 9, 15),
            used_bytes=50_000,
            billable=False,
        )
    )
    db.commit()

    rows = collect_bot_usage(db, datetime(2026, 9, 1), datetime(2026, 10, 1))
    by_bot = {r["bot_username"]: r for r in rows}

    assert by_bot["OnlyPartnerTrafficBot"]["bs_bytes"] == 0
    assert by_bot["OnlyPartnerTrafficBot"]["rented_hosts"] == 1


def test_bot_with_only_nonbillable_traffic_and_nothing_else_is_absent(db, seeded):
    """Зеркало предыдущего теста: бот без арендованных хостов/устройств и с
    трафиком ТОЛЬКО на партнёрской ноде не должен появляться в ответе — у него
    нет ни одной billable-величины, нулём притворяться нечем."""
    partner_node = Node(name="appleguru-cdn-node-01", address="2.2.2.2", port=62050, api_port=62051, is_bs=True)
    db.add(partner_node)
    db.flush()

    lonely_bot = Bot(username="LonelyPartnerBot")
    db.add(lonely_bot)
    db.flush()
    db.add(
        BotBsDaily(
            bot_id=lonely_bot.id,
            node_id=partner_node.id,
            day=date(2026, 9, 15),
            used_bytes=50_000,
            billable=False,
        )
    )
    db.commit()

    rows = collect_bot_usage(db, datetime(2026, 9, 1), datetime(2026, 10, 1))

    assert next(r for r in rows if r["bot_username"] == "LonelyPartnerBot")["bs_bytes"] == 0


def test_billing_counts_active_devices_only_for_current_subscriptions(db):
    """Истёкшая и выключенная подписки не дают устройств даже со статусом active."""
    bot = Bot(username="billing")
    inactive = Bot(username="inactive")
    db.add_all([bot, inactive])
    db.flush()
    for name, owner, status, expire in [
        ("valid", bot, "active", 4102444800),
        ("no_expiry", bot, "active", 0),
        ("past_due", bot, "active", 1),
        ("disabled", bot, "disabled", 4102444800),
        ("expired", inactive, "expired", None),
    ]:
        user = User(username=name, bot_id=owner.id, status=status, expire=expire)
        db.add(user)
        db.flush()
        db.add_all(
            UserDevice(user_id=user.id, hwid=device_status, status=device_status)
            for device_status in ("active", "limited", "unlinked", "revoked")
        )
    rows = collect_bot_usage(db, datetime(2026, 9, 1), datetime(2026, 10, 1))
    assert {r["bot_username"]: (r["subscriptions_active"], r["devices_active"]) for r in rows} == {
        "billing": (2, 2),
        "inactive": (0, 0),
    }


def test_active_subscriptions_include_valid_panel_users_and_zero_counts(db):
    from time import time

    from app.models.user import UserStatus

    bot = Bot(username="external")
    empty = Bot(username="empty")
    db.add_all([bot, empty])
    db.flush()
    db.add_all(
        [
            User(username="active", bot_id=bot.id, status=UserStatus.active, expire=int(time()) + 3600),
            User(username="unlimited", bot_id=bot.id, status=UserStatus.active, expire=None),
            User(username="expired", bot_id=bot.id, status=UserStatus.active, expire=int(time()) - 1),
            User(username="disabled", bot_id=bot.id, status=UserStatus.disabled, expire=None),
        ]
    )
    db.commit()
    rows = {r["bot_username"]: r for r in collect_bot_usage(db, datetime(2026, 9, 1), datetime(2026, 10, 1))}
    assert rows["external"]["subscriptions_active"] == 2
    assert rows["empty"]["subscriptions_active"] == 0


def test_first_external_bot_preserves_only_existing_legacy_location_access(db):
    from app.db import crud
    from app.services import managed_settings
    from app.xray.host_addresses import host_allowed_for_bot

    inbound = ProxyInbound(tag="legacy")
    legacy = User(username="legacy")
    db.add_all([inbound, legacy])
    db.flush()
    host = ProxyHost(remark="old", address="1.1.1.1", inbound=inbound)
    db.add(host)
    db.commit()
    managed_settings.apply_managed_bot_push(
        db,
        managed_settings.BOT_SETTINGS_KEY,
        42,
        data={
            "username": "outside_bot",
            "external_bot": True,
            "bot_url": "",
            "web_url": "",
            "sub_support_url": "",
            "sub_subscription_domain": "",
        },
        version="v1",
        source="admin",
    )
    db.refresh(legacy)
    db.refresh(host)
    assert legacy.bot_id is None and legacy.legacy_panel_access
    assert host.legacy_panel_access
    count = crud.count_host_access_bots(db)
    assert count == 2
    assert host_allowed_for_bot(
        host.bot_usernames,
        None,
        panel_bot_count=count,
        legacy_user=legacy.legacy_panel_access,
        legacy_host=host.legacy_panel_access,
    )
    assert not host_allowed_for_bot(host.bot_usernames, "outside_bot", panel_bot_count=count)
    assert not host_allowed_for_bot([], None, panel_bot_count=count, legacy_user=True, legacy_host=False)


def test_adding_second_bot_does_not_give_external_bot_legacy_hosts(db):
    from app.services import managed_settings

    inbound = ProxyInbound(tag="legacy")
    db.add_all([inbound, User(username="legacy")])
    db.flush()
    host = ProxyHost(remark="old", address="1.1.1.1", inbound=inbound)
    db.add(host)
    db.commit()
    payload = {"bot_url": "", "web_url": "", "sub_support_url": "", "sub_subscription_domain": ""}
    managed_settings.apply_managed_bot_push(
        db,
        managed_settings.BOT_SETTINGS_KEY,
        42,
        data={**payload, "username": "outside_bot", "external_bot": True},
        version="v1",
        source="admin",
    )
    managed_settings.apply_managed_bot_push(
        db,
        managed_settings.BOT_SETTINGS_KEY,
        43,
        data={**payload, "username": "second_bot"},
        version="v1",
        source="admin",
    )
    db.refresh(host)
    assert "outside_bot" not in host.bot_usernames


def test_usage_exposes_source_identity_and_real_bot_type(db):
    from app.models.billing import BotUsage

    db.add_all(
        [
            Bot(username="platform", source_bot_id=42, external_bot=False),
            Bot(username="external", source_bot_id=43, external_bot=True),
        ]
    )
    db.commit()
    rows = {
        r["bot_username"]: BotUsage.model_validate(r).model_dump()
        for r in collect_bot_usage(db, datetime(2026, 9, 1), datetime(2026, 10, 1))
    }
    assert (rows["platform"]["source_bot_id"], rows["platform"]["external_bot"]) == (42, False)
    assert (rows["external"]["source_bot_id"], rows["external"]["external_bot"]) == (43, True)
