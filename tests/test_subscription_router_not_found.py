"""Маршруты подписки, которые раньше отдавали браузеру голый JSON (NPVPN-2374).

Ссылка без токена (/sub/), опечатка в типе клиента и лишний хвост пути ведут на
ту же 404-страницу, что и неверный токен. Проверяем маршрутизацию FastAPI целиком:
ошибка тут — в сопоставлении путей и валидации параметров, а не в одной функции.

Роутер грузим напрямую через importlib (как tests/test_not_found_page.py), а
тяжёлый app.subscription.share заглушаем: он тянет xray-конфиги, ненужные здесь.
Запросы шлём прямо в ASGI-приложение — без TestClient, которому нужен httpx.
"""

from __future__ import annotations

import asyncio
import importlib.util
import pathlib
import sys
from unittest.mock import MagicMock

import pytest
from fastapi import APIRouter, FastAPI, Response

from app.utils.subscription_noindex import SubscriptionNoindexApp

_ROOT = pathlib.Path(__file__).parent.parent
_TOKEN = "tok"


@pytest.fixture
def sub(monkeypatch):
    share = MagicMock()
    share.__name__ = "app.subscription.share"
    monkeypatch.setitem(sys.modules, "app.subscription.share", share)

    spec = importlib.util.spec_from_file_location("app.routers.subscription", _ROOT / "app/routers/subscription.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "app.routers.subscription", module)
    spec.loader.exec_module(module)

    calls: list[str] = []

    def _not_found(request, db, token):
        calls.append(token)
        return Response(f"not-found:{token}", status_code=404)

    monkeypatch.setattr(module, "render_not_found", _not_found)
    module.not_found_calls = calls
    return module


def _app(sub) -> FastAPI:
    from app.db import Session, get_db

    app = SubscriptionNoindexApp()
    app.include_router(sub.router)
    app.dependency_overrides[get_db] = lambda: None
    app.dependency_overrides[sub.get_db_for_sync_handler] = lambda: MagicMock(spec=Session)
    return app


def _get(app: FastAPI, path: str) -> tuple[int, bytes]:
    status, _, body = _request(app, path)
    return status, body


def _request(
    app: FastAPI, path: str, query: str = "", *, checker: bool = False
) -> tuple[int, dict[bytes, bytes], bytes]:
    messages: list[dict] = []
    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query.encode(),
        "headers": [(b"accept", b"*/*"), (b"user-agent", b"Xray-Checker")]
        if checker
        else [(b"accept", b"text/html"), (b"host", b"panel.test")],
        "scheme": "http",
        "server": ("panel.test", 80),
        "client": ("127.0.0.1", 1),
        "root_path": "",
        "http_version": "1.1",
    }

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(message):
        messages.append(message)

    asyncio.run(app(scope, receive, send))
    body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    return messages[0]["status"], dict(messages[0]["headers"]), body


@pytest.mark.parametrize("path", ["/sub", "/sub/"])
def test_link_without_token_gets_not_found_page(sub, path):
    status, body = _get(_app(sub), path)

    assert (status, body) == (404, b"not-found:")
    assert sub.not_found_calls == [""]


def test_unknown_client_type_gets_not_found_page_before_user_lookup(sub, monkeypatch):
    def _must_not_be_called(token, db):
        raise AssertionError("с неизвестным типом клиента пользователя не ищем")

    monkeypatch.setattr(sub, "resolve_subscription_context", _must_not_be_called)

    status, body = _get(_app(sub), f"/sub/{_TOKEN}/456465")

    # раньше: 422 с JSON от валидации regex в Path
    assert (status, body) == (404, f"not-found:{_TOKEN}".encode())


def test_known_client_type_with_bad_token_gets_not_found_page(sub, monkeypatch):
    monkeypatch.setattr(sub, "resolve_subscription_context", lambda token, db: (None, False, None))

    status, body = _get(_app(sub), f"/sub/{_TOKEN}/v2ray")

    assert (status, body) == (404, f"not-found:{_TOKEN}".encode())


