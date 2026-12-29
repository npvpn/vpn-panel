import time
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy.orm import Session

from app import logger, scheduler, xray
from app.db import (
    GetDB,
    get_notification_reminder,
    reset_user_by_next,
    start_user_expire,
    update_user_status,
)
from app.db.review import active_candidates, hold_candidates, lock_active_candidate
from app.models.user import ReminderType, UserResponse, UserStatus
from app.services import bot_access_delivery
from app.utils import report
from app.utils.helpers import calculate_expiration_days, calculate_usage_percent
from config import (
    JOB_REVIEW_USERS_INTERVAL,
    NOTIFY_DAYS_LEFT,
    NOTIFY_REACHED_USAGE_PERCENT,
    SLOW_STEP_THRESHOLD,
    SLOW_USER_TOTAL_THRESHOLD,
    WEBHOOK_ADDRESS,
)

if TYPE_CHECKING:
    from app.db.models import User


def add_notification_reminders(db: Session, user: "User", now: datetime = datetime.utcnow()) -> None:
    if user.data_limit:
        usage_percent = calculate_usage_percent(user.used_traffic, user.data_limit)

        for percent in sorted(NOTIFY_REACHED_USAGE_PERCENT, reverse=True):
            if usage_percent >= percent:
                if not get_notification_reminder(db, user.id, ReminderType.data_usage, threshold=percent):
                    report.data_usage_percent_reached(
                        db, usage_percent, UserResponse.model_validate(user), user.id, user.expire, threshold=percent
                    )
                break

    if user.expire:
        expire_days = calculate_expiration_days(user.expire)

        for days_left in sorted(NOTIFY_DAYS_LEFT):
            if expire_days <= days_left:
                if not get_notification_reminder(db, user.id, ReminderType.expiration_date, threshold=days_left):
                    report.expire_days_reached(
                        db, expire_days, UserResponse.model_validate(user), user.id, user.expire, threshold=days_left
                    )
                break


def reset_user_by_next_report(db: Session, user: "User", commit_batch: Callable[[], None]):
    reset_user = reset_user_by_next(db, user, commit=False)

    # Защита от регрессии контракта reset_user_by_next: если оттуда вернулся
    # None, нечего апдейтить и репортить. Раньше None утекал в xray и report.*
    # и ронял весь review job.
    if reset_user is None:
        logger.warning(
            f"reset_user_by_next returned None for user "
            f'"{getattr(user, "username", "?")}"; skipping xray update and report'
        )
        return
    user = reset_user
    commit_batch()

    # Даже если нода недоступна — не срываем джоб, просто логируем и продолжаем
    _t0 = time.time()
    try:
        xray.operations.update_user(user)
    except Exception as e:
        logger.warning(f'Failed to update user on XRAY during reset_user_by_next for "{user.username}": {e}')
    finally:
        _dur = time.time() - _t0
        logger.info(f'[review][next_plan] user="{user.username}" xray_update_user took {_dur:.3f}s')

    report.user_data_reset_by_next(user=UserResponse.model_validate(user), user_admin=user.admin)


def _commit_review_batch(
    db: Session,
    access_changes: list[bot_access_delivery.AccessChange],
    reports: list[tuple[str, UserStatus, UserResponse]],
) -> None:
    bot_access_delivery.record_users_access(db, access_changes)
    try:
        db.commit()
    finally:
        if access_changes:
            # A commit can reach MySQL even if the acknowledgement is lost.
            # Both delivery paths read the committed state in their own session.
            try:
                bot_access_delivery.queue_master_access(access_changes)
            finally:
                bot_access_delivery.schedule_ready_nodes()
                access_changes.clear()
    for username, status, response in reports:
        report.status_change(username=username, status=status, user=response, user_admin=response.admin)
        logger.info('User "%s" status changed to %s', username, status)
    reports.clear()


