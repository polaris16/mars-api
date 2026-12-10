"""验证首次推荐入库、首页查询与录音排序。"""

from datetime import date

from fastapi import HTTPException
from sqlalchemy import func, select

from app.models import InterestDomain, MemorySession, Topic, TopicInterest, User, UserInterest, UserTopic
from app.services import interest_service
from app.workers.topic_recommendations import initialize_missing_recommendations
from test_memory_extraction import OWNER, VIEWER, extraction_api, save_text
from test_recording_privacy import save_recording, upload_recording
from test_regional_uploads import configure, put, upload_body

HOME = "/api/topics/recommended?mode=home"
INTERESTS = "/api/users/me/interests"


def _topic(code, *, popularity=0, kind="system_popular", audience=None):
    return Topic(
        code=code, title=code, summary="", prompt="说说您的经历", category="生活", icon_key="mic",
        is_general=kind == "system_popular", participant_count=popularity,
        source_kind=kind, audience_user_id=audience,
    )


def test_interest_save_persists_home_candidates_and_refresh_only_reads(extraction_api):
    client, factory = extraction_api
    with factory.begin() as db:
        alice = db.get(User, 1)
        alice.display_name, alice.sex, alice.birth_date = "Alice", 1, date(1960, 1, 1)
        interest = InterestDomain(id=1, code="reading", name="阅读")
        matching = _topic("阅读")
        personal = _topic("画像", kind="system_personal", audience=1)
        foreign = _topic("他人画像", kind="system_personal", audience=2)
        popular = [_topic(f"热门-{i}", popularity=100 - i) for i in range(7)]
        db.add_all([interest, matching, personal, foreign, *popular])
        db.flush()
        db.add(TopicInterest(topic_id=matching.id, interest_id=interest.id))
        interest_id, matching_id, personal_id = interest.id, matching.id, personal.id
        popular_ids = [topic.id for topic in popular]

    assert client.get(HOME, headers=OWNER).json()["total"] == 0
    original = client.put(INTERESTS, headers=OWNER, json={"interest_ids": [interest_id]})
    assert original.status_code == 200, original.text
    home = client.get(HOME, headers=OWNER)
    assert home.status_code == 200, home.text
    cards = home.json()["items"]
    assert [row["topic_id"] for row in cards] == [personal_id, matching_id, *popular_ids[:4]]
    assert [row["home_group"] for row in cards] == ["interest", "interest"] + ["popular"] * 4
    assert all(row["session_id"] is None and row["can_record"] and row["media"] is None for row in cards)
    assert client.get(HOME + "&paginate=false", headers=OWNER).status_code == 422
    assert client.get(HOME + "&sort=title_asc", headers=OWNER).status_code == 422
    system = client.get(HOME + "&source=system&page=2&page_size=2", headers=OWNER).json()
    assert system["total"] == 6 and system["items"] == cards[2:4]
    assert client.get(HOME + "&source=family_prompt", headers=OWNER).json()["total"] == 0
    assert client.get(HOME, headers=VIEWER).json()["total"] == 0
    with factory.begin() as db:
        assert db.get(User, 1).onboarding_completed
        original_row = db.get(UserTopic, (1, matching_id))
        stamp = original_row.recommended_at
        db.get(Topic, popular_ids[-1]).participant_count = 1000
    assert [row["topic_id"] for row in client.get(HOME, headers=OWNER).json()["items"]] == [
        personal_id, matching_id, *popular_ids[:4],
    ]
    assert client.put(INTERESTS, headers=OWNER, json={"interest_ids": [interest_id]}).status_code == 200
    with factory() as db:
        assert db.get(UserTopic, (1, matching_id)).recommended_at == stamp
        assert db.scalar(select(func.count()).select_from(UserTopic)) == 6
    mark = f"/api/users/me/topics/{matching_id}/not-interested"
    assert client.put(mark, headers=OWNER).status_code == 200
    assert client.get(HOME, headers=OWNER).json()["total"] == 5
    assert client.put(INTERESTS, headers=OWNER, json={"interest_ids": [interest_id]}).status_code == 200
    updated = client.get(HOME, headers=OWNER).json()["items"]
    assert [row["topic_id"] for row in updated] == [personal_id, *popular_ids[:4], popular_ids[-1]]
    with factory() as db:
        row = db.get(UserTopic, (1, matching_id))
        assert row.not_interested_at is not None and row.recommendation_rank is None


