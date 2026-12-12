"""Add an optional display price to product versions."""

import sqlalchemy as sa
from alembic import op

revision = "20261212_01"
down_revision = "20261211_01"
branch_labels = None
depends_on = None

TABLE = "t_product_version"
PRICE_CHECK = "ck_product_version_price_minor"


def upgrade() -> None:
    op.add_column(
        TABLE,
        sa.Column(
            "price_minor",
            sa.BigInteger(),
            nullable=True,
            comment="商品展示价格，单位为人民币分，空值表示未定价",
        ),
    )
    op.create_check_constraint(PRICE_CHECK, TABLE, "price_minor >= 0")


def downgrade() -> None:
    op.drop_constraint(PRICE_CHECK, TABLE, type_="check")
    op.drop_column(TABLE, "price_minor")
