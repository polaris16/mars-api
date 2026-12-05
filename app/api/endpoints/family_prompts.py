"""[新增] 好友点题授权、收发卡片和媒体直传。"""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from sqlalchemy import inspect
from sqlalchemy.orm import Session

from app.api.dependencies import CurrentUser, PaginateOnly
from app.api.endpoints.regional_uploads import upload_result
from app.db.database import get_db
from app.schemas.benefits import BenefitPage
from app.schemas.family_prompt import (
    FamilyPromptComplete,
    FamilyPromptCreate,
    FamilyPromptSort,
    FamilyPromptUpload,
    PermissionCreate,
    PermissionView,
    PromptCompletedView,
    PromptInterviewView,
    PromptMediaCompleteView,
    PromptStartView,
    PromptStoryView,
    PromptView,
    RecordingStatus,
)
from app.schemas.list_sort import IdSort
from app.schemas.memory import DeleteResponse, PG_BIGINT_MAX
from app.schemas.memory_interview import FamilyInterviewOptions
from app.schemas.regional_upload import RegionalSourceResponse
from app.services import family_prompt_service as service
# [删除-旧] from app.services.memory_service import UploadItemError
from app.services.upload_verification import UploadItemError
from app.services.object_storage_service import ObjectStorageService, get_object_storage_service

router = APIRouter(tags=["家人点题"])
P = "/users/me/family-prompts"
ACL = "/users/me/family-prompt-permissions"
MEDIA = "/v2/users/me/family-prompts/{prompt_id}/media"
Id = Annotated[int, Path(gt=0, le=PG_BIGINT_MAX)]
Db = Annotated[Session, Depends(get_db)]
Storage = Annotated[ObjectStorageService, Depends(get_object_storage_service)]
Page = Annotated[int, Query(ge=1, le=2**31 - 1)]
PageSize = Annotated[int, Query(ge=1, le=100)]


def actor(user):
    return inspect(user).identity[0]


def media_error(exc: UploadItemError) -> HTTPException:
    return HTTPException(
        exc.status_code,
        {
            "code": exc.code,
            "message": exc.detail,
            "retryable": exc.retryable,
        },
    )


@router.get(ACL, response_model=BenefitPage[PermissionView])
def list_permissions(
    user: CurrentUser,
    db: Db,
    direction: Literal["granted", "received"] = "granted",
    page: Page = 1,
    page_size: PageSize = 20,
    sort: IdSort = "default",
    paginate: PaginateOnly = True,
):
    # [删除-旧] return service.permissions(db, actor(user), direction, page, page_size)
    return service.permissions(db, actor(user), direction, page, page_size, sort=sort)


@router.post(ACL, status_code=201, response_model=PermissionView)
def grant_permission(body: PermissionCreate, user: CurrentUser, db: Db, response: Response):
    result, created = service.grant_permission(db, actor(user), body.sender_user_id)
    response.status_code = 201 if created else 200
    return result


@router.delete(ACL + "/{permission_id}", response_model=PermissionView)
def revoke_permission(permission_id: Id, user: CurrentUser, db: Db):
    return service.revoke_permission(db, actor(user), permission_id)


@router.post(P, status_code=201, response_model=PromptView, response_model_exclude_unset=True)
def create_prompt(body: FamilyPromptCreate, user: CurrentUser, db: Db, response: Response):
    result, created = service.create_prompt(db, actor(user), body)
    response.status_code = 201 if created else 200
    return result


@router.get(P, response_model=BenefitPage[PromptView], response_model_exclude_unset=True)
def list_prompts(
    user: CurrentUser,
    db: Db,
    storage: Storage,
    response: Response,
    direction: Literal["received", "sent"] = "received",
    recording_status: RecordingStatus | None = None,
    page: Page = 1,
    page_size: PageSize = 20,
    sort: FamilyPromptSort = "default",
    paginate: PaginateOnly = True,
):
    response.headers["Cache-Control"] = "no-store"
    return service.list_prompts(
        # [删除-旧] db, actor(user), direction, recording_status, page, page_size, storage
        db, actor(user), direction, recording_status, page, page_size, storage, sort=sort
    )


@router.get(P + "/{prompt_id}", response_model=PromptView, response_model_exclude_unset=True)
def read_prompt(prompt_id: Id, user: CurrentUser, db: Db, storage: Storage, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return service.detail_prompt(db, actor(user), prompt_id, storage)


@router.delete(P + "/{prompt_id}", response_model=DeleteResponse)
def delete_prompt(prompt_id: Id, user: CurrentUser, db: Db):
    return service.withdraw_prompt(db, actor(user), prompt_id)


@router.post(P + "/{prompt_id}/send", response_model=PromptView, response_model_exclude_unset=True)
def send_prompt(prompt_id: Id, user: CurrentUser, db: Db):
    return service.send_prompt(db, actor(user), prompt_id)


@router.post(P + "/{prompt_id}/start-recording", status_code=201, response_model=PromptStartView)
def start_recording(prompt_id: Id, user: CurrentUser, db: Db, response: Response):
    result, created = service.start_recording(db, actor(user), prompt_id)
    response.status_code = 201 if created else 200
    return result


# [新增] 完成任务和分享只读录音，与故事成员授权独立。
# [删除-旧] @router.post(P + "/{prompt_id}/complete", response_model=PromptCompletedView)
# [删除-旧] def complete_story(prompt_id: Id, user: CurrentUser, db: Db):
# [删除-旧]     return service.complete_story(db, actor(user), prompt_id)
@router.post(P + "/{prompt_id}/complete", response_model=PromptCompletedView,
             response_model_exclude_unset=True)
def complete_story(prompt_id: Id, user: CurrentUser, db: Db, body: FamilyInterviewOptions | None = None):
    return service.complete_story(db, actor(user), prompt_id, body)


# [新增] 接收者重开已完成点题时读取独立的追问状态。
@router.get(P + "/{prompt_id}/interview", response_model=PromptInterviewView)
def read_prompt_interview(prompt_id: Id, user: CurrentUser, db: Db, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return service.read_interview_state(db, actor(user), prompt_id)


@router.get(P + "/{prompt_id}/story", response_model=PromptStoryView)
def read_shared_story(prompt_id: Id, user: CurrentUser, db: Db, storage: Storage, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return service.read_shared_story(db, actor(user), prompt_id, storage)


# [删除-旧] @router.delete(P + "/{prompt_id}/story-share", response_model=PromptCompletedView)
@router.delete(P + "/{prompt_id}/story-share", response_model=PromptCompletedView,
               response_model_exclude_unset=True)
def revoke_story_share(prompt_id: Id, user: CurrentUser, db: Db):
    return service.revoke_story_share(db, actor(user), prompt_id)


@router.post(MEDIA + "/upload-authorizations", response_model=RegionalSourceResponse)
def authorize_media(
    prompt_id: Id,
    body: FamilyPromptUpload,
    user: CurrentUser,
    db: Db,
    storage: Storage,
    response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    try:
        return upload_result(service.authorize_media(db, actor(user), prompt_id, body, storage))
    except UploadItemError as exc:
        raise media_error(exc) from exc


@router.post(MEDIA + "/complete", response_model=PromptMediaCompleteView)
def complete_media(
    prompt_id: Id, body: FamilyPromptComplete, user: CurrentUser, db: Db, storage: Storage
):
    try:
        return service.complete_media(db, actor(user), prompt_id, body, storage)
    except UploadItemError as exc:
        raise media_error(exc) from exc
