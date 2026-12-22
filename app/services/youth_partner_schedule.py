"""[新增] 线下地点、青年伙伴开放时段与可约查询。"""

import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import joinedload

from app.core.config import get_settings
from app.models import (
    BenefitBalance,
    BenefitGrant,
    BenefitGrantServiceLocation,
    BenefitPackageItem,
    BenefitServiceOrder,
    BenefitServiceVersion,
    BenefitStaff,
    MediaAsset,
    User,
    YouthPartnerAvailability,
    YouthPartnerAvailabilityLocation,
    YouthPartnerBooking,
    YouthPartnerCalendarDay,
    YouthPartnerProfile,
    YouthPartnerRating,
    YouthPartnerService,
    ServiceLocation,
)
from app.schemas.youth_partners import zone_for
from app.services.benefit_common import (
    BenefitError,
    BenefitKeys,
    active_row,
    conflict,
    display,
    forbidden,
    missing,
    new_row,
    now_utc,
    page_data,
    stamp,
    utc,
)
from app.services.service_location_lifecycle import lock_enterprise_service_locations, reconcile_enterprise_service_locations
from app.services.benefit_orders import BenefitOrderService
from app.services.youth_partner_profiles import partner_for_user, render_public_profile

STEP = timedelta(minutes=15)
MIN_LEAD = timedelta(minutes=30)
HORIZON_DAYS = 7
DEFAULT_CALENDAR_ZONE = "Asia/Shanghai"
LOCATION_FIELDS = (
    "id name area_code time_zone travel_before_minutes travel_after_minutes sort_order"
)


def balance_for(ctx, balance_id, *, lock=False, require_available=True):
    if lock:
        balance = active_row(ctx.db, BenefitBalance, balance_id, lock=True)
        grant = active_row(ctx.db, BenefitGrant, balance.grant_id)
        item = active_row(ctx.db, BenefitPackageItem, balance.package_item_id)
        version = active_row(ctx.db, BenefitServiceVersion, item.service_version_id)
    else:
        # [修改] 只读预约查询一次取完整的权益链路。
        found = ctx.db.execute(
            select(BenefitBalance, BenefitGrant, BenefitServiceVersion)
            .join(BenefitGrant, BenefitGrant.id == BenefitBalance.grant_id)
            .join(BenefitPackageItem, BenefitPackageItem.id == BenefitBalance.package_item_id)
            .join(BenefitServiceVersion, BenefitServiceVersion.id == BenefitPackageItem.service_version_id)
            .where(
                BenefitBalance.id == balance_id,
                BenefitBalance.is_del.is_(False),
                BenefitGrant.is_del.is_(False),
                BenefitPackageItem.is_del.is_(False),
                BenefitServiceVersion.is_del.is_(False),
            )
        ).one_or_none()
        if found is None:
            raise missing()
        balance, grant, version = found
    if grant.status != "claimed" or grant.recipient_user_id != ctx.actor_id:
        raise missing()
    if version.appointment_handler != "youth_partner":
        raise conflict("benefit_fulfillment_unavailable", "该权益未配置青年伙伴预约")
    if require_available:
        BenefitOrderService.eligibility(balance, grant, now_utc())
    return balance, grant, version


def _location_choice(binding, master):
    return SimpleNamespace(
        id=binding.id,
        grant_id=binding.grant_id,
        location_id=master.id,
        name=master.name,
        area_code=master.area_code,
        time_zone=master.time_zone,
        address_ciphertext=master.address_ciphertext,
        crypto_key_version=master.crypto_key_version,
        is_open=master.is_open,
        source_type=master.source_type,
        enterprise_id=master.enterprise_id,
        weekly_opening_hours=master.weekly_opening_hours or {},
        holiday_opening_overrides=master.holiday_opening_overrides or {},
        temporary_closures=master.temporary_closures or {},
        travel_before_minutes=binding.travel_before_minutes,
        travel_after_minutes=binding.travel_after_minutes,
        sort_order=binding.sort_order,
    )


