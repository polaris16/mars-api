"""Persist rescheduling coordination cases, audit history and push delivery state."""

from alembic import op
import sqlalchemy as sa


revision = "20261221_03"
down_revision = "20261221_02"
branch_labels = None
depends_on = None


def audit():
    return [
        sa.Column("created_by", sa.BigInteger(), comment="创建人 ID"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP"), comment="创建时间"),
        sa.Column("updated_by", sa.BigInteger(), comment="更新人 ID"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP"), comment="更新时间"),
        sa.Column("is_del", sa.Boolean(), nullable=False, server_default=sa.text("false"), comment="是否软删除"),
    ]


def upgrade():
    op.create_table(
        "t_benefit_coordination_case",
        sa.Column("id", sa.BigInteger(), primary_key=True, comment="协调工单 ID"),
        sa.Column("service_order_id", sa.BigInteger(), sa.ForeignKey("t_benefit_service_order.id", ondelete="RESTRICT"),
                  nullable=False, unique=True, comment="失效的原预约服务单 ID"),
        sa.Column("replacement_order_id", sa.BigInteger(), sa.ForeignKey("t_benefit_service_order.id", ondelete="RESTRICT"),
                  unique=True, comment="当前关联的替代预约服务单 ID"),
        sa.Column("status", sa.String(20), nullable=False, server_default=sa.text("'open'"),
                  comment="open 待认领，in_progress 协调中，resolved 已结案"),
        sa.Column("assignee_user_id", sa.BigInteger(), sa.ForeignKey("t_user.id", ondelete="RESTRICT"), comment="负责协调的运营人员账号 ID"),
        sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1"), comment="并发修改版本"),
        sa.Column("resolution", sa.String(30), comment="结案结果：rebooked、declined、unable_to_arrange"),
        sa.Column("resolution_note", sa.Text(), comment="运营结案说明，仅运营可见"),
        sa.Column("resolved_at", sa.DateTime(timezone=True), comment="结案时间"),
        *audit(),
        sa.CheckConstraint("status IN ('open', 'in_progress', 'resolved')", name="ck_benefit_coordination_status"),
        sa.CheckConstraint("version > 0", name="ck_benefit_coordination_version"),
        sa.CheckConstraint("(status = 'open' AND assignee_user_id IS NULL) OR (status IN ('in_progress', 'resolved') AND assignee_user_id IS NOT NULL)", name="ck_benefit_coordination_assignee"),
        sa.CheckConstraint("(status = 'resolved' AND resolved_at IS NOT NULL AND resolution IS NOT NULL) OR (status <> 'resolved' AND resolved_at IS NULL AND resolution IS NULL)", name="ck_benefit_coordination_resolution"),
        comment="地点或排班变化导致预约失效后的运营协调工单",
    )
    op.create_index("idx_benefit_coordination_queue", "t_benefit_coordination_case", ["status", "assignee_user_id", "id"])
    op.create_table(
        "t_benefit_coordination_event",
        sa.Column("id", sa.BigInteger(), primary_key=True, comment="协调流水 ID"),
        sa.Column("case_id", sa.BigInteger(), sa.ForeignKey("t_benefit_coordination_case.id", ondelete="RESTRICT"), nullable=False, comment="所属协调工单 ID"),
        sa.Column("case_version", sa.Integer(), nullable=False, comment="处理后的工单版本"),
        sa.Column("action", sa.String(30), nullable=False, comment="创建、认领、转派、释放、备注、关联新单或结案"),
        sa.Column("assignee_user_id", sa.BigInteger(), sa.ForeignKey("t_user.id", ondelete="RESTRICT"), comment="处理后的负责运营人员 ID"),
        sa.Column("replacement_order_id", sa.BigInteger(), sa.ForeignKey("t_benefit_service_order.id", ondelete="RESTRICT"), comment="处理时关联的替代预约 ID"),
        sa.Column("note", sa.Text(), comment="内部处理记录，仅运营可见"),
        *audit(),
        sa.UniqueConstraint("case_id", "case_version", name="uq_benefit_coordination_event_version"),
        comment="预约协调工单的处理记录",
    )
    # 既有失效订单补齐工单，不重新取消订单、扣减权益或重复通知。
    op.execute("""INSERT INTO t_benefit_coordination_case(service_order_id, created_at)
        SELECT id, finished_at FROM t_benefit_service_order
        WHERE NOT is_del AND status = 'cancelled' AND request_data->>'booking_outcome' = 'reschedule_required'""")
    op.execute("""INSERT INTO t_benefit_coordination_event(case_id, case_version, action, created_at)
        SELECT id, 1, 'create', created_at FROM t_benefit_coordination_case""")
    op.execute("""UPDATE t_benefit_service_order o
        SET request_data = o.request_data || jsonb_build_object('coordination_case_id', c.id)
        FROM t_benefit_coordination_case c WHERE o.id = c.service_order_id""")
    op.execute("""UPDATE t_user_notification n
        SET payload = n.payload || jsonb_build_object('coordination_case_id', c.id)
        FROM t_benefit_coordination_case c
        WHERE n.notification_type = 'service_reschedule_required'
        AND n.payload->>'service_order_id' = c.service_order_id::text""")
    table = "t_user_notification"
    for column in (
        sa.Column("push_status", sa.String(16), nullable=False, server_default=sa.text("'skipped'"), comment="推送状态：skipped 未启用，pending 待发送，sending 发送中，accepted 网关受理，failed 失败"),
        sa.Column("push_attempt_count", sa.Integer(), nullable=False, server_default=sa.text("0"), comment="推送尝试次数"),
        sa.Column("push_next_attempt_at", sa.DateTime(timezone=True), comment="下次推送处理时间"),
        sa.Column("push_lease_token", sa.Uuid(), comment="推送 Worker 租约标识"),
        sa.Column("push_lease_until", sa.DateTime(timezone=True), comment="推送租约到期时刻"),
        sa.Column("push_sent_at", sa.DateTime(timezone=True), comment="推送网关受理时间"),
        sa.Column("push_error", sa.String(80), comment="最近一次推送失败类别，不保存密钥或请求正文"),
    ):
        op.add_column(table, column)
    op.create_check_constraint("ck_user_notification_push_status", table, "push_status IN ('skipped', 'pending', 'sending', 'accepted', 'failed')")
    op.create_check_constraint("ck_user_notification_push_attempts", table, "push_attempt_count >= 0")
    op.create_check_constraint("ck_user_notification_push_lease", table, "(push_lease_token IS NULL) = (push_lease_until IS NULL) AND (push_status = 'sending') = (push_lease_token IS NOT NULL)")
    op.create_index("idx_user_notification_push_queue", table, ["push_status", "push_next_attempt_at", "id"],
                    postgresql_where=sa.text("is_del = false AND push_status IN ('pending', 'sending')"))


def downgrade():
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM t_benefit_coordination_case WHERE version > 1)
           OR EXISTS (SELECT 1 FROM t_user_notification WHERE push_status <> 'skipped')
        THEN RAISE EXCEPTION 'Coordination and push delivery history must be preserved';
        END IF;
    END $$""")
    op.execute("UPDATE t_benefit_service_order SET request_data = request_data - 'coordination_case_id' WHERE request_data ? 'coordination_case_id'")
    op.execute("UPDATE t_user_notification SET payload = payload - 'coordination_case_id' WHERE payload ? 'coordination_case_id'")
    table = "t_user_notification"
    op.drop_index("idx_user_notification_push_queue", table_name=table)
    for name in ("ck_user_notification_push_lease", "ck_user_notification_push_attempts", "ck_user_notification_push_status"):
        op.drop_constraint(name, table, type_="check")
    for name in ("push_error", "push_sent_at", "push_lease_until", "push_lease_token", "push_next_attempt_at", "push_attempt_count", "push_status"):
        op.drop_column(table, name)
    op.drop_table("t_benefit_coordination_event")
    op.drop_index("idx_benefit_coordination_queue", table_name="t_benefit_coordination_case")
    op.drop_table("t_benefit_coordination_case")
