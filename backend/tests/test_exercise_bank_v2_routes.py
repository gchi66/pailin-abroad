from types import SimpleNamespace
from importlib import import_module

from flask import Flask

module = import_module("app.exercise_bank_v2")
ai_module = import_module("app.ai_evaluate")
review_module = import_module("app.tools.exercise_bank_v2_review_answers")


class FakeOpenAI:
    def __init__(self, payload='{"review_answer":"My parents aren\'t home."}'):
        self.calls = []
        self.payload = payload
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=self.payload))]
        )


def test_sentence_transform_matcher_accepts_safe_contraction_variants():
    expected = "What's your favorite fruit?"

    assert ai_module.answer_match_kind(expected, expected) == "canonical"
    assert (
        ai_module.answer_match_kind("What is your favorite fruit?", expected)
        == "expanded_contraction"
    )
    assert (
        ai_module.answer_match_kind("Whats your favorite fruit?", expected)
        == "missing_apostrophe"
    )
    assert ai_module.answer_match_kind("Where is your favorite fruit?", expected) is None
    assert ai_module.answer_match_kind("this", "is") is None


def test_written_answer_grader_uses_replacement_model(monkeypatch):
    client = FakeOpenAI(
        payload='{"correct":true,"score":1,"feedback_en":"Nice work!","feedback_th":"ทำได้ดี!"}'
    )
    monkeypatch.setattr(ai_module, "client", client)

    result = ai_module.evaluate_with_gpt(
        exercise_type="open",
        question="Where are you going?",
        user_answer="I am going home.",
        correct_answer="I am going home.",
    )

    assert result["correct"] is True
    assert client.calls[0]["model"] == "gpt-6-luna"
    assert client.calls[0]["reasoning_effort"] == "none"
    assert client.calls[0]["max_completion_tokens"] == 180


def test_fill_blank_matcher_uses_complete_values_and_authored_alternatives():
    assert ai_module._fill_blank_answer_match_kind("is", "is") == "canonical"
    assert ai_module._fill_blank_answer_match_kind("this", "is") is None
    assert (
        ai_module._fill_blank_answer_match_kind(
            "has; gone",
            "has,had; gone,went",
            [["has", "had"], ["gone", "went"]],
        )
        == "canonical"
    )
    assert (
        ai_module._fill_blank_answer_match_kind(
            "has; going",
            "has,had; gone,went",
            [["has", "had"], ["gone", "went"]],
        )
        is None
    )


def test_sentence_transform_uses_review_answer_and_keeps_apostrophe_note_advisory():
    exercise = {
        "exercise_type": "sentence_transform",
        "prompt": "Make a question beginning with What's your favorite...",
    }
    question = {
        "content": {
            "stem": "My favorite fruit is mango.",
            "accepted_answers": ["whats your favorite fruit"],
            "review_answer": "What's your favorite fruit?",
        }
    }

    expanded = module._grade_question(
        exercise, question, "What is your favorite fruit?"
    )
    missing_apostrophe = module._grade_question(
        exercise, question, "Whats your favorite fruit?"
    )

    assert expanded["correct"] is True
    assert expanded["advisory"] is False
    assert missing_apostrophe["correct"] is True
    assert missing_apostrophe["advisory"] is True
    assert "apostrophe" in missing_apostrophe["feedback_en"].lower()


def test_practice_route_accepts_missing_apostrophe_with_advisory(monkeypatch):
    class PracticeSupabase:
        def table(self, _name):
            return self

        def upsert(self, _record):
            return self

        def execute(self):
            return SimpleNamespace(error=None)

    def unexpected_ai_call(**_kwargs):
        raise AssertionError("deterministic contraction variants should not call AI")

    monkeypatch.setattr(ai_module, "evaluate_with_gpt", unexpected_ai_call)
    monkeypatch.setattr(ai_module, "supabase", PracticeSupabase())
    app = Flask(__name__)
    app.register_blueprint(ai_module.bp)

    response = app.test_client().post("/api/evaluate_answer", json={
        "user_id": "learner-1",
        "source_type": "practice",
        "practice_exercise_id": "practice-1",
        "exercise_type": "sentence_transform",
        "user_answer": "Whats your favorite fruit?",
        "correct_answer": "What's your favorite fruit?",
        "question_prompt": "My favorite fruit is mango.",
        "exercise_instruction": "Make a question.",
    })

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["correct"] is True
    assert payload["advisory"] is True
    assert "apostrophe" in payload["feedback_en"].lower()


def test_practice_route_rejects_unchanged_authored_incorrect_sentence(monkeypatch):
    class PracticeSupabase:
        def table(self, _name):
            return self

        def upsert(self, _record):
            return self

        def execute(self):
            return SimpleNamespace(error=None)

    captured = {}

    def false_positive_ai(**kwargs):
        captured.update(kwargs)
        return {
            "correct": True,
            "score": 1.0,
            "feedback_en": "Nice work!",
            "feedback_th": "ทำได้ดี!",
        }

    monkeypatch.setattr(ai_module, "evaluate_with_gpt", false_positive_ai)
    monkeypatch.setattr(ai_module, "supabase", PracticeSupabase())
    app = Flask(__name__)
    app.register_blueprint(ai_module.bp)

    response = app.test_client().post("/api/evaluate_answer", json={
        "user_id": "learner-1",
        "source_type": "practice",
        "practice_exercise_id": "practice-1",
        "exercise_type": "sentence_transform",
        "user_answer": "They just have broken up.",
        "correct_answer": "They have just broken up.",
        "question_prompt": "They just have broken up.",
        "exercise_instruction": "Fix the sentence.",
        "original_marked_incorrect": True,
    })

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["correct"] is False
    assert payload["score"] == 0.0
    assert "unchanged" in payload["feedback_en"].lower()
    assert captured["original_marked_incorrect"] is True


