"""[新增] 首页推荐话题接口。"""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from sqlalchemy import inspect
from sqlalchemy.orm import Session

from app.api.dependencies import CurrentUser
from app.db.database import get_db
from app.api.endpoints.regional_uploads import upload_result
from app.schemas.memory import PG_BIGINT_MAX
from app.schemas.topic import (
    TopicCompleteBatch, TopicCompleteBatchView, TopicDetail, TopicMediaListView, TopicMediaReplace,
    TopicMode, TopicRecommendationResponse, TopicRecommendationSort, TopicSource,
    TopicUploadBatch, TopicUploadBatchView,
)
from app.services import topic_media_service as media
from app.services import topic_thumbnails
from app.services.object_storage_service import ObjectStorageService, get_object_storage_service
from app.services.upload_verification import UploadItemError
from app.services.topic_service import TopicService

router = APIRouter(prefix="/topics", tags=["topics"])
media_router = APIRouter(prefix="/v2/topics", tags=["topics"])
Id = Annotated[int, Path(gt=0, le=PG_BIGINT_MAX)]
Db = Annotated[Session, Depends(get_db)]
Storage = Annotated[ObjectStorageService, Depends(get_object_storage_service)]


# 登录用户按兴趣获取分页话题；每页最多 20 条。
@router.get("/recommended", response_model=TopicRecommendationResponse, summary="获取推荐话题")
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
) -> TopicRecommendationResponse:
    if mode == "catalog":
        response.headers["Cache-Control"] = "no-store"
        return service.get_catalog(
            session, inspect(current_user).identity[0], source or "all", page, page_size,
            paginate=paginate, sort=sort, base_url=str(request.base_url),
        )
    if source is not None:
        raise HTTPException(422, "source 仅用于话题清单模式")
    return service.get_recommended_topics(
        session, current_user, page, page_size, paginate=paginate, sort=sort
    )


@router.get("/{topic_id}", response_model=TopicDetail, summary="查看话题与媒体")
def get_topic(topic_id: Id, user: CurrentUser, db: Db, storage: Storage,
              request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return TopicService().detail(db, inspect(user).identity[0], topic_id, storage, str(request.base_url))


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
    thumbnail = topic_thumbnails.render(assets) or topic_thumbnails.default_image()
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
