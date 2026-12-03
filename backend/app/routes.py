from flask import Blueprint, request, jsonify
from functools import wraps
from app.supabase_client import create_auth_client, supabase, supabase_admin
from app.speaking_coach_cleanup import delete_user_audio, delete_user_history
from app.resolver import resolve_lesson
from app.app_lesson_progress import (
    build_app_lesson_expectations,
    fetch_app_total_units_for_many,
    summarize_app_lesson_progress,
    summarize_app_lesson_progress_from_totals,
)
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
import smtplib
import re
import os
from datetime import datetime, timedelta, timezone, date
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections import defaultdict
import copy
import hashlib
from zoneinfo import ZoneInfo
from app.config import Config
from app.posthog_events import capture_posthog_event
from app.pricing_utils import resolve_region_key
from app.revenuecat_membership import (
    RevenueCatAPIError,
    derive_membership_state_from_subscriber,
    fetch_revenuecat_subscriber,
    is_guest_revenuecat_app_user_id,
    update_user_membership,
)
import requests

routes = Blueprint("routes", __name__)

SIGNUP_EMAIL_RESPONSE = (
    "If this email can be used, we've sent a confirmation link."
)
SIGNUP_RATE_LIMIT_WINDOW_SECONDS = 15 * 60
SIGNUP_RATE_LIMIT_PER_EMAIL = 3
SIGNUP_RATE_LIMIT_PER_IP = 10

STAGE_ORDER = ["Beginner", "Intermediate", "Advanced", "Expert"]
STAGE_RANK = {stage: index for index, stage in enumerate(STAGE_ORDER)}
WEB_SECTION_ORDER = [
    "prepare",
    "comprehension",
    "transcript",
    "apply",
    "understand",
    "extra_tip",
    "common_mistake",
    "phrases_verbs",
    "culture_note",
    "practice",
]
WEB_EXPECTATIONS_TTL_SECONDS = 900
_web_expectations_cache = {}
PATHWAY_LESSON_SELECT = (
    "id, stage, level, lesson_order, lesson_external_id, "
    "title, title_th, subtitle, subtitle_th, "
    "focus, focus_th, image_url, header_img, conversation_audio_url"
)
PATHWAY_LESSONS_CACHE_TTL_SECONDS = 5 * 60
_pathway_lessons_cache = {
    "ordered_lessons": None,
    "lesson_index_by_id": None,
    "timestamp": 0.0,
}

CATEGORY_LABELS = {
    "verbs_and_tenses": "Verbs and Tenses",
    "nouns_and_articles": "Nouns and Articles",
    "adjectives": "Adjectives",
    "pronouns": "Pronouns",
    "other_concepts": "Other Concepts",
}

LESSON_AUDIO_BUCKET = "lesson-audio"
TRY_AUDIO_TTL_SECONDS = 2 * 60 * 60
TRY_AUDIO_CACHE_TTL_SECONDS = 50 * 60
TRY_AUDIO_MAX_WORKERS = 8
_try_audio_cache = {}



def _sign_audio_path(path):
    if not path:
        return None
    try:
        result = supabase_admin.storage.from_(LESSON_AUDIO_BUCKET).create_signed_url(
            path, TRY_AUDIO_TTL_SECONDS
        )
        return result.get("signedURL") or result.get("signedUrl")
    except Exception as e:
        print(f"Warning: could not sign audio path {path}: {e}")
        return None


def _get_try_audio_cache(lesson_id):
    cached = _try_audio_cache.get(lesson_id)
    if not cached:
        return None
    if time.time() - cached["ts"] > TRY_AUDIO_CACHE_TTL_SECONDS:
        _try_audio_cache.pop(lesson_id, None)
        return None
    return cached["payload"]


def _set_try_audio_cache(lesson_id, payload):
    _try_audio_cache[lesson_id] = {"ts": time.time(), "payload": payload}


def _sign_audio_batch(items):
    results = []
    with ThreadPoolExecutor(max_workers=TRY_AUDIO_MAX_WORKERS) as executor:
        future_map = {
            executor.submit(_sign_audio_path, item["path"]): item
            for item in items
            if item.get("path")
        }
        for future in as_completed(future_map):
            item = future_map[future]
            signed_url = None
            try:
                signed_url = future.result()
            except Exception as e:
                print(f"Warning: signing failed for {item.get('path')}: {e}")
            if signed_url:
                results.append({**item, "signed_url": signed_url})
    return results


def _is_first_lesson_in_level(database, lesson):
    if not lesson or not lesson.get("id") or not lesson.get("stage") or lesson.get("level") is None:
        return False

    result = (
        database.table("lessons")
        .select("id")
        .eq("stage", lesson["stage"])
        .eq("level", lesson["level"])
        .order("lesson_order", desc=False)
        .limit(1)
        .execute()
    )
    rows = result.data or []
    return bool(rows and rows[0].get("id") == lesson["id"])


def _slugify(value: str) -> str:
    value = (value or "").lower()
    value = re.sub(r"[^a-z0-9]+", "-", value)
    value = re.sub(r"-+", "-", value)
    return value.strip("-") or "section"


def _normalize_email(value):
    if not isinstance(value, str):
        return ""
    return value.strip().lower()


def _signup_rate_limit_key(kind, value):
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    return f"signup:{kind}:{digest}"


def _request_client_ip():
    # Fly sets Fly-Client-IP to the original client address. Do not trust an
    # arbitrary X-Forwarded-For header when the app is reached outside Fly.
    return (
        request.headers.get("Fly-Client-IP")
        or request.headers.get("CF-Connecting-IP")
        or request.remote_addr
        or "unknown"
    ).strip()


def _consume_signup_rate_limit(key, request_limit):
    result = supabase_admin.rpc(
        "consume_auth_signup_rate_limit",
        {
            "p_key": key,
            "p_limit": request_limit,
            "p_window_seconds": SIGNUP_RATE_LIMIT_WINDOW_SECONDS,
        },
    ).execute()
    return bool(result.data)


def _category_label(key: str) -> str:
    if not key:
        return "Uncategorized"
    return CATEGORY_LABELS.get(key, key.replace("_", " ").title())


def _category_slug(key: str) -> str:
    return _slugify(key or "category")


def _section_slug(section: str) -> str:
    return _slugify(section or "section")


def _category_order_index(key: str) -> int:
    ordered_keys = list(CATEGORY_LABELS.keys())
    try:
        return ordered_keys.index(key)
    except ValueError:
        return len(ordered_keys)


def _lesson_sort_key(lesson):
    return (
        STAGE_RANK.get(lesson.get("stage"), len(STAGE_ORDER)),
        lesson.get("level") or 0,
        lesson.get("lesson_order") or 0,
    )


def _elapsed_ms(start):
    return int((time.perf_counter() - start) * 1000)


def _get_cached_pathway_lessons():
    cache_entry = _pathway_lessons_cache
    cache_age_seconds = time.time() - cache_entry["timestamp"]
    if (
        cache_entry["ordered_lessons"] is not None
        and cache_entry["lesson_index_by_id"] is not None
        and cache_age_seconds < PATHWAY_LESSONS_CACHE_TTL_SECONDS
    ):
        return {
            "ordered_lessons": cache_entry["ordered_lessons"],
            "lesson_index_by_id": cache_entry["lesson_index_by_id"],
            "cache_hit": True,
            "query_ms": 0,
        }

    lessons_start = time.perf_counter()
    lessons_result = supabase.table("lessons").select(PATHWAY_LESSON_SELECT).execute()
    lessons_query_ms = _elapsed_ms(lessons_start)
    ordered_lessons = sorted(lessons_result.data or [], key=_lesson_sort_key)
    lesson_index_by_id = {
        lesson.get("id"): index
        for index, lesson in enumerate(ordered_lessons)
        if lesson.get("id")
    }

    _pathway_lessons_cache["ordered_lessons"] = ordered_lessons
    _pathway_lessons_cache["lesson_index_by_id"] = lesson_index_by_id
    _pathway_lessons_cache["timestamp"] = time.time()

    return {
        "ordered_lessons": ordered_lessons,
        "lesson_index_by_id": lesson_index_by_id,
        "cache_hit": False,
        "query_ms": lessons_query_ms,
    }


def _pathway_progress_activity_time(progress):
    """Return the newest usable activity timestamp for one lesson row."""
    timestamps = []
    for key in ("last_visited_at", "completed_at", "started_at"):
        raw_value = progress.get(key)
        if not raw_value:
            continue
        try:
            parsed_value = datetime.fromisoformat(
                str(raw_value).replace("Z", "+00:00")
            )
            if parsed_value.tzinfo is None:
                parsed_value = parsed_value.replace(tzinfo=timezone.utc)
            timestamps.append(parsed_value.timestamp())
        except (TypeError, ValueError):
            continue

    return max(timestamps, default=None)


def _get_pathway_start_index(progress_rows, lesson_index_by_id):
    """Keep the latest unfinished lesson current; advance only once completed."""
    indexed_progress = [
        progress
        for progress in progress_rows
        if progress.get("lesson_id") in lesson_index_by_id
    ]
    recently_active = [
        (activity_time, progress)
        for progress in indexed_progress
        if (activity_time := _pathway_progress_activity_time(progress)) is not None
    ]

    if recently_active:
        _, current_progress = max(recently_active, key=lambda item: item[0])
        if not current_progress.get("is_completed"):
            return lesson_index_by_id[current_progress["lesson_id"]]

    completed_indexes = [
        lesson_index_by_id[progress["lesson_id"]]
        for progress in indexed_progress
        if progress.get("is_completed")
    ]
    return max(completed_indexes, default=-1) + 1


def _get_authenticated_user_id():
    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        return None, (jsonify({"error": "Authorization token required"}), 401)

    access_token = auth_header.split(" ")[1]
    user_response = create_auth_client().auth.get_user(access_token)

    if not user_response.user:
        return None, (jsonify({"error": "Invalid token"}), 401)

    return user_response.user.id, None


def _get_guest_revenuecat_user_id():
    candidate = (request.headers.get("X-Guest-RevenueCat-User-Id") or "").strip()
    if not candidate:
        return None
    if not is_guest_revenuecat_app_user_id(candidate):
        print(
            f"Ignoring invalid guest RevenueCat user id header value={candidate!r}",
            flush=True,
        )
        return None
    return candidate


def _get_platform_hint():
    candidate = (
        request.headers.get("platform")
        or request.headers.get("X-Platform")
        or ""
    ).strip().lower()
    return candidate or None

def _resolve_streak_timezone(payload=None):
    timezone_name = request.headers.get("X-Timezone")
    if not timezone_name and isinstance(payload, dict):
        timezone_name = payload.get("timezone")
    if not timezone_name:
        timezone_name = request.args.get("timezone")

    timezone_name = str(timezone_name or "").strip()
    if not timezone_name:
        return timezone.utc, "UTC"

    try:
        return ZoneInfo(timezone_name), timezone_name
    except Exception:
        print(
            f"Warning: invalid streak timezone {timezone_name!r}, falling back to UTC",
            flush=True,
        )
        return timezone.utc, "UTC"


def _calculate_daily_app_streak(user_id, local_today):
    result = _execute_with_retry(
        lambda: (
            supabase_admin.table("daily_app_open_checkins")
            .select("opened_on")
            .eq("user_id", user_id)
            .order("opened_on", desc=True)
        ),
        "daily app streak rows",
    )

    opened_dates = set()
    for row in result.data or []:
        opened_on = row.get("opened_on")
        if not opened_on:
            continue
        try:
            opened_dates.add(date.fromisoformat(opened_on))
        except ValueError:
            print(
                f"Warning: invalid opened_on value for user {user_id}: {opened_on}",
                flush=True,
            )

    streak = 0
    cursor = local_today
    while cursor in opened_dates:
        streak += 1
        cursor -= timedelta(days=1)

    return streak, local_today in opened_dates


def _parse_iso_date(value):
    if not value:
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


def _fetch_user_streak_cache(user_id):
    result = _execute_with_retry(
        lambda: (
            supabase_admin.table("users")
            .select("daily_streak, last_checkin_date, daily_streak_timezone")
            .eq("id", user_id)
            .single()
        ),
        "user streak cache",
    )
    return result.data or {}


def _build_cached_daily_streak_status(user_id, local_today, timezone_name):
    user_row = _fetch_user_streak_cache(user_id)
    cached_streak = max(int(user_row.get("daily_streak") or 0), 0)
    last_checkin_date = _parse_iso_date(user_row.get("last_checkin_date"))
    checked_in_today = last_checkin_date == local_today
    streak_if_completed_today = (
        cached_streak if checked_in_today
        else cached_streak + 1 if last_checkin_date == local_today - timedelta(days=1) and cached_streak > 0
        else 1
    )

    week_start = local_today - timedelta(days=local_today.weekday())
    week_result = _execute_with_retry(
        lambda: (
            supabase_admin.table("daily_app_open_checkins")
            .select("opened_on")
            .eq("user_id", user_id)
            .gte("opened_on", week_start.isoformat())
            .lte("opened_on", local_today.isoformat())
        ),
        "daily streak week rows",
    )
    return {
        "daily_streak": cached_streak if checked_in_today else 0,
        "streak_if_completed_today": streak_if_completed_today,
        "checked_in_today": checked_in_today,
        "opened_on": local_today.isoformat(),
        "timezone": timezone_name,
        "last_checkin_date": last_checkin_date.isoformat() if last_checkin_date else None,
        "week_completed_dates": [row["opened_on"] for row in week_result.data or []],
    }


def _build_daily_streak_status(user_id, tzinfo, timezone_name):
    local_today = datetime.now(tzinfo).date()
    return _build_cached_daily_streak_status(user_id, local_today, timezone_name)