def test_practice_fill_blank_does_not_accept_substring_match(monkeypatch):
    class PracticeSupabase:
        def table(self, _name):
            return self

        def upsert(self, _record):
            return self

        def execute(self):
            return SimpleNamespace(error=None)

    captured = {}

    def evaluate_non_match(**kwargs):
        captured.update(kwargs)
        return {
            "correct": False,
            "score": 0.0,
            "feedback_en": "Which complete word belongs in the blank?",
            "feedback_th": "ควรเติมคำใดลงในช่องว่าง?",
        }

    monkeypatch.setattr(ai_module, "evaluate_with_gpt", evaluate_non_match)
    monkeypatch.setattr(ai_module, "supabase", PracticeSupabase())
    app = Flask(__name__)
    app.register_blueprint(ai_module.bp)

    response = app.test_client().post("/api/evaluate_answer", json={
        "user_id": "learner-1",
        "source_type": "practice",
        "practice_exercise_id": "practice-1",
        "exercise_type": "fill_blank",
        "user_answer": "this",
        "correct_answer": "is",
        "accepted_answers_v2": [["is"]],
        "question_prompt": "It ___ raining.",
        "exercise_instruction": "Fill in the blank.",
    })

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["correct"] is False
    assert captured["user_answer"] == "this"


def test_practice_route_grades_guest_without_persisting(monkeypatch):
    class UnexpectedSupabase:
        def table(self, _name):
            raise AssertionError("guest evaluations must not be persisted")

    monkeypatch.setattr(ai_module, "supabase", UnexpectedSupabase())
    app = Flask(__name__)
    app.register_blueprint(ai_module.bp)
    guest_id = "guest:00000000-0000-4000-8000-000000000001"

    response = app.test_client().post(
        "/api/evaluate_answer",
        headers={"X-Guest-RevenueCat-User-Id": guest_id},
        json={
            "user_id": guest_id,
            "source_type": "practice",
            "practice_exercise_id": "practice-1",
            "exercise_type": "sentence_transform",
            "user_answer": "The ending was so surprising.",
            "correct_answer": "The ending was so surprising.",
            "question_prompt": "The ending was so surprised.",
            "exercise_instruction": "Fix the sentence.",
        },
    )

    assert response.status_code == 200
    assert response.get_json()["correct"] is True


def test_practice_route_rejects_guest_identity_without_matching_header():
    app = Flask(__name__)
    app.register_blueprint(ai_module.bp)

    response = app.test_client().post(
        "/api/evaluate_answer",
        json={
            "user_id": "guest:00000000-0000-4000-8000-000000000001",
            "source_type": "practice",
            "practice_exercise_id": "practice-1",
            "exercise_type": "sentence_transform",
            "user_answer": "The ending was so surprising.",
            "correct_answer": "The ending was so surprising.",
        },
    )

    assert response.status_code == 401
    assert response.get_json() == {"error": "Invalid guest identity"}


def test_short_grammar_answer_is_not_removed_from_feedback():
    feedback = "Remember that 'everyone' is a singular subject."
    assert module._remove_correct_answer(feedback, '["is"]') == feedback


def test_revealed_answer_is_replaced_with_a_question_about_the_learners_word():
    feedback = "Change 'somewhere' to 'everywhere'."
    result = module._safe_retry_feedback(
        feedback,
        "I've looked somewhere for my passport.",
        "I've looked everywhere for my passport.",
    )
    assert "somewhere" in result
    assert "everywhere" not in result
    assert result.endswith("?")


def test_safe_question_is_kept():
    feedback = "Does 'somewhere' match the meaning you need?"
    assert module._safe_retry_feedback(
        feedback, "I've looked somewhere.", "I've looked everywhere."
    ) == feedback


def test_practice_feedback_hides_replacement_and_uses_exercise_instruction(monkeypatch):
    captured = {}

    def fake_evaluate(**kwargs):
        captured.update(kwargs)
        return {
            "correct": False,
            "score": 0.0,
            "feedback_en": "Change 'somewhere' to 'everywhere'.",
            "feedback_th": "เปลี่ยน somewhere เป็น everywhere",
        }

    class FakeSupabase:
        def table(self, _name):
            return self

        def upsert(self, _record):
            return self

        def execute(self):
            return SimpleNamespace(error=None)

    monkeypatch.setattr(ai_module, "evaluate_with_gpt", fake_evaluate)
    monkeypatch.setattr(ai_module, "supabase", FakeSupabase())
    app = Flask(__name__)
    app.register_blueprint(ai_module.bp)

    response = app.test_client().post("/api/evaluate_answer", json={
        "user_id": "learner-1",
        "source_type": "practice",
        "practice_exercise_id": "practice-1",
        "exercise_type": "sentence_transform",
        "user_answer": "I've looked somewhere for my passport.",
        "correct_answer": "I've looked everywhere for my passport.",
        "question_prompt": "I've looked nowhere for my passport.",
        "exercise_instruction": "Express the opposite meaning.",
    })

    assert response.status_code == 200
    result = response.get_json()
    assert "somewhere" in result["feedback_en"]
    assert "everywhere" not in result["feedback_en"]
    assert "everywhere" not in result["feedback_th"]
    assert result["feedback_en"].endswith("?")
    assert result["feedback_th"].endswith("?")
    assert captured["instruction"] == "Express the opposite meaning."


