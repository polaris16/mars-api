"""[新增] 通过两个隔离 Mock 目标验证多地域直传和兼容读取。"""

import json
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from time import monotonic
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.config import Settings, get_settings
from app.models import MemoryFragment, MemorySession, Topic
from app.services import aliyun_oss_sts
from app.services.object_storage_service import ObjectStorageService
from app.services.memory_extraction_service import MemoryExtractionService, Source
from test_attachment_batch_upload import PNG, client, login, memory_api
from test_memory_extraction import OWNER, VIEWER, extraction_api
from test_user_relationships import CONTRIBUTORS, register_material_contributor

V2 = "/api/v2/recording-sessions/"
OLD = "/api/recording-sessions/"
CONFIG = {
    "east": {"mode": "mock", "region": "cn-east", "bucket": "mock-east"},
    "west": {"mode": "mock", "region": "cn-west", "bucket": "mock-west"},
}

STS_TARGET = {
    "mode": "s3",
    "provider": "aliyun_oss",
    "region": "cn-test",
    "bucket": "mars-test",
    "endpoint_url": "https://oss-cn-test.aliyuncs.com",
    "access_key_id": "test-server-id",
    "secret_access_key": "test-server-secret",
    "upload_authorization": "sts",
    "sts_role_arn": "acs:ram::123456789:role/upload",
    "sts_endpoint": "sts.cn-test.aliyuncs.com",
}


