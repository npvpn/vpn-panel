"""Loopback-only REALITY smoke test. Requires openssl, Xray and Python 3.11+."""

import argparse
import contextlib
import json
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from uuid import UUID

from benchmark_torrent_cascade import Config, generator


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def inbound(tag, number, clients):
    return dict(
        tag=tag, protocol="vless", listen="127.0.0.1", port=number, settings=dict(decryption="none", clients=clients)
    )


@contextlib.contextmanager
def process(args):
    with subprocess.Popen(args, stdout=subprocess.DEVNULL) as child:
        try:
            time.sleep(0.25)
            if child.poll() is not None:
                raise RuntimeError("local fixture failed to start")
            yield child
        finally:
            child.terminate()


def check_disconnect(stack, registry, server, api, access, entry, users):
    # The first core acts as the client transport generator. The second
    # authenticates personal VLESS accounts, as a public-facing entry would.
    def connect(user):
        dest = stack.enter_context(socket.socket())
        dest.settimeout(4)
        dest.bind(("127.0.0.1", 0))
        dest.listen()
        client = stack.enter_context(socket.create_connection(("127.0.0.1", entry), timeout=4))
        client.sendall(
            bytes([0])
            + UUID(user["id"]).bytes
            + bytes([0, 1])
            + dest.getsockname()[1].to_bytes(2, "big")
            + bytes([1, 127, 0, 0, 1])
            + b"hello"
        )
        peer = stack.enter_context(dest.accept()[0])
        peer.settimeout(3)
        assert peer.recv(5, socket.MSG_WAITALL) == b"hello"
        peer.sendall(b"hello")
        assert client.recv(7, socket.MSG_WAITALL).endswith(b"hello")
        return client, peer

    other, live = connect(users[1])
    targets = [connect(users[0])[1] for _ in range(2)]
    for _ in range(50):
        lines = access.read_text().splitlines()
        if sum(line.endswith("email: 1.u") for line in lines) >= 2:
            break
        time.sleep(0.05)
    for line in lines:
        registry.observe(line)
    registry.pin()
    api.remove_inbound_user(tag="exit", email="1.u", timeout=3)
    result = registry.disconnect(server, "exit", "1.u", time.time() + 4)
    assert result["closed"] and not result["remaining"], result
    for peer in targets:
        try:
            assert not peer.recv(1)
        except ConnectionResetError:
            pass
    live.sendall(b"live")
    assert other.recv(4, socket.MSG_WAITALL) == b"live"
    try:
        connect(users[0])
    except (TimeoutError, ConnectionResetError):
        print("personal transport", result, "both transfers stopped, second account alive, retry denied")
    else:
        raise AssertionError("saved key still works")


