import hashlib
import logging
import mimetypes
from pathlib import Path

from decouple import config
from dotenv import load_dotenv

load_dotenv()


SQLALCHEMY_DATABASE_URL = config("SQLALCHEMY_DATABASE_URL", default="sqlite:///db.sqlite3")
SQLALCHEMY_POOL_SIZE = config("SQLALCHEMY_POOL_SIZE", cast=int, default=10)
SQLIALCHEMY_MAX_OVERFLOW = config("SQLIALCHEMY_MAX_OVERFLOW", cast=int, default=30)
SQLALCHEMY_POOL_TIMEOUT = config("SQLALCHEMY_POOL_TIMEOUT", cast=int, default=30)

UVICORN_HOST = config("UVICORN_HOST", default="0.0.0.0")
UVICORN_PORT = config("UVICORN_PORT", cast=int, default=8000)
UVICORN_UDS = config("UVICORN_UDS", default=None)
UVICORN_SSL_CERTFILE = config("UVICORN_SSL_CERTFILE", default=None)
UVICORN_SSL_KEYFILE = config("UVICORN_SSL_KEYFILE", default=None)
UVICORN_SSL_CA_TYPE = config("UVICORN_SSL_CA_TYPE", default="public").lower()
DASHBOARD_PATH = config("DASHBOARD_PATH", default="/dashboard/")

DEBUG = config("DEBUG", default=False, cast=bool)
DOCS = config("DOCS", default=False, cast=bool)

# NPVPN-1838: ручки диагностики памяти (обход кучи, tracemalloc) платные по CPU,
# поэтому выключены по умолчанию. Метрики уровня процесса флагом не управляются.
MEMORY_PROFILING_ENABLED = config("MEMORY_PROFILING_ENABLED", default=False, cast=bool)

ALLOWED_ORIGINS = config("ALLOWED_ORIGINS", default="*").split(",")

VITE_BASE_API = (
    f"http://127.0.0.1:{UVICORN_PORT}/api/"
    if DEBUG and config("VITE_BASE_API", default="/api/") == "/api/"
    else config("VITE_BASE_API", default="/api/")
)

XRAY_JSON = config("XRAY_JSON", default="./xray_config.json")
XRAY_FALLBACKS_INBOUND_TAG = config("XRAY_FALLBACKS_INBOUND_TAG", cast=str, default="") or config(
    "XRAY_FALLBACK_INBOUND_TAG", cast=str, default=""
)
XRAY_EXECUTABLE_PATH = config("XRAY_EXECUTABLE_PATH", default="/usr/local/bin/xray")
XRAY_ASSETS_PATH = config("XRAY_ASSETS_PATH", default="/usr/local/share/xray")
XRAY_EXCLUDE_INBOUND_TAGS = config("XRAY_EXCLUDE_INBOUND_TAGS", default="").split()
XRAY_THREAD_POOL_SIZE = config("XRAY_THREAD_POOL_SIZE", cast=int, default=20)
XRAY_GRPC_MAX_RECEIVE_MB = config("XRAY_GRPC_MAX_RECEIVE_MB", cast=int, default=32)
if not 1 <= XRAY_GRPC_MAX_RECEIVE_MB <= 2047:
    raise ValueError("XRAY_GRPC_MAX_RECEIVE_MB must be between 1 and 2047 MiB")
SYNC_INBOUNDS_MAX_CONCURRENCY = config("SYNC_INBOUNDS_MAX_CONCURRENCY", cast=int, default=8)
SYNC_INBOUNDS_DB_CHUNK_SIZE = config("SYNC_INBOUNDS_DB_CHUNK_SIZE", cast=int, default=200)
XRAY_SUBSCRIPTION_URL_PREFIX = config("XRAY_SUBSCRIPTION_URL_PREFIX", default="").strip("/")
XRAY_SUBSCRIPTION_PATH = config("XRAY_SUBSCRIPTION_PATH", default="sub").strip("/")

# NPVPN-2072: доля месячного лимита хостера, после которой нода считается исчерпанной и
# ВЫБЫВАЕТ из выдачи, а не просто получает маленький вес. Не 100% намеренно: счётчик
# хостера расходится с нашим (node_exporter считает NIC, хостер — по-своему), и добирать
# лимит до нуля означает платить за перерасход. Меняется переменной окружения без релиза.
HOSTING_USAGE_CUTOFF_PERCENT = config("HOSTING_USAGE_CUTOFF_PERCENT", cast=int, default=90)

