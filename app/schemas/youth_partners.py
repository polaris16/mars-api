"""[新增] 青年伙伴注册、排班、预约及核销契约。"""

from datetime import date, time
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    AfterValidator,
    AliasChoices,
    AwareDatetime,
    BaseModel,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.schemas.benefits import BenefitInput, Id, Name, OrderIndex, ShortReason
from app.schemas.product_experience import ImageUpload
from app.schemas.time_types import UtcAwareDateTime, UtcDateTime

Label = Annotated[str, StringConstraints(min_length=1, max_length=32)]
Note = Annotated[str, StringConstraints(min_length=1, max_length=500)]
Side = Literal["portrait", "emblem"]
PartnerStatus = Literal["draft", "pending_review", "approved", "rejected", "disabled"]


def zone_for(value: str) -> ZoneInfo:
    try:
        return ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("请选择有效的 IANA 时区") from exc


class PartnerPublicDetailsInput(BenefitInput):
    specialties: Annotated[list[Label], Field(max_length=20)] = Field(default_factory=list)
    message_to_users: Note | None = None


class PartnerProfileInput(PartnerPublicDetailsInput):
    display_name: Name
    major: Name | None = None
    education_label: Annotated[str, StringConstraints(max_length=50)] | None = None
    bio: Annotated[str, StringConstraints(max_length=300)] | None = None
    tags: Annotated[list[Label], Field(max_length=20)] = Field(default_factory=list)
    photo_asset_id: Id | None = None
    requested_service_version_ids: Annotated[list[Id], Field(max_length=50)] = Field(
        default_factory=list
    )
    requested_area_codes: Annotated[list[Label], Field(max_length=50)] = Field(default_factory=list)


class PartnerReview(BenefitInput):
    decision: Literal["approve", "reject"]
    approved_service_version_ids: Annotated[list[Id], Field(max_length=50)] = Field(
        default_factory=list
    )
    approved_area_codes: Annotated[list[Label], Field(max_length=50)] = Field(default_factory=list)
    reason: Note | None = None

    @model_validator(mode="after")
    def check_requirements(self):
        if self.decision == "approve":
            if not self.approved_service_version_ids or not self.approved_area_codes:
                raise ValueError("批准时须填写核准服务和区域")
        elif self.reason is None:
            raise ValueError("驳回时须填写原因")
        return self


class PhotoComplete(BenefitInput):
    asset_id: Id


class IdentityUpload(ImageUpload):
    side: Side


class IdentityComplete(PhotoComplete):
    side: Side


class Window(BenefitInput):
    starts_at: UtcAwareDateTime
    ends_at: UtcAwareDateTime

    @model_validator(mode="after")
    def check_order(self):
        if self.starts_at >= self.ends_at:
            raise ValueError("开始时间须早于结束时间")
        return self


LocationIds = Annotated[list[Id], Field(min_length=1, max_length=100)]


class AvailabilityWindow(Window):
    service_location_ids: LocationIds

    @model_validator(mode="after")
    def unique_locations(self):
        if len(set(self.service_location_ids)) != len(self.service_location_ids):
            raise ValueError("服务地点 ID 不可重复")
        self.service_location_ids.sort()
        return self


class AvailabilityWindowView(Window):
    service_location_ids: list[int] | None = None


class SlotUpdate(BenefitInput):
    windows: Annotated[list[AvailabilityWindow], Field(max_length=48)]

    @model_validator(mode="after")
    def check_windows(self):
        self.windows.sort(key=lambda window: window.starts_at)
        if any(a.ends_at > b.starts_at for a, b in zip(self.windows, self.windows[1:])):
            raise ValueError("开放区间不可重叠")
        return self


class ServiceLocationInput(BenefitInput):
    id: Id | None = Field(default=None, validation_alias=AliasChoices("id", "location_id"))
    grant_location_id: Id | None = Field(default=None, exclude=True)
    service_location_id: Id | None = Field(default=None, exclude=True)
    is_open: bool | None = Field(
        default=None, exclude=True, description="兼容回传地点开放状态，实际启闭由主地点管理接口维护"
    )
    name: Name
    area_code: Label
    time_zone: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    address: Note
    arrival_notes: Note | None = None
    travel_before_minutes: Annotated[int, Field(ge=0, le=1440)]
    travel_after_minutes: Annotated[int, Field(ge=0, le=1440)]
    sort_order: OrderIndex = 0

    @model_validator(mode="after")
    def check_zone(self):
        zone_for(self.time_zone)
        return self


