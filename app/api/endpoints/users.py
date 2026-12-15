"""查询用户表的接口。"""

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Response
from sqlalchemy import inspect
from sqlalchemy.orm import Session

from app.api.dependencies import CurrentUser
from app.db.database import get_db
from app.schemas.interest import UserInterestsResponse, UserInterestsUpdateRequest
from app.schemas.memory import PG_BIGINT_MAX
from app.schemas.topic import TopicNotInterestedResponse
from app.schemas.user import UserResponse
from app.schemas.user_profile import (
    CurrentUserOverviewResponse,
    UserProfileResponse,
    UserProfileUpdateRequest,
)
from app.services.interest_service import InterestService
from app.services.user_service import UserService
from app.services.user_topic_service import set_not_interested

router = APIRouter(prefix="/users", tags=["users"])


@router.get("", response_model=list[UserResponse], summary="查询 t_user 全部记录")
def list_users(
    session: Annotated[Session, Depends(get_db)],
    service: Annotated[UserService, Depends(UserService)],
) -> list[UserResponse]:
    # TODO(security): 上线前限制为管理员访问，排除软删除用户并收窄返回字段，避免暴露手机号等个人信息。
    return [UserResponse.model_validate(user) for user in service.list_all(session)]


@router.get(
    "/me/profile", response_model=CurrentUserOverviewResponse, summary="获取我的账号、资料和兴趣"
)
def get_my_profile(
    current_user: CurrentUser,
    session: Annotated[Session, Depends(get_db)],
    service: Annotated[InterestService, Depends(InterestService)],
    response: Response,
) -> CurrentUserOverviewResponse:
    interests = service.to_user_interests_response(service.get_user_interests(session, current_user))
    response.headers["Cache-Control"] = "no-store"
    return CurrentUserOverviewResponse(
        user_id=current_user.id,
        username=current_user.username,
        phone=current_user.phone,
        user_role=current_user.user_role,
        onboarding_completed=current_user.onboarding_completed,
        **UserProfileResponse.model_validate(current_user).model_dump(),
        interest_ids=interests.interest_ids,
        interests=interests.interests,
    )


# 局部更新当前登录用户的个人资料。
@router.patch("/me/profile", response_model=UserProfileResponse, summary="更新我的个人资料")
def update_my_profile(
    payload: UserProfileUpdateRequest,
    current_user: CurrentUser,
    session: Annotated[Session, Depends(get_db)],
    service: Annotated[UserService, Depends(UserService)],
) -> UserProfileResponse:
    user = service.update_profile(session, current_user, payload)
    return UserProfileResponse.model_validate(user)


# 读取当前用户已选兴趣领域。
@router.get("/me/interests", response_model=UserInterestsResponse, summary="获取我的兴趣领域")
def get_my_interests(
    current_user: CurrentUser,
    session: Annotated[Session, Depends(get_db)],
    service: Annotated[InterestService, Depends(InterestService)],
) -> UserInterestsResponse:
    interests = service.get_user_interests(session, current_user)
    return service.to_user_interests_response(interests)


# 保存当前用户的兴趣领域 ID 列表，不限制选择数量。
@router.put("/me/interests", response_model=UserInterestsResponse, summary="保存我的兴趣领域")
def save_my_interests(
    payload: UserInterestsUpdateRequest,
    current_user: CurrentUser,
    session: Annotated[Session, Depends(get_db)],
    service: Annotated[InterestService, Depends(InterestService)],
) -> UserInterestsResponse:
    interests = service.save_user_interests(session, current_user, payload.interest_ids)
    return service.to_user_interests_response(interests)


# [新增] 话题标记限定登录用户及具体话题。
@router.put("/me/topics/{topic_id}/not-interested", summary="标记话题不感兴趣")
def mark_topic_not_interested(
    topic_id: Annotated[int, Path(gt=0, le=PG_BIGINT_MAX)],
    current_user: CurrentUser,
    session: Annotated[Session, Depends(get_db)],
) -> TopicNotInterestedResponse:
    timestamp = set_not_interested(session, inspect(current_user).identity[0], topic_id, marked=True)
    return TopicNotInterestedResponse(topic_id=topic_id, not_interested_at=timestamp)


@router.delete("/me/topics/{topic_id}/not-interested", summary="撤销话题不感兴趣标记")
def clear_topic_not_interested(
    topic_id: Annotated[int, Path(gt=0, le=PG_BIGINT_MAX)],
    current_user: CurrentUser,
    session: Annotated[Session, Depends(get_db)],
) -> TopicNotInterestedResponse:
    timestamp = set_not_interested(session, inspect(current_user).identity[0], topic_id, marked=False)
    return TopicNotInterestedResponse(topic_id=topic_id, not_interested_at=timestamp)
