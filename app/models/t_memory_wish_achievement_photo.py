"""[新增] 成果卡照片与展示顺序。"""

from sqlalchemy import BigInteger, CheckConstraint, Column, ForeignKey, SmallInteger, UniqueConstraint

from app.models.base import AuditFields, Base


class MemoryWishAchievementPhoto(AuditFields, Base):
    __tablename__ = "t_memory_wish_achievement_photo"
    __table_args__ = (
        CheckConstraint("position BETWEEN 1 AND 9", name="ck_memory_wish_card_photo_position"),
        UniqueConstraint("achievement_id", "position", name="uq_memory_wish_card_photo_position"),
        {"comment": "成果卡照片与展示顺序"},
    )

    id = Column(BigInteger, primary_key=True, autoincrement=True, comment="主键 ID")
    achievement_id = Column(
        BigInteger, ForeignKey("t_memory_wish_achievement.id", ondelete="RESTRICT"), nullable=False, comment="照片所属成果卡",
    )
    asset_id = Column(
        BigInteger, ForeignKey("t_media_asset.id", ondelete="RESTRICT"), nullable=False, unique=True, comment="本卡独立上传对象",
    )
    position = Column(SmallInteger, nullable=False, comment="展示顺序首张作封面")
