"""[新增] 用 Bearer、Mock 存储和隔离数据库验证青年伙伴预约。"""

from contextlib import contextmanager
from datetime import datetime, time, timedelta, timezone
from io import BytesIO
from json import dumps, loads
from logging import LogRecord
from uuid import uuid4
from zoneinfo import ZoneInfo

from PIL import Image
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app.core.config import get_settings
from app.db.database import get_db
from app.main import MockStorageAccessFilter, app
from app.models import (
    BenefitBalance,
    BenefitGrant,
    BenefitIssueRequest,
    BenefitOrderEvent,
    BenefitPurchaseBatch,
    BenefitServiceOrder,
    MediaAsset,
    ServiceLocation,
    YouthPartnerAvailability,
)
from app.models import YouthPartnerIdentityAccess
from app.services.benefit_common import BenefitKeys
from app.services import youth_partner_bookings, youth_partner_schedule
from app.services.service_location_lifecycle import (
    reconcile_due_service_locations,
    reconcile_enterprise_service_locations,
)
from app.services.youth_partner_profiles import PHOTO_PREFIX
from test_benefit_flows import FULFILL, OPS, USER, benefits, configure, send
from test_user_relationships import client, login

PROFILE = f"{USER}/youth-partner-profile"
PHOTO = f"{USER}/youth-partner-photo"
IDENTITY = f"{USER}/youth-partner-identity"
ZONE = ZoneInfo("Asia/Shanghai")


def all_day_hours():
    return {str(day): [{"start": "00:00", "end": "24:00"}] for day in range(1, 8)}


def test_signed_mock_paths_are_redacted_from_access_logs():
    message = '%s - "%s %s HTTP/%s" %d'
    record = LogRecord(
        "uvicorn.access",
        20,
        "",
        0,
        message,
        ("127.0.0.1", "GET", "/api/mock-storage/download/private-token", "1.1", 200),
        None,
    )
    assert MockStorageAccessFilter().filter(record)
    assert "private-token" not in record.getMessage()
    assert "/api/mock-storage/download/[redacted]" in record.getMessage()


def upload(client, actor, path, color, **extra):
    raw = BytesIO()
    Image.new("RGB", (40, 60), color).save(raw, format="PNG")
    data = raw.getvalue()
    granted = send(
        client,
        "POST",
        f"{path}/upload-authorizations",
        actor,
        {
            "filename": "photo.png",
            "content_type": "image/png",
            "size_bytes": len(data),
            **extra,
        },
    )
    reply = client.put(granted["upload_url"], headers=granted["required_headers"], content=data)
    assert reply.status_code == 200
    saved = send(
        client, "POST", f"{path}/complete", actor, {"asset_id": granted["asset_id"], **extra}
    )
    assert "download_url" not in saved and "image_url" not in saved
    return saved["asset_id"]


def prepare(benefits, *, mixed=False):
    client, admin, customer, partner, enterprise, batch, version, now = configure(
        benefits, youth=True, different_description=mixed
    )
    grant = send(
        client,
        "POST",
        f"/api/enterprises/{enterprise}/benefit-purchases/{batch}/issues",
        admin,
        {"items": [{"recipient_phone": "13800000002"}]},
        201,
        uuid4(),
    )["items"][0]["grant_id"]
    location_path = f"/api/enterprises/{enterprise}/benefit-grants/{grant}/service-locations"
    location = {
        "name": "社区",
        "address": "测试地址",
        "area_code": "A1",
        "time_zone": "Asia/Shanghai",
        "weekly_opening_hours": all_day_hours(),
        "travel_before_minutes": 15,
        "travel_after_minutes": 30,
    }
    saved = send(client, "PUT", location_path, admin, {"items": [location]})[0]
    send(client, "GET", location_path, customer, expected=404)
    claim = send(client, "POST", f"{USER}/benefit-claims", customer, {"grant_id": grant}, 201)
    card = claim["cards"][0]
    assert (card["appointment_handler"], card["offline_duration_minutes"]) == ("youth_partner", 45)
    photo = upload(client, partner, PHOTO, "blue")
    application = send(
        client,
        "PUT",
        PROFILE,
        partner,
        {
            "display_name": "青青",
            "tags": ["数码达人"],
            "photo_asset_id": photo,
            "requested_service_version_ids": [version],
            "requested_area_codes": ["A1"],
        },
    )
    partner_id = application["partner_id"]
    send(client, "POST", f"{PROFILE}/submit", partner, expected=409)
    first = upload(client, partner, IDENTITY, "red", side="portrait")
    second = upload(client, partner, IDENTITY, "green", side="emblem")
    send(client, "GET", f"/api/media-assets/{first}", partner, expected=404)
    send(
        client,
        "POST",
        f"{IDENTITY}/complete",
        partner,
        {"side": "portrait", "asset_id": second},
        404,
    )
    assert send(client, "POST", f"{PROFILE}/submit", partner)["status"] == "pending_review"
    review = f"{OPS}/youth-partners/{partner_id}"
    send(client, "GET", f"{review}/identity-documents", admin, expected=403)
    send(
        client,
        "PUT",
        f"{OPS}/benefit-staff/1",
        admin,
        {"roles": ["dispatcher", "identity_reviewer"]},
    )
    output = send(client, "GET", f"{review}/identity-documents", admin)
    assert set(output) == {"portrait", "emblem"}
    assert client.get(output["portrait"]["download_url"]).status_code == 200
    assert send(client, "GET", f"{OPS}/youth-partners?status=pending_review", admin)["total"] == 1
    approved = send(
        client,
        "POST",
        f"{review}/review",
        admin,
        {
            "decision": "approve",
            "approved_service_version_ids": [version],
            "approved_area_codes": ["A1"],
        },
    )
    assert approved["status"] == "approved"
    send(client, "GET", f"{review}/identity-documents", admin, expected=404)
    start = datetime.combine(now.astimezone(ZONE).date() + timedelta(days=1), time(10), tzinfo=ZONE)
    # 模拟迁移前已保存的区域匹配排班，新发布排班必须显式选择地点。
    with contextmanager(app.dependency_overrides[get_db])() as db, db.begin():
        db.add(YouthPartnerAvailability(
            partner_id=partner_id, starts_at=start.astimezone(timezone.utc),
            ends_at=(start + timedelta(hours=5)).astimezone(timezone.utc),
            locations_explicit=False,
        ))
    return (
        client,
        admin,
        customer,
        partner,
        card["balance_id"],
        saved,
        location_path,
        partner_id,
        start,
    )


