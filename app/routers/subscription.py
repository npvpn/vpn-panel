from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import cast

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Path, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.routing import APIRoute, iter_route_contexts
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as SATimeoutError
from starlette.routing import BaseRoute

from app import logger, xray
from app.db import GetDB, Session, checkout_db_connection, crud, get_db, get_db_for_sync_handler
from app.db.models import User
from app.dependencies import get_validated_sub, validate_dates
from app.models.settings import overlay_subscription_messages
from app.models.user import SubscriptionUserResponse, UserResponse, UserStatus
from app.services.panel_settings import get_panel_settings
from app.subscription.address_context import collect_rotation_periods
from app.subscription.address_context_builder import build_address_context
from app.subscription.bot_settings import resolve_bot_settings
from app.subscription.bs_context_builder import build_bs_context, load_bs_usage_suffix
from app.subscription.headers import build_content_disposition, get_routing_header
from app.subscription.not_found import render_not_found
from app.subscription.page import build_subscription_page_context
from app.subscription.share import generate_subscription
from app.subscription.subscription_service import (
    SubscriptionClientConfigEntry,
    SubscriptionRenderContext,
    SubscriptionRenderPlan,
    build_subscription_response_headers,
    resolve_announce_text,
    resolve_subscription_plan_by_client_type,
    resolve_subscription_plan_by_user_agent,
)
from app.subscription.torrent_context_builder import build_torrent_context
from app.subscription.user_info import (
    get_empty_subscription_user,
    get_subscription_user_info,
    get_user_note,
    resolve_device_limit_subscription_state,
)
from app.templates import render_template
from app.utils.client_ip import device_ip, get_client_ip
from app.utils.jwt import get_subscription_payload
from config import (
    SUBSCRIPTION_PAGE_FILENAME,
    USE_CUSTOM_JSON_DEFAULT,
    USE_CUSTOM_JSON_FOR_HAPP,
    USE_CUSTOM_JSON_FOR_STREISAND,
    USE_CUSTOM_JSON_FOR_V2RAYN,
    USE_CUSTOM_JSON_FOR_V2RAYNG,
    XRAY_SUBSCRIPTION_PATH,
)

client_config: dict[str, SubscriptionClientConfigEntry] = {
    "clash-meta": {"config_format": "clash-meta", "media_type": "text/yaml", "as_base64": False, "reverse": False},
    "sing-box": {"config_format": "sing-box", "media_type": "application/json", "as_base64": False, "reverse": False},
    "clash": {"config_format": "clash", "media_type": "text/yaml", "as_base64": False, "reverse": False},
    "v2ray": {"config_format": "v2ray", "media_type": "text/plain", "as_base64": True, "reverse": False},
    "outline": {"config_format": "outline", "media_type": "application/json", "as_base64": False, "reverse": False},
    "v2ray-json": {
        "config_format": "v2ray-json",
        "media_type": "application/json",
        "as_base64": False,
        "reverse": False,
    },
    "incy": {"config_format": "incy", "media_type": "text/plain", "as_base64": False, "reverse": False},
}

router = APIRouter(tags=["Subscription"], prefix=f"/{XRAY_SUBSCRIPTION_PATH}")


def subscription_path_taken(routes: Iterable[BaseRoute], subscription_path: str | None = None) -> bool:
    """Занят ли путь подписки чужим маршрутом приложения (проверка при старте панели).

    Собственные маршруты этого роутера не в счёт: /sub и /sub/ отдают 404 на
    ссылку без токена (NPVPN-2374) и конфликтом не являются.
    Старт передаёт путь из своего модуля: именно его подменяет проверка lifecycle.
    """
    path = (XRAY_SUBSCRIPTION_PATH if subscription_path is None else subscription_path).strip("/")
    own_endpoints = {route.endpoint for route in router.routes if isinstance(route, APIRoute)}
    # В FastAPI 0.164 путь подключённого роутера есть у контекста маршрута,
    # а не у _IncludedRouter. Слеш на конце нормализуем: маршрут "/sub/" иначе
    # дал бы "/sub//" и конфликт не нашёлся бы.
    paths = {
        f"{(context.path or '').rstrip('/')}/"
        for context in iter_route_contexts(list(routes))
        if context.path is not None and context.endpoint not in own_endpoints
    }
    paths.add("/api/")
    return f"/{path}/" in paths


