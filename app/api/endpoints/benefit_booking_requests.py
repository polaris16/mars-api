"""读取用户的预约业务工单与完整预约历史。"""

from typing import Literal
from fastapi import APIRouter, Depends
from app.api.dependencies import PaginateOnly
from app.api.endpoints.benefits import BenefitRoute, Context, Page, require_benefits
from app.schemas.benefits import BenefitPage, Id
from app.schemas.benefit_booking_requests import BookingRequestDetail, BookingRequestStatus, BookingRequestView
from app.services import benefit_booking_requests as service


router = APIRouter(prefix="/users/me/benefit-booking-requests", tags=["预约业务工单"],
                   route_class=BenefitRoute, dependencies=[Depends(require_benefits)])


@router.get("", response_model=BenefitPage[BookingRequestView])
def list_booking_requests(ctx: Context, page: Page, status: BookingRequestStatus | None = None,
                          sort: Literal["default", "oldest"] = "default", paginate: PaginateOnly = True):
    return service.list_requests(ctx, page.number, page.size, status, sort)


@router.get("/{booking_request_id}", response_model=BookingRequestDetail)
def get_booking_request(ctx: Context, booking_request_id: Id):
    return service.get_request(ctx, booking_request_id)


@router.post("/{booking_request_id}/cancel", response_model=BookingRequestView)
def cancel_booking_request(ctx: Context, booking_request_id: Id):
    return service.cancel_request(ctx, booking_request_id)
