"""[新增] 录音心愿可定位证据。"""

from sqlalchemy import BigInteger, Boolean, CheckConstraint, Column, DateTime, ForeignKey, Index, Integer, Numeric, SmallInteger, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB

from app.models.base import AuditFields, Base


class MemoryWishEvidence(AuditFields, Base):
    __tablename__ = "t_memory_wish_evidence"
    __table_args__ = (
        CheckConstraint("source_start_offset >= 0 AND source_end_offset > source_start_offset AND length(trim(source_quote)) > 0", name="ck_memory_wish_evidence_quote"),
        CheckConstraint("expression_weight IN (1,2) AND confidence BETWEEN 0 AND 1", name="ck_memory_wish_evidence_score"),
        CheckConstraint("jsonb_typeof(draft_ranges) = 'array'", name="ck_memory_wish_evidence_ranges"),
        Index("uq_memory_wish_evidence_active", "wish_id", "fragment_id", unique=True, postgresql_where=text("NOT is_del AND superseded_at IS NULL")),
        Index("idx_memory_wish_evidence_fragment", "fragment_id", "draft_version_id"),
        Index("idx_memory_wish_evidence_audio", "wish_id", "audio_content_sha256"),
        {"comment": "录音心愿可定位证据"},
    )

    id = Column(BigInteger, primary_key=True, autoincrement=True, comment="主键 ID")
    wish_id = Column(
        BigInteger, ForeignKey("t_memory_wish.id", ondelete="RESTRICT"), nullable=False, comment="所属心愿",
    )
    fragment_id = Column(
        BigInteger, ForeignKey("t_memory_fragment.id", ondelete="RESTRICT"), nullable=False, comment="录音片段",
    )
    source_revision_id = Column(
        BigInteger, ForeignKey("t_memory_source_revision.id", ondelete="RESTRICT"), nullable=False, comment="原文版本",
    )
    draft_version_id = Column(
        BigInteger, ForeignKey("t_memory_draft_version.id", ondelete="RESTRICT"), nullable=False, comment="整理稿版本",
    )
    analysis_job_id = Column(
        BigInteger, ForeignKey("t_ai_processing_job.id", ondelete="RESTRICT"), nullable=False, comment="识别任务",
    )
    audio_content_sha256 = Column(String(64), nullable=False, comment="原音频摘要")
    expressed_at = Column(DateTime(timezone=True), nullable=False, comment="录制时间")
    title = Column(String(100), nullable=False, comment="单段证据支持的标题")
    summary = Column(Text, nullable=False, comment="单段证据支持的简述")
    source_quote = Column(Text, nullable=False, comment="原文逐字引句")
    source_start_offset = Column(Integer, nullable=False, comment="含起点的字符位置")
    source_end_offset = Column(Integer, nullable=False, comment="不含终点的字符位置")
    draft_ranges = Column(JSONB, nullable=False, server_default=text("'[]'::jsonb"), comment="整理稿段落与字符定位")
    expression_weight = Column(SmallInteger, nullable=False, comment="表达分值一或二")
    confidence = Column(Numeric(4, 3), nullable=False, comment="模型判断可信度")
    share_eligible = Column(Boolean, nullable=False, server_default=text("false"), comment="证据可独立支撑分享")
    superseded_at = Column(DateTime(timezone=True), comment="失效时间")
