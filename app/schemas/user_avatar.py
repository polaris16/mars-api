"""[新增] 普通用户头像直传契约。"""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from app.schemas.memory import PG_BIGINT_MAX, Sha256
from app.schemas.regional_upload import Region, UploadReceipt

MAX_AVATAR_BYTES = 5 * 1024 * 1024


class AvatarUpload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_file_id: UUID
    filename: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True, min_length=1, max_length=255, pattern=r"^[^\x00]+$"
        ),
    ]
    content_type: Literal["image/jpeg", "image/png"]
    size_bytes: int = Field(gt=0, le=MAX_AVATAR_BYTES)
    sha256: Sha256 | None = None
    preferred_region: Region | None = None

    @field_validator("content_type", mode="before")
    @classmethod
    def normalize_jpeg(cls, value):
        return "image/jpeg" if value == "image/jpg" else value


class AvatarComplete(UploadReceipt):
    model_config = ConfigDict(extra="forbid")

    asset_id: int = Field(gt=0, le=PG_BIGINT_MAX)
    client_file_id: UUID


class AvatarCompleteView(BaseModel):
    asset_id: int
    status: Literal["bound", "superseded"]
    avatar_url: str | None