def test_youth_partner_identity_reservation_check_in_and_review(benefits, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "object_storage_meike_target_code", "meike-test")
    monkeypatch.setattr(
        settings,
        "object_storage_v2_targets",
        SecretStr(dumps({"meike-test": {"mode": "mock", "region": "local", "bucket": "demo"}})),
    )
    client, admin, customer, partner, balance, location, location_path, partner_id, start = prepare(
        benefits
    )
    base = f"{USER}/benefit-balances/{balance}"
    places = send(client, "GET", f"{base}/service-locations", customer)
    assert places[0]["location_id"] == location["location_id"]
    path = f"{base}/youth-partners?grant_location_id={location['grant_location_id']}"
    candidates = send(client, "GET", path, customer)["items"]
    assert len(candidates) == 1 and candidates[0]["partner_id"] == partner_id
    assert client.get(candidates[0]["photo"]["image_url"]).status_code == 200
    with contextmanager(app.dependency_overrides[get_db])() as db:
        photo = db.scalar(select(MediaAsset).where(MediaAsset.purpose == "partner_photo"))
        assert photo.storage_target_code == "meike-test"
        assert photo.object_key.startswith(f"{PHOTO_PREFIX}/")
        identity_photos = db.scalars(
            select(MediaAsset).where(MediaAsset.purpose == "partner_identity")
        ).all()
        assert len(identity_photos) == 2
        assert all(asset.storage_target_code is None for asset in identity_photos)
    assert candidates[0]["rating_count"] == 0 and candidates[0]["availability_label"] == "tomorrow"
    slots_url = f"{base}/youth-partners/{partner_id}/slots?grant_location_id={location['grant_location_id']}"
    slot = send(client, "GET", slots_url, customer)["slots"][0]
    request = {
        "partner_id": partner_id,
        "grant_location_id": location["grant_location_id"],
        "starts_at": slot["starts_at"],
    }
    booking_note = "想和您一起翻翻旧相册。"
    endpoint = f"{base}/youth-partner-bookings"
    send(client, "POST", endpoint, customer, {**request, "booking": "字" * 201}, 422, uuid4())
    request["booking"] = f"  {booking_note}  "
    send(client, "POST", f"{base}/service-orders", customer, {}, 409, uuid4())
    key = uuid4()
    created = send(client, "POST", endpoint, customer, request, 201, key)
    assert created["booking_status"] == "pending_confirmation"
    assert (created["enterprise_name"], created["benefit_name"]) == ("合作企业", "陪聊")
    assert "id" not in created
    assert created["location"]["location_id"] == location["location_id"]
    assert created["location"]["grant_location_id"] == location["grant_location_id"]
    assert created["location"]["service_location_id"] == location["service_location_id"]
    assert "id" not in created["location"]
    assert created["booking"] == booking_note
    assert "booking" not in created["location"] and "has_booking_note" not in created["request_data"]
    order_id = created["order_id"]
    assert (
        send(client, "POST", endpoint, customer, {**request, "booking": booking_note}, key=key)["order_id"]
        == order_id
    )
    send(client, "POST", endpoint, customer, {**request, "booking": "换一个话题"}, 409, key)
    send(client, "POST", endpoint, customer, request, 409, uuid4())
    notices = send(client, "GET", f"{USER}/notifications", partner)["items"]
    assert [notice["type"] for notice in notices] == ["service_booking_created"]
    assert notices[0]["payload"]["service_order_id"] == order_id
    assert notices[0]["payload"]["booking_request_id"] == created["booking_request_id"]
    assert notices[0]["payload"]["scheduled_start_at"] == created["scheduled_start_at"]
    assert notices[0]["payload"]["confirm_by"] == created["confirm_by"]
    assert booking_note not in dumps(notices, ensure_ascii=False)
    assert send(client, "GET", f"{USER}/notifications", customer)["total"] == 0
    read = f"{FULFILL}/{order_id}"
    assigned = send(client, "GET", read, partner)
    assert "address" not in assigned["location"] and assigned["booking"] == booking_note
    assert (assigned["enterprise_name"], assigned["benefit_name"]) == ("合作企业", "陪聊")
    assert send(client, "GET", FULFILL, partner)["items"][0]["booking"] == booking_note
    customer_order_view = send(client, "GET", f"{USER}/benefit-service-orders", customer)["items"][0]
    assert customer_order_view["booking"] == booking_note
    assert (customer_order_view["enterprise_name"], customer_order_view["benefit_name"]) == ("合作企业", "陪聊")
    assert send(client, "GET", read, admin)["booking"] is None
    assert send(client, "GET", FULFILL, admin)["items"][0]["booking"] is None
    with contextmanager(app.dependency_overrides[get_db])() as db:
        saved_order = db.get(BenefitServiceOrder, order_id)
        assert booking_note not in dumps(saved_order.request_data, ensure_ascii=False)
        private = BenefitKeys().open(
            saved_order.private_data_key_version, "order-private", saved_order.private_data_ciphertext
        )
        assert loads(private)["booking"] == booking_note
    send(
        client,
        "POST",
        f"{read}/actions",
        admin,
        {"action": "start", "expected_version": 1},
        409,
        uuid4(),
    )
    action = f"{read}/youth-partner-actions"
    confirm_key = uuid4()
    send(client, "POST", action, partner, {"action": "confirm"}, key=confirm_key)
    send(client, "POST", action, partner, {"action": "confirm"}, key=confirm_key)
    assert send(client, "GET", read, partner)["location"]["address"] == "测试地址"
    customer_order = f"{USER}/benefit-service-orders/{order_id}"
    send(client, "POST", f"{customer_order}/check-in-code", customer, expected=409)
    send(client, "POST", f"{customer_order}/rating", customer, {"score": 5}, 409)
    monkeypatch.setattr(
        youth_partner_bookings,
        "now_utc",
        lambda: start.astimezone(timezone.utc) + timedelta(minutes=20),
    )
    qr = send(client, "POST", f"{customer_order}/check-in-code", customer)
    renewed = send(client, "POST", f"{customer_order}/check-in-code", customer)
    scan = f"{FULFILL}/youth-partner-check-in"
    payload = {"qr_payload": renewed["qr_payload"]}
    send(client, "POST", scan, partner, {"qr_payload": qr["qr_payload"]}, 404, uuid4())
    send(client, "POST", scan, admin, payload, 404, uuid4())
    replay = uuid4()
    started = send(client, "POST", scan, partner, payload, key=replay)
    assert (started["booking_status"], started["reserved_count"], started["used_count"]) == (
        "in_service",
        0,
        1,
    )
    assert send(client, "POST", scan, partner, payload, key=replay)["used_count"] == 1
    send(client, "POST", scan, partner, payload, 409, uuid4())
    enterprise_id = int(location_path.split("/")[3])
    send(client, "PATCH", f"/api/enterprises/{enterprise_id}/service-locations/{location['service_location_id']}", admin,
         {"address": "Relocated venue", "address_change_kind": "relocation"})
    ongoing = send(client, "GET", customer_order, customer)
    assert ongoing["booking_status"] == "in_service" and ongoing["used_count"] == 1
    assert ongoing["location"]["address"] == "测试地址"
    monkeypatch.setattr(
        youth_partner_bookings,
        "now_utc",
        lambda: start.astimezone(timezone.utc) + timedelta(minutes=75),
    )
    finish_key = uuid4()
    done = send(client, "POST", action, partner, {"action": "finish"}, key=finish_key)
    assert done["booking_status"] == "completed" and done["used_count"] == 1
    assert done["booking"] == booking_note
    assert done["service_duration_seconds"] == 40 * 60
    replayed = send(client, "POST", action, partner, {"action": "finish"}, key=finish_key)
    assert replayed["service_duration_seconds"] == done["service_duration_seconds"]
    notices = send(client, "GET", f"{USER}/notifications", customer)["items"]
    assert [notice["type"] for notice in notices] == ["service_booking_completed", "service_booking_confirmed"]
    assert all(notice["payload"]["service_order_id"] == order_id for notice in notices)
    assert send(client, "GET", f"{USER}/notifications", partner)["total"] == 1
    assert send(client, "GET", f"{USER}/notifications", admin)["total"] == 0
    details = send(client, "GET", f"/api/youth-partners/{partner_id}", customer)
    assert (details["completed_service_count"], details["total_service_seconds"]) == (1, 2400)
    send(client, "POST", f"{customer_order}/rating", customer, {"score": 5})
    send(client, "POST", f"{customer_order}/rating", customer, {"score": 1}, 409)
    assert send(client, "GET", customer_order, customer)["rating"]["score"] == 5
    # 已撤销的地点只保留在订单快照中。恢复一个可用地点后再验证伙伴评分。
    send(client, "PUT", location_path, admin, {"items": []})
    assert send(client, "GET", f"{base}/youth-partners", customer)["items"] == []
    send(client, "PUT", f"{location_path}/bindings", admin, {"items": [{
        "service_location_id": location["service_location_id"],
        "travel_before_minutes": location["travel_before_minutes"],
        "travel_after_minutes": location["travel_after_minutes"],
    }]})
    candidate = send(client, "GET", f"{base}/youth-partners?sort=rating_desc", customer)["items"][0]
    assert (
        candidate["completed_service_count"],
        candidate["average_rating"],
        candidate["rating_count"],
    ) == (1, 5, 1)
    with contextmanager(app.dependency_overrides[get_db])() as db:
        assert len(list(db.scalars(select(YouthPartnerIdentityAccess)))) == 1
        events = list(
            db.scalars(
                select(BenefitOrderEvent)
                .where(BenefitOrderEvent.service_order_id == order_id)
                .order_by(BenefitOrderEvent.order_version)
            )
        )
        assert [(e.action, e.reserved_delta, e.used_delta) for e in events] == [
            ("create", 1, 0),
            ("confirm_booking", 0, 0),
            ("check_in", -1, 1),
            ("finish_partner_service", 0, 0),
        ]


