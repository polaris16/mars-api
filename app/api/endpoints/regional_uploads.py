"""[新增] 故事原始素材与附件的多地域直传入口。"""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Response
from pydantic import ValidationError
from sqlalchemy import inspect
from sqlalchemy.orm import Session

from app.api.dependencies import CurrentUser
from app.api.endpoints.memories import save_material_with_extraction
from app.db.database import get_db
from app.models import MemorySession
from app.schemas.attachment_upload import AttachmentCompleteBatchResponse
from app.schemas.memory import (
    PG_BIGINT_MAX,
    FragmentCreate,
    MediaAssetResponse,
    UploadAuthorizationRequest,
    UploadCompleteRequest,
)
from app.schemas.regional_upload import (
    FreeRecordingCompleteBatch,
    FreeRecordingCompleteResponse,
    FreeRecordingUploadBatch,
    OtherRecordingCompleteBatch,
    OtherRecordingUploadBatch,
    RegionalAttachmentCompleteBatch,
    RegionalAttachmentUploadBatch,
    RegionalAttachmentUploadResponse,
    RegionalSourceComplete,
    RegionalSourceResponse,
    RegionalSourceUpload,
    SessionMaterialCompleteBatch,
    SessionMaterialCompleteResponse,
    SessionMaterialUploadBatch,
    UnifiedMaterialCompleteBatch,
    UnifiedMaterialCompleteResponse,
    UnifiedMaterialUploadBatch,
    UnifiedMaterialUploadResponse,
)
from app.services import topic_recording_service
from app.services.attachment_upload_service import AttachmentUploadService
from app.services.memory_extraction_service import MemoryExtractionService, get_memory_extraction_service
# [删除-旧] from app.services.memory_service import MemoryService, UploadItemError
from app.services.memory_service import MemoryService
from app.services.upload_verification import UploadItemError
from app.services.object_storage_service import ObjectStorageService, get_object_storage_service

router = APIRouter(prefix="/v2/recording-sessions/{session_id}", tags=["故事多地域上传"])
other_router = APIRouter(prefix="/v2/recording-sessions/other/material-uploads", tags=["自由录音"])
free_recording_router = APIRouter(
    prefix="/v2/recording-sessions/free-recordings/material-uploads", tags=["自由录音"],
)
# [新增] App 统一入口通过请求体选择或建立会话。
unified_router = APIRouter(prefix="/v2/recording-sessions/material-uploads", tags=["记忆素材上传"])
Id = Annotated[int, Path(gt=0, le=PG_BIGINT_MAX)]
Db = Annotated[Session, Depends(get_db)]
Storage = Annotated[ObjectStorageService, Depends(get_object_storage_service)]
Memories = Annotated[MemoryService, Depends(MemoryService)]
Attachments = Annotated[AttachmentUploadService, Depends(AttachmentUploadService)]
Extraction = Annotated[MemoryExtractionService, Depends(get_memory_extraction_service)]


def upload_result(result: dict) -> dict:
    if result["status"] == "upload_required":
        sts = result.get("_sts")
        if sts is not None:
            credentials = sts.issue(result["_final_key"])
            credentials["required_headers"]["Content-Type"] = result["_content_type"]
            return {
                **{name: value for name, value in result.items() if not name.startswith("_")},
                "expires_at": min(result["expires_at"], credentials["Expiration"]),
                "authorization": credentials,
            }
        return {
            **result,
            "authorization": {
                "type": "presigned_put",
                "upload_url": result["upload_url"],
                "required_headers": result["required_headers"],
            },
        }
    return result


