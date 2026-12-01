"""[新增] 普通账号头像直传及头像读取。"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import RedirectResponse
from sqlalchemy import inspect
from sqlalchemy.orm import Session

from app.api.dependencies import CurrentUser
from app.api.endpoints.regional_uploads import upload_result
from app.db.database import get_db
from app.schemas.regional_upload import RegionalSourceResponse
from app.schemas.user_avatar import AvatarComplete, AvatarCompleteView, AvatarUpload
# [删除-旧] from app.services.memory_service import UploadItemError
from app.services.upload_verification import UploadItemError
from app.services.object_storage_service import ObjectStorageService, get_object_storage_service
from app.services.user_avatar_service import UserAvatarService

router = APIRouter(tags=["用户头像"])
Db = Annotated[Session, Depends(get_db)]
Storage = Annotated[ObjectStorageService, Depends(get_object_storage_service)]
Avatars = Annotated[UserAvatarService, Depends(UserAvatarService)]


@router.post("/v2/users/me/avatar/upload-authorizations", response_model=RegionalSourceResponse)
def authorize_avatar(
    body: AvatarUpload,
    user: CurrentUser,
    db: Db,
    storage: Storage,
    service: Avatars,
    response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    try:
        return upload_result(service.authorize(db, inspect(user).identity[0], body, storage))
    except UploadItemError as exc:
        raise HTTPException(
            exc.status_code, {"code": exc.code, "message": exc.detail, "retryable": exc.retryable}
        ) from exc


@router.post("/v2/users/me/avatar/complete", response_model=AvatarCompleteView)
def complete_avatar(
    body: AvatarComplete,
    user: CurrentUser,
    db: Db,
    storage: Storage,
    service: Avatars,
    response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    try:
        return service.complete(db, inspect(user).identity[0], body, storage)
    except UploadItemError as exc:
        raise HTTPException(
            exc.status_code, {"code": exc.code, "message": exc.detail, "retryable": exc.retryable}
        ) from exc


@router.get("/avatars/{handle}", response_class=RedirectResponse)
def read_avatar(handle: UUID, db: Db, storage: Storage, service: Avatars):
    return RedirectResponse(
        service.read_url(db, handle, storage),
        headers={"Cache-Control": "private, no-store"},
    )