def test_youth_partner_rejection_and_expiry_release_quota(benefits, monkeypatch):
    client, _, customer, partner, balance, location, _, partner_id, start = prepare(benefits)
    base = f"{USER}/benefit-balances/{balance}/youth-partner-bookings"
    request = {
        "partner_id": partner_id,
        "location_id": location["location_id"],
        "starts_at": (start + timedelta(minutes=15)).isoformat(),
    }
    key = uuid4()
    order = send(client, "POST", base, customer, request, 201, key)
    assert order["booking"] is None
    assert send(client, "POST", base, customer, {**request, "booking": " "}, key=key)["order_id"] == order["order_id"]
    action = f"{FULFILL}/{order['order_id']}/youth-partner-actions"
    rejected = send(
        client,
        "POST",
        action,
        partner,
        {"action": "reject", "reason_code": "unavailable", "reason_text": "临时有事"},
        key=uuid4(),
    )
    assert rejected["booking_status"] == "rejected" and rejected["reserved_count"] == 0
    detail = send(client, "GET", f"{USER}/benefit-service-orders/{order['order_id']}", customer)
    assert detail["reason_text"] == "临时有事"
    second = send(client, "POST", base, customer, request, 201, uuid4())
    expired_at = datetime.fromisoformat(second["confirm_by"].replace("Z", "+00:00")).replace(
        tzinfo=timezone.utc
    )
    monkeypatch.setattr(youth_partner_bookings, "now_utc", lambda: expired_at)
    with contextmanager(app.dependency_overrides[get_db])() as db:
        assert youth_partner_bookings.expire_bookings(db) == 1
        assert youth_partner_bookings.expire_bookings(db) == 0
        assert db.get(BenefitBalance, balance).reserved_count == 0
    detail = send(client, "GET", f"{USER}/benefit-service-orders/{second['order_id']}", customer)
    assert detail["booking_status"] == "confirmation_expired"
    messages = send(client, "GET", f"{USER}/notifications", customer)["items"]
    assert [item["type"] for item in messages] == ["service_booking_confirmation_expired", "service_booking_rejected"]
    assert messages[0]["payload"]["service_order_id"] == second["order_id"]
    assert messages[0]["payload"]["booking_request_id"] == second["booking_request_id"]
    assert messages[0]["payload"]["reason_code"] == "confirmation_expired"
    messages = send(client, "GET", f"{USER}/notifications", partner)["items"]
    assert [item["type"] for item in messages] == ["service_booking_confirmation_expired", "service_booking_created", "service_booking_created"]


def test_partner_cancellation_notifies_customer_once(benefits):
    client, admin, customer, partner, balance, location, _, partner_id, start = prepare(benefits)
    base = f"{USER}/benefit-balances/{balance}/youth-partner-bookings"
    order = send(client, "POST", base, customer, {
        "partner_id": partner_id, "location_id": location["location_id"],
        "starts_at": (start + timedelta(minutes=15)).isoformat(),
    }, 201, uuid4())
    action = f"{FULFILL}/{order['order_id']}/youth-partner-actions"
    send(client, "POST", action, partner, {"action": "confirm"}, key=uuid4())
    body = {"action": "cancel", "reason_code": "unavailable", "reason_text": "临时有事"}
    key = uuid4()
    cancelled = send(client, "POST", action, partner, body, key=key)
    assert cancelled["reserved_count"] == 0
    send(client, "POST", action, partner, body, key=key)
    notices = send(client, "GET", f"{USER}/notifications", customer)["items"]
    assert [notice["type"] for notice in notices] == ["service_booking_cancelled", "service_booking_confirmed"]
    assert notices[0]["payload"]["reason_code"] == "unavailable"
    assert send(client, "GET", f"{USER}/notifications", partner)["total"] == 1
    assert send(client, "GET", f"{USER}/notifications", admin)["total"] == 0


def test_public_details_and_private_marks_follow_availability(benefits):
    client, admin, customer, partner, balance, location, _, partner_id, _ = prepare(benefits)
    details = f"/api/youth-partners/{partner_id}"
    marks = f"{USER}/youth-partner-marks"
    mark = f"{marks}/{partner_id}"
    public_fields = {
        "specialties": ["手机教学", "手机教学", "陪伴倾听"],
        "message_to_users": "很高兴见到您",
    }
    editor = f"{OPS}/youth-partners/{partner_id}/public-details"
    send(client, "PATCH", editor, customer, public_fields, 403)
    send(client, "PATCH", editor, admin, public_fields)
    payload = send(client, "GET", details, customer)
    assert payload["specialties"] == ["手机教学", "陪伴倾听"]
    assert payload["message_to_users"] == "很高兴见到您"
    assert not payload["is_marked"] and not payload["can_book"] and not payload["can_consult"]
    assert "identity_upload_status" not in payload and "photo_asset_id" not in payload
    # 伙伴优先预约页只传权益，使用全部匹配地点的可约时间。
    by_balance = send(client, "GET", f"{details}?balance_id={balance}", customer)
    candidates = send(
        client, "GET", f"{USER}/benefit-balances/{balance}/youth-partners", customer
    )["items"]
    assert by_balance["can_book"]
    assert by_balance["earliest_start_at"] == candidates[0]["earliest_start_at"]
    assert by_balance["availability_label"] == candidates[0]["availability_label"]
    send(client, "GET", f"{details}?balance_id={balance}", partner, expected=404)
    slot_details = f"{details}?balance_id={balance}&location_id={location['location_id']}"
    assert send(client, "GET", slot_details, customer)["can_book"]
    send(client, "GET", slot_details, partner, expected=404)
    send(client, "GET", f"{details}?location_id={location['location_id']}", customer, expected=422)
    assert client.put(mark, headers=customer).status_code == 204
    page = send(client, "GET", marks, customer)
    assert page["total"] == 1 and page["items"][0]["partner_id"] == partner_id
    assert send(client, "GET", marks, admin)["total"] == 0
    assert client.put(mark, headers=customer).status_code == 204
    repeated = send(client, "GET", marks, customer)
    assert repeated["total"] == 1
    assert repeated["items"][0]["marked_at"] == page["items"][0]["marked_at"]
    assert send(client, "GET", details, customer)["is_marked"]
    send(client, "PUT", f"{OPS}/benefit-staff/3", admin, {"roles": []})
    send(client, "GET", details, customer, expected=404)
    unavailable = send(client, "GET", marks, customer)["items"][0]
    assert unavailable["is_available"] is False and unavailable["partner"] is None
    assert client.delete(mark, headers=customer).status_code == 204
    assert client.delete(mark, headers=customer).status_code == 204
    assert send(client, "GET", marks, customer)["total"] == 0