# Типы из выданных ссылок: до NPVPN-2374 их держал regex в Path, теперь — только
# ключи client_config. Список фиксируем явно, чтобы рабочая ссылка не стала 404
@pytest.mark.parametrize("client_type", ["sing-box", "clash-meta", "clash", "outline", "v2ray", "v2ray-json", "incy"])
def test_known_client_type_with_user_renders_subscription(sub, monkeypatch, client_type):
    dbuser = MagicMock(expire=None)
    rendered: list = []

    def _render(db, ctx, plan):
        rendered.append(plan)
        return Response("subscription", status_code=200)

    monkeypatch.setattr(sub, "resolve_subscription_context", lambda token, db: (dbuser, False, None))
    monkeypatch.setattr(sub, "crud", MagicMock())
    monkeypatch.setattr(sub, "UserResponse", MagicMock())
    monkeypatch.setattr(sub, "resolve_bot_settings", lambda user: None)
    monkeypatch.setattr(sub, "get_panel_settings", lambda db: None)
    monkeypatch.setattr(sub, "build_render_context", lambda *args, **kwargs: "ctx")
    monkeypatch.setattr(sub, "render_subscription", _render)

    status, body = _get(_app(sub), f"/sub/{_TOKEN}/{client_type}")

    assert (status, body) == (200, b"subscription")
    assert [plan.config_format for plan in rendered] == [client_type]
    assert sub.not_found_calls == []


def test_db_dependency_does_not_reserve_connection_before_handler(sub, monkeypatch):
    """Ожидание запуска sync-хендлера не должно занимать соединение пула."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import QueuePool

    import app.db as database

    engine = create_engine("sqlite://", poolclass=QueuePool, pool_size=1, max_overflow=0, pool_timeout=0.01)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    dependency = database.get_db_for_sync_handler()
    try:
        with engine.connect():
            db = next(dependency)
        assert db.execute(text("SELECT 1")).scalar_one() == 1
    finally:
        dependency.close()
        assert engine.pool.checkedout() == 0
        engine.dispose()


@pytest.mark.parametrize("suffix", ["", "/"])
def test_subscription_releases_connection_before_background_update(sub, monkeypatch, suffix):
    """Фоновый апдейт получает единственный слот после закрытия основной сессии."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import QueuePool

    import app.db as database

    engine = create_engine(
        "sqlite://",
        poolclass=QueuePool,
        pool_size=1,
        max_overflow=0,
        pool_timeout=0.01,
        connect_args={"check_same_thread": False},
    )
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    dbuser = MagicMock(id=42, expire=None)
    background_results = []
    checkout_counts = []
    checkout = sub.checkout_db_connection

    def checkout_in_handler(db):
        before = engine.pool.checkedout()
        checkout(db)
        checkout_counts.append((before, engine.pool.checkedout()))

    def resolve_context(token, db):
        assert db.execute(text("SELECT 1")).scalar_one() == 1
        return dbuser, False, None

    def update_background(user_id, user_agent):
        with database.GetDB() as db:
            background_results.append((user_id, db.execute(text("SELECT 2")).scalar_one()))

    monkeypatch.setattr(sub, "resolve_subscription_context", resolve_context)
    monkeypatch.setattr(sub, "checkout_db_connection", checkout_in_handler)
    monkeypatch.setattr(sub, "crud", MagicMock())
    monkeypatch.setattr(sub, "UserResponse", MagicMock())
    monkeypatch.setattr(sub, "resolve_bot_settings", lambda user: {})
    monkeypatch.setattr(sub, "get_panel_settings", lambda db: {})
    render_context = MagicMock(is_revoked=False, is_disabled=False, user_id=dbuser.id)
    monkeypatch.setattr(sub, "build_render_context", lambda *args, **kwargs: render_context)
    monkeypatch.setattr(sub, "render_subscription", lambda db, ctx, plan: Response("subscription"))
    monkeypatch.setattr(sub, "_update_user_sub_bg", update_background)
    api = FastAPI()
    api.include_router(sub.router)
    try:
        status, _, body = _request(api, f"/sub/{_TOKEN}{suffix}", checker=True)
        assert (status, body) == (200, b"subscription")
        assert checkout_counts == [(0, 1)]
        assert background_results == [(42, 2)]
        assert engine.pool.checkedout() == 0
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("revoked", "expire", "limited", "template"),
    [
        (False, None, False, None),
        (True, None, False, "revoked.html"),
        (False, 1, False, "expired.html"),
        (False, None, True, "limited.html"),
    ],
)
def test_subscription_html_pages_are_noindex(sub, monkeypatch, revoked, expire, limited, template):
    dbuser = MagicMock(expire=expire)
    monkeypatch.setattr(sub, "resolve_subscription_context", lambda token, db: (dbuser, revoked, None))
    monkeypatch.setattr(sub, "crud", MagicMock(**{"is_device_limit_reached.return_value": limited}))
    monkeypatch.setattr(sub, "UserResponse", MagicMock())
    monkeypatch.setattr(sub, "resolve_bot_settings", lambda user: {})
    monkeypatch.setattr(sub, "get_panel_settings", lambda db: {})
    monkeypatch.setattr(sub, "build_subscription_page_context", lambda *args, **kwargs: {})
    monkeypatch.setattr(sub, "render_template", lambda name, context: name)

    status, headers, body = _request(_app(sub), f"/sub/{_TOKEN}/")

    assert status == 200
    assert body == (template or sub.SUBSCRIPTION_PAGE_FILENAME).encode()
    assert headers[b"x-robots-tag"] == b"noindex"


