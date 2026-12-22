"""业务事件在原事务中写入持久站内通知。"""

from sqlalchemy import select

from app.core.config import get_settings
from app.models import BenefitStaff, UserNotification
from app.services.benefit_common import new_row, now_utc


COORDINATOR_ROLES = ("admin", "ops", "dispatcher")


def coordinator_ids(db):
    return set(
        db.scalars(
            select(BenefitStaff.user_id).where(
                BenefitStaff.role.in_(COORDINATOR_ROLES),
                BenefitStaff.status == "active",
                BenefitStaff.is_del.is_(False),
            )
        )
    )


def notify_users(ctx, recipients, event_key, notification_type, title, body, payload):
    """调用方持有业务对象锁，通知与业务变更一起提交。"""
    recipients = set(recipients) - {None}
    if not recipients:
        return
    existing = set(
        ctx.db.scalars(
            select(UserNotification.user_id).where(
                UserNotification.event_key == event_key,
                UserNotification.user_id.in_(recipients),
            )
        )
    )
    for user_id in sorted(recipients - existing):
        enabled = get_settings().notification_push_provider != "disabled"
        ctx.db.add(
            new_row(
                UserNotification,
                ctx.actor_id,
                user_id=user_id,
                event_key=event_key,
                notification_type=notification_type,
                title=title,
                body=body,
                payload=payload,
                push_status="pending" if enabled else "skipped",
                push_next_attempt_at=now_utc() if enabled else None,
            )
        )
