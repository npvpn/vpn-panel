"""Проверка восстановления служебного клиента на локальном ядре Xray."""

import json
import os
import shutil
import socket
import subprocess
from contextlib import ExitStack
from types import SimpleNamespace

import grpc
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tests.test_torrent_cascade_rollout import _add_route

# isort: split
from app.db.models import Base, Node, User
from app.jobs import torrent_events as job
from app.services.torrent_projection import project, provision
from app.xray import operations, torrent_hot
from app.xray.cascade_config import cascade_config
from xray_api import XRay


def test_renewal_restores_exit_account_after_snapshot_loss(monkeypatch, tmp_path):
    executable = shutil.which(os.getenv("XRAY_EXECUTABLE_PATH", "xray"))
    if not executable:
        pytest.skip("Требуется установленный Xray")
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    with sessions.begin() as db:
        db.add_all(
            Node(id=i, name=f"node-{i}", address=f"192.0.2.{i}", port=62050, api_port=62051, status="connected")
            for i in (1, 2)
        )
        _add_route(db, 1, 2, "entry", "exit")
        db.add(User(id=1, username="first"))
        db.flush()
        provision(db)

    def options(db, _node):
        result = {}
        project(db, 2, result)
        return result

    with sessions() as db:
        original = options(db, None)
    (account,) = original["cascade_clients"]
    reported = original["torrent_revision"]

    def request(session, path, *, expected=None, revision=None, state=None):
        nonlocal reported
        if path == "/":
            return {"capabilities": {"torrent_events": 1, "torrent_hot": 1}}
        if path == "/torrent-events":
            return {"events": [], "revision": reported}
        assert path == "/torrent-sync" and expected == reported
        if revision is None:
            return dict(
                instance="instance",
                clients=[["exit", account["email"]]],
                outbounds=[],
                routing={"rules": []},
                flows={"exit": ""},
            )
        if not torrent_hot.needs_reconcile(revision):
            raise TimeoutError("snapshot lost")
        reported = revision
        return {"revision": revision}

    node = SimpleNamespace(_session_id="session", pilot_request=request, torrent_revision=reported)
    monkeypatch.setattr(job.xray, "nodes", {2: node}, raising=False)
    monkeypatch.setattr(job.xray, "core", SimpleNamespace(executable_path=executable), raising=False)
    monkeypatch.setattr(job, "GetDB", sessions)
    monkeypatch.setattr(job, "get_panel_settings", lambda _: {"torrent_enabled": True})
    monkeypatch.setattr(operations, "_cascade_kwargs", options)
    monkeypatch.setattr(job, "scheduler", SimpleNamespace(add_job=lambda fn, *, args, **kw: fn(*args)))
    with ExitStack() as reservations:
        ports = []
        for _ in range(2):
            sock = reservations.enter_context(socket.socket())
            sock.bind(("127.0.0.1", 0))
            ports.append(sock.getsockname()[1])
    address = f"127.0.0.1:{ports[0]}"

    def present():
        users = subprocess.check_output(
            [executable, "api", "inbounduser", f"--server={address}", "-tag=exit"], timeout=5
        )
        return account["email"].encode() in users

    with ExitStack() as running:

        def restart(nid, *, manual):
            nonlocal reported
            assert nid == 2 and not manual
            running.close()
            with sessions() as db:
                desired = options(db, None)
            config = cascade_config(
                {
                    "api": {"tag": "api", "listen": address, "services": ["HandlerService"]},
                    "inbounds": [
                        {
                            "tag": "exit",
                            "listen": "127.0.0.1",
                            "port": ports[1],
                            "protocol": "vless",
                            "settings": {"decryption": "none", "clients": []},
                        }
                    ],
                    "outbounds": [{"protocol": "blackhole"}],
                },
                role="exit",
                cascade_clients=desired["cascade_clients"],
            )
            path = tmp_path / "core.json"
            path.write_text(json.dumps(config))
            process = subprocess.Popen([executable, "run", "-c", str(path)])
            running.callback(process.wait, timeout=5)
            running.callback(process.terminate)
            node.api = XRay("127.0.0.1", ports[0])
            running.callback(node.api._channel.close)
            grpc.channel_ready_future(node.api._channel).result(timeout=5)
            reported = desired["torrent_revision"]

        monkeypatch.setattr(job, "restart_node", restart)
        restart(2, manual=False)
        assert present()
        with sessions.begin() as db:
            db.get(User, 1).status = "expired"
            db.flush()
            target = options(db, None)["torrent_revision"]
        with pytest.raises(TimeoutError, match="snapshot lost"):
            torrent_hot.sync(sessions, 2, node, "session", reported, target)
        assert not present()
        with sessions.begin() as db:
            db.get(User, 1).status = "active"
        job.poll()
        assert reported == original["torrent_revision"]
        assert present()
