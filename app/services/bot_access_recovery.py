"""Bounded, coalescing retry queue for committed bot access projections."""

from threading import Condition, Thread
from time import monotonic

from app import logger

# A bounded pass made progress and must yield to the other queued jobs.
CONTINUE = object()


class RecoveryQueue:
    def __init__(self, release, delay=1.0):
        self._release = release
        self._delay = delay
        self._condition = Condition()
        self._jobs = {}
        self._thread = None
        self._closed = False

    def ensure_started(self):
        with self._condition:
            if self._closed:
                raise RuntimeError("Recovery queue is closed")
            if self._thread is None or not self._thread.is_alive():
                thread = Thread(target=self._run, name="bot-access-recovery", daemon=True)
                thread.start()
                self._thread = thread

    def enqueue(self, key, runner, targets, full=False):
        """Transfer one reserved retry slot to this queue; merge duplicate users."""
        with self._condition:
            if key in self._jobs:
                job = self._jobs[key]
                job["version"] += 1
                job["runner"] = runner
                job["targets"].update(targets or ())
                job["full"] = True
                job["due"] = monotonic()
                job["attempt"] = 0
                self._release()
            else:
                self._jobs[key] = {
                    "runner": runner,
                    "targets": set(targets or ()),
                    "full": full or targets is None,
                    "version": 0,
                    "attempt": 0,
                    "due": monotonic() + self._delay,
                }
            if self._thread is None or not self._thread.is_alive():
                self._thread = Thread(target=self._run, name="bot-access-recovery", daemon=True)
                self._thread.start()
            self._condition.notify()

    def _run(self):
        while True:
            with self._condition:
                while not self._jobs and not self._closed:
                    self._condition.wait()
                if self._closed:
                    for _ in self._jobs:
                        self._release()
                    self._jobs.clear()
                    return
                key, job = min(self._jobs.items(), key=lambda entry: entry[1]["due"])
                wait = job["due"] - monotonic()
                if wait > 0:
                    self._condition.wait(wait)
                    continue
                version = job["version"]
                runner, targets, full = job["runner"], set(job["targets"]), job["full"]
            try:
                failed = runner(targets, full)
                success = not failed
                full = False
            except Exception as exc:
                logger.error("[bot_access.recovery] failed user=%s error_type=%s", key[1], type(exc).__name__)
                failed = getattr(exc, "targets", targets)
                success = False
                full = True
            with self._condition:
                if job["version"] != version:
                    # A new mutation arrived while RPC was running.
                    if failed is not CONTINUE:
                        job["targets"].update(failed or ())
                    job["full"] = True
                    job["due"] = monotonic()
                elif success:
                    del self._jobs[key]
                    self._release()
                elif failed is CONTINUE:
                    job["attempt"] = 0
                    job["due"] = monotonic()
                else:
                    job["targets"] = set(failed or ())
                    job["full"] = full
                    job["attempt"] += 1
                    job["due"] = monotonic() + min(self._delay * 2 ** min(job["attempt"], 6), 60)

    def close(self):
        with self._condition:
            self._closed = True
            self._condition.notify_all()
            thread = self._thread
        if thread is not None:
            thread.join()
