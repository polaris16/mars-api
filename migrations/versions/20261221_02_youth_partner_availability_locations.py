"""Associate each published partner time window with selected master locations."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261221_02"
down_revision = "20261221_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("t_youth_partner_availability", sa.Column(
        "locations_explicit", sa.Boolean(), nullable=False, server_default=sa.text("false"),
        comment="是否显式选择地点；历史排班未选择时仍按服务区域匹配",
    ))
    op.create_table(
        "t_youth_partner_availability_location",
        sa.Column("availability_id", sa.BigInteger(), nullable=False, comment="伙伴开放时段 ID"),
        sa.Column("service_location_id", sa.BigInteger(), nullable=False, comment="通用服务地点主表 ID"),
        sa.Column("created_by", sa.BigInteger(), comment="创建人 ID"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP"), comment="创建时间"),
        sa.Column("updated_by", sa.BigInteger(), comment="更新人 ID"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP"), comment="更新时间"),
        sa.Column("is_del", sa.Boolean(), nullable=False, server_default=sa.text("false"), comment="是否软删除"),
        sa.PrimaryKeyConstraint("availability_id", "service_location_id"),
        sa.ForeignKeyConstraint(["availability_id"], ["t_youth_partner_availability.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["service_location_id"], ["t_service_location.id"], ondelete="RESTRICT"),
        comment="青年伙伴开放时段与候选服务地点的关联",
    )
    op.create_index("idx_youth_availability_location_master", "t_youth_partner_availability_location", ["service_location_id"])
    op.alter_column("t_youth_partner_availability_template", "windows", existing_type=JSONB(),
                    comment="模板开放区间，起止为当地午夜起的分钟数，并保存候选服务地点主表 ID")


def downgrade() -> None:
    # 保留已有显式地点选择，避免回退后意外扩大预约权限。
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM t_youth_partner_availability WHERE locations_explicit)
           OR EXISTS (SELECT 1 FROM t_youth_partner_availability_template t,
               jsonb_array_elements(t.windows) w WHERE w ? 'service_location_ids')
        THEN RAISE EXCEPTION 'Explicit youth partner location selections must be preserved';
        END IF;
    END $$""")
    op.drop_index("idx_youth_availability_location_master", table_name="t_youth_partner_availability_location")
    op.drop_table("t_youth_partner_availability_location")
    op.drop_column("t_youth_partner_availability", "locations_explicit")
    op.alter_column("t_youth_partner_availability_template", "windows", existing_type=JSONB(),
                    comment="模板开放区间，起止为当地午夜起的分钟数")
