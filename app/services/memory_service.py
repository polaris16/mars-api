"""记忆会话、素材片段及 OSS 素材管理业务逻辑。"""

# [删除-旧] import hmac
import json
import uuid
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException
from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import (
    FamilyPrompt,
    FragmentAttachment,
    MediaAsset,
    MemoryContributor,
    MemoryFragment,
    MemorySession,
    MemorySessionMember,
    Topic,
    User,
    UserRelationship,
)
from app.schemas.memory import (
    AssetSort,
    AttachmentBatchCreate,
    AttachmentInput,
    AttachmentPatch,
    FragmentCreate,
    FragmentPatch,
    FragmentRawTranscriptUpdate,
    FragmentSort,
    MediaAssetResponse,
    MemorySessionKind,
    SessionCreate,
    SessionPatch,
    UploadAuthorizationRequest,
    UploadCompleteRequest,
)
from app.services.memory_contributor_service import MemoryContributorService
from app.services.memory_session_member_service import MemorySessionMemberService
from app.services.memory_validation_queue import schedule_material_validation
from app.services.object_storage_service import ObjectStorageService
from app.services.topic_service import TopicService, system_topics
from app.services.upload_verification import (
    CONFIRMED_UPLOAD_STATES,
    UploadItemError,
    UploadVerification,
    require_pending_upload,
    validate_file_signature,
)
from app.services.user_relationship_service import UserRelationshipService
from app.services.user_topic_service import register_topic

MAX_ATTACHMENTS_PER_SESSION = 9
# [删除-旧] CONFIRMED_UPLOAD_STATES = {"uploaded", "attached"}
# 录音与素材入口只读取回忆录用途，产品体验由独立入口鉴权。
MEMORY_MEDIA_PURPOSES = ("recording", "source", "attachment")


# [删除-旧] 文件错误模型迁入上传确认模块。
# class UploadItemError(HTTPException):
#     """保留单文件错误详情，并为批量响应提供稳定业务码。"""

#     def __init__(
#         self, status_code: int, detail: str, *, code: str, retryable: bool = False
#     ) -> None:
#         super().__init__(status_code=status_code, detail=detail)
#         self.code = code
#         self.retryable = retryable


