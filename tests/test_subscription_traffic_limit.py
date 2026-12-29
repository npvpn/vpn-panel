import pathlib

import jinja2

_ROOT = pathlib.Path(__file__).parent.parent
_DIR = _ROOT / "app" / "templates" / "subscription"
_CABINET = "https://cab.example.com"


def _render(
    template: str, *, web_url: str = _CABINET, pay_url: str = "", subscription_url: str = "", exhausted: bool = False
) -> str:
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(_DIR)), undefined=jinja2.ChainableUndefined)
    ctx = {
        "pay_url": pay_url,
        "token": "TOKEN",
        "devices_json": "[]",
        "client_apps": {},
        "user": {
            "subscription_url": subscription_url,
            "status": "limited" if exhausted else "active",
            "data_limit": 1073741824,
            "used_traffic": 1073741824,
        },
        "devices": [],
        "sub_path": "sub",
        "web_url": web_url,
        "bot_url": "",
        "show_ads": True,
        "sub_statics": "/statics/subscription/",
        "support": {"mode": "none"},
    }
    return env.get_template(template).render(ctx)


def test_traffic_quota_is_not_a_device_limit():
    html = _render("index.html", exhausted=True, pay_url="https://pay.example.com")
    assert "Трафик исчерпан" in html
    assert "1.0 из 1.0 ГиБ" in html
    assert 'href="https://pay.example.com/TOKEN"' in html
    assert "Трафик исчерпан" not in _render("index.html")
    assert "Трафик исчерпан" not in _render("revoked.html", exhausted=True)
    both = _render("limited.html", exhausted=True, pay_url="https://pay.example.com")
    assert "Трафик исчерпан" in both
    assert "x-show" not in both.split("Трафик исчерпан")[0].rsplit("<section", 1)[-1]
    assert 'href="https://cab.example.com"' in both
