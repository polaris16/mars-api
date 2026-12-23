"""[新增] 覆盖青年伙伴日历发布、客户状态及重复预约拦截。"""

import re
from contextlib import contextmanager
from datetime import datetime, time, timedelta, timezone
from io import StringIO
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

from alembic import command
from alembic.config import Config
from sqlalchemy import event, select

from app.db.database import get_db
from app.core.config import get_settings
from app.main import app
from app.models import (
    BenefitBalance,
    BenefitServiceOrder,
    BenefitGrant,
    BenefitIssueRequest,
    BenefitStaff,
    User,
    YouthPartnerAvailability,
    YouthPartnerProfile,
    YouthPartnerService,
)
from app.services import youth_partner_calendar, youth_partner_details, youth_partner_schedule
from test_benefit_flows import FULFILL, USER, benefits, send
from test_user_relationships import client
from test_youth_partner_flows import all_day_hours, prepare

CALENDAR = f"{USER}/youth-partner-calendar"
TEMPLATES = f"{USER}/youth-partner-availability-templates"
PLAN = {
    "windows": [{"start_local": "09:30", "end_local": "13:00"}],
    "booking_start_times": ["10:00", "11:10"],
}
CLOSED = {"windows": [], "booking_start_times": []}


def local_time(value: str, zone: str = "Asia/Shanghai") -> str:
    assert value.endswith("Z")
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(ZoneInfo(zone)).strftime("%H:%M")


def selected_plan(*locations):
    return {**PLAN, "windows": [{**window, "service_location_ids": list(locations)} for window in PLAN["windows"]]}


def test_location_hours_holiday_override_and_temporary_closure():
    zone = ZoneInfo("Asia/Shanghai")
    location = SimpleNamespace(
        is_open=True,
        time_zone="Asia/Shanghai",
        weekly_opening_hours={
            "1": [{"start": "09:00", "end": "17:00"}],
            "2": [{"start": "09:00", "end": "17:00"}],
        },
        holiday_opening_overrides={"2027-01-04": []},
        temporary_closures={
            "2027-01-05": {
                "closed_all_day": False,
                "intervals": [{"start": "12:00", "end": "13:00"}],
            }
        },
    )
    windows = youth_partner_schedule.location_open_windows(
        location,
        datetime(2027, 1, 4, 0, tzinfo=zone),
        datetime(2027, 1, 5, 23, tzinfo=zone),
    )
    local = [(start.astimezone(zone), end.astimezone(zone)) for start, end in windows]
    assert [(start.date().isoformat(), start.strftime("%H:%M"), end.strftime("%H:%M")) for start, end in local] == [
        ("2027-01-05", "09:00", "12:00"),
        ("2027-01-05", "13:00", "17:00"),
    ]
    location.is_open = False
    assert youth_partner_schedule.location_open_windows(
        location,
        datetime(2027, 1, 4, 0, tzinfo=zone),
        datetime(2027, 1, 5, 23, tzinfo=zone),
    ) == []


def test_all_day_hours_use_local_midnight_and_empty_week_is_closed():
    zone = ZoneInfo("America/New_York")
    first = datetime(2027, 3, 14, tzinfo=zone)
    last = datetime(2027, 3, 15, tzinfo=zone)
    location = SimpleNamespace(
        is_open=True, time_zone=zone.key,
        weekly_opening_hours={**{str(day): [] for day in range(1, 8)},
                              "7": [{"start": "00:00", "end": "24:00"}]},
        holiday_opening_overrides={}, temporary_closures={},
    )
    windows = youth_partner_schedule.location_open_windows(location, first, last)
    assert windows == [(first.astimezone(timezone.utc), last.astimezone(timezone.utc))]
    assert windows[0][1] - windows[0][0] == timedelta(hours=23)
    location.temporary_closures = {"2027-03-14": {
        "intervals": [{"start": "23:00", "end": "24:00"}],
    }}
    windows = youth_partner_schedule.location_open_windows(location, first, last)
    assert windows[0][1] == datetime(2027, 3, 14, 23, tzinfo=zone).astimezone(timezone.utc)
    location.holiday_opening_overrides = {"2027-03-14": []}
    assert youth_partner_schedule.location_open_windows(location, first, last) == []
    location.weekly_opening_hours = {}
    location.holiday_opening_overrides = {}
    location.temporary_closures = {}
    assert youth_partner_schedule.location_open_windows(location, first, last) == []
    location.holiday_opening_overrides = {"2027-03-14": [{"start": "00:00", "end": "24:00"}]}
    assert youth_partner_schedule.location_open_windows(location, first, last) == [
        (first.astimezone(timezone.utc), last.astimezone(timezone.utc))
    ]


