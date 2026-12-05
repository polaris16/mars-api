"""[新增] 归并心愿。"""

from sqlalchemy import BigInteger, CheckConstraint, Column, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint

from app.models.base import AuditFields, Base


class MemoryWish(AuditFields, Base):
    __tablename__ = "t_memory_wish"
    __table_args__ = (
        UniqueConstraint("owner_user_id", "intent_key", name="uq_memory_wish_intent"),
        CheckConstraint("status IN ('active','archived') AND strength >= 0 AND expression_count >= 0", name="ck_memory_wish_status"),
        Index("idx_memory_wish_owner_sort", "owner_user_id", "status", "strength", "last_expressed_at", "id"),
        {"comment": "归并心愿"},
    )

    id = Column(BigInteger, primary_key=True, autoincrement=True, comment="主键 ID")
    owner_user_id = Column(
        BigInteger, ForeignKey("t_user.id", ondelete="RESTRICT"), nullable=False, comment="心愿所属用户",
    )
    intent_key = Column(String(64), nullable=False, comment="归并意图指纹")
    title = Column(String(100), nullable=False, comment="本人心愿标题")
    summary = Column(Text, nullable=False, comment="本人心愿简述")
    status = Column(String(16), nullable=False, server_default="active", comment="有效或归档")
    strength = Column(Integer, nullable=False, server_default="0", comment="有效表达总分")
    expression_count = Column(Integer, nullable=False, server_default="0", comment="有效表达数")
    last_expressed_at = Column(DateTime(timezone=True), comment="最后表达时间")