def test_youth_partner_shared_schedule_and_unattended_booking(benefits, monkeypatch):
    client, admin, customer, partner, balance, location, _, partner_id, start = prepare(
        benefits, mixed=True
    )
    base = f"{USER}/benefit-balances/{balance}/youth-partner-bookings"
    request = {
        "partner_id": partner_id,
        "location_id": location["location_id"],
        "starts_at": (start + timedelta(minutes=15)).isoformat(),
    }
    order = send(client, "POST", base, customer, request, 201, uuid4())
    with contextmanager(app.dependency_overrides[get_db])() as db:
        other = db.scalar(select(BenefitBalance.id).where(BenefitBalance.id != balance))
    regular = send(
        client,
        "POST",
        f"{USER}/benefit-balances/{other}/service-orders",
        customer,
        {},
        201,
        uuid4(),
    )
    generic_action = {
        "action": "confirm_booking",
        "expected_version": 1,
        "assignee_user_id": 3,
        "scheduled_start_at": start.isoformat(),
        "scheduled_end_at": (start + timedelta(minutes=15)).isoformat(),
    }
    # 普通派单与实际服务不重叠，但与预约前的通勤重叠。
    send(client, "POST", f"{FULFILL}/{regular['order_id']}/actions", admin, generic_action, 409, uuid4())
    cancel_path = f"{USER}/benefit-service-orders/{order['order_id']}/cancel"
    cancelled = send(
        client,
        "POST",
        cancel_path,
        customer,
        {"reason": "changed_mind", "expected_version": 1},
        key=uuid4(),
    )
    assert cancelled["booking_status"] == "cancelled" and cancelled["reserved_count"] == 0
    send(client, "POST", f"{FULFILL}/{regular['order_id']}/actions", admin, generic_action, key=uuid4())
    send(client, "POST", base, customer, request, 409, uuid4())
    request["starts_at"] = (start + timedelta(minutes=30)).isoformat()
    booked = send(client, "POST", base, customer, request, 201, uuid4())
    action = f"{FULFILL}/{booked['order_id']}/youth-partner-actions"
    send(client, "POST", action, partner, {"action": "confirm"}, key=uuid4())
    end = start.astimezone(timezone.utc) + timedelta(minutes=75)
    monkeypatch.setattr(youth_partner_bookings, "now_utc", lambda: end)
    with contextmanager(app.dependency_overrides[get_db])() as db:
        assert youth_partner_bookings.expire_bookings(db) == 1
    detail = send(client, "GET", f"{USER}/benefit-service-orders/{booked['order_id']}", customer)
    assert (detail["booking_status"], detail["reserved_count"], detail["used_count"]) == (
        "no_show",
        0,
        0,
    )
    notices = send(client, "GET", f"{USER}/notifications", customer)["items"]
    assert [notice["type"] for notice in notices] == ["service_booking_no_show", "service_booking_confirmed"]
    notices = send(client, "GET", f"{USER}/notifications", partner)["items"]
    assert [notice["type"] for notice in notices] == ["service_booking_no_show", "service_booking_created", "service_booking_cancelled", "service_booking_created"]


def test_location_creation_requires_explicit_full_week_and_accepts_midnight(benefits):
    client, admin, customer, partner, balance, location, old_path, partner_id, _ = prepare(benefits)
    root = f"/api/enterprises/{old_path.split('/')[3]}/service-locations"
    body = {"name": "Test hours", "address": "Address", "area_code": "A1", "time_zone": "Asia/Shanghai"}
    for path in (root, f"{OPS}/service-locations"):
        send(client, "POST", path, admin, body, 422)
        send(client, "POST", path, admin, {**body, "weekly_opening_hours": {}}, 422)
        send(client, "POST", path, admin, {**body, "weekly_opening_hours": {"1": []}}, 422)
    for window in (
        [{"start": "24:00", "end": "24:00"}],
        [{"start": "00:00", "end": "24:01"}],
        [{"start": "00:00", "end": "24:00"}, {"start": "12:00", "end": "13:00"}],
    ):
        send(client, "POST", root, admin, {**body, "weekly_opening_hours": {**all_day_hours(), "1": window}}, 422)
    hours = {**all_day_hours(), "2": [{"start": "08:00", "end": "12:00"},
                                      {"start": "14:00", "end": "24:00:00"}], "3": []}
    created = send(client, "POST", f"{OPS}/service-locations", admin, {
        **body, "weekly_opening_hours": hours,
        "holiday_opening_overrides": {"2027-01-01": [{"start": "00:00", "end": "24:00"}]},
        "temporary_closures": {"2027-01-01": {"intervals": [{"start": "22:00", "end": "24:00"}]}},
    }, 201)
    assert created["weekly_opening_hours"]["2"][-1]["end"] == "24:00"
    assert created["weekly_opening_hours"]["3"] == []
    assert created["holiday_opening_overrides"]["2027-01-01"][0]["end"] == "24:00"
    assert created["temporary_closures"]["2027-01-01"]["intervals"][0]["end"] == "24:00"
    legacy = {**body, "travel_before_minutes": 0, "travel_after_minutes": 0}
    send(client, "PUT", old_path, admin, {"items": [location, legacy]}, 422)
    rows = send(client, "PUT", old_path, admin, {
        "items": [location, {**legacy, "weekly_opening_hours": all_day_hours()}],
    })
    saved = send(client, "GET", f"{root}/{rows[1]['service_location_id']}", admin)
    assert saved["weekly_opening_hours"]["1"][0]["end"] == "24:00"
    path = f"{root}/{location['service_location_id']}"
    send(client, "PATCH", path, admin, {"weekly_opening_hours": {}}, 422)
    send(client, "PATCH", path, admin, {"weekly_opening_hours": {"1": []}}, 422)
    base = f"{USER}/benefit-balances/{balance}"
    slots_url = f"{base}/youth-partners/{partner_id}/slots?grant_location_id={location['grant_location_id']}"
    slot = send(client, "GET", slots_url, customer)["slots"][0]
    order = send(client, "POST", f"{base}/youth-partner-bookings", customer, {
        "partner_id": partner_id, "grant_location_id": location["grant_location_id"], "starts_at": slot["starts_at"],
    }, 201, uuid4())
    closed_week = {str(day): [] for day in range(1, 8)}
    send(client, "PATCH", path, admin, {"weekly_opening_hours": closed_week})
    assert send(client, "GET", slots_url, customer)["slots"] == []
    assert send(client, "GET", f"{USER}/benefit-service-orders/{order['order_id']}", customer)["booking_status"] == "reschedule_required"
    with contextmanager(app.dependency_overrides[get_db])() as db:
        assert db.get(BenefitBalance, balance).reserved_count == 0


def test_location_duplicate_registration_and_edit_rejected(benefits):
    client, admin, _, _, _, location, old_path, _, _ = prepare(benefits)
    root = f"/api/enterprises/{old_path.split('/')[3]}/service-locations"
    master = send(client, "GET", f"{root}/{location['service_location_id']}", admin)
    body = {
        "name": master["name"], "address": master["address"], "area_code": master["area_code"],
        "time_zone": master["time_zone"], "weekly_opening_hours": all_day_hours(),
    }
    for duplicate in (body, {**body, "arrival_notes": "不同入场说明", "area_code": "A2"}):
        result = send(client, "POST", root, admin, duplicate, 409)
        assert result["code"] == "service_location_duplicate"
    send(client, "PATCH", f"{root}/{master['location_id']}", admin, {"is_open": False})
    assert send(client, "POST", root, admin, body, 409)["code"] == "service_location_duplicate"
    legacy = {**body, "travel_before_minutes": 0, "travel_after_minutes": 0}
    assert send(client, "PUT", old_path, admin, {"items": [location, legacy]}, 409)["code"] == "service_location_duplicate"
    second = send(client, "POST", root, admin, {**body, "name": "另一场地"}, 201)
    assert send(client, "PATCH", f"{root}/{second['location_id']}", admin, {"name": master["name"]}, 409)["code"] == "service_location_duplicate"
    # 不同房间同址可登记；同一运营方内规范化名称和地址后仍拒绝重复。
    operator = send(client, "POST", f"{OPS}/service-locations", admin, {**body, "name": "Room A"}, 201)
    result = send(client, "POST", f"{OPS}/service-locations", admin, {**body, "name": "Ｒｏｏｍ  Ａ"}, 409)
    assert result["code"] == "service_location_duplicate"
    assert send(client, "GET", f"{OPS}/service-locations/{operator['location_id']}", admin)["name"] == "Room A"
    send(client, "PATCH", f"{root}/{master['location_id']}", admin, {"is_open": True})
    rows = send(client, "PUT", f"{old_path}/bindings", admin, {"items": [
        {"service_location_id": master["location_id"]}, {"service_location_id": second["location_id"]},
    ]})
    legacy_rows = send(client, "GET", old_path, admin)
    legacy_rows[1]["name"] = master["name"]
    assert send(client, "PUT", old_path, admin, {"items": legacy_rows}, 409)["code"] == "service_location_duplicate"
    assert len(rows) == 2 and send(client, "GET", root, admin)["total"] == 2


