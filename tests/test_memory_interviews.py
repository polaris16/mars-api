"""[新增] 校验访谈生成、跨请求续录、来源与权限。"""

from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import update

from app.models import AIProcessingJob, Topic, UserTopic
from app.services.memory_interview_service import GENERATE, SUMMARIZE, now
from app.services.memory_interview_worker import MemoryInterviewWorker
from app.services.memory_pipeline import MemoryPipelineService
from test_family_prompts import BASE, PERMISSIONS, send_prompt
from test_memory_extraction import OWNER, VIEWER, SESSION, _store_mock_audio, extraction_api, save_text
from test_recording_privacy import save_recording, upload_recording
from test_regional_uploads import configure, upload_body
from test_user_relationships import confirm_relationship

QUESTIONS = "/api/users/me/memory-interview-questions"
JOBS = "/api/users/me/memory-interview-jobs"


def generate(client, source_ids):
    response = client.post(f"{SESSION}/interview-jobs", headers=OWNER,
                           json={"fragment_ids": source_ids})
    assert response.status_code == 202, response.text
    return response.json()["job_id"]


def job_view(client, job_id):
    return client.get(f"{JOBS}/{job_id}", headers=OWNER).json()


def process(factory, *, organize=0, job_type=None):
    with factory() as db:
        for _ in range(organize):
            assert MemoryPipelineService().run(db, "organization")
        if job_type:
            assert MemoryInterviewWorker().run(db, job_type)


def move_job_due(factory, job_id, *, expired=False):
    with factory.begin() as db:
        values = {"available_at": now() - timedelta(seconds=1)}
        if expired:
            values["created_at"] = now() - timedelta(minutes=16)
        db.execute(update(AIProcessingJob).where(AIProcessingJob.id == job_id).values(**values))


def add_answer(client, session_id, body):
    key = {"Idempotency-Key": str(uuid4())}
    url = f"/api/recording-sessions/{session_id}/fragments"
    for _ in range(2):
        result = client.post(url, headers={**OWNER, **key},
                             json={"source_type": "text", "content_text": body})
        assert result.status_code == 201, result.text
        if _ == 0:
            fragment = result.json()["fragment_id"]
        assert result.json()["fragment_id"] == fragment
    return fragment


def enable(client, monkeypatch):
    from app.core.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "ai_interview_enabled", True)
    monkeypatch.setattr(settings, "memory_pipeline_enabled", True)
    result = client.patch(SESSION, headers=OWNER, json={"visibility": "private"})
    assert result.status_code == 200, result.text
    return settings


