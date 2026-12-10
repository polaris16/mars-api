"""[新增] 通过好友关系和 V2 Mock 直传验证家人点题闭环。"""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from io import BytesIO
from uuid import uuid4

import pytest
from PIL import Image

from app.db.database import get_db
from app.main import app
from app.models import FamilyPrompt, MemoryFragment, MemorySession, UserTopic
from app.services.memory_pipeline import MemoryPipelineService
from test_attachment_batch_upload import client, login, memory_api
from test_memory_extraction import OWNER, VIEWER, extraction_api
from test_regional_uploads import configure, put, upload_body
from test_user_relationships import RELATIONSHIPS, confirm_relationship

BASE = "/api/users/me/family-prompts"
PERMISSIONS = "/api/users/me/family-prompt-permissions"
MEMORY = "/api/recording-sessions"
V2 = "/api/v2"


def send_prompt(client, sender, permission_id, title):
    draft = {"permission_id": permission_id, "client_prompt_id": str(uuid4()), "title": title}
    reply = client.post(BASE, headers=sender, json=draft)
    assert reply.status_code == 201, reply.text
    prompt = reply.json()["family_prompt_id"]
    assert client.post(BASE, headers=sender, json=draft).json()["family_prompt_id"] == prompt
    assert (
        client.post(BASE, headers=sender, json={**draft, "title": "另一个标题"}).status_code == 409
    )
    buf = BytesIO()
    Image.new("RGB", (20, 20), "green").save(buf, format="PNG")
    image = buf.getvalue()
    media_path = f"{V2}/users/me/family-prompts/{prompt}/media"
    request = upload_body("photo.png", "image", "image/png", image)
    response = client.post(f"{media_path}/upload-authorizations", headers=sender, json=request)
    assert response.status_code == 200, response.text
    grant = response.json()
    put(client, grant, image)
    response = client.post(
        f"{media_path}/complete",
        headers=sender,
        json={
            "asset_id": grant["asset_id"],
            "client_file_id": request["client_file_id"],
        },
    )
    assert response.json()["status"] == "bound", response.text
    response = client.post(f"{BASE}/{prompt}/send", headers=sender)
    assert response.status_code == 200 and response.json()["status"] == "sent", response.text
    return prompt, image


