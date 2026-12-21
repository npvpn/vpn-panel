"""Administrative changes to location restrictions."""

from datetime import UTC, datetime

from sqlalchemy.orm import Session

from app.db.models import TorrentRestriction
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
            release(row, now.replace(tzinfo=None))
            db.commit()
        except Exception:
            db.rollback()
            raise