def resolve_subscription_context(token: str, db: Session):
    """
    Returns tuple: (dbuser or None, is_revoked: bool, created_at)
    - dbuser is None when token invalid/not found
    - is_revoked True when token is valid but revoked
    """
    sub = get_subscription_payload(token)
    if not sub:
        return None, False, None
    dbuser: User | None = crud.get_user(db, sub["username"])
    if not dbuser:
        return None, False, None
    # If token created before user record (e.g., renamed/recreated), treat as invalid
    if dbuser.created_at and sub.get("created_at") and dbuser.created_at > sub["created_at"]:
        return None, False, None
    revoked = False
    if dbuser.sub_revoked_at and sub.get("created_at"):
        revoked_at = dbuser.sub_revoked_at
        issued_at = sub["created_at"]
        # Current tokens round their issue time up. In the ambiguous second,
        # timestamps cannot distinguish a pre-revoke token from the new one.
        # DATETIME in MySQL may also discard revoke microseconds.
        rounded_revoke = revoked_at.replace(microsecond=0) + timedelta(seconds=1)
        revoked = bool(revoked_at > issued_at or (issued_at <= rounded_revoke and dbuser.subscription_token != token))
    return dbuser, revoked, sub.get("created_at")


def _resolve_render_user(token: str, db: Session) -> tuple[User | None, bool]:
    dbuser, is_revoked, _ = resolve_subscription_context(token, db)
    if dbuser is not None and not is_revoked and dbuser.status != UserStatus.disabled:
        try:
            crud.backfill_validated_subscription_token(db, dbuser)
        except crud.SubscriptionChanged:
            is_revoked = True
        except crud.SubscriptionDisabled:
            # Rollback сбросил снимок, в том числе поколение ссылки.
            dbuser, is_revoked, _ = resolve_subscription_context(token, db)
    return dbuser, is_revoked


def _update_user_sub_bg(user_id: int, user_agent: str) -> None:
    """
    Фоновый апдейт users.sub_updated_at / sub_last_user_agent.
    Запускается через FastAPI BackgroundTasks ПОСЛЕ ответа клиенту, чтобы
    одиночный UPDATE по строке users не блокировал горячий путь /sub/ и
    не приводил к 500 (1205 Lock wait timeout exceeded), когда параллельно
    с /sub/ идут массовые UPDATE'ы users из mailing_queue / record_usages /
    edit_user. Поля sub_updated_at и sub_last_user_agent читаются только
    админкой панели (telegram/utils/shared.py) для информации, никакая
    бизнес-логика на их актуальности не строится, поэтому потеря одного
    апдейта (или задержка ~ms) безопасна.
    """
    try:
        with GetDB() as db:
            dbuser = db.query(User).filter(User.id == user_id).first()
            if dbuser is None:
                return
            crud.update_user_sub(db, dbuser, user_agent)
    except (SATimeoutError, OperationalError) as exc:
        # Lock wait / pool timeout — поле обновит следующий /sub-запрос.
        logger.warning(
            "[sub.update_bg] skip user_id=%s due to %s: %s",
            user_id,
            type(exc).__name__,
            exc,
        )
    except Exception as exc:
        logger.warning(
            "[sub.update_bg] unexpected error user_id=%s: %s: %s",
            user_id,
            type(exc).__name__,
            exc,
        )