def test_wait_resume_multisegment_and_followup(extraction_api, monkeypatch):
    client, factory = extraction_api
    enable(client, monkeypatch)
    source = save_text(client, "小时候，我和母亲住在河边。")["fragment_id"]
    first_job = generate(client, [source])
    assert generate(client, [source]) == first_job
    process(factory, job_type=GENERATE)
    waiting = job_view(client, first_job)
    assert (waiting["phase"], waiting["attempt_count"]) == ("waiting_for_draft", 0)
    move_job_due(factory, first_job)
    process(factory, organize=1, job_type=GENERATE)
    first = job_view(client, first_job)
    url = f"{QUESTIONS}/{first['question_id']}"
    assert first["outcome"] == "question_created"
    assert client.get(url, headers=VIEWER).status_code == 404
    assert client.get(f"{JOBS}/{first_job}", headers=VIEWER).status_code == 404
    assert client.get(f"{QUESTIONS}?paginate=false", headers=OWNER).status_code == 422
    opened = client.post(f"{url}/start-answer", headers=OWNER)
    assert opened.status_code == 201, opened.text
    session_id = opened.json()["answer_session_id"]
    segment1 = add_answer(client, session_id, "院外有两棵桂花树。")

    # 中断后依靠服务端问题和会话恢复，重复打开不会创建新会话。
    listed = client.get(f"{QUESTIONS}?status=in_progress", headers=OWNER).json()
    assert listed["items"][0]["interview_question_id"] == first["question_id"]
    reopened = client.post(f"{url}/start-answer", headers=OWNER)
    assert reopened.status_code == 200 and reopened.json()["answer_session_id"] == session_id
    saved = client.get(f"/api/recording-sessions/{session_id}/fragments?sort=sequence_asc",
                       headers=OWNER).json()
    assert [row["fragment_id"] for row in saved["items"]] == [segment1]
    segment2 = add_answer(client, session_id, "秋天会闻到桂花香。")
    assert client.post(f"{url}/complete-answer", headers=OWNER,
                       json={"fragment_ids": [source]}).status_code == 404
    response = client.post(f"{url}/complete-answer", headers=OWNER,
                           json={"fragment_ids": [segment1, segment2]})
    assert response.status_code == 202, response.text
    finished = response.json()
    assert finished["status"] == "answered" and finished["summary_status"] == "pending"
    replay = client.post(f"{url}/complete-answer", headers=OWNER,
                         json={"fragment_ids": [segment2, segment1]})
    assert replay.json()["summary_job_id"] == finished["summary_job_id"]
    assert client.get(QUESTIONS, headers=OWNER).json()["total"] == 0

    process(factory, organize=2, job_type=SUMMARIZE)
    summarized = client.get(url, headers=OWNER).json()
    assert summarized["summary_status"] == "ready"
    answers = [row for row in summarized["references"] if row["role"] == "answer_source"]
    assert [row["fragment_id"] for row in answers] == [segment1, segment2]
    assert all(row["draft_version_id"] for row in answers)
    assert answers[0]["draft_ranges"][0]["source_references"][0]["text_ranges"]

    process(factory, job_type=GENERATE)
    next_job = job_view(client, job_view(client, finished["summary_job_id"])["next_job_id"])
    next_url = f"{QUESTIONS}/{next_job['question_id']}"
    following = client.get(next_url, headers=OWNER).json()
    assert following["parent_question_id"] == first["question_id"] and following["round_no"] == 2
    for _ in range(2):
        assert client.post(f"{next_url}/skip", headers=OWNER).json()["status"] == "skipped"
    assert client.get(QUESTIONS, headers=OWNER).json()["total"] == 0
    deleted = client.delete(f"/api/recording-sessions/{session_id}/fragments/{segment1}", headers=OWNER)
    assert deleted.status_code == 200, deleted.text
    stale = client.get(url, headers=OWNER).json()
    assert stale["status"] == "answered" and stale["summary_status"] == "stale"
    assert stale["answer_summary"] is None
    restored = client.post(f"{JOBS}/{finished['summary_job_id']}/retry", headers=OWNER,
                           json={"fragment_ids": [segment2]})
    assert restored.status_code == 202, restored.text
    process(factory, job_type=SUMMARIZE)
    updated = client.get(url, headers=OWNER).json()
    assert updated["summary_status"] == "ready"
    assert "桂花香" in updated["answer_summary"]
    assert job_view(client, restored.json()["job_id"])["next_job_id"] is None


def test_timeout_retry_no_question_and_deleted_source(extraction_api, monkeypatch):
    client, factory = extraction_api
    settings = enable(client, monkeypatch)
    source = save_text(client)["fragment_id"]
    job_id = generate(client, [source])
    move_job_due(factory, job_id, expired=True)
    process(factory, job_type=GENERATE)
    assert job_view(client, job_id)["error_code"] == "interview_draft_not_ready"
    retry_response = client.post(f"{JOBS}/{job_id}/retry", headers=OWNER, json={})
    assert retry_response.status_code == 202, retry_response.text
    assert client.post(f"{JOBS}/{job_id}/retry", headers=OWNER).json()["job_id"] == retry_response.json()["job_id"]
    monkeypatch.setattr(settings, "ai_text_mock_scenario", "empty")
    process(factory, organize=1, job_type=GENERATE)
    assert job_view(client, retry_response.json()["job_id"])["outcome"] == "no_question"
    monkeypatch.setattr(settings, "ai_text_mock_scenario", "success")
    newer = save_text(client, "我第一次见到火车是在武汉。")["fragment_id"]
    pending_job = generate(client, [newer])
    process(factory, organize=1, job_type=GENERATE)
    question_id = job_view(client, pending_job)["question_id"]
    assert question_id is not None
    assert client.delete(f"{SESSION}/fragments/{newer}", headers=OWNER).status_code == 200
    response = client.get(f"{QUESTIONS}/{question_id}", headers=OWNER).json()
    assert response["status"] == "superseded" and response["references"] == []


