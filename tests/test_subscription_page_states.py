"""Состояния страницы подписки внутри index.html (NPVPN-2315).

expired / limited / revoked.html — обёртки: задают page_state и включают index.html. Маршрут
по-прежнему выбирает их по имени, поэтому своя папка шаблонов со старыми полными страницами
продолжает работать; здесь проверяем встроенные.
"""

from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess

import jinja2
import pytest

_ROOT = pathlib.Path(__file__).parent.parent
_DIR = _ROOT / "app" / "templates" / "subscription"
_CABINET = "https://cab.example.com"
_SERVICE_NAME = 'Тестовый VPN "Плюс"'
_NODE = shutil.which("node")


def _render(
    template: str,
    *,
    web_url: str = _CABINET,
    pay_url: str = "",
    subscription_url: str = "",
    devices: list[dict] | None = None,
    device_limit: int | None = None,
) -> str:
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(_DIR)), undefined=jinja2.ChainableUndefined)
    ctx = {
        "pay_url": pay_url,
        "token": "TOKEN",
        "devices_json": json.dumps(devices or []),
        "client_apps": {},
        "user": {
            "subscription_url": subscription_url,
            "device_limit": device_limit,
            "status": {"value": template.split(".")[0] if template in ("expired.html", "disabled.html") else "active"},
        },
        "devices": devices or [],
        "sub_path": "sub",
        "web_url": web_url,
        "bot_url": "",
        "service_name": _SERVICE_NAME,
        "show_ads": True,
        "sub_statics": "/statics/subscription/",
        "support": {"mode": "none"},
    }
    return env.get_template(template).render(ctx)


def _start_tab(html: str) -> str:
    match = re.search(r"currentPage: '(\w+)'", html)
    assert match, "нет вкладки по умолчанию"
    return match.group(1)


def _poll_script(html: str) -> str | None:
    match = re.search(r'<script defer src="[^"]*status-poll\.js(?:\?v=[^"]*)?"(.*?)></script>', html, re.S)
    return match.group(1) if match else None


@pytest.mark.parametrize("state", ["expired", "limited", "revoked"])
def test_state_page_is_index_with_sidebar_and_bottom_menu(state):
    html = _render(f"{state}.html")
    assert f"pageState: '{state}'" in html
    assert '<aside  side class="sidebar">' in html
    assert '<nav class="floating-nav">' in html


@pytest.mark.parametrize(
    ("template", "tab"),
    [("index.html", "settings"), ("expired.html", "tariff"), ("revoked.html", "tariff"), ("limited.html", "devices")],
)
def test_start_tab_matches_mockup(template, tab):
    assert _start_tab(_render(template)) == tab


def test_regular_page_has_no_state_card():
    # до лимита подсказки «подключить больше устройств» нет — только на странице лимита
    html = _render("index.html")
    assert "pageState: ''" in html
    assert "state-card" not in html


def test_regular_page_reuses_state_card_when_limited_devices_remain():
    html = _render("index.html", devices=[{"status": "active"}, {"status": "limited"}])
    assert html.count('class="state-card"') == 1
    assert "Чтобы вернуть доступ, обновите подписку на устройстве" in html
    assert "Войти в личный кабинет" in html


def _fallback(html: str) -> str:
    match = re.search(r'<div class="state-fallback">(.*?)</main>', html, re.S)
    assert match, "нет заглушки «Настроек»"
    return match.group(1)


@pytest.mark.parametrize(
    ("template", "title", "button"),
    [
        ("revoked.html", "Ключ доступа устарел", "data-cabinet-link>Войти в личный кабинет"),
        ("expired.html", "Подписка истекла", 'href="https://pay.example/TOKEN" class="primary-btn"'),
    ],
)
def test_settings_replaced_by_fallback_in_states(template, title, button):
    # QR и инструкции в состояниях не сработают — вместо них заглушка с действием
    html = _render(template, pay_url="https://pay.example")
    assert 'id="qrcode-main"' not in html
    assert "Отправить ключ" not in html
    fallback = _fallback(html)
    assert f">{title}<" in fallback
    assert button in fallback


def test_regular_page_keeps_settings():
    html = _render("index.html")
    assert 'id="qrcode-main"' in html
    assert "state-fallback" not in html


