"""Вебхук tblocker и срок, пока локация в подписке остаётся заглушкой."""

from __future__ import annotations

import importlib.util
import sys
import types
from datetime import datetime, timedelta
from pathlib import Path

_share_stub = types.ModuleType("app.subscription.share")
_share_stub.generate_v2ray_links = lambda *_args, **_kwargs: []
sys.modules.setdefault("app.subscription.share", _share_stub)

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.db import get_db
from app.db.base import Base
from app.db.models import Node, TorrentUserBlock, User
from app.services.torrent_block import (
    active_blocked_node_ids,
    apply_torrent_event,
    normalize_ip,
    parse_log_email,
)
from app.subscription.torrent_context import TorrentContext
from app.subscription.torrent_context_builder import build_torrent_context

if sys.modules.get("app.subscription.share") is _share_stub:
    del sys.modules["app.subscription.share"]


def test_email_keeps_username_after_the_first_dot():
    assert parse_log_email("15.8691193104_478") == (15, "8691193104_478")
    assert parse_log_email(" 7.user.name ") == (7, "user.name")
    assert parse_log_email("username") is None


def test_ipv4_mapped_address_matches_panel_node_address():
    assert normalize_ip("::ffff:192.0.2.10") == normalize_ip("192.0.2.10")


def test_host_is_affected_when_any_of_its_nodes_is_blocked():
    context = TorrentContext(frozenset({2}), "торрент")
    assert context.affects({"node_ids": [1, 2]})
    assert not context.affects({"node_ids": [1]})
    assert not TorrentContext.empty().affects({"node_ids": [2]})


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(User(username="alice"))
        session.add(Node(name="edge", address="192.0.2.10", port=62050, api_port=62051))
        session.add(Node(name="other", address="192.0.2.11", port=62050, api_port=62051))
        session.commit()
        yield session
    engine.dispose()


def test_block_then_unblock_and_expiry(db):
    now = datetime(2026, 11, 27, 4, 0, 0)
    user_id = db.query(User.id).filter(User.username == "alice").scalar()
    node_id = db.query(Node.id).filter(Node.address == "192.0.2.10").scalar()
    apply_torrent_event(
        db,
        source_ip="192.0.2.10",
        identity=f"{user_id}.alice",
        action="block",
        duration_minutes=10,
        now=now,
    )
    assert active_blocked_node_ids(db, user_id, now) == {node_id}
    row = db.query(TorrentUserBlock).one()
    assert row.blocked_until == now + timedelta(minutes=10)
    assert active_blocked_node_ids(db, user_id, now + timedelta(minutes=10)) == set()

    apply_torrent_event(
        db,
        source_ip="::ffff:192.0.2.10",
        identity=f"{user_id}.alice",
        action="unblock",
        duration_minutes=10,
        now=now,
    )
    assert db.query(TorrentUserBlock).count() == 0


def test_subscription_reads_the_block_until_it_expires(db):
    """Подписка берёт активные ноды из таблицы и имя заглушки из настройки."""
    now = datetime(2026, 11, 27, 4, 0, 0)
    user_id = db.query(User.id).filter(User.username == "alice").scalar()
    node_id = db.query(Node.id).filter(Node.address == "192.0.2.10").scalar()
    apply_torrent_event(
        db,
        source_ip="192.0.2.10",
        identity=f"{user_id}.alice",
        action="block",
        duration_minutes=10,
        now=now,
    )
    settings = {"sub_torrent_block_server_text": ["Заблокировано из-за торрента"]}

    context = build_torrent_context(db, user_id, is_revoked=False, is_expired=False, bot_settings=settings, now=now)
    assert context.blocked_node_ids == frozenset({node_id})
    assert context.stub_text == "Заблокировано из-за торрента"

    revoked = build_torrent_context(db, user_id, is_revoked=True, is_expired=False, bot_settings=settings, now=now)
    expired = build_torrent_context(db, user_id, is_revoked=False, is_expired=True, bot_settings=settings, now=now)
    assert revoked == TorrentContext.empty()
    assert expired == TorrentContext.empty()

    ended = build_torrent_context(
        db,
        user_id,
        is_revoked=False,
        is_expired=False,
        bot_settings=settings,
        now=now + timedelta(minutes=10),
    )
    assert ended.blocked_node_ids == frozenset()
    assert ended.stub_text == ""


def test_unknown_node_and_user_are_rejected(db):
    from app.services.torrent_block import TorrentBlockRejected

    now = datetime(2026, 11, 27, 4, 0, 0)
    with pytest.raises(TorrentBlockRejected) as unknown_node:
        apply_torrent_event(
            db,
            source_ip="198.51.100.9",
            identity="1.alice",
            action="block",
            duration_minutes=10,
            now=now,
        )
    assert unknown_node.value.status_code == 404

    with pytest.raises(TorrentBlockRejected) as unknown_user:
        apply_torrent_event(
            db,
            source_ip="192.0.2.10",
            identity="1.bob",
            action="block",
            duration_minutes=10,
            now=now,
        )
    assert unknown_user.value.status_code == 404


@pytest.fixture
def client(db, monkeypatch):
    path = Path(__file__).parents[1] / "app/routers/torrent_block.py"
    spec = importlib.util.spec_from_file_location("torrent_block_router_under_test", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "TORRENT_WEBHOOK_TOKEN", "secret-token")
    app = FastAPI()
    app.include_router(module.router)
    app.dependency_overrides[get_db] = lambda: db
    with TestClient(app) as http:
        yield http


def test_webhook_requires_the_configured_token(client, db):
    user_id = db.query(User.id).filter(User.username == "alice").scalar()
    body = {"username": f"{user_id}.alice", "action": "block", "duration": 10, "ip": "203.0.113.5", "server": "edge"}
    assert client.post("/api/torrent-block", json=body).status_code == 401
    response = client.post(
        "/api/torrent-block",
        json=body,
        headers={"Authorization": "Bearer secret-token", "X-Forwarded-For": "192.0.2.10"},
    )
    assert response.status_code == 200
    assert db.query(TorrentUserBlock).count() == 1


def test_wrong_bearer_of_the_same_length_writes_nothing(client, db):
    """Чужой секрет той же длины не проходит compare_digest и не пишет строку."""
    user_id = db.query(User.id).filter(User.username == "alice").scalar()
    body = {"username": f"{user_id}.alice", "action": "block", "duration": 10}
    response = client.post(
        "/api/torrent-block",
        json=body,
        headers={"Authorization": "Bearer other-secret", "X-Forwarded-For": "192.0.2.10"},
    )
    assert response.status_code == 401
    assert db.query(TorrentUserBlock).count() == 0