@pytest.mark.parametrize("unified", [False, True])
def test_family_prompt_publish_and_save_in_own_story(memory_api, monkeypatch, unified):
    client, recipient, _ = memory_api
    configure(monkeypatch)
    monkeypatch.setattr(MemoryPipelineService, "prepare", lambda *args, **kwargs: "ASR_UNAVAILABLE")
    sender = login(client, "13800000002")
    stranger = login(client, "13800000003")
    body = {"sender_user_id": 2}
    assert client.post(PERMISSIONS, headers=recipient, json=body).status_code == 404
    relation = confirm_relationship(
        client, recipient, sender, user_id=2, kind="contact", code="contact_of"
    )
    grant = client.post(PERMISSIONS, headers=recipient, json=body)
    assert grant.status_code == 201, grant.text
    permission_id = grant.json()["permission_id"]
    assert client.post(PERMISSIONS, headers=recipient, json=body).status_code == 200
    assert client.get(f"{PERMISSIONS}?direction=received", headers=sender).json()["total"] == 1

    prompt, image = send_prompt(client, sender, permission_id, "老照片")
    path = f"{BASE}/{prompt}"
    assert client.get(path, headers=stranger).status_code == 404
    feed = client.get(BASE, headers=recipient).json()
    assert feed["total"] == 1
    assert feed["items"][0]["recording_status"] == "not_started"
    assert client.get(feed["items"][0]["media"]["preview_url"]).content == image
    assert client.get(path, headers=recipient).json().get("session_id") is None
    # 话题卡 ID 支持统一入口，发题人和访客均无权为长辈开录。
    topic_id = feed["items"][0]["topic_id"]
    # [新增] 送达才登记给接收者，发送者无权代为隐藏。
    with contextmanager(app.dependency_overrides[get_db])() as db:
        association = db.get(UserTopic, (1, topic_id))
        assert association is not None and association.selected_at is None
        assert db.get(UserTopic, (2, topic_id)) is None
    flag = f"/api/users/me/topics/{topic_id}/not-interested"
    home_path = "/api/topics/recommended?mode=home&source=family_prompt"
    home_card, = client.get(home_path, headers=recipient).json()["items"]
    assert home_card["topic_id"] == topic_id and home_card["home_group"] == "pending"
    assert home_card["topic_status"] == "not_started" and home_card["from_user_id"] == 2
    assert home_card["media"]["url"] == home_card["media_url"]
    assert client.put(flag, headers=sender).status_code == 404
    assert client.put(flag, headers=stranger).status_code == 404
    marked = client.put(flag, headers=recipient).json()
    assert marked["not_interested_at"]
    assert client.get(home_path, headers=recipient).json()["total"] == 0
    assert client.post(f"{path}/send", headers=sender).status_code == 200
    assert client.put(flag, headers=recipient).json() == marked
    assert client.get(path, headers=recipient).json()["recording_status"] == "not_started"
    assert client.delete(flag, headers=recipient).json()["not_interested_at"] is None
    catalog = client.get(
        "/api/topics/recommended?mode=catalog&source=family_prompt", headers=recipient
    ).json()
    (card,) = catalog["items"]
    assert (card["topic_id"], card["source_kind"], card["family_prompt_id"]) == (
        topic_id, "family_prompt", prompt,
    )
    wrong_route = client.post(MEMORY, headers=recipient, json={"topic_id": topic_id})
    assert wrong_route.status_code == 422
    assert wrong_route.json()["detail"] == "话题不存在或不可用于该会话"
    assert client.post(f"{path}/start-recording", headers=sender).status_code == 404
    start_by_topic = f"/api/topics/{topic_id}/start-recording"
    assert client.post(start_by_topic, headers=sender).status_code == 404
    assert client.post(start_by_topic, headers=stranger).status_code == 404
    wav = b"RIFF\x00\x00\x00\x00WAVE"
    body = {**upload_body("story.wav", "audio", "audio/wav", wav), "purpose": "recording"}
    if unified:
        url = f"{V2}/recording-sessions/material-uploads/batch"
        upload_request = {"topic_id": topic_id, "items": [body]}
        assert client.post(url, headers=sender, json=upload_request).status_code == 404
        assert client.post(url, headers=stranger, json=upload_request).status_code == 404
        response = client.post(url, headers=recipient, json=upload_request)
        assert response.status_code == 200, response.text
        assert response.json()["items"][0]["status"] == "upload_required"
    else:
        response = client.post(start_by_topic, headers=recipient)
        assert response.status_code == 201, response.text
    session_id = response.json()["session_id"]
    repeated = client.post(start_by_topic, headers=recipient)
    assert repeated.status_code == 200 and repeated.json() == {"session_id": session_id}
    story = client.get(f"{MEMORY}/{session_id}", headers=recipient).json()
    assert story["topic_id"] == topic_id and story["visibility"] == "private"
    assert (
        client.post(f"{path}/start-recording", headers=recipient).json()["session_id"] == session_id
    )
    assert "session_id" not in client.get(path, headers=sender).json()
    assert client.get(f"{MEMORY}/{session_id}", headers=sender).status_code == 404

    sources = f"{V2}/recording-sessions/{session_id}/source-uploads"
    response = client.post(sources, headers=recipient, json=body)
    assert response.status_code == 200, response.text
    upload = response.json()
    put(client, upload, wav)
    confirmed = client.post(
        f"{sources}/{upload['asset_id']}/complete",
        headers=recipient,
        json={
            "client_file_id": body["client_file_id"],
        },
    )
    assert confirmed.status_code == 200, confirmed.text
    assert client.get(path, headers=recipient).json()["recording_status"] == "in_progress"
    reply = client.post(
        f"{MEMORY}/{session_id}/fragments",
        headers=recipient,
        json={
            "source_type": "audio",
            "source_asset_id": confirmed.json()["asset_id"],
        },
    )
    assert reply.status_code == 201, reply.text
    assert client.get(BASE + "?recording_status=recorded", headers=recipient).json()["total"] == 1
    recorded, = client.get(home_path, headers=recipient).json()["items"]
    assert (recorded["home_group"], recorded["session_id"], recorded["topic_status"]) == (
        "recorded", session_id, "recorded",
    )
    assert client.put(flag, headers=recipient).status_code == 200
    assert client.get(home_path, headers=recipient).json()["total"] == 0
    assert client.delete(flag, headers=recipient).status_code == 200
    assert client.post(f"{RELATIONSHIPS}/{relation}/revoke", headers=recipient).status_code == 200
    assert client.get(home_path, headers=recipient).json()["total"] == 0
    assert client.get(BASE, headers=recipient).json()["total"] == 0
    assert client.get(path, headers=recipient).status_code == 404
    assert client.post(start_by_topic, headers=recipient).status_code == 404
    assert client.get(f"{MEMORY}/{session_id}", headers=recipient).json()["fragment_count"] == 1
    confirm_relationship(client, recipient, sender, user_id=2, kind="contact", code="contact_of")
    renewed = client.post(PERMISSIONS, headers=recipient, json={"sender_user_id": 2}).json()["permission_id"]
    assert renewed != permission_id
    assert client.get(BASE, headers=recipient).json()["total"] == 0
    second, _ = send_prompt(client, sender, renewed, "另一个故事")
    newer = client.post(f"{BASE}/{second}/start-recording", headers=recipient).json()["session_id"]
    assert newer != session_id
    assert client.delete(f"{BASE}/{second}", headers=sender).status_code == 200
    assert client.get(f"{MEMORY}/{newer}", headers=recipient).status_code == 200