def test_extra_path_tail_gets_not_found_page(sub):
    status, body = _get(_app(sub), f"/sub/{_TOKEN}/a/b/c")

    assert (status, body) == (404, f"not-found:{_TOKEN}".encode())


@pytest.mark.parametrize(
    ("path", "query", "location"),
    [
        (f"/sub/{_TOKEN}/v2ray/", "", f"/sub/{_TOKEN}/v2ray"),
        (f"/sub/{_TOKEN}/info/", "", f"/sub/{_TOKEN}/info"),
        (f"/sub/{_TOKEN}/usage/", "start=1", f"/sub/{_TOKEN}/usage?start=1"),
    ],
)
def test_trailing_slash_redirects_to_known_route(sub, path, query, location):
    # раньше это делал redirect_slashes Starlette; catch-all его перехватывал,
    # и рабочая ссылка со слешем на конце получала 404
    status, headers, _ = _request(_app(sub), path, query)

    assert (status, headers[b"location"].decode()) == (307, location)
    assert sub.not_found_calls == []


@pytest.mark.parametrize("path", [f"/sub/{_TOKEN}/a/b/", f"/sub/{_TOKEN}/456465/"])
def test_trailing_slash_on_unknown_path_gets_not_found_page(sub, path):
    # редирект только туда, где есть что отдать; иначе клиент без поддержки
    # редиректов получил бы 307 вместо 404
    status, body = _get(_app(sub), path)

    assert (status, body) == (404, f"not-found:{_TOKEN}".encode())


@pytest.mark.parametrize("path", ["/sub//v2ray", "/sub//a/b"])
def test_empty_token_with_suffix_gets_not_found_page(sub, path):
    # токен потерялся в середине ссылки: под {token} пустой сегмент не подходит,
    # без отдельного маршрута FastAPI отдал бы голый JSON 404
    status, body = _get(_app(sub), path)

    assert (status, body) == (404, b"not-found:")


def test_catch_all_is_the_last_route(sub):
    # Маршрут, объявленный ниже /{token}/{rest:path}, стал бы недостижим
    assert sub.router.routes[-1].path.endswith("/{token}/{rest:path}")


def test_own_routes_do_not_take_subscription_path(sub):
    assert sub.subscription_path_taken(_app(sub).routes) is False


@pytest.mark.parametrize("suffix", ["", "/"])
def test_foreign_route_on_subscription_path_is_detected(sub, suffix):
    app = _app(sub)
    foreign = APIRouter()
    foreign.add_api_route(f"/{sub.XRAY_SUBSCRIPTION_PATH}{suffix}", lambda: {}, methods=["GET"])
    app.include_router(foreign)

    assert sub.subscription_path_taken(app.routes) is True


