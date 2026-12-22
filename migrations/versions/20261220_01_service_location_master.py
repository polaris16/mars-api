"""Add the shared service-location master and link benefit grants to it."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "20261220_01"
down_revision = "20261213_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "t_service_location",
        sa.Column("id", sa.BigInteger(), nullable=False, comment="地点 ID"),
        sa.Column(
            "source_type",
            sa.String(length=20),
            nullable=False,
            comment="维护来源：operator 运营方，enterprise 企业",
        ),
        sa.Column(
            "enterprise_id",
            sa.BigInteger(),
            nullable=True,
            comment="企业维护地点所属企业 ID；运营方地点为空",
        ),
        sa.Column(
            "service_type",
            sa.String(length=30),
            nullable=False,
            comment="适用服务类型；青年伙伴线下服务为 benefit",
        ),
        sa.Column("name", sa.String(length=100), nullable=False, comment="地点展示名称"),
        sa.Column("area_code", sa.String(length=32), nullable=False, comment="地点覆盖区域编码"),
        sa.Column("time_zone", sa.String(length=64), nullable=False, comment="地点使用的 IANA 时区名称"),
        sa.Column("address_ciphertext", sa.LargeBinary(), nullable=False, comment="详细地址及到场说明密文"),
        sa.Column("crypto_key_version", sa.SmallInteger(), nullable=False, comment="地点加密密钥版本"),
        sa.Column(
            "is_open",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
            comment="地点是否开放预约",
        ),
        sa.Column(
            "weekly_opening_hours",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
            comment="每周循环开放时段，按地点当地时间配置",
        ),
        sa.Column(
            "holiday_opening_overrides",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
            comment="节假日及调休日期开放时段覆盖，按地点当地日期配置",
        ),
        sa.Column(
            "temporary_closures",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
            comment="指定日期临时闭店或临时缩短开放时段",
        ),
        sa.Column("sort_order", sa.Integer(), server_default=sa.text("0"), nullable=False, comment="默认展示顺序"),
        sa.Column("created_by", sa.BigInteger(), nullable=True, comment="创建人 ID"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
            comment="创建时间",
        ),
        sa.Column("updated_by", sa.BigInteger(), nullable=True, comment="更新人 ID"),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
            comment="更新时间",
        ),
        sa.Column(
            "is_del", sa.Boolean(), server_default=sa.text("false"), nullable=False, comment="是否软删除"
        ),
        sa.CheckConstraint(
            "source_type IN ('operator', 'enterprise')", name="ck_service_location_source_type"
        ),
        sa.CheckConstraint(
            "source_type <> 'enterprise' OR enterprise_id IS NOT NULL",
            name="ck_service_location_enterprise_owner",
        ),
        sa.CheckConstraint("crypto_key_version > 0", name="ck_service_location_key_version"),
        sa.ForeignKeyConstraint(
            ["enterprise_id"], ["t_enterprise.id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
        comment="供各类线下服务复用的地点总表",
    )
    op.create_index(
        "idx_service_location_service_open_area",
        "t_service_location",
        ["service_type", "is_open", "area_code"],
        unique=False,
    )
    op.create_index(
        "idx_service_location_enterprise",
        "t_service_location",
        ["enterprise_id", "service_type", "id"],
        unique=False,
    )

    op.add_column(
        "t_benefit_grant_service_location",
        sa.Column("location_id", sa.BigInteger(), nullable=True, comment="关联的通用服务地点总表 ID"),
    )
    # 旧表没有地点所有者信息；其管理入口按权益发放链路归属企业，因此按企业地点迁移。
    # 一条旧关联记录对应一条新主表记录，不按地址或名称推断合并。
    op.execute(
        sa.text(
            """
            INSERT INTO t_service_location (
                id, source_type, enterprise_id, service_type, name, area_code, time_zone,
                address_ciphertext, crypto_key_version, is_open, created_by, created_at,
                updated_by, updated_at, is_del
            )
            SELECT old_location.id, 'enterprise', purchase.enterprise_id, 'benefit',
                   old_location.name, old_location.area_code, old_location.time_zone,
                   old_location.address_ciphertext, old_location.crypto_key_version, true,
                   old_location.created_by, old_location.created_at, old_location.updated_by,
                   old_location.updated_at, old_location.is_del
            FROM t_benefit_grant_service_location AS old_location
            JOIN t_benefit_grant AS grant_record ON grant_record.id = old_location.grant_id
            JOIN t_benefit_issue_request AS issue_request
              ON issue_request.id = grant_record.issue_request_id
            JOIN t_benefit_purchase_batch AS purchase
              ON purchase.id = issue_request.purchase_batch_id
            """
        )
    )
    op.execute(
        "UPDATE t_benefit_grant_service_location SET location_id = id WHERE location_id IS NULL"
    )
    op.execute(
        """
        SELECT setval(
            pg_get_serial_sequence('t_service_location', 'id'),
            COALESCE(MAX(id), 1),
            MAX(id) IS NOT NULL
        ) FROM t_service_location
        """
    )
    op.create_foreign_key(
        "fk_benefit_grant_location_master",
        "t_benefit_grant_service_location",
        "t_service_location",
        ["location_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.alter_column("t_benefit_grant_service_location", "location_id", nullable=False)


def downgrade() -> None:
    op.alter_column("t_benefit_grant_service_location", "location_id", nullable=True)
    op.drop_constraint(
        "fk_benefit_grant_location_master", "t_benefit_grant_service_location", type_="foreignkey"
    )
    op.drop_column("t_benefit_grant_service_location", "location_id")
    op.drop_index("idx_service_location_enterprise", table_name="t_service_location")
    op.drop_index("idx_service_location_service_open_area", table_name="t_service_location")
    op.drop_table("t_service_location")
