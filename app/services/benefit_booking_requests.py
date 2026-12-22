"""预约业务工单与具体履约订单的关联及状态更新。"""

from sqlalchemy import func, select

from app.models import BenefitBookingRequest, BenefitServiceOrder, YouthPartnerBooking
from app.services.benefit_common import active_row, conflict, missing, new_row, page_data, select_page, stamp


def create_request(ctx, service_id, status):
    request = new_row(
        BenefitBookingRequest, ctx.actor_id, requested_by_user_id=ctx.actor_id,
        service_id=service_id, status=status,
    )
    ctx.db.add(request)
    ctx.db.flush()
    return request


def latest_order(db, request_id):
    return db.scalar(select(BenefitServiceOrder).where(
        BenefitServiceOrder.booking_request_id == request_id,
        BenefitServiceOrder.is_del.is_(False),
    ).order_by(BenefitServiceOrder.id.desc()).limit(1))


def prepare_request(ctx, service_id, request_id=None, previous_order_id=None):
    if previous_order_id is not None:
        previous = active_row(ctx.db, BenefitServiceOrder, previous_order_id)
        if previous.requested_by_user_id != ctx.actor_id or previous.booking_request_id is None:
            raise missing()
        if request_id is not None and request_id != previous.booking_request_id:
            raise conflict("booking_request_mismatch", "原预约与业务工单不一致")
        request_id = previous.booking_request_id
    if request_id is None:
        return create_request(ctx, service_id, "pending_confirmation"), None
    request = active_row(ctx.db, BenefitBookingRequest, request_id, lock=True)
    if request.requested_by_user_id != ctx.actor_id:
        raise missing()
    if request.service_id != service_id:
        raise conflict("invalid_replacement_order", "重新预约须使用同一标准服务")
    if request.status != "reschedule_required":
        raise conflict("booking_request_state_conflict", "当前预约工单无法重新预约，请刷新")
    previous = latest_order(ctx.db, request.id)
    if previous is None or previous.status != "cancelled":
        raise conflict("replacement_already_exists", "该预约工单已有有效预约")
    return request, previous


def sync_request(ctx, order, action):
    """订单流水写入时，同事务更新业务工单。"""
    if order.booking_request_id is None:
        return
    request = active_row(ctx.db, BenefitBookingRequest, order.booking_request_id, lock=True)
    outcome = order.request_data.get("booking_outcome")
    status = {
        "requested": "requested",
        "reserved": "pending_confirmation" if action == "create" else "confirmed",
        "in_progress": "in_service",
        "completed": "completed",
        "failed": "failed",
        "cancelled": "cancelled",
    }[order.status]
    if order.status == "cancelled" and (
        outcome in ("reschedule_required", "rejected", "confirmation_expired", "no_show")
        or (outcome == "cancelled" and ctx.actor_id == order.assignee_user_id)
    ):
        status = "reschedule_required"
    request.status = status
    stamp(request, ctx.actor_id)


def can_reschedule(ctx, order):
    if order.booking_request_id is None:
        return False
    request = ctx.db.get(BenefitBookingRequest, order.booking_request_id)
    if request is None or request.status != "reschedule_required":
        return False
    last = latest_order(ctx.db, request.id)
    return last is not None and last.id == order.id


def attempt_views(db, request_id):
    rows = db.execute(select(BenefitServiceOrder, YouthPartnerBooking).outerjoin(
        YouthPartnerBooking, YouthPartnerBooking.service_order_id == BenefitServiceOrder.id
    ).where(
        BenefitServiceOrder.booking_request_id == request_id,
        BenefitServiceOrder.is_del.is_(False),
    ).order_by(BenefitServiceOrder.id))
    result = []
    for order, booking in rows:
        status = order.request_data.get("booking_outcome") or order.status
        if order.status == "reserved":
            status = "pending_confirmation" if booking and not booking.confirmed_at else "confirmed"
        result.append({
            "order_id": order.id, "balance_id": order.balance_id, "status": order.status,
            "booking_status": status, "partner_id": booking.partner_id if booking else None,
            "service_location_id": order.request_data.get("location", {}).get("service_location_id"),
            "scheduled_start_at": order.scheduled_start_at, "scheduled_end_at": order.scheduled_end_at,
            "terminal_reason": order.terminal_reason, "created_at": order.created_at,
        })
    return result


def _view(request, latest_id):
    return {
        "booking_request_id": request.id, "service_id": request.service_id,
        "status": request.status, "latest_order_id": latest_id,
        "created_at": request.created_at, "updated_at": request.updated_at,
    }


def list_requests(ctx, page, size, status, sort):
    with ctx.db.begin():
        statement = select(BenefitBookingRequest).where(
            BenefitBookingRequest.requested_by_user_id == ctx.actor_id,
            BenefitBookingRequest.is_del.is_(False),
        )
        if status is not None:
            statement = statement.where(BenefitBookingRequest.status == status)
        ordering = BenefitBookingRequest.id.asc() if sort == "oldest" else BenefitBookingRequest.id.desc()
        rows, page, size, total = select_page(ctx.db, statement.order_by(ordering), page, size,
                                              paginate_results=True)
        latest = dict(ctx.db.execute(select(
            BenefitServiceOrder.booking_request_id, func.max(BenefitServiceOrder.id)
        ).where(
            BenefitServiceOrder.booking_request_id.in_([request.id for request in rows]),
            BenefitServiceOrder.is_del.is_(False),
        ).group_by(BenefitServiceOrder.booking_request_id)).all())
        return page_data([_view(request, latest.get(request.id)) for request in rows], page, size, total)


def get_request(ctx, request_id):
    with ctx.db.begin():
        request = active_row(ctx.db, BenefitBookingRequest, request_id)
        if request.requested_by_user_id != ctx.actor_id:
            raise missing()
        attempts = attempt_views(ctx.db, request.id)
        return {**_view(request, attempts[-1]["order_id"] if attempts else None), "attempts": attempts}


def cancel_request(ctx, request_id):
    """放弃待重新预约的服务需求，已有有效预约仍由服务单取消入口处理。"""
    from app.services.benefit_coordination import case_for_request
    from app.services.notification_service import coordinator_ids, notify_users

    with ctx.db.begin():
        request = active_row(ctx.db, BenefitBookingRequest, request_id, lock=True)
        if request.requested_by_user_id != ctx.actor_id:
            raise missing()
        if request.status not in ("reschedule_required", "cancelled"):
            raise conflict("booking_request_state_conflict", "请先通过服务单取消当前预约")
        if request.status == "reschedule_required":
            request.status = "cancelled"
            stamp(request, ctx.actor_id)
            case = case_for_request(ctx, request.id, lock=True)
            if case is not None and case.status != "resolved":
                recipients = {case.assignee_user_id} if case.assignee_user_id else coordinator_ids(ctx.db)
                notify_users(ctx, recipients, f"booking-request-cancelled:{request.id}",
                             "service_coordination_updated", "长辈已放弃重新预约", "请跟进工单结案",
                             {"booking_request_id": request.id, "coordination_case_id": case.id,
                              "service_order_id": case.service_order_id})
        last = latest_order(ctx.db, request.id)
        return _view(request, last.id if last else None)
