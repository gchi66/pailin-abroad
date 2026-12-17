"""Five resumable vocabulary, grammar, and speaking questions."""

from datetime import datetime, time, timedelta, timezone
from collections import Counter
import json
import random
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import Blueprint, jsonify, request

from app.supabase_client import create_auth_client, supabase_admin
from app.config import Config
from app.exercise_bank_v2 import _grade_question, _review_answer, _sanitize_content, _sanitize_example_content
from app.speaking_coach import (
    ALLOWED_AUDIO_MIME_TYPES, MAX_AUDIO_BYTES, UNCLEAR_AUDIO_RETRY_LIMIT, _looks_like_wav,
    _prompt_audio_url, _reserve_speaking_coach_usage, _speaking_coach_limit_response, _is_admin_user,
)
from app.speaking_coach_evaluator import evaluate_speaking_attempt


daily_challenge = Blueprint("daily_challenge", __name__)
STAGES = ("Beginner", "Intermediate", "Advanced", "Expert")
ITEM_COUNT = 5
REPEAT_DAYS = 90
PROMPT_IMAGE_RE = re.compile(r"\[img:([^\]]+)\](?:[ \t]*ALT-TEXT:[ \t]*([^\r\n]*))?", re.IGNORECASE)
LESSON_IMAGE_MARKER = "/storage/v1/object/public/lesson-images/"


def _user_id():
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return None
    try:
        response = create_auth_client().auth.get_user(header[7:])
        return response.user.id if response.user else None
    except Exception:
        return None


def _zone(name):
    if not isinstance(name, str) or not name.strip():
        raise ValueError("An IANA timezone is required")
    try:
        return ZoneInfo(name), name
    except ZoneInfoNotFoundError as exc:
        raise ValueError("Invalid IANA timezone") from exc


