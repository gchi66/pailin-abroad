from zoneinfo import ZoneInfo
from types import SimpleNamespace
from importlib import import_module
from datetime import date, datetime, timedelta, timezone
from io import BytesIO

import pytest

from flask import Flask

from app.daily_challenge import _level_stage, _pick_grammar, _pick_questions, _today_and_deadline, _topic_unlock_level

challenge = import_module("app.daily_challenge")


def test_review_translation_uses_authored_answer_instead_of_question_translation():
    presentation = {"exercise": {"exercise_type": "fill_blank"}, "question": {
        "content": {"accepted_answers": ["at home"]},
        "content_th": {"text": "เธออยู่ที่ไหน?", "review_answer": "at home\nที่บ้าน"},
    }}
    assert challenge._grammar_review_answer_th(presentation) == "ที่บ้าน"
    presentation["question"]["content_th"] = {"text": "เธออยู่ที่ไหน?"}
    assert challenge._grammar_review_answer_th(presentation) is None
    presentation["question"]["content_th"] = {"review_answer": "at home"}
    assert challenge._grammar_review_answer_th(presentation) is None


def test_level_uses_four_level_stages():
    assert [_level_stage(level) for level in (1, 4, 5, 8, 9, 12, 13, 16)] == [
        "Beginner", "Beginner", "Intermediate", "Intermediate",
        "Advanced", "Advanced", "Expert", "Expert",
    ]


@pytest.mark.parametrize("name", ["Asia/Bangkok", "America/Denver", "Pacific/Auckland", "UTC"])
def test_deadline_is_next_midnight_local_time(name):
    zone = ZoneInfo(name)
    today, deadline = _today_and_deadline(zone)
    local_deadline = deadline.astimezone(zone)
    assert local_deadline.date() == today + timedelta(days=1)
    assert (local_deadline.hour, local_deadline.minute) == (0, 0)


@pytest.mark.parametrize("instant,hours_remaining", [
    (datetime(2026, 3, 8, 5, 30, tzinfo=timezone.utc), 22.5),
    (datetime(2026, 11, 1, 4, 30, tzinfo=timezone.utc), 24.5),
])
def test_midnight_uses_local_calendar_date_across_dst(monkeypatch, instant, hours_remaining):
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz)

    monkeypatch.setattr(challenge, "datetime", FrozenDateTime)
    today, deadline = challenge._today_and_deadline(ZoneInfo("America/New_York"))
    assert deadline.astimezone(ZoneInfo("America/New_York")).date() == today + timedelta(days=1)
    assert (deadline - instant).total_seconds() / 3600 == hours_remaining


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


def test_grammar_picker_selects_supported_formats_and_preserves_repeat_rules():
    pool = [{"source_type": "exercise_bank", "source_key": str(index),
             "presentation": {"display": {"exercise_type": kind}}}
            for index, kind in enumerate(("multiple_choice", "fill_blank", "open", "multiple_choice", "multiple_choice"))]
    pool.append({"source_type": "exercise_bank", "source_key": "judgment", "presentation": {
        "display": {"exercise_type": "sentence_transform", "example": {"text": "He is ready.", "example_is_correct": True}},
        "question": {"content": {"is_correct": True}},
    }})
    selected = _pick_grammar(pool, {"0": "2026-12-01T00:00:00Z"}, "test", 3)
    assert {row["source_key"] for row in selected} == {"3", "4", "judgment"}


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
                "id": 51824, "lesson_id": "lesson", "kind": "multiple_choice", "title": "PRACTICE DATES",
                "prompt_md": "Look at the calendar. [img:4.3_practice]",
                "prompt_blocks": [{"type": "image", "image_key": "4.3_practice", "alt_text": "Calendar"}],
                "items": [{"number": 1, "text": "May ____", "answer": "A", "options": [{"label": "A", "text": "8th"}]}],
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
        "exercise_bank_questions": [{"id": str(level), "exercise_id": str(level), "practice_order": 1, "is_active": True, "content": {"options": [{"label": "A", "text": "Yes"}], "correct_option": "A"}} for level in range(1, 7)],
        "practice_exercises": [{"id": level, "lesson_id": str(level), "kind": "multiple_choice", "title": "PRACTICE", "items": [{"text": "___", "answer": "A", "options": [{"label": "A", "text": "yes"}]}]} for level in range(1, 7)] + [
            {"id": 99, "lesson_id": "4", "kind": "multiple_choice", "title": "QUICK PRACTICE 2", "items": [{"text": "___", "answer": "A", "options": [{"label": "A", "text": "yes"}]}]}],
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
            str(value) for value in range(max(1, level - 2), level + 1)}


