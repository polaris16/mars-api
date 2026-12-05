"""[新增] 实现成果卡与个人祝福。"""

from sqlalchemy import BigInteger, CheckConstraint, Column, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint

from app.models.base import AuditFields, Base


class MemoryWishAchievement(AuditFields, Base):
    __tablename__ = "t_memory_wish_achievement"
    __table_args__ = (
        CheckConstraint("(kind = 'fulfilled' AND fulfillment_id IS NOT NULL AND milestone_count IS NULL) OR (kind = 'milestone' AND fulfillment_id IS NULL AND milestone_count > 0 AND milestone_count IS NOT NULL AND published_at IS NOT NULL)", name="ck_memory_wish_achievement_kind"),
        UniqueConstraint("recipient_user_id", "milestone_count", name="uq_memory_wish_achievement_milestone"),
        Index("idx_memory_wish_achievement_recipient", "recipient_user_id", "created_at", "id"),
        {"comment": "实现成果卡与个人祝福"},
    )

    id = Column(BigInteger, primary_key=True, autoincrement=True, comment="主键 ID")
    recipient_user_id = Column(
        BigInteger, ForeignKey("t_user.id", ondelete="RESTRICT"), nullable=False, comment="获得者",
    )
    kind = Column(String(16), nullable=False, comment="成果卡或里程碑")
    fulfillment_id = Column(
        BigInteger, ForeignKey("t_memory_wish_fulfillment.id", ondelete="RESTRICT"), unique=True, comment="成果对应的实现",
    )
    milestone_count = Column(Integer, comment="祝福累计阈值")
    title = Column(String(100), nullable=False, comment="成果卡或祝福标题")
    body = Column(String(500), nullable=False, comment="通用成果或祝福正文")
    published_at = Column(DateTime(timezone=True), comment="生成照片卡或发放祝福的时间")
