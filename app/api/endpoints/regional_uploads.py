"""[新增] 故事原始素材与附件的多地域直传入口。"""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Response
from sqlalchemy.orm import Session

from app.api.dependencies import CurrentUser
from app.db.database import get_db
from app.schemas.attachment_upload import AttachmentCompleteBatchResponse
from app.schemas.memory import (
    PG_BIGINT_MAX,
    MediaAssetResponse,
    UploadAuthorizationRequest,
    UploadCompleteRequest,
)
from app.schemas.regional_upload import (
    RegionalAttachmentCompleteBatch,
    RegionalAttachmentUploadBatch,
    RegionalAttachmentUploadResponse,
    RegionalSourceComplete,
    RegionalSourceResponse,
    RegionalSourceUpload,
)
from app.services.attachment_upload_service import AttachmentUploadService
# [删除-旧] from app.services.memory_service import MemoryService, UploadItemError
from app.services.memory_service import MemoryService
from app.services.upload_verification import UploadItemError
from app.services.object_storage_service import ObjectStorageService, get_object_storage_service

router = APIRouter(prefix="/v2/recording-sessions/{session_id}", tags=["故事多地域上传"])
Id = Annotated[int, Path(gt=0, le=PG_BIGINT_MAX)]
Db = Annotated[Session, Depends(get_db)]
Storage = Annotated[ObjectStorageService, Depends(get_object_storage_service)]
Memories = Annotated[MemoryService, Depends(MemoryService)]
Attachments = Annotated[AttachmentUploadService, Depends(AttachmentUploadService)]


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


@router.post("/source-uploads", response_model=RegionalSourceResponse)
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
    session_id, body, user, db, storage, memory, *, topic_id=None,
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


@router.post("/source-uploads/{asset_id}/complete", response_model=MediaAssetResponse)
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
    session_id, asset_id, body, user, db, storage, memory, *, expected_purpose=None,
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
        )
    except UploadItemError as exc:
        raise HTTPException(
            exc.status_code, {"code": exc.code, "message": exc.detail, "retryable": exc.retryable}
        ) from exc


@router.post("/attachment-uploads/batch", response_model=RegionalAttachmentUploadResponse)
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
    batch = attachments.authorize(db, user, session_id, body, storage, story=True, regional=True)
    items = []
    for item in batch["items"]:
        try:
            items.append(upload_result(item))
        except HTTPException as exc:
            items.append(attachments._item_error(item["client_file_id"], exc, authorizing=True))
    return {"items": items}


@router.post(
    "/attachment-uploads/batch-complete-and-attach", response_model=AttachmentCompleteBatchResponse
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
