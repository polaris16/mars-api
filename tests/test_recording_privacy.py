"""[新增] 验证单段录音隐私在上传、分享和派生查询中的边界。"""

from datetime import datetime, timezone
from uuid import uuid4

import pytest

from app.core.config import get_settings
from app.schemas.memory_extraction import EntityMention, StructuredElement
from app.services.audio_transcription import AudioTranscriptionModel, TranscriptionResult
from app.services.memory_pipeline import MemoryPipelineService
from app.services.text_extraction_model import TextExtractionModel
from test_family_prompts import BASE, PERMISSIONS, send_prompt
from test_memory_extraction import ELEMENTS, FRAGMENTS, OWNER, SESSION, VIEWER, extraction_api
from test_regional_uploads import configure, put, upload_body
from test_user_relationships import confirm_relationship


def upload_recording(client, session_id, *, audio):
    path = f"/api/v2/recording-sessions/{session_id}/source-uploads"
    body = {**upload_body("story.wav", "audio", "audio/wav", audio), "purpose": "recording"}
    authorization = client.post(path, headers=OWNER, json=body)
    assert authorization.status_code == 200, authorization.text
    grant = authorization.json()
    put(client, grant, audio)
    response = client.post(
        f"{path}/{grant['asset_id']}/complete",
        headers=OWNER,
        json={"client_file_id": body["client_file_id"], "duration_ms": 1500},
    )
    assert response.status_code == 200, response.text
    return response.json()["asset_id"]


