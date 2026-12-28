"""Отбор подписок для периодической проверки до загрузки связанных ORM-объектов."""

from collections.abc import Iterator, Sequence
from datetime import datetime, timedelta

from sqlalchemy import and_, case, exists, func, or_, select
from sqlalchemy.orm import Session

from app.db.crud import get_user_queryset
from app.db.models import NotificationReminder, User
from app.models.user import ReminderType, UserStatus

_users = User.__table__.c


def _missing_reminder(kind, conditions, now):
    # Один порог на тип, в том же порядке, что и в add_notification_reminders.
    threshold = case(*conditions)
    live = exists().where(
        NotificationReminder.user_id == User.id,
        NotificationReminder.type == kind,
        NotificationReminder.threshold == threshold,
        or_(NotificationReminder.expires_at.is_(None), NotificationReminder.expires_at >= now),
    )
    return and_(threshold.is_not(None), ~live)


def _candidates(db: Session, status: UserStatus, condition) -> Iterator[User]:
    # Фиксируем состав прохода. Запрос деталей повторно проверяет статус после commit предыдущей пачки.
    ids: Sequence[int] = db.scalars(
        select(_users.id).where(_users.status == status, condition).order_by(_users.id)
    ).all()
    for start in range(0, len(ids), 500):
        batch = ids[start : start + 500]
        yield from get_user_queryset(db).filter(User.id.in_(batch), User.status == status).order_by(User.id).all()


def active_candidates(db: Session, now: datetime, percentages: Sequence[int], days: Sequence[int]) -> Iterator[User]:
    conditions = [
        and_(_users.data_limit != 0, _users.used_traffic >= _users.data_limit),
        and_(_users.expire != 0, _users.expire <= now.timestamp()),
    ]
    if percentages:
        # Дробный множитель исключает переполнение BIGINT при умножении на 100.
        thresholds = [
            (_users.used_traffic * 100.0 >= _users.data_limit * float(p), p) for p in sorted(percentages, reverse=True)
        ]
        conditions.append(and_(_users.data_limit > 0, _missing_reminder(ReminderType.data_usage, thresholds, now)))
    if days:
        # timedelta.days округляет вниз, поэтому верхняя граница следующего дня строгая.
        deadlines = [(_users.expire < (now + timedelta(days=d + 1)).timestamp(), d) for d in sorted(days)]
        conditions.append(and_(_users.expire != 0, _missing_reminder(ReminderType.expiration_date, deadlines, now)))
    return _candidates(db, UserStatus.active, or_(*conditions))


def hold_candidates(db: Session, now: datetime) -> Iterator[User]:
    return _candidates(
        db,
        UserStatus.on_hold,
        or_(_users.online_at >= func.coalesce(_users.edit_at, _users.created_at), _users.on_hold_timeout <= now),
    )


def lock_active_candidate(db: Session, user_id: int) -> User | None:
    """Re-read the status and deadline under the same row lock as the update."""
    return (
        db.query(User)
        .filter(User.id == user_id, User.status == UserStatus.active)
        .populate_existing()
        .with_for_update()
        .one_or_none()
    )
