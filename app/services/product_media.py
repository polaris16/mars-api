"""[新增] 产品目录和体验图片的私有存储、校验及访问链接。"""

import hashlib
import logging
from contextlib import contextmanager, nullcontext
from datetime import timedelta
from io import BytesIO
from time import perf_counter
from urllib.error import HTTPError
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import HTTPException
from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import select

from app.core.config import get_settings
from app.models import MediaAsset, ProductExperiencePreview, User
from app.schemas.product_experience import MAX_UPLOAD_BYTES
from app.services.benefit_common import (
    BenefitError,
    active_row,
    conflict,
    missing,
    new_row,
    now_utc,
    stamp,
    utc,
)
from app.services.upload_verification import (
    CONFIRMED_UPLOAD_STATES,
    UploadVerification,
    upload_is_pending,
)

PRODUCT_IMAGE = "product_reference"
PARTNER_PHOTO = "partner_photo"
PERSON_IMAGE = "experience_source"
GENERATED_IMAGE = "experience_generated"
# [删除-旧] CONFIRMED = ("uploaded", "attached")
CONFIRMED = CONFIRMED_UPLOAD_STATES
OUTPUT_TYPE = "image/jpeg"
MAX_IMAGE_PIXELS = 24_000_000
# [新增] 商品原图和临时试穿照使用独立前缀，便于单独保留或清理。
MEIKE_IMAGE_ROOT = "meike"
PRODUCT_ORIGINAL_PREFIX = f"{MEIKE_IMAGE_ROOT}/eshop/default/product"
PERSON_ORIGINAL_PREFIX = f"{MEIKE_IMAGE_ROOT}/eshop/temp/try-on"
PRODUCT_RESULT_PREFIX = f"{MEIKE_IMAGE_ROOT}/eshop/try-on/results"
PERSON_UPLOAD_PREFIX = f"{PERSON_ORIGINAL_PREFIX}/uploads"
PERSON_RETENTION_DAYS = 7
PHOTO_UPLOAD_LOGGER = logging.getLogger("uvicorn.error.product_photo_upload")


@contextmanager
def log_photo_upload(stage, *, photo_id=None, size_bytes=None, log_start=False):
    """记录换装照片各阶段耗时，不写入对象路径、凭据或异常原文。"""
    started = perf_counter()
    fields = {"photo_id": photo_id, "size_bytes": size_bytes}
    if log_start:
        PHOTO_UPLOAD_LOGGER.info(
            "product_photo_upload stage=%s outcome=started photo_id=%s size_bytes=%s",
            stage, photo_id, size_bytes,
        )
    try:
        yield fields
    except Exception as exc:
        cause = exc.__cause__
        reason = getattr(cause, "reason", cause)
        PHOTO_UPLOAD_LOGGER.warning(
            "product_photo_upload stage=%s outcome=failed photo_id=%s size_bytes=%s "
            "elapsed_ms=%.1f status=%s code=%s cause=%s upstream_status=%s",
            stage, fields["photo_id"], fields["size_bytes"], (perf_counter() - started) * 1000,
            exc.status_code if isinstance(exc, HTTPException) else 500,
            exc.code if isinstance(exc, BenefitError) else "-",
            type(reason if reason is not None else exc).__name__,
            cause.code if isinstance(cause, HTTPError) else "-",
        )
        raise
    else:
        PHOTO_UPLOAD_LOGGER.info(
            "product_photo_upload stage=%s outcome=succeeded photo_id=%s size_bytes=%s elapsed_ms=%.1f",
            stage, fields["photo_id"], fields["size_bytes"], (perf_counter() - started) * 1000,
        )


def is_aliyun_oss(provider: str, endpoint: str | None) -> bool:
    host = urlsplit(endpoint or "").hostname or ""
    return provider in {"aliyuncs", "aliyun_oss"} or (
        host.endswith(".aliyuncs.com") and host.split(".")[-3].startswith("oss-")
    )


def product_storage_code(settings) -> str | None:
    explicit = settings.object_storage_meike_target_code or settings.product_experience_storage_target
    if explicit:
        return explicit
    if settings.object_storage_mode == "s3" and is_aliyun_oss(
        settings.object_storage_provider, settings.object_storage_endpoint_url
    ):
        return settings.object_storage_v2_aliyun_target_code
    return None


