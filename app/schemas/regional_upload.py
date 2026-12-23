"""[新增] 多地域故事直传请求与响应。"""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, StringConstraints, model_validator

from app.schemas.attachment_upload import (
    AttachmentAlreadyBound,
    AttachmentBound,
    AttachmentCompleteBatch,
    AttachmentCompleteItem,
    AttachmentDuplicateDecision,
    AttachmentItemFailed,
    AttachmentUploadBatch,
    AttachmentUploadDuplicate,
    AttachmentUploadItem,
    AttachmentUploadReused,
)
from app.schemas.memory import PG_BIGINT_MAX, Sha256, UploadCompleteRequest
from app.schemas.memory_processing import NarrationInput, TranscriptSegment
from app.schemas.time_types import UtcDateTime

Region = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_-]{0,49}$")]


class RegionalSourceUpload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_file_id: UUID
    purpose: Literal["recording", "source"]
    filename: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True, min_length=1, max_length=255, pattern=r"^[^\x00]+$"
        ),
    ]
    media_type: Literal["audio", "text", "video"]
    content_type: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True, min_length=1, max_length=100, pattern=r"^[^\x00\r\n]+$"
        ),
    ]
    size_bytes: int = Field(gt=0, le=2**63 - 1)
    sha256: Sha256 | None = None
    preferred_region: Region | None = None

    @model_validator(mode="after")
    def validate_source_purpose(self):
        if (self.purpose == "recording") != (self.media_type == "audio"):
            raise ValueError("录音使用 audio，其他来源使用 text 或 video")
        return self


class UploadReceipt(BaseModel):
    upload_url: str | None = Field(default=None, min_length=1, max_length=4096)
    etag: str | None = Field(default=None, min_length=1, max_length=255)
    version_id: str | None = Field(default=None, min_length=1, max_length=255)


class RegionalSourceComplete(UploadCompleteRequest, UploadReceipt):
    model_config = ConfigDict(extra="forbid")
    client_file_id: UUID


class RegionalAttachmentUploadBatch(AttachmentUploadBatch):
    preferred_region: Region | None = None


class RegionalAttachmentCompleteItem(AttachmentCompleteItem, UploadReceipt):
    pass


class RegionalAttachmentCompleteBatch(AttachmentCompleteBatch):
    items: list[RegionalAttachmentCompleteItem] = Field(min_length=1, max_length=9)


class SignedPut(BaseModel):
    type: Literal["presigned_put"] = "presigned_put"
    upload_url: str
    required_headers: dict[str, str]


class StsUpload(BaseModel):
    type: Literal["sts"]
    endpoint: str
    access_key_id: str = Field(alias="AccessKeyId")
    access_key_secret: str = Field(alias="AccessKeySecret")
    security_token: str = Field(alias="SecurityToken")
    expiration: UtcDateTime = Field(alias="Expiration")
    required_headers: dict[str, str]


class RegionalUploadRequired(BaseModel):
    status: Literal["upload_required"]
    client_file_id: UUID
    asset_id: int
    provider: str
    region: str
    bucket: str
    object_key: str
    expires_at: UtcDateTime
    authorization: Annotated[SignedPut | StsUpload, Field(discriminator="type")]


RegionalSourceResponse = Annotated[
    RegionalUploadRequired | AttachmentUploadReused, Field(discriminator="status")
]
RegionalAttachmentResult = Annotated[
    RegionalUploadRequired
    | AttachmentUploadReused
    | AttachmentUploadDuplicate
    | AttachmentAlreadyBound
    | AttachmentItemFailed,
    Field(discriminator="status"),
]


class RegionalAttachmentUploadResponse(BaseModel):
    items: list[RegionalAttachmentResult]


# [新增] 统一会话上传，每项用途独立，沿用既有批量校验。
class SessionAttachmentUpload(AttachmentUploadItem):
    purpose: Literal["attachment"]


SessionUploadItem = Annotated[
    RegionalSourceUpload | SessionAttachmentUpload, Field(discriminator="purpose")
]


class SessionMaterialUploadBatch(RegionalAttachmentUploadBatch):
    items: list[SessionUploadItem] = Field(min_length=1, max_length=9)


