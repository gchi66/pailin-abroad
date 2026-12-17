import csv
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.tools.notification_importer import (
    Template, bootstrap_keys, import_templates, parse_workbook,
    read_canonical_csv, read_workbook, rule_for, validate_templates,
)


HEADERS = ["", "When", "Title", "Body", "title_th", "body_th", "template_key"]


def sheet(when="No streak yet / first challenge", *, key="lunch_start_01"):
    return [
        ["", "Lunchtime reminder copy"], [], ["x", "Start a streak"], HEADERS,
        ["", when, "A quick challenge?", "Join Pailin today.", "มาลองชาเลนจ์กัน!", "มาฝึกกับไพลินวันนี้", key],
    ]


def workbook(lunch=None):
    return {"Lunchtime copy": lunch or sheet(), "Evening copy": []}


def test_reads_sectioned_sheet_with_repeated_headers_and_inherited_when():
    rows = sheet()
    rows += [["", "", "Another message", "More practice.", "อีกข้อความ", "มาฝึกกัน", "lunch_start_02"],
             [], ["x", "Keep a streak going"], HEADERS,
             ["", "Streak not earned today", "Keep going", "A lesson also counts.", "ไปต่อกัน", "เรียนบทเรียนก็ได้", "lunch_continue_01"]]
    result = parse_workbook(workbook(rows))
    assert [item.data["kind"] for item in result] == ["streak_start", "streak_start", "streak_continue"]
    assert result[1].data["group_key"] == result[0].data["group_key"]
    assert result[0].row == 5
    assert not any(item.data["enabled"] for item in result)


def test_condition_does_not_inherit_across_sections():
    rows = sheet() + [["x", "Keep a streak going"], HEADERS,
                     ["", "", "Wrong", "Do not guess its audience", "ผิด", "อย่าเดากลุ่ม", "invalid_group_01"]]
    with pytest.raises(ValueError, match="Unrecognized When"):
        parse_workbook(workbook(rows))


@pytest.mark.parametrize("label,expected", [
    ("Today would earn day 7", (7, None, None)),
    ("Today would earn day 30, 40, 50 (every 10 days)", (None, 10, 30)),
    ("Today would earn day 7, 14, 21, 28, etc (every 7 days)", (None, 7, 7)),
    ("Challenge inactivity: day 5", (5, None, None)),
])
def test_exact_and_repeating_day_rules(label, expected):
    result = rule_for(label, "evening")
    assert tuple(result[field] for field in ("day_value", "every_days", "from_day")) == expected


@pytest.mark.parametrize("label", [
    "Today would earn day 30, 50 (every 10 days)", "Today would earn day 7, 14",
    "Today would earn day 30 (every 0 days)", "Maybe send sometimes",
])
def test_rejects_ambiguous_or_unsupported_conditions(label):
    with pytest.raises(ValueError):
        rule_for(label, "lunchtime")


def test_normalizes_milestone_placeholder_without_changing_other_copy():
    rows = sheet("Today would earn day 7")
    rows[-1][2:6] = ["Reach (x) days!", "Pailin believes in you.", "ครบ (x) วันเลย!", "ไพลินเชื่อในตัวเธอ"]
    result = parse_workbook(workbook(rows))[0].data
    assert result["title_en"] == "Reach {target_streak_days} days!"
    assert result["title_th"] == "ครบ {target_streak_days} วันเลย!"
    assert result["body_en"] == "Pailin believes in you."


@pytest.mark.parametrize("change,match", [
    ({"body_th": None}, "Thai title and body"),
    ({"title_en": "Hi {email}"}, "placeholder"),
    ({"title_en": "Reach {target_streak_days}"}, "milestone rule"),
    ({"day_value": 2}, "Invalid day"),
    ({"priority": -1}, "Priority"),
    ({"every_days": 0}, "Invalid day"),
])
def test_rejects_bad_template_fields(change, match):
    original = parse_workbook(workbook())[0]
    with pytest.raises(ValueError, match=match):
        validate_templates([Template({**original.data, **change}, original.tab, original.row)])


