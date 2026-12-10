"""Identify each new free-recording session by its first upload."""

import sqlalchemy as sa
from alembic import op

revision = "20261210_01"
down_revision = "20261209_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "t_memory_session",
        sa.Column(
            "free_recording_client_file_id",
            sa.Uuid(),
            nullable=True,
            comment="自由录音首段的客户端文件ID",
        ),
    )
    op.create_check_constraint(
        "ck_t_memory_session_free_recording",
        "t_memory_session",
        "free_recording_client_file_id IS NULL OR "
        "(session_kind = 'regular' AND topic_id IS NULL "
        "AND visibility IS NOT NULL AND visibility = 'secret')",
    )
    op.create_index(
        "uq_t_memory_session_owner_free_recording",
        "t_memory_session",
        ["owner_user_id", "free_recording_client_file_id"],
        unique=True,
        postgresql_where=sa.text("free_recording_client_file_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_t_memory_session_owner_free_recording", table_name="t_memory_session")
    op.drop_constraint("ck_t_memory_session_free_recording", "t_memory_session", type_="check")
    op.drop_column("t_memory_session", "free_recording_client_file_id")
