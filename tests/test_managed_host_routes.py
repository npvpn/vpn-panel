"""Route binding round-trips through the host editor and updates attached profiles atomically."""

import pytest
from sqlalchemy import select

from tests.test_host_balancing_db import db  # noqa: F401

# isort: split
from app.db import crud
from app.db.models import ManagedRoute, ProxyHost, ProxyInbound
from app.models.proxy import ProxyHost as Payload
from app.services.managed_host_routes import list_host_options, sync_route_hosts
from app.services.node_host_memberships import get_node_host_memberships


def setup_route(session, *, mode="haproxy"):
    session.add(ProxyInbound(tag="RU-IN"))
    route = ManagedRoute(
        entry_node_id=1,
        entry_inbound_tag="RU-IN",
        exit_node_id=2,
        exit_inbound_tag="VLESS",
        listen_address="0.0.0.0",
        listen_port=34777,
        mode=mode,
        enabled=True,
        revision=1,
    )
    session.add(route)
    session.commit()
    return route


def payload(**kw):
    return Payload(remark="RU → NL", address="old.invalid", sni="old.invalid", port=55, **kw)


def test_haproxy_profile_roundtrip_legacy_update_and_explicit_unlink(db):  # noqa: F811
    route = setup_route(db)
    [option] = list_host_options(db)
    assert (option.profile_inbound_tag, option.public_address, option.public_port) == ("VLESS", "192.0.2.1", 34777)
    crud.update_hosts_batch(db, {"VLESS": [payload(managed_route_id=route.id)]})
    host = db.scalars(select(ProxyHost)).one()
    assert (host.address, host.port, host.node_ids, host.sni) == ("192.0.2.1", 34777, [1], None)
    assert Payload.model_validate(host).managed_route_id == route.id
    for node, role in [(1, "entry"), (2, "exit")]:
        [item] = get_node_host_memberships(db, node, {"VLESS"}).hosts
        assert item.roles == [role]
    crud.update_hosts_batch(db, {"VLESS": [payload(id=host.id)]})
    assert host.managed_route_id == route.id
    crud.update_hosts_batch(db, {"VLESS": [payload(id=host.id, managed_route_id=None)]})
    assert host.managed_route_id is None and host.address == "old.invalid"


def test_retargets_all_attached_hosts_and_preserves_identity(db):  # noqa: F811
    route = setup_route(db)
    crud.update_hosts_batch(db, {"VLESS": [payload(managed_route_id=route.id) for _ in range(2)]})
    ids = list(db.scalars(select(ProxyHost.id).order_by(ProxyHost.id)))
    route.mode = "xray"
    route.listen_port = 34666
    assert sync_route_hosts(db, route)
    db.commit()
    assert [(h.id, h.port, h.inbound_tag) for h in db.scalars(select(ProxyHost).order_by(ProxyHost.id))] == [
        (i, 34666, "RU-IN") for i in ids
    ]
    assert list_host_options(db)[0].profile_inbound_tag == "RU-IN"


def test_wrong_profile_and_unpublished_route_reject_new_binding(db):  # noqa: F811
    route = setup_route(db)
    with pytest.raises(ValueError, match="requires host profile"):
        crud.update_hosts_batch(db, {"RU-IN": [payload(managed_route_id=route.id)]})
    host = crud.add_host(db, "VLESS", payload(managed_route_id=route.id))[0]
    route.enabled = False
    db.commit()
    assert list_host_options(db) == []
    crud.update_hosts_batch(db, {"VLESS": [payload(id=host.id)]})
    with pytest.raises(ValueError, match="public listener"):
        crud.update_hosts_batch(db, {"VLESS": [payload(id=host.id), payload(managed_route_id=route.id)]})
    assert db.scalars(select(ProxyHost)).one().managed_route_id == route.id
    route.enabled = True
    route.listen_address = "127.0.0.1"
    db.commit()
    assert list_host_options(db) == []


@pytest.mark.parametrize("node_address", ["127.0.0.1", "localhost", "0.0.0.0"])
def test_wildcard_requires_reachable_registration(db, node_address):  # noqa: F811
    route = setup_route(db)
    route.entry_node.address = node_address
    db.commit()
    assert list_host_options(db) == []
    with pytest.raises(ValueError, match="public listener"):
        crud.update_hosts_batch(db, {"VLESS": [payload(managed_route_id=route.id)]})


def test_migration_preserves_pins_and_enforces_route_fk():
    from importlib import import_module

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine
    from sqlalchemy.exc import IntegrityError

    migration = import_module("app.db.migrations.versions.cb6ea1321a6a_npvpn_2448_bind_subscription_hosts_to_")
    with create_engine("sqlite://").begin() as connection:
        sql = connection.exec_driver_sql
        sql("PRAGMA foreign_keys=ON")
        sql("CREATE TABLE hosts(id INTEGER PRIMARY KEY)")
        sql("CREATE TABLE pins(host_id INTEGER REFERENCES hosts(id) ON DELETE CASCADE)")
        sql("CREATE TABLE managed_routes(id INTEGER PRIMARY KEY)")
        sql("INSERT INTO hosts VALUES (7)")
        sql("INSERT INTO pins VALUES (7)")
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            assert sql("SELECT * FROM hosts").one() == (7, None)
            with pytest.raises(IntegrityError):
                sql("UPDATE hosts SET managed_route_id=88 WHERE id=7")
            migration.downgrade()
        assert sql("SELECT * FROM pins").one() == (7,)


def test_disabled_route_not_offered_for_location_membership(db):  # noqa: F811
    from app.services.address_history import location_members

    route = setup_route(db)
    host = crud.add_host(db, "VLESS", payload(managed_route_id=route.id))[0]
    assert location_members(db, None, {"VLESS"}, set(), inspect_host_id=host.id)
    route.enabled = False
    db.commit()
    assert location_members(db, None, {"VLESS"}, set(), inspect_host_id=host.id) == []
