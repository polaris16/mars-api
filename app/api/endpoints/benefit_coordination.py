"""运营人员查看和处理预约协调工单。"""

from typing import Literal

from fastapi import APIRouter, Depends

from app.api.dependencies import PaginateOnly
from app.api.endpoints.benefits import BenefitRoute, Context, Page, require_benefits
from app.schemas.benefit_coordination import (
    CaseStatus,
    CoordinationAction,
    CoordinationCaseView,
    CoordinationNotificationView,
    NotificationRetryView,
    OrderCoordinationView,
)
from app.schemas.benefits import BenefitPage, Id
from app.services import benefit_coordination as service


router = APIRouter(
    prefix="/ops/benefit-coordination-cases",
    tags=["预约运营协调"],
    route_class=BenefitRoute,
    dependencies=[Depends(require_benefits)],
)


@router.get("", response_model=BenefitPage[CoordinationCaseView])
def list_coordination_cases(
    ctx: Context,
    page: Page,
    paginate: PaginateOnly = True,
    status: CaseStatus | None = None,
    assigned_to_me: bool = False,
    sort: Literal["default", "oldest"] = "default",
):
    return service.list_cases(ctx, page.number, page.size, status, assigned_to_me, sort)


@router.get("/{case_id}", response_model=CoordinationCaseView)
def get_coordination_case(ctx: Context, case_id: Id):
    return service.get_case(ctx, case_id)


@router.post("/{case_id}/actions", response_model=CoordinationCaseView)
def act_on_coordination_case(ctx: Context, case_id: Id, body: CoordinationAction):
    return service.change_case(ctx, case_id, body)


@router.get("/{case_id}/notifications", response_model=BenefitPage[CoordinationNotificationView])
def get_coordination_notifications(
    ctx: Context,
    case_id: Id,
    page: Page,
    paginate: PaginateOnly = True,
    sort: Literal["default"] = "default",
):
    return service.list_case_notifications(ctx, case_id, page.number, page.size)


@router.post(
    "/{case_id}/notifications/{notification_id}/retry", response_model=NotificationRetryView
)
def retry_coordination_notification(ctx: Context, case_id: Id, notification_id: Id):
    return service.retry_case_notification(ctx, case_id, notification_id)


user_router = APIRouter(
    prefix="/users/me/benefit-service-orders",
    tags=["预约运营协调"],
    route_class=BenefitRoute,
    dependencies=[Depends(require_benefits)],
)


@user_router.get("/{order_id}/coordination", response_model=OrderCoordinationView)
def get_order_coordination(ctx: Context, order_id: Id):
    return service.get_order_coordination(ctx, order_id)
