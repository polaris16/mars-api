"""[新增] 家人点题请求与卡片响应。"""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator, computed_field

from app.schemas.attachment_upload import AttachmentUploadItem
from app.schemas.memory import PG_BIGINT_MAX
from app.schemas.memory_interview import InterviewJobView
from app.schemas.regional_upload import Region, UploadReceipt

Id = Annotated[int, Field(gt=0, le=PG_BIGINT_MAX)]
# [删除-旧] RecordingStatus = Literal["not_started", "in_progress", "recorded"]
RecordingStatus = Literal["not_started", "in_progress", "recorded", "completed"]
PromptStatus = Literal["draft", "sent", "withdrawn"]
# [新增] 点题支持按创建或发送时间排序。
FamilyPromptSort = Literal[
    "default", "created_at_asc", "created_at_desc", "sent_at_asc", "sent_at_desc"
]


class PermissionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sender_user_id: Id


class FamilyPromptCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    permission_id: Id
    client_prompt_id: UUID
    title: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True, min_length=1, max_length=100, pattern=r"^[^\x00]+$"
        ),
    ]
    message: (
        Annotated[
            str, StringConstraints(strip_whitespace=True, max_length=500, pattern=r"^[^\x00]*$")
        ]
        | None
    ) = None


class FamilyPromptUpload(AttachmentUploadItem):
    media_type: Literal["image", "video"]
    content_type: Literal["image/jpeg", "image/jpg", "image/png", "video/mp4"]
    preferred_region: Region | None = None

    @model_validator(mode="after")
    def check_type(self):
        if not self.content_type.startswith(f"{self.media_type}/"):
            raise ValueError("文件类型与 Content-Type 不匹配")
        return self


class FamilyPromptComplete(UploadReceipt):
    model_config = ConfigDict(extra="forbid")
    asset_id: Id
    client_file_id: UUID


class PromptPerson(BaseModel):
    id: int
    display_name: str | None
    avatar_url: str | None

    @computed_field
    @property
    def user_id(self) -> int:
        return self.id


class PermissionView(BaseModel):
    id: int
    recipient: PromptPerson
    sender: PromptPerson
    status: Literal["active", "inactive", "revoked"]

    @computed_field
    @property
    def permission_id(self) -> int:
        return self.id


class PromptMedia(BaseModel):
    type: Literal["image", "video"]
    preview_url: str | None = None
    download_url: str | None = None
    url_expires_at: datetime | None = None


class PromptView(BaseModel):
    topic_id: int
    media_count: int
    id: int
    title: str
    message: str | None
    status: PromptStatus
    sender: PromptPerson
    sent_at: datetime | None
    media: PromptMedia | None = None
    recording_status: RecordingStatus | None = None
    session_id: int | None = None
    completed_at: datetime | None = None

    @computed_field
    @property
    def family_prompt_id(self) -> int:
        return self.id


class PromptStartView(BaseModel):
    session_id: int
    recording_status: RecordingStatus


# [新增] AI 追问状态独立于点题是否完成。
class PromptInterviewView(BaseModel):
    status: Literal[
        "not_started", "not_requested", "no_eligible_recording", "disabled",
        "queued", "processing", "question_ready", "no_question", "failed", "cancelled",
    ]
    can_retry: bool
    error_code: str | None = None
    job: InterviewJobView | None = None


class PromptCompletedView(BaseModel):
    id: int
    recording_status: Literal["completed"]
    completed_at: datetime
    story_share_revoked_at: datetime | None
    # [新增] 老版本完成响应省略这些字段。
    interview_job_id: int | None = None
    interview_error_code: str | None = None
    interview: PromptInterviewView | None = None

    @computed_field
    @property
    def family_prompt_id(self) -> int:
        return self.id


class SharedRecordingView(BaseModel):
    id: int
    sequence_no: int
    transcript: str | None
    audio_url: str
    duration_ms: int | None
    url_expires_at: datetime

    @computed_field
    @property
    def fragment_id(self) -> int:
        return self.id


class PromptStoryView(BaseModel):
    id: int
    title: str
    completed_at: datetime
    fragments: list[SharedRecordingView]

    @computed_field
    @property
    def family_prompt_id(self) -> int:
        return self.id


class PromptMediaCompleteView(BaseModel):
    asset_id: int
    status: Literal["bound", "superseded"]
