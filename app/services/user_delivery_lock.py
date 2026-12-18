"""One serialization boundary for access and restriction changes."""

from threading import Lock

_locks = [Lock() for _ in range(256)]


def delivery_lock(uid):
    return _locks[uid % len(_locks)]
