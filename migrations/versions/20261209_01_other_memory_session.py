"""Add one unclassified recording session per user."""

import sqlalchemy as sa
from alembic import op

revision = "20261209_01"
down_revision = "20261207_02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "t_memory_session",
        sa.Column(
            "session_kind",
            sa.String(10),
            nullable=False,
            server_default=sa.text("'regular'"),
            comment="会话类型，regular 为普通会话，other 为本人未分类录音",
        ),
    )
    op.create_check_constraint(
        "ck_t_memory_session_kind",
        "t_memory_session",
        "session_kind = 'regular' OR "
        "(session_kind = 'other' AND topic_id IS NULL "
        "AND visibility IS NOT NULL AND visibility = 'secret')",
    )
    op.create_index(
        "uq_t_memory_session_owner_other",
        "t_memory_session",
        ["owner_user_id"],
        unique=True,
        postgresql_where=sa.text("session_kind = 'other' AND is_del = false"),
    )


def downgrade() -> None:
    op.drop_index("uq_t_memory_session_owner_other", table_name="t_memory_session")
    op.drop_constraint("ck_t_memory_session_kind", "t_memory_session", type_="check")
    op.drop_column("t_memory_session", "session_kind")