def test_non_multiple_choice_lesson_is_excluded_from_new_challenges(monkeypatch):
    def rows(table, *args, **kwargs):
        return {
            "lessons": [{"id": "lesson", "level": 1}],
            "practice_exercises": [{"id": 50720, "lesson_id": "lesson", "kind": "fill_blank", "title": "PRACTICE NUMBERS",
                "prompt_md": "Listen and type the age you hear as a number, like 25.",
                "items": [{"number": "1", "text": "", "audio_key": "1.7_practice_03", "blanks": [{"id": "b1", "min_len": 5}], "answers_v2": [["38"]], "answer": "38"}]}],
        }.get(table, [])

    monkeypatch.setattr(challenge, "_rows", rows)
    assert challenge._grammar_candidates(2) == []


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


@pytest.mark.parametrize("exercise_type", ["fill_blank", "multiple_choice"])
def test_saved_audio_only_snapshot_recovers_missing_key(monkeypatch, exercise_type):
    class Query:
        def select(self, *args): return self
        def eq(self, *args): return self
        def maybe_single(self): return self
        def execute(self):
            return SimpleNamespace(data={"items": [{"text": "", "audio_key": "1.7_practice_03", "answer": "38"}]})

    monkeypatch.setattr(challenge, "supabase_admin", SimpleNamespace(table=lambda name: Query()))
    item = {"source_type": "lesson_practice", "source_key": "50720:0", "presentation": {"display": {"exercise_type": exercise_type, "content": {"text": "", "blanks": [{"id": "b1"}]}}}}
    display = challenge._grammar_item_display(item)
    assert display["content"]["audio_key"] == "1.7_practice_03"
    assert "38" not in str(display)
    assert "audio_key" not in item["presentation"]["display"]["content"]