def _level_stage(level):
    if not isinstance(level, int) or not 1 <= level <= 16:
        raise ValueError("Invalid current level")
    return STAGES[(level - 1) // 4]


def _today_and_deadline(zone):
    now = datetime.now(zone)
    deadline = datetime.combine(now.date() + timedelta(days=1), time.min, zone).astimezone(timezone.utc)
    return now.date(), deadline


def _maybe_data(query):
    """Supabase Python returns None when maybe_single finds no row."""
    response = query.maybe_single().execute()
    return response.data if response is not None else None


def _session_items(session_id):
    result = (supabase_admin.table("daily_challenge_items")
              .select("id,position,source_type,source_key,presentation,status,shown_at,"
                      "answered_at,answer_payload,is_correct")
              .eq("session_id", session_id).order("position").execute())
    return result.data or []


def _question(source_key):
    result = (supabase_admin.table("prepare_vocab_questions")
              .select("source_key,vocab_id,context_sentence_en,context_sentence_th,"
                      "options_th,correct_option,is_active")
              .eq("source_key", source_key).single().execute())
    return result.data or {}


def _lesson_image_url(value):
    """Use the active storage project for legacy lesson-image public URLs."""
    if not isinstance(value, str) or not value.strip():
        return None
    url = value.strip()
    marker_index = url.lower().find(LESSON_IMAGE_MARKER)
    if marker_index >= 0:
        path = url[marker_index + len(LESSON_IMAGE_MARKER):]
    elif url.lower().startswith("lesson-images/"):
        path = url[len("lesson-images/"):]
    elif url.startswith(("http://", "https://")):
        return url
    else:
        path = url.lstrip("/")
    path = path.split("?", 1)[0].split("#", 1)[0]
    if path and not re.search(r"\.[a-z0-9]+$", path, re.IGNORECASE):
        path += ".webp"
    return f"{Config.SUPABASE_URL.rstrip('/')}{LESSON_IMAGE_MARKER}{path}" if path else None


def _grammar_review_answer_th(presentation):
    """Use authored answer translations, never the untranslated question stem."""
    question = presentation.get("question") or {}
    translated = question.get("content_th") or {}
    if not isinstance(translated, dict):
        return None
    english = question.get("content") or {}
    localized = {**translated, "correct_option": english.get("correct_option")}
    answer = _review_answer(presentation["exercise"], {"content": localized})
    thai_lines = [line.strip() for line in answer.splitlines() if re.search(r"[\u0e00-\u0e7f]", line)]
    return "\n".join(thai_lines) or None


def _grammar_display(display):
    """Resolve lesson prompt image markers, including saved sessions from before this fix."""
    result = dict(display)
    content = result.get("content")
    if isinstance(content, dict) and content.get("image_url"):
        result["content"] = {**content, "image_url": _lesson_image_url(content["image_url"])}
    image_keys = []
    alt_text_by_key = {}
    for field in ("prompt", "prompt_th"):
        prompt = result.get(field)
        if not isinstance(prompt, str):
            continue
        for match in PROMPT_IMAGE_RE.finditer(prompt):
            key = match.group(1).strip()
            if key and key not in image_keys:
                image_keys.append(key)
            if key and match.group(2):
                alt_text_by_key[key] = match.group(2).strip()
        result[field] = PROMPT_IMAGE_RE.sub("", prompt).strip()

    existing = [
        {**image, "url": _lesson_image_url(image.get("url"))}
        for image in result.get("prompt_images") or [] if isinstance(image, dict)
    ]
    if existing:
        result["prompt_images"] = existing
    known = {image.get("image_key") for image in existing if isinstance(image, dict)}
    missing = [key for key in image_keys if key not in known]
    if missing:
        rows = (supabase_admin.table("lesson_images")
                .select("image_key,url").in_("image_key", missing).execute()).data or []
        urls = {row["image_key"]: row["url"] for row in rows if row.get("url")}
        result["prompt_images"] = [*existing, *(
            {"image_key": key, "url": _lesson_image_url(urls[key]), "alt_text": alt_text_by_key.get(key, "")}
            for key in missing if key in urls
        )]
    return result


def _grammar_item_display(item):
    display = dict(item["presentation"]["display"])
    # Older lesson snapshots used a generic title even for judgment questions.
    private_content = item["presentation"].get("question", {}).get("content") or {}
    if display.get("exercise_type") == "sentence_transform" and isinstance(private_content.get("is_correct"), bool):
        display["display_type"] = "CORRECT OR INCORRECT"
    content = dict(display.get("content") or {})
    # Older session snapshots omitted the media key on audio-only lesson items.
    if (item["source_type"] == "lesson_practice"
            and display.get("exercise_type") in ("fill_blank", "multiple_choice")
            and not content.get("audio_key")
            and not (content.get("text") or content.get("stem"))):
        exercise_id, index = item["source_key"].rsplit(":", 1)
        exercise = _maybe_data(supabase_admin.table("practice_exercises")
                               .select("items").eq("id", exercise_id))
        entries = (exercise or {}).get("items") or []
        if index.isdigit() and int(index) < len(entries):
            content["audio_key"] = entries[int(index)].get("audio_key")
    display["content"] = content
    return _grammar_display(display)


def _answered_correct_option(item):
    """Reveal a grammar choice only in the submitted answer response."""
    presentation = item["presentation"]
    if item["source_type"] == "prepare_vocab":
        return presentation.get("correct_option")
    if presentation.get("exercise", {}).get("exercise_type") == "multiple_choice":
        return (presentation.get("question", {}).get("content") or {}).get("correct_option")
    return None


def _current_item(session, items):
    item = next((row for row in items if row["status"] == "pending"), None)
    if item is None or session["status"] != "in_progress":
        return None
    if item.get("shown_at") is None:
        shown_at = datetime.now(timezone.utc).isoformat()
        result = (supabase_admin.table("daily_challenge_items")
                  .update({"shown_at": shown_at}).eq("id", item["id"])
                  .is_("shown_at", "null").execute())
        if result.data:
            item["shown_at"] = shown_at
    if item["source_type"] in ("exercise_bank", "lesson_practice"):
        return {"id": item["id"], "position": item["position"], "type": "grammar",
                **_grammar_item_display(item)}
    if item["source_type"] == "speaking_coach":
        state = item.get("answer_payload") or {}
        return {"id": item["id"], "position": item["position"], "type": "speaking",
                **item["presentation"]["display"],
                "instructional_attempt_number": state.get("instructional_attempt_number", 1),
                "unclear_audio_count": state.get("unclear_audio_count", 0),
                "last_evaluation": state.get("last_evaluation"),
                "previous_evaluation": {key: value for key, value in (state.get("previous_evaluation") or {}).items() if not key.startswith("_")} or None}
    question = _question(item["source_key"])
    if not question or not question.get("is_active"):
        raise ValueError("A challenge question is no longer available")
    vocab = (supabase_admin.table("prepare_vocab")
             .select("word_en,audio_lesson_external_id,audio_key")
             .eq("id", question["vocab_id"]).single().execute()).data
    return {
        "id": item["id"],
        "position": item["position"],
        "type": "vocab",
        "word_en": vocab["word_en"],
        "context_sentence_en": question["context_sentence_en"],
        "context_sentence_th": question.get("context_sentence_th"),
        "options_th": item["presentation"]["options_th"],
        "audio_lesson_external_id": vocab["audio_lesson_external_id"],
        "audio_key": vocab["audio_key"],
    }


def _response(session, *, last_answer=None):
    items = _session_items(session["id"])
    completed = sum(row["status"] == "answered" for row in items)
    return {
        "session_id": session["id"],
        "challenge_date": session["challenge_date"],
        "timezone": session["timezone"],
        "deadline_at": session["deadline_at"],
        "level": session["level"],
        "status": session["status"],
        "completed_count": completed,
        "total_count": ITEM_COUNT,
        "current_item": _current_item(session, items),
        "last_answer": last_answer,
        "results": [{"position": row["position"], "is_correct": row["is_correct"]}
                    for row in items if row["status"] == "answered"],
    }


def _complete_if_ready(session):
    if session["status"] != "in_progress":
        return session
    items = _session_items(session["id"])
    if len(items) != ITEM_COUNT or not all(row["status"] == "answered" for row in items):
        return session
    completed_at = max(row["answered_at"] for row in items)
    updated = (supabase_admin.table("daily_challenge_sessions")
               .update({"status": "completed", "completed_at": completed_at})
               .eq("id", session["id"]).eq("status", "in_progress").execute()).data
    return updated[0] if updated else (supabase_admin.table("daily_challenge_sessions")
                                       .select("*").eq("id", session["id"])
                                       .single().execute()).data


def _recently_shown(user_id, today, source_type="prepare_vocab"):
    cutoff = (today - timedelta(days=REPEAT_DAYS)).isoformat()
    sessions = (supabase_admin.table("daily_challenge_sessions")
                .select("id").eq("user_id", user_id)
                .gte("challenge_date", cutoff).execute()).data or []
    if not sessions:
        return {}
    result = (supabase_admin.table("daily_challenge_items")
              .select("source_key,shown_at").eq("source_type", source_type)
              .in_("session_id", [row["id"] for row in sessions])
              .not_.is_("shown_at", "null").execute())
    last_shown = {}
    for row in result.data or []:
        key, shown = row["source_key"], row["shown_at"]
        if key not in last_shown or shown > last_shown[key]:
            last_shown[key] = shown
    return last_shown


def _pick_questions(questions, last_shown, seed, count=ITEM_COUNT):
    rng = random.Random(seed)
    unseen = [row for row in questions if row["source_key"] not in last_shown]
    rng.shuffle(unseen)
    selected = unseen[:count]
    if len(selected) < count:
        repeated = [row for row in questions if row["source_key"] in last_shown]
        rng.shuffle(repeated)
        repeated.sort(key=lambda row: last_shown[row["source_key"]])
        selected.extend(repeated[:count - len(selected)])
    return selected


def _select_questions(level, user_id, today, count=ITEM_COUNT):
    vocab = (supabase_admin.table("prepare_vocab")
             .select("id,audio_lesson_external_id").eq("difficulty_stage", _level_stage(level))
             .execute()).data or []
    if level == 1:
        vocab = [row for row in vocab if row["audio_lesson_external_id"].startswith("1.")]
    questions = []
    for start in range(0, len(vocab), 100):
        ids = [row["id"] for row in vocab[start:start + 100]]
        result = (supabase_admin.table("prepare_vocab_questions")
                  .select("source_key,options_th,correct_option,vocab_id")
                  .in_("vocab_id", ids).eq("is_active", True).execute())
        questions.extend(result.data or [])
    if len(questions) < count:
        raise ValueError("Not enough eligible vocabulary questions for this level")
    last_shown = _recently_shown(user_id, today)
    return _pick_questions(questions, last_shown, f"{user_id}:{today.isoformat()}:vocab", count)


def _rows(table, fields, *, ids=None, key="id"):
    output = []
    for offset in range(0, 100000, 1000):
        query = supabase_admin.table(table).select(fields)
        if ids is not None:
            query = query.in_(key, ids)
        batch = query.order("id").range(offset, offset + 999).execute().data or []
        output.extend(batch)
        if len(batch) < 1000:
            break
    return output


def _topic_unlock_level(value):
    levels = [int(match) for match in re.findall(r"(?:^|[\s,;])([0-9]{1,2})\.", value or "")]
    return max(levels) if levels else 99


def _judgment_has_context(exercise_type, content, example):
    if exercise_type != "sentence_transform" or not isinstance(content.get("is_correct"), bool):
        return False
    if not isinstance(example, dict) or not (example.get("text") or example.get("stem")):
        return False
    if not isinstance(example.get("example_is_correct"), bool):
        return False
    if not example["example_is_correct"] and not example.get("example_answer"):
        return False
    return content["is_correct"] or bool(content.get("accepted_answers") or content.get("review_answer") or content.get("answer"))


def _allowed_grammar(presentation):
    kind = presentation.get("display", {}).get("exercise_type")
    return kind == "multiple_choice" or _judgment_has_context(
        kind, presentation.get("question", {}).get("content") or {},
        presentation.get("display", {}).get("example"))


def _grammar_candidates(level):
    candidates = []
    topics = [row for row in _rows("exercise_bank_topics", "id,lesson_external_id,is_active")
              if row.get("is_active") and max(1, level - 2) <= _topic_unlock_level(row.get("lesson_external_id")) <= level]
    topic_ids = [row["id"] for row in topics]
    for start in range(0, len(topic_ids), 100):
        exercises = [row for row in _rows("exercise_bank_exercises",
                     "id,topic_id,exercise_type,display_type,display_type_th,prompt,prompt_th,is_active",
                     ids=topic_ids[start:start + 100], key="topic_id")
                     if row.get("is_active") and row.get("exercise_type") in ("multiple_choice", "sentence_transform")]
        for offset in range(0, len(exercises), 100):
            group = exercises[offset:offset + 100]
            by_id = {row["id"]: row for row in group}
            question_rows = _rows("exercise_bank_questions",
                    "id,exercise_id,content,content_th,practice_order,is_active,is_example",
                    ids=list(by_id), key="exercise_id")
            examples = {}
            for example in question_rows:
                if example.get("is_active") and example.get("is_example"):
                    examples.setdefault(example["exercise_id"], _sanitize_example_content(example.get("content") or {}))
            for question in question_rows:
                if not question.get("is_active") or question.get("is_example") or not question.get("practice_order"):
                    continue
                exercise = by_id[question["exercise_id"]]
                content = question.get("content") or {}
                if not isinstance(content, dict):
                    continue
                kind = exercise["exercise_type"]
                example = examples.get(exercise["id"])
                if kind == "multiple_choice" and (not content.get("options") or not content.get("correct_option")):
                    continue
                if kind != "multiple_choice" and not _judgment_has_context(kind, content, example):
                    continue
                candidates.append({
                    "source_type": "exercise_bank", "source_key": str(question["id"]),
                    "presentation": {
                        "exercise": exercise, "question": question,
                        "display": {
                            "exercise_type": exercise["exercise_type"],
                            "display_type": "CORRECT OR INCORRECT" if kind == "sentence_transform" else exercise["display_type"],
                            "display_type_th": exercise.get("display_type_th"),
                            "prompt": exercise["prompt"], "prompt_th": exercise.get("prompt_th"),
                            "content": _sanitize_content(content),
                            "content_th": _sanitize_content(question.get("content_th") or {}),
                            "example": example,
                        },
                    },
                })
    # Lesson Practice adds coverage where Exercise Bank topics are sparse.
    lessons = [row for row in _rows("lessons", "id,level") if isinstance(row.get("level"), int) and max(1, level - 2) <= row["level"] <= level]
    lesson_ids = [row["id"] for row in lessons]
    lesson_images = {row["image_key"]: row["url"] for row in _rows("lesson_images", "id,image_key,url")}
    for start in range(0, len(lesson_ids), 100):
        for exercise in _rows("practice_exercises",
                "id,lesson_id,kind,title,title_th,prompt_md,prompt_th,prompt_blocks,items",
                ids=lesson_ids[start:start + 100], key="lesson_id"):
            if re.search(r"\bquick\s+practice\b", exercise.get("title") or "", re.IGNORECASE):
                continue
            if exercise.get("kind") not in ("multiple_choice", "sentence_transform"):
                continue
            source_example = next((entry for entry in exercise.get("items") or []
                                   if isinstance(entry, dict) and str(entry.get("number", "")).lower() == "example"), None)
            example = ({"text": source_example.get("text") or "",
                        "example_answer": source_example.get("display_answer") or source_example.get("answer") or "",
                        "example_is_correct": (str(source_example.get("correct", "")).lower() == "yes")
                        if str(source_example.get("correct", "")).lower() in ("yes", "no") else None}
                       if source_example else None)
            for index, entry in enumerate(exercise.get("items") or []):
                if not isinstance(entry, dict) or str(entry.get("number", "")).lower() == "example":
                    continue
                if any(option.get("image_key") for option in entry.get("options") or [] if isinstance(option, dict)):
                    continue
                accepted = entry.get("answers_v2") or [entry.get("answer")]
                accepted = [value for group in accepted for value in (group if isinstance(group, list) else [group]) if value]
                content = {"text": entry.get("text") or "", "options": entry.get("options") or [],
                           "blanks": entry.get("blanks") or [], "audio_key": entry.get("audio_key"),
                           "accepted_answers": accepted,
                           "review_answer": entry.get("display_answer") or entry.get("answer")}
                if entry.get("image_key"):
                    image_url = lesson_images.get(entry["image_key"])
                    if not image_url:
                        continue
                    content["image_url"] = _lesson_image_url(image_url)
                if exercise["kind"] == "multiple_choice":
                    if not content["options"] or not entry.get("answer"):
                        continue
                    content["correct_option"] = entry.get("answer")
                else:
                    judgment = str(entry.get("correct", "")).lower()
                    if judgment not in ("yes", "no"):
                        continue
                    content["is_correct"] = judgment == "yes"
                    if not _judgment_has_context(exercise["kind"], content, example):
                        continue
                normalized = {"exercise_type": exercise["kind"], "prompt": exercise.get("prompt_md") or exercise.get("title") or ""}
                prompt_images = []
                for block in exercise.get("prompt_blocks") or []:
                    if not isinstance(block, dict) or block.get("type") != "image":
                        continue
                    key = block.get("image_key")
                    if key and lesson_images.get(key):
                        prompt_images.append({"image_key": key, "url": _lesson_image_url(lesson_images[key]),
                                              "alt_text": block.get("alt_text") or ""})
                candidates.append({
                    "source_type": "lesson_practice", "source_key": f'{exercise["id"]}:{index}',
                    "presentation": {
                        "exercise": normalized, "question": {"content": content},
                        "display": {"exercise_type": exercise["kind"], "display_type": "CORRECT OR INCORRECT" if exercise["kind"] == "sentence_transform" else exercise.get("title") or exercise["kind"],
                                    "display_type_th": exercise.get("title_th"), "prompt": normalized["prompt"],
                                    "prompt_th": exercise.get("prompt_th"), "prompt_images": prompt_images,
                                    "content": _sanitize_content(content),
                                    "content_th": {"text": entry.get("text_th") or ""},
                                    "example": example},
                    },
                })
    return candidates


def _pick_grammar(pool, last_shown, seed, count):
    eligible = [row for row in pool if _allowed_grammar(row["presentation"])]
    return _pick_questions(eligible, last_shown, seed, count)


def _speaking_presentation(practice, question):
    return {
        "practice_type": practice["practice_type"],
        "focus": question.get("focus") or practice.get("focus") or "",
        "focus_items": question.get("focus_items") or [],
        "prompt_en": question.get("prompt_en"), "prompt_th": question.get("prompt_th"),
        "target_answers": question.get("target_answers") or [],
        "examples": question.get("examples") or [],
        "display": {
            "practice_type": practice["practice_type"],
            "prompt_en": question.get("prompt_en"), "prompt_th": question.get("prompt_th"),
            "tip_en": practice.get("tip_en"), "tip_th": practice.get("tip_th"),
            "examples": question.get("examples") or [],
            "prompt_audio_url": _prompt_audio_url(question.get("prompt_audio_key")),
        },
    }


def _speaking_candidates(level):
    lessons = [row for row in _rows("lessons", "id,level")
               if isinstance(row.get("level"), int) and max(1, level - 2) <= row["level"] <= level]
    lesson_ids = [row["id"] for row in lessons]
    candidates = []
    for start in range(0, len(lesson_ids), 100):
        practices = [row for row in _rows("speaking_coach_practice_sets",
                     "id,lesson_id,practice_type,focus,tip_en,tip_th,is_active",
                     ids=lesson_ids[start:start + 100], key="lesson_id") if row.get("is_active")]
        for offset in range(0, len(practices), 100):
            group = practices[offset:offset + 100]
            by_id = {row["id"]: row for row in group}
            for question in _rows("speaking_coach_questions",
                    "id,practice_set_id,prompt_en,prompt_th,target_answers,examples,"
                    "prompt_audio_key,focus,focus_items,is_active",
                    ids=list(by_id), key="practice_set_id"):
                if not question.get("is_active"):
                    continue
                practice = by_id[question["practice_set_id"]]
                candidates.append({
                    "source_type": "speaking_coach", "source_key": str(question["id"]),
                    "presentation": _speaking_presentation(practice, question),
                })
    return candidates


def _item_kind(row):
    source = row.get("source_type", "prepare_vocab")
    return "grammar" if source in ("exercise_bank", "lesson_practice") else source


def _plan_item_changes(existing, selected):
    """Refresh only unseen slots; never change a displayed question's grading."""
    protected = [row for row in existing if row["status"] != "pending" or row.get("shown_at")]
    remaining = Counter(_item_kind(row) for row in selected)
    remaining.subtract(_item_kind(row) for row in protected)
    protected_positions = {row["position"] for row in protected}
    late_slots = [position for position in (4, 5) if position not in protected_positions]
    # Keep valid saved speaking positions stable, otherwise prefer the newly
    # selected order. Reserve the slot before retaining other unseen questions.
    preferred = [row["position"] for row in existing if _item_kind(row) == "speaking_coach"]
    preferred += [index for index, row in enumerate(selected, 1) if _item_kind(row) == "speaking_coach"]
    preferred += late_slots
    speaking_slots = set()
    for position in preferred:
        if position in late_slots and len(speaking_slots) < max(0, remaining["speaking_coach"]):
            speaking_slots.add(position)
    used = {(row["source_type"], row["source_key"]) for row in protected}
    replace = []
    for row in existing:
        if row in protected:
            continue
        kind = _item_kind(row)
        key = (row["source_type"], row["source_key"])
        valid = kind != "grammar" or _allowed_grammar(row["presentation"])
        valid = valid and ((row["position"] in speaking_slots) == (kind == "speaking_coach"))
        if valid and remaining[kind] > 0 and key not in used:
            remaining[kind] -= 1
            used.add(key)
        else:
            replace.append((row["position"], row))
    occupied = {row["position"] for row in existing}
    slots = replace + [(position, None) for position in range(1, ITEM_COUNT + 1) if position not in occupied]
    # When most of an old vocabulary-only session has already been shown,
    # use its remaining space for grammar/speaking before more vocabulary.
    candidates = sorted(selected, key=lambda row: _item_kind(row) == "prepare_vocab") if protected else selected
    changes = []
    for position, old in sorted(slots, key=lambda slot: slot[0]):
        question = next((row for row in candidates if remaining[_item_kind(row)] > 0
                         and ((position in speaking_slots) == (_item_kind(row) == "speaking_coach"))
                         and (row.get("source_type", "prepare_vocab"), row["source_key"]) not in used), None)
        if question is None:
            raise ValueError("Could not complete this challenge's question set")
        remaining[_item_kind(question)] -= 1
        used.add((question.get("source_type", "prepare_vocab"), question["source_key"]))
        changes.append((position, old, question))
    return changes


def _fill_items(session, user_id, today):
    existing = _session_items(session["id"])
    if len(existing) >= ITEM_COUNT and not any(row["status"] == "pending" and not row.get("shown_at") for row in existing):
        return
    level = session["level"]
    grammar_count = 1 if level <= 4 else 2 if level <= 8 else 3
    speaking = []
    pool = _speaking_candidates(level)
    if pool:
        speaking = _pick_questions(pool, _recently_shown(user_id, today, "speaking_coach"),
                                   f"{user_id}:{today.isoformat()}:speaking", 1)
    else:
        grammar_count += 1
    grammar = []
    if grammar_count:
        pool = _grammar_candidates(level)
        last_shown = {**_recently_shown(user_id, today, "exercise_bank"),
                      **_recently_shown(user_id, today, "lesson_practice")}
        grammar = _pick_grammar(pool, last_shown, f"{user_id}:{today.isoformat()}:grammar", grammar_count)
        if len(grammar) < grammar_count:
            print(f"Daily Challenge level {level}: only {len(grammar)}/{grammar_count} eligible grammar items")
    vocabulary = _select_questions(level, user_id, today, ITEM_COUNT - len(grammar) - len(speaking))
    order_rng = random.Random(f"{user_id}:{today.isoformat()}:order")
    selected = vocabulary + grammar
    order_rng.shuffle(selected)
    for question in speaking:
        selected.insert(order_rng.choice((3, 4)), question)
    rows = []
    for position, old, question in _plan_item_changes(existing, selected):
        snapshot = {
            "source_type": question.get("source_type", "prepare_vocab"),
            "source_key": question["source_key"],
            "presentation": question.get("presentation") or {
                "options_th": question["options_th"], "correct_option": question["correct_option"]},
        }
        if old:
            # A concurrent request may have displayed or answered this slot.
            (supabase_admin.table("daily_challenge_items").update(snapshot)
             .eq("id", old["id"]).eq("status", "pending").is_("shown_at", "null").execute())
        else:
            rows.append({"session_id": session["id"], "position": position, **snapshot})
    if rows:
        try:
            supabase_admin.table("daily_challenge_items").insert(rows).execute()
        except Exception:
            # A concurrent start may have filled these positions first.
            if len(_session_items(session["id"])) < ITEM_COUNT:
                raise


@daily_challenge.get("/api/daily-challenge/status")
def challenge_status():
    try:
        user_id = _user_id()
        if not user_id:
            return jsonify({"error": "Authentication required"}), 401
        zone, _ = _zone(request.args.get("timezone"))
        today, deadline = _today_and_deadline(zone)
        session = _maybe_data(supabase_admin.table("daily_challenge_sessions")
                              .select("status").eq("user_id", user_id)
                              .eq("challenge_date", today.isoformat()))
        return jsonify({
            "challenge_date": today.isoformat(),
            "status": (session or {}).get("status"),
            "closed": datetime.now(timezone.utc) >= deadline,
        })
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        print(f"Daily Challenge status failed: {exc}")
        return jsonify({"error": "Could not load Daily Challenge status"}), 500


@daily_challenge.post("/api/daily-challenge/start")
def start_challenge():
    try:
        user_id = _user_id()
        if not user_id:
            return jsonify({"error": "Authentication required"}), 401
        payload = request.get_json(silent=True) or {}
        zone, zone_name = _zone(payload.get("timezone"))
        today, deadline = _today_and_deadline(zone)
        session = _maybe_data(supabase_admin.table("daily_challenge_sessions")
                              .select("*").eq("user_id", user_id)
                              .eq("challenge_date", today.isoformat()))
        if session is None:
            if datetime.now(timezone.utc) >= deadline:
                return jsonify({"error": "Today's challenge closed at midnight"}), 409
            user = (supabase_admin.table("users").select("current_level")
                    .eq("id", user_id).single().execute()).data
            level = user["current_level"]
            _level_stage(level)
            try:
                session = (supabase_admin.table("daily_challenge_sessions").insert({
                    "user_id": user_id,
                    "challenge_date": today.isoformat(),
                    "timezone": zone_name,
                    "deadline_at": deadline.isoformat(),
                    "level": level,
                }).execute()).data[0]
            except Exception:
                # The unique user/date constraint makes concurrent starts safe.
                session = _maybe_data(supabase_admin.table("daily_challenge_sessions")
                                      .select("*").eq("user_id", user_id)
                                      .eq("challenge_date", today.isoformat()))
                if session is None:
                    raise
        if session["status"] == "in_progress":
            session = _complete_if_ready(session)
        if session["status"] == "in_progress":
            if datetime.now(timezone.utc) >= datetime.fromisoformat(session["deadline_at"].replace("Z", "+00:00")):
                updated = (supabase_admin.table("daily_challenge_sessions")
                           .update({"status": "expired"}).eq("id", session["id"])
                           .eq("status", "in_progress").execute()).data
                session = updated[0] if updated else (supabase_admin.table("daily_challenge_sessions")
                                                      .select("*").eq("id", session["id"])
                                                      .single().execute()).data
            else:
                _fill_items(session, user_id, today)
        return jsonify(_response(session))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        print(f"Daily Challenge start failed: {exc}")
        return jsonify({"error": "Could not start Daily Challenge"}), 500


@daily_challenge.post("/api/daily-challenge/items/<item_id>/answer")
def answer_item(item_id):
    received_at = datetime.now(timezone.utc)
    try:
        user_id = _user_id()
        if not user_id:
            return jsonify({"error": "Authentication required"}), 401
        payload = request.get_json(silent=True) or {}
        choice = payload.get("selected_option")
        user_answer = payload.get("user_answer", choice)
        item = _maybe_data(supabase_admin.table("daily_challenge_items").select("*")
                           .eq("id", item_id))
        if not item:
            return jsonify({"error": "Item not found"}), 404
        session = _maybe_data(supabase_admin.table("daily_challenge_sessions").select("*")
                              .eq("id", item["session_id"]).eq("user_id", user_id))
        if not session:
            return jsonify({"error": "Item not found"}), 404
        if item["source_type"] == "prepare_vocab" and choice not in ("A", "B", "C"):
            return jsonify({"error": "Select A, B, or C"}), 400
        if item["source_type"] != "prepare_vocab" and user_answer in (None, ""):
            return jsonify({"error": "An answer is required"}), 400
        if item["status"] == "answered":
            if item["answer_payload"].get("user_answer", item["answer_payload"].get("selected_option")) != user_answer:
                return jsonify({"error": "This item was already answered differently"}), 409
            session = _complete_if_ready(session)
            return jsonify(_response(session, last_answer={
                "item_id": item_id, "selected_option": item["answer_payload"].get("selected_option"),
                "user_answer": item["answer_payload"].get("user_answer"),
                "is_correct": item["is_correct"],
                "correct_option": _answered_correct_option(item),
            }))
        if session["status"] != "in_progress":
            return jsonify({"error": "Today's challenge is closed"}), 409
        if received_at >= datetime.fromisoformat(session["deadline_at"].replace("Z", "+00:00")):
            (supabase_admin.table("daily_challenge_sessions")
             .update({"status": "expired"}).eq("id", session["id"])
             .eq("status", "in_progress").execute())
            return jsonify({"error": "Today's challenge is closed"}), 409
        current = next((row for row in _session_items(session["id"]) if row["status"] == "pending"), None)
        if not current or current["id"] != item_id:
            return jsonify({"error": "This is not the current item"}), 409
        grading = {}
        if item["source_type"] == "prepare_vocab":
            correct = choice == item["presentation"]["correct_option"]
            answer_payload = {"selected_option": choice}
        elif item["source_type"] in ("exercise_bank", "lesson_practice"):
            presentation = item["presentation"]
            try:
                grading = _grade_question(presentation["exercise"], presentation["question"], user_answer)
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
            if grading.get("requires_rewrite"):
                return jsonify(_response(session, last_answer={
                    "item_id": item_id, "requires_rewrite": True,
                    "feedback_en": grading.get("feedback_en"),
                    "feedback_th": grading.get("feedback_th"),
                }))
            correct = bool(grading.get("correct"))
            answer_payload = {"user_answer": user_answer}
        else:
            return jsonify({"error": "Unsupported question type"}), 400
        result = (supabase_admin.table("daily_challenge_items")
                  .update({"status": "answered", "answer_payload": answer_payload,
                           "is_correct": correct, "answered_at": received_at.isoformat()})
                  .eq("id", item_id).eq("status", "pending").execute())
        if not result.data:
            saved = (supabase_admin.table("daily_challenge_items").select("*")
                     .eq("id", item_id).single().execute()).data
            if saved["status"] != "answered" or saved["answer_payload"] != answer_payload:
                return jsonify({"error": "This item was already answered differently"}), 409
            correct = saved["is_correct"]
        session = _complete_if_ready(session)
        return jsonify(_response(session, last_answer={
            "item_id": item_id, "selected_option": choice if item["source_type"] == "prepare_vocab" else None,
            "user_answer": user_answer if item["source_type"] != "prepare_vocab" else None,
            "is_correct": correct,
            "correct_option": _answered_correct_option(item),
            "feedback_en": grading.get("feedback_en"), "feedback_th": grading.get("feedback_th"),
            "review_answer": _review_answer(item["presentation"]["exercise"], item["presentation"]["question"])
            if grading else None,
            "review_answer_th": _grammar_review_answer_th(item["presentation"]) if grading else None,
        }))
    except Exception as exc:
        print(f"Daily Challenge answer failed: {exc}")
        return jsonify({"error": "Could not save answer"}), 500


def _pending_owned_item(item_id, user_id, received_at):
    item = _maybe_data(supabase_admin.table("daily_challenge_items").select("*")
                       .eq("id", item_id))
    if not item:
        return None, None, (jsonify({"error": "Item not found"}), 404)
    session = _maybe_data(supabase_admin.table("daily_challenge_sessions").select("*")
                          .eq("id", item["session_id"]).eq("user_id", user_id))
    if not session:
        return None, None, (jsonify({"error": "Item not found"}), 404)
    if session["status"] != "in_progress" or received_at >= datetime.fromisoformat(
            session["deadline_at"].replace("Z", "+00:00")):
        return item, session, (jsonify({"error": "Today's challenge is closed"}), 409)
    current = next((row for row in _session_items(session["id"]) if row["status"] == "pending"), None)
    if not current or current["id"] != item_id:
        return item, session, (jsonify({"error": "This is not the current item"}), 409)
    return item, session, None


def _evaluate_challenge_recording(user_id, presentation, attempt=1, previous=None):
    audio = request.files.get("audio")
    if not audio:
        return None, (jsonify({"error": "Audio recording is required"}), 400), None
    audio_bytes = audio.read(MAX_AUDIO_BYTES + 1)
    if not audio_bytes:
        return None, (jsonify({"error": "Audio recording is empty"}), 400), None
    if len(audio_bytes) > MAX_AUDIO_BYTES:
        return None, (jsonify({"error": "Audio recording exceeds 10 MB"}), 413), None
    mime = (audio.mimetype or "").lower().split(";", 1)[0]
    provider_mime = ALLOWED_AUDIO_MIME_TYPES.get(mime)
    if not provider_mime and _looks_like_wav(audio_bytes):
        provider_mime = "audio/wav"
    if not provider_mime:
        return None, (jsonify({"error": "Unsupported audio format"}), 415), None
    reservation = _reserve_speaking_coach_usage(user_id)
    if not reservation["allowed"]:
        return None, _speaking_coach_limit_response(reservation), None
    result = evaluate_speaking_attempt(
        audio_bytes=audio_bytes, audio_mime_type=provider_mime,
        practice_type=presentation["practice_type"], focus=presentation["focus"],
        focus_items=presentation["focus_items"], prompt_en=presentation["prompt_en"],
        prompt_th=presentation["prompt_th"], target_answers=presentation["target_answers"],
        examples=presentation["examples"], instructional_attempt_number=attempt, previous_evaluation=previous,
    )
    evaluation = result.evaluation.model_dump(mode="json")
    metadata = getattr(result, "provider_metadata", {}) or {}
    return evaluation, None, metadata.get("policy")


def _speaking_retry_state(evaluation, attempt, unclear_count, previous=None, policy=None):
    unclear = evaluation["status"] == "unclear_audio"
    next_count = unclear_count + 1 if unclear else 0
    retry = unclear or (evaluation["status"] == "retry" and attempt < 2)
    next_attempt = 2 if evaluation["status"] == "retry" else attempt
    previous = previous if unclear else ({**evaluation, "_provider_policy": policy} if policy is not None else evaluation)
    return retry, {"instructional_attempt_number": next_attempt, "last_evaluation": evaluation,
                   "previous_evaluation": previous, "unclear_audio_count": next_count}, {
        "retry_recording": True, "evaluation": evaluation, "instructional_attempt_number": next_attempt,
        "previous_evaluation": previous,
        "unclear_audio_count": next_count,
        "retry_allowed": not unclear or next_count < UNCLEAR_AUDIO_RETRY_LIMIT,
        "unclear_audio_limit_reached": unclear and next_count >= UNCLEAR_AUDIO_RETRY_LIMIT,
    }


def _preview_speaking_source(question_id=None, practice_type=None):
    if question_id:
        question = _maybe_data(supabase_admin.table("speaking_coach_questions").select("*").eq("id", question_id))
        if not question or not question.get("is_active"):
            return None
        practice = _maybe_data(supabase_admin.table("speaking_coach_practice_sets").select("*").eq("id", question["practice_set_id"]))
    else:
        practices = (supabase_admin.table("speaking_coach_practice_sets").select("*")
                     .eq("practice_type", practice_type).eq("is_active", True).order("id").limit(100).execute()).data or []
        if not practices:
            return None
        questions = (supabase_admin.table("speaking_coach_questions").select("*")
                     .in_("practice_set_id", [row["id"] for row in practices]).eq("is_active", True)
                     .order("id").limit(1).execute()).data or []
        if not questions:
            return None
        question = questions[0]
        practice = next(row for row in practices if row["id"] == question["practice_set_id"])
    if not practice or not practice.get("is_active"):
        return None
    return str(question["id"]), _speaking_presentation(practice, question)


@daily_challenge.get("/api/daily-challenge/preview/speaking-question")
def preview_speaking_question():
    try:
        user_id = _user_id()
        if not user_id:
            return jsonify({"error": "Authentication required"}), 401
        if not _is_admin_user(user_id):
            return jsonify({"error": "Admin access required"}), 403
        kind = request.args.get("practice_type", "open")
        if kind not in ("open", "pronunciation", "translation"):
            return jsonify({"error": "Invalid speaking practice type"}), 400
        source = _preview_speaking_source(practice_type=kind)
        if not source:
            return jsonify({"error": "No speaking question is available for this format"}), 404
        question_id, presentation = source
        return jsonify({"id": question_id, "position": ITEM_COUNT, "type": "speaking", **presentation["display"]})
    except Exception as exc:
        print(f"Daily Challenge speaking preview failed: {exc}")
        return jsonify({"error": "Could not load the speaking preview"}), 503


@daily_challenge.post("/api/daily-challenge/preview/speaking-evaluate")
def preview_speaking_evaluate():
    """Use the real evaluator and quotas without writing lesson/challenge progress."""
    try:
        user_id = _user_id()
        if not user_id:
            return jsonify({"error": "Authentication required"}), 401
        if not _is_admin_user(user_id):
            return jsonify({"error": "Admin access required"}), 403
        question_id = request.form.get("question_id")
        if not question_id:
            return jsonify({"error": "A speaking question is required"}), 400
        source = _preview_speaking_source(question_id=question_id)
        if not source:
            return jsonify({"error": "Speaking question not found"}), 404
        attempt = int(request.form.get("instructional_attempt_number", 1))
        unclear_count = int(request.form.get("unclear_audio_count", 0))
        previous = json.loads(request.form.get("previous_evaluation", "null"))
        if attempt not in (1, 2) or not 0 <= unclear_count < UNCLEAR_AUDIO_RETRY_LIMIT:
            return jsonify({"error": "Invalid speaking attempt"}), 400
        if previous is not None and not isinstance(previous, dict):
            return jsonify({"error": "Invalid previous evaluation"}), 400
        if attempt == 2 and not previous:
            return jsonify({"error": "The second attempt requires the first evaluation"}), 400
        evaluation, error, policy = _evaluate_challenge_recording(user_id, source[1], attempt, previous)
        if error:
            return error
        retry, next_state, retry_response = _speaking_retry_state(evaluation, attempt, unclear_count, previous, policy)
        if retry:
            return jsonify({**retry_response, "unclear_audio_count": next_state["unclear_audio_count"]})
        return jsonify({"is_correct": evaluation["status"] == "pass", "evaluation": evaluation})
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid speaking attempt"}), 400
    except Exception as exc:
        print(f"Daily Challenge speaking preview evaluation failed: {exc}")
        return jsonify({"error": "Could not check your recording"}), 503


@daily_challenge.post("/api/daily-challenge/items/<item_id>/speaking-evaluate")
def evaluate_speaking_item(item_id):
    received_at = datetime.now(timezone.utc)
    try:
        user_id = _user_id()
        if not user_id:
            return jsonify({"error": "Authentication required"}), 401
        item, session, error = _pending_owned_item(item_id, user_id, received_at)
        if error:
            return error
        if item["source_type"] != "speaking_coach":
            return jsonify({"error": "This is not a speaking question"}), 400
        state = item.get("answer_payload") or {}
        attempt = min(2, max(1, int(state.get("instructional_attempt_number") or 1)))
        unclear_count = int(state.get("unclear_audio_count") or 0)
        if unclear_count >= UNCLEAR_AUDIO_RETRY_LIMIT:
            return jsonify({"error": "Please skip this question after repeated unclear recordings."}), 409
        evaluation, error, policy = _evaluate_challenge_recording(user_id, item["presentation"], attempt, state.get("previous_evaluation"))
        if error:
            return error
        retry, next_state, retry_response = _speaking_retry_state(evaluation, attempt, unclear_count, state.get("previous_evaluation"), policy)
        if retry:
            saved = (supabase_admin.table("daily_challenge_items").update({"answer_payload": next_state})
                     .eq("id", item_id).eq("status", "pending").execute()).data
            if not saved:
                return jsonify({"error": "This item was already answered"}), 409
            if retry_response.get("previous_evaluation"):
                retry_response["previous_evaluation"] = {key: value for key, value in retry_response["previous_evaluation"].items() if not key.startswith("_")}
            return jsonify(retry_response)
        correct = evaluation["status"] == "pass"
        saved = (supabase_admin.table("daily_challenge_items")
                 .update({"status": "answered", "answer_payload": {"evaluation": evaluation},
                          "is_correct": correct, "answered_at": received_at.isoformat()})
                 .eq("id", item_id).eq("status", "pending").execute()).data
        if not saved:
            return jsonify({"error": "This item was already answered"}), 409
        session = _complete_if_ready(session)
        return jsonify(_response(session, last_answer={
            "item_id": item_id, "is_correct": correct, "evaluation": evaluation,
            "feedback_en": evaluation.get("feedback_en"), "feedback_th": evaluation.get("feedback_th"),
            "review_answer": evaluation.get("corrected_answer"),
        }))
    except Exception as exc:
        print(f"Daily Challenge speaking evaluation failed: {exc}")
        return jsonify({"error": "Could not check your recording"}), 503


@daily_challenge.post("/api/daily-challenge/items/<item_id>/replace-speaking")
def replace_speaking_item(item_id):
    received_at = datetime.now(timezone.utc)
    try:
        user_id = _user_id()
        if not user_id:
            return jsonify({"error": "Authentication required"}), 401
        item, session, error = _pending_owned_item(item_id, user_id, received_at)
        if error:
            return error
        if item["source_type"] != "speaking_coach":
            return jsonify({"error": "This is not a speaking question"}), 400
        used = {(row["source_type"], row["source_key"]) for row in _session_items(session["id"])}
        candidates = _select_questions(session["level"], user_id,
                                       datetime.fromisoformat(session["challenge_date"]).date(), ITEM_COUNT)
        replacement = next((row for row in candidates if ("prepare_vocab", row["source_key"]) not in used), None)
        if not replacement:
            return jsonify({"error": "No replacement question is available"}), 503
        (supabase_admin.table("daily_challenge_items").update({
            "source_type": "prepare_vocab", "source_key": replacement["source_key"],
            "presentation": {"options_th": replacement["options_th"],
                             "correct_option": replacement["correct_option"]},
        }).eq("id", item_id).eq("status", "pending").execute())
        return jsonify(_response(session))
    except Exception as exc:
        print(f"Daily Challenge speaking replacement failed: {exc}")
        return jsonify({"error": "Could not replace speaking question"}), 503


@daily_challenge.get("/api/daily-challenge/items/<item_id>/audio-url")
def item_audio_url(item_id):
    """Sign the current user's vocabulary or grammar clip at playback time."""
    try:
        user_id = _user_id()
        if not user_id:
            return jsonify({"error": "Authentication required"}), 401
        item = _maybe_data(supabase_admin.table("daily_challenge_items")
                           .select("session_id,source_type,source_key,presentation")
                           .eq("id", item_id))
        if not item or item["source_type"] not in ("prepare_vocab", "lesson_practice", "exercise_bank"):
            return jsonify({"error": "Item not found"}), 404
        session = _maybe_data(supabase_admin.table("daily_challenge_sessions")
                              .select("id,status").eq("id", item["session_id"])
                              .eq("user_id", user_id))
        if not session or session["status"] == "expired":
            return jsonify({"error": "Item not found"}), 404
        if item["source_type"] == "prepare_vocab":
            question = _question(item["source_key"])
            if not question:
                return jsonify({"error": "Audio not found"}), 404
            vocab = (supabase_admin.table("prepare_vocab")
                     .select("audio_lesson_external_id,audio_key")
                     .eq("id", question["vocab_id"]).single().execute()).data
            lesson_external_id, audio_key = vocab["audio_lesson_external_id"], vocab["audio_key"]
        else:
            content = _grammar_item_display(item).get("content") or {}
            audio_key = content.get("audio_key")
            if not audio_key:
                return jsonify({"error": "Audio not found"}), 404
            lesson_external_id = audio_key.split("_", 1)[0]
        snippets = (supabase_admin.table("audio_snippets")
                    .select("storage_path")
                    .eq("lesson_external_id", lesson_external_id)
                    .eq("audio_key", audio_key)
                    .limit(1).execute()).data or []
        if not snippets or not snippets[0].get("storage_path"):
            return jsonify({"error": "Audio not found"}), 404
        signed = supabase_admin.storage.from_("lesson-audio").create_signed_url(
            snippets[0]["storage_path"], 5 * 60)
        url = signed.get("signedURL") or signed.get("signedUrl")
        if not url:
            return jsonify({"error": "Audio unavailable"}), 503
        return jsonify({"url": url})
    except Exception as exc:
        print(f"Daily Challenge audio failed: {exc}")
        return jsonify({"error": "Audio unavailable"}), 503
