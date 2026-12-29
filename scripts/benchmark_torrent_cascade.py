"""Generate synthetic entry configs and validate locally, without external traffic."""

import argparse
import copy
import json
import resource
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import ModuleType
from uuid import UUID


def generator():
    # Keep the harness independent of FastAPI, DB and production settings.
    for name in ("app", "app.xray"):
        package = ModuleType(name)
        package.__path__ = [str(Path(__file__).resolve().parents[1].joinpath(*name.split(".")))]
        sys.modules[name] = package
    from app.xray.cascade_config import cascade_config

    return cascade_config


class Config(dict):
    def copy(self):
        return copy.deepcopy(self)


def sample(users, locations, exits, transport, strategy):
    routes, accounts = [], {}
    for location in range(locations):
        entry = f"entry{location}"
        if users:
            accounts[entry] = {f"{i}.u": str(UUID(int=location * users + i + 1)) for i in range(users)}
        for index in range(exits):
            route = dict(
                entry_inbound_tag=entry,
                exit_node_id=index,
                cascade_inbound_tag="exit",
                address="127.0.0.1",
                port=8443 + index,
                uuid=str(UUID(int=index + 1)),
                public_key="CiesJAGp72dRe8knTFxl-u6WCQMrwj4Q_Zf5LRdM7lc",
                short_id="01234567",
                sni="localhost",
            )
            if transport == "xhttp":
                route["xhttp_settings"] = {"path": "/test"}
            routes.append(route)
    return generator()(
        Config(inbounds=[], outbounds=[{"tag": "DIRECT", "protocol": "freedom"}]),
        role="entry",
        entry_routes=routes,
        personal=accounts,
        strategy=strategy,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("xray")
    parser.add_argument("--start", action="store_true", help="measure local startup with probes disabled")
    parser.add_argument("--users", type=int, default=2)
    parser.add_argument("--locations", type=int, default=5)
    parser.add_argument("--exits", type=int, default=2)
    parser.add_argument("--transport", choices=["tcp", "xhttp"], default="tcp")
    parser.add_argument("--strategy", default="random")
    args = parser.parse_args()
    start = time.monotonic()
    config = sample(args.users, args.locations, args.exits, args.transport, args.strategy)
    if args.start:
        if args.strategy != "random":
            parser.error("--start requires random strategy to avoid network probes")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            addr = sock.getsockname()
        config["inbounds"] = [
            dict(listen=addr[0], port=addr[1], tag="entry0", protocol="socks", settings={"auth": "noauth"})
        ]
    data = json.dumps(config, separators=(",", ":")).encode()
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp, "entry.json")
        path.write_bytes(data)
        now = time.monotonic()
        subprocess.run([args.xray, "run", "-test", "-config", str(path)], check=True, timeout=60)
        print(
            dict(
                users=args.users,
                outbounds=len(config["outbounds"]),
                bytes=len(data),
                generate_s=round(now - start, 3),
                validate_s=round(time.monotonic() - now, 3),
                max_rss_kib=resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss,
            )
        )

        if args.start:
            start = time.monotonic()
            with subprocess.Popen([args.xray, "run", "-config", str(path)], stdout=subprocess.DEVNULL) as child:
                try:
                    while child.poll() is None and time.monotonic() - start < 45:
                        try:
                            with socket.create_connection(addr, timeout=1):
                                break
                        except ConnectionRefusedError:
                            time.sleep(0.025)
                    else:
                        raise RuntimeError("no loopback listener")
                    print("startup_s", round(time.monotonic() - start, 3))
                finally:
                    child.terminate()
            print("peak_child_rss_kib", resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss)


if __name__ == "__main__":
    main()