@router.post("/source-uploads", response_model=RegionalSourceResponse, deprecated=True)
def authorize_source(
    session_id: Id,
    body: RegionalSourceUpload,
    user: CurrentUser,
    db: Db,
    storage: Storage,
    memory: Memories,
    response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    return source_upload_authorization(session_id, body, user, db, storage, memory)


def source_upload_authorization(
    session_id, body, user, db, storage, memory, *, topic_id=None, check_source_write=False,
):
    """会话入口和话题入口共用直传授权及错误格式。"""
    request = UploadAuthorizationRequest(
        session_id=session_id,
        **body.model_dump(exclude={"client_file_id", "preferred_region"}),
    )
    try:
        result = memory.create_upload_authorization(
            db,
            user,
            request,
            storage,
            batch_file_id=body.client_file_id,
            regional=True,
            preferred_region=body.preferred_region,
            expected_topic_id=topic_id,
            check_source_write=check_source_write,
        )
    except UploadItemError as exc:
        raise HTTPException(
            exc.status_code, {"code": exc.code, "message": exc.detail, "retryable": exc.retryable}
        ) from exc
    return upload_result(
        {
            **result,
            "client_file_id": body.client_file_id,
            "status": "reused" if result["reused"] else "upload_required",
        }
    )


@router.post("/source-uploads/{asset_id}/complete", response_model=MediaAssetResponse, deprecated=True)
def complete_source(
    session_id: Id,
    asset_id: Id,
    body: RegionalSourceComplete,
    user: CurrentUser,
    db: Db,
    storage: Storage,
    memory: Memories,
    response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    asset = confirm_source_upload(session_id, asset_id, body, user, db, storage, memory)
    return memory._asset_response(asset, storage)


def confirm_source_upload(
    session_id, asset_id, body, user, db, storage, memory, *,
    expected_purpose=None, check_source_write=False, expected_topic_id=None,
):
    """在原授权范围内校验对象并返回已确认的素材。"""
    try:
        return memory.complete_upload(
            db,
            user,
            asset_id,
            UploadCompleteRequest(duration_ms=body.duration_ms, sample_rate_hz=body.sample_rate_hz),
            storage,
            regional_session_id=session_id,
            source_upload_id=body.client_file_id,
            upload_receipt_url=body.upload_url,
            expected_purpose=expected_purpose,
            check_source_write=check_source_write,
            expected_topic_id=expected_topic_id,
        )
    except UploadItemError as exc:
        raise HTTPException(
            exc.status_code, {"code": exc.code, "message": exc.detail, "retryable": exc.retryable}
        ) from exc


@router.post(
    "/attachment-uploads/batch", response_model=RegionalAttachmentUploadResponse, deprecated=True,
)
def authorize_attachments(
    session_id: Id,
    body: RegionalAttachmentUploadBatch,
    user: CurrentUser,
    db: Db,
    storage: Storage,
    attachments: Attachments,
    response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    return attachment_upload_authorizations(session_id, body, user, db, storage, attachments)


def attachment_upload_authorizations(
    session_id, body, user, db, storage, attachments, *, expected_topic_id=None,
):
    batch = attachments.authorize(
        db, user, session_id, body, storage, story=True, regional=True,
        expected_topic_id=expected_topic_id,
    )
    items = []
    for item in batch["items"]:
        try:
            items.append(upload_result(item))
        except HTTPException as exc:
            items.append(attachments._item_error(item["client_file_id"], exc, authorizing=True))
    return {"items": items}


@router.post(
    "/attachment-uploads/batch-complete-and-attach",
    response_model=AttachmentCompleteBatchResponse,
    deprecated=True,
)
def complete_attachments(
    session_id: Id,
    body: RegionalAttachmentCompleteBatch,
    user: CurrentUser,
    db: Db,
    storage: Storage,
    attachments: Attachments,
):
    return attachments.complete_and_attach(
        db,
        user,
        session_id,
        body,
        storage,
        story=True,
        regional=True,
    )


def _material_error(item, exc, *, authorizing):
    if isinstance(exc.detail, dict):
        return {
            "client_file_id": item.client_file_id,
            "status": "failed",
            "error": {
                "code": exc.detail.get("code", "asset_unavailable"),
                "message": exc.detail.get("message") or exc.detail.get("detail") or "素材暂不可处理",
                "retryable": exc.detail.get("retryable", exc.status_code >= 500),
            },
        }
    return AttachmentUploadService._item_error(item.client_file_id, exc, authorizing=authorizing)


# [新增] 同一个会话入口按每项用途分派，附件保持批次内去重。
@router.post("/material-uploads/batch", response_model=RegionalAttachmentUploadResponse, deprecated=True)
def authorize_materials(
    session_id: Id,
    body: SessionMaterialUploadBatch,
    user: CurrentUser,
    db: Db,
    storage: Storage,
    memory: Memories,
    attachments: Attachments,
    response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    return _authorize_material_batch(session_id, body, user, db, storage, memory, attachments)


def _authorize_material_batch(
    session_id, body, user, db, storage, memory, attachments, *, expected_topic_id=None,
):
    results = {}
    attachment_items = []
    for item in body.items:
        if item.purpose == "attachment":
            attachment_items.append(item.model_dump(exclude={"purpose"}))
            continue
        source = item.model_copy(update={"preferred_region": item.preferred_region or body.preferred_region})
        try:
            result = source_upload_authorization(
                session_id, source, user, db, storage, memory,
                topic_id=expected_topic_id, check_source_write=True,
            )
        except HTTPException as exc:
            db.rollback()
            result = _material_error(item, exc, authorizing=True)
        results[item.client_file_id] = result
    if attachment_items:
        batch = RegionalAttachmentUploadBatch(
            items=attachment_items, preferred_region=body.preferred_region,
            duplicate_mode=body.duplicate_mode,
        )
        try:
            result = attachment_upload_authorizations(
                session_id, batch, user, db, storage, attachments, expected_topic_id=expected_topic_id,
            )
        except HTTPException as exc:
            db.rollback()
            result = {"items": [_material_error(item, exc, authorizing=True) for item in batch.items]}
        results.update((item["client_file_id"], item) for item in result["items"])
    return {"items": [results[item.client_file_id] for item in body.items]}


def _save_uploaded_source(
    session_id, item, user, db, storage, memory, extraction, *, expected_topic_id=None,
):
    actor = inspect(user).identity[0]
    asset = confirm_source_upload(
        session_id, item.asset_id, item, user, db, storage, memory,
        expected_purpose=item.purpose, check_source_write=True,
        expected_topic_id=expected_topic_id,
    )
    asset_id = asset.id
    try:
        fragment = FragmentCreate(
            source_asset_id=asset_id,
            source_type=asset.media_type,
            **item.model_dump(
                exclude_unset=True,
                exclude={"asset_id", "client_file_id", "purpose", "duration_ms", "sample_rate_hz",
                         "upload_url", "etag", "version_id"},
            ),
        )
    except ValidationError as exc:
        raise HTTPException(422, "原始素材元数据与文件用途不匹配") from exc

    db.rollback()
    result = save_material_with_extraction(
        db, user, session_id, memory, storage, extraction, fragment,
        lambda enqueue: memory.create_fragment(
            db, user, session_id, fragment, after_flush=enqueue, request_key=item.client_file_id,
            expected_topic_id=expected_topic_id,
            before_insert=lambda: memory.require_session_source_write(
                db, actor, db.get(MemorySession, session_id),
            ),
        ),
    )
    return {"client_file_id": item.client_file_id, "status": "saved",
            "asset_id": asset_id, "fragment_id": result["id"]}


@router.post(
    "/material-uploads/batch-complete", response_model=SessionMaterialCompleteResponse, deprecated=True,
)
def complete_materials(
    session_id: Id,
    body: SessionMaterialCompleteBatch,
    user: CurrentUser,
    db: Db,
    storage: Storage,
    memory: Memories,
    attachments: Attachments,
    extraction: Extraction,
    response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    return _complete_material_batch(session_id, body, user, db, storage, memory, attachments, extraction)


def _complete_material_batch(
    session_id, body, user, db, storage, memory, attachments, extraction, *, expected_topic_id=None,
):
    results = {}
    attachment_items = []
    for item in body.items:
        if item.purpose == "attachment":
            attachment_items.append(item.model_dump(exclude={"purpose"}))
            continue
        try:
            result = _save_uploaded_source(
                session_id, item, user, db, storage, memory, extraction, expected_topic_id=expected_topic_id,
            )
        except HTTPException as exc:
            db.rollback()
            result = _material_error(item, exc, authorizing=False)
        results[item.client_file_id] = result
    if attachment_items:
        batch = RegionalAttachmentCompleteBatch(
            items=attachment_items, duplicate_mode=body.duplicate_mode,
        )
        try:
            result = attachments.complete_and_attach(
                db, user, session_id, batch, storage, story=True, regional=True,
                expected_topic_id=expected_topic_id,
            )
        except HTTPException as exc:
            db.rollback()
            result = {"items": [_material_error(item, exc, authorizing=False) for item in batch.items]}
        results.update((item["client_file_id"], item) for item in result["items"])
    return {"items": [results[item.client_file_id] for item in body.items]}


@unified_router.post("/batch", response_model=UnifiedMaterialUploadResponse)
def authorize_unified_materials(
    body: UnifiedMaterialUploadBatch,
    user: CurrentUser,
    db: Db,
    storage: Storage,
    memory: Memories,
    attachments: Attachments,
    response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    actor = inspect(user).identity[0]
    session_id = body.session_id
    if session_id is None:
        if body.topic_id is None:
            session_id = memory.free_recording_session_id(db, actor, body.items[0].client_file_id, create=True)
        else:
            db.rollback()
            session_id, _ = topic_recording_service.start_recording(db, actor, body.topic_id)
    topic_id = memory.upload_session_topic(db, actor, session_id, body.topic_id)
    batch = _authorize_material_batch(
        session_id, body, user, db, storage, memory, attachments, expected_topic_id=body.topic_id,
    )
    return {"session_id": session_id, "topic_id": topic_id, **batch}


@unified_router.post("/batch-complete", response_model=UnifiedMaterialCompleteResponse)
def complete_unified_materials(
    body: UnifiedMaterialCompleteBatch,
    user: CurrentUser,
    db: Db,
    storage: Storage,
    memory: Memories,
    attachments: Attachments,
    extraction: Extraction,
    response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    topic_id = memory.upload_session_topic(db, inspect(user).identity[0], body.session_id, body.topic_id)
    batch = _complete_material_batch(
        body.session_id, body, user, db, storage, memory, attachments, extraction,
        expected_topic_id=body.topic_id,
    )
    return {"session_id": body.session_id, "topic_id": topic_id, **batch}


@other_router.post("/batch", response_model=RegionalAttachmentUploadResponse)
def authorize_other_recordings(
    body: OtherRecordingUploadBatch,
    user: CurrentUser,
    db: Db,
    storage: Storage,
    memory: Memories,
    attachments: Attachments,
    response: Response,
):
    session_id = memory.other_session_id(db, inspect(user).identity[0], create=True)
    return authorize_materials(session_id, body, user, db, storage, memory, attachments, response)


@other_router.post("/batch-complete", response_model=SessionMaterialCompleteResponse)
def complete_other_recordings(
    body: OtherRecordingCompleteBatch,
    user: CurrentUser,
    db: Db,
    storage: Storage,
    memory: Memories,
    attachments: Attachments,
    extraction: Extraction,
    response: Response,
):
    session_id = memory.other_session_id(db, inspect(user).identity[0])
    return complete_materials(
        session_id, body, user, db, storage, memory, attachments, extraction, response,
    )


# [新增] 首段请求通过登录账号和客户端文件 ID 定位新会话。
@free_recording_router.post("/batch", response_model=RegionalAttachmentUploadResponse, deprecated=True)
def authorize_free_recording(
    body: FreeRecordingUploadBatch,
    user: CurrentUser,
    db: Db,
    storage: Storage,
    memory: Memories,
    response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    item = body.items[0]
    session_id = memory.free_recording_session_id(
        db, inspect(user).identity[0], item.client_file_id, create=True,
    )
    source = item.model_copy(
        update={"preferred_region": item.preferred_region or body.preferred_region},
    )
    try:
        result = source_upload_authorization(
            session_id, source, user, db, storage, memory, check_source_write=True,
        )
    except HTTPException as exc:
        db.rollback()
        result = _material_error(item, exc, authorizing=True)
    return {"items": [result]}


@free_recording_router.post("/batch-complete", response_model=FreeRecordingCompleteResponse, deprecated=True)
def complete_free_recording(
    body: FreeRecordingCompleteBatch,
    user: CurrentUser,
    db: Db,
    storage: Storage,
    memory: Memories,
    extraction: Extraction,
    response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    item = body.items[0]
    session_id = memory.free_recording_session_id(db, inspect(user).identity[0], item.client_file_id)
    try:
        result = _save_uploaded_source(session_id, item, user, db, storage, memory, extraction)
        result["session_id"] = session_id
    except HTTPException as exc:
        db.rollback()
        result = _material_error(item, exc, authorizing=False)
    return {"items": [result]}
