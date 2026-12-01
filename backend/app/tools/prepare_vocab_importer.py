"""Validate and import the reviewed Prepare vocabulary Google Sheet.

Dry run by default. Requires the prepare_vocab and prepare_vocab_questions tables.

    python -m app.tools.prepare_vocab_importer
    python -m app.tools.prepare_vocab_importer --apply
    python -m app.tools.prepare_vocab_importer --csv /path/to/export.csv --apply

The Google service account in GOOGLE_APPLICATION_CREDENTIALS (or the existing
keys/lesson_importer_key.json) needs read access to the Sheet and Sheets API.
Only the named worksheet is imported. Missing database rows are never deleted.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SHEET_ID = "1VUSO859x6gnUEcPX5wV9wgD_mP740JPsbIdtGm6ukoo"
GID = 1950516856
STAGES = {"Beginner", "Intermediate", "Advanced", "Expert"}
REQUIRED = {
    "record_id", "word_en", "intended_meaning_th", "proposed_stage",
    "context_sentence_en", "context_sentence_th", "option_a_th",
    "option_b_th", "option_c_th", "correct_option", "source_lessons",
}
KEY_FILE = Path(__file__).parents[2] / "keys" / "lesson_importer_key.json"
LESSON_DATA_DIR = Path(__file__).parents[2] / "data"
# One checked-in Prepare tag has an extra leading "v"; the live audio row uses
# the key without it. Keep this explicit so the importer stores a playable key.
AUDIO_KEY_ALIASES = {"v8.13_prepare_6": "8.13_prepare_6"}


@dataclass(frozen=True)
class VocabRow:
    source_key: str
    vocab: dict[str, Any]
    question: dict[str, Any]


def source_audio_by_record_id() -> dict[str, list[tuple[str, str]]]:
    """Recover original audio pointers from the checked-in Prepare corpus."""
    pointers: dict[str, list[tuple[str, str]]] = {}
    for level in range(1, 17):
        path = LESSON_DATA_DIR / f"level_{level}.json"
        with path.open(encoding="utf-8") as file:
            lessons = json.load(file)
        for lesson in lessons:
            lesson_id = lesson.get("lesson", {}).get("external_id")
            if not lesson_id:
                continue
            for section in lesson.get("sections", []):
                if section.get("type") != "prepare":
                    continue
                for block in section.get("content_jsonb", []):
                    if block.get("kind") != "list_item":
                        continue
                    raw = "".join(str(part.get("text") or "")
                                  for part in block.get("inlines", [])).strip()
                    audio = re.search(r"\[audio:([^\]]+)\]", raw)
                    if not audio:
                        continue
                    clean = re.sub(r"\s*\[audio:[^\]]+\]\s*", " ", raw).strip()
                    if ":" not in clean:
                        continue
                    word, meaning = (part.strip() for part in clean.split(":", 1))
                    key = f"{word.lower()}\0{meaning}"
                    record_id = "pv_" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
                    pointers.setdefault(record_id, []).append((lesson_id, audio.group(1)))
    return pointers


def parse_rows(rows: list[list[str]]) -> list[VocabRow]:
    """Fail the entire import on any missing, duplicate or ambiguous row."""
    if not rows:
        raise ValueError("Sheet is empty")
    headers = [str(v).strip().lower() for v in rows[0]]
    if len(headers) != len(set(headers)):
        raise ValueError("Duplicate column header")
    missing = REQUIRED - set(headers)
    if missing:
        raise ValueError(f"Missing columns: {', '.join(sorted(missing))}")
    parsed: list[VocabRow] = []
    errors: list[str] = []
    seen: set[str] = set()
    seen_meanings: set[tuple[str, str]] = set()
    audio_lookup = source_audio_by_record_id()
    for row_number, raw in enumerate(rows[1:], start=2):
        if not any(str(v).strip() for v in raw):
            continue
        cells = {header: str(raw[i]).strip() if i < len(raw) else ""
                 for i, header in enumerate(headers)}
        key = cells["record_id"]
        problems: list[str] = []
        if not re.fullmatch(r"pv_[0-9a-f]{16}", key):
            problems.append("invalid record_id")
        if key in seen:
            problems.append("duplicate record_id")
        seen.add(key)
        meaning_key = (cells["word_en"].casefold(), cells["intended_meaning_th"])
        if meaning_key in seen_meanings:
            problems.append("duplicate English word and Thai meaning")
        seen_meanings.add(meaning_key)
        for field in REQUIRED - {"record_id"}:
            if not cells[field]:
                problems.append(f"empty {field}")
        if cells["context_sentence_th"] and not re.search(r"[\u0e00-\u0e7f]", cells["context_sentence_th"]):
            problems.append("context_sentence_th must contain Thai text")
        if cells["proposed_stage"] not in STAGES:
            problems.append("invalid proposed_stage")
        answer = cells["correct_option"].upper()
        if answer not in {"A", "B", "C"}:
            problems.append("correct_option must be A, B or C")
        options = [cells[f"option_{letter}_th"] for letter in "abc"]
        if len({v.casefold() for v in options}) != 3:
            problems.append("Thai options must be distinct")
        if any(not re.search(r"[\u0e00-\u0e7f]", v) for v in options):
            problems.append("each option must contain Thai text")
        if answer in {"A", "B", "C"}:
            if options[ord(answer) - ord("A")] != cells["intended_meaning_th"]:
                problems.append("correct option differs from intended_meaning_th")
        if options.count(cells["intended_meaning_th"]) != 1:
            problems.append("intended meaning must occur exactly once")
        lesson_ids = [v.strip() for v in cells["source_lessons"].split(",") if v.strip()]
        if not lesson_ids or len(lesson_ids) != len(set(lesson_ids)):
            problems.append("source_lessons is empty or contains duplicates")
        source_pointers = audio_lookup.get(key, [])
        if not source_pointers:
            problems.append("record_id has no audio pointer in the checked-in Prepare corpus")
        preferred = next((pair for pair in source_pointers if pair[0] in lesson_ids), None)
        if preferred is None:
            problems.append("source_lessons has no matching Prepare audio occurrence")
        audio_lesson_id = cells.get("audio_lesson_id") or (preferred[0] if preferred else "")
        audio_key = cells.get("audio_key") or (preferred[1] if preferred else "")
        if (audio_lesson_id, audio_key) not in source_pointers:
            problems.append("audio_lesson_id/audio_key do not match this record_id")
        listed_audio_keys = [v.strip() for v in cells.get("audio_keys", "").split(",") if v.strip()]
        if listed_audio_keys and audio_key not in listed_audio_keys:
            problems.append("selected audio key is absent from audio_keys")
        audio_key = AUDIO_KEY_ALIASES.get(audio_key, audio_key)
        if audio_lesson_id not in lesson_ids:
            problems.append("audio_lesson_id is absent from source_lessons")
        for lesson_id in lesson_ids:
            match = re.fullmatch(r"(\d+)\.[A-Za-z0-9_-]+", lesson_id)
            if not match or not 1 <= int(match.group(1)) <= 16:
                problems.append(f"invalid source lesson {lesson_id}")
        if problems:
            errors.append(f"row {row_number} ({key or 'no ID'}): {', '.join(problems)}")
            continue
        parsed.append(VocabRow(
            source_key=key,
            vocab={
                "source_key": key,
                "word_en": cells["word_en"],
                "meaning_th": cells["intended_meaning_th"],
                "difficulty_stage": cells["proposed_stage"],
                "audio_lesson_external_id": audio_lesson_id,
                "audio_key": audio_key,
            },
            question={
                "source_key": "pvq_" + key[3:],
                "context_sentence_en": cells["context_sentence_en"],
                "context_sentence_th": cells["context_sentence_th"],
                "options_th": [
                    {"label": label, "text": option}
                    for label, option in zip("ABC", options)
                ],
                "correct_option": answer,
                "is_active": True,
            },
        ))
    if errors:
        raise ValueError(f"{len(errors)} invalid row(s):\n" + "\n".join(errors[:30]) +
                         ("\n..." if len(errors) > 30 else ""))
    if not parsed:
        raise ValueError("No vocabulary rows found")
    return parsed


def read_csv(path: Path) -> list[list[str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as file:
        return list(csv.reader(file))


def read_sheet(sheet_id: str, gid: int) -> list[list[str]]:
    import os
    from google.oauth2.service_account import Credentials
    from googleapiclient.discovery import build

    configured_key = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    key_file = Path(configured_key).expanduser() if configured_key else KEY_FILE
    if not key_file.is_absolute():
        # Resolve relative paths from backend/, regardless of the calling cwd.
        key_file = Path(__file__).parents[2] / key_file
    if not key_file.is_file():
        raise FileNotFoundError(
            f"Google service-account file not found: {key_file}. "
            f"Set GOOGLE_APPLICATION_CREDENTIALS to the correct file, "
            f"or unset it to use {KEY_FILE}."
        )
    credentials = Credentials.from_service_account_file(
        str(key_file), scopes=["https://www.googleapis.com/auth/spreadsheets.readonly"]
    )
    service = build("sheets", "v4", credentials=credentials, cache_discovery=False)
    metadata = service.spreadsheets().get(
        spreadsheetId=sheet_id, fields="sheets(properties(sheetId,title))"
    ).execute()
    matches = [s["properties"]["title"] for s in metadata.get("sheets", [])
               if s["properties"]["sheetId"] == gid]
    if len(matches) != 1:
        raise ValueError(f"Worksheet gid {gid} not found")
    title = matches[0].replace("'", "''")
    response = service.spreadsheets().values().get(
        spreadsheetId=sheet_id, range=f"'{title}'", valueRenderOption="FORMATTED_VALUE"
    ).execute()
    return response.get("values", [])


def split_question_writes(
    questions: list[dict[str, Any]], existing: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Use the question primary key for updates; vocab_id is not unique in all schemas."""
    existing_ids: dict[Any, Any] = {}
    existing_source_keys: dict[str, Any] = {}
    for item in existing:
        vocab_id = item["vocab_id"]
        if vocab_id in existing_ids:
            raise ValueError(f"Multiple existing questions for vocab_id {vocab_id}")
        existing_ids[vocab_id] = item["id"]
        source_key = item["source_key"]
        if source_key in existing_source_keys:
            raise ValueError(f"Multiple existing questions for source_key {source_key}")
        existing_source_keys[source_key] = item["id"]
    inserts: list[dict[str, Any]] = []
    updates: list[dict[str, Any]] = []
    for question in questions:
        by_vocab = existing_ids.get(question["vocab_id"])
        by_key = existing_source_keys.get(question["source_key"])
        if by_vocab is not None and by_key is not None and by_vocab != by_key:
            raise ValueError(f"Conflicting existing question for {question['source_key']}")
        question_id = by_vocab if by_vocab is not None else by_key
        if question_id is None:
            inserts.append(question)
        else:
            updates.append({"id": question_id, **question})
    return inserts, updates


