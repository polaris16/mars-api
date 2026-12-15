"""头像上传校验、对象直链绑定和本地 Mock 读取。"""

# [删除-旧] import hmac
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import MediaAsset, User
from app.schemas.user_avatar import MAX_AVATAR_BYTES, AvatarComplete, AvatarUpload
# [删除-旧] from app.services.memory_service import CONFIRMED_UPLOAD_STATES, MemoryService, UploadItemError
from app.services.memory_service import MemoryService
from app.services.object_storage_service import ObjectStorageService
from app.services.product_media import decode_image
from app.services.upload_verification import (
    CONFIRMED_UPLOAD_STATES,
    UploadItemError,
    UploadVerification,
    require_pending_upload,
)

AVATAR = "user_avatar"


def public_avatar_url(storage: ObjectStorageService, key: str, size: int) -> str:
    """返回已验证可匿名读取的头像对象地址。"""
    url = storage.origin_url(key)
    if url is None:
        url = urlsplit(storage.create_read_url(key, 60))._replace(query="", fragment="").geturl()
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.query
        or parts.fragment
        or len(url) > 500
    ):
        raise UploadItemError(
            503, "头像存储未配置有效的 HTTPS 直链", code="avatar_public_url_unavailable"
        )
    try:
        with urlopen(Request(url, method="HEAD"), timeout=5) as response:
            readable = response.headers.get("Content-Length") == str(size)
    except (URLError, OSError):
        readable = False
    if not readable:
        raise UploadItemError(
            503,
            "头像对象无法通过直链读取，请检查头像存储权限",
            code="avatar_public_url_unavailable",
            retryable=True,
        )
    return url