def test_templates_copy_to_independent_dates_and_protect_manual_changes(benefits):
    client, _, customer, partner, _, location, _, _, start = prepare(benefits)
    plan = selected_plan(location["service_location_id"])
    legacy = start.date()
    first = legacy + timedelta(days=1)
    second = legacy + timedelta(days=2)
    query = f"{CALENDAR}?from_date={legacy}&to_date={second}"
    assert [d["status"] for d in send(client, "GET", query, partner)["days"]] == [
        "legacy",
        "unset",
        "unset",
    ]
    assert send(client, "GET", query, partner)["days"][0]["windows"][0]["service_location_ids"] is None
    send(client, "GET", query, customer, expected=403)
    missing_templates = send(client, "GET", TEMPLATES, partner)["items"]
    assert all(not row["is_configured"] for row in missing_templates)
    send(client, "PUT", f"{TEMPLATES}/workday", partner, plan)
    copy = {
        "dates": [
            {"date": str(legacy), "template_kind": "workday"},
            {"date": str(first), "template_kind": "workday"},
            {"date": str(second), "template_kind": "restday"},
        ]
    }
    unavailable = send(client, "POST", f"{CALENDAR}/apply-templates", partner, copy, 422)
    assert unavailable["code"] == "calendar_template_missing"
    assert send(client, "GET", query, partner)["days"][1]["status"] == "unset"
    send(client, "PUT", f"{TEMPLATES}/restday", partner, CLOSED)
    issued = send(client, "POST", f"{CALENDAR}/apply-templates", partner, copy)
    assert issued["skipped_days"] == [{"date": str(legacy), "reason": "already_configured"}]
    first_day, second_day = issued["published_days"]
    assert first_day["version"] == 1 and first_day["booking_start_times"] == ["10:00", "11:10"]
    assert first_day["windows"] == plan["windows"]
    assert second_day["status"] == "closed"
    again = send(client, "POST", f"{CALENDAR}/apply-templates", partner, copy)
    assert not again["published_days"] and len(again["skipped_days"]) == 3

    new_plan = {**plan, "booking_start_times": ["11:20"]}
    send(client, "PUT", f"{TEMPLATES}/workday", partner, new_plan)
    assert send(client, "GET", query, partner)["days"][1] == first_day
    outdated = send(client, "PUT", f"{CALENDAR}/{first}", partner, {"version": 0, **CLOSED}, 409)
    assert outdated["code"] == "calendar_version_conflict"
    updated = send(
        client,
        "POST",
        f"{CALENDAR}/apply-templates",
        partner,
        {
            "mode": "replace",
            "dates": [{"date": str(first), "template_kind": "workday", "version": 1}],
        },
    )
    assert updated["published_days"][0]["booking_start_times"] == ["11:20"]
    assert updated["published_days"][0]["version"] == 2
    rolled_back = send(
        client,
        "POST",
        f"{CALENDAR}/apply-templates",
        partner,
        {
            "mode": "replace",
            "dates": [
                {"date": str(first), "template_kind": "restday", "version": 2},
                {"date": str(second), "template_kind": "workday", "version": 0},
            ],
        },
        409,
    )
    assert rolled_back["code"] == "calendar_version_conflict"
    assert send(client, "GET", query, partner)["days"][1] == updated["published_days"][0]
    malformed = {**plan, "booking_start_times": ["13:00"]}
    send(client, "PUT", f"{TEMPLATES}/workday", partner, malformed, 422)
    old_put = f"{USER}/youth-partner-availability?date={first}"
    assert (
        send(client, "PUT", old_put, partner, {"windows": []}, 409)["code"]
        == "calendar_day_managed"
    )


