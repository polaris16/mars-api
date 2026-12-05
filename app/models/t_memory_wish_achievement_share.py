"""[新增] 好友成果卡分享授权。"""

from sqlalchemy import BigInteger, Boolean, CheckConstraint, Column, DateTime, ForeignKey, Index, text

from app.models.base import AuditFields, Base


class MemoryWishAchievementShare(AuditFields, Base):
    __tablename__ = "t_memory_wish_achievement_share"
    __table_args__ = (
        CheckConstraint("sender_user_id <> recipient_user_id", name="ck_memory_wish_card_share_distinct"),
        Index("idx_memory_wish_card_share_recipient", "recipient_user_id", "created_at", "id"),
        Index("idx_memory_wish_card_share_parent", "parent_share_id"),
        {"comment": "好友成果卡分享授权"},
    )

    id = Column(BigInteger, primary_key=True, autoincrement=True, comment="主键 ID")
    achievement_id = Column(
        BigInteger, ForeignKey("t_memory_wish_achievement.id", ondelete="RESTRICT"), nullable=False, comment="分享的成果卡",
    )
    sender_user_id = Column(
        BigInteger, ForeignKey("t_user.id", ondelete="RESTRICT"), nullable=False, comment="发送者",
    )
    recipient_user_id = Column(
        BigInteger, ForeignKey("t_user.id", ondelete="RESTRICT"), nullable=False, comment="接收者",
    )
    source_relationship_id = Column(
        BigInteger, ForeignKey("t_user_relationship.id", ondelete="RESTRICT"), nullable=False, comment="发送时定向好友关系",
    )
    parent_share_id = Column(
        BigInteger, ForeignKey("t_memory_wish_achievement_share.id", ondelete="RESTRICT"), comment="转发来源",
    )
    include_photos = Column(Boolean, nullable=False, server_default=text("true"), comment="是否授权查看照片")
    revoked_at = Column(DateTime(timezone=True), comment="撤回时间")