def save_recording(client, session_id, asset_id, **values):
    response = client.post(
        f"/api/recording-sessions/{session_id}/fragments",
        headers=OWNER,
        json={"source_type": "audio", "source_asset_id": asset_id, **values},
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_shared_story_reads_only_visible_recordings_and_derived_data(extraction_api, monkeypatch):
    client, factory = extraction_api
    configure(monkeypatch)
    monkeypatch.setattr(get_settings(), "ai_asr_enabled", True)
    monkeypatch.setattr(get_settings(), "ai_asr_provider", "mock")
    public_text = "我在上海的公园散步。"
    private_text = "我和王师傅到过秘密仓库。"
    public_audio, private_audio = [b"RIFF\x00\x00\x00\x00WAVE" + suffix for suffix in (b"A", b"B")]

    def transcribe(_model, audio, _content_type, _timeout):
        return TranscriptionResult(private_text if audio == private_audio else public_text)

    def extract(_model, content, _timeout, **_options):
        mention, quote = ("王师傅", "王师傅到过秘密仓库") if content == private_text else ("上海", "上海的公园")
        return [StructuredElement(
            element_type="event", source_quote=content, summary=content, entity_mentions=[
                EntityMention(entity_type="person" if content == private_text else "place",
                              mention_text=mention, identity_quote=quote, relation_type="mentioned")
            ],
        )]

    monkeypatch.setattr(AudioTranscriptionModel, "transcribe", transcribe)
    monkeypatch.setattr(TextExtractionModel, "extract_structured", extract)
    confirm_relationship(client, OWNER, VIEWER, user_id=2, kind="family", code="sibling_of")
    assert client.patch(SESSION, headers=OWNER, json={"visibility": "public"}).status_code == 200
    public_asset = upload_recording(client, 11, audio=public_audio)
    private_asset = upload_recording(client, 11, audio=private_audio)
    public = save_recording(client, 11, public_asset, recorded_at="2026-11-01T00:00:00Z")
    private = save_recording(client, 11, private_asset, is_private=True, recorded_at="2026-11-02T00:00:00Z")
    assert public["is_private"] is False and private["is_private"] is True

    pipeline = MemoryPipelineService()
    with factory() as db:
        for _ in (public, private):
            assert pipeline.run(db, "asr")
            assert pipeline.run(db, "organization")
            assert pipeline.extraction.run(db)

    shared = client.get(SESSION, headers=VIEWER).json()
    assert [row["fragment_id"] for row in shared["fragments"]] == [public["fragment_id"]]
    assert (shared["fragment_count"], shared["duration_ms"], shared["transcript_excerpt"]) == (
        1, 1500, public_text,
    )
    assert datetime.fromisoformat(shared["last_recorded_at"]).replace(tzinfo=timezone.utc) == (
        datetime.fromisoformat(public["recorded_at"])
    )
    stories = client.get("/api/recording-sessions", headers=VIEWER).json()["items"]
    assert [row["session_id"] for row in stories] == [11]
    for field in ("fragment_count", "duration_ms", "transcript_excerpt", "last_recorded_at"):
        assert stories[0][field] == shared[field]
    assert client.get(FRAGMENTS, headers=VIEWER).json()["total"] == 1
    assert client.get(FRAGMENTS, headers=OWNER).json()["total"] == 2

    private_path = f"{FRAGMENTS}/{private['fragment_id']}"
    processing = client.get(f"{private_path}/processing", headers=OWNER).json()
    (element,) = processing["extraction"]["elements"]
    (job,) = client.get(f"{private_path}/extraction-jobs", headers=OWNER).json()["items"]
    for path in (
        private_path, f"{private_path}/processing", f"{private_path}/draft-versions",
        f"{SESSION}/extraction-jobs/{job['job_id']}", f"{ELEMENTS}/{element['element_id']}/provenance",
        f"/api/media-assets/{private_asset}",
    ):
        assert client.get(path, headers=VIEWER).status_code == 404, path
    assert private_text in client.get(f"{ELEMENTS}/{element['element_id']}/provenance", headers=OWNER).text
    source = client.get(private_path, headers=OWNER).json()["source_asset"]
    assert client.get(source["download_url"]).content == private_audio
    assert client.get(ELEMENTS, headers=VIEWER).json()["total"] == 1
    assert client.get(ELEMENTS, headers=OWNER).json()["total"] == 2
    entities = f"{SESSION}/memory-entities"
    visible_names = [item["display_name"] for item in client.get(entities, headers=VIEWER).json()["items"]]
    assert visible_names == ["上海"]
    owner_items = client.get(entities, headers=OWNER).json()["items"]
    private_entity = next(item["entity_id"] for item in owner_items if item["display_name"] == "王师傅")
    assert client.get(f"{entities}/{private_entity}", headers=VIEWER).status_code == 404
    graph = "/api/memory-graph/timeline?session_id=11"
    assert client.get(graph, headers=VIEWER).json()["total"] == 1
    assert client.get(graph, headers=OWNER).json()["total"] == 2


def test_privacy_is_bound_to_idempotent_save_and_separate_from_shared_objects(extraction_api, monkeypatch):
    client, _ = extraction_api
    configure(monkeypatch)
    audio = b"RIFF\x00\x00\x00\x00WAVE"
    asset = upload_recording(client, 11, audio=audio)
    key = {"Idempotency-Key": str(uuid4()), **OWNER}
    body = {"source_type": "audio", "source_asset_id": asset, "is_private": True}
    saved = client.post(FRAGMENTS, headers=key, json=body)
    assert saved.status_code == 201, saved.text
    assert client.post(FRAGMENTS, headers=key, json=body).json()["fragment_id"] == saved.json()["fragment_id"]
    shared_body = {**body, "is_private": False}
    assert client.post(FRAGMENTS, headers=key, json=shared_body).status_code == 409
    assert client.delete(f"{FRAGMENTS}/{saved.json()['fragment_id']}", headers=OWNER).status_code == 200
    blocked = client.post(FRAGMENTS, headers=OWNER, json=shared_body)
    assert blocked.status_code == 409
    assert blocked.json()["detail"]["code"] == "recording_privacy_asset_conflict"
    separate = upload_recording(client, 11, audio=audio)
    assert separate != asset
    assert save_recording(client, 11, separate)["is_private"] is False
    reverse = client.post(FRAGMENTS, headers=OWNER, json={**body, "source_asset_id": separate})
    assert reverse.status_code == 409
    bad = client.post(FRAGMENTS, headers=OWNER, json={
        "source_type": "text", "content_text": "测试文本", "is_private": True,
    })
    assert bad.status_code == 422


@pytest.mark.parametrize(("include_shared", "story_secret"), [(False, False), (False, True), (True, False)])
def test_family_completion_keeps_private_recordings_out_of_share(
    extraction_api, monkeypatch, include_shared, story_secret,
):
    client, _ = extraction_api
    configure(monkeypatch)
    confirm_relationship(client, OWNER, VIEWER, user_id=2, kind="contact", code="contact_of")
    permission = client.post(PERMISSIONS, headers=OWNER, json={"sender_user_id": 2})
    assert permission.status_code == 201, permission.text
    prompt, _ = send_prompt(client, VIEWER, permission.json()["permission_id"], "一次家人点题")
    path = f"{BASE}/{prompt}"
    session_id = client.post(f"{path}/start-recording", headers=OWNER).json()["session_id"]
    audio = b"RIFF\x00\x00\x00\x00WAVE"
    asset = upload_recording(client, session_id, audio=audio + b"A")
    private = save_recording(client, session_id, asset, is_private=True)
    expected = []
    if include_shared:
        asset = upload_recording(client, session_id, audio=audio + b"B")
        expected.append(save_recording(client, session_id, asset)["fragment_id"])
    if story_secret:
        result = client.patch(f"/api/recording-sessions/{session_id}", headers=OWNER,
                              json={"visibility": "secret"})
        assert result.status_code == 200, result.text
    done = client.post(f"{path}/complete", headers=OWNER)
    assert done.status_code == 200, done.text
    assert done.json()["recording_status"] == "completed"
    assert client.get(f"{path}/story", headers=VIEWER).status_code == 200
    items = client.get(f"{path}/story", headers=VIEWER).json()["fragments"]
    assert [row["fragment_id"] for row in items] == expected
    assert client.get(f"/api/recording-sessions/{session_id}/fragments/{private['fragment_id']}",
                      headers=OWNER).json()["is_private"] is True
