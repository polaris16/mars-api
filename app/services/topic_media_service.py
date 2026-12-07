"""话题媒体的授权、上传确认和有序挂载。"""

from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import func, select

from app.core.config import get_settings
from app.models import FamilyPrompt, MediaAsset, Topic
from app.services import family_prompt_service as family
from app.services.benefit_common import BenefitContext
from app.services.memory_service import MemoryService
from app.services.upload_verification import (
    CONFIRMED_UPLOAD_STATES, UploadItemError, UploadVerification,
    require_pending_upload, validate_file_signature,
)

PURPOSE = "topic_media"
RETENTION = timedelta(days=30)
MEDIA_TYPES = {"image": ("image/jpeg", "image/jpg", "image/png"), "video": ("video/mp4",)}


def _now():
    return datetime.now(timezone.utc)


def _editable(db, actor, topic_id, *, lock):
    topic = db.get(Topic, topic_id)
    if topic is None or topic.is_del:
        raise HTTPException(404, "话题不存在")
    prompt = None
    if topic.source_kind == "family_prompt":
        prompt_id = db.scalar(select(FamilyPrompt.id).where(FamilyPrompt.topic_id == topic.id))
        if prompt_id is None:
            raise HTTPException(404, "话题不存在")
        prompt = family._prompt(db, actor, prompt_id, lock=lock)
        family._assert_draft(prompt)
    elif topic.source_kind != "system_popular" or "admin" not in BenefitContext(db, actor).platform_roles():
        raise HTTPException(404, "话题不存在")
    if lock:
        topic = db.get(Topic, topic_id, with_for_update=True, populate_existing=True)
        if topic is None or topic.is_del:
            raise HTTPException(404, "话题不存在")
    return topic, prompt


def _key(actor, topic_id, file_id):
    return f"users/{actor}/topics/{topic_id}/v2-{file_id.hex}"


def check_editable(db, actor, topic_id):
    _editable(db, actor, topic_id, lock=False)


def _check_storage(topic, target):
    if topic.audience_user_id is not None:
        target.require_private_topic_upload()


def _asset_for_request(db, topic_id, actor, item, *, lock=False):
    key = _key(actor, topic_id, item.client_file_id)
    query = select(MediaAsset).where(
        MediaAsset.id == item.asset_id, MediaAsset.uploaded_by_user_id == actor,
        MediaAsset.purpose == PURPOSE, MediaAsset.is_del.is_(False),
        MediaAsset.object_key.in_((key, f"meike/{key}")),
    )
    return db.scalar(query.with_for_update().execution_options(populate_existing=True) if lock else query)


def authorize(db, actor, topic_id, item, storage):
    settings = get_settings()
    content_type = item.content_type.lower()
    types = MEDIA_TYPES.get(item.media_type)
    if (types is not None and content_type not in types) or (
        item.media_type == "audio" and not content_type.startswith("audio/")
    ):
        raise UploadItemError(422, "文件类型不受支持", code="unsupported_media_type")
    if item.size_bytes > getattr(settings, f"object_storage_max_{item.media_type}_bytes"):
        raise UploadItemError(413, "文件超过允许大小", code="file_too_large")
    digest = item.sha256.lower() if item.sha256 else None
    key = _key(actor, topic_id, item.client_file_id)
    with db.begin():
        topic, _ = _editable(db, actor, topic_id, lock=True)
        asset = db.scalar(select(MediaAsset).where(
            MediaAsset.object_key.in_((key, f"meike/{key}")), MediaAsset.purpose == PURPOSE,
        ).order_by(MediaAsset.id).with_for_update())
        if asset is None:
            _, target = MemoryService.select_regional_storage(storage, item.preferred_region)
            _check_storage(topic, target)
            expires = _now() + timedelta(seconds=settings.object_storage_upload_ttl_seconds)
            asset = MediaAsset(
                uploaded_by_user_id=actor, purpose=PURPOSE, media_type=item.media_type,
                object_key=target.meike_user_key(key), storage_provider=target.provider,
                storage_region=target.region, bucket_name=target.bucket, storage_target_code=target.target_code,
                original_filename=item.filename, content_type=content_type,
                expected_size_bytes=item.size_bytes, expected_sha256=digest, upload_status="pending_upload",
                upload_expires_at=expires, purge_after=expires + RETENTION,
                created_by=actor, updated_by=actor,
            )
            db.add(asset)
            db.flush()
        else:
            if asset.is_del or (
                asset.original_filename, asset.media_type, asset.content_type,
                asset.expected_size_bytes, asset.expected_sha256,
            ) != (item.filename, item.media_type, content_type, item.size_bytes, digest):
                raise UploadItemError(409, "文件标识已用于另一份素材", code="file_id_conflict")
            if asset.upload_status in CONFIRMED_UPLOAD_STATES:
                return {"status": "reused", "asset_id": asset.id, "client_file_id": item.client_file_id}
            require_pending_upload(asset)
            target = storage.for_asset(asset)
            if not storage.configured_targets()[target.target_code].get("enabled", True):
                raise UploadItemError(409, "存储目标已停用", code="storage_target_changed")
            _check_storage(topic, target)
        return {**MemoryService._signed_upload(asset, target),
                "status": "upload_required", "client_file_id": item.client_file_id}


