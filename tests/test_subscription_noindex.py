from __future__ import annotations

import asyncio

import pytest


@pytest.mark.parametrize(
    ("path", "root_path", "method", "status", "robots"),
    [
        ("/key", "", "GET", 200, [b"noindex"]),
        ("/key/example/info", "", "GET", 200, [b"noindex"]),
        ("/key/example/info/", "", "GET", 307, [b"noindex"]),
        ("/key/unknown", "", "GET", 404, [b"noindex"]),
        ("/key", "", "PUT", 405, [b"noindex"]),
        ("/key/failure", "", "GET", 500, [b"noindex"]),
        ("/mounted/key/example/info", "/mounted", "GET", 200, [b"noindex"]),
        ("/key-other", "", "GET", 200, [b"all"]),
    ],
)
def test_subscription_responses_have_single_noindex_header(monkeypatch, path, root_path, method, status, robots):
    from starlette.responses import Response

    from app.utils import subscription_noindex as noindex

    monkeypatch.setattr(noindex, "XRAY_SUBSCRIPTION_PATH", "key")
    app = noindex.SubscriptionNoindexApp()

    @app.get("/key")
    @app.get("/key/example/info")
    @app.get("/key-other")
    async def page():
        return Response(headers={"X-Robots-Tag": "all", "X-Other": "keep"})

    @app.get("/key/failure")
    async def fail():
        raise RuntimeError("test 500")

    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "root_path": root_path,
        "scheme": "http",
        "headers": [],
        "query_string": b"",
    }
    messages = []

    async def receive():
        return {"type": "http.request"}

    async def send(message):
        messages.append(message)

    if status == 500:
        with pytest.raises(RuntimeError, match="test 500"):
            asyncio.run(app(scope, receive, send))
    else:
        asyncio.run(app(scope, receive, send))

    assert messages[0]["status"] == status
    headers = messages[0]["headers"]
    assert [value for name, value in headers if name == b"x-robots-tag"] == robots
    if status == 200:
        assert (b"x-other", b"keep") in headers
