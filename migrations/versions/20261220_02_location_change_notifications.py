"""Allow owners to disable locations and persist workflow notifications."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "20261220_02"
down_revision = "20261220_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "t_service_location",
        sa.Column(
            "owner_enabled",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
            comment="地点维护方是否主动启用；权益生命周期另计算 is_open",
        ),
    )
    op.create_table(
        "t_user_notification",
        sa.Column("id", sa.BigInteger(), nullable=False, comment="站内通知 ID"),
        sa.Column("user_id", sa.BigInteger(), nullable=False, comment="收件用户 ID"),
        sa.Column("event_key", sa.String(length=160), nullable=False, comment="业务事件去重键"),
        sa.Column("notification_type", sa.String(length=40), nullable=False, comment="通知类型"),
        sa.Column("title", sa.String(length=160), nullable=False, comment="通知标题"),
        sa.Column("body", sa.Text(), nullable=False, comment="通知内容"),
        sa.Column(
            "payload",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
            comment="业务跳转及事件信息",
        ),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True, comment="已读时间"),
        sa.Column("created_by", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_by", sa.BigInteger(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("is_del", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["t_user.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "event_key", name="uq_user_notification_event"),
        comment="用户站内通知及业务事件收件箱",
    )
    op.create_index(
        "idx_user_notification_inbox", "t_user_notification", ["user_id", "read_at", "id"]
    )


def downgrade() -> None:
    op.drop_index("idx_user_notification_inbox", table_name="t_user_notification")
    op.drop_table("t_user_notification")
    op.drop_column("t_service_location", "owner_enabled")
