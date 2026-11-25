import json
import os
import re
from typing import Any, Dict, Optional, Tuple

from flask import Blueprint, jsonify, request

from app.revenuecat_membership import is_guest_revenuecat_app_user_id
from app.openai_models import DEFAULT_TEXT_MODEL, completion_parameters
from openai import OpenAI

from app.supabase_client import supabase

bp = Blueprint("ai_evaluate", __name__)
client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
GRADING_MODEL = DEFAULT_TEXT_MODEL


CONTRACTIONS_MAP = {
    "i'm": "i am",
    "you're": "you are",
    "he's": "he is",
    "she's": "she is",
    "it's": "it is",
    "we're": "we are",
    "they're": "they are",
    "i've": "i have",
    "you've": "you have",
    "we've": "we have",
    "they've": "they have",
    "i'd": "i would",
    "you'd": "you would",
    "he'd": "he would",
    "she'd": "she would",
    "we'd": "we would",
    "they'd": "they would",
    "i'll": "i will",
    "you'll": "you will",
    "he'll": "he will",
    "she'll": "she will",
    "we'll": "we will",
    "they'll": "they will",
    "that's": "that is",
    "there's": "there is",
    "who's": "who is",
    "what's": "what is",
    "where's": "where is",
    "when's": "when is",
    "won't": "will not",
    "can't": "cannot",
    "shan't": "shall not",
    "don't": "do not",
    "doesn't": "does not",
    "didn't": "did not",
    "shouldn't": "should not",
    "wouldn't": "would not",
    "couldn't": "could not",
    "isn't": "is not",
    "aren't": "are not",
    "wasn't": "was not",
    "weren't": "were not",
    "hasn't": "has not",
    "haven't": "have not",
    "hadn't": "had not",
    "mustn't": "must not",
    "mightn't": "might not",
}


SYSTEM_PROMPTS = {
    "fill_blank": (
        "You are grading a fill-in-the-blank grammar question for an English learner. "
        "Address the learner directly using 'you' and 'your'. "
        "Accept contractions and equivalent grammatical forms. "
        "Allow minor spelling or plural variations if they are grammatically valid. "
        "Do not reveal the expected word or answer in feedback. "
        "Always respond with strict JSON containing keys: correct (bool), score (0-1 float), "
        "feedback_en (English), feedback_th (Thai)."
    ),
    "sentence_transform": (
        "You are grading a sentence transformation exercise. "
        "Address the learner directly using 'you' and 'your'. "
        "Mark correct when the sentence meets the required meaning and grammar, even if reworded. "
        "Treat contractions and their full forms as equivalent. Do not mark an answer incorrect "
        "only because an apostrophe or terminal punctuation mark is missing. "
        "Do not penalize harmless extra words or rephrasing. "
        "Do not reveal the expected word or corrected sentence in feedback. "
        "Respond only with JSON keys: correct (bool), score (0-1 float), feedback_en, feedback_th."
    ),
    "open": (
        "You are grading a short open-ended response. "
        "Address the learner directly using 'you' and 'your'. "
        "Evaluate grammar, fluency, and relevance to the prompt. "
        "Provide a score between 0 and 1 and give concise bilingual feedback. "
        "Do not reveal the expected word or model answer in feedback. "
        "Respond strictly with JSON keys: correct (bool), score (0-1 float), feedback_en, feedback_th."
    ),
}


def _parse_ai_json(raw_text: str) -> Optional[Dict[str, Any]]:
    """Attempt to parse the AI response as JSON, falling back to substring parsing."""
    if not raw_text:
        return None

    try:
        return json.loads(raw_text)
    except json.JSONDecodeError:
        pass

    start = raw_text.find("{")
    end = raw_text.rfind("}")
    if start != -1 and end != -1 and end >= start:
        snippet = raw_text[start : end + 1]
        try:
            return json.loads(snippet)
        except json.JSONDecodeError:
            return None
    return None