def test_full_model_sentence_is_removed_from_feedback():
    feedback = "Try: I looked everywhere for my passport."
    assert module._remove_correct_answer(
        feedback, '["I looked everywhere for my passport."]'
    ) == "Try:"


def test_generates_complete_structured_review_answer():
    client = FakeOpenAI()
    answer = review_module.generate_review_answer(
        exercise_type="sentence_transform",
        display_type="Correct or incorrect?",
        prompt="Correct the sentence if needed.",
        content={
            "text": "My parent's aren't home.",
            "is_correct": False,
            "accepted_answers": ["parents arent"],
        },
        client=client,
    )
    assert answer == "My parents aren't home."
    assert client.calls[0]["model"] == "gpt-6-luna"
    assert client.calls[0]["reasoning_effort"] == "none"
    assert client.calls[0]["max_completion_tokens"] == 180
    assert client.calls[0]["temperature"] == 0
    assert client.calls[0]["response_format"] == {"type": "json_object"}


def test_reuses_review_answer_when_source_hash_is_unchanged():
    content = {
        "text": "My parent's aren't home.",
        "is_correct": False,
        "accepted_answers": ["parents arent"],
    }
    source_hash = review_module.review_answer_source_hash(
        exercise_type="sentence_transform",
        display_type="Correct or incorrect?",
        prompt="Correct the sentence if needed.",
        content=content,
    )
    existing = {
        **content,
        "review_answer": "My parents aren't home.",
        "review_answer_meta": {
            "model": "gpt-4o-mini",
            "prompt_version": review_module.REVIEW_ANSWER_PROMPT_VERSION,
            "source_hash": source_hash,
        },
    }
    enriched, generated = review_module.enrich_question_content(
        exercise_type="sentence_transform",
        display_type="Correct or incorrect?",
        prompt="Correct the sentence if needed.",
        content=content,
        existing_content=existing,
        client=FakeOpenAI(payload="not used"),
    )
    assert generated is False
    assert enriched["review_answer"] == "My parents aren't home."


def test_multiple_choice_review_answer_is_deterministic_without_ai():
    answer = review_module.generate_review_answer(
        exercise_type="multiple_choice",
        display_type="Choose one",
        prompt="Choose the answer.",
        content={
            "correct_option": "B",
            "options": [
                {"label": "A", "text": "Wrong"},
                {"label": "B", "text": "Right"},
            ],
        },
    )
    assert answer == "B. Right"


class FakeQuery:
    def __init__(self, rows):
        self.rows = [dict(row) for row in rows]
        self.filters = []
        self.order_column = None
        self.limit_count = None

    def select(self, *_args, **_kwargs):
        return self

    def eq(self, column, value):
        self.filters.append(("eq", column, value))
        return self

    def in_(self, column, values):
        self.filters.append(("in", column, set(values)))
        return self

    def order(self, column, **_kwargs):
        self.order_column = column
        return self

    def limit(self, count):
        self.limit_count = count
        return self

    def execute(self):
        rows = self.rows
        for operation, column, value in self.filters:
            if operation == "eq":
                rows = [row for row in rows if row.get(column) == value]
            else:
                rows = [row for row in rows if row.get(column) in value]
        if self.order_column:
            rows = sorted(
                rows,
                key=lambda row: (
                    row.get(self.order_column) is None,
                    row.get(self.order_column),
                ),
            )
        if self.limit_count is not None:
            rows = rows[: self.limit_count]
        return SimpleNamespace(data=rows)


class FakeSupabase:
    def __init__(self, table_rows):
        self.table_rows = table_rows
        self.queries = []
        self.rpc_calls = []
        self.rpc_payloads = {}
        self.rpc_result = {
            "topic_id": 9,
            "question_id": 601,
            "set_number": 1,
            "set_position": 1,
            "attempt_count": 1,
            "has_answered_correctly": True,
            "topic_complete": False,
            "first_completed_at": None,
            "completed_content_version": None,
        }

    def table(self, name):
        query = FakeQuery(self.table_rows.get(name, []))
        self.queries.append((name, query))
        return query

    def rpc(self, name, params):
        self.rpc_calls.append((name, params))
        payload = self.rpc_payloads.get(name, self.rpc_result)
        return SimpleNamespace(
            execute=lambda: SimpleNamespace(
                data=list(payload) if isinstance(payload, list) else dict(payload)
            )
        )


