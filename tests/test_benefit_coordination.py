"""预约协调从失效、运营认领到新预约确认与推送重试。"""

from contextlib import contextmanager
from datetime import datetime, timedelta
from uuid import uuid4

import httpx
from pydantic import SecretStr
from sqlalchemy import select

from app.core.config import get_settings
from app.db.database import get_db
from app.main import app
from app.models import (
    BenefitBalance,
    BenefitCoordinationCase,
    BenefitCoordinationEvent,
    UserNotification,
)
from app.services import notification_push, youth_partner_bookings
from test_benefit_flows import FULFILL, OPS, USER, benefits, send
from test_user_relationships import client
from test_youth_partner_flows import prepare


CASES = f"{OPS}/benefit-coordination-cases"


def invalidated_booking(benefits):
    client, admin, customer, partner, balance, location, path, partner_id, _ = prepare(benefits)
    base = f"{USER}/benefit-balances/{balance}"
    slot = send(
        client,
        "GET",
        f"{base}/youth-partners/{partner_id}/slots?grant_location_id={location['grant_location_id']}",
        customer,
    )["slots"][0]
    booking = {
        "partner_id": partner_id,
        "grant_location_id": location["grant_location_id"],
        "starts_at": slot["starts_at"],
    }
    order = send(client, "POST", f"{base}/youth-partner-bookings", customer, booking, 201, uuid4())
    master = (
        f"/api/enterprises/{path.split('/')[3]}/service-locations/{location['service_location_id']}"
    )
    send(client, "PATCH", master, admin, {"is_open": False})
    return client, admin, customer, partner, balance, master, booking, order["order_id"]


def test_coordination_claim_rebooking_and_resolution(benefits):
    client, admin, customer, partner, balance, master, booking, original_id = invalidated_booking(
        benefits
    )
    send(client, "GET", CASES, customer, expected=403)
    send(client, "GET", CASES, partner, expected=403)
    cases = send(client, "GET", f"{CASES}?status=open", admin)
    assert cases["total"] == 1
    case = cases["items"][0]
    case_id = case["case_id"]
    assert case["service_order_id"] == original_id
    notice = send(client, "GET", f"{USER}/notifications", customer)["items"][0]
    assert notice["payload"]["coordination_case_id"] == case_id
    case_path = f"{CASES}/{case_id}"
    actions = f"{case_path}/actions"
    case = send(client, "POST", actions, admin, {"action": "claim", "expected_version": 1})
    assert case["status"] == "in_progress" and case["assignee_user_id"] == 1
    send(client, "POST", actions, admin, {"action": "claim", "expected_version": 1}, 409)
    case = send(
        client,
        "POST",
        actions,
        admin,
        {"action": "note", "expected_version": 2, "note": "已联系长辈"},
    )
    assert case["events"][-1]["note"] == "已联系长辈"
    send(
        client,
        "POST",
        actions,
        admin,
        {"action": "resolve", "expected_version": 3, "resolution": "rebooked", "note": "已安排"},
        409,
    )
    send(client, "PATCH", master, admin, {"is_open": True})
    base = f"{USER}/benefit-balances/{balance}"
    new_id = send(
        client,
        "POST",
        f"{base}/youth-partner-bookings",
        customer,
        {**booking, "reschedule_of_order_id": original_id},
        201,
        uuid4(),
    )["order_id"]
    case = send(client, "GET", case_path, admin)
    assert case["replacement_order_id"] == new_id and case["version"] == 4
    assert (
        send(
            client,
            "POST",
            actions,
            admin,
            {
                "action": "resolve",
                "expected_version": 4,
                "resolution": "rebooked",
                "note": "已安排",
            },
            409,
        )["code"]
        == "replacement_not_confirmed"
    )
    send(
        client,
        "POST",
        f"{FULFILL}/{new_id}/youth-partner-actions",
        partner,
        {"action": "confirm"},
        key=uuid4(),
    )
    case = send(
        client,
        "POST",
        actions,
        admin,
        {
            "action": "resolve",
            "expected_version": 4,
            "resolution": "rebooked",
            "note": "已确认新预约",
        },
    )
    assert case["status"] == "resolved" and case["resolution"] == "rebooked"
    status_path = f"{USER}/benefit-service-orders/{original_id}/coordination"
    assert send(client, "GET", status_path, customer)["replacement_order_id"] == new_id
    assert send(client, "GET", status_path, partner)["replacement_order_id"] is None
    send(client, "GET", status_path, admin, expected=404)
    assert [event["action"] for event in case["events"]] == [
        "create",
        "claim",
        "note",
        "link_replacement",
        "resolve",
    ]
    notices = send(client, "GET", f"{case_path}/notifications", admin)["items"]
    assert any(row["type"] == "service_coordination_resolved" for row in notices)
    assert {row["user_id"] for row in notices} == {1, 2, 3}
    assert (
        send(client, "GET", f"{USER}/notifications", customer)["items"][0]["payload"][
            "replacement_order_id"
        ]
        == new_id
    )
    with contextmanager(app.dependency_overrides[get_db])() as db:
        assert db.get(BenefitBalance, balance).reserved_count == 1
        assert db.get(BenefitBalance, balance).used_count == 0
        assert len(db.scalars(select(BenefitCoordinationCase)).all()) == 1
        assert len(db.scalars(select(BenefitCoordinationEvent)).all()) == 5


