"""[新增] 心愿、接收标记和照片成果卡接口数据。"""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, StrictBool, model_validator

from app.schemas.benefits import BenefitInput, Id
from app.schemas.memory import Sha256
from app.schemas.regional_upload import Region, UploadReceipt
from app.schemas.time_types import UtcDateTime

WishStatus = Literal["pending", "valid", "invalid", "fulfilled"]
WishSort = Literal["default", "recent_desc", "id_desc"]
AchievementKind = Literal["fulfilled", "milestone"]


class WishJobInput(BenefitInput):
    allow_external_wish_analysis: StrictBool = False


class WishJobView(BaseModel):
    status: str
    job_id: int | None = None
    outcome: str | None = None
    error_code: str | None = None
    attempt_count: int | None = None


class WishSettingInput(BenefitInput):
    enabled: StrictBool


class WishSettingView(BaseModel):
    contact_user_id: int
    enabled: bool
    created_at: UtcDateTime | None = None


class WishFeedbackInput(BenefitInput):
    status: Literal["valid", "invalid"]


class WishFulfillInput(BenefitInput):
    note: str | None = Field(default=None, max_length=500)


class WishFulfilledView(BaseModel):
    status: Literal["fulfilled"] = "fulfilled"
    fulfilled_at: UtcDateTime
    achievement_id: int | None = None


class WishActorView(BaseModel):
    id: int = Field(serialization_alias="user_id")
    display_name: str | None = None
    avatar_url: str | None = None


class WishCardView(BaseModel):
    id: int = Field(serialization_alias="wish_id")
    title: str | None
    summary: str | None
    strength: int
    expression_count: int
    last_expressed_at: UtcDateTime | None
    status: Literal["active", "archived", "pending", "valid", "invalid", "fulfilled"]
    owner: WishActorView | None = None
    review_outdated: bool = False
    fulfilled_at: UtcDateTime | None = None
    note: str | None = None
    fulfilled_by_user_id: int | None = None


class WishEvidenceView(BaseModel):
    id: int = Field(serialization_alias="evidence_id")
    fragment_id: int
    session_id: int
    source_revision_id: int
    draft_version_id: int
    source_quote: str
    source_start_offset: int
    source_end_offset: int
    draft_ranges: list[dict]
    audio_ranges: list[dict]
    expression_weight: int
    confidence: float
    expressed_at: UtcDateTime
    recognized_at: UtcDateTime
    is_private: bool


class WishPhotoUpload(BenefitInput):
    client_file_id: UUID
    filename: str = Field(min_length=1, max_length=255, pattern=r"^[^\x00\r\n]+$")
    content_type: Literal["image/jpeg", "image/png"]
    size_bytes: int = Field(gt=0, le=2**63 - 1)
    sha256: Sha256 | None = None


class WishPhotoUploadBatch(BenefitInput):
    items: list[WishPhotoUpload] = Field(min_length=1, max_length=9)
    preferred_region: Region | None = None

    @model_validator(mode="after")
    def distinct_ids(self):
        if len({item.client_file_id for item in self.items}) != len(self.items):
            raise ValueError("照片上传标识不可重复")
        return self


class WishPhotoComplete(UploadReceipt, BenefitInput):
    client_file_id: UUID


class WishPhotoConfirmed(BaseModel):
    asset_id: int
    status: Literal["uploaded", "attached"]


class WishPhotosPublish(BenefitInput):
    asset_ids: list[Id] = Field(min_length=1, max_length=9)

    @model_validator(mode="after")
    def distinct_ids(self):
        if len(set(self.asset_ids)) != len(self.asset_ids):
            raise ValueError("照片素材不可重复")
        return self


class WishPhotoView(BaseModel):
    position: int
    download_url: str | None
    url_expires_at: UtcDateTime | None


class AchievementView(BaseModel):
    id: int = Field(serialization_alias="achievement_id")
    kind: AchievementKind
    title: str
    body: str
    status: Literal["draft", "published"]
    created_at: UtcDateTime
    published_at: UtcDateTime | None
    milestone_count: int | None = None
    share_id: int | None = None
    photos: list[WishPhotoView] = Field(default_factory=list)
