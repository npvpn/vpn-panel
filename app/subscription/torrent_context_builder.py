"""Сборка TorrentContext из БД. Чистый матч хостов — в torrent_context.py."""

from datetime import UTC, datetime
from typing import cast

from app.db import Session
from app.services.torrent_block import active_node_deadlines
from app.subscription.torrent_context import TorrentContext
from app.xray.bs_limit import bs_stub_remark


def build_torrent_context(
    db: Session,
    user_id: int,
    *,
    is_revoked: bool,
    is_expired: bool,
    bot_settings: dict,
    now: datetime | None = None,
) -> TorrentContext:
    """Для отозванной и истёкшей подписки заглушка статуса и так заменяет серверы."""
    if is_revoked or is_expired:
        return TorrentContext.empty()
    from app.db.models import TorrentHistory, TorrentRestriction

    now = now or datetime.now(UTC).replace(tzinfo=None)
    if now.tzinfo is not None:
        now = now.astimezone(UTC).replace(tzinfo=None)
    rows = cast(
        list[tuple[int, datetime, datetime | None]],
        db.query(TorrentRestriction.host_id, TorrentRestriction.blocked_until, TorrentHistory.started_at)
        .outerjoin(TorrentHistory, TorrentHistory.id == TorrentRestriction.history_id)
        .filter(TorrentRestriction.user_id == user_id, TorrentRestriction.blocked_until > now)
        .order_by(TorrentRestriction.host_id)
        .all(),
    )
    host_ids = frozenset(host for host, _, _ in rows)
    legacy = active_node_deadlines(db, user_id, now)
    blocked_node_ids = frozenset(legacy)
    # A single subscription note describes the last location to regain access.
    periods = [(end, start) for _, end, start in rows]
    periods.extend((end, None) for end in legacy.values())
    if not periods:
        return TorrentContext.empty()
    until, started = max(periods, key=lambda period: (period[0], period[1] is not None))
    return TorrentContext(
        blocked_node_ids=blocked_node_ids,
        host_ids=host_ids,
        until=until,
        remaining=until - now,
        duration=until - started if started else None,
        stub_text=bs_stub_remark(bot_settings.get("sub_torrent_block_server_text")),
    )