def test_coordination_push_retry_and_read_independent(benefits, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "notification_push_provider", "webhook")
    monkeypatch.setattr(
        settings, "notification_push_webhook_url", "https://push.example.test/deliver"
    )
    monkeypatch.setattr(settings, "notification_push_webhook_token", SecretStr("test-token"))
    monkeypatch.setattr(settings, "notification_push_max_attempts", 2)
    client, admin, customer, partner, _, _, _, _ = invalidated_booking(benefits)
    case_id = send(client, "GET", CASES, admin)["items"][0]["case_id"]
    delivered = []

    def gateway(url, **kwargs):
        delivered.append(kwargs)
        return httpx.Response(503)

    monkeypatch.setattr(notification_push.httpx, "post", gateway)
    with contextmanager(app.dependency_overrides[get_db])() as db:
        assert notification_push.dispatch_notifications(db) == 4
    notice = send(client, "GET", f"{USER}/notifications", customer)["items"][0]
    send(client, "POST", f"{USER}/notifications/{notice['notification_id']}/read", customer)
    later = notification_push.now_utc() + timedelta(minutes=2)
    monkeypatch.setattr(notification_push, "now_utc", lambda: later)
    with contextmanager(app.dependency_overrides[get_db])() as db:
        assert notification_push.dispatch_notifications(db) == 4
        assert all(row.push_status == "failed" for row in db.scalars(select(UserNotification)))
    assert len({item["headers"]["Idempotency-Key"] for item in delivered}) == 4
    assert all("payload" not in item["json"] for item in delivered)
    retry = f"{CASES}/{case_id}/notifications/{notice['notification_id']}/retry"
    send(client, "POST", retry, customer, expected=403)
    send(client, "POST", retry, admin)
    monkeypatch.setattr(settings, "notification_push_provider", "mock")
    # The API queues at actual UTC, and the worker's test time is later.
    with contextmanager(app.dependency_overrides[get_db])() as db:
        assert notification_push.dispatch_notifications(db) == 1
        saved = db.get(UserNotification, notice["notification_id"])
        assert saved.push_status == "accepted" and saved.read_at is not None