def test_empty_webhook_token_closes_the_route(client, db, monkeypatch):
    """Пустой TORRENT_WEBHOOK_TOKEN отвечает 503 и не пишет строку."""
    module = sys.modules["torrent_block_router_under_test"]
    monkeypatch.setattr(module, "TORRENT_WEBHOOK_TOKEN", "")
    user_id = db.query(User.id).filter(User.username == "alice").scalar()
    response = client.post(
        "/api/torrent-block",
        json={"username": f"{user_id}.alice", "action": "block", "duration": 10},
        headers={"Authorization": "Bearer secret-token", "X-Forwarded-For": "192.0.2.10"},
    )
    assert response.status_code == 503
    assert db.query(TorrentUserBlock).count() == 0


def test_location_event_repeat_release_and_replay(db):
    from app.db.models import ProxyHost, TorrentRestriction
    from app.services.torrent_events import ingest, release
    from app.services.torrent_projection import project

    db.add(ProxyHost(id=3, remark="NL", address="edge", inbound_tag="entry", nodes=[db.get(Node, 1)]))
    db.commit()
    now = datetime(2026, 12, 15)
    event = dict(
        generation=project(db, 1, {}),
        email="1.alice",
        inbound_tag="entry",
        event_id="bded4751-e117-4188-bb47-6328a928fb5a",
        outbound_tag="TORRENT",
        observed_at=1797292800,
    )
    assert ingest(db, 1, event, now, 60) == "pending"
    db.commit()
    row = db.get(TorrentRestriction, (1, 3))
    assert row.blocked_until == now + timedelta(hours=1)
    assert ingest(db, 1, event, now + timedelta(minutes=1), 60) == "duplicate"
    release(row, now + timedelta(minutes=2))
    db.commit()
    assert (
        ingest(db, 1, {**event, "event_id": "246d929a-7aa4-476d-a4b1-10cd97c5bd14"}, now + timedelta(minutes=3), 60)
        == "stale"
    )
    assert row.blocked_until == now + timedelta(minutes=2)


def test_restriction_filters_only_affected_tag_and_host(db):
    from app.db.models import ProxyHost

    db.add(ProxyHost(id=3, remark="NL", address="edge", inbound_tag="NL", nodes=[db.get(Node, 1)]))
    from app.db.models import TorrentRestriction
    from app.services.torrent_projection import exclusions
    from app.xray.node_config import restrict_inbounds

    now = datetime.now()
    db.add(
        TorrentRestriction(
            user_id=1,
            host_id=3,
            revision=1,
            state="pending",
            reason="BOTNET",
            blocked_until=now + timedelta(days=1),
            targets=[[1, "NL"]],
        )
    )
    db.commit()
    ctx = build_torrent_context(db, 1, is_revoked=False, is_expired=False, bot_settings={}, now=now)
    assert ctx.affects({"id": 3}) and not ctx.affects({"id": 4, "node_ids": [1]})
    cfg = {
        "inbounds": [
            {"tag": tag, "settings": {"clients": [{"email": "1.alice"}, {"email": "11.bob"}]}} for tag in ("NL", "DE")
        ]
    }
    copy = restrict_inbounds(cfg, exclusions(db, 1))
    assert [len(i["settings"]["clients"]) for i in copy["inbounds"]] == [1, 2]
    assert len(cfg["inbounds"][0]["settings"]["clients"]) == 2