TELEGRAM_API_TOKEN = config("TELEGRAM_API_TOKEN", default="")
TELEGRAM_ADMIN_ID = config(
    "TELEGRAM_ADMIN_ID",
    default="",
    cast=lambda v: [int(i) for i in filter(str.isdigit, (s.strip() for s in v.split(",")))],
)
TELEGRAM_PROXY_URL = config("TELEGRAM_PROXY_URL", default="")
TELEGRAM_LOGGER_CHANNEL_ID = config("TELEGRAM_LOGGER_CHANNEL_ID", cast=int, default=0)
TELEGRAM_DEFAULT_VLESS_FLOW = config("TELEGRAM_DEFAULT_VLESS_FLOW", default="")

JWT_ACCESS_TOKEN_EXPIRE_MINUTES = config("JWT_ACCESS_TOKEN_EXPIRE_MINUTES", cast=int, default=1440)
SUBSCRIPTION_LEGACY_SECRET_KEYS = config(
    "SUBSCRIPTION_LEGACY_SECRET_KEYS",
    default="",
    cast=lambda v: [key.strip() for key in v.split(",") if key.strip()],
)

CUSTOM_TEMPLATES_DIRECTORY = config("CUSTOM_TEMPLATES_DIRECTORY", default=None)
SUBSCRIPTION_PAGE_TEMPLATE = config("SUBSCRIPTION_PAGE_TEMPLATE", default="subscription/index.html")
HOME_PAGE_TEMPLATE = config("HOME_PAGE_TEMPLATE", default="home/index.html")

_BUILTIN_TEMPLATES_DIR = Path(__file__).resolve().parent / "app" / "templates"
_SUBSCRIPTION_PAGE = Path(SUBSCRIPTION_PAGE_TEMPLATE)
# Имя файла индекса (`index.html`); каталог кладётся в Jinja searchpath.
SUBSCRIPTION_PAGE_FILENAME = _SUBSCRIPTION_PAGE.name
# Старый env SUBSCRIPTION_PAGE_TEMPLATE=sub/index.html — файлы теперь в subscription/.
_LEGACY_SUBSCRIPTION_DIR_ALIASES = {"sub": "subscription"}


def resolved_custom_templates_directory() -> str | None:
    """CUSTOM_TEMPLATES_DIRECTORY, только если каталог реально есть на диске."""
    if not CUSTOM_TEMPLATES_DIRECTORY:
        return None
    path = Path(CUSTOM_TEMPLATES_DIRECTORY)
    return str(path) if path.is_dir() else None


def resolved_subscription_templates_dir() -> Path | None:
    """Каталог html/css страниц подписки: CUSTOM/{dir}, иначе builtin app/templates/{dir}."""
    folder = _SUBSCRIPTION_PAGE.parent.as_posix()
    if folder in (".", ""):
        return None
    names = [folder]
    alias = _LEGACY_SUBSCRIPTION_DIR_ALIASES.get(folder)
    if alias:
        names.append(alias)
    custom_root = resolved_custom_templates_directory()
    if custom_root:
        for name in names:
            custom = Path(custom_root) / name
            if custom.is_dir():
                return custom
    for name in names:
        builtin = _BUILTIN_TEMPLATES_DIR / name
        if builtin.is_dir():
            return builtin
    return None


def subscription_statics_version() -> str:
    """Версия статики страницы подписки для адресов `?v=` (NPVPN-2315).

    Отпечаток содержимого CSS/JS/шрифтов/картинок каталога страниц: файлы поменялись (новый
    образ) — новые адреса, браузеры скачают их заново; не менялись — тот же, кэш работает.
    Шаблоны (*.html) не учитываются: они отдаются сервером, а не статикой. Считается один раз
    при запуске (app/templates).
    """
    sub_dir = resolved_subscription_templates_dir()
    if not sub_dir:
        return ""
    digest = hashlib.sha256()
    for path in sorted(p for p in sub_dir.rglob("*") if p.is_file() and p.suffix != ".html"):
        # нечитаемый файл в своей папке шаблонов не должен ронять запуск панели — версия
        # просто его не учитывает
        try:
            content = path.read_bytes()
        except OSError as exc:
            logging.getLogger(__name__).warning("Версия статики: пропущен нечитаемый файл %s: %s", path, exc)
            continue
        digest.update(path.relative_to(sub_dir).as_posix().encode())
        digest.update(content)
    return digest.hexdigest()[:10]


