"""[新增] 保存模板和每日档期，并按地点渲染预约日历。"""

from datetime import date, datetime, time, timedelta

from sqlalchemy import select

from app.models import (
    YouthPartnerAvailabilityTemplate,
    YouthPartnerCalendarDay,
)
from app.services.benefit_common import (
    BenefitError,
    BenefitKeys,
    conflict,
    missing,
    new_row,
    now_utc,
    stamp,
    utc,
)
from app.services.benefit_orders import BenefitOrderService
from app.services.service_location_changes import lock_location_change_resources, suspend_schedule_conflicts
from app.services.youth_partner_profiles import partner_for_user
from app.services.youth_partner_schedule import (
    DEFAULT_CALENDAR_ZONE,
    HORIZON_DAYS,
    _day_bounds,
    _merged,
    _opening_rows,
    _zone,
    availability_plan,
    balance_for,
    busy_windows,
    classify_slots,
    eligible_partner,
    location_for,
    location_view,
    load_selected_locations,
    partner_booking_slots,
    partner_calendar_zone,
    partner_locations,
    protected_youth_starts,
    protect_booked_locations,
    published_days,
    service_locations,
    replace_availability_windows,
    validate_location_windows,
)

TEMPLATE_KINDS = ("workday", "restday")


def _partner(ctx, *, write=False):
    if write:
        if ctx.actor_id not in BenefitOrderService.lock_providers(ctx.db, None, ctx.actor_id):
            raise missing()
    else:
        ctx.require_platform("provider")
    row = partner_for_user(ctx)
    if row.status != "approved":
        raise missing()
    return row


def _minutes(value):
    hour, minute = map(int, value.split(":"))
    return hour * 60 + minute


def _clock(minutes):
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _local_plan(body):
    return (
        [
            {"start_minute": _minutes(w.start_local), "end_minute": _minutes(w.end_local),
             "service_location_ids": w.service_location_ids}
            for w in body.windows
        ],
        [_minutes(value) for value in body.booking_start_times],
    )


def _template_view(kind, row):
    is_configured = row is not None and not row.is_del
    return {
        "kind": kind,
        "is_configured": is_configured,
        "windows": [
            {"start_local": _clock(w["start_minute"]), "end_local": _clock(w["end_minute"]),
             "service_location_ids": w.get("service_location_ids")}
            for w in row.windows
        ]
        if is_configured
        else [],
        "booking_start_times": [_clock(m) for m in row.booking_start_minutes]
        if is_configured
        else [],
        "updated_at": utc(row.updated_at) if is_configured else None,
    }


def list_templates(ctx):
    with ctx.db.begin():
        partner = _partner(ctx)
        table = YouthPartnerAvailabilityTemplate
        rows = ctx.db.scalars(select(table).where(table.partner_id == partner.id))
        by_kind = {row.kind: row for row in rows}
        return {"items": [_template_view(kind, by_kind.get(kind)) for kind in TEMPLATE_KINDS]}


def save_template(ctx, kind, body):
    with ctx.db.begin():
        partner = _partner(ctx, write=True)
        load_selected_locations(ctx.db, partner, {location_id for w in body.windows for location_id in w.service_location_ids})
        table = YouthPartnerAvailabilityTemplate
        row = ctx.db.get(table, (partner.id, kind))
        if row is None:
            row = new_row(table, ctx.actor_id, partner_id=partner.id, kind=kind)
            ctx.db.add(row)
        row.windows, row.booking_start_minutes = _local_plan(body)
        row.is_del = False
        stamp(row, ctx.actor_id)
        return _template_view(kind, row)


def _publication_zone(partner, requested):
    if requested is not None and partner.calendar_time_zone not in (None, requested):
        raise conflict("calendar_time_zone_conflict", "已发布日历的时区固定")
    return _zone(partner.calendar_time_zone or requested or DEFAULT_CALENDAR_ZONE)


def _editable_date(day, zone, now):
    if day < now.astimezone(zone).date() or day == date.max:
        raise BenefitError(422, "invalid_schedule_day", "只可发布当天或以后的有效日期")


def _absolute(day, minute, zone):
    local = datetime.combine(day, time.min) + timedelta(minutes=minute)
    converted = {utc(local.replace(tzinfo=zone, fold=fold)) for fold in (0, 1)}
    valid = [
        candidate
        for candidate in converted
        if candidate.astimezone(zone).replace(tzinfo=None) == local
    ]
    if len(valid) != 1:
        raise BenefitError(422, "invalid_calendar_local_time", "该日期的本地时间不存在或有歧义")
    return valid[0]


