"""统一话题开录入口，复用各来源的会话与权限规则。"""

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models import FamilyPrompt, MemoryInterviewQuestion, MemorySession, Topic
from app.schemas.memory import SessionCreate
from app.services import family_prompt_service, memory_interview_service
from app.services.memory_service import MemoryService
from app.services.topic_service import TopicService


def _recording_topic(db: Session, actor: int, topic_id: int):
    query = TopicService.visible_query(actor).where(Topic.id == topic_id)
    entry = db.execute(query).one_or_none()
    if entry is None:
        raise HTTPException(404, "话题不存在或不可见")
    topic, prompt_id, question_id, _ = entry
    follow_up = None
    linked_session_id = None
    if prompt_id is not None:
        prompt = db.get(FamilyPrompt, prompt_id)
        if prompt is None or prompt.recipient_user_id != actor or prompt.status != "sent":
            raise HTTPException(404, "话题不存在或不可录音")
        linked_session_id = prompt.memory_session_id
    if question_id is not None:
        follow_up = db.get(MemoryInterviewQuestion, question_id)
        if follow_up is None:
            raise HTTPException(404, "话题不存在或不可录音")
        linked_session_id = follow_up.answer_session_id
    return topic, prompt_id, follow_up, linked_session_id


def find_recording_session(db: Session, actor: int, topic_id: int) -> int | None:
    """查本人已有的录音会话，供列表和上传确认使用。"""
    with db.begin():
        _, prompt_id, follow_up, linked_session_id = _recording_topic(db, actor, topic_id)
        if prompt_id is None and follow_up is None:
            row = MemoryService._topic_session(db, actor, topic_id)
        else:
            row = db.get(MemorySession, linked_session_id) if linked_session_id is not None else None
        if row is None or row.is_del or row.owner_user_id != actor or row.topic_id != topic_id:
            return None
        return row.id


def require_recording_write(db: Session, actor: int, topic_id: int) -> None:
    """保存新片段前复核点题授权及追问状态。"""
    _, _, follow_up, _ = _recording_topic(db, actor, topic_id)
    if follow_up is not None and follow_up.status not in memory_interview_service.OPEN:
        raise memory_interview_service.problem("interview_question_closed")


def require_session_recording_write(db: Session, actor: int, memory: MemorySession) -> None:
    """复用话题入口的状态限制，并确认专用话题确实关联当前会话。"""
    if memory.topic_id is None:
        return
    _, prompt_id, follow_up, linked_session_id = _recording_topic(db, actor, memory.topic_id)
    if (prompt_id is not None or follow_up is not None) and linked_session_id != memory.id:
        raise HTTPException(404, "录音会话不存在")
    if follow_up is not None and follow_up.status not in memory_interview_service.OPEN:
        raise memory_interview_service.problem("interview_question_closed")


def start_recording(db: Session, actor: int, topic_id: int) -> tuple[int, bool]:
    """按话题创建或恢复会话，返回会话 ID 与是否新建。"""
    with db.begin():
        topic, prompt_id, follow_up, _ = _recording_topic(db, actor, topic_id)
        kind, title = topic.source_kind, topic.title
        question_id = follow_up.id if follow_up is not None else None

    if kind == "family_prompt":
        result, created = family_prompt_service.start_recording(db, actor, prompt_id)
        return result["session_id"], created
    if kind == "ai_follow_up":
        result, created = memory_interview_service.start_answer(db, actor, question_id)
        return result["answer_session_id"], created

    try:
        memory, created = MemoryService().open_session(
            db, actor, SessionCreate(topic_id=topic_id, title=title, visibility="private"),
        )
    except HTTPException as exc:
        if exc.status_code == 422:
            raise HTTPException(404, "话题不存在或不可见") from exc
        raise
    return memory.id, created
