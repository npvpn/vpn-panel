"""Capture connection owners and thread stacks when a bounded DB pool fills up."""

import json
import re
import sys
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from heapq import nsmallest
from operator import attrgetter
from pathlib import Path
from types import FrameType

from sqlalchemy import event
from sqlalchemy.engine import Connection, Engine, ExceptionContext
from sqlalchemy.exc import TimeoutError as SATimeoutError
from sqlalchemy.pool import ConnectionPoolEntry, QueuePool

from app import logger
from app.utils.request_context import request_scope_var

_APP_DIR = str(Path(__file__).resolve().parents[1]) + "/"
_LEASE_KEY = "panel_diagnostic_lease"
_SNAPSHOT_INTERVAL = 60.0
_MAX_OWNERS = 50
_MAX_STACK_GROUPS = 12
_MAX_STACK_DEPTH = 16
_SQL_OPERATIONS = {"SELECT", "INSERT", "UPDATE", "DELETE", "REPLACE", "SET", "WITH", "SHOW"}
_SQL_VERB = re.compile(r"\s*([a-zA-Z]+)\b")


@dataclass(slots=True)
class _Lease:
    checked_out_at: float
    caller: tuple[str, ...]
    route: str | None
    checkout_thread: int
    dbapi_id: int
    db_thread_id: int | None
    active_sql: tuple[str, float, int] | None = None


def _checkout_caller() -> tuple[str, ...]:
    callers: list[str] = []
    frame: FrameType | None = sys._getframe(1)
    while frame is not None and len(callers) < 4:
        code = frame.f_code
        if code.co_filename.startswith(_APP_DIR) and code.co_filename != __file__:
            callers.append(f"{code.co_filename.removeprefix(_APP_DIR)}:{frame.f_lineno}:{code.co_name}")
        frame = frame.f_back
    return tuple(callers)


def _thread_stack(frame: FrameType | None) -> tuple[str, ...]:
    frames: list[str] = []
    while frame is not None and len(frames) < _MAX_STACK_DEPTH:
        code = frame.f_code
        file = "/".join(code.co_filename.rsplit("/", 2)[-2:])
        frames.append(f"{file}:{frame.f_lineno}:{code.co_name}")
        frame = frame.f_back
    return tuple(frames)


def _lease_snapshot(lease: _Lease, now: float) -> dict[str, object]:
    active_sql = lease.active_sql
    return {
        "held_ms": int((now - lease.checked_out_at) * 1000),
        "caller": lease.caller,
        "route": lease.route,
        "checkout_thread": lease.checkout_thread,
        "mysql_thread_id": lease.db_thread_id,
        "active_sql": active_sql[0] if active_sql else None,
        "sql_ms": max(0, int((now - active_sql[1]) * 1000)) if active_sql else None,
        "sql_thread": active_sql[2] if active_sql else None,
    }


class DiagnosticQueuePool(QueuePool):
    """Record exhaustion at the common pool acquisition boundary."""

    diagnostic_timeout_callback: Callable[[], None] | None = None

    def _do_get(self):
        try:
            return super()._do_get()
        except SATimeoutError:
            callback = self.diagnostic_timeout_callback
            if callback is not None:
                callback()
            raise