def test_enterprise_service_locations_and_grant_bindings(benefits):
    client, admin, customer, partner, balance, _, old_path, _, _ = prepare(benefits)
    enterprise_id = int(old_path.split("/")[3])
    grant_id = int(old_path.split("/")[5])
    locations_path = f"/api/enterprises/{enterprise_id}/service-locations"

    created = send(
        client,
        "POST",
        locations_path,
        admin,
        {
            "service_type": "benefit",
            "name": "企业活动室",
            "area_code": "A1",
            "time_zone": "Asia/Shanghai",
            "address": "Location address",
            "arrival_notes": "前台登记",
            "weekly_opening_hours": {
                **{str(day): [] for day in range(1, 8)},
                "1": [{"start": "09:00", "end": "17:00"}],
                "6": [],
            },
            "holiday_opening_overrides": {"2027-01-01": []},
            "temporary_closures": {
                "2027-01-02": {
                    "closed_all_day": False,
                    "intervals": [{"start": "12:00", "end": "13:00"}],
                    "reason": "临时维护",
                }
            },
        },
        201,
    )
    service_location_id = created["location_id"]
    assert created["enterprise_id"] == enterprise_id
    assert created["source_type"] == "enterprise" and created["is_open"] is True
    assert created["address"] == "Location address"
    assert send(client, "GET", f"{locations_path}/{service_location_id}", admin) == created
    assert any(
        row["location_id"] == service_location_id
        for row in send(client, "GET", f"{locations_path}/available", admin)["items"]
    )
    send(client, "GET", locations_path, customer, expected=404)

    updated = send(
        client,
        "PATCH",
        f"{locations_path}/{service_location_id}",
        admin,
        {"name": "Enterprise venue (east)", "arrival_notes": "Check in at reception"},
    )
    assert updated["name"] == "Enterprise venue (east)"
    assert updated["address"] == "Location address"
    assert updated["arrival_notes"] == "Check in at reception"

    bindings = send(
        client,
        "PUT",
        f"{old_path}/bindings",
        admin,
        {
            "items": [
                {
                    "service_location_id": service_location_id,
                    "sort_order": 2,
                    "travel_before_minutes": 10,
                    "travel_after_minutes": 15,
                }
            ]
        },
    )
    assert len(bindings) == 1
    assert bindings[0]["service_location_id"] == service_location_id
    assert bindings[0]["grant_location_id"] > 0
    assert bindings[0]["name"] == "Enterprise venue (east)"

    linked = send(
        client,
        "GET",
        f"{USER}/benefit-balances/{balance}/service-locations",
        customer,
    )
    assert linked[0]["service_location_id"] == service_location_id
    assert linked[0]["grant_location_id"] == bindings[0]["grant_location_id"]
    with contextmanager(app.dependency_overrides[get_db])() as db, db.begin():
        db.get(ServiceLocation, service_location_id).name = "Authoritative master name"
    linked_again = send(
        client,
        "GET",
        f"{USER}/benefit-balances/{balance}/service-locations",
        customer,
    )
    assert linked_again[0]["name"] == "Authoritative master name"


def test_closed_bound_location_remains_manageable_and_reopens_with_same_binding(benefits):
    client, admin, customer, partner, balance, first, old_path, partner_id, _ = prepare(benefits)
    enterprise_id = int(old_path.split("/")[3])
    master_path = f"/api/enterprises/{enterprise_id}/service-locations"
    second = send(client, "POST", master_path, admin, {
        "name": "Second venue", "address": "Second address", "area_code": "A1",
        "time_zone": "Asia/Shanghai", "weekly_opening_hours": all_day_hours(),
    }, 201)
    second_id = second["location_id"]
    binding_path = f"{old_path}/bindings"
    requested = [
        {"service_location_id": first["service_location_id"], "travel_before_minutes": 15,
         "travel_after_minutes": 30, "sort_order": 0},
        {"service_location_id": second_id, "sort_order": 1},
    ]
    bound = send(client, "PUT", binding_path, admin, {"items": requested})
    second_binding = bound[1]["grant_location_id"]
    send(client, "PATCH", f"{master_path}/{second_id}", admin, {"is_open": False})
    managed = send(client, "GET", old_path, admin)
    assert [(row["grant_location_id"], row["is_open"]) for row in managed] == [
        (first["grant_location_id"], True), (second_binding, False),
    ]
    customer_path = f"{USER}/benefit-balances/{balance}/service-locations"
    assert [row["service_location_id"] for row in send(client, "GET", customer_path, customer)] == [
        first["service_location_id"],
    ]
    partner_locations = send(client, "GET", f"{USER}/youth-partner-service-locations", partner)["items"]
    assert second_id not in {row["service_location_id"] for row in partner_locations}
    available = send(client, "GET", f"{master_path}/available", admin)["items"]
    assert second_id not in {row["location_id"] for row in available}
    send(client, "GET", f"{USER}/benefit-balances/{balance}/youth-partners/{partner_id}/slots?grant_location_id={second_binding}",
         customer, expected=409)

    requested[0]["sort_order"] = 2
    updated = send(client, "PUT", binding_path, admin, {"items": requested})
    assert updated[0]["grant_location_id"] == second_binding
    assert updated[0]["is_open"] is False
    # 旧整组 PUT 可直接回传管理清单，开放状态仍由地点主表控制。
    rows = send(client, "GET", old_path, admin)
    rows[0]["is_open"] = True
    saved = send(client, "PUT", old_path, admin, {"items": rows})
    assert saved[0]["grant_location_id"] == second_binding and saved[0]["is_open"] is False

    third = send(client, "POST", master_path, admin, {
        "name": "Unbound venue", "address": "Third address", "area_code": "A1",
        "time_zone": "Asia/Shanghai", "weekly_opening_hours": all_day_hours(),
    }, 201)
    send(client, "PATCH", f"{master_path}/{third['location_id']}", admin, {"is_open": False})
    send(client, "PUT", binding_path, admin, {"items": [
        *requested, {"service_location_id": third["location_id"]},
    ]}, 409)
    assert send(client, "GET", old_path, admin) == saved
    send(client, "PATCH", f"{master_path}/{second_id}", admin, {"is_open": True})
    reopened = send(client, "GET", customer_path, customer)
    assert [(row["grant_location_id"], row["is_open"]) for row in reopened] == [
        (second_binding, True), (first["grant_location_id"], True),
    ]


