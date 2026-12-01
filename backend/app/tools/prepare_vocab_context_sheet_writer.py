"""Write reviewed Thai context translations into the working vocabulary Sheet.

Dry run by default. --apply inserts context_sentence_th immediately after
context_sentence_en if absent, writes the keyed translations, then verifies the
whole worksheet. Existing nonempty translations are never silently replaced.
"""

from __future__ import annotations

import argparse
import csv
import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build

from app.tools.prepare_vocab_importer import GID, KEY_FILE, SHEET_ID

load_dotenv()
DEFAULT_CSV = Path(__file__).parents[4] / "outputs" / "prepare-vocab-review" / "context-th-translations.csv"
NEW_HEADER = "context_sentence_th"


def column_letter(index: int) -> str:
    result = ""
    index += 1
    while index:
        index, remainder = divmod(index - 1, 26)
        result = chr(65 + remainder) + result
    return result


def load_translations(path: Path) -> dict[str, tuple[str, str]]:
    result: dict[str, tuple[str, str]] = {}
    with path.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file)
        if not reader.fieldnames or not {"record_id", "context_sentence_en", NEW_HEADER} <= set(reader.fieldnames):
            raise ValueError("Translation CSV lacks required headers")
        for row in reader:
            key = (row["record_id"] or "").strip()
            en = (row["context_sentence_en"] or "").strip()
            th = (row[NEW_HEADER] or "").strip()
            if not key or not en or not th or key in result:
                raise ValueError(f"Missing or duplicate translation for {key!r}")
            result[key] = (en, th)
    return result


def service_account_file() -> Path:
    configured = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    path = Path(configured).expanduser() if configured else KEY_FILE
    if not path.is_absolute():
        path = Path(__file__).parents[2] / path
    if not path.is_file():
        raise FileNotFoundError(f"Google service-account key not found: {path}")
    return path


def get_service() -> Any:
    credentials = Credentials.from_service_account_file(
        str(service_account_file()),
        scopes=["https://www.googleapis.com/auth/spreadsheets"],
    )
    return build("sheets", "v4", credentials=credentials, cache_discovery=False)


def read_target(service: Any) -> tuple[str, list[list[str]]]:
    metadata = service.spreadsheets().get(
        spreadsheetId=SHEET_ID, fields="sheets(properties(sheetId,title))"
    ).execute()
    matches = [sheet["properties"]["title"] for sheet in metadata.get("sheets", [])
               if sheet["properties"]["sheetId"] == GID]
    if len(matches) != 1:
        raise ValueError(f"Worksheet gid {GID} not found")
    title = matches[0].replace("'", "''")
    data = service.spreadsheets().values().get(
        spreadsheetId=SHEET_ID, range=f"'{title}'", valueRenderOption="FORMATTED_VALUE"
    ).execute()
    return title, data.get("values", [])


def verify_source(rows: list[list[str]], translations: dict[str, tuple[str, str]]) -> tuple[int, list[str]]:
    if not rows:
        raise ValueError("Worksheet is empty")
    headers = [str(value).strip() for value in rows[0]]
    if len(headers) != len(set(headers)):
        raise ValueError("Duplicate worksheet header")
    required = {"record_id", "context_sentence_en"}
    if not required <= set(headers):
        raise ValueError(f"Worksheet is missing {sorted(required - set(headers))}")
    key_col, en_col = headers.index("record_id"), headers.index("context_sentence_en")
    th_col = headers.index(NEW_HEADER) if NEW_HEADER in headers else None
    if th_col is not None and th_col != en_col + 1:
        raise ValueError("Existing context_sentence_th column is not beside context_sentence_en")
    ids: list[str] = []
    for row_number, row in enumerate(rows[1:], start=2):
        if not any(str(value).strip() for value in row):
            continue
        key = str(row[key_col]).strip() if len(row) > key_col else ""
        en = str(row[en_col]).strip() if len(row) > en_col else ""
        if key not in translations or translations[key][0] != en:
            raise ValueError(f"Sheet/translation mismatch at row {row_number}: {key}")
        if th_col is not None and len(row) > th_col:
            existing_th = str(row[th_col]).strip()
            if existing_th and existing_th != translations[key][1]:
                raise ValueError(f"Conflicting existing Thai translation at row {row_number}: {key}")
        ids.append(key)
    if len(ids) != len(set(ids)) or set(ids) != set(translations):
        raise ValueError("Sheet record IDs do not exactly match translation CSV")
    return en_col + 1, ids


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", type=Path, default=DEFAULT_CSV)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    translations = load_translations(args.csv)
    service = get_service()
    title, before = read_target(service)
    target_col, ids = verify_source(before, translations)
    headers = [str(value).strip() for value in before[0]]
    print(f"Validated {len(ids)} Sheet rows; target column {column_letter(target_col)}")
    if not args.apply:
        print("Dry run only; pass --apply to write the Thai context column")
        return 0

    if NEW_HEADER not in headers:
        service.spreadsheets().batchUpdate(
            spreadsheetId=SHEET_ID,
            body={"requests": [{"insertDimension": {
                "range": {"sheetId": GID, "dimension": "COLUMNS",
                          "startIndex": target_col, "endIndex": target_col + 1},
                "inheritFromBefore": True,
            }}]},
        ).execute()
    title, after_insert = read_target(service)
    actual_col, actual_ids = verify_source(after_insert, translations)
    if actual_col != target_col or actual_ids != ids:
        raise ValueError("Worksheet changed during column insertion")
    if NEW_HEADER not in [str(value).strip() for value in after_insert[0]]:
        # An inserted blank column is omitted from the values response until written.
        pass
    letter = column_letter(target_col)
    values = [[NEW_HEADER]] + [[translations[key][1]] for key in ids]
    service.spreadsheets().values().update(
        spreadsheetId=SHEET_ID,
        range=f"'{title}'!{letter}1:{letter}{len(values)}",
        valueInputOption="RAW",
        body={"values": values},
    ).execute()
    _, after = read_target(service)
    verify_source(after, translations)
    final_headers = [str(value).strip() for value in after[0]]
    if final_headers.index(NEW_HEADER) != target_col:
        raise ValueError("Thai context column was not written at the expected position")
    for row_number, key in enumerate(ids, start=2):
        if len(after[row_number - 1]) <= target_col or after[row_number - 1][target_col] != translations[key][1]:
            raise ValueError(f"Thai context verification failed at row {row_number}")
    print(f"Wrote and verified {len(ids)} Thai context translations")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
