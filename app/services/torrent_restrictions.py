"""Administrative changes to location restrictions."""

from datetime import UTC, datetime

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.db.models import TorrentHistory, TorrentRestriction
from app.services.torrent_events import release
from app.services.user_delivery_lock import delivery_lock


class TorrentRestrictionConflict(Exception):
    pass


def release_restriction(db: Session, *, user_id: int, host_id: int, revision: int) -> None:
    with delivery_lock(user_id):
        try:
            row = db.get(TorrentRestriction, (user_id, host_id), with_for_update=True, populate_existing=True)
            if row is None or row.revision != revision:
                raise TorrentRestrictionConflict("Restriction changed")
            now = datetime.now(UTC)
            if row.disconnect_until and row.disconnect_until > now.timestamp():
                raise TorrentRestrictionConflict("TCP disconnect in progress, retry in five seconds")
            effective = min(row.blocked_until, now.replace(tzinfo=None))
            if row.history_id and effective < row.blocked_until:
                db.query(TorrentHistory).filter_by(id=row.history_id).update({"released_at": effective})
            release(row, now.replace(tzinfo=None))
            db.commit()
        except Exception:
            db.rollback()
            raise


def journal_page(db, *, user, location, since, before, offset, limit):
    history = TorrentHistory
    current = TorrentRestriction
    query = db.query(history, current.state, current.revision).outerjoin(current, current.history_id == history.id)
    for term, name, key in ((user, history.username, history.user_id), (location, history.location, history.host_id)):
        text = term.strip()
        if text:
            match = name.icontains(text, autoescape=True)
            if text.isascii() and text.isdigit() and len(text) <= 10:
                match = or_(match, key == int(text))
            query = query.filter(match)
    if since:
        query = query.filter(history.started_at >= since)
    if before:
        query = query.filter(history.started_at < before)
    rows = query.order_by(history.sort_at.desc(), history.id.desc()).offset(offset).limit(limit)
    return [
        dict(
            id=r.id,
            user_id=r.user_id,
            host_id=r.host_id,
            user=r.username,
            location=r.location,
            reason=r.reason,
            started=r.started_at.isoformat() + "Z" if r.started_at else None,
            until=(r.released_at or r.until).isoformat() + "Z",
            scheduled_until=r.until.isoformat() + "Z",
            state=state or "archived",
            revision=revision,
        )
        for r, state, revision in rows
    ]
