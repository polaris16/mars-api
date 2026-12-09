"""认证接口请求与响应模型。"""

from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, computed_field

# [新增] App 当前仅支持中国大陆手机号登录，后端按同一规则校验。
MAINLAND_MOBILE_DIGITS = r"1[3-9][0-9]{9}"
MainlandMobile = Annotated[
    str,
    StringConstraints(pattern=rf"^{MAINLAND_MOBILE_DIGITS}$"),
    Field(description="中国大陆 11 位手机号码，不含区号"),
]


class LoginUserResponse(BaseModel):
    """登录成功后返回给客户端的最小用户展示信息。"""

    # 允许从 SQLAlchemy ORM 用户对象读取响应字段。
    model_config = ConfigDict(from_attributes=True)

    id: int
    display_name: str | None
    avatar_url: str | None

    @computed_field
    @property
    def user_id(self) -> int:
        return self.id


class LoginRequest(BaseModel):
    # [删除-旧] phone: str = Field(min_length=1, max_length=20)
    phone: MainlandMobile
    # 开发阶段使用固定验证码，正式接短信后沿用此字段。
    code: str = Field(min_length=6, max_length=6)


# 模拟发送验证码请求。
class SendCodeRequest(BaseModel):
    # [删除-旧] phone: str = Field(min_length=1, max_length=20)
    phone: MainlandMobile


class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_at: datetime
    is_new_user: bool
    onboarding_completed: bool
    user: LoginUserResponse


class MessageResponse(BaseModel):
    message: str


# 模拟发送验证码响应。
class SendCodeResponse(BaseModel):
    message: str
    expires_in: int
