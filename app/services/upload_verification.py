"""[新增] 上传确认使用的对象校验和授权状态判断。"""

import hmac
from dataclasses import dataclass
from datetime import datetime, timezone

from fastapi import HTTPException

from app.models import MediaAsset
from app.services.object_storage_service import ObjectStorageService

CONFIRMED_UPLOAD_STATES = ("uploaded", "attached")


class UploadItemError(HTTPException):
    """保留单文件错误详情，并为批量响应提供稳定业务码。"""

    def __init__(
        self, status_code: int, detail: str, *, code: str, retryable: bool = False
    ) -> None:
        super().__init__(status_code=status_code, detail=detail)
        self.code = code
        self.retryable = retryable


def upload_is_pending(asset: MediaAsset, now: datetime) -> bool:
    """确认前后共用授权有效期和待上传状态判断。"""
    expires_at = asset.upload_expires_at
    if asset.upload_status != "pending_upload" or expires_at is None:
        return False
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return expires_at > now


def require_pending_upload(asset: MediaAsset) -> None:
    if not upload_is_pending(asset, datetime.now(timezone.utc)):
        code = (
            "authorization_expired"
            if asset.upload_status in {"pending_upload", "expired"}
            else "asset_unavailable"
        )
        raise UploadItemError(409, "上传授权已失效或素材状态不可确认", code=code)


@dataclass(frozen=True)
class UploadVerification:
    """保存授权时的对象信息，供数据库事务外的存储校验使用。"""

    storage: ObjectStorageService
    object_key: str
    expected_size: int
    expected_sha256: str | None
    content_type: str
    regional: bool

    @classmethod
    def from_asset(
        cls, storage: ObjectStorageService, asset: MediaAsset, *, regional: bool = False
    ) -> "UploadVerification":
        return cls(
            storage.for_asset(asset) if regional else storage,
            asset.object_key,
            asset.expected_size_bytes,
            asset.expected_sha256,
            asset.content_type,
            regional,
        )

    def matches_receipt(self, url: str) -> bool:
        return self.storage.matches_upload_url(self.object_key, url)

    def inspect(self, *, validate_utf8: bool = False) -> tuple[int, str, str, bytes]:
        self._prepare()
        return self.storage.inspect_and_hash(
            self.object_key, self.expected_size, validate_utf8=validate_utf8
        )

    def read(self, max_bytes: int, timeout: float) -> bytes:
        self._prepare()
        return self.storage.read_object(self.object_key, max_bytes, timeout)

    def read_uploaded_object(self) -> tuple[bytes, str]:
        self._prepare()
        return self.storage.read_uploaded_object(self.object_key, self.expected_size)

    def _prepare(self) -> None:
        if self.regional:
            self.storage.prepare_uploaded_object(self.object_key, self.expected_size)

    def matches_object(self, size: int, content_type: str, *, normalize_type: bool = False) -> bool:
        declared = self.content_type
        if normalize_type:
            content_type = content_type.split(";", 1)[0].strip().lower()
            declared = declared.split(";", 1)[0].strip().lower()
        return size == self.expected_size and content_type == declared

    def matches_digest(self, digest: str) -> bool:
        return not self.expected_sha256 or hmac.compare_digest(self.expected_sha256.lower(), digest)


def validate_file_signature(media_type: str, prefix: bytes) -> None:
    """拒绝常见图片/音视频类型与实际文件头不匹配的上传内容。"""
    is_image = (
        prefix.startswith(b"\xff\xd8\xff")
        or prefix.startswith(b"\x89PNG\r\n\x1a\n")
        or prefix.startswith((b"GIF87a", b"GIF89a"))
        or (prefix.startswith(b"RIFF") and prefix[8:12] == b"WEBP")
        or (
            len(prefix) >= 12
            and prefix[4:8] == b"ftyp"
            and prefix[8:12] in {b"heic", b"heix", b"mif1", b"avif"}
        )
    )
    is_video = (len(prefix) >= 12 and prefix[4:8] == b"ftyp") or prefix.startswith(
        b"\x1a\x45\xdf\xa3"
    )
    is_audio = (
        prefix.startswith((b"ID3", b"fLaC", b"OggS"))
        or (prefix.startswith(b"RIFF") and prefix[8:12] == b"WAVE")
        or (len(prefix) > 1 and prefix[0] == 0xFF and prefix[1] & 0xE0 == 0xE0)
        or prefix.startswith(b"\x1a\x45\xdf\xa3")
        or (len(prefix) >= 12 and prefix[4:8] == b"ftyp")
    )
    valid = {"image": is_image, "video": is_video, "audio": is_audio}.get(media_type, False)
    if not valid:
        raise HTTPException(
            status_code=422, detail="文件内容与声明的媒体类型不符或格式暂不支持"
        )