def _load_streak_checkin_dates(user_id):
    dates = []
    page_size = 500
    offset = 0
    while True:
        result = _execute_with_retry(
            lambda: (
                supabase_admin.table("daily_app_open_checkins")
                .select("opened_on")
                .eq("user_id", user_id)
                .order("opened_on", desc=False)
                .range(offset, offset + page_size - 1)
            ),
            "daily streak calendar rows",
        )
        rows = result.data or []
        dates.extend(row["opened_on"] for row in rows if row.get("opened_on"))
        if len(rows) < page_size:
            break
        offset += page_size
    return sorted(set(dates))


def _best_streak_from_dates(date_strings):
    best = 0
    current = 0
    previous = None
    for value in date_strings:
        day = _parse_iso_date(value)
        if day is None:
            continue
        current = current + 1 if previous and day == previous + timedelta(days=1) else 1
        best = max(best, current)
        previous = day
    return best


def _is_retryable_supabase_error(exc):
    message = str(exc or "")
    retry_markers = (
        "ConnectionTerminated",
        "PROTOCOL_ERROR",
        "COMPRESSION_ERROR",
    )
    return any(marker in message for marker in retry_markers)


def _execute_with_retry(build_query, label, retries=2, base_delay=0.2):
    last_error = None
    for attempt in range(retries + 1):
        try:
            return build_query().execute()
        except Exception as exc:
            last_error = exc
            is_retryable = _is_retryable_supabase_error(exc)
            if attempt >= retries or not is_retryable:
                raise
            delay = base_delay * (attempt + 1)
            print(
                f"Retrying {label} after transient Supabase error "
                f"(attempt {attempt + 1}/{retries + 1}): {exc}",
                flush=True,
            )
            time.sleep(delay)
    raise last_error


def _build_section_unit_key(raw_id):
    return f"section:{raw_id}"


def _build_exercise_unit_key(raw_id):
    return f"exercise:{raw_id}"


def _get_cached_web_expectation(lesson_id):
    cached = _web_expectations_cache.get(lesson_id)
    if not cached:
        return None
    if time.time() - cached["ts"] > WEB_EXPECTATIONS_TTL_SECONDS:
        _web_expectations_cache.pop(lesson_id, None)
        return None
    return copy.deepcopy(cached["value"])


def _set_cached_web_expectation(lesson_id, expectation):
    _web_expectations_cache[lesson_id] = {
        "ts": time.time(),
        "value": copy.deepcopy(expectation),
    }


def _build_web_lesson_expectations(lesson_ids):
    lesson_ids = [lesson_id for lesson_id in lesson_ids if lesson_id]
    if not lesson_ids:
        return {}

    build_start = time.perf_counter()
    expectations = {}
    uncached_lesson_ids = []
    for lesson_id in lesson_ids:
        cached = _get_cached_web_expectation(lesson_id)
        if cached is not None:
            expectations[lesson_id] = cached
        else:
            uncached_lesson_ids.append(lesson_id)

    if not uncached_lesson_ids:
        return expectations

    query_start = time.perf_counter()
    sections_result = _execute_with_retry(
        lambda: (
            supabase.table("lesson_sections")
            .select("lesson_id, id, type, sort_order")
            .in_("lesson_id", uncached_lesson_ids)
            .order("sort_order", desc=False)
        ),
        "lesson_sections progress expectations",
    )
    transcript_result = _execute_with_retry(
        lambda: (
            supabase.table("transcript_lines")
            .select("lesson_id")
            .in_("lesson_id", uncached_lesson_ids)
        ),
        "transcript_lines progress expectations",
    )
    comprehension_result = _execute_with_retry(
        lambda: (
            supabase.table("comprehension_questions")
            .select("lesson_id, id")
            .in_("lesson_id", uncached_lesson_ids)
        ),
        "comprehension_questions progress expectations",
    )
    exercises_result = _execute_with_retry(
        lambda: (
            supabase.table("practice_exercises")
            .select("lesson_id, id, title, title_th, sort_order, practice_priority")
            .in_("lesson_id", uncached_lesson_ids)
            .order("sort_order", desc=False)
        ),
        "practice_exercises progress expectations",
    )
    lesson_phrases_result = _execute_with_retry(
        lambda: (
            supabase.table("lesson_phrases")
            .select("lesson_id, phrase_id")
            .in_("lesson_id", uncached_lesson_ids)
        ),
        "lesson_phrases progress expectations",
    )

    lesson_phrase_links = lesson_phrases_result.data or []
    phrase_ids = sorted({
        row.get("phrase_id")
        for row in lesson_phrase_links
        if row.get("phrase_id")
    })
    phrases_by_id = {}
    if phrase_ids:
        phrases_result = _execute_with_retry(
            lambda: (
                supabase.table("phrases")
                .select("id, content, content_th, content_jsonb, content_jsonb_th")
                .in_("id", phrase_ids)
            ),
            "phrases progress expectations",
        )
        phrases_by_id = {
            phrase.get("id"): phrase
            for phrase in (phrases_result.data or [])
            if phrase.get("id")
        }
    query_ms = _elapsed_ms(query_start)

    sections_by_lesson = defaultdict(list)
    for row in sections_result.data or []:
        sections_by_lesson[row.get("lesson_id")].append(row)

    transcript_counts = defaultdict(int)
    for row in transcript_result.data or []:
        transcript_counts[row.get("lesson_id")] += 1

    comprehension_counts = defaultdict(int)
    for row in comprehension_result.data or []:
        comprehension_counts[row.get("lesson_id")] += 1

    exercises_by_lesson = defaultdict(list)
    for row in exercises_result.data or []:
        exercises_by_lesson[row.get("lesson_id")].append(row)

    has_phrase_content = defaultdict(bool)
    for link in lesson_phrase_links:
        lesson_id = link.get("lesson_id")
        phrase = phrases_by_id.get(link.get("phrase_id")) or {}
        content = (phrase.get("content") or "").strip()
        content_th = (phrase.get("content_th") or "").strip()
        content_jsonb = phrase.get("content_jsonb")
        content_jsonb_th = phrase.get("content_jsonb_th")
        if content or content_th or content_jsonb or content_jsonb_th:
            has_phrase_content[lesson_id] = True

    expectations = {}
    for lesson_id in uncached_lesson_ids:
        lesson_sections = sections_by_lesson.get(lesson_id, [])
        section_by_type = {}
        allow_inline_quick = False
        for section in lesson_sections:
            section_type = (section.get("type") or "").lower()
            if section_type and section_type not in section_by_type:
                section_by_type[section_type] = section
            if section_type in {"understand", "extra_tip"}:
                allow_inline_quick = True

        exercise_rows = exercises_by_lesson.get(lesson_id, [])
        visible_exercise_keys = []
        practice_exercise_keys = []
        for exercise in exercise_rows:
            if exercise.get("practice_priority", "core") != "core":
                continue
            title = (exercise.get("title") or "").strip().lower()
            title_th = (exercise.get("title_th") or "").strip()
            is_quick = title.startswith("quick practice") or "แบบฝึกหัด" in title_th
            if is_quick and not allow_inline_quick:
                continue
            unit_key = _build_exercise_unit_key(exercise.get("id"))
            visible_exercise_keys.append(unit_key)
            practice_exercise_keys.append(unit_key)

        visible_section_keys = []
        for section_type in WEB_SECTION_ORDER:
            if section_type == "prepare":
                if section_by_type.get("prepare"):
                    visible_section_keys.append(_build_section_unit_key("prepare"))
                continue
            if section_type == "comprehension":
                if comprehension_counts.get(lesson_id, 0) > 0:
                    visible_section_keys.append(_build_section_unit_key("comprehension"))
                continue
            if section_type == "transcript":
                if transcript_counts.get(lesson_id, 0) > 0:
                    visible_section_keys.append(_build_section_unit_key("transcript"))
                continue
            if section_type == "practice":
                if visible_exercise_keys:
                    visible_section_keys.append(_build_section_unit_key("practice"))
                continue
            if section_type == "phrases_verbs":
                if has_phrase_content.get(lesson_id):
                    visible_section_keys.append(_build_section_unit_key("phrases_verbs"))
                continue
            section = section_by_type.get(section_type)
            if section and section.get("id"):
                visible_section_keys.append(_build_section_unit_key(section.get("id")))

        comprehension_unit_keys = []
        if comprehension_counts.get(lesson_id, 0) > 0:
            comprehension_unit_keys.append(_build_exercise_unit_key("comprehension_quiz"))

        all_visible_unit_keys = [
            *visible_section_keys,
            *visible_exercise_keys,
            *comprehension_unit_keys,
        ]

        expectation = {
            "section_unit_keys": visible_section_keys,
            "exercise_unit_keys": visible_exercise_keys,
            "comprehension_unit_keys": comprehension_unit_keys,
            "all_visible_unit_keys": all_visible_unit_keys,
        }
        _set_cached_web_expectation(lesson_id, expectation)
        expectations[lesson_id] = expectation

    total_ms = _elapsed_ms(build_start)
    print(
        f"[progress:web-expectations] requested={len(lesson_ids)} uncached={len(uncached_lesson_ids)} "
        f"cached={len(lesson_ids) - len(uncached_lesson_ids)} query_ms={query_ms} total_ms={total_ms}",
        flush=True,
    )

    return expectations


def _summarize_web_lesson_progress(lesson_ids, progress_rows, unit_rows):
    expectations = _build_web_lesson_expectations(lesson_ids)
    progress_by_lesson = {
        row.get("lesson_id"): row
        for row in (progress_rows or [])
        if row.get("lesson_id")
    }
    seen_units_by_lesson = defaultdict(set)
    completed_units_by_lesson = defaultdict(set)
    for row in unit_rows or []:
        lesson_id = row.get("lesson_id")
        unit_key = row.get("unit_key")
        if lesson_id and unit_key:
            seen_units_by_lesson[lesson_id].add(unit_key)
        if row.get("is_completed") and lesson_id and unit_key:
            completed_units_by_lesson[lesson_id].add(unit_key)

    summaries = {}
    for lesson_id in lesson_ids:
        progress_row = progress_by_lesson.get(lesson_id) or {}
        expected = expectations.get(lesson_id) or {
            "section_unit_keys": [],
            "exercise_unit_keys": [],
            "comprehension_unit_keys": [],
            "all_visible_unit_keys": [],
        }
        completed_units = completed_units_by_lesson.get(lesson_id, set())
        visible_units = expected["all_visible_unit_keys"]
        total_units = len(visible_units)
        completed_count = sum(1 for key in visible_units if key in completed_units)

        practice_exercise_keys = expected["exercise_unit_keys"]
        all_practice_exercises_completed = (
            len(practice_exercise_keys) > 0
            and all(key in completed_units for key in practice_exercise_keys)
        )
        manually_completed = bool(progress_row.get("is_completed"))
        is_completed = manually_completed or all_practice_exercises_completed
        has_started = bool(progress_row) or bool(seen_units_by_lesson.get(lesson_id)) or completed_count > 0
        percent_complete = 100 if is_completed else (
            round((completed_count / total_units) * 100) if total_units > 0 else 0
        )

        summaries[lesson_id] = {
            "lesson_id": lesson_id,
            "has_started": has_started,
            "percent_complete": percent_complete,
            "is_completed": is_completed,
            "manually_completed": manually_completed,
            "all_practice_exercises_completed": all_practice_exercises_completed,
            "completed_units": completed_count,
            "total_units": total_units,
        }

    return summaries


