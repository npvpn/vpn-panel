"""Какие локации подписки закрыты временной блокировкой торрента.

Чистый модуль, без БД. Сборный профиль закрывается при блокировке ноды
получателя или любого источника. Персональное ограничение источника
оставляет в сборном профиле остальные доступные подключения.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class TorrentContext:
    blocked_node_ids: frozenset[int]
    stub_text: str
    host_ids: frozenset[int] = frozenset()

    @classmethod
    def empty(cls) -> TorrentContext:
        return cls(blocked_node_ids=frozenset(), stub_text="")

    @property
    def has_blocks(self) -> bool:
        return bool(self.blocked_node_ids or self.host_ids)

    def affects(self, host: Mapping) -> bool:
        return host.get("id") in self.host_ids or self.affects_node(host)

    def affects_node(self, host: Mapping) -> bool:
        if not self.blocked_node_ids:
            return False
        host_node_ids: Iterable[int] = host.get("node_ids") or ()
        return any(node_id in self.blocked_node_ids for node_id in host_node_ids)