def register_subscription_static_types() -> None:
    """Шрифты страницы подписки (NPVPN-2315) — с типом font/woff2, а не text/plain.

    StaticFiles берёт тип из mimetypes, а в образе панели .woff2 там нет.
    """
    mimetypes.add_type("font/woff2", ".woff2")


def subscription_statics_url() -> str:
    """URL-префикс статики страниц подписки (`/statics/subscription/`)."""
    folder = _SUBSCRIPTION_PAGE.parent.as_posix()
    return f"/statics/{folder}/" if folder not in (".", "") else "/statics/"


CLASH_SUBSCRIPTION_TEMPLATE = config("CLASH_SUBSCRIPTION_TEMPLATE", default="clash/default.yml")
CLASH_SETTINGS_TEMPLATE = config("CLASH_SETTINGS_TEMPLATE", default="clash/settings.yml")

SINGBOX_SUBSCRIPTION_TEMPLATE = config("SINGBOX_SUBSCRIPTION_TEMPLATE", default="singbox/default.json")
SINGBOX_SETTINGS_TEMPLATE = config("SINGBOX_SETTINGS_TEMPLATE", default="singbox/settings.json")

MUX_TEMPLATE = config("MUX_TEMPLATE", default="mux/default.json")

V2RAY_SUBSCRIPTION_TEMPLATE = config("V2RAY_SUBSCRIPTION_TEMPLATE", default="v2ray/default.json")
V2RAY_SETTINGS_TEMPLATE = config("V2RAY_SETTINGS_TEMPLATE", default="v2ray/settings.json")

USER_AGENT_TEMPLATE = config("USER_AGENT_TEMPLATE", default="user_agent/default.json")
GRPC_USER_AGENT_TEMPLATE = config("GRPC_USER_AGENT_TEMPLATE", default="user_agent/grpc.json")

EXTERNAL_CONFIG = config("EXTERNAL_CONFIG", default="", cast=str)
LOGIN_NOTIFY_WHITE_LIST = [
    ip.strip() for ip in config("LOGIN_NOTIFY_WHITE_LIST", default="", cast=str).split(",") if ip.strip()
]

USE_CUSTOM_JSON_DEFAULT = config("USE_CUSTOM_JSON_DEFAULT", default=False, cast=bool)
USE_CUSTOM_JSON_FOR_V2RAYN = config("USE_CUSTOM_JSON_FOR_V2RAYN", default=False, cast=bool)
USE_CUSTOM_JSON_FOR_V2RAYNG = config("USE_CUSTOM_JSON_FOR_V2RAYNG", default=False, cast=bool)
USE_CUSTOM_JSON_FOR_STREISAND = config("USE_CUSTOM_JSON_FOR_STREISAND", default=False, cast=bool)
USE_CUSTOM_JSON_FOR_HAPP = config("USE_CUSTOM_JSON_FOR_HAPP", default=False, cast=bool)

NOTIFY_STATUS_CHANGE = config("NOTIFY_STATUS_CHANGE", default=True, cast=bool)
NOTIFY_USER_CREATED = config("NOTIFY_USER_CREATED", default=True, cast=bool)
NOTIFY_USER_UPDATED = config("NOTIFY_USER_UPDATED", default=True, cast=bool)
NOTIFY_USER_DELETED = config("NOTIFY_USER_DELETED", default=True, cast=bool)
NOTIFY_USER_DATA_USED_RESET = config("NOTIFY_USER_DATA_USED_RESET", default=True, cast=bool)
NOTIFY_USER_SUB_REVOKED = config("NOTIFY_USER_SUB_REVOKED", default=True, cast=bool)
NOTIFY_IF_DATA_USAGE_PERCENT_REACHED = config("NOTIFY_IF_DATA_USAGE_PERCENT_REACHED", default=True, cast=bool)
NOTIFY_IF_DAYS_LEFT_REACHED = config("NOTIFY_IF_DAYS_LEFT_REACHED", default=True, cast=bool)
NOTIFY_LOGIN = config("NOTIFY_LOGIN", default=True, cast=bool)

