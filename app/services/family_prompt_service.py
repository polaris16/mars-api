"""[新增] 好友点题授权、私有卡片和录音会话的关联。"""

# [删除-旧] import hmac
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
# [删除-旧] from sqlalchemy import func, select
from sqlalchemy import select

from app.core.config import get_settings
from app.models import (
    FamilyPrompt,
    FamilyPromptPermission,
    MediaAsset,
    MemoryContributor,
    MemoryFragment,
    MemorySession,
    Topic,
    User,
    UserRelationship,
)
from app.schemas.family_prompt import FamilyPromptSort
from app.schemas.list_sort import IdSort
from app.schemas.memory import SessionCreate
from app.services.benefit_common import page_data, select_page, utc
from app.services import memory_interview_service as interviews
# [删除-旧] from app.services.chat_service import _contact_groups, _lock_contact_group
# [删除-旧] from app.services.memory_service import CONFIRMED_UPLOAD_STATES, MemoryService, UploadItemError
from app.services.memory_service import MemoryService
from app.services.topic_service import create_private_topic
from app.services.user_topic_service import register_topic
from app.services.upload_verification import (
    CONFIRMED_UPLOAD_STATES,
    UploadItemError,
    UploadVerification,
    require_pending_upload,
    validate_file_signature,
)
from app.services.user_relationship_service import UserRelationshipService

MEDIA_PURPOSE = "family_prompt_media"


def _now():
    return datetime.now(timezone.utc)


def _missing():
    return HTTPException(404, "点题或授权不存在")


def _problem(status, code, message):
    return HTTPException(status, {"code": code, "message": message})


def _stamp(row, actor, now):
    row.updated_by, row.updated_at = actor, now


def _person(user):
    return {"id": user.id, "display_name": user.display_name, "avatar_url": user.avatar_url}


def _state(row):
    if row.completed_at is not None:
        return "completed"
    if row.first_recorded_at is not None:
        return "recorded"
    return "in_progress" if row.started_at is not None else "not_started"


# [删除-旧] 定向好友有效性查询迁入关系 Service。
# def _active_contact(relationship_id, recipient, sender, now):
#     rel = UserRelationship
#     return (
#         select(rel.id)
#         .where(
#             rel.id == relationship_id,
#             rel.subject_user_id == recipient,
#             rel.related_user_id == sender,
#             rel.relationship_type == "contact",
#             rel.relation_code == "contact_of",
#             rel.is_del.is_(False),
#             UserRelationshipService._current_contact(now),
#             select(User.id).where(User.id == recipient, User.is_del.is_(False)).exists(),
#             select(User.id).where(User.id == sender, User.is_del.is_(False)).exists(),
#         )
#         .exists()
#     )


def _effective(db, permission):
    return (
        not permission.is_del
        and permission.revoked_at is None
        and db.scalar(
            select(
                UserRelationshipService.active_contact_exists(
                    permission.recipient_user_id,
                    permission.sender_user_id,
                    _now(),
                    relationship_id=permission.source_relationship_id,
                )
            )
        )
    )


def _permission_view(db, row):
    status = "revoked" if row.revoked_at else "active" if _effective(db, row) else "inactive"
    return {
        "id": row.id,
        "recipient": _person(db.get(User, row.recipient_user_id)),
        "sender": _person(db.get(User, row.sender_user_id)),
        "status": status,
    }


def _permission(db, permission_id, actor, *, recipient, lock=False):
    party = (
        FamilyPromptPermission.recipient_user_id
        if recipient
        else FamilyPromptPermission.sender_user_id
    )
    stmt = select(FamilyPromptPermission).where(
        FamilyPromptPermission.id == permission_id,
        party == actor,
        FamilyPromptPermission.is_del.is_(False),
    )
    row = db.scalar(stmt)
    if row is None:
        raise _missing()
    if lock:
        # 解除好友和点题写入按同样的顺序取得关系组锁。
        pair = db.scalar(
            select(UserRelationship.relationship_pair_id).where(
                UserRelationship.id == row.source_relationship_id,
            )
        )
        # [删除-旧] _lock_contact_group(db, pair)
        if pair is not None:
            UserRelationshipService.lock_relationship_group(db, pair)
        row = db.scalar(stmt.with_for_update().execution_options(populate_existing=True))
        if row is None:
            raise _missing()
    return row


def _require_active(db, permission, *, hide=False):
    if not _effective(db, permission):
        if hide:
            raise _missing()
        raise _problem(403, "family_prompt_permission_inactive", "点题授权已失效")