def handle_options(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if request.method == 'OPTIONS':
            return '', 204
        return f(*args, **kwargs)
    return decorated_function


@routes.route("/api/sync-app-store-membership", methods=["POST"])
@handle_options
def sync_app_store_membership():
    user_id, error_response = _get_authenticated_user_id()
    if error_response:
        return error_response

    payload = request.get_json(silent=True)
    source = payload.get("source") if isinstance(payload, dict) else None

    print(
        f"RevenueCat membership sync requested for user_id={user_id} source={source}",
        flush=True,
    )

    try:
        subscriber_response = fetch_revenuecat_subscriber(user_id)
        subscriber_response["platform_hint"] = _get_platform_hint()
        membership_state = derive_membership_state_from_subscriber(subscriber_response)

        print(
            f"RevenueCat lookup for user_id={user_id} membership_state={membership_state}",
            flush=True,
        )

        updates, update_result, access_sources = update_user_membership(
            user_id,
            membership_state,
            clear_missing_app_store_provider=True,
        )
        if update_result.data == []:
            print(
                f"RevenueCat membership sync failed: user row not found for user_id={user_id}",
                flush=True,
            )
            return jsonify({"error": "User row not found"}), 500

        print(
            "RevenueCat membership sync DB update succeeded "
            f"for user_id={user_id} updates={updates} access_sources={access_sources}",
            flush=True,
        )

        response_body = {
            "success": True,
            "user_id": user_id,
            "has_access": membership_state["has_access"],
            "subscription_status": membership_state["subscription_status"],
            "billing_provider": membership_state["billing_provider"],
            "current_period_end": membership_state["current_period_end"],
            "cancel_at_period_end": membership_state["cancel_at_period_end"],
            "cancel_at": membership_state["cancel_at"],
        }
        if not membership_state["has_revenuecat_history"]:
            response_body["message"] = (
                "No RevenueCat subscriber data found for this user."
            )

        return jsonify(response_body), 200
    except RevenueCatAPIError as exc:
        print(
            f"RevenueCat membership sync API error for user_id={user_id}: {exc}",
            flush=True,
        )
        return jsonify({"error": "RevenueCat API request failed"}), 502
    except Exception as exc:
        print(
            f"RevenueCat membership sync failed for user_id={user_id}: {exc}",
            flush=True,
        )
        return jsonify({"error": "Internal server error"}), 500


@routes.route("/", methods=["GET"])
@handle_options
def home():
    return jsonify({}), 204


@routes.route("/api/pricing", methods=["GET"])
@handle_options
def get_pricing():
    region_key = resolve_region_key()
    tiers_result = (
        supabase
        .table("pricing_tiers")
        .select("billing_period, currency, amount_total, amount_per_month, is_promo, sort_order")
        .eq("active", True)
        .eq("region_key", region_key)
        .order("sort_order", desc=False)
        .execute()
    )

    tiers = tiers_result.data or []
    if not tiers:
        return jsonify({"error": "No active pricing tiers found"}), 404

    currency = tiers[0].get("currency")
    response = {
        "region_key": region_key,
        "currency": currency,
        "plans": [
            {
                "billing_period": tier.get("billing_period"),
                "amount_total": tier.get("amount_total"),
                "amount_per_month": tier.get("amount_per_month"),
                "is_promo": tier.get("is_promo"),
            }
            for tier in tiers
        ],
    }

    return jsonify(response), 200

@routes.route('/api/lessons/<lesson_id>/audio-url', methods=['GET'])
@routes.route('/api/try-lessons/<lesson_id>/audio-url', methods=['GET'])
@handle_options
def get_try_lesson_audio(lesson_id):
    try:
        lesson_result = (
            supabase_admin
            .table("lessons")
            .select("id, stage, level, lesson_order, lesson_external_id, conversation_audio_url")
            .eq("id", lesson_id)
            .limit(1)
            .execute()
        )
        lesson_rows = lesson_result.data or []
        if not lesson_rows:
            return jsonify({"error": "Lesson not found"}), 404

        lesson_row = lesson_rows[0]
        has_access = _is_first_lesson_in_level(supabase_admin, lesson_row)
        guest_revenuecat_user_id = _get_guest_revenuecat_user_id()
        if not has_access and guest_revenuecat_user_id:
            try:
                subscriber_response = fetch_revenuecat_subscriber(guest_revenuecat_user_id)
                has_access = derive_membership_state_from_subscriber(subscriber_response)["has_access"]
            except Exception as e:
                print(f"Guest audio access check error for lesson {lesson_id}: {e}", flush=True)

        if not has_access:
            return jsonify({"error": "Not allowed"}), 403

        cached = _get_try_audio_cache(lesson_id)
        if cached:
            return jsonify(cached), 200

        lesson_external_id = lesson_row.get("lesson_external_id")
        conversation_path = lesson_row.get("conversation_audio_url")

        conversation = {
            "path": conversation_path,
            "signed_url": _sign_audio_path(conversation_path),
        }

        snippets_out = []
        if lesson_external_id:
            items = []
            snippets_result = (
                supabase_admin
                .table("audio_snippets")
                .select("section, seq, storage_path, audio_key")
                .eq("lesson_external_id", lesson_external_id)
                .execute()
            )
            for row in snippets_result.data or []:
                audio_key = row.get("audio_key")
                storage_path = row.get("storage_path")
                if not audio_key or not storage_path:
                    continue
                items.append({
                    "audio_key": audio_key,
                    "section": row.get("section"),
                    "seq": row.get("seq"),
                    "path": storage_path,
                })
            for row in _sign_audio_batch(items):
                snippets_out.append({
                    "audio_key": row.get("audio_key"),
                    "section": row.get("section"),
                    "seq": row.get("seq"),
                    "storage_path": row.get("path"),
                    "signed_url": row.get("signed_url"),
                })

        phrase_ids = []
        phrases_links = (
            supabase_admin
            .table("lesson_phrases")
            .select("phrase_id")
            .eq("lesson_id", lesson_id)
            .execute()
        )
        for row in phrases_links.data or []:
            phrase_id = row.get("phrase_id")
            if phrase_id:
                phrase_ids.append(phrase_id)

        phrases_out = []
        if phrase_ids:
            phrases_result = (
                supabase_admin
                .table("phrases_audio_snippets")
                .select("phrase_id, variant, seq, storage_path, audio_key")
                .in_("phrase_id", phrase_ids)
                .execute()
            )
            items = []
            for row in phrases_result.data or []:
                audio_key = row.get("audio_key")
                storage_path = row.get("storage_path")
                if not audio_key or not storage_path:
                    continue
                items.append({
                    "audio_key": audio_key,
                    "phrase_id": row.get("phrase_id"),
                    "variant": row.get("variant") or 0,
                    "seq": row.get("seq"),
                    "path": storage_path,
                })
            signed_phrases = _sign_audio_batch(items)
            for row in signed_phrases:
                phrases_out.append({
                    "audio_key": row.get("audio_key"),
                    "phrase_id": row.get("phrase_id"),
                    "variant": row.get("variant") or 0,
                    "seq": row.get("seq"),
                    "signed_url": row.get("signed_url"),
                })

        payload = {
            "conversation": conversation,
            "snippets": snippets_out,
            "phrases": phrases_out,
            "expires_in": TRY_AUDIO_TTL_SECONDS,
        }
        _set_try_audio_cache(lesson_id, payload)
        return jsonify(payload), 200

    except Exception as e:
        print(f"Error generating try lesson audio URLs: {e}")
        return jsonify({"error": "Internal server error"}), 500

@routes.route('/api/login', methods=['GET', 'POST'])
@handle_options
def login():
    try:
        data = request.json
        email = data.get('email')
        password = data.get('password')

        if not email or not password:
            return jsonify({
                "error": "MISSING_FIELDS",
                "message": "Email and password are required."
            }), 400

        response = create_auth_client().auth.sign_in_with_password({
            "email": email,
            "password": password
        })

        if hasattr(response, "error") and response.error:
            error_message = str(response.error)
            if "invalid login credentials" in error_message.lower():
                return jsonify({
                    "error": "INVALID_CREDENTIALS",
                    "message": "Invalid email or password."
                }), 401
            return jsonify({
                "error": "AUTH_ERROR",
                "message": error_message or "Authentication failed."
            }), 401

        session_data = {
            "access_token": response.session.access_token,
            "refresh_token": response.session.refresh_token,
            "user": {
                "id": response.user.id,
                "email": response.user.email,
            }
        }

        return jsonify({"message": "Login successful!", "session": session_data}), 200

    except Exception as e:
        print(f"Error: {e}")
        return jsonify({
            "error": "SERVER_ERROR",
            "message": "Internal server error."
        }), 500


@routes.route('/api/user/profile', methods=['GET'])
@handle_options
def get_user_profile():
    request_start = time.perf_counter()
    request_id = f"{int(time.time() * 1000) % 1000000}"
    auth_ms = 0
    user_query_ms = 0
    progress_query_ms = 0

    try:
        # Get authorization header
        auth_header = request.headers.get('Authorization')
        if not auth_header or not auth_header.startswith('Bearer '):
            return jsonify({"error": "Authorization token required"}), 401

        access_token = auth_header.split(' ')[1]

        # Get the authenticated user
        auth_start = time.perf_counter()
        user_response = create_auth_client().auth.get_user(access_token)
        auth_ms = _elapsed_ms(auth_start)

        if not user_response.user:
            print(
                f"[user-profile] request_id={request_id} auth_ms={auth_ms} "
                f"invalid_token=true total_ms={_elapsed_ms(request_start)}",
                flush=True,
            )
            return jsonify({"error": "Invalid token"}), 401

        user_id = user_response.user.id

        # Fetch user data from users table
        user_query_start = time.perf_counter()
        result = (
            supabase.table('users')
            .select(
                'id, username, email, avatar_image, is_admin, created_at, password_hash'
            )
            .eq('id', user_id)
            .execute()
        )
        user_query_ms = _elapsed_ms(user_query_start)

        if not result.data:
            print(
                f"[user-profile] request_id={request_id} auth_ms={auth_ms} "
                f"user_query_ms={user_query_ms} not_found=true "
                f"total_ms={_elapsed_ms(request_start)}",
                flush=True,
            )
            return jsonify({"error": "User not found"}), 404

        user_data = result.data[0]

        created_at = user_data.get("created_at")
        if created_at:
            try:
                created_at_datetime = datetime.fromisoformat(
                    str(created_at).replace("Z", "+00:00")
                )
                if created_at_datetime.tzinfo is None:
                    created_at_datetime = created_at_datetime.replace(tzinfo=timezone.utc)
                account_age = datetime.now(timezone.utc) - created_at_datetime
                if timedelta(0) <= account_age <= timedelta(hours=24):
                    capture_posthog_event(
                        user_id,
                        "sign_up_completed",
                        timestamp=str(created_at),
                        properties={
                            "$insert_id": f"signup:{user_id}",
                            "method": "authenticated_profile",
                        },
                        person_properties={
                            "email": user_data.get("email"),
                            "username": user_data.get("username"),
                            "signed_up_at": str(created_at),
                            "is_admin": user_data.get("is_admin") is True,
                        },
                    )
            except (TypeError, ValueError):
                print(
                    f"[user-profile] invalid created_at for analytics user_id={user_id}",
                    flush=True,
                )

        # Count completed lessons from user_lesson_progress table
        lessons_complete = 0
        try:
            progress_query_start = time.perf_counter()
            progress_result = (
                supabase.table('user_lesson_progress')
                .select('id', count='exact')
                .eq('user_id', user_id)
                .eq('is_completed', True)
                .execute()
            )
            progress_query_ms = _elapsed_ms(progress_query_start)
            lessons_complete = progress_result.count if progress_result.count is not None else 0
        except Exception as e:
            progress_query_ms = _elapsed_ms(progress_query_start)
            print(f"Warning: Could not fetch lesson progress: {e}")
            # Use fallback value of 0 if query fails

        # Prepare profile response with username fallback to email
        profile = {
            "id": user_data.get("id"),
            "name": user_data.get("username") or user_data.get("email", "User"),
            "username": user_data.get("username"),
            "email": user_data.get("email"),
            "avatar_image": user_data.get("avatar_image"),
            "has_password": bool(
                user_data.get("password_hash")
                and user_data.get("password_hash") != "pending_onboarding"
            ),
            "is_admin": user_data.get("is_admin", False),
            "created_at": user_data.get("created_at"),
            "lessons_complete": lessons_complete
        }

        print(
            f"[user-profile] request_id={request_id} auth_ms={auth_ms} "
            f"user_query_ms={user_query_ms} progress_query_ms={progress_query_ms} "
            f"total_ms={_elapsed_ms(request_start)}",
            flush=True,
        )
        return jsonify({"profile": profile}), 200

    except Exception as e:
        print(
            f"Error fetching user profile request_id={request_id} "
            f"auth_ms={auth_ms} user_query_ms={user_query_ms} "
            f"progress_query_ms={progress_query_ms} "
            f"total_ms={_elapsed_ms(request_start)}: {e}",
            flush=True,
        )
        return jsonify({"error": "Internal server error"}), 500


@routes.route('/api/user/password', methods=['POST'])
@handle_options
def update_user_password():
    auth_header = request.headers.get('Authorization', '')
    if not auth_header.startswith('Bearer '):
        return jsonify({"error": "Authorization token required"}), 401

    data = request.get_json(silent=True) or {}
    new_password = data.get('new_password')
    current_password = data.get('current_password')
    if not isinstance(new_password, str) or (
        len(new_password) < 8
        or not re.search(r'[A-Z]', new_password)
        or not re.search(r'[a-z]', new_password)
        or not re.search(r'\d', new_password)
        or not re.search(r'[!@#$%^&*(),.?":{}|<>_;\'\-+=/\\[\]~`]', new_password)
    ):
        return jsonify({"error": "Password does not meet the requirements"}), 400

    try:
        auth_user = create_auth_client().auth.get_user(auth_header.split(' ', 1)[1]).user
        if not auth_user:
            return jsonify({"error": "Invalid token"}), 401

        result = (
            supabase_admin.table('users')
            .select('password_hash')
            .eq('id', auth_user.id)
            .maybe_single()
            .execute()
        )
        if not result.data:
            return jsonify({"error": "User not found"}), 404

        has_password = bool(
            result.data.get('password_hash')
            and result.data.get('password_hash') != 'pending_onboarding'
        )
        if has_password:
            if not isinstance(current_password, str) or not current_password:
                return jsonify({"error": "Current password is required"}), 400
            if not auth_user.email:
                return jsonify({"error": "No email address is linked to this account"}), 400
            try:
                confirmation = create_auth_client().auth.sign_in_with_password({
                    'email': auth_user.email,
                    'password': current_password,
                })
                if not confirmation.user or confirmation.user.id != auth_user.id:
                    return jsonify({"error": "Current password is incorrect"}), 401
            except Exception:
                return jsonify({"error": "Current password is incorrect"}), 401
        else:
            provider = (auth_user.app_metadata or {}).get('provider')
            if provider not in ('google', 'apple'):
                return jsonify({"error": "Password setup is unavailable for this sign-in method"}), 403
            last_sign_in = auth_user.last_sign_in_at
            if not last_sign_in:
                return jsonify({"error": "Sign in again before setting a password"}), 403
            if isinstance(last_sign_in, str):
                last_sign_in = datetime.fromisoformat(last_sign_in.replace('Z', '+00:00'))
            if last_sign_in.tzinfo is None:
                last_sign_in = last_sign_in.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) - last_sign_in > timedelta(hours=24):
                return jsonify({"error": "Sign in again before setting a password"}), 403

        supabase_admin.auth.admin.update_user_by_id(auth_user.id, {"password": new_password})
        supabase_admin.table('users').update({
            'password_hash': 'set_in_profile'
        }).eq('id', auth_user.id).execute()
        return jsonify({"has_password": True}), 200
    except Exception as error:
        print(f"Error updating user password: {error}")
        return jsonify({"error": "Could not update password. Please try again."}), 500