def _topic(**overrides):
    row = {
        "id": 9,
        "topic": "To-be: am, are, is",
        "display_title": "Pailin is hungry",
        "topic_th": "คำกริยา: am, are, is",
        "display_title_th": "ไพลินหิว",
        "category": "verbs_and_tenses",
        "sub_category": "present_tense",
        "lesson_external_id": "1.6",
        "sort_order": 1,
        "is_featured": True,
        "featured_sort_order": None,
        "content_version": 2,
        "is_active": True,
    }
    row.update(overrides)
    return row


def _tables():
    questions = []
    for number in range(1, 7):
        content = {
            "text": f"Question {number} _____",
            "accepted_answers": ["secret"],
            "raw_answers": ["secret"],
            "blanks": [
                {
                    "id": "b1",
                    "min_len": 5,
                    "answer": "nested secret",
                }
            ],
        }
        if number == 1:
            content["review_answer"] = "Question 1 secret."
            content["review_answer_meta"] = {
                "model": "gpt-4o-mini",
                "prompt_version": "exercise-bank-review-answer-v1",
                "source_hash": "hash",
            }
        if number == 2:
            content = {
                "text": "Choose one",
                "options": [
                    {"label": "A", "text": "Safe", "is_correct": True},
                    {"label": "B", "text": "Also safe", "is_correct": False},
                ],
                "correct_option": "A",
            }
        questions.append(
            {
                "id": 600 + number,
                "exercise_id": 90,
                "source_number": str(number),
                "content": content,
                "content_th": {"text": f"Question {number} _____\nคำถามที่ {number} _____"},
                "practice_order": number,
                "is_active": True,
                "is_example": False,
            }
        )
    questions.extend(
        [
            {
                "id": 700,
                "exercise_id": 90,
                "source_number": "example",
                "content": {
                    "text": "Example _____",
                    "accepted_answers": ["example answer"],
                    "raw_answers": ["example answer"],
                },
                "content_th": {"text": "Example _____\nตัวอย่าง _____"},
                "sort_order": 1,
                "practice_order": None,
                "is_active": True,
                "is_example": True,
            },
            {
                "id": 701,
                "exercise_id": 90,
                "source_number": "7",
                "content": {"accepted_answers": ["inactive"]},
                "practice_order": 7,
                "is_active": False,
                "is_example": False,
            },
        ]
    )
    states = [
        {
            "topic_id": 9,
            "question_id": 600 + number,
            "set_number": 1 if number <= 5 else 2,
            "set_position": ((number - 1) % 5) + 1,
            "attempt_count": 1,
            "has_answered_correctly": number <= 5,
            "latest_user_answer": "secret" if number <= 5 else None,
            "latest_is_correct": True if number <= 5 else None,
            "latest_ai_score": 1 if number <= 5 else None,
            "latest_ai_feedback_en": "Great job! Your answer is correct." if number <= 5 else None,
            "latest_ai_feedback_th": "ถูกต้อง" if number <= 5 else None,
            "last_attempted_at": "2026-08-01T00:00:00Z",
            "assigned_content_version": 1 if number <= 5 else 2,
            "user_id": "user-123",
        }
        for number in range(1, 7)
    ]
    return {
        "exercise_bank_topics": [
            _topic(),
            _topic(id=1, is_active=False, source_document_id="old-document"),
        ],
        "exercise_bank_exercises": [
            {
                "id": 90,
                "topic_id": 9,
                "exercise_type": "fill_blank",
                "display_type": "Fill in the blank",
                "display_type_th": "🧩 เติมคำในช่องว่าง",
                "prompt": "Complete the sentence",
                "prompt_th": "เติมคำในช่องว่าง",
                "keywords": ["am", "are", "is"],
                "sort_order": 1,
                "is_active": True,
            },
            {
                "id": 91,
                "topic_id": 9,
                "exercise_type": "fill_blank",
                "display_type": "Inactive",
                "prompt": "Inactive",
                "keywords": None,
                "sort_order": 2,
                "is_active": False,
            },
        ],
        "exercise_bank_questions": questions,
        "user_exercise_bank_question_state": states,
        "user_exercise_bank_topic_progress": [
            {
                "user_id": "user-123",
                "topic_id": 9,
                "first_completed_at": "2026-07-20T00:00:00Z",
                "completed_content_version": 1,
                "version_completed_at": "2026-07-20T00:00:00Z",
                "active_set_number": 2,
                "active_set_position": 1,
                "active_view": "question",
                "last_advanced_set_number": 1,
            }
        ],
    }


def _client(monkeypatch, *, authenticated=True):
    app = Flask(__name__)
    app.register_blueprint(module.exercise_bank_v2)
    fake_supabase = FakeSupabase(_tables())
    monkeypatch.setattr(module, "supabase_admin", fake_supabase)
    user = SimpleNamespace(id="user-123") if authenticated else None
    monkeypatch.setattr(
        module,
        "create_auth_client",
        lambda: SimpleNamespace(
            auth=SimpleNamespace(
                get_user=lambda _token: SimpleNamespace(user=user)
            )
        ),
    )
    return app.test_client(), fake_supabase


def _headers():
    return {"Authorization": "Bearer test-token"}