def _dated_plan(day, windows, starts, zone):
    ranges = [
        (_absolute(day, w["start_minute"], zone), _absolute(day, w["end_minute"], zone), w.get("service_location_ids"))
        for w in windows
    ]
    return ranges, [_absolute(day, minute, zone) for minute in starts]


def _day_output(day, row, openings, busy, zone):
    first, last = _day_bounds(day, zone)
    windows = [
        {
            "start_local": max(a, first).astimezone(zone).strftime("%H:%M"),
            "end_local": "24:00" if b >= last else b.astimezone(zone).strftime("%H:%M"),
            "service_location_ids": ids,
        }
        for a, b, ids in openings
        if a < last and first < b
    ]
    occupied = [
        {"starts_at": max(a, first), "ends_at": min(b, last)}
        for a, b in busy
        if a < last and first < b
    ]
    if row:
        status = "published" if windows else "closed"
        version = row.version
        starts = [utc(value).astimezone(zone).strftime("%H:%M") for value in row.booking_starts]
    else:
        status = "legacy" if windows else "unset"
        version, starts = 0, []
    return {
        "date": day,
        "status": status,
        "version": version,
        "windows": windows,
        "booking_start_times": starts,
        "occupied_windows": occupied,
    }


def get_calendar(ctx, from_date, to_date):
    days = (to_date - from_date).days + 1
    if from_date == date.min or to_date == date.max or not 1 <= days <= 31:
        raise BenefitError(422, "invalid_calendar_range", "请选择最多 31 天的有效日期范围")
    with ctx.db.begin():
        partner = _partner(ctx)
        zone = _publication_zone(partner, None)
        first = _day_bounds(from_date, zone)[0]
        last = _day_bounds(to_date, zone)[1]
        published = published_days(ctx.db, partner, first, last)
        openings = [
            availability_plan(row)
            for row in _opening_rows(ctx.db, partner.id, first, last)
        ]
        busy = busy_windows(ctx.db, partner.user_id, first, last, now_utc())
        return {
            "time_zone": zone.key,
            "days": [
                _day_output(day, published.get(day), openings, busy, zone)
                for day in (from_date + timedelta(days=i) for i in range(days))
            ],
        }


def _publish(ctx, partner, day, zone, version, windows, starts, now, resources, locations=None):
    db = ctx.db
    _editable_date(day, zone, now)
    first, last = _day_bounds(day, zone)
    published = db.get(YouthPartnerCalendarDay, (partner.id, day))
    current = published.version if published and not published.is_del else 0
    if version != current:
        raise conflict("calendar_version_conflict", "档期已更新，请刷新后再保存")
    ranges, starts = _dated_plan(day, windows, starts, zone)
    if locations is None:
        locations = load_selected_locations(db, partner, {location_id for _, _, ids in ranges for location_id in (ids or [])})
    validate_location_windows(ranges, locations)
    suspend_schedule_conflicts(ctx, partner, first, last, ranges, now, resources, starts=set(starts))
    busy = busy_windows(db, partner.user_id, first, last, now)
    protected = protected_youth_starts(db, partner.user_id, first, last, now)
    merged = _merged([(a, b) for a, b, _ in ranges])
    if not protected <= set(starts) or any(
        end > now and not any(a <= max(start, first) and min(end, last) <= b for a, b in merged)
        for start, end in busy
    ):
        raise conflict("appointment_slot_in_use", "修改会影响已预约的时段")

    protect_booked_locations(db, partner.user_id, first, last, now, ranges, "appointment_slot_in_use")
    replace_availability_windows(ctx, partner.id, _opening_rows(db, partner.id, first, last), first, last, ranges)
    if published is None:
        published = new_row(
            YouthPartnerCalendarDay, ctx.actor_id, partner_id=partner.id, schedule_date=day
        )
        db.add(published)
    published.version, published.booking_starts, published.is_del = current + 1, starts, False
    stamp(published, ctx.actor_id)
    if partner.calendar_time_zone is None:
        partner.calendar_time_zone = zone.key
        stamp(partner, ctx.actor_id)
    # 跨日窗口保留片段须对同一批次的下一个日期可见。
    db.flush()
    return _day_output(day, published, ranges, busy, zone)


def publish_date(ctx, day, body):
    with ctx.db.begin():
        partner = _partner(ctx, write=True)
        zone = _publication_zone(partner, body.time_zone)
        windows, starts = _local_plan(body)
        now = now_utc()
        resources = lock_location_change_resources(ctx.db, None, now, partner_id=partner.id)
        return _publish(ctx, partner, day, zone, body.version, windows, starts, now, resources)