def check(core, transport, root, deny, hot=False, disconnect=False):
    generate = generator()
    if hot or disconnect:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from app.xray.torrent_hot import apply_delta
        from xray_api import XRay
        from xray_api.types.account import VLESSAccount

        active = {}
    target, entry, exit_port = port(), port(), port()
    tls = root / "local.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-nodes",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:prime256v1",
            "-subj",
            "/CN=localhost",
            "-keyout",
            tls,
            "-out",
            tls,
        ],
        check=True,
        stderr=subprocess.DEVNULL,
    )
    keys = subprocess.check_output([core, "x25519"], text=True).splitlines()
    private, public = (line.split()[-1] for line in keys[:2])
    short = "01234567"
    users = [dict(id=str(UUID(int=i)), email=f"{i}.u") for i in (1, 11)]
    accounts = {u["email"]: str(UUID(int=i + 100)) for i, u in enumerate(users)}
    route = dict(
        entry_inbound_tag="entry",
        exit_node_id=1,
        cascade_inbound_tag="exit",
        address="127.0.0.1",
        port=exit_port,
        public_key=public,
        short_id=short,
        sni="localhost",
    )
    stream = dict(
        network=transport,
        security="reality",
        realitySettings=dict(
            dest=f"127.0.0.1:{target}", serverNames=["localhost"], privateKey=private, shortIds=[short]
        ),
    )
    if transport == "xhttp":
        route["xhttp_settings"] = stream["xhttpSettings"] = dict(path="/test")
    listener = inbound("exit", exit_port, [])
    listener["streamSettings"] = stream
    clients = [
        dict(uuid=uid, inbound_tag="exit", email="cascade-service" + str(i)) for i, uid in enumerate(accounts.values())
    ]
    if disconnect:
        for client, user in zip(clients, users):
            client["email"] = user["email"]
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "node"))
        from torrent_sockets import Registry
    with contextlib.ExitStack() as stack:
        stack.enter_context(
            process(
                ["openssl", "s_server", "-accept", f"127.0.0.1:{target}", "-cert", tls, "-alpn", "h2,http/1.1", "-www"]
            )
        )
        for role, ib, kwargs in [
            ("exit", listener, dict(cascade_clients=clients)),
            ("entry", inbound("entry", entry, users), dict(entry_routes=[route], personal={"entry": accounts})),
        ]:
            if hot:
                if role == "exit":
                    kwargs["cascade_clients"] = clients[:1]
                else:
                    kwargs["personal"] = {"entry": dict(list(accounts.items())[:1])}
                    ib["settings"]["clients"] = users[:1]
            cfg = generate(
                Config(
                    inbounds=[ib],
                    outbounds=[dict(protocol="freedom", tag="DIRECT")],
                    log=dict(access=str(root / role), error=str(root / "errors"), loglevel="info"),
                ),
                role=role,
                **kwargs,
            )
            if deny and role == "exit":
                cfg["outbounds"].append(dict(protocol="blackhole", tag="TORRENT"))
                cfg["routing"] = {"rules": [dict(type="field", inboundTag=["exit"], outboundTag="TORRENT")]}
            if hot or disconnect:
                control = port()
                cfg["api"] = dict(services=["HandlerService", "RoutingService"], tag="API")
                cfg["inbounds"].append(
                    dict(
                        listen="127.0.0.1",
                        port=control,
                        protocol="dokodemo-door",
                        settings=dict(address="127.0.0.1"),
                        tag="control",
                    )
                )
                cfg.setdefault("routing", {}).setdefault("rules", []).insert(
                    0, dict(type="field", inboundTag=["control"], outboundTag="API")
                )
                api = XRay("127.0.0.1", control)
                stack.callback(api._channel.close)
                active[role] = (
                    api,
                    dict(
                        instance=role,
                        routing=cfg["routing"],
                        clients=[["exit", "cascade-service0"]] if role == "exit" else [],
                        flows={"exit": "" if transport == "xhttp" else "xtls-rprx-vision"},
                        outbounds=[ob["tag"] for ob in cfg["outbounds"] if ob["tag"].startswith("CASCADE_OUT_p_")],
                    ),
                )
            path = root / (role + ".json")
            path.write_text(json.dumps(cfg))
            child = stack.enter_context(process([core, "run", "-config", path]))
            if disconnect and role == "exit":
                server = child
                registry = Registry(cfg)
                registry.start(server)
                stack.callback(registry.stop)
        if disconnect:
            return check_disconnect(stack, registry, server, active["exit"][0], root / "exit", entry, users)
        for i, user in enumerate(users):
            if hot and i == 1:
                api, state = active["exit"]
                new_exit = apply_delta(api, core, state, dict(cascade_clients=clients))
                assert apply_delta(api, core, state, dict(cascade_clients=clients)) == new_exit
                api, state = active["entry"]
                api.add_inbound_user(tag="entry", user=VLESSAccount(**user), timeout=3)
                options = dict(entry_routes=[route], personal={"entry": accounts}, strategy="random")
                updated = apply_delta(api, core, state, options)
                assert len(updated["outbounds"]) == 2
                assert apply_delta(api, core, state, options) == updated
                assert apply_delta(api, core, {**state, **updated}, options) == updated

            with socket.socket() as dest:
                dest.settimeout(15)
                dest.bind(("127.0.0.1", 0))
                dest.listen()
                number = dest.getsockname()[1]
                with socket.create_connection(("127.0.0.1", entry), timeout=3) as client:
                    client.sendall(
                        bytes([0])
                        + UUID(user["id"]).bytes
                        + bytes([0, 1])
                        + number.to_bytes(2, "big")
                        + bytes([1, 127, 0, 0, 1])
                        + b"local"
                    )
                    if deny:
                        client.settimeout(20)
                        while client.recv(1024):
                            pass
                    else:
                        with dest.accept()[0] as peer:
                            peer.settimeout(3)
                            assert peer.recv(5, socket.MSG_WAITALL) == b"local"
                time.sleep(0.1)
                lines = (root / "exit").read_text().splitlines()
                assert any(
                    f"127.0.0.1:{number} " in line
                    and (not deny or "TORRENT]" in line)
                    and line.endswith(f"email: cascade-service{i}")
                    for line in lines
                ), lines
        if hot:
            api, state = active["entry"]
            before = {**state, **updated}
            reduced = apply_delta(
                api, core, before, dict(options, personal={"entry": dict(list(accounts.items())[:1])})
            )
            assert reduced["outbounds"] == state["outbounds"]
            api, state = active["exit"]
            assert apply_delta(api, core, {**state, **new_exit}, dict(cascade_clients=clients[:1]))["clients"] == [
                ("exit", "cascade-service0")
            ]
        print(transport, "both clients isolated")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("xray")
    parser.add_argument("--deny", action="store_true")
    parser.add_argument("--hot", action="store_true")
    parser.add_argument("--disconnect", action="store_true")
    args = parser.parse_args()
    if args.disconnect and (args.hot or args.deny):
        parser.error("--disconnect requires a standalone run")
    for network in ("tcp", "xhttp"):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            try:
                check(args.xray, network, root, args.deny, args.hot, args.disconnect)
            except Exception:
                for name in ("entry", "exit", "errors"):
                    if (root / name).exists():
                        print((root / name).read_text()[-2000:])
                raise
