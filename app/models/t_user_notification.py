"""Persistent in-app notifications for account and service workflow events."""

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB

from app.models.base import AuditFields, Base


class UserNotification(AuditFields, Base):
    __tablename__ = "t_user_notification"
    __table_args__ = (
        UniqueConstraint("user_id", "event_key", name="uq_user_notification_event"),
        Index("idx_user_notification_inbox", "user_id", "read_at", "id"),
        CheckConstraint(
            "push_status IN ('skipped', 'pending', 'sending', 'accepted', 'failed')",
            name="ck_user_notification_push_status",
        ),
        CheckConstraint("push_attempt_count >= 0", name="ck_user_notification_push_attempts"),
        CheckConstraint(
            "(push_lease_token IS NULL) = (push_lease_until IS NULL) AND "
            "(push_status = 'sending') = (push_lease_token IS NOT NULL)",
            name="ck_user_notification_push_lease",
        ),
        Index(
            "idx_user_notification_push_queue",
            "push_status",
            "push_next_attempt_at",
            "id",
            postgresql_where=text("is_del = false AND push_status IN ('pending', 'sending')"),
        ),
        {"comment": "用户站内通知及业务事件收件箱"},
    )

    id = Column(BigInteger, primary_key=True, comment="站内通知 ID")
    user_id = Column(
        BigInteger,
        ForeignKey("t_user.id", ondelete="RESTRICT"),
        nullable=False,
        comment="收件用户 ID",
    )
    event_key = Column(String(160), nullable=False, comment="业务事件去重键")
    notification_type = Column(String(40), nullable=False, comment="通知类型")
    title = Column(String(160), nullable=False, comment="通知标题")
    body = Column(Text, nullable=False, comment="通知内容")
    payload = Column(
        JSONB,
        nullable=False,
        server_default=text("'{}'::jsonb"),
        comment="业务跳转及事件信息",
    )
    read_at = Column(DateTime(timezone=True), comment="已读时间")
    push_status = Column(
        String(16),
        nullable=False,
        server_default=text("'skipped'"),
        comment="推送状态：skipped 未启用，pending 待发送，sending 发送中，accepted 网关受理，failed 失败",
    )
    push_attempt_count = Column(
        Integer, nullable=False, server_default=text("0"), comment="推送尝试次数"
    )
    push_next_attempt_at = Column(DateTime(timezone=True), comment="下次推送处理时间")
    push_lease_token = Column(Uuid, comment="推送 Worker 租约标识")
    push_lease_until = Column(DateTime(timezone=True), comment="推送租约到期时刻")
    push_sent_at = Column(DateTime(timezone=True), comment="推送网关受理时间")
    push_error = Column(String(80), comment="最近一次推送失败类别，不保存密钥或请求正文")