def apply_templates(ctx, body):
    with ctx.db.begin():
        partner = _partner(ctx, write=True)
        zone = _publication_zone(partner, body.time_zone)
        now = now_utc()
        plans, skipped = [], []
        for item in sorted(body.dates, key=lambda entry: entry.date):
            day = item.date
            _editable_date(day, zone, now)
            first, last = _day_bounds(day, zone)
            if body.mode == "fill_unset" and (
                published_days(ctx.db, partner, first, last)
                or _opening_rows(ctx.db, partner.id, first, last)
            ):
                skipped.append({"date": day, "reason": "already_configured"})
                continue
            kind = item.template_kind or ("workday" if day.weekday() < 5 else "restday")
            template = ctx.db.get(YouthPartnerAvailabilityTemplate, (partner.id, kind))
            if template is None or template.is_del:
                raise BenefitError(422, "calendar_template_missing", "所选日期的模板尚未配置")
            plans.append((day, item.version if body.mode == "replace" else 0, template))
        resources = lock_location_change_resources(ctx.db, None, now, partner_id=partner.id)
        locations = load_selected_locations(ctx.db, partner, {
            location_id for _, _, template in plans for window in template.windows
            for location_id in (window.get("service_location_ids") or [])
        })
        result = [
            _publish(
                ctx,
                partner,
                day,
                zone,
                version,
                template.windows,
                template.booking_start_minutes,
                now,
                resources,
                locations,
            )
            for day, version, template in plans
        ]
        return {"time_zone": zone.key, "published_days": result, "skipped_days": skipped}


def booking_calendar(ctx, balance_id, partner_id, location_id):
    with ctx.db.begin():
        balance, grant, version = balance_for(ctx, balance_id, require_available=False)
        location = location_for(ctx, grant.id, location_id)
        partner = eligible_partner(ctx, version.id, partner_id, location.area_code)
        if partner.user_id == ctx.actor_id:
            raise missing()
        zone = _zone(location.time_zone)
        now = now_utc()
        today = now.astimezone(zone).date()
        days = {today + timedelta(days=i): [] for i in range(HORIZON_DAYS)}
        for slot in classify_slots(ctx.db, partner, location, version, grant, now, balance=balance):
            starts_at = utc(slot["starts_at"])
            # 日期按地点当地时间划分，响应中的绝对时刻保持 UTC。
            days[starts_at.astimezone(zone).date()].append(
                {
                    **slot,
                    "starts_at": starts_at,
                    "ends_at": utc(slot["ends_at"]),
                }
            )
        return {
            "time_zone": zone.key,
            "today": today,
            "location_id": location.id,
            "grant_location_id": location.id,
            "service_location_id": location.location_id,
            "service_duration_minutes": version.offline_duration_minutes,
            "days": [
                {
                    "date": day,
                    "available_count": sum(s["status"] == "available" for s in slots),
                    "slots": slots,
                }
                for day, slots in days.items()
            ],
        }


# [新增] 以伙伴时间为主，合并同一时刻在不同地点的可约结果。
def booking_options(ctx, balance_id, partner_id):
    with ctx.db.begin():
        balance, grant, version = balance_for(ctx, balance_id, require_available=False)
        partner = eligible_partner(ctx, version.id, partner_id)
        if partner.user_id == ctx.actor_id:
            raise missing()
        locations = partner_locations(partner, service_locations(ctx.db, grant.id))
        zone = partner_calendar_zone(partner)
        now = now_utc()
        today = now.astimezone(zone).date()
        days = {today + timedelta(days=i): [] for i in range(HORIZON_DAYS)}
        options = {}
        # [修改] 与伙伴列表共享跨地点档期判断，日历保留全部可约时段。
        location_order = {location.id: index for index, location in enumerate(locations)}
        for slot, location_ids in partner_booking_slots(
            ctx.db, partner, locations, version, grant, now, balance=balance
        ):
            start = utc(slot["starts_at"])
            option = options.setdefault(start, {
                "starts_at": start,
                "ends_at": utc(slot["ends_at"]),
                "available_location_ids": [],
                "available_grant_location_ids": [],
            })
            option["available_location_ids"].extend(location_ids)
            option["available_grant_location_ids"].extend(location_ids)
        for start, slot in sorted(options.items()):
            slot["available_location_ids"].sort(key=location_order.__getitem__)
            slot["available_grant_location_ids"].sort(key=location_order.__getitem__)
            days[start.astimezone(zone).date()].append(slot)
        selectable_ids = {location_id for slot in options.values() for location_id in slot["available_grant_location_ids"]}
        selectable = [location for location in locations if location.id in selectable_ids]
        keys = BenefitKeys() if selectable else None
        return {
            "time_zone": zone.key,
            "today": today,
            "service_duration_minutes": version.offline_duration_minutes,
            "locations": [location_view(location, keys) for location in selectable],
            "days": [
                {"date": day, "available_count": len(slots), "slots": slots}
                for day, slots in days.items()
            ],
        }
