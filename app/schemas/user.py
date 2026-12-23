"""t_user 查询响应。"""

from datetime import date

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.time_types import UtcDateTime


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int = Field(serialization_alias="user_id")
    username: str
    display_name: str | None
    phone: str
    sex: int | None
    birth_date: date | None
    tags: list[str] | None
    user_role: int | None
    created_by: int | None
    created_at: UtcDateTime
    updated_by: int | None
    updated_at: UtcDateTime
    is_del: bool
