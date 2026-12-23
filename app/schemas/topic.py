"""推荐话题接口的响应模型。"""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, Field, StrictBool, field_validator, model_validator

from app.schemas.attachment_upload import AttachmentItemFailed, AttachmentUploadItem
from app.schemas.memory import PG_BIGINT_MAX
from app.schemas.memory_processing import NarrationInput
from app.schemas.regional_upload import (
    Region, RegionalSourceComplete, RegionalSourceResponse, RegionalSourceUpload, UploadReceipt,
)
from app.schemas.time_types import UtcDateTime

TopicMode = Literal["recommended", "catalog", "home"]
TopicSource = Literal["all", "system", "family_prompt", "ai_follow_up"]
TopicKind = Literal["system_popular", "system_personal", "family_prompt", "ai_follow_up"]

# 推荐排序只调整兴趣组和通用组各自的内部顺序。
TopicRecommendationSort = Literal[
    "default", "participant_count_asc", "participant_count_desc", "title_asc", "title_desc"
]


class TopicCardResponse(BaseModel):
    """首页话题卡片及进入对话所需的信息。"""

    id: int = Field(serialization_alias="topic_id")
    session_id: int | None = None
    title: str
    # [删除-旧] icon_key: str
    # [删除-旧] icon_url_expires_at: datetime | None = None
    # 只有家人点题的照片或视频提供封面。
    # [删除-旧] thumbnail_url: str | None = None
    # [删除-旧] thumbnail_url_expires_at: datetime | None = None
    media_url: str | None = None
    media_url_expires_at: UtcDateTime | None = None
    preview_url: str | None = None
    preview_url_expires_at: UtcDateTime | None = None
    summary: str
    prompt: str
    category: str
    life_stage: str | None
    participant_count: int
    recommendation_source: Literal["interest", "general"] | None = None
    source_kind: TopicKind = "system_popular"
    media_count: int = 0
    family_prompt_id: int | None = None
    interview_question_id: int | None = None


# [新增] 当前用户对一个具体话题的标记。
class TopicNotInterestedResponse(BaseModel):
    topic_id: int
    not_interested_at: UtcDateTime | None


class TopicRecommendationResponse(BaseModel):
    """推荐话题分页结果。"""

    items: list[TopicCardResponse]
    page: int
    page_size: int
    total: int


class TopicHomeMedia(BaseModel):
    media_type: Literal["image", "video"]
    url: str | None
    url_expires_at: UtcDateTime | None
    preview_url: str | None
    preview_url_expires_at: UtcDateTime | None


class TopicHomeCard(TopicCardResponse):
    home_group: Literal["recorded", "pending", "interest", "popular"]
    last_recorded_at: UtcDateTime | None
    from_user_id: int | None
    from_user_name: str | None
    topic_status: str | None
    can_record: bool
    media: TopicHomeMedia | None


class TopicHomeResponse(TopicRecommendationResponse):
    items: list[TopicHomeCard]


class TopicMediaView(BaseModel):
    asset_id: int
    media_type: Literal["image", "video", "audio"]
    content_type: str
    url: str
    url_expires_at: UtcDateTime
    duration_ms: int | None = None
    width_px: int | None = None
    height_px: int | None = None


class TopicDetail(TopicCardResponse):
    media_version: int
    media: list[TopicMediaView]


# [新增] 三类话题使用同一录音会话响应。
class TopicRecordingView(BaseModel):
    session_id: int


# [新增] 话题直传只收录音，确认时同时接收片段元数据。
class TopicRecordingUpload(RegionalSourceUpload):
    purpose: Literal["recording"] = "recording"
    media_type: Literal["audio"] = "audio"


class TopicRecordingComplete(RegionalSourceComplete, NarrationInput):
    recorded_at: AwareDatetime | None = None
    is_private: StrictBool = False
    allow_external_processing: StrictBool = False
    allow_external_wish_analysis: StrictBool = False


TopicAssetId = Annotated[int, Field(gt=0, le=PG_BIGINT_MAX)]


class TopicMediaReplace(BaseModel):
    media_asset_ids: list[TopicAssetId] = Field(max_length=9)
    expected_version: int = Field(ge=0, le=2**31 - 1)

    @model_validator(mode="after")
    def unique_media(self):
        if len(set(self.media_asset_ids)) != len(self.media_asset_ids):
            raise ValueError("话题媒体 ID 不能重复")
        return self


class TopicMediaListView(BaseModel):
    media_asset_ids: list[int]
    media_version: int


class TopicUploadItem(AttachmentUploadItem):
    preferred_region: Region | None = None


def _unique_file_ids(items):
    if len({item.client_file_id for item in items}) != len(items):
        raise ValueError("同一批次的 client_file_id 必须唯一")
    return items


class TopicUploadBatch(BaseModel):
    items: list[TopicUploadItem] = Field(min_length=1, max_length=9)

    _unique_items = field_validator("items")(_unique_file_ids)


class TopicUploadBatchView(BaseModel):
    items: list[RegionalSourceResponse | AttachmentItemFailed]


class TopicCompleteItem(UploadReceipt):
    asset_id: TopicAssetId
    client_file_id: UUID


class TopicCompleteBatch(BaseModel):
    items: list[TopicCompleteItem] = Field(min_length=1, max_length=9)

    _unique_items = field_validator("items")(_unique_file_ids)


class TopicCompleteItemView(BaseModel):
    asset_id: int
    client_file_id: UUID
    status: Literal["uploaded"] = "uploaded"


class TopicCompleteBatchView(BaseModel):
    items: list[TopicCompleteItemView | AttachmentItemFailed]
