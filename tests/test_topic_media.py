"""验证统一话题卡、混合上传及话题媒体的并发版本。"""

from test_attachment_batch_upload import PNG, client, login, memory_api
from test_family_prompts import BASE, PERMISSIONS
from test_regional_uploads import STS_TARGET, configure, put, upload_body
from test_user_relationships import RELATIONSHIPS, confirm_relationship


TOPICS = "/api/topics"


def test_family_topic_media_batch_and_catalog(memory_api, monkeypatch):
    client, recipient, _ = memory_api
    configure(monkeypatch)
    sender = login(client, "13800000002")
    relation = confirm_relationship(client, recipient, sender, user_id=2,
                                    kind="contact", code="contact_of")
    permission = client.post(PERMISSIONS, headers=recipient, json={"sender_user_id": 2}).json()["id"]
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
    files = (PNG + b"photo", b"RIFF" + bytes(4) + b"WAVE")
    request = {"items": [
        upload_body("photo.png", "image", "image/png", files[0]),
        upload_body("song.wav", "audio", "audio/wav", files[1]),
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
    assert [item["status"] for item in reply.json()["items"]] == ["uploaded", "uploaded"], reply.text
    ids = [grant["asset_id"] for grant in reversed(grants)]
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
    assert client.post(f"{BASE}/{draft['id']}/send", headers=sender).status_code == 200
    assert client.put(f"{topic}/media", headers=sender, json=request).status_code == 409
    cards = client.get(f"{TOPICS}/recommended?mode=catalog&source=family_prompt&paginate=false",
                       headers=recipient).json()["items"]
    assert len(cards) == 1 and cards[0]["family_prompt_id"] == draft["id"]
    assert cards[0]["source_kind"] == "family_prompt" and cards[0]["media_count"] == 2
    detail = client.get(topic, headers=recipient).json()
    assert [item["media_type"] for item in detail["media"]] == ["audio", "image"]
    assert client.get(detail["media"][0]["url"]).content == files[1]
    old_detail = client.get(f"{BASE}/{draft['id']}", headers=recipient).json()
    assert old_detail["media"]["type"] == "image"
    text_draft = client.post(BASE, headers=sender, json={
        "permission_id": permission, "client_prompt_id": "c6e5c22b-d7fc-48c6-ab46-576454c7c221",
        "title": "老巷子",
    }).json()
    assert client.post(f"{BASE}/{text_draft['id']}/send", headers=sender).status_code == 200
    empty = client.get(f"{TOPICS}/{text_draft['topic_id']}", headers=recipient).json()
    assert empty["media"] == [] and empty["prompt"] == "老巷子"
    assert client.post(f"{RELATIONSHIPS}/{relation}/revoke", headers=recipient).status_code == 200
    assert client.get(topic, headers=recipient).status_code == 404
