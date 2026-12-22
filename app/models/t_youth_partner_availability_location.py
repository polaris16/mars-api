"""青年伙伴开放时段选择的服务地点。"""

from sqlalchemy import BigInteger, Column, ForeignKey, Index
from sqlalchemy.orm import relationship

from app.models.base import AuditFields, Base


class YouthPartnerAvailabilityLocation(AuditFields, Base):
    __tablename__ = "t_youth_partner_availability_location"
    __table_args__ = (
        Index("idx_youth_availability_location_master", "service_location_id"),
        {"comment": "青年伙伴开放时段与候选服务地点的关联"},
    )

    availability_id = Column(
        BigInteger, ForeignKey("t_youth_partner_availability.id", ondelete="RESTRICT"),
        primary_key=True, comment="伙伴开放时段 ID",
    )
    service_location_id = Column(
        BigInteger, ForeignKey("t_service_location.id", ondelete="RESTRICT"),
        primary_key=True, comment="通用服务地点主表 ID",
    )
    availability = relationship("YouthPartnerAvailability", back_populates="location_links")