def location_for(ctx, grant_id, grant_location_id, *, lock=False):
    stmt = (
        select(BenefitGrantServiceLocation, ServiceLocation)
        .join(ServiceLocation, ServiceLocation.id == BenefitGrantServiceLocation.location_id)
        .where(
            BenefitGrantServiceLocation.id == grant_location_id,
            BenefitGrantServiceLocation.grant_id == grant_id,
            BenefitGrantServiceLocation.is_del.is_(False),
            ServiceLocation.service_type == "benefit",
            ServiceLocation.is_del.is_(False),
        )
    )
    found = ctx.db.execute(stmt).one_or_none()
    if found is None:
        raise missing()
    binding, master = found
    if lock:
        master = ctx.db.scalar(
            select(ServiceLocation)
            .where(ServiceLocation.id == master.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        binding = ctx.db.scalar(
            select(BenefitGrantServiceLocation)
            .where(
                BenefitGrantServiceLocation.id == grant_location_id,
                BenefitGrantServiceLocation.grant_id == grant_id,
                BenefitGrantServiceLocation.is_del.is_(False),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if master is None or binding is None:
            raise missing()
        if master.is_del or master.service_type != "benefit":
            raise missing()
    if not master.is_open:
        raise conflict("benefit_location_unavailable", "服务地点当前未开放")
    return _location_choice(binding, master)


def service_locations(db, grant_id, *, include_closed=False):
    statement = (
        select(BenefitGrantServiceLocation, ServiceLocation)
        .join(ServiceLocation, ServiceLocation.id == BenefitGrantServiceLocation.location_id)
        .where(
            BenefitGrantServiceLocation.grant_id == grant_id,
            BenefitGrantServiceLocation.is_del.is_(False),
            ServiceLocation.service_type == "benefit",
            ServiceLocation.is_del.is_(False),
        )
        .order_by(BenefitGrantServiceLocation.sort_order, BenefitGrantServiceLocation.id)
    )
    # 企业管理清单需保留关闭地点的绑定，预约查询默认仅取开放地点。
    if not include_closed:
        statement = statement.where(ServiceLocation.is_open.is_(True))
    found = db.execute(statement)
    return [_location_choice(binding, master) for binding, master in found]


def location_view(row, keys):
    return {
        "id": row.id,
        "name": row.name,
        "area_code": row.area_code,
        "time_zone": row.time_zone,
        "travel_before_minutes": row.travel_before_minutes,
        "travel_after_minutes": row.travel_after_minutes,
        "sort_order": row.sort_order,
        "grant_location_id": row.id,
        "service_location_id": row.location_id,
        "is_open": row.is_open,
        **json.loads(keys.open(row.crypto_key_version, "benefit-location", row.address_ciphertext)),
    }


def locations_for_balance(ctx, balance_id):
    with ctx.db.begin():
        _, grant, _ = balance_for(ctx, balance_id, require_available=False)
        keys = BenefitKeys()
        return [location_view(row, keys) for row in service_locations(ctx.db, grant.id)]


def manage_locations(ctx, enterprise_id, grant_id, body=None):
    from app.services.enterprise_service_locations import (
        enforce_enterprise_location_limit, ensure_unique_location, grant_location_scope, lock_grant_location_change,
        is_location_relocation,
    )
    from app.services.service_location_changes import suspend_invalid_future_bookings

    with ctx.db.begin():
        if body is None:
            _, grant = grant_location_scope(ctx, enterprise_id, grant_id)
            keys = BenefitKeys()
            rows = service_locations(ctx.db, grant.id, include_closed=True)
            return [location_view(row, keys) for row in rows]
        member, grant, existing, changed_at, resources = lock_grant_location_change(
            ctx, enterprise_id, grant_id
        )
        keys = BenefitKeys()
        unchanged = {row.id: row for row in existing}
        new_count = sum(item.id is None for item in body.items)
        if new_count and member.role not in ("admin", "issuer"):
            raise forbidden()
        enforce_enterprise_location_limit(ctx, enterprise_id, new_count)
        # 与新版绑定入口一致：先锁所有主地点，再锁关联，防止预约与解绑交叉加锁。
        lock_enterprise_service_locations(
            ctx.db, enterprise_id, {row.location_id for row in unchanged.values()}
        )
        unchanged = {row.id: row for row in ctx.db.scalars(select(BenefitGrantServiceLocation).where(
            BenefitGrantServiceLocation.grant_id == grant_id,
            BenefitGrantServiceLocation.is_del.is_(False),
        ).order_by(BenefitGrantServiceLocation.id).with_for_update().execution_options(populate_existing=True))}
        requested_existing = {item.id: item for item in body.items if item.id is not None}
        requested_existing_ids = set(requested_existing)
        removed_ids = set(unchanged) - requested_existing_ids
        changed_buffer_ids = set()
        for item in body.items:
            if item.id is None or item.id not in unchanged:
                continue
            binding = unchanged[item.id]
            if (
                binding.travel_before_minutes != item.travel_before_minutes
                or binding.travel_after_minutes != item.travel_after_minutes
            ):
                changed_buffer_ids.add(item.id)
        if removed_ids or changed_buffer_ids:
            for binding_id in sorted(removed_ids | changed_buffer_ids):
                binding = unchanged.get(binding_id)
                if binding is None:
                    continue
                location = ctx.db.get(ServiceLocation, binding.location_id)
                if location is None:
                    continue
                removed = binding_id in removed_ids
                if not removed:
                    item = requested_existing[binding_id]
                    private = json.loads(keys.open(location.crypto_key_version, "benefit-location", location.address_ciphertext))
                    # 实际迁址由主地点变更统一处理，优先保留迁址原因。
                    if is_location_relocation(private["address"], item.address, item.address_change_kind):
                        continue
                suspend_invalid_future_bookings(
                    ctx,
                    location,
                    "grant_location_removed" if removed else "grant_location_changed",
                    "该权益已取消此服务地点，原预约需要重新选择地点和时间" if removed
                    else "权益地点的通勤缓冲已调整，原预约需要重新选择时间",
                    changed_at,
                    resources,
                    grant_location_ids=[binding_id],
                    force=True,
                )
            active_order = ctx.db.scalar(
                select(YouthPartnerBooking.service_order_id)
                .join(
                    BenefitServiceOrder,
                    BenefitServiceOrder.id == YouthPartnerBooking.service_order_id,
                )
                .where(
                    YouthPartnerBooking.location_id.in_(removed_ids),
                    YouthPartnerBooking.is_del.is_(False),
                    BenefitServiceOrder.is_del.is_(False),
                    BenefitServiceOrder.status.in_(("reserved", "in_progress")),
                    or_(
                        BenefitServiceOrder.status == "in_progress",
                        BenefitServiceOrder.scheduled_start_at <= now_utc(),
                    ),
                )
                .limit(1)
            )
            if active_order is not None:
                raise conflict(
                    "benefit_location_in_use",
                    "该地点关联仍有待履约预约；请使用企业地点接口变更营业规则或等待预约结束",
                )
        changed_masters = []
        for item in body.items:
            master_changed = False
            if item.id is None:
                ensure_unique_location(ctx, enterprise_id, "benefit", item.name, item.address, keys)
                location = new_row(
                    ServiceLocation,
                    ctx.actor_id,
                    source_type="enterprise",
                    enterprise_id=enterprise_id,
                    service_type="benefit",
                    name=item.name,
                    area_code=item.area_code,
                    time_zone=item.time_zone,
                    is_open=True,
                    address_ciphertext=b"",
                    crypto_key_version=keys.current,
                    **item.model_dump(mode="json", exclude_none=True, include={
                        "weekly_opening_hours", "holiday_opening_overrides", "temporary_closures",
                    }),
                )
                private = {"address": item.address, "arrival_notes": item.arrival_notes}
                location.address_ciphertext = keys.seal(
                    keys.current, "benefit-location", json.dumps(private)
                )
                ctx.db.add(location)
                ctx.db.flush()
                row = new_row(
                    BenefitGrantServiceLocation,
                    ctx.actor_id,
                    grant_id=grant_id,
                    location_id=location.id,
                    name=location.name,
                    area_code=location.area_code,
                    time_zone=location.time_zone,
                    address_ciphertext=location.address_ciphertext,
                    crypto_key_version=location.crypto_key_version,
                    travel_before_minutes=item.travel_before_minutes,
                    travel_after_minutes=item.travel_after_minutes,
                    sort_order=item.sort_order,
                )
                ctx.db.add(row)
            else:
                row = unchanged.pop(item.id, None)
                if row is None:
                    raise missing()
                location = active_row(ctx.db, ServiceLocation, row.location_id, lock=True)
                private = json.loads(
                    keys.open(location.crypto_key_version, "benefit-location", location.address_ciphertext)
                )
                master_changed = (
                    (item.name, item.area_code, item.time_zone, item.address, item.arrival_notes)
                    != (location.name, location.area_code, location.time_zone,
                        private["address"], private.get("arrival_notes"))
                )
                # 权益绑定只授予使用权。运营方地点和共享主地点必须通过所有者入口维护。
                if master_changed:
                    if (
                        location.source_type != "enterprise"
                        or location.enterprise_id != enterprise_id
                        or member.role not in ("admin", "issuer")
                    ):
                        raise forbidden()
                    shared = ctx.db.scalar(
                        select(func.count()).select_from(BenefitGrantServiceLocation).where(
                            BenefitGrantServiceLocation.location_id == location.id,
                            BenefitGrantServiceLocation.is_del.is_(False),
                        )
                    )
                    if shared > 1:
                        raise conflict("service_location_shared", "共享地点请通过企业地点管理接口修改")
                    if (item.name, item.address) != (location.name, private["address"]):
                        ensure_unique_location(
                            ctx, enterprise_id, location.service_type, item.name, item.address, keys,
                            exclude_id=location.id,
                        )
            row.travel_before_minutes = item.travel_before_minutes
            row.travel_after_minutes = item.travel_after_minutes
            row.sort_order = item.sort_order
            if master_changed:
                relocated = is_location_relocation(private["address"], item.address, item.address_change_kind)
                if relocated or location.time_zone != item.time_zone or location.area_code != item.area_code:
                    changed_masters.append((location, relocated))
                private = {"address": item.address, "arrival_notes": item.arrival_notes}
                location.name = item.name
                location.area_code = item.area_code
                location.time_zone = item.time_zone
                location.crypto_key_version = keys.current
                location.address_ciphertext = keys.seal(keys.current, "benefit-location", json.dumps(private))
                stamp(location, ctx.actor_id)
            row.name = location.name
            row.area_code = location.area_code
            row.time_zone = location.time_zone
            row.crypto_key_version = location.crypto_key_version
            row.address_ciphertext = location.address_ciphertext
            stamp(row, ctx.actor_id)
        for row in unchanged.values():
            row.is_del = True
            stamp(row, ctx.actor_id)
        ctx.db.flush()
        reconcile_enterprise_service_locations(ctx.db, enterprise_id, ctx.actor_id)
        for location, relocated in changed_masters:
            suspend_invalid_future_bookings(
                ctx, location,
                "location_relocated" if relocated else "location_schedule_changed",
                "服务地点已迁址，原预约需要重新选择时间和地点" if relocated
                else "服务地点开放时段或区域已调整，原预约不再可用",
                changed_at, resources, force=relocated,
            )
        return [
            location_view(row, keys)
            for row in service_locations(ctx.db, grant.id, include_closed=True)
        ]


def _busy_query(first, last, now):
    first, last = utc(first), utc(last)
    order, booking = BenefitServiceOrder, YouthPartnerBooking
    start = func.coalesce(booking.blocking_start_at, order.scheduled_start_at)
    end = func.coalesce(booking.blocking_end_at, order.scheduled_end_at)
    return (
        select(order.assignee_user_id, start, end)
        .select_from(order)
        .outerjoin(booking, and_(booking.service_order_id == order.id, booking.is_del.is_(False)))
        .where(
            order.is_del.is_(False),
            order.status.in_(("reserved", "in_progress")),
            start < last,
            end > first,
            or_(
                booking.service_order_id.is_(None),
                _valid_youth_hold(now),
            ),
        )
        .order_by(start)
    )


def busy_windows(db, user_id, first, last, now, *, exclude_id=None):
    """普通预约和青年伙伴预约采用相同的服务者占用检测。"""
    order = BenefitServiceOrder
    query = _busy_query(first, last, now).where(order.assignee_user_id == user_id)
    if exclude_id is not None:
        query = query.where(order.id != exclude_id)
    return [(utc(a), utc(b)) for _, a, b in db.execute(query)]


@dataclass(frozen=True)
class ProviderBookingWindow:
    blocking_start: datetime
    blocking_end: datetime
    service_start: datetime
    service_end: datetime
    service_location_id: int | None


def cross_location_travel_gap() -> timedelta:
    return timedelta(minutes=get_settings().benefit_youth_partner_cross_location_travel_minutes)


def _provider_booking_query(first, last, now):
    """保留原有效占用规则，批量取得青年伙伴预约的主地点与服务起止时间。"""
    return _busy_query(first, last, now).add_columns(
        BenefitServiceOrder.scheduled_start_at,
        BenefitServiceOrder.scheduled_end_at,
        BenefitGrantServiceLocation.location_id,
    ).outerjoin(
        BenefitGrantServiceLocation,
        BenefitGrantServiceLocation.id == YouthPartnerBooking.location_id,
    )


def _provider_booking_window(start, end, service_start, service_end, location_id):
    return ProviderBookingWindow(
        utc(start), utc(end), utc(service_start), utc(service_end), location_id
    )


def _provider_conflict_windows(windows, location_id, before, after, travel_gap):
    """将已有预约转换为候选地点实际服务区间不可重叠的时间范围。"""
    conflicts = []
    for window in windows:
        # 既有占用含原预约前后缓冲，候选预约再满足自己的前后缓冲。
        start = window.blocking_start - after
        end = window.blocking_end + before
        if window.service_location_id is not None and window.service_location_id != location_id:
            # 跨地点间隔取固定通勤与两场原缓冲之和中的较大值，避免重复计入。
            start = min(start, window.service_start - travel_gap)
            end = max(end, window.service_end + travel_gap)
        conflicts.append((start, end))
    return _merged(conflicts)


def _valid_youth_hold(now):
    order, booking = BenefitServiceOrder, YouthPartnerBooking
    return or_(
        order.status == "in_progress",
        and_(booking.confirmed_at.is_(None), booking.confirm_by > now),
        and_(booking.confirmed_at.is_not(None), order.scheduled_end_at > now),
    )


def _youth_holds(first, last, now):
    order, booking = BenefitServiceOrder, YouthPartnerBooking
    return (
        select(order.scheduled_start_at, order.scheduled_end_at)
        .join(booking, booking.service_order_id == order.id)
        .where(
            order.is_del.is_(False),
            booking.is_del.is_(False),
            order.status.in_(("reserved", "in_progress")),
            order.scheduled_start_at < last,
            order.scheduled_end_at > first,
            _valid_youth_hold(now),
        )
    )


def recipient_windows(db, user_id, first, last, now):
    rows = db.execute(
        _youth_holds(first, last, now).where(BenefitServiceOrder.requested_by_user_id == user_id)
    )
    return [(utc(start), utc(end)) for start, end in rows]


def protected_youth_starts(db, user_id, first, last, now):
    query = (
        _youth_holds(first, last, now)
        .where(
            BenefitServiceOrder.assignee_user_id == user_id,
            BenefitServiceOrder.scheduled_start_at >= first,
        )
        .with_only_columns(BenefitServiceOrder.scheduled_start_at)
    )
    return {utc(start) for start in db.scalars(query)}


def _opening_query(first, last):
    model = YouthPartnerAvailability
    return (
        select(model).options(joinedload(model.location_links))
        .where(
            model.is_del.is_(False),
            model.starts_at < last,
            model.ends_at > first,
        )
        .order_by(model.starts_at, model.id)
    )


def _opening_rows(db, partner_id, first, last):
    return list(db.scalars(_opening_query(first, last).where(
        YouthPartnerAvailability.partner_id == partner_id
    )).unique())


def window_location_ids(row):
    if not row.locations_explicit:
        return None
    return sorted(link.service_location_id for link in row.location_links if not link.is_del)


def availability_plan(row):
    return utc(row.starts_at), utc(row.ends_at), window_location_ids(row)


def selected_location_windows(windows, location_id):
    return _merged([
        (start, end) for start, end, ids in windows if ids is None or location_id in ids
    ])


def load_selected_locations(db, partner, ids):
    """按统一地点主表校验伙伴所选地点，不依赖任意一份权益。"""
    if not ids:
        return {}
    rows = db.scalars(select(ServiceLocation).where(
        ServiceLocation.id.in_(ids), ServiceLocation.is_del.is_(False),
        ServiceLocation.is_open.is_(True), ServiceLocation.service_type == "benefit",
        ServiceLocation.area_code.in_(partner.service_area_codes),
    ).order_by(ServiceLocation.id).with_for_update()).all()
    result = {row.id: row for row in rows}
    if set(result) != set(ids):
        raise conflict("partner_location_unavailable", "所选地点已关闭、不存在或不在获批服务区域内")
    return result


def validate_location_windows(windows, locations):
    for start, end, ids in windows:
        if not ids:
            raise BenefitError(422, "partner_location_required", "每个开放时段须选择至少一个服务地点")
        for location_id in ids:
            if not any(a <= start and end <= b for a, b in location_open_windows(locations[location_id], start, end)):
                raise conflict("partner_location_hours_conflict", "所选时段不在地点的完整营业窗口内")


def protect_booked_locations(db, user_id, first, last, now, windows, error_code):
    order, booking = BenefitServiceOrder, YouthPartnerBooking
    # 服务者锁保护有效预约，检查具体主地点及完整占用区间。
    holds = db.execute(select(
        BenefitGrantServiceLocation.location_id, booking.blocking_start_at, booking.blocking_end_at
    ).select_from(booking).join(order, order.id == booking.service_order_id).join(
        BenefitGrantServiceLocation, BenefitGrantServiceLocation.id == booking.location_id
    ).where(
        order.assignee_user_id == user_id, order.is_del.is_(False), booking.is_del.is_(False),
        order.status.in_(("reserved", "in_progress")), _valid_youth_hold(now),
        booking.blocking_start_at < last, booking.blocking_end_at > first,
    ))
    for location_id, start, end in holds:
        if not any(a <= max(utc(start), first) and min(utc(end), last) <= b
                   for a, b in selected_location_windows(windows, location_id)):
            raise conflict(error_code, "不能移除已预约时段的服务地点")


def replace_availability_windows(ctx, partner_id, existing, first, last, windows):
    replacement = list(windows)
    for old in existing:
        start, end, ids = availability_plan(old)
        old.is_del = True
        stamp(old, ctx.actor_id)
        if start < first:
            replacement.append((start, first, ids))
        if end > last:
            replacement.append((last, end, ids))
    for start, end, ids in replacement:
        row = new_row(YouthPartnerAvailability, ctx.actor_id, partner_id=partner_id,
                      starts_at=start, ends_at=end, locations_explicit=ids is not None)
        row.location_links = [new_row(YouthPartnerAvailabilityLocation, ctx.actor_id,
                                      service_location_id=location_id) for location_id in (ids or [])]
        ctx.db.add(row)
    ctx.db.flush()


def _merged(ranges):
    merged = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def _subtract_ranges(open_ranges, closed_ranges):
    result = list(open_ranges)
    for close_start, close_end in closed_ranges:
        remaining = []
        for start, end in result:
            if close_end <= start or close_start >= end:
                remaining.append((start, end))
                continue
            if start < close_start:
                remaining.append((start, close_start))
            if close_end < end:
                remaining.append((close_end, end))
        result = remaining
    return result


def _intersect_ranges(left, right):
    intersections = []
    i = j = 0
    left, right = _merged(left), _merged(right)
    while i < len(left) and j < len(right):
        start, end = max(left[i][0], right[j][0]), min(left[i][1], right[j][1])
        if start < end:
            intersections.append((start, end))
        if left[i][1] <= right[j][1]:
            i += 1
        else:
            j += 1
    return intersections


def _local_opening_boundary(day, value, zone):
    # 全天开放和跨日营业的结束边界按地点当地日期推进。
    if value in ("24:00", "24:00:00"):
        return _day_bounds(day, zone)[1]
    return utc(datetime.combine(day, time.fromisoformat(value), tzinfo=zone))


def location_open_windows(location, first, last):
    """Expand the master location's weekly/holiday rules and subtract temporary closures."""
    if not location.is_open:
        return []
    zone = _zone(location.time_zone)
    first_day = first.astimezone(zone).date() - timedelta(days=1)
    last_day = last.astimezone(zone).date() + timedelta(days=1)
    weekly = location.weekly_opening_hours or {}
    holidays = location.holiday_opening_overrides or {}
    temporary = location.temporary_closures or {}
    ranges = []
    day = first_day
    while day <= last_day:
        day_key = day.isoformat()
        if day_key in holidays:
            windows = holidays[day_key]
        else:
            # [删除-旧] 未设置每周营业时间时默认全天开放。
            windows = weekly.get(str(day.isoweekday()), [])
        ranges_for_day = [
            (
                _local_opening_boundary(day, window["start"], zone),
                _local_opening_boundary(day, window["end"], zone),
            )
            for window in windows
        ]
        closure = temporary.get(day_key)
        if closure:
            if closure.get("closed_all_day"):
                ranges_for_day = []
            else:
                closed = [
                    (
                        _local_opening_boundary(day, window["start"], zone),
                        _local_opening_boundary(day, window["end"], zone),
                    )
                    for window in closure.get("intervals", [])
                ]
                ranges_for_day = _subtract_ranges(ranges_for_day, closed)
        ranges.extend(ranges_for_day)
        day += timedelta(days=1)
    return _merged(ranges)


def _day_bounds(day, zone):
    return tuple(
        utc(datetime.combine(day + timedelta(days=i), time.min, tzinfo=zone)) for i in (0, 1)
    )


def _zone(value):
    try:
        return zone_for(value)
    except ValueError as exc:
        raise BenefitError(422, "invalid_time_zone", str(exc)) from exc


def _published_bounds(partner, first, last):
    zone = _zone(partner.calendar_time_zone)
    return first.astimezone(zone).date(), (last - timedelta(microseconds=1)).astimezone(zone).date()


def _published_query(start_day, end_day):
    day = YouthPartnerCalendarDay
    return select(day).where(
        day.schedule_date.between(start_day, end_day),
        day.is_del.is_(False),
    )


def published_days(db, partner, first, last):
    if not partner.calendar_time_zone:
        return {}
    start_day, end_day = _published_bounds(partner, first, last)
    return {
        row.schedule_date: row
        for row in db.scalars(
            _published_query(start_day, end_day).where(
                YouthPartnerCalendarDay.partner_id == partner.id
            )
        )
    }


def schedule(ctx, day, time_zone, body=None):
    zone = _zone(time_zone)
    now = now_utc()
    today = now.astimezone(zone).date()
    if day is not None and not today <= day < today + timedelta(days=HORIZON_DAYS):
        raise BenefitError(422, "invalid_schedule_day", "仅支持未来 7 个日历日")
    first, last = _day_bounds(day or today, zone)
    if day is None:
        last, _ = _day_bounds(today + timedelta(days=HORIZON_DAYS), zone)
    with ctx.db.begin():
        ctx.require_platform("provider")
        row = partner_for_user(ctx)
        if row.status != "approved":
            raise missing()
        if body is not None and ctx.actor_id not in BenefitOrderService.lock_providers(
            ctx.db, None, ctx.actor_id
        ):
            raise missing()
        existing = _opening_rows(ctx.db, row.id, first, last)
        busy = busy_windows(ctx.db, row.user_id, first, last, now)
        if body is not None:
            # 发布可能在等待岗位锁时改变了日历时区。
            ctx.db.refresh(row)
            if published_days(ctx.db, row, first, last):
                raise conflict("calendar_day_managed", "请通过新版预约日历修改已发布日期")
            windows = [(utc(item.starts_at), utc(item.ends_at), item.service_location_ids) for item in body.windows]
            if any(start < first or end > last for start, end, _ in windows):
                raise BenefitError(422, "invalid_schedule_window", "开放时段须位于所选日期内")
            from app.services.service_location_changes import lock_location_change_resources, suspend_schedule_conflicts

            resources = lock_location_change_resources(ctx.db, None, now, partner_id=row.id)
            locations = load_selected_locations(ctx.db, row, {location_id for _, _, ids in windows for location_id in ids})
            validate_location_windows(windows, locations)
            suspend_schedule_conflicts(ctx, row, first, last, windows, now, resources)
            busy = busy_windows(ctx.db, row.user_id, first, last, now)
            merged = _merged([(start, end) for start, end, _ in windows])
            # 一天的替换保留跨边界历史部分，也保留已预约的有效占用。
            for start, end in busy:
                if end > now and not any(
                    a <= max(start, first) and min(end, last) <= b for a, b in merged
                ):
                    raise conflict("appointment_slot_unavailable", "不能移除已预约的时段")
            protect_booked_locations(ctx.db, row.user_id, first, last, now, windows, "appointment_slot_unavailable")
            replace_availability_windows(ctx, row.id, existing, first, last, windows)
            existing = _opening_rows(ctx.db, row.id, first, last)
        return {
            "time_zone": time_zone,
            "available_windows": [
                {
                    "starts_at": max(utc(row.starts_at), first),
                    "ends_at": min(utc(row.ends_at), last),
                    "service_location_ids": window_location_ids(row),
                }
                for row in existing
            ],
            "occupied_windows": [
                {"starts_at": max(a, first), "ends_at": min(b, last)} for a, b in busy
            ],
        }


def public_partners():
    return (
        select(YouthPartnerProfile)
        .join(User, User.id == YouthPartnerProfile.user_id)
        .join(
            BenefitStaff,
            BenefitStaff.user_id == YouthPartnerProfile.user_id,
        )
        .where(
            YouthPartnerProfile.is_del.is_(False),
            YouthPartnerProfile.status == "approved",
            User.is_del.is_(False),
            BenefitStaff.role == "provider",
            BenefitStaff.status == "active",
            BenefitStaff.is_del.is_(False),
        )
    )


def eligible_partners(version_id):
    return (
        public_partners()
        .join(
            YouthPartnerService,
            YouthPartnerService.partner_id == YouthPartnerProfile.id,
        )
        .where(
            YouthPartnerService.is_del.is_(False),
            YouthPartnerService.status == "approved",
            YouthPartnerService.service_version_id == version_id,
        )
    )


def _serves_area(partner, area_code):
    return area_code in partner.service_area_codes


def eligible_partner(ctx, version_id, partner_id, area_code=None):
    row = ctx.db.scalar(
        eligible_partners(version_id)
        .where(YouthPartnerProfile.id == partner_id)
        .execution_options(populate_existing=True)
    )
    if row is None or (area_code is not None and not _serves_area(row, area_code)):
        raise missing()
    return row


def partner_locations(partner, locations):
    """仅返回伙伴获批区域内的权益地点，沿用权益配置顺序。"""
    return [location for location in locations if _serves_area(partner, location.area_code)]


def partner_calendar_zone(partner):
    return _zone(partner.calendar_time_zone or DEFAULT_CALENDAR_ZONE)


def schedule_bounds(location, now):
    zone = _zone(location.time_zone)
    today = now.astimezone(zone).date()
    first, _ = _day_bounds(today, zone)
    last, _ = _day_bounds(today + timedelta(days=HORIZON_DAYS), zone)
    return zone, first, last


@dataclass
class BookingScheduleData:
    openings: dict[int, list[tuple[datetime, datetime, list[int] | None]]]
    published: dict[int, dict[date, YouthPartnerCalendarDay]]
    provider_busy: dict[int, list[ProviderBookingWindow]]
    customer_busy: list[tuple[datetime, datetime]]


def load_booking_schedule_data(db, partners, locations, grant, now):
    """批量读取各地点时区和通勤缓冲覆盖的时间范围。"""
    openings, published, provider_busy = defaultdict(list), defaultdict(dict), defaultdict(list)
    if not partners or not locations:
        return BookingScheduleData(openings, published, provider_busy, [])

    bounds = [(location, *schedule_bounds(location, now)[1:]) for location in locations]
    first = min(start for _, start, _ in bounds)
    last = max(end for _, _, end in bounds)
    extended_first = min(
        start - timedelta(minutes=location.travel_before_minutes)
        for location, start, _ in bounds
    )
    extended_last = max(
        end + timedelta(minutes=location.travel_after_minutes)
        for location, _, end in bounds
    )
    partner_ids = [partner.id for partner in partners]
    user_ids = [partner.user_id for partner in partners]
    for row in db.scalars(
        _opening_query(extended_first, extended_last).where(
            YouthPartnerAvailability.partner_id.in_(partner_ids)
        )
    ).unique():
        openings[row.partner_id].append(availability_plan(row))

    calendar_partners = [partner for partner in partners if partner.calendar_time_zone]
    if calendar_partners:
        date_bounds = [_published_bounds(partner, first, last) for partner in calendar_partners]
        for row in db.scalars(
            _published_query(
                min(start for start, _ in date_bounds), max(end for _, end in date_bounds)
            ).where(YouthPartnerCalendarDay.partner_id.in_([p.id for p in calendar_partners]))
        ):
            published[row.partner_id][row.schedule_date] = row
    travel_gap = cross_location_travel_gap()
    for user_id, start, end, service_start, service_end, master_id in db.execute(
        _provider_booking_query(
            min(extended_first, first - travel_gap),
            max(extended_last, last + travel_gap),
            now,
        ).where(BenefitServiceOrder.assignee_user_id.in_(user_ids))
    ):
        provider_busy[user_id].append(
            _provider_booking_window(start, end, service_start, service_end, master_id)
        )
    customer_busy = recipient_windows(db, grant.recipient_user_id, first, last, now)
    return BookingScheduleData(openings, published, provider_busy, customer_busy)


def _overlapping_windows(windows, first, last):
    return [(start, end) for start, end in windows if start < last and end > first]


def _start_times(first, last, zone, calendar_zone, managed, openings, before, after, duration):
    published = sorted(utc(start) for row in managed.values() for start in row.booking_starts)
    for origin, close in openings:
        lower, upper = max(first, origin + before), min(last, close - after) - duration
        if lower > upper:
            continue
        candidates = {start for start in published if lower <= start <= upper}
        # 旧版只按地点时区的 15 分钟步长生成，显式发布的日期只使用库中时间。
        local = lower.astimezone(zone)
        start = utc(local.replace(minute=local.minute // 15 * 15, second=0, microsecond=0))
        if start < lower:
            start += STEP
        while start <= upper:
            if start.astimezone(calendar_zone).date() not in managed:
                candidates.add(start)
            start += STEP
        yield from sorted(candidates)


def classify_slots(db, partner, location, version, grant, now, *, balance=None, schedule_data=None):
    zone, first, last = schedule_bounds(location, now)
    duration = timedelta(minutes=version.offline_duration_minutes)
    before = timedelta(minutes=location.travel_before_minutes)
    after = timedelta(minutes=location.travel_after_minutes)
    travel_gap = cross_location_travel_gap()
    if schedule_data is None:
        opening = selected_location_windows(
            [availability_plan(row) for row in _opening_rows(db, partner.id, first - before, last + after)],
            location.location_id,
        )
        managed = published_days(db, partner, first, last)
        provider_busy = [
            _provider_booking_window(start, end, service_start, service_end, master_id)
            for _, start, end, service_start, service_end, master_id in db.execute(
                _provider_booking_query(
                    first - max(before, travel_gap), last + max(after, travel_gap), now
                ).where(BenefitServiceOrder.assignee_user_id == partner.user_id)
            )
        ]
        customer_busy = recipient_windows(db, grant.recipient_user_id, first, last, now)
    else:
        # 使用与单伙伴查询一致的各地点边界裁剪批量读取的数据。
        opening = _overlapping_windows(selected_location_windows(
            schedule_data.openings.get(partner.id, []), location.location_id
        ), first - before, last + after)
        managed = {}
        if partner.calendar_time_zone:
            start_day, end_day = _published_bounds(partner, first, last)
            managed = {
                day: row
                for day, row in schedule_data.published.get(partner.id, {}).items()
                if start_day <= day <= end_day
            }
        provider_busy = schedule_data.provider_busy.get(partner.user_id, [])
        customer_busy = _overlapping_windows(schedule_data.customer_busy, first, last)
    opening = _intersect_ranges(
        opening,
        location_open_windows(
            location,
            first - timedelta(minutes=location.travel_before_minutes),
            last + timedelta(minutes=location.travel_after_minutes),
        ),
    )
    calendar_zone = _zone(partner.calendar_time_zone) if partner.calendar_time_zone else zone
    valid_from, valid_until = utc(grant.valid_from), utc(grant.valid_until)
    no_quota = (
        balance is not None and balance.used_count + balance.reserved_count >= balance.granted_count
    )
    conflicts = _provider_conflict_windows(
        provider_busy, location.location_id, before, after, travel_gap
    )
    for start in _start_times(
        max(first, now), last, zone, calendar_zone, managed, opening, before, after, duration
    ):
        finish = start + duration
        status, reason = "available", None
        if any(a < finish and start < b for a, b in conflicts):
            status = "occupied"
        else:
            if start <= now + MIN_LEAD:
                reason = "booking_cutoff"
            elif not valid_from <= now < valid_until or finish > valid_until:
                reason = "benefit_not_active"
            elif no_quota:
                reason = "benefit_quota_exhausted"
            elif any(a < finish and start < b for a, b in customer_busy):
                reason = "recipient_schedule_conflict"
            if reason:
                status = "unavailable"
        yield {"starts_at": start, "ends_at": finish, "status": status, "reason": reason}


def available_slots(db, partner, location, version, grant, now, *, first_only=False, schedule_data=None):
    for slot in classify_slots(db, partner, location, version, grant, now, schedule_data=schedule_data):
        if slot["status"] == "available":
            yield {key: slot[key] for key in ("starts_at", "ends_at")}
            if first_only:
                return


def partner_booking_slots(
    db, partner, locations, version, grant, now, *, balance=None, first_only=False, schedule_data=None
):
    """按伙伴日历时区筛选时段，相同计算规则的地点共用一次排班查询。"""
    zone = partner_calendar_zone(partner)
    today = now.astimezone(zone).date()
    end_day = today + timedelta(days=HORIZON_DAYS)
    if schedule_data is None:
        schedule_data = load_booking_schedule_data(db, [partner], locations, grant, now)
    by_rule = defaultdict(list)
    booked_location_ids = {
        window.service_location_id for window in schedule_data.provider_busy.get(partner.user_id, [])
    }
    for location in locations:
        rule = (
            location.time_zone,
            location.travel_before_minutes,
            location.travel_after_minutes,
            json.dumps(location.weekly_opening_hours, sort_keys=True),
            json.dumps(location.holiday_opening_overrides, sort_keys=True),
            json.dumps(location.temporary_closures, sort_keys=True),
            tuple(selected_location_windows(schedule_data.openings.get(partner.id, []), location.location_id)),
            # 同一地点预约与跨地点预约有不同的通勤约束，不能错误共享计算结果。
            location.location_id if location.location_id in booked_location_ids else None,
        )
        by_rule[rule].append(location)

    for group in by_rule.values():
        location_ids = [location.id for location in group]
        for slot in classify_slots(
            db, partner, group[0], version, grant, now, balance=balance, schedule_data=schedule_data
        ):
            day = slot["starts_at"].astimezone(zone).date()
            if slot["status"] == "available" and today <= day < end_day:
                yield slot, location_ids
                if first_only:
                    break


def get_slots(ctx, balance_id, partner_id, location_id):
    with ctx.db.begin():
        _, grant, version = balance_for(ctx, balance_id)
        location = location_for(ctx, grant.id, location_id)
        partner = eligible_partner(ctx, version.id, partner_id, location.area_code)
        return {
            "time_zone": location.time_zone,
            "location_id": location.id,
            "grant_location_id": location.id,
            "service_location_id": location.location_id,
            "slots": list(available_slots(ctx.db, partner, location, version, grant, now_utc())),
        }


def rating_stats(db, partner_ids):
    booking, order, rating = YouthPartnerBooking, BenefitServiceOrder, YouthPartnerRating
    return {
        row[0]: row[1:]
        for row in db.execute(
            select(
                booking.partner_id,
                func.count(order.id),
                func.avg(rating.score),
                func.count(rating.score),
            )
            .join(order, order.id == booking.service_order_id)
            .outerjoin(rating, and_(rating.service_order_id == order.id, rating.is_del.is_(False)))
            .where(
                booking.partner_id.in_(partner_ids),
                booking.is_del.is_(False),
                order.is_del.is_(False),
                order.status == "completed",
            )
            .group_by(booking.partner_id)
        )
    }


def availability_label(start, now, zone):
    day, today = start.astimezone(zone).date(), now.astimezone(zone).date()
    if day == today:
        return "today"
    if day == today + timedelta(days=1):
        return "tomorrow"
    return "this_week" if day <= today + timedelta(days=6 - today.weekday()) else "later"


def earliest_partner_availability(
    db, partner, locations, version, grant, now, *, balance, location=None, schedule_data=None
):
    """列表与详情共用的最早可约时间和展示标签。"""
    if not locations:
        return None, None
    if location is not None:
        slot = next(
            available_slots(
                db, partner, location, version, grant, now, first_only=True, schedule_data=schedule_data
            ),
            None,
        )
        zone = _zone(location.time_zone)
    else:
        slot = min(
            (
                candidate
                for candidate, _ in partner_booking_slots(
                    db, partner, locations, version, grant, now,
                    balance=balance, first_only=True, schedule_data=schedule_data,
                )
            ),
            default=None,
            key=lambda candidate: candidate["starts_at"],
        )
        zone = partner_calendar_zone(partner)
    if slot is None:
        return None, None
    earliest = slot["starts_at"]
    return earliest, availability_label(earliest, now, zone)


def public_service_labels(db, page_ids, current_version_id=None):
    service_labels = defaultdict(list)
    for partner_id, service_id, name in db.execute(
        select(YouthPartnerService.partner_id, BenefitServiceVersion.id, BenefitServiceVersion.name)
        .join(
            BenefitServiceVersion,
            BenefitServiceVersion.id == YouthPartnerService.service_version_id,
        )
        .where(
            YouthPartnerService.partner_id.in_(page_ids),
            YouthPartnerService.is_del.is_(False),
            YouthPartnerService.status == "approved",
            BenefitServiceVersion.is_del.is_(False),
            or_(
                BenefitServiceVersion.status == "published",
                BenefitServiceVersion.id == current_version_id,
            ),
        )
        .order_by(BenefitServiceVersion.id)
    ):
        service_labels[partner_id].append({"service_version_id": service_id, "name": name})
    return service_labels


def list_partners(
    ctx, storage, balance_id, page, size, location_id, keyword, tag, today_only, sort
):
    # [删除-旧] “今日可约”曾要求 location_id。现在可通过权益地点集合查档期。
    with ctx.db.begin():
        balance, grant, version = balance_for(ctx, balance_id)
        location = location_for(ctx, grant.id, location_id) if location_id else None
        locations = [location] if location else service_locations(ctx.db, grant.id)
        if not locations:
            return page_data([], page, size, 0)
        stmt = eligible_partners(version.id).where(YouthPartnerProfile.user_id != ctx.actor_id)
        if keyword:
            stmt = stmt.where(
                or_(
                    YouthPartnerProfile.display_name.icontains(keyword, autoescape=True),
                    YouthPartnerProfile.major.icontains(keyword, autoescape=True),
                )
            )
        candidates = []
        for partner in ctx.db.scalars(stmt.order_by(YouthPartnerProfile.id)):
            if tag and tag not in partner.tags:
                continue
            allowed = partner_locations(partner, locations)
            if allowed:
                candidates.append((partner, allowed))
        stats = {}
        offset = (page - 1) * size
        total = len(candidates)
        if sort == "rating_desc":
            stats = rating_stats(ctx.db, [partner.id for partner, _ in candidates])
            candidates.sort(
                key=lambda candidate: (
                    -(stats.get(candidate[0].id, (0, None, 0))[1] or 0),
                    candidate[0].id,
                )
            )
        if not today_only:
            candidates = candidates[offset : offset + size]
        if not candidates:
            return page_data([], page, size, 0 if today_only else total)
        now = now_utc()
        # 普通列表在分页后读取档期，「今日可约」按筛选条件先计算候选。
        location_by_id = {
            place.id: place for _, allowed in candidates for place in allowed
        }
        schedule_data = load_booking_schedule_data(
            ctx.db, [partner for partner, _ in candidates], list(location_by_id.values()), grant, now
        )
        eligible = []
        for partner, allowed in candidates:
            # [修改] 与伙伴详情共用可约摘要。
            earliest, label = earliest_partner_availability(
                ctx.db, partner, allowed, version, grant, now,
                balance=balance, location=location, schedule_data=schedule_data,
            )
            if not today_only or label == "today":
                eligible.append((partner, earliest, label))
        if today_only:
            total = len(eligible)
            eligible = eligible[offset : offset + size]
        page_ids = [partner.id for partner, _, _ in eligible]
        if not page_ids:
            return page_data([], page, size, total)
        if sort != "rating_desc":
            stats = rating_stats(ctx.db, page_ids)
        service_labels = public_service_labels(ctx.db, page_ids, version.id)
        photo_ids = {p.photo_asset_id for p, _, _ in eligible if p.photo_asset_id is not None}
        photos = {
            asset.id: asset
            for asset in ctx.db.scalars(select(MediaAsset).where(MediaAsset.id.in_(photo_ids)))
        } if photo_ids else {}
        results = []
        for partner, earliest, label in eligible:
            count, mean, rating_count = stats.get(partner.id, (0, None, 0))
            results.append(
                {
                    **render_public_profile(partner, photos.get(partner.photo_asset_id), storage),
                    "partner_id": partner.id,
                    "service_version_id": version.id,
                    "services": service_labels[partner.id],
                    "completed_service_count": count,
                    "average_rating": round(float(mean), 2) if mean is not None else None,
                    "rating_count": rating_count,
                    "earliest_start_at": earliest,
                    "availability_label": label,
                }
            )
        return page_data(results, page, size, total)
