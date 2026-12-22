"""青年伙伴开放预约的时间区间。"""

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    text,
)
from sqlalchemy.orm import relationship

from app.models.base import AuditFields, Base


class YouthPartnerAvailability(AuditFields, Base):
    __tablename__ = "t_youth_partner_availability"
    __table_args__ = (
        CheckConstraint("starts_at < ends_at", name="ck_youth_partner_availability_interval"),
        Index("idx_youth_partner_availability_start", "partner_id", "starts_at"),
        {"comment": "青年伙伴开放预约的时间区间"},
    )

    id = Column(BigInteger, primary_key=True, comment="主键")
    partner_id = Column(
        BigInteger,
        ForeignKey("t_youth_partner_profile.id", ondelete="RESTRICT"),
        nullable=False,
        comment="伙伴资料 ID",
    )
    starts_at = Column(DateTime(timezone=True), nullable=False, comment="开放开始时间")
    ends_at = Column(DateTime(timezone=True), nullable=False, comment="开放结束时间")
    locations_explicit = Column(
        Boolean, nullable=False, server_default=text("false"),
        comment="是否显式选择地点；历史排班未选择时仍按服务区域匹配",
    )
    location_links = relationship("YouthPartnerAvailabilityLocation", back_populates="availability")
