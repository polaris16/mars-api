"""[新增] 企业权益、领取和预约的接口请求。"""

from typing import Annotated, Generic, Literal, TypeVar
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_serializer,
    field_validator,
    model_validator,
)

from app.core.display_icons import resolve_display_icon
from app.schemas.auth import MAINLAND_MOBILE_DIGITS
from app.schemas.time_types import UtcDateTime, utc_json_fields

Id = Annotated[int, Field(gt=0, le=2**63 - 1)]
PositiveCount = Annotated[int, Field(gt=0, le=2**31 - 1)]
OrderIndex = Annotated[int, Field(ge=0, le=2**31 - 1)]
Code = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,49}$")]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Ref = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
# 内容寻址的受控文档，既可在本地 Mock 存储，也可在私有对象存储预置。
DocumentRef = Annotated[str, StringConstraints(pattern=r"^benefits/documents/[a-f0-9]{64}\.txt$")]
Phone = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^\+?[0-9]{7,15}$")]
# [新增] 权益领用对应用户登录手机号，发放时兼容已有的中国区号写法。
RecipientMobile = Annotated[
    str, StringConstraints(strip_whitespace=True, pattern=rf"^(?:\+?86)?{MAINLAND_MOBILE_DIGITS}$")
]
ShortReason = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,49}$")]
EnterpriseRole = Literal["admin", "issuer", "support"]
StaffRole = Literal["admin", "ops", "dispatcher", "provider", "identity_reviewer"]
OrderStatus = Literal["requested", "reserved", "in_progress", "completed", "cancelled", "failed"]
GrantStatus = Literal["issued", "claimed", "voided", "expired"]
OrderAction = Literal["confirm_booking", "reschedule", "start", "complete", "cancel", "fail"]
# 运营目录按各资源的公开字段接受显式排序。
BenefitServiceSort = Literal["default", "code_asc", "code_desc"]
BenefitVersionSort = Literal["default", "version_asc", "version_desc"]
BenefitPackageSort = Literal["default", "title_asc", "title_desc"]
# 对普通业务列表公开各自可排序的字段。
BenefitNameSort = Literal["default", "name_asc", "name_desc"]
BenefitPlanSort = Literal["default", "title_asc", "title_desc"]
# [新增] 权益计划可按企业聚合，默认兼容原有计划列表。
BenefitPlanGrouping = Literal["plan", "enterprise"]
BenefitStaffSort = Literal["default", "role_asc", "role_desc"]
BenefitPurchaseSort = Literal["default", "created_at_asc", "created_at_desc"]
BenefitInvitationSort = Literal["default", "expires_at_asc", "expires_at_desc"]
# 未预约的服务单在按预约时间查询时置尾。
BenefitOrderSort = Literal[
    "default",
    "created_at_asc",
    "created_at_desc",
    "scheduled_start_at_asc",
    "scheduled_start_at_desc",
]


class BenefitInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, hide_input_in_errors=True)


class EnterpriseCreate(BenefitInput):
    code: Code
    display_name: Name
    icon_url: Ref | None = None
    admin_user_id: Id


class EnterprisePatch(BenefitInput):
    display_name: Name | None = None
    icon_url: Ref | None = None
    status: Literal["active", "suspended"] | None = None


class MemberPatch(BenefitInput):
    role: EnterpriseRole | None = None
    status: Literal["active", "disabled"] | None = None
    work_display_name: Name | None = None
    work_title: Name | None = None
    work_phone: Phone | None = None


class MemberCreate(MemberPatch):
    user_id: Id
    role: EnterpriseRole
    status: Literal["active", "disabled"] = "active"


class StaffReplace(BenefitInput):
    roles: set[StaffRole]


class ServiceCreate(BenefitInput):
    code: Code


class ServicePatch(BenefitInput):
    status: Literal["active", "disabled"]


class ServiceVersionInput(BenefitInput):
    name: Name
    summary: Annotated[str, StringConstraints(max_length=300)] | None = None
    description_ref: DocumentRef
    terms_ref: DocumentRef
    delivery_terms: Annotated[str, StringConstraints(min_length=1, max_length=5000)]
    fulfillment_mode: Literal["online", "appointment"]
    online_handler: Literal["product_experience"] | None = None
    online_duration_minutes: PositiveCount | None = None
    offline_duration_minutes: PositiveCount | None = None
    appointment_handler: Literal["youth_partner"] | None = None

    @model_validator(mode="after")
    def validate_online_handler(self):
        if self.online_handler is not None and self.fulfillment_mode != "online":
            raise ValueError("线上履约处理器仅适用于线上服务")
        if self.appointment_handler and (
            self.fulfillment_mode != "appointment" or not self.offline_duration_minutes
        ):
            raise ValueError("青年伙伴预约须指定线下服务时长")
        return self


