"""运营协调过程的追加式审计流水。"""

from sqlalchemy import BigInteger, Column, ForeignKey, Integer, String, Text, UniqueConstraint

from app.models.base import AuditFields, Base


class BenefitCoordinationEvent(AuditFields, Base):
    __tablename__ = "t_benefit_coordination_event"
    __table_args__ = (
        UniqueConstraint("case_id", "case_version", name="uq_benefit_coordination_event_version"),
        {"comment": "预约协调工单的处理记录"},
    )

    id = Column(BigInteger, primary_key=True, comment="协调流水 ID")
    case_id = Column(
        BigInteger,
        ForeignKey("t_benefit_coordination_case.id", ondelete="RESTRICT"),
        nullable=False,
        comment="所属协调工单 ID",
    )
    case_version = Column(Integer, nullable=False, comment="处理后的工单版本")
    action = Column(
        String(30), nullable=False, comment="创建、认领、转派、释放、备注、关联新单或结案"
    )
    assignee_user_id = Column(
        BigInteger, ForeignKey("t_user.id", ondelete="RESTRICT"), comment="处理后的负责运营人员 ID"
    )
    replacement_order_id = Column(
        BigInteger,
        ForeignKey("t_benefit_service_order.id", ondelete="RESTRICT"),
        comment="处理时关联的替代预约 ID",
    )
    service_order_id = Column(
        BigInteger, ForeignKey("t_benefit_service_order.id", ondelete="RESTRICT"),
        comment="处理时对应的失效预约 ID",
    )
    resolution = Column(String(30), comment="处理时的结案结果")
    note = Column(Text, comment="内部处理记录，仅运营可见")
