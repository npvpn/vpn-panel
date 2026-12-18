from types import SimpleNamespace as NS

import pytest

from app.services.torrent_scope import location_targets, resolve_scope


def host(i, tag, route=None):
    return NS(id=i, inbound_tag=tag, managed_route=route, address="vpn", nodes=[NS(id=1)], is_disabled=False)


def test_same_node_different_locations_and_shared_haproxy():
    proxy = NS(
        mode="haproxy",
        enabled=True,
        exit_node_id=9,
        exit_inbound_tag="server",
        entry_node_id=8,
        entry_inbound_tag="proxy",
    )
    targets = location_targets([host(1, "NL"), host(2, "DE"), host(3, "NL2", proxy)])
    assert resolve_scope(targets, 1, "NL") == 1
    assert resolve_scope(targets, 9, "server") == 3
    targets[4] = [(9, "server")]
    with pytest.raises(ValueError):
        resolve_scope(targets, 9, "server")


def test_ambiguous_alternative_entry_cannot_block_a_neighbour():
    with pytest.raises(ValueError):
        resolve_scope({1: [(1, "a"), (2, "b")], 2: [(2, "b")]}, 1, "a")


def test_migration_round_trip_and_unique_identity():
    import runpy

    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = NS(**runpy.run_path("app/db/migrations/versions/2554abcd0001_torrent_locations.py"))
    with sa.create_engine("sqlite://").begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
            row = dict(user_id=1, host_id=1, route_key="a", uuid="u", email="service")
            table = sa.Table("torrent_identities", sa.MetaData(), autoload_with=conn, resolve_fks=False)
            conn.execute(table.insert(), row)
            with pytest.raises(sa.exc.IntegrityError):
                conn.execute(table.insert(), {**row, "uuid": "v", "email": "other"})
            migration.downgrade()
            assert not sa.inspect(conn).get_table_names()


def test_apply_exits_first_and_only_when_different():
    from app.services.torrent_scope import next_apply

    desired = {1: "entry", 2: "exit", 3: "direct"}
    assert next_apply(desired, {1: None, 2: None, 3: None}, {1: {2}}) == [2, 3]
    assert next_apply(desired, {1: None, 2: "exit", 3: "direct"}, {1: {2}}) == [1]
    assert next_apply(desired, desired, {1: {2}}) == []


def test_conflicts_explain_both_locations():
    from app.services.torrent_scope import conflicts

    assert conflicts({1: [(1, "a")], 2: [(1, "a")], 3: [(1, "b")]}) == [(1, "a", [1, 2])]
