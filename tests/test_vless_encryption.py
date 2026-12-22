"""NPVPN-2657: клиентский ключ VLESS Encryption берётся из settings.encryption инбаунда."""

from __future__ import annotations

import logging

import pytest

from tests.test_host_balancing_db import db as _load_panel  # noqa: F401

# isort: split
from app.xray.config import XRayConfig
from app.xray.vless_encryption import inbound_client_encryption

KEY = "mlkem768x25519plus.native.0rtt.client-key"
SERVER = "mlkem768x25519plus.native.600s.server-key"


def _inbound(**settings) -> dict:
    return {"tag": "VLESS_ENC", "protocol": "vless", "settings": settings}


@pytest.mark.parametrize("settings", [{}, {"decryption": "none"}, {"decryption": ""}])
def test_without_server_encryption_clients_get_none(settings, caplog):
    with caplog.at_level(logging.WARNING, logger="app.xray"):
        assert inbound_client_encryption(_inbound(**settings)) == "none"
    assert not caplog.records


def test_inbound_without_settings_gives_none():
    assert inbound_client_encryption({"tag": "VLESS_ENC", "protocol": "vless"}) == "none"


def test_server_pair_gives_client_key(caplog):
    with caplog.at_level(logging.WARNING, logger="app.xray"):
        assert inbound_client_encryption(_inbound(decryption=SERVER, encryption=KEY)) == KEY
    assert not caplog.records


@pytest.mark.parametrize("encryption", [None, "", "none"])
def test_server_without_client_key_keeps_none_and_warns(encryption, caplog):
    """Уже заведённый инбаунд с decryption без пары: панель не падает, клиенты получают none, как раньше."""
    settings = {"decryption": SERVER}
    if encryption is not None:
        settings["encryption"] = encryption
    with caplog.at_level(logging.WARNING, logger="app.xray"):
        assert inbound_client_encryption(_inbound(**settings)) == "none"
    assert [r.levelno for r in caplog.records] == [logging.ERROR]
    assert "VLESS_ENC" in caplog.text and "settings.encryption is missing" in caplog.text


def test_client_key_without_server_decryption_is_ignored(caplog):
    with caplog.at_level(logging.WARNING, logger="app.xray"):
        assert inbound_client_encryption(_inbound(decryption="none", encryption=KEY)) == "none"
    assert [r.levelno for r in caplog.records] == [logging.WARNING]
    assert "decryption is none" in caplog.text


def test_non_string_client_key_gives_none(caplog):
    with caplog.at_level(logging.WARNING, logger="app.xray"):
        assert inbound_client_encryption(_inbound(decryption=SERVER, encryption={"key": KEY})) == "none"
    assert [r.levelno for r in caplog.records] == [logging.ERROR]
    assert "must be a string" in caplog.text


def _ws(path: str) -> dict:
    return {"network": "ws", "security": "none", "wsSettings": {"path": path}}


def test_xray_config_puts_client_key_into_resolved_vless_inbound():
    """Сырой Core config → словарь инбаунда, из которого строится подписка (app/xray/config.py)."""
    raw = {
        "inbounds": [
            {
                "tag": "VLESS_ENC",
                "protocol": "vless",
                "port": 443,
                "settings": {"clients": [], "decryption": SERVER, "encryption": KEY},
                "streamSettings": _ws("/enc"),
            },
            {
                "tag": "VLESS_PLAIN",
                "protocol": "vless",
                "port": 444,
                "settings": {"clients": [], "decryption": "none"},
                "streamSettings": _ws("/plain"),
            },
            {
                "tag": "TROJAN",
                "protocol": "trojan",
                "port": 445,
                "settings": {"clients": []},
                "streamSettings": _ws("/t"),
            },
        ],
        "outbounds": [{"tag": "direct", "protocol": "freedom"}],
    }

    inbounds = XRayConfig(raw).inbounds_by_tag

    assert inbounds["VLESS_ENC"]["encryption"] == KEY
    assert inbounds["VLESS_PLAIN"]["encryption"] == "none"
    assert "encryption" not in inbounds["TROJAN"]
