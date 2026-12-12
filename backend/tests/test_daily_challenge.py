from zoneinfo import ZoneInfo
from types import SimpleNamespace
from importlib import import_module
from datetime import date, datetime, timedelta, timezone

from flask import Flask

from app.daily_challenge import _level_stage, _pick_grammar, _pick_questions, _today_and_deadline, _topic_unlock_level

challenge = import_module("app.daily_challenge")


def test_level_uses_four_level_stages():
    assert [_level_stage(level) for level in (1, 4, 5, 8, 9, 12, 13, 16)] == [
        "Beginner", "Beginner", "Intermediate", "Intermediate",
        "Advanced", "Advanced", "Expert", "Expert",
    ]


def test_deadline_is_ten_pm_local_time():
    zone = ZoneInfo("America/Denver")
    today, deadline = _today_and_deadline(zone)
    local_deadline = deadline.astimezone(zone)
    assert local_deadline.date() == today
    assert (local_deadline.hour, local_deadline.minute) == (22, 0)


def test_no_session_status_and_start_are_not_server_errors(monkeypatch):
    deadline = datetime.now(timezone.utc) + timedelta(hours=1)
    session = {"id": "new-session", "status": "in_progress", "deadline_at": deadline.isoformat()}

    class Query:
        def __init__(self, table):
            self.table = table
            self.inserted = False

        def select(self, *args):
            return self

        def eq(self, *args):
            return self

        def maybe_single(self):
            return self

        def single(self):
            return self

        def insert(self, *args):
            self.inserted = True
            return self

        def execute(self):
            if self.inserted:
                return SimpleNamespace(data=[session])
            if self.table == "users":
                return SimpleNamespace(data={"current_level": 1})
            return None

    monkeypatch.setattr(challenge, "_user_id", lambda: "learner")
    monkeypatch.setattr(challenge, "_today_and_deadline", lambda zone: (date(2026, 12, 4), deadline))
    monkeypatch.setattr(challenge, "supabase_admin", SimpleNamespace(table=Query))
    monkeypatch.setattr(challenge, "_complete_if_ready", lambda value: value)
    monkeypatch.setattr(challenge, "_fill_items", lambda *args: None)
    monkeypatch.setattr(challenge, "_response", lambda value: {"status": value["status"]})
    app = Flask(__name__)
    app.register_blueprint(challenge.daily_challenge)
    client = app.test_client()

    status = client.get("/api/daily-challenge/status?timezone=Asia/Bangkok")
    assert status.status_code == 200
    assert status.json["status"] is None

    started = client.post("/api/daily-challenge/start", json={"timezone": "Asia/Bangkok"})
    assert started.status_code == 200
    assert started.json["status"] == "in_progress"


def test_recent_questions_are_avoided_then_oldest_reused():
    questions = [{"source_key": str(index)} for index in range(7)]
    last_shown = {"0": "2026-11-30T00:00:00Z", "1": "2026-10-01T00:00:00Z", "2": "2026-11-01T00:00:00Z"}
    picked = _pick_questions(questions, last_shown, "user:2026-12-01")
    keys = [row["source_key"] for row in picked]
    assert len(keys) == 5
    assert set(keys[:4]) == {"3", "4", "5", "6"}
    assert keys[4] == "1"


def test_multi_lesson_topic_unlocks_at_highest_level():
    assert _topic_unlock_level("2.1, 2.4, 3.9") == 3
    assert _topic_unlock_level("1.chp") == 1


def test_grammar_picker_mixes_formats_when_available():
    pool = [{"source_type": "exercise_bank", "source_key": str(index),
             "presentation": {"display": {"exercise_type": kind}}}
            for index, kind in enumerate(("multiple_choice", "fill_blank", "open"))]
    selected = _pick_grammar(pool, {}, "test", 2)
    assert len(selected) == 2
    assert len({row["presentation"]["display"]["exercise_type"] for row in selected}) == 2


def test_saved_grammar_prompt_resolves_lesson_image(monkeypatch):
    class ImageQuery:
        def select(self, *args):
            return self

        def in_(self, *args):
            return self

        def execute(self):
            return SimpleNamespace(data=[{
                "image_key": "4.3_practice", "url": "https://example.test/4.3_practice.webp",
            }])

    monkeypatch.setattr(challenge, "supabase_admin", SimpleNamespace(table=lambda name: ImageQuery()))
    display = challenge._grammar_display({
        "prompt": "Look at the calendar.\n[img:4.3_practice] ALT-TEXT: Calendar with dates.",
        "prompt_th": None,
    })
    assert display["prompt"] == "Look at the calendar."
    assert display["prompt_images"] == [{
        "image_key": "4.3_practice",
        "url": "https://example.test/4.3_practice.webp",
        "alt_text": "Calendar with dates.",
    }]


