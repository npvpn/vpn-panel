from copy import deepcopy
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from tests.test_host_balancing_db import db as _load_panel  # noqa: F401

# isort: split
from app.db import crud
from app.db.models import Base
from app.models.node import CascadeRouteModel, NodeCreate, NodeModify, NodeResponse
from app.services.route_catalog import validate_managed_bindings
from app.services.route_node_changes import RouteNodeConflict
from app.xray import operations
from app.xray.cascade_config import cascade_config


@pytest.fixture
def nodes(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'cascade.db'}")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        exit_node = crud.create_node(db, NodeCreate(name="Exit", address="198.51.100.8", role="exit"))
        entry_node = crud.create_node(db, NodeCreate(name="Entry", address="192.0.2.1", role="entry"))
        yield db, entry_node, exit_node
    engine.dispose()


def test_route_addresses_survive_save_and_choose_distinct_outbounds(nodes, monkeypatch):
    db, entry, exit_node = nodes
    routes = [
        CascadeRouteModel(
            exit_node_id=exit_node.id, entry_inbound_tag=tag, cascade_inbound_tag="exit", exit_address=address
        )
        for tag, address in [
            ("default", None),
            ("ipv4", "203.0.113.8"),
            ("ipv6", " 2001:0db8::8 "),
            ("dns", "exit.example.com"),
        ]
    ]
    crud.update_node(db, entry, NodeModify(cascade_routes=routes))
    db.expire_all()

    by_tag = {
        route.entry_inbound_tag: route.model_dump() for route in NodeResponse.model_validate(entry).cascade_routes
    }
    assert [by_tag[tag]["exit_address"] for tag in ("default", "ipv4", "ipv6", "dns")] == [
        None,
        "203.0.113.8",
        "2001:db8::8",
        "exit.example.com",
    ]
    assert exit_node.address == "198.51.100.8"

    inbound = {
        "tag": "exit",
        "protocol": "vless",
        "port": 8443,
        "streamSettings": {
            "network": "raw",
            "security": "reality",
            "realitySettings": {"privateKey": "key", "serverNames": ["example.org"]},
        },
    }
    config = {"inbounds": [inbound], "outbounds": []}
    monkeypatch.setattr(operations.xray, "config", config, raising=False)
    monkeypatch.setattr(
        operations.xray, "core", SimpleNamespace(get_x25519=lambda **_: {"public_key": "pubkey"}), raising=False
    )
    result = cascade_config(deepcopy(config), **operations._cascade_kwargs(db, entry))
    by_outbound = {out["tag"]: out["settings"]["vnext"][0] for out in result["outbounds"]}
    rules = {rule["inboundTag"][0]: rule["outboundTag"] for rule in result["routing"]["rules"]}
    assert {tag: by_outbound[out]["address"] for tag, out in rules.items()} == {
        "default": "198.51.100.8",
        "ipv4": "203.0.113.8",
        "ipv6": "2001:db8::8",
        "dns": "exit.example.com",
    }

    changed = [route.model_dump() for route in routes]
    changed[1]["exit_address"] = " "
    crud.update_node(db, entry, NodeModify.model_validate({"cascade_routes": changed}))
    resolved = {route["entry_inbound_tag"]: route for route in operations._cascade_kwargs(db, entry)["entry_routes"]}
    assert resolved["ipv4"]["address"] == exit_node.address


def test_route_takes_vless_encryption_key_from_exit_inbound(nodes, monkeypatch):
    """NPVPN-2657: выход с decryption + encryption — вход шлёт ключ, а не none."""
    db, entry, exit_node = nodes
    crud.update_node(
        db,
        entry,
        NodeModify(
            cascade_routes=[
                CascadeRouteModel(exit_node_id=exit_node.id, entry_inbound_tag="in", cascade_inbound_tag="exit")
            ]
        ),
    )
    inbound = {
        "tag": "exit",
        "protocol": "vless",
        "port": 8443,
        "settings": {"clients": [], "decryption": "server-key", "encryption": "client-key"},
        "streamSettings": {
            "network": "raw",
            "security": "reality",
            "realitySettings": {"privateKey": "key", "serverNames": ["example.org"]},
        },
    }
    config = {"inbounds": [inbound], "outbounds": []}
    monkeypatch.setattr(operations.xray, "config", config, raising=False)
    monkeypatch.setattr(
        operations.xray, "core", SimpleNamespace(get_x25519=lambda **_: {"public_key": "pubkey"}), raising=False
    )

    result = cascade_config(deepcopy(config), **operations._cascade_kwargs(db, entry))

    users = [user for out in result["outbounds"] for vnext in out["settings"]["vnext"] for user in vnext["users"]]
    assert [user["encryption"] for user in users] == ["client-key"]


@pytest.mark.parametrize("value", ["example.org:443", "https://example.org", "999.1.1.1", "two words", "a" * 64])
def test_route_rejects_invalid_exit_address(value):
    with pytest.raises(ValidationError, match="exit_address"):
        CascadeRouteModel(exit_node_id=2, entry_inbound_tag="entry", cascade_inbound_tag="exit", exit_address=value)


def test_route_preserves_international_hostname():
    route = CascadeRouteModel(
        exit_node_id=2, entry_inbound_tag="entry", cascade_inbound_tag="exit", exit_address="Straße.example."
    )
    assert route.exit_address == "xn--strae-oqa.example."


