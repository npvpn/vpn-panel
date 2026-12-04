"""Политика индексации для ответов по ссылкам подписки."""

from fastapi import FastAPI
from starlette.datastructures import MutableHeaders
from starlette.types import Message, Receive, Scope, Send

from config import XRAY_SUBSCRIPTION_PATH


class SubscriptionNoindexApp(FastAPI):
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await super().__call__(scope, receive, send)
            return

        path = scope["path"]
        root_path = scope.get("root_path", "")
        if root_path and (path == root_path or path.startswith(root_path + "/")):
            path = path[len(root_path) :]

        prefix = f"/{XRAY_SUBSCRIPTION_PATH}"
        if path != prefix and not path.startswith(prefix + "/"):
            await super().__call__(scope, receive, send)
            return

        async def send_noindex(message: Message) -> None:
            # На выходе приложения видны также редиректы и ответы обработчиков ошибок.
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["x-robots-tag"] = "noindex"
            await send(message)

        await super().__call__(scope, receive, send_noindex)
