"""[新增] 校验访谈生成、跨请求续录、来源与权限。"""

from datetime import timedelta
from uuid import uuid4

from sqlalchemy import update

from app.models import AIProcessingJob
from app.services.memory_interview_service import GENERATE, SUMMARIZE, now
from app.services.memory_interview_worker import MemoryInterviewWorker
from app.services.memory_pipeline import MemoryPipelineService
from test_family_prompts import BASE, PERMISSIONS, send_prompt
from test_memory_extraction import OWNER, VIEWER, SESSION, _store_mock_audio, extraction_api, save_text
from test_regional_uploads import configure
from test_user_relationships import confirm_relationship

QUESTIONS = "/api/users/me/memory-interview-questions"
JOBS = "/api/users/me/memory-interview-jobs"


def generate(client, source_ids):
    response = client.post(f"{SESSION}/interview-jobs", headers=OWNER,
                           json={"fragment_ids": source_ids})
    assert response.status_code == 202, response.text
    return response.json()["id"]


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
            fragment = result.json()["id"]
        assert result.json()["id"] == fragment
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
    source = save_text(client, "小时候，我和母亲住在河边。")["id"]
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
    assert listed["items"][0]["id"] == first["question_id"]
    reopened = client.post(f"{url}/start-answer", headers=OWNER)
    assert reopened.status_code == 200 and reopened.json()["answer_session_id"] == session_id
    saved = client.get(f"/api/recording-sessions/{session_id}/fragments?sort=sequence_asc",
                       headers=OWNER).json()
    assert [row["id"] for row in saved["items"]] == [segment1]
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
    assert job_view(client, restored.json()["id"])["next_job_id"] is None


def test_timeout_retry_no_question_and_deleted_source(extraction_api, monkeypatch):
    client, factory = extraction_api
    settings = enable(client, monkeypatch)
    source = save_text(client)["id"]
    job_id = generate(client, [source])
    move_job_due(factory, job_id, expired=True)
    process(factory, job_type=GENERATE)
    assert job_view(client, job_id)["error_code"] == "interview_draft_not_ready"
    retry_response = client.post(f"{JOBS}/{job_id}/retry", headers=OWNER, json={})
    assert retry_response.status_code == 202, retry_response.text
    assert client.post(f"{JOBS}/{job_id}/retry", headers=OWNER).json()["id"] == retry_response.json()["id"]
    monkeypatch.setattr(settings, "ai_text_mock_scenario", "empty")
    process(factory, organize=1, job_type=GENERATE)
    assert job_view(client, retry_response.json()["id"])["outcome"] == "no_question"
    monkeypatch.setattr(settings, "ai_text_mock_scenario", "success")
    newer = save_text(client, "我第一次见到火车是在武汉。")["id"]
    pending_job = generate(client, [newer])
    process(factory, organize=1, job_type=GENERATE)
    question_id = job_view(client, pending_job)["question_id"]
    assert question_id is not None
    assert client.delete(f"{SESSION}/fragments/{newer}", headers=OWNER).status_code == 200
    response = client.get(f"{QUESTIONS}/{question_id}", headers=OWNER).json()
    assert response["status"] == "superseded" and response["references"] == []


def test_family_completion_registers_once_and_answer_remains_private(extraction_api, monkeypatch):
    client, factory = extraction_api
    settings = enable(client, monkeypatch)
    configure(monkeypatch)
    monkeypatch.setattr(settings, "ai_asr_enabled", True)
    monkeypatch.setattr(settings, "ai_asr_provider", "mock")
    confirm_relationship(client, OWNER, VIEWER, user_id=2, kind="contact", code="contact_of")
    permission = client.post(PERMISSIONS, headers=OWNER, json={"sender_user_id": 2})
    assert permission.status_code == 201, permission.text
    prompt, _ = send_prompt(client, VIEWER, permission.json()["id"], "小时候的家")
    family_url = f"{BASE}/{prompt}"
    session_id = client.post(f"{family_url}/start-recording", headers=OWNER).json()["session_id"]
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
    answer = client.post(f"{url}/start-answer", headers=OWNER).json()["answer_session_id"]
    add_answer(client, answer, "我后来搬去了另外一条街。")
    assert client.get(f"/api/recording-sessions/{answer}/fragments", headers=VIEWER).status_code == 404
    assert client.get(QUESTIONS, headers=VIEWER).json()["total"] == 0
    shared = client.get(f"{family_url}/story", headers=VIEWER).json()
    assert [item["id"] for item in shared["fragments"]] == [saved.json()["id"]]


def test_answer_retained_when_summary_fails_and_retry_does_not_duplicate(extraction_api, monkeypatch):
    client, factory = extraction_api
    settings = enable(client, monkeypatch)
    monkeypatch.setattr(settings, "ai_text_max_attempts", 1)
    source = save_text(client)["id"]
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
    assert job_view(client, response.json()["id"])["next_job_id"] is None