# [删除-旧] def permissions(db, actor, direction, page, size):
def permissions(db, actor, direction, page, size, *, sort: IdSort = "default"):
    party = (
        FamilyPromptPermission.recipient_user_id
        if direction == "granted"
        else FamilyPromptPermission.sender_user_id
    )
    with db.begin():
        stmt = select(FamilyPromptPermission).where(
            party == actor, FamilyPromptPermission.is_del.is_(False)
        )
        if direction == "received":
            stmt = stmt.where(
                FamilyPromptPermission.revoked_at.is_(None),
                UserRelationshipService.active_contact_exists(
                    FamilyPromptPermission.recipient_user_id,
                    FamilyPromptPermission.sender_user_id,
                    _now(),
                    relationship_id=FamilyPromptPermission.source_relationship_id,
                ),
            )
        # [删除-旧] total = db.scalar(select(func.count()).select_from(stmt.subquery()))
        # rows = db.scalars(
        #     stmt.order_by(FamilyPromptPermission.id.desc()).offset((page - 1) * size).limit(size)
        # )
        # [修改] 默认授权 ID 倒序，权限过滤后再排序和分页。
        column = FamilyPromptPermission.id
        order = column.asc() if sort == "id_asc" else column.desc()
        rows, page, size, total = select_page(
            db, stmt.order_by(order), page, size, paginate_results=True
        )
        return page_data([_permission_view(db, row) for row in rows], page, size, total)


def grant_permission(db, actor, sender):
    if actor == sender:
        raise _missing()
    with db.begin():
        # [删除-旧] 通过聊天模块查找和锁定好友关系。
        # query = _contact_groups(actor, sender, _now()).order_by(UserRelationship.id.desc()).limit(1)
        # pair = db.scalar(query)
        # if pair is None:
        #     raise _missing()
        # _lock_contact_group(db, pair)
        # relation = db.scalar(
        #     query.where(UserRelationship.relationship_pair_id == pair).with_only_columns(
        #         UserRelationship.id
        #     )
        # )
        # if relation is None or not db.scalar(
        #     select(_active_contact(relation, actor, sender, _now()))
        # ):
        #     raise _missing()

        # [修改] 加锁并复核原好友组，授权仍绑定在接收者方向的关系记录。
        relation = UserRelationshipService.lock_active_contact(db, actor, sender)
        if relation is None:
            raise _missing()
        row = db.scalar(
            select(FamilyPromptPermission).where(
                FamilyPromptPermission.source_relationship_id == relation.id,
                FamilyPromptPermission.recipient_user_id == actor,
                FamilyPromptPermission.sender_user_id == sender,
                FamilyPromptPermission.revoked_at.is_(None),
                FamilyPromptPermission.is_del.is_(False),
            )
        )
        created = row is None
        if created:
            row = FamilyPromptPermission(
                source_relationship_id=relation.id,
                recipient_user_id=actor,
                sender_user_id=sender,
                created_by=actor,
                updated_by=actor,
            )
            db.add(row)
            db.flush()
        return _permission_view(db, row), created


def revoke_permission(db, actor, permission_id):
    with db.begin():
        row = _permission(db, permission_id, actor, recipient=True, lock=True)
        if row.revoked_at is None:
            row.revoked_at = _now()
            _stamp(row, actor, row.revoked_at)
        return _permission_view(db, row)


def _card(db, row, actor, storage=None, *, detail=False):
    sender = db.get(User, row.sender_user_id)
    topic = db.get(Topic, row.topic_id)
    result = {
        "id": row.id,
        "title": row.title,
        "message": row.message,
        "status": row.status,
        "sent_at": row.sent_at,
        "sender": _person(sender),
        "topic_id": topic.id,
        "media_count": len(topic.media_asset_ids or []),
    }
    if actor == row.recipient_user_id:
        result.update(recording_status=_state(row), session_id=row.memory_session_id)
    if row.completed_at is not None:
        result.update(recording_status="completed", completed_at=utc(row.completed_at))
    if storage is not None and row.media_asset_id is not None and row.status != "withdrawn":
        asset = db.get(MediaAsset, row.media_asset_id)
        if asset is not None and not asset.is_del and asset.upload_status == "attached":
            media = {"type": asset.media_type}
            if asset.media_type == "image" or detail:
                view = MemoryService._asset_response(asset, storage)
                media.update(
                    preview_url=view.download_url if asset.media_type == "image" else None,
                    download_url=view.download_url if detail else None,
                    url_expires_at=view.url_expires_at,
                )
            result["media"] = media
    return result


