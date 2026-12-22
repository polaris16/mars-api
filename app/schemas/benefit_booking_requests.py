"""预约业务工单及预约尝试的对外响应。"""

from datetime import datetime
from typing import Literal
from pydantic import BaseModel
from app.schemas.benefits import OrderStatus


BookingRequestStatus = Literal[
    "requested", "pending_confirmation", "confirmed", "reschedule_required",
    "in_service", "completed", "cancelled", "failed",
]


class BookingAttemptView(BaseModel):
    order_id: int
    balance_id: int
    status: OrderStatus
    booking_status: str
    partner_id: int | None
    service_location_id: int | None
    scheduled_start_at: datetime | None
    scheduled_end_at: datetime | None
    terminal_reason: str | None
    created_at: datetime


class BookingRequestView(BaseModel):
    booking_request_id: int
    service_id: int
    status: BookingRequestStatus
    latest_order_id: int | None
    created_at: datetime
    updated_at: datetime


class BookingRequestDetail(BookingRequestView):
    attempts: list[BookingAttemptView]