class LocalTimeWindow(BenefitInput):
    start: time
    end: time | Literal["24:00"] = Field(description="地点当地结束时间；24:00 表示次日零点")

    @field_validator("end", mode="before")
    @classmethod
    def normalize_midnight(cls, value):
        # 24:00 仅作为结束边界，代表地点当地次日零点。
        return "24:00" if value == "24:00:00" else value

    @model_validator(mode="after")
    def check_order(self):
        if self.start.tzinfo is not None or (isinstance(self.end, time) and self.end.tzinfo is not None):
            raise ValueError("营业时间使用地点当地时间，不能附带时区偏移")
        if self.end != "24:00" and self.start >= self.end:
            raise ValueError("开放时段开始时间必须早于结束时间")
        return self


def _validate_local_windows(value: list[LocalTimeWindow]) -> list[LocalTimeWindow]:
    ordered = sorted(value, key=lambda window: window.start)
    if any(left.end == "24:00" or left.end > right.start for left, right in zip(ordered, ordered[1:])):
        raise ValueError("同一天的开放时段不能重叠")
    return value


class TemporaryClosure(BenefitInput):
    closed_all_day: bool = False
    intervals: Annotated[list[LocalTimeWindow], Field(max_length=24)] = Field(default_factory=list)
    reason: Annotated[str, StringConstraints(max_length=200)] | None = None

    @model_validator(mode="after")
    def check_closure(self):
        _validate_local_windows(self.intervals)
        if self.closed_all_day and self.intervals:
            raise ValueError("全天闭店时不能同时提供部分闭店时段")
        return self


def _validate_weekly_opening_hours(value):
    if set(value) != {"1", "2", "3", "4", "5", "6", "7"}:
        raise ValueError("每周开放时段必须完整设置 1 到 7 的 ISO 星期数字，闭店日填写空数组")
    for windows in value.values():
        _validate_local_windows(windows)
    return value


def _validate_holiday_hours(value):
    for day, windows in value.items():
        if date.fromisoformat(day).isoformat() != day:
            raise ValueError("节假日时段的键必须是 YYYY-MM-DD 日期")
        _validate_local_windows(windows)
    return value


def _validate_temporary_closures(value):
    for day in value:
        if date.fromisoformat(day).isoformat() != day:
            raise ValueError("临时闭店的键必须是 YYYY-MM-DD 日期")
    return value


DailyOpeningWindows = Annotated[list[LocalTimeWindow], Field(max_length=24)]
WeeklyOpeningHours = Annotated[
    dict[str, DailyOpeningWindows],
    Field(min_length=7, max_length=7, description="周一至周日完整设置，闭店日为空数组"),
    AfterValidator(_validate_weekly_opening_hours),
]
HolidayOpeningOverrides = Annotated[
    dict[str, DailyOpeningWindows], AfterValidator(_validate_holiday_hours)
]
TemporaryClosures = Annotated[dict[str, TemporaryClosure], AfterValidator(_validate_temporary_closures)]


class ServiceLocationCreateOrBindingInput(ServiceLocationInput):
    address_change_kind: Literal["correction", "relocation"] | None = Field(
        default=None, exclude=True, description="已有地点地址变更类型，省略时实际地址变化按迁址处理"
    )
    weekly_opening_hours: WeeklyOpeningHours | None = Field(
        default=None, description="新建地点时必填；已有地点通过主地点管理接口维护营业规则"
    )
    holiday_opening_overrides: HolidayOpeningOverrides | None = None
    temporary_closures: TemporaryClosures | None = None

    @model_validator(mode="after")
    def check_new_location_hours(self):
        if self.id is None and self.address_change_kind is not None:
            raise ValueError("新建地点无需指定地址变更类型")
        if self.id is None and self.weekly_opening_hours is None:
            raise ValueError("新建地点必须提供完整的每周营业时间")
        if self.id is not None and any(value is not None for value in (
            self.weekly_opening_hours, self.holiday_opening_overrides, self.temporary_closures,
        )):
            raise ValueError("已有地点的营业规则请通过主地点管理接口修改")
        return self