@routes.route('/api/user/profile', methods=['PUT'])
@handle_options
def update_user_profile():
    try:
        # Get authorization header
        auth_header = request.headers.get('Authorization')
        if not auth_header or not auth_header.startswith('Bearer '):
            return jsonify({"error": "Authorization token required"}), 401

        access_token = auth_header.split(' ')[1]

        # Get the authenticated user - handle potential session issues from OTP flow
        try:
            user_response = create_auth_client().auth.get_user(access_token)

            if not user_response.user:
                return jsonify({"error": "Invalid token"}), 401

            user_id = user_response.user.id

        except Exception as auth_error:
            print(f"Auth error with get_user: {auth_error}")
            # Fallback - try to decode the JWT to get user info
            try:
                import jwt
                # Decode without verification since we trust our own tokens in this flow
                decoded = jwt.decode(access_token, options={"verify_signature": False})
                user_id = decoded.get('sub')
                if not user_id:
                    return jsonify({"error": "Invalid token format"}), 401
            except Exception as jwt_error:
                print(f"JWT decode error: {jwt_error}")
                return jsonify({"error": "Invalid token"}), 401

        # Get request data
        data = request.json
        username = data.get('username')
        avatar_image = data.get('avatar_image')
        onboarding_completed = data.get('onboarding_completed')

        # Validate required fields
        if not username:
            return jsonify({"error": "Username is required"}), 400

        # Update user data in users table
        update_data = {
            "username": username.strip()
        }

        # Only update avatar_image if provided
        if avatar_image:
            update_data["avatar_image"] = avatar_image

        # Allow marking onboarding as complete (one-way)
        if onboarding_completed is True:
            update_data["onboarding_completed"] = True

        result = supabase.table('users').update(update_data).eq('id', user_id).execute()

        if not result.data:
            return jsonify({"error": "Failed to update profile"}), 400

        return jsonify({
            "message": "Profile updated successfully",
            "profile": {
                "username": username,
                "avatar_image": avatar_image
            }
        }), 200

    except Exception as e:
        print(f"Error updating user profile: {e}")
        return jsonify({"error": "Internal server error"}), 500


@routes.route('/api/user/completed-lessons', methods=['GET'])
@handle_options
def get_completed_lessons():
    request_start = time.perf_counter()
    request_id = f"{int(time.time() * 1000) % 1000000}"
    auth_ms = 0
    progress_query_ms = 0

    try:
        # Get authorization header
        auth_header = request.headers.get('Authorization')
        if not auth_header or not auth_header.startswith('Bearer '):
            return jsonify({"error": "Authorization token required"}), 401

        access_token = auth_header.split(' ')[1]

        # Get the authenticated user
        auth_start = time.perf_counter()
        user_response = create_auth_client().auth.get_user(access_token)
        auth_ms = _elapsed_ms(auth_start)

        if not user_response.user:
            print(
                f"[completed-lessons] request_id={request_id} auth_ms={auth_ms} "
                f"invalid_token=true total_ms={_elapsed_ms(request_start)}",
                flush=True,
            )
            return jsonify({"error": "Invalid token"}), 401

        user_id = user_response.user.id

        # Fetch completed lessons from user_lesson_progress table
        completed_lessons = []
        try:
            progress_query_start = time.perf_counter()
            progress_result = supabase.table('user_lesson_progress').select('*, lessons(*)').eq('user_id', user_id).eq('is_completed', True).execute()
            progress_query_ms = _elapsed_ms(progress_query_start)
            completed_lessons = progress_result.data if progress_result.data else []
        except Exception as e:
            progress_query_ms = _elapsed_ms(progress_query_start)
            print(
                f"Warning: Could not fetch completed lessons request_id={request_id} "
                f"progress_query_ms={progress_query_ms}: {e}",
                flush=True,
            )
            # Return empty list if query fails

        print(
            f"[completed-lessons] request_id={request_id} auth_ms={auth_ms} "
            f"progress_query_ms={progress_query_ms} completed_count={len(completed_lessons)} "
            f"total_ms={_elapsed_ms(request_start)}",
            flush=True,
        )
        return jsonify({"completed_lessons": completed_lessons}), 200

    except Exception as e:
        print(
            f"Error fetching completed lessons request_id={request_id} "
            f"auth_ms={auth_ms} progress_query_ms={progress_query_ms} "
            f"total_ms={_elapsed_ms(request_start)}: {e}",
            flush=True,
        )
        return jsonify({"error": "Internal server error"}), 500


@routes.route('/api/user/next-lesson', methods=['GET'])
@handle_options
def get_next_lesson():
    try:
        # Get authorization header
        auth_header = request.headers.get('Authorization')
        if not auth_header or not auth_header.startswith('Bearer '):
            return jsonify({"error": "Authorization token required"}), 401

        access_token = auth_header.split(' ')[1]

        # Get the authenticated user
        user_response = create_auth_client().auth.get_user(access_token)

        if not user_response.user:
            return jsonify({"error": "Invalid token"}), 401

        user_id = user_response.user.id

        # Find the highest completed lesson (by level and lesson_order)
        try:
            completed_result = supabase.table('user_lesson_progress').select('*, lessons(level, lesson_order, stage, title, title_th)').eq('user_id', user_id).eq('is_completed', True).execute()
            completed_lessons = completed_result.data if completed_result.data else []

            if not completed_lessons:
                # No completed lessons, find the very first lesson (Beginner Level 1 Lesson 1)
                first_lesson_result = supabase.table('lessons').select('*').eq('stage', 'Beginner').eq('level', 1).eq('lesson_order', 1).limit(1).execute()
                if first_lesson_result.data:
                    first_lesson = first_lesson_result.data[0]
                    return jsonify({
                        "next_lesson": {
                            "level": first_lesson.get("level"),
                            "lesson_order": first_lesson.get("lesson_order"),
                            "title": first_lesson.get("title"),
                            "stage": first_lesson.get("stage"),
                            "formatted": f"Level {first_lesson.get('level')} • Lesson {first_lesson.get('lesson_order')}"
                        }
                    }), 200
                else:
                    # Fallback: try to find the first lesson in Beginner stage, level 1
                    fallback_result = supabase.table('lessons').select('*').eq('stage', 'Beginner').order('level, lesson_order').limit(1).execute()
                    if fallback_result.data:
                        first_lesson = fallback_result.data[0]
                        return jsonify({
                            "next_lesson": {
                                "level": first_lesson.get("level"),
                                "lesson_order": first_lesson.get("lesson_order"),
                                "title": first_lesson.get("title"),
                                "stage": first_lesson.get("stage"),
                                "formatted": f"Level {first_lesson.get('level')} • Lesson {first_lesson.get('lesson_order')}"
                            }
                        }), 200
                    else:
                        return jsonify({"next_lesson": None}), 200

            # Find the highest level and lesson_order among completed lessons
            highest_level = 0
            highest_lesson_order = 0
            highest_stage = "Beginner"

            for progress in completed_lessons:
                lesson = progress.get('lessons', {})
                level = lesson.get('level', 0)
                lesson_order = lesson.get('lesson_order', 0)
                stage = lesson.get('stage', 'Beginner')

                if level > highest_level or (level == highest_level and lesson_order > highest_lesson_order):
                    highest_level = level
                    highest_lesson_order = lesson_order
                    highest_stage = stage

            # Find the next lesson after the highest completed one
            # First try to find the next lesson in the same level
            next_lesson_result = supabase.table('lessons').select('*').eq('level', highest_level).eq('stage', highest_stage).gt('lesson_order', highest_lesson_order).order('lesson_order').limit(1).execute()

            if next_lesson_result.data:
                next_lesson = next_lesson_result.data[0]
            else:
                # No more lessons in this level, try the next level in the same stage
                next_level_result = supabase.table('lessons').select('*').eq('stage', highest_stage).gt('level', highest_level).order('level, lesson_order').limit(1).execute()

                if next_level_result.data:
                    next_lesson = next_level_result.data[0]
                else:
                    # No more lessons in this stage, try the next stage
                    stage_order = ['Beginner', 'Intermediate', 'Advanced', 'Expert']
                    current_stage_index = stage_order.index(highest_stage) if highest_stage in stage_order else 0

                    if current_stage_index < len(stage_order) - 1:
                        next_stage = stage_order[current_stage_index + 1]
                        next_stage_result = supabase.table('lessons').select('*').eq('stage', next_stage).order('level, lesson_order').limit(1).execute()

                        if next_stage_result.data:
                            next_lesson = next_stage_result.data[0]
                        else:
                            return jsonify({"next_lesson": None}), 200
                    else:
                        return jsonify({"next_lesson": None}), 200

            return jsonify({
                "next_lesson": {
                    "level": next_lesson.get("level"),
                    "lesson_order": next_lesson.get("lesson_order"),
                    "title": next_lesson.get("title"),
                    "stage": next_lesson.get("stage"),
                    "formatted": f"Level {next_lesson.get('level')} • Lesson {next_lesson.get('lesson_order')}"
                }
            }), 200

        except Exception as e:
            print(f"Warning: Could not fetch next lesson: {e}")
            return jsonify({"next_lesson": None}), 200

    except Exception as e:
        print(f"Error fetching next lesson: {e}")
        return jsonify({"error": "Internal server error"}), 500


@routes.route('/api/user/pathway-lessons', methods=['GET'])
@handle_options
def get_pathway_lessons():
    request_start = time.perf_counter()
    request_id = f"{int(time.time() * 1000) % 1000000}"

    try:
        # Get authorization header
        auth_header = request.headers.get('Authorization')
        if not auth_header or not auth_header.startswith('Bearer '):
            return jsonify({"error": "Authorization token required"}), 401

        access_token = auth_header.split(' ')[1]

        # Get the authenticated user
        auth_start = time.perf_counter()
        user_response = create_auth_client().auth.get_user(access_token)
        auth_ms = _elapsed_ms(auth_start)

        if not user_response.user:
            print(
                f"[pathway-lessons] request_id={request_id} auth_ms={auth_ms} invalid_token=true total_ms={_elapsed_ms(request_start)}",
                flush=True,
            )
            return jsonify({"error": "Invalid token"}), 401

        user_id = user_response.user.id

        # Resume the latest active lesson until it is completed. Completion is
        # the only event that advances the pathway card to the following lesson.
        try:
            progress_start = time.perf_counter()
            progress_result = (
                supabase.table('user_lesson_progress')
                .select('lesson_id, is_completed, started_at, completed_at, last_visited_at')
                .eq('user_id', user_id)
                .execute()
            )
            progress_query_ms = _elapsed_ms(progress_start)
            progress_rows = progress_result.data if progress_result.data else []

            compute_start = time.perf_counter()
            cached_lessons = _get_cached_pathway_lessons()
            ordered_lessons = cached_lessons["ordered_lessons"]
            lesson_index_by_id = cached_lessons["lesson_index_by_id"]
            lessons_query_ms = cached_lessons["query_ms"]
            lessons_cache_hit = cached_lessons["cache_hit"]

            start_index = _get_pathway_start_index(
                progress_rows,
                lesson_index_by_id,
            )

            pathway_lessons = ordered_lessons[start_index:start_index + 5]
            compute_ms = _elapsed_ms(compute_start)

            print(
                "[pathway-lessons] "
                f"request_id={request_id} "
                f"auth_ms={auth_ms} "
                f"progress_query_ms={progress_query_ms} "
                f"progress_count={len(progress_rows)} "
                f"lessons_query_ms={lessons_query_ms} "
                f"lessons_cache_hit={lessons_cache_hit} "
                f"lesson_count={len(ordered_lessons)} "
                f"compute_ms={compute_ms} "
                f"pathway_count={len(pathway_lessons)} "
                f"total_ms={_elapsed_ms(request_start)}",
                flush=True,
            )

            return jsonify({"pathway_lessons": pathway_lessons}), 200

        except Exception as e:
            print(
                f"Warning: Could not fetch pathway lessons request_id={request_id} total_ms={_elapsed_ms(request_start)}: {e}",
                flush=True,
            )
            return jsonify({"pathway_lessons": []}), 200

    except Exception as e:
        print(
            f"Error fetching pathway lessons request_id={request_id} total_ms={_elapsed_ms(request_start)}: {e}",
            flush=True,
        )
        return jsonify({"error": "Internal server error"}), 500



@routes.route('/api/signup-email', methods=['POST'])
@handle_options
def signup_email():
    """Send a generic, rate-limited magic link response for signup or sign-in."""
    data = request.get_json(silent=True) or {}
    email = _normalize_email(data.get("email"))

    if not email:
        return jsonify({"error": "Email is required"}), 400

    email_regex = r'^[^\s@]+@[^\s@]+\.[^\s@]+$'
    if not re.match(email_regex, email):
        return jsonify({"error": "Please enter a valid email address"}), 400

    try:
        client_ip = _request_client_ip()
        email_allowed = _consume_signup_rate_limit(
            _signup_rate_limit_key("email", email),
            SIGNUP_RATE_LIMIT_PER_EMAIL,
        )
        ip_allowed = _consume_signup_rate_limit(
            _signup_rate_limit_key("ip", client_ip),
            SIGNUP_RATE_LIMIT_PER_IP,
        )
    except Exception as rate_limit_error:
        # Fail closed if the shared limiter is unavailable; otherwise a database
        # outage could silently remove abuse protection.
        print(f"Signup rate limiter unavailable: {rate_limit_error}")
        return jsonify({
            "error": "Signup is temporarily unavailable. Please try again later."
        }), 503

    if not email_allowed or not ip_allowed:
        return jsonify({
            "message": SIGNUP_EMAIL_RESPONSE,
            "email_sent": False,
        }), 429

    try:
        response = create_auth_client().auth.sign_in_with_otp({
            "email": email,
            "options": {
                "email_redirect_to": Config.AUTH_CALLBACK_URL,
                "should_create_user": True,
            },
        })

        if hasattr(response, "error") and response.error:
            # Keep the public response generic so auth state cannot be inferred.
            print(f"Supabase magic-link request failed: {response.error}")

        return jsonify({
            "message": SIGNUP_EMAIL_RESPONSE,
            "email_sent": True,
        }), 200

    except Exception as e:
        # Supabase may raise for an existing user, SMTP failure, or its own rate
        # limit. None of those details should disclose account state publicly.
        print(f"Error requesting signup magic link: {e}")
        return jsonify({
            "message": SIGNUP_EMAIL_RESPONSE,
            "email_sent": True,
        }), 200



