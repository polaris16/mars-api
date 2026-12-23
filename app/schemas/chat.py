"""[新增] 站内会话、消息翻页与已读契约。"""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field, StrictBool, StringConstraints, model_validator

from app.schemas.benefits import BenefitInput, Id
from app.schemas.time_types import UtcDateTime


Seq = Annotated[int, Field(ge=0, le=2**63 - 1)]
TextBody = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=2000, pattern=r"^[^\x00]+$"),
]


class FriendConversationInput(BenefitInput):
    contact_user_id: Id


class ConversationOpened(BaseModel):
    conversation_id: int


class TextMessageInput(BenefitInput):
    type: Literal["text"]
    client_message_id: UUID
    text: TextBody


class PartnerCardInput(BenefitInput):
    type: Literal["partner_card"]
    client_message_id: UUID
    partner_id: Id


# [删除-旧] SendMessageInput = Annotated[TextMessageInput | PartnerCardInput, Field(discriminator="type")]
class WishAchievementCardInput(BenefitInput):
    type: Literal["wish_achievement_card"]
    client_message_id: UUID
    achievement_id: Id | None = None
    source_share_id: Id | None = None
    include_photos: StrictBool = True

    @model_validator(mode="after")
    def one_card_source(self):
        if (self.achievement_id is None) == (self.source_share_id is None):
            raise ValueError("请提供本人卡片 ID 或转发来源 ID")
        return self


SendMessageInput = Annotated[
    TextMessageInput | PartnerCardInput | WishAchievementCardInput, Field(discriminator="type"),
]


class PartnerCardView(BaseModel):
    is_available: bool
    partner_id: int | None = None
    display_name: str | None = None


class WishAchievementCardPreview(BaseModel):
    is_available: bool
    share_id: int | None = None
    title: str | None = None
    include_photos: bool = False


class ChatMessageView(BaseModel):
    id: int = Field(serialization_alias="message_id")
    sequence_no: int
    type: Literal["text", "partner_card", "wish_achievement_card"]
    sender_user_id: int
    client_message_id: UUID
    created_at: UtcDateTime
    text: str | None = None
    partner_card: PartnerCardView | None = None
    wish_achievement_card: WishAchievementCardPreview | None = None


class MessagePage(BaseModel):
    items: list[ChatMessageView]
    has_more: bool
    can_send: bool


class ConversationPeer(BaseModel):
    id: int = Field(serialization_alias="user_id")
    display_name: str | None = None
    avatar_url: str | None = None


class ConversationView(BaseModel):
    conversation_id: int
    kind: Literal["friend"]
    peer: ConversationPeer
    last_message: ChatMessageView | None
    last_message_at: UtcDateTime
    last_read_seq: int
    unread_count: int
    can_send: bool


class ConversationPage(BaseModel):
    items: list[ConversationView]
    next_cursor: str | None


class ReadPositionInput(BenefitInput):
    read_through_seq: Seq


class ReadPositionView(BaseModel):
    last_read_seq: int
    unread_count: int
