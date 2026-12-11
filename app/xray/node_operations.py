"""Ограниченный admission команд нод; ожидание хранит только лёгкие намерения."""

from __future__ import annotations

import logging
import threading
import time
from collections import Counter, OrderedDict
from collections.abc import Callable
from concurrent.futures import Executor, Future
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any

logger = logging.getLogger(__name__)


class OperationKind(IntEnum):
    SOFT = 0
    RESTART = 1
    HARD = 2
    APPLY = 3
    DELETE = 4


class NodeBusyError(RuntimeError):
    def __init__(self, message: str = "Нода занята текущей операцией; повторите после её завершения"):
        super().__init__(message)


class NodeOperationSuperseded(RuntimeError):
    """Настройки изменились; текущий RPC завершается, следующие шаги пропускаются."""


class ConfigWave:
    """Снимок живёт только в cohort исполняемых работ, никогда в pending."""

    def __init__(self, factory: Callable[[], Any]):
        self.factory = factory
        self.lock = threading.Lock()
        self.ready = False
        self.value: Any = None
        self.error: BaseException | None = None

    def get(self):
        with self.lock:
            if not self.ready:
                try:
                    self.value = self.factory()
                except BaseException as exc:
                    self.error = exc
                self.ready = True
            if self.error is not None:
                raise self.error
            return self.value


@dataclass
class Intent:
    node_id: int
    kind: OperationKind
    queued_at: float
    future: Future = field(default_factory=Future)
    running: bool = False
    cancel_requested: bool = False
    wake: threading.Event = field(default_factory=threading.Event)