@pytest.mark.parametrize("unified", [False, True])
def test_family_completion_registers_once_and_answer_remains_private(extraction_api, monkeypatch, unified):
    client, factory = extraction_api
    settings = enable(client, monkeypatch)
    configure(monkeypatch)
    monkeypatch.setattr(settings, "ai_asr_enabled", True)
    monkeypatch.setattr(settings, "ai_asr_provider", "mock")
    confirm_relationship(client, OWNER, VIEWER, user_id=2, kind="contact", code="contact_of")
    permission = client.post(PERMISSIONS, headers=OWNER, json={"sender_user_id": 2})
    assert permission.status_code == 201, permission.text
    prompt, _ = send_prompt(client, VIEWER, permission.json()["permission_id"], "小时候的家")
    family_url = f"{BASE}/{prompt}"
    session_id = client.post(f"{family_url}/start-recording", headers=OWNER).json()["session_id"]
    catalog_url = "/api/topics/recommended?mode=catalog"
    family_card, = client.get(catalog_url + "&source=family_prompt", headers=OWNER).json()["items"]
    assert family_card["family_prompt_id"] == prompt
    assert client.get(f"/api/recording-sessions/{session_id}", headers=OWNER).json()["topic_id"] == family_card["topic_id"]
    _store_mock_audio(factory)
    saved = client.post(f"/api/recording-sessions/{session_id}/fragments", headers=OWNER,
                        json={"source_type": "audio", "source_asset_id": 25})
    assert saved.status_code == 201, saved.text
    completed = client.post(f"{family_url}/complete", headers=OWNER)
    assert completed.status_code == 200, completed.text
    job_id = completed.json()["interview_job_id"]
    assert client.post(f"{family_url}/complete", headers=OWNER).json()["interview_job_id"] == job_id
    with factory() as db:
        assert MemoryPipelineService().run(db, "asr")
    process(factory, organize=1, job_type=GENERATE)
    question_id = job_view(client, job_id)["question_id"]
    url = f"{QUESTIONS}/{question_id}"
    follow_up, = client.get(catalog_url + "&source=ai_follow_up", headers=OWNER).json()["items"]
    assert follow_up["interview_question_id"] == question_id
    with factory() as db:
        association = db.get(UserTopic, (1, follow_up["topic_id"]))
        assert association is not None and association.selected_at is None
    flag = f"/api/users/me/topics/{follow_up['topic_id']}/not-interested"
    home_path = "/api/topics/recommended?mode=home&source=ai_follow_up"
    home_card, = client.get(home_path, headers=OWNER).json()["items"]
    assert home_card["topic_id"] == follow_up["topic_id"] and home_card["topic_status"] == "pending"
    assert home_card["can_record"] and home_card["session_id"] is None
    assert client.put(flag, headers=VIEWER).status_code == 404
    assert client.put(flag, headers=OWNER).json()["not_interested_at"]
    assert client.get(home_path, headers=OWNER).json()["total"] == 0
    question = client.get(url, headers=OWNER).json()
    assert question["interview_question_id"] == question_id and "id" not in question
    assert question["status"] == "pending"
    assert client.delete(flag, headers=OWNER).json()["not_interested_at"] is None
    with factory.begin() as db:
        db.add(Topic(code="catalog-schema-test", title="故乡", summary="", prompt="说说您的故乡",
                     icon_key="mic", category="test"))
    system = client.get(catalog_url + "&source=system&paginate=false", headers=OWNER).json()["items"]
    assert system and follow_up.keys() == family_card.keys() == system[0].keys()
    for item in [follow_up, *system]:
        assert item["media_url"] is None and item["media_url_expires_at"] is None
        assert "icon_key" not in item and "icon_url_expires_at" not in item
    assert client.get(f"/api/topics/{follow_up['topic_id']}", headers=VIEWER).status_code == 404
    assert client.get(f"/api/topics/{follow_up['topic_id']}", headers=OWNER).json()["media"] == []
    start = f"/api/topics/{follow_up['topic_id']}/start-recording"
    assert client.post(start, headers=VIEWER).status_code == 404
    # [新增] AI 话题首段申请也会进入原访谈会话，访客无法代录。
    if unified:
        upload_url = "/api/v2/recording-sessions/material-uploads/batch"
        recording = upload_body("answer.wav", "audio", "audio/wav", b"RIFF\x00\x00\x00\x00WAVE")
        request = {"topic_id": follow_up["topic_id"], "items": [{**recording, "purpose": "recording"}]}
        assert client.post(upload_url, headers=VIEWER, json=request).status_code == 404
        started = client.post(upload_url, headers=OWNER, json=request)
        assert started.status_code == 200, started.text
        assert started.json()["items"][0]["status"] == "upload_required"
    else:
        started = client.post(start, headers=OWNER)
        assert started.status_code == 201, started.text
    answer = started.json()["session_id"]
    resumed = client.post(start, headers=OWNER)
    assert resumed.status_code == 200 and resumed.json() == {"session_id": answer}
    assert client.post(f"{url}/start-answer", headers=OWNER).json()["answer_session_id"] == answer
    add_answer(client, answer, "我后来搬去了另外一条街。")
    assert client.get(f"/api/recording-sessions/{answer}/fragments", headers=VIEWER).status_code == 404
    assert client.get(QUESTIONS, headers=VIEWER).json()["total"] == 0
    shared = client.get(f"{family_url}/story", headers=VIEWER).json()
    assert [item["fragment_id"] for item in shared["fragments"]] == [saved.json()["fragment_id"]]