ACTIVE_STATUS_TEXT = config("ACTIVE_STATUS_TEXT", default="Active")
EXPIRED_STATUS_TEXT = config("EXPIRED_STATUS_TEXT", default="Expired")
LIMITED_STATUS_TEXT = config("LIMITED_STATUS_TEXT", default="Limited")
DISABLED_STATUS_TEXT = config("DISABLED_STATUS_TEXT", default="Disabled")
ONHOLD_STATUS_TEXT = config("ONHOLD_STATUS_TEXT", default="On-Hold")

USERS_AUTODELETE_DAYS = config("USERS_AUTODELETE_DAYS", default=-1, cast=int)
USER_AUTODELETE_INCLUDE_LIMITED_ACCOUNTS = config("USER_AUTODELETE_INCLUDE_LIMITED_ACCOUNTS", default=False, cast=bool)


# USERNAME: PASSWORD
SUDOERS = (
    {config("SUDO_USERNAME"): config("SUDO_PASSWORD")}
    if config("SUDO_USERNAME", default="") and config("SUDO_PASSWORD", default="")
    else {}
)


WEBHOOK_ADDRESS = config(
    "WEBHOOK_ADDRESS", default="", cast=lambda v: [address.strip() for address in v.split(",")] if v else []
)
WEBHOOK_SECRET = config("WEBHOOK_SECRET", default=None)

# recurrent notifications

# timeout between each retry of sending a notification in seconds
RECURRENT_NOTIFICATIONS_TIMEOUT = config("RECURRENT_NOTIFICATIONS_TIMEOUT", default=180, cast=int)
# how many times to try after ok response not recevied after sending a notifications
NUMBER_OF_RECURRENT_NOTIFICATIONS = config("NUMBER_OF_RECURRENT_NOTIFICATIONS", default=3, cast=int)

# sends a notification when the user uses this much of thier data
NOTIFY_REACHED_USAGE_PERCENT = config(
    "NOTIFY_REACHED_USAGE_PERCENT", default="80", cast=lambda v: [int(p.strip()) for p in v.split(",")] if v else []
)

# sends a notification when there is n days left of their service
NOTIFY_DAYS_LEFT = config(
    "NOTIFY_DAYS_LEFT", default="3", cast=lambda v: [int(d.strip()) for d in v.split(",")] if v else []
)

DISABLE_RECORDING_NODE_USAGE = config("DISABLE_RECORDING_NODE_USAGE", cast=bool, default=False)
DISABLE_RECORDING_NODE_USER_USAGE = config("DISABLE_RECORDING_NODE_USER_USAGE", cast=bool, default=False)
NODE_USER_USAGE_RETENTION_DAYS = config("NODE_USER_USAGE_RETENTION_DAYS", cast=int, default=0)

# headers: profile-update-interval, support-url, profile-title
SUB_UPDATE_INTERVAL = config("SUB_UPDATE_INTERVAL", default="12")
SUB_SUPPORT_URL = config("SUB_SUPPORT_URL", default="https://t.me/")
SUB_PROFILE_TITLE = config("SUB_PROFILE_TITLE", default="Subscription")
SUB_ROUTING_HAPP = config("SUB_ROUTING_HAPP", default="")
SUB_ROUTING_V2RAYTUN = config("SUB_ROUTING_V2RAYTUN", default="")
_DEFAULT_SUB_CLIENT_NOTE = (
    "• ID ПОЛЬЗОВАТЕЛЯ: <tg_id> •\n"
    "• ↖️ ССЫЛКА ДЛЯ УПРАВЛЕНИЯ ПОДПИСКОЙ • ССЫЛКА ПОДДЕРЖКИ ↗️  •\n"
    "• Не работает VPN? Нажмите на кнопку 🔁👆 •"
)
SUB_CLIENT_NOTE = config("SUB_CLIENT_NOTE", default=_DEFAULT_SUB_CLIENT_NOTE)
SUB_PROFILE_URL = config("SUB_PROFILE_URL", default="")
BOT_URL = config("BOT_URL", default="")

