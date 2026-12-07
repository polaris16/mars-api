"""[新增] 延展访谈的作答状态、来源有效性和任务登记。"""

from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy import BigInteger, cast, func, select

from app.core.config import get_settings
from app.models import (
    AIProcessingJob, MediaAsset, MemoryContributor, MemoryFragment, MemoryInterviewQuestion,
    MemoryInterviewReference, MemorySession,
)
from app.schemas.memory import SessionCreate
from app.services.memory_extraction_service import MemoryExtractionService
from app.services.memory_service import MemoryService
from app.services.memory_versions import active_draft, current_source, fingerprint
from app.services.upload_verification import CONFIRMED_UPLOAD_STATES

GENERATE = "generate_interview_question"
SUMMARIZE = "summarize_interview_answer"
JOB_TYPES = (GENERATE, SUMMARIZE)
OPEN = ("pending", "in_progress")
ACTIVE = ("queued", "processing")
MAX_ROUNDS = 3
# [新增] 历史手选片段限制不适用于家人点题的完整快照。
MAX_MANUAL_FRAGMENTS = 20


def now():
    return datetime.now(timezone.utc)


def problem(code, status=409):
    return HTTPException(status, {"code": code})


def missing():
    return HTTPException(404, "资源不存在")


def story(db, session_id, owner_id, *, lock=False):
    query = select(MemorySession).where(
        MemorySession.id == session_id, MemorySession.owner_user_id == owner_id,
        MemorySession.is_del.is_(False),
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    row = db.scalar(query)
    if row is None:
        raise missing()
    return row


def jobs(root_id):
    return select(AIProcessingJob).where(
        AIProcessingJob.session_id == root_id, AIProcessingJob.is_del.is_(False),
        AIProcessingJob.job_type.in_(JOB_TYPES),
    )


# [新增] 完成状态查询和移动端重开均取最新一次点题首轮任务。
def latest_family_job(db, root_id, prompt_id):
    return db.scalar(
        jobs(root_id)
        .where(
            AIProcessingJob.job_type == GENERATE,
            cast(AIProcessingJob.input_payload["prompt_id"].as_string(), BigInteger) == prompt_id,
        )
        .order_by(AIProcessingJob.id.desc())
        .limit(1)
    )


def question_query(root_id):
    return select(MemoryInterviewQuestion).where(
        MemoryInterviewQuestion.root_session_id == root_id,
        MemoryInterviewQuestion.is_del.is_(False),
    )


def references(db, question_id, role=None):
    query = select(MemoryInterviewReference).where(
        MemoryInterviewReference.question_id == question_id, MemoryInterviewReference.is_del.is_(False),
    )
    if role:
        query = query.where(MemoryInterviewReference.role == role)
    return list(db.scalars(query.order_by(MemoryInterviewReference.role, MemoryInterviewReference.position)))


# [删除-旧] def fragments(db, session_id, owner_id, fragment_ids):
def fragments(db, session_id, owner_id, fragment_ids, *, surviving_family_sources=False):
    """只选择当前会话中本人提供的有效片段。"""
    # [修改] 家人点题的取材还需检查原录音和隐私状态。
    query = (
        select(MemoryFragment)
        .join(MemoryContributor, MemoryContributor.id == MemoryFragment.contributor_id)
        .where(
            MemoryFragment.id.in_(fragment_ids), MemoryFragment.session_id == session_id,
            MemoryFragment.is_del.is_(False), MemoryContributor.session_id == session_id,
            MemoryContributor.account_user_id == owner_id, MemoryContributor.is_del.is_(False),
        )
        .order_by(MemoryFragment.sequence_no, MemoryFragment.id)
    )
    if surviving_family_sources:
        query = query.join(MediaAsset, MediaAsset.id == MemoryFragment.source_asset_id).where(
            MemoryFragment.source_type == "audio", MemoryFragment.is_private.is_(False),
            MemoryContributor.contributor_type == "owner",
            MediaAsset.uploaded_by_user_id == owner_id, MediaAsset.is_del.is_(False),
            MediaAsset.media_type == "audio", MediaAsset.purpose.in_(("source", "recording")),
            MediaAsset.upload_status.in_(CONFIRMED_UPLOAD_STATES),
        )
    found = list(db.scalars(query))
    # 点题补跑可在原快照中只取剩余有效来源。Worker 正式处理仍检查其选定范围。
    if not surviving_family_sources and len(found) != len(fragment_ids):
        raise missing()
    return found


def versions(db, fragment_id):
    source = current_source(db, fragment_id)
    return (source, active_draft(db, source.id)) if source else (None, None)


def valid_reference(db, row):
    fragment = db.get(MemoryFragment, row.fragment_id, populate_existing=True)
    if fragment is None or fragment.is_del:
        return False
    source_story = db.get(MemorySession, fragment.session_id, populate_existing=True)
    if source_story is None or source_story.is_del:
        return False
    if row.source_revision_id is None:
        return True
    source, draft = versions(db, row.fragment_id)
    return bool(
        source and draft and source.id == row.source_revision_id and draft.id == row.draft_version_id
    )


def reconcile(db, root_id, *, open_only=False):
    """在持有根会话锁时把来源变更反映到访谈状态和摘要。"""
    eligible = OPEN if open_only else (*OPEN, "answered")
    query = question_query(root_id).where(MemoryInterviewQuestion.status.in_(eligible))
    for question in db.scalars(query.order_by(MemoryInterviewQuestion.id)):
        refs = references(db, question.id)
        prompt_refs = [row for row in refs if row.role == "prompt_source"]
        prompt_invalid = not prompt_refs or any(not valid_reference(db, row) for row in prompt_refs)
        if question.status == "in_progress":
            answer = db.get(MemorySession, question.answer_session_id)
            prompt_invalid |= answer is None or answer.is_del
        if question.status in OPEN and prompt_invalid:
            question.status, question.updated_at = "superseded", now()
        if question.status == "answered" and question.summary_status in ("ready", "pending", "failed"):
            answer_refs = [row for row in refs if row.role == "answer_source"]
            if not answer_refs or any(not valid_reference(db, row) for row in answer_refs):
                question.summary_status, question.answer_summary = "stale", None
                question.updated_at = now()
    db.flush()


def question_context(db, owner_id, question_id):
    root_id = db.scalar(select(MemoryInterviewQuestion.root_session_id).where(
        MemoryInterviewQuestion.id == question_id, MemoryInterviewQuestion.is_del.is_(False),
    ))
    root = story(db, root_id, owner_id, lock=True)
    reconcile(db, root.id)
    question = db.scalar(question_query(root.id).where(MemoryInterviewQuestion.id == question_id))
    if question is None:
        raise missing()
    return root, question


def job_view(job):
    result = job.result_payload or {}
    return {
        "id": job.id, "job_type": job.job_type, "status": job.status,
        "phase": result.get("phase"), "attempt_count": job.attempt_count,
        "max_attempts": job.max_attempts, "question_id": result.get("question_id"),
        "next_job_id": result.get("next_job_id"), "outcome": result.get("outcome"),
        "error_code": job.error_code,
    }


def question_view(row):
    fields = (
        "id", "root_session_id", "parent_question_id", "round_no", "question_text",
        "status", "answer_session_id", "answer_summary", "summary_status", "summary_job_id",
        "created_at", "answered_at", "topic_id",
    )
    return {**{field: getattr(row, field) for field in fields},
            "media_count": len(row.topic.media_asset_ids or [])}


def enqueue(db, root, job_type, payload, key, *, allow_external, persist_blocked=False):
    settings = get_settings()
    adapter = MemoryExtractionService(settings)
    blocked = None
    if not settings.ai_interview_enabled:
        blocked = ("interview_disabled", 409)
    elif not adapter.model.available or not settings.memory_pipeline_enabled:
        blocked = ("interview_model_unavailable", 503)
    elif adapter.model.external and (not allow_external or root.visibility == "secret"):
        blocked = ("interview_consent_required", 403)
    if blocked and not persist_blocked:
        raise problem(*blocked)
    job = AIProcessingJob(
        session_id=root.id, requested_by_user_id=root.owner_user_id, job_type=job_type,
        idempotency_key=key, max_attempts=settings.ai_text_max_attempts,
        input_payload={
            **payload, "model_scope": adapter._model_scope(),
            "external_authorized": bool(adapter.model.external and allow_external),
        },
        status="failed" if blocked else "queued",
        error_code=blocked[0] if blocked else None,
        finished_at=now() if blocked else None,
        result_payload={} if blocked else {"phase": "waiting_for_draft"},
        created_by=root.owner_user_id, updated_by=root.owner_user_id,
    )
    db.add(job)
    db.flush()
    return job


def open_generation(db, root_id):
    return (
        db.scalar(question_query(root_id).where(
            MemoryInterviewQuestion.status.in_(OPEN)
        ).limit(1)) is not None
        or db.scalar(jobs(root_id).where(
            AIProcessingJob.status.in_(ACTIVE)
        ).limit(1)) is not None
    )


def request_generation(
    db, root, fragment_ids, *, allow_external=False, request_key=None, prompt_id=None,
):
    """登记首轮入口。家人点题可在固定分享快照的事务内调用。"""
    if db.scalar(select(MemoryInterviewQuestion.id).where(
        MemoryInterviewQuestion.answer_session_id == root.id
    )) is not None:
        raise problem("interview_answer_session")
    ids = sorted(fragment_ids)
    request_hash = fingerprint([ids, allow_external, prompt_id])
    if request_key or prompt_id:
        key = fingerprint(["interview", "initial", prompt_id, str(request_key)])
        previous = db.scalar(jobs(root.id).where(AIProcessingJob.idempotency_key == key))
        if previous:
            if previous.input_payload["request_hash"] != request_hash:
                raise problem("interview_request_conflict")
            return previous
    # [删除-旧] if not 1 <= len(ids) <= 20:
    if not ids or (prompt_id is None and len(ids) > MAX_MANUAL_FRAGMENTS):
        raise problem("interview_fragment_count", 422)
    rows = fragments(db, root.id, root.owner_user_id, ids)
    manifest = selection_versions(db, rows)
    if not request_key and not prompt_id:
        lookup = jobs(root.id).where(
            AIProcessingJob.job_type == GENERATE,
            AIProcessingJob.input_payload["request_hash"].as_string() == request_hash,
        ).order_by(AIProcessingJob.id.desc())
        previous = db.scalar(lookup.limit(1))
        if previous and previous.status != "cancelled":
            previous_manifest = previous.input_payload.get("manifest")
            if previous_manifest == manifest or previous.status in ACTIVE:
                return previous
        key = fingerprint(["interview", "initial", request_hash, manifest])
        existing = db.scalar(jobs(root.id).where(AIProcessingJob.idempotency_key == key))
        if existing:
            return existing
    reconcile(db, root.id)
    if open_generation(db, root.id):
        raise problem("interview_already_open")
    return enqueue(db, root, GENERATE, {
        "fragment_ids": [row.id for row in rows], "source_session_id": root.id,
        "manifest": manifest, "request_hash": request_hash, "prompt_id": prompt_id,
    }, key, allow_external=allow_external, persist_blocked=prompt_id is not None)


def selection_versions(db, rows):
    manifest = []
    for row in rows:
        source, draft = versions(db, row.id)
        manifest.append([row.id, source.id if source else None, draft.id if draft else None])
    return manifest


def list_questions(db, owner_id, root_id, statuses, page, size, sort):
    with db.begin():
        roots = select(MemorySession.id).where(
            MemorySession.owner_user_id == owner_id, MemorySession.is_del.is_(False),
        )
        if root_id is not None:
            story(db, root_id, owner_id)
            roots = roots.where(MemorySession.id == root_id)
        requested = set(OPEN if statuses is None else statuses)
        candidates = requested | (set(OPEN) if "superseded" in requested else set())
        question = MemoryInterviewQuestion
        # 默认列表只检查待答会话，避免逐一重查已完成的历史引用。
        for item in db.scalars(roots.where(MemorySession.id.in_(
            select(question.root_session_id).where(question.is_del.is_(False),
                                                   question.status.in_(candidates))
        )).order_by(MemorySession.id).with_for_update()):
            reconcile(db, item, open_only="answered" not in requested)
        query = select(question).where(
            question.root_session_id.in_(roots), question.is_del.is_(False),
            question.status.in_(requested),
        )
        total = db.scalar(select(func.count()).select_from(query.subquery()))
        order = {
            "default": (question.created_at.desc(), question.id.desc()),
            "id_asc": (question.id.asc(),), "id_desc": (question.id.desc(),),
        }
        rows = db.scalars(query.order_by(*order[sort]).offset((page - 1) * size).limit(size))
        return {"items": [question_view(row) for row in rows], "total": total,
                "page": page, "page_size": size}


def detail(db, owner_id, question_id):
    with db.begin():
        _, question = question_context(db, owner_id, question_id)
        return {**question_view(question), "references": [
            {
                "role": row.role, "fragment_id": row.fragment_id,
                "source_revision_id": row.source_revision_id, "draft_version_id": row.draft_version_id,
                "draft_ranges": row.draft_ranges,
            }
            for row in references(db, question_id) if valid_reference(db, row)
        ]}


def start_answer(db, owner_id, question_id):
    with db.begin():
        _, question = question_context(db, owner_id, question_id)
        if question.status not in OPEN:
            raise problem("interview_question_closed")
        if question.answer_session_id is not None:
            story(db, question.answer_session_id, owner_id)
            return question_view(question), False
        answer = MemoryService.insert_session(db, owner_id, SessionCreate(
            title="访谈回答", visibility="private", topic_id=question.topic_id,
        ))
        question.answer_session_id, question.status = answer.id, "in_progress"
        question.updated_at, question.updated_by = now(), owner_id
        return question_view(question), True


def skip(db, owner_id, question_id):
    with db.begin():
        _, question = question_context(db, owner_id, question_id)
        if question.status != "skipped":
            if question.status not in OPEN:
                raise problem("interview_question_closed")
            question.status = "skipped"
            question.skipped_at = question.updated_at = now()
            question.updated_by = owner_id
        return question_view(question)


def complete_answer(db, owner_id, question_id, body):
    request_hash = fingerprint([sorted(body.fragment_ids), body.continue_interview,
                                body.allow_external_processing])
    with db.begin():
        root, question = question_context(db, owner_id, question_id)
        if question.status == "answered" and question.answer_request_hash == request_hash:
            return question_view(question)
        if question.status != "in_progress":
            raise problem("interview_answer_conflict")
        answer = story(db, question.answer_session_id, owner_id, lock=True)
        rows = fragments(db, answer.id, owner_id, body.fragment_ids)
        job = enqueue(db, root, SUMMARIZE, {
            "fragment_ids": [row.id for row in rows], "source_session_id": answer.id,
            "original_fragment_ids": [row.id for row in rows],
            "question_id": question.id, "continue_interview": body.continue_interview,
            "manifest": selection_versions(db, rows),
        }, fingerprint(["interview", "answer", question.id]),
            allow_external=body.allow_external_processing, persist_blocked=True)
        question.status = "answered"
        question.summary_status = "failed" if job.status == "failed" else "pending"
        question.answered_at = question.updated_at = now()
        question.updated_by = owner_id
        question.summary_job_id, question.answer_request_hash = job.id, request_hash
        for position, row in enumerate(rows, start=1):
            db.add(MemoryInterviewReference(
                question_id=question.id, fragment_id=row.id, role="answer_source",
                position=position, created_by=owner_id, updated_by=owner_id,
            ))
        return question_view(question)


def job_context(db, owner_id, job_id, *, lock=False):
    row = db.get(AIProcessingJob, job_id)
    if row is None or row.is_del or row.job_type not in JOB_TYPES:
        raise missing()
    return story(db, row.session_id, owner_id, lock=lock), row


def get_job(db, owner_id, job_id):
    with db.begin():
        _, job = job_context(db, owner_id, job_id)
        return job_view(job)


def retry(db, owner_id, job_id, body, request_key):
    with db.begin():
        root, original = job_context(db, owner_id, job_id, lock=True)
        reconcile(db, root.id)
        db.refresh(original)
        request_hash = fingerprint(body.model_dump(mode="json"))
        key = fingerprint(["interview", "retry", job_id, str(request_key)])
        previous = db.scalar(jobs(root.id).where(AIProcessingJob.idempotency_key == key))
        if previous:
            if previous.input_payload["retry_request_hash"] != request_hash:
                raise problem("interview_request_conflict")
            return job_view(previous)
        payload = dict(original.input_payload)
        family_job = original.job_type == GENERATE and payload.get("prompt_id") is not None
        if original.job_type == SUMMARIZE:
            question = db.scalar(question_query(root.id).where(
                MemoryInterviewQuestion.id == payload["question_id"]
            ))
            if question is None or question.summary_job_id != original.id:
                raise problem("interview_job_not_current")
            if question.summary_status == "stale":
                allowed_ids = set(payload["original_fragment_ids"])
                if not body.fragment_ids or not set(body.fragment_ids) <= allowed_ids:
                    raise problem("interview_retry_selection_required")
                payload["fragment_ids"] = body.fragment_ids
                payload["continue_interview"] = False
            elif original.status != "failed" or body.fragment_ids is not None:
                raise problem("interview_job_not_retryable")
        else:
            question = None
            # [删除-旧] if original.status != "failed" or body.fragment_ids is not None:
            retryable = original.status == "failed" or (family_job and original.status == "cancelled")
            if not retryable or body.fragment_ids is not None:
                raise problem("interview_job_not_retryable")
            if open_generation(db, root.id):
                raise problem("interview_already_open")
            replacement = db.scalar(jobs(root.id).where(
                AIProcessingJob.input_payload["retry_of_job_id"].as_integer() == job_id,
            ).limit(1))
            if replacement:
                raise problem("interview_job_not_current")
        source_story = story(db, payload["source_session_id"], owner_id)
        # [删除-旧] rows = fragments(db, source_story.id, owner_id, payload["fragment_ids"])
        rows = fragments(
            db, source_story.id, owner_id, payload["fragment_ids"],
            surviving_family_sources=family_job,
        )
        if not rows:
            raise problem("interview_no_eligible_recordings")
        payload.update(fragment_ids=[row.id for row in rows], manifest=selection_versions(db, rows),
                       retry_of_job_id=job_id, retry_request_hash=request_hash)
        job = enqueue(db, root, original.job_type, payload, key,
                      allow_external=body.allow_external_processing)
        if question:
            if original.status in ACTIVE:
                # 持有根锁时替换旧租约，旧 Worker 返回也无法发布已失效的摘要。
                db.refresh(original, with_for_update=True)
                if original.status in ACTIVE:
                    original.status, original.error_code = "cancelled", "interview_source_changed"
                    original.worker_id = original.lease_expires_at = None
                    original.finished_at = original.updated_at = now()
                    original.result_payload = {}
            question.summary_status, question.summary_job_id = "pending", job.id
            question.updated_at, question.updated_by = now(), owner_id
            for row in references(db, question.id, "answer_source"):
                row.is_del = True
                row.updated_at, row.updated_by = now(), owner_id
            db.flush()
            for position, row in enumerate(rows, start=1):
                db.add(MemoryInterviewReference(
                    question_id=question.id, fragment_id=row.id, role="answer_source",
                    position=position, created_by=owner_id, updated_by=owner_id,
                ))
        return job_view(job)