class SessionAttachmentComplete(RegionalAttachmentCompleteItem):
    purpose: Literal["attachment"]


class SessionSourceComplete(RegionalSourceComplete, NarrationInput):
    purpose: Literal["recording", "source"]
    asset_id: int = Field(gt=0, le=PG_BIGINT_MAX)
    recorded_at: AwareDatetime | None = None
    content_text: str | None = None
    transcript_raw: str | None = None
    transcript_segments: list[TranscriptSegment] = Field(default_factory=list, max_length=10_000)
    is_private: StrictBool = False
    allow_external_processing: StrictBool = False
    allow_external_wish_analysis: StrictBool = False


SessionCompleteItem = Annotated[
    SessionSourceComplete | SessionAttachmentComplete, Field(discriminator="purpose")
]


class SessionMaterialCompleteBatch(AttachmentCompleteBatch):
    items: list[SessionCompleteItem] = Field(min_length=1, max_length=9)

    @model_validator(mode="after")
    def validate_duplicate_choices(self):
        # 代表项必须在本批附件子集中，或引用前次已授权的附件。
        sources = {
            item.client_file_id for item in self.items if item.purpose != "attachment"
        }
        attachments = [item for item in self.items if item.purpose == "attachment"]
        if any(item.representative_client_file_id in sources for item in attachments):
            raise ValueError("原始素材不能作为附件重复项的代表")
        if attachments:
            RegionalAttachmentCompleteBatch(items=attachments, duplicate_mode=self.duplicate_mode)
        return self


class SessionSourceSaved(BaseModel):
    client_file_id: UUID
    status: Literal["saved"]
    asset_id: int
    fragment_id: int


class SessionMaterialCompleteResponse(BaseModel):
    items: list[
        Annotated[
            SessionSourceSaved | AttachmentBound | AttachmentDuplicateDecision | AttachmentItemFailed,
            Field(discriminator="status"),
        ]
    ]


# [新增] 统一入口将会话与话题放在批次顶层，文件项继续使用原契约。
UploadScopeId = Annotated[int, Field(gt=0, le=PG_BIGINT_MAX)]


class UnifiedMaterialUploadBatch(SessionMaterialUploadBatch):
    session_id: UploadScopeId | None = None
    topic_id: UploadScopeId | None = None

    @model_validator(mode="after")
    def validate_first_recording(self):
        if self.session_id is None and (len(self.items) != 1 or self.items[0].purpose != "recording"):
            raise ValueError("省略 session_id 时须提交一项原声录音")
        return self


class UnifiedMaterialCompleteBatch(SessionMaterialCompleteBatch):
    session_id: UploadScopeId
    topic_id: UploadScopeId | None = None


class UnifiedMaterialUploadResponse(RegionalAttachmentUploadResponse):
    session_id: int
    topic_id: int | None


class UnifiedMaterialCompleteResponse(SessionMaterialCompleteResponse):
    session_id: int
    topic_id: int | None


# [新增] 自由录音从路径和登录身份确定用途及会话。
class OtherRecordingUpload(RegionalSourceUpload):
    purpose: Literal["recording"] = "recording"
    media_type: Literal["audio"] = "audio"


class OtherRecordingComplete(SessionSourceComplete):
    purpose: Literal["recording"] = "recording"


class OtherRecordingUploadBatch(SessionMaterialUploadBatch):
    items: list[OtherRecordingUpload] = Field(min_length=1, max_length=9)


class OtherRecordingCompleteBatch(SessionMaterialCompleteBatch):
    items: list[OtherRecordingComplete] = Field(min_length=1, max_length=9)


# [新增] 新会话入口仅处理首段，后续素材通过会话接口上传。
class FreeRecordingUploadBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[OtherRecordingUpload] = Field(min_length=1, max_length=1)
    preferred_region: Region | None = None


class FreeRecordingCompleteBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[OtherRecordingComplete] = Field(min_length=1, max_length=1)


class FreeRecordingSaved(SessionSourceSaved):
    session_id: int


class FreeRecordingCompleteResponse(BaseModel):
    items: list[Annotated[FreeRecordingSaved | AttachmentItemFailed, Field(discriminator="status")]]
