"""Wait for request capacity before entering the shared synchronous workers."""

import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import anyio
from anyio.lowlevel import RunVar
from fastapi import HTTPException
from sqlalchemy.pool import QueuePool
from starlette.requests import HTTPConnection

from app import logger
from app.utils.db_metrics import (
    db_admission_active,
    db_admission_limit,
    db_admission_timeout_total,
    db_admission_wait_seconds,
    db_admission_waiting,
)
from app.utils.request_context import request_id_var
from config import SQLALCHEMY_POOL_TIMEOUT

from . import base

_limiter: RunVar[anyio.CapacityLimiter] = RunVar("panel_db_request_limiter")


def _request_limiter() -> anyio.CapacityLimiter:
    limiter = _limiter.get(None)
    if limiter is None:
        # Leave workers for admitted handlers and spare connections for nested
        # GetDB calls / scheduler jobs. A request may hold DB state between
        # several separately scheduled sync dependencies and its handler.
        workers = anyio.to_thread.current_default_thread_limiter().total_tokens
        capacity = max(1, int(workers // 2))
        pool = base.engine.pool
        if isinstance(pool, QueuePool) and pool.size() > 0:
            capacity = min(capacity, pool.size())
            if pool._max_overflow >= 0:
                capacity = min(capacity, max(1, (pool.size() + pool._max_overflow) // 2))
        limiter = anyio.CapacityLimiter(capacity)
        _limiter.set(limiter)
        db_admission_limit.set(capacity)
    return limiter


@asynccontextmanager
async def db_request_slot(*, connection: HTTPConnection | None = None) -> AsyncIterator[None]:
    limiter = _request_limiter()
    pool = base.engine.pool
    timeout = pool.timeout() if isinstance(pool, QueuePool) else SQLALCHEMY_POOL_TIMEOUT
    started = time.monotonic()
    db_admission_waiting.inc()
    try:
        try:
            await anyio.lowlevel.checkpoint_if_cancelled()
            try:
                limiter.acquire_nowait()
            except anyio.WouldBlock:
                if timeout <= 0:
                    raise TimeoutError from None
                with anyio.fail_after(timeout):
                    await limiter.acquire()
        except TimeoutError:
            db_admission_timeout_total.inc()
            scope = connection.scope if connection is not None else {}
            logger.warning(
                "[db.admission.timeout] rid=%s transport=%s route=%s timeout=%s",
                request_id_var.get() or "-",
                scope.get("type", "-"),
                getattr(scope.get("route"), "path", "-"),
                timeout,
            )
            raise HTTPException(status_code=503, detail="Database request capacity exhausted") from None
    finally:
        db_admission_waiting.dec()
        db_admission_wait_seconds.observe(time.monotonic() - started)

    db_admission_active.inc()
    try:
        yield
    finally:
        db_admission_active.dec()
        limiter.release()


async def request_db_admission(connection: HTTPConnection) -> AsyncIterator[None]:
    # Request scope intentionally includes background callbacks. The main sub
    # rendering session can still close at function scope independently.
    async with db_request_slot(connection=connection):
        yield
