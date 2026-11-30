"""[新增] 通过两个隔离 Mock 目标验证多地域直传和兼容读取。"""

import json
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import SecretStr

from app.core.config import Settings, get_settings
from app.services import aliyun_oss_sts
from app.services.object_storage_service import ObjectStorageService
from app.services.memory_extraction_service import MemoryExtractionService, Source
from test_attachment_batch_upload import PNG, client, login, memory_api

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
def test_aliyun_sts_is_scoped_to_each_staging_key(memory_api, monkeypatch, flat_env):
    configure(monkeypatch, {} if flat_env else {"east": STS_TARGET})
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
    assert staging.startswith("sts-staging/")
    assert statements == [
        {
            "Effect": "Allow",
            "Action": ["oss:PutObject"],
            "Resource": [f"acs:oss:*:*:mars-test/{staging}"],
        }
    ]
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
    assert client.post(complete, json=payload, headers=owner).json()["id"] == asset_id
    fragment = {"source_type": "audio", "source_asset_id": asset_id}
    assert client.post(OLD + "12/fragments", json=fragment, headers=owner).status_code == 404
    assert client.post(OLD + "11/fragments", json=fragment, headers=owner).status_code == 201
    legacy = client.get(f"/api/media-assets/{asset_id}", headers=owner).json()
    assert client.get(legacy["download_url"]).content == wav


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
