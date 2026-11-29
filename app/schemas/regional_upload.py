"""[新增] 多地域故事直传请求与响应。"""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.schemas.attachment_upload import (
    AttachmentAlreadyBound,
    AttachmentCompleteBatch,
    AttachmentCompleteItem,
    AttachmentItemFailed,
    AttachmentUploadBatch,
    AttachmentUploadDuplicate,
    AttachmentUploadReused,
)
from app.schemas.memory import Sha256, UploadCompleteRequest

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
    expiration: datetime = Field(alias="Expiration")
    required_headers: dict[str, str]


class RegionalUploadRequired(BaseModel):
    status: Literal["upload_required"]
    client_file_id: UUID
    asset_id: int
    provider: str
    region: str
    bucket: str
    object_key: str
    expires_at: datetime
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
