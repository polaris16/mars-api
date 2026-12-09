"""从录音开始验证心愿权限、子女独立标记、照片成就及撤回。"""

from datetime import datetime, timedelta
from uuid import uuid4

from sqlalchemy import select

from app.core.config import get_settings
from app.models import BenefitOrderEvent, MemoryWishAchievement, MemoryWishEvidence
from app.services import benefit_orders, wish_service
from app.services.audio_transcription import AudioTranscriptionModel, TranscriptionResult
from app.services.benefit_common import utc
from app.services.memory_pipeline import MemoryPipelineService
from app.services.wish_processing import WishWorker
from test_benefit_flows import FULFILL, configure as configure_benefits, configure_benefit_database
from test_chat import CHAT, open_chat
from test_family_prompts import BASE, PERMISSIONS, send_prompt
from test_memory_extraction import OWNER, OUTSIDER, SESSION, VIEWER, extraction_api
from test_recording_privacy import save_recording, upload_recording
from test_regional_uploads import configure, put, upload_body
from test_user_relationships import confirm_relationship

ME = "/api/users/me"
OWN = ME + "/memory-wishes"
RECEIVED = ME + "/received-memory-wishes"
SETTINGS = ME + "/wish-share-settings"
CARDS = ME + "/wish-achievements"
SHARES = ME + "/wish-achievement-shares"


def _request(client, method, path, actor, body=None, *, expected=200, key=None):
    headers = {**actor, **({"Idempotency-Key": str(key)} if key else {})}
    response = client.request(method, path, headers=headers, json=body)
    assert response.status_code == expected, response.text
    return response.json() if expected != 204 else None


def _enable(client, monkeypatch):
    configure(monkeypatch)
    settings = get_settings()
    for key, value in {"ai_wish_enabled": True, "memory_pipeline_enabled": True,
                       "ai_asr_enabled": True, "ai_asr_provider": "mock"}.items():
        monkeypatch.setattr(settings, key, value)
    monkeypatch.setattr(AudioTranscriptionModel, "transcribe", lambda *_: TranscriptionResult(
        "我想看看以前住的村子。曾经我们常在那里散步。",
    ))
    _request(client, "PATCH", SESSION, OWNER, {"visibility": "private"})


def _contact_viewer(client, person, person_id):
    relation = confirm_relationship(client, OWNER, person, user_id=person_id,
                                    kind="contact", code="contact_of")
    response = client.post(f"{SESSION}/members", headers=OWNER, json={
        "user_id": person_id, "role": "viewer", "source_relationship_id": relation,
    })
    assert response.status_code in (200, 201), response.text
    _request(client, "PUT", f"{SETTINGS}/{person_id}", OWNER, {"enabled": True})


def _add_audio(client, factory, suffix, *, private=False, session_id=11):
    audio = b"RIFF\x00\x00\x00\x00WAVE" + suffix
    asset = upload_recording(client, session_id, audio=audio)
    fragment = save_recording(client, session_id, asset, is_private=private)
    with factory() as db:
        pipeline = MemoryPipelineService()
        assert pipeline.run(db, "asr")
        assert pipeline.run(db, "organization")
        assert WishWorker().run(db)
    status = _request(client, "GET",
                      f"/api/recording-sessions/{session_id}/fragments/{fragment['fragment_id']}/processing", OWNER)
    assert status["wish_analysis"]["outcome"] == "extracted"
    return fragment