def review():
    now = datetime.utcnow()
    now_ts = now.timestamp()
    start_ts = time.time()
    BATCH_SIZE_ACTIVE = 500
    BATCH_SIZE_ONHOLD = 500
    checked_active = 0
    applied_next = 0
    limited_count = 0
    expired_count = 0
    on_hold_activated = 0
    with GetDB() as db:
        active_users = active_candidates(
            db,
            now,
            NOTIFY_REACHED_USAGE_PERCENT if WEBHOOK_ADDRESS else [],
            NOTIFY_DAYS_LEFT if WEBHOOK_ADDRESS else [],
        )
        access_changes: list[bot_access_delivery.AccessChange] = []
        reports: list[tuple[str, UserStatus, UserResponse]] = []

        def commit_batch() -> None:
            _commit_review_batch(db, access_changes, reports)

        for user in active_users:
            checked_active += 1

            limited = user.data_limit and user.used_traffic >= user.data_limit
            expired = user.expire and user.expire <= now_ts

            if limited or expired:
                # The candidate page can predate a concurrent renewal. Hold
                # the user's row until the status and delivery debt commit.
                locked = lock_active_candidate(db, int(user.id))
                if locked is None:
                    continue
                user = locked
                limited = user.data_limit and user.used_traffic >= user.data_limit
                expired = user.expire and user.expire <= now_ts
                if not (limited or expired):
                    continue

                if user.next_plan is not None and (user.next_plan.fire_on_either or (limited and expired)):
                    reset_user_by_next_report(db, user, commit_batch)
                    applied_next += 1
                    continue

            if limited:
                status = UserStatus.limited
                limited_count += 1
            elif expired:
                status = UserStatus.expired
                expired_count += 1
            else:
                if WEBHOOK_ADDRESS:
                    # Reminder lookup and creation can commit the transaction.
                    if access_changes:
                        commit_batch()
                    add_notification_reminders(db, user, now)
                continue

            update_user_status(db, user, status, commit=False)
            access_changes.append(bot_access_delivery.describe_access(user))
            reports.append((str(user.username), status, UserResponse.model_validate(user)))
            if len(access_changes) >= BATCH_SIZE_ACTIVE:
                commit_batch()

        commit_batch()

        on_hold_users = hold_candidates(db, now)
        changed_onhold_batch = 0
        for user in on_hold_users:
            _hold_u_t0 = time.time()
            _t_update_status_hold = 0.0
            _t_start_expire = 0.0

            if user.edit_at:
                base_time = datetime.timestamp(user.edit_at)
            else:
                base_time = datetime.timestamp(user.created_at)

            # Check if the user is online After or at 'base_time'
            if user.online_at and base_time <= datetime.timestamp(user.online_at):
                status = UserStatus.active

            elif user.on_hold_timeout and (datetime.timestamp(user.on_hold_timeout) <= (now_ts)):
                # If the user didn't connect within the timeout period, change status to "Active"
                status = UserStatus.active

            else:
                continue

            _ts0 = time.time()
            update_user_status(db, user, status, commit=False)
            _t_update_status_hold = time.time() - _ts0
            _te0 = time.time()
            start_user_expire(db, user, commit=False)
            _t_start_expire = time.time() - _te0
            on_hold_activated += 1
            changed_onhold_batch += 1

            if changed_onhold_batch >= BATCH_SIZE_ONHOLD:
                try:
                    db.commit()
                except Exception as e:
                    logger.error(f"Failed to commit on_hold batch: {e}")
                    raise
                finally:
                    changed_onhold_batch = 0

            report.status_change(
                username=user.username, status=status, user=UserResponse.model_validate(user), user_admin=user.admin
            )

            logger.info(f'User "{user.username}" status changed to {status}')
            _hold_u_dur = time.time() - _hold_u_t0
            if (
                _hold_u_dur >= SLOW_USER_TOTAL_THRESHOLD
                or _t_update_status_hold >= SLOW_STEP_THRESHOLD
                or _t_start_expire >= SLOW_STEP_THRESHOLD
            ):
                logger.info(
                    f'[review][on_hold][slow] user="{user.username}" total={_hold_u_dur:.3f}s '
                    f"update_status={_t_update_status_hold:.3f}s start_expire={_t_start_expire:.3f}s"
                )
        # Final commit for on_hold group
        try:
            db.commit()
        except Exception as e:
            logger.error(f"Failed to commit remaining on_hold changes: {e}")
            raise

    duration = time.time() - start_ts
    logger.info(
        f"review finished in {duration:.2f}s; "
        f"active_candidates={checked_active}, applied_next={applied_next}, "
        f"limited={limited_count}, expired={expired_count}, on_hold_activated={on_hold_activated}"
    )


scheduler.add_job(review, "interval", seconds=JOB_REVIEW_USERS_INTERVAL, coalesce=True, max_instances=1)
