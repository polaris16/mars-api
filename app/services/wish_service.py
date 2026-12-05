"""[新增] 按录音授权投影心愿，保存个人标记和唯一实现记录。"""

from collections import defaultdict
from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy import func, select

from app.models import (
    FamilyPrompt, FamilyPromptPermission, MemoryFragment, MemorySession, MemorySourceRevision,
    MemoryWish, MemoryWishAchievement, MemoryWishEvidence, MemoryWishFeedback,
    MemoryWishFulfillment, MemoryWishShareSetting, User,
)
from app.schemas.memory_processing import TextRange
from app.services import family_prompt_service, wish_processing
from app.services.benefit_common import BenefitError, now_utc, page_data, stamp, utc
from app.services.memory_service import MemoryService
from app.services.memory_validation_queue import lock_owner
from app.services.memory_versions import active_draft, current_source, source_audio_segments
from app.services.narrative_organization import audio_ranges_for_text
from app.services.user_relationship_service import UserRelationshipService

MILESTONES = (5, 10, 20, 50, 99)


def missing():
    return BenefitError(404, "wish_not_found", "心愿资源不存在")


def conflict(code, message):
    return BenefitError(409, code, message)


def _enabled_settings():
    setting = MemoryWishShareSetting
    return select(setting).where(
        setting.is_del.is_(False), setting.revoked_at.is_(None),
        UserRelationshipService.active_contact_exists(
            setting.owner_user_id, setting.recipient_user_id, now_utc(),
            relationship_id=setting.source_relationship_id,
        ),
    )


def setting_list(db, owner, page, size, sort):
    query = _enabled_settings().where(MemoryWishShareSetting.owner_user_id == owner)
    ordering = (MemoryWishShareSetting.created_at, MemoryWishShareSetting.id)
    if sort != "created_at_asc":
        ordering = tuple(column.desc() for column in ordering)
    with db.begin():
        total = db.scalar(select(func.count()).select_from(query.subquery()))
        rows = db.scalars(query.order_by(*ordering).offset((page - 1) * size).limit(size))
        return page_data([{"contact_user_id": item.recipient_user_id, "enabled": True,
                           "created_at": item.created_at} for item in rows], page, size, total)


def set_enabled(db, owner, recipient, enabled):
    if owner == recipient:
        raise missing()
    setting = MemoryWishShareSetting
    with db.begin():
        relation = UserRelationshipService.lock_active_contact(db, owner, recipient)
        if enabled and not relation:
            raise missing()
        previous = db.scalar(select(setting).where(
            setting.owner_user_id == owner, setting.recipient_user_id == recipient,
            setting.revoked_at.is_(None), setting.is_del.is_(False),
        ).with_for_update())
        if previous and enabled and previous.source_relationship_id == relation.id:
            return {"contact_user_id": recipient, "enabled": True, "created_at": previous.created_at}
        if previous:
            previous.revoked_at = now_utc()
            stamp(previous, owner)
            db.flush()
        if not enabled:
            return {"contact_user_id": recipient, "enabled": False}
        row = setting(owner_user_id=owner, recipient_user_id=recipient, source_relationship_id=relation.id,
                      created_by=owner, updated_by=owner)
        db.add(row)
        db.flush()
        return {"contact_user_id": recipient, "enabled": True, "created_at": row.created_at}


def _authorized_snapshots(db, recipient, stories):
    prompt = FamilyPrompt
    records = db.execute(select(prompt, FamilyPromptPermission)
        .join(FamilyPromptPermission, FamilyPromptPermission.id == prompt.permission_id)
        .where(
            prompt.memory_session_id.in_(stories), prompt.sender_user_id == recipient,
            prompt.status == "sent", prompt.is_del.is_(False), prompt.completed_at.is_not(None),
            prompt.story_share_revoked_at.is_(None),
        ))
    return {
        row.memory_session_id: set(row.shared_fragment_ids or ())
        for row, permission in records if family_prompt_service._effective(db, permission)
    }


def _evidence(db, ids, *, viewer=None):
    if not ids:
        return {}
    query = wish_processing.evidence_query().where(MemoryWishEvidence.wish_id.in_(ids))
    if viewer is not None:
        query = query.where(
            MemoryWishEvidence.share_eligible.is_(True), MemoryFragment.is_private.is_(False),
            MemorySession.visibility.is_distinct_from("secret"),
        )
    records = db.execute(query.order_by(MemoryWishEvidence.id)).all()
    allowed = set()
    snapshots = {}
    if viewer is not None:
        sessions = {story.id for _, _, story in records}
        for session_id in sorted(sessions):
            try:
                MemoryService()._session_access(db, viewer, session_id)
                allowed.add(session_id)
            except HTTPException as exc:
                if exc.status_code != 404:
                    raise
        snapshots = _authorized_snapshots(db, viewer, sessions - allowed)
    grouped = defaultdict(list)
    for row, fragment, story in records:
        if viewer is None or story.id in allowed or fragment.id in snapshots.get(story.id, ()):
            grouped[row.wish_id].append(row)
    return grouped


