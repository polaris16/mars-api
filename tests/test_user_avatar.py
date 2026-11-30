"""[新增] 验证照片直传、原子替换和旧资料接口兼容。"""

from io import BytesIO
from logging import LogRecord

from PIL import Image

from app.main import MockStorageAccessFilter
from test_attachment_batch_upload import client, login, memory_api
from test_regional_uploads import configure, put, upload_body

AVATAR = "/api/v2/users/me/avatar"


def test_avatar_capability_is_redacted_from_access_logs():
    record = LogRecord(
        "uvicorn.access", 20, "", 0, "%s %s %s %s %s",
        ("127.0.0.1", "GET", "/api/avatars/test-private-handle", "1.1", 307), None,
    )
    assert MockStorageAccessFilter().filter(record)
    assert "/api/avatars/[redacted]" in record.getMessage()
    assert "test-private-handle" not in record.getMessage()


def image_bytes(color):
    buf = BytesIO()
    Image.new("RGB", (12, 12), color).save(buf, "PNG")
    return buf.getvalue()


def upload_avatar(client, owner, contents, *, put_bytes=True):
    body = upload_body("avatar.png", "image", "image/png", contents)
    body.pop("media_type")
    response = client.post(f"{AVATAR}/upload-authorizations", headers=owner, json=body)
    assert response.status_code == 200, response.text
    grant = response.json()
    assert response.headers["cache-control"] == "no-store"
    if put_bytes:
        put(client, grant, contents)
    return {"asset_id": grant["asset_id"], "client_file_id": body["client_file_id"]}


def test_avatar_upload_replacement_visibility_and_legacy_update(memory_api, monkeypatch):
    configure(monkeypatch)
    client, owner, _ = memory_api
    stranger = login(client, "13800000002")
    original = image_bytes("green")
    first = upload_avatar(client, owner, original)
    assert client.post(f"{AVATAR}/complete", headers=stranger, json=first).status_code == 404
    bound = client.post(f"{AVATAR}/complete", headers=owner, json=first)
    assert bound.status_code == 200, bound.text
    old_url = bound.json()["avatar_url"]
    assert client.get(old_url).content == original
    assert client.get("/api/users/me/profile", headers=owner).json()["avatar_url"] == old_url
    assert (
        client.patch(
            "/api/users/me/profile",
            headers=owner,
            json={
                "avatar_url": old_url,
            },
        ).status_code
        == 200
    )
    assert client.get(old_url).content == original

    invalid = upload_avatar(client, owner, b"not an image")
    assert client.post(f"{AVATAR}/complete", headers=owner, json=invalid).status_code == 422
    assert client.get(old_url).content == original

    delayed = upload_avatar(client, owner, image_bytes("blue"))
    latest = upload_avatar(client, owner, image_bytes("red"))
    response = client.post(f"{AVATAR}/complete", headers=owner, json=latest)
    assert response.json()["status"] == "bound"
    new_url = response.json()["avatar_url"]
    assert new_url != old_url and client.get(old_url).status_code == 404
    for payload in (first, delayed):
        reply = client.post(f"{AVATAR}/complete", headers=owner, json=payload)
        assert reply.json() == {
            "asset_id": payload["asset_id"],
            "status": "superseded",
            "avatar_url": new_url,
        }
    assert client.get(new_url).content == image_bytes("red")
    assert (
        client.patch(
            "/api/users/me/profile",
            headers=owner,
            json={
                "avatar_url": None,
            },
        ).status_code
        == 200
    )
    assert client.get(new_url).status_code == 404
