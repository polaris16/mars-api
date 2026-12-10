"""[新增] 首页推荐话题接口。"""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from sqlalchemy import inspect
from sqlalchemy.orm import Session

from app.api.dependencies import CurrentUser, PaginateOnly
from app.db.database import get_db
from app.api.endpoints.memories import save_material_with_extraction
from app.api.endpoints.regional_uploads import (
    confirm_source_upload, source_upload_authorization, upload_result,
)
from app.schemas.memory import (
    PG_BIGINT_MAX, FragmentCreate, FragmentCreatedResponse, FragmentPage, FragmentSort,
)
from app.schemas.regional_upload import RegionalSourceResponse
from app.schemas.topic import (
    TopicCompleteBatch, TopicCompleteBatchView, TopicDetail, TopicHomeResponse, TopicMediaListView, TopicMediaReplace,
    TopicMode, TopicRecommendationResponse, TopicRecommendationSort, TopicRecordingView, TopicSource,
    TopicRecordingComplete, TopicRecordingUpload, TopicUploadBatch, TopicUploadBatchView,
)
from app.services import topic_media_service as media
from app.services import topic_recording_service
from app.services import topic_thumbnails
from app.services.memory_extraction_service import (
    MemoryExtractionService, get_memory_extraction_service,
)
from app.services.memory_service import MemoryService
from app.services.object_storage_service import ObjectStorageService, get_object_storage_service
from app.services.upload_verification import UploadItemError
from app.services.topic_service import TopicService

router = APIRouter(prefix="/topics", tags=["topics"])
media_router = APIRouter(prefix="/v2/topics", tags=["topics"])
Id = Annotated[int, Path(gt=0, le=PG_BIGINT_MAX)]
Db = Annotated[Session, Depends(get_db)]
Storage = Annotated[ObjectStorageService, Depends(get_object_storage_service)]
Memories = Annotated[MemoryService, Depends(MemoryService)]
Extraction = Annotated[MemoryExtractionService, Depends(get_memory_extraction_service)]


# 登录用户按兴趣获取分页话题；每页最多 20 条。
@router.get(
    "/recommended", response_model=TopicHomeResponse | TopicRecommendationResponse, summary="获取推荐话题",
)
def get_recommended_topics(
    request: Request,
    response: Response,
    current_user: CurrentUser,
    session: Annotated[Session, Depends(get_db)],
    service: Annotated[TopicService, Depends(TopicService)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=20)] = 6,
    paginate: Annotated[bool, Query(description="设为 false 时返回全部匹配话题")] = True,
    sort: Annotated[
        TopicRecommendationSort, Query(description="推荐模式按组排序，清单模式按当前结果集排序")
    ] = "default",
    mode: TopicMode = "recommended",
    source: TopicSource | None = None,
) -> TopicHomeResponse | TopicRecommendationResponse:
    response.headers["Cache-Control"] = "no-store"
    if mode == "home":
        if not paginate or sort != "default":
            raise HTTPException(422, "首页模式仅支持 paginate=true 和 sort=default")
        return service.get_home(
            session, inspect(current_user).identity[0], source or "all", page, page_size,
            get_storage=lambda: get_object_storage_service(request),
        )
    if mode == "catalog":
        return service.get_catalog(
            session, inspect(current_user).identity[0], source or "all", page, page_size,
            paginate=paginate, sort=sort, get_storage=lambda: get_object_storage_service(request),
        )
    if source is not None:
        raise HTTPException(422, "source 仅用于话题清单和首页模式")
    return service.get_recommended_topics(
        session, current_user, page, page_size, paginate=paginate, sort=sort
    )