def test_open_system_topic_reuses_session_and_blocks_conflicting_rebind(extraction_api):
    client, factory = extraction_api
    with factory.begin() as db:
        topic = Topic(code="open-system", title="故乡", summary="", prompt="说说您的故乡",
                      icon_key="mic", category="test")
        db.add(topic)
        db.flush()
        topic_id = topic.id

    path = f"/api/topics/{topic_id}/start-recording"
    created = client.post(path, headers=OWNER)
    assert created.status_code == 201, created.text
    session_id = created.json()["session_id"]
    continued = client.post(path, headers=OWNER)
    assert continued.status_code == 200 and continued.json() == created.json()
    other = client.post(path, headers=VIEWER)
    assert other.status_code == 201 and other.json()["session_id"] != session_id
    sessions = "/api/recording-sessions"
    legacy = client.post(sessions, headers=OWNER, json={"topic_id": topic_id, "visibility": "public"})
    assert legacy.status_code == 201 and legacy.json()["session_id"] == session_id
    assert legacy.json()["visibility"] == "private"
    free = client.post(sessions, headers=OWNER, json={}).json()["session_id"]
    conflict = client.patch(f"{sessions}/{free}", headers=OWNER, json={"topic_id": topic_id})
    assert conflict.status_code == 409, conflict.text
    assert client.get(f"{sessions}/{free}", headers=OWNER).json()["topic_id"] is None

    with factory.begin() as db:
        db.get(Topic, topic_id).is_enabled = False
    assert client.post(path, headers=OWNER).status_code == 404


