"""通知推送队列；租约认领后在数据库事务外调用配置的网关。"""

from datetime import timedelta
from uuid import uuid4
from urllib.parse import urlsplit

import httpx
from sqlalchemy import and_, or_, select

from app.core.config import get_settings
from app.models import UserNotification
from app.services.benefit_common import now_utc, stamp


def _claim(db, settings):
    now = now_utc()
    with db.begin():
        row = db.scalar(
            select(UserNotification)
            .where(
                UserNotification.is_del.is_(False),
                or_(
                    and_(
                        UserNotification.push_status == "pending",
                        UserNotification.push_next_attempt_at <= now,
                    ),
                    and_(
                        UserNotification.push_status == "sending",
                        UserNotification.push_lease_until <= now,
                    ),
                ),
            )
            .order_by(UserNotification.push_next_attempt_at, UserNotification.id)
            .limit(1)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        if row is None:
            return None
        if row.push_attempt_count >= settings.notification_push_max_attempts:
            row.push_status, row.push_error = "failed", "attempt_limit"
            row.push_lease_token = row.push_lease_until = row.push_next_attempt_at = None
            stamp(row, None)
            return (row.id, None, None)
        token = uuid4()
        row.push_status, row.push_lease_token = "sending", token
        row.push_lease_until = now + timedelta(
            seconds=60 + settings.notification_push_timeout_seconds
        )
        row.push_attempt_count += 1
        stamp(row, None)
        # 推送仅包含用户 ID 及业务跳转标识，不发送预约留言、原始地址或内部工单说明。
        data = {
            "notification_id": row.id,
            "user_id": row.user_id,
            "type": row.notification_type,
            "title": row.title,
            "body": "您有一条新的服务通知，请打开美刻查看。",
        }
        return row.id, token, data


def _deliver(settings, data):
    if settings.notification_push_provider == "mock":
        return None, False
    url = settings.notification_push_webhook_url
    token = settings.notification_push_webhook_token.get_secret_value()
    try:
        parsed = urlsplit(url)
        valid_url = (
            parsed.scheme == "https"
            and parsed.hostname
            and not parsed.username
            and not parsed.password
        )
    except ValueError:
        valid_url = False
    if not valid_url or not token:
        return "gateway_configuration", True
    try:
        response = httpx.post(
            url,
            json=data,
            timeout=settings.notification_push_timeout_seconds,
            headers={
                "Authorization": f"Bearer {token}",
                "Idempotency-Key": f"mars-notification-{data['notification_id']}",
            },
            follow_redirects=False,
        )
    except httpx.InvalidURL:
        return "gateway_configuration", True
    except httpx.RequestError:
        return "gateway_network_error", True
    if 200 <= response.status_code < 300:
        return None, False
    return (
        f"gateway_http_{response.status_code}",
        response.status_code == 429 or response.status_code >= 500,
    )


def _finish(db, notification_id, lease, settings, error, retryable):
    now = now_utc()
    with db.begin():
        row = db.scalar(
            select(UserNotification)
            .where(
                UserNotification.id == notification_id,
                UserNotification.push_status == "sending",
                UserNotification.push_lease_token == lease,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if row is None:
            return
        row.push_lease_token = row.push_lease_until = row.push_next_attempt_at = None
        row.push_error = error
        if error is None:
            row.push_status, row.push_sent_at = "accepted", now
        elif retryable and row.push_attempt_count < settings.notification_push_max_attempts:
            row.push_status = "pending"
            row.push_next_attempt_at = now + timedelta(
                seconds=min(3600, 30 * 2 ** (row.push_attempt_count - 1))
            )
        else:
            row.push_status = "failed"
        stamp(row, None)


def dispatch_notifications(db, limit=5):
    settings = get_settings()
    if settings.notification_push_provider == "disabled":
        return 0
    count = 0
    for _ in range(limit):
        claim = _claim(db, settings)
        if claim is None:
            break
        notification_id, lease, data = claim
        if lease is not None:
            error, retryable = _deliver(settings, data)
            _finish(db, notification_id, lease, settings, error, retryable)
        count += 1
    return count
