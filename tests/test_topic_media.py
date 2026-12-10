"""验证统一话题卡、混合上传及话题媒体的并发版本。"""

from io import BytesIO
from shutil import which
from subprocess import run
from types import SimpleNamespace
from uuid import uuid4

import pytest
from PIL import Image

from app.core.config import get_settings
from app.models import Topic, UserTopic
from app.services import topic_thumbnails
from app.services.object_storage_service import ObjectStorageService
from test_attachment_batch_upload import PNG, client, login, memory_api
from test_family_prompts import BASE, PERMISSIONS
from test_memory_extraction import OWNER, VIEWER, extraction_api
from test_regional_uploads import STS_TARGET, configure, put, upload_body
from test_user_relationships import RELATIONSHIPS, confirm_relationship


TOPICS = "/api/topics"


# [新增] 验证标记只作用于本人推荐，建会话和撤销不会清除已有推荐字段。
def test_system_topic_mark_preserves_topic_and_selection(extraction_api):
    client, factory = extraction_api
    with factory.begin() as db:
        topic = Topic(
            code="system-user-topic", title="童年的家", icon_key="mic", summary="",
            prompt="说说童年的家", category="生活", is_general=True,
        )
        db.add(topic)
        db.flush()
        topic_id = topic.id
    path = f"/api/users/me/topics/{topic_id}/not-interested"
    assert client.put(path).status_code == 401
    assert client.delete(path, headers=OWNER).json() == {
        "topic_id": topic_id, "not_interested_at": None,
    }
    with factory() as db:
        assert db.get(UserTopic, (1, topic_id)) is None

    marked = client.put(path, headers=OWNER)
    assert marked.status_code == 200 and marked.json()["not_interested_at"], marked.text
    assert client.put(path, headers=OWNER).json() == marked.json()
    rec = f"{TOPICS}/recommended"
    assert client.get(rec, headers=OWNER).json()["total"] == 0
    assert client.get(rec, headers=VIEWER).json()["total"] == 1
    assert client.get(rec + "?mode=catalog", headers=OWNER).json()["total"] == 1
    assert client.get(f"{TOPICS}/{topic_id}", headers=OWNER).status_code == 200

    response = client.post(f"{TOPICS}/{topic_id}/start-recording", headers=OWNER)
    assert response.status_code == 201, response.text
    with factory.begin() as db:
        row = db.get(UserTopic, (1, topic_id))
        assert row is not None and row.selected_at is not None and row.not_interested_at is not None
        selected_at = row.selected_at
        row.recommended_at = selected_at
        row.recommendation_rank = 1
        row.recommendation_source = "general"
    assert client.delete(path, headers=OWNER).json() == {"topic_id": topic_id, "not_interested_at": None}
    assert client.get(rec, headers=OWNER).json()["total"] == 1
    with factory() as db:
        row = db.get(UserTopic, (1, topic_id))
        assert row.selected_at == selected_at and row.recommendation_rank == 1
        assert row.recommendation_source == "general" and row.not_interested_at is None


