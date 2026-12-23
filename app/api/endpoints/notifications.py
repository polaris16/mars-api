"""Authenticated in-app notification inbox."""

from typing import Annotated, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, field_serializer
from sqlalchemy import select

from app.api.dependencies import PaginateOnly
from app.api.endpoints.benefits import BenefitRoute, Context
from app.models import UserNotification
from app.schemas.benefits import BenefitPage
from app.services.benefit_common import missing, now_utc, paginate as paginate_rows, stamp
from app.schemas.time_types import UtcDateTime, utc_json_fields


router = APIRouter(
    prefix="/users/me/notifications",
    tags=["站内通知"],
    route_class=BenefitRoute,
)


class NotificationView(BaseModel):
    notification_id: int
    type: str
    title: str
    body: str
    payload: dict
    created_at: UtcDateTime
    read_at: UtcDateTime | None

    @field_serializer("payload", when_used="json")
    def serialize_payload(self, value: dict) -> dict:
        return utc_json_fields(
            value, "scheduled_start_at", "scheduled_end_at", "confirm_by", "previous_starts_at", "previous_ends_at"
        )


class NotificationReadView(BaseModel):
    notification_id: int
    read_at: UtcDateTime


@router.get("", response_model=BenefitPage[NotificationView])
def list_my_notifications(
    ctx: Context,
    page: Annotated[int, Query(ge=1, le=100000)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    unread_only: bool = False,
    sort: Literal["default"] = "default",
    paginate: PaginateOnly = True,
):
    with ctx.db.begin():
        stmt = select(UserNotification).where(
            UserNotification.user_id == ctx.actor_id,
            UserNotification.is_del.is_(False),
        )
        if unread_only:
            stmt = stmt.where(UserNotification.read_at.is_(None))
        return paginate_rows(
            ctx.db,
            stmt.order_by(UserNotification.id.desc()),
            page,
            page_size,
            lambda row: {
                "notification_id": row.id,
                "type": row.notification_type,
                "title": row.title,
                "body": row.body,
                "payload": row.payload,
                "created_at": row.created_at,
                "read_at": row.read_at,
            },
        )


@router.post("/{notification_id}/read", response_model=NotificationReadView)
def mark_notification_read(ctx: Context, notification_id: int):
    with ctx.db.begin():
        row = ctx.db.scalar(
            select(UserNotification)
            .where(
                UserNotification.id == notification_id,
                UserNotification.user_id == ctx.actor_id,
                UserNotification.is_del.is_(False),
            )
            .with_for_update()
        )
        if row is None:
            raise missing()
        if row.read_at is None:
            row.read_at = now_utc()
            stamp(row, ctx.actor_id)
        return {"notification_id": row.id, "read_at": row.read_at}
