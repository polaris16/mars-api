"""[新增] 当前用户的系统话题推荐业务逻辑。"""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import and_, case, exists, func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.display_icons import resolve_display_icon
from app.models import (
    FamilyPrompt, FamilyPromptPermission, InterestDomain, MediaAsset, MemoryInterviewQuestion,
    MemoryFragment, MemorySession, Topic, TopicInterest, TopicParticipant, User, UserInterest, UserTopic,
)
from app.schemas.topic import (
    TopicCardResponse,
    TopicHomeCard,
    TopicHomeMedia,
    TopicHomeResponse,
    TopicRecommendationResponse,
    TopicRecommendationSort,
)
from app.services.benefit_common import select_page
from app.services import topic_thumbnails
from app.services.user_relationship_service import UserRelationshipService

TOPIC_IMAGE_PREVIEW_PROCESS = "image/resize,w_1080/format,webp/quality,Q_80"


def create_private_topic(db, kind, audience, title, prompt, *, actor=None, enabled=True):
    icon_key = resolve_display_icon("image" if kind == "family_prompt" else "mic")
    topic = Topic(
        code=f"{kind}-{uuid4().hex}", title=title[:100], icon_key=icon_key,
        summary=prompt[:300], prompt=prompt, category=kind, source_kind=kind,
        audience_user_id=audience, is_enabled=enabled, created_by=actor, updated_by=actor,
    )
    db.add(topic)
    db.flush()
    return topic


def system_topics(user_id):
    return or_(
        Topic.source_kind == "system_popular",
        and_(Topic.source_kind == "system_personal", Topic.audience_user_id == user_id),
    )