def test_allows_complete_english_fallback_but_not_mismatched_placeholders():
    original = parse_workbook(workbook())[0]
    result = validate_templates([Template({**original.data, "title_th": None, "body_th": None}, "test", 1)])
    assert result[0].data["title_th"] is None
    milestone = {**original.data, **rule_for("Today would earn day 7", "lunchtime"), "title_en": "Day (x)"}
    with pytest.raises(ValueError, match="placeholder names do not match"):
        validate_templates([Template(milestone, "test", 1)])


def test_rejects_duplicate_keys_and_inconsistent_group_members():
    original = parse_workbook(workbook())[0]
    with pytest.raises(ValueError, match="Duplicate template key"):
        validate_templates([original, original])
    changed = Template({**original.data, "key": "lunch_start_02", "priority": 99}, "test", 2)
    with pytest.raises(ValueError, match="Inconsistent rule fields"):
        validate_templates([original, changed])


def test_keys_survive_copy_edits_and_row_reordering():
    rows = sheet() + [["", "No streak yet / first challenge", "Other", "Body", "อีกข้อความ", "เนื้อหา", "lunch_start_02"]]
    first = parse_workbook(workbook(rows))
    rows[-1][2] = "Edited title"
    rows[-2], rows[-1] = rows[-1], rows[-2]
    second = parse_workbook(workbook(rows))
    assert {item.data["key"] for item in first} == {item.data["key"] for item in second}
    assert next(item for item in second if item.data["key"] == "lunch_start_02").data["title_en"] == "Edited title"


def test_bootstrap_requires_saving_keys_and_round_trips_canonical_csv(tmp_path):
    tabs = workbook(sheet(key=""))
    with pytest.raises(ValueError, match="missing template_key"):
        parse_workbook(tabs)
    result = parse_workbook(tabs, require_keys=False)
    with pytest.raises(ValueError, match="must be saved"):
        import_templates(result, None)
    # Bootstrap expects the same two source tabs but an empty tab has no width;
    # use a real header-only empty section for the second tab.
    tabs["Evening copy"] = [["", "Evening reminder copy"], ["x", "First challenge"], HEADERS]
    outputs = bootstrap_keys(tabs, result, tmp_path)
    saved = read_canonical_csv(outputs[0])
    assert saved[0].data == result[0].data
    assert not saved[0].generated_key
    with pytest.raises(ValueError, match="already exists"):
        bootstrap_keys(tabs, result, tmp_path)
    keyed = list(csv.reader((tmp_path / "lunchtime-keyed.csv").open(encoding="utf-8-sig")))
    # Existing key column is reused, not duplicated.
    assert len(keyed[3]) == len(HEADERS)
    assert keyed[4][-1] == saved[0].data["key"]
    assert parse_workbook({"Lunchtime copy": keyed, "Evening copy": tabs["Evening copy"]})[0].data == saved[0].data


def test_xlsx_reader_preserves_physical_rows(tmp_path):
    from openpyxl import Workbook
    wb = Workbook()
    wb.active.title = "Lunchtime copy"
    wb.create_sheet("Evening copy")
    for row in sheet():
        wb.active.append(row)
    path = tmp_path / "copy.xlsx"
    wb.save(path)
    wb.close()
    assert parse_workbook(read_workbook(path))[0].row == 5


def test_atomic_import_is_one_rpc_and_validates_before_writing():
    calls = []
    class Client:
        def rpc(self, name, payload):
            calls.append((name, payload))
            return SimpleNamespace(execute=lambda: SimpleNamespace(data=len(payload["p_templates"])))
    original = parse_workbook(workbook())
    assert import_templates(original, Client()) == 1
    assert calls[0][0] == "import_notification_templates"
    with pytest.raises(ValueError):
        import_templates(original + original, Client())
    assert len(calls) == 1
