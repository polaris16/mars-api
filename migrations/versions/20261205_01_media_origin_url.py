"""Record stable OSS origin URLs for media assets.

Revision ID: 20261205_01
Revises: 20261204_02
"""

import sqlalchemy as sa
from alembic import op

revision = "20261205_01"
down_revision = "20261204_02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "t_media_asset",
        sa.Column(
            "origin_url",
            sa.String(2048),
            nullable=True,
            comment="OSS 的 HTTPS 源站地址，不含查询参数、签名或凭证",
        ),
    )


def downgrade() -> None:
    op.drop_column("t_media_asset", "origin_url")