def verify_audio_snippets(rows: list[VocabRow], client: Any) -> None:
    """Ensure every selected pointer resolves to a stored audio snippet."""
    wanted = {(row.vocab["audio_lesson_external_id"], row.vocab["audio_key"])
              for row in rows}
    keys = sorted({audio_key for _, audio_key in wanted})
    found: set[tuple[str, str]] = set()
    for index in range(0, len(keys), 100):
        result = client.table("audio_snippets").select(
            "lesson_external_id,audio_key,storage_path"
        ).in_("audio_key", keys[index:index + 100]).execute()
        for item in result.data or []:
            pair = (item["lesson_external_id"], item["audio_key"])
            if pair in wanted and item.get("storage_path"):
                found.add(pair)
    missing = sorted(wanted - found)
    if missing:
        raise ValueError(f"{len(missing)} Prepare audio pointer(s) missing from Supabase: {missing[:10]}")


def import_rows(rows: list[VocabRow]) -> None:
    from app.supabase_client import supabase_admin

    # Preflight both tables before starting writes. An absent migration fails here.
    supabase_admin.table("prepare_vocab").select(
        "id,source_key,word_en,meaning_th,difficulty_stage,audio_lesson_external_id,audio_key"
    ).limit(0).execute()
    supabase_admin.table("prepare_vocab_questions").select(
        "id,source_key,vocab_id,context_sentence_en,context_sentence_th,"
        "options_th,correct_option,is_active"
    ).limit(0).execute()
    verify_audio_snippets(rows, supabase_admin)
    for index in range(0, len(rows), 100):
        batch = rows[index:index + 100]
        result = supabase_admin.table("prepare_vocab").upsert(
            [row.vocab for row in batch], on_conflict="source_key"
        ).execute()
        ids = {item["source_key"]: item["id"] for item in result.data or []}
        if set(ids) != {row.source_key for row in batch}:
            raise RuntimeError(f"Vocab ID lookup failed for batch starting at {index + 1}")
        questions = [{"vocab_id": ids[row.source_key], **row.question} for row in batch]
        existing_by_vocab = supabase_admin.table("prepare_vocab_questions").select(
            "id,source_key,vocab_id"
        ).in_("vocab_id", list(ids.values())).execute()
        existing_by_key = supabase_admin.table("prepare_vocab_questions").select(
            "id,source_key,vocab_id"
        ).in_("source_key", [question["source_key"] for question in questions]).execute()
        existing = {item["id"]: item for item in
                    (existing_by_vocab.data or []) + (existing_by_key.data or [])}
        inserts, updates = split_question_writes(questions, list(existing.values()))
        if inserts:
            result = supabase_admin.table("prepare_vocab_questions").insert(inserts).execute()
            if len(result.data or []) != len(inserts):
                raise RuntimeError(f"Question insert failed for batch starting at {index + 1}")
        if updates:
            result = supabase_admin.table("prepare_vocab_questions").upsert(
                updates, on_conflict="id"
            ).execute()
            if len(result.data or []) != len(updates):
                raise RuntimeError(f"Question update failed for batch starting at {index + 1}")
        print(f"Imported {min(index + len(batch), len(rows))}/{len(rows)}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sheet-id", default=SHEET_ID)
    parser.add_argument("--gid", type=int, default=GID)
    parser.add_argument("--csv", type=Path, help="Offline CSV export of the target worksheet")
    parser.add_argument("--apply", action="store_true", help="Write validated rows to Supabase")
    args = parser.parse_args()
    source = read_csv(args.csv) if args.csv else read_sheet(args.sheet_id, args.gid)
    rows = parse_rows(source)
    stage_counts = {stage: sum(r.vocab["difficulty_stage"] == stage for r in rows)
                    for stage in sorted(STAGES)}
    print(f"Validated {len(rows)} rows: {stage_counts}")
    if args.apply:
        import_rows(rows)
    else:
        print("Dry run only; pass --apply to import and activate questions")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
