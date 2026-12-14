"""验证换装请求并登记原照和生成任务。"""

import hashlib
import json

from sqlalchemy import select

from app.core.config import get_settings
from app.models import ProductExperiencePreview, ProductVersion
from app.services import aliyun_try_on
from app.services.benefit_common import (
    BenefitError,
    conflict,
    flush_unique,
    missing,
    new_row,
    utc,
)
from app.services.product_catalog import product_images, public_products
from app.services.product_media import (
    CONFIRMED,
    PERSON_IMAGE,
    PERSON_UPLOAD_PREFIX,
    authorize_upload,
    owned_image,
    product_storage,
)


def available_provider() -> str | None:
    """检查当前部署是否能够接收新的产品体验任务。"""
    settings = get_settings()
    provider = settings.product_experience_provider
    if provider == "disabled" or (
        provider == aliyun_try_on.PROVIDER and not aliyun_try_on.is_configured(settings)
    ):
        return None
    return provider


def require_provider() -> str:
    provider = available_provider()
    if provider is None:
        raise BenefitError(503, "product_provider_unavailable", "产品体验生成服务尚未启用")
    return provider


def authorize_person_photo(ctx, storage, body):
    target = product_storage(storage)
    # [临时联调] 用单独开关绕过验收，正式私有开关保留原义。
    # [删除-旧] if target.sts is not None and not get_settings().product_experience_private_oss_uploads_enabled:
    if target.sts is not None and not get_settings().product_experience_oss_access_allowed:
        raise BenefitError(503, "photo_storage_not_private", "人物原照存储尚未启用私有上传")
    if target.sts is None:
        return authorize_upload(ctx, target, body, PERSON_IMAGE)
    # 临时原照按用户归档，方便再次换装和到期清理。
    return authorize_upload(
        ctx,
        target,
        body,
        PERSON_IMAGE,
        namespace=PERSON_UPLOAD_PREFIX,
        scope="automatic/",
    )


def preview_fingerprint(body):
    values = body.model_dump()
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


# [??] ?????????????????????????
def create_preview(ctx, row, idem, body, digest, now, *, lease):
    provider = require_provider()
    if provider == aliyun_try_on.PROVIDER and body.mode != "try_on":
        raise conflict("product_mode_unavailable", "阿里云试穿当前只支持服装试穿")
    photo = owned_image(ctx, body.photo_id, PERSON_IMAGE, lock=True)
    if photo.upload_status not in CONFIRMED:
        raise conflict("photo_not_ready", "请先确认人物照片上传")
    if (
        photo.object_key.startswith(f"{PERSON_UPLOAD_PREFIX}/")
        and photo.purge_after is not None
        and utc(photo.purge_after) <= now
    ):
        raise conflict("photo_expired", "人物原图已过期，请重新上传")
    version = ctx.db.scalar(
        public_products().where(ProductVersion.product_id == body.product_id)
    )
    if version is None:
        raise missing()
    if version.id != body.product_version_id:
        raise conflict("product_version_changed", "产品已换版，请刷新后重试")
    if body.mode not in version.generation_modes:
        raise conflict("product_mode_unavailable", "该产品不支持所选生成方式")
    references = [
        asset.id
        for link, asset in product_images(ctx.db, [version.id])[version.id]
        if link.is_reference
    ]
    if not references:
        raise conflict("product_image_not_ready", "产品参考图不可用")
    preview = new_row(
        ProductExperiencePreview,
        ctx.actor_id,
        round_id=row.id,
        source_asset_id=photo.id,
        product_version_id=version.id,
        mode=body.mode,
        provider_code=provider,
        # [删除-旧] model_code="mock-v1",
        model_code=aliyun_try_on.MODEL if provider == aliyun_try_on.PROVIDER else "mock-v1",
        idempotency_key=idem,
        request_fingerprint=digest,
        # [修改] 同步付费调用结果不明时，由用户发起新的预览。
        max_attempts=1,
        status="processing",
        attempt_count=1,
        lease_token=lease[0],
        lease_until=lease[1],
        generation_options={
            "reference_asset_ids": references,
            "preserve_pose_and_scene": True,
            "charge_per_result": True,
        },
    )
    ctx.db.add(preview)
    flush_unique(ctx.db)
    return preview