@routes.route('/api/confirm-email', methods=['POST'])
@handle_options
def confirm_email():
    """Handle email confirmation and create user record in database"""
    data = request.get_json(silent=True) or {}
    auth_header = request.headers.get("Authorization", "")
    bearer_token = (
        auth_header.split(" ", 1)[1]
        if auth_header.startswith("Bearer ")
        else None
    )
    # Keep accepting the JSON token for the currently deployed web/mobile
    # clients while new clients use the Authorization header.
    access_token = bearer_token or data.get("access_token")

    if not access_token:
        return jsonify({"error": "Access token is required"}), 400

    try:
        # Get user info from Supabase using the access token
        user_response = create_auth_client().auth.get_user(access_token)

        if not user_response.user:
            return jsonify({"error": "Invalid access token"}), 400

        user_id = user_response.user.id
        user_email = user_response.user.email

        # Check if user record already exists in our database
        existing_user = supabase.table('users').select('*').eq('id', user_id).execute()

        if not existing_user.data:
            # Create user record in users table and mark verified
            user_insert_result = supabase.table('users').insert({
                'id': user_id,
                'email': user_email,
                'username': user_email,  # Default username to email, can be changed in onboarding
                'password_hash': 'pending_onboarding',  # Flag that email is confirmed but password needs to be set
                'is_verified': True
            }).execute()

            if not user_insert_result.data:
                print(f"Warning: User record creation may have failed for {user_email}")
        else:
            # Ensure existing user is marked verified
            try:
                supabase.table('users').update({
                    'is_verified': True
                }).eq('id', user_id).execute()
            except Exception as upd_e:
                print(f"Warning: failed to update existing user's is_verified: {upd_e}")

        return jsonify({
            "message": "Email confirmed successfully!",
            "user_id": user_id,
            "ready_for_onboarding": True
        }), 200

    except Exception as e:
        print(f"Error in email confirmation: {e}")
        return jsonify({"error": "An unexpected error occurred. Please try again."}), 500

@routes.route('/api/set-password', methods=['POST'])
@handle_options
def set_password():
    """Set password for user during onboarding (after email confirmation)"""
    data = request.json

    # Get authorization header with access token
    auth_header = request.headers.get('Authorization')
    if not auth_header or not auth_header.startswith('Bearer '):
        return jsonify({"error": "Authorization token required"}), 401

    access_token = auth_header.split(' ')[1]
    password = data.get('password')

    if not password:
        return jsonify({"error": "Password is required"}), 400

    if (
        len(password) < 8
        or not re.search(r"[A-Z]", password)
        or not re.search(r"[a-z]", password)
        or not re.search(r"\d", password)
        or not re.search(r'[!@#$%^&*(),.?":{}|<>_;\'\-+=/\\[\]~`]', password)
    ):
        return jsonify({
            "error": (
                "Password must be at least 8 characters and include uppercase "
                "and lowercase letters, a number, and a special character"
            )
        }), 400

    try:
        # Get the authenticated user
        user_response = create_auth_client().auth.get_user(access_token)

        if not user_response.user:
            return jsonify({"error": "Invalid access token"}), 401

        user_id = user_response.user.id
        user_email = user_response.user.email

        # Update the user's password using Supabase admin API
        try:
            password_update_response = supabase_admin.auth.admin.update_user_by_id(
                user_id,
                {"password": password}
            )

            if hasattr(password_update_response, "error") and password_update_response.error:
                print("Error updating password:", password_update_response.error)
                return jsonify({"error": "Failed to update password"}), 400

        except Exception as password_error:
            print(f"Error updating password with admin API: {password_error}")
            return jsonify({"error": "Failed to update password"}), 400

        # Ensure a user record exists and mark password as set
        existing_user = supabase.table('users').select('*').eq('id', user_id).execute()
        if existing_user.data:
            supabase.table('users').update({
                'password_hash': 'set_by_user_in_onboarding'
            }).eq('id', user_id).execute()
        else:
            supabase.table('users').insert({
                'id': user_id,
                'email': user_email,
                'username': user_email,
                'password_hash': 'set_by_user_in_onboarding'
            }).execute()

        # Now sign in the user with their new password to get a fresh, valid session
        try:
            login_response = create_auth_client().auth.sign_in_with_password({
                "email": user_email,
                "password": password
            })

            if hasattr(login_response, "error") and login_response.error:
                print("Error signing in after password set:", login_response.error)
                # Password was set successfully, but login failed - still return success
                return jsonify({
                    "message": "Password set successfully!",
                    "password_updated": True
                }), 200

            # Return the fresh session data for the frontend to use
            return jsonify({
                "message": "Password set successfully!",
                "password_updated": True,
                "session": {
                    "access_token": login_response.session.access_token,
                    "refresh_token": login_response.session.refresh_token,
                    "user": {
                        "id": login_response.user.id,
                        "email": login_response.user.email
                    }
                }
            }), 200

        except Exception as login_error:
            print(f"Error creating fresh session after password set: {login_error}")
            # Password was set successfully, return success even if session refresh failed
            return jsonify({
                "message": "Password set successfully!",
                "password_updated": True
            }), 200

    except Exception as e:
        print(f"Error in set password: {e}")
        return jsonify({"error": "An unexpected error occurred. Please try again."}), 500

@routes.route('/api/complete-signup', methods=['POST'])
@handle_options
def complete_signup():
    """Complete the signup process - this creates the real account after onboarding"""
    data = request.json

    email = data.get('email')
    password = data.get('password')
    username = data.get('username')
    avatar_image = data.get('avatar_image')

    if not all([email, password, username]):
        return jsonify({"error": "Email, password, and username are required"}), 400

    if len(password) < 8:
        return jsonify({"error": "Password must be at least 8 characters long"}), 400

    try:
        # Check if there's a pending user record for this email
        pending_user = supabase.table('users').select('*').eq('email', email).eq('password_hash', 'pending_onboarding').execute()

        if not pending_user.data:
            return jsonify({"error": "No pending signup found for this email. Please start the signup process again."}), 400

        user_record = pending_user.data[0]
        user_id = user_record['id']

        # Update the user's password in Supabase auth using admin API
        try:
            admin_response = supabase_admin.auth.admin.update_user_by_id(
                user_id,
                {"password": password}
            )

            if hasattr(admin_response, "error") and admin_response.error:
                print("Error updating password:", admin_response.error)
                return jsonify({"error": "Failed to set password"}), 400

        except Exception as password_error:
            print(f"Password update error: {password_error}")
            return jsonify({"error": "Failed to set password. Please try again."}), 400

        # Update user record in users table to mark onboarding as complete
        update_result = supabase.table('users').update({
            'username': username,
            'avatar_image': avatar_image,
            'password_hash': 'set_during_onboarding',
            'onboarding_completed': True
        }).eq('id', user_id).execute()

        if not update_result.data:
            print(f"Warning: User record update may have failed for {email}")

        # Now sign them in to get a proper session
        signin_response = create_auth_client().auth.sign_in_with_password({
            "email": email,
            "password": password
        })

        if hasattr(signin_response, "error") and signin_response.error:
            # Account was created but signin failed - they can still login manually
            return jsonify({
                "message": "Account created successfully! Please log in.",
                "account_created": True,
                "signin_required": True
            }), 200

        # Return session data for immediate login
        session_data = {
            "access_token": signin_response.session.access_token,
            "refresh_token": signin_response.session.refresh_token,
            "user": {
                "id": signin_response.user.id,
                "email": signin_response.user.email,
            }
        }

        return jsonify({
            "message": "Account created successfully!",
            "session": session_data,
            "account_created": True
        }), 200

    except Exception as e:
        print(f"Error completing signup: {e}")
        return jsonify({"error": "An unexpected error occurred. Please try again."}), 500

@routes.route('/api/delete_account', methods=['DELETE'])
@handle_options
def delete_account():
    try:
        data = request.json
        access_token = data.get('access_token')

        if not access_token:
            return jsonify({"error": "Access token is required"}), 400

        # Fetch the user's details using the access token
        user_response = create_auth_client().auth.get_user(access_token)

        if user_response.user is None:
            return jsonify({"error": "Unable to retrieve user details. User may not exist."}), 401

        user_id = user_response.user.id

        # Storage objects are not removed by database cascades. Delete them
        # while the attempt rows and their object paths are still available.
        delete_user_audio(str(user_id), client=supabase_admin)
        delete_user_history(str(user_id), client=supabase_admin)

        # Delete the user from auth.users
        supabase_admin.auth.admin.delete_user(user_id)

        # Delete the user from the public.users table
        supabase_admin.table("users").delete().eq("id", user_id).execute()

        # # Check if the delete action was successful
        # if delete_response is None or delete_response.error:
        #     return jsonify({"error": "Failed to delete the user."}), 400

        # Return a success message immediately
        return jsonify({"message": "Account deleted successfully."}), 200


    except Exception as e:
        print(f"Error: {e}")
        return jsonify({"error": "Internal server error"}), 500


@routes.route("/contact", methods=["POST"])
@handle_options
def contact():
    data = request.get_json()
    name = (data.get("name") or "").strip()
    email = (data.get("email") or "").strip()
    message = (data.get("message") or "").strip()

    if not (name and email and message):
        return jsonify({"message": "Missing required fields"}), 400

    if not Config.POSTMARK_SERVER_TOKEN or not Config.POSTMARK_FROM or not Config.POSTMARK_TO:
        print("[contact] Missing Postmark config values.")
        return jsonify({"message": "Email service not configured."}), 500

    # Simple per-email rate limit: 5 messages per 24 hours.
    try:
        cutoff = datetime.now(timezone.utc) - timedelta(days=1)
        rate_limit_result = (
            supabase.table("contact_messages")
            .select("id", count="exact")
            .eq("email", email)
            .gte("created_at", cutoff.isoformat())
            .execute()
        )
        recent_count = rate_limit_result.count or 0
        if recent_count >= 5:
            return jsonify({"message": "Too many messages sent from this email. Please try again later."}), 429
    except Exception as e:
        print("[contact] Rate limit check failed:", e)

    body = (
        "You have a new message from your contact form:\n\n"
        f"Name: {name}\n"
        f"Email: {email}\n\n"
        "Message:\n"
        f"{message}\n"
    )

    payload = {
        "From": Config.POSTMARK_FROM,
        "To": Config.POSTMARK_TO,
        "Subject": "New Contact Form Submission",
        "TextBody": body,
        "ReplyTo": email
    }

    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "X-Postmark-Server-Token": Config.POSTMARK_SERVER_TOKEN
    }

    try:
        response = requests.post("https://api.postmarkapp.com/email", json=payload, headers=headers, timeout=10)
        if response.ok:
            try:
                forwarded_for = request.headers.get("X-Forwarded-For", "")
                ip_address = (forwarded_for.split(",")[0].strip() if forwarded_for else request.remote_addr)
                user_agent = request.headers.get("User-Agent")
                supabase.table("contact_messages").insert({
                    "email": email,
                    "ip_address": ip_address,
                    "user_agent": user_agent,
                    "message": message
                }).execute()
            except Exception as e:
                print("[contact] Failed to log contact message:", e)
            return jsonify({"message": "Email sent successfully!"}), 200
        return jsonify({"message": "Failed to send email."}), 500
    except Exception as e:
        print("Error sending email:", e)
        return jsonify({"message": "Failed to send email."}), 500


