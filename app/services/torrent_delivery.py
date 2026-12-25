from collections import Counter
from uuid import UUID

from app import logger
from app.services.panel_settings import lock_torrent_policy
from app.services.torrent_events import ingest_batch


def receive(sessions, source, request, now, *, response=None):
    if response is None:
        response = request("/torrent-events")
    events = []
    for event in response["events"]:
        if not isinstance(event, dict) or not isinstance(event.get("event_id"), str):
            continue
        try:
            UUID(event["event_id"])
        except ValueError:
            continue
        events.append(event)
    invalid = len(response["events"]) - len(events)
    if invalid:
        # The REST ACK schema accepts UUIDs only. Leave malformed rows for investigation.
        logger.warning("Torrent invalid event_id node=%s count=%s", source, invalid)
    if not events:
        return response.get("revision")
    with sessions() as db:
        minutes, enabled_since = lock_torrent_policy(db)
        results = ingest_batch(db, source, events, now, minutes, enabled_since)
        db.commit()

    counts = Counter()
    warnings = Counter()
    for event, (result, uid, host) in zip(events, results):
        counts[result] += 1
        logger.debug("Torrent detection node=%s event=%s result=%s", source, event["event_id"], result)
        if result == "pending":
            logger.info(
                "Torrent restriction created user=%s host=%s source_node=%s reason=%s duration=%sm",
                uid,
                host,
                source,
                event["outbound_tag"],
                minutes,
            )
        elif result not in ("already_blocked", "duplicate", "ignored"):
            warnings[result] += 1
    if warnings:
        logger.warning("Torrent detection rejected node=%s results=%s", source, dict(warnings))
    logger.info(
        "Torrent delivery node=%s events=%s detections=%s results=%s backlog=%s",
        source,
        len(events),
        sum(event.get("detections", 1) for event in events),
        dict(counts),
        response.get("backlog", False),
    )
    request("/torrent-events", ack=[event["event_id"] for event in events], ack_only=True)
    return response.get("revision")
