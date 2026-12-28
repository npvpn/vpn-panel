"""Bounded local Xray cascade benchmark. Linux, Python 3.11+, openssl."""

import argparse
import asyncio
import json
import os
import resource
import socket
import ssl
import subprocess
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path
from uuid import UUID, uuid4

from benchmark_torrent_cascade import Config, generator
from check_torrent_cascade import inbound, port, process

HOST = "127.0.0.1"
RESPONDER = "192.0.2.1"
REQUEST = b"?" * 64


def parse():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--xray", default="xray")
    parser.add_argument("--mode", choices=["shared", "personal"], default="personal")
    parser.add_argument("--users", type=int, default=10)
    parser.add_argument("--connections", type=int, default=1, help="per active account")
    parser.add_argument("--registered", type=int, help="including inactive accounts")
    parser.add_argument("--seconds", type=int, default=10)
    parser.add_argument("--mbps", type=float, default=5, help="total response payload limit")
    parser.add_argument("--plan", action="store_true")
    args = parser.parse_args()
    if args.registered is None:
        args.registered = args.users
    if not 1 <= args.users <= 300 or not 1 <= args.connections <= 10 or args.users * args.connections > 1000:
        parser.error("use 1–300 users, 1–10 connections each, at most 1000 total")
    if not args.users <= args.registered <= 10000:
        parser.error("registered must be between users and 10000")
    if not 1 <= args.seconds <= 300 or not 0.1 <= args.mbps <= 50:
        parser.error("use 1–300 seconds and 0.1–50 Mbps")
    return args


async def launch(stack, root, args, users, clients):
    core = args.xray
    generate = generator()
    target, entry, remote, sink = port(), port(), port(), port()
    if len({target, entry, remote, sink}) != 4:
        raise RuntimeError("port collision, retry")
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
        timeout=10,
    )
    keys = subprocess.check_output([core, "x25519"], text=True, timeout=5).splitlines()
    private, public = (line.split()[-1] for line in keys[:2])
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.set_alpn_protocols(["h2", "http/1.1"])
    context.load_cert_chain(tls)
    # A serial openssl s_server stalls concurrent REALITY handshakes.
    target_server = await asyncio.start_server(
        lambda _, writer: writer.transport.abort(), HOST, target, ssl=context, backlog=1024
    )
    stack.callback(target_server.close)
    route = dict(
        entry_inbound_tag="entry",
        exit_node_id=1,
        cascade_inbound_tag="exit",
        address=HOST,
        port=remote,
        public_key=public,
        short_id="01234567",
        sni="localhost",
        uuid=clients[0]["uuid"],
    )
    listener = inbound("exit", remote, [])
    listener["streamSettings"] = dict(
        network="tcp",
        security="reality",
        realitySettings=dict(
            dest=f"{HOST}:{target}", serverNames=["localhost"], privateKey=private, shortIds=[route["short_id"]]
        ),
    )
    personal = {}
    if args.mode == "personal":
        personal["entry"] = {u["email"]: c["uuid"] for u, c in zip(users, clients, strict=True)}
    children = {}
    for role, ib, options in [
        ("exit", listener, dict(cascade_clients=clients)),
        ("entry", inbound("entry", entry, users), dict(entry_routes=[route], personal=personal)),
    ]:
        cfg = generate(
            Config(
                inbounds=[ib],
                outbounds=[
                    dict(protocol="socks", tag="SINK", settings=dict(servers=[dict(address=HOST, port=sink)]))
                    if role == "exit"
                    else dict(protocol="blackhole", tag="UNROUTED")
                ],
                log=dict(access=str(root / role), error=str(root / "errors"), loglevel="warning"),
            ),
            role=role,
            **options,
        )
        path = root / (role + ".json")
        path.write_text(json.dumps(cfg))
        children[role] = stack.enter_context(process([core, "run", "-config", path]))
        async with asyncio.timeout(45):
            while True:
                if children[role].poll() is not None:
                    raise RuntimeError(f"{role} exited before readiness")
                try:
                    _, writer = await asyncio.open_connection(HOST, ib["port"])
                except ConnectionRefusedError:
                    await asyncio.sleep(0.05)
                    continue
                writer.close()
                await writer.wait_closed()
                break
    return entry, children, sink


