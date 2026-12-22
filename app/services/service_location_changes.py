"""Release and notify future reservations invalidated by location or schedule changes."""

from datetime import datetime
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select

from app.models import (
    BenefitBalance,
    BenefitServiceOrder,
    BenefitGrantServiceLocation,
    ServiceLocation,
    YouthPartnerBooking,
    YouthPartnerProfile,
)
from app.services.benefit_common import BenefitKeys, conflict, stamp, utc
from app.services.benefit_orders import BenefitOrderService
from app.services.benefit_coordination import create_case
from app.services.notification_service import coordinator_ids, notify_users
from app.services.youth_partner_schedule import location_open_windows


orders = BenefitOrderService()


def _future_reservation_refs(db, location_id: int | None, now: datetime, grant_location_ids=None, partner_id=None):
    query = select(
        BenefitServiceOrder.id,
        BenefitServiceOrder.balance_id,
        BenefitServiceOrder.assignee_user_id,
        YouthPartnerBooking.partner_id,
        BenefitGrantServiceLocation.location_id.label("master_location_id"),
    ).join(YouthPartnerBooking, YouthPartnerBooking.service_order_id == BenefitServiceOrder.id)
    query = query.join(
        BenefitGrantServiceLocation,
        BenefitGrantServiceLocation.id == YouthPartnerBooking.location_id,
    ).where(
        BenefitGrantServiceLocation.is_del.is_(False),
        YouthPartnerBooking.is_del.is_(False),
        BenefitServiceOrder.is_del.is_(False),
        BenefitServiceOrder.status == "reserved",
        BenefitServiceOrder.scheduled_start_at > now,
    )
    if location_id is not None:
        query = query.where(BenefitGrantServiceLocation.location_id == location_id)
    if grant_location_ids is not None:
        query = query.where(YouthPartnerBooking.location_id.in_(grant_location_ids))
    if partner_id is not None:
        query = query.where(YouthPartnerBooking.partner_id == partner_id)
    if location_id is None and grant_location_ids is None and partner_id is None:
        raise ValueError("reservation change scope is required")
    return list(
        db.execute(
            query.order_by(
                BenefitServiceOrder.assignee_user_id,
                BenefitServiceOrder.balance_id,
                BenefitServiceOrder.id,
            )
        )
    )


def lock_location_change_resources(db, location_id: int | None, now: datetime, grant_location_ids=None, *, partner_id=None):
    refs = _future_reservation_refs(db, location_id, now, grant_location_ids, partner_id)
    if not refs:
        return refs, set(), {}
    provider_ids = sorted({ref.assignee_user_id for ref in refs if ref.assignee_user_id is not None})
    locked_providers = set(provider_ids)
    for provider_id in provider_ids:
        orders.lock_providers(db, None, provider_id)
    balance_ids = sorted({ref.balance_id for ref in refs})
    balances = {
        row.id: row
        for row in db.scalars(
            select(BenefitBalance)
            .where(BenefitBalance.id.in_(balance_ids) if balance_ids else False)
            .order_by(BenefitBalance.id)
            .with_for_update().execution_options(populate_existing=True)
        )
    }
    return refs, locked_providers, balances


def suspend_invalid_future_bookings(
    ctx,
    location: ServiceLocation,
    reason_code: str,
    reason_text: str,
    now: datetime,
    locked_resources,
    *,
    grant_location_ids=None,
    force=False,
) -> list[int]:
    refs = _future_reservation_refs(ctx.db, location.id, now, grant_location_ids)
    partner_areas = dict(ctx.db.execute(select(YouthPartnerProfile.id, YouthPartnerProfile.service_area_codes).where(
        YouthPartnerProfile.id.in_({ref.partner_id for ref in refs})
    )).all()) if refs and not force else {}

    def invalid(order, booking, ref):
        if force or not location.is_open:
            return True
        if location.area_code not in partner_areas.get(ref.partner_id, []):
            return True
        windows = location_open_windows(location, utc(booking.blocking_start_at), utc(booking.blocking_end_at))
        return not any(
            start <= utc(booking.blocking_start_at) and end >= utc(booking.blocking_end_at)
            for start, end in windows
        )

    return _suspend_reservations(ctx, refs, reason_code, reason_text, now, locked_resources, invalid)


