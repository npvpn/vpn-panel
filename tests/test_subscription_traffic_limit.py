import pathlib

import jinja2

_ROOT = pathlib.Path(__file__).parent.parent
_DIR = _ROOT / "app" / "templates" / "subscription"
_CABINET = "https://cab.example.com"


def _render(
    template: str,
    *,
    web_url: str = _CABINET,
    pay_url: str = "",
    subscription_url: str = "",
    exhausted: bool = False,
    next_reset=None,
) -> str:
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(_DIR)), undefined=jinja2.ChainableUndefined)
    ctx = {
        "next_quota_reset_at": next_reset,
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
    assert 'href="https://pay.example.com/TOKEN"' not in html
    assert "Трафик исчерпан" not in _render("index.html")
    assert "Трафик исчерпан" not in _render("revoked.html", exhausted=True)
    both = _render("limited.html", exhausted=True, pay_url="https://pay.example.com")
    assert "Трафик исчерпан" in both
    assert "x-show" not in both.split("Трафик исчерпан")[0].rsplit("<section", 1)[-1]
    assert 'href="https://cab.example.com"' in both


def test_exhausted_does_not_offer_payment():
    """Исчерпание не предлагает оплату, в том числе при лимите устройств."""
    html = _render("limited.html", exhausted=True, pay_url="https://pay.example.com")
    assert 'href="https://pay.example.com/TOKEN"' not in html
    assert "оплатите подписку" not in html
    assert 'href="https://cab.example.com"' in html


def test_exhausted_displays_known_reset_date():
    """Дата выводится только при известном запланированном сбросе."""
    from datetime import datetime

    html = _render("index.html", exhausted=True, next_reset=datetime(2027, 1, 31))
    assert "31.01.2027" in html
    assert "Плановая дата сброса" not in _render("index.html", exhausted=True)
