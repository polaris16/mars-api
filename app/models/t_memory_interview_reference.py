"""[新增] 访谈问题依据及回答素材的版本引用。"""

from sqlalchemy import BigInteger, CheckConstraint, Column, ForeignKey, Index, Integer, String, text
from sqlalchemy.dialects.postgresql import JSONB

from app.models.base import AuditFields, Base


class MemoryInterviewReference(AuditFields, Base):
    __tablename__ = "t_memory_interview_reference"
    __table_args__ = (
        CheckConstraint("role IN ('prompt_source', 'answer_source')", name="ck_interview_ref_role"),
        CheckConstraint("position > 0", name="ck_interview_ref_position"),
        CheckConstraint(
            "(source_revision_id IS NULL) = (draft_version_id IS NULL) AND "
            "(role <> 'prompt_source' OR draft_version_id IS NOT NULL)",
            name="ck_interview_ref_versions",
        ),
        CheckConstraint("jsonb_typeof(draft_ranges) = 'array'", name="ck_interview_ref_ranges"),
        Index(
            "uq_interview_ref_fragment", "question_id", "role", "fragment_id", unique=True,
            postgresql_where=text("NOT is_del"),
        ),
        Index(
            "uq_interview_ref_position", "question_id", "role", "position", unique=True,
            postgresql_where=text("NOT is_del"),
        ),
        Index("idx_interview_ref_source", "fragment_id", "source_revision_id", "draft_version_id"),
        {"comment": "访谈问题依据与回答片段引用"},
    )

    id = Column(BigInteger, primary_key=True, autoincrement=True, comment="引用记录 ID")
    question_id = Column(
        BigInteger, ForeignKey("t_memory_interview_question.id", ondelete="CASCADE"),
        nullable=False, comment="关联的访谈问题 ID",
    )
    role = Column(String(16), nullable=False, comment="问题依据或回答素材")
    fragment_id = Column(
        BigInteger, ForeignKey("t_memory_fragment.id", ondelete="CASCADE"), nullable=False,
        comment="关联的素材片段 ID",
    )
    source_revision_id = Column(
        BigInteger, ForeignKey("t_memory_source_revision.id", ondelete="CASCADE"),
        comment="使用的原文版本 ID",
    )
    draft_version_id = Column(
        BigInteger, ForeignKey("t_memory_draft_version.id", ondelete="CASCADE"),
        comment="使用的整理稿版本 ID",
    )
    position = Column(Integer, nullable=False, comment="同类引用中的顺序，从 1 开始")
    draft_ranges = Column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb"),
        comment="整理稿段落和字符区间，音频位置可通过来源版本回查",
    )