def test_wish_merge_feedback_and_private_source_projection(extraction_api, monkeypatch):
    client, factory = extraction_api
    _enable(client, monkeypatch)
    _contact_viewer(client, VIEWER, 2)
    _contact_viewer(client, OUTSIDER, 3)
    hidden = _add_audio(client, factory, b"private", private=True)
    ordinary = _add_audio(client, factory, b"shared")
    _add_audio(client, factory, b"shared")
    (mine,) = _request(client, "GET", OWN, OWNER)["items"]
    assert (mine["strength"], mine["expression_count"]) == (4, 2)
    wish_id = mine["wish_id"]
    proof = _request(client, "GET", f"{OWN}/{wish_id}/evidence", OWNER)["items"]
    assert len(proof) == 3 and sum(row["is_private"] for row in proof) == 1
    assert all("我想看看" in row["source_quote"] for row in proof)
    _request(client, "GET", f"{OWN}/{wish_id}/evidence", VIEWER, expected=404)
    (visible,) = _request(client, "GET", RECEIVED, VIEWER)["items"]
    assert (visible["wish_id"], visible["strength"], visible["expression_count"]) == (wish_id, 2, 1)
    foreign_status = _request(client, "GET", f"{SESSION}/fragments/{ordinary['fragment_id']}/processing", VIEWER)
    assert "wish_analysis" not in foreign_status
    path, key = f"{RECEIVED}/{wish_id}/feedback", uuid4()
    assert _request(client, "POST", path, VIEWER, {"status": "invalid"}, key=key)["status"] == "invalid"
    _request(client, "POST", path, VIEWER, {"status": "valid"}, key=key, expected=409)
    assert _request(client, "GET", RECEIVED, VIEWER)["total"] == 0
    assert _request(client, "GET", RECEIVED, OUTSIDER)["total"] == 1
    assert _request(client, "POST", path, OUTSIDER, {"status": "valid"}, key=uuid4())["status"] == "valid"
    _add_audio(client, factory, b"new")
    (review,) = _request(client, "GET", RECEIVED + "?status=invalid", VIEWER)["items"]
    assert review["review_outdated"] is True and review["strength"] == 4
    _request(client, "DELETE", f"{SESSION}/fragments/{hidden['fragment_id']}", OWNER)
    assert _request(client, "GET", OWN, OWNER)["items"][0]["strength"] == 4
    _request(client, "PUT", f"{SETTINGS}/2", OWNER, {"enabled": False})
    _request(client, "GET", f"{RECEIVED}/{wish_id}", VIEWER, expected=404)


def test_wishes_from_family_prompt_only_use_the_shared_snapshot(extraction_api, monkeypatch):
    client, factory = extraction_api
    _enable(client, monkeypatch)
    confirm_relationship(client, OWNER, VIEWER, user_id=2, kind="contact", code="contact_of")
    _request(client, "PUT", f"{SETTINGS}/2", OWNER, {"enabled": True})
    permission = _request(client, "POST", PERMISSIONS, OWNER, {"sender_user_id": 2}, expected=201)
    prompt, _ = send_prompt(client, VIEWER, permission["permission_id"], "同一个村子")
    path = f"{BASE}/{prompt}"
    story = _request(client, "POST", path + "/start-recording", OWNER, expected=201)
    _add_audio(client, factory, b"first", session_id=story["session_id"])
    assert _request(client, "GET", RECEIVED, VIEWER)["total"] == 0
    _request(client, "POST", path + "/complete", OWNER)
    _add_audio(client, factory, b"later", session_id=story["session_id"])
    assert _request(client, "GET", OWN, OWNER)["items"][0]["strength"] == 4
    assert _request(client, "GET", RECEIVED, VIEWER)["items"][0]["strength"] == 2
    _request(client, "DELETE", path + "/story-share", OWNER)
    assert _request(client, "GET", RECEIVED, VIEWER)["total"] == 0