def test_limited_page_keeps_full_setup_including_qr_and_download_links():
    html = _render(
        "limited.html",
        subscription_url="https://sub.example.test/sub/TOKEN",
        devices=[{"status": "active"}],
        device_limit=1,
    )

    assert "Как настроить VPN" in html
    assert "state-fallback" not in html
    assert 'x-show="selectedOs === \'QR\'" class="qr-wrapper"' in html
    assert 'id="qrcode-main"' in html
    assert "Отправить ключ" in html
    assert 'x-show="selectedOs !== \'QR\'" class="setup-steps"' in html
    assert "Скачайте приложение" in html
    assert ':href="link.url"' in html
    assert ':href="`${selectedApp.scheme}://add/${user.subscription_url}`"' in html


def test_qr_scripts_load_before_alpine():
    """NPVPN-2368: Alpine рисует QR в init() сразу после своего defer-скрипта — qrcode.min.js и
    qr-code.js должны выполниться раньше, иначе «QRCode is not defined» и вместо кода один логотип."""
    html = _render("index.html")
    order = [html.index(name) for name in ("vendor/js/qrcode.min.js", "scripts/qr-code.js", "vendor/js/alpinejs.js")]
    assert order == sorted(order)


def test_qr_block_has_logo_src_and_no_overlay_logo():
    # логотип рисуется внутрь картинки кода, а не отдельным <img> поверх (NPVPN-2368)
    html = _render("index.html")
    assert 'id="qrcode-main" data-logo-src="/statics/subscription/assets/qr-logo.png?v=' in html
    assert "qr-code__logo" not in html


def _copy_button(html: str, section_class: str, end: str) -> re.Match[str]:
    section = html.split(f'class="{section_class}"', 1)[1].split(end, 1)[0]
    button = re.search(
        r'<button[^>]*class="text-btn copy-key-btn"[^>]*@click="([^"]+)"[^>]*>(.*?)</button>', section, re.S
    )
    assert button, f"нет кнопки копирования в {section_class}"
    return button


def test_subscription_copy_and_toast_controls_render():
    html = _render("index.html")
    assert "<span>Скопировать ключ</span>" in _copy_button(html, "qr-wrapper", 'class="setup-steps"').group(2)
    assert "<span>Копировать ключ</span>" in _copy_button(html, "setup-card__actions", "</section>").group(2)
    toast = re.search(r'<div class="toast"[^>]*>', html)
    assert toast
    assert 'role="status"' in toast[0]
    assert ":inert=" in toast[0]
    assert ":aria-hidden=" not in toast[0]
    close = re.search(r'<button[^>]*class="toast__close"[^>]*>', html)
    assert close
    assert 'type="button"' in close[0]
    assert 'aria-label="Закрыть"' in close[0]


def _qr_share_controls(html: str) -> dict[str, str]:
    qr, platform_content = html.split('class="qr-wrapper"', 1)[1].split('class="setup-steps"', 1)
    assert "Подключите другое устройство" in qr
    assert "Один ключ для всех устройств с учётом лимита тарифа" in qr
    assert "Отправить ключ" in qr
    assert "Отправить ключ" not in platform_content
    assert "Отправьте ключ на другое устройство, чтобы подключить VPN без Telegram" in qr
    assert "Вы также можете скопировать ключ и отправить его по почте или через мессенджер" in qr
    assert "Не удалось скопировать ключ</strong>" in qr
    assert "Не удалось отправить ключ</strong>" in qr
    assert "Скопируйте его и отправьте вручную." in qr
    assert "Выделите и скопируйте его вручную." in qr
    assert re.search(r'<input[^>]*aria-label="Ссылка подписки"[^>]*:value="user.subscription_url"[^>]*readonly', qr)
    share = re.search(
        r'<button[^>]*class="text-btn qr-share-btn"[^>]*x-show="([^"]+)"[^>]*:disabled="([^"]+)"[^>]*@click="([^"]+)"',
        qr,
    )
    description = re.search(r'<p class="qr-transfer__description" x-show="([^"]+)" x-text="([^"]+)"', qr)
    feedback = re.search(r'<div class="setup-notice qr-share-feedback" x-show="([^"]+)"', qr)
    close_hint = re.search(r'<button[^>]*class="qr-share-feedback__close"[^>]*@click="([^"]+)"', qr)
    assert share and description and feedback and close_hint
    return {
        "shareVisibility": share[1],
        "shareDisabled": share[2],
        "shareHandler": share[3],
        "descriptionVisibility": description[1],
        "descriptionText": description[2],
        "feedbackVisibility": feedback[1],
        "closeShareHint": close_hint[1],
    }