def usage(pid):
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    cpu = (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
    rss = int(fields[21]) * os.sysconf("SC_PAGE_SIZE") / 2**20
    return cpu, round(rss, 2)


async def measure(args, entry, users, children, sink):
    count = args.users * args.connections
    # Pace requests for fixed-size replies. No external URL, DNS or proxy selection.
    size = min(16384, int(args.mbps * 125000 / count))
    interval = size * count / (args.mbps * 125000)
    payload = b"x" * size
    writers = []

    async def echo(reader, writer):
        try:
            # Terminal SOCKS fixture: validate the synthetic destination, never dial it.
            if await reader.readexactly(3) != bytes([5, 1, 0]):
                return
            writer.write(bytes([5, 0]))
            request = await reader.readexactly(10)
            if request != bytes([5, 1, 0, 1]) + socket.inet_aton(RESPONDER) + sink.to_bytes(2, "big"):
                return
            writer.write(bytes([5, 0, 0]) + request[3:])
            while await reader.readexactly(len(REQUEST)) == REQUEST:
                writer.write(payload)
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    limit = asyncio.Semaphore(100)

    async def connect(uid, dest):
        async with limit, asyncio.timeout(12):
            reader, writer = await asyncio.open_connection(HOST, entry)
            writers.append(writer)
            # VLESS TCP request to our local responder only.
            writer.write(
                bytes([0])
                + UUID(uid).bytes
                + bytes([0, 1])
                + dest.to_bytes(2, "big")
                + bytes([1])
                + socket.inet_aton(RESPONDER)
                + REQUEST
            )
            if await reader.readexactly(2 + size) != b"\x00\x00" + payload:
                raise RuntimeError("unexpected warmup response")
            return reader, writer

    async with await asyncio.start_server(echo, HOST, sink, backlog=1024) as server:
        dest = server.sockets[0].getsockname()[1]
        try:
            start = time.monotonic()
            streams = await asyncio.gather(*(connect(users[i % args.users]["id"], dest) for i in range(count)))
            warmup = time.monotonic() - start
            processes = {k: v.pid for k, v in children.items()} | {"generator": os.getpid()}
            baseline = {k: usage(pid) for k, pid in processes.items()}
            start = time.monotonic()
            deadline = start + args.seconds
            latency = []

            async def pump(i, reader, writer):
                due = start + interval * i / count
                while due < deadline:
                    await asyncio.sleep(max(0, due - time.monotonic()))
                    sent = time.monotonic()
                    if sent >= deadline:
                        break
                    writer.write(REQUEST)
                    if await reader.readexactly(size) != payload:
                        raise RuntimeError("invalid payload")
                    latency.append((time.monotonic() - sent) * 1000)
                    due = max(due + interval, time.monotonic())

            async with asyncio.timeout(args.seconds + 5):
                await asyncio.gather(*(pump(i, *s) for i, s in enumerate(streams)))
            elapsed = time.monotonic() - start
            latency.sort()
            stats = {}
            for name, pid in processes.items():
                cpu, rss = usage(pid)
                stats[name] = dict(cpu_one_core_pct=round(100 * (cpu - baseline[name][0]) / elapsed, 2), rss_mib=rss)
            return dict(
                warmup_s=round(warmup, 2),
                seconds=round(elapsed, 2),
                replies=len(latency),
                mbps=round(size * len(latency) / elapsed / 125000, 3),
                p95_ms=round(latency[int(len(latency) * 0.95)], 3),
                processes=stats,
            )
        finally:
            for writer in writers:
                writer.close()


async def main():
    args = parse()
    users = [dict(id=str(uuid4()), email=f"{i}.bench") for i in range(args.registered)]
    clients = [
        dict(uuid=str(uuid4()), inbound_tag="exit", email=f"cascade-{i}")
        for i in range(args.registered if args.mode == "personal" else 1)
    ]
    plan = dict(
        host=HOST,
        mode=args.mode,
        accounts=len(users),
        active=args.users,
        exit_accounts=len(clients),
        connections=args.connections * args.users,
        target_mbps=args.mbps,
    )
    if args.plan:
        print(json.dumps(plan))
        return
    if resource.getrlimit(resource.RLIMIT_NOFILE)[0] < plan["connections"] * 2 + 128:
        raise SystemExit("insufficient file descriptors: reduce --connections")
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        root = Path(tmp)
        before = time.monotonic()
        entry, children, sink = await launch(stack, root, args, users, clients)
        startup = time.monotonic() - before
        # Spread active users over the entire rule list.
        indexes = [i * args.registered // args.users for i in range(args.users)]
        active = [users[i] for i in indexes]
        exits = [clients[i] for i in indexes] if args.mode == "personal" else clients
        try:
            stats = await measure(args, entry, active, children, sink)
            stats["setup_s"] = round(startup, 2)
        except Exception:
            print((root / "errors").read_text()[-2400:])
            raise
        for role, expected in (("entry", active), ("exit", exits)):
            seen = {line.split("email: ")[-1] for line in (root / role).read_text().splitlines() if "email: " in line}
            if seen != {u["email"] for u in expected}:
                raise RuntimeError(f"{role}: expected {len(expected)} identities, got {len(seen)}")
            stats[role + "_verified"] = len(seen)
        print(json.dumps(plan | stats))


if __name__ == "__main__":
    asyncio.run(main())
