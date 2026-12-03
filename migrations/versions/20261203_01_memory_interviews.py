"""Create memory interview questions and versioned references."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261203_01"
down_revision = "20261201_02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        't_memory_interview_question',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False, comment='问题 ID'),
        sa.Column('root_session_id', sa.BigInteger(), nullable=False, comment='访谈所关联的最初故事会话 ID'),
        sa.Column('parent_question_id', sa.BigInteger(), nullable=True, comment='上一轮问题 ID，首轮为空'),
        sa.Column('round_no', sa.SmallInteger(), nullable=False, comment='访谈轮次，从 1 开始'),
        sa.Column('generation_job_id', sa.BigInteger(), nullable=False, comment='发布问题的 AI 任务 ID'),
        sa.Column('source_fingerprint', sa.String(length=64), nullable=False, comment='生成输入的版本指纹'),
        sa.Column('question_text', sa.Text(), nullable=False, comment='展示给讲述者的问题正文'),
        sa.Column('status', sa.String(length=16), server_default='pending', nullable=False, comment='问题状态，待答、作答中、已提交、已跳过或已失效'),
        sa.Column('answer_session_id', sa.BigInteger(), nullable=True, comment='作答使用的私有会话 ID'),
        sa.Column('answer_request_hash', sa.String(length=64), nullable=True, comment='提交回答时冻结的请求指纹'),
        sa.Column('answered_at', sa.DateTime(timezone=True), nullable=True, comment='提交本轮回答的时间'),
        sa.Column('skipped_at', sa.DateTime(timezone=True), nullable=True, comment='跳过本轮问题的时间'),
        sa.Column('summary_job_id', sa.BigInteger(), nullable=True, comment='最新摘要任务 ID'),
        sa.Column('answer_summary', sa.Text(), nullable=True, comment='依据回答素材生成的简述'),
        sa.Column('summary_status', sa.String(length=16), server_default='not_started', nullable=False, comment='回答简述的未提交、待生成、已就绪、失败或失效状态'),
        sa.Column('created_by', sa.BigInteger(), nullable=True, comment='创建人 ID'),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False, comment='创建时间'),
        sa.Column('updated_by', sa.BigInteger(), nullable=True, comment='更新人 ID'),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False, comment='更新时间'),
        sa.Column('is_del', sa.Boolean(), server_default=sa.text('false'), nullable=False, comment='是否软删除'),
        sa.CheckConstraint("(status <> 'in_progress' OR answer_session_id IS NOT NULL) AND (status = 'answered') = (answered_at IS NOT NULL) AND (answered_at IS NULL OR (answer_session_id IS NOT NULL AND answer_request_hash IS NOT NULL AND summary_job_id IS NOT NULL)) AND (status = 'skipped') = (skipped_at IS NOT NULL) AND (summary_status = 'ready') = (answer_summary IS NOT NULL) AND (status = 'answered') = (summary_status <> 'not_started')", name='ck_interview_answer_state'),
        sa.CheckConstraint("status IN ('pending', 'in_progress', 'answered', 'skipped', 'superseded')", name='ck_interview_question_status'),
        sa.CheckConstraint("summary_status IN ('not_started', 'pending', 'ready', 'failed', 'stale')", name='ck_interview_summary_status'),
        sa.CheckConstraint('length(trim(question_text)) > 0', name='ck_interview_question_text'),
        sa.CheckConstraint('round_no BETWEEN 1 AND 3', name='ck_interview_round'),
        sa.ForeignKeyConstraint(['answer_session_id'], ['t_memory_session.id'], ),
        sa.ForeignKeyConstraint(['generation_job_id'], ['t_ai_processing_job.id'], ),
        sa.ForeignKeyConstraint(['parent_question_id'], ['t_memory_interview_question.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['root_session_id'], ['t_memory_session.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['summary_job_id'], ['t_ai_processing_job.id'], ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('answer_session_id'),
        sa.UniqueConstraint('generation_job_id'),
        comment='AI 延展访谈的问题及本人作答进度'
    )
    op.create_table(
        't_memory_interview_reference',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False, comment='引用记录 ID'),
        sa.Column('question_id', sa.BigInteger(), nullable=False, comment='关联的访谈问题 ID'),
        sa.Column('role', sa.String(length=16), nullable=False, comment='问题依据或回答素材'),
        sa.Column('fragment_id', sa.BigInteger(), nullable=False, comment='关联的素材片段 ID'),
        sa.Column('source_revision_id', sa.BigInteger(), nullable=True, comment='使用的原文版本 ID'),
        sa.Column('draft_version_id', sa.BigInteger(), nullable=True, comment='使用的整理稿版本 ID'),
        sa.Column('position', sa.Integer(), nullable=False, comment='同类引用中的顺序，从 1 开始'),
        sa.Column('draft_ranges', postgresql.JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False, comment='整理稿段落和字符区间，音频位置可通过来源版本回查'),
        sa.Column('created_by', sa.BigInteger(), nullable=True, comment='创建人 ID'),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False, comment='创建时间'),
        sa.Column('updated_by', sa.BigInteger(), nullable=True, comment='更新人 ID'),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False, comment='更新时间'),
        sa.Column('is_del', sa.Boolean(), server_default=sa.text('false'), nullable=False, comment='是否软删除'),
        sa.CheckConstraint("(source_revision_id IS NULL) = (draft_version_id IS NULL) AND (role <> 'prompt_source' OR draft_version_id IS NOT NULL)", name='ck_interview_ref_versions'),
        sa.CheckConstraint("jsonb_typeof(draft_ranges) = 'array'", name='ck_interview_ref_ranges'),
        sa.CheckConstraint("role IN ('prompt_source', 'answer_source')", name='ck_interview_ref_role'),
        sa.CheckConstraint('position > 0', name='ck_interview_ref_position'),
        sa.ForeignKeyConstraint(['draft_version_id'], ['t_memory_draft_version.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['fragment_id'], ['t_memory_fragment.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['question_id'], ['t_memory_interview_question.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['source_revision_id'], ['t_memory_source_revision.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        comment='访谈问题依据与回答片段引用'
    )
    op.create_index('idx_interview_question_story', 't_memory_interview_question', ['root_session_id', 'status', 'id'], unique=False)
    op.create_index('uq_interview_question_initial', 't_memory_interview_question', ['root_session_id', 'source_fingerprint'], unique=True, postgresql_where=sa.text('parent_question_id IS NULL'))
    op.create_index('uq_interview_question_next', 't_memory_interview_question', ['parent_question_id', 'source_fingerprint'], unique=True, postgresql_where=sa.text('parent_question_id IS NOT NULL'))
    op.create_index('uq_interview_question_open', 't_memory_interview_question', ['root_session_id'], unique=True, postgresql_where=sa.text("NOT is_del AND status IN ('pending', 'in_progress')"))
    op.create_index('idx_interview_ref_source', 't_memory_interview_reference', ['fragment_id', 'source_revision_id', 'draft_version_id'], unique=False)
    op.create_index('uq_interview_ref_fragment', 't_memory_interview_reference', ['question_id', 'role', 'fragment_id'], unique=True, postgresql_where=sa.text('NOT is_del'))
    op.create_index('uq_interview_ref_position', 't_memory_interview_reference', ['question_id', 'role', 'position'], unique=True, postgresql_where=sa.text('NOT is_del'))


def downgrade() -> None:
    op.drop_table("t_memory_interview_reference")
    op.drop_table("t_memory_interview_question")
    op.execute(
        "DELETE FROM t_ai_processing_job WHERE job_type IN "
        "('generate_interview_question', 'summarize_interview_answer')"
    )