class PackageItemInput(BenefitInput):
    service_version_id: Id
    quota_per_unit: PositiveCount
    icon_key: Ref | None = None
    sort_order: OrderIndex = 0

    @field_validator("icon_key")
    @classmethod
    def validate_icon_key(cls, value: str | None) -> str | None:
        return resolve_display_icon(value) if value is not None else None


class PackageInput(BenefitInput):
    title: Name
    description: Annotated[str, StringConstraints(max_length=5000)] | None = None
    icon_url: Ref | None = None
    items: list[PackageItemInput] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def unique_items(self):
        if len({item.service_version_id for item in self.items}) != len(self.items):
            raise ValueError("同一计划版本中的服务版本不能重复")
        return self


class PackageCreate(PackageInput):
    package_code: Code


class PurchaseDraft(BenefitInput):
    enterprise_id: Id
    package_id: Id
    purchase_reference: Name
    purchase_contract_ref: DocumentRef | None = None
    purchased_units: PositiveCount
    paid_amount_minor: Id
    currency: Literal["CNY"] = "CNY"
    issue_until: AwareDatetime
    claim_until: AwareDatetime
    service_valid_from: AwareDatetime
    service_valid_until: AwareDatetime
    display_timezone: Annotated[str, StringConstraints(min_length=1, max_length=64)] = (
        "Asia/Shanghai"
    )

    @model_validator(mode="after")
    def valid_windows(self):
        if not (
            self.issue_until <= self.claim_until <= self.service_valid_until
            and self.service_valid_from < self.service_valid_until
        ):
            raise ValueError("发放、领取或服务有效期不符合顺序")
        try:
            ZoneInfo(self.display_timezone)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError("展示时区无效") from exc
        return self


class PurchaseActivate(BenefitInput):
    paid_at: AwareDatetime


class IssueItem(BenefitInput):
    # [删除-旧] recipient_phone: Phone
    recipient_phone: RecipientMobile
    claim_expires_at: AwareDatetime | None = None


class IssueBatch(BenefitInput):
    items: list[IssueItem] = Field(min_length=1, max_length=100)


class GrantVoid(BenefitInput):
    reason: Annotated[str, StringConstraints(min_length=1, max_length=200)]


class ClaimInput(BenefitInput):
    grant_id: Id | None = None
    code: Annotated[str, StringConstraints(min_length=1, max_length=128)] | None = None

    @model_validator(mode="after")
    def one_credential(self):
        if (self.grant_id is None) == (self.code is None):
            raise ValueError("请提供一个待领取 ID 或权益码")
        return self


class ContactReplace(BenefitInput):
    member_ids: list[Id] = Field(max_length=100)

    @model_validator(mode="after")
    def unique_members(self):
        if len(set(self.member_ids)) != len(self.member_ids):
            raise ValueError("联系人不能重复")
        return self


class OrderCreate(BenefitInput):
    memory_session_id: Id | None = None
    preferred_start_at: AwareDatetime | None = None
    preferred_end_at: AwareDatetime | None = None
    contact_phone: Phone | None = None
    address: Annotated[str, StringConstraints(min_length=1, max_length=300)] | None = None

    @model_validator(mode="after")
    def valid_preference(self):
        start, end = self.preferred_start_at, self.preferred_end_at
        if (start is None) != (end is None) or (start is not None and end <= start):
            raise ValueError("期望时段需成对填写且结束时间晚于开始时间")
        return self


class OrderCancel(BenefitInput):
    expected_version: PositiveCount
    reason: ShortReason


class OrderActionInput(BenefitInput):
    expected_version: PositiveCount
    action: OrderAction
    assignee_user_id: Id | None = None
    scheduled_start_at: AwareDatetime | None = None
    scheduled_end_at: AwareDatetime | None = None
    result_ref: (
        Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._/-]{0,199}$")] | None
    ) = None
    reason: ShortReason | None = None

    @model_validator(mode="after")
    def action_fields(self):
        booking = (self.assignee_user_id, self.scheduled_start_at, self.scheduled_end_at)
        if self.action in {"confirm_booking", "reschedule"}:
            if any(value is None for value in booking) or booking[2] <= booking[1]:
                raise ValueError("需指定履约人和有效预约时段")
        elif any(value is not None for value in booking):
            raise ValueError("此操作不接受预约字段")
        if (self.action == "complete") != (self.result_ref is not None):
            raise ValueError("完成服务时须填写履约记录引用")
        if (self.action in {"cancel", "fail"}) != (self.reason is not None):
            raise ValueError("取消或失败时须填写原因码")
        return self


