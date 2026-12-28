"""One interactive HAProxy/TCP or XHTTP cascade test. Dry run unless --disconnect-one is supplied."""

import argparse
import ipaddress
import os
import re
import select
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

LOG = Path("/var/lib/marzban-node/access.log")
TAG = "VLESS_TCP_REALITY_SELF"
XHTTP_TAG = "VLESS_XHTTP_REALITY_INPUT_RU_PROD_06"
CASCADE = "CASCADE_OUT_31_VLESS_TCP_REALITY_OUTPUT_SG_PROD_01"
DOWNLOAD = re.compile(rb"tcp:[a-zA-Z0-9.-]+\.gvt1\.com:443")


def snapshot(local, peer, port):
    # The log has no local IP. Count candidates across all listening addresses first.
    query = f"( sport = :443 and dst {peer} and dport = :{port} )"
    rows = subprocess.check_output(
        ["/usr/bin/ss", "-HtnpeiO", "state", "established", query], text=True, timeout=3
    ).splitlines()
    if not rows:
        return None
    if len(rows) != 1:
        raise SystemExit("Несколько совпадений, остановка.")
    row = rows[0]
    owner = re.search(r'users:\(\("xray",pid=(\d+),fd=(\d+)\)\)', row)
    ids = re.search(r"ino:(\d+) sk:([a-fA-F0-9]+)\b", row)
    sent = re.search(r"\bbytes_acked:(\d+)", row)
    if not owner or not ids or not sent:
        raise SystemExit("Не удалось проверить владельца, cookie или счётчик. Остановка.")
    pid, fd = owner.groups()
    inode, cookie = ids.groups()
    if os.readlink(f"/proc/{pid}/fd/{fd}") != f"socket:[{inode}]":
        raise SystemExit("Сокет сменился.")
    mapped = "[::ffff:" + str(local) + "]:443" in row
    if not mapped and f"{local}:443" not in row.split():
        raise SystemExit("Неизвестный формат адреса.")
    return (pid, fd, inode, cookie, mapped), int(sent.group(1))


def destroy(local, peer, port, identity):
    # inet_diag_req_v2: keep the original cookie in the kernel lookup.
    cookie = int(identity[3], 16)
    if not 0 < cookie < 2**64 - 1:
        raise SystemExit("Некорректный cookie.")
    mapped = identity[4]
    family = socket.AF_INET6 if mapped else socket.AF_INET

    def addr(ip):
        return (b"\x00" * 10 + b"\xff\xff" + ip.packed) if mapped else ip.packed.ljust(16, b"\x00")

    req = struct.pack("=BBBBI", family, socket.IPPROTO_TCP, 0, 0, 2)
    req += struct.pack("!HH", 443, port) + addr(local) + addr(peer)
    req += struct.pack("=III", 0, cookie & 0xFFFFFFFF, cookie >> 32)
    # NETLINK_SOCK_DIAG, SOCK_DESTROY, NLM_F_REQUEST | NLM_F_ACK.
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 4) as diag:
        diag.settimeout(3)
        diag.sendto(struct.pack("=IHHII", 16 + len(req), 21, 5, 1, 0) + req, (0, 0))
        data, sender = diag.recvfrom(4096)
        size, kind, _, seq, _, code = struct.unpack_from("=IHHIIi", data)
        if sender[0] or kind != 2 or seq != 1 or size < 20:
            raise SystemExit("Нет подтверждения ядра. Не повторяйте по старому порту.")
        if code:
            raise OSError(-code, os.strerror(-code))


def matcher(peer, email, xhttp):
    route = f"{XHTTP_TAG} -> {CASCADE}" if xhttp else f"{TAG} >> DIRECT"
    return re.compile(
        rb" from (?:tcp:)?"
        + re.escape(str(peer).encode())
        + rb":(\d+) accepted "
        + DOWNLOAD.pattern
        + re.escape(f" [{route}] email: {email}".encode())
        + rb"$"
    )


def check_records(records, peer, port, email, xhttp):
    # XHTTP can carry multiple requests on one transport. Refuse ambiguous use.
    endpoint = re.compile(rb" from (?:tcp:)?" + re.escape(f"{peer}:{port} ".encode()))
    allowed = tuple(f" [{XHTTP_TAG} -> {tag}] email: {email}".encode() for tag in (CASCADE, "BLOCK"))
    for line in records.splitlines():
        if endpoint.search(line) and (not xhttp or not line.endswith(allowed)):
            raise SystemExit("Повтор порта или неоднозначный пользователь/маршрут. Отмена.")


