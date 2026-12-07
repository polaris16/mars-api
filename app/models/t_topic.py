"""系统推荐、家人点题和 AI 延展共用的话题模型。"""

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    PrimaryKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY

from app.models.base import Base


class Topic(Base):
    __tablename__ = "t_topic"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="t_topic_pkey"),
        UniqueConstraint("code", name="t_topic_code_key"),
        CheckConstraint(
            "source_kind IN ('system_popular', 'system_personal', 'family_prompt', 'ai_follow_up') "
            "AND ((source_kind = 'system_popular') = (audience_user_id IS NULL))",
            name="ck_topic_source_audience",
        ),
        CheckConstraint("media_version >= 0", name="ck_topic_media_version"),
        CheckConstraint(
            "cardinality(media_asset_ids) <= 9",
            name="ck_topic_media_count",
        ).ddl_if(dialect="postgresql"),
        Index("idx_topic_media_asset_ids", "media_asset_ids", postgresql_using="gin").ddl_if(
            dialect="postgresql"
        ),
        Index("idx_topic_audience_source", "audience_user_id", "source_kind"),
        {"comment": "系统推荐、家人点题和 AI 延展话题"},
    )

    id = Column(
        BigInteger().with_variant(Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
        comment="话题ID",
    )
    source_kind = Column(
        String(24), nullable=False, server_default=text("'system_popular'"), comment="话题来源"
    )
    audience_user_id = Column(
        BigInteger, ForeignKey("t_user.id", name="fk_topic_audience_user"), comment="私有话题目标用户ID"
    )
    media_asset_ids = Column(
        ARRAY(BigInteger).with_variant(JSON, "sqlite"), nullable=False, default=list,
        server_default=text("'{}'"), comment="按展示顺序排列的话题媒体ID数组",
    )
    media_version = Column(
        Integer, nullable=False, server_default=text("0"), comment="话题媒体清单版本号"
    )
    code = Column(String(64), nullable=False, comment="话题编码")
    title = Column(String(100), nullable=False, comment="话题标题")
    icon_key = Column(String(500), nullable=False, comment="话题展示图标地址，Mock 可用本地图标编码")
    summary = Column(String(300), nullable=False, comment="话题简介")
    prompt = Column(Text, nullable=False, comment="用于引导用户讲述的核心问题")
    category = Column(String(50), nullable=False, comment="话题分类")
    life_stage = Column(String(50), nullable=True, comment="适用人生阶段")
    is_enabled = Column(Boolean, nullable=False, server_default=text("true"), comment="是否启用")
    sort_order = Column(Integer, nullable=False, server_default=text("0"), comment="展示顺序")
    is_general = Column(
        Boolean, nullable=False, server_default=text("false"), comment="是否通用话题"
    )
    participant_count = Column(
        BigInteger, nullable=False, server_default=text("0"), comment="聊过该话题的去重用户数"
    )
    created_by = Column(BigInteger, nullable=True, comment="创建人ID")
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
        comment="创建时间",
    )
    updated_by = Column(BigInteger, nullable=True, comment="更新人ID")
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
        comment="更新时间",
    )
    is_del = Column(Boolean, nullable=False, server_default=text("false"), comment="是否删除")