def _actor(db: Session, user_id: int) -> User:
    user = db.scalar(
        select(User)
        .where(User.id == user_id, User.is_del.is_(False))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if user is None:
        raise HTTPException(401, "用户不存在或已停用")
    return user


def _key(user_id: int, file_id: UUID) -> str:
    return f"users/{user_id}/avatars/v2-{file_id.hex}"


def release_current_avatar(db: Session, user: User, now: datetime) -> None:
    """解绑旧头像，保留确认记录及清理时间。调用方持有账号行锁。"""
    if user.avatar_asset_id is not None:
        asset = db.get(MediaAsset, user.avatar_asset_id)
        if asset is not None and asset.purpose == AVATAR:
            asset.upload_status = "uploaded"
            asset.purge_after = now + timedelta(days=30)
            asset.updated_by = user.id
            asset.updated_at = now
    user.avatar_asset_id = user.avatar_handle = None


class UserAvatarService:
    def authorize(
        self,
        db: Session,
        user_id: int,
        body: AvatarUpload,
        storage: ObjectStorageService,
    ) -> dict:
        key = _key(user_id, body.client_file_id)
        digest = body.sha256.lower() if body.sha256 else None
        with db.begin():
            _actor(db, user_id)
            asset = db.scalar(select(MediaAsset).where(MediaAsset.object_key == key))
            if asset is not None:
                if asset.is_del:
                    raise HTTPException(404, "上传记录不存在")
                if (
                    asset.original_filename,
                    asset.content_type,
                    asset.expected_size_bytes,
                    asset.expected_sha256,
                ) != (body.filename, body.content_type, body.size_bytes, digest):
                    raise UploadItemError(
                        409, "同一 client_file_id 已用于其他图片", code="file_id_conflict"
                    )
                if asset.upload_status in CONFIRMED_UPLOAD_STATES:
                    return {
                        "status": "reused",
                        "asset_id": asset.id,
                        "client_file_id": body.client_file_id,
                    }
                require_pending_upload(asset)
                target = storage.for_asset(asset)
                if not storage.configured_targets()[target.target_code].get("enabled", True):
                    raise UploadItemError(
                        409, "存储目标已停用，请重新申请", code="storage_target_changed"
                    )
            else:
                _, target = MemoryService.select_regional_storage(storage, body.preferred_region)
                expires = datetime.now(timezone.utc) + timedelta(
                    seconds=get_settings().object_storage_upload_ttl_seconds,
                )
                asset = MediaAsset(
                    uploaded_by_user_id=user_id,
                    purpose=AVATAR,
                    media_type="image",
                    storage_provider=target.provider,
                    storage_region=target.region,
                    bucket_name=target.bucket,
                    storage_target_code=target.target_code,
                    object_key=key,
                    original_filename=body.filename,
                    content_type=body.content_type,
                    expected_size_bytes=body.size_bytes,
                    expected_sha256=digest,
                    upload_status="pending_upload",
                    upload_expires_at=expires,
                    purge_after=expires + timedelta(days=30),
                    created_by=user_id,
                    updated_by=user_id,
                )
                db.add(asset)
                db.flush()
            result = MemoryService._signed_upload(asset, target)
        return {**result, "status": "upload_required", "client_file_id": body.client_file_id}

    @staticmethod
    def _asset(db, user_id, body, *, lock=False):
        stmt = select(MediaAsset).where(
            MediaAsset.id == body.asset_id,
            MediaAsset.uploaded_by_user_id == user_id,
            MediaAsset.object_key == _key(user_id, body.client_file_id),
            MediaAsset.purpose == AVATAR,
            MediaAsset.is_del.is_(False),
        )
        asset = db.scalar(
            stmt.with_for_update().execution_options(populate_existing=True) if lock else stmt
        )
        if asset is None:
            raise HTTPException(404, "头像上传记录不存在")
        return asset

    @staticmethod
    def _result(user, asset) -> dict:
        return {
            "asset_id": asset.id,
            "status": "bound" if user.avatar_asset_id == asset.id else "superseded",
            "avatar_url": user.avatar_url,
        }

    def complete(
        self,
        db: Session,
        user_id: int,
        body: AvatarComplete,
        storage: ObjectStorageService,
    ) -> dict:
        with db.begin():
            user = _actor(db, user_id)
            asset = self._asset(db, user_id, body)
            if asset.upload_status in CONFIRMED_UPLOAD_STATES:
                return self._result(user, asset)
            require_pending_upload(asset)
        # [删除-旧] 头像单独准备存储对象并校验摘要。
        #     target = storage.for_asset(asset)
        #     key, expected_size = asset.object_key, asset.expected_size_bytes
        #     expected_sha, content_type = asset.expected_sha256, asset.content_type
        #     if body.upload_url and not target.matches_upload_url(key, body.upload_url):
        #         raise HTTPException(422, "上传回执与授权头像不符")
        # # 存储 I/O 和解码不持有账号锁。
        # target.prepare_uploaded_object(key, expected_size)
        # data = target.read_object(key, MAX_AVATAR_BYTES, 30)
        # digest = sha256(data).hexdigest()
        # if len(data) != expected_size or (
        #     expected_sha and not hmac.compare_digest(expected_sha, digest)
        # ):
        #     raise HTTPException(422, "上传照片的大小或摘要与声明不符")
        # with decode_image(data, content_type) as image:
        #     width, height = image.size
            # [修改] 复用对象定位和回执校验，头像仍解码验证实际图片。
            verification = UploadVerification.from_asset(storage, asset, regional=True)
            if body.upload_url and not verification.matches_receipt(body.upload_url):
                raise HTTPException(422, "上传回执与授权头像不符")
        # 存储 I/O 和解码不持有账号锁。
        data = verification.read(MAX_AVATAR_BYTES, 30)
        digest = sha256(data).hexdigest()
        if len(data) != verification.expected_size or not verification.matches_digest(digest):
            raise HTTPException(422, "上传照片的大小或摘要与声明不符")
        with decode_image(data, verification.content_type) as image:
            width, height = image.size
        # [新增] 验证真实存储的无签名读取能力，再更新用户头像。
        direct_url = None
        if verification.storage.mode != "mock":
            direct_url = public_avatar_url(verification.storage, verification.object_key, len(data))
        with db.begin():
            user = _actor(db, user_id)
            asset = self._asset(db, user_id, body, lock=True)
            if asset.upload_status in CONFIRMED_UPLOAD_STATES:
                return self._result(user, asset)
            require_pending_upload(asset)
            now = datetime.now(timezone.utc)
            asset.size_bytes, asset.content_sha256, asset.uploaded_at = len(data), digest, now
            asset.width_px, asset.height_px = width, height
            asset.updated_by, asset.updated_at = user_id, now
            # 两个上传交错完成时，较早申请的图片不能替换已绑定的新图。
            if user.avatar_asset_id is not None and user.avatar_asset_id > asset.id:
                asset.upload_status = "uploaded"
                asset.purge_after = now + timedelta(days=30)
            else:
                release_current_avatar(db, user, now)
                # [修改] 原 /api/avatars/{handle} 跳转仅供 Mock。
                if direct_url is None:
                    handle = uuid4()
                    base = (
                        get_settings().user_avatar_public_base_url or storage.public_base_url
                    ).rstrip("/")
                    user.avatar_handle = handle
                    user.avatar_url = f"{base}/api/avatars/{handle}"
                else:
                    user.avatar_url = asset.origin_url = direct_url
                user.avatar_asset_id = asset.id
                user.updated_by, user.updated_at = user_id, now
                asset.upload_status, asset.purge_after = "attached", None
            return self._result(user, asset)

    def read_url(self, db: Session, handle: UUID, storage: ObjectStorageService) -> str:
        asset = db.scalar(
            select(MediaAsset)
            .join(User, User.avatar_asset_id == MediaAsset.id)
            .where(
                User.avatar_handle == handle,
                User.is_del.is_(False),
                MediaAsset.purpose == AVATAR,
                MediaAsset.upload_status == "attached",
                MediaAsset.is_del.is_(False),
            )
        )
        if asset is None:
            raise HTTPException(404, "头像不存在")
        target = storage.for_asset(asset)
        if target.mode != "mock":
            raise HTTPException(404, "头像不存在")
        return target.create_read_url(
            asset.object_key,
            get_settings().object_storage_read_ttl_seconds,
        )