def product_storage(storage):
    """优先使用统一图像目标，阿里云对象必须通过原生签名定位。"""
    # [删除-旧] target = get_settings().product_experience_storage_target
    # [删除-旧] target = settings.object_storage_meike_target_code or settings.product_experience_storage_target
    # [删除-旧] return storage.for_target(target or None)
    target = storage.for_target(product_storage_code(get_settings()))
    if target.mode == "s3" and target.sts is None and is_aliyun_oss(target.provider, target.endpoint):
        raise BenefitError(
            503, "product_oss_target_required", "阿里云产品图片需要配置原生 OSS 存储目标"
        )
    return target


def decode_image(
    data: bytes, content_type: str, *, max_bytes: int = MAX_UPLOAD_BYTES,
    formats: tuple[str, ...] = ("JPEG", "PNG"), max_pixels: int = MAX_IMAGE_PIXELS,
) -> Image.Image:
    """以实际文件格式、像素上限和解码结果校验图片。"""
    if len(data) > max_bytes:
        raise BenefitError(422, "invalid_image", "图片超过文件大小上限")
    try:
        with Image.open(BytesIO(data), formats=formats) as image:
            if (
                Image.MIME[image.format] != content_type
                or image.width * image.height > max_pixels
            ):
                raise ValueError("unsupported image format or dimensions")
            image.load()
            return ImageOps.exif_transpose(image).convert("RGB")
    except (
        UnidentifiedImageError,
        Image.DecompressionBombError,
        OSError,
        ValueError,
        SyntaxError,
    ) as exc:
        raise BenefitError(422, "invalid_image", "图片格式、尺寸或内容不符合要求") from exc


def encode_jpeg(image: Image.Image) -> bytes:
    buffer = BytesIO()
    image.save(buffer, format="JPEG", quality=88)
    return buffer.getvalue()


def read_verified_image(asset, storage) -> Image.Image:
    # [删除-旧] data = storage.read_object(asset.object_key, MAX_UPLOAD_BYTES, 30)
    limit = source_image_limit(asset.purpose)
    data = storage.for_asset(asset).read_object(asset.object_key, limit, 30)
    if hashlib.sha256(data).hexdigest() != asset.content_sha256:
        raise conflict("image_content_changed", "图片校验失败，请重新上传")
    return decode_source_image(data, asset.content_type, asset.purpose)


def source_image_limit(purpose: str) -> int:
    if purpose in (PERSON_IMAGE, PRODUCT_IMAGE):
        return get_settings().product_experience_source_max_bytes
    return MAX_UPLOAD_BYTES


def decode_source_image(data: bytes, content_type: str, purpose: str) -> Image.Image:
    if purpose in (PERSON_IMAGE, PRODUCT_IMAGE):
        return decode_image(
            data, content_type, max_bytes=source_image_limit(purpose),
            formats=("JPEG", "PNG", "BMP", "WEBP"),
            max_pixels=get_settings().product_experience_source_max_pixels,
        )
    return decode_image(data, content_type)


def image_link(asset, storage, *, max_ttl=None) -> dict:
    if asset.is_del or asset.upload_status not in CONFIRMED:
        raise missing()
    ttl = get_settings().object_storage_read_ttl_seconds
    # [新增] 临时成图签名不能超过文件保留时间。
    if max_ttl is not None:
        ttl = min(ttl, max_ttl)
    return {
        # [删除-旧] "image_url": storage.create_read_url(asset.object_key, ttl),
        "image_url": storage.for_asset(asset).create_read_url(asset.object_key, ttl),
        "url_expires_at": now_utc() + timedelta(seconds=ttl),
        "width_px": asset.width_px,
        "height_px": asset.height_px,
    }