@routes.route("/api/notify-comment", methods=["POST"])
@handle_options
def notify_comment():
    data = request.get_json() or {}
    comment_id = (data.get("comment_id") or "").strip()

    if not comment_id:
        return jsonify({"error": "comment_id is required"}), 400

    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        return jsonify({"error": "Authorization token required"}), 401

    print(f"[notify-comment] Request for comment_id={comment_id}")

    access_token = auth_header.split(" ")[1]
    user_response = create_auth_client().auth.get_user(access_token)
    if not user_response.user:
        return jsonify({"error": "Invalid token"}), 401

    print(f"[notify-comment] Auth user={user_response.user.id}")

    if not Config.POSTMARK_SERVER_TOKEN or not Config.POSTMARK_FROM:
        print("[notify-comment] Missing Postmark config values.")
        return jsonify({"error": "Email service not configured."}), 500

    try:
        comment_result = (
            supabase_admin.table("comments")
            .select(
                "id, body, body_th, created_at, lesson_id, user_id,"
                " lessons(title, level, lesson_order, stage),"
                " users(username, email, is_admin)"
            )
            .eq("id", comment_id)
            .single()
            .execute()
        )
    except Exception as e:
        print("[notify-comment] Failed to fetch comment:", e)
        return jsonify({"error": "Failed to fetch comment"}), 500

    comment = comment_result.data if comment_result else None
    if not comment:
        return jsonify({"error": "Comment not found"}), 404

    if comment.get("user_id") != user_response.user.id:
        return jsonify({"error": "Not authorized to notify this comment"}), 403

    commenter = comment.get("users") or {}
    if commenter.get("is_admin"):
        print("[notify-comment] Skipped admin comment")
        return jsonify({"message": "Skipped admin comment"}), 200

    lesson = comment.get("lessons") or {}
    lesson_title = lesson.get("title") or "Lesson"
    lesson_level = lesson.get("level")
    lesson_order = lesson.get("lesson_order")
    lesson_stage = lesson.get("stage")
    lesson_label_parts = [lesson_title]
    if lesson_stage or lesson_level or lesson_order:
        label_bits = []
        if lesson_stage:
            label_bits.append(str(lesson_stage))
        if lesson_level:
            label_bits.append(f"Level {lesson_level}")
        if lesson_order:
            label_bits.append(f"Lesson {lesson_order}")
        lesson_label_parts.append(f"({', '.join(label_bits)})")
    lesson_label = " ".join(lesson_label_parts)

    lesson_url = f"{Config.FRONTEND_URL.rstrip('/')}/lesson/{comment.get('lesson_id')}"
    commenter_name = commenter.get("username") or commenter.get("email") or "Anonymous"
    comment_body = comment.get("body") or ""
    comment_body_th = comment.get("body_th") or ""
    body_parts = [
        "New comment posted:",
        "",
        f"From: {commenter_name}",
        f"Email: {commenter.get('email') or 'Unknown'}",
        f"Lesson: {lesson_label}",
        f"Link: {lesson_url}",
        "",
        "Comment:",
        comment_body,
    ]
    if comment_body_th:
        body_parts += ["", "Comment (TH):", comment_body_th]

    payload = {
        "From": Config.POSTMARK_FROM,
        "To": Config.POSTMARK_TO or Config.RECIPIENT_EMAIL,
        "Subject": f"New comment on {lesson_title}",
        "TextBody": "\n".join(body_parts),
        "ReplyTo": commenter.get("email") or None,
    }

    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "X-Postmark-Server-Token": Config.POSTMARK_SERVER_TOKEN,
    }

    try:
        response = requests.post(
            "https://api.postmarkapp.com/email",
            json=payload,
            headers=headers,
            timeout=10,
        )
        if response.ok:
            print("[notify-comment] Postmark ok")
            return jsonify({"message": "Notification sent"}), 200
        print("[notify-comment] Postmark failed:", response.status_code, response.text)
        return jsonify({"error": "Failed to send email"}), 500
    except Exception as e:
        print("[notify-comment] Error sending email:", e)
        return jsonify({"error": "Failed to send email"}), 500


@routes.route("/api/lessons/<lesson_id>/resolved", methods=["GET"])
@handle_options
def get_lesson_resolved(lesson_id):
    route_start = time.perf_counter()
    lang = (request.args.get("lang") or "en").lower()
    if lang not in ("en", "th"):
        return jsonify({"error": "lang must be 'en' or 'th'"}), 400

    # Check if user is authenticated and has paid access
    is_locked = True
    user_id = None
    lesson_row = None
    guest_revenuecat_user_id = _get_guest_revenuecat_user_id()

    auth_header = request.headers.get('Authorization')
    auth_ms = 0
    if auth_header and auth_header.startswith('Bearer '):
        try:
            auth_start = time.perf_counter()
            access_token = auth_header.split(' ')[1]
            user_response = create_auth_client().auth.get_user(access_token)

            if user_response.user:
                user_id = user_response.user.id

                # Check if user has paid access
                user_result = supabase.table('users').select('is_paid').eq('id', user_id).single().execute()
                is_paid = user_result.data.get('is_paid', False) if user_result.data else False

                if is_paid:
                    is_locked = False
            auth_ms = max(0, round((time.perf_counter() - auth_start) * 1000))
        except Exception as e:
            print(f"Auth check error: {e}")
            # If auth fails, keep is_locked = True

    if is_locked and not user_id and guest_revenuecat_user_id:
        try:
            auth_start = time.perf_counter()
            subscriber_response = fetch_revenuecat_subscriber(guest_revenuecat_user_id)
            membership_state = derive_membership_state_from_subscriber(subscriber_response)
            if membership_state["has_access"]:
                is_locked = False
            auth_ms = max(0, round((time.perf_counter() - auth_start) * 1000))
            print(
                f"[lesson-route] guest access check guest_user_id={guest_revenuecat_user_id} "
                f"has_access={membership_state['has_access']} status={membership_state['subscription_status']}",
                flush=True,
            )
        except RevenueCatAPIError as e:
            print(f"Guest RevenueCat auth error for lesson {lesson_id}: {e}", flush=True)
        except Exception as e:
            print(f"Guest access check error for lesson {lesson_id}: {e}", flush=True)

    # The first lesson in every level is free for everyone, including fully
    # unauthenticated guests. Keep this outside the authenticated-user branch so
    # guest placement and manual level selection receive the resolved sections.
    if is_locked:
        lesson_result = supabase.table('lessons').select(
            'id, stage, level, lesson_order, lesson_external_id, '
            'title, title_th, subtitle, subtitle_th, focus, focus_th, backstory, backstory_th, '
            'image_url, conversation_audio_url, header_img'
        ).eq('id', lesson_id).single().execute()
        lesson_row = lesson_result.data
        if lesson_row:
            if _is_first_lesson_in_level(supabase, lesson_row):
                is_locked = False

    if is_locked:
        if not lesson_row:
            lesson_result = supabase.table('lessons').select(
                'id, stage, level, lesson_order, lesson_external_id, '
                'title, title_th, subtitle, subtitle_th, focus, focus_th, backstory, backstory_th, '
                'image_url, conversation_audio_url, header_img'
            ).eq('id', lesson_id).single().execute()
            lesson_row = lesson_result.data

        if not lesson_row:
            return jsonify({"error": "Lesson not found"}), 404

        def pick_lang(en_value, th_value):
            if lang == "th":
                return th_value or en_value
            return en_value or th_value

        raw_header_img = (lesson_row.get("header_img") or "").strip()
        header_image_path = None
        header_image_url = None
        if raw_header_img:
            lowered = raw_header_img.lower()
            if lowered.startswith("http://") or lowered.startswith("https://"):
                header_image_url = raw_header_img
            else:
                relative = raw_header_img.lstrip("/")
                if relative.lower().startswith("lesson-images/"):
                    relative = relative.split("/", 1)[1]
                relative = relative.split("?", 1)[0].split("#", 1)[0]
                if not relative.lower().startswith("headers/") and "/" not in relative:
                    relative = f"headers/{relative}"
                if not os.path.splitext(relative)[1]:
                    relative = f"{relative}.webp"
                header_image_path = relative
                base_url = (Config.SUPABASE_URL or "").rstrip("/")
                if base_url:
                    header_image_url = (
                        f"{base_url}/storage/v1/object/public/lesson-images/{relative}"
                    )

        safe_payload = {
            'locked': True,
            'id': lesson_row.get('id'),
            'title': pick_lang(lesson_row.get('title'), lesson_row.get('title_th')),
            'title_th': lesson_row.get('title_th'),
            'title_en': lesson_row.get('title'),
            'subtitle': pick_lang(lesson_row.get('subtitle'), lesson_row.get('subtitle_th')),
            'subtitle_th': lesson_row.get('subtitle_th'),
            'subtitle_en': lesson_row.get('subtitle'),
            'stage': lesson_row.get('stage'),
            'level': lesson_row.get('level'),
            'lesson_order': lesson_row.get('lesson_order'),
            'lesson_external_id': lesson_row.get('lesson_external_id'),
            'focus': pick_lang(lesson_row.get('focus'), lesson_row.get('focus_th')),
            'focus_th': lesson_row.get('focus_th'),
            'focus_en': lesson_row.get('focus'),
            'image_url': lesson_row.get('image_url'),
            'conversation_audio_url': lesson_row.get('conversation_audio_url'),
            'backstory': pick_lang(lesson_row.get('backstory'), lesson_row.get('backstory_th')),
            'backstory_th': lesson_row.get('backstory_th'),
            'backstory_en': lesson_row.get('backstory'),
            'header_img': raw_header_img or None,
            'header_image_path': header_image_path,
            'header_image_url': header_image_url,
            'sections': [],
            'questions': [],
            'transcript': [],
            'practice_exercises': [],
            'phrases': [],
        }
        resp = jsonify(safe_payload)
        resp.headers["Cache-Control"] = "private, max-age=60"
        resp.headers["Vary"] = "Accept-Encoding, lang, Authorization, X-Guest-RevenueCat-User-Id"
        print(
            f"[lesson-route] lesson_id={lesson_id} lang={lang} "
            f"locked={is_locked} auth_ms={auth_ms} resolve_ms=0 "
            f"total_ms={max(0, round((time.perf_counter() - route_start) * 1000))}",
            flush=True,
        )
        return resp, 200

    try:
        resolve_start = time.perf_counter()
        payload = copy.deepcopy(resolve_lesson(lesson_id, lang))
        resolve_ms = max(0, round((time.perf_counter() - resolve_start) * 1000))
    except KeyError:
        return jsonify({"error": "Lesson not found"}), 404
    except Exception as e:
        return jsonify({"error": str(e)}), 500

    # Add locked status to payload
    payload['locked'] = is_locked
    conversation_audio_path = (payload.get('conversation_audio_url') or '').strip()
    payload['conversation_audio_signed_url'] = _sign_audio_path(conversation_audio_path)

    print(
        f"[lesson-route] lesson_id={lesson_id} lang={lang} "
        f"locked={is_locked} auth_ms={auth_ms} resolve_ms={resolve_ms} "
        f"total_ms={max(0, round((time.perf_counter() - route_start) * 1000))}",
        flush=True,
    )

    resp = jsonify(payload)
    resp.headers["Cache-Control"] = "private, max-age=60"
    resp.headers["Vary"] = "Accept-Encoding, lang, Authorization, X-Guest-RevenueCat-User-Id"
    return resp, 200


@routes.route('/api/user/level-completion-status/<stage>/<int:level>', methods=['GET'])
@handle_options
def get_level_completion_status(stage, level):
    try:
        route_start = time.perf_counter()
        auth_start = time.perf_counter()
        # Get authorization header
        auth_header = request.headers.get('Authorization')
        if not auth_header or not auth_header.startswith('Bearer '):
            return jsonify({"error": "Authorization token required"}), 401

        access_token = auth_header.split(' ')[1]

        # Get the authenticated user
        user_response = create_auth_client().auth.get_user(access_token)

        if not user_response.user:
            return jsonify({"error": "Invalid token"}), 401

        user_id = user_response.user.id
        auth_ms = _elapsed_ms(auth_start)

        # Get all lessons for this stage and level
        lessons_query_start = time.perf_counter()
        lessons_result = _execute_with_retry(
            lambda: supabase.table('lessons').select('id').eq('stage', stage).eq('level', level),
            "level completion lessons",
        )
        lessons_query_ms = _elapsed_ms(lessons_query_start)
        all_lessons = lessons_result.data if lessons_result.data else []

        if not all_lessons:
            return jsonify({"is_completed": False, "total_lessons": 0, "completed_lessons": 0}), 200

        lesson_ids = [lesson['id'] for lesson in all_lessons]

        total_lessons = len(all_lessons)
        progress_query_start = time.perf_counter()
        progress_result = _execute_with_retry(
            lambda: (
                supabase.table('user_lesson_progress')
                .select('lesson_id, is_completed')
                .eq('user_id', user_id)
                .in_('lesson_id', lesson_ids)
            ),
            "level completion lesson progress",
        )
        progress_query_ms = _elapsed_ms(progress_query_start)
        unit_query_start = time.perf_counter()
        unit_result = _execute_with_retry(
            lambda: (
                supabase.table('user_lesson_unit_progress')
                .select('lesson_id, unit_key, is_completed')
                .eq('user_id', user_id)
                .in_('lesson_id', lesson_ids)
            ),
            "level completion unit progress",
        )
        unit_query_ms = _elapsed_ms(unit_query_start)
        summarize_start = time.perf_counter()
        summaries = _summarize_web_lesson_progress(
            lesson_ids,
            progress_result.data or [],
            unit_result.data or [],
        )
        summarize_ms = _elapsed_ms(summarize_start)
        completed_count = sum(
            1 for lesson_id in lesson_ids
            if (summaries.get(lesson_id) or {}).get("is_completed")
        )
        is_completed = completed_count == total_lessons and total_lessons > 0

        total_ms = _elapsed_ms(route_start)
        print(
            f"[progress:level-completion] stage={stage} level={level} lessons={len(lesson_ids)} "
            f"auth_ms={auth_ms} lessons_query_ms={lessons_query_ms} "
            f"progress_query_ms={progress_query_ms} unit_query_ms={unit_query_ms} "
            f"summarize_ms={summarize_ms} total_ms={total_ms}",
            flush=True,
        )

        return jsonify({
            "is_completed": is_completed,
            "total_lessons": total_lessons,
            "completed_lessons": completed_count
        }), 200

    except Exception as e:
        print(f"Error checking level completion status: {e}")
        return jsonify({"error": "Internal server error"}), 500


