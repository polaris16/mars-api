"""[新增] 通过两个隔离 Mock 目标验证多地域直传和兼容读取。"""

import json
from hashlib import sha256
from time import monotonic
from uuid import uuid4

from pydantic import SecretStr

from app.core.config import get_settings
from app.services.memory_extraction_service import MemoryExtractionService, Source
from test_attachment_batch_upload import PNG, client, login, memory_api

V2 = "/api/v2/recording-sessions/"
OLD = "/api/recording-sessions/"
CONFIG = {
    "east": {"mode": "mock", "region": "cn-east", "bucket": "mock-east"},
    "west": {"mode": "mock", "region": "cn-west", "bucket": "mock-west"},
}


def configure(monkeypatch, targets=CONFIG):
    settings = get_settings()
    monkeypatch.setattr(settings, "object_storage_v2_targets", SecretStr(json.dumps(targets)))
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
        "text_file", sha256(content).hexdigest(), key=grant["object_key"],
        size_bytes=len(content), storage_target_code="west",
    )
    extraction = MemoryExtractionService()
    assert extraction._read_source(source, None, monotonic() + 10) == content.decode()
