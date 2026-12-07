"""Store stable display icon URLs in the existing icon_key columns."""

import sqlalchemy as sa
from alembic import op

revision = "20261207_02"
down_revision = "20261207_01"
branch_labels = None
depends_on = None

ICONS = (
    ("t_topic", False, "前端图标标识", "话题展示图标地址，Mock 可用本地图标编码"),
    ("t_benefit_package_item", True, "权益卡片图标映射标识", "权益展示图标地址，Mock 可用本地图标编码"),
)


def upgrade() -> None:
    for table, nullable, previous_comment, comment in ICONS:
        op.alter_column(table, "icon_key", existing_type=sa.String(50), type_=sa.String(500),
                        existing_nullable=nullable, existing_comment=previous_comment, comment=comment)


def downgrade() -> None:
    # PostgreSQL 隐式窄化在有超长图标地址时失败，保留原值。
    for table, nullable, comment, previous_comment in reversed(ICONS):
        op.alter_column(table, "icon_key", existing_type=sa.String(500), type_=sa.String(50),
                        existing_nullable=nullable, existing_comment=previous_comment, comment=comment)