@pytest.mark.parametrize("suffix", ["", "/v2ray"])
@pytest.mark.parametrize("mode,expected", [("standard", "v2ray"), ("per_tunnel", "v2ray-json")])
def test_checker_format_depends_on_subscription_owner(sub, monkeypatch, suffix, mode, expected):
    dbuser = MagicMock(expire=None)
    ctx = MagicMock(
        is_revoked=False,
        is_disabled=False,
        bot_settings={"subscription_delivery_mode": mode},
        panel_settings={},
        response_headers={},
    )
    generate = MagicMock(return_value="payload")
    monkeypatch.setattr(sub, "resolve_subscription_context", lambda token, db: (dbuser, False, None))
    monkeypatch.setattr(sub, "crud", MagicMock())
    monkeypatch.setattr(sub, "UserResponse", MagicMock())
    monkeypatch.setattr(sub, "resolve_bot_settings", lambda user: ctx.bot_settings)
    monkeypatch.setattr(sub, "get_panel_settings", lambda db: {})
    monkeypatch.setattr(sub, "build_render_context", lambda *args, **kwargs: ctx)
    monkeypatch.setattr(sub, "generate_subscription", generate)
    monkeypatch.setattr(sub, "_update_user_sub_bg", lambda *args: None)
    status, headers, _ = _request(_app(sub), f"/sub/{_TOKEN}{suffix}", checker=True)
    assert status == 200
    assert generate.call_args.kwargs["config_format"] == expected
    assert generate.call_args.kwargs["as_base64"] == (mode == "standard")
    assert headers[b"content-type"].startswith(b"application/json" if mode == "per_tunnel" else b"text/plain")


@pytest.mark.parametrize("config_format", ["clash", "clash-meta", "sing-box", "outline"])
@pytest.mark.parametrize("delivery_mode", ["standard", "per_tunnel"])
def test_revoked_non_v2ray_skips_config_generator(sub, monkeypatch, config_format, delivery_mode):
    ctx = MagicMock(
        is_revoked=True,
        bot_settings={"subscription_delivery_mode": delivery_mode},
        panel_settings={},
        response_headers={},
    )
    generator = MagicMock(return_value="test config")
    monkeypatch.setattr(sub, "generate_subscription", generator)
    plan = sub.SubscriptionRenderPlan(config_format, False, False, "application/json")

    response = sub.render_subscription(None, ctx, plan)

    assert response.status_code == 403
    assert response.body == b""
    generator.assert_not_called()


@pytest.mark.parametrize(
    ("config_format", "revoked", "bot_settings", "expected_format"),
    [
        ("v2ray", True, {}, "v2ray"),
        ("v2ray-json", True, {}, "v2ray-json"),
        ("incy", True, {}, "incy"),
        ("v2ray", True, {"subscription_delivery_mode": "per_tunnel"}, "v2ray-json"),
        ("v2ray-json", True, {"subscription_delivery_mode": "per_tunnel"}, "v2ray-json"),
        ("incy", True, {"subscription_delivery_mode": "per_tunnel"}, "v2ray-json"),
        ("clash", False, {"subscription_delivery_mode": "per_tunnel"}, "v2ray-json"),
        ("clash", False, {}, "clash"),
    ],
)
def test_config_generator_keeps_supported_subscription_behaviour(
    sub, monkeypatch, config_format, revoked, bot_settings, expected_format
):
    ctx = MagicMock(
        is_revoked=revoked, is_disabled=False, bot_settings=bot_settings, panel_settings={}, response_headers={}
    )
    generator = MagicMock(return_value="test config")
    monkeypatch.setattr(sub, "generate_subscription", generator)
    plan = sub.SubscriptionRenderPlan(config_format, False, False, "application/json")

    response = sub.render_subscription(None, ctx, plan)

    assert response.status_code == 200
    assert response.body == b"test config"
    assert generator.call_args.kwargs["revoked"] is revoked
    assert generator.call_args.kwargs["config_format"] == expected_format


def test_old_subscription_generation_is_revoked_when_timestamps_round_to_same_second(sub, monkeypatch):
    from datetime import datetime
    from types import SimpleNamespace

    user = SimpleNamespace(
        created_at=datetime(2020, 1, 1),
        sub_revoked_at=datetime(2026, 12, 10, 0, 0, 0, 500000),
        subscription_token="new-generation",
    )
    monkeypatch.setattr(
        sub,
        "get_subscription_payload",
        lambda _token: {
            "username": "alice",
            "created_at": datetime(2026, 12, 10, 0, 0, 1),
        },
    )
    monkeypatch.setattr(sub.crud, "get_user", lambda _db, _username: user)
    assert sub.resolve_subscription_context("old-generation", None)[1] is True
    assert sub.resolve_subscription_context("new-generation", None)[1] is False
    user.sub_revoked_at = datetime(2026, 12, 10, 0, 0, 0)
    assert sub.resolve_subscription_context("old-generation", None)[1] is True
    monkeypatch.setattr(
        sub,
        "get_subscription_payload",
        lambda _token: {"username": "alice", "created_at": datetime(2026, 12, 11)},
    )
    user.subscription_token = None
    assert sub.resolve_subscription_context("legacy-valid", None)[1] is False
    user.subscription_token = "backfilled"
    assert sub.resolve_subscription_context("legacy-valid", None)[1] is False
    user.sub_revoked_at = None
    assert sub.resolve_subscription_context("old-generation", None)[1] is False