def create_prompt(db, actor, body):
    with db.begin():
        # 同一发送者的幂等键跨授权共用，锁住账号再检查或写入。
        if (
            db.scalar(
                select(User.id).where(User.id == actor, User.is_del.is_(False)).with_for_update()
            )
            is None
        ):
            raise _missing()
        stmt = select(FamilyPrompt).where(
            FamilyPrompt.sender_user_id == actor,
            FamilyPrompt.client_prompt_id == body.client_prompt_id,
        )
        permission = _permission(db, body.permission_id, actor, recipient=False, lock=True)
        _require_active(db, permission)
        row = db.scalar(stmt)
        if row is not None:
            if row.is_del or (row.permission_id, row.title, row.message) != (
                body.permission_id,
                body.title,
                body.message,
            ):
                raise _problem(409, "family_prompt_id_conflict", "同一请求标识已用于另一点题")
            return _card(db, row, actor), False
        topic = create_private_topic(
            db, "family_prompt", permission.recipient_user_id, body.title,
            body.message or body.title, actor=actor, enabled=False,
        )
        row = FamilyPrompt(
            topic_id=topic.id,
            permission_id=permission.id,
            recipient_user_id=permission.recipient_user_id,
            sender_user_id=actor,
            client_prompt_id=body.client_prompt_id,
            title=body.title,
            message=body.message,
            created_by=actor,
            updated_by=actor,
        )
        db.add(row)
        db.flush()
        return _card(db, row, actor), True


# [删除-旧] def _prompt(db, actor, prompt_id, *, recipient=False, lock=False):
def _prompt(db, actor, prompt_id, *, recipient=False, lock=False, lock_story=False):
    party = FamilyPrompt.recipient_user_id if recipient else FamilyPrompt.sender_user_id
    needs_sent = recipient or lock_story
    stmt = select(FamilyPrompt).where(
        FamilyPrompt.id == prompt_id,
        party == actor,
        FamilyPrompt.is_del.is_(False),
    )
    row = db.scalar(stmt)
    if row is None or (needs_sent and row.status != "sent"):
        raise _missing()
    permission = _permission(db, row.permission_id, actor, recipient=recipient, lock=lock)
    _require_active(db, permission, hide=recipient or lock_story)
    if lock_story:
        # 保存录音先锁故事再更新点题。这里复用同样的顺序，避免完成和续录互相等待。
        row = db.scalar(stmt.execution_options(populate_existing=True))
        if row is None or row.status != "sent":
            raise _missing()
        if row.memory_session_id is not None:
            db.get(MemorySession, row.memory_session_id, with_for_update=True, populate_existing=True)
    if lock:
        row = db.scalar(stmt.with_for_update().execution_options(populate_existing=True))
        if row is None or (needs_sent and row.status != "sent"):
            raise _missing()
    return row


# [删除-旧] def list_prompts(db, actor, direction, recording_status, page, size, storage):
def list_prompts(
    db, actor, direction, recording_status, page, size, storage, *, sort: FamilyPromptSort = "default"
):
    received = direction == "received"
    party = FamilyPrompt.recipient_user_id if received else FamilyPrompt.sender_user_id
    with db.begin():
        stmt = (
            select(FamilyPrompt)
            .join(
                FamilyPromptPermission,
                FamilyPromptPermission.id == FamilyPrompt.permission_id,
            )
            .where(party == actor, FamilyPrompt.is_del.is_(False))
        )
        if received:
            stmt = stmt.where(
                FamilyPrompt.status == "sent",
                FamilyPromptPermission.is_del.is_(False),
                FamilyPromptPermission.revoked_at.is_(None),
                UserRelationshipService.active_contact_exists(
                    FamilyPrompt.recipient_user_id,
                    FamilyPrompt.sender_user_id,
                    _now(),
                    relationship_id=FamilyPromptPermission.source_relationship_id,
                ),
            )
            if recording_status != "completed":
                stmt = stmt.where(FamilyPrompt.completed_at.is_(None))
            if recording_status == "not_started":
                stmt = stmt.where(FamilyPrompt.started_at.is_(None))
            elif recording_status == "in_progress":
                stmt = stmt.where(
                    FamilyPrompt.started_at.is_not(None), FamilyPrompt.first_recorded_at.is_(None)
                )
            elif recording_status == "recorded":
                stmt = stmt.where(FamilyPrompt.first_recorded_at.is_not(None))
        if recording_status == "completed":
            stmt = stmt.where(FamilyPrompt.completed_at.is_not(None))
        elif not received and recording_status is not None:
            raise HTTPException(422, "录音状态仅可用于接收列表")
        # [删除-旧] total = db.scalar(select(func.count()).select_from(stmt.subquery()))
        # sort = FamilyPrompt.sent_at if received else FamilyPrompt.created_at
        # rows = db.scalars(
        #     stmt.order_by(sort.desc(), FamilyPrompt.id.desc()).offset((page - 1) * size).limit(size)
        # )
        # [修改] 收件默认按发送时间，发送记录默认按创建时间，未发送的草稿排在发送时间排序的末尾。
        by_sent_time = sort.startswith("sent_at_") or (received and sort == "default")
        column = FamilyPrompt.sent_at if by_sent_time else FamilyPrompt.created_at
        order = column.asc() if sort.endswith("_asc") else column.desc()
        if by_sent_time and not received:
            order = order.nulls_last()
        rows, page, size, total = select_page(
            db, stmt.order_by(order, FamilyPrompt.id.desc()), page, size, paginate_results=True
        )
        return page_data(
            [
                _card(
                    db,
                    row,
                    actor,
                    storage
                    if received or _effective(db, db.get(FamilyPromptPermission, row.permission_id))
                    else None,
                )
                for row in rows
            ],
            page,
            size,
            total,
        )


