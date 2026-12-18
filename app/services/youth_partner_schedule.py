"""[新增] 线下地点、青年伙伴开放时段与可约查询。"""

import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from sqlalchemy import and_, func, or_, select

from app.models import (
    BenefitBalance,
    BenefitBatchContact,
    BenefitGrant,
    BenefitGrantServiceLocation,
    BenefitIssueRequest,
    BenefitPackageItem,
    BenefitPurchaseBatch,
    BenefitServiceOrder,
    BenefitServiceVersion,
    BenefitStaff,
    MediaAsset,
    User,
    YouthPartnerAvailability,
    YouthPartnerBooking,
    YouthPartnerCalendarDay,
    YouthPartnerProfile,
    YouthPartnerRating,
    YouthPartnerService,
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


def location_for(ctx, grant_id, location_id, *, lock=False):
    stmt = select(BenefitGrantServiceLocation).where(
        BenefitGrantServiceLocation.id == location_id,
        BenefitGrantServiceLocation.grant_id == grant_id,
        BenefitGrantServiceLocation.is_del.is_(False),
    )
    row = ctx.db.scalar(stmt.with_for_update() if lock else stmt)
    if row is None:
        raise missing()
    return row


def service_locations(db, grant_id):
    model = BenefitGrantServiceLocation
    return list(
        db.scalars(
            select(model)
            .where(model.grant_id == grant_id, model.is_del.is_(False))
            .order_by(model.sort_order, model.id)
        )
    )


def location_view(row, keys):
    return {
        **display(row, LOCATION_FIELDS),
        **json.loads(keys.open(row.crypto_key_version, "benefit-location", row.address_ciphertext)),
    }


def locations_for_balance(ctx, balance_id):
    with ctx.db.begin():
        _, grant, _ = balance_for(ctx, balance_id, require_available=False)
        keys = BenefitKeys()
        return [location_view(row, keys) for row in service_locations(ctx.db, grant.id)]


def manage_locations(ctx, enterprise_id, grant_id, body=None):
    with ctx.db.begin():
        _, member = ctx.enterprise(enterprise_id, "admin", "issuer", "support")
        grant = active_row(ctx.db, BenefitGrant, grant_id, lock=body is not None)
        issue = active_row(ctx.db, BenefitIssueRequest, grant.issue_request_id)
        batch = active_row(ctx.db, BenefitPurchaseBatch, issue.purchase_batch_id)
        if batch.enterprise_id != enterprise_id:
            raise missing()
        contact = ctx.db.get(BenefitBatchContact, (batch.id, member.id))
        if (
            member.role != "admin"
            and issue.issued_by_user_id != ctx.actor_id
            and (contact is None or contact.is_del)
        ):
            raise forbidden()
        keys = BenefitKeys()
        rows = service_locations(ctx.db, grant.id)
        if body is None:
            return [location_view(row, keys) for row in rows]
        if grant.status not in ("issued", "claimed"):
            raise conflict("benefit_location_unavailable", "当前发放记录不可维护服务地点")
        unchanged = {row.id: row for row in rows}
        for item in body.items:
            if item.id is None:
                row = new_row(BenefitGrantServiceLocation, ctx.actor_id, grant_id=grant_id)
                ctx.db.add(row)
            else:
                row = unchanged.pop(item.id, None)
                if row is None:
                    raise missing()
            for field in LOCATION_FIELDS.split()[1:]:
                setattr(row, field, getattr(item, field))
            private = {"address": item.address, "arrival_notes": item.arrival_notes}
            row.crypto_key_version = keys.current
            row.address_ciphertext = keys.seal(
                keys.current, "benefit-location", json.dumps(private)
            )
            stamp(row, ctx.actor_id)
        for row in unchanged.values():
            row.is_del = True
            stamp(row, ctx.actor_id)
        ctx.db.flush()
        return [location_view(row, keys) for row in service_locations(ctx.db, grant.id)]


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
        select(model)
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
    )))


