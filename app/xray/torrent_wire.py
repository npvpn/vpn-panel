"""Authenticated, revision-checked torrent snapshots. Older nodes use full writes."""

import json
import zlib
from functools import partial


def _splice(old, new):
    limit = min(len(old), len(new))
    left = right = 0
    while left < limit and old[left] == new[left]:
        left += 1
    while right < limit - left and old[-1 - right] == new[-1 - right]:
        right += 1
    return [left, len(old) - right, new[left : len(new) - right]]


def _patch(old, new):
    if old is new:
        return {}
    patch = {}
    for key in ("clients", "outbounds"):
        if old[key] != new[key]:
            patch[key] = _splice(old[key], new[key])
    before, after = old["routing"], new["routing"]
    if before != after:
        lists = ("rules", "balancers")
        if {k: v for k, v in before.items() if k not in lists} != {k: v for k, v in after.items() if k not in lists}:
            return None
        for key in lists:
            if key in before and key not in after:
                return None
            if before.get(key) != after.get(key):
                patch[key] = _splice(before.get(key, []), after[key])
    return patch


_MAX_CACHE_BYTES = 4 * 1024 * 1024


class SnapshotWire:
    def __init__(self, node, session, expected):
        self.node = node
        self.session = session
        self.request = partial(node.pilot_request, session, "/torrent-sync")
        self._data = None
        cache = getattr(node, "_torrent_snapshot", None)
        known = cache[2] if cache and cache[:2] == (session, expected) else None
        response = self.request(expected=expected, **({"known_token": known} if known else {}))
        self.token = response.pop("sync_token", None)
        if response.get("unchanged"):
            if not known or self.token != known:
                raise RuntimeError("Unconfirmed torrent snapshot")
            self._data = cache[3]
            self.state = json.loads(zlib.decompress(self._data))
        else:
            self.state = response
            self._remember(expected)

    def _remember(self, revision, *, unchanged=False):
        # A failed compile may never reach commit. Always validate this hint on the next read.
        self.node._torrent_snapshot = None
        if not self.token:
            return
        if not unchanged:
            data = zlib.compress(json.dumps(self.state, separators=(",", ":")).encode(), level=1)
            self._data = data if len(data) <= _MAX_CACHE_BYTES else None
        if self._data is not None:
            self.node._torrent_snapshot = self.session, revision, self.token, self._data

    def commit(self, current, target, snapshot):
        patch = None
        if self.token:
            if snapshot is not self.state:
                snapshot = {**snapshot, "clients": [list(pair) for pair in snapshot["clients"]]}
            patch = _patch(self.state, snapshot)
        params = {"state": snapshot} if patch is None else {"known_token": self.token, "patch": patch}
        result = self.request(expected=current, revision=target, **params)
        if result.get("revision") != target:
            raise RuntimeError("Unconfirmed hot configuration")
        self.token = result.get("sync_token")
        unchanged = snapshot is self.state
        if not unchanged:
            self.state = {**self.state, **snapshot}
        self._remember(target, unchanged=unchanged)
