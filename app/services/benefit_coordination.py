"""运营协调工单的创建、认领、跟进及结案。"""

from sqlalchemy import or_, select
from sqlalchemy.orm import aliased

from app.core.config import get_settings
from app.models import (
    BenefitBalance,
    BenefitBookingRequest,
    BenefitCoordinationCase,
    BenefitCoordinationEvent,
    BenefitPackageItem,
    BenefitServiceOrder,
    BenefitServiceVersion,
    User,
    UserNotification,
    YouthPartnerBooking,
)
from app.services.benefit_common import (
    active_row,
    conflict,
    flush_unique,
    forbidden,
    missing,
    new_row,
    now_utc,
    page_data,
    select_page,
    stamp,
    utc,
)
from app.services.notification_service import COORDINATOR_ROLES, coordinator_ids, notify_users
from app.services.benefit_booking_requests import attempt_views


def record_event(ctx, case, action, note=None):
    ctx.db.add(
        new_row(
            BenefitCoordinationEvent,
            ctx.actor_id,
            case_id=case.id,
            case_version=case.version,
            action=action,
            assignee_user_id=case.assignee_user_id,
            replacement_order_id=case.replacement_order_id,
            service_order_id=case.service_order_id,
            resolution=case.resolution,
            note=note,
        )
    )


def create_case(ctx, order):
    # 服务单流水已锁定业务工单。连续变更复用既有协调事项。
    case = case_for_request(ctx, order.booking_request_id, lock=True)
    if case is None:
        case = new_row(
            BenefitCoordinationCase, ctx.actor_id, service_order_id=order.id,
            booking_request_id=order.booking_request_id, status="open", version=1,
        )
        ctx.db.add(case)
        ctx.db.flush()
        record_event(ctx, case, "create")
    else:
        if case.status == "resolved":
            case.status, case.assignee_user_id = "open", None
            case.resolution = case.resolution_note = case.resolved_at = None
        case.service_order_id = order.id
        case.replacement_order_id = None
        case.version += 1
        stamp(case, ctx.actor_id)
        record_event(ctx, case, "reopen", note=f"预约 {order.id} 再次失效")
    order.request_data = {**order.request_data, "coordination_case_id": case.id}
    return case


def _order_service(db, order):
    return db.scalar(
        select(BenefitServiceVersion.service_id)
        .join(BenefitPackageItem, BenefitPackageItem.service_version_id == BenefitServiceVersion.id)
        .join(BenefitBalance, BenefitBalance.package_item_id == BenefitPackageItem.id)
        .where(BenefitBalance.id == order.balance_id)
    )


def _valid_replacement(ctx, original, replacement, *, confirmed=False):
    booking = ctx.db.get(YouthPartnerBooking, replacement.id)
    if (
        replacement.id == original.id
        or replacement.is_del
        or booking is None
        or booking.is_del
        or replacement.requested_by_user_id != original.requested_by_user_id
        or replacement.reserved_at is None
        or utc(replacement.reserved_at) < utc(original.finished_at)
        or _order_service(ctx.db, replacement) != _order_service(ctx.db, original)
    ):
        raise conflict(
            "invalid_replacement_order",
            "替代预约须属于原预约人和同一标准服务，且在原预约失效后建立",
        )
    if replacement.status not in ("reserved", "in_progress", "completed"):
        raise conflict("invalid_replacement_order", "替代预约已失效")
    if confirmed and (
        booking.confirmed_at is None
        or replacement.status == "reserved"
        and utc(replacement.scheduled_end_at) <= now_utc()
    ):
        raise conflict("replacement_not_confirmed", "替代预约须经青年伙伴确认后才能结案")


def case_for_request(ctx, request_id, *, lock=False):
    statement = select(BenefitCoordinationCase).where(
        BenefitCoordinationCase.booking_request_id == request_id,
        BenefitCoordinationCase.is_del.is_(False),
    )
    if lock:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    return ctx.db.scalar(statement)


def link_rebooking(ctx, case, original, replacement):
    _valid_replacement(ctx, original, replacement)
    if case.status == "resolved":
        case.status, case.assignee_user_id = "open", None
        case.resolution = case.resolution_note = case.resolved_at = None
    case.replacement_order_id = replacement.id
    case.version += 1
    stamp(case, ctx.actor_id)
    record_event(ctx, case, "link_replacement")
    recipients = {case.assignee_user_id} if case.assignee_user_id else coordinator_ids(ctx.db)
    notify_users(
        ctx,
        recipients - {replacement.assignee_user_id, replacement.requested_by_user_id},
        f"coordination:{case.id}:{case.version}",
        "coordination_rebooking_created",
        "长辈已提交重新预约",
        "请跟进新预约确认情况",
        {
            "coordination_case_id": case.id,
            "booking_request_id": case.booking_request_id,
            "service_order_id": original.id,
            "replacement_order_id": replacement.id,
        },
    )