def test_booking_calendar_shows_exact_starts_occupancy_and_location_buffers(benefits):
    client, admin, customer, partner, balance, location, place_path, partner_id, start = prepare(
        benefits
    )
    # 让两场服务的通勤互不重叠，以便单独观察第二张锁定卡片。
    location = send(
        client,
        "PUT",
        place_path,
        admin,
        {
            "items": [
                {**location, "travel_before_minutes": 10, "travel_after_minutes": 10},
            ]
        },
    )[0]
    day = start.date().isoformat()
    send(client, "PUT", f"{CALENDAR}/{day}", partner, {"version": 0, **selected_plan(location["service_location_id"])})
    base = f"{USER}/benefit-balances/{balance}"
    slots = f"{base}/youth-partners/{partner_id}/slots?location_id={location['location_id']}"
    daily = f"{base}/youth-partners/{partner_id}/booking-calendar"
    calendar = send(client, "GET", f"{daily}?location_id={location['location_id']}", customer)
    assert len(calendar["days"]) == 7 and not calendar["days"][0]["slots"]
    when = calendar["days"][1]
    assert when["date"] == day and when["available_count"] == 2
    by_start = [local_time(s["starts_at"]) for s in when["slots"]]
    assert by_start == ["10:00", "11:10"]
    second = when["slots"][1]
    assert local_time(second["ends_at"]) == "11:55"
    assert len(send(client, "GET", slots, customer)["slots"]) == 2
    send(client, "GET", f"{daily}?location_id={location['location_id']}", partner, expected=404)
    booking_path = f"{base}/youth-partner-bookings"
    body = {
        "partner_id": partner_id,
        "location_id": location["location_id"],
        "starts_at": second["starts_at"],
    }
    send(
        client,
        "POST",
        booking_path,
        customer,
        {
            **body,
            "starts_at": f"{day}T11:15:00+08:00",
        },
        409,
        uuid4(),
    )
    booked = send(client, "POST", booking_path, customer, body, 201, uuid4())
    assert booked["scheduled_start_at"] == second["starts_at"]
    assert booked["scheduled_end_at"] == second["ends_at"]
    updated = send(client, "GET", f"{daily}?location_id={location['location_id']}", customer)["days"][1]
    assert updated["available_count"] == 1
    assert updated["slots"][1] == {**second, "status": "occupied"}
    unchanged = send(client, "PUT", f"{CALENDAR}/{day}", partner, {"version": 1, **selected_plan(location["service_location_id"])})
    assert unchanged["version"] == 2
    place_input = {key: value for key, value in location.items() if key != "location_id"}
    place_input["weekly_opening_hours"] = all_day_hours()
    places = send(
        client,
        "PUT",
        place_path,
        admin,
        {
            "items": [
                location,
                {**place_input, "name": "Farther location", "travel_before_minutes": 60},
            ]
        },
    )
    other = next(p for p in places if p["location_id"] != location["location_id"])
    farther = send(client, "GET", f"{daily}?location_id={other['location_id']}", customer)["days"][1]
    assert farther["slots"] == []
    release = f"{FULFILL}/{booked['order_id']}/youth-partner-actions"
    send(
        client,
        "POST",
        release,
        partner,
        {
            "action": "reject",
            "reason_code": "unavailable",
            "reason_text": "临时有事",
        },
        key=uuid4(),
    )
    reopened = send(client, "GET", f"{daily}?location_id={location['location_id']}", customer)["days"][1]
    assert reopened["available_count"] == 2
    send(client, "PUT", f"{CALENDAR}/{day}", partner, {"version": 2, **selected_plan(location["service_location_id"], other["service_location_id"])})
    farther = send(client, "GET", f"{daily}?location_id={other['location_id']}", customer)["days"][1]
    assert [local_time(s["starts_at"]) for s in farther["slots"]] == ["11:10"]


def test_booking_options_merges_places_and_rechecks_partner_availability(benefits):
    client, admin, customer, partner, balance, location, place_path, partner_id, start = prepare(benefits)
    day = start.date().isoformat()
    place_input = {key: value for key, value in location.items() if key != "location_id"}
    place_input["weekly_opening_hours"] = all_day_hours()
    near = {**place_input, "travel_before_minutes": 10, "travel_after_minutes": 10}
    places = send(client, "PUT", place_path, admin, {"items": [
        {**location, "travel_before_minutes": 10, "travel_after_minutes": 10},
        {**near, "name": "Second location"},
        {**near, "name": "Farther location", "travel_before_minutes": 60},
        {**near, "name": "Outside service area", "area_code": "310101"},
    ]})
    allowed = [p["location_id"] for p in places if p["name"] != "Outside service area"]
    send(client, "PUT", f"{CALENDAR}/{day}", partner, {"version": 0, **selected_plan(*[p["service_location_id"] for p in places if p["location_id"] in allowed])})
    far = next(p["location_id"] for p in places if p["name"] == "Farther location")
    base = f"{USER}/benefit-balances/{balance}"
    url = f"{base}/youth-partners/{partner_id}/booking-options"
    options = send(client, "GET", url, customer)
    assert len(options["days"]) == 7
    assert options["time_zone"] == "Asia/Shanghai"
    assert [p["location_id"] for p in options["locations"]] == allowed
    tomorrow = options["days"][1]
    assert tomorrow["date"] == day and tomorrow["available_count"] == 2
    first, second = tomorrow["slots"]
    assert local_time(first["starts_at"]) == "10:00"
    assert local_time(second["starts_at"]) == "11:10"
    assert first["available_location_ids"] == [p for p in allowed if p != far]
    assert second["available_location_ids"] == allowed
    candidates = send(client, "GET", f"{base}/youth-partners", customer)["items"]
    assert datetime.fromisoformat(candidates[0]["earliest_start_at"]) == datetime.fromisoformat(
        first["starts_at"]
    )
    send(client, "GET", url, partner, expected=404)
    send(
        client, "POST", f"{base}/youth-partner-bookings", customer,
        {"partner_id": partner_id, "location_id": second["available_location_ids"][0],
         "starts_at": second["starts_at"]},
        expected=201, key=uuid4(),
    )
    updated = send(client, "GET", url, customer)["days"][1]
    assert updated["available_count"] == 1
    assert updated["slots"] == [{**first, "available_location_ids": [allowed[0]],
                                 "available_grant_location_ids": [allowed[0]]}]