class PoolDiagnostics:
    def __init__(self, engine: Engine, capacity: int) -> None:
        if isinstance(engine.pool, DiagnosticQueuePool):
            engine.pool.diagnostic_timeout_callback = self.record_timeout
        self._capacity = capacity
        self._lock = threading.Lock()
        self._leases: dict[int, _Lease] = {}
        self._next_snapshot: dict[str, float] = {}
        event.listen(engine, "checkout", self._checkout)
        event.listen(engine, "checkin", self._release)
        event.listen(engine, "detach", self._detach)
        event.listen(engine, "before_cursor_execute", self._before_sql)
        event.listen(engine, "after_cursor_execute", self._after_sql)
        event.listen(engine, "handle_error", self._sql_error)

    def _checkout(self, dbapi_connection, record: ConnectionPoolEntry, _proxy) -> None:
        now = time.monotonic()
        scope = request_scope_var.get()
        route = getattr(scope.get("route"), "path", None) if scope is not None else None
        thread_id = getattr(dbapi_connection, "thread_id", None)
        lease = _Lease(
            now,
            _checkout_caller(),
            route,
            threading.get_ident(),
            id(dbapi_connection),
            thread_id() if callable(thread_id) else None,
        )
        record.info[_LEASE_KEY] = lease
        try:
            with self._lock:
                self._leases[id(record)] = lease
                frozen = self._freeze("saturated") if len(self._leases) >= self._capacity else None
            if frozen is not None:
                self._emit("saturated", *frozen)
        except Exception:
            logger.exception("[db.pool.snapshot] failed to capture pool diagnostics")

    def _release(self, _dbapi_connection, record: ConnectionPoolEntry) -> None:
        record.info.pop(_LEASE_KEY, None)
        with self._lock:
            self._leases.pop(id(record), None)

    def _detach(self, dbapi_connection, record: ConnectionPoolEntry) -> None:
        # SQLAlchemy returns the slot before dispatching detach. It may already have a new owner.
        with self._lock:
            lease = self._leases.get(id(record))
            if lease is not None and lease.dbapi_id == id(dbapi_connection):
                self._leases.pop(id(record), None)

    @staticmethod
    def _active_lease(conn: Connection) -> _Lease | None:
        pooled = conn.connection
        lease = pooled.info.get(_LEASE_KEY)
        if lease is not None and lease.dbapi_id == id(pooled.dbapi_connection):
            return lease
        return None

    @staticmethod
    def _before_sql(conn: Connection, _cursor, statement: str, _params, _context, _executemany) -> None:
        lease = PoolDiagnostics._active_lease(conn)
        if lease is not None:
            match = _SQL_VERB.match(statement)
            verb = match[1].upper() if match else ""
            lease.active_sql = (verb if verb in _SQL_OPERATIONS else "OTHER", time.monotonic(), threading.get_ident())

    @staticmethod
    def _after_sql(conn: Connection, _cursor, _statement, _params, _context, _executemany) -> None:
        lease = PoolDiagnostics._active_lease(conn)
        if lease is not None:
            lease.active_sql = None

    @staticmethod
    def _sql_error(context: ExceptionContext) -> None:
        connection = context.connection
        if connection is not None and not connection.invalidated:
            lease = PoolDiagnostics._active_lease(connection)
            if lease is not None:
                lease.active_sql = None

    def record_timeout(self) -> None:
        self._capture("checkout_timeout")

    def _freeze(self, reason: str):
        # Caller holds the lock while deciding to capture and copying the owners.
        now = time.monotonic()
        if now < self._next_snapshot.get(reason, 0):
            return None
        self._next_snapshot[reason] = now + _SNAPSHOT_INTERVAL
        count = len(self._leases)
        sql_threads = {sql[2] for lease in self._leases.values() if (sql := lease.active_sql) is not None}
        oldest = nsmallest(_MAX_OWNERS, self._leases.values(), key=attrgetter("checked_out_at"))
        owners = [_lease_snapshot(lease, now) for lease in oldest]
        return count, sql_threads, owners

    def _capture(self, reason: str) -> None:
        try:
            with self._lock:
                frozen = self._freeze(reason)
            if frozen is not None:
                self._emit(reason, *frozen)
        except Exception:
            logger.exception("[db.pool.snapshot] failed to capture pool diagnostics")

    def _emit(self, reason, count, sql_threads, owners) -> None:
        try:
            frames_by_thread = sys._current_frames()
            stacks: dict[tuple[str, ...], list[int]] = defaultdict(list)
            for thread_id in sorted(frames_by_thread, key=lambda thread_id: thread_id not in sql_threads):
                stacks[_thread_stack(frames_by_thread[thread_id])].append(thread_id)
            groups = sorted(stacks.items(), key=lambda group: (group[1][0] not in sql_threads, -len(group[1])))
            logger.warning(
                "[db.pool.snapshot] %s",
                json.dumps(
                    {
                        "reason": reason,
                        "capacity": self._capacity,
                        "checked_out": count,
                        "oldest_owners": owners,
                        "threads": len(frames_by_thread),
                        "stack_groups": [
                            {"count": len(threads), "thread_ids": threads[:16], "frames": frames}
                            for frames, threads in groups[:_MAX_STACK_GROUPS]
                        ],
                    },
                    separators=(",", ":"),
                ),
            )
        except Exception:
            logger.exception("[db.pool.snapshot] failed to capture pool diagnostics")
