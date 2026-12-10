"""Add an optional title to individual recording fragments."""

import sqlalchemy as sa
from alembic import op

revision = "20261210_03"
down_revision = "20261210_02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "t_memory_fragment",
        sa.Column("title", sa.String(100), nullable=True, comment="用户为单段录音设置的标题"),
    )
    op.create_check_constraint(
        "ck_t_memory_fragment_audio_title", "t_memory_fragment",
        "title IS NULL OR (source_type = 'audio' AND length(btrim(title)) > 0)",
    )


def downgrade() -> None:
    op.drop_constraint("ck_t_memory_fragment_audio_title", "t_memory_fragment", type_="check")
    op.drop_column("t_memory_fragment", "title")
