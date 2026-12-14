"""Close remaining legacy product experience rounds and release held credits."""

from alembic import op

revision = "20261213_01"
down_revision = "20261212_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 开放的旧自动轮次各持有一次权益占用。已结算轮次不参与回收。
    op.execute("""
        UPDATE t_benefit_balance AS balance
        SET reserved_count = balance.reserved_count - pending.held, updated_at = CURRENT_TIMESTAMP
        FROM (
            SELECT balance_id, COUNT(*) AS held
            FROM t_product_experience_round
            WHERE billing_mode = 'automatic' AND status = 'open'
            GROUP BY balance_id
        ) AS pending
        WHERE balance.id = pending.balance_id
    """)
    op.execute("""
        UPDATE t_product_experience_preview AS preview
        SET status = 'cancelled', finished_at = CURRENT_TIMESTAMP,
            updated_at = CURRENT_TIMESTAMP, next_attempt_at = NULL,
            lease_token = NULL, lease_until = NULL, error_code = 'round_closed'
        FROM t_product_experience_round AS round
        WHERE preview.round_id = round.id AND round.status = 'open'
          AND preview.status IN ('queued', 'processing')
    """)
    op.execute("""
        UPDATE t_product_experience_round
        SET status = 'expired', closed_at = CURRENT_TIMESTAMP,
            updated_at = CURRENT_TIMESTAMP, preview_reserved = 0
        WHERE status = 'open'
    """)


def downgrade() -> None:
    # 已取消的生成任务和已返还的权益不恢复，表结构未变化。
    pass