def build_render_context(
    request: Request,
    db: Session,
    dbuser: User,
    user: UserResponse,
    bot_settings: dict,
    panel_settings: dict,
    *,
    token: str,
    is_revoked: bool,
    is_expired: bool,
    user_agent: str,
    x_hwid: str | None,
    x_device_os: str | None,
    x_ver_os: str | None,
    x_device_model: str | None,
) -> SubscriptionRenderContext:
    """Общий контекст обоих /sub-эндпоинтов: лимиты устройств, БС-контекст, заголовки."""
    bot_settings = overlay_subscription_messages(bot_settings, panel_settings)
    is_disabled = not is_revoked and bool(dbuser.status == UserStatus.disabled)
    is_inactive = is_expired or is_disabled
    # NPVPN-2148: IP устройства для панели. Снимок реестра нод — джобы меняют словарь в других потоках.
    node_addresses = {node.address for node in list(xray.nodes.values())}
    client_ip = device_ip(get_client_ip(request), node_addresses)
    try:
        user, device_limited, device_limited_hard, unsupported_blocks = resolve_device_limit_subscription_state(
            user,
            db,
            dbuser,
            is_revoked,
            is_inactive,
            bot_settings,
            user_agent=user_agent,
            x_hwid=x_hwid,
            x_device_os=x_device_os,
            x_ver_os=x_ver_os,
            x_device_model=x_device_model,
            client_ip=client_ip,
        )
    except (crud.SubscriptionChanged, crud.SubscriptionDisabled) as error:
        is_revoked = isinstance(error, crud.SubscriptionChanged)
        is_disabled = not is_revoked
        is_inactive = is_expired or is_disabled
        user = get_empty_subscription_user(user)
        device_limited = device_limited_hard = unsupported_blocks = False
    # Хосты заблокированной БС-ноды (матч по связям host→nodes) остаются в подписке на
    # своих местах, но рендерятся как мёртвые заглушки (см. generate_subscription).
    bs = build_bs_context(db, dbuser, is_revoked=is_revoked, is_expired=is_inactive, bot_settings=bot_settings)
    torrent = build_torrent_context(
        db,
        cast(int, dbuser.id),
        is_revoked=is_revoked,
        is_expired=is_inactive,
        bot_settings=bot_settings,
    )
    # NPVPN-2072: периоды ротации берём из кэша хостов — настройка живёт на хосте, и у
    # разных хостов эпохи стартуют в разные сутки, то есть снимков весов нужно несколько.
    subset = build_address_context(
        db,
        dbuser,
        is_revoked=is_revoked,
        is_expired=is_inactive,
        rotation_periods=collect_rotation_periods(xray.hosts.values()),
    )
    announce_text = resolve_announce_text(
        user,
        is_revoked=is_revoked,
        is_expired=is_expired,
        is_disabled=is_disabled,
        device_limited=device_limited,
        unsupported_blocks=unsupported_blocks,
        bs=bs,
        torrent=torrent,
        bot_settings=bot_settings,
        get_user_note=get_user_note,
    )
    user_info = get_subscription_user_info(user)
    subscription_userinfo = "; ".join(f"{key}={val}" for key, val in user_info.items())
    response_headers = build_subscription_response_headers(
        request=request,
        user=user,
        bot_settings=bot_settings,
        panel_settings=panel_settings,
        announce_text=announce_text,
        subscription_userinfo=subscription_userinfo,
        user_agent=user_agent,
        token=token,
        is_revoked=is_revoked,
        build_content_disposition=build_content_disposition,
        get_routing_header=get_routing_header,
    )
    return SubscriptionRenderContext(
        user=user,
        is_revoked=is_revoked,
        is_expired=is_expired,
        device_limited=device_limited,
        device_limited_hard=device_limited_hard,
        unsupported_blocks=unsupported_blocks,
        bot_settings=bot_settings,
        panel_settings=panel_settings,
        bs=bs,
        torrent=torrent,
        subset=subset,
        response_headers=response_headers,
        user_id=cast(int, dbuser.id),
        is_disabled=is_disabled,
    )