@pytest.mark.parametrize("network", ["xhttp", "splithttp"])
def test_route_rejects_exit_with_tcp_finalmask_before_writing(nodes, monkeypatch, network):
    db, entry, exit_node = nodes
    config = {
        "inbounds": [
            {
                "tag": "masked-exit",
                "streamSettings": {"network": network, "security": "reality", "finalmask": {"tcp": [{}]}},
            }
        ]
    }
    monkeypatch.setattr(operations.xray, "config", config, raising=False)
    route = CascadeRouteModel(
        exit_node_id=exit_node.id, entry_inbound_tag="new-entry", cascade_inbound_tag="masked-exit"
    )

    with pytest.raises(RouteNodeConflict, match="TCP FinalMask.*masked-exit"):
        crud.update_node(db, entry, NodeModify(cascade_routes=[route]))
    with pytest.raises(RouteNodeConflict, match="TCP FinalMask.*masked-exit"):
        crud.create_node(db, NodeCreate(name="New", address="192.0.2.2", role="entry", cascade_routes=[route]))

    assert entry.cascade_routes == []
    assert not entry.config_apply_pending


def test_catalog_edit_cannot_add_tcp_finalmask_to_active_xhttp_cascade(nodes):
    db, entry, exit_node = nodes
    route = CascadeRouteModel(exit_node_id=exit_node.id, entry_inbound_tag="entry", cascade_inbound_tag="exit")
    crud.update_node(db, entry, NodeModify(cascade_routes=[route]))
    config = {
        "inbounds": [
            {
                "tag": "exit",
                "streamSettings": {"network": "xhttp", "security": "reality", "finalMask": {"tcp": [{}]}},
            }
        ]
    }

    with pytest.raises(RouteNodeConflict, match="TCP FinalMask.*exit"):
        validate_managed_bindings(db, config)


def test_reenabling_entry_checks_saved_routes_and_allows_clearing_them(nodes, monkeypatch):
    db, entry, exit_node = nodes
    route = CascadeRouteModel(exit_node_id=exit_node.id, entry_inbound_tag="entry", cascade_inbound_tag="exit")
    crud.update_node(db, entry, NodeModify(role="direct", cascade_routes=[route]))
    config = {"inbounds": [{"tag": "exit", "streamSettings": {"network": "xhttp", "finalmask": {"tcp": [{}]}}}]}
    validate_managed_bindings(db, config)
    monkeypatch.setattr(operations.xray, "config", config, raising=False)

    with pytest.raises(RouteNodeConflict, match="TCP FinalMask.*exit"):
        crud.update_node(db, entry, NodeModify(role="entry"))

    assert entry.role == "direct"
    assert len(entry.cascade_routes) == 1
    crud.update_node(db, entry, NodeModify(role="entry", cascade_routes=[]))
    assert entry.role == "entry" and not entry.cascade_routes


@pytest.mark.parametrize("network,settings_key", [("xhttp", "xhttpSettings"), ("splithttp", "splithttpSettings")])
def test_xhttp_route_uses_catalog_transport_for_both_sides(nodes, monkeypatch, network, settings_key):
    db, entry, exit_node = nodes
    crud.update_node(
        db,
        entry,
        NodeModify(
            cascade_routes=[
                CascadeRouteModel(exit_node_id=exit_node.id, entry_inbound_tag="entry", cascade_inbound_tag="exit")
            ]
        ),
    )
    xhttp_settings = {
        "host": "exit.example.org",
        "path": "/cascade",
        "mode": "stream-up",
        "extra": {"xPaddingBytes": "50-150", "headers": {"X-Server": "exit"}},
    }
    inbound = {
        "tag": "exit",
        "protocol": "vless",
        "port": 8443,
        "streamSettings": {
            "network": network,
            "security": "reality",
            settings_key: xhttp_settings,
            "realitySettings": {"privateKey": "secret", "serverNames": ["example.org"], "shortIds": ["1234"]},
        },
    }
    config = {"inbounds": [inbound], "outbounds": []}
    monkeypatch.setattr(operations.xray, "config", config, raising=False)
    monkeypatch.setattr(
        operations.xray, "core", SimpleNamespace(get_x25519=lambda **_: {"public_key": "pubkey"}), raising=False
    )
    entry_config = cascade_config(deepcopy(config), **operations._cascade_kwargs(db, entry))
    exit_config = cascade_config(deepcopy(config), **operations._cascade_kwargs(db, exit_node))
    outbound = entry_config["outbounds"][0]
    assert outbound["streamSettings"] == {
        "network": "xhttp",
        "security": "reality",
        "xhttpSettings": {
            "host": "exit.example.org",
            "path": "/cascade",
            "mode": "stream-up",
            "extra": {"xPaddingBytes": "50-150"},
        },
        "realitySettings": {
            "show": False,
            "fingerprint": "chrome",
            "serverName": "example.org",
            "publicKey": "pubkey",
            "shortId": "1234",
        },
    }
    client = exit_config["inbounds"][0]["settings"]["clients"][0]
    assert client == {"id": exit_node.cascade_params["uuid"]}
    assert outbound["settings"]["vnext"][0]["users"] == [{"id": client["id"], "encryption": "none"}]
    assert config["inbounds"][0]["streamSettings"][settings_key] == xhttp_settings