def _fulfilled(db, ids):
    return {row.wish_id: row for row in db.scalars(select(MemoryWishFulfillment).where(
        MemoryWishFulfillment.wish_id.in_(ids), MemoryWishFulfillment.is_del.is_(False),
    ))}


def _feedback(db, ids, viewer):
    query = select(MemoryWishFeedback).where(
        MemoryWishFeedback.wish_id.in_(ids), MemoryWishFeedback.actor_user_id == viewer,
        MemoryWishFeedback.is_del.is_(False),
    ).order_by(MemoryWishFeedback.id)
    return {row.wish_id: row for row in db.scalars(query)}


def _wish_query():
    return select(MemoryWish).join(User, User.id == MemoryWish.owner_user_id).where(
        MemoryWish.is_del.is_(False), User.is_del.is_(False),
    )


def _own(db, actor, wish_id):
    row = db.scalar(_wish_query().where(MemoryWish.id == wish_id, MemoryWish.owner_user_id == actor))
    if not row:
        raise missing()
    return row


def _received(db, actor, wish_id, *, lock=False):
    query = _wish_query().where(
        MemoryWish.id == wish_id,
        MemoryWish.owner_user_id.in_(
            _enabled_settings().where(MemoryWishShareSetting.recipient_user_id == actor)
            .with_only_columns(MemoryWishShareSetting.owner_user_id)
        ),
    )
    row = db.scalar(query.with_for_update(of=MemoryWish) if lock else query)
    if row is None:
        raise missing()
    evidence = _evidence(db, [row.id], viewer=actor).get(row.id)
    if not evidence:
        raise missing()
    return row, evidence


def _render(wish, evidence, fulfillment=None, *, owner=None, actor=None, mark=None, detail=False):
    projection = wish_processing.project(evidence)
    payload = {"id": wish.id, **projection}
    if owner is None:
        payload["status"] = "active" if evidence else "archived"
    else:
        payload["status"] = mark.status if mark else "pending"
        payload["owner"] = {"id": owner.id, "display_name": owner.display_name,
                            "avatar_url": owner.avatar_url}
        if mark and mark.status == "invalid":
            payload["review_outdated"] = bool(
                {row.audio_content_sha256 for row in evidence}.difference(mark.seen_expression_keys)
            )
    if fulfillment:
        if owner is not None:
            payload["status"] = "fulfilled"
            payload["review_outdated"] = False
        payload["fulfilled_at"] = fulfillment.fulfilled_at
        if detail and actor in (wish.owner_user_id, fulfillment.actor_user_id):
            payload["fulfilled_by_user_id"], payload["note"] = fulfillment.actor_user_id, fulfillment.note
    return payload


def list_wishes(db, actor, page, size, sort, *, received=False, owner_id=None, statuses=None, fulfilled=None):
    query = _wish_query()
    if received:
        query = query.where(MemoryWish.owner_user_id.in_(
            _enabled_settings().where(MemoryWishShareSetting.recipient_user_id == actor)
            .with_only_columns(MemoryWishShareSetting.owner_user_id)
        ))
        if owner_id is not None:
            query = query.where(MemoryWish.owner_user_id == owner_id)
    else:
        query = query.where(MemoryWish.owner_user_id == actor)
    with db.begin():
        rows = list(db.scalars(query))
        ids = [item.id for item in rows]
        evidence = _evidence(db, ids, viewer=actor if received else None)
        fulfillment = _fulfilled(db, ids)
        marks = _feedback(db, ids, actor) if received else {}
        owners = {row.id: row for row in db.scalars(
            select(User).where(User.id.in_({wish.owner_user_id for wish in rows}))
        )} if received else {}
        data = [
            _render(row, evidence.get(row.id, ()), fulfillment.get(row.id),
                    owner=owners.get(row.owner_user_id), mark=marks.get(row.id))
            for row in rows
            if (not received or row.id in evidence)
            and (fulfilled is None or fulfilled == (row.id in fulfillment))
        ]
        fallback = ("pending", "valid") if received else ("active",)
        data = [item for item in data if item["status"] in (statuses or fallback)]
        minimum = datetime.min.replace(tzinfo=timezone.utc)
        if sort == "id_desc":
            data.sort(key=lambda item: item["id"], reverse=True)
        else:
            data.sort(key=lambda item: (
                item["strength"] if sort == "default" else 0,
                item["last_expressed_at"] or minimum, item["id"],
            ), reverse=True)
        start = (page - 1) * size
        return page_data(data[start:start + size], page, size, len(data))


def detail(db, actor, wish_id, *, received=False):
    with db.begin():
        if received:
            row, evidence = _received(db, actor, wish_id)
            owner = db.get(User, row.owner_user_id)
            mark = _feedback(db, [row.id], actor).get(row.id)
        else:
            row = _own(db, actor, wish_id)
            evidence = _evidence(db, [row.id]).get(row.id, ())
            owner = mark = None
        return _render(row, evidence, _fulfilled(db, [row.id]).get(row.id),
                       owner=owner, actor=actor, mark=mark, detail=True)