def detail_prompt(db, actor, prompt_id, storage):
    with db.begin():
        row = db.get(FamilyPrompt, prompt_id)
        if row is None or row.is_del or actor not in {row.sender_user_id, row.recipient_user_id}:
            raise _missing()
        if actor == row.recipient_user_id:
            row = _prompt(db, actor, prompt_id, recipient=True, lock=True)
        elif not _effective(db, db.get(FamilyPromptPermission, row.permission_id)):
            storage = None
        return _card(db, row, actor, storage, detail=True)


def _release(db, asset_id, actor, now):
    asset = db.get(MediaAsset, asset_id, with_for_update=True) if asset_id is not None else None
    if asset is not None:
        asset.upload_status = "uploaded"
        asset.purge_after = now + timedelta(days=30)
        _stamp(asset, actor, now)


def withdraw_prompt(db, actor, prompt_id):
    with db.begin():
        row = db.scalar(
            select(FamilyPrompt)
            .where(
                FamilyPrompt.id == prompt_id,
                FamilyPrompt.sender_user_id == actor,
            )
            .with_for_update()
        )
        if row is None:
            raise _missing()
        if row.status != "withdrawn" and not row.is_del:
            now = _now()
            if row.status == "draft":
                row.is_del = True
            else:
                row.status, row.withdrawn_at = "withdrawn", now
            topic = db.get(Topic, row.topic_id, with_for_update=True)
            if topic.media_asset_ids:
                for asset_id in sorted(topic.media_asset_ids):
                    _release(db, asset_id, actor, now)
                topic.media_asset_ids = []
                topic.media_version += 1
            topic.is_enabled = False
            topic.is_del = row.is_del
            _stamp(topic, actor, now)
            _stamp(row, actor, now)
        return {"id": row.id, "deleted": True}


def send_prompt(db, actor, prompt_id):
    with db.begin():
        row = _prompt(db, actor, prompt_id, lock=True)
        if row.status == "draft":
            topic = db.get(Topic, row.topic_id, with_for_update=True)
            row.status, row.sent_at = "sent", _now()
            topic.is_enabled = True
            _stamp(row, actor, row.sent_at)
            _stamp(topic, actor, row.sent_at)
        elif row.status != "sent":
            raise _problem(409, "family_prompt_state_conflict", "点题已撤回")
        # [新增] 成功送达才登记给接收者，重发保留已设置的标记。
        register_topic(db, row.recipient_user_id, row.topic_id, actor=actor)
        return _card(db, row, actor)


def start_recording(db, actor, prompt_id):
    with db.begin():
        row = _prompt(db, actor, prompt_id, recipient=True, lock=True)
        if row.started_at is not None:
            memory = (
                db.get(MemorySession, row.memory_session_id)
                if row.memory_session_id is not None
                else None
            )
            if memory is None or memory.is_del:
                raise _problem(409, "recording_session_deleted", "点题关联的会话已删除")
            return {"session_id": memory.id, "recording_status": _state(row)}, False
        memory = MemoryService.insert_session(
            db, actor, SessionCreate(title=row.title, visibility="private", topic_id=row.topic_id)
        )
        row.started_at, row.memory_session_id = _now(), memory.id
        _stamp(row, actor, row.started_at)
        return {"session_id": memory.id, "recording_status": _state(row)}, True


