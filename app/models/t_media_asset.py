"""用户拥有的 OSS 媒体对象及上传状态。"""

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    PrimaryKeyConstraint,
    String,
    UniqueConstraint,
    text,
)

from app.models.base import Base

# 产品图片使用独立用途，保留媒体对象的统一校验和存储元数据。
PRODUCT_IMAGE_PURPOSES = "'product_reference', 'experience_source', 'experience_generated'"
PARTNER_IMAGE_PURPOSES = "'partner_photo', 'partner_identity'"


class MediaAsset(Base):
    __tablename__ = "t_media_asset"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="t_media_asset_pkey"),
        UniqueConstraint("object_key", name="t_media_asset_object_key_key"),
        CheckConstraint(
            f"purpose IN ('recording', 'source', 'attachment', {PRODUCT_IMAGE_PURPOSES}, "
            # [删除-旧] f"{PARTNER_IMAGE_PURPOSES}, 'user_avatar', 'family_prompt_media')",
            f"{PARTNER_IMAGE_PURPOSES}, 'user_avatar', 'family_prompt_media', "
            "'wish_achievement_photo', 'topic_media')",
            name="ck_t_media_asset_purpose",
        ),
        CheckConstraint(
            "purpose <> 'topic_media' OR media_type IN ('image', 'video', 'audio')",
            name="ck_media_asset_topic_media_type",
        ),
        CheckConstraint(
            "purpose <> 'family_prompt_media' OR media_type IN ('image', 'video')",
            name="ck_t_media_asset_family_prompt_type",
        ),
        CheckConstraint(
            "purpose <> 'wish_achievement_photo' OR media_type = 'image'",
            name="ck_media_asset_wish_achievement_photo",
        ),
        CheckConstraint(
            f"purpose NOT IN ({PARTNER_IMAGE_PURPOSES}, 'user_avatar') OR media_type = 'image'",
            name="ck_t_media_asset_partner_image",
        ),
        CheckConstraint(
            f"purpose NOT IN ({PRODUCT_IMAGE_PURPOSES}) OR media_type = 'image'",
            name="ck_t_media_asset_product_image",
        ),
        CheckConstraint(
            "(width_px IS NULL AND height_px IS NULL) OR "
            "(width_px IS NOT NULL AND height_px IS NOT NULL AND width_px > 0 AND height_px > 0)",
            name="ck_t_media_asset_image_dimensions",
        ),
        CheckConstraint(
            f"purpose NOT IN ({PRODUCT_IMAGE_PURPOSES}) "
            "OR upload_status NOT IN ('uploaded', 'attached') "
            "OR (width_px IS NOT NULL AND height_px IS NOT NULL)",
            name="ck_t_media_asset_product_dimensions",
        ),
        CheckConstraint(
            "upload_expires_at IS NOT NULL OR purpose = 'experience_generated'",
            name="ck_t_media_asset_upload_expiry",
        ),
        CheckConstraint(
            "media_type IN ('audio', 'image', 'video', 'text')", name="ck_t_media_asset_media_type"
        ),
        CheckConstraint(
            "upload_status IN ('pending_upload', 'uploaded', 'attached', 'failed', 'expired')",
            name="ck_t_media_asset_upload_status",
        ),
        CheckConstraint("expected_size_bytes > 0", name="ck_t_media_asset_expected_size_positive"),
        CheckConstraint(
            "size_bytes IS NULL OR size_bytes > 0", name="ck_t_media_asset_size_positive"
        ),
        CheckConstraint(
            "upload_status NOT IN ('uploaded', 'attached') OR "
            "(size_bytes IS NOT NULL AND content_sha256 IS NOT NULL AND uploaded_at IS NOT NULL)",
            name="ck_t_media_asset_verified_when_uploaded",
        ),
        Index(
            "uq_t_media_asset_owner_content",
            "uploaded_by_user_id",
            "purpose",
            "content_sha256",
            "size_bytes",
            "media_type",
            unique=True,
            postgresql_where=text(
                "is_del = false AND content_sha256 IS NOT NULL "
                "AND upload_status IN ('uploaded', 'attached') "
                "AND purpose <> 'experience_generated' AND storage_target_code IS NULL"
            ),
            sqlite_where=text(
                "is_del = false AND content_sha256 IS NOT NULL "
                "AND upload_status IN ('uploaded', 'attached') "
                "AND purpose <> 'experience_generated' AND storage_target_code IS NULL"
            ),
        ),
        Index(
            "uq_t_media_asset_target_content", "storage_target_code", "uploaded_by_user_id",
            "purpose", "content_sha256", "size_bytes", "media_type", unique=True,
            postgresql_where=text(
                "storage_target_code IS NOT NULL AND is_del = false "
                "AND purpose = 'attachment' AND content_sha256 IS NOT NULL "
                "AND upload_status IN ('uploaded', 'attached')"
            ),
            sqlite_where=text(
                "storage_target_code IS NOT NULL AND is_del = false "
                "AND purpose = 'attachment' AND content_sha256 IS NOT NULL "
                "AND upload_status IN ('uploaded', 'attached')"
            ),
        ),
        # 用上传账户字段限定素材库查询。
        Index("idx_t_media_asset_uploaded_by_status", "uploaded_by_user_id", "upload_status"),
        {"comment": "用户媒体对象与上传记录"},
    )

    id = Column(BigInteger, primary_key=True, autoincrement=True, comment="媒体对象ID")
    # 上传账户与素材提供者分开表达。
    uploaded_by_user_id = Column(
        BigInteger,
        ForeignKey("t_user.id", ondelete="CASCADE", name="fk_t_media_asset_uploaded_by"),
        nullable=False,
        comment="上传账户ID",
    )
    purpose = Column(
        String(30),
        nullable=False,
        comment="用途：录音、片段来源、附件、家人点题、用户头像、产品体验图片、伙伴照片或心愿成就卡照片",
    )
    media_type = Column(String(20), nullable=False, comment="媒体类型：audio/image/video/text")
    storage_provider = Column(String(40), nullable=False, comment="对象存储提供商")
    storage_region = Column(String(50), nullable=False, comment="对象存储地域")
    bucket_name = Column(String(63), nullable=False, comment="对象存储Bucket")
    object_key = Column(String(512), nullable=False, comment="对象存储唯一对象键")
    storage_target_code = Column(String(40), comment="多地域上传所选存储目标编码，旧素材为空")
    origin_url = Column(String(2048), comment="OSS 的 HTTPS 源站地址，不含查询参数、签名或凭证")
    original_filename = Column(String(255), nullable=True, comment="客户端原始文件名")
    content_type = Column(String(100), nullable=False, comment="文件MIME类型")
    expected_size_bytes = Column(BigInteger, nullable=False, comment="上传前声明文件大小")
    size_bytes = Column(BigInteger, nullable=True, comment="上传后校验的实际文件大小")
    expected_sha256 = Column(String(64), nullable=True, comment="客户端声明的SHA-256，待服务端校验")
    content_sha256 = Column(String(64), nullable=True, comment="服务端确认的文件SHA-256")
    duration_ms = Column(BigInteger, nullable=True, comment="音频或视频时长毫秒数")
    sample_rate_hz = Column(Integer, nullable=True, comment="音频采样率Hz")
    # 已校验的产品和体验图片记录宽高。
    width_px = Column(Integer, comment="图片宽度，单位像素")
    height_px = Column(Integer, comment="图片高度，单位像素")
    upload_status = Column(
        String(20), nullable=False, server_default=text("'pending_upload'"), comment="上传状态"
    )
    upload_expires_at = Column(DateTime(timezone=True), comment="直传授权过期时间，后台成图可空")
    uploaded_at = Column(DateTime(timezone=True), nullable=True, comment="对象确认上传时间")
    purge_after = Column(DateTime(timezone=True), nullable=True, comment="计划物理清理时间")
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
