"""登记用户话题，并维护当前用户对具体话题的隐藏标记。"""

from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.models import FamilyPrompt, Topic, UserTopic
from app.services.topic_service import TopicService

SYSTEM_RECOMMENDATION_TARGET = 6


def _insert(db: Session):
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    return insert(UserTopic)


def register_topic(
    db: Session, user_id: int, topic_id: int, *, actor: int, selected_at: datetime | None = None,
) -> None:
    """在调用方事务内登记话题，保留已存在的推荐字段与用户标记。"""
    statement = _insert(db).values(
        user_id=user_id, topic_id=topic_id, selected_at=selected_at, created_by=actor, updated_by=actor,
    )
    needs_update = UserTopic.is_del.is_(True)
    if selected_at is not None:
        needs_update = or_(needs_update, UserTopic.selected_at.is_(None))
    db.execute(statement.on_conflict_do_update(
        index_elements=[UserTopic.user_id, UserTopic.topic_id],
        set_={
            "selected_at": func.coalesce(UserTopic.selected_at, statement.excluded.selected_at),
            "is_del": False,
            "updated_by": actor,
            "updated_at": func.current_timestamp(),
        },
        where=needs_update,
    ))


def set_not_interested(
    db: Session, user_id: int, topic_id: int, *, marked: bool,
) -> datetime | None:
    """只有话题的目标用户或有权查看公开话题的用户才能设置自己的标记。"""
    with db.begin():
        topic = db.scalar(TopicService.visible_query(user_id).where(
            Topic.id == topic_id,
            or_(Topic.source_kind != "family_prompt", FamilyPrompt.recipient_user_id == user_id),
        ))
        if topic is None:
            raise HTTPException(404, "话题不存在或不可见")

        if not marked:
            db.execute(update(UserTopic).where(
                UserTopic.user_id == user_id, UserTopic.topic_id == topic_id,
                UserTopic.is_del.is_(False), UserTopic.not_interested_at.is_not(None),
            ).values(not_interested_at=None, updated_by=user_id, updated_at=func.current_timestamp()))
            return None

        statement = _insert(db).values(
            user_id=user_id, topic_id=topic_id, not_interested_at=datetime.now(timezone.utc),
            created_by=user_id, updated_by=user_id,
        )
        # 保留首个标记时间。有并发重复请求时，均返回最终存在的同一条记录。
        timestamp = db.scalar(statement.on_conflict_do_update(
            index_elements=[UserTopic.user_id, UserTopic.topic_id],
            set_={
                "not_interested_at": func.coalesce(
                    UserTopic.not_interested_at, statement.excluded.not_interested_at,
                ),
                "is_del": False,
                "updated_by": user_id,
                "updated_at": func.current_timestamp(),
            },
            where=or_(UserTopic.is_del.is_(True), UserTopic.not_interested_at.is_(None)),
        ).returning(UserTopic.not_interested_at))
        if timestamp is not None:
            return timestamp
        return db.get(UserTopic, (user_id, topic_id)).not_interested_at


# [新增] 兴趣保存和存量初始化在各自事务里复用同一套稳定排名。
def refresh_recommendations(db: Session, user_id: int, *, actor: int | None) -> int:
    """调用方持有用户行锁，生成并保存该用户的系统推荐名单。"""
    previous = dict(db.execute(
        select(UserTopic.topic_id, UserTopic.recommendation_rank).where(
            UserTopic.user_id == user_id, UserTopic.is_del.is_(False),
            UserTopic.recommendation_rank.is_not(None),
        )
    ).all())
    candidates = TopicService().recommendation_candidates(db, user_id)
    interest = [topic_id for topic_id, match in candidates if match]
    popular = [topic_id for topic_id, match in candidates if not match]
    # 稳定排序保留同组已入选项的相对顺序，新候选沿用目录或热度顺序。
    interest.sort(key=lambda topic_id: previous.get(topic_id, float("inf")))
    popular.sort(key=lambda topic_id: previous.get(topic_id, float("inf")))
    popular = popular[:max(0, SYSTEM_RECOMMENDATION_TARGET - len(interest))]
    selected = interest + popular

    db.execute(update(UserTopic).where(
        UserTopic.user_id == user_id, UserTopic.is_del.is_(False),
        UserTopic.recommendation_rank.is_not(None), UserTopic.topic_id.not_in(selected),
    ).values(
        recommended_at=None, recommendation_rank=None, recommendation_source=None,
        updated_by=actor, updated_at=func.current_timestamp(),
    ))
    now = datetime.now(timezone.utc)
    rows = [
        {
            "user_id": user_id, "topic_id": topic_id, "recommended_at": now,
            "recommendation_rank": rank, "recommendation_source": "interest" if rank <= len(interest) else "general",
            "created_by": actor, "updated_by": actor,
        }
        for rank, topic_id in enumerate(selected, start=1)
    ]
    if rows:
        statement = _insert(db)
        incoming = statement.excluded
        db.execute(statement.on_conflict_do_update(
            index_elements=[UserTopic.user_id, UserTopic.topic_id],
            set_={
                "recommended_at": func.coalesce(UserTopic.recommended_at, incoming.recommended_at),
                "recommendation_rank": incoming.recommendation_rank,
                "recommendation_source": incoming.recommendation_source,
                "is_del": False, "updated_by": actor, "updated_at": func.current_timestamp(),
            },
            where=or_(
                UserTopic.is_del.is_(True),
                UserTopic.recommendation_rank.is_distinct_from(incoming.recommendation_rank),
                UserTopic.recommendation_source.is_distinct_from(incoming.recommendation_source),
            ),
        ), rows)
    return len(selected)