def test_cross_location_travel_gap_and_shared_master_across_grants(benefits, monkeypatch):
    monkeypatch.setattr(get_settings(), "benefit_youth_partner_cross_location_travel_minutes", 30)
    client, admin, customer, partner, balance, location, place_path, partner_id, start = prepare(benefits)
    enterprise_id, grant_id = map(int, place_path.split("/")[3:6:2])
    body = {**location, "travel_before_minutes": 0, "travel_after_minutes": 0}
    new_place = {key: value for key, value in body.items() if key != "location_id"}
    new_place["weekly_opening_hours"] = all_day_hours()
    first, second, longer = send(client, "PUT", place_path, admin, {"items": [
        body, {**new_place, "name": "Second"},
        {**new_place, "name": "Long transfer", "travel_before_minutes": 40, "travel_after_minutes": 40},
    ]})
    day = start.date().isoformat()
    starts = ["09:45", "09:46", "10:15", "11:00", "11:45", "12:14", "12:15", "12:24", "12:25"]
    send(client, "PUT", f"{CALENDAR}/{day}", partner, {
        "version": 0, "windows": [{"start_local": "08:00", "end_local": "15:00",
            "service_location_ids": [place["service_location_id"] for place in (first, second, longer)]}],
        "booking_start_times": starts,
    })
    base = f"{USER}/benefit-balances/{balance}"
    booking_path = f"{base}/youth-partner-bookings"
    order = send(client, "POST", booking_path, customer, {"partner_id": partner_id,
        "grant_location_id": first["grant_location_id"], "starts_at": f"{day}T11:00:00+08:00"}, 201, uuid4())

    def calendar_slots(place, root=base):
        response = send(client, "GET", f"{root}/youth-partners/{partner_id}/booking-calendar?grant_location_id={place['grant_location_id']}", customer)
        return {local_time(slot["starts_at"]): slot["status"] for slot in response["days"][1]["slots"]}

    same, different, long = (calendar_slots(place) for place in (first, second, longer))
    assert same["10:15"] == same["11:45"] == "available"
    assert different["09:45"] == different["12:15"] == "available"
    assert different["09:46"] == different["12:14"] == "occupied"
    assert long["12:24"] == "occupied" and long["12:25"] == "available"
    options = send(client, "GET", f"{base}/youth-partners/{partner_id}/booking-options", customer)
    by_time = {local_time(slot["starts_at"]): slot["available_grant_location_ids"] for slot in options["days"][1]["slots"]}
    assert by_time["11:45"] == [first["grant_location_id"]]
    assert by_time["12:15"] == [first["grant_location_id"], second["grant_location_id"]]
    for minutes in ("09:46", "12:14"):
        error = send(client, "POST", booking_path, customer, {"partner_id": partner_id,
            "grant_location_id": second["grant_location_id"], "starts_at": f"{day}T{minutes}:00+08:00"}, 409, uuid4())
        assert error["code"] == "appointment_slot_unavailable"

    # 不同 grant 关联同一物理地点时，仍可紧接前一场服务。
    with contextmanager(app.dependency_overrides[get_db])() as db:
        issue = db.get(BenefitIssueRequest, db.get(BenefitGrant, grant_id).issue_request_id)
        batch_id = issue.purchase_batch_id
    other_grant = send(client, "POST", f"/api/enterprises/{enterprise_id}/benefit-purchases/{batch_id}/issues", admin,
        {"items": [{"recipient_phone": "13800000002"}]}, 201, uuid4())["items"][0]["grant_id"]
    shared = send(client, "PUT", f"/api/enterprises/{enterprise_id}/benefit-grants/{other_grant}/service-locations/bindings", admin,
        {"items": [{"service_location_id": first["service_location_id"]}]})[0]
    other_balance = send(client, "POST", f"{USER}/benefit-claims", customer, {"grant_id": other_grant}, 201)["cards"][0]["balance_id"]
    other_root = f"{USER}/benefit-balances/{other_balance}"
    assert shared["grant_location_id"] != first["grant_location_id"]
    assert calendar_slots(shared, other_root)["11:45"] == "available"
    send(client, "POST", f"{other_root}/youth-partner-bookings", customer, {
        "partner_id": partner_id, "grant_location_id": shared["grant_location_id"],
        "starts_at": f"{day}T11:45:00+08:00"}, 201, uuid4())
    # 拒绝第一笔后，前一段跨地点间隔限制随之释放。
    send(client, "POST", f"{FULFILL}/{order['order_id']}/youth-partner-actions", partner,
         {"action": "reject", "reason_code": "unavailable", "reason_text": "Test"}, key=uuid4())
    assert calendar_slots(second)["09:46"] == "available"


def test_transfer_gap_uses_absolute_time_and_maximum_existing_buffers():
    start = datetime(2026, 12, 21, 23, 0, tzinfo=timezone.utc)
    end = start + timedelta(minutes=45)
    window = youth_partner_schedule.ProviderBookingWindow(
        start - timedelta(minutes=10), end + timedelta(minutes=20), start, end, 7
    )
    gap = timedelta(minutes=30)
    # 20 + 15 > 30，应保留 35 分钟；跨午夜仍以实际时间计算。
    assert youth_partner_schedule._provider_conflict_windows(
        [window], 8, timedelta(minutes=15), timedelta(minutes=5), gap
    ) == [(start - gap, end + timedelta(minutes=35))]
    assert youth_partner_schedule._provider_conflict_windows(
        [window], 7, timedelta(minutes=15), timedelta(minutes=5), gap
    ) == [(start - timedelta(minutes=15), end + timedelta(minutes=35))]