def _completed_view(row):
    revoked_at = row.story_share_revoked_at
    return {
        "id": row.id,
        "recording_status": "completed",
        "completed_at": utc(row.completed_at),
        "story_share_revoked_at": utc(revoked_at) if revoked_at is not None else None,
    }


def _story_session(db, prompt):
    if prompt.memory_session_id is None:
        return None
    story = db.get(MemorySession, prompt.memory_session_id)
    if story is None or story.is_del or story.owner_user_id != prompt.recipient_user_id:
        return None
    return story


def _story_recordings(prompt):
    # 只提供老人本人保存的有效录音。会话成员、附件和其他素材均沿用原私有权限。
    return (
        select(MemoryFragment, MediaAsset)
        .join(MediaAsset, MediaAsset.id == MemoryFragment.source_asset_id)
        .join(MemoryContributor, MemoryContributor.id == MemoryFragment.contributor_id)
        .where(
            MemoryFragment.session_id == prompt.memory_session_id,
            MemoryFragment.source_type == "audio",
            MemoryFragment.is_del.is_(False),
            MemoryContributor.session_id == prompt.memory_session_id,
            MemoryContributor.account_user_id == prompt.recipient_user_id,
            MemoryContributor.contributor_type == "owner",
            MemoryContributor.is_del.is_(False),
            MediaAsset.uploaded_by_user_id == prompt.recipient_user_id,
            MediaAsset.media_type == "audio",
            MediaAsset.purpose.in_(("source", "recording")),
            MediaAsset.is_del.is_(False),
            MediaAsset.upload_status.in_(CONFIRMED_UPLOAD_STATES),
        )
        .order_by(MemoryFragment.sequence_no, MemoryFragment.id)
    )


# [新增] 分享与访谈使用同一冻结范围，并各自复核有效性。
def _shared_story_recordings(prompt):
    return _story_recordings(prompt).where(
        MemoryFragment.id.in_(prompt.shared_fragment_ids),
        MemoryFragment.is_private.is_(False),
    )


# [删除-旧] def complete_story(db, actor, prompt_id):
def complete_story(db, actor, prompt_id, options=None):
    """[新增] 由接收者完成任务并固定本次分享的片段范围。"""
    with db.begin():
        prompt = _prompt(db, actor, prompt_id, recipient=True, lock=True, lock_story=True)
        if prompt.completed_at is not None:
            return _completed_interview(db, prompt, _story_session(db, prompt), options)
        story = _story_session(db, prompt)
        if story is None or prompt.first_recorded_at is None:
            raise _problem(409, "family_prompt_recording_required", "请先保存至少一段录音")
        # [删除-旧] fragment_ids = list(db.scalars(_story_recordings(prompt).with_only_columns(MemoryFragment.id)))
        # [新增] 隐私录音满足完成条件，但不能进入分享快照。
        recordings = db.execute(_story_recordings(prompt).with_only_columns(
            MemoryFragment.id, MemoryFragment.is_private,
        )).all()
        if not recordings:
            raise _problem(409, "family_prompt_recording_required", "请先保存至少一段录音")
        shared_fragment_ids = [fragment_id for fragment_id, private in recordings if not private]
        if story.visibility == "secret" and shared_fragment_ids:
            raise _problem(409, "family_prompt_story_secret", "仅自己可见的故事无法分享")
        prompt.completed_at = _now()
        prompt.shared_fragment_ids = shared_fragment_ids
        _stamp(prompt, actor, prompt.completed_at)
        return _completed_interview(db, prompt, story, options)


