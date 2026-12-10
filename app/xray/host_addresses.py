from typing import TYPE_CHECKING

from app.models.node import NodeStatus

if TYPE_CHECKING:
    from app.db.models import Node


def addresses_from_nodes(host) -> bool:
    """Явный входной пул сильнее статического адреса хоста."""
    return getattr(host, "balancer_nodes_source", "host") == "selected" or not bool(host.address)


def visible_nodes(host) -> list:
    """Ноды хоста, которые он реально «представляет» клиенту.

    Инвариант: адреса (resolve_host_addresses) и node_ids (resolve_host_node_ids)
    строятся по ОДНОМУ И ТОМУ ЖЕ множеству нод — иначе БС-признак/БС-блокировка
    хоста могут относиться к ноде, чей адрес в подписку уже не попадает.

    - selected → выбранные входные ноды, кроме disabled, по id; статический
      адрес и прежние downstream-ноды не участвуют;
    - в режиме host статический host.address (в т.ч. домен-маскировка) → хост отдаёт этот адрес
      всегда, за ним стоят ВСЕ привязанные ноды, включая disabled: disabled в панели
      не значит, что сервер физически выключен, и БС-лимит по такой ноде обходить
      нельзя;
    - пустой host.address → адреса собираются от нод, disabled из них исключены
      (удалённые ноды уже выпали из связи через FK CASCADE), поэтому и node_ids
      считаем только по живым.

    Публичная (без ведущего "_"): переиспользуется за пределами этого файла —
    app/services/address_history.py и app/routers/user.py (список нод локации
    для формы закрепления и валидация /pins, NPVPN-2072) должны видеть тот же
    набор нод, что и рендер подписки, а не отдельно собранную копию.
    """
    if getattr(host, "balancer_nodes_source", "host") == "selected":
        return sorted(
            (node for node in host.balancer_nodes if node.status != NodeStatus.disabled), key=lambda node: node.id
        )
    if host.address:
        return list(host.nodes)
    return [node for node in host.nodes if node.status != NodeStatus.disabled]


def entry_nodes_by_address(host) -> dict:
    """Identify independently addressable entry nodes; shared addresses are ambiguous."""
    nodes = visible_nodes(host)
    addresses = set(resolve_host_addresses(host))
    matches: dict[str, list[Node]] = {}
    for node in nodes:
        if node.address in addresses:
            matches.setdefault(node.address, []).append(node)
    return {
        addr: group[0]
        for addr, group in matches.items()
        if len(group) == 1 and group[0].status != NodeStatus.disabled and "*" not in addr
    }


def resolve_host_addresses(host) -> list[str]:
    """Адреса хоста для подписки.

    selected использует только отдельный входной пул. В режиме host приоритет
    у статического address, иначе Node.address связанных нод (см. visible_nodes).
    """
    if not addresses_from_nodes(host):
        return [i.strip() for i in host.address.split(",")]
    return [node.address for node in visible_nodes(host)]


def resolve_host_node_ids(host) -> list[int]:
    """Ноды хоста, по которым определяется его БС-признак и БС-блокировки (NPVPN-1652).

    Согласовано с resolve_host_addresses: см. инвариант в visible_nodes.
    """
    return [node.id for node in visible_nodes(host)]


def host_has_bs_node(host) -> bool:
    """Хост — БС, если среди видимых нод есть хотя бы одна с is_bs.

    То же множество, что у адресов и node_ids: суффикс расхода в имени не должен
    появляться у хоста, чья БС-нода клиенту уже не отдаётся.
    """
    return any(node.is_bs for node in visible_nodes(host))


def host_allowed_for_bot(
    bot_usernames: list[str],
    user_bot_username: str | None,
    *,
    panel_bot_count: int | None = None,
    legacy_user: bool = False,
    legacy_host: bool = False,
) -> bool:
    """Хост доступен этому пользователю.

    panel_bot_count is None или >= 2 — NPVPN-2044: только явная привязка.
    Пустой bot_usernames значит «никому», пользователь без бота хост не видит.
    Прежний фолбэк «пустой список = всем» убран: помеченный им хост уезжал
    каждому новому боту. 0 — соло-панель: хост виден пользователю без бота.
    1 — единственный бот видит все хосты; пользователь без бота не видит.

    Единый предикат для ТРЁХ вызывающих (NPVPN-2072, I4): рендера подписки
    (`app/subscription/share.py`), восстановления истории (`reconstruct`) и
    списка локаций для формы закрепления (`list_pinnable_hosts`) — оба сервиса
    журнала живут в `app/services/address_history.py`. Предикат нарочно лежит в
    этом листовом модуле (без pydantic/crud/БД): именно разъезд копий этого
    условия по share.py и остальным местам дал Critical-находку раньше в этой
    фиче, а share.py — горячий путь подписки и не должен тянуть сервисный слой.
    """
    if not user_bot_username and legacy_user and legacy_host:
        return True
    if panel_bot_count == 0:
        return not user_bot_username
    if panel_bot_count == 1:
        return bool(user_bot_username)
    return bool(user_bot_username) and user_bot_username in bot_usernames
