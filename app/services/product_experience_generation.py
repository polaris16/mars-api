"""领取换装任务、生成成图、核销权益并回收临时对象。"""

import hashlib
import logging
from datetime import timedelta
from uuid import uuid4

from fastapi import HTTPException
from PIL import Image, ImageDraw
from sqlalchemy import select, update

from app.core.config import get_settings
from app.models import MediaAsset, ProductExperiencePreview, ProductExperienceRound, User
from app.services import aliyun_try_on
from app.services.benefit_common import BenefitError, new_row, now_utc, utc
from app.services.product_experience_quota import charge_preview
from app.services.product_experience_demo import (
    DEMO_PERSON_DIGEST,
    DEMO_PRODUCTS,
    cloud_demo_storage,
    demo_image_path,
    demo_object_key,
)
from app.services.product_media import (
    CONFIRMED,
    GENERATED_IMAGE,
    MAX_UPLOAD_BYTES,
    OUTPUT_TYPE,
    PERSON_IMAGE,
    PRODUCT_IMAGE,
    PRODUCT_RESULT_PREFIX,
    decode_image,
    encode_jpeg,
    read_verified_image,
)

LOGGER = logging.getLogger(__name__)
LEASE_LENGTH = timedelta(minutes=5)
PURGE_GRACE = timedelta(hours=1)


