"""[新增] 延展访谈问题、作答状态及简述。"""

from sqlalchemy import BigInteger, CheckConstraint, Column, DateTime, ForeignKey, Index
from sqlalchemy import SmallInteger, String, Text, text
from sqlalchemy.orm import relationship

from app.models.base import AuditFields, Base


class MemoryInterviewQuestion(AuditFields, Base):
    __tablename__ = "t_memory_interview_question"
    __table_args__ = (
        CheckConstraint("round_no BETWEEN 1 AND 3", name="ck_interview_round"),
        CheckConstraint("length(trim(question_text)) > 0", name="ck_interview_question_text"),
        CheckConstraint(
            "status IN ('pending', 'in_progress', 'answered', 'skipped', 'superseded')",
            name="ck_interview_question_status",
        ),
        CheckConstraint(
            "summary_status IN ('not_started', 'pending', 'ready', 'failed', 'stale')",
            name="ck_interview_summary_status",
        ),
        CheckConstraint(
            "(status <> 'in_progress' OR answer_session_id IS NOT NULL) AND "
            "(status = 'answered') = (answered_at IS NOT NULL) AND "
            "(answered_at IS NULL OR (answer_session_id IS NOT NULL AND "
            "answer_request_hash IS NOT NULL AND summary_job_id IS NOT NULL)) AND "
            "(status = 'skipped') = (skipped_at IS NOT NULL) AND "
            "(summary_status = 'ready') = (answer_summary IS NOT NULL) AND "
            "(status = 'answered') = (summary_status <> 'not_started')",
            name="ck_interview_answer_state",
        ),
        Index(
            "uq_interview_question_open", "root_session_id", unique=True,
            postgresql_where=text("NOT is_del AND status IN ('pending', 'in_progress')"),
        ),
        Index(
            "uq_interview_question_initial", "root_session_id", "source_fingerprint", unique=True,
            postgresql_where=text("parent_question_id IS NULL"),
        ),
        Index(
            "uq_interview_question_next", "parent_question_id", "source_fingerprint", unique=True,
            postgresql_where=text("parent_question_id IS NOT NULL"),
        ),
        Index("idx_interview_question_story", "root_session_id", "status", "id"),
        {"comment": "AI 延展访谈的问题及本人作答进度"},
    )

    id = Column(BigInteger, primary_key=True, autoincrement=True, comment="问题 ID")
    topic_id = Column(
        BigInteger, ForeignKey("t_topic.id", name="fk_interview_question_topic"), nullable=False,
        unique=True, comment="统一话题ID",
    )
    topic = relationship("Topic", lazy="selectin")
    root_session_id = Column(
        BigInteger, ForeignKey("t_memory_session.id", ondelete="CASCADE"), nullable=False,
        comment="访谈所关联的最初故事会话 ID",
    )
    parent_question_id = Column(
        BigInteger, ForeignKey("t_memory_interview_question.id", ondelete="CASCADE"),
        comment="上一轮问题 ID，首轮为空",
    )
    round_no = Column(SmallInteger, nullable=False, comment="访谈轮次，从 1 开始")
    generation_job_id = Column(
        BigInteger, ForeignKey("t_ai_processing_job.id"), nullable=False, unique=True,
        comment="发布问题的 AI 任务 ID",
    )
    source_fingerprint = Column(String(64), nullable=False, comment="生成输入的版本指纹")
    question_text = Column(Text, nullable=False, comment="展示给讲述者的问题正文")
    status = Column(
        String(16), nullable=False, server_default="pending",
        comment="问题状态，待答、作答中、已提交、已跳过或已失效",
    )
    answer_session_id = Column(
        BigInteger, ForeignKey("t_memory_session.id"), unique=True,
        comment="作答使用的私有会话 ID",
    )
    answer_request_hash = Column(String(64), comment="提交回答时冻结的请求指纹")
    answered_at = Column(DateTime(timezone=True), comment="提交本轮回答的时间")
    skipped_at = Column(DateTime(timezone=True), comment="跳过本轮问题的时间")
    summary_job_id = Column(BigInteger, ForeignKey("t_ai_processing_job.id"), comment="最新摘要任务 ID")
    answer_summary = Column(Text, comment="依据回答素材生成的简述")
    summary_status = Column(
        String(16), nullable=False, server_default="not_started",
        comment="回答简述的未提交、待生成、已就绪、失败或失效状态",
    )