@router.get("/{topic_id}", response_model=TopicDetail, summary="查看话题与媒体")
def get_topic(topic_id: Id, user: CurrentUser, db: Db, storage: Storage, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return TopicService().detail(db, inspect(user).identity[0], topic_id, storage)


# [新增] App 只使用话题 ID 开录，复用会话时返回 200。
@router.post(
    "/{topic_id}/start-recording", response_model=TopicRecordingView, status_code=201,
    responses={200: {"model": TopicRecordingView, "description": "恢复已有会话"}},
    summary="开始或继续话题录音",
)
def start_topic_recording(topic_id: Id, user: CurrentUser, db: Db, response: Response):
    session_id, created = topic_recording_service.start_recording(db, inspect(user).identity[0], topic_id)
    response.status_code = 201 if created else 200
    return TopicRecordingView(session_id=session_id)


# [新增] 话题页按当前用户读取录音，浏览不会创建会话。
@router.get(
    "/{topic_id}/recordings", response_model=FragmentPage, summary="查询本人话题录音",
    deprecated=True,
)
def list_topic_recordings(
    topic_id: Id, user: CurrentUser, db: Db, storage: Storage, memory: Memories, response: Response,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    paginate: PaginateOnly = True,
    sort: FragmentSort = "default",
):
    response.headers["Cache-Control"] = "no-store"
    session_id = topic_recording_service.find_recording_session(db, inspect(user).identity[0], topic_id)
    if session_id is None:
        return {"items": [], "page": page, "page_size": page_size, "total": 0}
    return memory.list_fragments(
        db, user, session_id, page, page_size, storage, sort=sort, audio_only=True,
        expected_topic_id=topic_id,
    )


@media_router.post(
    "/{topic_id}/recording-uploads", response_model=RegionalSourceResponse, deprecated=True,
)
def authorize_topic_recording(
    topic_id: Id, body: TopicRecordingUpload, user: CurrentUser, db: Db, storage: Storage,
    memory: Memories, response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    session_id, _ = topic_recording_service.start_recording(db, inspect(user).identity[0], topic_id)
    return source_upload_authorization(session_id, body, user, db, storage, memory, topic_id=topic_id)


@media_router.post(
    "/{topic_id}/recording-uploads/{asset_id}/complete", response_model=FragmentCreatedResponse,
    deprecated=True,
)
def save_topic_recording(
    topic_id: Id, asset_id: Id, body: TopicRecordingComplete, user: CurrentUser, db: Db,
    storage: Storage, memory: Memories, extraction: Extraction, response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    actor = inspect(user).identity[0]
    session_id = topic_recording_service.find_recording_session(db, actor, topic_id)
    if session_id is None:
        raise HTTPException(404, "录音上传不存在")
    asset = confirm_source_upload(
        session_id, asset_id, body, user, db, storage, memory, expected_purpose="recording",
    )
    fragment = FragmentCreate(
        source_asset_id=asset.id,
        **body.model_dump(
            exclude_unset=True,
            exclude={"client_file_id", "upload_url", "etag", "version_id", "duration_ms",
                     "sample_rate_hz"},
        ),
    )
    # 已确认对象重试时可能仍持有只读事务，结束后再保存片段。
    db.rollback()
    return save_material_with_extraction(
        db, user, session_id, memory, storage, extraction, fragment,
        lambda enqueue: memory.create_fragment(
            db, user, session_id, fragment, after_flush=enqueue, request_key=body.client_file_id,
            expected_topic_id=topic_id,
            before_insert=lambda: topic_recording_service.require_recording_write(db, actor, topic_id),
        ),
    )


@router.get(
    "/thumbnails/{token}", summary="读取家人点题封面",
    responses={200: {"content": {"image/jpeg": {}}}},
    response_class=Response,
)
def get_topic_thumbnail(token: Annotated[str, Path(max_length=130)], db: Db):
    topic_id, actor = topic_thumbnails.verify(token)
    assets = TopicService().thumbnail_assets(db, topic_id, actor)
    # 取出媒体元数据后结束事务，生成视频帧时无需占用数据库连接。
    db.expunge_all()
    db.rollback()
    # [删除-旧] thumbnail = topic_thumbnails.render(assets) or topic_thumbnails.default_image()
    thumbnail = topic_thumbnails.render(assets)
    if thumbnail is None:
        raise HTTPException(404, "点题封面不可访问")
    return Response(thumbnail, media_type="image/jpeg", headers={"Cache-Control": "private, no-store"})


@router.put("/{topic_id}/media", response_model=TopicMediaListView)
def replace_media(topic_id: Id, body: TopicMediaReplace, user: CurrentUser, db: Db):
    return media.replace(db, inspect(user).identity[0], topic_id, body)


def _batch(db, actor, topic_id, items, storage, process, *, render=None):
    # 批量响应中的文件错误和话题级权限错误使用各自的 HTTP 约定。
    with db.begin():
        media.check_editable(db, actor, topic_id)
    results = []
    for item in items:
        try:
            item_result = process(db, actor, topic_id, item, storage)
            results.append(render(item_result) if render else item_result)
        except HTTPException as exc:
            if exc.status_code == 404 and not isinstance(exc, UploadItemError):
                raise
            detail = exc.detail if isinstance(exc.detail, str) else exc.detail.get("message")
            results.append({
                "client_file_id": item.client_file_id, "status": "failed",
                "error": {
                    "code": getattr(exc, "code", "upload_failed"),
                    "message": detail or "无法处理该媒体",
                    "retryable": getattr(exc, "retryable", exc.status_code >= 500),
                },
            })
    return {"items": results}


@media_router.post("/{topic_id}/media/batch-upload-authorizations", response_model=TopicUploadBatchView)
def authorize_batch(topic_id: Id, body: TopicUploadBatch, user: CurrentUser, db: Db,
                    storage: Storage, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return _batch(db, inspect(user).identity[0], topic_id, body.items, storage, media.authorize,
                  render=upload_result)


@media_router.post("/{topic_id}/media/batch-complete", response_model=TopicCompleteBatchView)
def complete_batch(topic_id: Id, body: TopicCompleteBatch, user: CurrentUser, db: Db, storage: Storage):
    return _batch(db, inspect(user).identity[0], topic_id, body.items, storage, media.complete)