def complete(db, actor, topic_id, item, storage):
    with db.begin():
        topic, _ = _editable(db, actor, topic_id, lock=True)
        asset = _asset_for_request(db, topic_id, actor, item)
        if asset is None:
            raise UploadItemError(404, "素材不属于该话题", code="asset_unavailable")
        result = {"status": "uploaded", "asset_id": asset.id, "client_file_id": item.client_file_id}
        if asset.upload_status in CONFIRMED_UPLOAD_STATES:
            return result
        require_pending_upload(asset)
        verification = UploadVerification.from_asset(storage, asset, regional=True)
        _check_storage(topic, verification.storage)
        if item.upload_url and not verification.matches_receipt(item.upload_url):
            raise UploadItemError(422, "上传回执不匹配", code="file_mismatch")
        media_type = asset.media_type
    size, content_type, digest, prefix = verification.inspect()
    if not verification.matches_object(size, content_type, normalize_type=True) or not verification.matches_digest(digest):
        raise UploadItemError(422, "文件大小、类型或摘要不匹配", code="file_mismatch")
    validate_file_signature(media_type, prefix)
    if media_type == "image" and not prefix.startswith(
        b"\x89PNG\r\n\x1a\n" if verification.content_type == "image/png" else b"\xff\xd8\xff"
    ):
        raise UploadItemError(422, "文件格式与声明不符", code="file_mismatch")
    if media_type == "video" and prefix[4:8] != b"ftyp":
        raise UploadItemError(422, "文件格式与声明不符", code="file_mismatch")
    with db.begin():
        _editable(db, actor, topic_id, lock=True)
        asset = _asset_for_request(db, topic_id, actor, item, lock=True)
        if asset is None:
            raise UploadItemError(404, "素材不属于该话题", code="asset_unavailable")
        if asset.upload_status not in CONFIRMED_UPLOAD_STATES:
            require_pending_upload(asset)
            now = _now()
            asset.upload_status, asset.uploaded_at = "uploaded", now
            asset.size_bytes, asset.content_sha256 = size, digest
            asset.purge_after = now + RETENTION
            asset.updated_by, asset.updated_at = actor, now
    return result


def replace(db, actor, topic_id, body):
    with db.begin():
        topic, prompt = _editable(db, actor, topic_id, lock=True)
        previous = topic.media_asset_ids or []
        wanted = body.media_asset_ids
        if previous != wanted:
            if topic.media_version != body.expected_version:
                raise HTTPException(409, {"code": "topic_media_version_conflict", "media_version": topic.media_version})
            assets = {asset.id: asset for asset in db.scalars(select(MediaAsset).where(
                MediaAsset.id.in_(set(previous) | set(wanted)),
                MediaAsset.is_del.is_(False),
            ).order_by(MediaAsset.id).with_for_update())}
            prefix = f"users/{actor}/topics/{topic_id}/"
            for asset_id in wanted:
                asset = assets.get(asset_id)
                if asset is None or asset.upload_status not in CONFIRMED_UPLOAD_STATES or (
                    asset_id not in previous and (
                        asset.purpose != PURPOSE or asset.uploaded_by_user_id != actor
                        or not asset.object_key.removeprefix("meike/").startswith(prefix)
                    )
                ):
                    raise HTTPException(422, "媒体未确认或不属于该话题")
            now = _now()
            for asset_id, asset in assets.items():
                asset.upload_status, asset.purge_after = (
                    ("attached", None) if asset_id in wanted else ("uploaded", now + RETENTION)
                )
                asset.updated_by, asset.updated_at = actor, now
            topic.media_asset_ids = wanted
            topic.media_version += 1
            topic.updated_by, topic.updated_at = actor, now
            if prompt is not None:
                prompt.media_asset_id = next(
                    (i for i in wanted if assets[i].media_type in ("image", "video")), None
                )
                prompt.updated_by, prompt.updated_at = actor, now
        return {"media_asset_ids": wanted, "media_version": topic.media_version}


def cleanup(db, storage, limit):
    """在媒体锁内重新检查引用，再回收已过保留期的对象。"""
    now = _now()
    with db.begin():
        candidates = db.scalars(select(MediaAsset).where(
            MediaAsset.purpose.in_((PURPOSE, family.MEDIA_PURPOSE)), MediaAsset.purge_after <= now,
        ).order_by(MediaAsset.purge_after, MediaAsset.id).limit(limit).with_for_update(skip_locked=True))
        jobs = []
        for asset in candidates.all():
            if db.bind.dialect.name == "postgresql":
                referenced = Topic.media_asset_ids.contains([asset.id])
            else:
                entries = func.json_each(Topic.media_asset_ids).table_valued("value")
                referenced = select(entries.c.value).where(entries.c.value == asset.id).exists()
            topic_ref = db.scalar(select(Topic.id).where(Topic.is_del.is_(False), referenced).limit(1))
            legacy_ref = db.scalar(select(FamilyPrompt.id).where(
                FamilyPrompt.media_asset_id == asset.id, FamilyPrompt.is_del.is_(False),
                FamilyPrompt.status.in_(("draft", "sent")),
            ).limit(1))
            if topic_ref is not None or legacy_ref is not None:
                asset.purge_after = None
                continue
            asset_id = asset.id
            asset.is_del = True
            if asset.upload_status == "pending_upload":
                asset.upload_status = "expired"
            asset.purge_after = now + timedelta(minutes=5)
            jobs.append((asset_id, asset.storage_target_code, asset.object_key))
    deleted, failed = 0, 0
    for asset_id, target_code, key in jobs:
        try:
            target = storage.for_target(target_code)
            if target.sts is not None:
                target.delete_object(target.sts.staging_key(key))
            target.delete_object(key)
        except HTTPException:
            failed += 1
            continue
        with db.begin():
            db.get(MediaAsset, asset_id, with_for_update=True).purge_after = None
        deleted += 1
    return deleted, failed