# [新增] 复用真实点题、V2 音频上传和片段保存入口构造访谈样本。
def _family_story(client, monkeypatch):
    settings = enable(client, monkeypatch)
    configure(monkeypatch)
    monkeypatch.setattr(settings, "ai_asr_enabled", True)
    monkeypatch.setattr(settings, "ai_asr_provider", "mock")
    confirm_relationship(client, OWNER, VIEWER, user_id=2, kind="contact", code="contact_of")
    permission = client.post(PERMISSIONS, headers=OWNER, json={"sender_user_id": 2})
    assert permission.status_code == 201, permission.text
    prompt, _ = send_prompt(client, VIEWER, permission.json()["permission_id"], "小时候的家")
    url = f"{BASE}/{prompt}"
    response = client.post(f"{url}/start-recording", headers=OWNER)
    assert response.status_code == 201, response.text
    return settings, url, response.json()["session_id"]


def _record_family_audio(client, session_id, number, *, private=False):
    audio = b"RIFF\x00\x00\x00\x00WAVE" + bytes([number])
    asset = upload_recording(client, session_id, audio=audio)
    return save_recording(client, session_id, asset, is_private=private)["fragment_id"]


def test_long_family_interview_preserves_share_and_bounds_model_input(extraction_api, monkeypatch):
    client, factory = extraction_api
    settings, url, session_id = _family_story(client, monkeypatch)
    assert client.get(f"{url}/interview", headers=OWNER).json()["status"] == "not_started"
    _record_family_audio(client, session_id, 100, private=True)
    shared = [_record_family_audio(client, session_id, index) for index in range(21)]
    complete = client.post(f"{url}/complete", headers=OWNER)
    assert complete.status_code == 200, complete.text
    body = complete.json()
    assert body["interview"]["status"] == "queued"
    job_id = body["interview_job_id"]
    resumed = client.get(f"{url}/interview", headers=OWNER)
    assert resumed.json()["job"]["job_id"] == job_id
    assert resumed.headers["cache-control"] == "no-store"
    assert client.get(f"{url}/interview", headers=VIEWER).status_code == 404
    assert [row["fragment_id"] for row in client.get(f"{url}/story", headers=VIEWER).json()["fragments"]] == shared

    with factory() as db:
        pipeline = MemoryPipelineService()
        for _ in range(22):
            assert pipeline.run(db, "asr")
            assert pipeline.run(db, "organization")

    max_chars = 220
    monkeypatch.setattr(settings, "ai_text_max_input_chars", max_chars)
    observed = []
    generate_question = MemoryInterviewWorker._generate

    def check_model_input(self, task, paragraphs, previous, attempt):
        assert sum(len(item.text) for _, item in paragraphs) <= max_chars
        observed.extend(fragment_id for fragment_id, _ in paragraphs)
        return generate_question(self, task, paragraphs, previous, attempt)

    monkeypatch.setattr(MemoryInterviewWorker, "_generate", check_model_input)
    process(factory, job_type=GENERATE)
    assert len(observed) == 20
    assert observed[0] == shared[0] and observed[-1] in shared[-2:]
    assert set(observed) <= set(shared)
    status = client.get(f"{url}/interview", headers=OWNER).json()
    assert status["status"] == "question_ready"
    assert status["job"]["job_id"] == job_id
    detail = client.get(f"{QUESTIONS}/{status['job']['question_id']}", headers=OWNER).json()
    assert detail["references"][0]["fragment_id"] == observed[0]
    assert detail["references"][0]["draft_ranges"][0]["text_ranges"]
    assert client.post(f"{url}/complete", headers=OWNER).json()["interview_job_id"] == job_id