def test_topic_recording_reads_and_saves_without_starting_from_app(extraction_api, monkeypatch):
    client, _ = extraction_api
    recipient, sender = OWNER, VIEWER
    configure(monkeypatch)
    relation = confirm_relationship(
        client, recipient, sender, user_id=2, kind="contact", code="contact_of",
    )
    permission = client.post(PERMISSIONS, headers=recipient, json={"sender_user_id": 2}).json()["permission_id"]
    prompt, _ = send_prompt(client, sender, permission, "小时候的事")
    path = f"{BASE}/{prompt}"
    topic_id = client.get(path, headers=recipient).json()["topic_id"]
    listing = f"/api/topics/{topic_id}/recordings"
    upload = f"{V2}/topics/{topic_id}/recording-uploads"

    assert client.get(listing, headers=sender).status_code == 404
    assert client.get(f"/api/topics/{topic_id}", headers=recipient).json()["session_id"] is None
    assert client.get(listing, headers=recipient).json()["items"] == []
    assert client.get(path, headers=recipient).json().get("session_id") is None
    wav = b"RIFF\x00\x00\x00\x00WAVE"
    first = upload_body("part1.wav", "audio", "audio/wav", wav)
    assert client.post(upload, headers=sender, json=first).status_code == 404
    grant = client.post(upload, headers=recipient, json=first)
    assert grant.status_code == 200, grant.text
    complete = f"{upload}/{grant.json()['asset_id']}/complete"
    receipt = {"client_file_id": first["client_file_id"], "is_private": True}
    assert client.post(complete, headers=recipient, json=receipt).status_code == 409
    assert client.get(path, headers=recipient).json()["recording_status"] == "in_progress"
    assert client.get(listing, headers=recipient).json()["total"] == 0

    other_prompt, _ = send_prompt(client, sender, permission, "另一张照片")
    other_path = f"{BASE}/{other_prompt}"
    other_topic = client.get(other_path, headers=recipient).json()["topic_id"]
    wrong_upload = f"{V2}/topics/{other_topic}/recording-uploads"
    assert client.post(wrong_upload, headers=recipient, json=first).status_code == 200
    assert client.post(f"{wrong_upload}/{grant.json()['asset_id']}/complete",
                       headers=recipient, json=receipt).status_code == 404

    put(client, grant.json(), wav)
    result = client.post(complete, headers=recipient, json=receipt)
    assert result.status_code == 200, result.text
    fragment = result.json()
    assert "id" not in fragment and fragment["fragment_id"] > 0
    assert fragment["source_asset"]["asset_id"] == grant.json()["asset_id"]
    summary = client.get(f"{MEMORY}/{fragment['session_id']}", headers=recipient).json()
    assert summary["session_id"] == fragment["session_id"] and "id" not in summary
    topic_detail = client.get(f"/api/topics/{topic_id}", headers=recipient).json()
    assert topic_detail["session_id"] == fragment["session_id"]
    assert client.get(f"/api/topics/{topic_id}", headers=sender).json()["session_id"] is None
    retry = client.post(complete, headers=recipient, json=receipt)
    assert retry.status_code == 200 and retry.json()["fragment_id"] == result.json()["fragment_id"]
    assert client.post(complete, headers=recipient,
                       json={**receipt, "is_private": False}).status_code == 409
    assert client.get(path, headers=recipient).json()["recording_status"] == "recorded"

    next_wav = wav + b"second"
    second = upload_body("part2.wav", "audio", "audio/wav", next_wav)
    next_grant = client.post(upload, headers=recipient, json=second).json()
    put(client, next_grant, next_wav)
    saved = client.post(f"{upload}/{next_grant['asset_id']}/complete", headers=recipient,
                        json={"client_file_id": second["client_file_id"]})
    assert saved.status_code == 200, saved.text
    assert saved.json()["session_id"] == result.json()["session_id"]
    listed = client.get(listing, headers=recipient).json()
    assert [item["fragment_id"] for item in listed["items"]] == [result.json()["fragment_id"], saved.json()["fragment_id"]]
    assert client.post(f"{RELATIONSHIPS}/{relation}/revoke", headers=recipient).status_code == 200
    assert client.get(listing, headers=recipient).status_code == 404
    assert client.post(complete, headers=recipient, json=receipt).status_code == 404
    unified = f"{V2}/recording-sessions/{fragment['session_id']}/material-uploads"
    blocked = client.post(
        f"{unified}/batch", headers=recipient, json={"items": [{**second, "purpose": "recording"}]},
    )
    assert blocked.json()["items"][0]["status"] == "failed"