class NodeOperationScheduler:
    def __init__(
        self,
        executor: Executor,
        execute: Callable,
        config_factory: Callable,
        *,
        concurrency: int,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.executor = executor
        self.execute = execute
        self.config_factory = config_factory
        self.concurrency = max(1, concurrency)
        self.clock = clock
        self._lock = threading.RLock()
        self._waiting: OrderedDict[int, Intent] = OrderedDict()
        self._active: dict[int, Intent] = {}
        self._mutating: set[int] = set()
        self._blocked: set[int] = set()
        self._delivery_blocked: set[int] = set()
        self._metadata_locks: dict[int, Any] = {}
        self._local = threading.local()
        self._closed = False
        self._outcomes: Counter = Counter()

    def request(self, node_id: int, kind: OperationKind, *, manual: bool = False) -> Future:
        return self.request_many([(node_id, kind)], manual=manual)[0]

    def request_many(self, requests, *, manual: bool = False) -> list[Future]:
        futures = []
        failures: list[tuple[Future, BaseException]] = []
        with self._lock:
            for node_id, kind in requests:
                if self._closed or node_id in self._mutating:
                    error = RuntimeError("node scheduler shutdown") if self._closed else NodeBusyError()
                    self._outcomes[(kind.name.lower(), "rejected")] += 1
                    rejected: Future = Future()
                    failures.append((rejected, error))
                    futures.append(rejected)
                else:
                    futures.append(self._admit(node_id, kind, manual))
            failures.extend(self._dispatch())
        self._fail(failures)
        return futures

    def _admit(self, node_id: int, kind: OperationKind, manual: bool) -> Future:
        active = self._active.get(node_id)
        if (
            active is not None
            and not active.cancel_requested
            and not active.future.cancelled()
            and (not manual or active.kind is OperationKind.DELETE)
        ):
            self._outcomes[(kind.name.lower(), "coalesced")] += 1
            return active.future
        pending = self._waiting.get(node_id)
        if pending is not None and not pending.future.cancelled():
            pending.kind = max(pending.kind, kind)
            self._outcomes[(kind.name.lower(), "coalesced")] += 1
            return pending.future
        self._waiting.pop(node_id, None)
        pending = Intent(node_id, kind, self.clock())
        self._waiting[node_id] = pending
        self._outcomes[(kind.name.lower(), "accepted")] += 1
        return pending.future

    def _dispatch(self) -> list[tuple[Future, BaseException]]:
        """Вызывается под lock; submit только в свободные slots, loader не вызывается."""
        failures: list[tuple[Future, BaseException]] = []
        if self._closed:
            return failures
        wave = ConfigWave(self.config_factory)
        for node_id in list(self._waiting):
            if len(self._active) >= self.concurrency:
                break
            if (
                node_id in self._active
                or node_id in self._mutating
                or node_id in self._blocked
                or node_id in self._delivery_blocked
            ):
                continue
            intent = self._waiting.pop(node_id)
            if intent.future.cancelled():
                continue
            self._active[node_id] = intent
            try:
                self.executor.submit(self._run, intent, wave)
            except Exception as exc:
                del self._active[node_id]
                self._outcomes[(intent.kind.name.lower(), "submit_failed")] += 1
                failures.append((intent.future, exc))
        return failures

    @staticmethod
    def _fail(failures: list[tuple[Future, BaseException]]) -> None:
        for future, error in failures:
            logger.warning("[node.operation] admission failed: %s", error)
            if not future.done():
                future.set_exception(error)

    def _run(self, intent: Intent, wave: ConfigWave) -> None:
        with self._lock:
            if self._active.get(intent.node_id) is not intent:
                return
            start = not intent.cancel_requested and intent.future.set_running_or_notify_cancel()
            intent.running = start
        result = None
        error: BaseException | None = None
        previous = getattr(self._local, "intent", None)
        self._local.intent = intent
        try:
            if start:
                result = self.execute(intent.node_id, intent.kind, wave.get)
        except NodeOperationSuperseded:
            result = False
        except BaseException as exc:
            error = exc
            logger.exception("[node.operation] node_id=%s kind=%s failed", intent.node_id, intent.kind.name)
        finally:
            self._local.intent = previous
            with self._lock:
                if self._active.get(intent.node_id) is intent:
                    del self._active[intent.node_id]
                outcome = (
                    "cancelled"
                    if not start or intent.cancel_requested
                    else ("failed" if error is not None or result is False else "completed")
                )
                self._outcomes[(intent.kind.name.lower(), outcome)] += 1
                failures = self._dispatch()
            # Future callbacks may do arbitrary work; never invoke under scheduler lock.
            if start:
                if error is not None:
                    intent.future.set_exception(error)
                else:
                    intent.future.set_result(result)
            if not start:
                intent.future.cancel()
            self._fail(failures)

    @contextmanager
    def metadata(self, node_id: int):
        # Only this node's SQL publication/save, never RPC or the global mutex.
        with self._lock:
            lock = self._metadata_locks.setdefault(node_id, threading.RLock())
        with lock:
            yield

    @contextmanager
    def delivery(self, node_id: int):
        """Keep old active config waves and new dispatches outside delivery ACK."""
        with self._lock:
            if (
                self._closed
                or node_id in self._active
                or node_id in self._mutating
                or node_id in self._delivery_blocked
            ):
                raise NodeBusyError()
            self._delivery_blocked.add(node_id)
        try:
            yield
        finally:
            with self._lock:
                self._delivery_blocked.discard(node_id)
                failures = self._dispatch()
            self._fail(failures)

    def is_current(self, node_id: int) -> bool:
        intent = getattr(self._local, "intent", None)
        return intent is None or intent.node_id != node_id or not intent.cancel_requested

    def wait_current(self, node_id: int, delay: float) -> None:
        intent = getattr(self._local, "intent", None)
        if intent is None:
            time.sleep(delay)
        else:
            intent.wake.wait(delay)
        self.check_current(node_id)

    def check_current(self, node_id: int) -> None:
        if not self.is_current(node_id):
            raise NodeOperationSuperseded()

    def prepare_priority(self, node_id: int, kind: OperationKind) -> Future:
        """Replace older intent, keeping the physical slot until its worker exits."""
        with self._lock:
            if self._closed:
                raise RuntimeError("node scheduler shutdown")
            active = self._active.get(node_id)
            waiting = self._waiting.get(node_id)
            if kind is OperationKind.DELETE:
                for candidate in (waiting, active):
                    if (
                        candidate is not None
                        and candidate.kind is kind
                        and not candidate.cancel_requested
                        and not candidate.future.cancelled()
                    ):
                        return candidate.future
            cancelled = self._cancel_queued(node_id)
            if active is not None:
                active.cancel_requested = True
                active.wake.set()
            self._blocked.add(node_id)
            future = self._admit(node_id, kind, manual=True)
            self._waiting.move_to_end(node_id, last=False)
        for old in cancelled:
            old.cancel()
        return future

    def _prepare_apply(self, node_id: int, *, priority: bool = True) -> Future:
        active = self._active.get(node_id)
        if active is not None and active.kind == OperationKind.APPLY and not active.cancel_requested:
            return active.future
        if active is not None:
            active.cancel_requested = True
            active.wake.set()
        self._blocked.add(node_id)
        future = self._admit(node_id, OperationKind.APPLY, manual=True)
        if priority:
            self._waiting.move_to_end(node_id, last=False)
        return future

    def prepare_apply(self, node_id: int, *, priority: bool = True) -> Future:
        with self._lock:
            if self._closed:
                raise RuntimeError("node scheduler shutdown")
            return self._prepare_apply(node_id, priority=priority)

    def ready(self, node_id: int, expected: Future | None = None) -> None:
        with self._lock:
            waiting = self._waiting.get(node_id)
            if expected is not None and (waiting is None or waiting.future is not expected):
                return
            self._blocked.discard(node_id)
            failures = self._dispatch()
        self._fail(failures)

    def check_mutation_idle(self, node_id: int) -> None:
        with self._lock:
            if node_id in self._mutating:
                raise NodeBusyError()

    @contextmanager
    def edit(self, node_id: int):
        with self.metadata(node_id):
            with self._lock:
                if self._closed:
                    raise RuntimeError("node scheduler shutdown")
                self.check_mutation_idle(node_id)
            yield
            with self._lock:
                active = self._active.get(node_id)
                if active is not None:
                    active.cancel_requested = True
                    active.wake.set()
                self._prepare_apply(node_id)
            if active is not None and not active.running:
                active.future.cancel()

    def pending(self, node_id: int) -> bool:
        with self._lock:
            active = self._active.get(node_id)
            return node_id in self._waiting or (
                active is not None and not active.cancel_requested and not active.future.cancelled()
            )

    def cancel_pending(self, node_id: int) -> None:
        with self._lock:
            cancelled = self._cancel_queued(node_id)
            failures = self._dispatch()
        for future in cancelled:
            future.cancel()
        self._fail(failures)

    def _cancel_queued(self, node_id: int) -> list[Future]:
        cancelled = []
        waiting = self._waiting.pop(node_id, None)
        if waiting is not None:
            waiting.cancel_requested = True
            cancelled.append(waiting.future)
        active = self._active.get(node_id)
        if active is not None and not active.running:
            active.cancel_requested = True
            active.wake.set()
            cancelled.append(active.future)
        return cancelled

    @contextmanager
    def mutation(self, node_id: int):
        with self.metadata(node_id):
            with self._lock:
                active = self._active.get(node_id)
                waiting = self._waiting.get(node_id)
                if (
                    node_id in self._mutating
                    or (active is not None and (active.running or active.kind >= OperationKind.APPLY))
                    or (waiting is not None and waiting.kind >= OperationKind.APPLY)
                ):
                    raise NodeBusyError()
                self._mutating.add(node_id)
                cancelled = self._cancel_queued(node_id)
                failures = self._dispatch()
        for future in cancelled:
            future.cancel()
        self._fail(failures)
        try:
            yield
        finally:
            with self._lock:
                self._mutating.discard(node_id)
                self._blocked.discard(node_id)
                failures = self._dispatch()
            self._fail(failures)

    def snapshot(self) -> dict:
        with self._lock:
            oldest = min((intent.queued_at for intent in self._waiting.values()), default=self.clock())
            return {
                "active": len(self._active),
                "pending": len(self._waiting),
                "oldest_pending_seconds": max(0.0, self.clock() - oldest),
                "outcomes": dict(self._outcomes),
            }

    def shutdown(self, wait: bool = True) -> None:
        with self._lock:
            self._closed = True
            cancelled = []
            for node_id in set(self._waiting) | set(self._active):
                cancelled.extend(self._cancel_queued(node_id))
        for future in cancelled:
            future.cancel()
        self.executor.shutdown(wait=wait, cancel_futures=True)
        with self._lock:
            self._active = {node: intent for node, intent in self._active.items() if intent.running}