def _guest_headers():
    return {
        "X-Guest-RevenueCat-User-Id": "guest:00000000-0000-4000-8000-000000000001"
    }


def _session_rpc_payload():
    tables = _tables()
    exercise = tables["exercise_bank_exercises"][0]
    states = {row["question_id"]: row for row in tables["user_exercise_bank_question_state"]}
    examples = [row for row in tables["exercise_bank_questions"] if row.get("is_example")]
    questions = []
    for question in tables["exercise_bank_questions"][:5]:
        questions.append({
            **question,
            "exercise_id": exercise["id"],
            "exercise_type": exercise["exercise_type"],
            "display_type": exercise["display_type"],
            "display_type_th": exercise["display_type_th"],
            "prompt": exercise["prompt"],
            "prompt_th": exercise["prompt_th"],
            "keywords": exercise["keywords"],
            "state": states.get(question["id"]),
            "examples": examples,
        })
    return {
        "topic": _topic(),
        "progress": {
            "total_questions": 6,
            "total_sets": 2,
            "mastered_questions": 5,
            "completed_sets": 1,
            "is_completed": False,
            "is_current_version_completed": False,
            "has_new_content": False,
            "active_set_number": 2,
            "active_set_position": 1,
            "active_view": "question",
            "last_advanced_set_number": 1,
            "first_completed_at": "2026-07-20T00:00:00Z",
            "completed_content_version": 1,
            "version_completed_at": "2026-07-20T00:00:00Z",
        },
        "sets": [
            {"set_number": 1, "question_count": 5, "attempted_questions": 5, "mastered_questions": 5, "is_complete": True},
            {"set_number": 2, "question_count": 1, "attempted_questions": 1, "mastered_questions": 0, "is_complete": False},
        ],
        "set_number": 1,
        "questions": questions,
    }


def test_topics_require_authentication(monkeypatch):
    client, _ = _client(monkeypatch)

    response = client.get("/api/exercise-bank-v2/topics")

    assert response.status_code == 401
    assert response.get_json() == {"error": "Authorization token required"}


def test_topics_reject_invalid_token(monkeypatch):
    client, _ = _client(monkeypatch, authenticated=False)

    response = client.get("/api/exercise-bank-v2/topics", headers=_headers())

    assert response.status_code == 401
    assert response.get_json() == {"error": "Invalid token"}


def test_topic_summaries_include_sets_and_user_progress(monkeypatch):
    client, _ = _client(monkeypatch)

    response = client.get("/api/exercise-bank-v2/topics", headers=_headers())

    assert response.status_code == 200
    topics = response.get_json()["topics"]
    assert len(topics) == 1
    assert topics[0]["id"] == 9
    assert topics[0]["progress"] == {
        "active_set_number": 2,
        "active_set_position": 1,
        "active_view": "question",
        "completed_content_version": 1,
        "completed_sets": 1,
        "first_completed_at": "2026-07-20T00:00:00Z",
        "has_new_content": False,
        "is_completed": False,
        "is_current_version_completed": False,
        "last_advanced_set_number": 1,
        "mastered_questions": 5,
        "total_questions": 6,
        "total_sets": 2,
        "version_completed_at": "2026-07-20T00:00:00Z",
    }


def test_topic_summaries_use_single_aggregate_rpc_when_available(monkeypatch):
    client, fake_supabase = _client(monkeypatch)
    expected = [{
        **_topic(),
        "progress": {"total_questions": 6, "active_set_number": 2},
    }]
    fake_supabase.rpc_payloads["get_exercise_bank_v2_topic_summaries"] = expected

    response = client.get("/api/exercise-bank-v2/topics", headers=_headers())

    assert response.status_code == 200
    assert response.get_json()["topics"] == expected
    assert fake_supabase.queries == []
    assert fake_supabase.rpc_calls == [(
        "get_exercise_bank_v2_topic_summaries",
        {"p_user_id": "user-123", "p_category": None, "p_featured_only": False},
    )]