def test_family_prompt_list_sort_and_pagination(memory_api, monkeypatch):
    """[新增] 默认排序、稳定翻页和先授权或状态过滤再统计。"""
    client, recipient, _ = memory_api
    configure(monkeypatch)
    sender = login(client, "13800000002")
    other = login(client, "13800000003")
    confirm_relationship(client, recipient, sender, user_id=2, kind="contact", code="contact_of")
    confirm_relationship(client, recipient, other, user_id=3, kind="contact", code="contact_of")

    def list_ids(path, headers, expected, *, total=None, **params):
        response = client.get(path, headers=headers, params=params)
        assert response.status_code == 200, response.text
        page = response.json()
        assert (page["page"], page["page_size"]) == (
            params.get("page", 1), params.get("page_size", 20)
        )
        assert page["total"] == (len(expected) if total is None else total)
        assert [item["permission_id" if path == PERMISSIONS else "family_prompt_id"] for item in page["items"]] == expected

    first = client.post(PERMISSIONS, headers=recipient, json={"sender_user_id": 2}).json()["permission_id"]
    second = client.post(PERMISSIONS, headers=recipient, json={"sender_user_id": 3}).json()["permission_id"]
    list_ids(PERMISSIONS, recipient, [second, first])
    list_ids(PERMISSIONS, recipient, [second], total=2, sort="id_asc", page=2, page_size=1)
    list_ids(PERMISSIONS, recipient, [second, first], sort="id_desc", paginate=True)

    a, _ = send_prompt(client, sender, first, "第一张")
    b, _ = send_prompt(client, sender, first, "第二张")
    c, _ = send_prompt(client, sender, first, "第三张")
    draft = client.post(
        BASE,
        headers=sender,
        json={"permission_id": first, "client_prompt_id": str(uuid4()), "title": "草稿"},
    ).json()["family_prompt_id"]
    now = datetime.now(timezone.utc)
    with contextmanager(app.dependency_overrides[get_db])() as db, db.begin():
        db.get(FamilyPrompt, a).created_at = now
        db.get(FamilyPrompt, a).sent_at = now + timedelta(minutes=4)
        for item in (b, c):
            db.get(FamilyPrompt, item).created_at = now + timedelta(minutes=1)
            db.get(FamilyPrompt, item).sent_at = now + timedelta(minutes=3)
        db.get(FamilyPrompt, draft).created_at = now + timedelta(minutes=2)

    list_ids(BASE, recipient, [a, c, b])
    list_ids(BASE, recipient, [b], total=3, sort="sent_at_asc", page=2, page_size=1)
    list_ids(BASE, recipient, [c, b, a], sort="created_at_desc")
    list_ids(BASE, sender, [draft, c, b, a], direction="sent")
    list_ids(BASE, sender, [a, c, b, draft], direction="sent", sort="created_at_asc")
    list_ids(BASE, sender, [a, c, b, draft], direction="sent", sort="sent_at_desc")
    assert client.post(f"{BASE}/{b}/start-recording", headers=recipient).status_code == 201
    list_ids(
        BASE, recipient, [a], total=2, sort="sent_at_asc",
        page=2, page_size=1, recording_status="not_started",
    )

    assert client.delete(f"{PERMISSIONS}/{first}", headers=recipient).status_code == 200
    list_ids(PERMISSIONS, sender, [], direction="received", sort="id_asc")
    list_ids(BASE, recipient, [], sort="created_at_asc")
    for path in (PERMISSIONS, BASE):
        for params in ({"sort": "unsupported"}, {"paginate": False}):
            assert client.get(path, headers=recipient, params=params).status_code == 422


