from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tests.test_host_balancing_db import db as _load_panel  # noqa: F401

# isort: split
from app.db.models import Base, ManagedRoute, Node, ProxyHost, User
from app.jobs import torrent_events as job
from app.services import torrent_plan
from app.services.torrent_projection import project, rollout_status


@pytest.fixture(autouse=True)
def scheduler(monkeypatch):
    def schedule(fn, *, args, **kwargs):
        assert fn is job.synchronize and kwargs["max_instances"] == 1
        job.scheduler.pending = lambda: fn(*args)

    monkeypatch.setattr(job, "scheduler", SimpleNamespace(add_job=schedule))


def _tick():
    job.poll()
    job.scheduler.pending()


def _add_route(db, source, destination, entry_tag, exit_tag):
    db.add(
        ProxyHost(
            remark=entry_tag,
            address="vpn.example",
            inbound_tag=entry_tag,
            managed_route=ManagedRoute(
                entry_node_id=source,
                entry_inbound_tag=entry_tag,
                listen_address="0.0.0.0",
                listen_port=443,
                exit_node_id=destination,
                exit_inbound_tag=exit_tag,
                xray_exit_node_id=destination,
                xray_exit_tag=exit_tag,
                mode="xray",
                enabled=True,
            ),
        )
    )


def test_reciprocal_cascade_confirms_exit_accounts_before_switching_entries(monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    with sessions.begin() as db:
        db.add_all(
            Node(id=i, name=f"node-{i}", address=f"192.0.2.{i}", port=62050, api_port=62051, status="connected")
            for i in (1, 2)
        )
        _add_route(db, 1, 2, "client-a", "exit-b")
        db.add(User(id=1, username="first"))

    revisions = {}
    clients = {}
    entries = {}
    restarts = []
    hot_updates = []

    def request(session, path, *, node_id):
        if path == "/":
            return {"capabilities": {"torrent_events": 1, "torrent_hot": 1}}
        assert path == "/torrent-events"
        return {"events": [], "source_status": "ready", "revision": revisions.get(node_id)}

    def install(node_id, hot=False):
        with sessions() as db:
            options = {}
            project(db, node_id, options, {i: getattr(n, "torrent_revision", None) for i, n in peers.items()})
        local = {(c["inbound_tag"], c["uuid"]) for c in options.get("cascade_clients", [])}
        for accounts in options.get("personal", {}).values():
            exit_tag = {1: "exit-b", 2: "exit-a"}[node_id]
            assert {(exit_tag, account) for account in accounts.values()} <= clients.get(3 - node_id, set())
        clients[node_id] = local
        if not hot or any(options.get("personal", {}).values()):
            entries[node_id] = options.get("personal", {})
        revisions[node_id] = options["torrent_revision"]

    def restart(node_id, *, manual):
        assert not manual
        install(node_id)
        restarts.append(node_id)

    def sync(_, node_id, node, session, expected, revision):
        assert node is peers[node_id] and session == node._session_id
        assert revisions[node_id] == expected
        install(node_id, hot=True)
        assert revisions[node_id] == revision
        hot_updates.append(node_id)

    peers = {
        i: SimpleNamespace(_session_id=f"session-{i}", pilot_request=lambda *args, n=i: request(*args, node_id=n))
        for i in (1, 2)
    }
    monkeypatch.setattr(job.xray, "nodes", peers, raising=False)
    monkeypatch.setattr(job, "GetDB", sessions)
    monkeypatch.setattr(job, "get_panel_settings", lambda _: {"torrent_enabled": True, "torrent_minutes": 60})
    monkeypatch.setattr(job, "restart_node", restart)
    monkeypatch.setattr(job, "sync", sync)

    _tick()
    _tick()
    assert set(entries[1]["client-a"]) == {"1.first"}

    with sessions.begin() as db:
        _add_route(db, 2, 1, "client-b", "exit-a")

    for _ in range(5):
        _tick()
    assert set(entries[1]["client-a"]) == {"1.first"}
    assert set(entries[2].get("client-b", {})) == {"1.first"}
    with sessions() as db:
        assert rollout_status(db) == []

    preceding_restarts = list(restarts)
    preceding_updates = len(hot_updates)
    with sessions.begin() as db:
        db.add(User(id=2, username="second"))

    _tick()
    assert set(entries[1]["client-a"]) == {"1.first"}
    assert set(entries[2]["client-b"]) == {"1.first"}
    for _ in range(4):
        _tick()

    assert restarts == preceding_restarts
    assert set(hot_updates[preceding_updates:]) == {1, 2}
    assert set(entries[1]["client-a"]) == {"1.first", "2.second"}
    assert set(entries[2]["client-b"]) == {"1.first", "2.second"}
    with sessions() as db:
        assert rollout_status(db) == []
    engine.dispose()


def test_poll_ignores_disabled_deleting_and_retired_sessions(monkeypatch):
    """Сохранённая REST-сессия не даёт разрешения на опрос или применение ревизии."""
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    calls = []

    def request(session, path, **params):
        calls.append((session, path))
        return {"capabilities": {"torrent_events": 1}, "events": [], "revision": "confirmed"}

    with sessions.begin() as db:
        for i in range(1, 6):
            db.add(
                Node(
                    id=i,
                    name=f"node-{i}",
                    address=f"192.0.2.{i}",
                    port=62050,
                    api_port=62051,
                    status="disabled" if i == 2 else "connected",
                    deletion_pending=i == 3,
                    config_apply_pending=i == 5,
                )
            )
    peers = {
        i: SimpleNamespace(_session_id=str(i), pilot_request=request, torrent_revision="old", _superseded=i == 4)
        for i in range(1, 7)
    }
    monkeypatch.setattr(job.xray, "nodes", peers, raising=False)
    monkeypatch.setattr(job, "GetDB", sessions)
    monkeypatch.setattr(job, "get_panel_settings", lambda _: {"torrent_enabled": True})
    _tick()
    assert calls == [("1", "/"), ("1", "/torrent-events")]
    assert all(peers[i].torrent_revision is None for i in range(2, 7))
    with sessions.begin() as db:
        db.get(Node, 2).status = "connected"
    calls.clear()
    _tick()
    assert calls[-2:] == [("2", "/"), ("2", "/torrent-events")]


def test_disable_drains_then_reverts_cascade_and_recovers_source(monkeypatch):
    from app.services import panel_settings
    from app.services.torrent_projection import options
    from app.xray.cascade_config import cascade_config, cascade_outbound_tag
    from tests.test_cascade_config import route

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    with sessions.begin() as db:
        db.add_all(
            Node(id=i, name=f"node-{i}", address=f"192.0.2.{i}", port=62050, api_port=62051, status="connected")
            for i in (1, 2)
        )
        _add_route(db, 1, 2, "client", "exit")
        db.add(User(id=1, username="first"))

    setting = {"torrent_enabled": True}
    installed = {}
    calls = []
    restarts = []
    status = {1: "ready", 2: "ready"}
    backlog = set()

    def request(session, path, **kwargs):
        nid = int(session)
        if path == "/":
            return {"capabilities": {"torrent_events": 1, "torrent_hot": 1, "torrent_control": 1}}
        assert kwargs["collect"] == setting["torrent_enabled"]
        calls.append(nid)
        config = installed.get(nid, {})
        return dict(
            events=[],
            revision=config.get("torrent_revision"),
            generation=config.get("torrent_generation"),
            source_status=status[nid],
            backlog=nid in backlog,
        )

    def restart(nid, *, manual):
        assert not manual
        with sessions() as db:
            installed[nid] = options(db, nid)
        restarts.append(nid)

    peers = {i: SimpleNamespace(_session_id=str(i), pilot_request=request) for i in (1, 2)}
    monkeypatch.setattr(job.xray, "nodes", peers, raising=False)
    monkeypatch.setattr(job, "GetDB", sessions)
    monkeypatch.setattr(job, "get_panel_settings", lambda _: setting)
    monkeypatch.setattr(panel_settings, "get_panel_settings", lambda _: setting)
    monkeypatch.setattr(job, "restart_node", restart)
    for _ in range(3):
        _tick()
    assert "1.first" in installed[1]["personal"]["client"]
    status[2] = "missing"
    _tick()
    with sessions() as db:
        (problem,) = rollout_status(db)
        assert not problem["confirmed"] and problem["source"] == "missing"
    status[2] = "ready"
    backlog.add(2)
    _tick()
    with sessions() as db:
        assert rollout_status(db)[0]["backlog"]
    backlog.clear()
    _tick()
    with sessions() as db:
        assert rollout_status(db) == []
    assert restarts == [2, 1]
    installed[1]["torrent_revision"] = installed[1]["torrent_generation"] + ".reconcile"
    _tick()
    assert restarts == [2, 1, 1]
    setting["torrent_enabled"] = False
    backlog.add(1)
    _tick()
    assert installed[1] and installed[2]
    backlog.clear()
    backlog.add(2)
    _tick()
    assert installed[1] == {} and installed[2]
    with sessions.begin() as db:
        db.add(User(id=2, username="second"))
    _tick()
    assert installed[2]
    config = cascade_config(
        {"inbounds": [], "outbounds": [], "routing": {"rules": []}},
        role="entry",
        entry_routes=[route(2, "client", "exit")],
        **installed[1],
    )
    # A new subscriber matches the shared rule without a per-user allowlist.
    assert config["routing"]["rules"] == [
        {"type": "field", "inboundTag": ["client"], "outboundTag": cascade_outbound_tag(2, "exit")}
    ]
    backlog.clear()
    _tick()
    _tick()
    calls.clear()
    _tick()
    assert calls == [] and installed == {1: {}, 2: {}}
    setting["torrent_enabled"] = True
    for _ in range(3):
        _tick()
    assert "2.second" in installed[1]["personal"]["client"]
    engine.dispose()


def test_poll_delivers_without_running_slow_work(monkeypatch):
    """Получение события не ждёт ни пересборки маршрутов, ни блокировки ноды."""
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    with sessions.begin() as db:
        db.add(Node(id=1, name="n", address="192.0.2.1", port=62050, api_port=62051, status="connected"))
    seen = []

    def request(session, path, **params):
        if path == "/":
            return {"capabilities": {"torrent_events": 1}}
        return {"events": [], "revision": "reported"}

    peer = SimpleNamespace(_session_id="s", pilot_request=request)
    monkeypatch.setattr(job.xray, "nodes", {1: peer}, raising=False)
    monkeypatch.setattr(job, "GetDB", sessions)
    monkeypatch.setattr(job, "get_panel_settings", lambda _: {"torrent_enabled": True})
    monkeypatch.setattr(job, "receive", lambda *a, **kw: seen.append("received") or "reported")
    monkeypatch.setattr(torrent_plan, "snapshot", lambda _: seen.append("snapshot") or (None, None, None, {}, {}))
    monkeypatch.setattr(job, "reconcile", lambda *_: seen.append("reconcile"))
    job.poll()
    job.poll()
    assert seen == ["received", "received"]
    apply = job._apply
    pending = job.scheduler.pending
    monkeypatch.setattr(job, "_apply", lambda *_: job.poll())
    pending()
    monkeypatch.setattr(job, "_apply", apply)
    assert job.scheduler.pending is pending
    assert seen == ["received"] * 3
    job.poll()
    peer._session_id = "replacement"
    job.scheduler.pending()
    assert seen == ["received"] * 4


def test_skip_idle_projection_and_refresh_on_changes(monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    now = [0]
    monkeypatch.setattr(torrent_plan, "monotonic", lambda: now[0])
    calls = []
    original = torrent_plan.snapshot

    def snapshot(db):
        calls.append(now[0])
        return original(db)

    monkeypatch.setattr(torrent_plan, "snapshot", snapshot)

    def plan():
        with sessions() as db:
            return torrent_plan.rollout_plan(db)[1]

    with sessions.begin() as db:
        _add_route(db, 1, 2, "a", "b")
        db.add(User(id=1, username="first"))
    first = plan()
    assert first == plan() and len(calls) == 1
    with sessions.begin() as db:
        db.get(User, 1).username = "renamed"
    renamed = plan()
    assert first[1] != renamed[1] and first[2] == renamed[2]
    with sessions.begin() as db:
        db.query(User).filter_by(id=1).update({"status": "disabled"})
    assert plan() != renamed
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE users SET status='active'")
    now[0] += 121
    assert plan() == renamed
    assert len(calls) == 4


def test_new_node_revision_after_external_import_refreshes_plan():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    with sessions.begin() as db:
        _add_route(db, 1, 2, "a", "b")
        db.add(User(id=1, username="first"))
    with sessions() as db:
        _, previous = torrent_plan.rollout_plan(db)
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE users SET username='changed'")
    with sessions() as db:
        current = torrent_plan.snapshot(db)[-1]
        assert previous != current
        assert torrent_plan.rollout_plan(db, current)[1] == current


def test_hot_failure_waits_only_for_same_session_and_revisions(monkeypatch):
    """Повтор одного сбоя ограничен, новое состояние применяется без ожидания."""
    times = iter((0, 5, 10, 20, 30, 31, 32, 33, 34, 35))
    clock = 0
    monkeypatch.setattr(job, "monotonic", lambda: clock, raising=False)
    peer = SimpleNamespace()
    attempts = []

    def deliver(*args):
        attempts.append(clock)
        if clock != 34:
            raise TimeoutError

    monkeypatch.setattr(job, "sync", deliver)
    session, actual, target = "a", "g.old", "g.new"
    for clock in times:
        if clock == 31:
            target = "g.other"
        if clock == 32:
            actual = "g.earlier"
        if clock == 33:
            session = "b"
        if clock == 34:
            target = "g.next"
        job._sync_hot(8, peer, session, actual, target)
    assert attempts == [0, 10, 30, 31, 32, 33, 34, 35]


def test_hot_retries_are_capped_and_independent_per_node(monkeypatch):
    primary, other = SimpleNamespace(), SimpleNamespace()
    attempts = []

    def fail(_db, node_id, *_args):
        attempts.append((clock, node_id))
        raise TimeoutError

    monkeypatch.setattr(job, "monotonic", lambda: clock)
    monkeypatch.setattr(job, "sync", fail)
    for clock in (0, 10, 30, 70, 90, 129, 130, 189, 190):
        job._sync_hot(8, primary, "a", "g.old", "g.new")
        if clock == 90:
            job._sync_hot(9, other, "a", "g.old", "g.new")
    assert attempts == [(0, 8), (10, 8), (30, 8), (70, 8), (90, 9), (130, 8), (190, 8)]