def test_explicit_location_selections_filter_each_window_and_reschedule_invalid_booking(benefits):
    client, admin, customer, partner, balance, location, place_path, partner_id, start = prepare(benefits)
    day = start.date().isoformat()
    place_input = {key: value for key, value in location.items() if key != "location_id"}
    place_input["weekly_opening_hours"] = all_day_hours()
    places = send(client, "PUT", place_path, admin, {"items": [
        location, {**place_input, "name": "Second"}, {**place_input, "name": "Unselected"},
        {**place_input, "name": "Outside", "area_code": "A2"},
    ]})
    first, second, unselected, outside = places
    first_id, second_id = first["service_location_id"], second["service_location_id"]
    catalog = f"{USER}/youth-partner-service-locations"
    send(client, "GET", catalog, customer, expected=403)
    assert {item["service_location_id"] for item in send(client, "GET", catalog, partner)["items"]} == {first_id, second_id, unselected["service_location_id"]}
    plan = {"version": 0, "windows": [
        {"start_local": "09:30", "end_local": "11:30", "service_location_ids": [first_id]},
        {"start_local": "11:30", "end_local": "15:00", "service_location_ids": [second_id]},
    ], "booking_start_times": ["10:00", "12:00"]}
    publish = f"{CALENDAR}/{day}"
    send(client, "PUT", publish, partner, {"version": 0, **PLAN}, 422)
    bad = {**plan, "windows": [{**plan["windows"][0], "service_location_ids": [outside["service_location_id"]]}, plan["windows"][1]]}
    assert send(client, "PUT", publish, partner, bad, 409)["code"] == "partner_location_unavailable"
    saved = send(client, "PUT", publish, partner, plan)
    assert saved["windows"] == plan["windows"]
    assert send(client, "GET", f"{CALENDAR}?from_date={day}&to_date={day}", partner)["days"][0] == saved
    next_day = start.date() + timedelta(days=1)
    master_path = f"/api/enterprises/{place_path.split('/')[3]}/service-locations/{second_id}"
    send(client, "PATCH", master_path, admin, {"temporary_closures": {
        next_day.isoformat(): {"closed_all_day": True},
    }})
    absolute_start = datetime.combine(next_day, time(10), tzinfo=start.tzinfo)
    absolute_end = absolute_start + timedelta(hours=2)
    query = {"starts_at": absolute_start.isoformat(), "ends_at": absolute_end.isoformat()}
    catalog_reply = client.get(catalog, headers=partner, params=query)
    assert catalog_reply.status_code == 200, catalog_reply.text
    assert second_id not in {item["service_location_id"] for item in catalog_reply.json()["items"]}
    availability = f"{USER}/youth-partner-availability?date={next_day}"
    window = dict(query)
    send(client, "PUT", availability, partner, {"windows": [window]}, 422)
    assert send(client, "PUT", availability, partner, {"windows": [{**window, "service_location_ids": [second_id]}]}, 409)["code"] == "partner_location_hours_conflict"
    written = send(client, "PUT", availability, partner, {"windows": [{**window, "service_location_ids": [first_id]}]})
    assert written["available_windows"][0]["service_location_ids"] == [first_id]
    assert send(client, "GET", availability, partner) == written
    send(client, "PUT", f"{TEMPLATES}/workday", partner, selected_plan(second_id))
    copy = {"mode": "replace", "dates": [{"date": str(next_day), "version": 0, "template_kind": "workday"}]}
    assert send(client, "POST", f"{CALENDAR}/apply-templates", partner, copy, 409)["code"] == "partner_location_hours_conflict"
    assert send(client, "GET", availability, partner) == written
    base = f"{USER}/benefit-balances/{balance}"
    options = send(client, "GET", f"{base}/youth-partners/{partner_id}/booking-options", customer)
    assert [item["service_location_id"] for item in options["locations"]] == [first_id, second_id]
    slots = options["days"][1]["slots"]
    assert [slot["available_grant_location_ids"] for slot in slots] == [[first["grant_location_id"]], [second["grant_location_id"]]]
    assert send(client, "GET", f"{base}/youth-partners/{partner_id}/slots?grant_location_id={unselected['grant_location_id']}", customer)["slots"] == []
    assert send(client, "GET", f"/api/youth-partners/{partner_id}?balance_id={balance}&grant_location_id={unselected['grant_location_id']}", customer)["can_book"] is False
    booking_path = f"{base}/youth-partner-bookings"
    request = {"partner_id": partner_id, "grant_location_id": first["grant_location_id"], "starts_at": slots[0]["starts_at"]}
    send(client, "POST", booking_path, customer, {**request, "grant_location_id": second["grant_location_id"]}, 409, uuid4())
    booked = send(client, "POST", booking_path, customer, request, 201, uuid4())
    changed = {**plan, "version": 1, "windows": [{**plan["windows"][0], "service_location_ids": [second_id]}, plan["windows"][1]]}
    assert send(client, "PUT", publish, partner, changed)["version"] == 2
    assert send(client, "GET", f"{CALENDAR}?from_date={day}&to_date={day}", partner)["days"][0]["windows"] == changed["windows"]
    order = send(client, "GET", f"{USER}/benefit-service-orders/{booked['order_id']}", customer)
    assert order["booking_status"] == "reschedule_required"
    with contextmanager(app.dependency_overrides[get_db])() as db:
        assert db.get(BenefitBalance, balance).reserved_count == 0
    assert send(client, "GET", f"{USER}/notifications", customer)["total"] == 1
    assert send(client, "GET", f"{USER}/notifications", partner)["total"] == 2


