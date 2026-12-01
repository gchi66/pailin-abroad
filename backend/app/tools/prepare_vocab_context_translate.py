"""Prepare Thai translations for the reviewed vocabulary context sentences.

Local transcript matches are used first. --translate-missing sends only the
remaining distinct English sentences to the configured OpenAI API and saves
progress after every batch. The output CSV is keyed by record_id for safe
insertion into the working Google Sheet.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from app.tools.prepare_vocab_importer import GID, SHEET_ID, read_csv, read_sheet

load_dotenv()
DATA_DIR = Path(__file__).parents[2] / "data"
DEFAULT_OUTPUT = Path(__file__).parents[4] / "outputs" / "prepare-vocab-review" / "context-th-translations.json"
THAI_RE = re.compile(r"[\u0e00-\u0e7f]")


def sentence_id(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:20]


def sheet_contexts(rows: list[list[str]]) -> tuple[list[tuple[str, str]], dict[str, str]]:
    if not rows:
        raise ValueError("Sheet is empty")
    headers = [str(x).strip().lower() for x in rows[0]]
    missing = {"record_id", "context_sentence_en"} - set(headers)
    if missing:
        raise ValueError(f"Missing columns: {sorted(missing)}")
    id_col, en_col = headers.index("record_id"), headers.index("context_sentence_en")
    records: list[tuple[str, str]] = []
    sentences: dict[str, str] = {}
    seen_records: set[str] = set()
    for row_number, row in enumerate(rows[1:], start=2):
        if not any(str(x).strip() for x in row):
            continue
        record_id = str(row[id_col]).strip() if len(row) > id_col else ""
        en = str(row[en_col]).strip() if len(row) > en_col else ""
        if not record_id or not en or record_id in seen_records:
            raise ValueError(f"Missing or repeated record/context at row {row_number}")
        seen_records.add(record_id)
        records.append((record_id, en))
        key = sentence_id(en)
        if key in sentences and sentences[key] != en:
            raise ValueError("Context hash collision")
        sentences[key] = en
    return records, sentences


def exact_transcript_translations() -> dict[str, str]:
    result: dict[str, str] = {}
    for level in range(1, 17):
        path = DATA_DIR / f"level_{level}_th.json"
        if not path.exists():
            continue
        with path.open(encoding="utf-8") as file:
            lessons = json.load(file)
        for lesson in lessons:
            for line in lesson.get("transcript", []):
                en = str(line.get("line_text") or "").strip()
                th = str(line.get("line_text_th") or "").strip()
                if en and th and THAI_RE.search(th):
                    # Keep the first published translation for repeated lines.
                    result.setdefault(en, th)
    return result


def load_progress(path: Path, sentences: dict[str, str]) -> dict[str, str]:
    if not path.exists():
        return {}
    with path.open(encoding="utf-8") as file:
        data = json.load(file)
    if data.get("sheet_id") != SHEET_ID or data.get("gid") != GID:
        raise ValueError("Translation progress belongs to a different Sheet")
    translations = data.get("translations")
    if not isinstance(translations, dict):
        raise ValueError("Invalid translation progress file")
    return {
        key: value for key, value in translations.items()
        if key in sentences and isinstance(value, str) and THAI_RE.search(value)
    }


def save_progress(path: Path, sentences: dict[str, str], translations: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "sheet_id": SHEET_ID,
        "gid": GID,
        "sentences": sentences,
        "translations": translations,
    }
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as file:
        json.dump(payload, file, ensure_ascii=False, indent=2, sort_keys=True)
        file.write("\n")
    temporary.replace(path)


def translate_batch(batch: list[tuple[str, str]], model: str) -> dict[str, str]:
    from openai import OpenAI
    from app.openai_models import completion_parameters

    schema: dict[str, Any] = {
        "type": "json_schema",
        "json_schema": {
            "name": "thai_context_sentences",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {"translations": {"type": "array", "items": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}, "thai": {"type": "string"}},
                    "required": ["id", "thai"],
                    "additionalProperties": False,
                }}},
                "required": ["translations"],
                "additionalProperties": False,
            },
        },
    }
    client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])
    response = client.chat.completions.create(
        model=model,
        **completion_parameters(model, temperature=0),
        response_format=schema,
        messages=[
            {"role": "system", "content": (
                "Translate each English context sentence into natural contemporary Thai for an "
                "English-learning app. Preserve meaning, tense, names, and punctuation where natural. "
                "Use ไพลิน for Pailin, โคลอี้ for Chloe, ไทเลอร์ for Tyler, and ลูค for Luke. "
                "Do not add explanations or English text. Return exactly one Thai sentence for each id."
            )},
            {"role": "user", "content": json.dumps(
                [{"id": key, "english": en} for key, en in batch], ensure_ascii=False
            )},
        ],
    )
    parsed = json.loads(response.choices[0].message.content or "{}")
    rows = parsed.get("translations")
    expected = {key for key, _ in batch}
    if not isinstance(rows, list):
        raise ValueError("Translation response has no translations array")
    result: dict[str, str] = {}
    for row in rows:
        key, thai = row.get("id"), row.get("thai")
        if key not in expected or key in result or not isinstance(thai, str) or not THAI_RE.search(thai):
            raise ValueError(f"Invalid translation result for {key}")
        result[key] = thai.strip()
    if set(result) != expected:
        raise ValueError(f"Translation response omitted {len(expected - set(result))} sentence(s)")
    return result


def export_csv(path: Path, records: list[tuple[str, str]], translations: dict[str, str]) -> None:
    csv_path = path.with_suffix(".csv")
    with csv_path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(["record_id", "context_sentence_en", "context_sentence_th"])
        for record_id, en in records:
            writer.writerow([record_id, en, translations.get(sentence_id(en), "")])
    print(f"CSV: {csv_path}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", type=Path, help="Offline CSV export of the working Sheet")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--translate-missing", action="store_true", help="Use OpenAI for unmatched sentences")
    parser.add_argument("--model", default="gpt-6-luna")
    parser.add_argument("--batch-size", type=int, default=30)
    args = parser.parse_args()
    if args.batch_size < 1 or args.batch_size > 50:
        parser.error("--batch-size must be between 1 and 50")
    rows = read_csv(args.csv) if args.csv else read_sheet(SHEET_ID, GID)
    records, sentences = sheet_contexts(rows)
    translations = load_progress(args.out, sentences)
    transcript = exact_transcript_translations()
    local_count = 0
    for key, en in sentences.items():
        if key not in translations and en in transcript:
            translations[key] = transcript[en]
            local_count += 1
    save_progress(args.out, sentences, translations)
    print(f"Records: {len(records)}; unique contexts: {len(sentences)}; "
          f"local translations added: {local_count}; remaining: {len(sentences) - len(translations)}")
    if args.translate_missing:
        pending = [(key, en) for key, en in sentences.items() if key not in translations]
        for start in range(0, len(pending), args.batch_size):
            batch = pending[start:start + args.batch_size]
            translations.update(translate_batch(batch, args.model))
            save_progress(args.out, sentences, translations)
            print(f"Translated {len(translations)}/{len(sentences)} distinct contexts", flush=True)
    export_csv(args.out, records, translations)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
