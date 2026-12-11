"""[新增] 验证单段录音隐私在上传、分享和派生查询中的边界。"""

from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.core.config import get_settings
from app.models import AIProcessingJob, FragmentAttachment, MemoryFragment, Topic
from app.schemas.memory_extraction import EntityMention, StructuredElement
from app.services.audio_transcription import AudioTranscriptionModel, TranscriptionResult
from app.services.memory_pipeline import MemoryPipelineService
from app.services.text_extraction_model import TextExtractionModel
from test_family_prompts import BASE, PERMISSIONS, send_prompt
from test_memory_extraction import ELEMENTS, FRAGMENTS, OWNER, SESSION, VIEWER, extraction_api
from test_regional_uploads import PNG, configure, put, upload_body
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


# [新增] 同一接口命名话题录音和「说两句」，遵守各自会话的可见范围。
@pytest.mark.parametrize("with_topic", [False, True])
def test_recording_title_edit_preserves_source_and_processing(extraction_api, monkeypatch, with_topic):
    client, factory = extraction_api
    configure(monkeypatch)
    monkeypatch.setattr(get_settings(), "ai_asr_enabled", True)
    monkeypatch.setattr(get_settings(), "ai_asr_provider", "mock")
    monkeypatch.setattr(
        AudioTranscriptionModel, "transcribe",
        lambda *_args, **_kwargs: TranscriptionResult("我第一次上班。"),
    )
    scope = {}
    if with_topic:
        with factory.begin() as db:
            topic = Topic(
                code="recording-title", title="工作回忆", prompt="说说第一次上班",
                summary="", category="工作", icon_key="mic",
            )
            db.add(topic)
            db.flush()
            scope["topic_id"] = topic.id

    wav = b"RIFF\x00\x00\x00\x00WAVEtitle"
    upload = "/api/v2/recording-sessions/material-uploads"
    item = {**upload_body("named.wav", "audio", "audio/wav", wav), "purpose": "recording"}
    authorized = client.post(f"{upload}/batch", headers=OWNER, json={**scope, "items": [item]})
    assert authorized.status_code == 200, authorized.text
    session_id = authorized.json()["session_id"]
    grant, = authorized.json()["items"]
    put(client, grant, wav)
    saved = client.post(f"{upload}/batch-complete", headers=OWNER, json={
        "session_id": session_id,
        "items": [{
            "purpose": "recording", "client_file_id": item["client_file_id"],
            "asset_id": grant["asset_id"], "duration_ms": 1500,
        }],
    })
    assert saved.status_code == 200 and saved.json()["items"][0]["status"] == "saved", saved.text
    fragment_id = saved.json()["items"][0]["fragment_id"]
    with factory() as db:
        assert MemoryPipelineService().run(db, "asr")
    session = f"/api/recording-sessions/{session_id}"
    fragment = f"{session}/fragments/{fragment_id}"
    initial = client.get(fragment, headers=OWNER).json()
    assert initial["title"] is None
    assert initial["transcript_raw"] == "我第一次上班。"
    assert client.get(f"{session}/fragments?source_type=audio", headers=OWNER).json()["items"][0]["title"] is None
    with factory() as db:
        original_job_count = db.scalar(select(func.count()).select_from(AIProcessingJob))

    if with_topic:
        confirm_relationship(client, OWNER, VIEWER, user_id=2, kind="family", code="sibling_of")
        assert client.patch(session, headers=OWNER, json={"visibility": "public"}).status_code == 200
        assert client.get(fragment, headers=VIEWER).status_code == 200
    wrong_session = f"{SESSION}/fragments/{fragment_id}"
    assert client.patch(wrong_session, headers=OWNER, json={"title": "错配"}).status_code == 404
    denied = client.patch(fragment, headers=VIEWER, json={"title": "别人的改名"})
    assert denied.status_code == (403 if with_topic else 404)

    for invalid in ("  ", "长" * 101, "第一行\n第二行", "带换行\n", "空\x00字符"):
        assert client.patch(fragment, headers=OWNER, json={"title": invalid}).status_code == 422
    assert client.patch(fragment, headers=OWNER, json={}).status_code == 422
    edited = client.patch(fragment, headers=OWNER, json={"title": "  第一次上班  "})
    assert edited.status_code == 200 and edited.json()["title"] == "第一次上班", edited.text
    assert edited.json()["source_asset"]["asset_id"] == initial["source_asset"]["asset_id"]
    assert edited.json()["source_asset"]["duration_ms"] == 1500
    assert edited.json()["recorded_at"] == initial["recorded_at"]
    assert edited.json()["transcript_raw"] == initial["transcript_raw"]
    assert client.patch(fragment, headers=OWNER, json={"title": "第一次上班"}).json()["title"] == "第一次上班"
    assert client.get(fragment, headers=OWNER).json()["title"] == "第一次上班"
    assert client.get(f"{session}/fragments?source_type=audio", headers=OWNER).json()["items"][0]["title"] == "第一次上班"
    assert client.get(session, headers=OWNER).json()["fragments"][0]["title"] == "第一次上班"
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(AIProcessingJob)) == original_job_count

    conflict = client.patch(fragment, headers=OWNER, json={"title": "回滚", "transcript_edited": "旧式校订"})
    assert conflict.status_code == 409
    assert client.get(fragment, headers=OWNER).json()["title"] == "第一次上班"
    assert client.patch(fragment, headers=OWNER, json={"title": None}).json()["title"] is None
    assert client.delete(fragment, headers=OWNER).status_code == 200
    assert client.patch(fragment, headers=OWNER, json={"title": "已删除"}).status_code == 404