def test_disabled_info_does_not_expose_connection_data(sub, monkeypatch):
    """Опрос статуса выключенного пользователя не раскрывает данные подключения."""
    from app.models.user import SubscriptionUserResponse, UserStatus

    data = SubscriptionUserResponse.model_construct(
        status=UserStatus.disabled,
        links=["secret"],
        proxies={"vless": {"id": "secret"}},
        inbounds={"vless": ["in"]},
        subscription_url="secret",
        subscription_token="secret",
    )
    monkeypatch.setattr(sub.SubscriptionUserResponse, "model_validate", lambda _user: data)
    monkeypatch.setattr(sub.crud, "count_active_devices", lambda _db, _user: 0)
    result = sub.user_subscription_info(data, None)
    assert result.status == UserStatus.disabled
    assert not result.links and not result.proxies and not result.subscription_url and not result.subscription_token


@pytest.mark.parametrize(("revoked", "expected"), [(False, "disabled.html"), (True, "revoked.html")])
def test_disabled_html_priority_and_safe_context(sub, monkeypatch, revoked, expected):
    """Отзыв скрывает disabled, disabled опережает истечение и лимит."""
    from app.models.user import UserStatus

    user = MagicMock(expire=1, status=UserStatus.disabled)
    monkeypatch.setattr(sub, "resolve_subscription_context", lambda _token, _db: (user, revoked, None))
    crud = MagicMock()
    monkeypatch.setattr(sub, "crud", crud)
    context = MagicMock(return_value={})
    monkeypatch.setattr(sub, "build_subscription_page_context", context)
    monkeypatch.setattr(sub, "render_template", lambda name, _ctx: name)
    request = MagicMock(headers={"Accept": "text/html"})
    response = sub.user_subscription(request, _TOKEN, MagicMock(), MagicMock(), "", None, None, None, None)
    assert (response.status_code, response.body) == (200, expected.encode())
    assert context.call_args.kwargs == {"revoked": revoked, "disabled": not revoked}
    crud.backfill_validated_subscription_token.assert_not_called()
    crud.is_device_limit_reached.assert_not_called()


@pytest.mark.parametrize("config_format", ["clash", "clash-meta", "sing-box", "outline"])
def test_disabled_unsupported_formats_are_forbidden(sub, monkeypatch, config_format):
    """Неподдерживаемые форматы не получают профиль даже в per_tunnel."""
    ctx = MagicMock(
        is_revoked=False,
        is_disabled=True,
        bot_settings={"subscription_delivery_mode": "per_tunnel"},
        response_headers={},
    )
    generator = MagicMock()
    monkeypatch.setattr(sub, "generate_subscription", generator)
    response = sub.render_subscription(None, ctx, sub.SubscriptionRenderPlan(config_format, False, False, "text/plain"))
    assert response.status_code == 403
    generator.assert_not_called()


def test_disabled_device_revoke_is_forbidden(sub, monkeypatch):
    """Выключенная подписка не меняет устройства."""
    from fastapi import HTTPException

    from app.models.user import UserStatus

    user = MagicMock(status=UserStatus.disabled, expire=None)
    monkeypatch.setattr(sub, "resolve_subscription_context", lambda _token, _db: (user, False, None))
    crud = MagicMock()
    monkeypatch.setattr(sub, "crud", crud)
    with pytest.raises(HTTPException) as exc:
        sub.revoke_subscription_device(None, _TOKEN, 1, None)
    assert exc.value.status_code == 403
    crud.get_user_device.assert_not_called()