def _preview_job(db, job_id):
    return db.scalar(
        select(ProductExperiencePreview)
        .where(
            ProductExperiencePreview.id == job_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def _round(db, round_id):
    return db.scalar(
        select(ProductExperienceRound)
        .where(
            ProductExperienceRound.id == round_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def _failed(round_row, job, now, code):
    job.status, job.finished_at, job.error_code = "failed", now, code
    job.next_attempt_at = job.lease_token = job.lease_until = None
    job.updated_at = round_row.updated_at = now


def _locked_run(db, claim):
    job_id, round_id, token = claim
    round_row = _round(db, round_id)
    job = _preview_job(db, job_id)
    now = now_utc()
    if (
        round_row is None
        or job is None
        or round_row.is_del
        or job.is_del
        or job.status != "processing"
        or job.lease_token != token
        or utc(job.lease_until) <= now
    ):
        return None
    return round_row, job, now


def _inputs(db, claim):
    with db.begin():
        run = _locked_run(db, claim)
        if run is None:
            return None
        _, job, _ = run
        photo = db.get(MediaAsset, job.source_asset_id)
        references = job.generation_options["reference_asset_ids"]
        reference = db.get(MediaAsset, references[0]) if references else None
        if any(
            asset is None
            or asset.is_del
            or asset.upload_status not in CONFIRMED
            or asset.purpose != purpose
            for asset, purpose in ((photo, PERSON_IMAGE), (reference, PRODUCT_IMAGE))
        ):
            raise HTTPException(422, detail="生成参考图片不可用")
        # 只携带生成所需的对象元数据跨事务读取。
        db.expunge(photo)
        db.expunge(reference)
        return photo, reference, job.provider_code, job.mode


def _mock_images(photo, reference, storage, mode):
    person = read_verified_image(photo, storage)
    product = read_verified_image(reference, storage)
    # [新增] 两张输入均匹配演示文件时才使用预制试穿效果。
    # [删除-旧] 条纹针织是唯一能匹配的参考图，成图固定读取 result.jpg。
    # [修改] 匹配同一张人物照和指定商品参考图后，返回该商品的预制试穿效果。
    if mode == "try_on" and photo.content_sha256 == DEMO_PERSON_DIGEST:
        # [删除-旧] 匹配时直接读取本地 demo_result。
        demo = next((item for item in DEMO_PRODUCTS if item.reference_digest == reference.content_sha256), None)
        if demo is not None:
            cloud = cloud_demo_storage(storage)
            data = (
                cloud.read_object(demo_object_key(demo.result), MAX_UPLOAD_BYTES, 30)
                if cloud is not None
                else demo_image_path(demo.result).read_bytes()
            )
            with decode_image(data, OUTPUT_TYPE) as image:
                return encode_jpeg(image), image.size
    person.thumbnail((1440, 1920), Image.Resampling.LANCZOS)
    product.thumbnail(
        (max(1, person.width // 4), max(1, person.height // 4)), Image.Resampling.LANCZOS
    )
    person.paste(product, (person.width - product.width, person.height - product.height))
    ImageDraw.Draw(person).text((8, 8), "MOCK", fill="white", stroke_width=2, stroke_fill="black")
    return encode_jpeg(person), person.size


def _try_on_image(data: bytes):
    """验证供应商成图，输出用于保存的 JPEG。"""
    content_type = "image/png" if data.startswith(b"\x89PNG\r\n\x1a\n") else "image/jpeg"
    try:
        with decode_image(data, content_type) as image:
            return encode_jpeg(image), image.size
    except HTTPException:
        raise HTTPException(502, "阿里云返回的成图无法解码") from None


def _stage_output(db, storage, claim, data):
    with db.begin():
        run = _locked_run(db, claim)
        if run is None:
            return None
        round_row, job, now = run
        key = (
            f"{PRODUCT_RESULT_PREFIX}/{round_row.owner_user_id}/jobs/"
            f"{job.id}/{job.lease_token.hex}/output.jpg"
        )
        row = new_row(
            MediaAsset,
            None,
            uploaded_by_user_id=round_row.owner_user_id,
            purpose=GENERATED_IMAGE,
            media_type="image",
            storage_provider=storage.provider,
            storage_region=storage.region,
            bucket_name=storage.bucket,
            storage_target_code=storage.target_code,
            object_key=key,
            content_type=OUTPUT_TYPE,
            expected_size_bytes=len(data),
            purge_after=utc(job.lease_until) + PURGE_GRACE,
            created_at=now,
            updated_at=now,
        )
        db.add(row)
        db.flush()
        return row.id, row.object_key


def _publish(db, claim, asset_id, image, provider_request_id=None):
    with db.begin():
        # [新增] 核销要写入用户外键，先锁用户，再锁轮次和余额，与 App 提交顺序一致。
        round_model = ProductExperienceRound
        db.execute(
            select(User.id)
            .join(round_model, round_model.owner_user_id == User.id)
            .where(round_model.id == claim[1])
            .with_for_update(of=User)
        )
        run = _locked_run(db, claim)
        if run is None:
            return
        round_row, job, now = run
        charge_preview(db, round_row, job, now)
        data, dimensions = image
        asset = db.get(MediaAsset, asset_id, with_for_update=True)
        asset.upload_status, asset.uploaded_at, asset.updated_at = "uploaded", now, now
        asset.size_bytes, asset.content_sha256 = len(data), hashlib.sha256(data).hexdigest()
        asset.width_px, asset.height_px = dimensions
        asset.purge_after = now + timedelta(days=get_settings().product_experience_output_retention_days)
        job.preview_asset_id = job.output_asset_id = asset.id
        job.provider_job_id = provider_request_id
        job.status, job.finished_at, job.updated_at = "succeeded", now, now
        job.lease_token = job.lease_until = None
        round_row.preview_used += 1
        round_row.updated_at = now


def _handle_failure(db, claim, code, *, retryable=False):
    with db.begin():
        run = _locked_run(db, claim)
        if run is None:
            return
        _, job, now = run
        if retryable and job.attempt_count < job.max_attempts:
            job.status, job.error_code = "queued", None
            job.next_attempt_at = now + timedelta(seconds=5 * job.attempt_count)
            job.lease_token = job.lease_until = None
            job.updated_at = now
        else:
            _failed(*run, code)


def claim_preview(db):
    """短事务领取一条到期任务，提交租约后再访问供应商。"""
    job = ProductExperiencePreview
    round_row = ProductExperienceRound
    with db.begin():
        now = now_utc()
        row = db.scalar(
            select(job)
            .join(round_row, round_row.id == job.round_id)
            .where(
                job.status == "queued",
                job.next_attempt_at <= now,
                job.attempt_count < job.max_attempts,
                job.is_del.is_(False),
                round_row.is_del.is_(False),
                round_row.billing_mode == "automatic",
                job.generation_options["charge_per_result"].as_boolean().is_(True),
            )
            .order_by(job.next_attempt_at, job.id)
            .limit(1)
            .with_for_update(of=job, skip_locked=True)
        )
        if row is None:
            return None
        row.status, row.next_attempt_at = "processing", None
        row.lease_token, row.lease_until = uuid4(), now + LEASE_LENGTH
        row.attempt_count += 1
        row.updated_at = now
        return row.id, row.round_id, row.lease_token


def run_next_preview(db, storage):
    claim = claim_preview(db)
    if claim is None:
        return False
    process_preview(db, storage, claim)
    return True


def process_preview(db, storage, claim):
    settings = get_settings()
    supplier_called = False
    try:
        inputs = _inputs(db, claim)
        if inputs is None:
            return
        photo, reference, provider, mode = inputs
        output_storage = storage.for_asset(photo) if photo.storage_target_code else storage
        # [临时联调] 成图与人物照授权使用同一验收开关。
        if (
            output_storage.sts is not None
            # [删除-旧] and not settings.product_experience_private_oss_uploads_enabled
            and not settings.product_experience_oss_access_allowed
        ):
            raise HTTPException(503, detail="用户换装成图存储尚未通过私有访问验收")
        provider_request_id = None
        if provider == "mock":
            image = _mock_images(photo, reference, storage, mode)
        elif provider == aliyun_try_on.PROVIDER:
            # 发起付费调用后的超时可能已生成并计费，等待用户决定是否发起新任务。
            supplier_called = True
            data, provider_request_id = aliyun_try_on.generate(settings, storage, photo, reference)
            image = _try_on_image(data)
        else:
            raise HTTPException(503, detail="处理提供方未配置")
        data, _ = image
        if len(data) > MAX_UPLOAD_BYTES:
            raise HTTPException(422, detail="生成图超出处理上限")
        staged = _stage_output(db, output_storage, claim, data)
        if staged is None:
            return
        asset_id, key = staged
        output_storage.write_generated_image(key, data, OUTPUT_TYPE, private=True)
        _publish(db, claim, asset_id, image, provider_request_id)
    except BenefitError as exc:
        _handle_failure(db, claim, exc.code)
    except HTTPException as exc:
        LOGGER.info("Product preview %s failed with status %s", claim[0], exc.status_code)
        code = "preview_processing_failed" if exc.status_code >= 500 else "invalid_preview_input"
        _handle_failure(db, claim, code, retryable=exc.status_code >= 500 and not supplier_called)


def cleanup_product_experiences(db, storage, *, limit=50) -> tuple[int, int]:
    now = now_utc()
    with db.begin():
        stale = (
            select(ProductExperiencePreview.id)
            .where(
                ProductExperiencePreview.is_del.is_(False),
                ProductExperiencePreview.generation_options["charge_per_result"].as_boolean().is_(True),
                ProductExperiencePreview.status == "processing",
                ProductExperiencePreview.lease_until <= now,
            )
            .order_by(ProductExperiencePreview.id)
            .limit(limit)
            .with_for_update(of=ProductExperiencePreview, skip_locked=True)
        )
        failed = db.execute(
            update(ProductExperiencePreview)
            .where(ProductExperiencePreview.id.in_(stale))
            .values(
                status="failed", error_code="preview_execution_expired", lease_token=None,
                lease_until=None, finished_at=now, updated_at=now,
            )
        ).rowcount
        assets = db.scalars(
            select(MediaAsset)
            .where(
                MediaAsset.purpose.in_((PERSON_IMAGE, PRODUCT_IMAGE, GENERATED_IMAGE)),
                MediaAsset.purge_after <= now,
            )
            .order_by(MediaAsset.purge_after, MediaAsset.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        ).all()
        for asset in assets:
            # 条件上传到期后才能删除，重复确认的去重记录继续持有原摘要。
            asset.is_del = asset.is_del or asset.upload_status != "failed"
            if asset.upload_status == "pending_upload":
                asset.upload_status = "expired"
            asset.purge_after = now + timedelta(minutes=5)
        db.flush()
        for asset in assets:
            db.expunge(asset)
    deleted = 0
    for asset in assets:
        asset_id = asset.id
        try:
            storage.for_asset(asset).delete_object(asset.object_key)
        except HTTPException:
            LOGGER.warning("Product image cleanup failed for asset %s", asset_id)
            continue
        with db.begin():
            asset = db.get(MediaAsset, asset_id, with_for_update=True)
            asset.purge_after = None
        deleted += 1
    return failed, deleted
