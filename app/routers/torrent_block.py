import secrets
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm.query import RowReturningQuery

from app import logger
from app.db import Session, get_db
from app.db.models import ProxyHost, TorrentRestriction, User
from app.models.admin import Admin
from app.models.torrent_block import TorrentBlockAccepted, TorrentBlockWebhook
from app.services.torrent_block import TorrentBlockRejected, apply_torrent_event
from app.services.torrent_events import release
from app.utils.client_ip import get_client_ip
from config import TORRENT_WEBHOOK_TOKEN

router = APIRouter(prefix="/api", tags=["Torrent block"])


def _authorized(header: str | None) -> bool:
    token = TORRENT_WEBHOOK_TOKEN
    if not token:
        return False
    presented = (header or "").strip()
    scheme, _, rest = presented.partition(" ")
    if scheme.lower() == "bearer":
        presented = rest.strip()
    if len(presented) != len(token):
        return False
    return secrets.compare_digest(presented, token)


@router.post("/torrent-block", response_model=TorrentBlockAccepted)
def torrent_block(
    body: TorrentBlockWebhook,
    request: Request,
    db: Session = Depends(get_db),
):
    """Событие tblocker: заблокировать или снять блокировку пользователя на ноде-источнике."""
    if not TORRENT_WEBHOOK_TOKEN:
        raise HTTPException(status_code=503, detail="Torrent webhook is not configured")
    if not _authorized(request.headers.get("Authorization")):
        raise HTTPException(status_code=401, detail="Unauthorized")
    if not body.identity:
        raise HTTPException(status_code=422, detail="username is required")
    from app.services.panel_settings import get_panel_settings

    if body.action == "block" and get_panel_settings(db).get("torrent_enabled"):
        logger.warning("Legacy torrent block ignored while location protection is enabled")
        return TorrentBlockAccepted()
    try:
        apply_torrent_event(
            db,
            source_ip=get_client_ip(request),
            identity=body.identity,
            action=body.action,
            duration_minutes=body.duration,
            now=datetime.now(UTC).replace(tzinfo=None),
        )
    except TorrentBlockRejected as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    logger.info("torrent webhook action=%s identity=%s", body.action, body.identity)
    return TorrentBlockAccepted()


@router.get("/torrent-restrictions")
def restrictions(db: Session = Depends(get_db), admin=Depends(Admin.check_sudo_admin)):
    rows: RowReturningQuery[TorrentRestriction, str, str] = (
        db.query(TorrentRestriction, User.username, ProxyHost.remark)
        .join(User, TorrentRestriction.user_id == User.id)
        .join(ProxyHost, TorrentRestriction.host_id == ProxyHost.id)
    )
    return [
        {
            "user_id": r.user_id,
            "host_id": r.host_id,
            "user": name,
            "location": location,
            "reason": r.reason,
            "until": r.blocked_until.isoformat() + "Z",
            "state": r.state,
            "revision": r.revision,
        }
        for r, name, location in rows.order_by(TorrentRestriction.blocked_until.desc()).limit(100)
    ]


@router.post("/torrent-restrictions/{user_id}/{host_id}/{revision}/release")
def lift_restriction(
    user_id: int, host_id: int, revision: int, db: Session = Depends(get_db), admin=Depends(Admin.check_sudo_admin)
):
    from app.services.user_delivery_lock import delivery_lock

    with delivery_lock(user_id):
        row = db.get(TorrentRestriction, (user_id, host_id), with_for_update=True)
        if not row or row.revision != revision:
            raise HTTPException(409, "Restriction changed")
        now = datetime.now(UTC)
        if row.disconnect_until and row.disconnect_until > now.timestamp():
            raise HTTPException(409, "TCP disconnect in progress, retry in five seconds")
        release(row, now.replace(tzinfo=None))
        db.commit()
    logger.info("Torrent restriction released admin=%s user=%s host=%s", admin.username, user_id, host_id)
    return {"ok": True}


@router.get("/torrent-conflicts")
def torrent_conflicts(db: Session = Depends(get_db), admin=Depends(Admin.check_sudo_admin)):
    from app.services.torrent_scope import conflicts, location_targets

    hosts = db.query(ProxyHost).all()
    names = {h.id: h.remark for h in hosts}
    return [
        {"node": node, "inbound": tag, "locations": [names[i] for i in ids]}
        for node, tag, ids in conflicts(location_targets(hosts))
    ]


@router.get("/torrent-rollout")
def pending_nodes(db: Session = Depends(get_db), admin=Depends(Admin.check_sudo_admin)):
    from app.services.torrent_projection import rollout_status

    return rollout_status(db)