SUB_REVOKED_ANNOUNCE_TEXT = config("SUB_REVOKED_ANNOUNCE_TEXT", default=_DEFAULT_SUB_CLIENT_NOTE)
SUB_EXPIRED_ANNOUNCE_TEXT = config("SUB_EXPIRED_ANNOUNCE_TEXT", default=_DEFAULT_SUB_CLIENT_NOTE)
SUB_DEVICE_LIMIT_ANNOUNCE_TEXT = config("SUB_DEVICE_LIMIT_ANNOUNCE_TEXT", default=_DEFAULT_SUB_CLIENT_NOTE)
SUB_UNSUPPORTED_CLIENT_ANNOUNCE_TEXT = config("SUB_UNSUPPORTED_CLIENT_ANNOUNCE_TEXT", default=_DEFAULT_SUB_CLIENT_NOTE)
SUB_BS_LIMIT_ANNOUNCE_TEXT = config("SUB_BS_LIMIT_ANNOUNCE_TEXT", default=_DEFAULT_SUB_CLIENT_NOTE)
SUB_TORRENT_BLOCK_ANNOUNCE_TEXT = config(
    "SUB_TORRENT_BLOCK_ANNOUNCE_TEXT",
    default=(
        "Ограничение за торрент действует до <torrent_until>. Осталось на момент обновления подписки — <torrent_remaining>. Остальные локации работают."
    ),
)
# Общий секрет вебхука tblocker. Пустое значение закрывает POST /api/torrent-block.
TORRENT_WEBHOOK_TOKEN = config("TORRENT_WEBHOOK_TOKEN", default="")


def _parse_server_text_list(v):
    if v is None or v == "":
        return []
    return [s.strip() for s in str(v).split(",")]


SUB_REVOKED_SERVER_TEXT = config(
    "SUB_REVOKED_SERVER_TEXT",
    default="Эта ссылка не активна, Обновите ссылку в боте",
    cast=lambda v: _parse_server_text_list(v),
)
SUB_EXPIRED_SERVER_TEXT = config(
    "SUB_EXPIRED_SERVER_TEXT",
    default="Подписка истекла, Продлите подписку в боте",
    cast=lambda v: _parse_server_text_list(v),
)
SUB_DEVICE_LIMIT_SERVER_TEXT = config(
    "SUB_DEVICE_LIMIT_SERVER_TEXT",
    default="Достигнут лимит устройств, Удалите старое устройство",
    cast=lambda v: _parse_server_text_list(v),
)
SUB_UNSUPPORTED_CLIENT_SERVER_TEXT = config(
    "SUB_UNSUPPORTED_CLIENT_SERVER_TEXT",
    default="Это приложение не поддерживается, Установите другое",
    cast=lambda v: _parse_server_text_list(v),
)
SUB_TORRENT_BLOCK_SERVER_TEXT = config(
    "SUB_TORRENT_BLOCK_SERVER_TEXT",
    default="Заблокировано из-за торрента. Подождите окончания блокировки",
    cast=lambda v: _parse_server_text_list(v),
)


# discord webhook log
DISCORD_WEBHOOK_URL = config("DISCORD_WEBHOOK_URL", default="")


# Interval jobs, all values are in seconds
JOB_CORE_HEALTH_CHECK_INTERVAL = config("JOB_CORE_HEALTH_CHECK_INTERVAL", cast=int, default=10)
JOB_RECORD_NODE_USAGES_INTERVAL = config("JOB_RECORD_NODE_USAGES_INTERVAL", cast=int, default=30)
JOB_RECORD_USER_USAGES_INTERVAL = config("JOB_RECORD_USER_USAGES_INTERVAL", cast=int, default=10)
JOB_REVIEW_USERS_INTERVAL = config("JOB_REVIEW_USERS_INTERVAL", cast=int, default=10)
JOB_REVIEW_BS_NODES_INTERVAL = config("JOB_REVIEW_BS_NODES_INTERVAL", cast=int, default=60)
JOB_SEND_NOTIFICATIONS_INTERVAL = config("JOB_SEND_NOTIFICATIONS_INTERVAL", cast=int, default=30)
JOB_CLEANUP_NODE_USER_USAGE_INTERVAL = config("JOB_CLEANUP_NODE_USER_USAGE_INTERVAL", cast=int, default=3600)
NODE_USER_USAGE_CLEANUP_BATCH_SIZE = config("NODE_USER_USAGE_CLEANUP_BATCH_SIZE", cast=int, default=50000)
# Раз в час, а не раз в сутки: суточная джоба, пропущенная из-за рестарта/деплоя,
# теряла бы день истории безвозвратно — запись снимка идемпотентна в пределах
# суток, поэтому лишние проходы ничего не стоят (NPVPN-2072).
JOB_SNAPSHOT_HOST_COMPOSITION_INTERVAL = config("JOB_SNAPSHOT_HOST_COMPOSITION_INTERVAL", cast=int, default=3600)

