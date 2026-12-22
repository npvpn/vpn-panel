from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tests.test_host_balancing_db import db as _load_panel  # noqa: F401

# isort: split
from app.db.models import Base, ManagedRoute, Node, ProxyHost, User
from app.jobs import torrent_events as job
from app.services.torrent_projection import project, rollout_status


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
        return {"events": [], "revision": revisions.get(node_id)}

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

    job.poll()
    job.poll()
    assert set(entries[1]["client-a"]) == {"1.first"}

    with sessions.begin() as db:
        _add_route(db, 2, 1, "client-b", "exit-a")

    for _ in range(5):
        job.poll()
    assert set(entries[1]["client-a"]) == {"1.first"}
    assert set(entries[2].get("client-b", {})) == {"1.first"}
    with sessions() as db:
        assert rollout_status(db) == []

    preceding_restarts = list(restarts)
    preceding_updates = len(hot_updates)
    with sessions.begin() as db:
        db.add(User(id=2, username="second"))

    job.poll()
    assert set(entries[1]["client-a"]) == {"1.first"}
    assert set(entries[2]["client-b"]) == {"1.first"}
    for _ in range(4):
        job.poll()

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
    job.poll()
    assert calls == [("1", "/"), ("1", "/torrent-events")]
    assert all(peers[i].torrent_revision is None for i in range(2, 7))
    with sessions.begin() as db:
        db.get(Node, 2).status = "connected"
    calls.clear()
    job.poll()
    assert calls[-2:] == [("2", "/"), ("2", "/torrent-events")]
