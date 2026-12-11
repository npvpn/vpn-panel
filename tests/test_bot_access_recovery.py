from threading import Event

from app.services.bot_access_recovery import RecoveryQueue


def test_recovery_retries_without_losing_new_mutation():
    entered, release_first, finished = Event(), Event(), Event()
    calls = []
    released = []
    queue = RecoveryQueue(lambda: (released.append(1), finished.set() if len(released) == 2 else None), delay=0.01)

    def first(targets, full):
        calls.append(("first", targets, full))
        entered.set()
        assert release_first.wait(5)
        return {(1, "vless")}

    def latest(targets, full):
        calls.append(("latest", targets, full))
        return set()

    try:
        queue.enqueue((1, 2), first, {(1, "vless")})
        assert entered.wait(5)
        queue.enqueue((1, 2), latest, {(2, "vless")})
        release_first.set()
        assert finished.wait(5)
        assert calls == [("first", {(1, "vless")}, False), ("latest", {(1, "vless"), (2, "vless")}, True)]
        assert len(released) == 2
    finally:
        release_first.set()
        queue.close()
