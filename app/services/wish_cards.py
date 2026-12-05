"""[新增] 心愿照片成就卡的上传、生成、授权与撤回。"""

from datetime import timedelta

from fastapi import HTTPException
from sqlalchemy import select

from app.core.config import get_settings
from app.models import (
    MediaAsset, MemoryWish, MemoryWishAchievement, MemoryWishAchievementPhoto,
    MemoryWishAchievementShare, MemoryWishFulfillment, UserRelationship,
)
from app.services.benefit_common import now_utc, page_data, stamp, utc
from app.services.memory_service import MemoryService
from app.services.upload_verification import (
    CONFIRMED_UPLOAD_STATES, UploadVerification, require_pending_upload,
)
from app.services.user_relationship_service import UserRelationshipService
from app.services.wish_service import conflict, missing

PURPOSE = "wish_achievement_photo"


def _owned(db, actor, card_id, *, lock=False):
    query = select(MemoryWishAchievement).where(
        MemoryWishAchievement.id == card_id, MemoryWishAchievement.recipient_user_id == actor,
        MemoryWishAchievement.is_del.is_(False),
    )
    card = db.scalar(query.with_for_update() if lock else query)
    if not card:
        raise missing()
    return card


def _require_draft(card):
    if card.kind != "fulfilled" or card.published_at is not None:
        raise conflict("wish_card_closed", "当前成就卡不可修改照片")


def _key_prefix(actor, card_id):
    return f"users/{actor}/wish-achievements/{card_id}/photo-v2-"


def _card_asset(db, actor, card_id, *, asset_id=None, file_id=None, lock=False):
    query = select(MediaAsset).where(
        MediaAsset.uploaded_by_user_id == actor, MediaAsset.purpose == PURPOSE,
        MediaAsset.is_del.is_(False),
    )
    prefix = _key_prefix(actor, card_id)
    if asset_id is not None:
        query = query.where(MediaAsset.id == asset_id)
    if file_id is None:
        query = query.where(MediaAsset.object_key.startswith(prefix, autoescape=True))
    else:
        query = query.where(MediaAsset.object_key == prefix + file_id.hex)
    return db.scalar(query.with_for_update() if lock else query)


def authorize_photos(db, actor, card_id, body, storage):
    settings = get_settings()
    grants = []
    with db.begin():
        _require_draft(_owned(db, actor, card_id, lock=True))
        for item in body.items:
            if item.size_bytes > settings.object_storage_max_image_bytes:
                raise HTTPException(413, "照片超过文件大小限制")
            digest = item.sha256.lower() if item.sha256 else None
            asset = _card_asset(db, actor, card_id, file_id=item.client_file_id)
            if asset:
                if (asset.original_filename, asset.content_type, asset.expected_size_bytes,
                    asset.expected_sha256) != (item.filename, item.content_type, item.size_bytes, digest):
                    raise conflict("file_id_conflict", "同一上传标识已用于其他照片")
                if asset.upload_status in CONFIRMED_UPLOAD_STATES:
                    grants.append({"asset_id": asset.id, "status": "reused",
                                   "client_file_id": item.client_file_id})
                    continue
                require_pending_upload(asset)
                target = storage.for_asset(asset)
                if not storage.configured_targets()[target.target_code].get("enabled", True):
                    raise conflict("storage_target_changed", "存储目标已停用，请重新申请")
            else:
                object_key = _key_prefix(actor, card_id) + item.client_file_id.hex
                stale = db.scalar(select(MediaAsset.id).where(MediaAsset.object_key == object_key))
                if stale is not None:
                    raise conflict("file_id_conflict", "此上传标识已失效，请使用新的标识")
                _, target = MemoryService.select_regional_storage(storage, body.preferred_region)
                expires = now_utc() + timedelta(seconds=settings.object_storage_upload_ttl_seconds)
                asset = MediaAsset(
                    uploaded_by_user_id=actor, purpose=PURPOSE, media_type="image",
                    storage_provider=target.provider, storage_region=target.region, bucket_name=target.bucket,
                    storage_target_code=target.target_code, object_key=object_key,
                    original_filename=item.filename, content_type=item.content_type,
                    expected_size_bytes=item.size_bytes, expected_sha256=digest,
                    upload_status="pending_upload", upload_expires_at=expires,
                    purge_after=expires + timedelta(days=30), created_by=actor, updated_by=actor,
                )
                db.add(asset)
                db.flush()
            grants.append({**MemoryService._signed_upload(asset, target), "status": "upload_required",
                           "client_file_id": item.client_file_id})
    return grants