def test_fulfillment_photo_publication_and_card_revocation(extraction_api, monkeypatch):
    client, factory = extraction_api
    _enable(client, monkeypatch)
    _contact_viewer(client, VIEWER, 2)
    _contact_viewer(client, OUTSIDER, 3)
    monkeypatch.setattr(wish_service, "MILESTONES", (1,))
    _add_audio(client, factory, b"last")
    wish_id = _request(client, "GET", OWN, OWNER)["items"][0]["wish_id"]
    path = f"{RECEIVED}/{wish_id}/fulfill"
    result = _request(client, "POST", path, VIEWER, key=uuid4(), expected=201)
    card_id = result["achievement_id"]
    assert _request(client, "POST", path, OUTSIDER, key=uuid4())["achievement_id"] is None
    state = _request(client, "GET", CARDS, VIEWER)["items"]
    assert {row["kind"]: row["status"] for row in state} == {"milestone": "published", "fulfilled": "draft"}
    to_parent = f"{CHAT}/{open_chat(client, VIEWER, 1)}/messages"
    message = {"type": "wish_achievement_card", "client_message_id": str(uuid4()),
               "achievement_id": card_id}
    _request(client, "POST", to_parent, VIEWER, message, expected=409)
    upload = f"/api/v2/users/me/wish-achievements/{card_id}/photo-uploads"
    photos = [b"\x89PNG\r\n\x1a\n" + value for value in (b"a", b"b")]
    items = [upload_body("memo.png", "image", "image/png", data) for data in photos]
    for item in items:
        item.pop("media_type")
    grants = _request(client, "POST", upload + "/batch", VIEWER, {"items": items})["items"]
    publication = f"{CARDS}/{card_id}/publish"
    ids = [row["asset_id"] for row in grants]
    _request(client, "POST", publication, VIEWER, {"asset_ids": []}, expected=422)
    _request(client, "POST", publication, VIEWER, {"asset_ids": ids}, expected=409)
    for data, item, grant in zip(photos, items, grants):
        put(client, grant, data)
        _request(client, "POST", f"{upload}/{grant['asset_id']}/complete", VIEWER,
                 {"client_file_id": item["client_file_id"]})
    published = _request(client, "POST", publication, VIEWER, {"asset_ids": list(reversed(ids))}, expected=201)
    assert client.get(published["photos"][0]["download_url"]).content == photos[1]
    _request(client, "POST", publication, VIEWER, {"asset_ids": list(reversed(ids))})
    first = _request(client, "POST", to_parent, VIEWER, message, expected=201)
    assert _request(client, "POST", to_parent, VIEWER, message)["message_id"] == first["message_id"]
    upstream = first["wish_achievement_card"]["share_id"]
    assert len(_request(client, "GET", f"{SHARES}/{upstream}", OWNER)["photos"]) == 2
    _request(client, "GET", f"{SHARES}/{upstream}", OUTSIDER, expected=404)
    to_friend = f"{CHAT}/{open_chat(client, OWNER, 3)}/messages"
    forwarded = _request(client, "POST", to_friend, OWNER, {
        "type": "wish_achievement_card", "client_message_id": str(uuid4()),
        "source_share_id": upstream, "include_photos": False,
    }, expected=201)
    downstream = forwarded["wish_achievement_card"]["share_id"]
    assert _request(client, "GET", f"{SHARES}/{downstream}", OUTSIDER)["photos"] == []
    _request(client, "DELETE", f"{SHARES}/{upstream}", VIEWER, expected=204)
    _request(client, "GET", f"{SHARES}/{downstream}", OUTSIDER, expected=404)
    history = _request(client, "GET", to_friend, OUTSIDER)
    assert history["items"][0]["wish_achievement_card"]["is_available"] is False
    with factory() as db:
        assert len(list(db.scalars(select(MemoryWishAchievement)))) == 2
        assert len(list(db.scalars(select(MemoryWishEvidence)))) == 1