def _completed_interview(db, prompt, story, options):
    """[新增] 访谈暂不可用时仍保存点题完成和原分享快照。"""
    result = _completed_view(prompt)
    # [删除-旧] if (
    # [删除-旧]     not prompt.shared_fragment_ids or not get_settings().ai_interview_enabled
    # [删除-旧]     or (options and not options.generate_interview)
    # [删除-旧] ):
    # [删除-旧]     return result
    # [删除-旧] try:
    # [删除-旧]     with db.begin_nested():
    # [删除-旧]         if story is None:
    # [删除-旧]             raise interviews.missing()
    # [删除-旧]         job = interviews.request_generation(
    # [删除-旧]             db, story, prompt.shared_fragment_ids, prompt_id=prompt.id,
    # [删除-旧]             allow_external=bool(options and options.allow_external_processing),
    # [删除-旧]         )
    # [删除-旧]         result["interview_job_id"] = job.id
    # [删除-旧] except HTTPException as exc:
    # [删除-旧]     if options is not None:
    # [删除-旧]         result["interview_error_code"] = (
    # [删除-旧]             exc.detail.get("code") if isinstance(exc.detail, dict) else "interview_source_changed"
    # [删除-旧]         )

    # [新增] 关闭功能或仅保存隐私录音时，无请求体的旧调用保留原响应。
    if options is None and (
        not prompt.shared_fragment_ids or not get_settings().ai_interview_enabled
    ):
        return result
    state = _interview_state(db, prompt, story)
    if state["status"] == "not_requested" and (options is None or options.generate_interview):
        try:
            with db.begin_nested():
                sources = list(db.scalars(
                    _shared_story_recordings(prompt).with_only_columns(MemoryFragment.id)
                ))
                job = interviews.request_generation(
                    db, story, sources, prompt_id=prompt.id,
                    allow_external=bool(options and options.allow_external_processing),
                )
            state = _interview_job_state(job)
        except HTTPException as exc:
            error_code = (
                exc.detail.get("code") if isinstance(exc.detail, dict) else "interview_source_changed"
            )
            state = {"status": "failed", "can_retry": True, "error_code": error_code}
    result["interview"] = state
    if state.get("job"):
        result["interview_job_id"] = state["job"]["id"]
    if state.get("error_code"):
        result["interview_error_code"] = state["error_code"]
    return result


# [新增] 点题历史中可恢复查询首轮追问，模型错误从任务表回显。
def _interview_job_state(job):
    view = interviews.job_view(job)
    enabled = get_settings().ai_interview_enabled
    status = view["status"]
    error_code = view["error_code"]
    if status == "succeeded":
        status = "question_ready" if view["question_id"] is not None else "no_question"
    elif status in interviews.ACTIVE and not enabled:
        status, error_code = "disabled", "interview_disabled"
    return {
        "status": status,
        "can_retry": enabled and status in ("failed", "cancelled"),
        "error_code": error_code,
        "job": view,
    }


def _interview_state(db, prompt, story):
    if prompt.completed_at is None:
        return {"status": "not_started", "can_retry": False}
    if not prompt.shared_fragment_ids:
        return {"status": "no_eligible_recording", "can_retry": False}
    if story is None:
        return {"status": "failed", "can_retry": False, "error_code": "interview_source_changed"}
    job = interviews.latest_family_job(db, story.id, prompt.id)
    if job is not None:
        state = _interview_job_state(job)
        if state["can_retry"]:
            eligible = _shared_story_recordings(prompt).where(
                MemoryFragment.id.in_(job.input_payload["fragment_ids"])
            )
            state["can_retry"] = db.scalar(
                eligible.with_only_columns(MemoryFragment.id).limit(1)
            ) is not None
        return state
    if not get_settings().ai_interview_enabled:
        return {"status": "disabled", "can_retry": False, "error_code": "interview_disabled"}
    eligible = _shared_story_recordings(prompt).with_only_columns(MemoryFragment.id).limit(1)
    if db.scalar(eligible) is None:
        return {"status": "no_eligible_recording", "can_retry": False}
    return {"status": "not_requested", "can_retry": True}


def read_interview_state(db, actor, prompt_id):
    with db.begin():
        prompt = _prompt(db, actor, prompt_id, recipient=True)
        story = _story_session(db, prompt)
        state = _interview_state(db, prompt, story)
        if state["status"] == "not_requested" and interviews.open_generation(db, story.id):
            state.update(status="failed", error_code="interview_already_open")
        return state