def test_legacy_lesson_image_url_uses_active_storage_project(monkeypatch):
    monkeypatch.setattr(challenge.Config, "SUPABASE_URL", "https://active.example")
    old_url = "https://old.example/storage/v1/object/public/lesson-images/4.3_practice.webp"
    expected = "https://active.example/storage/v1/object/public/lesson-images/4.3_practice.webp"
    assert challenge._lesson_image_url(old_url) == expected
    display = challenge._grammar_display({"content": {"text": "May ____", "image_url": old_url}})
    assert display["content"]["image_url"] == expected


def test_new_lesson_practice_candidate_keeps_prompt_block_image(monkeypatch):
    def rows(table, *args, **kwargs):
        if table == "lessons":
            return [{"id": "lesson", "level": 1}]
        if table == "lesson_images":
            return [{"image_key": "4.3_practice", "url": "https://example.test/calendar.webp"}]
        if table == "practice_exercises":
            return [{
                "id": 51824, "lesson_id": "lesson", "kind": "fill_blank", "title": "PRACTICE DATES",
                "prompt_md": "Look at the calendar. [img:4.3_practice]",
                "prompt_blocks": [{"type": "image", "image_key": "4.3_practice", "alt_text": "Calendar"}],
                "items": [{"number": 1, "text": "May ____", "answer": "8th"}],
            }]
        return []

    monkeypatch.setattr(challenge, "_rows", rows)
    candidate = challenge._grammar_candidates(1)[0]
    assert candidate["presentation"]["display"]["prompt_images"] == [{
        "image_key": "4.3_practice", "url": "https://example.test/calendar.webp", "alt_text": "Calendar",
    }]


def test_current_item_hides_the_snapshotted_correct_option(monkeypatch):
    class VocabQuery:
        def select(self, *args):
            return self

        def eq(self, *args):
            return self

        def single(self):
            return self

        def execute(self):
            return SimpleNamespace(data={
                "word_en": "cold", "audio_lesson_external_id": "1.1", "audio_key": "1.1_prepare_1",
            })

    monkeypatch.setattr(challenge, "_question", lambda key: {
        "vocab_id": 1, "context_sentence_en": "I have a cold.",
        "context_sentence_th": "ฉันเป็นหวัด", "is_active": True, "correct_option": "B",
    })
    monkeypatch.setattr(challenge, "supabase_admin", SimpleNamespace(table=lambda name: VocabQuery()))
    item = {
        "id": "item", "position": 1, "status": "pending", "shown_at": "2026-12-01T00:00:00Z",
        "source_type": "prepare_vocab", "source_key": "source", "presentation": {
            "options_th": [{"label": "A", "text": "ร้อน"}, {"label": "B", "text": "เป็นหวัด"}],
            "correct_option": "B",
        },
    }
    response = challenge._current_item({"status": "in_progress"}, [item])
    assert response["options_th"] == item["presentation"]["options_th"]
    assert "correct_option" not in response


def test_speaking_item_only_exposes_display_fields():
    item = {
        "id": "speaking", "position": 3, "status": "pending", "shown_at": "2026-12-01T00:00:00Z",
        "source_type": "speaking_coach", "presentation": {
            "target_answers": ["Private expected answer"], "focus": "Private rubric",
            "display": {"practice_type": "open", "prompt_en": "How are you?", "prompt_th": None,
                        "tip_en": None, "tip_th": None, "examples": [], "prompt_audio_url": None},
        },
    }
    response = challenge._current_item({"status": "in_progress"}, [item])
    assert response["type"] == "speaking"
    assert response["prompt_en"] == "How are you?"
    assert "target_answers" not in response
    assert "focus" not in response


def test_grammar_level_window_and_quick_practice_exclusion(monkeypatch):
    data = {
        "lessons": [{"id": str(level), "level": level} for level in range(1, 7)],
        "exercise_bank_topics": [{"id": str(level), "lesson_external_id": f"{level}.1", "is_active": True} for level in range(1, 7)],
        "exercise_bank_exercises": [{"id": str(level), "topic_id": str(level), "exercise_type": "multiple_choice", "display_type": "Choose", "prompt": "Choose", "is_active": True} for level in range(1, 7)],
        "exercise_bank_questions": [{"id": str(level), "exercise_id": str(level), "practice_order": 1, "is_active": True, "content": {"options": [{"label": "A", "text": "Yes"}]}} for level in range(1, 7)],
        "practice_exercises": [{"id": level, "lesson_id": str(level), "kind": "fill_blank", "title": "PRACTICE", "items": [{"text": "___", "answer": "yes"}]} for level in range(1, 7)] + [
            {"id": 99, "lesson_id": "4", "kind": "fill_blank", "title": "QUICK PRACTICE 2", "items": [{"text": "___", "answer": "yes"}]}],
    }

    def rows(table, *args, ids=None, key=None, **kwargs):
        return [row for row in data.get(table, []) if ids is None or row.get(key) in ids]

    monkeypatch.setattr(challenge, "_rows", rows)
    for level in (1, 2, 5, 6):
        candidates = challenge._grammar_candidates(level)
        expected = {str(value) for value in range(max(1, level - 2), level + 1)}
        assert {row["source_key"] for row in candidates if row["source_type"] == "exercise_bank"} == expected
        assert {row["source_key"].split(":")[0] for row in candidates if row["source_type"] == "lesson_practice"} == expected