def suspend_schedule_conflicts(ctx, partner, first, last, windows, now, locked_resources, *, starts=None):
    """只取消修改日期中不再满足时间、开始点或地点选择的未来预约。"""
    from app.services.youth_partner_schedule import selected_location_windows

    def invalid(order, booking, ref):
        start, end = utc(booking.blocking_start_at), utc(booking.blocking_end_at)
        service_start = utc(order.scheduled_start_at)
        if starts is not None and first <= service_start < last and service_start not in starts:
            return True
        if start >= last or end <= first:
            return False
        return not any(
            a <= max(start, first) and min(end, last) <= b
            for a, b in selected_location_windows(windows, ref.master_location_id)
        )

    refs = _future_reservation_refs(ctx.db, None, now, partner_id=partner.id)
    return _suspend_reservations(
        ctx, refs, "partner_schedule_changed", "青年伙伴已调整可服务时间或地点，请重新预约",
        now, locked_resources, invalid,
    )


def _suspend_reservations(ctx, refs, reason_code, reason_text, now, locked_resources, invalid):
    if not refs:
        return []
    initial_refs, locked_providers, balances = locked_resources
    initial_ids = {old.id for old in initial_refs}
    newly_seen = [ref for ref in refs if ref.id not in initial_ids]
    if newly_seen or any(ref.assignee_user_id not in locked_providers for ref in refs):
        raise conflict(
            "service_location_booking_changed",
            "地点预约在变更过程中发生并发更新，请刷新后重试",
        )
    orders_by_id = {
        row.id: row
        for row in ctx.db.scalars(
            select(BenefitServiceOrder)
            .where(BenefitServiceOrder.id.in_([ref.id for ref in refs]) if refs else False)
            .order_by(BenefitServiceOrder.id)
            .with_for_update().execution_options(populate_existing=True)
        )
    }
    booking_rows = {
        row.service_order_id: row
        for row in ctx.db.scalars(
            select(YouthPartnerBooking).where(
                YouthPartnerBooking.service_order_id.in_(list(orders_by_id))
                if orders_by_id
                else False
            )
        )
    }
    now = utc(now)
    keys = None
    affected = []
    refs_by_id = {ref.id: ref for ref in refs}
    for order_id in sorted(orders_by_id):
        order = orders_by_id[order_id]
        booking = booking_rows.get(order_id)
        balance = balances.get(order.balance_id)
        if order.status != "reserved" or utc(order.scheduled_start_at) <= now:
            continue
        if booking is None or balance is None:
            raise conflict("service_location_booking_changed", "预约关联已变化，请刷新后重试")
        ref = refs_by_id[order_id]
        if not invalid(order, booking, ref):
            continue
        if balance.reserved_count <= 0:
            raise conflict("benefit_reservation_inconsistent", "预约预占记录不一致，请联系运营人员处理")
        if keys is None:
            keys = BenefitKeys()
        before = order.status
        order.status = "cancelled"
        order.finished_at = now
        order.terminal_reason = reason_code
        order.version += 1
        order.request_data = {
            **order.request_data,
            "booking_outcome": "reschedule_required",
            "reason_text": reason_text,
            "location_change": {
                "reason_code": reason_code,
                "service_location_id": ref.master_location_id,
                "previous_starts_at": utc(order.scheduled_start_at).isoformat(),
                "previous_ends_at": utc(order.scheduled_end_at).isoformat(),
                "changed_at": now.isoformat(),
            },
        }
        balance.reserved_count -= 1
        stamp(order, ctx.actor_id)
        stamp(balance, ctx.actor_id)
        idem = uuid5(NAMESPACE_URL, f"mars:service-location-change:{order.id}:{order.version}")
        submitted = {
            "service_order_id": order.id,
            "reason_code": reason_code,
            "service_location_id": ref.master_location_id,
            "order_version": order.version,
        }
        digest = keys.fingerprint(keys.current, "youth-action", submitted)
        orders.record_event(
            ctx,
            order,
            idem,
            keys.current,
            digest,
            "cancel",
            before,
            reserved_delta=-1,
            data={**submitted, "booking_outcome": "reschedule_required"},
        )
        affected.append(order.id)

    if affected:
        # 共享地点可能影响多个企业订单，每条通知只能发送给该订单双方及运营岗位。
        staff_ids = coordinator_ids(ctx.db)
        for order_id in affected:
            order = orders_by_id[order_id]
            case = create_case(ctx, order)
            recipient_ids = staff_ids | {
                user_id for user_id in (order.requested_by_user_id, order.assignee_user_id)
                if user_id is not None
            }
            event_key = f"service-location-change:{order_id}:{order.version}"
            payload = {
                "service_order_id": order_id,
                "coordination_case_id": case.id,
                "booking_request_id": order.booking_request_id,
                "service_location_id": refs_by_id[order_id].master_location_id,
                "reason_code": reason_code,
                "previous_starts_at": utc(order.scheduled_start_at).isoformat(),
            }
            notify_users(
                ctx, recipient_ids, event_key, "service_reschedule_required",
                "青年伙伴预约需要重新安排", reason_text, payload,
            )
    ctx.db.flush()
    return affected
