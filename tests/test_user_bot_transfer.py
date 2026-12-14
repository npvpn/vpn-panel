from __future__ import annotations

import importlib.util
import sys
from collections import defaultdict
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

from app import xray
from app.db.base import Base
from app.db.models import Bot, BotSettings, Proxy, ProxyHost, ProxyInbound, User
from app.models.proxy import ProxySettings, ProxyTypes
from app.models.user import UserStatus
from app.subscription.host_candidates import prepare_candidates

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


def test_transfer_keeps_host_assignments_and_uses_target_bot_hosts(db, monkeypatch):
    user = db.query(User).filter_by(username="100_1").one()
    source = user.bot
    target = db.query(Bot).filter_by(username="new_bot").one()
    source_inbound = ProxyInbound(tag="source-inbound")
    target_inbound = ProxyInbound(tag="target-inbound")
    source_host = ProxyHost(remark="Source", address="source.example.test", inbound=source_inbound, bots=[source])
    target_host = ProxyHost(remark="Target", address="target.example.test", inbound=target_inbound, bots=[target])
    disabled_host = ProxyHost(
        remark="Disabled", address="disabled.example.test", inbound=target_inbound, bots=[target], is_disabled=True
    )
    user.proxies.append(Proxy(type=ProxyTypes.VLESS, settings={"id": str(uuid4())}))
    db.add_all([source_host, target_host, disabled_host])
    db.commit()
    inbounds_by_tag = {
        inbound.tag: {"tag": inbound.tag, "network": "tcp", "port": 443, "tls": "tls", "host": [], "sni": []}
        for inbound in (source_inbound, target_inbound)
    }
    monkeypatch.setattr(
        xray,
        "config",
        SimpleNamespace(inbounds_by_protocol={ProxyTypes.VLESS: list(inbounds_by_tag.values())}),
        raising=False,
    )
    hosts_by_tag = defaultdict(list)
    for host in (source_host, target_host, disabled_host):
        hosts_by_tag[host.inbound_tag].append(
            {
                "id": host.id,
                "remark": host.remark,
                "address": [host.address],
                "bot_usernames": host.bot_usernames,
                "is_disabled": host.is_disabled,
                **dict.fromkeys(
                    (
                        "port",
                        "path",
                        "sni",
                        "host",
                        "tls",
                        "alpn",
                        "fingerprint",
                        "allowinsecure",
                        "mux_enable",
                        "fragment_setting",
                        "noise_setting",
                        "random_user_agent",
                        "xhttp_extra",
                    )
                ),
            }
        )

    def subscription_addresses():
        candidates = prepare_candidates(
            user.inbounds,
            {proxy.type: ProxySettings.from_dict(proxy.type, proxy.settings) for proxy in user.proxies},
            defaultdict(str, BOT_USERNAME=user.bot_username),
            inbounds_by_tag=inbounds_by_tag,
            hosts_by_tag=hosts_by_tag,
            is_json=False,
            template_for=lambda _: {},
            panel_bot_count=2,
        )
        return [candidate["address"] for candidate in candidates]

    issued = user.subscription_url
    assert subscription_addresses() == [source_host.address]
    operation = routes.BotUserTransfer(
        operation_id=uuid4(),
        source_username=source.username,
        target_username=target.username,
        users={user.username: True},
    )

    routes.transfer_user_bot(operation, db, SimpleNamespace(username="sudo"))

    assert user.subscription_url == issued
    assert source_host.bot_usernames == ["old_bot"]
    assert target_host.bot_usernames == disabled_host.bot_usernames == ["new_bot"]
    assert subscription_addresses() == [target_host.address]