T = TypeVar("T")


class BenefitPage(BaseModel, Generic[T]):
    items: list[T]
    page: int
    page_size: int
    total: int


class EnterpriseSummary(BaseModel):
    id: int = Field(serialization_alias="enterprise_id")
    code: str
    display_name: str
    icon_url: str | None
    status: str


class MyEnterpriseView(EnterpriseSummary):
    role: EnterpriseRole


class BenefitEnterpriseView(EnterpriseSummary):
    plan_count: int
    card_count: int
    status_counts: dict[str, int]


class BenefitContactView(BaseModel):
    id: int = Field(serialization_alias="enterprise_member_id")
    work_display_name: str | None
    work_title: str | None
    work_phone: str


# [新增] 运营和企业权益的响应，显式区分业务主键及关联 ID。
class EnterpriseMemberView(BenefitContactView):
    enterprise_id: int
    user_id: int
    role: EnterpriseRole
    status: str
    work_phone: str | None


class BenefitStaffView(BaseModel):
    id: int = Field(serialization_alias="benefit_staff_id")
    user_id: int
    role: StaffRole
    status: str


class BenefitStaffRolesView(BaseModel):
    user_id: int
    roles: list[StaffRole]


class BenefitServiceVersionView(BaseModel):
    id: int = Field(serialization_alias="service_version_id")
    service_id: int
    version_no: int
    name: str
    summary: str | None
    description_ref: str
    terms_ref: str
    delivery_terms: str
    fulfillment_mode: str
    online_handler: str | None
    online_duration_minutes: int | None
    offline_duration_minutes: int | None
    appointment_handler: str | None
    status: str
    published_at: UtcDateTime | None


class BenefitServiceView(BaseModel):
    id: int = Field(serialization_alias="service_id")
    code: str
    status: str
    latest_version: BenefitServiceVersionView | None


class BenefitPackageItemView(BaseModel):
    id: int = Field(serialization_alias="package_item_id")
    service_version_id: int
    quota_per_unit: int
    icon_key: str | None
    sort_order: int


class BenefitPackageView(BaseModel):
    id: int = Field(serialization_alias="package_id")
    package_code: str
    version_no: int
    title: str
    description: str | None
    icon_url: str | None
    status: str
    published_at: UtcDateTime | None
    items: list[BenefitPackageItemView]


class BenefitPurchaseView(BaseModel):
    id: int = Field(serialization_alias="purchase_batch_id")
    enterprise_id: int
    package_id: int
    purchase_reference: str
    purchased_units: int
    currency: str
    status: str
    activated_at: UtcDateTime | None
    closed_at: UtcDateTime | None
    issue_until: UtcDateTime
    claim_until: UtcDateTime
    service_valid_from: UtcDateTime
    service_valid_until: UtcDateTime
    display_timezone: str
    available_units: int
    pending_units: int
    claimed_units: int


class BenefitPurchasePrivateView(BenefitPurchaseView):
    paid_at: UtcDateTime | None
    paid_amount_minor: int
    purchase_contract_ref: str | None


class BenefitPurchaseDetailView(BenefitPurchaseView):
    contacts: list[BenefitContactView]


class BenefitPurchasePrivateDetailView(BenefitPurchasePrivateView):
    contacts: list[BenefitContactView]


class BenefitPurchaseContactsView(BaseModel):
    items: list[BenefitContactView]


class BenefitPurchaseContractView(BaseModel):
    purchase_batch_id: int
    content: str


class BenefitGrantStatusView(BaseModel):
    grant_id: int
    status: GrantStatus


class BenefitIssuedGrantView(BenefitGrantStatusView):
    phone_mask: str
    claim_expires_at: UtcDateTime


class BenefitVersionDocumentView(BaseModel):
    service_version_id: int
    document_type: Literal["description", "terms"]
    content: str


class BenefitCardView(BaseModel):
    available_balance_id: int | None
    service_code: str
    service_version_id: int
    icon_key: str | None
    name: str
    summary: str | None
    description_ref: str
    terms_ref: str
    fulfillment_mode: Literal["online", "appointment"]
    online_handler: Literal["product_experience"] | None = None
    online_duration_minutes: int | None = None
    offline_duration_minutes: int | None = None
    appointment_handler: str | None = None
    valid_from: UtcDateTime
    valid_until: UtcDateTime
    display_timezone: str
    granted_count: int
    reserved_count: int
    used_count: int
    remaining_count: int
    status: Literal["not_started", "expired", "exhausted", "reserved_only", "available"]