def test_family_topic_media_batch_and_catalog(memory_api, monkeypatch):
    client, recipient, _ = memory_api
    configure(monkeypatch)
    sender = login(client, "13800000002")
    relation = confirm_relationship(client, recipient, sender, user_id=2,
                                    kind="contact", code="contact_of")
    permission = client.post(PERMISSIONS, headers=recipient, json={"sender_user_id": 2}).json()["permission_id"]
    draft = client.post(BASE, headers=sender, json={
        "permission_id": permission, "client_prompt_id": "c6e5c22b-d7fc-48c6-ab46-576454c7c220",
        "title": "旧照片和旧歌", "message": "记得哪一首歌？",
    }).json()
    topic = f"{TOPICS}/{draft['topic_id']}"
    media = f"/api/v2/topics/{draft['topic_id']}/media"
    assert client.get(topic, headers=recipient).status_code == 404
    initial = client.get(topic, headers=sender).json()
    assert initial["media_version"] == 0 and initial["media"] == []
    assert client.post(f"{media}/batch-upload-authorizations", headers=recipient, json={
        "items": [upload_body("photo.png", "image", "image/png", PNG)],
    }).status_code == 404
    photo = BytesIO()
    Image.new("RGB", (800, 400), "#007744").save(photo, format="PNG")
    files = (
        photo.getvalue(), b"RIFF" + bytes(4) + b"WAVE",
        bytes.fromhex("00000018") + b"ftypisom",
    )
    request = {"items": [
        upload_body("photo.png", "image", "image/png", files[0]),
        upload_body("song.wav", "audio", "audio/wav", files[1]),
        upload_body("clip.mp4", "video", "video/mp4", files[2]),
    ]}
    configure(monkeypatch, {"east": STS_TARGET})
    blocked = client.post(f"{media}/batch-upload-authorizations", headers=sender, json=request)
    assert all(item["status"] == "failed" and item["error"]["retryable"]
               for item in blocked.json()["items"])
    configure(monkeypatch)
    authorization = client.post(f"{media}/batch-upload-authorizations", headers=sender, json=request)
    assert authorization.status_code == 200, authorization.text
    grants = authorization.json()["items"]
    for grant, content in zip(grants, files):
        put(client, grant, content)
    reply = client.post(f"{media}/batch-complete", headers=sender, json={"items": [
        {"client_file_id": grant["client_file_id"], "asset_id": grant["asset_id"]}
        for grant in grants
    ]})
    assert [item["status"] for item in reply.json()["items"]] == ["uploaded"] * 3, reply.text
    image_id, audio_id, video_id = (grant["asset_id"] for grant in grants)
    ids = [audio_id, image_id, video_id]
    request = {"media_asset_ids": ids, "expected_version": 0}
    assert client.put(f"{topic}/media", headers=sender, json=request).json() == {
        "media_asset_ids": ids, "media_version": 1,
    }
    assert client.put(f"{topic}/media", headers=sender, json=request).status_code == 200
    assert client.put(f"{topic}/media", headers=sender, json={
        "media_asset_ids": list(reversed(ids)), "expected_version": 0,
    }).status_code == 409
    assert client.put(f"{topic}/media", headers=sender, json={
        "media_asset_ids": list(range(1, 11)), "expected_version": 1,
    }).status_code == 422
    assert client.put(f"{topic}/media", headers=sender, json={
        "media_asset_ids": ids[:1], "expected_version": 1,
    }).status_code == 200
    audio_only = client.get(topic, headers=sender).json()
    assert audio_only["media_url"] is None and audio_only["media_url_expires_at"] is None
    assert [item["media_type"] for item in audio_only["media"]] == ["audio"]
    assert client.put(f"{topic}/media", headers=sender, json={
        "media_asset_ids": [audio_id, video_id, image_id], "expected_version": 2,
    }).status_code == 200
    video_first = client.get(topic, headers=sender).json()
    assert video_first["media_url"] == video_first["media"][1]["url"]
    assert video_first["preview_url"] is None and video_first["preview_url_expires_at"] is None
    video = client.get(video_first["media_url"])
    assert video.status_code == 200 and video.content == files[2]
    assert video.headers["content-type"] == "video/mp4"
    assert client.put(f"{topic}/media", headers=sender, json={
        "media_asset_ids": ids, "expected_version": 3,
    }).status_code == 200
    assert client.post(f"{BASE}/{draft['family_prompt_id']}/send", headers=sender).status_code == 200
    assert client.put(f"{topic}/media", headers=sender, json=request).status_code == 409
    cards = client.get(f"{TOPICS}/recommended?mode=catalog&source=family_prompt&paginate=false",
                       headers=recipient).json()["items"]
    assert len(cards) == 1 and cards[0]["family_prompt_id"] == draft["family_prompt_id"]
    assert cards[0]["source_kind"] == "family_prompt" and cards[0]["media_count"] == 3
    assert cards[0]["media_url_expires_at"]
    original = client.get(cards[0]["media_url"])
    assert original.status_code == 200 and original.headers["content-type"] == "image/png"
    assert original.content == files[0]
    detail = client.get(topic, headers=recipient).json()
    assert detail["media_url"] == detail["media"][1]["url"]
    assert detail["preview_url"] is None and detail["preview_url_expires_at"] is None
    assert cards[0]["preview_url"] is None and cards[0]["preview_url_expires_at"] is None
    for item in (cards[0], detail):
        assert item["topic_id"] == draft["topic_id"] and "id" not in item
        assert not {"icon_key", "icon_url_expires_at", "thumbnail_url", "thumbnail_url_expires_at"}.intersection(item)
    assert [item["media_type"] for item in detail["media"]] == ["audio", "image", "video"]
    assert client.get(detail["media"][0]["url"]).content == files[1]
    old_detail = client.get(f"{BASE}/{draft['family_prompt_id']}", headers=recipient).json()
    assert old_detail["family_prompt_id"] == draft["family_prompt_id"] and "id" not in old_detail
    assert old_detail["sender"]["user_id"] == 2 and "id" not in old_detail["sender"]
    assert old_detail["media"]["type"] == "image"
    text_draft = client.post(BASE, headers=sender, json={
        "permission_id": permission, "client_prompt_id": "c6e5c22b-d7fc-48c6-ab46-576454c7c221",
        "title": "老巷子",
    }).json()
    assert client.post(f"{BASE}/{text_draft['family_prompt_id']}/send", headers=sender).status_code == 200
    empty = client.get(f"{TOPICS}/{text_draft['topic_id']}", headers=recipient).json()
    assert empty["media"] == [] and empty["prompt"] == "老巷子"
    assert empty["media_url"] is None and empty["media_url_expires_at"] is None
    assert empty["preview_url"] is None and empty["preview_url_expires_at"] is None
    cards = client.get(f"{TOPICS}/recommended?mode=catalog&source=family_prompt&paginate=false",
                       headers=recipient).json()["items"]
    text_card = next(item for item in cards if item["topic_id"] == text_draft["topic_id"])
    assert text_card["media_url"] is None and text_card["media_url_expires_at"] is None
    assert client.post(f"{RELATIONSHIPS}/{relation}/revoke", headers=recipient).status_code == 200
    assert client.get(topic, headers=recipient).status_code == 404
    assert client.get(f"{TOPICS}/recommended?mode=catalog&source=family_prompt",
                      headers=recipient).json()["items"] == []