def confirm_photo(db, actor, card_id, asset_id, body, storage):
    with db.begin():
        card = _owned(db, actor, card_id)
        asset = _card_asset(db, actor, card_id, asset_id=asset_id, file_id=body.client_file_id)
        if not asset:
            raise missing()
        if asset.upload_status in CONFIRMED_UPLOAD_STATES:
            return {"asset_id": asset.id, "status": asset.upload_status}
        _require_draft(card)
        require_pending_upload(asset)
        verification = UploadVerification.from_asset(storage, asset, regional=True)
        if body.upload_url and not verification.matches_receipt(body.upload_url):
            raise HTTPException(422, "上传回执与授权对象不符")
    size, content_type, digest, header = verification.inspect()
    signature = b"\x89PNG\r\n\x1a\n" if verification.content_type == "image/png" else b"\xff\xd8\xff"
    if (
        not verification.matches_object(size, content_type, normalize_type=True)
        or not verification.matches_digest(digest) or not header.startswith(signature)
    ):
        raise HTTPException(422, "照片格式、大小或摘要与申报不符")
    with db.begin():
        card = _owned(db, actor, card_id, lock=True)
        asset = _card_asset(db, actor, card_id, asset_id=asset_id, file_id=body.client_file_id, lock=True)
        if not asset:
            raise missing()
        if asset.upload_status not in CONFIRMED_UPLOAD_STATES:
            _require_draft(card)
            require_pending_upload(asset)
            asset.size_bytes, asset.content_sha256 = size, digest
            asset.upload_status, asset.uploaded_at = "uploaded", now_utc()
            asset.purge_after = asset.uploaded_at + timedelta(days=30)
            stamp(asset, actor)
        return {"asset_id": asset.id, "status": asset.upload_status}


def _photos(db, card_id):
    model = MemoryWishAchievementPhoto
    return list(db.execute(select(model, MediaAsset).join(MediaAsset, MediaAsset.id == model.asset_id)
        .where(model.achievement_id == card_id, model.is_del.is_(False), MediaAsset.is_del.is_(False))
        .order_by(model.position)))


def _render(db, card, storage, *, share=None):
    result = {
        "id": card.id, "kind": card.kind, "title": card.title, "body": card.body,
        "status": "published" if card.published_at else "draft",
        "created_at": card.created_at, "published_at": card.published_at,
        "milestone_count": card.milestone_count,
    }
    if share:
        result["share_id"] = share.id
    if card.published_at and card.kind == "fulfilled" and (share is None or share.include_photos):
        result["photos"] = []
        for photo, asset in _photos(db, card.id):
            signed = MemoryService._asset_response(asset, storage)
            result["photos"].append({
                "position": photo.position, "download_url": signed.download_url,
                "url_expires_at": signed.url_expires_at,
            })
    return result


def publish(db, actor, card_id, asset_ids, storage):
    with db.begin():
        card = _owned(db, actor, card_id, lock=True)
        if card.published_at:
            if card.kind != "fulfilled" or [photo.asset_id for photo, _ in _photos(db, card.id)] != asset_ids:
                raise conflict("wish_card_closed", "此卡片已经生成")
            return _render(db, card, storage), False
        _require_draft(card)
        assets = {}
        for key in sorted(asset_ids):
            asset = _card_asset(db, actor, card.id, asset_id=key, lock=True)
            if not asset or asset.upload_status != "uploaded":
                raise conflict("wish_photo_unconfirmed", "照片尚未完成上传确认")
            assets[key] = asset
        if len({item.content_sha256 for item in assets.values()}) != len(assets):
            raise conflict("wish_photo_duplicate", "同一张照片请只选择一次")
        for position, key in enumerate(asset_ids, 1):
            db.add(MemoryWishAchievementPhoto(
                achievement_id=card.id, asset_id=key, position=position, created_by=actor, updated_by=actor,
            ))
            assets[key].upload_status, assets[key].purge_after = "attached", None
            stamp(assets[key], actor)
        card.published_at = now_utc()
        stamp(card, actor)
        db.flush()
        return _render(db, card, storage), True


def _effective(db, share):
    if share is None or share.is_del or share.revoked_at is not None:
        return False
    if not db.scalar(select(UserRelationshipService.active_contact_exists(
        share.sender_user_id, share.recipient_user_id, now_utc(),
        relationship_id=share.source_relationship_id,
    ))):
        return False
    if share.parent_share_id is not None:
        parent = db.get(MemoryWishAchievementShare, share.parent_share_id)
        return bool(parent and parent.parent_share_id is None and parent.achievement_id == share.achievement_id
                    and parent.recipient_user_id == share.sender_user_id and _effective(db, parent)
                    and (not share.include_photos or parent.include_photos))
    return True