def test_family_interview_shows_failure_and_recovers_from_original_share(extraction_api, monkeypatch):
    client, factory = extraction_api
    settings, url, session_id = _family_story(client, monkeypatch)
    removed = _record_family_audio(client, session_id, 0)
    retained = _record_family_audio(client, session_id, 1)
    with factory() as db:
        pipeline = MemoryPipelineService()
        for _ in range(2):
            assert pipeline.run(db, "asr")
            assert pipeline.run(db, "organization")

    monkeypatch.setattr(settings, "memory_pipeline_enabled", False)
    result = client.post(f"{url}/complete", headers=OWNER)
    assert result.status_code == 200, result.text
    completed = result.json()
    assert completed["recording_status"] == "completed"
    assert completed["interview_error_code"] == "interview_model_unavailable"
    failed_id = completed["interview_job_id"]
    state = client.get(f"{url}/interview", headers=OWNER).json()
    assert state["status"] == "failed" and state["can_retry"]
    assert state["job"]["job_id"] == failed_id and state["job"]["attempt_count"] == 0

    response = client.delete(f"/api/recording-sessions/{session_id}/fragments/{removed}", headers=OWNER)
    assert response.status_code == 200, response.text
    monkeypatch.setattr(settings, "memory_pipeline_enabled", True)
    later = _record_family_audio(client, session_id, 2)
    headers = {**OWNER, "Idempotency-Key": str(uuid4())}
    response = client.post(f"{JOBS}/{failed_id}/retry", headers=headers)
    assert response.status_code == 202, response.text
    new_id = response.json()["job_id"]
    assert new_id != failed_id
    assert client.post(f"{JOBS}/{failed_id}/retry", headers=headers).json()["job_id"] == new_id
    queued = client.get(f"{url}/interview", headers=OWNER).json()
    assert queued["status"] == "queued" and queued["job"]["job_id"] == new_id
    with monkeypatch.context() as force_disabled:
        force_disabled.setattr(settings, "ai_interview_enabled", False)
        disabled = client.get(f"{url}/interview", headers=OWNER).json()
        assert disabled["status"] == "disabled" and disabled["job"]["job_id"] == new_id
    with factory() as db:
        sources = db.get(AIProcessingJob, new_id).input_payload["fragment_ids"]
        assert sources == [retained] and later not in sources
    monkeypatch.setattr(settings, "ai_text_mock_scenario", "empty")
    process(factory, job_type=GENERATE)
    status = client.get(f"{url}/interview", headers=OWNER).json()
    assert status["status"] == "no_question" and not status["can_retry"]
    assert status["job"]["outcome"] == "no_question"
    assert [row["fragment_id"] for row in client.get(f"{url}/story", headers=VIEWER).json()["fragments"]] == [retained]


def test_answer_retained_when_summary_fails_and_retry_does_not_duplicate(extraction_api, monkeypatch):
    client, factory = extraction_api
    settings = enable(client, monkeypatch)
    monkeypatch.setattr(settings, "ai_text_max_attempts", 1)
    source = save_text(client)["fragment_id"]
    initial_job = generate(client, [source])
    process(factory, organize=1, job_type=GENERATE)
    url = f"{QUESTIONS}/{job_view(client, initial_job)['question_id']}"
    answer_session = client.post(f"{url}/start-answer", headers=OWNER).json()["answer_session_id"]
    fragment_id = add_answer(client, answer_session, "我们在屋里装了一台收音机。")
    done = client.post(f"{url}/complete-answer", headers=OWNER, json={
        "fragment_ids": [fragment_id], "continue_interview": False,
    })
    assert done.status_code == 202, done.text
    job_id = done.json()["summary_job_id"]
    process(factory, organize=1)
    monkeypatch.setattr(settings, "ai_text_mock_scenario", "fallback")
    process(factory, job_type=SUMMARIZE)
    current = client.get(url, headers=OWNER).json()
    assert (current["status"], current["summary_status"]) == ("answered", "failed")
    assert current["references"][0]["fragment_id"] == fragment_id
    response = client.post(f"{JOBS}/{job_id}/retry", headers=OWNER)
    assert response.status_code == 202, response.text
    monkeypatch.setattr(settings, "ai_text_mock_scenario", "success")
    process(factory, job_type=SUMMARIZE)
    assert client.get(url, headers=OWNER).json()["summary_status"] == "ready"
    assert job_view(client, response.json()["job_id"])["next_job_id"] is None