@pytest.mark.skipif(_NODE is None, reason="нужен Node.js для исполнения скрипта страницы подписки")
@pytest.mark.parametrize(
    ("subscription_url", "expected_url"),
    [
        ("https://sub.example.test/sub/TOKEN", "https://sub.example.test/sub/TOKEN"),
        ("/sub/TOKEN", "https://panel.example.test/sub/TOKEN"),
    ],
)
def test_subscription_copy_share_and_feedback(subscription_url, expected_url):
    html = _render("index.html", subscription_url=subscription_url)
    controller = next(
        script for script in re.findall(r"<script>(.*?)</script>", html, re.S) if "Alpine.data(" in script
    )
    close = re.search(r'<button[^>]*class="toast__close"[^>]*\bx-ref="([^"]+)"[^>]*@click="([^"]+)"', html)
    inert = re.search(r'<div class="toast"[^>]*:inert="([^"]+)"', html)
    assert close and inert
    scenario = {
        "controller": controller,
        "copyHandlers": [
            _copy_button(html, "qr-wrapper", 'class="setup-steps"').group(1),
            _copy_button(html, "setup-card__actions", "</section>").group(1),
        ],
        "closeRef": close[1],
        "closeHandler": close[2],
        "inertBinding": inert[1],
        "expectedUrl": expected_url,
        **_qr_share_controls(html),
        "expectedShareText": (
            f"Подключение к {_SERVICE_NAME}\n\n"
            "Откройте ссылку на нужном устройстве и следуйте инструкции:\n\n"
            f"{expected_url}"
        ),
    }
    result = subprocess.run(
        [_NODE, str(pathlib.Path(__file__).with_name("js") / "subscription_copy_harness.js")],
        input=json.dumps(scenario),
        capture_output=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_apple_install_instructions_differ_for_ios_and_macos():
    """NPVPN-2355/2467: инструкция iOS и меню загрузок Mac на странице подписки."""
    html = _render("index.html")
    ios_start = html.index("""<template x-if="currentPlatform === 'ios'">""")
    mac_start = html.index("""<template x-if="currentPlatform === 'macos'">""")
    other_start = html.index('x-if="primaryApps.length &&', mac_start)
    ios, macos = html[ios_start:mac_start], html[mac_start:other_start]

    assert 'id="ios-region-guide" x-show="iosRegionOpen"' in ios
    warning = "Если приложение уже установлено, не удаляйте его."
    assert ios.index(warning) < ios.index('id="ios-region-guide"')
    assert warning not in macos
    assert ios.index('id="ios-region-guide"') < ios.index("Не получается сменить регион?")
    assert "Нажмите «Контент и покупки»" in ios
    assert ios.index("«Контент и покупки»") < ios.index("«Просмотреть»") < ios.index("«Страна/регион»")
    assert "Выберите «Казахстан», нажмите «Продолжить» и примите условия Apple." in ios
    assert "Пример заполнения для Казахстана" in ios
    assert ios.count('data-value="Нур-Султан"') == 2
    assert 'data-value="101000"' in ios and 'data-value="999 9999999"' in ios
    assert "<span>Pavlodar</span>" in ios
    assert "Имя (First Name)" not in ios
    assert "copyToClipboard($el.dataset.value, 'Скопировано: ' + $el.dataset.value)" in ios
    assert (
        ios.index('href="https://support.apple.com/ru-ru/108647"')
        < ios.index("В этом же разделе войдите в дополнительный аккаунт")
        < ios.index("Откройте App Store и скачайте нужное приложение")
        < ios.index("снова войдите в основной")
    )
    assert "happ-instrukciya-720x1280-web.mp4" in ios
    assert 'class="apple-setup__ios-app"' in ios
    assert 'x-for="link in linksWithUrl(app)"' in ios
    assert 'x-text="iosInstallLabel(link)"' in ios
    assert '@click="selectClient(app)"' in ios
    assert 'x-if="app.id === primaryApp?.id"' in ios
    assert ios.count("Рекомендуем") == 1
    assert "installButtonLabel" not in macos
    assert "siteLinkAsIcon" not in macos

    mac_notice = html[html.index('class="mac-install-notice"') : ios_start]
    assert "Скачайте приложение напрямую" in mac_notice
    assert "happ-desktop/releases/latest/download/Happ.macOS.universal.dmg" in html
    assert "incy-platforms/main/RELEASE.json" in html
    assert 'href="https://support.apple.com/ru-ru/118283"' in mac_notice
    assert 'class="mac-picker"' in macos
    assert "Приложение для Mac" in macos and "Тип приложения" in macos
    assert "macPrimaryOptions" in macos and "macAlternativeOptions" in macos
    assert "option.direct.length" in macos and "option.store.length" in macos
    assert 'x-if="option.officialSite"' in macos


def test_ios_key_hint_follows_app_list():
    html = _render("index.html")
    ios_start = html.index("""<template x-if="currentPlatform === 'ios'">""")
    mac_start = html.index("""<template x-if="currentPlatform === 'macos'">""")
    ios = html[ios_start:mac_start]
    key_card = html.split('<h3 class="setup-card__title">Добавьте ключ</h3>', 1)[1].split("</section>", 1)[0]
    hint = re.search(r'<details class="setup-card__ios-key-hint">(.*?)</details>', ios, re.S)
    assert hint is not None
    assert ios.index('class="apple-setup__ios-apps"') < ios.index("</ul>") < hint.start()
    assert "setup-card__ios-key-hint" not in key_card
    assert "<summary>" in hint[1]
    assert "Happ Plus перестал открываться?" in hint[1]
    assert "Установите другое приложение из списка выше и добавьте в него текущий ключ." in hint[1]
    assert "удалите неиспользуемое подключение в разделе «Устройства»." in hint[1]
    assert "<button" not in hint[1] and "<a " not in hint[1]


@pytest.mark.skipif(_NODE is None, reason="нужен Node.js для исполнения скрипта страницы подписки")
def test_subscription_mac_download_behavior():
    html = _render("index.html")
    controller = next(
        script for script in re.findall(r"<script>(.*?)</script>", html, re.S) if "Alpine.data(" in script
    )
    result = subprocess.run(
        [_NODE, str(pathlib.Path(__file__).with_name("js") / "subscription_mac_downloads_harness.js")],
        input=controller,
        capture_output=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_platform_app_rows_group_links_and_mark_file_downloads():
    html = _render("index.html")
    marker = "['android', 'windows'].includes(currentPlatform)"
    primary_start = html.index(marker)
    download_card = html.rfind("Скачайте приложение", 0, primary_start)
    assert download_card != -1
    section = html[primary_start : html.index("Добавьте ключ", primary_start)]
    assert 'class="install-app-row"' in section
    assert 'x-for="link in appRowLinks(app)"' in section
    assert ':href="link.url"' in section
    assert '@click="selectClient(app)"' in section
    assert "M5 17.5H15" in section


@pytest.mark.skipif(_NODE is None, reason="нужен Node.js для исполнения скрипта страницы подписки")
def test_subscription_file_download_detection():
    html = _render("index.html")
    controller = next(
        script for script in re.findall(r"<script>(.*?)</script>", html, re.S) if "Alpine.data(" in script
    )
    result = subprocess.run(
        [_NODE, str(pathlib.Path(__file__).with_name("js") / "subscription_file_download_harness.js")],
        input=controller,
        capture_output=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_expired_fallback_without_pay_leads_to_cabinet():
    fallback = _fallback(_render("expired.html"))
    assert "Оплатить" not in fallback
    assert 'class="primary-btn" data-cabinet-link>Войти в личный кабинет' in fallback


def test_fallback_without_cabinet_has_no_button():
    assert "<a " not in _fallback(_render("revoked.html", web_url=""))


def test_revoked_card_on_tariff():
    html = _render("revoked.html")
    assert html.count('class="state-card"') == 1
    assert "вставьте новый ключ" in html
    assert ">Ключ доступа устарел<" in html


def test_revoked_page_does_not_reveal_current_subscription_url():
    # NPVPN-2499: после отзыва в HTML и скрипте нет нового ключа — только старый адрес в запросе
    secret = "https://vpn.example/sub/NEW-WORKING-TOKEN"
    html = _render("revoked.html", subscription_url=secret)
    assert "NEW-WORKING-TOKEN" not in html


@pytest.mark.parametrize("template", ["index.html", "expired.html", "limited.html"])
def test_open_pages_still_contain_subscription_url(template):
    secret = "https://vpn.example/sub/NEW-WORKING-TOKEN"
    assert secret in _render(template, subscription_url=secret)


def test_expired_card_on_tariff_with_pay_and_cabinet():
    html = _render("expired.html", pay_url="https://pay.example")
    assert html.count('class="state-card"') == 1
    assert "Подписка истекла&nbsp;— оплатите её" in html
    assert 'href="https://pay.example/TOKEN" class="primary-btn"' in html
    assert ">Подписка истекла<" in html


def test_expired_without_pay_url_makes_cabinet_primary():
    html = _render("expired.html")
    assert "Оплатить" not in html
    assert 'class="primary-btn" data-cabinet-link>Войти в личный кабинет' in html


def test_card_without_cabinet_link_has_no_cabinet_button():
    html = _render("revoked.html", web_url="")
    assert "state-card" in html
    assert "data-cabinet-link>Войти в личный кабинет" not in html


@pytest.mark.parametrize(
    ("template", "with_cabinet", "without_cabinet"),
    [
        (
            "revoked.html",
            ["для этого войдите в&nbsp;личный кабинет", "Войдите в&nbsp;личный кабинет, чтобы получить новый ключ"],
            ["вставьте новый ключ в&nbsp;приложение</p>", "Получите новый ключ, чтобы подключить устройство"],
        ),
        (
            "limited.html",
            ["Чтобы подключить больше устройств&nbsp;— войдите"],
            ["освободите место в&nbsp;лимите"],
        ),
    ],
)
def test_texts_mention_cabinet_only_when_it_exists(template, with_cabinet, without_cabinet):
    # без web_url и bot_url кнопки входа нет — тексты не должны отправлять в кабинет
    html = _render(template)
    assert all(text in html for text in with_cabinet)
    assert not any(text in html for text in without_cabinet)
    html = _render(template, web_url="")
    assert "личн" not in html.split('class="state-card__text"', 1)[1].split("</p>", 1)[0]
    if template == "revoked.html":
        assert "личн" not in _fallback(html).split('class="state-fallback__text"', 1)[1].split("</p>", 1)[0]
    assert all(text in html for text in without_cabinet)


def test_limited_shows_limit_and_hides_add_device():
    html = _render("limited.html")
    assert "activeDeviceCount > deviceLimit ? 'превышен' : 'достигнут'" in html
    assert "Добавить устройства" not in html
    assert "Без доступа к VPN" in html
    assert "Чтобы подключить больше устройств" in html
    assert html.count('class="state-card"') == 1


@pytest.mark.parametrize(
    ("template", "expected", "absent"),
    [
        # обычная: перезагрузка при достижении лимита и при отзыве токена
        ("index.html", ['data-device-limit-mode="reached"', 'data-reload-on-gone="true"'], []),
        # лимит: перезагрузка, когда место освободилось или токен отозвали
        ("limited.html", ['data-device-limit-mode="cleared"', 'data-reload-on-gone="true"'], ["reached"]),
        # истекла: только смена статуса
        ("expired.html", [], ["data-device-limit-mode", "data-reload-on-gone"]),
    ],
)
def test_status_poll_matches_state(template, expected, absent):
    poll = _poll_script(_render(template))
    assert poll is not None
    for attr in expected:
        assert attr in poll
    for attr in absent:
        assert attr not in poll


def test_revoked_does_not_poll_status():
    # /info на отозванном токене отвечает 404 — опрос с reload-on-gone перезагружал бы страницу вечно
    assert _poll_script(_render("revoked.html")) is None


def test_tariff_card_rows_from_mockup():
    html = _render("index.html")
    card = re.search(r'<dl class="tariff-card__rows">(.*?)</dl>', html, re.S)
    assert card
    labels = re.findall(r"<dt[^>]*>(.*?)</dt>", card.group(1))
    assert labels == ["ID", "Статус", "Трафик (белый список)", "Срок действия", "Устройства"]
    assert "Ваш тариф" not in html


@pytest.mark.parametrize(
    ("template", "has_title"),
    [("index.html", False), ("limited.html", False), ("expired.html", True), ("revoked.html", True)],
)
def test_tariff_card_title_only_under_other_page_title(template, has_title):
    # заголовок страницы «Тариф» — без второго «Тариф» в карточке
    assert ('<h3 class="tariff-card__title">Тариф</h3>' in _render(template)) is has_title


@pytest.mark.skipif(_NODE is None, reason="Для выполнения контроллера подписки нужен Node.js")
@pytest.mark.parametrize("template", ["index.html", "limited.html", "expired.html"])
def test_subscription_device_requests(template):
    """Проверяем подтверждение отзыва, опрос лимита и смену статуса после ответа защитной страницы."""
    html = _render(template)
    controller = next(
        script for script in re.findall(r"<script>(.*?)</script>", html, re.S) if "Alpine.data(" in script
    )
    poll = _poll_script(html)
    assert poll
    scenario = {
        "controller": controller,
        "limited": template == "limited.html",
        "expired": template == "expired.html",
        "poll": (_DIR / "scripts/status-poll.js").read_text(encoding="utf-8"),
        "attributes": dict(re.findall(r'data-([\w-]+)="([^"]*)"', poll)),
    }
    result = subprocess.run(
        [_NODE, str(pathlib.Path(__file__).with_name("js") / "subscription_devices_harness.js")],
        input=json.dumps(scenario),
        capture_output=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_device_delete_icon_is_cross():
    html = _render("index.html")
    assert 'd="M7 7L12 12M12 12L17 17M12 12L7 17M12 12L17 7"' in html
    assert "clip0_5280_1914" not in html


def test_device_delete_icon_uses_text_color():
    # на macOS штрих currentColor у кнопки с системным видом не рисуется:
    # крестик должен брать цвет текста страницы, а кнопка — без системного вида
    css = (_DIR / "styles" / "components.css").read_text(encoding="utf-8")
    delete = css.split(".device-card__delete {", 1)[1].split("}", 1)[0]
    assert "color: var(--text-primary)" in delete
    # "appearance: none" входит в "-webkit-appearance: none", поэтому имя свойства
    # проверяем с начала строки
    assert re.search(r"(?m)^\s*appearance:\s*none\s*;", delete)
    assert re.search(r"(?m)^\s*-webkit-appearance:\s*none\s*;", delete)
    assert "currentColor" not in delete
    svg = css.split(".device-card__delete svg {", 1)[1].split("}", 1)[0]
    assert "stroke: var(--text-primary)" in svg
    assert "currentColor" not in svg
    # у линии крестика свой stroke="currentColor" в разметке; правило на path его перекрывает
    path = css.split(".device-card__delete svg path {", 1)[1].split("}", 1)[0]
    assert "stroke: var(--text-primary)" in path
    assert "currentColor" not in path


def _settings_header(html: str) -> str:
    # шапка «Настроек» — от её блока до шапки «Тарифа»
    start = html.index('x-show="currentPage === \'settings\'" class="page-header')
    return html[start : html.index('x-show="currentPage === \'tariff\'" class="page-header', start)]


@pytest.mark.parametrize(
    ("template", "pay_url", "has_cabinet_icon"),
    [
        ("index.html", "", True),
        ("limited.html", "", True),
        # в заглушке кнопка «Войти в личный кабинет» — иконку кабинета в шапке не дублируем
        ("revoked.html", "", False),
        ("expired.html", "", False),
        # в заглушке «Оплатить» — кабинет остаётся в шапке
        ("expired.html", "https://pay.example", True),
    ],
)
def test_settings_header_cabinet_icon_not_duplicated(template, pay_url, has_cabinet_icon):
    header = _settings_header(_render(template, pay_url=pay_url))
    assert ('class="header-account-btn"' in header) is has_cabinet_icon


@pytest.mark.parametrize(
    ("template", "can_delete"),
    [("index.html", True), ("limited.html", True), ("expired.html", False), ("revoked.html", False)],
)
def test_device_delete_only_where_server_allows(template, can_delete):
    # ключ устарел / подписка истекла — сервер отклоняет удаление (403), крестик не показываем
    html = _render(template, devices=[{"status": "limited"}])
    assert ('class="device-card__delete"' in html) is can_delete
    assert ('x-text="deviceAccessHint"' in html) is can_delete


@pytest.mark.parametrize(("limit", "expected"), [(2, "1 из 2"), (None, "1")])
def test_tariff_device_count_is_live(limit, expected):
    """На тарифе до и после загрузки JS занятые места считаются только по active."""
    html = _render("index.html", devices=[{"status": "active"}, {"status": "limited"}], device_limit=limit)
    binding = 'x-text="deviceLimit > 0 ? `${activeDeviceCount} из ${deviceLimit}` : activeDeviceCount"'
    assert f"<dd {binding}>{expected}</dd>" in html


def test_linux_command_only_for_deb():
    # apt install — только для .deb; адрес и имя файла в кавычках (getter linuxInstallCommand)
    html = _render("index.html")
    assert "selectedOs === 'Linux' && linuxDebUrl" in html
    assert 'x-text="linuxInstallCommand"' in html


@pytest.mark.skipif(_NODE is None, reason="нужен Node.js для исполнения скрипта страницы подписки")
def test_revoke_only_hides_device_after_panel_confirmation():
    """Промежуточный сервер может вернуть HTML с HTTP 200 вместо успешного 204."""
    html = _render("limited.html")
    controller = next(
        script for script in re.findall(r"<script>(.*?)</script>", html, re.S) if "Alpine.data(" in script
    )
    script = (
        """
        const assert = require('node:assert/strict');
        const initialDevices = [{id: 42, status: 'active'}, {id: 43, status: 'limited'}];
        let reloads = 0;
        const history = {state: null, replaceState: (state) => {history.state = state;}};
        const window = {history, location: {reload: () => {reloads++}}};
        let state, errors = 0, status = 200;
        const toasts = [];
        let makeState;
        const Alpine = {data: (_, factory) => {makeState = factory; state = factory();}};
        const document = {addEventListener: (_, callback) => callback()};
        const fetch = async () => ({status, ok: true, headers: new Map()});
        const alert = () => {errors++};
    """
        + controller
        + """
        (async () => {
            state.showToast = (message, kind) => toasts.push([message, kind]);
            state.deviceLimit = 1;
            assert.equal(state.deviceAccessHint, 'Освободите место: удалите 1 подключённое устройство');
            await state.revokeDevice(42);
            assert.equal(state.devices.length, 2);
            assert.equal(reloads, 0);
            assert.equal(errors, 1);
            assert.deepEqual(toasts, []);
            status = 204;
            await state.revokeDevice(43);
            assert.deepEqual(state.devices.map(device => device.id), [42]);
            assert.equal(reloads, 0);
            assert.equal(history.state, null);
            assert.deepEqual(toasts, [['Устройство удалено', 'success']]);
            state.devices = initialDevices;
            await state.revokeDevice(42);
            assert.deepEqual(state.devices.map(device => device.id), [43]);
            assert.equal(reloads, 1);
            assert.equal(state.deviceAccessHint, 'Чтобы вернуть доступ, обновите подписку на устройстве');
            assert.deepEqual(history.state.subscriptionDeviceRemoval, {stayOnDevices: true});
            assert.equal(errors, 1);

            const restored = makeState();
            restored.pageState = '';
            restored.currentPage = 'settings';
            restored.$nextTick = restored.$watch = () => {};
            restored.showToast = (message, kind) => toasts.push([message, kind]);
            toasts.length = 0;
            restored.init();
            assert.equal(restored.currentPage, 'devices');
            assert.deepEqual(toasts, [['Устройство удалено', 'success']]);
            assert.equal(history.state.subscriptionDeviceRemoval, undefined);

            state.deviceLimit = 3;
            state.devices = Array.from({length: 5}, () => ({status: 'active'}));
            assert.equal(state.deviceAccessHint, 'Освободите место: удалите 3 подключённых устройства');
            state.devices = Array.from({length: 7}, () => ({status: 'active'}));
            assert.equal(state.deviceAccessHint, 'Освободите место: удалите 5 подключённых устройств');
        })().catch(error => {console.error(error); process.exitCode = 1;});
    """
    )
    result = subprocess.run([_NODE, "-e", script], capture_output=True, text=True, timeout=15, check=False)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("cabinet", [_CABINET, ""])
def test_disabled_page_explains_status_without_setup_or_key(cabinet):
    """Выключение не требует оплаты, нового ключа или настройки устройства."""
    secret = "https://sub.example/private-key"
    html = _render("disabled.html", web_url=cabinet, pay_url="https://pay.example", subscription_url=secret)
    assert _start_tab(html) == "tariff"
    assert '<h2 class="page-title">Подписка выключена</h2>' in html
    fallback = _fallback(html)
    assert '<h3 class="state-fallback__title">Подписка выключена</h3>' in fallback
    assert 'class="disabled-shield-icon"' in fallback
    expected_hint = "Доступ к VPN отключён. Повторно настраивать устройства не нужно."
    assert expected_hint in fallback
    tariff_hint = html.split('<p class="state-card__text">', 1)[1].split("</p>", 1)[0]
    assert tariff_hint.strip() == expected_hint
    assert 'disabled: "Выключена"' in html
    assert "disabled: 'var(--red)'" in html
    assert 'class="state-card"' in html
    assert ("Войти в личный кабинет" in html) == bool(cabinet)
    for forbidden in (secret, 'id="qrcode-main"', "Добавить устройство", "новый ключ", "устарел", "Оплатить"):
        assert forbidden not in html
    poll = _poll_script(html)
    assert poll and 'data-initial-status="disabled"' in poll
    assert 'data-reload-on-gone="true"' in poll


def test_revoked_page_hides_live_status():
    html = _render("revoked.html")
    assert "<dt>Статус</dt>" not in html
    assert 'value: "active"' not in html


def test_disabled_devices_show_reason_instead_of_limit():
    html = _render("disabled.html", devices=[{"status": "active"}], device_limit=1)
    assert "лимит устройств <span" not in html
    counter = '<p class="device-count device-count--neutral">'
    subtitle = html.split(counter, 1)[1].split("</p>", 1)[0]
    assert 'Устройств: <span x-text="activeDeviceCount">' in subtitle
    assert "</span> · Подписка выключена" in subtitle
    assert 'x-show="currentPage === \'devices\' && deviceCount > 0" class="page-header page-header--devices"' in html
    active = _render("index.html", devices=[{"status": "active"}], device_limit=1)
    assert 'Подключено <span x-text="activeDeviceCount">' in active
    assert counter not in active
    empty_devices = html.split('<div class="empty-devices"', 1)[1]
    assert 'class="disabled-shield-icon"' in empty_devices
    assert "<p>Подписка выключена</p>" in empty_devices


def test_disabled_page_without_custom_template_uses_builtin(monkeypatch, tmp_path):
    """Папки с прежней версией шаблонов не содержат disabled.html."""
    import importlib.util
    import sys

    # Тесты рендера конфигов подменяют app.templates. Здесь нужен настоящий
    # пакет со своим загрузчиком и изолированным поиском шаблонов.
    spec = importlib.util.spec_from_file_location("app.templates", _DIR.parent / "__init__.py")
    templates = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "app.templates", templates)
    spec.loader.exec_module(templates)
    (tmp_path / "index.html").write_text("Старые инструкции")
    monkeypatch.setattr(templates, "env", templates.env.overlay(loader=jinja2.FileSystemLoader(str(tmp_path))))
    html = templates.render_template(
        "disabled.html",
        {
            "user": {"status": {"value": "disabled"}, "data_limit_reset_strategy": {"value": "no_reset"}},
            "devices": [],
            "devices_json": "[]",
            "client_apps": {},
            "service_name": "VPN",
        },
    )
    assert "Подписка выключена" in html and "Старые инструкции" not in html
