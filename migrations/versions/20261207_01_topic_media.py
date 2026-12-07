"""Add topics and ordered media to family prompts and interview questions."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261207_01"
down_revision = "20261205_01"
branch_labels = None
depends_on = None

TOPIC_SOURCES = (
    "source_kind IN ('system_popular', 'system_personal', 'family_prompt', 'ai_follow_up') "
    "AND ((source_kind = 'system_popular') = (audience_user_id IS NULL))"
)
FAMILY_STATUS = (
    "(status = 'draft' AND sent_at IS NULL AND withdrawn_at IS NULL) OR "
    "(status = 'sent' AND sent_at IS NOT NULL AND withdrawn_at IS NULL) OR "
    "(status = 'withdrawn' AND sent_at IS NOT NULL AND withdrawn_at IS NOT NULL)"
)
MEDIA_PURPOSES = (
    "'recording', 'source', 'attachment', 'product_reference', 'experience_source', "
    "'experience_generated', 'partner_photo', 'partner_identity', 'user_avatar', "
    "'family_prompt_media', 'wish_achievement_photo'"
)
LINKS = ("t_family_prompt", "t_memory_interview_question")


def upgrade():
    op.create_table_comment("t_topic", "系统推荐、家人点题和 AI 延展话题")
    op.add_column("t_topic", sa.Column(
        "source_kind", sa.String(24), nullable=False, server_default="system_popular", comment="话题来源",
    ))
    op.add_column("t_topic", sa.Column(
        "audience_user_id", sa.BigInteger(), comment="私有话题目标用户ID",
    ))
    op.add_column("t_topic", sa.Column(
        "media_asset_ids", postgresql.ARRAY(sa.BigInteger()), nullable=False,
        server_default=sa.text("'{}'"), comment="按展示顺序排列的话题媒体ID数组",
    ))
    op.add_column("t_topic", sa.Column(
        "media_version", sa.Integer(), nullable=False, server_default=sa.text("0"),
        comment="话题媒体清单版本号",
    ))
    op.create_foreign_key("fk_topic_audience_user", "t_topic", "t_user", ["audience_user_id"], ["id"])
    op.create_check_constraint("ck_topic_source_audience", "t_topic", TOPIC_SOURCES)
    op.create_check_constraint("ck_topic_media_version", "t_topic", "media_version >= 0")
    op.create_check_constraint("ck_topic_media_count", "t_topic", "cardinality(media_asset_ids) <= 9")
    op.create_index("idx_topic_media_asset_ids", "t_topic", ["media_asset_ids"], postgresql_using="gin")
    op.create_index("idx_topic_audience_source", "t_topic", ["audience_user_id", "source_kind"])
    for table in LINKS:
        op.add_column(table, sa.Column("topic_id", sa.BigInteger(), comment="统一话题ID"))

    # 存量点题复用媒体 ID 和对象键，已有故事话题关联优先保留。
    op.execute("""
        INSERT INTO t_topic (
            code, title, icon_key, summary, prompt, category, source_kind, audience_user_id,
            media_asset_ids, is_enabled, created_by, updated_by, created_at, updated_at, is_del
        )
        SELECT 'family-prompt-' || p.id, p.title, 'image', left(coalesce(p.message, ''), 300),
               coalesce(p.message, p.title), 'family_prompt', 'family_prompt', p.recipient_user_id,
               CASE WHEN a.id IS NULL THEN '{}'::bigint[] ELSE ARRAY[a.id] END,
               p.status = 'sent', p.created_by, p.updated_by, p.created_at, p.updated_at, p.is_del
        FROM t_family_prompt AS p
        LEFT JOIN t_media_asset AS a ON a.id = p.media_asset_id AND NOT a.is_del
        AND p.status <> 'withdrawn' AND NOT p.is_del AND a.upload_status IN ('uploaded', 'attached')
    """)
    op.execute("""
        INSERT INTO t_topic (
            code, title, icon_key, summary, prompt, category, source_kind, audience_user_id,
            created_by, updated_by, created_at, updated_at, is_del
        )
        SELECT 'interview-question-' || q.id, left(q.question_text, 100), 'mic',
               left(q.question_text, 300), q.question_text, 'ai_follow_up', 'ai_follow_up',
               s.owner_user_id, q.created_by, q.updated_by, q.created_at, q.updated_at, q.is_del
        FROM t_memory_interview_question AS q JOIN t_memory_session AS s ON s.id = q.root_session_id
    """)
    for table, prefix, session_column, fk in (
        ("t_family_prompt", "family-prompt-", "memory_session_id", "fk_family_prompt_topic"),
        ("t_memory_interview_question", "interview-question-", "answer_session_id", "fk_interview_question_topic"),
    ):
        op.execute(f"""
            UPDATE {table} AS source SET topic_id = topic.id
            FROM t_topic AS topic WHERE topic.code = '{prefix}' || source.id
        """)
        op.execute(f"""
            UPDATE t_memory_session AS story SET topic_id = source.topic_id
            FROM {table} AS source WHERE source.{session_column} = story.id AND story.topic_id IS NULL
        """)
        op.alter_column(table, "topic_id", existing_type=sa.BigInteger(), nullable=False)
        op.create_unique_constraint(f"{table}_topic_id_key", table, ["topic_id"])
        op.create_foreign_key(fk, table, "t_topic", ["topic_id"], ["id"])

    op.drop_constraint("ck_family_prompt_status", "t_family_prompt", type_="check")
    op.create_check_constraint("ck_family_prompt_status", "t_family_prompt", FAMILY_STATUS)
    op.drop_constraint("ck_t_media_asset_purpose", "t_media_asset", type_="check")
    op.create_check_constraint("ck_t_media_asset_purpose", "t_media_asset",
                               f"purpose IN ({MEDIA_PURPOSES}, 'topic_media')")
    op.create_check_constraint("ck_media_asset_topic_media_type", "t_media_asset",
                               "purpose <> 'topic_media' OR media_type IN ('image', 'video', 'audio')")


def downgrade():
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM t_media_asset WHERE purpose = 'topic_media')
                OR EXISTS (SELECT 1 FROM t_topic WHERE source_kind = 'system_personal'
                           OR cardinality(media_asset_ids) > 1
                           OR (source_kind <> 'family_prompt' AND cardinality(media_asset_ids) > 0))
                OR EXISTS (SELECT 1 FROM t_family_prompt WHERE status = 'sent' AND media_asset_id IS NULL)
            THEN RAISE EXCEPTION '话题包含旧版本无法保存的媒体或内容，不能直接回退';
            END IF;
        END $$;
    """)
    op.drop_constraint("ck_media_asset_topic_media_type", "t_media_asset", type_="check")
    op.drop_constraint("ck_t_media_asset_purpose", "t_media_asset", type_="check")
    op.create_check_constraint("ck_t_media_asset_purpose", "t_media_asset",
                               f"purpose IN ({MEDIA_PURPOSES})")
    op.drop_constraint("ck_family_prompt_status", "t_family_prompt", type_="check")
    op.create_check_constraint("ck_family_prompt_status", "t_family_prompt",
                               FAMILY_STATUS.replace("status = 'sent' AND", "status = 'sent' AND media_asset_id IS NOT NULL AND"))
    for table in LINKS:
        op.drop_column(table, "topic_id")
    op.execute("""
        UPDATE t_memory_session SET topic_id = NULL WHERE topic_id IN (
            SELECT id FROM t_topic WHERE source_kind IN ('family_prompt', 'ai_follow_up')
        )
    """)
    op.execute("DELETE FROM t_topic WHERE source_kind IN ('family_prompt', 'ai_follow_up')")
    op.drop_index("idx_topic_audience_source", table_name="t_topic")
    op.drop_index("idx_topic_media_asset_ids", table_name="t_topic")
    for column in ("media_version", "media_asset_ids", "audience_user_id", "source_kind"):
        op.drop_column("t_topic", column)
    op.create_table_comment("t_topic", "系统话题库")