def render_subscription(db: Session, ctx: SubscriptionRenderContext, plan: SubscriptionRenderPlan) -> Response:
    """Единая точка генерации ответа подписки по контексту и плану рендера.

    db передаётся генератору как признак «настоящий запрос»: без него v2ray-json
    рендерится файловым шаблоном. С ним генератор читает активные тела документов
    клиентского конфига (app.services.xray_templates, NPVPN-2024) через процессный
    кэш; привязка документа к серверу лежит прямо на хосте (host["client_config_id"]).
    """
    if (ctx.is_revoked or ctx.is_disabled) and plan.config_format not in ("v2ray", "v2ray-json", "incy"):
        return Response(status_code=403, headers=ctx.response_headers)
    if ctx.bot_settings.get("subscription_delivery_mode") == "per_tunnel":
        plan = SubscriptionRenderPlan("v2ray-json", False, False, "application/json")
    monthly_limit = int(ctx.panel_settings.get("bs_monthly_limit") or 0)
    # Загрузчик не создаём без лимита: тогда рендер не пойдёт в таблицы БС-расхода.
    bs_usage_suffix = (lambda: load_bs_usage_suffix(db, ctx.user_id, monthly_limit)) if monthly_limit else None
    conf = generate_subscription(
        user=ctx.user,
        config_format=plan.config_format,
        as_base64=plan.as_base64,
        reverse=plan.reverse,
        revoked=ctx.is_revoked,
        disabled=ctx.is_disabled,
        expired=ctx.is_expired,
        device_limited=ctx.device_limited,
        device_limited_hard=ctx.device_limited_hard,
        unsupported_client=ctx.unsupported_blocks,
        settings=ctx.bot_settings,
        bs=ctx.bs,
        torrent=ctx.torrent,
        db=db,
        subset=ctx.subset,
        bs_usage_suffix=bs_usage_suffix,
    )
    return Response(content=conf, media_type=plan.media_type, headers=ctx.response_headers)


@router.get("/", include_in_schema=False)
@router.get("", include_in_schema=False)
def subscription_without_token(request: Request, db: Session = Depends(get_db)):
    """Ссылка подписки с отрезанным токеном (/sub/): та же 404, что на неверный токен.

    Без этого FastAPI отдаёт браузеру голый JSON {"detail": "Not Found"} — тупик
    без кнопки и без подписи платформы (NPVPN-2374).
    """
    return render_not_found(request, db, "")