def test_home_prioritizes_latest_saved_audio_across_topic_sessions(extraction_api, monkeypatch):
    client, factory = extraction_api
    configure(monkeypatch)
    with factory.begin() as db:
        topic = _topic("历史录音")
        topic.is_general = False
        db.add(topic)
        db.flush()
        topic_id = topic.id
        older, newer = [MemorySession(topic_id=topic_id, owner_user_id=1, visibility="private") for _ in range(2)]
        db.add_all([older, newer])
        db.flush()
        older_id, newer_id = older.id, newer.id
        db.add(UserTopic(user_id=1, topic_id=topic_id, selected_at=older.created_at))
    save_text(client, "自由记录")
    wav = b"RIFF\x00\x00\x00\x00WAVE"
    old_asset = upload_recording(client, older_id, audio=wav + b"old")
    new_asset = upload_recording(client, newer_id, audio=wav + b"new")
    assert client.get(HOME, headers=OWNER).json()["total"] == 0
    old = save_recording(client, older_id, old_asset, recorded_at="2026-01-01T00:00:00Z")
    new = save_recording(client, newer_id, new_asset, recorded_at="2026-01-02T00:00:00Z")
    card, = client.get(HOME, headers=OWNER).json()["items"]
    assert (card["topic_id"], card["session_id"], card["home_group"]) == (topic_id, newer_id, "recorded")
    assert "fragments" not in card and "attachments" not in card
    for row in (new, old):
        assert client.delete(
            f"/api/recording-sessions/{row['session_id']}/fragments/{row['fragment_id']}", headers=OWNER,
        ).status_code == 200
        home = client.get(HOME, headers=OWNER).json()
        if row is new:
            assert home["items"][0]["session_id"] == older_id
        else:
            assert home["total"] == 0


def test_initialize_only_existing_users_without_recommendations(extraction_api):
    _, factory = extraction_api
    with factory.begin() as db:
        db.get(User, 1).onboarding_completed = True
        db.add(_topic("存量热门"))
    assert initialize_missing_recommendations(factory, batch_size=1) == (1, 1, 1)
    assert initialize_missing_recommendations(factory, batch_size=1) == (0, 0, 0)


def test_interest_and_recommendation_rollback_together(extraction_api, monkeypatch):
    client, factory = extraction_api
    with factory.begin() as db:
        db.add_all([InterestDomain(id=1, code="reading", name="阅读"), _topic("补充")])
    refresh = interest_service.refresh_recommendations

    def fail_after_insert(db, user_id, *, actor):
        assert refresh(db, user_id, actor=actor) == 1
        raise HTTPException(503, "推荐暂不可用")

    with monkeypatch.context() as context:
        context.setattr(interest_service, "refresh_recommendations", fail_after_insert)
        assert client.put(INTERESTS, headers=OWNER, json={"interest_ids": [1]}).status_code == 503
    with factory() as db:
        assert db.get(UserInterest, (1, 1)) is None
        assert db.scalar(select(func.count()).select_from(UserTopic)) == 0
    assert client.put(INTERESTS, headers=OWNER, json={"interest_ids": [1]}).status_code == 200
    assert client.get(HOME, headers=OWNER).json()["total"] == 1


def test_home_card_starts_recording_and_retains_named_history_when_hidden(extraction_api, monkeypatch):
    client, factory = extraction_api
    configure(monkeypatch)
    with factory.begin() as db:
        db.add(_topic("从首页选题"))
    assert client.put(INTERESTS, headers=OWNER, json={"interest_ids": []}).status_code == 200
    card, = client.get(HOME, headers=OWNER).json()["items"]
    assert card["session_id"] is None
    topic_id = card["topic_id"]

    base = "/api/v2/recording-sessions/material-uploads"
    audio = b"RIFF\x00\x00\x00\x00WAVEhome"
    recording = {
        **upload_body("home.wav", "audio", "audio/wav", audio), "purpose": "recording",
    }
    authorization = client.post(f"{base}/batch", headers=OWNER, json={"topic_id": topic_id, "items": [recording]})
    assert authorization.status_code == 200, authorization.text
    session_id = authorization.json()["session_id"]
    grant, = authorization.json()["items"]
    put(client, grant, audio)
    confirmation = client.post(f"{base}/batch-complete", headers=OWNER, json={
        "session_id": session_id,
        "items": [{
            "client_file_id": recording["client_file_id"], "asset_id": grant["asset_id"],
            "purpose": "recording", "duration_ms": 1500,
        }],
    })
    assert confirmation.status_code == 200, confirmation.text
    saved, = confirmation.json()["items"]
    assert saved["status"] == "saved", saved
    history = f"/api/recording-sessions/{session_id}"
    fragment = f"{history}/fragments/{saved['fragment_id']}"
    assert client.patch(fragment, headers=OWNER, json={"title": "第一次讲述"}).status_code == 200
    recorded, = client.get(HOME, headers=OWNER).json()["items"]
    assert recorded["session_id"] == session_id and recorded["home_group"] == "recorded"

    mark = f"/api/users/me/topics/{topic_id}/not-interested"
    assert client.put(mark, headers=OWNER).status_code == 200
    assert client.get(HOME, headers=OWNER).json()["items"] == []
    assert client.get(history, headers=OWNER).json()["fragments"][0]["title"] == "第一次讲述"
    assert client.delete(mark, headers=OWNER).status_code == 200
    assert client.get(HOME, headers=OWNER).json()["items"][0]["session_id"] == session_id
