"""[新增] 接收者的心愿标记历史。"""

from sqlalchemy import BigInteger, CheckConstraint, Column, ForeignKey, Index, String, UniqueConstraint, Uuid, text
from sqlalchemy.dialects.postgresql import JSONB

from app.models.base import AuditFields, Base


class MemoryWishFeedback(AuditFields, Base):
    __tablename__ = "t_memory_wish_feedback"
    __table_args__ = (
        CheckConstraint("status IN ('valid','invalid') AND jsonb_typeof(seen_expression_keys) = 'array'", name="ck_memory_wish_feedback_status"),
        UniqueConstraint("wish_id", "actor_user_id", "request_id", name="uq_memory_wish_feedback_request"),
        Index("idx_memory_wish_feedback_actor", "actor_user_id", "wish_id", "id"),
        {"comment": "接收者的心愿标记历史"},
    )

    id = Column(BigInteger, primary_key=True, autoincrement=True, comment="主键 ID")
    wish_id = Column(
        BigInteger, ForeignKey("t_memory_wish.id", ondelete="RESTRICT"), nullable=False, comment="心愿",
    )
    actor_user_id = Column(
        BigInteger, ForeignKey("t_user.id", ondelete="RESTRICT"), nullable=False, comment="标记人",
    )
    status = Column(String(16), nullable=False, comment="有效或无效")
    seen_expression_keys = Column(JSONB, nullable=False, server_default=text("'[]'::jsonb"), comment="标记时可见的独立表达摘要")
    request_id = Column(Uuid, nullable=False, comment="请求幂等键")
