from app import logger
from app.services.torrent_events import ingest


def receive(sessions, source, request, now, minutes, enabled_since=0):
    response = request("/torrent-events")
    ids = []
    for event in response["events"]:
        with sessions() as db:
            result = ingest(db, source, event, now, minutes, enabled_since)
            db.commit()
        if result in ("pending", "already_blocked"):
            logger.info("Torrent detection node=%s event=%s result=%s", source, event["event_id"], result)
        elif result not in ("duplicate", "ignored"):
            logger.warning("Torrent detection node=%s event=%s result=%s", source, event["event_id"], result)
        ids.append(event["event_id"])
    if ids:
        request("/torrent-events", ack=ids)
    return response.get("revision")
