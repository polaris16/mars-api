"""Separate stable appointment requests from individual service orders."""

from alembic import op
import sqlalchemy as sa

revision = "20261222_01"
down_revision = "20261221_03"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "t_benefit_booking_request",
        sa.Column("id", sa.BigInteger(), primary_key=True, comment="预约业务工单 ID"),
        sa.Column("requested_by_user_id", sa.BigInteger(), sa.ForeignKey("t_user.id", ondelete="RESTRICT"),
                  nullable=False, comment="预约需求发起用户 ID"),
        sa.Column("service_id", sa.BigInteger(), sa.ForeignKey("t_benefit_service.id", ondelete="RESTRICT"),
                  nullable=False, comment="标准服务主档 ID，可使用对应不同有效权益版本"),
        sa.Column("status", sa.String(24), nullable=False, comment="预约需求当前总体状态"),
        sa.Column("created_by", sa.BigInteger(), comment="创建人 ID"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP"), comment="创建时间"),
        sa.Column("updated_by", sa.BigInteger(), comment="更新人 ID"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP"), comment="更新时间"),
        sa.Column("is_del", sa.Boolean(), nullable=False, server_default=sa.text("false"), comment="是否软删除"),
        sa.CheckConstraint("status IN ('requested', 'pending_confirmation', 'confirmed', 'reschedule_required', "
                           "'in_service', 'completed', 'cancelled', 'failed')", name="ck_benefit_booking_request_status"),
        comment="线下服务预约业务工单，一次需求可包含多次预约尝试",
    )
    op.create_index("idx_benefit_booking_request_user", "t_benefit_booking_request", ["requested_by_user_id", "id"])
    op.add_column("t_benefit_service_order", sa.Column(
        "booking_request_id", sa.BigInteger(), comment="所属预约业务工单 ID；线上服务为空"))
    op.add_column("t_benefit_coordination_case", sa.Column(
        "booking_request_id", sa.BigInteger(), comment="所属预约业务工单 ID"))
    op.add_column("t_benefit_coordination_event", sa.Column(
        "service_order_id", sa.BigInteger(), sa.ForeignKey("t_benefit_service_order.id", ondelete="RESTRICT"),
        comment="处理时对应的失效预约 ID"))
    op.add_column("t_benefit_coordination_event", sa.Column(
        "resolution", sa.String(30), comment="处理时的结案结果"))
    op.execute("""UPDATE t_benefit_coordination_event e SET service_order_id=c.service_order_id,
        resolution=CASE WHEN e.action='resolve' THEN c.resolution ELSE NULL END
        FROM t_benefit_coordination_case c WHERE e.case_id=c.id""")
    # 将历史改约引用和人工关联的替代订单归入同一业务工单；线上体验订单不参与。
    op.execute("""CREATE TEMP TABLE mars_booking_request_map ON COMMIT DROP AS
        WITH RECURSIVE appointments AS (
            SELECT o.id, o.requested_by_user_id, v.service_id, o.request_data
            FROM t_benefit_service_order o
            JOIN t_benefit_balance b ON b.id=o.balance_id
            JOIN t_benefit_package_item i ON i.id=b.package_item_id
            JOIN t_benefit_service_version v ON v.id=i.service_version_id
            WHERE v.fulfillment_mode='appointment'
        ), links AS (
            SELECT child.id AS a, parent.id AS b FROM appointments child
            JOIN appointments parent ON child.request_data->>'reschedule_of_order_id'=parent.id::text
            UNION
            SELECT service_order_id, replacement_order_id FROM t_benefit_coordination_case
            WHERE replacement_order_id IS NOT NULL
        ), edges AS (
            SELECT a,b FROM links UNION SELECT b,a FROM links
        ), walk(origin,node) AS (
            SELECT id,id FROM appointments
            UNION
            SELECT w.origin,e.b FROM walk w JOIN edges e ON e.a=w.node
        )
        SELECT a.id AS order_id, min(w.origin) AS request_id, a.requested_by_user_id,a.service_id
        FROM appointments a JOIN walk w ON w.node=a.id
        GROUP BY a.id,a.requested_by_user_id,a.service_id""")
    # 既有多笔有效订单需要运营先确认处理，迁移不能自行取消已存在的预约。
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM mars_booking_request_map GROUP BY request_id
            HAVING count(DISTINCT requested_by_user_id)>1 OR count(DISTINCT service_id)>1)
        OR EXISTS (SELECT 1 FROM mars_booking_request_map m JOIN t_benefit_service_order o ON o.id=m.order_id
            WHERE NOT o.is_del AND o.status<>'cancelled' GROUP BY request_id HAVING count(*)>1)
        OR EXISTS (SELECT 1 FROM mars_booking_request_map m JOIN t_benefit_service_order o ON o.id=m.order_id
            WHERE NOT o.is_del AND o.status<>'cancelled' AND EXISTS (
                SELECT 1 FROM mars_booking_request_map n JOIN t_benefit_service_order p ON p.id=n.order_id
                WHERE n.request_id=m.request_id AND p.id>o.id AND NOT p.is_del))
        THEN RAISE EXCEPTION 'Conflicting historical appointment chains require reconciliation'; END IF;
    END $$""")
    op.execute("""INSERT INTO t_benefit_booking_request(id,requested_by_user_id,service_id,status,created_at,updated_at)
        SELECT DISTINCT ON (m.request_id) m.request_id,m.requested_by_user_id,m.service_id,
            CASE
                WHEN o.status='reserved' AND y.service_order_id IS NOT NULL AND y.confirmed_at IS NULL
                    THEN 'pending_confirmation'
                WHEN o.status='reserved' THEN 'confirmed'
                WHEN o.status='in_progress' THEN 'in_service'
                WHEN o.status='cancelled' AND o.request_data->>'booking_outcome'
                    IN ('reschedule_required','rejected','confirmation_expired','no_show')
                    THEN 'reschedule_required'
                ELSE o.status END,
            first_o.created_at,o.updated_at
        FROM mars_booking_request_map m JOIN t_benefit_service_order o ON o.id=m.order_id
        JOIN t_benefit_service_order first_o ON first_o.id=m.request_id
        LEFT JOIN t_youth_partner_booking y ON y.service_order_id=o.id
        ORDER BY m.request_id, (NOT o.is_del AND o.status<>'cancelled') DESC,o.id DESC""")
    op.execute("""SELECT setval(pg_get_serial_sequence('t_benefit_booking_request','id'),
        COALESCE((SELECT max(id) FROM t_benefit_booking_request),1),
        EXISTS(SELECT 1 FROM t_benefit_booking_request))""")
    op.execute("""UPDATE t_benefit_service_order o SET booking_request_id=m.request_id
        FROM mars_booking_request_map m WHERE o.id=m.order_id""")
    op.execute("""UPDATE t_benefit_coordination_case c SET booking_request_id=m.request_id
        FROM mars_booking_request_map m WHERE c.service_order_id=m.order_id""")
    # 历史重复协调事项保留原始记录及流水，最新事项作为当前工单。
    op.execute("""CREATE TEMP TABLE mars_coordination_keeper ON COMMIT DROP AS
        SELECT booking_request_id,max(id) AS case_id FROM t_benefit_coordination_case
        WHERE NOT is_del GROUP BY booking_request_id""")
    op.execute("""UPDATE t_benefit_coordination_case c SET is_del=true
        FROM mars_coordination_keeper k WHERE c.booking_request_id=k.booking_request_id AND c.id<>k.case_id""")
    op.execute("""UPDATE t_benefit_service_order o SET request_data=o.request_data ||
        jsonb_build_object('coordination_case_id',k.case_id)
        FROM mars_coordination_keeper k WHERE o.booking_request_id=k.booking_request_id
        AND o.request_data ? 'coordination_case_id'""")
    op.execute("""UPDATE t_user_notification n SET payload=n.payload ||
        jsonb_build_object('coordination_case_id',k.case_id,'booking_request_id',k.booking_request_id)
        FROM t_benefit_coordination_case c JOIN mars_coordination_keeper k
        ON c.booking_request_id=k.booking_request_id
        WHERE n.payload->>'coordination_case_id'=c.id::text""")
    op.execute("""UPDATE t_benefit_booking_request r SET status='cancelled'
        FROM t_benefit_coordination_case c WHERE c.booking_request_id=r.id AND NOT c.is_del
        AND c.status='resolved' AND c.resolution IN ('declined','unable_to_arrange')
        AND r.status='reschedule_required'""")
    op.alter_column("t_benefit_coordination_case", "booking_request_id", existing_type=sa.BigInteger(), nullable=False)
    op.create_foreign_key(None, "t_benefit_service_order", "t_benefit_booking_request", ["booking_request_id"], ["id"], ondelete="RESTRICT")
    op.create_foreign_key(None, "t_benefit_coordination_case", "t_benefit_booking_request", ["booking_request_id"], ["id"], ondelete="RESTRICT")
    op.create_index("idx_benefit_order_booking_request", "t_benefit_service_order", ["booking_request_id", "id"])
    op.create_index("uq_benefit_order_booking_request_active", "t_benefit_service_order", ["booking_request_id"],
                    unique=True, postgresql_where=sa.text("booking_request_id IS NOT NULL AND is_del = false AND status <> 'cancelled'"))
    op.create_index("uq_benefit_coordination_booking_request", "t_benefit_coordination_case", ["booking_request_id"],
                    unique=True, postgresql_where=sa.text("is_del = false"))


def downgrade():
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM t_benefit_service_order WHERE booking_request_id IS NOT NULL
            GROUP BY booking_request_id HAVING count(*)>1)
        THEN RAISE EXCEPTION 'Appointment attempt history must be preserved'; END IF; END $$""")
    op.execute("UPDATE t_user_notification SET payload=payload-'booking_request_id' WHERE payload ? 'booking_request_id'")
    op.drop_index("uq_benefit_coordination_booking_request", table_name="t_benefit_coordination_case")
    op.drop_index("uq_benefit_order_booking_request_active", table_name="t_benefit_service_order")
    op.drop_index("idx_benefit_order_booking_request", table_name="t_benefit_service_order")
    op.drop_column("t_benefit_coordination_case", "booking_request_id")
    op.drop_column("t_benefit_service_order", "booking_request_id")
    op.drop_column("t_benefit_coordination_event", "service_order_id")
    op.drop_column("t_benefit_coordination_event", "resolution")
    op.drop_index("idx_benefit_booking_request_user", table_name="t_benefit_booking_request")
    op.drop_table("t_benefit_booking_request")