@routes.route('/api/user/lesson-progress-summaries', methods=['POST'])
@handle_options
def get_lesson_progress_summaries():
    route_start = time.perf_counter()
    try:
        auth_start = time.perf_counter()
        auth_header = request.headers.get('Authorization')
        if not auth_header or not auth_header.startswith('Bearer '):
            return jsonify({"error": "Authorization token required"}), 401

        access_token = auth_header.split(' ')[1]
        user_response = create_auth_client().auth.get_user(access_token)

        if not user_response.user:
            return jsonify({"error": "Invalid token"}), 401

        user_id = user_response.user.id
        auth_ms = _elapsed_ms(auth_start)
        data = request.get_json(silent=True) or {}
        lesson_ids = data.get("lesson_ids") or []
        if not isinstance(lesson_ids, list):
            return jsonify({"error": "lesson_ids must be an array"}), 400

        lesson_ids = [lesson_id for lesson_id in lesson_ids if isinstance(lesson_id, str) and lesson_id]
        if not lesson_ids:
            return jsonify({"progress_by_lesson": {}}), 200

        progress_query_start = time.perf_counter()
        progress_result = _execute_with_retry(
            lambda: (
                supabase.table('user_lesson_progress')
                .select('lesson_id, is_completed')
                .eq('user_id', user_id)
                .in_('lesson_id', lesson_ids)
            ),
            "lesson progress summaries lesson progress",
        )
        progress_query_ms = _elapsed_ms(progress_query_start)
        unit_query_start = time.perf_counter()
        unit_result = _execute_with_retry(
            lambda: (
                supabase.table('user_lesson_unit_progress')
                .select('lesson_id, unit_key, is_completed')
                .eq('user_id', user_id)
                .in_('lesson_id', lesson_ids)
            ),
            "lesson progress summaries unit progress",
        )
        unit_query_ms = _elapsed_ms(unit_query_start)
        db_ms = progress_query_ms + unit_query_ms

        expectations_start = time.perf_counter()
        summaries = _summarize_web_lesson_progress(
            lesson_ids,
            progress_result.data or [],
            unit_result.data or [],
        )
        expectations_ms = _elapsed_ms(expectations_start)
        total_ms = _elapsed_ms(route_start)
        print(
            f"[progress:web-summary] lessons={len(lesson_ids)} auth_ms={auth_ms} "
            f"progress_query_ms={progress_query_ms} unit_query_ms={unit_query_ms} "
            f"db_ms={db_ms} summarize_ms={expectations_ms} "
            f"progress_rows={len(progress_result.data or [])} unit_rows={len(unit_result.data or [])} "
            f"total_ms={total_ms}",
            flush=True,
        )

        return jsonify({"progress_by_lesson": summaries}), 200
    except Exception as e:
        print(f"Error fetching lesson progress summaries: {e}")
        return jsonify({"error": "Internal server error"}), 500


@routes.route('/api/app/user/lesson-progress-summaries', methods=['POST'])
@handle_options
def get_app_lesson_progress_summaries():
    route_start = time.perf_counter()
    try:
        auth_header = request.headers.get('Authorization')
        if not auth_header or not auth_header.startswith('Bearer '):
            return jsonify({"error": "Authorization token required"}), 401

        access_token = auth_header.split(' ')[1]
        user_response = create_auth_client().auth.get_user(access_token)

        if not user_response.user:
            return jsonify({"error": "Invalid token"}), 401

        user_id = user_response.user.id
        data = request.get_json(silent=True) or {}
        lesson_ids = data.get("lesson_ids") or []
        if not isinstance(lesson_ids, list):
            return jsonify({"error": "lesson_ids must be an array"}), 400

        lesson_ids = [lesson_id for lesson_id in lesson_ids if isinstance(lesson_id, str) and lesson_id]
        if not lesson_ids:
            return jsonify({"progress_by_lesson": {}}), 200

        db_start = time.perf_counter()
        progress_result = _execute_with_retry(
            lambda: (
                supabase.table('user_lesson_progress')
                .select('lesson_id, is_completed, last_unit_type, last_unit_key')
                .eq('user_id', user_id)
                .in_('lesson_id', lesson_ids)
            ),
            "app lesson progress summaries lesson progress",
        )
        unit_result = _execute_with_retry(
            lambda: (
                supabase.table('user_lesson_unit_progress')
                .select('lesson_id, unit_key, unit_type, section_key, is_completed')
                .eq('user_id', user_id)
                .in_('lesson_id', lesson_ids)
            ),
            "app lesson progress summaries unit progress",
        )
        db_ms = _elapsed_ms(db_start)
        expectations_start = time.perf_counter()
        total_units_by_lesson = fetch_app_total_units_for_many(
            lesson_ids,
            fallback=True,
            persist_fallback=True,
        )
        summaries = summarize_app_lesson_progress_from_totals(
            lesson_ids,
            progress_result.data or [],
            unit_result.data or [],
            total_units_by_lesson,
        )
        expectations_ms = _elapsed_ms(expectations_start)
        total_ms = _elapsed_ms(route_start)
        print(
            f"[progress:app-summary] lessons={len(lesson_ids)} db_ms={db_ms} "
            f"summarize_ms={expectations_ms} total_ms={total_ms}",
            flush=True,
        )

        progress_by_lesson = {
            lesson_id: {
                "lesson_id": summary.get("lesson_id"),
                "has_started": summary.get("has_started"),
                "percent_complete": summary.get("percent_complete"),
                "is_completed": summary.get("is_completed"),
                "completed_units": summary.get("completed_units"),
                "total_units": summary.get("total_units"),
                "resume": summary.get("resume"),
            }
            for lesson_id, summary in summaries.items()
        }

        return jsonify({"progress_by_lesson": progress_by_lesson}), 200
    except KeyError:
        return jsonify({"error": "Lesson not found"}), 404
    except Exception as e:
        print(f"Error fetching app lesson progress summaries: {e}")
        return jsonify({"error": "Internal server error"}), 500


@routes.route('/api/app/user/lesson-progress/<lesson_id>', methods=['GET'])
@handle_options
def get_app_lesson_progress_detail(lesson_id):
    route_start = time.perf_counter()
    try:
        auth_header = request.headers.get('Authorization')
        if not auth_header or not auth_header.startswith('Bearer '):
            return jsonify({"error": "Authorization token required"}), 401

        access_token = auth_header.split(' ')[1]
        user_response = create_auth_client().auth.get_user(access_token)

        if not user_response.user:
            return jsonify({"error": "Invalid token"}), 401

        user_id = user_response.user.id
        db_start = time.perf_counter()
        progress_result = _execute_with_retry(
            lambda: (
                supabase.table('user_lesson_progress')
                .select('lesson_id, is_completed, last_unit_type, last_unit_key')
                .eq('user_id', user_id)
                .eq('lesson_id', lesson_id)
            ),
            "app lesson progress detail lesson progress",
        )
        unit_result = _execute_with_retry(
            lambda: (
                supabase.table('user_lesson_unit_progress')
                .select('lesson_id, unit_key, unit_type, section_key, is_completed')
                .eq('user_id', user_id)
                .eq('lesson_id', lesson_id)
            ),
            "app lesson progress detail unit progress",
        )
        db_ms = _elapsed_ms(db_start)

        expectations_start = time.perf_counter()
        expectations = build_app_lesson_expectations(lesson_id)
        summaries = summarize_app_lesson_progress(
            [lesson_id],
            progress_result.data or [],
            unit_result.data or [],
            {lesson_id: expectations},
        )
        expectations_ms = _elapsed_ms(expectations_start)
        total_ms = _elapsed_ms(route_start)
        detail = summaries.get(lesson_id) or {
            "lesson_id": lesson_id,
            "has_started": False,
            "percent_complete": 0,
            "is_completed": False,
            "completed_units": 0,
            "total_units": 0,
            "resume": None,
            "completed_unit_keys": [],
            "expected_units": [],
        }
        print(
            f"[progress:app-detail] lesson_id={lesson_id} db_ms={db_ms} "
            f"summarize_ms={expectations_ms} total_ms={total_ms}",
            flush=True,
        )

        return jsonify(detail), 200
    except KeyError:
        return jsonify({"error": "Lesson not found"}), 404
    except Exception as e:
        print(f"Error fetching app lesson progress detail: {e}")
        return jsonify({"error": "Internal server error"}), 500


@routes.route('/api/app/user/daily-streak/check-in', methods=['POST'])
@handle_options
def record_daily_streak_check_in():
    try:
        user_id, auth_error = _get_authenticated_user_id()
        if auth_error:
            return auth_error

        payload = request.get_json(silent=True) or {}
        tzinfo, timezone_name = _resolve_streak_timezone(payload)
        local_today = datetime.now(tzinfo).date()
        local_yesterday = local_today - timedelta(days=1)
        # The lesson screen checks in when its Start Lesson button is pressed.
        # Challenge completion uses the same idempotent check-in.
        user_row = _fetch_user_streak_cache(user_id)
        current_streak = max(int(user_row.get("daily_streak") or 0), 0)
        last_checkin_date = _parse_iso_date(user_row.get("last_checkin_date"))

        already_checked_in_today = last_checkin_date == local_today
        if already_checked_in_today:
            next_streak = current_streak
        elif last_checkin_date == local_yesterday:
            next_streak = current_streak + 1 if current_streak > 0 else 1
        else:
            next_streak = 1

        _execute_with_retry(
            lambda: (
                supabase_admin.table("daily_app_open_checkins")
                .upsert(
                    {
                        "user_id": user_id,
                        "opened_on": local_today.isoformat(),
                        "timezone": timezone_name,
                    },
                    on_conflict="user_id,opened_on",
                )
            ),
            "daily streak check in",
        )

        _execute_with_retry(
            lambda: (
                supabase_admin.table("users")
                .update(
                    {
                        "daily_streak": next_streak,
                        "last_checkin_date": local_today.isoformat(),
                        "daily_streak_timezone": timezone_name,
                    }
                )
                .eq("id", user_id)
            ),
            "daily streak cache update",
        )

        streak_status = {
            "daily_streak": next_streak,
            "checked_in_today": True,
            "opened_on": local_today.isoformat(),
            "timezone": timezone_name,
            "last_checkin_date": local_today.isoformat(),
            "should_celebrate": not already_checked_in_today,
        }
        return jsonify(streak_status), 200
    except Exception as e:
        print(f"Error recording daily streak check-in: {e}")
        return jsonify({"error": "Internal server error"}), 500


@routes.route('/api/app/user/daily-streak', methods=['GET'])
@handle_options
def get_daily_streak():
    request_start = time.perf_counter()
    request_id = f"{int(time.time() * 1000) % 1000000}"
    auth_ms = 0
    streak_query_ms = 0

    try:
        auth_start = time.perf_counter()
        user_id, auth_error = _get_authenticated_user_id()
        auth_ms = _elapsed_ms(auth_start)
        if auth_error:
            print(
                f"[daily-streak] request_id={request_id} auth_ms={auth_ms} "
                f"auth_error=true total_ms={_elapsed_ms(request_start)}",
                flush=True,
            )
            return auth_error

        tzinfo, timezone_name = _resolve_streak_timezone()
        streak_query_start = time.perf_counter()
        streak_status = _build_daily_streak_status(user_id, tzinfo, timezone_name)
        streak_query_ms = _elapsed_ms(streak_query_start)
        print(
            f"[daily-streak] request_id={request_id} auth_ms={auth_ms} "
            f"streak_query_ms={streak_query_ms} total_ms={_elapsed_ms(request_start)}",
            flush=True,
        )
        return jsonify(streak_status), 200
    except Exception as e:
        print(
            f"Error fetching daily streak request_id={request_id} "
            f"auth_ms={auth_ms} streak_query_ms={streak_query_ms} "
            f"total_ms={_elapsed_ms(request_start)}: {e}",
            flush=True,
        )
        return jsonify({"error": "Internal server error"}), 500


@routes.route('/api/app/user/daily-streak/calendar', methods=['GET'])
@handle_options
def get_daily_streak_calendar():
    try:
        user_id, auth_error = _get_authenticated_user_id()
        if auth_error:
            return auth_error

        tzinfo, timezone_name = _resolve_streak_timezone()
        today = datetime.now(tzinfo).date()
        status = _build_cached_daily_streak_status(user_id, today, timezone_name)
        checked_dates = _load_streak_checkin_dates(user_id)
        current_streak = (
            status["daily_streak"] if status["checked_in_today"]
            else max(0, status["streak_if_completed_today"] - 1)
        )
        return jsonify({
            "today": today.isoformat(),
            "current_streak": current_streak,
            "best_streak": max(current_streak, _best_streak_from_dates(checked_dates)),
            "checked_dates": checked_dates,
        }), 200
    except Exception as e:
        print(f"Error fetching daily streak calendar: {e}", flush=True)
        return jsonify({"error": "Internal server error"}), 500


