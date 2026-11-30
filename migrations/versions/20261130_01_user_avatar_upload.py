"""[新增] 绑定用户头像媒体和随机读取地址。"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "20261130_01"
down_revision = "20261129_01"
branch_labels = None
depends_on = None


def _media_constraints(avatar: bool) -> None:
    partner = "'partner_photo', 'partner_identity'"
    image = partner + (", 'user_avatar'" if avatar else "")
    for name in ("ck_t_media_asset_purpose", "ck_t_media_asset_partner_image"):
        op.drop_constraint(name, "t_media_asset", type_="check")
    op.create_check_constraint(
        "ck_t_media_asset_purpose",
        "t_media_asset",
        "purpose IN ('recording', 'source', 'attachment', 'product_reference', "
        f"'experience_source', 'experience_generated', {image})",
    )
    op.create_check_constraint(
        "ck_t_media_asset_partner_image",
        "t_media_asset",
        f"purpose NOT IN ({image}) OR media_type = 'image'",
    )


def upgrade() -> None:
    _media_constraints(True)
    op.add_column(
        "t_user",
        sa.Column(
            "avatar_asset_id",
            sa.BigInteger(),
            comment="当前用户头像关联的媒体对象ID",
        ),
    )
    op.add_column(
        "t_user",
        sa.Column(
            "avatar_handle",
            UUID(as_uuid=True),
            comment="当前头像的随机读取标识",
        ),
    )
    op.create_foreign_key(
        "fk_t_user_avatar_asset",
        "t_user",
        "t_media_asset",
        ["avatar_asset_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("uq_t_user_avatar_handle", "t_user", ["avatar_handle"], unique=True)


def downgrade() -> None:
    # 有头像对象时旧用途约束会阻止回退，数据库事务保留新字段与绑定。
    _media_constraints(False)
    op.drop_index("uq_t_user_avatar_handle", table_name="t_user")
    op.drop_constraint("fk_t_user_avatar_asset", "t_user", type_="foreignkey")
    op.drop_column("t_user", "avatar_handle")
    op.drop_column("t_user", "avatar_asset_id")