def test_template_replacement_rolls_back_then_reschedules_only_invalid_booking(benefits, monkeypatch):
    client, _, customer, partner, balance, location, _, partner_id, start = prepare(benefits)
    base = f"{USER}/benefit-balances/{balance}"
    day = start.date()
    plan = selected_plan(location["service_location_id"])
    # Leave a sufficient gap for the configured travel buffers.
    plan["booking_start_times"] = ["10:00", "11:30"]
    send(client, "PUT", f"{CALENDAR}/{day}", partner, {"version": 0, **plan})
    bookings = [
        send(client, "POST", f"{base}/youth-partner-bookings", customer, {
            "partner_id": partner_id, "grant_location_id": location["grant_location_id"],
            "starts_at": f"{day}T{when}:00+08:00",
        }, 201, uuid4())
        for when in plan["booking_start_times"]
    ]
    send(client, "PUT", f"{TEMPLATES}/workday", partner, {**plan, "booking_start_times": ["10:00"]})
    copy = {"mode": "replace", "dates": [
        {"date": str(day), "version": 1, "template_kind": "workday"},
        {"date": str(day + timedelta(days=1)), "version": 1, "template_kind": "workday"},
    ]}
    assert send(client, "POST", f"{CALENDAR}/apply-templates", partner, copy, 409)["code"] == "calendar_version_conflict"
    with contextmanager(app.dependency_overrides[get_db])() as db:
        assert db.get(BenefitBalance, balance).reserved_count == 2
        assert all(db.get(BenefitServiceOrder, row["order_id"]).status == "reserved" for row in bookings)
    assert send(client, "GET", f"{USER}/notifications", customer)["total"] == 0
    copy["dates"].pop()
    send(client, "POST", f"{CALENDAR}/apply-templates", partner, copy)
    with contextmanager(app.dependency_overrides[get_db])() as db:
        assert db.get(BenefitBalance, balance).reserved_count == 1
        assert db.get(BenefitServiceOrder, bookings[0]["order_id"]).status == "reserved"
        assert db.get(BenefitServiceOrder, bookings[1]["order_id"]).status == "cancelled"
    assert send(client, "GET", f"{USER}/notifications", customer)["total"] == 1
    send(client, "POST", f"{FULFILL}/{bookings[0]['order_id']}/youth-partner-actions", partner,
         {"action": "confirm"}, key=uuid4())
    monkeypatch.setattr(youth_partner_calendar, "now_utc", lambda: (start + timedelta(minutes=5)).astimezone(timezone.utc))
    assert send(client, "PUT", f"{CALENDAR}/{day}", partner, {"version": 2, **CLOSED}, 409)["code"] == "appointment_slot_in_use"
    with contextmanager(app.dependency_overrides[get_db])() as db:
        assert db.get(BenefitBalance, balance).reserved_count == 1
        assert db.get(BenefitServiceOrder, bookings[0]["order_id"]).status == "reserved"


def test_legacy_availability_removal_reschedules_future_booking(benefits):
    client, _, customer, partner, balance, location, _, partner_id, start = prepare(benefits)
    base = f"{USER}/benefit-balances/{balance}"
    slot = send(client, "GET", f"{base}/youth-partners/{partner_id}/slots?grant_location_id={location['grant_location_id']}", customer)["slots"][0]
    order = send(client, "POST", f"{base}/youth-partner-bookings", customer, {
        "partner_id": partner_id, "grant_location_id": location["grant_location_id"], "starts_at": slot["starts_at"],
    }, 201, uuid4())
    send(client, "PUT", f"{USER}/youth-partner-availability?date={start.date()}", partner, {"windows": []})
    assert send(client, "GET", f"{USER}/benefit-service-orders/{order['order_id']}", customer)["booking_status"] == "reschedule_required"
    with contextmanager(app.dependency_overrides[get_db])() as db:
        assert db.get(BenefitBalance, balance).reserved_count == 0


