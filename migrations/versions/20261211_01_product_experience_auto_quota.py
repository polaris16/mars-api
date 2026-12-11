"""Add automatic billing to product experience rounds."""

import sqlalchemy as sa
from alembic import op

revision = "20261211_01"
down_revision = "20261210_03"
branch_labels = None
depends_on = None

TABLE = "t_product_experience_round"
OPEN_INDEX = "uq_product_experience_round_open"


def upgrade() -> None:
    op.add_column(
        TABLE,
        sa.Column(
            "billing_mode", sa.String(12), nullable=False, server_default="confirm",
            comment="扣次方式：confirm 确认作品时扣次，automatic 成功次数达标后自动扣次",
        ),
    )
    op.create_check_constraint(
        "ck_product_round_billing_mode", TABLE, "billing_mode IN ('confirm', 'automatic')"
    )
    op.drop_index(OPEN_INDEX, table_name=TABLE)
    op.create_index(
        OPEN_INDEX, TABLE, ["balance_id", "billing_mode"], unique=True,
        postgresql_where=sa.text("status = 'open'"),
    )
    op.create_index(
        "uq_product_round_automatic_owner", TABLE, ["owner_user_id"], unique=True,
        postgresql_where=sa.text("status = 'open' AND billing_mode = 'automatic'"),
    )


def downgrade() -> None:
    # 回退时释放在途轮次的权益，保留历史成图与已核销流水。
    op.execute(
        """
        UPDATE t_benefit_balance AS balance
        SET reserved_count = balance.reserved_count - 1, updated_at = CURRENT_TIMESTAMP
        FROM t_product_experience_round AS round
        WHERE round.balance_id = balance.id
          AND round.billing_mode = 'automatic' AND round.status = 'open'
        """
    )
    op.execute(
        """
        UPDATE t_product_experience_preview AS preview
        SET status = 'cancelled', finished_at = CURRENT_TIMESTAMP,
            updated_at = CURRENT_TIMESTAMP, next_attempt_at = NULL,
            lease_token = NULL, lease_until = NULL, error_code = 'round_closed'
        FROM t_product_experience_round AS round
        WHERE preview.round_id = round.id AND round.billing_mode = 'automatic'
          AND round.status = 'open' AND preview.status IN ('queued', 'processing')
        """
    )
    op.execute(
        """
        UPDATE t_product_experience_round
        SET status = 'expired', closed_at = CURRENT_TIMESTAMP,
            updated_at = CURRENT_TIMESTAMP, preview_reserved = 0
        WHERE billing_mode = 'automatic' AND status = 'open'
        """
    )
    op.drop_index("uq_product_round_automatic_owner", table_name=TABLE)
    op.drop_index(OPEN_INDEX, table_name=TABLE)
    op.create_index(
        OPEN_INDEX, TABLE, ["balance_id"], unique=True,
        postgresql_where=sa.text("status = 'open'"),
    )
    op.drop_constraint("ck_product_round_billing_mode", TABLE, type_="check")
    op.drop_column(TABLE, "billing_mode")