def authorize_upload(
    ctx, storage, body, purpose: str, *, namespace="product-experience", scope=""
) -> dict:
    if body.size_bytes > source_image_limit(purpose):
        raise BenefitError(422, "invalid_image", "图片超过平台原图大小上限")
    ttl = get_settings().object_storage_upload_ttl_seconds
    expires = now_utc() + timedelta(seconds=ttl)
    key = f"{namespace}/{ctx.actor_id}/{purpose}/{scope}{uuid4().hex}"
    filename = body.filename.replace("\\", "/").rsplit("/", 1)[-1]
    upload_url, required_headers = storage.create_direct_upload(
        key, body.content_type, ttl, body.size_bytes, private=purpose == PERSON_IMAGE
    )
    row = new_row(
        MediaAsset,
        ctx.actor_id,
        uploaded_by_user_id=ctx.actor_id,
        purpose=purpose,
        media_type="image",
        storage_provider=storage.provider,
        storage_region=storage.region,
        bucket_name=storage.bucket,
        storage_target_code=storage.target_code,
        object_key=key,
        original_filename=filename,
        content_type=body.content_type,
        expected_size_bytes=body.size_bytes,
        expected_sha256=body.sha256,
        upload_expires_at=expires,
        purge_after=expires + timedelta(hours=1),
    )
    ctx.db.add(row)
    ctx.db.flush()
    return {
        "asset_id" if purpose == PRODUCT_IMAGE else "photo_id": row.id,
        # [删除-旧] 统一使用默认对象存储的 PUT 签名和 If-None-Match。
        "upload_url": upload_url,
        "url_expires_at": expires,
        "required_headers": required_headers,
    }


