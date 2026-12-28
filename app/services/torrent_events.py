"""One transaction per delivery batch. Its caller owns commit and acknowledgement."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from app.db.models import ProxyHost, TorrentEvent, TorrentHistory, TorrentIdentity, TorrentRestriction, User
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
    return ingest_batch(db, source, [event], now, minutes, enabled_since)[0][0]


def ingest_batch(db, source, events, now, minutes, enabled_since=0):
    """Keep deduplication, restrictions and their audit records in the same commit."""
    keys = [str(UUID(event["event_id"])) for event in events]
    seen = {
        key
        for (key,) in db.query(TorrentEvent.event_id).filter(
            TorrentEvent.node_id == source, TorrentEvent.event_id.in_(keys)
        )
    }
    targets, routes = topology(db)
    generation = generation_for(source, targets, routes)
    duration = timedelta(minutes=minutes)
    records = []
    identities = {}
    groups = {}
    for key, event in zip(keys, events):
        if key in seen:
            records.append(None)
            continue
        seen.add(key)
        first = event["observed_at"]
        last = event.get("last_at", first)
        observed = datetime.fromtimestamp(first, UTC).replace(tzinfo=None)
        record = TorrentEvent(
            node_id=source,
            event_id=key,
            observed_at=observed,
            reason=event["outbound_tag"],
            generation=event["generation"],
            result="ignored",
        )
        records.append(record)
        if not minutes or record.reason not in ("TORRENT", "BOTNET") or last < enabled_since:
            continue
        if not first <= last <= first + 10:
            record.result = "invalid interval"
            continue
        latest = datetime.fromtimestamp(last, UTC).replace(tzinfo=None)
        if latest + duration <= now or latest > now + timedelta(seconds=30) or generation != record.generation:
            record.result = "stale"
            continue
        if first < enabled_since or observed + duration <= now:
            record.observed_at = latest
        identity = event["inbound_tag"], event["email"] or ""
        try:
            if identity not in identities:
                identities[identity] = identify(db, source, *identity, targets, routes)
            record.user_id, record.host_id = identities[identity]
        except ValueError as exc:
            record.result = str(exc)
            continue
        groups.setdefault((record.user_id, record.host_id), []).append((record, latest))

    # Concurrent polls must take user locks in the same order. No network I/O under locks.
    locations = (
        dict(db.query(ProxyHost.id, ProxyHost.remark).filter(ProxyHost.id.in_({h for _, h in groups})).all())
        if groups
        else {}
    )
    locked = None
    for uid, host in sorted(groups):
        if uid != locked:
            (username,) = db.query(User.username).filter_by(id=uid).with_for_update().one()
            locked = uid
        row = db.get(TorrentRestriction, (uid, host), with_for_update=True, populate_existing=True)
        for record, latest in groups[uid, host]:
            if row and latest <= row.blocked_until:
                record.result = "already_blocked" if row.blocked_until > now else "stale"
                continue
            if row and record.observed_at <= row.blocked_until:
                # The burst straddles a manual release or expiry.
                record.observed_at = latest
            if not row:
                row = TorrentRestriction(user_id=uid, host_id=host, revision=0)
                db.add(row)
            row.revision += 1
            previous = set(map(tuple, row.targets or ())) if row.state != "released" else set()
            row.targets = sorted(previous.union(targets[host]))
            row.blocked_until = record.observed_at + duration
            row.reason = record.reason
            row.history_id = str(uuid4())
            db.add(
                TorrentHistory(
                    id=row.history_id,
                    user_id=uid,
                    host_id=host,
                    username=username or "",
                    location=locations[host],
                    reason=row.reason,
                    started_at=record.observed_at,
                    sort_at=record.observed_at,
                    until=row.blocked_until,
                )
            )
            record.result = row.state = "pending"
    db.add_all(r for r in records if r is not None)
    return [(r.result, r.user_id, r.host_id) if r is not None else ("duplicate", None, None) for r in records]