def test_video_thumbnail_uses_first_frame(tmp_path, monkeypatch):
    ffmpeg = which("ffmpeg")
    if not ffmpeg:
        pytest.skip("当前环境未安装 FFmpeg")
    settings = get_settings()
    monkeypatch.setattr(settings, "object_storage_mode", "mock")
    monkeypatch.setattr(settings, "object_storage_mock_directory", str(tmp_path / "storage"))
    video = tmp_path / "video.mp4"
    frames = bytes((0, 0, 255)) * 400 * 200 + bytes((255, 0, 0)) * 400 * 200
    run([ffmpeg, "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "400x200",
         "-r", "1", "-i", "pipe:0", "-c:v", "mpeg4", "-pix_fmt", "yuv420p", str(video)],
        input=frames, check=True, timeout=15)
    key = f"video-test/{uuid4().hex}"
    payload = video.read_bytes()
    ObjectStorageService("http://testserver").write_generated_image(key, payload, "video/mp4")
    asset = SimpleNamespace(id=1, storage_target_code=None, object_key=key, media_type="video",
                            content_sha256=None, size_bytes=len(payload))
    thumbnail = topic_thumbnails.render([asset])
    assert thumbnail is not None
    with Image.open(BytesIO(thumbnail)) as frame:
        assert frame.size == (192, 96)
        red, _, blue = frame.getpixel((90, 40))
        assert blue > 200 and red < 35
