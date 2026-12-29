from types import SimpleNamespace

import pytest

from app.xray.torrent_wire import SnapshotWire


def test_retry_reuses_confirmed_read_even_when_apply_never_committed():
    """После ошибки до записи полный снимок скачивается повторно только при смене токена."""
    tokens = []
    current = "first"

    def request(session, path, *, expected, known_token=None):
        tokens.append(known_token)
        if known_token == current:
            return dict(unchanged=True, sync_token=current)
        return dict(instance=current, sync_token=current)

    node = SimpleNamespace(pilot_request=request)
    first = SnapshotWire(node, "a", "old")
    first.state["instance"] = "dirty"
    assert SnapshotWire(node, "a", "old").state == {"instance": "first"}
    current = "second"
    assert SnapshotWire(node, "a", "old").state == {"instance": "second"}
    SnapshotWire(node, "a", "new")
    SnapshotWire(node, "b", "new")
    assert tokens == [None, "first", "first", None, None]


def test_retry_after_reconcile_and_rollback_uses_latest_token():
    state = {"instance": "x", "routing": {"rules": []}, "outbounds": [], "clients": []}
    reads = []

    def request(session, path, **params):
        if "revision" in params:
            assert params["patch"] == {}
            return dict(revision=params["revision"], sync_token=params["revision"])
        reads.append(params.get("known_token"))
        return dict(state, sync_token="initial") if len(reads) == 1 else dict(unchanged=True, sync_token="old")

    node = SimpleNamespace(pilot_request=request)
    wire = SnapshotWire(node, "a", "old")
    wire.commit("old", "pending", wire.state)
    wire.commit("pending", "old", wire.state)
    assert SnapshotWire(node, "a", "old").state == state
    assert reads == [None, "old"]


def test_unchanged_with_wrong_token_is_never_used():
    responses = iter([dict(sync_token="one"), dict(unchanged=True, sync_token="two")])
    node = SimpleNamespace(pilot_request=lambda *a, **kw: next(responses))
    SnapshotWire(node, "session", "same")
    with pytest.raises(RuntimeError, match="Unconfirmed"):
        SnapshotWire(node, "session", "same")


def test_legacy_node_reads_and_writes_complete_snapshot():
    state = {"instance": "x", "routing": {"rules": []}, "outbounds": [], "clients": []}
    calls = []

    def request(session, path, **params):
        calls.append(params)
        if "revision" in params:
            return dict(revision=params["revision"])
        return dict(state)

    node = SimpleNamespace(pilot_request=request)
    SnapshotWire(node, "a", "old").commit("old", "new", state)
    SnapshotWire(node, "a", "new")
    assert calls == [
        {"expected": "old"},
        {"expected": "old", "revision": "new", "state": state},
        {"expected": "new"},
    ]
    assert node._torrent_snapshot is None


def test_new_large_snapshot_drops_obsolete_hint(monkeypatch):
    from app.xray import torrent_wire

    responses = iter([dict(sync_token="one"), dict(sync_token="two", instance="large")])
    node = SimpleNamespace(pilot_request=lambda *a, **kw: next(responses))
    SnapshotWire(node, "session", "same")
    assert node._torrent_snapshot is not None
    monkeypatch.setattr(torrent_wire, "_MAX_CACHE_BYTES", 1)
    assert SnapshotWire(node, "session", "same").state == {"instance": "large"}
    assert node._torrent_snapshot is None


def test_lost_write_confirmation_revalidates_token_before_reuse():
    state = {"instance": "x", "routing": {"rules": []}, "outbounds": [], "clients": []}
    calls = []

    def request(session, path, **params):
        calls.append(params)
        if "revision" in params:
            raise TimeoutError
        if len(calls) == 1:
            return dict(state, sync_token="first")
        return dict(state, sync_token="replacement", instance="y")

    node = SimpleNamespace(pilot_request=request)
    wire = SnapshotWire(node, "a", "old")
    with pytest.raises(TimeoutError):
        wire.commit("old", "new", state)
    assert SnapshotWire(node, "a", "old").state["instance"] == "y"
    assert calls[-1] == {"expected": "old", "known_token": "first"}