class ServiceLocationsInput(BenefitInput):
    items: Annotated[list[ServiceLocationCreateOrBindingInput], Field(max_length=50)]

    @model_validator(mode="after")
    def check_ids(self):
        ids = [item.id for item in self.items if item.id is not None]
        if len(ids) != len(set(ids)):
            raise ValueError("地点 ID 不可重复")
        return self


class ServiceLocationFields(BenefitInput):
    name: Name
    area_code: Label
    time_zone: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    address: Note
    arrival_notes: Note | None = None
    sort_order: OrderIndex = 0
    weekly_opening_hours: WeeklyOpeningHours
    holiday_opening_overrides: HolidayOpeningOverrides = Field(default_factory=dict)
    temporary_closures: TemporaryClosures = Field(default_factory=dict)

    @field_validator("time_zone")
    @classmethod
    def check_zone(cls, value: str) -> str:
        zone_for(value)
        return value

class EnterpriseServiceLocationCreate(ServiceLocationFields):
    service_type: Literal["benefit"] = "benefit"


class EnterpriseServiceLocationPatch(BenefitInput):
    name: Name | None = None
    area_code: Label | None = None
    time_zone: Annotated[str, StringConstraints(min_length=1, max_length=64)] | None = None
    address: Note | None = None
    address_change_kind: Literal["correction", "relocation"] | None = Field(
        default=None, description="correction 为同一地点的文字修正，relocation 为实际迁址；省略时实际地址变化按迁址处理"
    )
    arrival_notes: Note | None = None
    is_open: bool | None = None
    sort_order: OrderIndex | None = None
    weekly_opening_hours: WeeklyOpeningHours | None = None
    holiday_opening_overrides: HolidayOpeningOverrides | None = None
    temporary_closures: TemporaryClosures | None = None

    @field_validator("time_zone")
    @classmethod
    def check_zone(cls, value):
        if value is not None:
            zone_for(value)
        return value

    @model_validator(mode="after")
    def require_changes(self):
        if not self.model_fields_set:
            raise ValueError("至少提供一个要修改的地点字段")
        if any(getattr(self, field) is None for field in self.model_fields_set - {"arrival_notes"}):
            raise ValueError("除到场说明外，地点字段不能显式设置为 null")
        if self.address_change_kind is not None and "address" not in self.model_fields_set:
            raise ValueError("指定地址变更类型时必须提供地址")
        return self


class ServiceLocationBinding(BenefitInput):
    service_location_id: Id = Field(validation_alias=AliasChoices("service_location_id", "location_id"))
    sort_order: OrderIndex = 0
    travel_before_minutes: Annotated[int, Field(ge=0, le=1440)] = 0
    travel_after_minutes: Annotated[int, Field(ge=0, le=1440)] = 0


class ServiceLocationBindingsInput(BenefitInput):
    items: Annotated[list[ServiceLocationBinding], Field(max_length=100)]

    @model_validator(mode="after")
    def check_ids(self):
        ids = [item.service_location_id for item in self.items]
        if len(ids) != len(set(ids)):
            raise ValueError("地点 ID 不可重复")
        return self


class EnterpriseServiceLocationView(BaseModel):
    location_id: int
    source_type: Literal["operator", "enterprise"]
    enterprise_id: int | None
    service_type: str
    name: str
    area_code: str
    time_zone: str
    address: str
    arrival_notes: str | None
    is_open: bool
    owner_enabled: bool
    platform_enabled: bool
    supervision_reason: str | None = None
    supervision_updated_at: UtcDateTime | None = None
    weekly_opening_hours: dict
    holiday_opening_overrides: dict
    temporary_closures: dict
    sort_order: int


class ServiceLocationSupervisionInput(BenefitInput):
    platform_enabled: bool
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class ServiceLocationSupervisionView(EnterpriseServiceLocationView):
    enterprise_name: str
    supervision_updated_by: int | None = None


class PartnerServiceLocationView(EnterpriseServiceLocationView):
    location_id: int = Field(serialization_alias="service_location_id")


class ServiceLocationBindingView(BaseModel):
    grant_location_id: int
    service_location_id: int
    is_open: bool
    name: str
    area_code: str
    time_zone: str
    address: str
    arrival_notes: str | None
    travel_before_minutes: int
    travel_after_minutes: int
    sort_order: int