@pytest.mark.parametrize("source", ["exercise_bank", "lesson_practice"])
@pytest.mark.parametrize("already_answered", [False, True])
def test_grammar_answer_reveals_correct_option_after_submission(monkeypatch, source, already_answered):
    item = {
        "id": "item", "session_id": "session", "source_type": source,
        "status": "answered" if already_answered else "pending",
        "answer_payload": {"user_answer": "B"}, "is_correct": False,
        "presentation": {
            "exercise": {"exercise_type": "multiple_choice"},
            "question": {"content": {"text": "___ he home?", "correct_option": "A",
                "options": [{"label": "A", "text": "Is"}, {"label": "B", "text": "Are"}]}},
            "display": {"exercise_type": "multiple_choice", "content": {"text": "___ he home?"}},
        },
    }
    session = {"id": "session", "status": "in_progress",
               "deadline_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}

    class Query:
        def __init__(self, table): self.table = table
        def select(self, *args): return self
        def eq(self, *args): return self
        def maybe_single(self): return self
        def update(self, *args): return self
        def execute(self):
            return SimpleNamespace(data=item if self.table == "daily_challenge_items" else session)

    monkeypatch.setattr(challenge, "supabase_admin", SimpleNamespace(table=Query))
    monkeypatch.setattr(challenge, "_user_id", lambda: "user")
    monkeypatch.setattr(challenge, "_session_items", lambda _: [item])
    monkeypatch.setattr(challenge, "_complete_if_ready", lambda value: value)
    monkeypatch.setattr(challenge, "_response", lambda _, **kwargs: kwargs)
    assert "correct_option" not in str(challenge._grammar_item_display(item))
    app = Flask(__name__)
    app.register_blueprint(challenge.daily_challenge)
    response = app.test_client().post('/api/daily-challenge/items/item/answer', json={"user_answer": "B"})
    assert response.status_code == 200
    assert response.json["last_answer"]["correct_option"] == "A"
    assert response.json["last_answer"]["is_correct"] is False


def _candidate(kind, key):
    source = {"grammar": "exercise_bank", "speaking": "speaking_coach", "vocab": "prepare_vocab"}[kind]
    return {"source_type": source, "source_key": key,
            "presentation": {"display": {"exercise_type": "multiple_choice"},
                             "options_th": [], "correct_option": "A"}}


def _saved(candidate, position, *, status="pending", shown=False):
    return {**candidate, "id": f"item-{position}", "position": position, "status": status,
            "shown_at": "2026-12-15T00:00:00Z" if shown else None}


def test_both_grammar_sources_exclude_non_mc_and_incomplete_items(monkeypatch):
    option = [{"label": "A", "text": "Yes"}]
    data = {
        "lessons": [{"id": "lesson", "level": 1}],
        "exercise_bank_topics": [{"id": "topic", "lesson_external_id": "1.1", "is_active": True}],
        "exercise_bank_exercises": [
            {"id": kind, "topic_id": "topic", "exercise_type": kind, "display_type": "Choose", "prompt": "Choose", "is_active": True}
            for kind in ("multiple_choice", "fill_blank", "open", "sentence_transform")],
        "exercise_bank_questions": [
            {"id": kind, "exercise_id": kind, "practice_order": 1, "is_active": True,
             "content": {"options": option, "correct_option": "A"}}
            for kind in ("multiple_choice", "fill_blank", "open", "sentence_transform")
        ] + [{"id": "missing-answer", "exercise_id": "multiple_choice", "practice_order": 2,
              "is_active": True, "content": {"options": option}}],
        "practice_exercises": [
            {"id": kind, "lesson_id": "lesson", "kind": kind, "title": "Practice", "items": [{"text": "Hello", "options": option, "answer": "A"}]}
            for kind in ("multiple_choice", "fill_blank", "open", "sentence_transform")
        ] + [{"id": "missing-answer", "lesson_id": "lesson", "kind": "multiple_choice",
              "items": [{"options": option}]}],
    }
    monkeypatch.setattr(challenge, "_rows", lambda table, *args, ids=None, key=None, **kwargs:
                        [row for row in data.get(table, []) if ids is None or row.get(key) in ids])
    candidates = challenge._grammar_candidates(1)
    assert {(row["source_type"], row["source_key"]) for row in candidates} == {
        ("exercise_bank", "multiple_choice"), ("lesson_practice", "multiple_choice:0"),
    }


@pytest.mark.parametrize("correct", [True, False])
def test_both_sources_include_correct_incorrect_with_worked_examples(monkeypatch, correct):
    data = {
        "lessons": [{"id": "lesson", "level": 1}],
        "exercise_bank_topics": [{"id": "topic", "lesson_external_id": "1.1", "is_active": True}],
        "exercise_bank_exercises": [{"id": "exercise", "topic_id": "topic", "exercise_type": "sentence_transform",
                                     "display_type": "Check the sentence", "prompt": "Correct or incorrect?", "is_active": True}],
        "exercise_bank_questions": [
            {"id": "example", "exercise_id": "exercise", "is_active": True, "is_example": True,
             "content": {"text": "She are happy.", "is_correct": False, "accepted_answers": ["She is happy."]}},
            {"id": "question", "exercise_id": "exercise", "is_active": True, "practice_order": 1,
             "content": {"text": "They are late." if correct else "They is late.", "is_correct": correct,
                         "accepted_answers": ["They are late."]}},
        ],
        "practice_exercises": [{"id": "practice", "lesson_id": "lesson", "kind": "sentence_transform", "title": "Practice",
            "items": [{"number": "example", "text": "She are happy.", "correct": "no", "answer": "She is happy."},
                      {"number": 1, "text": "They are late." if correct else "They is late.",
                       "correct": "yes" if correct else "no", "answer": "They are late."}]}],
    }
    monkeypatch.setattr(challenge, "_rows", lambda table, *args, ids=None, key=None, **kwargs:
                        [row for row in data.get(table, []) if ids is None or row.get(key) in ids])
    candidates = challenge._grammar_candidates(1)
    assert {row["source_type"] for row in candidates} == {"exercise_bank", "lesson_practice"}
    for row in candidates:
        presentation = row["presentation"]
        assert challenge._allowed_grammar(presentation)
        assert presentation["display"]["display_type"] == "CORRECT OR INCORRECT"
        assert presentation["display"]["example"]["example_answer"] == "She is happy."
        assert "is_correct" not in presentation["display"]["content"]
        answer = {"marked_as_correct": correct, "rewrite": "They are late." if not correct else ""}
        assert challenge._grade_question(presentation["exercise"], presentation["question"], answer)["correct"]


@pytest.mark.parametrize("example", [None, {}, {"text": "He is ready."},
    {"text": "She are happy.", "example_is_correct": False}])
def test_judgments_without_worked_examples_remain_excluded(example):
    assert not challenge._judgment_has_context("sentence_transform", {"is_correct": True}, example)


def test_saved_contextual_judgment_is_kept_when_rebalancing():
    existing = [_saved(_candidate("vocab", f"v{i}"), i) for i in range(1, 4)]
    grammar = [_saved(_candidate("grammar", f"g{i}"), i) for i in range(4, 6)]
    grammar[0]["presentation"] = {
        "display": {"exercise_type": "sentence_transform", "example": {"text": "He is ready.", "example_is_correct": True}},
        "question": {"content": {"is_correct": True}},
    }
    assert challenge._plan_item_changes(existing + grammar, [_candidate("vocab", f"new-v{i}") for i in range(3)]
                                       + [_candidate("grammar", f"new-g{i}") for i in range(2)]) == []


def test_legacy_judgment_title_uses_the_correct_incorrect_renderer():
    item = {"source_type": "lesson_practice", "presentation": {
        "question": {"content": {"is_correct": False, "accepted_answers": ["They are late."]}},
        "display": {"exercise_type": "sentence_transform", "display_type": "Practice",
                    "content": {"text": "They is late."}},
    }}
    display = challenge._grammar_item_display(item)
    assert display["display_type"] == "CORRECT OR INCORRECT"
    assert "is_correct" not in display["content"]
    assert item["presentation"]["display"]["display_type"] == "Practice"


@pytest.mark.parametrize("status", ["pass", "retry", "continue_with_correction", "unclear_audio"])
def test_live_speaking_uses_evaluator_verdict_instead_of_auto_passing(monkeypatch, status):
    writes = []
    evaluated = []
    presentation = {"practice_type": "open", "focus": "weekends", "focus_items": [],
                    "prompt_en": "What do you do on weekends?", "prompt_th": None,
                    "target_answers": [], "examples": []}

    class Query:
        def update(self, values): writes.append(values); return self
        def eq(self, *args): return self
        def execute(self): return SimpleNamespace(data=[{"id": "item"}])

    def evaluate(**kwargs):
        evaluated.append(kwargs)
        return SimpleNamespace(evaluation=SimpleNamespace(model_dump=lambda **kwargs: {
            "status": status, "feedback_en": "Evaluator feedback", "transcript": "Actual transcript",
        }))

    monkeypatch.setattr(challenge, "_user_id", lambda: "learner")
    monkeypatch.setattr(challenge, "_pending_owned_item", lambda *args: (
        {"source_type": "speaking_coach", "presentation": presentation}, {"id": "session"}, None))
    monkeypatch.setattr(challenge, "_reserve_speaking_coach_usage", lambda user: {"allowed": True})
    monkeypatch.setattr(challenge, "evaluate_speaking_attempt", evaluate)
    monkeypatch.setattr(challenge, "supabase_admin", SimpleNamespace(table=lambda name: Query()))
    monkeypatch.setattr(challenge, "_complete_if_ready", lambda session: session)
    monkeypatch.setattr(challenge, "_response", lambda session, **kwargs: kwargs)
    app = Flask(__name__)
    app.register_blueprint(challenge.daily_challenge)
    response = app.test_client().post('/api/daily-challenge/items/item/speaking-evaluate', data={
        "audio": (BytesIO(b'recorded audio bytes'), 'answer.wav', 'audio/wav'),
    })
    assert response.status_code == 200
    assert evaluated[0]["audio_bytes"] == b'recorded audio bytes'
    assert evaluated[0]["prompt_en"] == presentation["prompt_en"]
    if status in ("unclear_audio", "retry"):
        assert response.json["retry_recording"] is True
        assert "status" not in writes[0]
        assert writes[0]["answer_payload"]["instructional_attempt_number"] == (2 if status == "retry" else 1)
    else:
        assert response.json["last_answer"]["is_correct"] is (status == "pass")
        assert writes[0]["is_correct"] is (status == "pass")
        assert response.json["last_answer"]["evaluation"]["transcript"] == "Actual transcript"


def test_live_speaking_retry_preserves_context_and_does_not_advance_until_pass(monkeypatch):
    evaluations = iter(["retry", "unclear_audio", "pass"])
    seen = []
    completed = []
    item = {"source_type": "speaking_coach", "presentation": {
        "practice_type": "open", "focus": "", "focus_items": [], "prompt_en": "Hello?",
        "prompt_th": None, "target_answers": [], "examples": []}, "answer_payload": {}}

    class Query:
        def update(self, values): item.update(values); return self
        def eq(self, *args): return self
        def execute(self): return SimpleNamespace(data=[item])

    def evaluate(**kwargs):
        seen.append(kwargs)
        evaluation = {"status": next(evaluations), "feedback_en": "Feedback"}
        return SimpleNamespace(evaluation=SimpleNamespace(model_dump=lambda **kwargs: evaluation))

    monkeypatch.setattr(challenge, "_user_id", lambda: "learner")
    monkeypatch.setattr(challenge, "_pending_owned_item", lambda *args: (item, {"id": "session"}, None))
    monkeypatch.setattr(challenge, "supabase_admin", SimpleNamespace(table=lambda name: Query()))
    monkeypatch.setattr(challenge, "_reserve_speaking_coach_usage", lambda user: {"allowed": True})
    monkeypatch.setattr(challenge, "evaluate_speaking_attempt", evaluate)
    monkeypatch.setattr(challenge, "_complete_if_ready", lambda session: completed.append(True) or session)
    monkeypatch.setattr(challenge, "_response", lambda session, **kwargs: kwargs)
    app = Flask(__name__)
    app.register_blueprint(challenge.daily_challenge)
    client = app.test_client()
    for index in range(3):
        result = client.post('/api/daily-challenge/items/item/speaking-evaluate', data={
            "audio": (BytesIO(b'recording'), 'answer.wav', 'audio/wav'),
        })
        assert result.status_code == 200
        if index < 2:
            assert result.json["retry_recording"] is True
            assert completed == []
            assert "status" not in item
        else:
            assert result.json["last_answer"]["is_correct"] is True
    assert [value["instructional_attempt_number"] for value in seen] == [1, 2, 2]
    assert seen[2]["previous_evaluation"]["status"] == "retry"
    assert len(completed) == 1


@pytest.mark.parametrize("is_admin,status", [(False, "pass"), (True, "pass"), (True, "retry"), (True, "continue_with_correction"), (True, "unclear_audio")])
def test_preview_speaking_is_admin_only_and_never_writes_progress(monkeypatch, is_admin, status):
    evaluated = []
    presentation = {"practice_type": "open", "focus": "server focus", "focus_items": [],
                    "prompt_en": "Real question", "prompt_th": None, "target_answers": ["Private target"],
                    "examples": [], "display": {"practice_type": "open", "prompt_en": "Real question"}}
    monkeypatch.setattr(challenge, "_user_id", lambda: "learner")
    monkeypatch.setattr(challenge, "_is_admin_user", lambda user: is_admin)
    monkeypatch.setattr(challenge, "_preview_speaking_source", lambda **kwargs: ("source-question", presentation))
    monkeypatch.setattr(challenge, "_reserve_speaking_coach_usage", lambda user: {"allowed": True})
    def no_database_writes(name):
        raise AssertionError("Preview must not access progress tables")
    monkeypatch.setattr(challenge, "supabase_admin", SimpleNamespace(table=no_database_writes))
    def evaluate(**kwargs):
        evaluated.append(kwargs)
        return SimpleNamespace(evaluation=SimpleNamespace(model_dump=lambda **kwargs: {"status": status, "transcript": "Real transcript"}))
    monkeypatch.setattr(challenge, "evaluate_speaking_attempt", evaluate)
    app = Flask(__name__)
    app.register_blueprint(challenge.daily_challenge)
    client = app.test_client()
    question = client.get('/api/daily-challenge/preview/speaking-question?practice_type=open')
    result = client.post('/api/daily-challenge/preview/speaking-evaluate', data={
        "question_id": "source-question", "audio": (BytesIO(b'real audio'), 'answer.wav', 'audio/wav'),
    })
    if not is_admin:
        assert question.status_code == result.status_code == 403
        assert evaluated == []
    else:
        assert question.status_code == result.status_code == 200
        assert "target_answers" not in question.json
        if status in ("retry", "unclear_audio"):
            assert result.json["retry_recording"] is True
        else:
            assert result.json["is_correct"] is (status == "pass")
        assert result.json["evaluation"]["transcript"] == "Real transcript"
        assert evaluated[0]["audio_bytes"] == b'real audio'
        assert evaluated[0]["focus"] == "server focus"


def test_unclear_limit_prevents_unbounded_retries():
    retry, state, response = challenge._speaking_retry_state({"status": "unclear_audio"}, 2, 4, {"status": "retry"})
    assert retry
    assert state["unclear_audio_count"] == 5
    assert state["previous_evaluation"]["status"] == "retry"
    assert response["retry_allowed"] is False
    assert response["unclear_audio_limit_reached"] is True
    assert not challenge._speaking_retry_state({"status": "retry"}, 2, 0)[0]


def test_retry_policy_context_stays_private_when_resuming_a_live_question():
    _, state, _ = challenge._speaking_retry_state({"status": "retry"}, 1, 0, policy={"matches": ["private"]})
    assert state["previous_evaluation"]["_provider_policy"] == {"matches": ["private"]}
    item = {"id": "item", "position": 1, "source_type": "speaking_coach", "status": "pending",
            "shown_at": "2026-12-15T00:00:00Z", "presentation": {"display": {"practice_type": "open"}},
            "answer_payload": state}
    display = challenge._current_item({"status": "in_progress"}, [item])
    assert display["instructional_attempt_number"] == 2
    assert display["last_evaluation"]["status"] == "retry"
    assert "_provider_policy" not in display["previous_evaluation"]


@pytest.mark.parametrize("level,grammar,speaking,vocab,speaking_available", [
    (1, 1, 1, 3, True), (2, 1, 1, 3, True), (4, 1, 1, 3, True),
    (5, 2, 1, 2, True), (9, 3, 1, 1, True), (16, 3, 1, 1, True),
    (1, 2, 0, 3, False), (2, 2, 0, 3, False), (9, 4, 0, 1, False),
])
def test_new_challenge_mix_includes_grammar_at_every_level(monkeypatch, level, grammar, speaking, vocab, speaking_available):
    inserted = []

    class Query:
        def insert(self, rows):
            inserted.extend(rows)
            return self
        def execute(self): return SimpleNamespace(data=inserted)

    monkeypatch.setattr(challenge, "supabase_admin", SimpleNamespace(table=lambda name: Query()))
    monkeypatch.setattr(challenge, "_session_items", lambda session_id: [])
    monkeypatch.setattr(challenge, "_recently_shown", lambda *args: {})
    monkeypatch.setattr(challenge, "_speaking_candidates", lambda level: [_candidate("speaking", "s1")] if speaking_available else [])
    monkeypatch.setattr(challenge, "_grammar_candidates", lambda level: [_candidate("grammar", f"g{i}") for i in range(5)])
    monkeypatch.setattr(challenge, "_select_questions", lambda level, user, today, count: [_candidate("vocab", f"v{i}") for i in range(count)])
    challenge._fill_items({"id": "session", "level": level}, "learner", date(2026, 12, 15))
    assert len(inserted) == 5
    assert sum(row["source_type"] == "exercise_bank" for row in inserted) == grammar
    assert sum(row["source_type"] == "speaking_coach" for row in inserted) == speaking
    assert sum(row["source_type"] == "prepare_vocab" for row in inserted) == vocab
    assert {row["position"] for row in inserted} == {1, 2, 3, 4, 5}
    assert all(row["position"] in (4, 5) for row in inserted if row["source_type"] == "speaking_coach")


@pytest.mark.parametrize("speaking_position", [1, 2, 3, 4, 5])
def test_unseen_saved_speaking_moves_to_late_slot(speaking_position):
    selected = [_candidate("vocab", f"v{i}") for i in range(3)]
    selected += [_candidate("grammar", "g1"), _candidate("speaking", "s1")]
    ordered = selected[:-1].copy()
    ordered.insert(speaking_position - 1, selected[-1])
    existing = [_saved(row, index) for index, row in enumerate(ordered, 1)]
    changes = challenge._plan_item_changes(existing, selected)
    final = {row["position"]: row for row in existing}
    final.update({position: question for position, _, question in changes})
    assert len(final) == 5
    assert len({(row["source_type"], row["source_key"]) for row in final.values()}) == 5
    assert all(position in (4, 5) for position, row in final.items() if row["source_type"] == "speaking_coach")
    if speaking_position in (4, 5):
        assert changes == []


def test_already_displayed_early_speaking_is_not_replaced():
    selected = [_candidate("speaking", "s1"), _candidate("grammar", "g1")]
    selected += [_candidate("vocab", f"v{i}") for i in range(3)]
    existing = [_saved(row, index, shown=index == 1) for index, row in enumerate(selected, 1)]
    assert challenge._plan_item_changes(existing, selected) == []


def test_old_vocabulary_only_session_refreshes_unseen_slots():
    existing = [_saved(_candidate("vocab", f"v{i}"), i, shown=i == 1) for i in range(1, 6)]
    selected = [_candidate("vocab", f"new-v{i}") for i in range(3)] + [_candidate("grammar", f"g{i}") for i in range(2)]
    changes = challenge._plan_item_changes(existing, selected)
    assert len(changes) == 2
    assert all(old["position"] != 1 and question["source_type"] == "exercise_bank" for _, old, question in changes)
    assert all(old["shown_at"] is None for _, old, _ in changes)


def test_level_one_mix_adds_speaking_to_unseen_slots_in_saved_challenge():
    existing = [_saved(_candidate("vocab", f"v{i}"), i, shown=i == 1) for i in range(1, 4)]
    existing += [_saved(_candidate("grammar", f"g{i}"), i) for i in range(4, 6)]
    selected = [_candidate("vocab", f"new-v{i}") for i in range(3)]
    selected += [_candidate("grammar", "new-g"), _candidate("speaking", "s1")]

    changes = challenge._plan_item_changes(existing, selected)

    assert len(changes) == 1
    _, old, replacement = changes[0]
    assert old["source_type"] == "exercise_bank"
    assert old["shown_at"] is None
    assert replacement["source_type"] == "speaking_coach"


def test_rebalance_never_changes_answered_or_displayed_items():
    answered = _saved(_candidate("vocab", "v1"), 1, status="answered", shown=True)
    displayed = _saved(_candidate("grammar", "g1"), 2, shown=True)
    legacy = _saved(_candidate("grammar", "g2"), 3)
    legacy["presentation"] = {"display": {"exercise_type": "fill_blank"}}
    existing = [answered, displayed, legacy, _saved(_candidate("vocab", "v4"), 4), _saved(_candidate("vocab", "v5"), 5)]
    selected = [_candidate("vocab", f"new-v{i}") for i in range(3)] + [_candidate("grammar", f"new-g{i}") for i in range(2)]
    changes = challenge._plan_item_changes(existing, selected)
    assert len(changes) == 1
    position, old, question = changes[0]
    assert position == 3 and old is legacy
    assert question["presentation"]["display"]["exercise_type"] == "multiple_choice"


def test_valid_saved_set_stays_stable_even_if_selection_picks_other_sources():
    existing = [_saved(_candidate("vocab", f"v{i}"), i) for i in range(1, 4)]
    existing += [_saved(_candidate("grammar", f"g{i}"), i) for i in range(4, 6)]
    selected = [_candidate("vocab", f"new-v{i}") for i in range(3)] + [_candidate("grammar", f"new-g{i}") for i in range(2)]
    selected[-1]["source_type"] = "lesson_practice"
    assert challenge._plan_item_changes(existing, selected) == []


def test_partial_session_fills_missing_slots_without_duplicate_sources():
    selected = [_candidate("vocab", f"v{i}") for i in range(3)] + [_candidate("grammar", f"g{i}") for i in range(2)]
    existing = [_saved(selected[0], 1, shown=True), _saved(selected[3], 2)]
    changes = challenge._plan_item_changes(existing, selected)
    assert {position for position, _, _ in changes} == {3, 4, 5}
    keys = [(row["source_type"], row["source_key"]) for row in existing]
    keys += [(row["source_type"], row["source_key"]) for _, _, row in changes]
    assert len(set(keys)) == 5


def test_last_unseen_slot_prioritizes_a_non_vocabulary_item():
    existing = [_saved(_candidate("vocab", f"v{i}"), i, shown=i < 5) for i in range(1, 6)]
    selected = [_candidate("vocab", f"new-v{i}") for i in range(3)] + [_candidate("grammar", f"g{i}") for i in range(2)]
    changes = challenge._plan_item_changes(existing, selected)
    assert len(changes) == 1
    assert changes[0][0] == 5
    assert changes[0][2]["source_type"] == "exercise_bank"


def test_refresh_update_is_guarded_against_concurrent_display(monkeypatch):
    existing = [_saved(_candidate("vocab", f"v{i}"), i, shown=i == 1) for i in range(1, 6)]
    calls = []

    class Query:
        def __init__(self): self.filters = []
        def update(self, snapshot):
            assert snapshot["source_type"] == "exercise_bank"
            return self
        def eq(self, key, value): self.filters.append((key, value)); return self
        def is_(self, key, value): self.filters.append((key, value)); return self
        def execute(self):
            calls.append(self.filters)
            return SimpleNamespace(data=[])

    monkeypatch.setattr(challenge, "supabase_admin", SimpleNamespace(table=lambda name: Query()))
    monkeypatch.setattr(challenge, "_session_items", lambda session_id: existing)
    monkeypatch.setattr(challenge, "_recently_shown", lambda *args: {})
    monkeypatch.setattr(challenge, "_grammar_candidates", lambda level: [_candidate("grammar", f"g{i}") for i in range(2)])
    monkeypatch.setattr(challenge, "_speaking_candidates", lambda level: [])
    monkeypatch.setattr(challenge, "_select_questions", lambda level, user, today, count: [_candidate("vocab", f"new-v{i}") for i in range(count)])
    challenge._fill_items({"id": "session", "level": 1}, "learner", date(2026, 12, 15))
    assert len(calls) == 2
    assert all(("status", "pending") in filters and ("shown_at", "null") in filters for filters in calls)