class TopicService:
    """按兴趣优先、通用话题兜底的顺序提供分页推荐。"""

    @staticmethod
    def record_participation(session: Session, topic_id: int, user_id: int) -> None:
        """Record a first contribution within the caller's fragment transaction."""
        topic = session.get(Topic, topic_id)
        if topic is None or topic.source_kind != "system_popular":
            return
        inserted_topic_id = session.scalar(
            insert(TopicParticipant)
            .from_select(
                ["topic_id", "user_id", "created_by", "updated_by"],
                select(Topic.id, literal(user_id), literal(user_id), literal(user_id)).where(
                    Topic.id == topic_id,
                    Topic.source_kind == "system_popular",
                    Topic.is_enabled.is_(True),
                    Topic.is_del.is_(False),
                ),
            )
            .on_conflict_do_nothing(index_elements=["topic_id", "user_id"])
            .returning(TopicParticipant.topic_id)
        )
        if inserted_topic_id is not None:
            session.execute(
                update(Topic)
                .where(Topic.id == inserted_topic_id)
                .values(
                    participant_count=Topic.participant_count + 1,
                    updated_by=user_id,
                    updated_at=func.current_timestamp(),
                )
            )

    @staticmethod
    def _interest_match(user_id: int):
        """判断话题是否关联当前用户已选且仍有效的兴趣领域。"""
        return exists(
            select(1)
            .select_from(TopicInterest)
            .join(UserInterest, UserInterest.interest_id == TopicInterest.interest_id)
            .join(InterestDomain, InterestDomain.id == TopicInterest.interest_id)
            .where(
                TopicInterest.topic_id == Topic.id,
                TopicInterest.is_del.is_(False),
                UserInterest.user_id == user_id,
                UserInterest.is_del.is_(False),
                InterestDomain.is_enabled.is_(True),
                InterestDomain.is_del.is_(False),
            )
        )

    def get_recommended_topics(
        self,
        session: Session,
        user: User,
        page: int,
        page_size: int,
        *,
        paginate: bool = True,
        sort: TopicRecommendationSort = "default",
    ) -> TopicRecommendationResponse:
        """分页读取兴趣匹配话题及通用话题，兴趣话题优先展示。"""
        interest_match = or_(self._interest_match(user.id), Topic.source_kind == "system_personal")
        available_topic_filter = self._system_recommendation_filters(user.id, interest_match)

        # [删除-旧] total = session.scalar(select(func.count(Topic.id)).where(*available_topic_filter)) or 0

        is_interest_source = case(
            (interest_match, 0),
            else_=1,
        )
        source = case(
            (interest_match, literal("interest")),
            else_=literal("general"),
        ).label("recommendation_source")
        # 组内排序后的同值结果继续按配置顺序和 ID 排列。
        sort_key = {
            "default": Topic.participant_count.desc(),
            "participant_count_asc": Topic.participant_count.asc(),
            "participant_count_desc": Topic.participant_count.desc(),
            "title_asc": func.lower(Topic.title).asc(),
            "title_desc": func.lower(Topic.title).desc(),
        }[sort]
        query = (
            select(Topic, source)
            .where(*available_topic_filter)
            .order_by(is_interest_source.asc(), sort_key, Topic.sort_order.asc(), Topic.id.asc())
        )
        if paginate:
            total = session.scalar(select(func.count(Topic.id)).where(*available_topic_filter)) or 0
            rows = session.execute(query.offset((page - 1) * page_size).limit(page_size))
        else:
            rows = session.execute(query).all()
            page, page_size, total = 1, len(rows), len(rows)

        items = [self.card(topic, recommendation_source) for topic, recommendation_source in rows]
        self.set_session_ids(session, user.id, items)
        return TopicRecommendationResponse(
            items=items,
            page=page,
            page_size=page_size,
            total=total,
        )

    @staticmethod
    def _system_recommendation_filters(actor, interest_match):
        marked = exists().where(
            UserTopic.user_id == actor, UserTopic.topic_id == Topic.id,
            UserTopic.is_del.is_(False), UserTopic.not_interested_at.is_not(None),
        )
        return (
            system_topics(actor), Topic.is_enabled.is_(True), Topic.is_del.is_(False),
            or_(interest_match, Topic.is_general.is_(True)), ~marked,
        )

    # [新增] 保存名单时复用系统推荐的兴趣和可见性条件。
    def recommendation_candidates(self, db, actor):
        interest = or_(self._interest_match(actor), Topic.source_kind == "system_personal")
        return db.execute(
            select(Topic.id, interest.label("matches_interest"))
            .where(*self._system_recommendation_filters(actor, interest))
            .order_by(
                interest.desc(),
                case((Topic.source_kind == "system_personal", 0), else_=1),
                case((~interest, Topic.participant_count), else_=0).desc(),
                Topic.sort_order, Topic.id,
            )
        ).all()

    @staticmethod
    def card(topic, recommendation_source=None, prompt_id=None, question_id=None, *, cover=None,
             preview=None):
        # [删除-旧] icon_key, icon_expiry = thumbnail or (topic.icon_key, None)
        # [删除-旧] thumbnail_url, thumbnail_expiry = thumbnail or (None, None)
        media_url, media_expiry = cover or (None, None)
        preview_url, preview_expiry = preview or (None, None)
        return TopicCardResponse(
            # [删除-旧] id=topic.id, title=topic.title, icon_key=icon_key, icon_url_expires_at=icon_expiry,
            id=topic.id, title=topic.title, media_url=media_url, media_url_expires_at=media_expiry,
            preview_url=preview_url, preview_url_expires_at=preview_expiry,
            summary=topic.summary,
            prompt=topic.prompt, category=topic.category, life_stage=topic.life_stage,
            participant_count=topic.participant_count, recommendation_source=recommendation_source,
            source_kind=topic.source_kind, media_count=len(topic.media_asset_ids or []),
            family_prompt_id=prompt_id, interview_question_id=question_id,
        )

    @staticmethod
    def set_session_ids(db, actor, cards):
        """只读取本人已有会话，并优先使用点题或追问实际关联的会话。"""
        if not cards:
            return
        rows = db.execute(
            select(MemorySession.topic_id, func.min(MemorySession.id))
            .join(Topic, Topic.id == MemorySession.topic_id)
            .outerjoin(FamilyPrompt, FamilyPrompt.topic_id == Topic.id)
            .outerjoin(MemoryInterviewQuestion, MemoryInterviewQuestion.topic_id == Topic.id)
            .where(
                MemorySession.owner_user_id == actor,
                MemorySession.is_del.is_(False),
                MemorySession.topic_id.in_([card.id for card in cards]),
                or_(
                    system_topics(actor),
                    and_(Topic.source_kind == "family_prompt",
                         FamilyPrompt.recipient_user_id == actor,
                         FamilyPrompt.memory_session_id == MemorySession.id),
                    and_(Topic.source_kind == "ai_follow_up",
                         MemoryInterviewQuestion.answer_session_id == MemorySession.id),
                ),
            )
            .group_by(MemorySession.topic_id)
        )
        session_by_topic = {topic_id: session_id for topic_id, session_id in rows}
        for card in cards:
            card.session_id = session_by_topic.get(card.id)

    @staticmethod
    def visible_query(actor, *, catalog=False):
        prompt, permission, question = FamilyPrompt, FamilyPromptPermission, MemoryInterviewQuestion
        family = and_(
            Topic.source_kind == "family_prompt", prompt.is_del.is_(False),
            permission.is_del.is_(False), permission.revoked_at.is_(None),
            UserRelationshipService.active_contact_exists(
                prompt.recipient_user_id, prompt.sender_user_id, datetime.now(timezone.utc),
                relationship_id=permission.source_relationship_id,
            ),
        )
        if catalog:
            family = and_(family, prompt.recipient_user_id == actor, prompt.status == "sent",
                          prompt.completed_at.is_(None))
        else:
            family = and_(family, or_(
                and_(prompt.recipient_user_id == actor, prompt.status == "sent"),
                and_(prompt.sender_user_id == actor, prompt.status.in_(("draft", "sent"))),
            ))
        follow_up = and_(
            Topic.source_kind == "ai_follow_up", Topic.audience_user_id == actor,
            question.is_del.is_(False), MemorySession.is_del.is_(False),
            MemorySession.owner_user_id == actor,
            question.status.in_(("pending", "in_progress", "answered") if not catalog else ("pending", "in_progress")),
        )
        return (
            select(Topic, prompt.id, question.id, func.coalesce(prompt.sent_at, Topic.created_at))
            .outerjoin(prompt, prompt.topic_id == Topic.id)
            .outerjoin(permission, permission.id == prompt.permission_id)
            .outerjoin(question, question.topic_id == Topic.id)
            .outerjoin(MemorySession, MemorySession.id == question.root_session_id)
            .where(
                Topic.is_del.is_(False),
                or_(
                    and_(Topic.is_enabled.is_(True), or_(system_topics(actor), follow_up)),
                    family,
                ),
            )
        )

    @staticmethod
    def _visual_assets(ids):
        return select(MediaAsset).where(
            MediaAsset.id.in_(ids), MediaAsset.is_del.is_(False), MediaAsset.size_bytes > 0,
            MediaAsset.upload_status.in_(("uploaded", "attached")),
            MediaAsset.media_type.in_(topic_thumbnails.VISUAL_TYPES),
        )

    @staticmethod
    def _first_visual_asset(topic, assets):
        if topic.source_kind != "family_prompt":
            return None
        for asset_id in topic.media_asset_ids or ():
            asset = assets.get(asset_id)
            if asset is not None and asset.media_type in topic_thumbnails.VISUAL_TYPES and asset.size_bytes:
                return asset
        return None

    @staticmethod
    def _image_preview(asset, storage) -> tuple[str, datetime] | None:
        # 视频及不支持原生 OSS 图片处理的存储继续使用原始地址。
        if asset is None or asset.media_type != "image" or storage is None:
            return None
        if asset.storage_target_code is not None:
            storage = storage.for_asset(asset)
        ttl = get_settings().object_storage_read_ttl_seconds
        expires_at = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=ttl)
        url = storage.create_image_preview_url(asset.object_key, ttl, TOPIC_IMAGE_PREVIEW_PROCESS)
        return (url, expires_at) if url else None

    @staticmethod
    def _visible_row(db, actor, topic_id):
        row = db.execute(TopicService.visible_query(actor).where(Topic.id == topic_id)).one_or_none()
        if row is None:
            raise HTTPException(404, "话题不存在")
        return row

    def thumbnail_assets(self, db, topic_id, actor):
        if db.scalar(select(User.id).where(User.id == actor, User.is_del.is_(False))) is None:
            raise HTTPException(404, "话题不存在")
        topic, _, _, _ = self._visible_row(db, actor, topic_id)
        if topic.source_kind != "family_prompt":
            raise HTTPException(404, "话题不存在")
        ids = topic.media_asset_ids or []
        assets = {asset.id: asset for asset in db.scalars(self._visual_assets(ids))}
        return [assets[asset_id] for asset_id in ids if asset_id in assets]

    def get_catalog(self, db, actor, source, page, size, *, paginate, sort, get_storage):
        query = self.visible_query(actor, catalog=True)
        if source == "system":
            query = query.where(system_topics(actor))
        elif source != "all":
            query = query.where(Topic.source_kind == source)
        release_time = func.coalesce(FamilyPrompt.sent_at, Topic.created_at)
        order = {
            "default": release_time.desc(),
            "title_asc": func.lower(Topic.title).asc(),
            "title_desc": func.lower(Topic.title).desc(),
            "participant_count_asc": Topic.participant_count.asc(),
            "participant_count_desc": Topic.participant_count.desc(),
        }[sort]
        rows, page, size, total = select_page(
            db, query.order_by(order, Topic.id.desc()), page, size,
            paginate_results=paginate, scalar=False,
        )
        covers = self._page_covers(db, [row[0] for row in rows], get_storage)
        cards = []
        for topic, prompt_id, question_id, _ in rows:
            media = covers.get(topic.id)
            cards.append(self.card(
                topic, None, prompt_id, question_id,
                cover=(media.url, media.url_expires_at) if media else None,
                preview=(media.preview_url, media.preview_url_expires_at) if media else None,
            ))
        self.set_session_ids(db, actor, cards)
        return TopicRecommendationResponse(items=cards, page=page, page_size=size, total=total)

    def _page_covers(self, db, topics, get_storage):
        # 延迟初始化存储，让无封面的清单仍可独立读取。
        from app.services.memory_service import MemoryService

        family_asset_ids = {
            asset_id for topic in topics if topic.source_kind == "family_prompt"
            for asset_id in (topic.media_asset_ids or [])
        }
        # [修改] 只为当页话题批量查找封面候选，按媒体数组顺序选取原件。
        assets = (
            {asset.id: asset for asset in db.scalars(self._visual_assets(family_asset_ids))}
            if family_asset_ids else {}
        )
        storage = get_storage() if assets else None
        covers = {}
        for topic in topics:
            asset = self._first_visual_asset(topic, assets)
            if asset is not None:
                view = MemoryService._asset_response(asset, storage)
                preview_url, preview_expires = self._image_preview(asset, storage) or (None, None)
                covers[topic.id] = TopicHomeMedia(
                    media_type=asset.media_type, url=view.download_url, url_expires_at=view.url_expires_at,
                    preview_url=preview_url, preview_url_expires_at=preview_expires,
                )
        return covers

    def _home_candidates(self, actor, source):
        prompt, question = FamilyPrompt, MemoryInterviewQuestion
        query = self.visible_query(actor).where(
            or_(Topic.source_kind != "family_prompt", prompt.recipient_user_id == actor),
        )
        if source == "system":
            query = query.where(system_topics(actor))
        elif source != "all":
            query = query.where(Topic.source_kind == source)
        return query.join(UserTopic, and_(
            UserTopic.topic_id == Topic.id, UserTopic.user_id == actor,
        )).where(
            UserTopic.is_del.is_(False), UserTopic.not_interested_at.is_(None),
        ).with_only_columns(
            Topic.id.label("topic_id"), Topic.source_kind, prompt.id.label("prompt_id"),
            question.id.label("question_id"), prompt.sender_user_id,
            prompt.started_at, prompt.first_recorded_at, prompt.completed_at,
            question.status.label("question_status"), UserTopic.recommendation_rank,
            UserTopic.recommendation_source,
            func.coalesce(prompt.sent_at, Topic.created_at).label("release_time"),
            func.coalesce(prompt.memory_session_id, question.answer_session_id).label("linked_session_id"),
        ).cte("home_candidates")

    def get_home(self, db, actor, source, page, size, *, get_storage):
        """按用户已登记的话题分页，只为当页读取发题人和封面。"""
        from app.services.family_prompt_service import _state as family_recording_state
        from app.services.memory_interview_service import OPEN

        candidates = self._home_candidates(actor, source)
        memory, fragment = MemorySession, MemoryFragment
        recordings = select(
            memory.topic_id, memory.id.label("session_id"), fragment.recorded_at,
            func.row_number().over(
                partition_by=memory.topic_id,
                order_by=(fragment.recorded_at.desc(), memory.id.desc(), fragment.id.desc()),
            ).label("position"),
        ).select_from(candidates).join(memory, and_(
            memory.topic_id == candidates.c.topic_id, memory.owner_user_id == actor,
            memory.is_del.is_(False),
            or_(
                candidates.c.source_kind.in_(("system_popular", "system_personal")),
                candidates.c.linked_session_id == memory.id,
            ),
        )).join(fragment, and_(
            fragment.session_id == memory.id, fragment.is_del.is_(False),
            fragment.source_type == "audio", fragment.source_asset_id.is_not(None),
        )).subquery()
        pending = or_(
            and_(candidates.c.prompt_id.is_not(None), candidates.c.completed_at.is_(None)),
            candidates.c.question_status.in_(OPEN),
        )
        group = case(
            (recordings.c.session_id.is_not(None), 0), (pending, 1),
            (candidates.c.recommendation_source == "interest", 2), else_=3,
        )
        query = (
            select(Topic, candidates, recordings.c.session_id, recordings.c.recorded_at, group.label("home_rank"))
            .select_from(candidates)
            .join(Topic, Topic.id == candidates.c.topic_id)
            .outerjoin(recordings, and_(
                recordings.c.topic_id == candidates.c.topic_id, recordings.c.position == 1,
            ))
            .where(or_(recordings.c.session_id.is_not(None), pending, candidates.c.recommendation_rank.is_not(None)))
            .order_by(
                group, recordings.c.recorded_at.desc().nulls_last(),
                case((group == 1, candidates.c.release_time)).desc().nulls_last(),
                case((group.in_((2, 3)), candidates.c.recommendation_rank)).asc().nulls_last(),
                Topic.id,
            )
        )
        rows, page, size, total = select_page(db, query, page, size, paginate_results=True, scalar=False)
        covers = self._page_covers(db, [row[0] for row in rows], get_storage)
        senders = {row.sender_user_id for row in rows if row.sender_user_id is not None}
        names = dict(db.execute(
            select(User.id, User.display_name).where(User.id.in_(senders), User.is_del.is_(False))
        ).all()) if senders else {}
        cards = []
        for row in rows:
            topic = row[0]
            media = covers.get(topic.id)
            base = self.card(
                topic, row.recommendation_source, row.prompt_id, row.question_id,
                cover=(media.url, media.url_expires_at) if media else None,
                preview=(media.preview_url, media.preview_url_expires_at) if media else None,
            )
            cards.append(TopicHomeCard(
                **base.model_dump(exclude={"session_id"}),
                session_id=row.session_id,
                home_group=("recorded", "pending", "interest", "popular")[row.home_rank],
                last_recorded_at=row.recorded_at,
                from_user_id=row.sender_user_id, from_user_name=names.get(row.sender_user_id),
                topic_status=family_recording_state(row) if row.prompt_id else row.question_status,
                can_record=row.question_status is None or row.question_status in OPEN,
                media=media,
            ))
        self.set_session_ids(db, actor, [card for card in cards if card.session_id is None])
        for card, row in zip(cards, rows, strict=True):
            if card.session_id is None and (row.linked_session_id is not None or row.started_at is not None):
                card.can_record = False
        return TopicHomeResponse(items=cards, page=page, page_size=size, total=total)

    def detail(self, db, actor, topic_id, storage):
        topic, prompt_id, question_id, _ = self._visible_row(db, actor, topic_id)
        # 避免通用话题服务与记忆服务的模块循环依赖。
        from app.services.memory_service import MemoryService

        ids = topic.media_asset_ids or []
        assets = {asset.id: asset for asset in db.scalars(select(MediaAsset).where(
            MediaAsset.id.in_(ids), MediaAsset.is_del.is_(False),
            MediaAsset.upload_status.in_(("uploaded", "attached")),
        ))} if ids else {}
        media = []
        cover_asset = self._first_visual_asset(topic, assets)
        cover = None
        for asset_id in ids:
            asset = assets.get(asset_id)
            if asset is None:
                continue
            view = MemoryService._asset_response(asset, storage)
            if asset is cover_asset:
                cover = (view.download_url, view.url_expires_at)
            media.append({
                "asset_id": asset.id, "media_type": asset.media_type, "content_type": asset.content_type,
                "url": view.download_url, "url_expires_at": view.url_expires_at,
                "duration_ms": asset.duration_ms, "width_px": asset.width_px, "height_px": asset.height_px,
            })
        card = self.card(
            topic, None, prompt_id, question_id, cover=cover,
            preview=self._image_preview(cover_asset, storage),
        )
        self.set_session_ids(db, actor, [card])
        return {
            **card.model_dump(),
            "media_version": topic.media_version, "media": media,
        }
