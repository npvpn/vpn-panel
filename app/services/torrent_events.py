"""One transaction per event. Its caller owns commit and acknowledgement."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from app.db.models import TorrentEvent, TorrentIdentity, TorrentRestriction, User
from app.services.torrent_block import parse_log_email
from app.services.torrent_projection import generation_for, topology
from app.services.torrent_scope import resolve_scope


def release(row, now):
    row.blocked_until = now
    row.state = "pending"
    row.revision += 1


def identify(db, source, tag, email, targets, routes):
    if email.startswith("cascade-"):
        identity = db.query(TorrentIdentity).filter_by(email=email).one_or_none()
        if not identity or identity.route_key not in routes:
            raise ValueError("unknown service account")
        host, entry, ends = routes[identity.route_key]
        if (source, tag) not in ends or resolve_scope(targets, *entry) != host:
            raise ValueError("wrong exit")
        return identity.user_id, host
    pair = parse_log_email(email)
    if not pair or not db.query(User.id).filter_by(id=pair[0], username=pair[1]).first():
        raise ValueError("unknown user")
    return pair[0], resolve_scope(targets, source, tag)


def ingest(db, source, event, now, minutes, enabled_since=0):
    key = str(UUID(event["event_id"]))
    if db.get(TorrentEvent, (source, key)):
        return "duplicate"
    observed = datetime.fromtimestamp(event["observed_at"], UTC).replace(tzinfo=None)
    reason = event["outbound_tag"]
    record = TorrentEvent(
        node_id=source,
        event_id=key,
        observed_at=observed,
        reason=reason,
        generation=event["generation"],
        result="ignored",
    )
    db.add(record)
    if event["observed_at"] < enabled_since or not minutes or reason not in ("TORRENT", "BOTNET"):
        return record.result
    until = observed + timedelta(minutes=minutes)
    targets, routes = topology(db)
    if (
        until <= now
        or observed > now + timedelta(seconds=30)
        or generation_for(source, targets, routes) != record.generation
    ):
        record.result = "stale"
        return record.result
    try:
        uid, host = identify(db, source, event["inbound_tag"], event["email"] or "", targets, routes)
    except ValueError as exc:
        record.result = str(exc)
        return record.result
    record.user_id, record.host_id = uid, host
    db.query(User.id).filter_by(id=uid).with_for_update().one()
    row = db.get(TorrentRestriction, (uid, host), with_for_update=True)
    if row and observed <= row.blocked_until:
        record.result = "already_blocked" if row.blocked_until > now else "stale"
        return record.result
    if not row:
        row = TorrentRestriction(user_id=uid, host_id=host, revision=0)
        db.add(row)
    row.revision += 1
    row.targets = targets[host]
    row.blocked_until = until
    row.reason = reason
    record.result = row.state = "pending"
    return record.result
