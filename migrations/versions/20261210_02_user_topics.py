"""建立用户话题关联并补录已有会话、点题和追问。"""

import sqlalchemy as sa
from alembic import op

revision = "20261210_02"
down_revision = "20261210_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "t_user_topic",
        sa.Column("user_id", sa.BigInteger(), nullable=False, comment="话题记录所属用户ID"),
        sa.Column("topic_id", sa.BigInteger(), nullable=False, comment="关联话题ID"),
        sa.Column("recommended_at", sa.DateTime(timezone=True), comment="本次入选稳定推荐的时间"),
        sa.Column("recommendation_rank", sa.Integer(), comment="稳定推荐排序，从1开始"),
        sa.Column("recommendation_source", sa.String(12), comment="推荐原因，interest兴趣或画像，general热门补位"),
        sa.Column("selected_at", sa.DateTime(timezone=True), comment="用户首次选择话题建立会话的时间"),
        sa.Column("not_interested_at", sa.DateTime(timezone=True), comment="用户标记本话题不感兴趣的时间"),
        sa.Column("created_by", sa.BigInteger(), comment="创建人 ID"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"), comment="创建时间",
        ),
        sa.Column("updated_by", sa.BigInteger(), comment="更新人 ID"),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"), comment="更新时间",
        ),
        sa.Column(
            "is_del", sa.Boolean(), nullable=False, server_default=sa.text("false"), comment="是否软删除",
        ),
        sa.PrimaryKeyConstraint("user_id", "topic_id", name="pk_t_user_topic"),
        sa.ForeignKeyConstraint(["user_id"], ["t_user.id"], ondelete="CASCADE", name="fk_t_user_topic_user"),
        sa.ForeignKeyConstraint(["topic_id"], ["t_topic.id"], ondelete="CASCADE", name="fk_t_user_topic_topic"),
        sa.CheckConstraint(
            "(recommended_at IS NULL AND recommendation_rank IS NULL AND recommendation_source IS NULL) "
            "OR (recommended_at IS NOT NULL AND recommendation_rank IS NOT NULL AND recommendation_rank > 0 "
            "AND recommendation_source IS NOT NULL AND recommendation_source IN ('interest', 'general'))",
            name="ck_t_user_topic_recommendation",
        ),
        comment="用户的话题关联、稳定推荐及不感兴趣标记",
    )
    op.create_index("idx_t_user_topic_topic_id", "t_user_topic", ["topic_id"])
    op.create_index(
        "idx_t_user_topic_recommendation", "t_user_topic", ["user_id", "recommendation_rank", "topic_id"],
        postgresql_where=sa.text("NOT is_del AND recommendation_rank IS NOT NULL"),
    )
    # 合并多场会话及点题、追问的重复关联。首次选题时间仅来自已建立的会话。
    op.execute("""
        WITH candidates AS (
            SELECT s.owner_user_id AS user_id, s.topic_id, s.created_at AS selected_at
            FROM t_memory_session s
            WHERE NOT s.is_del AND s.topic_id IS NOT NULL
            UNION ALL
            SELECT p.recipient_user_id, p.topic_id, NULL
            FROM t_family_prompt p
            JOIN t_family_prompt_permission permission ON permission.id = p.permission_id
            WHERE NOT p.is_del AND p.status = 'sent'
              AND NOT permission.is_del AND permission.revoked_at IS NULL
            UNION ALL
            SELECT root.owner_user_id, q.topic_id, NULL
            FROM t_memory_interview_question q
            JOIN t_memory_session root ON root.id = q.root_session_id
            WHERE NOT q.is_del AND NOT root.is_del
              AND q.status IN ('pending', 'in_progress', 'answered')
        )
        INSERT INTO t_user_topic (user_id, topic_id, selected_at)
        SELECT c.user_id, c.topic_id, MIN(c.selected_at)
        FROM candidates c
        JOIN t_user u ON u.id = c.user_id AND NOT u.is_del
        JOIN t_topic t ON t.id = c.topic_id AND NOT t.is_del
        WHERE t.source_kind = 'system_popular' OR t.audience_user_id = c.user_id
        GROUP BY c.user_id, c.topic_id
        ON CONFLICT (user_id, topic_id) DO NOTHING
    """)


def downgrade() -> None:
    op.drop_table("t_user_topic")
