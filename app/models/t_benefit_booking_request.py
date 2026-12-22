"""一次线下服务需求的稳定预约业务工单。"""

from sqlalchemy import BigInteger, CheckConstraint, Column, ForeignKey, Index, String, text

from app.models.base import AuditFields, Base


class BenefitBookingRequest(AuditFields, Base):
    __tablename__ = "t_benefit_booking_request"
    __table_args__ = (
        CheckConstraint(
            "status IN ('requested', 'pending_confirmation', 'confirmed', 'reschedule_required', "
            "'in_service', 'completed', 'cancelled', 'failed')",
            name="ck_benefit_booking_request_status",
        ),
        Index("idx_benefit_booking_request_user", "requested_by_user_id", "id"),
        {"comment": "线下服务预约业务工单，一次需求可包含多次预约尝试"},
    )

    id = Column(BigInteger, primary_key=True, comment="预约业务工单 ID")
    requested_by_user_id = Column(
        BigInteger, ForeignKey("t_user.id", ondelete="RESTRICT"), nullable=False,
        comment="预约需求发起用户 ID",
    )
    service_id = Column(
        BigInteger, ForeignKey("t_benefit_service.id", ondelete="RESTRICT"), nullable=False,
        comment="标准服务主档 ID，可使用对应不同有效权益版本",
    )
    status = Column(String(24), nullable=False, comment="预约需求当前总体状态")