def read_shared_story(db, actor, prompt_id, storage):
    """[新增] 只给原发起人签发本次分享的录音链接。"""
    with db.begin():
        prompt = _prompt(db, actor, prompt_id, lock=True, lock_story=True)
        story = _story_session(db, prompt)
        if (
            prompt.completed_at is None
            or prompt.story_share_revoked_at is not None
            or story is None
            or (story.visibility == "secret" and prompt.shared_fragment_ids)
        ):
            raise _missing()
        # [删除-旧] recordings = db.execute(
        # [删除-旧]     _story_recordings(prompt).where(
        # [删除-旧]         MemoryFragment.id.in_(prompt.shared_fragment_ids),
        # [删除-旧]         MemoryFragment.is_private.is_(False),
        # [删除-旧]     )
        # [删除-旧] ).all()
        recordings = db.execute(_shared_story_recordings(prompt)).all()
        if not recordings and prompt.shared_fragment_ids:
            raise _missing()
        fragments = []
        for fragment, asset in recordings:
            media = MemoryService._asset_response(asset, storage)
            fragments.append(
                {
                    "id": fragment.id,
                    "sequence_no": fragment.sequence_no,
                    "transcript": (
                        fragment.transcript_edited
                        if fragment.transcript_edited is not None
                        else fragment.transcript_raw
                    ),
                    "audio_url": media.download_url,
                    "duration_ms": media.duration_ms,
                    "url_expires_at": media.url_expires_at,
                }
            )
        return {
            "id": prompt.id,
            "title": prompt.title,
            "completed_at": utc(prompt.completed_at),
            "fragments": fragments,
        }


def revoke_story_share(db, actor, prompt_id):
    """[新增] 接收者可单独撤回分享，保留点题和完成历史。"""
    with db.begin():
        prompt = db.scalar(
            select(FamilyPrompt)
            .where(
                FamilyPrompt.id == prompt_id,
                FamilyPrompt.recipient_user_id == actor,
                FamilyPrompt.is_del.is_(False),
                FamilyPrompt.completed_at.is_not(None),
            )
            .with_for_update()
        )
        if prompt is None:
            raise _missing()
        if prompt.story_share_revoked_at is None:
            prompt.story_share_revoked_at = _now()
            _stamp(prompt, actor, prompt.story_share_revoked_at)
        return _completed_view(prompt)


def _key(actor, prompt_id, file_id):
    return f"users/{actor}/family-prompts/{prompt_id}/v2-{file_id.hex}"


def _assert_draft(row):
    if row.status != "draft":
        raise _problem(409, "family_prompt_state_conflict", "仅可修改点题草稿的媒体")