def owned_image(ctx, asset_id: int, purpose: str, *, lock: bool = False):
    query = select(MediaAsset).where(
        MediaAsset.id == asset_id,
        MediaAsset.uploaded_by_user_id == ctx.actor_id,
        MediaAsset.purpose == purpose,
        MediaAsset.is_del.is_(False),
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    row = ctx.db.scalar(query)
    if row is None:
        raise missing()
    return row


def _dedup_image(ctx, row, digest: str, size: int):
    query = select(MediaAsset).where(
        MediaAsset.id != row.id,
        MediaAsset.purpose == row.purpose,
        MediaAsset.uploaded_by_user_id == ctx.actor_id,
        MediaAsset.storage_target_code == row.storage_target_code,
        MediaAsset.storage_provider == row.storage_provider,
        MediaAsset.storage_region == row.storage_region,
        MediaAsset.bucket_name == row.bucket_name,
        MediaAsset.is_del.is_(False),
        MediaAsset.upload_status.in_(CONFIRMED),
        MediaAsset.content_sha256 == digest,
        MediaAsset.size_bytes == size,
    )
    if row.purpose == PERSON_IMAGE and row.object_key.startswith(f"{PERSON_UPLOAD_PREFIX}/"):
        # 同一轮复用原照，避免返回旧目录或临近过期的照片。
        scope, _, _ = row.object_key.rpartition("/")
        query = query.where(MediaAsset.object_key.startswith(f"{scope}/", autoescape=True))
    return ctx.db.scalar(query)


def _completion(ctx, row, storage, sequence_key):
    if row.upload_status in CONFIRMED:
        return {sequence_key: row.id, **(image_link(row, storage) if storage else {})}
    if row.upload_status == "failed" and row.content_sha256:
        canonical = _dedup_image(ctx, row, row.content_sha256, row.size_bytes)
        if canonical is not None:
            return {
                sequence_key: canonical.id,
                **(image_link(canonical, storage) if storage else {}),
            }
    # [删除-旧] if row.upload_status != "pending_upload" or utc(row.upload_expires_at) <= now_utc():
    if not upload_is_pending(row, now_utc()):
        raise conflict("upload_expired", "上传授权已过期或该图片已停止确认")
    return None


def complete_upload(ctx, asset_id: int, purpose: str, storage, *, include_link=True) -> dict:
    sequence_key = "asset_id" if purpose == PRODUCT_IMAGE else "photo_id"
    with ctx.db.begin():
        row = owned_image(ctx, asset_id, purpose)
        previous = _completion(ctx, row, storage if include_link else None, sequence_key)
        if previous is not None:
            return previous
    # [删除-旧] 单独检查图片存储属性与摘要。
    #     key, content_type = row.object_key, row.content_type
    #     expected_size, expected_digest = row.expected_size_bytes, row.expected_sha256
    # # 对象通过不可覆盖的签名上传，网络和图片解码在事务外执行。
    # size, mime, digest, _ = storage.inspect_and_hash(key, expected_size)
    # if (
    #     size != expected_size
    #     or mime != content_type
    #     or (expected_digest and digest != expected_digest)
    # ):
    #     raise BenefitError(422, "image_upload_mismatch", "上传文件与授权的类型、大小或摘要不符")
    # data = storage.read_object(key, expected_size, 30)
    # if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
    #     raise conflict("image_content_changed", "图片在确认期间变化，请重新上传")
    # width, height = decode_image(data, content_type).size
        # [删除-旧] 产品和伙伴图片沿用严格 MIME 比较和二次读取校验。
        # [删除-旧] verification = UploadVerification.from_asset(storage, row)
        verification = UploadVerification.from_asset(storage.for_asset(row), row)
        if verification.expected_size > source_image_limit(purpose):
            raise BenefitError(422, "invalid_image", "图片超过平台原图大小上限")
    # 对象通过不可覆盖的签名上传，网络和图片解码在事务外执行。
    # [删除-旧] size, mime, digest, _ = verification.inspect()
    # [删除-旧] data = verification.read(verification.expected_size, 30)
    # [删除-旧] if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
    # [删除-旧]     raise conflict("image_content_changed", "图片在确认期间变化，请重新上传")
    # [新增] 同一份字节用于大小、摘要和解码校验，避免重复下载。
    with (
        log_photo_upload("storage_read", photo_id=asset_id, size_bytes=verification.expected_size)
        if purpose == PERSON_IMAGE else nullcontext()
    ):
        data, mime = verification.read_uploaded_object()
    size, digest = len(data), hashlib.sha256(data).hexdigest()
    if not verification.matches_object(size, mime) or not verification.matches_digest(digest):
        raise BenefitError(422, "image_upload_mismatch", "上传文件与授权的类型、大小或摘要不符")
    with decode_source_image(data, verification.content_type, purpose) as image:
        width, height = image.size
    with ctx.db.begin():
        # 同账号的内容复用串行检查，保留可重试的原授权记录。
        active_row(ctx.db, User, ctx.actor_id, lock=True)
        row = owned_image(ctx, asset_id, purpose, lock=True)
        previous = _completion(ctx, row, storage if include_link else None, sequence_key)
        if previous is not None:
            return previous
        canonical = _dedup_image(ctx, row, digest, size)
        stamp(row, ctx.actor_id)
        row.size_bytes, row.content_sha256 = size, digest
        row.width_px, row.height_px = width, height
        if canonical is None:
            row.upload_status, row.uploaded_at, row.purge_after = "uploaded", now_utc(), None
            if purpose in {PRODUCT_IMAGE, PARTNER_PHOTO}:
                row.origin_url = verification.storage.origin_url(row.object_key)
            elif purpose == PERSON_IMAGE and row.object_key.startswith(f"{PERSON_UPLOAD_PREFIX}/"):
                row.purge_after = row.uploaded_at + timedelta(days=PERSON_RETENTION_DAYS)
            canonical = row
        else:
            row.upload_status = "failed"
        return {
            sequence_key: canonical.id,
            **(image_link(canonical, storage) if include_link else {}),
        }


def delete_photo(ctx, asset_id: int) -> None:
    with ctx.db.begin():
        row = owned_image(ctx, asset_id, PERSON_IMAGE, lock=True)
        active = ctx.db.scalar(
            select(ProductExperiencePreview.id)
            .where(
                ProductExperiencePreview.source_asset_id == row.id,
                (
                    (ProductExperiencePreview.status == "queued")
                    | (
                        (ProductExperiencePreview.status == "processing")
                        & (ProductExperiencePreview.lease_until > now_utc())
                    )
                ),
                ProductExperiencePreview.generation_options["charge_per_result"].as_boolean().is_(True),
                ProductExperiencePreview.is_del.is_(False),
            )
            .limit(1)
        )
        if active is not None:
            raise conflict("photo_in_use", "图片仍有预览任务正在使用")
        row.is_del = True
        row.purge_after = max(now_utc(), utc(row.upload_expires_at))
        stamp(row, ctx.actor_id)
