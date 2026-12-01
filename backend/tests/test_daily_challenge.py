from zoneinfo import ZoneInfo
from types import SimpleNamespace
from importlib import import_module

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
        "source_key": "source", "presentation": {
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
