"""Клиентский ключ VLESS Encryption, заданный в самом инбаунде (NPVPN-2657)."""

from __future__ import annotations

import logging

logger = logging.getLogger("app.xray")

NONE = "none"


def inbound_client_encryption(inbound: dict) -> str:
    """Строка `encryption` для клиентов VLESS-инбаунда; `none`, если шифрование не включено.

    Сервер с VLESS Encryption держит `settings.decryption`, клиенту нужна парная строка
    `encryption`. Обе выдаёт `xray vlessenc`; клиентскую из серверной панель не выводит,
    поэтому оператор кладёт её в тот же инбаунд — `settings.encryption`. Xray-сервер это
    поле не читает: неизвестные поля инбаунда он пропускает.

    Пары нет — остаётся `none`, как до NPVPN-2657: уже заведённые инбаунды панель не роняет.
    Такого клиента сервер не пустит, поэтому это ERROR. Ключ без `decryption` безвреден:
    сервер без шифрования клиента с `none` пускает — WARNING.
    """
    settings = inbound.get("settings") or {}
    decryption = settings.get("decryption") or NONE
    encryption = settings.get("encryption") or NONE
    tag = inbound.get("tag")

    if not isinstance(encryption, str):
        logger.error("Inbound %s: settings.encryption must be a string, clients get encryption=none", tag)
        return NONE
    if decryption == NONE:
        if encryption != NONE:
            logger.warning("Inbound %s: settings.encryption is set but decryption is none, ignored", tag)
        return NONE
    if encryption == NONE:
        logger.error(
            "Inbound %s: decryption is set but settings.encryption is missing,"
            " clients get encryption=none and the server rejects them",
            tag,
        )
    return encryption
