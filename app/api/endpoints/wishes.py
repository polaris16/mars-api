"""[新增] 心愿列表、授权、实现与成果卡照片接口。"""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Response
from sqlalchemy.orm import Session

from app.api.dependencies import CurrentUser, PaginateOnly
from app.api.endpoints.benefits import BenefitRoute, Context
from app.api.endpoints.regional_uploads import upload_result
from app.db.database import get_db
from app.schemas.benefits import BenefitPage, Id
from app.schemas.list_sort import CreatedAtSort
from app.schemas.regional_upload import RegionalAttachmentUploadResponse
from app.schemas.wishes import (
    AchievementKind, AchievementView, WishCardView, WishEvidenceView, WishFeedbackInput,
    WishFulfilledView, WishFulfillInput, WishJobInput, WishJobView, WishPhotoComplete,
    WishPhotoConfirmed, WishPhotosPublish, WishPhotoUploadBatch, WishSettingInput, WishSettingView,
    WishSort, WishStatus,
)
from app.services import wish_cards, wish_service
from app.services.object_storage_service import ObjectStorageService, get_object_storage_service

router = APIRouter(tags=["心愿与成就"], route_class=BenefitRoute)
ME = "/users/me"
OWN = f"{ME}/memory-wishes"
RECEIVED = f"{ME}/received-memory-wishes"
SETTINGS = f"{ME}/wish-share-settings"
CARDS = f"{ME}/wish-achievements"
SHARES = f"{ME}/wish-achievement-shares"
Page = Annotated[int, Query(ge=1, le=2**31 - 1)]
Size = Annotated[int, Query(ge=1, le=100)]
RequestKey = Annotated[UUID, Header(alias="Idempotency-Key")]
OptionalKey = Annotated[UUID | None, Header(alias="Idempotency-Key")]
Storage = Annotated[ObjectStorageService, Depends(get_object_storage_service)]
DB = Annotated[Session, Depends(get_db)]


@router.post("/recording-sessions/{session_id}/fragments/{fragment_id}/wish-analysis-jobs",
             response_model=WishJobView, status_code=202)
def retry_wish_analysis(session_id: Id, fragment_id: Id, user: CurrentUser, db: DB,
                        body: WishJobInput | None = None, key: OptionalKey = None):
    return wish_service.retry_analysis(
        db, user, session_id, fragment_id, bool(body and body.allow_external_wish_analysis), key,
    )


@router.get(OWN, response_model=BenefitPage[WishCardView])
def own_wishes(ctx: Context, page: Page = 1, page_size: Size = 20,
               sort: WishSort = "default", paginate: PaginateOnly = True,
               status: Literal["active", "archived"] = "active", fulfilled: bool | None = None):
    return wish_service.list_wishes(
        ctx.db, ctx.actor_id, page, page_size, sort, statuses=[status], fulfilled=fulfilled,
    )


@router.get(OWN + "/{wish_id}", response_model=WishCardView)
def own_wish(wish_id: Id, ctx: Context):
    return wish_service.detail(ctx.db, ctx.actor_id, wish_id)


@router.get(OWN + "/{wish_id}/evidence", response_model=BenefitPage[WishEvidenceView])
def wish_evidence(wish_id: Id, ctx: Context, page: Page = 1, page_size: Size = 20,
                  sort: CreatedAtSort = "default", paginate: PaginateOnly = True):
    return wish_service.evidence_page(ctx.db, ctx.actor_id, wish_id, page, page_size, sort)


@router.get(SETTINGS, response_model=BenefitPage[WishSettingView])
def wish_settings(ctx: Context, page: Page = 1, page_size: Size = 20,
                  sort: CreatedAtSort = "default", paginate: PaginateOnly = True):
    return wish_service.setting_list(ctx.db, ctx.actor_id, page, page_size, sort)