def test_partner_candidates_filter_by_region_and_today_before_paging(benefits, monkeypatch):
    client, admin, customer, partner, balance, location, place_path, partner_id, start = prepare(
        benefits
    )
    with contextmanager(app.dependency_overrides[get_db])() as db, db.begin():
        version_id = db.scalar(select(YouthPartnerService.service_version_id).where(
            YouthPartnerService.partner_id == partner_id
        ))
        extra = {}
        for number, area in enumerate(("A1", "A2"), start=80):
            account = User(id=number, username=f"candidate-{number}", phone=f"139000000{number}")
            profile = YouthPartnerProfile(
                user_id=number, display_name=f"伙伴 {number}", status="approved",
                service_area_codes=[area],
            )
            db.add(account)
            db.flush()
            db.add_all([profile, BenefitStaff(user_id=number, role="provider", status="active")])
            db.flush()
            db.add(YouthPartnerService(
                partner_id=profile.id, status="approved", service_version_id=version_id,
            ))
            extra[area] = profile.id

    place = {key: value for key, value in location.items() if key != "location_id"}
    send(
        client, "PUT", place_path, admin,
        {"items": [{**place, "id": location["location_id"], "time_zone": "UTC"}]},
    )
    send(client, "PUT", f"{CALENDAR}/{start.date()}", partner, {
        "version": 0,
        "windows": [{"start_local": "00:15", "end_local": "02:15", "service_location_ids": [location["service_location_id"]]}],
        "booking_start_times": ["00:45"],
    })
    now = start.replace(hour=23, minute=30) - timedelta(days=1)
    monkeypatch.setattr(youth_partner_schedule, "now_utc", lambda: now.astimezone(timezone.utc))
    monkeypatch.setattr(youth_partner_calendar, "now_utc", lambda: now.astimezone(timezone.utc))
    monkeypatch.setattr(youth_partner_details, "now_utc", lambda: now.astimezone(timezone.utc))
    partners = f"{USER}/benefit-balances/{balance}/youth-partners"
    default = send(client, "GET", f"{partners}?page_size=1", customer)
    assert default["total"] == 2
    card = default["items"][0]
    assert (card["partner_id"], card["availability_label"]) == (partner_id, "tomorrow")
    details = f"/api/youth-partners/{partner_id}?balance_id={balance}"
    detail = send(client, "GET", details, customer)
    assert detail["can_book"] and detail["earliest_start_at"] == card["earliest_start_at"]
    assert detail["availability_label"] == card["availability_label"]
    for area in ("A1", "A2"):
        unavailable = send(client, "GET", f"/api/youth-partners/{extra[area]}?balance_id={balance}", customer)
        assert not unavailable["can_book"] and unavailable["earliest_start_at"] is None
    later = send(client, "GET", f"{partners}?page=2&page_size=1", customer)["items"][0]
    assert later["partner_id"] == extra["A1"]
    assert later["earliest_start_at"] is None and later["availability_label"] is None
    # 同一页多个伙伴只批量读取一次开放窗口、已发布日历和双方占用。
    with contextmanager(app.dependency_overrides[get_db])() as db:
        engine = db.get_bind()
    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.lower())

    event.listen(engine, "before_cursor_execute", capture)
    try:
        combined = send(client, "GET", f"{partners}?page_size=20", customer)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert [
        (i["partner_id"], i["earliest_start_at"], i["availability_label"]) for i in combined["items"]
    ] == [
        (i["partner_id"], i["earliest_start_at"], i["availability_label"]) for i in (card, later)
    ]
    assert sum("from t_youth_partner_availability" in stmt for stmt in statements) == 1
    assert sum("from t_youth_partner_calendar_day" in stmt for stmt in statements) == 1
    assert sum("from t_media_asset" in stmt for stmt in statements) == 1
    assert sum("from t_benefit_service_order" in stmt for stmt in statements) == 2
    assert send(client, "GET", f"{partners}?available_today=true", customer)["total"] == 0
    at_location = send(client, "GET", (
        f"{partners}?available_today=true&location_id={location['location_id']}"
    ), customer)
    assert [item["partner_id"] for item in at_location["items"]] == [partner_id]

    now = start.replace(hour=0, minute=1)
    today = send(client, "GET", f"{partners}?available_today=true&page_size=1", customer)
    assert today["total"] == 1 and today["items"][0]["availability_label"] == "today"
    assert send(client, "GET", details, customer)["availability_label"] == "today"
    options = send(client, "GET", f"{partners}/{partner_id}/booking-options", customer)
    assert datetime.fromisoformat(today["items"][0]["earliest_start_at"]) == datetime.fromisoformat(
        options["days"][0]["slots"][0]["starts_at"]
    )
    assert send(client, "GET", (
        f"{partners}?available_today=true&page_size=1&page=2"
    ), customer)["items"] == []
    send(client, "PUT", place_path, admin, {"items": []})
    no_locations = send(client, "GET", partners, customer)
    assert no_locations["total"] == 0 and no_locations["items"] == []
    assert not send(client, "GET", details, customer)["can_book"]


