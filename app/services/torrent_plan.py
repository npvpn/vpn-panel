"""Small scheduler cache. Always validate the live projection before applying a change."""

from time import monotonic

from sqlalchemy import event, inspect
from sqlalchemy.orm import Session

from app.db.models import TorrentIdentity, User
from app.services.torrent_projection import provision, snapshot, topology

_change = object()
_cached_plan = None


@event.listens_for(Session, "before_flush")
def _track_accounts(db, *_):
    for obj in db.new.union(db.deleted):
        if isinstance(obj, (User, TorrentIdentity)):
            db.info["torrent_changed"] = True
            return
    for obj in db.dirty:
        if isinstance(obj, TorrentIdentity) or (
            isinstance(obj, User)
            and any(inspect(obj).attrs[key].history.has_changes() for key in ("username", "status"))
        ):
            db.info["torrent_changed"] = True
            return


@event.listens_for(Session, "do_orm_execute")
def _track_bulk(operation):
    if not (operation.is_update or operation.is_delete or operation.is_insert):
        return
    table = getattr(operation.statement, "table", None)
    if getattr(table, "name", None) in (User.__tablename__, TorrentIdentity.__tablename__):
        operation.session.info["torrent_changed"] = True


@event.listens_for(Session, "after_commit")
def _invalidate(db):
    global _change
    if db.info.pop("torrent_changed", False):
        _change = object()


def rollout_plan(db, actual=None):
    # Only scheduler hints are cached. Hot writes still validate the live projection.
    global _cached_plan
    now = monotonic()
    key = (db.get_bind(), _change, topology(db))
    if _cached_plan and _cached_plan[0] == key and now < _cached_plan[1]:
        # A manual Xray restart can expose an import that bypassed ORM hooks.
        # Recheck an unexpected revision once, without scanning on every retry.
        _, _, result, observed = _cached_plan
        desired = result[1]
        if all(
            revision == desired.get(node) or (node in observed and revision == observed[node])
            for node, revision in (actual or {}).items()
        ):
            return result
    provision(db)
    db.commit()
    # Read a fresh transaction after provisioning. Other writers and raw SQL
    # are covered by a periodic full reconciliation.
    targets, routes, _, dependencies, desired = snapshot(db)
    result = dependencies, desired
    if key[1] is _change and key[2] == (targets, routes):
        _cached_plan = (key, now + 120, result, dict(actual or {}))
    else:
        _cached_plan = None
    return result


def reset_plan():
    global _cached_plan
    _cached_plan = None
