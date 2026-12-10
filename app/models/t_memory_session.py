"""可持续收集记忆素材的会话。"""

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    PrimaryKeyConstraint,
    String,
    Uuid,
    text,
)

from app.models.base import Base

OTHER_SESSION_SCOPE = "session_kind = 'other' AND is_del = false"
SESSION_KIND_RULE = (
    "session_kind = 'regular' OR "
    "(session_kind = 'other' AND topic_id IS NULL "
    "AND visibility IS NOT NULL AND visibility = 'secret')"
)
# [新增] 首段请求键即使在软删除后也保留，避免重试复活已删除的会话。
FREE_RECORDING_KEY_PRESENT = "free_recording_client_file_id IS NOT NULL"
FREE_RECORDING_SCOPE = (
    "free_recording_client_file_id IS NULL OR "
    "(session_kind = 'regular' AND topic_id IS NULL "
    "AND visibility IS NOT NULL AND visibility = 'secret')"
)


class MemorySession(Base):
    __tablename__ = "t_memory_session"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="t_memory_session_pkey"),
        CheckConstraint(
            "visibility IN ('public', 'private', 'secret')",
            name="ck_t_memory_session_visibility",
        ),
        CheckConstraint(SESSION_KIND_RULE, name="ck_t_memory_session_kind"),
        CheckConstraint(FREE_RECORDING_SCOPE, name="ck_t_memory_session_free_recording"),
        Index(
            "uq_t_memory_session_owner_free_recording",
            "owner_user_id",
            "free_recording_client_file_id",
            unique=True,
            postgresql_where=text(FREE_RECORDING_KEY_PRESENT),
            sqlite_where=text(FREE_RECORDING_KEY_PRESENT),
        ),
        Index(
            "uq_t_memory_session_owner_other",
            "owner_user_id",
            unique=True,
            postgresql_where=text(OTHER_SESSION_SCOPE),
            sqlite_where=text(OTHER_SESSION_SCOPE),
        ),
        Index(
            "idx_t_memory_session_owner_last_material",
            "owner_user_id",
            "last_material_at",
            postgresql_where=text("is_del = false AND last_material_at IS NOT NULL"),
        ),
        {"comment": "记忆素材会话"},
    )

    id = Column(BigInteger, primary_key=True, autoincrement=True, comment="会话ID")
    storage_target_code = Column(String(40), comment="故事多地域上传的默认存储目标编码")
    owner_user_id = Column(
        BigInteger,
        ForeignKey("t_user.id", ondelete="CASCADE", name="fk_t_memory_session_owner"),
        nullable=False,
        comment="回忆录所属用户ID",
    )
    topic_id = Column(
        BigInteger,
        ForeignKey("t_topic.id", ondelete="SET NULL", name="fk_t_memory_session_topic"),
        nullable=True,
        comment="关联话题ID",
    )
    session_kind = Column(
        String(10), nullable=False, server_default=text("'regular'"),
        comment="会话类型，regular 为普通会话，other 为本人未分类录音",
    )
    free_recording_client_file_id = Column(Uuid, comment="自由录音首段的客户端文件ID")
    title = Column(String(100), nullable=False, server_default=text("'未命名'"), comment="会话标题")
    # 空值保留已存在会话的兼容授权和处理方式。
    visibility = Column(String(10), comment="记忆可见性，空值表示存量会话")
    is_favorite = Column(Boolean, nullable=False, server_default=text("false"), comment="是否收藏")
    last_material_at = Column(
        DateTime(timezone=True), nullable=True, comment="未删除片段中最晚的记录时间，无片段时为空"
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