def test_enterprise_service_location_tracks_benefit_lifecycle(benefits):
    _, _, _, _, balance_id, _, old_path, _, _ = prepare(benefits)
    enterprise_id = int(old_path.split("/")[3])
    grant_id = int(old_path.split("/")[5])

    # A claimed grant with remaining quota keeps the enterprise location open.
    with contextmanager(app.dependency_overrides[get_db])() as db, db.begin():
        location = db.scalar(
            select(ServiceLocation).where(ServiceLocation.enterprise_id == enterprise_id)
        )
        assert location is not None
        location.is_open = False
        assert reconcile_enterprise_service_locations(db, enterprise_id) == 1
        assert location.is_open is True
        batch = db.scalar(
            select(BenefitPurchaseBatch)
            .join(
                BenefitIssueRequest,
                BenefitIssueRequest.purchase_batch_id == BenefitPurchaseBatch.id,
            )
            .join(
                BenefitGrant,
                BenefitGrant.issue_request_id == BenefitIssueRequest.id,
            )
            .where(BenefitGrant.id == grant_id)
        )
        grant = db.get(BenefitGrant, grant_id)
        balance = db.get(BenefitBalance, balance_id)
        now = datetime.now(timezone.utc)
        batch.status = "closed"
        batch.closed_at = now
        batch.purchased_units = 1
        grant.claimed_at = now - timedelta(days=2)
        grant.valid_from = now - timedelta(days=1)
        grant.valid_until = now - timedelta(seconds=1)
        balance.used_count = balance.granted_count

    # A periodic reconciliation closes after all claims expire/are consumed, and reopens
    # when a new active purchase provides an unissued unit.
    with contextmanager(app.dependency_overrides[get_db])() as db:
        assert reconcile_due_service_locations(db) == 1
        location = db.scalar(
            select(ServiceLocation).where(ServiceLocation.enterprise_id == enterprise_id)
        )
        assert location.is_open is False
    with contextmanager(app.dependency_overrides[get_db])() as db, db.begin():
        batch = db.scalar(
            select(BenefitPurchaseBatch).where(
                BenefitPurchaseBatch.enterprise_id == enterprise_id
            )
        )
        assert batch is not None
        batch.status = "active"
        batch.closed_at = None
        batch.purchased_units = 2

    with contextmanager(app.dependency_overrides[get_db])() as db:
        assert reconcile_due_service_locations(db) == 1
        location = db.scalar(
            select(ServiceLocation).where(ServiceLocation.enterprise_id == enterprise_id)
        )
        assert location.is_open is True
    with contextmanager(app.dependency_overrides[get_db])() as db, db.begin():
        location = db.scalar(
            select(ServiceLocation).where(ServiceLocation.enterprise_id == enterprise_id)
        )
        location.owner_enabled = False
        assert reconcile_enterprise_service_locations(db, enterprise_id) == 1
        assert location.is_open is False


@pytest.mark.parametrize("relocate", [False, True])
def test_operator_location_management_and_booking_change(benefits, relocate):
    client, admin, customer, partner, balance, location, old_path, partner_id, _ = prepare(benefits)
    enterprise_id = int(old_path.split("/")[3])
    enterprise_path = f"/api/enterprises/{enterprise_id}/service-locations"
    operator_path = f"{OPS}/service-locations"
    body = {
        "name": "Operator venue", "area_code": "A1", "time_zone": "Asia/Shanghai",
        "address": "Operator address", "sort_order": 5, "weekly_opening_hours": all_day_hours(),
    }
    send(client, "GET", operator_path, customer, expected=403)
    send(client, "POST", operator_path, partner, body, 403)
    created = send(client, "POST", operator_path, admin, body, 201)
    location_id = created["location_id"]
    path = f"{operator_path}/{location_id}"
    assert created["source_type"] == "operator" and created["enterprise_id"] is None
    assert created["is_open"] and created["sort_order"] == 5
    assert send(client, "GET", path, admin) == created
    send(client, "GET", f"{operator_path}/{location['service_location_id']}", admin, expected=404)
    send(client, "PATCH", f"{enterprise_path}/{location_id}", admin, {"name": "Invalid"}, 404)
    send(client, "PATCH", path, customer, {"is_open": False}, 403)
    send(client, "PATCH", path, admin, {"is_open": None}, 422)
    assert send(client, "GET", operator_path, admin)["total"] == 1
    assert any(row["location_id"] == location_id for row in send(client, "GET", f"{enterprise_path}/available", admin)["items"])
    binding = send(client, "PUT", f"{old_path}/bindings", admin, {"items": [{
        "service_location_id": location_id, "travel_before_minutes": 0, "travel_after_minutes": 0,
    }]})[0]
    legacy = send(client, "GET", old_path, admin)[0]
    send(client, "PUT", old_path, admin, {"items": [{**legacy, "name": "Unauthorized edit"}]}, 403)
    send(client, "PUT", old_path, admin, {"items": [legacy]})
    assert send(client, "GET", path, admin) == created
    base = f"{USER}/benefit-balances/{balance}"
    slot = send(client, "GET", f"{base}/youth-partners/{partner_id}/slots?grant_location_id={binding['grant_location_id']}", customer)["slots"][0]
    order = send(client, "POST", f"{base}/youth-partner-bookings", customer, {
        "partner_id": partner_id, "grant_location_id": binding["grant_location_id"], "starts_at": slot["starts_at"],
    }, 201, uuid4())
    # 共享地点下的另一笔预约应有自己的收件人，不能收到前一笔预约的通知。
    other_customer = login(client, "13800000004")
    with contextmanager(app.dependency_overrides[get_db])() as db:
        grant = db.get(BenefitGrant, int(old_path.split("/")[5]))
        batch_id = db.get(BenefitIssueRequest, grant.issue_request_id).purchase_batch_id
    other_grant = send(client, "POST", f"/api/enterprises/{enterprise_id}/benefit-purchases/{batch_id}/issues", admin,
        {"items": [{"recipient_phone": "13800000004"}]}, 201, uuid4())["items"][0]["grant_id"]
    other_binding = send(client, "PUT", f"/api/enterprises/{enterprise_id}/benefit-grants/{other_grant}/service-locations/bindings", admin,
        {"items": [{"service_location_id": location_id}]})[0]
    other_balance = send(client, "POST", f"{USER}/benefit-claims", other_customer, {"grant_id": other_grant}, 201)["cards"][0]["balance_id"]
    other_base = f"{USER}/benefit-balances/{other_balance}"
    other_slot = send(client, "GET", f"{other_base}/youth-partners/{partner_id}/slots?grant_location_id={other_binding['grant_location_id']}", other_customer)["slots"][0]
    other_order = send(client, "POST", f"{other_base}/youth-partner-bookings", other_customer, {
        "partner_id": partner_id, "grant_location_id": other_binding["grant_location_id"], "starts_at": other_slot["starts_at"],
    }, 201, uuid4())
    if relocate:
        moved = send(client, "PATCH", path, admin, {"address": "New operator address", "address_change_kind": "relocation"})
        assert moved["is_open"] and moved["location_id"] == location_id
        for actor, booked in ((customer, order), (other_customer, other_order)):
            historical = send(client, "GET", f"{USER}/benefit-service-orders/{booked['order_id']}", actor)
            assert historical["terminal_reason"] == "location_relocated"
            assert historical["location"]["address"] == body["address"]
    closed = send(client, "PATCH", path, admin, {"is_open": False})
    assert not closed["is_open"] and not closed["owner_enabled"]
    assert send(client, "GET", f"{operator_path}?is_open=false", admin)["total"] == 1
    assert all(row["location_id"] != location_id for row in send(client, "GET", f"{enterprise_path}/available", admin)["items"])
    cancelled = send(client, "GET", f"{USER}/benefit-service-orders/{order['order_id']}", customer)
    assert cancelled["booking_status"] == "reschedule_required"
    assert send(client, "GET", f"{USER}/benefit-service-orders/{other_order['order_id']}", other_customer)["booking_status"] == "reschedule_required"
    for actor, expected in ((customer, order), (other_customer, other_order)):
        notices = send(client, "GET", f"{USER}/notifications", actor)["items"]
        assert [notice["payload"]["service_order_id"] for notice in notices] == [expected["order_id"]]
    assert send(client, "GET", f"{USER}/notifications", partner)["total"] == 4
    with contextmanager(app.dependency_overrides[get_db])() as db:
        assert db.get(BenefitBalance, balance).reserved_count == 0
    with contextmanager(app.dependency_overrides[get_db])() as db:
        assert reconcile_due_service_locations(db) == 0
    assert not send(client, "GET", path, admin)["is_open"]
    assert send(client, "PATCH", path, admin, {"is_open": True})["is_open"]
    send(client, "PUT", f"{OPS}/benefit-staff/4", admin, {"roles": ["ops"]})
    assert send(client, "GET", path, other_customer)["location_id"] == location_id
    assert send(client, "PATCH", path, other_customer, {"sort_order": 7})["sort_order"] == 7