class BookingInput(BenefitInput):
    partner_id: Id
    grant_location_id: Id = Field(
        validation_alias=AliasChoices("grant_location_id", "location_id")
    )
    starts_at: AwareDatetime
    reschedule_of_order_id: Id | None = Field(default=None, description="失效的原预约服务单 ID，用于关联运营协调工单")
    booking_request_id: Id | None = Field(default=None, description="重新预约时指定已有预约业务工单 ID")
    booking: Annotated[str, StringConstraints(max_length=200, pattern=r"^[^\x00]*$")] | None = Field(
        default=None, description="预约留言与心愿委托，最多 200 字，仅预约人和获派伙伴可见"
    )

    @field_validator("booking")
    @classmethod
    def empty_booking_to_none(cls, value: str | None) -> str | None:
        return value or None


class PartnerAction(BenefitInput):
    action: Literal["confirm", "reject", "cancel", "finish"]
    reason_code: ShortReason | None = None
    reason_text: Note | None = None

    @model_validator(mode="after")
    def check_reason(self):
        if self.action in {"reject", "cancel"}:
            if not self.reason_code or not self.reason_text:
                raise ValueError("拒绝或取消时须填写原因编码和说明")
        elif self.reason_code or self.reason_text:
            raise ValueError("此操作无需填写原因")
        return self


class CheckInInput(BenefitInput):
    qr_payload: Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]{0,4}\.[A-Za-z0-9_-]{43}$")]


class CheckInCodeView(BaseModel):
    qr_payload: str
    expires_at: UtcDateTime


class RatingInput(BenefitInput):
    score: Annotated[int, Field(ge=1, le=5)]
    comment: Note | None = None


class RatingView(BaseModel):
    score: int
    comment: str | None
    created_at: UtcDateTime


class PartnerPhotoView(BaseModel):
    image_url: str
    url_expires_at: UtcDateTime
    width_px: int | None
    height_px: int | None


class PartnerDisplay(BaseModel):
    display_name: str
    major: str | None
    education_label: str | None
    bio: str | None
    tags: list[str]
    photo: PartnerPhotoView | None = None


class PartnerApplicationView(PartnerDisplay):
    id: int = Field(serialization_alias="partner_id")
    photo_asset_id: int | None
    status: PartnerStatus
    reviewed_at: UtcDateTime | None
    review_notes: str | None
    requested_service_version_ids: list[int]
    requested_area_codes: list[str]
    identity_upload_status: dict[Side, bool]
    specialties: list[str]
    message_to_users: str | None


class PartnerServiceLabel(BaseModel):
    service_version_id: int
    name: str


class PartnerDetailsView(PartnerDisplay):
    partner_id: int
    specialties: list[str]
    message_to_users: str | None
    services: list[PartnerServiceLabel]
    completed_service_count: int
    total_service_seconds: int
    average_rating: float | None
    rating_count: int
    is_marked: bool
    can_book: bool = False
    can_consult: bool = False
    earliest_start_at: UtcDateTime | None = None
    availability_label: Literal["today", "tomorrow", "this_week", "later"] | None = None


class PartnerMarkView(BaseModel):
    partner_id: int
    is_available: bool
    marked_at: UtcDateTime
    partner: PartnerDisplay | None


class PartnerCardView(PartnerDisplay):
    partner_id: int
    service_version_id: int
    services: list[PartnerServiceLabel]
    completed_service_count: int
    average_rating: float | None
    rating_count: int
    earliest_start_at: UtcDateTime | None
    availability_label: Literal["today", "tomorrow", "this_week", "later"] | None


class UploadAuthorizationView(BaseModel):
    asset_id: int
    upload_url: str
    required_headers: dict[str, str]
    expires_at: UtcDateTime


class UploadCompleteView(BaseModel):
    asset_id: int
    upload_status: Literal["uploaded"]


class IdentityCompleteView(UploadCompleteView):
    side: Side


class IdentityLink(BaseModel):
    download_url: str
    expires_at: UtcDateTime


class IdentityDocumentsView(BaseModel):
    portrait: IdentityLink
    emblem: IdentityLink


class ScheduleView(BaseModel):
    time_zone: str
    available_windows: list[AvailabilityWindowView]
    occupied_windows: list[Window]


class SlotsView(BaseModel):
    time_zone: str
    location_id: int
    grant_location_id: int
    service_location_id: int
    slots: list[Window]


class ServiceLocationView(ServiceLocationInput):
    id: int = Field(serialization_alias="location_id")
    grant_location_id: int
    service_location_id: int
    is_open: bool = Field(description="主地点当前是否开放")
