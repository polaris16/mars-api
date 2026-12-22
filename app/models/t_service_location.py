"""线下服务地点总表。"""

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    SmallInteger,
    String,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB

from app.models.base import AuditFields, Base


class ServiceLocation(AuditFields, Base):
    __tablename__ = "t_service_location"
    __table_args__ = (
        CheckConstraint(
            "source_type IN ('operator', 'enterprise')",
            name="ck_service_location_source_type",
        ),
        CheckConstraint(
            "source_type <> 'enterprise' OR enterprise_id IS NOT NULL",
            name="ck_service_location_enterprise_owner",
        ),
        CheckConstraint("crypto_key_version > 0", name="ck_service_location_key_version"),
        CheckConstraint("platform_enabled OR NOT is_open", name="ck_service_location_platform_open"),
        Index("idx_service_location_service_open_area", "service_type", "is_open", "area_code"),
        Index("idx_service_location_enterprise", "enterprise_id", "service_type", "id"),
        {"comment": "供各类线下服务复用的地点总表"},
    )

    id = Column(BigInteger, primary_key=True, comment="地点 ID")
    source_type = Column(
        String(20), nullable=False, comment="维护来源：operator 运营方，enterprise 企业"
    )
    enterprise_id = Column(
        BigInteger,
        ForeignKey("t_enterprise.id", ondelete="RESTRICT"),
        comment="企业维护地点所属企业 ID；运营方地点为空",
    )
    service_type = Column(
        String(30), nullable=False, comment="适用服务类型；青年伙伴线下服务为 benefit"
    )
    name = Column(String(100), nullable=False, comment="地点展示名称")
    area_code = Column(String(32), nullable=False, comment="地点覆盖区域编码")
    time_zone = Column(String(64), nullable=False, comment="地点使用的 IANA 时区名称")
    address_ciphertext = Column(LargeBinary, nullable=False, comment="详细地址及到场说明密文")
    crypto_key_version = Column(SmallInteger, nullable=False, comment="地点加密密钥版本")
    is_open = Column(
        Boolean, nullable=False, server_default=text("true"), comment="地点是否开放预约"
    )
    owner_enabled = Column(
        Boolean,
        nullable=False,
        server_default=text("true"),
        comment="地点维护方是否主动启用；权益生命周期另计算 is_open",
    )
    platform_enabled = Column(
        Boolean, nullable=False, server_default=text("true"), comment="平台是否允许地点开展服务",
    )
    supervision_reason = Column(String(1000), comment="最近一次平台监管处置原因")
    supervision_updated_at = Column(DateTime(timezone=True), comment="最近一次平台监管处置时间")
    supervision_updated_by = Column(
        BigInteger, ForeignKey("t_user.id", ondelete="RESTRICT"), comment="最近一次监管处置的运营人员 ID",
    )
    weekly_opening_hours = Column(
        JSONB,
        nullable=False,
        server_default=text("'{}'::jsonb"),
        comment="每周循环开放时段，按地点当地时间配置",
    )
    holiday_opening_overrides = Column(
        JSONB,
        nullable=False,
        server_default=text("'{}'::jsonb"),
        comment="节假日及调休日期开放时段覆盖，按地点当地日期配置",
    )
    temporary_closures = Column(
        JSONB,
        nullable=False,
        server_default=text("'{}'::jsonb"),
        comment="指定日期临时闭店或临时缩短开放时段",
    )
    sort_order = Column(Integer, nullable=False, server_default=text("0"), comment="默认展示顺序")
