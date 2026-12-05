"""[新增] 心愿的线下实现记录。"""

from sqlalchemy import BigInteger, Column, DateTime, ForeignKey, Index, String, Uuid, text

from app.models.base import AuditFields, Base


class MemoryWishFulfillment(AuditFields, Base):
    __tablename__ = "t_memory_wish_fulfillment"
    __table_args__ = (
        Index("idx_memory_wish_fulfillment_actor", "actor_user_id", "fulfilled_at", "id"),
        {"comment": "心愿的线下实现记录"},
    )

    id = Column(BigInteger, primary_key=True, autoincrement=True, comment="主键 ID")
    wish_id = Column(
        BigInteger, ForeignKey("t_memory_wish.id", ondelete="RESTRICT"), nullable=False, unique=True, comment="唯一实现的心愿",
    )
    actor_user_id = Column(
        BigInteger, ForeignKey("t_user.id", ondelete="RESTRICT"), nullable=False, comment="首次记录实现者",
    )
    visible_evidence_id = Column(
        BigInteger, ForeignKey("t_memory_wish_evidence.id", ondelete="SET NULL"), comment="操作时可见的一条证据",
    )
    note = Column(String(500), comment="实现说明")
    request_id = Column(Uuid, nullable=False, comment="请求幂等键")
    fulfilled_at = Column(
        DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP"), comment="服务端记录的实现时间",
    )