def test_enterprise_location_limit_includes_closed_and_legacy_creation(benefits, monkeypatch):
    client, admin, _, _, _, location, old_path, _, _ = prepare(benefits)
    monkeypatch.setattr(get_settings(), "benefit_enterprise_service_location_limit", 2)
    enterprise_id = int(old_path.split("/")[3])
    path = f"/api/enterprises/{enterprise_id}/service-locations"
    body = {"name": "Second", "area_code": "A1", "time_zone": "Asia/Shanghai", "address": "Address",
            "weekly_opening_hours": all_day_hours()}
    second = send(client, "POST", path, admin, body, 201)
    send(client, "PATCH", f"{path}/{second['location_id']}", admin, {"is_open": False})
    too_many = send(client, "POST", path, admin, body, 409)
    assert too_many["code"] == "enterprise_location_limit_exceeded"
    legacy_new = {**body, "travel_before_minutes": 0, "travel_after_minutes": 0}
    too_many = send(client, "PUT", old_path, admin, {"items": [legacy_new]}, 409)
    assert too_many["code"] == "enterprise_location_limit_exceeded"
    assert send(client, "GET", path, admin)["total"] == 2
    assert send(client, "GET", old_path, admin)[0]["grant_location_id"] == location["grant_location_id"]
    operator = send(client, "POST", f"{OPS}/service-locations", admin, body, 201)
    assert send(client, "PUT", f"{old_path}/bindings", admin, {"items": [{"service_location_id": operator["location_id"]}]})[0]["service_location_id"] == operator["location_id"]
    assert send(client, "GET", path, admin)["total"] == 2



def test_platform_supervision_independent_of_enterprise_and_rights(benefits):
    client, admin, customer, partner, balance, location, old_path, partner_id, _ = prepare(benefits)
    enterprise_id = int(old_path.split("/")[3])
    location_id = location["service_location_id"]
    owner = login(client, "13800000004")
    send(client, "POST", f"/api/enterprises/{enterprise_id}/members", admin, {
        "user_id": 4, "role": "issuer", "work_display_name": "企业负责人",
    }, 201)
    root = f"{OPS}/enterprise-service-locations"
    path = f"{root}/{location_id}"
    owner_path = f"/api/enterprises/{enterprise_id}/service-locations/{location_id}"
    action = f"{path}/supervision"
    other_org = send(client, "POST", f"{OPS}/enterprises", admin, {
        "code": "second-supervised", "display_name": "第二家企业", "admin_user_id": 1,
    }, 201)["enterprise_id"]
    other_location = send(client, "POST", f"/api/enterprises/{other_org}/service-locations", admin, {
        "name": "第二家企业地点", "area_code": "A1", "time_zone": "Asia/Shanghai", "address": "其他地址",
        "weekly_opening_hours": all_day_hours(),
    }, 201)
    operator = send(client, "POST", f"{OPS}/service-locations", admin, {
        "name": "运营地点", "area_code": "A1", "time_zone": "Asia/Shanghai", "address": "运营地址",
        "weekly_opening_hours": all_day_hours(),
    }, 201)
    assert send(client, "GET", root, admin)["total"] == 2
    assert send(client, "GET", f"{root}?enterprise_id={enterprise_id}", admin)["total"] == 1
    assert send(client, "GET", f"{root}?is_open=false", admin)["items"][0]["location_id"] == other_location["location_id"]
    send(client, "GET", f"{root}/{operator['location_id']}", admin, expected=404)
    for actor in (customer, partner, owner):
        send(client, "GET", root, actor, expected=403)
        send(client, "PATCH", action, actor, {"platform_enabled": False, "reason": "test"}, 403)
    send(client, "PATCH", owner_path, owner, {"platform_enabled": False}, 422)
    base = f"{USER}/benefit-balances/{balance}"
    slot = send(client, "GET", f"{base}/youth-partners/{partner_id}/slots?grant_location_id={location['grant_location_id']}", customer)["slots"][0]
    order = send(client, "POST", f"{base}/youth-partner-bookings", customer, {
        "partner_id": partner_id, "grant_location_id": location["grant_location_id"], "starts_at": slot["starts_at"],
    }, 201, uuid4())
    suspended = send(client, "PATCH", action, admin, {"platform_enabled": False, "reason": "场地整改"})
    assert suspended["owner_enabled"] and not suspended["platform_enabled"] and not suspended["is_open"]
    assert suspended["enterprise_name"] == "合作企业" and suspended["supervision_updated_by"] == 1
    assert send(client, "PATCH", action, admin, {"platform_enabled": False, "reason": "场地整改"}) == suspended
    assert send(client, "GET", f"{root}?platform_enabled=false", admin)["total"] == 1
    assert send(client, "GET", owner_path, owner)["supervision_reason"] == "场地整改"
    history = send(client, "GET", f"{USER}/benefit-service-orders/{order['order_id']}", customer)
    assert history["booking_status"] == "reschedule_required"
    assert history["terminal_reason"] == "location_platform_suspended"
    assert send(client, "GET", f"{OPS}/benefit-coordination-cases", admin)["total"] == 1
    for actor in (customer, partner):
        notices = send(client, "GET", f"{USER}/notifications", actor)["items"]
        assert sum(item["type"] == "service_reschedule_required" for item in notices) == 1
    assert send(client, "GET", f"{base}/service-locations", customer) == []
    assert send(client, "GET", f"{USER}/youth-partner-service-locations", partner)["total"] == 1
    assert send(client, "GET", old_path, admin)[0]["is_open"] is False
    assert not send(client, "PATCH", owner_path, owner, {"is_open": True})["is_open"]
    with contextmanager(app.dependency_overrides[get_db])() as db:
        assert db.get(BenefitBalance, balance).reserved_count == 0
        db.rollback()
        assert reconcile_due_service_locations(db) == 0
    # 平台解除监管也不得覆盖企业主动关闭状态。
    send(client, "PATCH", owner_path, owner, {"is_open": False})
    restored = send(client, "PATCH", action, admin, {"platform_enabled": True, "reason": "整改完成"})
    assert restored["platform_enabled"] and not restored["owner_enabled"] and not restored["is_open"]
    assert send(client, "PATCH", owner_path, owner, {"is_open": True})["is_open"]
    assert send(client, "GET", f"{base}/service-locations", customer)[0]["grant_location_id"] == location["grant_location_id"]
    # 无有效权益的企业解除监管后仍不能开放。
    other = f"{root}/{other_location['location_id']}/supervision"
    send(client, "PATCH", other, admin, {"platform_enabled": False, "reason": "整改"})
    restored = send(client, "PATCH", other, admin, {"platform_enabled": True, "reason": "恢复"})
    assert restored["platform_enabled"] and not restored["is_open"]


def test_location_schedule_change_suspends_future_booking_and_notifies(benefits):
    client, admin, customer, partner, balance, location, old_path, partner_id, _ = prepare(benefits)
    base = f"{USER}/benefit-balances/{balance}"
    slot = send(
        client,
        "GET",
        f"{base}/youth-partners/{partner_id}/slots?grant_location_id={location['grant_location_id']}",
        customer,
    )["slots"][0]
    created = send(
        client,
        "POST",
        f"{base}/youth-partner-bookings",
        customer,
        {
            "partner_id": partner_id,
            "grant_location_id": location["grant_location_id"],
            "starts_at": slot["starts_at"],
        },
        201,
        uuid4(),
    )
    enterprise_id = int(old_path.split("/")[3])
    location_id = location["service_location_id"]
    service_date = datetime.fromisoformat(slot["starts_at"].replace("Z", "+00:00"))
    local_date = service_date.astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat()
    patched = send(
        client,
        "PATCH",
        f"/api/enterprises/{enterprise_id}/service-locations/{location_id}",
        admin,
        {
            "temporary_closures": {
                local_date: {
                    "closed_all_day": True,
                    "intervals": [],
                    "reason": "临时闭店",
                }
            }
        },
    )
    assert patched["temporary_closures"][local_date]["closed_all_day"] is True
    order_id = created["order_id"]
    cancelled = send(client, "GET", f"{USER}/benefit-service-orders/{order_id}", customer)
    assert cancelled["status"] == "cancelled"
    assert cancelled["booking_status"] == "reschedule_required"
    assert "reschedule" in cancelled["available_actions"]
    assert cancelled["reason_text"] == "服务地点开放时段已调整，原预约时间不再可用"
    customer_notifications = send(
        client, "GET", f"{USER}/notifications?unread_only=true", customer
    )
    assert customer_notifications["total"] == 1
    assert send(client, "GET", f"{USER}/notifications?unread_only=true", partner)["total"] == 2
    notification_id = customer_notifications["items"][0]["notification_id"]
    send(client, "POST", f"{USER}/notifications/{notification_id}/read", customer)
    assert send(client, "GET", f"{USER}/notifications?unread_only=true", customer)["total"] == 0
    send(client, "POST", f"{USER}/notifications/{notification_id}/read", partner, expected=404)
    closed = send(
        client,
        "PATCH",
        f"/api/enterprises/{enterprise_id}/service-locations/{location_id}",
        admin,
        {"is_open": False},
    )
    assert closed["owner_enabled"] is False and closed["is_open"] is False
    reopened = send(
        client,
        "PATCH",
        f"/api/enterprises/{enterprise_id}/service-locations/{location_id}",
        admin,
        {"is_open": True},
    )
    assert reopened["owner_enabled"] is True and reopened["is_open"] is True


