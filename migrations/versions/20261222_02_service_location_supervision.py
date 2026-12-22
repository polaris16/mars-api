"""Add an independent platform supervision switch to service locations."""

from alembic import op
import sqlalchemy as sa


revision = "20261222_02"
down_revision = "20261222_01"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("t_service_location", sa.Column(
        "platform_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true"),
        comment="平台是否允许地点开展服务",
    ))
    op.add_column("t_service_location", sa.Column(
        "supervision_reason", sa.String(1000), comment="最近一次平台监管处置原因",
    ))
    op.add_column("t_service_location", sa.Column(
        "supervision_updated_at", sa.DateTime(timezone=True), comment="最近一次平台监管处置时间",
    ))
    op.add_column("t_service_location", sa.Column(
        "supervision_updated_by", sa.BigInteger(), comment="最近一次监管处置的运营人员 ID",
    ))
    op.create_foreign_key(
        None, "t_service_location", "t_user", ["supervision_updated_by"], ["id"], ondelete="RESTRICT",
    )
    op.create_check_constraint(
        "ck_service_location_platform_open", "t_service_location", "platform_enabled OR NOT is_open",
    )


def downgrade():
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM t_service_location WHERE NOT platform_enabled OR supervision_updated_at IS NOT NULL)
        THEN RAISE EXCEPTION 'Location supervision records must be preserved'; END IF;
    END $$""")
    op.drop_constraint("ck_service_location_platform_open", "t_service_location", type_="check")
    op.drop_column("t_service_location", "supervision_updated_by")
    op.drop_column("t_service_location", "supervision_updated_at")
    op.drop_column("t_service_location", "supervision_reason")
    op.drop_column("t_service_location", "platform_enabled")
