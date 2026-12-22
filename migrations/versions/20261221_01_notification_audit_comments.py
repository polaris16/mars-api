"""Align notification audit column comments with the shared audit model."""

from alembic import op
import sqlalchemy as sa

revision = "20261221_01"
down_revision = "20261220_02"
branch_labels = None
depends_on = None


AUDIT_COLUMNS = (
    ("created_by", sa.BigInteger(), "创建人 ID"),
    ("created_at", sa.DateTime(timezone=True), "创建时间"),
    ("updated_by", sa.BigInteger(), "更新人 ID"),
    ("updated_at", sa.DateTime(timezone=True), "更新时间"),
    ("is_del", sa.Boolean(), "是否软删除"),
)


def upgrade() -> None:
    for name, column_type, comment in AUDIT_COLUMNS:
        op.alter_column("t_user_notification", name, existing_type=column_type, comment=comment)


def downgrade() -> None:
    for name, column_type, comment in AUDIT_COLUMNS:
        op.alter_column(
            "t_user_notification", name, existing_type=column_type, existing_comment=comment, comment=None
        )
