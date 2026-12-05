"""[新增] 好友心愿自动分享设置。"""

from sqlalchemy import BigInteger, CheckConstraint, Column, DateTime, ForeignKey, Index, text

from app.models.base import AuditFields, Base


class MemoryWishShareSetting(AuditFields, Base):
    __tablename__ = "t_memory_wish_share_setting"
    __table_args__ = (
        CheckConstraint("owner_user_id <> recipient_user_id", name="ck_memory_wish_setting_distinct"),
        Index("uq_memory_wish_setting_active", "owner_user_id", "recipient_user_id", unique=True, postgresql_where=text("NOT is_del AND revoked_at IS NULL")),
        Index("idx_memory_wish_setting_recipient", "recipient_user_id", "owner_user_id"),
        {"comment": "好友心愿自动分享设置"},
    )

    id = Column(BigInteger, primary_key=True, autoincrement=True, comment="主键 ID")
    owner_user_id = Column(
        BigInteger, ForeignKey("t_user.id", ondelete="RESTRICT"), nullable=False, comment="授权者",
    )
    recipient_user_id = Column(
        BigInteger, ForeignKey("t_user.id", ondelete="RESTRICT"), nullable=False, comment="接收者",
    )
    source_relationship_id = Column(
        BigInteger, ForeignKey("t_user_relationship.id", ondelete="RESTRICT"), nullable=False, comment="定向好友关系",
    )
    revoked_at = Column(DateTime(timezone=True), comment="关闭时间")