def _published_card(db, share, actor):
    if share and actor in (share.sender_user_id, share.recipient_user_id) and _effective(db, share):
        card = db.get(MemoryWishAchievement, share.achievement_id)
        if card and not card.is_del and card.kind == "fulfilled" and card.published_at:
            return card
    return None


def preview(db, share_id, actor):
    share = db.get(MemoryWishAchievementShare, share_id)
    card = _published_card(db, share, actor)
    return {"is_available": bool(card), "share_id": share.id if card else None,
            "title": card.title if card else None, "include_photos": bool(card and share.include_photos)}


def share_card(db, actor, recipient, pair_id, body):
    """由现有聊天事务调用。读取时继续校验关系及转发链。"""
    if body.source_share_id is not None:
        parent = db.get(MemoryWishAchievementShare, body.source_share_id)
        card = _published_card(db, parent, actor)
        if not card or parent.parent_share_id or parent.recipient_user_id != actor:
            raise missing()
        if body.include_photos and not parent.include_photos:
            raise conflict("wish_photo_share_not_allowed", "原分享未包含照片")
    else:
        parent = None
        card = _owned(db, actor, body.achievement_id)
        if card.kind != "fulfilled" or card.published_at is None:
            raise conflict("wish_card_not_published", "请先上传照片并生成成就卡")
    fulfillment = db.get(MemoryWishFulfillment, card.fulfillment_id)
    wish = db.get(MemoryWish, fulfillment.wish_id) if fulfillment else None
    if not wish or wish.is_del or (parent is None and wish.owner_user_id != recipient) or (
        parent and wish.owner_user_id != actor
    ):
        raise missing()
    relation = db.scalar(select(UserRelationship).where(
        UserRelationship.relationship_pair_id == pair_id, UserRelationship.subject_user_id == actor,
        UserRelationship.related_user_id == recipient, UserRelationship.status == "active",
        UserRelationship.is_del.is_(False),
    ))
    if relation is None:
        raise missing()
    share = MemoryWishAchievementShare(
        achievement_id=card.id, sender_user_id=actor, recipient_user_id=recipient,
        source_relationship_id=relation.id, parent_share_id=parent.id if parent else None,
        include_photos=body.include_photos, created_by=actor, updated_by=actor,
    )
    db.add(share)
    db.flush()
    return share.id


def matches_message(db, share_id, body):
    share = db.get(MemoryWishAchievementShare, share_id)
    if share is None or share.include_photos != body.include_photos:
        return False
    if body.source_share_id is not None:
        return share.parent_share_id == body.source_share_id
    return share.parent_share_id is None and share.achievement_id == body.achievement_id


def get_shared(db, actor, share_id, storage):
    with db.begin():
        share = db.get(MemoryWishAchievementShare, share_id)
        card = _published_card(db, share, actor)
        if not card:
            raise missing()
        return _render(db, card, storage, share=share)


def revoke(db, actor, share_id):
    with db.begin():
        share = db.get(MemoryWishAchievementShare, share_id, with_for_update=True)
        if not share or share.is_del or share.sender_user_id != actor:
            raise missing()
        if share.revoked_at is None:
            share.revoked_at = now_utc()
            stamp(share, actor)


def list_cards(db, actor, direction, kind, page, size, sort, storage):
    card = MemoryWishAchievement
    with db.begin():
        if direction == "earned":
            rows = [(item, None) for item in db.scalars(select(card).where(
                card.recipient_user_id == actor, card.is_del.is_(False),
            ))]
        else:
            shares = db.scalars(select(MemoryWishAchievementShare).where(
                MemoryWishAchievementShare.recipient_user_id == actor,
                MemoryWishAchievementShare.is_del.is_(False),
                MemoryWishAchievementShare.revoked_at.is_(None),
            ))
            rows = [(item, share) for share in shares if (item := _published_card(db, share, actor))]
        rows = [(item, share) for item, share in rows if kind is None or item.kind == kind]
        rows.sort(key=lambda pair: (utc((pair[1] or pair[0]).created_at), (pair[1] or pair[0]).id),
                  reverse=sort != "created_at_asc")
        start = (page - 1) * size
        return page_data([_render(db, item, storage, share=share)
                          for item, share in rows[start:start + size]], page, size, len(rows))
