import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "socket_check", Path(__file__).parents[1] / "scripts/check_torrent_socket.py"
)
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)
LOCAL = "192.0.2.1"
PEER = "192.0.2.2"
ROUTE = "VLESS_XHTTP_REALITY_INPUT_RU_PROD_06 -> CASCADE_OUT_31_VLESS_TCP_REALITY_OUTPUT_SG_PROD_01"


def line(route=ROUTE, user="1.test", dest="tcp:rr1.gvt1.com:443"):
    return f"2026/12/18 04:00:29.813824 from {PEER}:47122 accepted {dest} [{route}] email: {user}\n".encode()


def test_download_requires_exact_route_user_and_tcp():
    matcher = check.matcher(PEER, "1.test", True)
    assert matcher.search(line())
    assert not matcher.search(line(user="1.test2"))
    assert not matcher.search(line(route=ROUTE + "1"))
    assert not matcher.search(line(dest="udp:rr1.gvt1.com:443"))
    assert not matcher.search(line(dest="tcp:rr1.gvt1.com.bad:443"))
    assert not matcher.search(line(route="VLESS_TCP_REALITY_SELF >> DIRECT"))
    assert check.matcher(PEER, "1.test", False).search(line(route="VLESS_TCP_REALITY_SELF >> DIRECT"))


def test_repeated_streams_require_same_identity_and_route():
    check.check_records(line() + line(dest="tcp:other:443"), PEER, 47122, "1.test", True)
    check.check_records(line(route=ROUTE.split(" -> ")[0] + " -> BLOCK"), PEER, 47122, "1.test", True)
    for conflict in (
        line(user="2.other"),
        line(route=ROUTE + "2"),
        line(route="OTHER -> BLOCK"),
        line().split(b" email:")[0] + b"\n",
    ):
        with pytest.raises(SystemExit):
            check.check_records(line() + conflict, PEER, 47122, "1.test", True)
    with pytest.raises(SystemExit):
        check.check_records(line(route="VLESS_TCP_REALITY_SELF >> DIRECT"), PEER, 47122, "1.test", False)


def test_diagnostics_explain_skips_and_never_disconnect(monkeypatch, tmp_path, capsys):
    import sys

    log = tmp_path / "access.log"
    log.write_bytes(line())
    monkeypatch.setattr(check, "LOG", log)
    monkeypatch.setattr(sys, "argv", ["check", LOCAL, PEER, "1.test", "--xhttp", "--diagnose"])

    def baseline(*a, **kw):
        with log.open("ab") as stream:
            stream.write(line(user="2.other").replace(b"47122", b"50000"))
            stream.write(line())
            stream.write(line().replace(PEER.encode(), b"192.0.2.3"))
            stream.write(line(dest="tcp:other:443").replace(b"47122", b"47123"))
            stream.write(line(dest="udp:rr1.gvt1.com:443").replace(b"47122", b"47123"))
            stream.write(line(route="OTHER -> DIRECT").replace(b"47122", b"47124"))
            stream.write(line().replace(b"47122", b"47124"))
            stream.write(line().replace(b"47122", b"47125"))
        return f"0 0 {LOCAL}:443 {PEER}:47122\n"

    monkeypatch.setattr(check.subprocess, "check_output", baseline)
    monkeypatch.setattr(
        check,
        "snapshot",
        lambda local, peer, port: (("1", "2", "3", "4", False), 42) if port == 47125 else pytest.fail(str(port)),
    )
    monkeypatch.setattr(check, "destroy", lambda *a: pytest.fail("unexpected destroy"))
    ticks = iter(range(0, 200))
    monkeypatch.setattr(check, "time", type("Clock", (), {"monotonic": lambda: next(ticks), "sleep": lambda _: None}))
    check.main()
    out = capsys.readouterr().out
    for reason in ("открыт до запуска", "другой IP", "другой адрес", "UDP", "другой маршрут", "конфликт", "подходит"):
        assert reason in out
    assert "2.other" not in out
    assert out.count("открыт до запуска") == 1


def test_diagnostics_cannot_disconnect(monkeypatch):
    import sys

    monkeypatch.setattr(sys, "argv", ["check", LOCAL, PEER, "1.test", "--diagnose", "--disconnect-one"])
    with pytest.raises(SystemExit) as exc:
        check.main()
    assert exc.value.code == 2


def test_snapshot_rejects_duplicate_peer_across_local_addresses(monkeypatch):
    def output(args, **kw):
        assert "src " not in args[-1]
        return "0 0 192.0.2.1:443 192.0.2.2:47122\n0 0 192.0.2.3:443 192.0.2.2:47122\n"

    monkeypatch.setattr(check.subprocess, "check_output", output)
    with pytest.raises(SystemExit, match="Несколько"):
        check.snapshot(LOCAL, PEER, 47122)