def test_speaking_uses_current_and_previous_two_levels(monkeypatch):
    data = {
        "lessons": [{"id": str(level), "level": level} for level in range(1, 7)],
        "speaking_coach_practice_sets": [{"id": str(level), "lesson_id": str(level), "practice_type": "open", "is_active": True} for level in range(1, 7)],
        "speaking_coach_questions": [{"id": str(level), "practice_set_id": str(level), "prompt_en": "Hello?", "is_active": True} for level in range(1, 7)],
    }

    def rows(table, *args, ids=None, key=None, **kwargs):
        return [row for row in data.get(table, []) if ids is None or row.get(key) in ids]

    monkeypatch.setattr(challenge, "_rows", rows)
    for level in (1, 2, 5, 6):
        assert {row["source_key"] for row in challenge._speaking_candidates(level)} == {
            str(value) for value in range(max(2, level - 2), level + 1)}


def test_audio_only_lesson_keeps_audio_and_blank_without_leaking_answer(monkeypatch):
    def rows(table, *args, **kwargs):
        return {
            "lessons": [{"id": "lesson", "level": 1}],
            "practice_exercises": [{"id": 50720, "lesson_id": "lesson", "kind": "fill_blank", "title": "PRACTICE NUMBERS",
                "prompt_md": "Listen and type the age you hear as a number, like 25.",
                "items": [{"number": "1", "text": "", "audio_key": "1.7_practice_03", "blanks": [{"id": "b1", "min_len": 5}], "answers_v2": [["38"]], "answer": "38"}]}],
        }.get(table, [])

    monkeypatch.setattr(challenge, "_rows", rows)
    display = challenge._grammar_candidates(2)[0]["presentation"]["display"]
    assert display["content"]["audio_key"] == "1.7_practice_03"
    assert display["content"]["blanks"] == [{"id": "b1", "min_len": 5}]
    assert "accepted_answers" not in display["content"]
    assert "38" not in str(display)


def test_grammar_audio_endpoint_signs_owned_session_clip(monkeypatch):
    queries = []

    class Query:
        def __init__(self, table):
            self.table = table
            self.filters = []

        def select(self, *args): return self
        def eq(self, key, value):
            self.filters.append((key, value))
            return self
        def maybe_single(self): return self
        def limit(self, *args): return self
        def execute(self):
            queries.append((self.table, self.filters))
            return SimpleNamespace(data={
                "daily_challenge_items": {"session_id": "session", "source_type": "lesson_practice", "source_key": "50720:0", "presentation": {"display": {"exercise_type": "fill_blank", "content": {"audio_key": "1.7_practice_03"}}}},
                "daily_challenge_sessions": {"id": "session", "status": "in_progress"},
                "audio_snippets": [{"storage_path": "1.7/age.mp3"}],
            }[self.table])

    class Storage:
        def from_(self, bucket):
            assert bucket == "lesson-audio"
            return self
        def create_signed_url(self, path, ttl):
            assert (path, ttl) == ("1.7/age.mp3", 300)
            return {"signedURL": "https://example.test/signed-age.mp3"}

    monkeypatch.setattr(challenge, "_user_id", lambda: "learner")
    monkeypatch.setattr(challenge, "supabase_admin", SimpleNamespace(table=Query, storage=Storage()))
    app = Flask(__name__)
    app.register_blueprint(challenge.daily_challenge)
    response = app.test_client().get("/api/daily-challenge/items/item/audio-url")
    assert response.status_code == 200
    assert response.json == {"url": "https://example.test/signed-age.mp3"}
    assert ("daily_challenge_sessions", [("id", "session"), ("user_id", "learner")]) in queries
    assert ("audio_snippets", [("lesson_external_id", "1.7"), ("audio_key", "1.7_practice_03")]) in queries


def test_saved_audio_only_snapshot_recovers_missing_key(monkeypatch):
    class Query:
        def select(self, *args): return self
        def eq(self, *args): return self
        def maybe_single(self): return self
        def execute(self):
            return SimpleNamespace(data={"items": [{"text": "", "audio_key": "1.7_practice_03", "answer": "38"}]})

    monkeypatch.setattr(challenge, "supabase_admin", SimpleNamespace(table=lambda name: Query()))
    item = {"source_type": "lesson_practice", "source_key": "50720:0", "presentation": {"display": {"exercise_type": "fill_blank", "content": {"text": "", "blanks": [{"id": "b1"}]}}}}
    display = challenge._grammar_item_display(item)
    assert display["content"]["audio_key"] == "1.7_practice_03"
    assert "38" not in str(display)
    assert "audio_key" not in item["presentation"]["display"]["content"]