@routes.route('/api/user/stats', methods=['GET'])
@handle_options
def get_user_stats():
    try:
        user_id, auth_error = _get_authenticated_user_id()
        if auth_error:
            return auth_error

        # Get total completed lessons count (simple query first)
        try:
            completed_lessons_result = supabase.table('user_lesson_progress').select('*', count='exact').eq('user_id', user_id).eq('is_completed', True).execute()
            lessons_completed = completed_lessons_result.count if completed_lessons_result.count else 0
        except Exception as e:
            print(f"Error counting completed lessons: {e}")
            lessons_completed = 0

        # Try to get levels completed (with error handling)
        levels_completed = 0
        try:
            # Get completed lessons with lesson details
            completed_with_lessons = supabase.table('user_lesson_progress').select('lesson_id, lessons!inner(stage, level)').eq('user_id', user_id).eq('is_completed', True).execute()

            if completed_with_lessons.data:
                # Group by stage and level
                level_groups = {}
                for progress in completed_with_lessons.data:
                    lesson = progress.get('lessons', {})
                    stage = lesson.get('stage')
                    level = lesson.get('level')

                    if stage and level is not None:
                        key = f"{stage}_{level}"
                        if key not in level_groups:
                            level_groups[key] = []
                        level_groups[key].append(progress['lesson_id'])

                # Count completed levels
                for level_key, completed_lesson_ids in level_groups.items():
                    stage, level = level_key.split('_')
                    level = int(level)

                    # Get total lessons for this level
                    total_lessons_result = supabase.table('lessons').select('id', count='exact').eq('stage', stage).eq('level', level).execute()
                    total_count = total_lessons_result.count if total_lessons_result.count else 0

                    if len(completed_lesson_ids) == total_count and total_count > 0:
                        levels_completed += 1

        except Exception as e:
            print(f"Error calculating levels completed: {e}")
            # Fallback to 0 if level calculation fails

        try:
            tzinfo, timezone_name = _resolve_streak_timezone()
            streak_status = _build_daily_streak_status(user_id, tzinfo, timezone_name)
        except Exception as e:
            print(f"Error calculating daily streak: {e}")
            streak_status = {
                "daily_streak": 0,
                "checked_in_today": False,
                "opened_on": datetime.now(timezone.utc).date().isoformat(),
                "timezone": "UTC",
                "last_checkin_date": None,
            }

        return jsonify({
            "lessons_completed": lessons_completed,
            "levels_completed": levels_completed,
            "daily_streak": streak_status["daily_streak"],
            "daily_streak_checked_in_today": streak_status["checked_in_today"],
            "daily_streak_opened_on": streak_status["opened_on"],
            "daily_streak_timezone": streak_status["timezone"],
            "daily_streak_last_checkin_date": streak_status.get("last_checkin_date"),
        }), 200

    except Exception as e:
        print(f"Error fetching user stats: {e}")
        return jsonify({"error": "Internal server error"}), 500


@routes.route('/api/user/comments', methods=['GET'])
@handle_options
def get_user_comments():
    try:
        # Get authorization header
        auth_header = request.headers.get('Authorization')
        if not auth_header or not auth_header.startswith('Bearer '):
            return jsonify({"error": "Authorization token required"}), 401

        access_token = auth_header.split(' ')[1]

        # Get the authenticated user
        user_response = create_auth_client().auth.get_user(access_token)

        if not user_response.user:
            return jsonify({"error": "Invalid token"}), 401

        user_id = user_response.user.id

        # Fetch user's comments with lesson details
        comments_result = supabase.table('comments').select('*, lessons(id, title, level, lesson_order, stage)').eq('user_id', user_id).order('created_at', desc=True).execute()
        comments = comments_result.data if comments_result.data else []

        return jsonify({"comments": comments}), 200

    except Exception as e:
        print(f"Error fetching user comments: {e}")
        return jsonify({"error": "Internal server error"}), 500


@routes.route('/api/forgot-password/magic-link', methods=['POST'])
@handle_options
def send_magic_link():
    """Send a magic link for passwordless login"""
    data = request.json

    email = data.get('email')

    if not email:
        return jsonify({"error": "Email is required"}), 400

    # Simple email validation
    import re
    email_regex = r'^[^\s@]+@[^\s@]+\.[^\s@]+$'
    if not re.match(email_regex, email):
        return jsonify({"error": "Please enter a valid email address"}), 400

    try:
        # Check if user exists
        existing_user = supabase.table('users').select('*').eq('email', email).execute()

        if not existing_user.data:
            return jsonify({"error": "No account found with this email address"}), 404

        # Send magic link using Supabase OTP
        response = create_auth_client().auth.sign_in_with_otp({
            "email": email,
            "options": {
                "email_redirect_to": f"{Config.FRONTEND_URL}/pathway"
            }
        })

        if hasattr(response, "error") and response.error:
            print("Error sending magic link:", response.error)
            return jsonify({"error": "Failed to send magic link"}), 400

        return jsonify({
            "message": "Magic link sent! Check your email and click the link to sign in.",
            "email": email
        }), 200

    except Exception as e:
        print(f"Error in magic link: {e}")
        return jsonify({"error": "An unexpected error occurred. Please try again."}), 500


@routes.route('/api/forgot-password/reset', methods=['POST'])
@handle_options
def reset_password():
    """Send password reset email"""
    data = request.json

    email = data.get('email')

    if not email:
        return jsonify({"error": "Email is required"}), 400

    # Simple email validation
    import re
    email_regex = r'^[^\s@]+@[^\s@]+\.[^\s@]+$'
    if not re.match(email_regex, email):
        return jsonify({"error": "Please enter a valid email address"}), 400

    try:
        # Check if user exists
        existing_user = supabase.table('users').select('*').eq('email', email).execute()

        if not existing_user.data:
            return jsonify({"error": "No account found with this email address"}), 404

        # Send password reset email using Supabase
        response = create_auth_client().auth.reset_password_email(email, {
            "redirect_to": f"{Config.FRONTEND_URL}/reset-password"
        })

        if hasattr(response, "error") and response.error:
            print("Error sending reset email:", response.error)
            return jsonify({"error": "Failed to send reset email"}), 400

        return jsonify({
            "message": "Password reset email sent! Check your email and follow the instructions to reset your password.",
            "email": email
        }), 200

    except Exception as e:
        print(f"Error in password reset: {e}")
        return jsonify({"error": "An unexpected error occurred. Please try again."}), 500


@routes.route('/api/exercise-bank/sections', methods=['GET'])
@handle_options
def get_exercise_sections():
    """Return sections grouped by category for the exercise bank."""
    try:
        category_filter = (request.args.get("category") or "").strip().lower()
        featured_result = (
            supabase.table("featured_sections")
            .select("section")
            .execute()
        )
        featured_sections = {
            (row.get("section") or "").strip()
            for row in (featured_result.data or [])
            if row.get("section")
        }

        result = (
            supabase.table("exercise_bank")
            .select("id, category, section, section_th")
            .order("id", desc=False)
            .execute()
        )

        rows = result.data or []
        sections_map = {}

        for row in rows:
            category = row.get("category") or ""
            section = row.get("section") or ""
            key = (category, section)
            is_featured = section in featured_sections

            if key not in sections_map:
                section_th = row.get("section_th") or None
                sections_map[key] = {
                    "category": category,
                    "category_label": _category_label(category),
                    "category_slug": _category_slug(category),
                    "section": section,
                    "section_th": section_th,
                    "section_slug": _section_slug(section),
                    "section_order": row.get("id"),
                    "exercise_count": 0,
                    "featured_count": 1 if is_featured else 0,
                    "is_featured": is_featured,
                }

            sections_map[key]["exercise_count"] += 1

        sections = list(sections_map.values())
        if category_filter:
            sections = [
                section
                for section in sections
                if section["category_slug"] == category_filter
                or section["category"].lower() == category_filter
            ]

        sections.sort(
            key=lambda item: (
                _category_order_index(item["category"]),
                item.get("section_order") or 0,
                item["section"],
            )
        )

        # Build the category list with aggregated data
        categories = defaultdict(
            lambda: {"label": "", "slug": "", "section_count": 0, "exercise_count": 0}
        )
        for section in sections_map.values():
            key = section["category"]
            cat_entry = categories[key]
            cat_entry["label"] = _category_label(key)
            cat_entry["slug"] = _category_slug(key)
            cat_entry["section_count"] += 1
            cat_entry["exercise_count"] += section["exercise_count"]

        category_list = [
            {
                "category": key,
                "category_label": value["label"],
                "category_slug": value["slug"],
                "section_count": value["section_count"],
                "exercise_count": value["exercise_count"],
            }
            for key, value in categories.items()
        ]
        category_list.sort(key=lambda item: item["category_label"])

        return jsonify({"sections": sections, "categories": category_list}), 200

    except Exception as exc:
        print(f"Error fetching exercise sections: {exc}")
        return jsonify({"error": "Failed to fetch exercise sections"}), 500


@routes.route('/api/exercise-bank/featured', methods=['GET'])
@handle_options
def get_featured_exercises():
    """Return featured exercises across the exercise bank."""
    try:
        featured_result = (
            supabase.table("featured_sections")
            .select("section")
            .execute()
        )
        featured_sections = [
            (row.get("section") or "").strip()
            for row in (featured_result.data or [])
            if row.get("section")
        ]
        if not featured_sections:
            return jsonify({"featured": []}), 200

        result = (
            supabase.table("exercise_bank")
            .select("category, section, section_th")
            .in_("section", featured_sections)
            .execute()
        )

        rows = result.data or []
        sections_map = {}
        for row in rows:
            category = row.get("category") or ""
            section = row.get("section") or ""
            key = (category, section)
            if key not in sections_map:
                sections_map[key] = {
                    "category": category,
                    "category_label": _category_label(category),
                    "category_slug": _category_slug(category),
                    "section": section,
                    "section_th": row.get("section_th") or None,
                    "section_slug": _section_slug(section),
                    "exercise_count": 0,
                }
            sections_map[key]["exercise_count"] += 1

        featured = list(sections_map.values())
        featured.sort(key=lambda item: (item["category_label"], item["section"]))

        return jsonify({"featured": featured}), 200

    except Exception as exc:
        print(f"Error fetching featured exercises: {exc}")
        return jsonify({"error": "Failed to fetch featured exercises"}), 500


@routes.route('/api/exercise-bank/section/<category_slug>/<section_slug>', methods=['GET'])
@handle_options
def get_exercise_section(category_slug, section_slug):
    """Return all exercises for a specific section."""
    try:
        result = (
            supabase.table("exercise_bank")
            .select(
                "id, category, section, section_th, title, title_th, prompt, prompt_th, "
                "exercise_type, items, items_th, sort_order, is_featured"
            )
            .order("sort_order", desc=False)
            .execute()
        )

        rows = result.data or []
        filtered = [
            row
            for row in rows
            if _category_slug(row.get("category")) == category_slug
            and _section_slug(row.get("section")) == section_slug
        ]

        if not filtered:
            return jsonify({"error": "Section not found"}), 404

        filtered.sort(key=lambda row: ((row.get("sort_order") is None), row.get("sort_order") or 0, row.get("title") or ""))
        sample = filtered[0]

        exercises = [
            {
                "id": row.get("id"),
                "title": row.get("title"),
                "title_th": row.get("title_th"),
                "prompt": row.get("prompt"),
                "prompt_th": row.get("prompt_th"),
                "exercise_type": row.get("exercise_type"),
                "items": row.get("items") or [],
                "items_th": row.get("items_th") or [],
                "sort_order": row.get("sort_order"),
                "is_featured": bool(row.get("is_featured")),
            }
            for row in filtered
        ]

        response = {
            "category": sample.get("category"),
            "category_label": _category_label(sample.get("category")),
            "category_slug": _category_slug(sample.get("category")),
            "section": sample.get("section"),
            "section_th": sample.get("section_th"),
            "section_slug": _section_slug(sample.get("section")),
            "exercises": exercises,
        }

        return jsonify({"section": response}), 200

    except Exception as exc:
        print(f"Error fetching exercise section: {exc}")
        return jsonify({"error": "Failed to fetch exercise section"}), 500


@routes.route('/api/topic-library', methods=['GET'])
@handle_options
def get_topic_library():
    """Get all topics from topic library"""
    try:
        lang = (request.args.get("lang") or "en").lower()
        if lang not in ("en", "th"):
            lang = "en"

        # Fetch all topics ordered by idx
        result = supabase.table('topic_library').select('*').order('idx', desc=False).execute()

        if not result.data:
            return jsonify({"topics": []}), 200

        topics = []
        for topic in result.data:
            # Choose the appropriate content based on language
            if lang == "th" and topic.get('content_jsonb_th'):
                content_jsonb = topic['content_jsonb_th']
                name = topic.get('name_th') or topic['name']
                subtitle = topic.get('subtitle_th') or topic.get('subtitle')
            else:
                content_jsonb = topic['content_jsonb']
                name = topic['name']
                subtitle = topic.get('subtitle')

            topics.append({
                "id": topic['id'],
                "name": name,
                "subtitle": subtitle,
                "slug": topic['slug'],
                "tags": topic.get('tags', []),
                "is_featured": bool(topic.get('is_featured')),
                "content_jsonb": content_jsonb,
                "created_at": topic.get('created_at'),
                "updated_at": topic.get('updated_at')
            })

        return jsonify({"topics": topics}), 200

    except Exception as e:
        print(f"Error fetching topic library: {e}")
        return jsonify({"error": "Failed to fetch topic library"}), 500


@routes.route('/api/topic-library/<slug>', methods=['GET'])
@handle_options
def get_topic_by_slug(slug):
    """Get a specific topic by slug"""
    try:
        lang = (request.args.get("lang") or "en").lower()
        if lang not in ("en", "th"):
            lang = "en"

        # Fetch topic by slug
        result = supabase.table('topic_library').select('*').eq('slug', slug).execute()

        if not result.data:
            return jsonify({"error": "Topic not found"}), 404

        topic = result.data[0]

        # Choose the appropriate content based on language
        if lang == "th" and topic.get('content_jsonb_th'):
            content_jsonb = topic['content_jsonb_th']
            name = topic.get('name_th') or topic['name']
            subtitle = topic.get('subtitle_th') or topic.get('subtitle')
        else:
            content_jsonb = topic['content_jsonb']
            name = topic['name']
            subtitle = topic.get('subtitle')

        response_topic = {
            "id": topic['id'],
            "name": name,
            "subtitle": subtitle,
            "slug": topic['slug'],
            "tags": topic.get('tags', []),
            "is_featured": bool(topic.get('is_featured')),
            "content_jsonb": content_jsonb,
            "created_at": topic.get('created_at'),
            "updated_at": topic.get('updated_at')
        }

        return jsonify({"topic": response_topic}), 200

    except Exception as e:
        print(f"Error fetching topic {slug}: {e}")
        return jsonify({"error": "Failed to fetch topic"}), 500