class MemoryService:
    """所有查询限定当前用户，写操作由 Service 显式管理事务。"""

    @staticmethod
    def _not_found() -> HTTPException:
        return HTTPException(status_code=404, detail="资源不存在")

    def __init__(self) -> None:
        self.members = MemorySessionMemberService()
        self.contributors = MemoryContributorService()

    def _session_access(
        self,
        session: Session,
        user_id: int,
        session_id: int,
        *,
        lock: bool = False,
        owner_only: bool = False,
    ) -> tuple[MemorySession, str]:
        query = select(MemorySession).where(
            MemorySession.id == session_id,
            MemorySession.is_del.is_(False),
        )
        if lock:
            query = query.with_for_update()
        row = session.scalar(query)
        if row is None or (owner_only and row.owner_user_id != user_id):
            raise self._not_found()
        if row.owner_user_id == user_id:
            return row, "owner"
        member = session.scalar(
            select(MemorySessionMember).where(
                MemorySessionMember.session_id == session_id,
                MemorySessionMember.user_id == user_id,
                MemorySessionMember.is_del.is_(False),
            )
        )
        if row.visibility != "secret":
            if member is not None and self._shared_access_is_effective(session, row, member):
                return row, member.role
            if row.visibility == "public" and self._public_access(session, row, user_id):
                return row, "viewer"
        raise self._not_found()

    # [新增] 先校验会话访问，再检查 App 提供的话题，避免泄露其他会话的归属。
    def upload_session_topic(
        self, db: Session, actor: int, session_id: int, expected_topic_id: int | None,
    ) -> int | None:
        db.rollback()
        with db.begin():
            memory, _ = self._session_access(db, actor, session_id)
            try:
                self.require_upload_topic(memory, expected_topic_id)
            except UploadItemError as exc:
                raise HTTPException(
                    exc.status_code, {"code": exc.code, "message": exc.detail, "retryable": exc.retryable}
                ) from exc
            return memory.topic_id

    @staticmethod
    def require_upload_topic(memory: MemorySession, expected_topic_id: int | None) -> None:
        if expected_topic_id is not None and memory.topic_id != expected_topic_id:
            raise UploadItemError(409, "话题与会话不匹配", code="topic_session_mismatch")

    @staticmethod
    def _require_source_owner(memory: MemorySession, role: str) -> None:
        if memory.visibility is not None and role != "owner":
            raise HTTPException(status_code=403, detail="只有会话所有者可以操作原始记忆")

    @staticmethod
    def _owner_is_active(session: Session, memory: MemorySession) -> bool:
        return session.scalar(
            select(User.id).where(User.id == memory.owner_user_id, User.is_del.is_(False))
        ) is not None

    @classmethod
    def _public_access(cls, session: Session, memory: MemorySession, user_id: int) -> bool:
        if not cls._owner_is_active(session, memory):
            return False
        now = datetime.now(timezone.utc)
        pairs = {}
        for row in session.scalars(
            select(UserRelationship).where(
                UserRelationship.relationship_type == "family",
                UserRelationship.is_del.is_(False),
                UserRelationship.subject_user_id.in_([user_id, memory.owner_user_id]),
                UserRelationship.related_user_id.in_([user_id, memory.owner_user_id]),
                UserRelationship.subject_user_id != UserRelationship.related_user_id,
                or_(UserRelationship.valid_from.is_(None), UserRelationship.valid_from <= now),
            )
        ):
            pairs.setdefault(row.relationship_pair_id, []).append(row)
        return any(UserRelationshipService.is_confirmed_family_pair(pair, now) for pair in pairs.values())

    def _shared_access_is_effective(
        self,
        session: Session,
        memory: MemorySession,
        member: MemorySessionMember,
    ) -> bool:
        return self._owner_is_active(session, memory) and self.members.is_member_effective(
            session,
            memory.owner_user_id,
            member,
            datetime.now(timezone.utc),
        )

    def _require_contribution(
        self,
        session: Session,
        memory: MemorySession,
        user: User,
        role: str,
    ) -> MemoryContributor | None:
        if role == "owner":
            return None
        if role not in {"contributor", "editor"}:
            raise HTTPException(status_code=403, detail="没有素材贡献权限")
        return self.contributors.require_consented_contributor(session, memory, user)

    def _require_material_edit(
        self,
        session: Session,
        memory: MemorySession,
        user: User,
        role: str,
        contributor_id: int,
    ) -> None:
        contributor = self._require_contribution(session, memory, user, role)
        if role == "contributor" and contributor.id != contributor_id:
            raise HTTPException(status_code=403, detail="只能修改本人提供的素材")

    @staticmethod
    def _owner_contributor(
        session: Session, memory_session: MemorySession, user: User
    ) -> MemoryContributor:
        """为当前账户生成/复用会话内的素材提供者身份。"""
        contributor = session.scalar(
            select(MemoryContributor).where(
                MemoryContributor.session_id == memory_session.id,
                MemoryContributor.account_user_id == user.id,
                MemoryContributor.contributor_type == "owner",
                MemoryContributor.is_del.is_(False),
            )
        )
        if contributor is None:
            contributor = MemoryContributor(
                session_id=memory_session.id,
                contributor_type="owner",
                account_user_id=user.id,
                display_name=user.display_name or user.username,
                identity_status="verified",
                consent_status="pending",
                created_by=user.id,
                updated_by=user.id,
            )
            session.add(contributor)
            session.flush()
        return contributor

    def _fragment_access(
        self,
        session: Session,
        user_id: int,
        fragment_id: int,
        *,
        lock: bool = False,
        expected_session_id: int | None = None,
    ) -> tuple[MemoryFragment, MemorySession, str]:
        filters = (MemoryFragment.id == fragment_id, MemoryFragment.is_del.is_(False))
        session_id = session.scalar(select(MemoryFragment.session_id).where(*filters))
        if session_id is None or (
            expected_session_id is not None and session_id != expected_session_id
        ):
            raise self._not_found()
        # Lock the session before the fragment, matching membership and consent changes.
        memory, role = self._session_access(session, user_id, session_id, lock=lock)
        # [删除-旧] query = select(MemoryFragment).where(*filters, MemoryFragment.session_id == session_id)
        # [新增] 片段访问在会话授权后复核，涵盖转写、处理进度及片段附件。
        query = select(MemoryFragment).where(
            MemoryFragment.id == fragment_id, *self._fragment_filters(session_id, role == "owner"),
        )
        if lock:
            query = query.with_for_update()
        row = session.scalar(query)
        if row is None:
            raise MemoryService._not_found()
        return row, memory, role

    @staticmethod
    def _asset(session: Session, user_id: int, asset_id: int, lock: bool = False) -> MediaAsset:
        query = select(MediaAsset).where(
            MediaAsset.id == asset_id,
            MediaAsset.uploaded_by_user_id == user_id,
            MediaAsset.purpose.in_(MEMORY_MEDIA_PURPOSES),
            MediaAsset.is_del.is_(False),
        )
        if lock:
            query = query.with_for_update()
        row = session.scalar(query)
        if row is None:
            raise MemoryService._not_found()
        return row

    # [删除-旧] 文件头校验迁入上传确认模块。
    # @staticmethod
    # def _validate_file_signature(media_type: str, prefix: bytes) -> None:
    #     """拒绝常见图片/音视频类型与实际文件头不匹配的上传内容。"""
    #     is_image = (
    #         prefix.startswith(b"\xff\xd8\xff")
    #         or prefix.startswith(b"\x89PNG\r\n\x1a\n")
    #         or prefix.startswith((b"GIF87a", b"GIF89a"))
    #         or (prefix.startswith(b"RIFF") and prefix[8:12] == b"WEBP")
    #         or (
    #             len(prefix) >= 12
    #             and prefix[4:8] == b"ftyp"
    #             and prefix[8:12] in {b"heic", b"heix", b"mif1", b"avif"}
    #         )
    #     )
    #     is_video = (len(prefix) >= 12 and prefix[4:8] == b"ftyp") or prefix.startswith(
    #         b"\x1a\x45\xdf\xa3"
    #     )
    #     is_audio = (
    #         prefix.startswith((b"ID3", b"fLaC", b"OggS"))
    #         or (prefix.startswith(b"RIFF") and prefix[8:12] == b"WAVE")
    #         or (len(prefix) > 1 and prefix[0] == 0xFF and prefix[1] & 0xE0 == 0xE0)
    #         or prefix.startswith(b"\x1a\x45\xdf\xa3")
    #         or (len(prefix) >= 12 and prefix[4:8] == b"ftyp")
    #     )
    #     valid = {"image": is_image, "video": is_video, "audio": is_audio}.get(media_type, False)
    #     if not valid:
    #         raise HTTPException(
    #             status_code=422, detail="文件内容与声明的媒体类型不符或格式暂不支持"
    #         )

    @staticmethod
    def _asset_response(
        asset: MediaAsset, storage: ObjectStorageService | None = None
    ) -> MediaAssetResponse:
        settings = get_settings()
        url = None
        expires = None
        if (
            storage is not None
            and not asset.is_del
            and asset.upload_status in {"uploaded", "attached"}
        ):
            if asset.storage_target_code is not None:
                storage = storage.for_asset(asset)
            url = storage.create_read_url(
                asset.object_key, settings.object_storage_read_ttl_seconds
            )
            expires = datetime.now(timezone.utc) + timedelta(
                seconds=settings.object_storage_read_ttl_seconds
            )
        return MediaAssetResponse(
            id=asset.id,
            purpose=asset.purpose,
            media_type=asset.media_type,
            filename=asset.original_filename,
            content_type=asset.content_type,
            size_bytes=asset.size_bytes,
            duration_ms=asset.duration_ms,
            sample_rate_hz=asset.sample_rate_hz,
            upload_status=asset.upload_status,
            created_at=asset.created_at,
            download_url=url,
            url_expires_at=expires,
        )

    @staticmethod
    def _refresh_asset_status(session: Session, asset: MediaAsset) -> None:
        fragment_ref = (
            session.scalar(
                select(func.count(MemoryFragment.id)).where(
                    MemoryFragment.source_asset_id == asset.id, MemoryFragment.is_del.is_(False)
                )
            )
            or 0
        )
        attachment_ref = (
            session.scalar(
                select(func.count(FragmentAttachment.id)).where(
                    FragmentAttachment.media_asset_id == asset.id,
                    FragmentAttachment.is_del.is_(False),
                )
            )
            or 0
        )
        asset.upload_status = "attached" if fragment_ref + attachment_ref else "uploaded"

    def _refresh_assets_after_unlink(self, session: Session, asset_ids: set[int]) -> None:
        if not asset_ids:
            return
        assets = session.scalars(
            select(MediaAsset)
            .where(MediaAsset.id.in_(asset_ids), MediaAsset.is_del.is_(False))
            .order_by(MediaAsset.id)
            .with_for_update()
        ).all()
        # Autoflush is disabled. Publish the soft deletes before counting remaining links.
        session.flush()
        for asset in assets:
            self._refresh_asset_status(session, asset)

    @staticmethod
    def _fragment_filters(session_id, include_private: bool):
        filters = (MemoryFragment.session_id == session_id, MemoryFragment.is_del.is_(False))
        return filters if include_private else (*filters, MemoryFragment.is_private.is_(False))

    @classmethod
    def _latest_recorded_at(cls, session: Session, session_id: int) -> datetime | None:
        return session.scalar(
            select(func.max(MemoryFragment.recorded_at)).where(
                *cls._fragment_filters(session_id, True)
            )
        )

    @classmethod
    def _latest_excerpt(cls, session: Session, session_id: int, include_private: bool) -> str | None:
        excerpt = session.scalar(
            select(
                func.coalesce(
                    MemoryFragment.transcript_edited,
                    MemoryFragment.transcript_raw,
                    MemoryFragment.content_text,
                )
            )
            .where(*cls._fragment_filters(session_id, include_private))
            .order_by(MemoryFragment.recorded_at.desc(), MemoryFragment.sequence_no.desc())
            .limit(1)
        )
        return excerpt[:160] if excerpt else None

    # [新增] 当前页按会话聚合。共享会话的片段和旧版附件沿用详情页的隐私规则。
    @classmethod
    def _page_material(cls, db: Session, page_rows, actor: int):
        fragments = MemoryFragment
        attachments = FragmentAttachment
        session_ids = [row.id for row, _ in page_rows]
        owned_ids = [row.id for row, _ in page_rows if row.owner_user_id == actor]
        visible_fragments = (
            fragments.session_id.in_(session_ids),
            fragments.is_del.is_(False),
            or_(fragments.session_id.in_(owned_ids), fragments.is_private.is_(False)),
        )
        stats = {
            session_id: (count, duration)
            for session_id, count, duration in db.execute(
                select(
                    fragments.session_id, func.count(fragments.id),
                    func.coalesce(func.sum(MediaAsset.duration_ms), 0),
                )
                .outerjoin(MediaAsset, fragments.source_asset_id == MediaAsset.id)
                .where(*visible_fragments)
                .group_by(fragments.session_id)
            )
        }
        attachment_counts = {
            session_id: count
            for session_id, count in db.execute(
                select(attachments.session_id, func.count())
                .where(
                    attachments.session_id.in_(session_ids), attachments.is_del.is_(False),
                    or_(attachments.session_id.in_(owned_ids), cls._attachment_has_no_private_fragment()),
                )
                .group_by(attachments.session_id)
            )
        }
        # 最新片段为空时摘要仍为空，排序规则与单会话摘要一致。
        ranked = select(
            fragments.session_id,
            func.coalesce(
                fragments.transcript_edited, fragments.transcript_raw, fragments.content_text,
            ).label("excerpt"),
            func.row_number().over(
                partition_by=fragments.session_id,
                order_by=(fragments.recorded_at.desc(), fragments.sequence_no.desc()),
            ).label("rank"),
        ).where(*visible_fragments).subquery()
        excerpts = {
            session_id: excerpt[:160] if excerpt else None
            for session_id, excerpt in db.execute(
                select(ranked.c.session_id, ranked.c.excerpt).where(ranked.c.rank == 1)
            )
        }
        return stats, attachment_counts, excerpts

    def create_session(self, session: Session, user: User, body: SessionCreate) -> MemorySession:
        # [删除-旧] user_id = user.id
        # [删除-旧] session.rollback()
        # [删除-旧] with session.begin():
        # [删除-旧]     self._require_system_topic(session, user_id, body.topic_id)
        # [删除-旧]     return self.insert_session(session, user_id, body)
        row, _ = self.open_session(session, user.id, body)
        return row

    # [新增] 旧创建入口与统一开录共用同一套会话复用规则。
    def open_session(self, session: Session, owner_id: int, body: SessionCreate) -> tuple[MemorySession, bool]:
        session.rollback()
        with session.begin():
            if body.topic_id is not None:
                self._require_system_topic(session, owner_id, body.topic_id, lock=True)
                current = self._topic_session(session, owner_id, body.topic_id)
                if current is not None:
                    return current, False
            return self.insert_session(session, owner_id, body), True

    def other_session_id(self, db: Session, owner_id: int, *, create: bool = False) -> int:
        """优先复用未分类会话，只在首次申请上传时创建。"""
        db.rollback()
        with db.begin():
            if create:
                # 同一账号的首次上传串行，数据库唯一索引作为最终约束。
                owner = db.scalar(
                    select(User.id)
                    .where(User.id == owner_id, User.is_del.is_(False))
                    .with_for_update()
                )
                if owner is None:
                    raise self._not_found()
            session_id = db.scalar(
                select(MemorySession.id).where(
                    MemorySession.owner_user_id == owner_id,
                    MemorySession.session_kind == "other",
                    MemorySession.is_del.is_(False),
                )
            )
            if session_id is not None:
                return session_id
            if not create:
                raise self._not_found()
            row = self.insert_session(
                db, owner_id, SessionCreate(title="说两句", visibility="secret"),
                session_kind="other",
            )
            return row.id

    def free_recording_session_id(
        self, db: Session, owner_id: int, client_file_id: uuid.UUID, *, create: bool = False,
    ) -> int:
        """按首段文件定位本人会话，确认阶段只读取已授权的会话。"""
        db.rollback()
        with db.begin():
            if create:
                # 串行处理同一用户的首段申请，锁在签发存储授权前释放。
                owner = db.scalar(
                    select(User.id)
                    .where(User.id == owner_id, User.is_del.is_(False))
                    .with_for_update()
                )
                if owner is None:
                    raise self._not_found()
            row = db.scalar(
                select(MemorySession).where(
                    MemorySession.owner_user_id == owner_id,
                    MemorySession.free_recording_client_file_id == client_file_id,
                )
            )
            if row is not None:
                if row.is_del:
                    raise HTTPException(409, "这次自由录音会话已删除")
                return row.id
            if not create:
                raise self._not_found()
            return self.insert_session(
                db, owner_id, SessionCreate(title="说两句", visibility="secret"),
                free_recording_client_file_id=client_file_id,
            ).id

    @staticmethod
    def _topic_session(db, actor, topic_id):
        # 旧数据归并前取最早的有效会话，避免同一话题反复切换 ID。
        return db.scalar(
            select(MemorySession).where(
                MemorySession.owner_user_id == actor,
                MemorySession.topic_id == topic_id,
                MemorySession.is_del.is_(False),
            ).order_by(MemorySession.id).limit(1)
        )

    @staticmethod
    def _require_system_topic(db, actor, topic_id, *, lock=False):
        # 锁定同一话题，使旧创建和改绑请求在查重后依次写入。
        query = select(Topic.id).where(
            Topic.id == topic_id, Topic.is_enabled.is_(True), Topic.is_del.is_(False),
            system_topics(actor),
        )
        if db.scalar(query.with_for_update() if lock else query) is None:
            raise HTTPException(status_code=422, detail="话题不存在或不可用于该会话")

    @staticmethod
    def _visible_topic_title(db, actor, topic_id):
        if topic_id is None:
            return None
        topic = db.scalar(TopicService.visible_query(actor).where(Topic.id == topic_id))
        return topic.title if topic is not None else None

    @staticmethod
    def insert_session(
        session: Session, user_id: int, body: SessionCreate, *, session_kind: str = "regular",
        free_recording_client_file_id: uuid.UUID | None = None,
    ) -> MemorySession:
        """可在调用方的事务内创建故事会话。"""
        row = MemorySession(
            owner_user_id=user_id,
            topic_id=body.topic_id,
            session_kind=session_kind,
            free_recording_client_file_id=free_recording_client_file_id,
            title=body.title,
            visibility=body.visibility or (
                "private" if get_settings().memory_pipeline_enabled else None
            ),
            created_by=user_id,
            updated_by=user_id,
        )
        session.add(row)
        session.flush()
        # [新增] 会话与用户的首次选题在同一事务内登记。
        if row.topic_id is not None:
            register_topic(session, user_id, row.topic_id, actor=user_id, selected_at=row.created_at)
        return row

    def list_sessions(
        self,
        session: Session,
        user: User,
        page: int,
        page_size: int,
        sort: str,
        order: str,
        is_favorite: bool | None,
        *,
        session_kind: MemorySessionKind | None = None,
        group_by: Literal["year", "month"] | None = None,
        year: int | None = None,
        month: int | None = None,
        time_zone: str = "Asia/Shanghai",
    ) -> dict:
        if month is not None and year is None:
            raise HTTPException(status_code=422, detail="按月筛选时必须指定年份")
        try:
            zone = ZoneInfo(time_zone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=422, detail="无效的 IANA 时区") from exc
        user_id = user.id
        filters = [
            MemorySession.is_del.is_(False),
            # 首段尚未确认的自由录音不会占据历史列表或总数。
            or_(
                MemorySession.free_recording_client_file_id.is_(None),
                select(MemoryFragment.id).where(
                    MemoryFragment.session_id == MemorySession.id,
                    MemoryFragment.source_type == "audio",
                    MemoryFragment.is_del.is_(False),
                ).exists(),
            ),
            or_(
                MemorySession.owner_user_id == user_id,
                MemorySessionMember.id.is_not(None),
                and_(
                    MemorySession.visibility == "public",
                    MemorySession.owner_user_id.in_(
                        select(UserRelationship.related_user_id).where(
                            UserRelationship.subject_user_id == user_id,
                            UserRelationship.relationship_type == "family",
                            UserRelationship.status == "active",
                            UserRelationship.is_del.is_(False),
                        )
                    ),
                ),
            ),
        ]
        if is_favorite is not None:
            filters.append(MemorySession.is_favorite.is_(is_favorite))
        if session_kind is not None:
            filters.append(MemorySession.session_kind == session_kind)
        # 带方向的排序值完整指定排序，早期 sort 与 order 组合继续有效。
        if sort.endswith(("_asc", "_desc")):
            sort, order = sort.rsplit("_", 1)
        # [新增] 共享列表的顺序与最近录制时间都基于可见片段。
        shared_last = (
            select(func.max(MemoryFragment.recorded_at))
            .where(*self._fragment_filters(MemorySession.id, False))
            .correlate(MemorySession)
            .scalar_subquery()
        )
        visible_last = case(
            (MemorySession.owner_user_id == user_id, MemorySession.last_material_at),
            else_=shared_last,
        )
        sort_column = (
            MemorySession.created_at
            if sort == "created_at"
            # [删除-旧] else func.coalesce(MemorySession.last_material_at, MemorySession.created_at)
            else func.coalesce(visible_last, MemorySession.created_at)
        )
        # 按与历史排序相同的时间字段筛选；本地自然月的边界转换为 UTC，便于数据库裁剪候选集。
        if year is not None:
            first_month = month or 1
            start = datetime(year, first_month, 1, tzinfo=zone)
            if month is None or first_month == 12:
                next_year, next_month = year + 1, 1
            else:
                next_year, next_month = year, first_month + 1
            try:
                filters.append(sort_column >= start.astimezone(timezone.utc))
            except OverflowError:
                # 公元 1 年的当地零点可能早于可表达的 UTC 起点。
                if year != 1:
                    raise
            if next_year <= 9999:
                end = datetime(next_year, next_month, 1, tzinfo=zone)
                filters.append(sort_column < end.astimezone(timezone.utc))
        ordering = sort_column.desc() if order == "desc" else sort_column.asc()
        candidates = session.execute(
            # [删除-旧] select(MemorySession, MemorySessionMember)
            select(MemorySession, MemorySessionMember, visible_last)
            .outerjoin(
                MemorySessionMember,
                (
                    (MemorySessionMember.session_id == MemorySession.id)
                    & (MemorySessionMember.user_id == user_id)
                    & (MemorySessionMember.status == "active")
                    & MemorySessionMember.is_del.is_(False)
                    & or_(
                        MemorySessionMember.valid_until.is_(None),
                        MemorySessionMember.valid_until > datetime.now(timezone.utc),
                    )
                ),
            )
            .where(*filters)
            .order_by(ordering, MemorySession.id.desc()),
        )
        # Filter invalid source relationships before counting or slicing a page.
        rows = [
            (row, last_recorded_at)
            for row, member, last_recorded_at in candidates
            if row.owner_user_id == user_id
            or (member is not None and self._shared_access_is_effective(session, row, member))
            or (row.visibility == "public" and self._public_access(session, row, user_id))
        ]
        total = len(rows)
        start = (page - 1) * page_size
        if group_by is not None:
            # 先完成与明细相同的权限过滤，再按本地日期聚合；分组无需读取片段统计、附件或摘要。
            counts = Counter()
            for row, last_recorded_at in rows:
                recorded_at = (
                    row.created_at if sort == "created_at" else last_recorded_at or row.created_at
                )
                if recorded_at.tzinfo is None:
                    recorded_at = recorded_at.replace(tzinfo=timezone.utc)
                local = recorded_at.astimezone(zone)
                counts[(local.year, local.month if group_by == "month" else None)] += 1
            groups = []
            for group_year, group_month in sorted(counts, reverse=order == "desc"):
                group = {"year": group_year, "session_count": counts[(group_year, group_month)]}
                if group_month is not None:
                    group["month"] = group_month
                groups.append(group)
            return {
                "group_by": group_by,
                "items": groups[start : start + page_size],
                "page": page,
                "page_size": page_size,
                "total": len(groups),
                "session_total": total,
            }
        page_rows = rows[start : start + page_size]
        if not page_rows:
            return {"items": [], "page": page, "page_size": page_size, "total": total}
        stats, attachment_counts, excerpts = self._page_material(session, page_rows, user_id)
        topic_ids = {row.topic_id for row, _ in page_rows if row.topic_id is not None}
        topic_titles = {}
        if topic_ids:
            topic_titles = {
                topic_id: title
                for topic_id, title in session.execute(
                    TopicService.visible_query(user_id)
                    .with_only_columns(Topic.id, Topic.title)
                    .where(Topic.id.in_(topic_ids))
                )
            }
        items = []
        # [删除-旧] 每个会话单独查询片段数、附件数、总时长、话题名称和最新摘要。
        # fragment_count = session.scalar(select(func.count(MemoryFragment.id)).where(*fragment_filters))
        # attachment_count = session.scalar(select(func.count()).select_from(
        #     self._attachment_query(row.id, None, include_private=owner).subquery()))
        # duration_ms = session.scalar(select(func.coalesce(func.sum(MediaAsset.duration_ms), 0))
        #     .join(MemoryFragment, MemoryFragment.source_asset_id == MediaAsset.id).where(*fragment_filters))
        # topic_title = self._visible_topic_title(session, user_id, row.topic_id)
        # 摘要使用录制时间，与会话的最近素材时间保持一致。
        # excerpt = self._latest_excerpt(session, row.id, owner)
        for row, last_recorded_at in page_rows:
            fragment_count, duration_ms = stats.get(row.id, (0, 0))
            items.append(
                {
                    "id": row.id,
                    "session_kind": row.session_kind,
                    "topic_id": row.topic_id,
                    "topic_title": topic_titles.get(row.topic_id),
                    "title": row.title,
                    "is_favorite": row.is_favorite,
                    "visibility": row.visibility,
                    "last_recorded_at": last_recorded_at,
                    "created_at": row.created_at,
                    "fragment_count": fragment_count,
                    "attachment_count": attachment_counts.get(row.id, 0),
                    "duration_ms": duration_ms,
                    "transcript_excerpt": excerpts.get(row.id),
                }
            )
        return {"items": items, "page": page, "page_size": page_size, "total": total}

    def patch_session(
        self, session: Session, user: User, session_id: int, body: SessionPatch
    ) -> MemorySession:
        values = body.model_dump(exclude_unset=True)
        if not values:
            raise HTTPException(status_code=422, detail="至少提供一个要更新的字段")
        actor = user.id
        session.rollback()
        with session.begin():
            row, _ = self._session_access(session, actor, session_id, lock=True, owner_only=True)
            # [删除-旧] if row.session_kind == "other" and (...):
            is_free_recording = (
                row.session_kind == "other" or row.free_recording_client_file_id is not None
            )
            if is_free_recording and (
                values.get("topic_id") is not None
                or values.get("visibility", "secret") != "secret"
            ):
                raise HTTPException(409, "未分类会话不能绑定话题或共享")
            if "topic_id" in values and values["topic_id"] != row.topic_id:
                current = session.get(Topic, row.topic_id) if row.topic_id else None
                if current and current.source_kind in ("family_prompt", "ai_follow_up"):
                    raise HTTPException(409, "家人点题或访谈会话的话题不能更换")
                # [删除-旧] self._require_system_topic(session, actor, values["topic_id"])
                target = values["topic_id"]
                if target is not None:
                    self._require_system_topic(session, actor, target, lock=True)
                    if self._topic_session(session, actor, target) is not None:
                        raise HTTPException(409, "该话题已有录音会话")
                    register_topic(session, actor, target, actor=actor, selected_at=datetime.now(timezone.utc))
            for key, value in values.items():
                setattr(row, key, value)
            row.updated_by = user.id
            if "visibility" in values:
                schedule_material_validation(
                    session, row.owner_user_id, row.id, actor_id=user.id, reason="visibility_changed",
                )
        return row

    def delete_session(self, session: Session, user: User, session_id: int) -> None:
        with session.begin():
            row, _ = self._session_access(session, user.id, session_id, lock=True, owner_only=True)
            if row.session_kind == "other":
                raise HTTPException(409, "未分类会话可以删除录音片段，不能删除会话")
            now = datetime.now(timezone.utc)
            row.is_del = True
            row.updated_by = user.id
            row.updated_at = now
            fragments = session.scalars(
                select(MemoryFragment).where(
                    MemoryFragment.session_id == row.id, MemoryFragment.is_del.is_(False)
                )
            ).all()
            affected_asset_ids = {
                fragment.source_asset_id
                for fragment in fragments
                if fragment.source_asset_id is not None
            }
            for fragment in fragments:
                fragment.is_del = True
                fragment.updated_by = user.id
                fragment.updated_at = now
            attachments = session.scalars(
                select(FragmentAttachment).where(
                    FragmentAttachment.session_id == row.id,
                    FragmentAttachment.is_del.is_(False),
                )
            ).all()
            for attachment in attachments:
                attachment.is_del = True
                attachment.updated_by = user.id
                attachment.updated_at = now
                affected_asset_ids.add(attachment.media_asset_id)
            self._refresh_assets_after_unlink(session, affected_asset_ids)
            # 该会话的历史元素可能支撑其他会话的核对问题。
            if get_settings().ai_wish_enabled and fragments:
                from app.services import wish_processing
                from app.services.memory_validation_queue import lock_owner

                lock_owner(session, row.owner_user_id)
                affected = wish_processing.retire(session, [fragment.id for fragment in fragments])
                wish_processing.refresh(session, affected)
            if row.visibility is not None:
                schedule_material_validation(
                    session, row.owner_user_id, row.id, actor_id=user.id, reason="session_deleted",
                )

    # 在既有作用域格式内区分批量尝试与服务端生成的单文件上传键。
    @staticmethod
    def batch_attachment_upload_key(
        user_id: int, session_id: int, fragment_id: int | None, client_file_id: uuid.UUID, *, regional: bool = False
    ) -> str:
        marker = "batch-v2-" if regional else "batch-"
        return f"users/{user_id}/attachment/scope/{session_id}/{fragment_id or 0}/{marker}{client_file_id.hex}"

    @staticmethod
    def _find_confirmed_upload(
        session: Session, user_id: int, purpose: str, media_type: str, digest: str, size: int,
        target_code: str | None = None,
    ) -> MediaAsset | None:
        return session.scalar(
            select(MediaAsset).where(
                MediaAsset.uploaded_by_user_id == user_id,
                MediaAsset.storage_target_code == target_code,
                MediaAsset.purpose == purpose,
                MediaAsset.media_type == media_type,
                MediaAsset.content_sha256 == digest,
                MediaAsset.size_bytes == size,
                MediaAsset.upload_status.in_(CONFIRMED_UPLOAD_STATES),
                MediaAsset.is_del.is_(False),
            )
        )

    @staticmethod
    def _signed_upload(
        asset: MediaAsset, storage: ObjectStorageService, ttl_seconds: int | None = None
    ) -> dict:
        expires_at = asset.upload_expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if ttl_seconds is None:
            # 批量授权的签名上限取数据库记录到期时间，含重发和等待锁的情况。
            ttl_seconds = int((expires_at - datetime.now(timezone.utc)).total_seconds())
            if ttl_seconds < 1:
                raise UploadItemError(409, "上传授权已失效", code="authorization_expired")
        if asset.storage_target_code is not None and storage.sts is not None:
            # [新增] 凭证在路由层签发，避免重放时在数据库锁内调用 STS。
            return {
                "reused": False,
                "asset_id": asset.id,
                "provider": asset.storage_provider,
                "region": asset.storage_region,
                "bucket": asset.bucket_name,
                "object_key": storage.sts.staging_key(asset.object_key),
                "expires_at": expires_at,
                "_sts": storage.sts,
                "_final_key": asset.object_key,
                "_content_type": asset.content_type,
            }
        return {
            "reused": False,
            "asset_id": asset.id,
            "upload_method": "PUT",
            "upload_url": storage.create_upload_url(
                asset.object_key, asset.content_type, ttl_seconds, asset.expected_size_bytes
            ),
            "required_headers": {"Content-Type": asset.content_type, "If-None-Match": "*"},
            "expires_at": expires_at,
            **({
                "provider": asset.storage_provider,
                "region": asset.storage_region,
                "bucket": asset.bucket_name,
                "object_key": asset.object_key,
            } if asset.storage_target_code is not None else {}),
        }

    def _replay_attachment_authorization(
        self,
        session: Session,
        asset: MediaAsset,
        body: UploadAuthorizationRequest,
        storage: ObjectStorageService,
    ) -> dict:
        if asset.is_del:
            raise UploadItemError(404, "原上传记录已删除", code="asset_unavailable")
        metadata = (
            asset.original_filename,
            asset.media_type,
            asset.content_type,
            asset.expected_size_bytes,
            asset.expected_sha256,
        )
        if metadata != (
            body.filename,
            body.media_type,
            body.content_type,
            body.size_bytes,
            body.sha256.lower() if body.sha256 else None,
        ):
            raise UploadItemError(
                409, "同一 client_file_id 已用于不同文件信息", code="file_id_conflict"
            )
        resolved = (
            self._batch_completion_asset(session, asset, asset.object_key)
            if asset.purpose == "attachment"
            else asset
        )
        if resolved.upload_status in CONFIRMED_UPLOAD_STATES:
            return {"reused": True, "asset_id": resolved.id}
        require_pending_upload(resolved)
        return self._signed_upload(resolved, storage)

    # 有效关联按 ID 选择，文件被保留多次时也能返回稳定的代表关联。
    @staticmethod
    def _active_attachment_id(session: Session, session_id: int, asset_id: int) -> int | None:
        return session.scalar(
            select(FragmentAttachment.id)
            .where(
                FragmentAttachment.session_id == session_id,
                FragmentAttachment.media_asset_id == asset_id,
                FragmentAttachment.is_del.is_(False),
            )
            .order_by(FragmentAttachment.id)
            .limit(1)
        )

    @staticmethod
    def _attachment_operation(
        session: Session, session_id: int, user_id: int, client_file_id: uuid.UUID,
        *, fragment_id: int | None
    ) -> FragmentAttachment | None:
        # 软删除后保留操作记录，旧请求重放时不能重新创建附件。
        link = session.scalar(
            select(FragmentAttachment).where(
                FragmentAttachment.session_id == session_id,
                FragmentAttachment.fragment_id == fragment_id,
                FragmentAttachment.created_by == user_id,
                FragmentAttachment.client_file_id == client_file_id,
            )
        )
        if link is not None and link.is_del:
            raise UploadItemError(409, "此次操作创建的附件已删除", code="attachment_deleted")
        return link

    @staticmethod
    def _pending_attachment_grant(
        session: Session, user_id: int, batch_key: str, body: UploadAuthorizationRequest, digest: str,
        target_code: str | None = None,
    ) -> dict | None:
        # 调用方持有片段锁。同一片段的并行询问共用已有的直传对象键。
        prefix = batch_key.rsplit("-", 1)[0] + "-"
        pending = session.scalar(
            select(MediaAsset)
            .where(
                MediaAsset.uploaded_by_user_id == user_id,
                MediaAsset.purpose == "attachment",
                MediaAsset.media_type == body.media_type,
                MediaAsset.expected_size_bytes == body.size_bytes,
                MediaAsset.expected_sha256 == digest,
                or_(
                    MediaAsset.object_key.startswith(prefix, autoescape=True),
                    MediaAsset.object_key.startswith(f"meike/{prefix}", autoescape=True),
                ),
                MediaAsset.storage_target_code == target_code,
                MediaAsset.upload_status == "pending_upload",
                MediaAsset.upload_expires_at > datetime.now(timezone.utc),
                MediaAsset.is_del.is_(False),
            )
            .order_by(MediaAsset.id)
            .limit(1)
        )
        if pending is None:
            return None
        expires_at = pending.upload_expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        return {
            "asset_id": pending.id,
            "representative_client_file_id": uuid.UUID(hex=pending.object_key.rsplit("-", 1)[-1]),
            "expires_at": expires_at,
        }

    # [新增] 在会话锁内确定首选存储。故障回退限于部署配置允许的目标。
    @staticmethod
    def _regional_storage(memory, storage, preferred_region):
        primary, selected = MemoryService.select_regional_storage(
            storage, preferred_region, memory.storage_target_code
        )
        memory.storage_target_code = primary
        return selected

    @staticmethod
    def select_regional_storage(
        storage: ObjectStorageService, preferred_region: str | None, primary: str | None = None
    ) -> tuple[str, ObjectStorageService]:
        settings = get_settings()
        targets = storage.configured_targets()
        if primary is None:
            default = settings.object_storage_v2_default_target
            if default is None:
                raise UploadItemError(503, "Storage target unavailable", code="storage_target_unavailable", retryable=True)
            eligible = [default, *settings.object_storage_v2_fallbacks.get(default, [])]
            primary = next(
                (code for code in eligible if targets.get(code, {}).get("region") == preferred_region
                 and preferred_region is not None and targets.get(code, {}).get("enabled", True)),
                default,
            )
        for code in [primary, *settings.object_storage_v2_fallbacks.get(primary, [])]:
            if code in targets and targets[code].get("enabled", True):
                try:
                    return primary, storage.for_target(code)
                except HTTPException as exc:
                    if exc.status_code != 503:
                        raise
        raise UploadItemError(503, "Storage target unavailable", code="storage_target_unavailable", retryable=True)

    @staticmethod
    def _asset_matches_story(asset, memory, *, source=False):
        if asset.storage_target_code is None:
            return False
        if source:
            return asset.object_key.removeprefix("meike/").split("/")[4:6] == [str(memory.id), "0"]
        primary = memory.storage_target_code
        return primary is not None and asset.storage_target_code in (
            primary, *get_settings().object_storage_v2_fallbacks.get(primary, [])
        )

    def create_upload_authorization(
        self,
        session: Session,
        user: User,
        body: UploadAuthorizationRequest,
        storage: ObjectStorageService,
        *,
        batch_file_id: uuid.UUID | None = None,
        ask_about_attachment_duplicates: bool = False,
        regional: bool = False,
        preferred_region: str | None = None,
        expected_topic_id: int | None = None,
        check_source_write: bool = False,
    ) -> dict:
        settings = get_settings()
        # 先缓存标量主键；后续预检回滚会使 ORM 对象过期，不能再通过 user.id 触发隐式查询。
        user_id = user.id
        if body.purpose == "recording":
            if (
                body.media_type != "audio"
                or body.session_id is None
                or body.fragment_id is not None
            ):
                raise HTTPException(status_code=422, detail="录音上传需要 audio 类型和 session_id")
        elif body.purpose == "attachment":
            if (
                body.media_type not in {"image", "video", "audio"}
                or (body.fragment_id is None) == (body.session_id is None)
            ):
                raise HTTPException(status_code=422, detail="附件上传需要 session_id / fragment_id")
        else:
            if (
                body.media_type not in {"text", "video"}
                or body.session_id is None
                or body.fragment_id is not None
            ):
                raise HTTPException(
                    status_code=422, detail="source upload requires text/video and session_id"
                )
        limits = {
            "audio": settings.object_storage_max_audio_bytes,
            "image": settings.object_storage_max_image_bytes,
            "video": settings.object_storage_max_video_bytes,
            "text": settings.object_storage_max_text_bytes,
        }
        if body.size_bytes > limits[body.media_type]:
            raise HTTPException(status_code=413, detail="文件超过允许大小")
        if (
            body.media_type == "image"
            and not body.content_type.startswith("image/")
            or body.media_type == "video"
            and not body.content_type.startswith("video/")
            or body.media_type == "audio"
            and not body.content_type.startswith("audio/")
            or body.media_type == "text"
            and not body.content_type.startswith("text/")
        ):
            raise HTTPException(status_code=422, detail="文件类型与 Content-Type 不匹配")
        session.rollback()
        now = datetime.now(timezone.utc)
        expires_at = now + timedelta(seconds=settings.object_storage_upload_ttl_seconds)
        with session.begin():
            if body.fragment_id is not None:
                _, memory, role = self._fragment_access(
                    session, user_id, body.fragment_id, lock=True
                )
            else:
                memory, role = self._session_access(session, user_id, body.session_id, lock=True)
            if expected_topic_id is not None and memory.topic_id != expected_topic_id:
                raise self._not_found()
            if body.purpose != "attachment":
                self._require_source_owner(memory, role)
                if check_source_write:
                    self.require_session_source_write(session, user_id, memory)
            self._require_contribution(session, memory, user, role)
            batch_key = None
            if regional:
                storage = self._regional_storage(
                    memory, storage, preferred_region if role == "owner" else None
                )
            if batch_file_id is not None:
                if body.purpose == "attachment":
                    batch_key = self.batch_attachment_upload_key(
                        user_id, memory.id, body.fragment_id, batch_file_id, regional=regional
                    )
                else:
                    assert regional
                    batch_key = f"users/{user_id}/{body.purpose}/scope/{memory.id}/0/source-v2-{batch_file_id.hex}"
                if ask_about_attachment_duplicates or (regional and body.purpose == "attachment"):
                    # 先查操作级幂等记录，再决定是否需要签发或复用文件。
                    link = self._attachment_operation(
                        session, memory.id, user_id, batch_file_id, fragment_id=body.fragment_id
                    )
                    if link is not None:
                        linked_asset = self._asset(session, user_id, link.media_asset_id)
                        if (
                            (regional and not self._asset_matches_story(linked_asset, memory))
                            or (not regional and linked_asset.storage_target_code is not None)
                            or linked_asset.media_type != body.media_type
                            or linked_asset.size_bytes != body.size_bytes
                            or (body.sha256 and linked_asset.content_sha256 != body.sha256.lower())
                        ):
                            raise UploadItemError(
                                409,
                                "同一 client_file_id 已用于其他文件",
                                code="file_id_conflict",
                            )
                        return {
                            "reused": True,
                            "asset_id": link.media_asset_id,
                            "attachment_id": link.id,
                            "operation_replay": True,
                        }
                attempt = session.scalar(
                    select(MediaAsset)
                    .where(MediaAsset.object_key.in_((batch_key, f"meike/{batch_key}")))
                    .order_by(MediaAsset.id)
                    .with_for_update()
                )
                if attempt is not None:
                    if attempt.uploaded_by_user_id != user_id:
                        raise UploadItemError(404, "此上传记录不可用", code="asset_unavailable")
                    if regional and attempt.storage_target_code != storage.target_code:
                        storage = storage.for_asset(attempt)
                        if not storage.configured_targets()[storage.target_code].get("enabled", True):
                            raise UploadItemError(409, "Storage target changed; request a new upload",
                                                  code="storage_target_changed")
                    grant = self._replay_attachment_authorization(session, attempt, body, storage)
                    if ask_about_attachment_duplicates and grant["reused"]:
                        grant["attachment_id"] = self._active_attachment_id(
                            session, memory.id, grant["asset_id"]
                        )
                    return grant
            if body.sha256 and (not regional or body.purpose == "attachment"):
                existing = self._find_confirmed_upload(
                    session,
                    user_id,
                    body.purpose,
                    body.media_type,
                    body.sha256.lower(),
                    body.size_bytes,
                    storage.target_code,
                )
                if existing is not None:
                    grant = {"reused": True, "asset_id": existing.id}
                    if ask_about_attachment_duplicates:
                        grant["attachment_id"] = self._active_attachment_id(
                            session, memory.id, existing.id
                        )
                    return grant
                if ask_about_attachment_duplicates and batch_key is not None:
                    pending = self._pending_attachment_grant(
                        session, user_id, batch_key, body, body.sha256.lower(), storage.target_code
                    )
                    if pending is not None:
                        return pending
            key = batch_key or (
                f"users/{user_id}/{body.purpose}/scope/{memory.id}/"
                f"{body.fragment_id or 0}/{uuid.uuid4().hex}"
            )
            key = storage.meike_user_key(key)
            asset = MediaAsset(
                uploaded_by_user_id=user_id,
                purpose=body.purpose,
                media_type=body.media_type,
                storage_provider=storage.provider,
                storage_region=storage.region,
                bucket_name=storage.bucket,
                object_key=key,
                storage_target_code=storage.target_code,
                original_filename=body.filename,
                content_type=body.content_type,
                expected_size_bytes=body.size_bytes,
                expected_sha256=body.sha256.lower() if body.sha256 else None,
                upload_status="pending_upload",
                upload_expires_at=expires_at,
                created_by=user_id,
                updated_by=user_id,
            )
            session.add(asset)
            session.flush()
        ttl = settings.object_storage_upload_ttl_seconds if batch_file_id is None else None
        return self._signed_upload(asset, storage, ttl)

    # [删除-旧] 上传授权状态校验迁入上传确认模块。
    # @staticmethod
    # def _require_pending_upload(asset: MediaAsset) -> None:
    #     expires_at = asset.upload_expires_at
    #     if expires_at.tzinfo is None:
    #         expires_at = expires_at.replace(tzinfo=timezone.utc)
    #     if asset.upload_status != "pending_upload" or expires_at <= datetime.now(timezone.utc):
    #         code = (
    #             "authorization_expired"
    #             if asset.upload_status in {"pending_upload", "expired"}
    #             else "asset_unavailable"
    #         )
    #         raise UploadItemError(409, "上传授权已失效或素材状态不可确认", code=code)

    # [修改] 在已加锁的上传范围内复核显式话题。
    def _check_upload_scope(
        self, session: Session, user: User, key: str, *, lock: bool, expected_topic_id: int | None = None,
    ) -> None:
        parts = key.removeprefix("meike/").split("/")
        if len(parts) < 4 or parts[3] != "scope":
            return
        try:
            _, _, purpose, _, session_id, fragment_id, _ = parts
            session_id, fragment_id = int(session_id), int(fragment_id)
        except ValueError:
            raise self._not_found() from None
        if fragment_id:
            _, memory, role = self._fragment_access(
                session,
                user.id,
                fragment_id,
                lock=lock,
                expected_session_id=session_id,
            )
        else:
            memory, role = self._session_access(session, user.id, session_id, lock=lock)
        if purpose != "attachment":
            self._require_source_owner(memory, role)
        self._require_contribution(session, memory, user, role)
        self.require_upload_topic(memory, expected_topic_id)

    # 待确认对象与查重替身必须属于原批量尝试；已验证附件可以同账号跨片段复用。
    def _batch_completion_asset(
        self, session: Session, asset: MediaAsset, expected_key: str
    ) -> MediaAsset:
        if asset.purpose != "attachment" or (
            asset.upload_status not in CONFIRMED_UPLOAD_STATES
            and asset.object_key.removeprefix("meike/") != expected_key.removeprefix("meike/")
        ):
            raise UploadItemError(404, "此素材不可用于该附件上传", code="asset_unavailable")
        if asset.upload_status == "failed" and asset.content_sha256 and asset.size_bytes:
            resolved = self._find_confirmed_upload(
                session,
                asset.uploaded_by_user_id,
                asset.purpose,
                asset.media_type,
                asset.content_sha256,
                asset.size_bytes,
                asset.storage_target_code,
            )
            if resolved is not None:
                return resolved
        return asset

    @staticmethod
    def require_session_source_write(db: Session, actor: int, memory: MemorySession) -> None:
        if memory.owner_user_id != actor:
            raise HTTPException(403, "原始素材只能由会话所有者上传")
        # 话题服务复用本服务来建立会话，因此在执行校验时再导入。
        from app.services.topic_recording_service import require_session_recording_write

        require_session_recording_write(db, actor, memory)

    def complete_upload(
        self,
        session: Session,
        user: User,
        asset_id: int,
        body: UploadCompleteRequest,
        storage: ObjectStorageService,
        *,
        attachment_upload_key: str | None = None,
        regional_session_id: int | None = None,
        source_upload_id: uuid.UUID | None = None,
        upload_receipt_url: str | None = None,
        expected_purpose: str | None = None,
        check_source_write: bool = False,
        expected_topic_id: int | None = None,
    ) -> MediaAsset:
        user_id = user.id
        asset = self._asset(session, user_id, asset_id)
        if expected_purpose is not None and asset.purpose != expected_purpose:
            raise self._not_found()
        verification = None
        if regional_session_id is not None:
            memory, role = self._session_access(session, user_id, regional_session_id)
            self._require_contribution(session, memory, user, role)
            self.require_upload_topic(memory, expected_topic_id)
            if source_upload_id is not None:
                self._require_source_owner(memory, role)
                if check_source_write:
                    self.require_session_source_write(session, user_id, memory)
                expected = f"users/{user_id}/{asset.purpose}/scope/{memory.id}/0/source-v2-{source_upload_id.hex}"
                matches = (
                    asset.purpose in {"recording", "source"}
                    and asset.object_key.removeprefix("meike/") == expected
                )
            else:
                matches = asset.purpose == "attachment"
            if not matches or not self._asset_matches_story(asset, memory, source=source_upload_id is not None):
                raise UploadItemError(404, "Upload target mismatch", code="asset_unavailable")
            # [删除-旧] 原地定位存储并校验上传回执。
            # storage = storage.for_asset(asset)
            # if upload_receipt_url is not None and not storage.matches_upload_url(asset.object_key, upload_receipt_url):
            #     raise UploadItemError(422, "Upload receipt does not match authorized object", code="file_mismatch")
            # [修改] 在原授权上下文中核验回执，再处理附件复用。
            verification = UploadVerification.from_asset(storage, asset, regional=True)
            if upload_receipt_url is not None and not verification.matches_receipt(upload_receipt_url):
                raise UploadItemError(
                    422, "Upload receipt does not match authorized object", code="file_mismatch"
                )
        elif asset.storage_target_code is not None:
            raise UploadItemError(404, "Use the regional upload confirmation endpoint", code="asset_unavailable")
        if attachment_upload_key is not None:
            asset = self._batch_completion_asset(session, asset, attachment_upload_key)
        if asset.upload_status in CONFIRMED_UPLOAD_STATES:
            return asset
        require_pending_upload(asset)
        purpose, media_type = asset.purpose, asset.media_type
        object_key = asset.object_key
        self._check_upload_scope(session, user, object_key, lock=False)
        # [删除-旧] 单独准备、读取并计算上传对象摘要。
        # expected_sha256, declared_type = asset.expected_sha256, asset.content_type
        # # Release the read transaction while the object is being downloaded and hashed.
        # session.rollback()
        # try:
        #     if regional_session_id is not None:
        #         storage.prepare_uploaded_object(object_key, expected_size)
        #     size, content_type, digest, prefix = storage.inspect_and_hash(
        #         object_key,
        #         expected_size,
        #         validate_utf8=media_type == "text",
        #     )
        verification = verification or UploadVerification.from_asset(storage, asset)
        # Release the read transaction while the object is being downloaded and hashed.
        session.rollback()
        try:
            size, content_type, digest, prefix = verification.inspect(
                validate_utf8=media_type == "text"
            )
        except HTTPException as exc:
            if attachment_upload_key is not None and exc.status_code == 409:
                raise UploadItemError(
                    409, str(exc.detail), code="upload_not_found", retryable=True
                ) from exc
            raise
        # [删除-旧] 独立校验大小、媒体类型、文件头和摘要。
        # actual_type = content_type.split(";")[0].strip().lower()
        # if size != expected_size or actual_type != declared_type.split(";")[0].strip().lower():
        #     raise HTTPException(status_code=422, detail="已上传文件的大小或类型与声明不符")
        # # Text is validated incrementally over the full stream by the storage adapter.
        # if media_type != "text":
        #     self._validate_file_signature(media_type, prefix)
        # if expected_sha256 and not hmac.compare_digest(digest, expected_sha256.lower()):
        #     raise HTTPException(status_code=422, detail="已上传文件 SHA-256 与声明不符")
        # [修改] 保留原始素材和批量附件的错误详情及校验顺序。
        if not verification.matches_object(size, content_type, normalize_type=True):
            raise HTTPException(status_code=422, detail="已上传文件的大小或类型与声明不符")
        # Text is validated incrementally over the full stream by the storage adapter.
        if media_type != "text":
            validate_file_signature(media_type, prefix)
        if not verification.matches_digest(digest):
            raise HTTPException(status_code=422, detail="已上传文件 SHA-256 与声明不符")
        try:
            with session.begin():
                self._check_upload_scope(session, user, object_key, lock=True, expected_topic_id=expected_topic_id)
                # Another request may have confirmed or linked the object during the hash check.
                asset = self._asset(session, user_id, asset_id, lock=True)
                if attachment_upload_key is not None:
                    asset = self._batch_completion_asset(session, asset, attachment_upload_key)
                if asset.upload_status in CONFIRMED_UPLOAD_STATES:
                    return asset
                require_pending_upload(asset)
                asset.size_bytes = size
                asset.content_sha256 = digest
                asset.duration_ms = body.duration_ms
                asset.sample_rate_hz = body.sample_rate_hz
                asset.upload_status = "uploaded"
                asset.uploaded_at = datetime.now(timezone.utc)
                asset.updated_by = user_id
        except IntegrityError:
            # 并发上传同一文件时，部分唯一索引可能由另一请求先成功占用。
            with session.begin():
                self._check_upload_scope(session, user, object_key, lock=True, expected_topic_id=expected_topic_id)
                pending = self._asset(session, user_id, asset_id, lock=True)
                if attachment_upload_key is not None:
                    pending = self._batch_completion_asset(session, pending, attachment_upload_key)
                if pending.upload_status in CONFIRMED_UPLOAD_STATES:
                    return pending
                require_pending_upload(pending)
                existing = self._find_confirmed_upload(
                    session, user_id, purpose, media_type, digest, size, pending.storage_target_code
                )
                if existing is None:
                    raise
                pending.upload_status = "failed"
                # 批量重试可用已校验的摘要找到真正的素材，即使未提交预期 SHA-256。
                if purpose == "attachment" and object_key.rsplit("/", 1)[-1].startswith("batch-"):
                    pending.content_sha256 = digest
                    pending.size_bytes = size
                pending.purge_after = datetime.now(timezone.utc) + timedelta(days=30)
                pending.updated_by = user_id
            return existing
        return asset

    def create_fragment(
        self,
        session: Session,
        user: User,
        session_id: int,
        body: FragmentCreate,
        *,
        after_flush: Callable[[MemoryFragment], None] | None = None,
        request_key: uuid.UUID | None = None,
        expected_topic_id: int | None = None,
        before_insert: Callable[[], None] | None = None,
    ) -> MemoryFragment:
        # 统一处理文本、音频、视频片段，并在每条素材记录上保存提供者。
        # [COMPAT] Keep audio_asset_id accepted as a source_asset_id alias.
        source_asset_id = body.source_asset_id or body.audio_asset_id
        request_hash = None
        if request_key is not None:
            # 空定位数组维持存量幂等指纹。
            excluded = {"audio_asset_id"}
            for field in (
                "transcript_segments", "source_origin", "narrator_user_id", "narrator_spans",
                "is_private",
                "allow_external_wish_analysis",
            ):
                if not getattr(body, field):
                    excluded.add(field)
            payload = body.model_dump(mode="json", exclude=excluded)
            payload["source_asset_id"] = source_asset_id
            request_hash = sha256(
                json.dumps(payload, sort_keys=True, ensure_ascii=True).encode("utf-8")
            ).hexdigest()
        with session.begin():
            row, role = self._session_access(session, user.id, session_id, lock=True)
            self._require_source_owner(row, role)
            if expected_topic_id is not None and row.topic_id != expected_topic_id:
                raise self._not_found()
            if body.is_private and role != "owner":
                raise HTTPException(status_code=403, detail="只有会话所有者可以保存隐私录音")
            wish_scope = None
            if body.allow_external_wish_analysis:
                if role != "owner":
                    raise HTTPException(403, "仅录音所有者可授权心愿分析")
                from app.services.memory_extraction_service import MemoryExtractionService

                wish_scope = MemoryExtractionService()._model_scope()
            contributor = self._require_contribution(session, row, user, role)
            # 持有会话锁时查找请求键，同一次保存只允许首次请求落库。
            if request_key is not None:
                existing = session.scalar(
                    select(MemoryFragment).where(
                        MemoryFragment.session_id == row.id,
                        MemoryFragment.created_by == user.id,
                        MemoryFragment.client_request_key == request_key,
                    )
                )
                if existing is not None:
                    if existing.is_del or existing.client_request_hash != request_hash:
                        raise HTTPException(
                            status_code=409, detail="该幂等键已被其他内容或已删除片段使用"
                        )
                    return existing
            if before_insert is not None:
                before_insert()
            if row.visibility is None:
                if body.source_origin or body.narrator_user_id is not None or body.narrator_spans:
                    raise HTTPException(status_code=409, detail="来源和叙述者标注需启用版本化会话")
            elif body.source_type == "audio" and (body.transcript_raw is not None or body.transcript_segments):
                # 有原声的新版会话由服务端完成转写。
                raise HTTPException(status_code=422, detail="音频转写及时间定位由服务端生成")
            asset = (
                self._asset(session, user.id, source_asset_id, lock=True)
                if source_asset_id is not None
                else None
            )
            if body.source_type == "audio" and (
                asset is None or asset.purpose != "recording" or asset.media_type != "audio"
            ):
                raise HTTPException(
                    status_code=422, detail="audio fragment requires a recording asset"
                )
            if body.source_type == "video" and (
                asset is None or asset.purpose != "source" or asset.media_type != "video"
            ):
                raise HTTPException(
                    status_code=422, detail="video fragment requires a video source asset"
                )
            if (
                body.source_type == "text"
                and asset is not None
                and (asset.purpose != "source" or asset.media_type != "text")
            ):
                raise HTTPException(
                    status_code=422, detail="text fragment asset must be a text source"
                )
            if asset is not None and asset.upload_status not in {"uploaded", "attached"}:
                raise HTTPException(status_code=422, detail="source asset upload is not complete")
            if asset is not None and asset.storage_target_code is not None and not self._asset_matches_story(
                asset, row, source=True
            ):
                raise self._not_found()
            # [新增] 对象锁保护隐私复用校验，历史公开链接也不能被复用为私有对象。
            if body.source_type == "audio" and session.scalar(
                select(MemoryFragment.id).where(
                    MemoryFragment.source_asset_id == asset.id,
                    MemoryFragment.is_private.is_not(body.is_private),
                ).limit(1)
            ) is not None:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "recording_privacy_asset_conflict",
                        "message": "请使用新的上传标识，为此录音创建独立的媒体对象",
                    },
                )
            last_no = (
                session.scalar(
                    select(func.max(MemoryFragment.sequence_no)).where(
                        MemoryFragment.session_id == row.id
                    )
                )
                or 0
            )
            if contributor is None:
                contributor = self._owner_contributor(session, row, user)
            fragment = MemoryFragment(
                session_id=row.id,
                sequence_no=last_no + 1,
                contributor_id=contributor.id,
                source_type=body.source_type,
                source_asset_id=asset.id if asset else None,
                is_private=body.is_private,
                wish_external_scope=wish_scope,
                content_text=body.content_text,
                transcript_raw=body.transcript_raw,
                client_request_key=request_key,
                client_request_hash=request_hash,
                # [修改] 输入必须带时区，统一转换为 UTC 后持久化。
                recorded_at=(
                    body.recorded_at.astimezone(timezone.utc)
                    if body.recorded_at is not None
                    else datetime.now(timezone.utc)
                ),
                created_by=user.id,
                updated_by=user.id,
            )
            session.add(fragment)
            row.updated_by = user.id
            if asset is not None:
                asset.upload_status = "attached"
                asset.updated_by = user.id
            session.flush()
            # 补录旧片段可能晚于最近片段到达，取现存片段的最大业务时间。
            row.last_material_at = self._latest_recorded_at(session, row.id)
            # 隐私片段不纳入话题讨论人数。
            if row.topic_id is not None and not fragment.is_private:
                TopicService.record_participation(session, row.topic_id, user.id)
            # [新增] 点题的首段录音与片段保存在同一事务。
            if fragment.source_type == "audio":
                session.execute(
                    update(FamilyPrompt)
                    .where(
                        FamilyPrompt.memory_session_id == row.id,
                        FamilyPrompt.first_recorded_at.is_(None),
                        FamilyPrompt.is_del.is_(False),
                    )
                    .values(
                        first_recorded_at=datetime.now(timezone.utc), updated_by=user.id,
                        updated_at=datetime.now(timezone.utc),
                    )
                )
            if after_flush is not None:
                after_flush(fragment)
        return fragment

    def list_fragments(
        self,
        session: Session,
        user: User,
        session_id: int,
        page: int,
        page_size: int,
        storage: ObjectStorageService | None = None,
        *,
        sort: FragmentSort = "default",
        audio_only: bool = False,
        expected_topic_id: int | None = None,
    ) -> dict:
        row, role = self._session_access(session, user.id, session_id)
        if expected_topic_id is not None and row.topic_id != expected_topic_id:
            raise self._not_found()
        filters = self._fragment_filters(session_id, role == "owner")
        if audio_only:
            filters = (*filters, MemoryFragment.source_type == "audio")
        total = (
            session.scalar(select(func.count(MemoryFragment.id)).where(*filters))
            or 0
        )
        # 序号仍是默认顺序，也用于记录时间相同的片段。
        fragment = MemoryFragment
        order = {
            "default": (fragment.sequence_no,),
            "sequence_asc": (fragment.sequence_no,),
            "sequence_desc": (fragment.sequence_no.desc(),),
            "recorded_at_asc": (fragment.recorded_at.asc().nulls_last(), fragment.sequence_no),
            "recorded_at_desc": (fragment.recorded_at.desc().nulls_last(), fragment.sequence_no),
        }[sort]
        rows = session.scalars(
            select(MemoryFragment)
            .where(*filters)
            .order_by(*order, fragment.id)
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
        return {
            "items": [self._fragment_response(session, row, storage) for row in rows],
            "page": page,
            "page_size": page_size,
            "total": total,
        }

    def _fragment_response(
        self,
        session: Session,
        fragment: MemoryFragment,
        storage: ObjectStorageService | None = None,
    ) -> dict:
        source_asset = (
            session.get(MediaAsset, fragment.source_asset_id)
            if fragment.source_asset_id is not None
            else None
        )
        attachments = session.scalars(
            select(FragmentAttachment)
            .where(
                FragmentAttachment.fragment_id == fragment.id, FragmentAttachment.is_del.is_(False)
            )
            .order_by(FragmentAttachment.sort_order, FragmentAttachment.id)
        ).all()
        return {
            "id": fragment.id,
            "session_id": fragment.session_id,
            "sequence_no": fragment.sequence_no,
            "title": fragment.title,
            "contributor_id": fragment.contributor_id,
            "source_type": fragment.source_type,
            "is_private": fragment.is_private,
            "source_asset": self._asset_response(source_asset, storage) if source_asset else None,
            "content_text": fragment.content_text,
            "transcript_raw": fragment.transcript_raw,
            "transcript_edited": fragment.transcript_edited,
            "recorded_at": fragment.recorded_at,
            "attachments": [
                self._attachment_response(session, item, storage) for item in attachments
            ],
        }

    def get_fragment(
        self,
        session: Session,
        user: User,
        session_id: int,
        fragment_id: int,
        storage: ObjectStorageService,
    ) -> dict:
        fragment, _, _ = self._fragment_access(
            session, user.id, fragment_id, expected_session_id=session_id
        )
        return self._fragment_response(session, fragment, storage)

    def patch_fragment(
        self, session: Session, user: User, session_id: int, fragment_id: int, body: FragmentPatch
    ) -> MemoryFragment:
        with session.begin():
            fragment, memory, role = self._fragment_access(
                session,
                user.id,
                fragment_id,
                lock=True,
                expected_session_id=session_id,
            )
            # [删除-旧] 片段 PATCH 只校订转写。
            # self._require_source_owner(memory, role)
            # if memory.visibility is not None:
            #     raise HTTPException(status_code=409, detail="请通过整理稿版本保存校订")
            # self._require_material_edit(session, memory, user, role, fragment.contributor_id)
            # fragment.transcript_edited = body.transcript_edited
            # fragment.updated_by = user.id

            # [修改] 标题可单独编辑，转写仍走原版本与权限校验。
            fields = body.model_fields_set
            if "title" in fields:
                if role != "owner":
                    raise HTTPException(403, "只有会话所有者可以修改录音标题")
                if fragment.source_type != "audio":
                    raise HTTPException(422, "只有录音片段支持命名")
            if "transcript_edited" in fields:
                self._require_source_owner(memory, role)
                if memory.visibility is not None:
                    raise HTTPException(status_code=409, detail="请通过整理稿版本保存校订")
                self._require_material_edit(session, memory, user, role, fragment.contributor_id)
                fragment.transcript_edited = body.transcript_edited
                fragment.updated_by = user.id
            if "title" in fields and fragment.title != body.title:
                fragment.title = body.title
                fragment.updated_by = user.id
                fragment.updated_at = datetime.now(timezone.utc)
        return fragment

    # 允许原素材提供者补交晚到的 ASR，同时保护已引用的原文。
    def save_fragment_raw_transcript(
        self,
        session: Session,
        user: User,
        session_id: int,
        fragment_id: int,
        body: FragmentRawTranscriptUpdate,
        *,
        after_flush: Callable[[MemoryFragment], None],
    ) -> MemoryFragment:
        with session.begin():
            fragment, memory, role = self._fragment_access(
                session,
                user.id,
                fragment_id,
                lock=True,
                expected_session_id=session_id,
            )
            self._require_source_owner(memory, role)
            self._require_contribution(session, memory, user, role)
            author = session.get(MemoryContributor, fragment.contributor_id)
            if (
                author is None
                or author.is_del
                or author.session_id != memory.id
                or author.account_user_id != user.id
            ):
                raise HTTPException(status_code=403, detail="只有原素材提供者可以补交原始转写")
            if fragment.source_type not in {"audio", "video"}:
                raise HTTPException(status_code=422, detail="只支持为音频或视频片段补交原始转写")
            existing = fragment.transcript_raw
            if memory.visibility is not None and fragment.source_type == "audio":
                if not existing or not existing.strip():
                    raise HTTPException(status_code=409, detail="等待服务端生成音频转写")
                if body.transcript_segments:
                    raise HTTPException(status_code=422, detail="音频时间定位由服务端生成")
            elif memory.visibility is None and (body.narrator_user_id is not None or body.narrator_spans):
                raise HTTPException(status_code=409, detail="叙述者标注需启用版本化会话")
            if existing and existing.strip() and existing != body.transcript_raw:
                raise HTTPException(status_code=409, detail="已有原始转写，修改请使用校订文本")
            if existing != body.transcript_raw:
                fragment.transcript_raw = body.transcript_raw
                fragment.updated_by = user.id
                fragment.updated_at = datetime.now(timezone.utc)
                session.flush()
            after_flush(fragment)
        return fragment

    def delete_fragment(
        self, session: Session, user: User, session_id: int, fragment_id: int
    ) -> None:
        with session.begin():
            fragment, memory, role = self._fragment_access(
                session,
                user.id,
                fragment_id,
                lock=True,
                expected_session_id=session_id,
            )
            self._require_source_owner(memory, role)
            self._require_material_edit(session, memory, user, role, fragment.contributor_id)
            now = datetime.now(timezone.utc)
            fragment.is_del = True
            fragment.updated_by = user.id
            fragment.updated_at = now
            attachments = session.scalars(
                select(FragmentAttachment).where(
                    FragmentAttachment.fragment_id == fragment.id,
                    FragmentAttachment.is_del.is_(False),
                )
            ).all()
            if role == "contributor" and any(
                item.contributor_id != fragment.contributor_id for item in attachments
            ):
                raise HTTPException(status_code=403, detail="该片段含其他成员的附件")
            # [删除-旧] 删除片段时连带软删除附件。
            # [新增] 保留故事附件以及原片段的追溯信息。
            affected_asset_ids = set()
            if fragment.source_asset_id is not None:
                affected_asset_ids.add(fragment.source_asset_id)
            self._refresh_assets_after_unlink(session, affected_asset_ids)
            # 直接文字没有文件引用，仍需刷出软删除再重算会话时间。
            session.flush()
            memory.last_material_at = self._latest_recorded_at(session, memory.id)
            memory.updated_by = user.id
            memory.updated_at = now
            if get_settings().ai_wish_enabled and fragment.source_type == "audio":
                from app.services import wish_processing
                from app.services.memory_validation_queue import lock_owner

                lock_owner(session, memory.owner_user_id)
                wish_processing.refresh(session, wish_processing.retire(session, [fragment.id]))
            # 删除来源时同事务登记跨会话复验。
            if memory.visibility is not None:
                schedule_material_validation(
                    session, memory.owner_user_id, memory.id, fragment_id=fragment.id,
                    actor_id=user.id, reason="fragment_deleted",
                )

    # 两种附件入口共用关联写入和图谱复验触发。
    @staticmethod
    def _add_attachment_link(
        session: Session,
        session_id: int,
        fragment_id: int | None,
        contributor_id: int,
        user_id: int,
        asset: MediaAsset,
        item: AttachmentInput,
        *,
        client_file_id: uuid.UUID | None = None,
    ) -> FragmentAttachment:
        link = FragmentAttachment(
            session_id=session_id,
            fragment_id=fragment_id,
            media_asset_id=asset.id,
            contributor_id=contributor_id,
            caption=item.caption,
            sort_order=item.sort_order,
            client_file_id=client_file_id,
            created_by=user_id,
            updated_by=user_id,
        )
        session.add(link)
        asset.upload_status = "attached"
        asset.updated_by = user_id
        return link

    @staticmethod
    def _schedule_attachments_added(
        session: Session, memory: MemorySession, fragment_id: int, user_id: int
    ) -> None:
        # 附件更动触发复核当前片段已有的有效说法。
        if memory.visibility is not None:
            schedule_material_validation(
                session,
                memory.owner_user_id,
                memory.id,
                fragment_id=fragment_id,
                actor_id=user_id,
                reason="attachments_added",
            )

    def create_attachments(
        self,
        session: Session,
        user: User,
        target_id: int,
        body: AttachmentBatchCreate,
        storage: ObjectStorageService | None = None,
        *, story: bool = False,
    ) -> list[dict]:
        with session.begin():
            memory, role = self._attachment_target(session, user.id, target_id, story=story, lock=True)
            fragment_id = None if story else target_id
            contributor = self._require_contribution(session, memory, user, role)
            if contributor is None:
                contributor = self._owner_contributor(session, memory, user)
            current = (
                session.scalar(
                    select(func.count(FragmentAttachment.id)).where(
                        FragmentAttachment.session_id == memory.id,
                        FragmentAttachment.is_del.is_(False),
                    )
                )
                or 0
            )
            if current + len(body.items) > MAX_ATTACHMENTS_PER_SESSION:
                raise HTTPException(status_code=422, detail="每个故事最多关联 9 个附件")
            ids = [item.asset_id for item in body.items]
            if len(ids) != len(set(ids)):
                raise HTTPException(status_code=422, detail="同一请求中不能重复添加素材")
            assets = session.scalars(
                select(MediaAsset)
                .where(
                    MediaAsset.id.in_(sorted(ids)),
                    MediaAsset.uploaded_by_user_id == user.id,
                    MediaAsset.is_del.is_(False),
                )
                .order_by(MediaAsset.id)
                .with_for_update()
            ).all()
            assets_by_id = {asset.id: asset for asset in assets}
            if len(assets_by_id) != len(ids):
                raise self._not_found()
            result = []
            for item in body.items:
                asset = assets_by_id[item.asset_id]
                if asset.purpose != "attachment" or asset.upload_status not in {
                    "uploaded",
                    "attached",
                }:
                    raise HTTPException(status_code=422, detail="附件素材未上传完成或用途不正确")
                if asset.storage_target_code is not None and not self._asset_matches_story(asset, memory):
                    raise self._not_found()
                if session.scalar(
                    select(FragmentAttachment.id).where(
                        FragmentAttachment.session_id == memory.id,
                        FragmentAttachment.media_asset_id == asset.id,
                        FragmentAttachment.is_del.is_(False),
                    )
                ):
                    raise HTTPException(status_code=409, detail="该素材已关联到此故事")
                result.append(
                    self._add_attachment_link(
                        session, memory.id, fragment_id, contributor.id, user.id, asset, item
                    )
                )
            session.flush()
            if fragment_id is not None:
                self._schedule_attachments_added(session, memory, fragment_id, user.id)
            return [self._attachment_response(session, link, storage) for link in result]

    def _attachment_response(
        self,
        session: Session,
        link: FragmentAttachment,
        storage: ObjectStorageService | None = None,
    ) -> dict:
        asset = session.get(MediaAsset, link.media_asset_id)
        return {
            "id": link.id,
            "session_id": link.session_id,
            "fragment_id": link.fragment_id,
            "contributor_id": link.contributor_id,
            "asset": self._asset_response(asset, storage),
            "caption": link.caption,
            "sort_order": link.sort_order,
            "created_at": link.created_at,
        }

    # [新增] 旧片段接口保留原片段范围。
    def _attachment_target(
        self, session: Session, user_id: int, target_id: int, *, story: bool, lock: bool = False
    ) -> tuple[MemorySession, str]:
        if story:
            return self._session_access(session, user_id, target_id, lock=lock)
        _, memory, role = self._fragment_access(session, user_id, target_id, lock=lock)
        return memory, role

    @staticmethod
    def _attachment_has_no_private_fragment():
        # 旧版片段附件仍可出现在故事附件列表，继承所挂录音的隐私。
        return ~select(MemoryFragment.id).where(
            MemoryFragment.id == FragmentAttachment.fragment_id,
            MemoryFragment.is_private.is_(True),
        ).exists()

    @classmethod
    def _attachment_query(cls, memory_id: int, fragment_id: int | None, *, include_private: bool):
        query = select(FragmentAttachment).where(
            FragmentAttachment.session_id == memory_id, FragmentAttachment.is_del.is_(False)
        )
        if fragment_id is not None:
            query = query.where(FragmentAttachment.fragment_id == fragment_id)
        if not include_private:
            # [修改] 详情和历史统计共用旧版片段附件的隐私判定。
            query = query.where(cls._attachment_has_no_private_fragment())
        return query

    def list_attachments(
        self, session: Session, user: User, target_id: int, storage: ObjectStorageService,
        *, story: bool = False,
    ) -> list[dict]:
        memory, role = self._attachment_target(session, user.id, target_id, story=story)
        rows = session.scalars(
            self._attachment_query(memory.id, None if story else target_id, include_private=role == "owner")
            .order_by(FragmentAttachment.sort_order, FragmentAttachment.id)
        ).all()
        return [self._attachment_response(session, row, storage) for row in rows]

    def patch_attachment(
        self,
        session: Session,
        user: User,
        target_id: int,
        attachment_id: int,
        body: AttachmentPatch,
        storage: ObjectStorageService | None = None,
        *, story: bool = False,
    ) -> dict:
        values = body.model_dump(exclude_unset=True)
        if not values:
            raise HTTPException(status_code=422, detail="至少提供一个要更新的字段")
        with session.begin():
            memory, role = self._attachment_target(session, user.id, target_id, story=story, lock=True)
            link = session.scalar(
                self._attachment_query(memory.id, None if story else target_id, include_private=role == "owner")
                .where(FragmentAttachment.id == attachment_id)
            )
            if link is None:
                raise self._not_found()
            self._require_material_edit(session, memory, user, role, link.contributor_id)
            for key, value in values.items():
                setattr(link, key, value)
            link.updated_by = user.id
            if not story and memory.visibility is not None:
                schedule_material_validation(
                    session, memory.owner_user_id, memory.id, fragment_id=target_id,
                    actor_id=user.id, reason="attachment_updated",
                )
        return self._attachment_response(session, link, storage)

    def delete_attachment(
        self, session: Session, user: User, target_id: int, attachment_id: int,
        *, story: bool = False,
    ) -> None:
        with session.begin():
            memory, role = self._attachment_target(session, user.id, target_id, story=story, lock=True)
            link = session.scalar(
                self._attachment_query(memory.id, None if story else target_id, include_private=role == "owner")
                .where(FragmentAttachment.id == attachment_id)
            )
            if link is None:
                raise self._not_found()
            self._require_material_edit(session, memory, user, role, link.contributor_id)
            now = datetime.now(timezone.utc)
            link.is_del = True
            link.updated_by = user.id
            link.updated_at = now
            self._refresh_assets_after_unlink(session, {link.media_asset_id})
            if not story and memory.visibility is not None:
                schedule_material_validation(
                    session, memory.owner_user_id, memory.id, fragment_id=target_id,
                    actor_id=user.id, reason="attachment_deleted",
                )

    def list_assets(
        self,
        session: Session,
        user: User,
        page: int,
        page_size: int,
        purpose: str | None,
        media_type: str | None,
        storage: ObjectStorageService,
        *,
        sort: AssetSort = "default",
    ) -> dict:
        filters = [
            MediaAsset.uploaded_by_user_id == user.id,
            MediaAsset.purpose.in_(MEMORY_MEDIA_PURPOSES),
            MediaAsset.is_del.is_(False),
            MediaAsset.upload_status.in_(["uploaded", "attached"]),
        ]
        if purpose:
            filters.append(MediaAsset.purpose == purpose)
        if media_type:
            filters.append(MediaAsset.media_type == media_type)
        total = session.scalar(select(func.count(MediaAsset.id)).where(*filters)) or 0
        # 同一创建时间使用 ID 保持翻页稳定。
        created_at = (
            MediaAsset.created_at.asc()
            if sort == "created_at_asc"
            else MediaAsset.created_at.desc()
        )
        rows = session.scalars(
            select(MediaAsset)
            .where(*filters)
            .order_by(created_at, MediaAsset.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
        return {
            "items": [self._asset_response(row, storage) for row in rows],
            "page": page,
            "page_size": page_size,
            "total": total,
        }

    def get_asset(
        self, session: Session, user: User, asset_id: int, storage: ObjectStorageService
    ) -> MediaAssetResponse:
        return self._asset_response(self._asset(session, user.id, asset_id), storage)

    def delete_asset(self, session: Session, user: User, asset_id: int) -> None:
        with session.begin():
            asset = self._asset(session, user.id, asset_id, lock=True)
            clip_refs = (
                session.scalar(
                    select(func.count(MemoryFragment.id)).where(
                        MemoryFragment.source_asset_id == asset.id, MemoryFragment.is_del.is_(False)
                    )
                )
                or 0
            )
            attachment_refs = (
                session.scalar(
                    select(func.count(FragmentAttachment.id)).where(
                        FragmentAttachment.media_asset_id == asset.id,
                        FragmentAttachment.is_del.is_(False),
                    )
                )
                or 0
            )
            if clip_refs + attachment_refs:
                raise HTTPException(status_code=409, detail="素材仍被语音片段引用，请先移除关联")
            asset.is_del = True
            asset.purge_after = datetime.now(timezone.utc) + timedelta(days=30)
            asset.updated_by = user.id

    def get_session_detail(
        self, session: Session, user: User, session_id: int, storage: ObjectStorageService
    ) -> dict:
        row, role = self._session_access(session, user.id, session_id)
        owner = role == "owner"
        filters = self._fragment_filters(row.id, owner)
        fragments = session.scalars(
            select(MemoryFragment)
            .where(*filters)
            .order_by(MemoryFragment.sequence_no)
        ).all()
        attachment_count = (
            session.scalar(
                select(func.count()).select_from(
                    self._attachment_query(row.id, None, include_private=owner).subquery()
                )
            )
            or 0
        )
        duration_ms = (
            session.scalar(
                select(func.coalesce(func.sum(MediaAsset.duration_ms), 0))
                .join(MemoryFragment, MemoryFragment.source_asset_id == MediaAsset.id)
                .where(*filters)
            )
            or 0
        )
        topic_title = self._visible_topic_title(session, user.id, row.topic_id)
        excerpt = self._latest_excerpt(session, row.id, owner)
        return {
            "id": row.id,
            "session_kind": row.session_kind,
            "topic_id": row.topic_id,
            "topic_title": topic_title,
            "title": row.title,
            "is_favorite": row.is_favorite,
            "visibility": row.visibility,
            "last_recorded_at": row.last_material_at if owner else max(
                (fragment.recorded_at for fragment in fragments), default=None,
            ),
            "created_at": row.created_at,
            "fragment_count": len(fragments),
            "attachment_count": attachment_count,
            "duration_ms": duration_ms,
            "transcript_excerpt": excerpt,
            "fragments": [self._fragment_response(session, f, storage) for f in fragments],
        }