def authorize_media(db, actor, prompt_id, body, storage):
    settings = get_settings()
    limit = (
        settings.object_storage_max_image_bytes
        if body.media_type == "image"
        else settings.object_storage_max_video_bytes
    )
    if body.size_bytes > limit:
        raise HTTPException(413, "文件超过允许大小")
    key = _key(actor, prompt_id, body.client_file_id)
    expected_sha = body.sha256.lower() if body.sha256 else None
    with db.begin():
        row = _prompt(db, actor, prompt_id, lock=True)
        _assert_draft(row)
        topic = db.get(Topic, row.topic_id)
        if topic.media_asset_ids and topic.media_asset_ids != [row.media_asset_id]:
            raise _problem(409, "family_prompt_media_v2_required", "请使用话题媒体接口修改这组素材")
        asset = db.scalar(
            select(MediaAsset)
            .where(MediaAsset.object_key.in_((key, f"meike/{key}")))
            .order_by(MediaAsset.id)
        )
        if asset is not None:
            if asset.is_del:
                raise _missing()
            if (
                asset.original_filename,
                asset.media_type,
                asset.content_type,
                asset.expected_size_bytes,
                asset.expected_sha256,
            ) != (
                body.filename,
                body.media_type,
                body.content_type,
                body.size_bytes,
                expected_sha,
            ):
                raise UploadItemError(
                    409, "同一 client_file_id 已用于其他文件", code="file_id_conflict"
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
            expires = _now() + timedelta(seconds=settings.object_storage_upload_ttl_seconds)
            asset = MediaAsset(
                uploaded_by_user_id=actor,
                purpose=MEDIA_PURPOSE,
                media_type=body.media_type,
                storage_provider=target.provider,
                storage_region=target.region,
                bucket_name=target.bucket,
                storage_target_code=target.target_code,
                object_key=target.meike_user_key(key),
                original_filename=body.filename,
                content_type=body.content_type,
                expected_size_bytes=body.size_bytes,
                expected_sha256=expected_sha,
                upload_status="pending_upload",
                upload_expires_at=expires,
                purge_after=expires + timedelta(days=30),
                created_by=actor,
                updated_by=actor,
            )
            db.add(asset)
            db.flush()
        target.require_private_topic_upload()
        grant = MemoryService._signed_upload(asset, target)
    return {**grant, "status": "upload_required", "client_file_id": body.client_file_id}


def _media_asset(db, actor, prompt_id, body, *, lock=False):
    key = _key(actor, prompt_id, body.client_file_id)
    stmt = select(MediaAsset).where(
        MediaAsset.id == body.asset_id,
        MediaAsset.uploaded_by_user_id == actor,
        MediaAsset.object_key.in_((key, f"meike/{key}")),
        MediaAsset.purpose == MEDIA_PURPOSE,
        MediaAsset.is_del.is_(False),
    )
    asset = db.scalar(
        stmt.with_for_update().execution_options(populate_existing=True) if lock else stmt
    )
    if asset is None:
        raise _missing()
    return asset


def _media_result(row, asset):
    return {
        "asset_id": asset.id,
        "status": "bound" if row.media_asset_id == asset.id else "superseded",
    }


def complete_media(db, actor, prompt_id, body, storage):
    with db.begin():
        row = _prompt(db, actor, prompt_id, lock=True)
        asset = _media_asset(db, actor, prompt_id, body)
        if asset.upload_status in CONFIRMED_UPLOAD_STATES:
            return _media_result(row, asset)
        _assert_draft(row)
        require_pending_upload(asset)
    # [删除-旧] 点题单独校验回执、对象与摘要。
    #     target = storage.for_asset(asset)
    #     key, expected_size = asset.object_key, asset.expected_size_bytes
    #     expected_sha, declared_type, media_type = (
    #         asset.expected_sha256,
    #         asset.content_type,
    #         asset.media_type,
    #     )
    #     if body.upload_url and not target.matches_upload_url(key, body.upload_url):
    #         raise HTTPException(422, "上传回执与授权对象不符")
    # target.prepare_uploaded_object(key, expected_size)
    # size, content_type, digest, prefix = target.inspect_and_hash(key, expected_size)
    # if size != expected_size or content_type.split(";")[0].strip().lower() != declared_type:
    #     raise HTTPException(422, "已上传文件的大小或类型与声明不符")
    # MemoryService._validate_file_signature(media_type, prefix)
    # if media_type == "image":
    #     signature = b"\x89PNG\r\n\x1a\n" if declared_type == "image/png" else b"\xff\xd8\xff"
    #     if not prefix.startswith(signature):
    #         raise HTTPException(422, "图片格式与声明不符")
    # if expected_sha and not hmac.compare_digest(expected_sha, digest):
    #     raise HTTPException(422, "上传文件摘要与声明不符")
        # [修改] 服务事务外校验对象，同时保留点题支持的图片格式规则。
        verification = UploadVerification.from_asset(storage, asset, regional=True)
        verification.storage.require_private_topic_upload()
        media_type = asset.media_type
        if body.upload_url and not verification.matches_receipt(body.upload_url):
            raise HTTPException(422, "上传回执与授权对象不符")
    size, content_type, digest, prefix = verification.inspect()
    if not verification.matches_object(size, content_type, normalize_type=True):
        raise HTTPException(422, "已上传文件的大小或类型与声明不符")
    validate_file_signature(media_type, prefix)
    if media_type == "image":
        signature = (
            b"\x89PNG\r\n\x1a\n" if verification.content_type == "image/png" else b"\xff\xd8\xff"
        )
        if not prefix.startswith(signature):
            raise HTTPException(422, "图片格式与声明不符")
    if not verification.matches_digest(digest):
        raise HTTPException(422, "上传文件摘要与声明不符")
    with db.begin():
        row = _prompt(db, actor, prompt_id, lock=True)
        asset = _media_asset(db, actor, prompt_id, body, lock=True)
        if asset.upload_status in CONFIRMED_UPLOAD_STATES:
            return _media_result(row, asset)
        _assert_draft(row)
        require_pending_upload(asset)
        now = _now()
        topic = db.get(Topic, row.topic_id, with_for_update=True)
        if topic.media_asset_ids and topic.media_asset_ids != [row.media_asset_id]:
            raise _problem(409, "family_prompt_media_v2_required", "请使用话题媒体接口修改这组素材")
        asset.size_bytes, asset.content_sha256, asset.uploaded_at = size, digest, now
        _stamp(asset, actor, now)
        if row.media_asset_id is not None and row.media_asset_id > asset.id:
            asset.upload_status, asset.purge_after = "uploaded", now + timedelta(days=30)
        else:
            _release(db, row.media_asset_id, actor, now)
            row.media_asset_id = asset.id
            topic.media_asset_ids = [asset.id]
            topic.media_version += 1
            _stamp(topic, actor, now)
            asset.upload_status, asset.purge_after = "attached", None
            _stamp(row, actor, now)
        return _media_result(row, asset)