def test_continuous_rebooking_uses_one_request_and_reopens_case(benefits, monkeypatch):
    client, admin, customer, partner, balance, master, booking, first_id = invalidated_booking(benefits)
    base = f"{USER}/benefit-balances/{balance}/youth-partner-bookings"
    first = send(client, "GET", f"{USER}/benefit-service-orders/{first_id}", customer)
    request_id = first["booking_request_id"]
    request_path = f"{USER}/benefit-booking-requests/{request_id}"
    case = send(client, "GET", CASES, admin)["items"][0]
    case_id = case["case_id"]
    actions = f"{CASES}/{case_id}/actions"
    assert case["booking_request_id"] == request_id
    assert send(client, "GET", request_path, customer)["status"] == "reschedule_required"
    send(client, "GET", request_path, partner, expected=404)
    send(client, "POST", actions, admin, {"action": "claim", "expected_version": case["version"]})

    send(client, "PATCH", master, admin, {"is_open": True})
    second = send(client, "POST", base, customer, {**booking, "booking_request_id": request_id}, 201, uuid4())
    assert second["booking_request_id"] == request_id
    send(client, "POST", f"{FULFILL}/{second['order_id']}/youth-partner-actions", partner,
         {"action": "confirm"}, key=uuid4())
    case = send(client, "GET", f"{CASES}/{case_id}", admin)
    resolved = send(client, "POST", actions, admin, {"action": "resolve", "expected_version": case["version"],
                    "resolution": "rebooked", "note": "confirmed"})
    assert resolved["status"] == "resolved"
    assert "reschedule" not in send(client, "GET", f"{USER}/benefit-service-orders/{first_id}", customer)["available_actions"]
    send(client, "PATCH", master, admin, {"is_open": False})
    cases = send(client, "GET", CASES, admin)
    assert cases["total"] == 1
    reopened = cases["items"][0]
    assert reopened["case_id"] == case_id and reopened["status"] == "open"
    assert reopened["service_order_id"] == second["order_id"]
    history = send(client, "GET", f"{CASES}/{case_id}", admin)["events"]
    assert next(event for event in history if event["action"] == "resolve")["resolution"] == "rebooked"
    assert history[-1]["service_order_id"] == second["order_id"]
    assert send(client, "GET", f"{USER}/benefit-service-orders/{first_id}/coordination", customer)["case_id"] == case_id
    send(client, "PATCH", master, admin, {"is_open": True})
    # 旧订单 ID 仍可定位同一业务工单，但只能新建一笔有效预约。
    third = send(client, "POST", base, customer, {**booking, "reschedule_of_order_id": first_id}, 201, uuid4())
    slots = send(client, "GET", f"{USER}/benefit-balances/{balance}/youth-partners/{booking['partner_id']}/slots?grant_location_id={booking['grant_location_id']}", customer)["slots"]
    res = send(client, "POST", base, customer, {**booking, "starts_at": slots[-1]["starts_at"],
               "reschedule_of_order_id": second["order_id"]}, 409, uuid4())
    assert res["code"] == "booking_request_state_conflict"
    request = send(client, "GET", request_path, customer)
    assert request["status"] == "pending_confirmation"
    assert request["latest_order_id"] == third["order_id"]
    assert [attempt["order_id"] for attempt in request["attempts"]] == [first_id, second["order_id"], third["order_id"]]
    assert [attempt["status"] for attempt in request["attempts"]] == ["cancelled", "cancelled", "reserved"]
    assert send(client, "GET", f"{USER}/benefit-booking-requests", customer)["total"] == 1
    with contextmanager(app.dependency_overrides[get_db])() as db:
        assert db.get(BenefitBalance, balance).reserved_count == 1
        assert db.get(BenefitBalance, balance).used_count == 0
    expired_at = datetime.fromisoformat(third["confirm_by"].replace("Z", "+00:00"))
    monkeypatch.setattr(youth_partner_bookings, "now_utc", lambda: expired_at)
    with contextmanager(app.dependency_overrides[get_db])() as db:
        assert youth_partner_bookings.expire_bookings(db) == 1
        assert youth_partner_bookings.expire_bookings(db) == 0
        assert db.get(BenefitBalance, balance).reserved_count == 0
    case = send(client, "GET", f"{CASES}/{case_id}", admin)
    assert case["service_order_id"] == third["order_id"]
    assert send(client, "GET", CASES, admin)["total"] == 1
    for actor in (customer, partner, admin):
        notices = send(client, "GET", f"{USER}/notifications", actor)["items"]
        expired = [notice for notice in notices if notice["payload"].get("service_order_id") == third["order_id"]
                   and notice["payload"].get("booking_status") == "confirmation_expired"]
        assert len(expired) == 1
        assert expired[0]["payload"]["coordination_case_id"] == case_id
        assert expired[0]["payload"]["booking_request_id"] == request_id


def test_abandon_waiting_booking_request(benefits):
    client, admin, customer, partner, balance, master, booking, first_id = invalidated_booking(benefits)
    first = send(client, "GET", f"{USER}/benefit-service-orders/{first_id}", customer)
    path = f"{USER}/benefit-booking-requests/{first['booking_request_id']}"
    send(client, "POST", f"{path}/cancel", partner, expected=404)
    assert send(client, "POST", f"{path}/cancel", customer)["status"] == "cancelled"
    assert send(client, "POST", f"{path}/cancel", customer)["status"] == "cancelled"
    assert "reschedule" not in send(client, "GET", f"{USER}/benefit-service-orders/{first_id}", customer)["available_actions"]
    send(client, "PATCH", master, admin, {"is_open": True})
    base = f"{USER}/benefit-balances/{balance}/youth-partner-bookings"
    send(client, "POST", base, customer, {**booking, "booking_request_id": first["booking_request_id"]}, 409, uuid4())
    with contextmanager(app.dependency_overrides[get_db])() as db:
        assert db.get(BenefitBalance, balance).reserved_count == 0
