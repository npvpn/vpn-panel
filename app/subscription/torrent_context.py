"""Какие локации подписки закрыты временной блокировкой торрента.

Чистый модуль, без БД. Сборный профиль закрывается при блокировке ноды
получателя или любого источника. Персональное ограничение источника
оставляет в сборном профиле остальные доступные подключения.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import ceil


def _interval(value: timedelta | None) -> str:
    if value is None:
        return "—"
    hours, minutes = divmod(ceil(value.total_seconds() / 60), 60)
    if hours and minutes:
        return f"{hours} ч {minutes} мин"
    return f"{hours} ч" if hours else f"{minutes} мин"


@dataclass(frozen=True)
class TorrentContext:
    blocked_node_ids: frozenset[int]
    stub_text: str
    host_ids: frozenset[int] = frozenset()
    until: datetime | None = None
    remaining: timedelta | None = None
    duration: timedelta | None = None

    def render_note(self, template: str) -> str:
        deadline = self.until.strftime("%d.%m.%Y %H:%M:%S UTC") if self.until else "—"
        return (
            template.replace("<torrent_duration>", _interval(self.duration))
            .replace("<torrent_remaining>", _interval(self.remaining))
            .replace("<torrent_until>", deadline)
        )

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