def test_session_bootstrap_uses_one_rpc_and_returns_only_requested_set(monkeypatch):
    client, fake_supabase = _client(monkeypatch)
    fake_supabase.rpc_payloads["get_exercise_bank_v2_session"] = _session_rpc_payload()

    response = client.get(
        "/api/exercise-bank-v2/topics/9/session?set_number=1",
        headers=_headers(),
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["topic"]["resume"] == {
        "set_number": 2,
        "set_position": 1,
        "view": "question",
    }
    assert payload["set"]["set_number"] == 1
    assert len(payload["set"]["questions"]) == 5
    assert payload["set"]["questions"][0]["content_th"]["text"].endswith("คำถามที่ 1 _____")
    assert fake_supabase.queries == []
    assert fake_supabase.rpc_calls == [(
        "get_exercise_bank_v2_session",
        {"p_user_id": "user-123", "p_topic_id": 9, "p_set_number": 1},
    )]


def test_guest_can_open_featured_topic_session_without_user_progress(monkeypatch):
    client, fake_supabase = _client(monkeypatch)

    response = client.get(
        "/api/exercise-bank-v2/topics/9/session?set_number=1",
        headers=_guest_headers(),
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["topic"]["is_featured"] is True
    assert len(payload["set"]["questions"]) == 5
    assert payload["set"]["questions"][0]["progress"]["attempt_count"] == 0
    assert payload["set"]["questions"][0]["progress"]["latest_user_answer"] is None
    assert fake_supabase.rpc_calls == []
    assert all(
        table_name not in {
            "user_exercise_bank_question_state",
            "user_exercise_bank_topic_progress",
        }
        for table_name, _query in fake_supabase.queries
    )


def test_topic_session_requires_account_or_guest_identity(monkeypatch):
    client, _ = _client(monkeypatch)

    response = client.get("/api/exercise-bank-v2/topics/9/session?set_number=1")

    assert response.status_code == 401
    assert response.get_json() == {"error": "Guest identity required"}


def test_guest_cannot_open_non_featured_topic_session(monkeypatch):
    client, fake_supabase = _client(monkeypatch)
    fake_supabase.table_rows["exercise_bank_topics"][0]["is_featured"] = False
    monkeypatch.setattr(module, "_guest_can_access_topic", lambda _topic: False)

    response = client.get(
        "/api/exercise-bank-v2/topics/9/session?set_number=1",
        headers=_guest_headers(),
    )

    assert response.status_code == 404
    assert response.get_json() == {"error": "Exercise topic not found"}


def test_guest_member_can_open_non_featured_topic_session(monkeypatch):
    client, fake_supabase = _client(monkeypatch)
    fake_supabase.table_rows["exercise_bank_topics"][0]["is_featured"] = False
    monkeypatch.setattr(module, "_guest_can_access_topic", lambda _topic: True)

    response = client.get(
        "/api/exercise-bank-v2/topics/9/session?set_number=1",
        headers=_guest_headers(),
    )

    assert response.status_code == 200
    assert len(response.get_json()["set"]["questions"]) == 5


def test_thai_language_localizes_topic_exercise_and_question(monkeypatch):
    client, _ = _client(monkeypatch)

    response = client.get(
        "/api/exercise-bank-v2/topics/9/sets/1?lang=th", headers=_headers()
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["topic"]["topic"] == "คำกริยา: am, are, is"
    assert payload["topic"]["display_title"] == "ไพลินหิว"
    question = payload["set"]["questions"][0]
    assert question["exercise"]["display_type"] == "🧩 เติมคำในช่องว่าง"
    assert question["exercise"]["display_type_en"] == "Fill in the blank"
    assert question["exercise"]["prompt"] == "เติมคำในช่องว่าง"
    assert question["content"]["text"] == "Question 1 _____\nคำถามที่ 1 _____"
    assert question["exercise"]["examples"][0]["content"] == {
        "text": "Example _____\nตัวอย่าง _____",
        "example_answer": "example answer",
    }


def test_topic_detail_returns_set_summaries_and_resume_target(monkeypatch):
    client, _ = _client(monkeypatch)

    response = client.get("/api/exercise-bank-v2/topics/9", headers=_headers())

    assert response.status_code == 200
    topic = response.get_json()["topic"]
    assert topic["next_incomplete_set"] == 2
    assert topic["resume"] == {
        "set_number": 2,
        "set_position": 1,
        "view": "question",
    }
    assert topic["sets"] == [
        {
            "attempted_questions": 5,
            "is_complete": True,
            "mastered_questions": 5,
            "question_count": 5,
            "set_number": 1,
        },
        {
            "attempted_questions": 1,
            "is_complete": False,
            "mastered_questions": 0,
            "question_count": 1,
            "set_number": 2,
        },
    ]


def test_mastery_does_not_complete_a_set_without_advance(monkeypatch):
    client, fake_supabase = _client(monkeypatch)
    progress = fake_supabase.table_rows["user_exercise_bank_topic_progress"][0]
    progress.update(
        {
            "active_set_number": 1,
            "active_set_position": 4,
            "active_view": "question",
            "last_advanced_set_number": 0,
        }
    )

    response = client.get("/api/exercise-bank-v2/topics/9", headers=_headers())

    assert response.status_code == 200
    topic = response.get_json()["topic"]
    assert topic["next_incomplete_set"] == 1
    assert topic["resume"] == {
        "set_number": 1,
        "set_position": 4,
        "view": "question",
    }
    assert topic["sets"][0]["mastered_questions"] == 5
    assert topic["sets"][0]["is_complete"] is False


def test_cursor_is_persisted_separately_from_answers(monkeypatch):
    client, fake_supabase = _client(monkeypatch)

    response = client.post(
        "/api/exercise-bank-v2/topics/9/cursor",
        headers=_headers(),
        json={"set_number": 2, "set_position": 1, "view": "results"},
    )

    assert response.status_code == 200
    assert fake_supabase.rpc_calls == [
        (
            "save_exercise_bank_v2_cursor",
            {
                "p_user_id": "user-123",
                "p_topic_id": 9,
                "p_set_number": 2,
                "p_set_position": 1,
                "p_view": "results",
            },
        )
    ]


def test_set_is_completed_only_by_explicit_advance(monkeypatch):
    client, fake_supabase = _client(monkeypatch)

    response = client.post(
        "/api/exercise-bank-v2/topics/9/sets/2/advance",
        headers=_headers(),
    )

    assert response.status_code == 200
    assert fake_supabase.rpc_calls == [
        (
            "advance_exercise_bank_v2_set",
            {
                "p_user_id": "user-123",
                "p_topic_id": 9,
                "p_set_number": 2,
            },
        )
    ]


def test_set_returns_five_sanitized_questions(monkeypatch):
    client, _ = _client(monkeypatch)

    response = client.get(
        "/api/exercise-bank-v2/topics/9/sets/1", headers=_headers()
    )

    assert response.status_code == 200
    payload = response.get_json()
    questions = payload["set"]["questions"]
    assert len(questions) == 5
    assert [question["set_position"] for question in questions] == [1, 2, 3, 4, 5]
    assert questions[0]["content"] == {
        "text": "Question 1 _____",
        "blanks": [{"id": "b1", "min_len": 5}],
    }
    assert questions[1]["content"] == {
        "text": "Choose one",
        "options": [
            {"label": "A", "text": "Safe"},
            {"label": "B", "text": "Also safe"},
        ],
    }
    assert questions[0]["exercise"]["examples"] == [
        {
            "id": 700,
            "content": {
                "text": "Example _____",
                "example_answer": "example answer",
            },
            "content_en": {
                "text": "Example _____",
                "example_answer": "example answer",
            },
            "content_th": {"text": "Example _____\nตัวอย่าง _____"},
        }
    ]
    assert questions[0]["content_en"] == questions[0]["content"]
    assert questions[0]["content_th"] == {
        "text": "Question 1 _____\nคำถามที่ 1 _____"
    }
    assert questions[0]["exercise"]["display_type_th"] == "🧩 เติมคำในช่องว่าง"
    assert questions[0]["exercise"]["prompt_th"] == "เติมคำในช่องว่าง"
    assert questions[0]["progress"]["latest_user_answer"] == "secret"
    assert questions[0]["progress"]["latest_is_correct"] is True
    assert questions[0]["progress"]["review_answer"] == "Question 1 secret."
    serialized = response.get_data(as_text=True).lower()
    for secret_key in (
        "accepted_answers",
        "raw_answers",
        "correct_option",
        '"is_correct":',
        "nested secret",
        "review_answer_meta",
    ):
        assert secret_key not in serialized


def test_set_not_found_does_not_leak_other_questions(monkeypatch):
    client, _ = _client(monkeypatch)

    response = client.get(
        "/api/exercise-bank-v2/topics/9/sets/3", headers=_headers()
    )

    assert response.status_code == 404
    assert response.get_json() == {"error": "Exercise set not found"}


def test_exact_fill_blank_is_graded_deterministically_and_persisted(monkeypatch):
    client, fake_supabase = _client(monkeypatch)

    response = client.post(
        "/api/exercise-bank-v2/questions/601/answer",
        headers=_headers(),
        json={"user_answer": "secret"},
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["correct"] is True
    assert payload["grading_method"] == "deterministic"
    assert payload["review_answer"] == "Question 1 secret."
    assert payload["progress"]["attempt_count"] == 1
    assert fake_supabase.rpc_calls == [
        (
            "record_exercise_bank_v2_attempt",
            {
                "p_user_id": "user-123",
                "p_question_id": 601,
                "p_user_answer": "secret",
                "p_is_correct": True,
                "p_grading_method": "deterministic",
                "p_ai_score": None,
                "p_ai_feedback_en": None,
                "p_ai_feedback_th": None,
                "p_ai_model": None,
            },
        )
    ]


def test_guest_answer_is_graded_for_featured_topic_without_persisting(monkeypatch):
    client, fake_supabase = _client(monkeypatch)

    response = client.post(
        "/api/exercise-bank-v2/questions/601/answer",
        headers=_guest_headers(),
        json={"user_answer": "secret"},
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["correct"] is True
    assert payload["progress"] == {}
    assert fake_supabase.rpc_calls == []


def test_guest_cannot_submit_answer_for_non_featured_topic(monkeypatch):
    client, fake_supabase = _client(monkeypatch)
    fake_supabase.table_rows["exercise_bank_topics"][0]["is_featured"] = False
    monkeypatch.setattr(module, "_guest_can_access_topic", lambda _topic: False)

    response = client.post(
        "/api/exercise-bank-v2/questions/601/answer",
        headers=_guest_headers(),
        json={"user_answer": "secret"},
    )

    assert response.status_code == 404
    assert response.get_json() == {"error": "Exercise question not found"}
    assert fake_supabase.rpc_calls == []


def test_multiple_choice_is_graded_without_ai(monkeypatch):
    client, fake_supabase = _client(monkeypatch)
    fake_supabase.table_rows["exercise_bank_exercises"][0]["exercise_type"] = (
        "multiple_choice"
    )

    response = client.post(
        "/api/exercise-bank-v2/questions/602/answer",
        headers=_headers(),
        json={"user_answer": {"label": "b"}},
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["correct"] is False
    assert payload["grading_method"] == "deterministic"
    assert fake_supabase.rpc_calls[0][1]["p_is_correct"] is False


def test_non_exact_fill_blank_hides_ai_answer_and_asks_a_question(monkeypatch):
    client, fake_supabase = _client(monkeypatch)
    captured = {}

    def fake_evaluate(**kwargs):
        captured.update(kwargs)
        return {
            "correct": False,
            "score": 0.25,
            "feedback_en": "The learner should use secret here.",
            "feedback_th": "ควรใช้ secret",
        }

    monkeypatch.setattr(
        module,
        "evaluate_with_gpt",
        fake_evaluate,
    )

    response = client.post(
        "/api/exercise-bank-v2/questions/601/answer",
        headers=_headers(),
        json={"user_answer": "different"},
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["correct"] is False
    assert payload["grading_method"] == "ai"
    assert "secret" not in payload["feedback_en"].lower()
    assert "secret" not in payload["feedback_th"].lower()
    assert payload["feedback_en"].endswith("?")
    assert payload["feedback_th"].endswith("?")
    rpc_params = fake_supabase.rpc_calls[0][1]
    assert rpc_params["p_grading_method"] == "ai"
    assert rpc_params["p_ai_score"] == 0.25
    assert rpc_params["p_ai_model"] == "gpt-6-luna"
    assert captured["instruction"] == "Complete the sentence"
    assert captured["question"] == "Question 1 _____"
    assert captured["review_answer"] == "Question 1 secret."


def test_correct_or_incorrect_question_requires_correct_judgment(monkeypatch):
    client, fake_supabase = _client(monkeypatch)
    fake_supabase.table_rows["exercise_bank_exercises"][0]["exercise_type"] = (
        "sentence_transform"
    )
    fake_supabase.table_rows["exercise_bank_questions"][0]["content"] = {
        "stem": "How come didn't she answer?",
        "is_correct": False,
        "accepted_answers": ["how come she didnt answer"],
    }

    response = client.post(
        "/api/exercise-bank-v2/questions/601/answer",
        headers=_headers(),
        json={
            "user_answer": {
                "marked_as_correct": False,
                "rewrite": "how come she didnt answer",
            }
        },
    )

    assert response.status_code == 200
    assert response.get_json()["correct"] is True
    assert response.get_json()["grading_method"] == "deterministic"


def test_correct_or_incorrect_question_rejects_unchanged_rewrite(monkeypatch):
    client, fake_supabase = _client(monkeypatch)
    fake_supabase.table_rows["exercise_bank_exercises"][0]["exercise_type"] = (
        "sentence_transform"
    )
    fake_supabase.table_rows["exercise_bank_questions"][0]["content"] = {
        "stem": "They just have broken up.",
        "is_correct": False,
        "accepted_answers": ["They just have broken up."],
        "review_answer": "They have just broken up.",
    }

    def false_positive_ai(**kwargs):
        assert kwargs["original_marked_incorrect"] is True
        return {
            "correct": True,
            "score": 1.0,
            "feedback_en": "Nice work!",
            "feedback_th": "ทำได้ดี!",
        }

    monkeypatch.setattr(module, "evaluate_with_gpt", false_positive_ai)
    response = client.post(
        "/api/exercise-bank-v2/questions/601/answer",
        headers=_headers(),
        json={
            "user_answer": {
                "marked_as_correct": False,
                "rewrite": "They just have broken up.",
            }
        },
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["correct"] is False
    assert payload["score"] == 0.0
    assert payload["grading_method"] == "ai"
    assert "unchanged" in payload["feedback_en"].lower()


def test_correct_incorrect_question_requests_rewrite_before_recording_attempt(monkeypatch):
    client, fake_supabase = _client(monkeypatch)
    fake_supabase.table_rows["exercise_bank_exercises"][0]["exercise_type"] = (
        "sentence_transform"
    )
    fake_supabase.table_rows["exercise_bank_questions"][0]["content"] = {
        "stem": "How come didn't she answer?",
        "is_correct": False,
        "accepted_answers": ["how come she didnt answer"],
    }

    response = client.post(
        "/api/exercise-bank-v2/questions/601/answer",
        headers=_headers(),
        json={
            "user_answer": {
                "marked_as_correct": False,
                "rewrite": "",
            }
        },
    )

    assert response.status_code == 200
    assert response.get_json()["requires_rewrite"] is True
    assert response.get_json()["correct"] is False
    assert response.get_json()["review_answer"] == ""
    assert fake_supabase.rpc_calls == []


def test_ai_failure_does_not_persist_attempt(monkeypatch):
    client, fake_supabase = _client(monkeypatch)

    def fail_ai(**_kwargs):
        raise RuntimeError("AI unavailable")

    monkeypatch.setattr(module, "evaluate_with_gpt", fail_ai)

    response = client.post(
        "/api/exercise-bank-v2/questions/601/answer",
        headers=_headers(),
        json={"user_answer": "different"},
    )

    assert response.status_code == 502
    assert response.get_json() == {"error": "Unable to grade this answer right now"}
    assert fake_supabase.rpc_calls == []


def test_answer_submission_rejects_missing_answer(monkeypatch):
    client, fake_supabase = _client(monkeypatch)

    response = client.post(
        "/api/exercise-bank-v2/questions/601/answer",
        headers=_headers(),
        json={},
    )

    assert response.status_code == 400
    assert response.get_json() == {"error": "user_answer is required"}
    assert fake_supabase.rpc_calls == []
