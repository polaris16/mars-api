"""[新增] 家人点题卡、私有录音会话及讲述状态。"""

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY

from app.models.base import AuditFields, Base


class FamilyPrompt(AuditFields, Base):
    __tablename__ = "t_family_prompt"
    __table_args__ = (
        ForeignKeyConstraint(
            ["permission_id", "recipient_user_id", "sender_user_id"],
            [
                "t_family_prompt_permission.id",
                "t_family_prompt_permission.recipient_user_id",
                "t_family_prompt_permission.sender_user_id",
            ],
            name="fk_family_prompt_permission_parties",
        ),
        UniqueConstraint(
            "sender_user_id", "client_prompt_id", name="uq_family_prompt_sender_client"
        ),
        UniqueConstraint("memory_session_id", name="uq_family_prompt_memory_session"),
        CheckConstraint(
            "(status = 'draft' AND sent_at IS NULL AND withdrawn_at IS NULL) OR "
            "(status = 'sent' AND sent_at IS NOT NULL AND withdrawn_at IS NULL) OR "
            "(status = 'withdrawn' AND sent_at IS NOT NULL AND withdrawn_at IS NOT NULL)",
            name="ck_family_prompt_status",
        ),
        CheckConstraint(
            "(memory_session_id IS NULL OR started_at IS NOT NULL) AND "
            "(first_recorded_at IS NULL OR started_at IS NOT NULL)",
            name="ck_family_prompt_started",
        ),
        # [新增] 完成状态与分享范围同时写入，撤回分享后保留完成记录。
        CheckConstraint(
            "(completed_at IS NULL AND shared_fragment_ids IS NULL AND story_share_revoked_at IS NULL) OR "
            "(completed_at IS NOT NULL AND started_at IS NOT NULL AND first_recorded_at IS NOT NULL "
            "AND shared_fragment_ids IS NOT NULL AND status IN ('sent', 'withdrawn'))",
            name="ck_family_prompt_completion",
        ),
        # [删除-旧] 完成快照曾要求非空。只录了隐私内容时保留空快照。
        # CheckConstraint(
        #     "shared_fragment_ids IS NULL OR cardinality(shared_fragment_ids) > 0",
        #     name="ck_family_prompt_shared_fragments",
        # ).ddl_if(dialect="postgresql"),
        Index(
            "idx_family_prompt_recipient_feed",
            "recipient_user_id",
            text("sent_at DESC"),
            text("id DESC"),
            postgresql_where=text("status = 'sent' AND NOT is_del"),
        ),
        Index(
            "idx_family_prompt_sender_feed",
            "sender_user_id",
            text("created_at DESC"),
            text("id DESC"),
        ),
        {"comment": "家人点题卡和接收者录音入口"},
    )

    id = Column(BigInteger, primary_key=True, comment="点题ID")
    topic_id = Column(
        BigInteger, ForeignKey("t_topic.id", name="fk_family_prompt_topic"), nullable=False,
        unique=True, comment="统一话题ID",
    )
    permission_id = Column(BigInteger, nullable=False, comment="本次使用的点题授权ID")
    recipient_user_id = Column(BigInteger, nullable=False, comment="点题接收者账号ID")
    sender_user_id = Column(BigInteger, nullable=False, comment="点题发送者账号ID")
    client_prompt_id = Column(Uuid, nullable=False, comment="发送者创建草稿的幂等标识")
    title = Column(String(100), nullable=False, comment="点题标题")
    message = Column(String(500), comment="好友留言或问题")
    media_asset_id = Column(
        BigInteger, ForeignKey("t_media_asset.id"), comment="已确认的照片或视频对象ID"
    )
    status = Column(
        String(20), nullable=False, server_default=text("'draft'"), comment="草稿、已发送或已撤回"
    )
    sent_at = Column(DateTime(timezone=True), comment="首次发布时间")
    withdrawn_at = Column(DateTime(timezone=True), comment="发送者撤回时间")
    memory_session_id = Column(
        BigInteger,
        ForeignKey("t_memory_session.id", ondelete="SET NULL"),
        comment="接收者的私有故事会话ID",
    )
    started_at = Column(DateTime(timezone=True), comment="首次开始讲述时间")
    first_recorded_at = Column(DateTime(timezone=True), comment="首次保存音频片段时间")
    completed_at = Column(DateTime(timezone=True), comment="接收者确认完成并分享的时间")
    shared_fragment_ids = Column(
        ARRAY(BigInteger).with_variant(JSON(none_as_null=True), "sqlite"),
        comment="完成时授权发起人读取的录音片段 ID 列表",
    )
    story_share_revoked_at = Column(DateTime(timezone=True), comment="接收者撤回故事分享的时间")