def notify_rebooking_change(ctx, order, outcome):
    case = case_for_request(ctx, order.booking_request_id, lock=True)
    if case is None or case.is_del or case.replacement_order_id != order.id:
        return None
    if outcome == "completed":
        return case
    request = ctx.db.get(BenefitBookingRequest, order.booking_request_id)
    if request.status == "reschedule_required":
        case = create_case(ctx, order)
    recipients = (
        coordinator_ids(ctx.db) if case.assignee_user_id is None else {case.assignee_user_id}
    )
    notify_users(
        ctx,
        recipients - {order.requested_by_user_id, order.assignee_user_id},
        f"coordination-rebooking:{order.id}:{order.version}",
        "service_rebooking_updated",
        "重新预约状态已更新",
        "请查看预约状态",
        {"coordination_case_id": case.id, "service_order_id": order.id, "booking_request_id": case.booking_request_id,
         "booking_status": outcome},
    )
    return case


def _statement():
    replacement = aliased(BenefitServiceOrder)
    return (
        select(
            BenefitCoordinationCase,
            BenefitServiceOrder,
            replacement.status,
            YouthPartnerBooking.confirmed_at,
        )
        .join(
            BenefitServiceOrder,
            BenefitServiceOrder.id == BenefitCoordinationCase.service_order_id,
        )
        .outerjoin(replacement, replacement.id == BenefitCoordinationCase.replacement_order_id)
        .outerjoin(
            YouthPartnerBooking,
            YouthPartnerBooking.service_order_id == replacement.id,
        )
        .where(BenefitCoordinationCase.is_del.is_(False))
    )


def _view(case, original, replacement_status, replacement_confirmed_at, events=None):
    return {
        "case_id": case.id,
        "booking_request_id": case.booking_request_id,
        "service_order_id": original.id,
        "requester_user_id": original.requested_by_user_id,
        "partner_user_id": original.assignee_user_id,
        "reason_code": original.terminal_reason,
        "reason_text": original.request_data.get("reason_text"),
        "previous_starts_at": original.scheduled_start_at,
        "previous_ends_at": original.scheduled_end_at,
        "service_location_id": original.request_data.get("location_change", {}).get(
            "service_location_id"
        ),
        "status": case.status,
        "version": case.version,
        "assignee_user_id": case.assignee_user_id,
        "replacement_order_id": case.replacement_order_id,
        "replacement_status": replacement_status,
        "replacement_confirmed_at": replacement_confirmed_at,
        "resolution": case.resolution,
        "resolution_note": case.resolution_note,
        "resolved_at": case.resolved_at,
        "created_at": case.created_at,
        "updated_at": case.updated_at,
        "events": events,
    }


def _detail(ctx, case_id):
    record = ctx.db.execute(_statement().where(BenefitCoordinationCase.id == case_id)).one_or_none()
    if record is None:
        raise missing()
    events = ctx.db.scalars(
        select(BenefitCoordinationEvent)
        .where(
            BenefitCoordinationEvent.case_id.in_(
                select(BenefitCoordinationCase.id).where(
                    BenefitCoordinationCase.booking_request_id == record[0].booking_request_id
                )
            ), BenefitCoordinationEvent.is_del.is_(False)
        )
        .order_by(BenefitCoordinationEvent.created_at, BenefitCoordinationEvent.id)
    ).all()
    result = _view(
        *record,
        events=[
            {
                "event_id": event.id,
                "case_id": event.case_id,
                "case_version": event.case_version,
                "action": event.action,
                "actor_user_id": event.created_by,
                "assignee_user_id": event.assignee_user_id,
                "replacement_order_id": event.replacement_order_id,
                "service_order_id": event.service_order_id,
                "resolution": event.resolution,
                "note": event.note,
                "created_at": event.created_at,
            }
            for event in events
        ],
    )
    case, original, _, _ = record
    result["attempts"] = attempt_views(ctx.db, case.booking_request_id)
    if case.assignee_user_id == ctx.actor_id or ctx.platform_roles().intersection(("admin", "ops")):
        contacts = {
            row.id: {"user_id": row.id, "display_name": row.display_name, "phone": row.phone}
            for row in ctx.db.scalars(
                select(User).where(
                    User.id.in_([original.requested_by_user_id, original.assignee_user_id]),
                    User.is_del.is_(False),
                )
            )
        }
        result["requester_contact"] = contacts.get(original.requested_by_user_id)
        result["partner_contact"] = contacts.get(original.assignee_user_id)
    return result