def _value_to_string(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value).strip()


def _normalize_for_contains(text: str) -> str:
    text = text.lower().replace("’", "'")
    text = re.sub(r"[^\w\s]", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _normalize_for_answer_match(text: str, *, keep_apostrophes: bool = True) -> str:
    text = text.lower().replace("’", "'")
    if not keep_apostrophes:
        text = text.replace("'", "")
    allowed_punctuation = "'" if keep_apostrophes else ""
    text = re.sub(rf"[^\w\s{re.escape(allowed_punctuation)}]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _expand_contractions(text: str) -> str:
    lowered = text.lower().replace("’", "'")
    for contraction, expansion in CONTRACTIONS_MAP.items():
        pattern = rf"\b{re.escape(contraction)}\b"
        lowered = re.sub(pattern, expansion, lowered)
    lowered = re.sub(r"\s+", " ", lowered)
    return lowered.strip()


def contractions_equivalent(user_answer: str, correct_answer: str) -> bool:
    if not user_answer or not correct_answer:
        return False
    expanded_user = _expand_contractions(user_answer)
    expanded_correct = _expand_contractions(correct_answer)
    if not expanded_user or not expanded_correct:
        return False
    return expanded_user == expanded_correct


def answer_match_kind(user_answer: str, correct_answer: str) -> str | None:
    """Classify safe deterministic matches against a canonical display answer."""
    if not user_answer or not correct_answer:
        return None

    normalized_user = _normalize_for_answer_match(user_answer)
    normalized_correct = _normalize_for_answer_match(correct_answer)
    if normalized_user and normalized_user == normalized_correct:
        return "canonical"

    without_apostrophes_user = _normalize_for_answer_match(
        user_answer, keep_apostrophes=False
    )
    without_apostrophes_correct = _normalize_for_answer_match(
        correct_answer, keep_apostrophes=False
    )
    if (
        "'" in normalized_correct
        and "'" not in normalized_user
        and without_apostrophes_user
        and without_apostrophes_user == without_apostrophes_correct
    ):
        return "missing_apostrophe"

    if contractions_equivalent(user_answer, correct_answer):
        return "expanded_contraction"
    return None


def _fill_blank_answer_match_kind(
    user_answer: str,
    correct_answer: str,
    accepted_answers_v2: Any = None,
) -> str | None:
    """Match complete blank values against authored alternatives without substrings."""
    groups: list[list[str]] = []
    if isinstance(accepted_answers_v2, list):
        for raw_group in accepted_answers_v2:
            if isinstance(raw_group, list):
                group = [
                    _value_to_string(value)
                    for value in raw_group
                    if _value_to_string(value)
                ]
            else:
                serialized = _value_to_string(raw_group)
                group = [serialized] if serialized else []
            if group:
                groups.append(group)

    if not groups:
        raw_groups = [part.strip() for part in correct_answer.split(";")]
        groups = [
            [candidate.strip() for candidate in re.split(r"\s*[|,]\s*", raw) if candidate.strip()]
            for raw in raw_groups
            if raw
        ]

    submitted = [part.strip() for part in user_answer.split(";")]
    if not groups or len(submitted) != len(groups) or any(not value for value in submitted):
        return None

    match_kinds: list[str] = []
    for value, alternatives in zip(submitted, groups):
        match = next(
            (kind for expected in alternatives if (kind := answer_match_kind(value, expected))),
            None,
        )
        if not match:
            return None
        match_kinds.append(match)

    if "missing_apostrophe" in match_kinds:
        return "missing_apostrophe"
    if "expanded_contraction" in match_kinds:
        return "expanded_contraction"
    return "canonical"


def get_prompt_for_type(
    exercise_type: str,
    question: str,
    user_answer: str,
    correct_answer: str,
    *,
    instruction: str = "",
    review_answer: str = "",
    original_marked_incorrect: bool = False,
) -> Tuple[str, str]:
    base_prompt = SYSTEM_PROMPTS[exercise_type]
    instruction_block = (
        f"Exercise instruction: {instruction}\n" if instruction else ""
    )
    question_block = f"Question or sentence: {question}\n" if question else ""
    accepted_line = (
        f"Accepted answer forms (internal reference): {correct_answer}\n"
        if correct_answer
        else ""
    )
    review_line = (
        f"Complete model answer (internal reference): {review_answer}\n"
        if review_answer
        else ""
    )
    authored_judgment_line = (
        "The source sentence is authored as incorrect. If the learner copies it "
        "without changing it, the answer must be graded incorrect.\n"
        if original_marked_incorrect
        else ""
    )
    user_prompt = (
        f"{instruction_block}"
        f"{question_block}"
        f"{accepted_line}"
        f"{review_line}"
        f"{authored_judgment_line}"
        f"Learner answer: {user_answer}\n"
        "Grade against the exercise instruction and question, including meaning and grammar. "
        "For feedback_en and feedback_th, use very simple, everyday language that an English learner can understand. "
        "If incorrect, give one short question that helps the learner find the most useful change. "
        "You may quote the learner's incorrect word, but never name its replacement or any other answer word. "
        "End incorrect feedback with a question mark. Do not list other errors or use grammar jargon. "
        "Avoid formal phrases such as 'convey the intended meaning' and 'overall structure'. "
        "Keep English feedback to about 20 words or fewer and Thai feedback similarly brief. "
        "If correct, give only a short positive sentence. "
        "Respond with JSON only."
    )
    return base_prompt, user_prompt


def evaluate_with_gpt(
    exercise_type: str,
    question: str,
    user_answer: str,
    correct_answer: str,
    *,
    instruction: str = "",
    review_answer: str = "",
    original_marked_incorrect: bool = False,
) -> Dict[str, Any]:
    system_prompt, user_prompt = get_prompt_for_type(
        exercise_type,
        question,
        user_answer,
        correct_answer,
        instruction=instruction,
        review_answer=review_answer,
        original_marked_incorrect=original_marked_incorrect,
    )
    completion = client.chat.completions.create(
        model=GRADING_MODEL,
        **completion_parameters(GRADING_MODEL, temperature=0.2, max_tokens=180),
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    )

    ai_message = ""
    try:
        choice = completion.choices[0]
        message_content = getattr(choice.message, "content", "")
        if isinstance(message_content, list):
            ai_message = "".join(
                part.get("text", "") if isinstance(part, dict) else str(part)
                for part in message_content
            )
        else:
            ai_message = message_content or ""
    except (AttributeError, IndexError, TypeError):
        ai_message = ""

    parsed = _parse_ai_json(ai_message)
    if not parsed:
        raise ValueError("AI returned an unreadable result")

    return parsed


def _personalize_feedback(text: str) -> str:
    if not text:
        return ""
    replacements = [
        (r"\bthe learner's\b", "your"),
        (r"\bthe learner\b", "you"),
        (r"\bthe student\b", "you"),
        (r"\bthe student's\b", "your"),
    ]
    sanitized = text
    for pattern, repl in replacements:
        sanitized = re.sub(pattern, repl, sanitized, flags=re.IGNORECASE)
    sanitized = re.sub(r"(?i)suggested answer:?[^.\n]*", "", sanitized)
    return " ".join(sanitized.split())


def _collect_answer_phrases(value: Any, phrases: set) -> None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            phrases.add(stripped)
    elif isinstance(value, dict):
        for nested in value.values():
            _collect_answer_phrases(nested, phrases)
    elif isinstance(value, list):
        for nested in value:
            _collect_answer_phrases(nested, phrases)


def _extract_answer_phrases(raw_correct: str) -> Tuple[str, ...]:
    phrases: set = set()
    if not raw_correct:
        return tuple()

    stripped = raw_correct.strip()
    if stripped:
        phrases.add(stripped)

    parsed = None
    try:
        parsed = json.loads(raw_correct)
    except Exception:
        parsed = None

    if parsed is not None:
        _collect_answer_phrases(parsed, phrases)

    return tuple(sorted(phrases, key=len, reverse=True))


def _remove_correct_answer(text: str, correct_answer_raw: str) -> str:
    if not text:
        return ""
    sanitized = text
    phrases = _extract_answer_phrases(correct_answer_raw)
    for phrase in phrases:
        if not phrase:
            continue
        word_tokens = re.findall(r"[A-Za-zÀ-ÖØ-öø-ÿ']+", phrase)
        if len(word_tokens) == 1 and len(word_tokens[0].strip("'")) < 4:
            continue
        pattern = rf"(?<!\w){re.escape(phrase)}(?!\w)"
        sanitized = re.sub(pattern, "", sanitized, flags=re.IGNORECASE)
    sanitized = re.sub(r"\s+['\"`]{2,}\s*", " ", sanitized)
    sanitized = re.sub(r"\s+", " ", sanitized).strip()
    return sanitized


def _safe_retry_feedback(
    feedback: str,
    user_answer: str,
    correct_answer: str,
    *,
    review_answer: str = "",
    language: str = "en",
) -> str:
    """Keep incorrect feedback as a question without leaking a missing answer word."""
    text = _personalize_feedback(feedback) if language == "en" else _value_to_string(feedback)
    user_words = set(re.findall(r"[a-zà-öø-ÿ]+", user_answer.casefold()))
    expected_words = set()
    single_word_answers = set()
    full_answers = []
    for reference in (correct_answer, review_answer):
        for phrase in _extract_answer_phrases(reference):
            words = re.findall(r"[a-zà-öø-ÿ]+", phrase.casefold())
            expected_words.update(words)
            if len(words) == 1:
                single_word_answers.add(words[0])
            elif len(words) >= 3:
                full_answers.append(_normalize_for_contains(phrase))
    missing_words = expected_words - user_words
    generic_words = {"answer", "question", "sentence", "word", "words"}
    normalized_feedback = _normalize_for_contains(text)
    revealed = any(
        re.search(rf"(?<!\w){re.escape(word)}(?!\w)", text, flags=re.IGNORECASE)
        for word in missing_words
        if word in single_word_answers or (word not in generic_words and len(word) >= 4)
    ) or any(answer and answer in normalized_feedback for answer in full_answers)
    too_long = len(text.split()) > 25 if language == "en" else len(text) > 140
    if text and text.endswith(("?", "？")) and not revealed and not too_long:
        return text

    learner_words = re.findall(r"[A-Za-zÀ-ÖØ-öø-ÿ]+(?:['’][A-Za-z]+)?", user_answer)
    focus = next(
        (
            word for word in learner_words
            if len(word) >= 4
            and word.casefold().replace("’", "'") not in CONTRACTIONS_MAP
            and word.casefold() not in expected_words
        ),
        None,
    )
    if language == "th":
        return (
            f"คำว่า “{focus}” ควรเปลี่ยนเป็นคำไหนให้ตรงกับโจทย์?"
            if focus else "ควรเปลี่ยนอะไรเพื่อให้คำตอบตรงกับโจทย์?"
        )
    return (
        f"What word could replace '{focus}' to better match the question?"
        if focus else "What could you change to better match the question?"
    )


@bp.route("/api/evaluate_answer", methods=["POST"])
def evaluate_answer():
    """
    Evaluate a learner's exercise answer with GPT and persist the AI assessment.
    """
    payload = request.get_json(silent=True) or {}

    required_fields = [
        "user_id",
        "exercise_type",
        "user_answer",
        "correct_answer",
        "source_type",
    ]
    missing = [field for field in required_fields if field not in payload]
    if missing:
        return jsonify({"error": f"Missing required fields: {', '.join(missing)}"}), 400

    exercise_type = payload.get("exercise_type")
    if exercise_type not in {"fill_blank", "open", "sentence_transform"}:
        return jsonify({"error": "Invalid exercise_type"}), 400

    source_type = payload.get("source_type")
    if source_type not in {"bank", "practice"}:
        return jsonify({"error": "Invalid source_type"}), 400

    exercise_bank_id = payload.get("exercise_bank_id")
    practice_exercise_id = payload.get("practice_exercise_id")

    if source_type == "bank":
        if exercise_bank_id is None:
            return jsonify({"error": "exercise_bank_id is required for bank source"}), 400
        practice_exercise_id = None
    else:
        if practice_exercise_id is None:
            return jsonify({"error": "practice_exercise_id is required for practice source"}), 400
        exercise_bank_id = None

    user_id = str(payload.get("user_id", "")).strip()
    if not user_id:
        return jsonify({"error": "user_id cannot be empty"}), 400
    is_guest_user = is_guest_revenuecat_app_user_id(user_id)
    if is_guest_user:
        guest_header_user_id = (
            request.headers.get("X-Guest-RevenueCat-User-Id") or ""
        ).strip()
        if guest_header_user_id != user_id:
            return jsonify({"error": "Invalid guest identity"}), 401

    user_answer_raw = _value_to_string(payload.get("user_answer"))
    if not user_answer_raw:
        return jsonify({"error": "user_answer cannot be empty"}), 400

    correct_answer_value = payload.get("correct_answer")
    correct_answer_raw = _value_to_string(correct_answer_value)
    if exercise_type in {"fill_blank", "sentence_transform"} and not correct_answer_raw:
        return jsonify({"error": "correct_answer cannot be empty for this exercise"}), 400

    question_text = (
        payload.get("question")
        or payload.get("question_prompt")
        or payload.get("question_text")
        or ""
    )
    instruction_text = _value_to_string(payload.get("exercise_instruction"))

    normalized_user = _normalize_for_contains(user_answer_raw)
    normalized_correct = _normalize_for_contains(correct_answer_raw)
    normalized_question = _normalize_for_contains(_value_to_string(question_text))
    original_marked_incorrect = (
        exercise_type == "sentence_transform"
        and payload.get("original_marked_incorrect") is True
    )
    unchanged_incorrect_source = bool(
        original_marked_incorrect
        and normalized_user
        and normalized_user == normalized_question
    )

    used_contains = False
    used_contractions = False
    used_gpt = False

    result_payload: Dict[str, Any] = {}
    ai_model_used = GRADING_MODEL

    match_kind = None
    if exercise_type == "sentence_transform":
        match_kind = answer_match_kind(user_answer_raw, correct_answer_raw)
    elif exercise_type == "fill_blank":
        match_kind = _fill_blank_answer_match_kind(
            user_answer_raw,
            correct_answer_raw,
            payload.get("accepted_answers_v2"),
        )

    if match_kind and not unchanged_incorrect_source:
        used_contractions = match_kind in {"expanded_contraction", "missing_apostrophe"}
        is_missing_apostrophe = match_kind == "missing_apostrophe"
        result_payload = {
            "correct": True,
            "score": 1.0,
            "feedback_en": (
                "Correct! Just remember the apostrophe."
                if is_missing_apostrophe
                else "Nice work!"
            ),
            "feedback_th": (
                "ถูกต้อง! อย่าลืมใส่เครื่องหมายอะพอสทรอฟี"
                if is_missing_apostrophe
                else "ทำได้ดี!"
            ),
            "advisory": is_missing_apostrophe,
        }
        ai_model_used = f"rule:{match_kind}"
    elif (
        not unchanged_incorrect_source
        and exercise_type == "open"
        and normalized_user
        and normalized_correct
        and normalized_correct in normalized_user
    ):
        used_contains = True
        result_payload = {
            "correct": True,
            "score": 1.0,
            "feedback_en": "Great job! Your answer matches the expected solution.",
            "feedback_th": "เยี่ยมมาก! คำตอบของคุณตรงกับที่คาดไว้",
        }
        ai_model_used = "rule:contains"
    elif (
        not unchanged_incorrect_source
        and exercise_type == "open"
        and contractions_equivalent(user_answer_raw, correct_answer_raw)
    ):
        used_contractions = True
        result_payload = {
            "correct": True,
            "score": 1.0,
            "feedback_en": "Nice work! Contraction and full form are equivalent here.",
            "feedback_th": "ทำได้ดี! รูปย่อและรูปเต็มมีความหมายเท่ากันในบริบทนี้",
        }
        ai_model_used = "rule:contraction"
    else:
        used_gpt = True
        try:
            parsed = evaluate_with_gpt(
                exercise_type=exercise_type,
                question=question_text,
                user_answer=user_answer_raw,
                correct_answer=correct_answer_raw,
                instruction=instruction_text,
                original_marked_incorrect=original_marked_incorrect,
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 500
        except Exception as exc:
            return jsonify({"error": f"Failed to contact AI service: {exc}"}), 500

        correct = bool(parsed.get("correct"))
        score_value = parsed.get("score")
        try:
            score_value = float(score_value)
        except (TypeError, ValueError):
            score_value = 1.0 if correct else 0.0
        score_value = max(0.0, min(1.0, score_value))

        result_payload = {
            "correct": correct,
            "score": score_value,
            "feedback_en": parsed.get("feedback_en") or "",
            "feedback_th": parsed.get("feedback_th") or "",
        }
        if unchanged_incorrect_source and correct:
            result_payload = {
                "correct": False,
                "score": 0.0,
                "feedback_en": "Your answer is unchanged. What part of the original sentence needs fixing?",
                "feedback_th": "คำตอบยังเหมือนประโยคเดิม ควรแก้ส่วนไหนของประโยค?",
            }

    correct_flag = bool(result_payload.get("correct"))
    score = result_payload.get("score")
    try:
        score = float(score)
    except (TypeError, ValueError):
        score = 1.0 if correct_flag else 0.0
    score = max(0.0, min(1.0, score))

    feedback_en = result_payload.get("feedback_en") or ""
    feedback_th = result_payload.get("feedback_th") or ""

    if correct_flag:
        feedback_en = _remove_correct_answer(_personalize_feedback(feedback_en), correct_answer_raw)
        feedback_th = _remove_correct_answer(feedback_th, correct_answer_raw)
    else:
        feedback_en = _safe_retry_feedback(feedback_en, user_answer_raw, correct_answer_raw)
        feedback_th = _safe_retry_feedback(feedback_th, user_answer_raw, correct_answer_raw, language="th")

    record = {
        "user_id": user_id,
        "exercise_type": exercise_type,
        "user_answer": user_answer_raw,
        "ai_correct": correct_flag,
        "ai_score": score,
        "ai_feedback_en": feedback_en,
        "ai_feedback_th": feedback_th,
        "ai_model": ai_model_used,
    }

    if exercise_bank_id is not None:
        record["exercise_bank_id"] = exercise_bank_id
        record["practice_exercise_id"] = None
    if practice_exercise_id is not None:
        record["practice_exercise_id"] = practice_exercise_id
        record["exercise_bank_id"] = None

    if not is_guest_user:
        try:
            supabase_response = (
                supabase.table("user_exercise_answers").upsert(record).execute()
            )
            if getattr(supabase_response, "error", None):
                return jsonify({"error": "Failed to store AI evaluation"}), 500
        except Exception as exc:
            return jsonify({"error": f"Supabase error: {exc}"}), 500

    result = {
        "correct": correct_flag,
        "score": score,
        "feedback_en": feedback_en,
        "feedback_th": feedback_th,
        "advisory": result_payload.get("advisory") is True,
    }

    return jsonify(result), 200