def test_booking_calendar_groups_published_starts_in_location_time_zone(benefits):
    client, _, customer, partner, balance, location, _, partner_id, start = prepare(benefits)
    day = start.date().isoformat()
    published = send(
        client,
        "PUT",
        f"{CALENDAR}/{day}",
        partner,
        {
            "version": 0,
            "time_zone": "UTC",
            "windows": [{"start_local": "21:00", "end_local": "23:59", "service_location_ids": [location["service_location_id"]]}],
            "booking_start_times": ["21:40"],
        },
    )
    assert published["booking_start_times"] == ["21:40"]
    url = f"{USER}/benefit-balances/{balance}/youth-partners/{partner_id}/booking-calendar?location_id={location['location_id']}"
    result = send(client, "GET", url, customer)["days"][2]
    assert result["date"] == (start.date() + timedelta(days=1)).isoformat()
    assert local_time(result["slots"][0]["starts_at"]) == "05:40"
    assert result["slots"][0]["starts_at"] == f"{day}T21:40:00Z"
    send(
        client,
        "PUT",
        f"{CALENDAR}/{day}",
        partner,
        {
            "version": 1,
            "time_zone": "Asia/Shanghai",
            **CLOSED,
        },
        409,
    )


def test_recipient_overlap_is_blocked_across_partners_and_balances(benefits):
    client, admin, customer, _, balance, location, place_path, first, start = prepare(benefits)
    with contextmanager(app.dependency_overrides[get_db])() as db, db.begin():
        version_id = db.scalar(
            select(YouthPartnerService.service_version_id).where(
                YouthPartnerService.partner_id == first,
            )
        )
        old_grant_id = db.get(BenefitBalance, balance).grant_id
        issue = db.get(BenefitIssueRequest, db.get(BenefitGrant, old_grant_id).issue_request_id)
        batch_id = issue.purchase_batch_id
        other = YouthPartnerProfile(
            user_id=1, display_name="Another", status="approved", service_area_codes=["A1"]
        )
        db.add_all([other, BenefitStaff(user_id=1, role="provider", status="active")])
        db.flush()
        second = other.id
        utc_start = start.astimezone(timezone.utc)
        db.add_all(
            [
                YouthPartnerService(
                    partner_id=second, status="approved", service_version_id=version_id
                ),
                YouthPartnerAvailability(
                    partner_id=second, starts_at=utc_start, ends_at=utc_start + timedelta(hours=5)
                ),
            ]
        )
    organization = place_path.split("/benefit-grants/", 1)[0]
    grant = send(
        client,
        "POST",
        f"{organization}/benefit-purchases/{batch_id}/issues",
        admin,
        {"items": [{"recipient_phone": "13800000002"}]},
        201,
        uuid4(),
    )["items"][0]["grant_id"]
    new_place = send(
        client,
        "PUT",
        f"{organization}/benefit-grants/{grant}/service-locations/bindings",
        admin,
        {"items": [{"service_location_id": location["service_location_id"],
                    "travel_before_minutes": location["travel_before_minutes"],
                    "travel_after_minutes": location["travel_after_minutes"]}]},
    )[0]["grant_location_id"]
    other_balance = send(
        client, "POST", f"{USER}/benefit-claims", customer, {"grant_id": grant}, 201
    )["cards"][0]["balance_id"]
    starts_at = (start + timedelta(minutes=15)).isoformat()
    send(
        client,
        "POST",
        f"{USER}/benefit-balances/{balance}/youth-partner-bookings",
        customer,
        {"partner_id": first, "location_id": location["location_id"], "starts_at": starts_at},
        201,
        uuid4(),
    )
    root = f"{USER}/benefit-balances/{other_balance}"
    schedule = send(
        client,
        "GET",
        f"{root}/youth-partners/{second}/booking-calendar?location_id={new_place}",
        customer,
    )
    utc_start = datetime.fromisoformat(starts_at).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    conflicting = next(s for s in schedule["days"][1]["slots"] if s["starts_at"] == utc_start)
    assert (
        conflicting["status"] == "unavailable"
        and conflicting["reason"] == "recipient_schedule_conflict"
    )
    req = {"partner_id": second, "location_id": new_place, "starts_at": starts_at}
    blocked = send(client, "POST", f"{root}/youth-partner-bookings", customer, req, 409, uuid4())
    assert blocked["code"] == "recipient_schedule_conflict"
    req["starts_at"] = (start + timedelta(minutes=60)).isoformat()
    send(client, "POST", f"{root}/youth-partner-bookings", customer, req, 201, uuid4())


def test_calendar_migration_is_additive_and_protects_existing_publications():
    output = StringIO()
    command.upgrade(
        Config("alembic.ini", output_buffer=output), "20261125_03:20261126_01", sql=True
    )
    sql = output.getvalue()
    assert set(re.findall(r"^CREATE TABLE (\w+) \(", sql, re.M)) == {
        "t_youth_partner_availability_template",
        "t_youth_partner_calendar_day",
    }
    assert re.findall(r"^UPDATE (\w+)", sql, re.M) == ["alembic_version"]
    assert "booking_starts TIMESTAMP WITH TIME ZONE[]" in sql
    assert "idx_benefit_order_recipient_schedule" in sql
    output = StringIO()
    command.downgrade(
        Config("alembic.ini", output_buffer=output), "20261126_01:20261125_03", sql=True
    )
    sql = output.getvalue()
    assert sql.index("must be preserved before downgrade") < sql.index("DROP TABLE")