def evidence_page(db, actor, wish_id, page, size, sort):
    with db.begin():
        _own(db, actor, wish_id)
        rows = _evidence(db, [wish_id]).get(wish_id, [])
        rows.sort(key=lambda item: (utc(item.created_at), item.id), reverse=sort != "created_at_asc")
        start = (page - 1) * size
        result = []
        for row in rows[start:start + size]:
            fragment = db.get(MemoryFragment, row.fragment_id)
            source = db.get(MemorySourceRevision, row.source_revision_id)
            interval = TextRange(start_offset=row.source_start_offset, end_offset=row.source_end_offset)
            fields = ("id", "fragment_id", "source_revision_id", "draft_version_id", "source_quote",
                      "source_start_offset", "source_end_offset", "draft_ranges", "expression_weight",
                      "confidence", "expressed_at")
            result.append({
                **{key: getattr(row, key) for key in fields}, "recognized_at": row.created_at,
                "session_id": fragment.session_id, "is_private": fragment.is_private,
                "audio_ranges": [span.model_dump() for span in audio_ranges_for_text(
                    (interval,), source_audio_segments(source)
                )],
            })
        return page_data(result, page, size, len(rows))


def _lock_receive(db, actor, wish_id):
    owner_id = db.scalar(_wish_query().where(MemoryWish.id == wish_id)
                         .with_only_columns(MemoryWish.owner_user_id))
    if owner_id is None or not UserRelationshipService.lock_active_contact(db, owner_id, actor):
        raise missing()
    if not lock_owner(db, actor):
        raise missing()
    return _received(db, actor, wish_id, lock=True)


def feedback(db, actor, wish_id, status, key):
    with db.begin():
        row, evidence = _lock_receive(db, actor, wish_id)
        model = MemoryWishFeedback
        previous = db.scalar(select(model).where(
            model.wish_id == wish_id, model.actor_user_id == actor, model.request_id == key,
        ))
        if previous and (previous.is_del or previous.status != status):
            raise conflict("wish_request_conflict", "该请求标识已用于其他标记")
        done = _fulfilled(db, [wish_id]).get(wish_id)
        if previous is None and done is None:
            previous = model(
                wish_id=wish_id, actor_user_id=actor, status=status, request_id=key,
                seen_expression_keys=sorted({item.audio_content_sha256 for item in evidence}),
                created_by=actor, updated_by=actor,
            )
            db.add(previous)
        return _render(row, evidence, done, owner=db.get(User, row.owner_user_id), mark=previous)


def fulfill(db, actor, wish_id, note, key):
    with db.begin():
        _, evidence = _lock_receive(db, actor, wish_id)
        done = _fulfilled(db, [wish_id]).get(wish_id)
        created = done is None
        if done and done.actor_user_id == actor and done.request_id == key and done.note != note:
            raise conflict("wish_request_conflict", "该请求标识已用于其他实现说明")
        if created:
            done = MemoryWishFulfillment(
                wish_id=wish_id, actor_user_id=actor, visible_evidence_id=evidence[0].id,
                note=note, request_id=key, fulfilled_at=now_utc(), created_by=actor, updated_by=actor,
            )
            db.add(done)
            db.flush()
            db.add(MemoryWishAchievement(
                recipient_user_id=actor, kind="fulfilled", fulfillment_id=done.id,
                title="心愿成就", body="我和家人一起实现了一个心愿。",
            ))
            count = db.scalar(select(func.count(MemoryWishFulfillment.id)).where(
                MemoryWishFulfillment.actor_user_id == actor, MemoryWishFulfillment.is_del.is_(False),
            ))
            if count in MILESTONES:
                db.add(MemoryWishAchievement(
                    recipient_user_id=actor, kind="milestone", milestone_count=count,
                    title="心愿里程碑", body=f"您已经帮家人实现 {count} 个心愿。",
                    published_at=now_utc(),
                ))
            db.flush()
        achievement_id = None
        if done.actor_user_id == actor:
            achievement_id = db.scalar(select(MemoryWishAchievement.id).where(
                MemoryWishAchievement.fulfillment_id == done.id, MemoryWishAchievement.is_del.is_(False),
            ))
        return {"status": "fulfilled", "fulfilled_at": done.fulfilled_at,
                "achievement_id": achievement_id}, created


def retry_analysis(db, user, session_id, fragment_id, consent, key):
    with db.begin():
        fragment, _, _ = MemoryService()._fragment_access(
            db, user.id, fragment_id, expected_session_id=session_id, lock=True,
        )
        MemoryService()._session_access(db, user.id, session_id, owner_only=True)
        source = current_source(db, fragment.id)
        draft = active_draft(db, source.id) if source else None
        if draft is None:
            raise conflict("wish_draft_required", "请先取得当前整理稿")
        return wish_processing.view_job(wish_processing.enqueue(
            db, fragment, source, draft, user.id, manual=True, consent=consent, key=key,
        ))