@router.get("/{token}/")
@router.get("/{token}", include_in_schema=False)
def user_subscription(
    request: Request,
    token: str,
    background_tasks: BackgroundTasks,
    # The background update opens its own session after the response. Release
    # the rendering session first, including its connection and transaction.
    db: Session = Depends(get_db_for_sync_handler, scope="function"),
    user_agent: str = Header(default=""),
    x_hwid: str | None = Header(default=None),
    x_device_os: str | None = Header(default=None),
    x_ver_os: str | None = Header(default=None),
    x_device_model: str | None = Header(default=None),
):
    """Provides a subscription link based on the user agent (Clash, V2Ray, etc.)."""
    # Checkout runs in the handler worker, rather than a separate dependency turn.
    checkout_db_connection(db)
    # 1) Валидация токена и подготовка user/settings.
    dbuser, is_revoked = _resolve_render_user(token, db)
    if not dbuser:
        return render_not_found(request, db, token)
    is_expired = bool(dbuser.expire and dbuser.expire > 0 and dbuser.expire < int(datetime.now(UTC).timestamp()))

    accept_header = request.headers.get("Accept", "")
    if "text/html" in accept_header:
        # HTML-ветка (страница подписки) обрабатывается отдельно от генерации конфигов.
        is_disabled = not is_revoked and bool(dbuser.status == UserStatus.disabled)
        html_context = build_subscription_page_context(db, dbuser, token, revoked=is_revoked, disabled=is_disabled)
        if is_revoked:
            return HTMLResponse(render_template("revoked.html", html_context))
        if is_disabled:
            return HTMLResponse(render_template("disabled.html", html_context))
        if is_expired:
            return HTMLResponse(render_template("expired.html", html_context))
        if crud.is_device_limit_reached(db, dbuser):
            return HTMLResponse(render_template("limited.html", html_context))
        return HTMLResponse(render_template(SUBSCRIPTION_PAGE_FILENAME, html_context))

    # 2) Общий контекст рендера (лимиты устройств, БС-контекст, заголовки).
    user: UserResponse = UserResponse.model_validate(dbuser)
    bot_settings = resolve_bot_settings(dbuser)
    panel_settings = get_panel_settings(db)
    ctx = build_render_context(
        request,
        db,
        dbuser,
        user,
        bot_settings,
        panel_settings,
        token=token,
        is_revoked=is_revoked,
        is_expired=is_expired,
        user_agent=user_agent,
        x_hwid=x_hwid,
        x_device_os=x_device_os,
        x_ver_os=x_ver_os,
        x_device_model=x_device_model,
    )

    # 3) Фоновый апдейт sub_updated_at / sub_last_user_agent — только на этом эндпоинте.
    if not ctx.is_revoked and not ctx.is_disabled and not is_expired:
        background_tasks.add_task(_update_user_sub_bg, ctx.user_id, user_agent)

    # 4) Выбор плана рендера по User-Agent и возврат ответа.
    plan = resolve_subscription_plan_by_user_agent(
        user_agent,
        use_custom_json_default=USE_CUSTOM_JSON_DEFAULT,
        use_custom_json_for_v2rayn=USE_CUSTOM_JSON_FOR_V2RAYN,
        use_custom_json_for_v2rayng=USE_CUSTOM_JSON_FOR_V2RAYNG,
        use_custom_json_for_streisand=USE_CUSTOM_JSON_FOR_STREISAND,
        use_custom_json_for_happ=USE_CUSTOM_JSON_FOR_HAPP,
    )
    return render_subscription(db, ctx, plan)


@router.get("/{token}/devices/{device_id}/revoke", include_in_schema=False)
@router.post("/{token}/devices/{device_id}/revoke", include_in_schema=False)
def revoke_subscription_device(
    request: Request,
    token: str,
    device_id: int,
    db: Session = Depends(get_db),
):
    dbuser, is_revoked, _ = resolve_subscription_context(token, db)
    if not dbuser:
        return render_not_found(request, db, token)

    is_expired = bool(dbuser.expire and dbuser.expire > 0 and dbuser.expire < int(datetime.now(UTC).timestamp()))
    if is_revoked or dbuser.status == UserStatus.disabled or is_expired:
        raise HTTPException(status_code=403, detail="Subscription is not active")

    dbdevice = crud.get_user_device(db, dbuser, device_id)
    if not dbdevice:
        raise HTTPException(status_code=404, detail="Device not found")

    try:
        crud.unlink_user_device(db, dbdevice, subscription_owner=dbuser)
    except (crud.SubscriptionChanged, crud.SubscriptionDisabled) as error:
        raise HTTPException(status_code=403, detail="Subscription is not active") from error

    return Response(status_code=204)


@router.get("/{token}/info", response_model=SubscriptionUserResponse)
def user_subscription_info(
    dbuser: UserResponse = Depends(get_validated_sub),
    db: Session = Depends(get_db),
):
    """Retrieves detailed information about the user's subscription."""
    data = SubscriptionUserResponse.model_validate(dbuser)
    data.devices_used = crud.count_active_devices(db, cast(User, dbuser))
    if data.status == UserStatus.disabled:
        data = data.model_copy(
            update={"links": [], "proxies": {}, "inbounds": {}, "subscription_url": "", "subscription_token": None}
        )
    return data


@router.get("/{token}/usage")
def user_get_usage(
    dbuser: UserResponse = Depends(get_validated_sub), start: str = "", end: str = "", db: Session = Depends(get_db)
):
    """Fetches the usage statistics for the user within a specified date range."""
    start, end = validate_dates(start, end)

    usages = crud.get_user_usages(db, dbuser, start, end)

    return {"usages": usages, "username": dbuser.username}