def test_legacy_transcript_patch_with_optional_recording_title(extraction_api, monkeypatch):
    client, _ = extraction_api
    configure(monkeypatch)
    audio = upload_recording(client, 11, audio=b"RIFF\x00\x00\x00\x00WAVElegacy")
    saved = save_recording(client, 11, audio)
    fragment = f"{FRAGMENTS}/{saved['fragment_id']}"
    original = client.patch(fragment, headers=OWNER, json={"transcript_edited": "旧版校订"})
    assert original.status_code == 200 and original.json()["title"] is None
    assert client.patch(fragment, headers=OWNER, json={"title": "录音一"}).json()["transcript_edited"] == "旧版校订"
    cleared = client.patch(fragment, headers=OWNER, json={"transcript_edited": None})
    assert cleared.json()["transcript_edited"] is None and cleared.json()["title"] == "录音一"

    text = client.post(FRAGMENTS, headers=OWNER, json={"source_type": "text", "content_text": "一段文字"})
    assert text.status_code == 201, text.text
    assert client.patch(
        f"{FRAGMENTS}/{text.json()['fragment_id']}", headers=OWNER, json={"title": "文字标题"},
    ).status_code == 422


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
    # [新增] 同页统计应隐藏旧版私密片段附件，并保留会话级附件。
    uploads = "/api/v2/recording-sessions/11/material-uploads"
    picture = PNG + b"history"
    item = {**upload_body("history.png", "image", "image/png", picture), "purpose": "attachment"}
    grants = client.post(f"{uploads}/batch", headers=OWNER, json={"items": [item]})
    assert grants.status_code == 200, grants.text
    grant, = grants.json()["items"]
    put(client, grant, picture)
    saved = client.post(f"{uploads}/batch-complete", headers=OWNER, json={
        "items": [{
            "purpose": "attachment", "client_file_id": item["client_file_id"],
            "asset_id": grant["asset_id"],
        }],
    })
    assert saved.status_code == 200 and saved.json()["items"][0]["status"] == "attached"
    with factory.begin() as db:
        private_fragment = db.get(MemoryFragment, private["fragment_id"])
        db.add(FragmentAttachment(
            session_id=11, fragment_id=private_fragment.id, media_asset_id=grant["asset_id"],
            contributor_id=private_fragment.contributor_id,
        ))
    owner_history = client.get("/api/recording-sessions", headers=OWNER).json()["items"]
    owner_story = next(row for row in owner_history if row["session_id"] == 11)
    viewer_story, = client.get("/api/recording-sessions", headers=VIEWER).json()["items"]
    assert (owner_story["attachment_count"], viewer_story["attachment_count"]) == (2, 1)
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
