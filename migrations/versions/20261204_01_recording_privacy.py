"""[新增] 为录音片段增加隐私标记并允许空点题分享快照。"""

import sqlalchemy as sa
from alembic import op

revision = "20261204_01"
down_revision = "20261203_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "t_memory_fragment",
        sa.Column(
            "is_private", sa.Boolean(), nullable=False, server_default=sa.text("false"),
            comment="隐私录音，仅会话所有者可见",
        ),
    )
    op.create_check_constraint(
        "ck_memory_fragment_audio_privacy", "t_memory_fragment",
        "NOT is_private OR source_type = 'audio'",
    )
    op.create_index(
        "idx_memory_fragment_source_privacy", "t_memory_fragment",
        ["source_asset_id", "is_private"],
    )
    op.drop_constraint("ck_family_prompt_shared_fragments", "t_family_prompt", type_="check")


def downgrade() -> None:
    # 旧程序无法保留单段隐私。需要先妥善迁移隐私内容再回退。
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM t_memory_fragment WHERE is_private)
            OR EXISTS (SELECT 1 FROM t_family_prompt WHERE cardinality(shared_fragment_ids) = 0)
            THEN
                RAISE EXCEPTION 'Recording privacy data must be migrated before downgrade';
            END IF;
        END $$;
    """)
    op.create_check_constraint(
        "ck_family_prompt_shared_fragments", "t_family_prompt",
        "shared_fragment_ids IS NULL OR cardinality(shared_fragment_ids) > 0",
    )
    op.drop_index("idx_memory_fragment_source_privacy", table_name="t_memory_fragment")
    op.drop_constraint("ck_memory_fragment_audio_privacy", "t_memory_fragment", type_="check")
    op.drop_column("t_memory_fragment", "is_private")