def _merged(ranges):
    merged = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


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
            windows = _merged([(utc(item.starts_at), utc(item.ends_at)) for item in body.windows])
            if any(start < first or end > last for start, end in windows):
                raise BenefitError(422, "invalid_schedule_window", "开放时段须位于所选日期内")
            # 一天的替换保留跨边界历史部分，也保留已预约的有效占用。
            for start, end in busy:
                if end > now and not any(
                    a <= max(start, first) and min(end, last) <= b for a, b in windows
                ):
                    raise conflict("appointment_slot_unavailable", "不能移除已预约的时段")
            for old in existing:
                old.is_del = True
                stamp(old, ctx.actor_id)
                if utc(old.starts_at) < first:
                    windows.append((utc(old.starts_at), first))
                if utc(old.ends_at) > last:
                    windows.append((last, utc(old.ends_at)))
            for start, end in windows:
                ctx.db.add(
                    new_row(
                        YouthPartnerAvailability,
                        ctx.actor_id,
                        partner_id=row.id,
                        starts_at=start,
                        ends_at=end,
                    )
                )
            ctx.db.flush()
            existing = _opening_rows(ctx.db, row.id, first, last)
        return {
            "time_zone": time_zone,
            "available_windows": [
                {
                    "starts_at": max(utc(row.starts_at), first),
                    "ends_at": min(utc(row.ends_at), last),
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
    openings: dict[int, list[tuple[datetime, datetime]]]
    published: dict[int, dict[date, YouthPartnerCalendarDay]]
    provider_busy: dict[int, list[tuple[datetime, datetime]]]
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
    ):
        openings[row.partner_id].append((utc(row.starts_at), utc(row.ends_at)))

    calendar_partners = [partner for partner in partners if partner.calendar_time_zone]
    if calendar_partners:
        date_bounds = [_published_bounds(partner, first, last) for partner in calendar_partners]
        for row in db.scalars(
            _published_query(
                min(start for start, _ in date_bounds), max(end for _, end in date_bounds)
            ).where(YouthPartnerCalendarDay.partner_id.in_([p.id for p in calendar_partners]))
        ):
            published[row.partner_id][row.schedule_date] = row
    for user_id, start, end in db.execute(
        _busy_query(extended_first, extended_last, now).where(
            BenefitServiceOrder.assignee_user_id.in_(user_ids)
        )
    ):
        provider_busy[user_id].append((utc(start), utc(end)))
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
    if schedule_data is None:
        opening = _merged([
            (utc(row.starts_at), utc(row.ends_at))
            for row in _opening_rows(db, partner.id, first - before, last + after)
        ])
        managed = published_days(db, partner, first, last)
        provider_busy = busy_windows(db, partner.user_id, first - before, last + after, now)
        customer_busy = recipient_windows(db, grant.recipient_user_id, first, last, now)
    else:
        # 使用与单伙伴查询一致的各地点边界裁剪批量读取的数据。
        opening = _merged(_overlapping_windows(
            schedule_data.openings.get(partner.id, []), first - before, last + after
        ))
        managed = {}
        if partner.calendar_time_zone:
            start_day, end_day = _published_bounds(partner, first, last)
            managed = {
                day: row
                for day, row in schedule_data.published.get(partner.id, {}).items()
                if start_day <= day <= end_day
            }
        provider_busy = _overlapping_windows(
            schedule_data.provider_busy.get(partner.user_id, []), first - before, last + after
        )
        customer_busy = _overlapping_windows(schedule_data.customer_busy, first, last)
    calendar_zone = _zone(partner.calendar_time_zone) if partner.calendar_time_zone else zone
    valid_from, valid_until = utc(grant.valid_from), utc(grant.valid_until)
    no_quota = (
        balance is not None and balance.used_count + balance.reserved_count >= balance.granted_count
    )
    for start in _start_times(
        max(first, now), last, zone, calendar_zone, managed, opening, before, after, duration
    ):
        finish = start + duration
        status, reason = "available", None
        if any(a < finish + after and start - before < b for a, b in provider_busy):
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
    for location in locations:
        rule = (location.time_zone, location.travel_before_minutes, location.travel_after_minutes)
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
