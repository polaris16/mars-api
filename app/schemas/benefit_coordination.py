"""运营协调工单的接口契约。"""

from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, model_validator

from app.schemas.benefits import BenefitInput, Id
from app.schemas.benefit_booking_requests import BookingAttemptView
from app.schemas.time_types import UtcDateTime


CaseStatus = Literal["open", "in_progress", "resolved"]
CaseResolution = Literal["rebooked", "declined", "unable_to_arrange"]


class CoordinationAction(BenefitInput):
    action: Literal["claim", "assign", "release", "note", "resolve"]
    expected_version: int = Field(ge=1)
    assignee_user_id: Id | None = None
    replacement_order_id: Id | None = None
    resolution: CaseResolution | None = None
    note: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
        | None
    ) = None

    @model_validator(mode="after")
    def validate_action(self):
        if (self.action == "assign") != (self.assignee_user_id is not None):
            raise ValueError("assign 必须指定负责运营人员")
        if (self.action == "resolve") != (self.resolution is not None):
            raise ValueError("resolve 必须指定结案结果")
        if self.replacement_order_id is not None and self.resolution != "rebooked":
            raise ValueError("替代预约用于已重新预约结案")
        if self.action in ("note", "resolve") and self.note is None:
            raise ValueError("请填写处理说明")
        return self


class CoordinationEventView(BaseModel):
    event_id: int
    case_id: int
    case_version: int
    action: str
    actor_user_id: int | None
    assignee_user_id: int | None
    replacement_order_id: int | None
    service_order_id: int | None
    resolution: CaseResolution | None
    note: str | None
    created_at: UtcDateTime


class CoordinationContactView(BaseModel):
    user_id: int
    display_name: str | None
    phone: str


class CoordinationCaseView(BaseModel):
    case_id: int
    booking_request_id: int
    service_order_id: int
    requester_user_id: int
    partner_user_id: int | None
    reason_code: str | None
    reason_text: str | None
    previous_starts_at: UtcDateTime | None
    previous_ends_at: UtcDateTime | None
    service_location_id: int | None
    status: CaseStatus
    version: int
    assignee_user_id: int | None
    replacement_order_id: int | None
    replacement_status: str | None
    replacement_confirmed_at: UtcDateTime | None
    resolution: CaseResolution | None
    resolution_note: str | None
    resolved_at: UtcDateTime | None
    created_at: UtcDateTime
    updated_at: UtcDateTime
    events: list[CoordinationEventView] | None = None
    attempts: list[BookingAttemptView] | None = None
    requester_contact: CoordinationContactView | None = None
    partner_contact: CoordinationContactView | None = None


class CoordinationNotificationView(BaseModel):
    notification_id: int
    user_id: int
    type: str
    created_at: UtcDateTime
    read_at: UtcDateTime | None
    push_status: str
    push_attempt_count: int
    push_sent_at: UtcDateTime | None
    push_error: str | None


class NotificationRetryView(BaseModel):
    notification_id: int
    push_status: str


class OrderCoordinationView(BaseModel):
    case_id: int
    booking_request_id: int
    service_order_id: int
    status: CaseStatus
    resolution: CaseResolution | None
    resolved_at: UtcDateTime | None
    replacement_order_id: int | None
    replacement_status: str | None
    replacement_confirmed_at: UtcDateTime | None
