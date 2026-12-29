"""Measure existing vs new VLESS connections across a HandlerService removal on loopback."""

import argparse
import json
import socket
import sys
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4

from check_torrent_cascade import inbound, port, process

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from xray_api import XRay


def check(core, root, haproxy=None, disconnect=False):
    api_port, entry_port = port(), port()
    uid, other = uuid4(), uuid4()
    other_port, trigger = port(), port()
    user = {"email": "1.local", "id": str(uid)}
    config = dict(
        log=dict(access=str(root / "access")),
        api=dict(services=["HandlerService"], tag="api"),
        inbounds=[
            inbound("entry", entry_port, [user, {"email": "2.local", "id": str(other)}]),
            inbound("neighbour", other_port, [user]),
            dict(
                tag="control",
                listen="127.0.0.1",
                port=api_port,
                protocol="dokodemo-door",
                settings=dict(address="127.0.0.1"),
            ),
        ],
        routing=dict(
            rules=[
                dict(type="field", inboundTag=["control"], outboundTag="api"),
                dict(type="field", inboundTag=["entry"], port=str(trigger), outboundTag="TORRENT"),
            ]
        ),
        outbounds=[dict(protocol="freedom", tag="direct"), dict(protocol="blackhole", tag="TORRENT")],
    )
    path = root / "config.json"
    path.write_text(json.dumps(config))
    with ExitStack() as stack, socket.socket() as dest:
        xray = stack.enter_context(process([core, "run", "-config", path]))
        if disconnect:
            sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "node"))
            from torrent_sockets import Registry

            registry = Registry(config)
            registry.start(xray)
            stack.callback(registry.stop)
        if haproxy:
            frontend = port()
            cfg = root / "haproxy.cfg"
            cfg.write_text(f"""defaults
    mode tcp
    timeout connect 3s
    timeout client 15s
    timeout server 15s
listen local
    bind 127.0.0.1:{frontend}
    server entry 127.0.0.1:{entry_port}
""")
            stack.enter_context(process([haproxy, "-db", "-f", cfg]))
            entry_port = frontend
        dest.settimeout(2)
        dest.bind(("127.0.0.1", 0))
        dest.listen()
        request = (
            bytes([0]) + uid.bytes + bytes([0, 1]) + dest.getsockname()[1].to_bytes(2, "big") + bytes([1, 127, 0, 0, 1])
        )
        address = ("127.0.0.1", entry_port)
        with socket.create_connection(address) as client:
            client.sendall(request + b"first")
            with dest.accept()[0] as peer:
                peer.settimeout(2)
                assert peer.recv(5, socket.MSG_WAITALL) == b"first"
                with socket.create_connection(address) as detect:
                    detect.sendall(request[:19] + trigger.to_bytes(2, "big") + request[21:] + b"test")
                    for _ in range(50):
                        lines = (root / "access").read_text().splitlines()
                        if any("TORRENT] email: 1.local" in line for line in lines):
                            break
                        time.sleep(0.05)
                    else:
                        raise AssertionError(lines)
                if disconnect:
                    for line in lines:
                        registry.observe(line)
                    registry.pin()
                api = XRay("127.0.0.1", api_port)
                api.remove_inbound_user(tag="entry", email=user["email"], timeout=3)
                api._channel.close()
                client.sendall(b"after")
                print("data after removal:", peer.recv(5, socket.MSG_WAITALL))
                if disconnect:
                    report = registry.disconnect(xray, "entry", user["email"], time.time() + 4)
                    print("TCP disconnect", report)
                    assert report["closed"] == 1 and not report["remaining"]
                    try:
                        assert not peer.recv(1)
                    except ConnectionResetError:
                        pass
                with socket.create_connection(address) as second:
                    second.sendall(request + b"retry")
                    try:
                        dest.accept()[0].close()
                    except TimeoutError:
                        print("no new connection reached destination within 2 s")
                    else:
                        raise AssertionError("saved key still works")

        for target, credential in [(entry_port, other), (other_port, uid)]:
            with socket.create_connection(("127.0.0.1", target)) as client:
                client.sendall(bytes([0]) + credential.bytes + request[17:] + b"other")
                with dest.accept()[0] as peer:
                    peer.settimeout(2)
                    assert peer.recv(5, socket.MSG_WAITALL) == b"other"
        print(
            "HAProxy" if haproxy else "direct",
            "TORRENT email matched, second account and neighbouring inbound reachable",
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("xray")
    parser.add_argument("--haproxy")
    parser.add_argument("--disconnect", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as temp:
        check(args.xray, Path(temp), args.haproxy, args.disconnect)
