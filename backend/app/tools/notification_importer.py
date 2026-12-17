"""Validate/import bilingual notification copy. Dry-run unless --apply is given.

Public Google Sheet, local XLSX, or the canonical CSV produced by --bootstrap-keys.
No database credentials or application initialization are needed for a dry-run.
Run from backend/: venv/bin/python app/tools/notification_importer.py --help
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from urllib.request import urlopen

SHEET_ID = "1kswVEoabp4yO8VraQm7ShqmLlLFzUIgarP_BODMMol4"
TABS = {"Lunchtime copy": "lunchtime", "Evening copy": "evening"}
SECTIONS = {
    "lunchtime": {"Start a streak", "Keep a streak going", "Reach a milestone"},
    "evening": {"First challenge", "Daily invitation", "Finish your challenge", "Pailin misses you", "Streak milestones"},
}
RULE_FIELDS = ("slot", "kind", "day_value", "every_days", "from_day", "priority")
COPY_FIELDS = ("title_en", "body_en", "title_th", "body_th")
FIELDS = ("key", "group_key", *RULE_FIELDS, *COPY_FIELDS, "enabled")
KINDS = {"streak_start", "first_challenge", "streak_restart", "streak_continue", "streak_earned", "challenge_in_progress", "streak_milestone", "challenge_inactive"}
PLACEHOLDERS = {"streak_days", "target_streak_days", "deadline_time"}
KEY_RE = re.compile(r"^[a-z][a-z0-9_]{2,99}$")


@dataclass(frozen=True)
class Template:
    data: dict[str, Any]
    tab: str
    row: int
    generated_key: bool = False


def text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def read_workbook(source: Path | bytes) -> dict[str, list[list[Any]]]:
    from openpyxl import load_workbook

    workbook = load_workbook(io.BytesIO(source) if isinstance(source, bytes) else source,
                            read_only=True, data_only=True)
    try:
        missing = set(TABS) - set(workbook.sheetnames)
        if missing:
            raise ValueError(f"Missing workbook tabs: {', '.join(sorted(missing))}")
        # XLSX preserves physical row numbers, merged cells and blank rows. Google
        # Visualization CSV can remove blank rows and is unsuitable for ID pastes.
        return {tab: [list(row) for row in workbook[tab].iter_rows(values_only=True)] for tab in TABS}
    finally:
        workbook.close()


def read_public_sheet(sheet: str) -> dict[str, list[list[Any]]]:
    if sheet.startswith("https://"):
        parsed = urlparse(sheet)
        match = re.fullmatch(r"/spreadsheets/d/([A-Za-z0-9_-]+)/.*", parsed.path)
        if parsed.hostname != "docs.google.com" or not match:
            raise ValueError("Expected a docs.google.com spreadsheet URL")
        sheet = match.group(1)
    if not re.fullmatch(r"[A-Za-z0-9_-]+", sheet):
        raise ValueError("Invalid Google Sheet ID")
    url = f"https://docs.google.com/spreadsheets/d/{sheet}/export?format=xlsx"
    with urlopen(url, timeout=45) as response:
        content = response.read(10_000_001)
    if len(content) > 10_000_000:
        raise ValueError("Notification workbook exceeds the 10 MB import limit")
    return read_workbook(content)


def rule_for(when: str, slot: str) -> dict[str, Any]:
    label = " ".join(when.casefold().split())
    fixed = {
        "no streak yet / first challenge": ("streak_start", 50),
        "never completed a challenge": ("first_challenge", 70),
        "streak broken / restart today": ("streak_restart", 50),
        "streak not earned today": ("streak_continue", 50),
        "streak earned through a lesson": ("streak_earned", 50),
        "challenge started, incomplete": ("challenge_in_progress", 90),
    }
    day = every = start = None
    if label in fixed:
        kind, priority = fixed[label]
        suffix = kind
    elif match := re.fullmatch(r"challenge inactivity: day (\d+)", label):
        kind, priority, day = "challenge_inactive", 80, int(match[1])
        suffix = f"{kind}_{day:02d}"
    elif match := re.fullmatch(r"today would earn day (.+)", label):
        kind, priority = "streak_milestone", 100
        numbers = [int(n) for n in re.findall(r"\d+", match[1].split("(")[0])]
        recurrence = re.search(r"\(every (\d+) days\)", match[1])
        if recurrence:
            every = int(recurrence[1])
            if not numbers or every <= 0 or any(b - a != every for a, b in zip(numbers, numbers[1:])):
                raise ValueError(f"Invalid milestone recurrence: {when}")
            start = numbers[0]
            suffix = f"{kind}_every_{every}_from_{start}"
        elif re.fullmatch(r"\d+", match[1]):
            day = int(match[1])
            suffix = f"{kind}_{day:02d}"
        else:
            raise ValueError(f"Unrecognized milestone condition: {when}")
    else:
        raise ValueError(f"Unrecognized When condition: {when!r}")
    return dict(group_key=f"{slot}_{suffix}", slot=slot, kind=kind,
                day_value=day, every_days=every, from_day=start, priority=priority)


def boolean(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    normalized = text(value).casefold()
    if normalized in {"", "false", "no", "0"}:
        return False
    if normalized in {"true", "yes", "1"}:
        return True
    raise ValueError(f"Invalid enabled value: {value!r}")


def parse_workbook(tabs: dict[str, list[list[Any]]], require_keys: bool = True) -> list[Template]:
    templates: list[Template] = []
    errors: list[str] = []
    counters: Counter[str] = Counter()
    for tab, slot in TABS.items():
        if tab not in tabs:
            raise ValueError(f"Missing tab {tab}")
        headers: dict[str, int] | None = None
        section = None
        previous_when = ""
        for row_number, raw in enumerate(tabs[tab], 1):
            values = [text(v) for v in raw]
            if not any(values):
                continue
            normalized = [v.casefold() for v in values]
            if {"when", "title", "body", "title_th", "body_th"} <= set(normalized):
                populated = [v for v in normalized if v]
                if len(populated) != len(set(populated)):
                    errors.append(f"{tab}:{row_number}: duplicate column headers")
                headers = {v: i for i, v in enumerate(normalized) if v}
                continue
            heading = next((v for v in values if v in SECTIONS[slot]), None)
            if heading and all(not v or v == "x" or v == heading for v in values):
                section, previous_when = heading, ""
                continue
            if values[0].casefold() == "x" and heading is None:
                errors.append(f"{tab}:{row_number}: unrecognized section heading")
                section = None
                continue
            if not headers or not section:
                continue
            def cell(name: str) -> str:
                index = headers.get(name)
                return values[index] if index is not None and index < len(values) else ""
            when = cell("when")
            if when.casefold() in {"copy source", "selection rule"}:
                section = None
                continue
            if not any(cell(name) for name in ("title", "body", "title_th", "body_th")):
                continue
            try:
                previous_when = when or previous_when
                rule = rule_for(previous_when, slot)
                counters[rule["group_key"]] += 1
                key = cell("template_key") or cell("key")
                generated = not key
                if require_keys and generated:
                    raise ValueError("missing template_key; run --bootstrap-keys once and add the keys to the Sheet")
                data = dict(key=key or f'{rule["group_key"]}_{counters[rule["group_key"]]:02d}',
                            **rule, title_en=cell("title"), body_en=cell("body"),
                            title_th=cell("title_th") or None, body_th=cell("body_th") or None,
                            enabled=boolean(cell("enabled")))
                templates.append(Template(data, tab, row_number, generated))
            except ValueError as exc:
                errors.append(f"{tab}:{row_number}: {exc}")
    if errors:
        raise ValueError("Invalid source rows:\n" + "\n".join(errors[:40]))
    return validate_templates(templates)


def placeholders(value: str) -> set[str]:
    fields = set(re.findall(r"\{([a-z_]+)\}", value))
    remainder = re.sub(r"\{[a-z_]+\}", "", value)
    if "{" in remainder or "}" in remainder or fields - PLACEHOLDERS:
        raise ValueError(f"Unsupported or malformed placeholder in {value!r}")
    return fields


def validate_templates(templates: list[Template]) -> list[Template]:
    if not templates:
        raise ValueError("No notification templates found")
    seen: set[str] = set()
    groups: dict[str, tuple[Any, ...]] = {}
    errors = []
    result = []
    for item in templates:
        row = dict(item.data)
        try:
            for field in ("key", "group_key"):
                if not KEY_RE.fullmatch(row[field]):
                    raise ValueError(f"Invalid {field}: {row[field]!r}")
            if row["key"] in seen:
                raise ValueError(f'Duplicate template key: {row["key"]}')
            seen.add(row["key"])
            if row["slot"] not in TABS.values() or row["kind"] not in KINDS:
                raise ValueError("Unsupported slot or kind")
            if not isinstance(row["priority"], int) or not 0 <= row["priority"] <= 1000:
                raise ValueError("Priority must be between 0 and 1000")
            day, every, start = (row[name] for name in ("day_value", "every_days", "from_day"))
            positive = lambda n: type(n) is int and n > 0
            if row["kind"] == "streak_milestone":
                valid = (positive(day) and every is None and start is None) or (day is None and positive(every) and positive(start))
            elif row["kind"] == "challenge_inactive":
                valid = positive(day) and every is None and start is None
            else:
                valid = day is None and every is None and start is None
            if not valid:
                raise ValueError("Invalid day/recurrence fields for this kind")
            signature = tuple(row[field] for field in RULE_FIELDS)
            group = row["group_key"]
            if group in groups and groups[group] != signature:
                raise ValueError(f"Inconsistent rule fields within group {group}")
            groups[group] = signature
            if not row["title_en"] or not row["body_en"]:
                raise ValueError("Both English title and body are required")
            if bool(row["title_th"]) != bool(row["body_th"]):
                raise ValueError("Thai title and body must both be present or both blank")
            for field in COPY_FIELDS:
                if row[field]:
                    # Authored (x) always denotes the target milestone, not the
                    # user's current streak. Preserve all other wording.
                    row[field] = row[field].replace("(x)", "{target_streak_days}")
                    fields = placeholders(row[field])
                    if "target_streak_days" in fields and row["kind"] != "streak_milestone":
                        raise ValueError("Target streak placeholder requires a milestone rule")
            en_fields = placeholders(row["title_en"] + row["body_en"])
            th_fields = placeholders((row["title_th"] or "") + (row["body_th"] or ""))
            if row["title_th"] and en_fields != th_fields:
                raise ValueError("English and Thai placeholder names do not match")
            if not isinstance(row["enabled"], bool):
                raise ValueError("enabled must be boolean")
            result.append(Template(row, item.tab, item.row, item.generated_key))
        except (ValueError, KeyError, TypeError) as exc:
            errors.append(f"{item.tab}:{item.row}: {exc}")
    if errors:
        raise ValueError("Invalid templates:\n" + "\n".join(errors[:40]))
    return result


def read_canonical_csv(path: Path) -> list[Template]:
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if not set(FIELDS) <= set(reader.fieldnames or []):
            raise ValueError(f"Canonical CSV requires: {', '.join(FIELDS)}")
        result = []
        for number, raw in enumerate(reader, 2):
            if not any(raw.values()):
                continue
            row = {field: text(raw[field]) for field in FIELDS}
            for name in ("day_value", "every_days", "from_day"):
                row[name] = int(row[name]) if row[name] else None
            row["priority"] = int(row["priority"])
            row["enabled"] = boolean(row["enabled"])
            row["title_th"], row["body_th"] = row["title_th"] or None, row["body_th"] or None
            result.append(Template(row, path.name, number))
    return validate_templates(result)


def bootstrap_keys(tabs: dict[str, list[list[Any]]], templates: list[Template], directory: Path) -> list[Path]:
    outputs = [directory / "notification-templates.csv"] + [directory / f"{slot}-keyed.csv" for slot in TABS.values()]
    if any(path.exists() for path in outputs):
        raise ValueError("Bootstrap output already exists. Do not regenerate IDs after importing; use the saved keys.")
    directory.mkdir(parents=True, exist_ok=True)
    with outputs[0].open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(item.data for item in templates)
    by_location = {(item.tab, item.row): item.data["key"] for item in templates}
    for tab, slot in TABS.items():
        source = tabs[tab]
        width = max(i + 1 for row in source for i, value in enumerate(row) if text(value))
        key_col = next((i for row in source for i, value in enumerate(row)
                        if text(value).casefold() in {"template_key", "key"}), width)
        # A keyed CSV retains all existing sheet columns and physical blank rows.
        # Import it to replace the matching tab; no row-number-only key mapping.
        end = max(i for i, row in enumerate(source, 1) if any(text(v) for v in row))
        with (directory / f"{slot}-keyed.csv").open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            for number, row in enumerate(source[:end], 1):
                values = [text(v) for v in row[:width]] + [""] * max(0, width - len(row))
                key = by_location.get((tab, number), "")
                if {"when", "title", "body"} <= {v.casefold() for v in values}:
                    key = "template_key"
                if key_col == width:
                    values.append(key)
                else:
                    values[key_col] = key
                writer.writerow(values)
    return outputs


def import_templates(templates: list[Template], client: Any) -> int:
    validated = validate_templates(templates)
    if any(item.generated_key for item in validated):
        raise ValueError("Generated IDs must be saved with --bootstrap-keys before importing")
    # The server validates groups against existing rows as well, atomically.
    response = client.rpc("import_notification_templates", {
        "p_templates": [item.data for item in validated],
    }).execute()
    return response.data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--sheet", default=SHEET_ID, help="Public Google Sheet ID or edit URL")
    source.add_argument("--xlsx", type=Path, help="Local workbook export")
    source.add_argument("--csv", type=Path, help="Canonical notification-templates.csv with saved stable keys")
    parser.add_argument("--bootstrap-keys", type=Path, metavar="DIRECTORY", help="One-time keyed CSV export. Does not write Supabase.")
    parser.add_argument("--apply", action="store_true", help="Atomically import validated rows into Supabase")
    args = parser.parse_args(argv)
    if args.bootstrap_keys and (args.apply or args.csv):
        parser.error("--bootstrap-keys cannot be combined with --apply or --csv")
    try:
        tabs = None
        if args.csv:
            templates = read_canonical_csv(args.csv)
        else:
            tabs = read_workbook(args.xlsx) if args.xlsx else read_public_sheet(args.sheet)
            templates = parse_workbook(tabs, require_keys=args.apply)
        generated = sum(item.generated_key for item in templates)
        print(f"Validated {len(templates)} templates across {len({item.data['group_key'] for item in templates})} groups.")
        print(json.dumps(dict(Counter(item.data["slot"] for item in templates)), sort_keys=True))
        print(f"Enabled: {sum(item.data['enabled'] for item in templates)}. Missing Thai pairs: {sum(not item.data['title_th'] for item in templates)} (English fallback).")
        if generated:
            print(f"{generated} rows need stable template_key values. Generated preview IDs are not eligible for --apply.")
        if args.bootstrap_keys:
            for path in bootstrap_keys(tabs, templates, args.bootstrap_keys):
                print(f"Wrote {path}")
        if args.apply:
            from dotenv import load_dotenv
            import os
            from supabase import create_client
            load_dotenv(Path(__file__).parents[2] / ".env")
            url = os.environ.get("SUPABASE_URL")
            key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("SUPABASE_KEY")
            if not url or not key:
                raise ValueError("SUPABASE_URL and a service-role credential are required for --apply")
            count = import_templates(templates, create_client(url, key))
            print(f"Imported {count} templates in one transaction. Scheduling is not enabled by this importer.")
        else:
            print("Dry run: Supabase was not accessed.")
        return 0
    except Exception as exc:
        # SDK/network exceptions may include credentials or complete responses.
        # Show validation text, but keep provider failure diagnostics sanitized.
        if isinstance(exc, (ValueError, FileNotFoundError)):
            print(f"Import failed: {exc}")
        else:
            print(f"Import failed ({type(exc).__name__}). Check source access, migration state and service-role credentials.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
