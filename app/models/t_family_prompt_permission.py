"""[新增] 绑定当前好友组的单向点题授权。"""

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    UniqueConstraint,
    text,
)

from app.models.base import AuditFields, Base


class FamilyPromptPermission(AuditFields, Base):
    __tablename__ = "t_family_prompt_permission"
    __table_args__ = (
        CheckConstraint(
            "recipient_user_id <> sender_user_id", name="ck_family_prompt_permission_distinct"
        ),
        UniqueConstraint(
            "id", "recipient_user_id", "sender_user_id", name="uq_family_prompt_permission_parties"
        ),
        Index(
            "uq_family_prompt_permission_active",
            "source_relationship_id",
            "recipient_user_id",
            "sender_user_id",
            unique=True,
            postgresql_where=text("revoked_at IS NULL AND NOT is_del"),
            sqlite_where=text("revoked_at IS NULL AND NOT is_del"),
        ),
        Index("idx_family_prompt_permission_sender", "sender_user_id", "id"),
        Index("idx_family_prompt_permission_recipient", "recipient_user_id", "id"),
        {"comment": "家人点题单向授权"},
    )

    id = Column(BigInteger, primary_key=True, comment="授权ID")
    recipient_user_id = Column(
        BigInteger, ForeignKey("t_user.id"), nullable=False, comment="授权接收者账号ID"
    )
    sender_user_id = Column(
        BigInteger, ForeignKey("t_user.id"), nullable=False, comment="获准发送点题的账号ID"
    )
    source_relationship_id = Column(
        BigInteger,
        ForeignKey("t_user_relationship.id"),
        nullable=False,
        comment="授权时接收者方向的好友关系ID",
    )
    revoked_at = Column(DateTime(timezone=True), comment="接收者主动撤销授权时间")