def find_download(log, local, peer, email, xhttp, diagnose=False):
    end = time.monotonic() + 90
    log.seek(0, 2)
    excluded = set()
    if xhttp:
        rows = subprocess.check_output(
            ["/usr/bin/ss", "-Htn", "state", "established", f"( sport = :443 and dst {peer} )"],
            text=True,
            timeout=5,
        )
        excluded = {int(row.split()[-1].rsplit(":", 1)[1]) for row in rows.splitlines() if row.strip()}
        print("Исключено уже открытых TCP-соединений:", len(excluded))
    initial_ports = excluded.copy()
    suffix = f" email: {email}".encode()
    observed = 0

    def report(line, reason):
        nonlocal observed
        if not diagnose or not line.rstrip().endswith(suffix):
            return
        observed += 1
        parts = line.decode(errors="replace").split()
        if len(parts) >= 6:
            print(parts[1], parts[3], parts[5], "—", reason, flush=True)

    if diagnose:
        print("Диагностика, разрыв отключён. Показываю только новые записи указанного аккаунта.", flush=True)
    print("Ожидаю до 90 с. Теперь подключите VPN на телефоне и начните загрузку Google Play.", flush=True)
    pattern = matcher(peer, email, xhttp)
    source = re.compile(rb" from (?:tcp:)?" + re.escape(str(peer).encode()) + rb":(\d+) ")
    while time.monotonic() < end:
        pos = log.tell()
        line = log.readline()
        if not line.endswith(b"\n"):
            log.seek(pos)
            if not os.path.samestat(os.fstat(log.fileno()), LOG.stat()) or LOG.stat().st_size < pos:
                raise SystemExit("Журнал сменился. Запустите тест заново.")
            time.sleep(0.1)
            continue
        src = source.search(line)
        if not src:
            if diagnose:
                report(line, "другой IP или формат источника")
            continue
        port = int(src[1])
        if port in excluded:
            report(line, "порт открыт до запуска" if port in initial_ports else "конфликт пользователя или маршрута")
            continue
        if not pattern.search(line):
            if xhttp:
                try:
                    check_records(line, peer, port, email, True)
                except SystemExit:
                    excluded.add(port)
            if diagnose:
                if port in excluded:
                    report(line, "другой маршрут или пользователь")
                elif b" accepted udp:" in line:
                    report(line, "UDP, ожидается TCP")
                elif not re.search(rb" accepted " + DOWNLOAD.pattern + rb" ", line):
                    report(line, "другой адрес назначения, ожидается *.gvt1.com:443")
                else:
                    report(line, "не совпадает маршрут или формат записи")
            continue
        first = snapshot(local, peer, port)
        if diagnose:
            report(
                line,
                f"подходит по журналу и сокету, sk={first[0][3]}"
                if first
                else "нет сокета на указанном IP ноды и порту 443",
            )
            continue
        if first:
            print(line.decode().strip())
            return port, first
    if diagnose:
        print(f"Записей аккаунта за время наблюдения: {observed}. Ничего не закрыто.")
        return None
    raise SystemExit("Свежая загрузка не найдена. Ничего не закрыто.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("local", type=ipaddress.IPv4Address)
    parser.add_argument("peer", type=ipaddress.IPv4Address)
    parser.add_argument("email")
    parser.add_argument("--xhttp", action="store_true", help="Only fresh RU_PROD_06 to SG_PROD_01 XHTTP connections")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--disconnect-one", action="store_true")
    mode.add_argument(
        "--diagnose", action="store_true", help="Explain skipped records for this account without disconnecting"
    )
    args = parser.parse_args()
    local, peer = args.local, args.peer
    with LOG.open("rb") as log:
        result = find_download(log, local, peer, args.email, args.xhttp, args.diagnose)
        if result is None:
            return
        port, (identity, initial) = result

        def verify(previous):
            time.sleep(2)
            result = snapshot(local, peer, port)
            if not result or result[0] != identity or result[1] - previous < 65536:
                raise SystemExit("Сокет сменился, исчез или мало трафика. Ничего не закрыто.")
            print(
                f"{local}:443 ← {peer}:{port}  Xray PID={identity[0]} ino={identity[2]} sk={identity[3]}  +{result[1] - previous} байт"
            )
            return result[1]

        after = verify(initial)
        if not args.disconnect_one:
            print("Проверка без разрыва.")
            return
        token = f"STOP {port} {identity[3]}"
        print(f"Для разрыва одного сокета за 15 с введите {token} или Enter для отмены", flush=True)
        if not sys.stdin.isatty() or not select.select([sys.stdin], [], [], 15)[0] or input().strip() != token:
            raise SystemExit("Отмена.")
        verify(after)
        stat = LOG.stat()
        unread = stat.st_size - log.tell()
        if not os.path.samestat(os.fstat(log.fileno()), stat) or not 0 <= unread <= 32 * 1024 * 1024:
            raise SystemExit("Журнал сменился или слишком большой интервал проверки.")
        records = log.read(unread)
        if len(records) != unread or (records and not records.endswith(b"\n")):
            raise SystemExit("Не удалось полностью проверить журнал. Отмена.")
        check_records(records, peer, port, args.email, args.xhttp)
        destroy(local, peer, port, identity)
        print("Ядро подтвердило разрыв одного сокета.")
        time.sleep(1)
        final = snapshot(local, peer, port)
        print(
            "Старого сокета нет в ESTABLISHED."
            if not final or final[0] != identity
            else "Сокет ещё виден, проверьте вручную."
        )


if __name__ == "__main__":
    main()