def list_cases(ctx, page, size, status, assigned_to_me, sort):
    with ctx.db.begin():
        ctx.require_platform(*COORDINATOR_ROLES)
        stmt = _statement()
        if status is not None:
            stmt = stmt.where(BenefitCoordinationCase.status == status)
        if assigned_to_me:
            stmt = stmt.where(BenefitCoordinationCase.assignee_user_id == ctx.actor_id)
        order = (
            BenefitCoordinationCase.id.asc()
            if sort == "oldest"
            else BenefitCoordinationCase.id.desc()
        )
        rows, page, size, total = select_page(
            ctx.db, stmt.order_by(order), page, size, paginate_results=True, scalar=False
        )
        return page_data([_view(*row) for row in rows], page, size, total)


def get_case(ctx, case_id):
    with ctx.db.begin():
        ctx.require_platform(*COORDINATOR_ROLES)
        return _detail(ctx, case_id)


def get_order_coordination(ctx, order_id):
    with ctx.db.begin():
        requested_order = active_row(ctx.db, BenefitServiceOrder, order_id)
        if ctx.actor_id not in (requested_order.requested_by_user_id, requested_order.assignee_user_id):
            raise missing()
        record = ctx.db.execute(
            _statement().where(
                BenefitCoordinationCase.booking_request_id == requested_order.booking_request_id,
            )
        ).one_or_none()
        if record is None:
            raise missing()
        case, original, replacement_status, replacement_confirmed_at = record
        is_requester = original.requested_by_user_id == ctx.actor_id
        return {
            "case_id": case.id,
            "booking_request_id": case.booking_request_id,
            "service_order_id": original.id if is_requester else requested_order.id,
            "status": case.status,
            "resolution": case.resolution,
            "resolved_at": case.resolved_at,
            "replacement_order_id": case.replacement_order_id if is_requester else None,
            "replacement_status": replacement_status if is_requester else None,
            "replacement_confirmed_at": replacement_confirmed_at if is_requester else None,
        }