class BenefitGrantCardView(BenefitCardView):
    balance_id: int


class BenefitPlanCardView(BenefitCardView):
    sort_order: int


class BenefitGrantView(BaseModel):
    grant_id: int
    plan_name: str
    package_id: int
    enterprise: EnterpriseSummary
    claimed_at: UtcDateTime
    valid_from: UtcDateTime
    valid_until: UtcDateTime
    display_timezone: str
    contacts: list[BenefitContactView]
    cards: list[BenefitGrantCardView]


# [删除-旧] class BenefitPlanView(BaseModel):
#     enterprise: EnterpriseSummary
class BenefitPlanPackageView(BaseModel):
    package_id: int
    plan_name: str
    icon_url: str | None
    grant_ids: list[int]
    cards: list[BenefitPlanCardView]
    contacts: list[BenefitContactView]


class BenefitPlanView(BenefitPlanPackageView):
    enterprise: EnterpriseSummary


class BenefitPlansByEnterpriseView(BaseModel):
    enterprise: EnterpriseSummary
    card_count: int
    packages: list[BenefitPlanPackageView]


class BenefitInvitationItem(BaseModel):
    service_version_id: int
    quota_per_unit: int
    icon_key: str | None


class BenefitInvitationView(BaseModel):
    grant_id: int
    enterprise: EnterpriseSummary
    plan_name: str
    claim_expires_at: UtcDateTime
    items: list[BenefitInvitationItem]


class BenefitIssuedItem(BaseModel):
    grant_id: int
    code: str | None
    status: GrantStatus
    claim_expires_at: UtcDateTime


class BenefitIssueView(BaseModel):
    issue_request_id: int
    items: list[BenefitIssuedItem]


class BenefitOrderView(BaseModel):
    id: int = Field(serialization_alias="order_id")
    balance_id: int
    enterprise_name: str = Field(description="该服务单权益来源企业的展示名称")
    benefit_name: str = Field(description="领取时绑定的服务版本名称，与权益卡片 name 一致")
    booking_request_id: int | None = None
    status: OrderStatus
    version: int
    memory_session_id: int | None
    assignee_user_id: int | None
    scheduled_start_at: UtcDateTime | None
    scheduled_end_at: UtcDateTime | None
    reserved_at: UtcDateTime | None
    started_at: UtcDateTime | None
    finished_at: UtcDateTime | None
    result_ref: str | None
    terminal_reason: str | None
    created_at: UtcDateTime
    request_data: dict
    remaining_count: int
    contact: dict[str, str] | None = None
    booking_status: str | None = None
    booking: str | None = None
    confirm_by: UtcDateTime | None = None
    confirmed_at: UtcDateTime | None = None
    checked_in_at: UtcDateTime | None = None
    service_duration_seconds: int | None = None
    location: dict | None = None
    reason_text: str | None = None
    available_actions: list[str] | None = None
    rating: dict | None = None
    reserved_count: int | None = None
    used_count: int | None = None

    @field_serializer("request_data", when_used="json")
    def serialize_request_data(self, value: dict) -> dict:
        result = utc_json_fields(value, "preferred_start_at", "preferred_end_at")
        if isinstance(result.get("location_change"), dict):
            result["location_change"] = utc_json_fields(
                result["location_change"], "previous_starts_at", "previous_ends_at", "changed_at"
            )
        return result

    @field_serializer("rating", when_used="json")
    def serialize_rating(self, value: dict | None) -> dict | None:
        return utc_json_fields(value, "created_at") if value is not None else None


class BenefitEventView(BaseModel):
    id: int = Field(serialization_alias="event_id")
    order_version: int
    action: str
    from_status: OrderStatus | None
    to_status: OrderStatus
    reserved_delta: int
    used_delta: int
    event_data: dict

    @field_serializer("event_data", when_used="json")
    def serialize_event_data(self, value: dict) -> dict:
        result = utc_json_fields(
            value, "scheduled_start_at", "scheduled_end_at", "previous_starts_at", "previous_ends_at"
        )
        for key in ("previous", "current"):
            if isinstance(result.get(key), dict):
                result[key] = utc_json_fields(result[key], "scheduled_start_at", "scheduled_end_at")
        return result


class BenefitActionView(BaseModel):
    order: BenefitOrderView
    event: BenefitEventView