@router.put(SETTINGS + "/{contact_user_id}", response_model=WishSettingView)
def wish_setting(contact_user_id: Id, body: WishSettingInput, ctx: Context):
    return wish_service.set_enabled(ctx.db, ctx.actor_id, contact_user_id, body.enabled)


@router.get(RECEIVED, response_model=BenefitPage[WishCardView])
def received_wishes(ctx: Context, page: Page = 1, page_size: Size = 20,
                    sort: WishSort = "default", paginate: PaginateOnly = True,
                    owner_user_id: Annotated[int | None, Query(gt=0, le=2**63 - 1)] = None,
                    status: Annotated[list[WishStatus] | None, Query()] = None):
    return wish_service.list_wishes(
        ctx.db, ctx.actor_id, page, page_size, sort, received=True, owner_id=owner_user_id, statuses=status,
    )


@router.get(RECEIVED + "/{wish_id}", response_model=WishCardView)
def received_wish(wish_id: Id, ctx: Context):
    return wish_service.detail(ctx.db, ctx.actor_id, wish_id, received=True)


@router.post(RECEIVED + "/{wish_id}/feedback", response_model=WishCardView)
def mark_wish(wish_id: Id, body: WishFeedbackInput, key: RequestKey, ctx: Context):
    return wish_service.feedback(ctx.db, ctx.actor_id, wish_id, body.status, key)


@router.post(RECEIVED + "/{wish_id}/fulfill", response_model=WishFulfilledView, status_code=201)
def mark_wish_fulfilled(wish_id: Id, key: RequestKey, ctx: Context, response: Response,
                        body: WishFulfillInput | None = None):
    view, created = wish_service.fulfill(ctx.db, ctx.actor_id, wish_id, body.note if body else None, key)
    response.status_code = 201 if created else 200
    return view


@router.get(CARDS, response_model=BenefitPage[AchievementView])
def wish_achievements(ctx: Context, storage: Storage,
                      direction: Literal["earned", "received"] = "earned",
                      kind: AchievementKind | None = None, page: Page = 1, page_size: Size = 20,
                      sort: CreatedAtSort = "default", paginate: PaginateOnly = True):
    return wish_cards.list_cards(ctx.db, ctx.actor_id, direction, kind, page, page_size, sort, storage)


@router.post("/v2/users/me/wish-achievements/{achievement_id}/photo-uploads/batch",
             response_model=RegionalAttachmentUploadResponse)
def wish_photo_grants(achievement_id: Id, body: WishPhotoUploadBatch, ctx: Context, storage: Storage):
    grants = wish_cards.authorize_photos(ctx.db, ctx.actor_id, achievement_id, body, storage)
    return {"items": [upload_result(grant) for grant in grants]}


@router.post("/v2/users/me/wish-achievements/{achievement_id}/photo-uploads/{asset_id}/complete",
             response_model=WishPhotoConfirmed)
def wish_photo_complete(achievement_id: Id, asset_id: Id, body: WishPhotoComplete,
                       ctx: Context, storage: Storage):
    return wish_cards.confirm_photo(ctx.db, ctx.actor_id, achievement_id, asset_id, body, storage)


@router.post(CARDS + "/{achievement_id}/publish", response_model=AchievementView, status_code=201)
def publish_wish_achievement(achievement_id: Id, body: WishPhotosPublish, response: Response,
                             ctx: Context, storage: Storage):
    result, created = wish_cards.publish(ctx.db, ctx.actor_id, achievement_id, body.asset_ids, storage)
    response.status_code = 201 if created else 200
    return result


@router.get(SHARES + "/{share_id}", response_model=AchievementView)
def shared_wish_achievement(share_id: Id, ctx: Context, storage: Storage):
    return wish_cards.get_shared(ctx.db, ctx.actor_id, share_id, storage)


@router.delete(SHARES + "/{share_id}", status_code=204)
def revoke_wish_achievement(share_id: Id, ctx: Context):
    wish_cards.revoke(ctx.db, ctx.actor_id, share_id)
    return Response(status_code=204)