@pytest.mark.parametrize("flat_env", [False, True])
@pytest.mark.parametrize("meike_target", [False, True])
def test_aliyun_sts_is_scoped_to_each_staging_key(memory_api, monkeypatch, flat_env, meike_target):
    configure(monkeypatch, {} if flat_env else {"east": STS_TARGET})
    monkeypatch.setattr(get_settings(), "object_storage_meike_target_code", "east" if meike_target else "")
    if flat_env:
        values = {
            "OBJECT_STORAGE_V2_ALIYUN_TARGET_CODE": "east",
            "OBJECT_STORAGE_ALIYUN_ACCESS_KEY_ID": STS_TARGET["access_key_id"],
            "OBJECT_STORAGE_ALIYUN_ACCESS_KEY_SECRET": STS_TARGET["secret_access_key"],
            "OBJECT_STORAGE_ALIYUN_OSS_REGION": STS_TARGET["region"],
            "OBJECT_STORAGE_ALIYUN_OSS_ENDPOINT_URL": STS_TARGET["endpoint_url"],
            "OBJECT_STORAGE_ALIYUN_OSS_BUCKET": STS_TARGET["bucket"],
            "OBJECT_STORAGE_ALIYUN_STS_REGION": "cn-test",
            "OBJECT_STORAGE_ALIYUN_STS_ROLE_ARN": STS_TARGET["sts_role_arn"],
            "OBJECT_STORAGE_ALIYUN_STS_SESSION_NAME": "mars-demo-session",
            "OBJECT_STORAGE_ALIYUN_STS_DURATION_SECONDS": "1800",
        }
        for name, value in values.items():
            monkeypatch.setenv(name, value)
        parsed = Settings(_env_file=None)
        for name in values:
            monkeypatch.setattr(get_settings(), name.lower(), getattr(parsed, name.lower()))
        monkeypatch.setattr(get_settings(), "object_storage_aliyun_sts_endpoint", None)
    client, owner, _ = memory_api
    statements = []
    file_data = PNG + b"sample"
    files = {}
    copies = []

    class StsClient:
        def __init__(self, config):
            assert config.access_key_id == STS_TARGET["access_key_id"]
            assert config.endpoint == STS_TARGET["sts_endpoint"]

        def assume_role_with_options(self, request, _options):
            assert request.role_arn == STS_TARGET["sts_role_arn"]
            assert request.duration_seconds == (1800 if flat_env else 900)
            if flat_env:
                assert request.role_session_name == "mars-demo-session"
            statements.append(json.loads(request.policy)["Statement"][0])
            return SimpleNamespace(
                body=SimpleNamespace(
                    credentials=SimpleNamespace(
                        access_key_id="temporary-id",
                        access_key_secret="temporary-secret",
                        security_token="temporary-token",
                        expiration=(datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat(),
                    )
                )
            )

    class Bucket:
        def sign_url(self, method, key, ttl, *, slash_safe):
            return "https://mars-test.oss-cn-test.aliyuncs.com/" + key

        def object_exists(self, key):
            return key in files

        def head_object(self, key):
            return SimpleNamespace(content_length=len(files[key]), headers={"ETag": '"example"'})

        def get_bucket_versioning(self):
            return SimpleNamespace(status=None)

        def copy_object(self, bucket, staging, final, *, headers):
            assert headers == {
                "x-oss-forbid-overwrite": "true",
                "x-oss-copy-source-if-match": '"example"',
            }
            copies.append((staging, final))
            files[final] = files[staging]

    def inspect(storage, key, max_bytes, *, validate_utf8):
        data = files[key]
        return len(data), "image/png", sha256(data).hexdigest(), data[:32]

    monkeypatch.setattr(aliyun_oss_sts, "Client", StsClient)
    monkeypatch.setattr(aliyun_oss_sts.AliyunOssSts, "_bucket", lambda _: Bucket())
    monkeypatch.setattr(ObjectStorageService, "inspect_and_hash", inspect)
    base = f"{V2}11/attachment-uploads"
    item = upload_body("test.png", "image", "image/png", file_data)
    response = client.post(f"{base}/batch", headers=owner, json={"items": [item]})
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    grant = response.json()["items"][0]
    credentials = grant["authorization"]
    assert (
        credentials["type"],
        credentials["AccessKeyId"],
        credentials["AccessKeySecret"],
        credentials["SecurityToken"],
        credentials["required_headers"],
    ) == (
        "sts",
        "temporary-id",
        "temporary-secret",
        "temporary-token",
        {"Content-Type": "image/png"},
    )
    assert credentials["Expiration"]
    staging = grant["object_key"]
    root = "meike/users/" if meike_target else "users/"
    assert staging.startswith(f"sts-staging/{root}")
    assert statements == [
        {
            "Effect": "Allow",
            "Action": ["oss:PutObject"],
            "Resource": [f"acs:oss:*:*:mars-test/{staging}"],
        }
    ]
    # [新增] 同内容换 UUID 会引用原待上传项。只有重申原 UUID 才重新签发 STS。
    new_item = {**item, "client_file_id": str(uuid4())}
    duplicate_reply = client.post(
        f"{base}/batch", headers=owner, json={"items": [new_item], "duplicate_mode": "ask"}
    )
    assert duplicate_reply.status_code == 200, duplicate_reply.text
    (duplicate,) = duplicate_reply.json()["items"]
    assert (duplicate["status"], duplicate["reason"]) == ("duplicate", "pending_upload")
    assert duplicate["representative_client_file_id"] == item["client_file_id"]
    assert duplicate["asset_id"] == grant["asset_id"] and "authorization" not in duplicate
    assert len(statements) == 1

    # 启用 Meike 目录前已签发的上传仍使用原对象键续传。
    monkeypatch.setattr(get_settings(), "object_storage_meike_target_code", "east")
    replay = client.post(
        f"{base}/batch", headers=owner, json={"items": [item], "duplicate_mode": "ask"}
    )
    assert replay.status_code == 200, replay.text
    (renewed,) = replay.json()["items"]
    assert renewed["status"] == "upload_required" and renewed["authorization"]["type"] == "sts"
    assert (renewed["asset_id"], renewed["object_key"]) == (grant["asset_id"], staging)
    expiry = datetime.fromisoformat(renewed["expires_at"].replace("Z", "+00:00"))
    assert expiry == datetime.fromisoformat(duplicate["expires_at"].replace("Z", "+00:00"))
    assert len(statements) == 2 and statements[0] == statements[1]
    files[staging] = file_data
    payload = {
        "items": [
            {
                "client_file_id": item["client_file_id"],
                "asset_id": grant["asset_id"],
                "upload_url": f"https://mars-test.oss-cn-test.aliyuncs.com/{staging}",
            }
        ]
    }
    reply = client.post(f"{base}/batch-complete-and-attach", headers=owner, json=payload)
    assert reply.json()["items"][0]["status"] == "attached"
    assert copies == [(staging, staging.removeprefix("sts-staging/"))]
    attachments = client.get(f"{OLD}11/attachments", headers=owner).json()
    assert attachments[0]["asset"]["download_url"].endswith("/" + copies[0][1])


def configure(monkeypatch, targets=CONFIG):
    settings = get_settings()
    monkeypatch.setattr(settings, "object_storage_v2_targets", SecretStr(json.dumps(targets)))
    monkeypatch.setattr(settings, "object_storage_v2_aliyun_target_code", None)
    monkeypatch.setattr(settings, "object_storage_v2_default_target", "east")
    monkeypatch.setattr(settings, "object_storage_v2_fallbacks", {"east": ["west"]})


def upload_body(filename, media_type, content_type, content):
    return {
        "client_file_id": str(uuid4()),
        "filename": filename,
        "media_type": media_type,
        "content_type": content_type,
        "size_bytes": len(content),
        "sha256": sha256(content).hexdigest(),
    }


def put(client, grant, content):
    auth = grant["authorization"]
    assert auth["type"] == "presigned_put"
    assert (
        client.put(
            auth["upload_url"],
            headers=auth["required_headers"],
            content=content,
        ).status_code
        == 200
    )


def test_source_routes_pin_target_and_legacy_reads_it(memory_api, monkeypatch):
    configure(monkeypatch)
    client, owner, _ = memory_api
    source = V2 + "11/source-uploads"
    wav = b"RIFF\x00\x00\x00\x00WAVE"
    body = {
        **upload_body("story.wav", "audio", "audio/wav", wav),
        "purpose": "recording",
        "preferred_region": "cn-west",
    }
    response = client.post(source, json=body, headers=owner)
    assert response.status_code == 200, response.text
    grant = response.json()
    assert (grant["provider"], grant["region"], grant["bucket"]) == ("mock", "cn-west", "mock-west")
    assert client.post(source, json=body, headers=owner).json()["asset_id"] == grant["asset_id"]
    newer = client.post(
        source,
        json={
            **body,
            "client_file_id": str(uuid4()),
            "preferred_region": "cn-east",
        },
        headers=owner,
    ).json()
    assert newer["region"] == "cn-west"
    put(client, grant, wav)
    asset_id = grant["asset_id"]
    payload = {"client_file_id": body["client_file_id"]}
    complete = f"{source}/{asset_id}/complete"
    assert (
        client.post(
            complete, json={**payload, "upload_url": "https://untrusted.invalid/a"}, headers=owner
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"{V2}12/source-uploads/{asset_id}/complete", json=payload, headers=owner
        ).status_code
        == 404
    )
    assert (
        client.post(f"/api/media-assets/{asset_id}/complete", json={}, headers=owner).status_code
        == 404
    )
    confirmation = client.post(
        complete,
        json={
            **payload,
            "upload_url": grant["authorization"]["upload_url"],
        },
        headers=owner,
    )
    assert confirmation.status_code == 200, confirmation.text
    assert client.post(complete, json=payload, headers=owner).json()["asset_id"] == asset_id
    fragment = {"source_type": "audio", "source_asset_id": asset_id}
    assert client.post(OLD + "12/fragments", json=fragment, headers=owner).status_code == 404
    assert client.post(OLD + "11/fragments", json=fragment, headers=owner).status_code == 201
    legacy = client.get(f"/api/media-assets/{asset_id}", headers=owner).json()
    assert client.get(legacy["download_url"]).content == wav


def test_session_material_upload_mixes_recording_and_attachment(extraction_api, monkeypatch):
    client, _ = extraction_api
    owner = OWNER
    configure(monkeypatch)
    base = V2 + "11/material-uploads"
    image = PNG + b"unified"
    wav = b"RIFF\x00\x00\x00\x00WAVE"
    items = [
        {**upload_body("photo.png", "image", "image/png", image), "purpose": "attachment"},
        {**upload_body("story.wav", "audio", "audio/wav", wav), "purpose": "recording"},
    ]
    response = client.post(base + "/batch", headers=owner, json={"items": items})
    assert response.status_code == 200, response.text
    grants = response.json()["items"]
    assert [grant["client_file_id"] for grant in grants] == [item["client_file_id"] for item in items]
    for grant, content in zip(grants, (image, wav)):
        assert grant["status"] == "upload_required", grant
        put(client, grant, content)

    receipts = [
        dict(client_file_id=item["client_file_id"], purpose=item["purpose"], asset_id=grant["asset_id"])
        for item, grant in zip(items, grants)
    ]
    complete = base + "/batch-complete"
    first = client.post(complete, headers=owner, json={"items": receipts})
    assert first.status_code == 200, first.text
    attached, saved = first.json()["items"]
    assert attached["status"] == "attached", attached
    assert saved["status"] == "saved", saved
    retry = client.post(complete, headers=owner, json={"items": receipts}).json()["items"]
    assert retry[0]["attachment_id"] == attached["attachment_id"]
    assert retry[1]["fragment_id"] == saved["fragment_id"]
    listing = client.get(OLD + "11/fragments?source_type=audio", headers=owner).json()
    assert [item["fragment_id"] for item in listing["items"]] == [saved["fragment_id"]]

    wrong = client.post(
        V2 + "12/material-uploads/batch-complete", headers=owner, json={"items": receipts},
    )
    assert wrong.status_code == 200
    assert [item["status"] for item in wrong.json()["items"]] == ["failed", "failed"]


def test_other_recording_uses_one_private_session_per_account(extraction_api, monkeypatch):
    client, factory = extraction_api
    configure(monkeypatch)
    base = V2 + "other/material-uploads"
    wav = b"RIFF\x00\x00\x00\x00WAVE"
    item = upload_body("clip.wav", "audio", "audio/wav", wav)
    refused = client.post(
        base + "/batch", headers=OWNER, json={"items": [{**item, "session_id": 11}]},
    )
    assert refused.status_code == 422
    pending = client.post(
        base + "/batch-complete", headers=OWNER,
        json={"items": [{"client_file_id": item["client_file_id"], "asset_id": 1}]},
    )
    assert pending.status_code == 404

    def authorize(headers, file):
        reply = client.post(base + "/batch", headers=headers, json={"items": [file]})
        assert reply.status_code == 200, reply.text
        grant = reply.json()["items"][0]
        assert grant["status"] == "upload_required", grant
        return grant

    first = authorize(OWNER, item)
    assert authorize(OWNER, item)["asset_id"] == first["asset_id"]
    put(client, first, wav)
    receipt = {"client_file_id": item["client_file_id"], "asset_id": first["asset_id"]}
    second_content = wav + b"second"
    second = authorize(OWNER, upload_body("other.wav", "audio", "audio/wav", second_content))
    put(client, second, second_content)
    authorize(VIEWER, item)
    stolen = client.post(base + "/batch-complete", headers=VIEWER, json={"items": [receipt]})
    assert stolen.json()["items"][0]["status"] == "failed"

    reply = client.post(
        base + "/batch-complete", headers=OWNER, json={"items": [
            receipt, {"client_file_id": second["client_file_id"], "asset_id": second["asset_id"]},
        ]},
    )
    assert reply.status_code == 200, reply.text
    saved = reply.json()["items"]
    assert [row["status"] for row in saved] == ["saved", "saved"]
    retry = client.post(base + "/batch-complete", headers=OWNER, json={"items": [receipt]})
    assert retry.json()["items"][0]["fragment_id"] == saved[0]["fragment_id"]

    with factory() as db:
        others = db.scalars(
            select(MemorySession).where(MemorySession.session_kind == "other")
        ).all()
        by_owner = {row.owner_user_id: row.id for row in others}
        assert len(others) == 2 and set(by_owner) == {1, 2}
        assert all(row.topic_id is None and row.visibility == "secret" for row in others)
        assert all(
            db.get(MemoryFragment, item["fragment_id"]).session_id == by_owner[1] for item in saved
        )
        assert db.get(MemorySession, 11).session_kind == "regular"
        with pytest.raises(IntegrityError), db.begin_nested():
            db.add(MemorySession(owner_user_id=1, session_kind="other", visibility="secret"))
            db.flush()

    path = OLD + str(by_owner[1])
    assert client.get(path, headers=VIEWER).status_code == 404
    history = OLD.rstrip("/")
    mixed = client.get(history, headers=OWNER).json()
    assert {row["session_kind"] for row in mixed["items"]} == {"regular", "other"}
    own_other = client.get(
        history, headers=OWNER, params={"session_kind": "other", "page_size": 1},
    ).json()
    assert own_other["total"] == 1
    assert own_other["items"][0]["session_id"] == by_owner[1]
    assert own_other["items"][0]["session_kind"] == "other"
    regular = client.get(history, headers=OWNER, params={"session_kind": "regular"}).json()
    assert regular["total"] == 2
    assert all(row["session_kind"] == "regular" for row in regular["items"])
    friend_other = client.get(history, headers=VIEWER, params={"session_kind": "other"}).json()
    assert [row["session_id"] for row in friend_other["items"]] == [by_owner[2]]
    assert client.get(history, headers=OWNER, params={"session_kind": "invalid"}).status_code == 422
    assert client.get(path, headers=OWNER).json()["session_kind"] == "other"
    renamed = client.patch(OLD + "11", headers=OWNER, json={"title": "我的回忆"})
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["session_kind"] == "regular"
    assert renamed.json()["title"] == "我的回忆"
    assert client.patch(path, headers=OWNER, json={"visibility": "public"}).status_code == 409
    assert client.delete(path, headers=OWNER).status_code == 409


def test_free_recording_first_upload_and_resume_share_one_history_card(extraction_api, monkeypatch):
    client, factory = extraction_api
    configure(monkeypatch)
    base = V2 + "free-recordings/material-uploads"
    history = OLD.rstrip("/")
    wav = b"RIFF\x00\x00\x00\x00WAVE"

    def upload_first(label):
        content = wav + label
        file = upload_body("clip.wav", "audio", "audio/wav", content)
        file.pop("media_type")
        grant = client.post(base + "/batch", headers=OWNER, json={"items": [file]}).json()["items"][0]
        assert grant["status"] == "upload_required", grant
        repeated = client.post(base + "/batch", headers=OWNER, json={"items": [file]}).json()["items"][0]
        assert repeated["asset_id"] == grant["asset_id"]
        conflict = client.post(
            base + "/batch", headers=OWNER,
            json={"items": [{**file, "size_bytes": len(content) + 1}]},
        ).json()["items"][0]
        assert conflict["error"]["code"] == "file_id_conflict"
        with factory() as db:
            session = db.scalar(select(MemorySession).where(
                MemorySession.free_recording_client_file_id == UUID(file["client_file_id"]),
            ))
            session_id = session.id
            assert session.topic_id is None and session.session_kind == "regular"
        assert session_id not in {
            item["session_id"] for item in client.get(history, headers=OWNER).json()["items"]
        }

        put(client, grant, content)
        receipts = {"items": [{"client_file_id": file["client_file_id"], "asset_id": grant["asset_id"]}]}
        assert client.post(base + "/batch-complete", headers=VIEWER, json=receipts).status_code == 404
        reply = client.post(base + "/batch-complete", headers=OWNER, json=receipts)
        assert reply.status_code == 200, reply.text
        saved = reply.json()["items"][0]
        assert saved["status"] == "saved" and saved["session_id"] == session_id
        retry = client.post(base + "/batch-complete", headers=OWNER, json=receipts)
        assert retry.json()["items"][0] == saved
        return saved, file, receipts

    first, first_file, first_receipts = upload_first(b"first")
    second, _, _ = upload_first(b"second")
    assert first["session_id"] != second["session_id"]

    session_id = first["session_id"]
    more = V2 + f"{session_id}/material-uploads"
    contents = [wav + b"continued", PNG + b"photo"]
    items = [
        {**upload_body("continued.wav", "audio", "audio/wav", contents[0]), "purpose": "recording"},
        {**upload_body("photo.png", "image", "image/png", contents[1]), "purpose": "attachment"},
    ]
    grants = client.post(more + "/batch", headers=OWNER, json={"items": items}).json()["items"]
    for grant, content in zip(grants, contents):
        put(client, grant, content)
    receipts = [
        {"client_file_id": item["client_file_id"], "asset_id": grant["asset_id"], "purpose": item["purpose"]}
        for item, grant in zip(items, grants)
    ]
    response = client.post(more + "/batch-complete", headers=OWNER, json={"items": receipts})
    assert [item["status"] for item in response.json()["items"]] == ["saved", "attached"]
    rows = {item["session_id"]: item for item in client.get(history, headers=OWNER).json()["items"]}
    assert rows[session_id]["fragment_count"] == 2
    assert rows[session_id]["attachment_count"] == 1
    assert rows[second["session_id"]]["fragment_count"] == 1
    assert client.get(f"{history}/{session_id}", headers=VIEWER).status_code == 404
    assert client.patch(f"{history}/{session_id}", headers=OWNER, json={"visibility": "public"}).status_code == 409
    assert client.delete(f"{history}/{session_id}", headers=OWNER).status_code == 200
    assert client.post(base + "/batch", headers=OWNER, json={"items": [first_file]}).status_code == 409
    assert client.post(base + "/batch-complete", headers=OWNER, json=first_receipts).status_code == 409


# [新增] 同一对接口覆盖首段、续录、混传和话题配对。
def test_unified_material_upload_resolves_scope_and_reuses_sessions(extraction_api, monkeypatch):
    client, factory = extraction_api
    configure(monkeypatch)
    base = V2 + "material-uploads"
    paths = client.get("/openapi.json").json()["paths"]
    for action in ("batch", "batch-complete"):
        assert not paths[f"{base}/{action}"]["post"].get("deprecated", False)
        for old_scope in ("{session_id}", "free-recordings"):
            assert paths[f"{V2}{old_scope}/material-uploads/{action}"]["post"]["deprecated"]
    with factory.begin() as db:
        topic = Topic(code="unified-upload", title="故乡", summary="", prompt="说说您的故乡",
                      icon_key="mic", category="test")
        db.add(topic)
        db.flush()
        topic_id = topic.id

    recording_bytes = b"RIFF\x00\x00\x00\x00WAVEunified"
    recording = {**upload_body("clip.wav", "audio", "audio/wav", recording_bytes), "purpose": "recording"}
    image = PNG + b"unified"
    attachment = {**upload_body("photo.png", "image", "image/png", image), "purpose": "attachment"}

    def authorize(items, scope=None, headers=OWNER):
        return client.post(base + "/batch", headers=headers, json={**(scope or {}), "items": items})

    def receipt(item, grant):
        return {key: item[key] for key in ("client_file_id", "purpose")} | {"asset_id": grant["asset_id"]}

    def complete(items, scope=None, headers=OWNER):
        return client.post(base + "/batch-complete", headers=headers, json={**(scope or {}), "items": items})

    assert authorize([attachment]).status_code == 422
    assert authorize([recording, attachment], {"topic_id": topic_id}).status_code == 422
    free = authorize([recording], {"session_id": None, "topic_id": None})
    assert free.status_code == 200 and free.headers["Cache-Control"] == "no-store", free.text
    free = free.json()
    assert free["topic_id"] is None
    assert authorize([recording]).json()["session_id"] == free["session_id"]
    another = {**recording, "client_file_id": str(uuid4())}
    assert authorize([another]).json()["session_id"] != free["session_id"]
    free_scope = {"session_id": free["session_id"]}
    assert authorize([attachment], {**free_scope, "topic_id": topic_id}).json()["detail"]["code"] == "topic_session_mismatch"
    assert authorize([attachment], free_scope, headers=VIEWER).status_code == 404

    grant = free["items"][0]
    put(client, grant, recording_bytes)
    receipts = [receipt(recording, grant)]
    assert complete(receipts).status_code == 422
    assert complete(receipts, free_scope, headers=VIEWER).status_code == 404
    assert complete(receipts, {**free_scope, "topic_id": topic_id}).status_code == 409
    saved = complete(receipts, free_scope)
    assert saved.status_code == 200 and saved.json()["items"][0]["status"] == "saved", saved.text
    assert complete(receipts, free_scope).json() == saved.json()

    topic_recording = {**recording, "client_file_id": str(uuid4())}
    opened = authorize([topic_recording], {"topic_id": topic_id})
    assert opened.status_code == 200 and opened.json()["topic_id"] == topic_id, opened.text
    topic_session = opened.json()["session_id"]
    assert topic_session != free["session_id"]
    assert authorize([topic_recording], {"topic_id": topic_id}).json()["session_id"] == topic_session
    pair = {"session_id": topic_session, "topic_id": topic_id}
    mixed = authorize([topic_recording, attachment], pair)
    assert mixed.status_code == 200, mixed.text
    grants = mixed.json()["items"]
    for grant, content in zip(grants, [recording_bytes, image], strict=True):
        put(client, grant, content)
    mixed_receipts = [receipt(item, grant) for item, grant in zip([topic_recording, attachment], grants, strict=True)]
    mismatch = complete(mixed_receipts, {**pair, "topic_id": topic_id + 1})
    assert mismatch.status_code == 409 and mismatch.json()["detail"]["code"] == "topic_session_mismatch"
    result = complete(mixed_receipts, {"session_id": topic_session}).json()
    assert result["session_id"] == topic_session and result["topic_id"] == topic_id
    assert [item["status"] for item in result["items"]] == ["saved", "attached"]

    continued_bytes = recording_bytes + b"continued"
    continued = {
        **upload_body("more.wav", "audio", "audio/wav", continued_bytes), "purpose": "recording",
    }
    continuation = authorize([continued], free_scope).json()
    assert continuation["session_id"] == free["session_id"] and continuation["topic_id"] is None
    continued_grant = continuation["items"][0]
    put(client, continued_grant, continued_bytes)
    result = complete([receipt(continued, continued_grant)], free_scope).json()["items"][0]
    assert result["status"] == "saved"
    assert result["fragment_id"] != saved.json()["items"][0]["fragment_id"]


@pytest.mark.parametrize("unified", [False, True])
def test_session_material_upload_respects_friend_contribution(memory_api, monkeypatch, unified):
    client, owner, _ = memory_api
    configure(monkeypatch)
    friend = login(client, "13800000002")
    _, _, contributor_id = register_material_contributor(client, owner, friend, "contributor")
    consent = f"{CONTRIBUTORS}/{contributor_id}/consent"
    assert client.patch(consent, headers=friend, json={"consent_status": "accepted"}).status_code == 200
    image = PNG + b"friend"
    items = [
        {**upload_body("photo.png", "image", "image/png", image), "purpose": "attachment"},
        {
            **upload_body("recording.wav", "audio", "audio/wav", b"RIFF\x00\x00\x00\x00WAVE"),
            "purpose": "recording",
        },
    ]
    base = V2 + ("material-uploads" if unified else "11/material-uploads")
    scope = {"session_id": 11} if unified else {}
    reply = client.post(f"{base}/batch", headers=friend, json={**scope, "items": items})
    assert reply.status_code == 200, reply.text
    attachment, recording = reply.json()["items"]
    assert recording["status"] == "failed"
    put(client, attachment, image)
    receipt = {
        "purpose": "attachment",
        "client_file_id": attachment["client_file_id"],
        "asset_id": attachment["asset_id"],
    }
    saved = client.post(f"{base}/batch-complete", headers=friend, json={**scope, "items": [receipt]})
    assert saved.json()["items"][0]["status"] == "attached"
    assert client.patch(consent, headers=friend, json={"consent_status": "withdrawn"}).status_code == 200
    retry = client.post(f"{base}/batch-complete", headers=friend, json={**scope, "items": [receipt]})
    assert retry.json()["items"][0]["error"]["code"] == "contribution_not_allowed"


def test_regional_batch_uses_allowed_fallback_and_isolates_dedup(memory_api, monkeypatch):
    client, owner, _ = memory_api
    configure(monkeypatch, {**CONFIG, "east": {**CONFIG["east"], "enabled": False}})
    path_a = V2 + "11/attachment-uploads"
    jpeg = PNG + b"test"
    item = upload_body("sample.png", "image", "image/png", jpeg)
    grant = client.post(path_a + "/batch", json={"items": [item]}, headers=owner).json()["items"][0]
    assert grant["region"] == "cn-west"
    put(client, grant, jpeg)
    complete = {
        "items": [
            {
                "client_file_id": item["client_file_id"],
                "asset_id": grant["asset_id"],
            }
        ]
    }
    first = client.post(path_a + "/batch-complete-and-attach", json=complete, headers=owner)
    assert first.status_code == 200, first.text
    assert first.json()["items"][0]["status"] == "attached"
    assert (
        client.post(path_a + "/batch-complete-and-attach", json=complete, headers=owner).json()[
            "items"
        ][0]["status"]
        == "already_attached"
    )
    configure(monkeypatch)
    path_b = V2 + "12/attachment-uploads"
    second = client.post(path_b + "/batch", json={"items": [item]}, headers=owner).json()["items"][
        0
    ]
    assert second["region"] == "cn-east" and second["asset_id"] != grant["asset_id"]
    put(client, second, jpeg)
    assert (
        client.post(
            path_b + "/batch-complete-and-attach",
            headers=owner,
            json={
                "items": [
                    {
                        "client_file_id": item["client_file_id"],
                        "asset_id": second["asset_id"],
                    }
                ]
            },
        ).json()["items"][0]["status"]
        == "attached"
    )
    listing = client.get(OLD + "11/attachments", headers=owner).json()
    assert client.get(listing[0]["asset"]["download_url"]).content == jpeg


def test_source_authorization_can_resume_before_upload_or_after_confirmation(memory_api, monkeypatch):
    configure(monkeypatch)
    client, owner, _ = memory_api
    source = V2 + "11/source-uploads"
    audio = b"RIFF\x00\x00\x00\x00WAVEretry"
    body = {
        **upload_body("retry.wav", "audio", "audio/wav", audio),
        "purpose": "recording",
    }
    granted = client.post(source, json=body, headers=owner)
    assert granted.status_code == 200, granted.text
    first = granted.json()
    authorization = first["authorization"]
    failed = client.put(
        authorization["upload_url"],
        headers=authorization["required_headers"],
        content=audio + b"too large",
    )
    assert failed.status_code == 413, failed.text
    complete = f"{source}/{first['asset_id']}/complete"
    receipt = {"client_file_id": body["client_file_id"]}
    assert client.post(complete, json=receipt, headers=owner).status_code == 409

    retried = client.post(source, json=body, headers=owner)
    assert retried.status_code == 200, retried.text
    second = retried.json()
    assert second["status"] == "upload_required"
    for key in ("asset_id", "object_key", "expires_at"):
        assert second[key] == first[key]
    put(client, second, audio)
    confirmed = client.post(complete, json=receipt, headers=owner)
    assert confirmed.status_code == 200, confirmed.text
    assert client.get(confirmed.json()["download_url"]).content == audio
    replay = client.post(source, json=body, headers=owner)
    assert replay.status_code == 200, replay.text
    assert replay.json() == {
        "status": "reused",
        "asset_id": first["asset_id"],
        "client_file_id": body["client_file_id"],
    }


def test_attachment_reauthorization_distinguishes_pending_attempts_and_saved_links(
    memory_api, monkeypatch,
):
    configure(monkeypatch)
    client, owner, _ = memory_api
    base = V2 + "11/attachment-uploads"
    image = PNG + b"retry"
    item = upload_body("retry.png", "image", "image/png", image)
    original_request = {"items": [item], "duplicate_mode": "ask"}
    granted = client.post(base + "/batch", headers=owner, json=original_request)
    assert granted.status_code == 200, granted.text
    (first,) = granted.json()["items"]

    retried = client.post(base + "/batch", headers=owner, json=original_request)
    assert retried.status_code == 200, retried.text
    (same_attempt,) = retried.json()["items"]
    assert same_attempt["status"] == "upload_required"
    for key in ("asset_id", "object_key", "expires_at"):
        assert same_attempt[key] == first[key]

    new_item = {**item, "client_file_id": str(uuid4())}
    new_request = {"items": [new_item], "duplicate_mode": "ask"}
    response = client.post(base + "/batch", headers=owner, json=new_request)
    assert response.status_code == 200, response.text
    (duplicate,) = response.json()["items"]
    assert (duplicate["status"], duplicate["reason"]) == ("duplicate", "pending_upload")
    assert duplicate["representative_client_file_id"] == item["client_file_id"]
    assert duplicate["asset_id"] == first["asset_id"]
    assert "authorization" not in duplicate

    put(client, same_attempt, image)
    bound = client.post(
        base + "/batch-complete-and-attach", headers=owner, json={
            "items": [{"client_file_id": item["client_file_id"], "asset_id": first["asset_id"]}],
            "duplicate_mode": "ask",
        },
    )
    assert bound.status_code == 200, bound.text
    (attachment,) = bound.json()["items"]
    assert attachment["status"] == "attached"
    replay = client.post(base + "/batch", headers=owner, json=original_request)
    assert replay.status_code == 200, replay.text
    (attached,) = replay.json()["items"]
    assert attached["status"] == "already_attached"
    assert attached["attachment_id"] == attachment["attachment_id"]


def test_regional_source_rejects_missing_target(memory_api, monkeypatch):
    client, owner, _ = memory_api
    configure(monkeypatch, {})
    response = client.post(
        V2 + "11/source-uploads",
        headers=owner,
        json={
            **upload_body("draft.txt", "text", "text/plain", b"demo"),
            "purpose": "source",
        },
    )
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "storage_target_unavailable"


def test_extraction_reads_regional_text_from_its_target(memory_api, monkeypatch):
    configure(monkeypatch)
    client, owner, _ = memory_api
    content = "一段关于故乡的故事。".encode()
    path = V2 + "12/source-uploads"
    body = {
        **upload_body("story.txt", "text", "text/plain", content),
        "purpose": "source",
        "preferred_region": "cn-west",
    }
    grant = client.post(path, json=body, headers=owner).json()
    put(client, grant, content)
    reply = client.post(
        f"{path}/{grant['asset_id']}/complete",
        json={"client_file_id": body["client_file_id"]},
        headers=owner,
    )
    assert reply.status_code == 200, reply.text
    source = Source(
        "text_file",
        sha256(content).hexdigest(),
        key=grant["object_key"],
        size_bytes=len(content),
        storage_target_code="west",
    )
    extraction = MemoryExtractionService()
    assert extraction._read_source(source, None, monotonic() + 10) == content.decode()