def test_family_prompt_complete_shares_current_recordings_only(memory_api, monkeypatch):
    """[新增] 完成、历史、只读分享及撤回均走实际接口。"""
    client, recipient, _ = memory_api
    configure(monkeypatch)
    monkeypatch.setattr(MemoryPipelineService, "prepare", lambda *args, **kwargs: None)
    sender = login(client, "13800000002")
    stranger = login(client, "13800000003")
    relation_id = confirm_relationship(
        client, recipient, sender, user_id=2, kind="contact", code="contact_of"
    )
    permission = client.post(PERMISSIONS, headers=recipient, json={"sender_user_id": 2})
    assert permission.status_code == 201, permission.text
    prompt, _ = send_prompt(client, sender, permission.json()["permission_id"], "旧时故事")
    path = f"{BASE}/{prompt}"
    assert client.get(f"{path}/story", headers=sender).status_code == 404
    assert client.post(f"{path}/complete", headers=sender).status_code == 404
    assert client.post(f"{path}/complete", headers=recipient).status_code == 409
    started = client.post(f"{path}/start-recording", headers=recipient)
    assert started.status_code == 201, started.text
    session_id = started.json()["session_id"]
    story = f"{MEMORY}/{session_id}"
    sources = f"{V2}/recording-sessions/{session_id}/source-uploads"
    assert client.post(f"{path}/complete", headers=recipient).status_code == 409

    def record(marker, transcript):
        wav = b"RIFF\x00\x00\x00\x00WAVE" + marker
        body = {**upload_body("story.wav", "audio", "audio/wav", wav), "purpose": "recording"}
        authorization = client.post(sources, headers=recipient, json=body)
        assert authorization.status_code == 200, authorization.text
        grant = authorization.json()
        put(client, grant, wav)
        confirmed = client.post(
            f"{sources}/{grant['asset_id']}/complete",
            headers=recipient,
            json={"client_file_id": body["client_file_id"], "duration_ms": 1500},
        )
        assert confirmed.status_code == 200, confirmed.text
        saved = client.post(
            f"{story}/fragments",
            headers=recipient,
            json={
                "source_type": "audio",
                "source_asset_id": confirmed.json()["asset_id"],
            },
        )
        assert saved.status_code == 201, saved.text
        fragment_id = saved.json()["fragment_id"]
        # 模拟服务端 ASR 已提交转写，上传音频的客户端不能同时提供原始转写。
        with contextmanager(app.dependency_overrides[get_db])() as db, db.begin():
            db.get(MemoryFragment, fragment_id).transcript_raw = transcript
        return fragment_id, wav

    first, audio = record(b"A", "这段故事可以分享")
    assert client.get(BASE, headers=recipient).json()["items"][0]["recording_status"] == "recorded"
    completed = client.post(f"{path}/complete", headers=recipient)
    assert completed.status_code == 200, completed.text
    assert completed.json()["recording_status"] == "completed"
    assert client.get(BASE, headers=recipient).json()["total"] == 0
    for headers, direction in ((recipient, "received"), (sender, "sent")):
        response = client.get(
            BASE, headers=headers, params={"direction": direction, "recording_status": "completed"}
        )
        assert response.status_code == 200, response.text
        assert response.json()["items"][0]["recording_status"] == "completed"
    assert "session_id" not in client.get(path, headers=sender).json()
    record(b"B", "后来补充的录音保持私有")
    assert client.post(f"{path}/complete", headers=recipient).json() == completed.json()

    shared = client.get(f"{path}/story", headers=sender)
    assert shared.status_code == 200, shared.text
    assert shared.headers["Cache-Control"] == "no-store"
    assert "session_id" not in shared.json()
    [fragment] = shared.json()["fragments"]
    assert fragment["fragment_id"] == first and fragment["transcript"] == "这段故事可以分享"
    assert fragment["duration_ms"] == 1500
    assert client.get(fragment["audio_url"]).content == audio
    assert client.get(f"{path}/story", headers=stranger).status_code == 404
    assert client.get(story, headers=sender).status_code == 404
    assert client.delete(f"{path}/story-share", headers=sender).status_code == 404

    with contextmanager(app.dependency_overrides[get_db])() as db, db.begin():
        db.get(MemorySession, session_id).visibility = "secret"
    assert client.get(f"{path}/story", headers=sender).status_code == 404
    with contextmanager(app.dependency_overrides[get_db])() as db, db.begin():
        db.get(MemorySession, session_id).visibility = "private"
    assert client.get(f"{path}/story", headers=sender).status_code == 200

    revoked = client.delete(f"{path}/story-share", headers=recipient)
    assert revoked.status_code == 200 and revoked.json()["story_share_revoked_at"]
    assert client.delete(f"{path}/story-share", headers=recipient).json() == revoked.json()
    assert client.get(f"{path}/story", headers=sender).status_code == 404
    assert client.post(f"{path}/complete", headers=recipient).json() == revoked.json()
    assert client.post(f"{RELATIONSHIPS}/{relation_id}/revoke", headers=sender).status_code == 200
    assert client.get(f"{path}/story", headers=sender).status_code == 404
    assert client.get(story, headers=recipient).json()["fragment_count"] == 2
