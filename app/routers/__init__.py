from fastapi import APIRouter

from config import MEMORY_PROFILING_ENABLED

from . import (
    admin,
    billing,
    bot,
    bot_access,
    core,
    haproxy_pilot,
    home,
    managed,
    managed_routes,
    memory,
    node,
    settings,
    subscription,
    system,
    torrent_block,
    user,
    user_activity,
    user_device_merge,
    user_template,
    user_transfer,
    xray_templates,
)

api_router = APIRouter()

routers: list[APIRouter] = [
    admin.router,
    billing.router,  # type: ignore[has-type]
    bot.router,
    bot_access.router,  # type: ignore[has-type]
    core.router,
    managed.router,  # type: ignore[has-type]
    node.router,
    settings.router,  # type: ignore[has-type]
    subscription.router,
    torrent_block.router,  # type: ignore[has-type]
    system.router,
    user_template.router,
    user.router,
    user_transfer.router,
    user_device_merge.router,
    user_activity.router,
    haproxy_pilot.router,
    managed_routes.router,
    home.router,
    xray_templates.router,  # type: ignore[has-type]
]

if MEMORY_PROFILING_ENABLED:
    routers.append(memory.router)  # type: ignore[has-type]

for router in routers:
    api_router.include_router(router)

__all__ = ["api_router"]