@pytest.mark.parametrize("config_format", ["v2ray", "v2ray-json", "incy"])
@pytest.mark.parametrize("expired", [False, True])
def test_disabled_context_and_delivery_only_emit_status_stub(sub, monkeypatch, config_format, expired):
    """Общий контекст и генератор не регистрируют устройство и отдают только заглушку."""
    import base64
    from types import SimpleNamespace

    import app.subscription as package
    import app.utils.system
    from app.models.settings import DEFAULT_PANEL_SETTINGS
    from app.models.user import UserStatus
    from app.subscription.clash import ClashConfiguration, ClashMetaConfiguration
    from app.subscription.outline import OutlineConfiguration
    from app.subscription.singbox import SingBoxConfiguration
    from app.subscription.v2ray import V2rayJsonConfig, V2rayShareLink

    for cls in (
        ClashConfiguration,
        ClashMetaConfiguration,
        OutlineConfiguration,
        SingBoxConfiguration,
        V2rayJsonConfig,
        V2rayShareLink,
    ):
        monkeypatch.setattr(package, cls.__name__, cls, raising=False)
    monkeypatch.setattr(app.utils.system, "get_public_ip", lambda: "192.0.2.1")
    monkeypatch.setattr(app.utils.system, "get_public_ipv6", lambda: "::1")
    spec = importlib.util.spec_from_file_location(
        "app.subscription.real_share_test", _ROOT / "app/subscription/share.py"
    )
    share = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(share)
    monkeypatch.setattr(sub, "generate_subscription", share.generate_subscription)
    monkeypatch.setattr(sub, "get_client_ip", lambda _request: None)
    monkeypatch.setattr(sub, "device_ip", lambda _ip, _nodes: None)
    monkeypatch.setattr(sub.xray, "nodes", {}, raising=False)
    monkeypatch.setattr(sub.xray, "hosts", {}, raising=False)
    from app.subscription import user_info

    register = MagicMock(side_effect=AssertionError("disabled не регистрирует устройство"))
    monkeypatch.setattr(user_info.crud, "register_subscription_device", register)
    empty_user = SimpleNamespace(username="123_test", expire=1, used_traffic=0, data_limit=0, proxies={}, inbounds={})
    user = MagicMock(username="123_test", expire=1, used_traffic=0, data_limit=0)
    user.model_copy.return_value = empty_user
    dbuser = SimpleNamespace(id=1, status=UserStatus.disabled)
    bot_settings = {
        "sub_client_note": "обычное объявление",
        "sub_profile_url": "",
        "sub_profile_title": "test",
        "bot_url": "https://example.test",
        "sub_support_url": "",
        "subscription_delivery_mode": "standard",
    }
    panel_settings = {
        **DEFAULT_PANEL_SETTINGS,
        "sub_disabled_announce_text": "Выключена",
        "sub_disabled_server_text": ["Доступ выключен"],
    }
    request = MagicMock(url="https://example.test/sub/token")
    ctx = sub.build_render_context(
        request,
        None,
        dbuser,
        user,
        bot_settings,
        panel_settings,
        token="token",
        is_revoked=False,
        is_expired=expired,
        user_agent="",
        x_hwid="device",
        x_device_os=None,
        x_ver_os=None,
        x_device_model=None,
    )
    assert base64.b64decode(ctx.response_headers["announce"].removeprefix("base64:")).decode() == "Выключена"
    response = sub.render_subscription(
        None, ctx, sub.SubscriptionRenderPlan(config_format, config_format == "v2ray", False, "text/plain")
    )
    assert response.status_code == 200
    body = response.body
    if config_format in ("v2ray", "incy"):
        body = base64.b64decode(body)
    import json
    from urllib.parse import unquote

    if config_format == "v2ray-json":
        assert "Доступ выключен" in json.dumps(json.loads(body), ensure_ascii=False)
    else:
        assert "Доступ выключен" in unquote(body.decode())
    assert b"123_test" not in body
    assert b"0.0.0.0" in body or b"198.18.0.1" in body
    register.assert_not_called()


def test_backfill_revalidates_presented_link_after_disabled_rollback(sub, monkeypatch):
    """Между откатом заполнения токена и повторным чтением ссылку могли отозвать."""
    user = MagicMock(status="active")
    resolve = MagicMock(side_effect=[(user, False, None), (user, True, None)])
    monkeypatch.setattr(sub, "resolve_subscription_context", resolve)
    monkeypatch.setattr(
        sub.crud, "backfill_validated_subscription_token", MagicMock(side_effect=sub.crud.SubscriptionDisabled)
    )
    db = MagicMock()
    assert sub._resolve_render_user("legacy", db) == (user, True)
    resolve.assert_called_with("legacy", db)
