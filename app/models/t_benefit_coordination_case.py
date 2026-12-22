"""预约失效后的运营协调事项，独立于权益核销。"""

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    text,
)

from app.models.base import AuditFields, Base


class BenefitCoordinationCase(AuditFields, Base):
    __tablename__ = "t_benefit_coordination_case"
    __table_args__ = (
        CheckConstraint(
            "status IN ('open', 'in_progress', 'resolved')", name="ck_benefit_coordination_status"
        ),
        CheckConstraint("version > 0", name="ck_benefit_coordination_version"),
        CheckConstraint(
            "(status = 'open' AND assignee_user_id IS NULL) OR "
            "(status IN ('in_progress', 'resolved') AND assignee_user_id IS NOT NULL)",
            name="ck_benefit_coordination_assignee",
        ),
        CheckConstraint(
            "(status = 'resolved' AND resolved_at IS NOT NULL AND resolution IS NOT NULL) OR "
            "(status <> 'resolved' AND resolved_at IS NULL AND resolution IS NULL)",
            name="ck_benefit_coordination_resolution",
        ),
        Index("idx_benefit_coordination_queue", "status", "assignee_user_id", "id"),
        Index("uq_benefit_coordination_booking_request", "booking_request_id", unique=True,
              postgresql_where=text("is_del = false")),
        {"comment": "地点或排班变化导致预约失效后的运营协调工单"},
    )

    id = Column(BigInteger, primary_key=True, comment="协调工单 ID")
    booking_request_id = Column(
        BigInteger, ForeignKey("t_benefit_booking_request.id", ondelete="RESTRICT"),
        nullable=False, comment="所属预约业务工单 ID",
    )
    service_order_id = Column(
        BigInteger,
        ForeignKey("t_benefit_service_order.id", ondelete="RESTRICT"),
        nullable=False,
        unique=True,
        comment="失效的原预约服务单 ID",
    )
    replacement_order_id = Column(
        BigInteger,
        ForeignKey("t_benefit_service_order.id", ondelete="RESTRICT"),
        unique=True,
        comment="当前关联的替代预约服务单 ID",
    )
    status = Column(
        String(20),
        nullable=False,
        server_default=text("'open'"),
        comment="open 待认领，in_progress 协调中，resolved 已结案",
    )
    assignee_user_id = Column(
        BigInteger,
        ForeignKey("t_user.id", ondelete="RESTRICT"),
        comment="负责协调的运营人员账号 ID",
    )
    version = Column(Integer, nullable=False, server_default=text("1"), comment="并发修改版本")
    resolution = Column(String(30), comment="结案结果：rebooked、declined、unable_to_arrange")
    resolution_note = Column(Text, comment="运营结案说明，仅运营可见")
    resolved_at = Column(DateTime(timezone=True), comment="结案时间")