# [新增] 在同一账号和故事下验证家庭心愿、权益订单与访问权限分别生效。
def test_wish_fulfillment_is_independent_of_benefit_orders(extraction_api, monkeypatch, tmp_path):
    client, factory = extraction_api
    _enable(client, monkeypatch)
    _contact_viewer(client, VIEWER, 2)
    _add_audio(client, factory, b"family-care")
    (wish,) = _request(client, "GET", OWN, OWNER)["items"]
    wish_path = f"{RECEIVED}/{wish['wish_id']}"
    assert _request(client, "GET", wish_path, VIEWER)["status"] == "pending"

    with factory() as db:
        configure_benefit_database(db.get_bind(), monkeypatch, tmp_path / "media")
    _, platform, customer, provider, enterprise, batch, _, now = configure_benefits(
        (client, tmp_path / "media"), units=1, actors=(OWNER, OWNER, OUTSIDER),
    )
    issued = _request(
        client, "POST", f"/api/enterprises/{enterprise}/benefit-purchases/{batch}/issues",
        platform, {"items": [{"recipient_phone": "13300000001"}]}, expected=201, key=uuid4(),
    )
    claimed = _request(
        client, "POST", f"{ME}/benefit-claims", customer,
        {"grant_id": issued["items"][0]["grant_id"]}, expected=201,
    )
    balance = claimed["cards"][0]["balance_id"]
    order = _request(
        client, "POST", f"{ME}/benefit-balances/{balance}/service-orders",
        customer, {"memory_session_id": 11}, expected=201, key=uuid4(),
    )
    order_path = f"{ME}/benefit-service-orders/{order['order_id']}"
    actions = f"{FULFILL}/{order['order_id']}/actions"
    start = now + timedelta(hours=1)
    reserved = _request(
        client, "POST", actions, platform, {
            "action": "confirm_booking", "expected_version": order["version"],
            "assignee_user_id": 3, "scheduled_start_at": start.isoformat(),
            "scheduled_end_at": (start + timedelta(minutes=30)).isoformat(),
        }, key=uuid4(),
    )
    _request(client, "GET", f"{FULFILL}/{order['order_id']}", provider)
    _request(client, "GET", wish_path, provider, expected=404)
    monkeypatch.setattr(benefit_orders, "now_utc", lambda: start + timedelta(minutes=1))
    started = _request(
        client, "POST", actions, provider,
        {"action": "start", "expected_version": reserved["order"]["version"]}, key=uuid4(),
    )
    completed = _request(
        client, "POST", actions, provider, {
            "action": "complete", "expected_version": started["order"]["version"],
            "result_ref": "offline-chat/1",
        }, key=uuid4(),
    )
    assert completed["event"]["used_delta"] == 1
    order_before = _request(client, "GET", order_path, customer)
    assert (order_before["status"], order_before["remaining_count"]) == ("completed", 0)
    assert _request(client, "GET", wish_path, VIEWER)["status"] == "pending"

    monkeypatch.setattr(get_settings(), "benefit_enabled", False)
    _request(client, "GET", order_path, customer, expected=503)
    key = uuid4()
    recorded = _request(client, "POST", wish_path + "/fulfill", VIEWER, expected=201, key=key)
    assert recorded["achievement_id"] is not None
    replay = _request(client, "POST", wish_path + "/fulfill", VIEWER, key=key)
    assert replay["achievement_id"] == recorded["achievement_id"]
    # SQLite 读回的时间戳没有时区标记，按 UTC 比较同一实现时间。
    assert utc(datetime.fromisoformat(replay["fulfilled_at"].replace("Z", "+00:00"))) == utc(
        datetime.fromisoformat(recorded["fulfilled_at"].replace("Z", "+00:00"))
    )
    assert _request(client, "GET", wish_path, VIEWER)["status"] == "fulfilled"

    monkeypatch.setattr(get_settings(), "benefit_enabled", True)
    assert _request(client, "GET", order_path, customer) == order_before
    with factory() as db:
        events = db.scalars(
            select(BenefitOrderEvent.action)
            .where(BenefitOrderEvent.service_order_id == order["order_id"])
            .order_by(BenefitOrderEvent.order_version)
        ).all()
    assert events == ["create", "confirm_booking", "start", "complete"]