def change_case(ctx, case_id, body):
    with ctx.db.begin():
        ctx.require_platform(*COORDINATOR_ROLES)
        original_case = active_row(ctx.db, BenefitCoordinationCase, case_id)
        request = active_row(ctx.db, BenefitBookingRequest, original_case.booking_request_id, lock=True)
        case = active_row(ctx.db, BenefitCoordinationCase, case_id, lock=True)
        if case.version != body.expected_version or case.status == "resolved":
            raise conflict("coordination_state_conflict", "协调工单已变更或结案，请刷新")
        roles = ctx.platform_roles()
        manager = bool(roles.intersection(("admin", "ops")))
        if body.action == "claim":
            if case.status != "open":
                raise conflict("coordination_already_claimed", "工单已被认领")
            case.assignee_user_id, case.status = ctx.actor_id, "in_progress"
        elif body.action == "assign":
            if not manager:
                raise forbidden()
            active_row(ctx.db, User, body.assignee_user_id)
            allowed = coordinator_ids(ctx.db) | get_settings().benefit_bootstrap_admin_user_ids
            if body.assignee_user_id not in allowed:
                raise conflict("coordination_assignee_unavailable", "负责人必须是有效运营岗位")
            case.assignee_user_id, case.status = body.assignee_user_id, "in_progress"
        else:
            if case.status != "in_progress" or (
                case.assignee_user_id != ctx.actor_id and not manager
            ):
                raise forbidden()
            if body.action == "release":
                case.assignee_user_id, case.status = None, "open"
            elif body.action == "resolve":
                original = active_row(ctx.db, BenefitServiceOrder, case.service_order_id)
                if body.resolution == "rebooked":
                    replacement_id = body.replacement_order_id or case.replacement_order_id
                    if replacement_id is None:
                        raise conflict("replacement_required", "请关联已确认的新预约")
                    if case.replacement_order_id and case.replacement_order_id != replacement_id:
                        current = ctx.db.get(BenefitServiceOrder, case.replacement_order_id)
                        if current and current.status in ("reserved", "in_progress", "completed"):
                            raise conflict("replacement_already_exists", "工单已有有效替代预约")
                    replacement = active_row(ctx.db, BenefitServiceOrder, replacement_id)
                    if replacement.booking_request_id != request.id:
                        raise conflict("booking_request_mismatch", "替代预约须属于同一预约业务工单")
                    _valid_replacement(ctx, original, replacement, confirmed=True)
                    other = ctx.db.scalar(
                        select(BenefitCoordinationCase.id).where(
                            BenefitCoordinationCase.replacement_order_id == replacement.id,
                            BenefitCoordinationCase.id != case.id,
                        )
                    )
                    if other is not None:
                        raise conflict("replacement_already_linked", "该替代预约已关联其他协调工单")
                    case.replacement_order_id = replacement.id
                elif case.replacement_order_id is not None:
                    replacement = ctx.db.get(BenefitServiceOrder, case.replacement_order_id)
                    if replacement and replacement.status in (
                        "reserved",
                        "in_progress",
                        "completed",
                    ):
                        raise conflict(
                            "replacement_still_active", "仍有有效替代预约，请先确认其处理结果"
                        )
                case.status, case.resolution = "resolved", body.resolution
                case.resolution_note, case.resolved_at = body.note, now_utc()
                if body.resolution != "rebooked" and request.status == "reschedule_required":
                    request.status = "cancelled"
                    stamp(request, ctx.actor_id)
        case.version += 1
        stamp(case, ctx.actor_id)
        record_event(ctx, case, body.action, body.note)
        if body.action in ("claim", "assign"):
            notify_users(
                ctx,
                [case.assignee_user_id],
                f"coordination:{case.id}:{case.version}",
                "coordination_assigned",
                "预约协调工单已分配",
                "请跟进预约协调事项",
                {"coordination_case_id": case.id, "service_order_id": case.service_order_id,
                 "booking_request_id": case.booking_request_id},
            )
        elif body.action == "resolve":
            payload = {
                "coordination_case_id": case.id,
                "booking_request_id": case.booking_request_id,
                "service_order_id": original.id,
                "resolution": case.resolution,
            }
            notify_users(
                ctx,
                [original.requested_by_user_id],
                f"coordination:{case.id}:{case.version}",
                "service_coordination_resolved",
                "预约协调已完成",
                "请查看预约协调结果",
                {**payload, "replacement_order_id": case.replacement_order_id},
            )
            if original.assignee_user_id != original.requested_by_user_id:
                notify_users(
                    ctx,
                    [original.assignee_user_id],
                    f"coordination:{case.id}:{case.version}",
                    "service_coordination_resolved",
                    "预约协调已完成",
                    "请查看预约协调结果",
                    payload,
                )
        flush_unique(ctx.db)
        return _detail(ctx, case.id)


def _case_notifications(case):
    return select(UserNotification).where(
        UserNotification.is_del.is_(False),
        or_(
            UserNotification.event_key.startswith(
                f"service-location-change:{case.service_order_id}:"
            ),
            UserNotification.event_key.startswith(f"coordination:{case.id}:"),
            UserNotification.payload["coordination_case_id"].as_integer() == case.id,
        ),
    )


def list_case_notifications(ctx, case_id, page, size):
    with ctx.db.begin():
        ctx.require_platform(*COORDINATOR_ROLES)
        case = active_row(ctx.db, BenefitCoordinationCase, case_id)
        rows, page, size, total = select_page(
            ctx.db,
            _case_notifications(case).order_by(UserNotification.id.desc()),
            page,
            size,
            paginate_results=True,
        )
        return page_data(
            [
                {
                    "notification_id": row.id,
                    "user_id": row.user_id,
                    "type": row.notification_type,
                    "created_at": row.created_at,
                    "read_at": row.read_at,
                    "push_status": row.push_status,
                    "push_attempt_count": row.push_attempt_count,
                    "push_sent_at": row.push_sent_at,
                    "push_error": row.push_error,
                }
                for row in rows
            ],
            page,
            size,
            total,
        )


def retry_case_notification(ctx, case_id, notification_id):
    with ctx.db.begin():
        ctx.require_platform("admin", "ops")
        case = active_row(ctx.db, BenefitCoordinationCase, case_id)
        row = ctx.db.scalar(
            _case_notifications(case)
            .where(UserNotification.id == notification_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if row is None:
            raise missing()
        if get_settings().notification_push_provider == "disabled":
            raise conflict("notification_push_disabled", "移动推送当前未启用")
        if row.push_status != "failed":
            raise conflict("notification_push_not_failed", "仅失败的推送可以重试")
        row.push_status, row.push_attempt_count = "pending", 0
        row.push_next_attempt_at, row.push_error = now_utc(), None
        stamp(row, ctx.actor_id)
        return {"notification_id": row.id, "push_status": row.push_status}