def test_removing_grant_location_cancels_future_reservation_and_releases_quota(benefits):
    client, admin, customer, _, balance, location, old_path, partner_id, _ = prepare(benefits)
    base = f"{USER}/benefit-balances/{balance}"
    slot = send(
        client,
        "GET",
        f"{base}/youth-partners/{partner_id}/slots?grant_location_id={location['grant_location_id']}",
        customer,
    )["slots"][0]
    created = send(
        client,
        "POST",
        f"{base}/youth-partner-bookings",
        customer,
        {
            "partner_id": partner_id,
            "grant_location_id": location["grant_location_id"],
            "starts_at": slot["starts_at"],
        },
        201,
        uuid4(),
    )
    enterprise_id, grant_id = map(int, old_path.split("/")[3:6:2])
    send(
        client,
        "PUT",
        f"/api/enterprises/{enterprise_id}/benefit-grants/{grant_id}/service-locations/bindings",
        admin,
        {"items": []},
    )
    order = send(client, "GET", f"{USER}/benefit-service-orders/{created['order_id']}", customer)
    assert order["status"] == "cancelled"
    assert order["booking_status"] == "reschedule_required"
    with contextmanager(app.dependency_overrides[get_db])() as db:
        saved_balance = db.get(BenefitBalance, balance)
        assert saved_balance.reserved_count == 0
    assert send(client, "GET", f"{USER}/notifications?unread_only=true", customer)["total"] == 1


def test_location_area_and_grant_buffer_changes_reschedule_future_booking(benefits):
    client, admin, customer, partner, balance, location, old_path, partner_id, _ = prepare(benefits)
    base = f"{USER}/benefit-balances/{balance}"
    enterprise_id = int(old_path.split("/")[3])
    master = f"/api/enterprises/{enterprise_id}/service-locations/{location['service_location_id']}"

    def book():
        slot = send(client, "GET", f"{base}/youth-partners/{partner_id}/slots?grant_location_id={location['grant_location_id']}", customer)["slots"][0]
        return send(client, "POST", f"{base}/youth-partner-bookings", customer, {
            "partner_id": partner_id, "grant_location_id": location["grant_location_id"], "starts_at": slot["starts_at"],
        }, 201, uuid4())["order_id"]

    order_id = book()
    send(client, "PATCH", master, admin, {"name": "Updated venue"})
    assert send(client, "GET", f"{USER}/benefit-service-orders/{order_id}", customer)["status"] == "reserved"
    send(client, "PATCH", master, admin, {"area_code": "A2"})
    order = send(client, "GET", f"{USER}/benefit-service-orders/{order_id}", customer)
    assert order["booking_status"] == "reschedule_required"
    assert order["terminal_reason"] == "location_area_changed"
    send(client, "PATCH", master, admin, {"area_code": "A1"})
    order_id = book()
    rows = send(client, "GET", old_path, admin)
    changed = {**rows[0], "travel_before_minutes": 20}
    send(client, "PUT", old_path, admin, {"items": [changed]})
    order = send(client, "GET", f"{USER}/benefit-service-orders/{order_id}", customer)
    assert order["booking_status"] == "reschedule_required"
    assert order["terminal_reason"] == "grant_location_changed"
    order_id = book()
    body = {"items": [{"service_location_id": location["service_location_id"],
                       "travel_before_minutes": 25, "travel_after_minutes": 30}]}
    send(client, "PUT", f"{old_path}/bindings", admin, body)
    send(client, "PUT", f"{old_path}/bindings", admin, body)
    assert send(client, "GET", f"{USER}/benefit-service-orders/{order_id}", customer)["booking_status"] == "reschedule_required"
    assert send(client, "GET", f"{USER}/notifications", customer)["total"] == 3
    assert send(client, "GET", f"{USER}/notifications", partner)["total"] == 6
    with contextmanager(app.dependency_overrides[get_db])() as db:
        assert db.get(BenefitBalance, balance).reserved_count == 0


def test_location_relocation_distinguishes_correction_and_preserves_booking_history(benefits):
    client, admin, customer, partner, balance, location, old_path, partner_id, _ = prepare(benefits)
    base = f"{USER}/benefit-balances/{balance}"
    enterprise_id = int(old_path.split("/")[3])
    master = f"/api/enterprises/{enterprise_id}/service-locations/{location['service_location_id']}"

    def book():
        slot = send(client, "GET", f"{base}/youth-partners/{partner_id}/slots?grant_location_id={location['grant_location_id']}", customer)["slots"][0]
        created = send(client, "POST", f"{base}/youth-partner-bookings", customer, {
            "partner_id": partner_id, "grant_location_id": location["grant_location_id"],
            "starts_at": slot["starts_at"],
        }, 201, uuid4())
        return f"{USER}/benefit-service-orders/{created['order_id']}"

    original = book()
    send(client, "PATCH", master, admin, {"address_change_kind": "relocation"}, 422)
    send(client, "PATCH", master, customer, {"address": "Unauthorized move"}, 404)
    send(client, "PATCH", master, admin, {"address": "Corrected address", "address_change_kind": "correction"})
    assert send(client, "GET", original, customer)["status"] == "reserved"
    assert send(client, "GET", original, customer)["location"]["address"] == location["address"]

    move = {"address": "New address", "address_change_kind": "relocation"}
    updated = send(client, "PATCH", master, admin, move)
    assert updated["location_id"] == location["service_location_id"]
    cancelled = send(client, "GET", original, customer)
    assert cancelled["status"] == "cancelled"
    assert cancelled["booking_status"] == "reschedule_required"
    assert cancelled["terminal_reason"] == "location_relocated"
    assert cancelled["location"]["address"] == location["address"]
    assert send(client, "GET", f"{base}/service-locations", customer)[0]["address"] == move["address"]
    replacement = book()
    assert send(client, "GET", replacement, customer)["location"]["address"] == move["address"]
    # 相同地址的重复提交不能取消迁址后创建的新预约。
    send(client, "PATCH", master, admin, move)
    assert send(client, "GET", replacement, customer)["status"] == "reserved"
    send(client, "PATCH", master, admin, {"address": "Another address"})
    assert send(client, "GET", replacement, customer)["terminal_reason"] == "location_relocated"

    legacy_order = book()
    binding = send(client, "GET", old_path, admin)[0]
    send(client, "PUT", old_path, admin, {"items": [{**binding, "address": "Legacy relocation", "travel_before_minutes": 20}]})
    assert send(client, "GET", legacy_order, customer)["terminal_reason"] == "location_relocated"
    assert send(client, "GET", f"{USER}/notifications", customer)["total"] == 3
    assert send(client, "GET", f"{USER}/notifications", partner)["total"] == 6
    with contextmanager(app.dependency_overrides[get_db])() as db:
        assert db.get(BenefitBalance, balance).reserved_count == 0