# review job: пороги для диагностического лога [review][on_hold][slow] (секунды)
SLOW_USER_TOTAL_THRESHOLD = config("SLOW_USER_TOTAL_THRESHOLD", cast=float, default=1.0)
SLOW_STEP_THRESHOLD = config("SLOW_STEP_THRESHOLD", cast=float, default=0.5)

# Node connection reliability guards
XRAY_NODE_CONNECT_STALE_TIMEOUT = config("XRAY_NODE_CONNECT_STALE_TIMEOUT", cast=int, default=120)
XRAY_NODE_CERT_FETCH_TIMEOUT = config("XRAY_NODE_CERT_FETCH_TIMEOUT", cast=int, default=20)
XRAY_NODE_CONNECT_RETRIES = config("XRAY_NODE_CONNECT_RETRIES", cast=int, default=3)
XRAY_NODE_CONNECT_RETRY_DELAY = config("XRAY_NODE_CONNECT_RETRY_DELAY", cast=int, default=10)
XRAY_NODE_ERROR_RECONNECT_INTERVAL = config("XRAY_NODE_ERROR_RECONNECT_INTERVAL", cast=int, default=60)
XRAY_NODE_MAX_CONCURRENT_CONNECTS = config("XRAY_NODE_MAX_CONCURRENT_CONNECTS", cast=int, default=10)
# Xray запущен, но его API молчит: сколько проверок подряд ждать до рестарта
XRAY_NODE_API_FAILURES_BEFORE_RESTART = config("XRAY_NODE_API_FAILURES_BEFORE_RESTART", cast=int, default=6)
# и сколько секунд после рестарта не считать неудачи: клиенты переподключаются
XRAY_NODE_API_RESTART_COOLDOWN = config("XRAY_NODE_API_RESTART_COOLDOWN", cast=int, default=120)
# Сколько нод реально подключаются одновременно (тяжёлый build+POST). Развязано с
# XRAY_NODE_MAX_CONCURRENT_CONNECTS (тот — cap планирования на тик health-check).
XRAY_NODE_CONNECT_CONCURRENCY = config("XRAY_NODE_CONNECT_CONCURRENCY", cast=int, default=4)
XRAY_NODE_REST_PING_TIMEOUT = config("XRAY_NODE_REST_PING_TIMEOUT", cast=int, default=5)
XRAY_NODE_REST_INFO_TIMEOUT = config("XRAY_NODE_REST_INFO_TIMEOUT", cast=int, default=5)
XRAY_NODE_REST_CONNECT_TIMEOUT = config("XRAY_NODE_REST_CONNECT_TIMEOUT", cast=int, default=10)
XRAY_NODE_REST_DISCONNECT_TIMEOUT = config("XRAY_NODE_REST_DISCONNECT_TIMEOUT", cast=int, default=10)
XRAY_NODE_REST_START_TIMEOUT = config("XRAY_NODE_REST_START_TIMEOUT", cast=int, default=30)
XRAY_NODE_REST_RESTART_TIMEOUT = config("XRAY_NODE_REST_RESTART_TIMEOUT", cast=int, default=30)
XRAY_NODE_REST_STOP_TIMEOUT = config("XRAY_NODE_REST_STOP_TIMEOUT", cast=int, default=10)
XRAY_NODE_GRPC_READY_TIMEOUT = config("XRAY_NODE_GRPC_READY_TIMEOUT", cast=int, default=20)
XRAY_NODE_GRPC_READY_RETRIES = config("XRAY_NODE_GRPC_READY_RETRIES", cast=int, default=3)
XRAY_NODE_GRPC_READY_RETRY_DELAY = config("XRAY_NODE_GRPC_READY_RETRY_DELAY", cast=int, default=2)
