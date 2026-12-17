"""Exercise the real dependency/worker/QueuePool boundary, without MySQL."""

import asyncio
import sys
from unittest.mock import MagicMock

import anyio
import httpx
import pytest
from fastapi import BackgroundTasks, Depends, FastAPI
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import QueuePool


@pytest.fixture
def database(monkeypatch):
    # share.py discovers public network addresses at import; unrelated to DB.
    share = MagicMock(__name__="app.subscription.share")
    monkeypatch.setitem(sys.modules, "app.subscription.share", share)
    import app.db as database

    return database


@pytest.fixture
def pool(request, monkeypatch, database, tmp_path):
    import app.db.base as database_base

    engine = create_engine(
        f"sqlite:///{tmp_path / 'admission.sqlite3'}",
        poolclass=QueuePool,
        pool_size=2,
        max_overflow=0,
        pool_timeout=getattr(request, "param", 0.5),
        connect_args={"check_same_thread": False},
    )
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(database_base, "engine", engine)
    yield engine.pool
    assert engine.pool.checkedout() == 0
    engine.dispose()


def test_concurrent_dependencies_do_not_starve_handler_workers(pool, database):
    api = FastAPI()

    def authenticate(db=Depends(database.get_db)):
        assert db.execute(text("SELECT 1")).scalar_one() == 1

    async def dependency_gap(_=Depends(authenticate)):
        # A scheduling turn between a sync dependency and its handler is normal
        # FastAPI behavior; make the ordering reproducible on a fast test host.
        await anyio.sleep(0.02)

    @api.get("/user", dependencies=[Depends(dependency_gap)])
    def user(db=Depends(database.get_db)):
        return {"value": db.execute(text("SELECT 2")).scalar_one()}

    @api.get("/probe")
    async def probe():
        return {"alive": True}

    async def scenario():
        anyio.to_thread.current_default_thread_limiter().total_tokens = 2
        transport = httpx.ASGITransport(app=api, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://panel") as client:
            requests = [asyncio.create_task(client.get("/user")) for _ in range(8)]
            await anyio.sleep(0.03)
            assert (await client.get("/probe")).status_code == 200
            responses = await asyncio.wait_for(asyncio.gather(*requests), 5)
        assert [response.status_code for response in responses] == [200] * 8
        assert [response.json() for response in responses] == [{"value": 2}] * 8

    asyncio.run(scenario())


def test_request_session_is_available_to_legacy_background(pool, database):
    from sqlalchemy import ForeignKey, insert
    from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

    class Base(DeclarativeBase):
        pass

    class Parent(Base):
        __tablename__ = "admission_parent"
        id: Mapped[int] = mapped_column(primary_key=True)
        children: Mapped[list["Child"]] = relationship()

    class Child(Base):
        __tablename__ = "admission_child"
        id: Mapped[int] = mapped_column(primary_key=True)
        parent_id: Mapped[int] = mapped_column(ForeignKey("admission_parent.id"))

    engine = database.SessionLocal.kw["bind"]
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(insert(Parent).values(id=1))
        connection.execute(insert(Child).values(id=7, parent_id=1))
    api = FastAPI()
    results = []

    @api.get("/user")
    def user(bg: BackgroundTasks, db=Depends(database.get_db)):
        parent = db.get(Parent, 1)

        def background():
            # Some existing callbacks reuse db; others open a second GetDB.
            # Session.close would detach parent; a plain SELECT here would miss
            # that regression because SQLAlchemy can reopen a closed Session.
            results.append(parent.children[0].id)
            with database.GetDB() as other:
                results.append(other.execute(text("SELECT 3")).scalar_one())

        bg.add_task(background)
        return {"ok": True}

    async def scenario():
        anyio.to_thread.current_default_thread_limiter().total_tokens = 2
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://panel") as client:
            responses = await asyncio.gather(*(client.get("/user") for _ in range(4)))
        assert [response.status_code for response in responses] == [200] * 4

    asyncio.run(scenario())
    assert results == [7, 3] * 4


def test_admission_timeout_and_cancel_do_not_leak_capacity(pool, database):
    from app.db.request_admission import _request_limiter
    from app.utils.db_metrics import db_admission_timeout_total

    api = FastAPI()

    async def scenario():
        anyio.to_thread.current_default_thread_limiter().total_tokens = 2
        entered = asyncio.Event()
        release = asyncio.Event()

        @api.get("/hold")
        async def hold(db=Depends(database.get_db)):
            entered.set()
            await release.wait()
            return {"ok": True}

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://panel") as client:
            owner = asyncio.create_task(client.get("/hold"))
            await asyncio.wait_for(entered.wait(), 2)
            before = db_admission_timeout_total._value.get()
            rejected = await client.get("/hold")
            assert rejected.status_code == 503
            assert db_admission_timeout_total._value.get() == before + 1
            assert pool.checkedout() == 1

            waiting = asyncio.create_task(client.get("/hold"))
            await anyio.sleep(0.01)
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
            assert _request_limiter().borrowed_tokens == 1

            # Cancellation after acquiring both a permit and a DB connection
            # must unwind Session first and then return its own permit.
            owner.cancel()
            with pytest.raises(asyncio.CancelledError):
                await owner
            assert pool.checkedout() == 0
            assert _request_limiter().borrowed_tokens == 0
            release.set()
            assert (await client.get("/hold")).status_code == 200

    asyncio.run(scenario())


@pytest.mark.parametrize("error_in_background", [False, True])
def test_error_unwinds_session_and_admission(pool, database, error_in_background):
    from app.db.request_admission import _request_limiter

    api = FastAPI()

    def fail():
        raise RuntimeError("test failure")

    @api.get("/fail")
    def failing(bg: BackgroundTasks, db=Depends(database.get_db)):
        if error_in_background:
            bg.add_task(fail)
            return {"ok": True}
        fail()

    @api.get("/ok")
    def ok(db=Depends(database.get_db)):
        return {"ok": True}

    async def scenario():
        anyio.to_thread.current_default_thread_limiter().total_tokens = 2
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://panel") as client:
            with pytest.raises(RuntimeError, match="test failure"):
                await client.get("/fail")
            assert pool.checkedout() == 0
            assert _request_limiter().borrowed_tokens == 0
            assert (await client.get("/ok")).status_code == 200

    asyncio.run(scenario())


def test_function_session_closes_but_request_admission_covers_background(pool, database):
    from app.db.request_admission import _request_limiter

    api = FastAPI()
    observations = []

    @api.get("/sub")
    def sub(bg: BackgroundTasks, db=Depends(database.get_db_for_sync_handler, scope="function")):
        database.checkout_db_connection(db)

        async def background():
            observations.append((pool.checkedout(), _request_limiter().borrowed_tokens))

        bg.add_task(background)
        return {"ok": True}

    async def scenario():
        anyio.to_thread.current_default_thread_limiter().total_tokens = 2
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://panel") as client:
            assert (await client.get("/sub")).status_code == 200
        assert _request_limiter().borrowed_tokens == 0

    asyncio.run(scenario())
    assert observations == [(0, 1)]


@pytest.mark.parametrize("pool", [0], indirect=True)
def test_zero_timeout_accepts_free_slot_and_rejects_busy_slot(pool, database):
    api = FastAPI()

    async def scenario():
        anyio.to_thread.current_default_thread_limiter().total_tokens = 2
        entered = asyncio.Event()
        release = asyncio.Event()

        @api.get("/ok")
        def ok(db=Depends(database.get_db)):
            return {"ok": True}

        @api.get("/hold")
        async def hold(db=Depends(database.get_db)):
            entered.set()
            await release.wait()
            return {"ok": True}

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://panel") as client:
            assert (await client.get("/ok")).status_code == 200
            owner = asyncio.create_task(client.get("/hold"))
            await asyncio.wait_for(entered.wait(), 2)
            assert (await client.get("/ok")).status_code == 503
            release.set()
            assert (await owner).status_code == 200
            assert (await client.get("/ok")).status_code == 200

    asyncio.run(scenario())