@router.get("/{token}/{client_type}")
def user_subscription_with_client_type(
    request: Request,
    token: str,
    # Без regex в Path: неизвестный тип FastAPI отбил бы 422 с голым JSON
    # ещё до нас, а браузеру нужна страница 404 (NPVPN-2374). Допустимые
    # значения — ключи client_config, проверка ниже.
    client_type: str = Path(..., description=f"One of: {', '.join(client_config)}"),
    db: Session = Depends(get_db),
    user_agent: str = Header(default=""),
    x_hwid: str | None = Header(default=None),
    x_device_os: str | None = Header(default=None),
    x_ver_os: str | None = Header(default=None),
    x_device_model: str | None = Header(default=None),
):
    """Provides a subscription link based on the specified client type (e.g., Clash, V2Ray)."""
    # Эндпоинт с явным client_type: схема похожа на /{token}, но план
    # рендера выбирается не по UA, а по параметру пути.
    try:
        plan = resolve_subscription_plan_by_client_type(
            client_type,
            client_config=client_config,
            use_custom_json_default=USE_CUSTOM_JSON_DEFAULT,
        )
    except ValueError:
        # Опечатка в типе клиента — тот же тупик, что и неверный токен
        return render_not_found(request, db, token)

    dbuser, is_revoked = _resolve_render_user(token, db)
    if not dbuser:
        return render_not_found(request, db, token)
    is_expired = bool(dbuser.expire and dbuser.expire > 0 and dbuser.expire < int(datetime.now(UTC).timestamp()))
    user: UserResponse = UserResponse.model_validate(dbuser)
    bot_settings = resolve_bot_settings(dbuser)
    panel_settings = get_panel_settings(db)

    ctx = build_render_context(
        request,
        db,
        dbuser,
        user,
        bot_settings,
        panel_settings,
        token=token,
        is_revoked=is_revoked,
        is_expired=is_expired,
        user_agent=user_agent,
        x_hwid=x_hwid,
        x_device_os=x_device_os,
        x_ver_os=x_ver_os,
        x_device_model=x_device_model,
    )

    return render_subscription(db, ctx, plan)


# Токен потерялся в середине ссылки (/sub//v2ray): пустой сегмент не подходит под
# {token}, и без этого маршрута браузеру ушёл бы голый JSON 404 (NPVPN-2392)
@router.get("//{rest:path}", include_in_schema=False)
def subscription_empty_token(request: Request, rest: str, db: Session = Depends(get_db)):
    return render_not_found(request, db, "")


# Адреса после /sub/<токен>/, у которых есть что отдать: на них ведёт снятие слеша
_SUFFIXES_WITH_ROUTE = frozenset(client_config) | {"info", "usage"}


# Последним: только то, что не подошло ни под один адрес выше
# (/sub/<токен>/лишний/хвост). Иначе браузеру — голый JSON 404 (NPVPN-2374).
@router.get("/{token}/{rest:path}", include_in_schema=False)
def subscription_unknown_path(request: Request, token: str, rest: str, db: Session = Depends(get_db)):
    # Слеш на конце (/sub/<токен>/v2ray/) раньше снимал redirect_slashes Starlette,
    # но он срабатывает, только если не подошёл ни один маршрут, а этот подходит
    # под всё. Снимаем сами, иначе рабочие ссылки со слешем получат 404.
    # Только на известный адрес: редирект на другой 404 клиенту без поддержки
    # редиректов дал бы 307 вместо 404 (NPVPN-2392).
    # Адрес относительный: панель за nginx, схема соединения тут http
    if rest.endswith("/") and rest.rstrip("/") in _SUFFIXES_WITH_ROUTE:
        url = request.url.path.rstrip("/")
        if request.url.query:
            url = f"{url}?{request.url.query}"
        return RedirectResponse(url, status_code=307)
    return render_not_found(request, db, token)