def test_enforcement_retries_and_respects_revoked_account(db, monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace

    from app import xray
    from app.db.models import ProxyHost, TorrentRestriction
    from app.services.torrent_enforcement import reconcile

    now = datetime.now()
    db.add(ProxyHost(id=3, remark="NL", address="edge", inbound_tag="entry", nodes=[db.get(Node, 1)]))
    row = TorrentRestriction(
        user_id=1,
        host_id=3,
        revision=1,
        state="pending",
        reason="BOTNET",
        blocked_until=now + timedelta(days=1),
        targets=[[1, "entry"]],
    )
    db.add(row)
    db.commit()

    @contextmanager
    def session():
        yield db

    calls = []
    monkeypatch.setattr(xray, "nodes", {}, raising=False)
    reconcile(session, now)
    assert row.state == "pending"
    api = SimpleNamespace(remove_inbound_user=lambda **kw: calls.append(kw))
    xray.nodes[1] = SimpleNamespace(api=api, inbound_tags={"entry"})
    reconcile(session, now)
    assert row.state == "partial" and calls[0]["email"] == "1.alice"
    row.state = "pending"
    db.commit()
    calls.clear()
    results = iter([2, 0])

    def request(session_id, path, **params):
        if path == "/":
            return {"capabilities": {"torrent_disconnect": 1}}
        assert session_id == "session" and path == "/torrent-disconnect"
        if "instance" not in params:
            return {"instance": "live"}
        assert calls[-1]["email"] == params["email"] == "1.alice"
        assert params["instance"] == "live" and params["inbound_tag"] == "entry"
        closed = next(results)
        return dict(closed=closed, remaining=0, partial=bool(closed))

    xray.nodes[1]._session_id = "session"
    xray.nodes[1].pilot_request = request
    reconcile(session, now)
    assert row.state == "verify_partial"
    reconcile(session, now)
    assert row.state == "applied"
    db.get(User, 1).status = "disabled"
    db.commit()
    reconcile(session, now + timedelta(days=2))
    assert row.state == "released"


def test_delivery_ack_only_after_commit(db):
    from contextlib import contextmanager

    from app.db.models import TorrentEvent
    from app.services.torrent_delivery import receive

    _enable_torrent(db)
    now = datetime.now()
    event = dict(
        generation="old",
        email=None,
        inbound_tag="entry",
        event_id="bded4751-e117-4188-bb47-6328a928fb5a",
        outbound_tag="TORRENT",
        observed_at=1797292800,
    )

    @contextmanager
    def session():
        yield db

    calls = []

    def request(path, **kw):
        if kw.get("ack"):
            assert not db.in_transaction()
            assert db.get(TorrentEvent, (1, event["event_id"])).result == "stale"
            calls.append(kw["ack"])
        return dict(events=[event], generation="old")

    receive(session, 1, request, now)
    assert calls == [[event["event_id"]]]


def test_reassigned_tag_only_follows_location(db):
    from app.db.models import ProxyHost, TorrentRestriction
    from app.services.torrent_projection import exclusions

    db.add_all(
        [
            ProxyHost(id=i, remark=tag, address="edge", inbound_tag=tag, nodes=[db.get(Node, 1)])
            for i, tag in [(3, "new"), (4, "old")]
        ]
    )
    db.add(
        TorrentRestriction(
            user_id=1,
            host_id=3,
            revision=1,
            state="applied",
            reason="TORRENT",
            blocked_until=datetime.now() + timedelta(days=2),
            targets=[[1, "old"]],
        )
    )
    db.commit()
    assert exclusions(db, 1) == {"new": [1]}


def test_revoke_during_release_reconciles_again(db, monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace

    from app import xray
    from app.db.models import ProxyHost, TorrentRestriction
    from app.services.torrent_enforcement import reconcile
    from app.xray import operations

    now = datetime.now()
    db.add(ProxyHost(id=3, remark="NL", address="edge", inbound_tag="entry", nodes=[db.get(Node, 1)]))
    db.add(
        TorrentRestriction(
            user_id=1,
            host_id=3,
            revision=1,
            state="pending",
            reason="BOTNET",
            blocked_until=now,
            targets=[[1, "entry"]],
        )
    )
    db.commit()

    @contextmanager
    def session():
        yield db

    calls = []

    def add(**kw):
        db.get(User, 1).status = "disabled"
        db.commit()
        calls.append("stale add")

    api = SimpleNamespace(remove_inbound_user=lambda **kw: calls.append("remove"), add_inbound_user=add)
    monkeypatch.setattr(
        operations,
        "user_projection",
        lambda u: SimpleNamespace(email="1.alice", accounts={"entry": "key"} if u.status == "active" else {}),
    )
    monkeypatch.setattr(xray, "nodes", {1: SimpleNamespace(api=api)}, raising=False)
    reconcile(session, now)
    assert calls == ["remove", "stale add", "remove"]


def test_no_ack_when_commit_fails(db, monkeypatch):
    from contextlib import nullcontext

    import pytest

    from app.services.torrent_delivery import receive

    def fail():
        raise RuntimeError("commit failed")

    monkeypatch.setattr(db, "commit", fail)

    def request(path, **kw):
        assert not kw
        return dict(
            events=[
                dict(
                    event_id="bded4751-e117-4188-bb47-6328a928fb5a",
                    observed_at=1,
                    outbound_tag="TORRENT",
                    generation="old",
                )
            ]
        )

    with pytest.raises(RuntimeError, match="commit failed"):
        receive(lambda: nullcontext(db), 1, request, datetime.now())


def test_paused_events_do_not_apply_on_reenable(db):
    from app.services.torrent_events import ingest

    event = dict(
        event_id="bded4751-e117-4188-bb47-6328a928fb5a", observed_at=100, outbound_tag="TORRENT", generation="old"
    )
    assert ingest(db, 1, event, datetime.now(), 60, enabled_since=110) == "ignored"


def test_sudo_release_checks_revision_and_legacy_block_is_suppressed(client, db, monkeypatch):
    from app.db.models import ProxyHost, TorrentRestriction
    from app.models.admin import Admin
    from app.models.settings import PanelSettingsPayload
    from app.services.panel_settings import save_panel_settings

    save_panel_settings(db, PanelSettingsPayload(torrent_enabled=True))
    response = client.post(
        "/api/torrent-block",
        json={"username": "1.alice", "action": "block", "duration": 10},
        headers={"Authorization": "Bearer secret-token", "X-Forwarded-For": "192.0.2.10"},
    )
    assert response.status_code == 200 and db.query(TorrentUserBlock).count() == 0
    db.add(ProxyHost(id=3, remark="NL", address="edge", inbound_tag="entry", nodes=[db.get(Node, 1)]))
    db.add(
        TorrentRestriction(
            user_id=1,
            host_id=3,
            reason="TORRENT",
            revision=1,
            targets=[[1, "entry"]],
            state="applied",
            blocked_until=datetime.now() + timedelta(days=2),
        )
    )
    db.commit()
    path = "/api/torrent-restrictions/1/3/1/release"
    monkeypatch.setattr(Admin, "get_admin", lambda token, db: Admin(username="operator", is_sudo=token == "sudo"))
    client.headers.update({"Authorization": "Bearer limited"})
    assert client.get("/api/torrent-restrictions").status_code == 403
    assert client.post(path).status_code == 403
    client.headers.update({"Authorization": "Bearer sudo"})
    assert client.get("/api/torrent-restrictions").json()[0]["location"] == "NL"
    import time

    row = db.get(TorrentRestriction, (1, 3))
    row.disconnect_until = int(time.time()) + 5
    db.commit()
    assert client.post(path).status_code == 409
    row.disconnect_until = int(time.time()) - 1
    db.commit()
    assert client.post(path).status_code == 200
    assert client.post(path).status_code == 409
    assert db.get(TorrentRestriction, (1, 3)).state == "pending"


def test_disconnect_retries_mixed_nodes_and_continues_after_timeout(db, monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace

    from app import xray
    from app.db.models import ProxyHost, TorrentRestriction
    from app.services.torrent_enforcement import reconcile

    now = datetime.now()
    db.add(ProxyHost(id=3, remark="NL", address="edge", inbound_tag="entry", nodes=db.query(Node).all()))
    row = TorrentRestriction(
        user_id=1,
        host_id=3,
        reason="TORRENT",
        revision=1,
        state="pending",
        blocked_until=now + timedelta(days=1),
        targets=[[1, "entry"], [2, "entry"]],
    )
    db.add(row)
    db.commit()

    @contextmanager
    def session():
        yield db

    calls = []

    first = {"one", "two"}

    def request(session_id, path, **params):
        if path == "/" and session_id in first:
            first.remove(session_id)
            if session_id == "one":
                calls.append("offline")
                raise TimeoutError
            return {}
        if path == "/":
            return {"capabilities": {"torrent_disconnect": 1}}
        if "instance" not in params:
            return {"instance": "identity"}
        assert row.disconnect_until >= params["deadline"]
        calls.append(session_id)
        if session_id == "one" and calls.count("one") == 1:
            raise TimeoutError
        return dict(closed=0, remaining=0, partial=False)

    api = SimpleNamespace(remove_inbound_user=lambda **kw: None)
    monkeypatch.setattr(
        xray,
        "nodes",
        {
            idx: SimpleNamespace(api=api, _session_id=name, pilot_request=request)
            for idx, name in enumerate(("one", "two"), 1)
        },
        raising=False,
    )
    reconcile(session, now)
    assert row.state == "retry"
    reconcile(session, now)
    assert row.state == "retry" and calls[-2:] == ["one", "two"]
    reconcile(session, now)
    assert row.state == "verifying"
    reconcile(session, now)
    assert row.state == "applied"

    row.state = "pending"
    db.commit()
    missing = xray.nodes.pop(1)
    calls.clear()
    reconcile(session, now)
    assert row.state == "pending" and calls == ["two"]
    xray.nodes[1] = missing

    def fail_remove(**kw):
        raise TimeoutError

    missing.api = SimpleNamespace(remove_inbound_user=fail_remove)
    reconcile(session, now)
    assert row.state == "pending" and calls == ["two", "two"]


def test_active_repeat_is_informational_and_does_not_extend(db, monkeypatch):
    from contextlib import contextmanager
    from unittest.mock import Mock
    from uuid import uuid4

    from app.db.models import ProxyHost, TorrentEvent, TorrentRestriction
    from app.services import torrent_delivery
    from app.services.torrent_projection import project

    db.add(ProxyHost(id=3, remark="NL", address="edge", inbound_tag="entry", nodes=[db.get(Node, 1)]))
    db.commit()
    _enable_torrent(db)
    now = datetime(2026, 12, 15)
    event = dict(
        generation=project(db, 1, {}),
        email="1.alice",
        inbound_tag="entry",
        event_id=str(uuid4()),
        outbound_tag="TORRENT",
        observed_at=1797292800,
    )
    repeat = dict(event, event_id=str(uuid4()), observed_at=1797292804)
    stale = dict(event, event_id=str(uuid4()), generation="old")
    log = Mock()
    monkeypatch.setattr(torrent_delivery, "logger", log)

    @contextmanager
    def session():
        yield db

    def request(path, **params):
        return dict(events=[event, repeat, stale])

    torrent_delivery.receive(session, 1, request, now + timedelta(seconds=7))
    assert db.get(TorrentEvent, (1, repeat["event_id"])).result == "already_blocked"
    row = db.get(TorrentRestriction, (1, 3))
    assert row.blocked_until == now + timedelta(minutes=3) and row.revision == 1
    assert "already_blocked" in str(log.info.call_args_list)
    assert log.warning.call_count == 1 and "stale" in str(log.warning.call_args)


def test_burst_commits_once_before_ack_and_preserves_release_boundary(db, monkeypatch):
    """Даже при выключенном autoflush первое срабатывание одно, после снятия возможен новый бан."""
    from contextlib import nullcontext
    from unittest.mock import Mock
    from uuid import uuid4

    from app.db.models import ProxyHost, TorrentEvent, TorrentRestriction
    from app.services import torrent_delivery, torrent_events
    from app.services.torrent_projection import project

    db.add(ProxyHost(id=3, remark="NL", address="edge", inbound_tag="entry", nodes=[db.get(Node, 1)]))
    db.commit()
    db.autoflush = False
    _enable_torrent(db)
    now = datetime(2026, 12, 15)
    event = dict(
        generation=project(db, 1, {}),
        email="1.alice",
        inbound_tag="entry",
        outbound_tag="TORRENT",
        observed_at=1797292800,
    )
    events = [dict(event, event_id=str(uuid4())) for _ in range(100)]
    calls = []
    commit = Mock(wraps=db.commit)
    monkeypatch.setattr(db, "commit", commit)
    topo = Mock(wraps=torrent_events.topology)
    monkeypatch.setattr(torrent_events, "topology", topo)
    log = Mock()
    monkeypatch.setattr(torrent_delivery, "logger", log)

    def request(path, **params):
        if params:
            assert not db.in_transaction()
            calls.append(params["ack"])
        return dict(events=events)

    torrent_delivery.receive(lambda: nullcontext(db), 1, request, now)
    assert commit.call_count == topo.call_count == 1
    assert calls == [[e["event_id"] for e in events]]
    assert db.query(TorrentEvent).filter_by(result="already_blocked").count() == 99
    assert log.info.call_count <= 2
    row = db.get(TorrentRestriction, (1, 3))
    torrent_events.release(row, now + timedelta(seconds=2))
    db.commit()
    burst = dict(event, event_id=str(uuid4()), last_at=1797292804, detections=8)
    assert torrent_events.ingest(db, 1, burst, now + timedelta(seconds=5), 3) == "pending"
    db.commit()
    assert row.blocked_until == now + timedelta(seconds=184)


def test_mixed_delivery_isolates_users_locations_and_replayed_ids(db):
    from uuid import uuid4

    from app.db.models import ProxyHost, TorrentEvent, TorrentRestriction
    from app.services.torrent_events import ingest_batch
    from app.services.torrent_projection import project

    db.add(User(id=2, username="bob"))
    for host, tag in [(3, "nl"), (4, "de")]:
        db.add(ProxyHost(id=host, remark=tag, address="edge", inbound_tag=tag, nodes=[db.get(Node, 1)]))
    db.commit()
    generation = project(db, 1, {})
    now = datetime(2026, 12, 15)
    event = dict(
        generation=generation,
        email="1.alice",
        inbound_tag="nl",
        outbound_tag="TORRENT",
        observed_at=1797292800,
        event_id=str(uuid4()),
        last_at=1797292804,
        detections=217,
    )
    events = [
        event,
        dict(event, event_id=str(uuid4()), email="2.bob"),
        dict(event, event_id=str(uuid4()), inbound_tag="de", outbound_tag="BOTNET"),
        event,
    ]
    assert ingest_batch(db, 1, events, now + timedelta(seconds=5), 3) == [
        ("pending", 1, 3),
        ("pending", 2, 3),
        ("pending", 1, 4),
        ("duplicate", None, None),
    ]
    db.commit()
    assert {r[0] for r in ingest_batch(db, 1, events, now + timedelta(seconds=6), 3)} == {"duplicate"}
    assert db.query(TorrentEvent).count() == 3
    rows = db.query(TorrentRestriction).all()
    assert {(r.user_id, r.host_id, r.reason) for r in rows} == {(1, 3, "TORRENT"), (1, 4, "BOTNET"), (2, 3, "TORRENT")}
    assert all(r.blocked_until == now + timedelta(minutes=3) and r.revision == 1 for r in rows)


def _enable_torrent(db, minutes=3):
    from app.db.models import GlobalSetting
    from app.models.settings import PANEL_SETTINGS_KEY

    db.add(GlobalSetting(key=PANEL_SETTINGS_KEY, data={"torrent_enabled": True, "torrent_minutes": minutes}))
    db.commit()


def test_disable_during_fetch_prevents_new_restrictions(db):
    from contextlib import nullcontext
    from uuid import uuid4

    from app.db.models import GlobalSetting, ProxyHost, TorrentRestriction
    from app.models.settings import PANEL_SETTINGS_KEY
    from app.services.torrent_delivery import receive
    from app.services.torrent_projection import project

    db.add(ProxyHost(id=3, remark="NL", address="edge", inbound_tag="entry", nodes=[db.get(Node, 1)]))
    _enable_torrent(db)
    event = dict(
        event_id=str(uuid4()),
        generation=project(db, 1, {}),
        email="1.alice",
        inbound_tag="entry",
        outbound_tag="TORRENT",
        observed_at=1797292800,
    )

    def request(path, **kw):
        if not kw:
            db.query(GlobalSetting).filter_by(key=PANEL_SETTINGS_KEY).one().data = {"torrent_enabled": False}
            db.commit()
        return dict(events=[event])

    receive(lambda: nullcontext(db), 1, request, datetime(2026, 12, 15))
    assert db.query(TorrentRestriction).count() == 0


def test_new_ban_keeps_unfinished_previous_targets(db):
    from uuid import uuid4

    from app.db.models import ProxyHost, TorrentRestriction
    from app.services.torrent_events import ingest
    from app.services.torrent_projection import project

    now = datetime(2026, 12, 15)
    db.add(ProxyHost(id=3, remark="NL", address="edge", inbound_tag="entry", nodes=[db.get(Node, 1)]))
    row = TorrentRestriction(
        user_id=1,
        host_id=3,
        revision=1,
        state="pending",
        reason="BOTNET",
        blocked_until=now - timedelta(seconds=1),
        targets=[[2, "old"]],
    )
    db.add(row)
    db.commit()
    event = dict(
        event_id=str(uuid4()),
        generation=project(db, 1, {}),
        email="1.alice",
        inbound_tag="entry",
        outbound_tag="TORRENT",
        observed_at=1797292800,
    )
    assert ingest(db, 1, event, now, 3) == "pending"
    db.commit()
    assert sorted(row.targets) == [[1, "entry"], [2, "old"]]


def test_release_on_shared_inbound_serializes_with_restart(db, monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from app import xray
    from app.db.models import ProxyHost, TorrentRestriction
    from app.services.torrent_enforcement import reconcile
    from app.xray import operations

    now = datetime.now()
    for host in (3, 4):
        db.add(ProxyHost(id=host, remark="NL", address="edge", inbound_tag="entry", nodes=[db.get(Node, 1)]))
    row = TorrentRestriction(
        user_id=1, host_id=3, revision=1, state="pending", reason="BOTNET", blocked_until=now, targets=[[1, "entry"]]
    )
    db.add(row)
    db.commit()
    calls = []

    def add(**kw):
        calls.append(operations._node_operation_lock(1)._is_owned())

    monkeypatch.setattr(
        operations, "user_projection", lambda u: SimpleNamespace(email="1.alice", accounts={"entry": "key"})
    )
    api = SimpleNamespace(remove_inbound_user=lambda **kw: None, add_inbound_user=add)
    monkeypatch.setattr(xray, "nodes", {1: SimpleNamespace(api=api)}, raising=False)
    reconcile(lambda: nullcontext(db), now)
    assert calls == [True] and row.state == "released"


@pytest.mark.parametrize("alter", [True, False])
def test_queued_user_projection_rechecks_access_before_rpc(db, monkeypatch, alter):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from app import xray
    from app.db.models import NodeUserBlock, ProxyHost, TorrentRestriction
    from app.services.torrent_projection import exclusions
    from app.services.user_delivery_lock import delivery_lock
    from app.xray import operations

    calls = []
    fresh = SimpleNamespace(email="1.alice")
    projection = SimpleNamespace(email="1.alice", accounts={"entry": fresh, "other": fresh})
    monkeypatch.setattr(operations, "user_projection", lambda u: projection)
    api = SimpleNamespace(
        remove_inbound_user=lambda **kw: None,
        add_inbound_user=lambda **kw: calls.append((delivery_lock(1).locked(), kw["user"] is fresh)),
    )
    node = SimpleNamespace(api=api)
    monkeypatch.setattr(xray, "nodes", {1: node}, raising=False)
    monkeypatch.setattr(operations, "GetDB", lambda: nullcontext(db))
    db.add(ProxyHost(id=3, remark="NL", address="edge", inbound_tag="entry", nodes=[db.get(Node, 1)]))
    db.add(
        TorrentRestriction(
            user_id=1,
            host_id=3,
            revision=1,
            state="applied",
            reason="TORRENT",
            blocked_until=datetime.now() + timedelta(days=2),
            targets=[[1, "entry"]],
        )
    )
    db.commit()
    fn = operations._alter_inbound_user if alter else operations._add_user_to_inbound
    fn.__wrapped__(api, "entry", SimpleNamespace(email="1.alice"), 1, 1)
    assert not calls
    db.add(ProxyHost(id=4, remark="DE", address="edge", inbound_tag="entry", nodes=[db.get(Node, 1)]))
    db.commit()
    assert exclusions(db, 1) == {"entry": [1]}
    fn.__wrapped__(api, "entry", SimpleNamespace(email="1.alice"), 1, 1)
    assert not calls
    fn.__wrapped__(api, "other", SimpleNamespace(email="1.alice"), 1, 1)
    assert calls == [(True, True)]
    db.add(NodeUserBlock(user_id=1, node_id=1, period="day"))
    db.commit()
    fn.__wrapped__(api, "other", SimpleNamespace(email="1.alice"), 1, 1)
    assert len(calls) == 1


def test_delivery_keeps_invalid_uuid_out_of_ack_and_commits_valid_neighbor(db, monkeypatch):
    from contextlib import nullcontext
    from unittest.mock import Mock
    from uuid import uuid4

    from app.db.models import TorrentEvent
    from app.services import torrent_delivery

    _enable_torrent(db)
    events = [
        dict(event_id="broken"),
        dict(event_id=10**31),
        dict(event_id=str(uuid4()), generation="old", outbound_tag="TORRENT", observed_at=1),
    ]
    ack = []

    def request(path, **params):
        if params:
            assert not db.in_transaction()
            ack.extend(params["ack"])
        return dict(events=events, revision="kept")

    log = Mock()
    monkeypatch.setattr(torrent_delivery, "logger", log)
    assert torrent_delivery.receive(lambda: nullcontext(db), 1, request, datetime.now()) == "kept"
    assert ack == [events[-1]["event_id"]]
    assert db.get(TorrentEvent, (1, ack[0])).result == "stale"
    assert "invalid event_id" in str(log.warning.call_args_list)


def _moving_restriction(db):
    from app.db.models import ProxyHost, TorrentRestriction

    db.add(ProxyHost(id=3, remark="NL", address="edge", inbound_tag="entry", nodes=[db.get(Node, 2)]))
    row = TorrentRestriction(
        user_id=1,
        host_id=3,
        reason="TORRENT",
        revision=1,
        state="applied",
        blocked_until=datetime.now() + timedelta(days=1),
        targets=[[1, "old"]],
    )
    db.add(row)
    db.commit()
    return row


def test_new_target_is_committed_before_xray_removal(db, monkeypatch):
    """При аварии во время RPC остаются обе цели и обязанность повторить синхронизацию."""
    from contextlib import nullcontext
    from types import SimpleNamespace

    from app import xray
    from app.services.torrent_enforcement import reconcile

    row = _moving_restriction(db)

    def crash(**kwargs):
        db.rollback()
        raise SystemExit

    monkeypatch.setattr(
        xray, "nodes", {2: SimpleNamespace(api=SimpleNamespace(remove_inbound_user=crash))}, raising=False
    )
    with pytest.raises(SystemExit):
        reconcile(lambda: nullcontext(db), datetime.now())
    assert sorted(row.targets) == [[1, "old"], [2, "entry"]]
    assert row.state == "pending"


def test_final_node_removal_retires_only_deleted_target(db):
    """Временно недоступная нода остаётся в списке, окончательно удалённая исчезает."""
    from app.db import crud

    row = _moving_restriction(db)
    row.targets = [[1, "old"], [2, "entry"]]
    db.commit()
    crud.remove_node(db, db.get(Node, 1))
    assert row.targets == [[2, "entry"]]
    assert row.revision > 1


def test_expiry_while_waiting_for_node_does_not_reblock(db, monkeypatch):
    """После захвата блокировки срок истёк, Xray сразу получает восстановление."""
    from contextlib import contextmanager, nullcontext
    from types import SimpleNamespace

    from app import xray
    from app.services import torrent_enforcement as enforcement
    from app.xray import operations

    row = _moving_restriction(db)
    now = datetime.now()
    row.state = "pending"
    row.targets = [[2, "entry"]]
    row.blocked_until = now + timedelta(seconds=5)
    db.commit()
    clock = [now]

    @contextmanager
    def waiting(node_id):
        clock[0] += timedelta(seconds=10)
        yield

    calls = []
    monkeypatch.setattr(operations, "_node_operation_lock", waiting)
    monkeypatch.setattr(enforcement, "_utcnow", lambda: clock[0], raising=False)
    monkeypatch.setattr(
        operations, "user_projection", lambda u: SimpleNamespace(email="1.alice", accounts={"entry": "new"})
    )
    api = SimpleNamespace(remove_inbound_user=lambda **kw: None, add_inbound_user=lambda **kw: calls.append(kw["user"]))
    monkeypatch.setattr(xray, "nodes", {2: SimpleNamespace(api=api)}, raising=False)
    enforcement.reconcile(lambda: nullcontext(db), now)
    assert row.state == "released" and calls == ["new"]


@pytest.mark.parametrize("blocked", [False, True])
def test_queued_delivery_retries_db_outage_with_fresh_access(db, monkeypatch, blocked):
    """При сбое чтения не выдаём старый ключ, повтор берёт актуальные права."""
    from contextlib import nullcontext
    from types import SimpleNamespace

    from sqlalchemy.exc import OperationalError

    import app
    from app import xray
    from app.db.models import NodeUserBlock
    from app.xray import operations

    jobs, calls = [], []

    def unavailable():
        raise OperationalError("read", {}, RuntimeError())

    monkeypatch.setattr(app.scheduler, "add_job", lambda fn, **kw: jobs.append((fn, kw["args"])))
    monkeypatch.setattr(operations, "GetDB", unavailable)
    api = SimpleNamespace(
        remove_inbound_user=lambda **kw: None, add_inbound_user=lambda **kw: calls.append(kw["user"].key)
    )
    monkeypatch.setattr(xray, "nodes", {1: SimpleNamespace(api=api)}, raising=False)
    old = SimpleNamespace(email="1.alice", key="old")
    operations._alter_inbound_user.__wrapped__(api, "entry", old, 1, 1)
    assert not calls and len(jobs) == 1
    if blocked:
        db.add(NodeUserBlock(user_id=1, node_id=1, period="day"))
        db.commit()
    monkeypatch.setattr(operations, "GetDB", lambda: nullcontext(db))
    fresh = SimpleNamespace(email="1.alice", key="new")
    monkeypatch.setattr(operations, "user_projection", lambda u: SimpleNamespace(accounts={"entry": fresh}))
    fn, args = jobs.pop()
    result = fn(*args)
    if result is not None:
        result.result(timeout=3)
    assert calls == ([] if blocked else ["new"])


def test_release_skips_previously_deleted_node_but_waits_for_offline_one(db, monkeypatch):
    """Запись, созданная до исправления, не должна вечно ждать отсутствующую ноду."""
    from contextlib import nullcontext
    from types import SimpleNamespace

    from app import xray
    from app.services.torrent_enforcement import reconcile

    row = _moving_restriction(db)
    now = datetime.now()
    row.blocked_until = now
    row.targets = [[999, "deleted"], [2, "entry"]]
    db.commit()
    monkeypatch.setattr(xray, "nodes", {}, raising=False)
    reconcile(lambda: nullcontext(db), now)
    assert row.state == "pending"
    assert row.targets == [[2, "entry"]]
    xray.nodes[2] = SimpleNamespace(api=SimpleNamespace(remove_inbound_user=lambda **kw: None))
    reconcile(lambda: nullcontext(db), now)
    assert row.state == "released"


def test_disabled_node_defers_restoration_without_rpc(db, monkeypatch):
    """Отключённый вход не опрашиваем даже при снятии запрета, цель не теряем."""
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import Mock

    from app import xray
    from app.services.torrent_enforcement import reconcile

    row = _moving_restriction(db)
    row.targets = [[2, "entry"]]
    row.blocked_until = datetime.now()
    db.get(Node, 2).status = "disabled"
    db.commit()
    api = Mock()
    monkeypatch.setattr(xray, "nodes", {2: SimpleNamespace(api=api)}, raising=False)
    reconcile(lambda: nullcontext(db), datetime.now())
    assert not api.mock_calls
    assert row.state != "released" and row.targets == [[2, "entry"]]
    db.get(Node, 2).status = "connected"
    db.commit()
    reconcile(lambda: nullcontext(db), datetime.now())
    assert row.state == "released"
    api.remove_inbound_user.assert_called_once()


@pytest.mark.parametrize("release_minute", [10, 62])
def test_journal_preserves_previous_ban_and_filters_by_start(client, db, monkeypatch, release_minute):
    from app.db.models import ProxyHost, TorrentRestriction
    from app.models.admin import Admin
    from app.services.torrent_events import ingest
    from app.services.torrent_projection import project

    monkeypatch.setattr(Admin, "get_admin", lambda token, db: Admin(username="operator", is_sudo=token == "sudo"))
    url = "/api/torrent-journal"
    client.headers.update({"Authorization": "Bearer limited"})
    assert client.get(url).status_code == 403
    client.headers.update({"Authorization": "Bearer sudo"})
    host = ProxyHost(id=3, remark="NL_1", address="edge", inbound_tag="entry", nodes=[db.get(Node, 1)])
    db.add(host)
    db.commit()
    now = datetime(2026, 12, 15)
    event = dict(
        generation=project(db, 1, {}),
        email="1.alice",
        inbound_tag="entry",
        event_id="bded4751-e117-4188-bb47-6328a928fb5a",
        outbound_tag="TORRENT",
        observed_at=1797292800,
    )
    assert ingest(db, 1, event, now, 60) == "pending"
    db.commit()
    assert ingest(db, 1, event, now, 60) == "duplicate"
    from datetime import UTC
    from unittest.mock import Mock

    from app.services import torrent_restrictions

    clock = Mock()
    clock.now.return_value = (now + timedelta(minutes=release_minute)).replace(tzinfo=UTC)
    monkeypatch.setattr(torrent_restrictions, "datetime", clock)
    assert client.post("/api/torrent-restrictions/1/3/1/release").status_code == 200
    released = client.get(url).json()[0]
    assert released["revision"] == 2 and released["state"] == "pending"
    assert released["scheduled_until"] == "2026-12-15T01:00:00Z"
    assert released["until"] == ("2026-12-15T00:10:00Z" if release_minute == 10 else released["scheduled_until"])
    delayed = dict(
        event, event_id="e4fbc51f-5fd9-4bdb-92b8-8ee8f852fd22", observed_at=1797292800 + 60 * (release_minute - 1)
    )
    assert ingest(db, 1, delayed, now + timedelta(minutes=release_minute + 1), 60) == "stale"
    host.remark = "Berlin"
    db.commit()
    second = dict(event, event_id="246d929a-7aa4-476d-a4b1-10cd97c5bd14", observed_at=1797379200)
    assert ingest(db, 1, second, now + timedelta(days=1), 30) == "pending"
    db.commit()
    rows = client.get(url).json()
    assert [(r["location"], r["state"]) for r in rows] == [("Berlin", "pending"), ("NL_1", "archived")]
    assert rows[1]["until"] == released["until"]
    assert rows[1]["revision"] is None
    assert rows[0]["revision"] == db.get(TorrentRestriction, (1, 3)).revision
    assert client.get(url, params={"offset": 1, "limit": 1}).json() == rows[1:]
    assert (
        client.get(
            url,
            params={
                "user": "ALI",
                "location": "nl_",
                "since": "2026-12-15T00:00:00Z",
                "before": "2026-12-16T00:00:00Z",
            },
        ).json()
        == rows[1:]
    )
    for params in ({"user": "%"}, {"location": "wrong"}, {"user": "bob"}):
        assert client.get(url, params=params).json() == []
    assert client.get(url, params={"since": "2026-12-16T00:00:00Z"}).json() == rows[:1]
    assert client.get(url, params={"limit": 101}).status_code == 422


def test_subscription_torrent_note_uses_personal_deadline_and_same_period(db):
    """Срок берётся из одного актуального периода и принадлежит только пользователю."""
    from types import SimpleNamespace

    from app.db.models import ProxyHost, TorrentRestriction
    from app.services.torrent_events import ingest, release
    from app.services.torrent_projection import project
    from app.subscription.bs_context import BsContext
    from app.subscription.subscription_service import resolve_announce_text
    from app.subscription.user_info import get_user_note

    for host_id, tag in [(3, "NL"), (4, "DE")]:
        db.add(ProxyHost(id=host_id, remark=tag, address="edge", inbound_tag=tag, nodes=[db.get(Node, 1)]))
    db.add_all([User(id=2, username="bob"), User(id=3, username="charlie")])
    db.commit()
    start = datetime(2026, 12, 15, 0, 0)
    event = dict(
        generation=project(db, 1, {}),
        email="1.alice",
        inbound_tag="NL",
        event_id="bded4751-e117-4188-bb47-6328a928fb5a",
        outbound_tag="TORRENT",
        observed_at=1797292800,
    )
    assert ingest(db, 1, event, start, 1440) == "pending"
    other = dict(event, event_id="246d929a-7aa4-476d-a4b1-10cd97c5bd14", inbound_tag="DE")
    assert ingest(db, 1, other, start, 61) == "pending"
    bob_event = dict(event, event_id="7ae89e71-2940-4bdb-852a-2036f25963ef", email="2.bob")
    assert ingest(db, 1, bob_event, start, 2880) == "pending"
    db.add(TorrentUserBlock(user_id=2, node_id=1, blocked_until=start + timedelta(hours=36)))
    db.commit()

    def note(now, user_id=1, username="123_alice"):
        settings = dict(
            torrent_minutes=3,
            sub_client_note="Обычная <tg_id>",
            sub_torrent_block_announce_text="<tg_id> <torrent_duration> / <torrent_remaining> / <torrent_until> / <days_left>",
        )
        ctx = build_torrent_context(db, user_id, is_revoked=False, is_expired=False, bot_settings=settings, now=now)
        return resolve_announce_text(
            SimpleNamespace(username=username, expire=None),
            is_revoked=False,
            is_expired=False,
            device_limited=False,
            unsupported_blocks=False,
            bs=BsContext(frozenset(), ""),
            torrent=ctx,
            bot_settings=settings,
            get_user_note=get_user_note,
        )

    refresh_at = start + timedelta(minutes=30, seconds=1)
    assert note(refresh_at) == "123 24 ч / 23 ч 30 мин / 16.12.2026 00:00:00 UTC / 0"
    assert note(refresh_at, 2, "456_bob") == "456 48 ч / 47 ч 30 мин / 17.12.2026 00:00:00 UTC / 0"
    assert note(refresh_at, 3, "789_charlie") == "Обычная 789"
    release(db.get(TorrentRestriction, (1, 3)), start + timedelta(minutes=31))
    db.commit()
    assert note(start + timedelta(hours=1, seconds=59)) == "123 1 ч 1 мин / 1 мин / 15.12.2026 01:01:00 UTC / 0"
    assert note(start + timedelta(minutes=61)) == "Обычная 123"
    db.add(TorrentUserBlock(user_id=1, node_id=1, blocked_until=start + timedelta(hours=2)))
    db.commit()
    assert note(start + timedelta(minutes=45)) == "123 — / 1 ч 15 мин / 15.12.2026 02:00:00 UTC / 0"
    assert note(start + timedelta(minutes=90)) == "123 — / 30 мин / 15.12.2026 02:00:00 UTC / 0"


@pytest.mark.parametrize("suffix", ["/", "/v2ray"])
@pytest.mark.parametrize("stored_note", [None, ""], ids=["missing-template", "empty-template"])
def test_subscription_torrent_announce_from_panel_settings(client, db, monkeypatch, suffix, stored_note):
    """Оба маршрута подписки показывают реальное время 24-часового ограничения и обновляют заметку."""
    from base64 import b64decode
    from datetime import UTC
    from types import SimpleNamespace

    from app.db.models import GlobalSetting, Proxy, ProxyHost, TorrentRestriction
    from app.models import user as user_model
    from app.models.admin import Admin
    from app.models.proxy import ProxyTypes
    from app.models.settings import PANEL_SETTINGS_KEY, PanelSettingsPayload
    from app.services import torrent_restrictions
    from app.services.panel_settings import save_panel_settings
    from app.services.torrent_events import ingest
    from app.services.torrent_projection import project
    from app.subscription import torrent_context_builder
    from app.utils import jwt

    # Генерация тел конфигов зависит от работающего Xray. Проверяем настоящий
    # HTTP-маршрут, настройки, токен, состояния и заголовки без запуска Xray.
    share = types.ModuleType("app.subscription.share")
    share.generate_subscription = lambda **_kwargs: "payload"
    share.generate_v2ray_links = lambda *_args, **_kwargs: []
    monkeypatch.setitem(sys.modules, "app.subscription.share", share)
    path = Path(__file__).parents[1] / "app/routers/subscription.py"
    spec = importlib.util.spec_from_file_location("subscription_router_under_test", path)
    sub = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, sub)
    spec.loader.exec_module(sub)
    monkeypatch.setattr(sub.xray, "nodes", {}, raising=False)
    monkeypatch.setattr(sub.xray, "hosts", {}, raising=False)
    monkeypatch.setattr(sub.xray, "config", SimpleNamespace(inbounds_by_protocol={}), raising=False)
    monkeypatch.setattr(user_model, "generate_v2ray_links", share.generate_v2ray_links)
    monkeypatch.setattr(sub, "_update_user_sub_bg", lambda *_args: None)
    client.app.include_router(sub.router)

    def request_db():
        # Как в панели, каждый HTTP-запрос читает настройки в новой сессии.
        with Session(db.get_bind()) as session:
            yield session

    client.app.dependency_overrides[get_db] = request_db
    client.app.dependency_overrides[sub.get_db_for_sync_handler] = request_db

    monkeypatch.setattr(jwt, "get_secret_key", lambda: "torrent-announce-test-secret")
    monkeypatch.setattr(jwt, "get_subscription_secret_keys", lambda: [jwt.get_secret_key()])
    monkeypatch.setattr(Admin, "get_admin", lambda token, _db: Admin(username="operator", is_sudo=token == "sudo"))

    token = jwt.create_subscription_token("alice")
    db.get(User, 1).subscription_token = token
    db.add(Proxy(user_id=1, type=ProxyTypes.VLESS, settings={"id": "35e4e39c-7d5c-4f4b-8b71-558e4f37ff53", "flow": ""}))
    db.add(ProxyHost(id=3, remark="NL", address="edge", inbound_tag="NL", nodes=[db.get(Node, 1)]))
    settings = {"sub_client_note": "Обычная <tg_id>", "torrent_minutes": 3}
    if stored_note is not None:
        settings["sub_torrent_block_announce_text"] = stored_note
    db.add(GlobalSetting(key=PANEL_SETTINGS_KEY, data=settings))
    db.commit()

    start = datetime(2026, 12, 15, 0, 0, tzinfo=UTC)
    event = dict(
        generation=project(db, 1, {}),
        email="1.alice",
        inbound_tag="NL",
        event_id="bded4751-e117-4188-bb47-6328a928fb5a",
        outbound_tag="TORRENT",
        observed_at=int(start.timestamp()),
    )
    assert ingest(db, 1, event, start.replace(tzinfo=None), 1440) == "pending"
    db.commit()
    restriction = db.get(TorrentRestriction, (1, 3))
    deadline = start + timedelta(hours=24)
    assert restriction.blocked_until == deadline.replace(tzinfo=None)
    deadline_text = deadline.strftime("%d.%m.%Y %H:%M:%S UTC")

    class Clock(datetime):
        current = start + timedelta(minutes=30, seconds=1)

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)

    monkeypatch.setattr(torrent_context_builder, "datetime", Clock)
    monkeypatch.setattr(torrent_restrictions, "datetime", Clock)

    def announce():
        response = client.get(
            f"/{sub.XRAY_SUBSCRIPTION_PATH}/{token}{suffix}",
            headers={"User-Agent": "Happ/1.0/Android", "X-Hwid": "device-1"},
        )
        assert response.status_code == 200
        encoded = response.headers["announce"]
        assert encoded.startswith("base64:")
        return b64decode(encoded.removeprefix("base64:")).decode()

    first = announce()
    assert deadline_text in first
    assert "23 ч 30 мин" in first
    assert "<torrent_" not in first

    Clock.current = start + timedelta(minutes=90, seconds=1)
    refreshed = announce()
    assert deadline_text in refreshed
    assert "22 ч 30 мин" in refreshed

    old_template = "Некоторые локации временно закрыты"
    save_panel_settings(
        db, PanelSettingsPayload(sub_client_note="Обычная <tg_id>", sub_torrent_block_announce_text=old_template)
    )
    assert announce() == old_template
    save_panel_settings(db, PanelSettingsPayload(sub_client_note="Обычная <tg_id>", sub_torrent_block_announce_text=""))
    assert deadline_text in announce()

    release = client.post(
        f"/api/torrent-restrictions/1/3/{restriction.revision}/release", headers={"Authorization": "Bearer sudo"}
    )
    assert release.status_code == 200
    assert announce() == "Обычная alice"


@pytest.mark.parametrize("missing", ["old", "entry", "other"])
def test_release_missing_inbound_only_for_confirmed_former_tag(db, monkeypatch, missing):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import Mock

    from app import xray
    from app.services.torrent_enforcement import reconcile
    from xray_api.exceptions import TagNotFoundError

    row = _moving_restriction(db)
    row.blocked_until = datetime.now()
    db.commit()
    nodes = {i: SimpleNamespace(api=Mock()) for i in (1, 2)}
    monkeypatch.setattr(xray, "nodes", nodes, raising=False)
    api = nodes[2 if missing == "entry" else 1].api
    api.remove_inbound_user.side_effect = TagNotFoundError("handler not found", missing)
    reconcile(lambda: nullcontext(db), datetime.now())
    assert row.state == ("released" if missing == "old" else "pending")
    if missing == "old":
        assert row.targets == [[2, "entry"]]


@pytest.mark.parametrize("batch", [False, True])
def test_reused_sqlite_id_does_not_inherit_torrent_state(db, batch):
    from app.db import crud
    from app.db.models import TorrentHistory, TorrentIdentity, TorrentRestriction

    row = _moving_restriction(db)
    db.add(TorrentIdentity(user_id=1, host_id=3, route_key="route", uuid="uuid", email="cascade-old"))
    db.add(
        TorrentHistory(
            id="history",
            user_id=1,
            host_id=3,
            username="alice",
            location="NL",
            reason="TORRENT",
            sort_at=datetime.now(),
            until=row.blocked_until,
        )
    )
    db.commit()
    user = db.get(User, 1)
    if batch:
        crud.remove_users(db, [user])
    else:
        crud.remove_user(db, user)
    new_user = User(username="replacement")
    db.add(new_user)
    db.commit()
    assert new_user.id == 1
    assert not db.query(TorrentRestriction).count()
    assert not db.query(TorrentIdentity).count()
    assert db.get(TorrentHistory, "history").username == "alice"
