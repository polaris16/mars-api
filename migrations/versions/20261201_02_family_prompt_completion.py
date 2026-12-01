"""[新增] 家人点题完成状态与只读故事分享。"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261201_02"
down_revision = "20261201_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    table = "t_family_prompt"
    op.add_column(
        table,
        sa.Column("completed_at", sa.DateTime(timezone=True), comment="接收者确认完成并分享的时间"),
    )
    op.add_column(
        table,
        sa.Column(
            "shared_fragment_ids",
            postgresql.ARRAY(sa.BigInteger()),
            comment="完成时授权发起人读取的录音片段 ID 列表",
        ),
    )
    op.add_column(
        table,
        sa.Column("story_share_revoked_at", sa.DateTime(timezone=True), comment="接收者撤回故事分享的时间"),
    )
    op.create_check_constraint(
        "ck_family_prompt_completion",
        table,
        "(completed_at IS NULL AND shared_fragment_ids IS NULL AND story_share_revoked_at IS NULL) OR "
        "(completed_at IS NOT NULL AND started_at IS NOT NULL AND first_recorded_at IS NOT NULL "
        "AND shared_fragment_ids IS NOT NULL AND status IN ('sent', 'withdrawn'))",
    )
    op.create_check_constraint(
        "ck_family_prompt_shared_fragments",
        table,
        "shared_fragment_ids IS NULL OR cardinality(shared_fragment_ids) > 0",
    )


def downgrade() -> None:
    # 完成历史与分享范围需要人工迁移后再回退。
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM t_family_prompt WHERE completed_at IS NOT NULL) THEN
                RAISE EXCEPTION 'Family prompt completion data must be migrated before downgrade';
            END IF;
        END $$;
        """)
    table = "t_family_prompt"
    op.drop_constraint("ck_family_prompt_shared_fragments", table, type_="check")
    op.drop_constraint("ck_family_prompt_completion", table, type_="check")
    op.drop_column(table, "story_share_revoked_at")
    op.drop_column(table, "shared_fragment_ids")
    op.drop_column(table, "completed_at")
