import pytest

from app.tools.prepare_vocab_importer import parse_rows, split_question_writes


HEADERS = [
    "record_id", "word_en", "intended_meaning_th", "audio_lesson_id",
    "audio_key", "proposed_stage", "context_sentence_en", "context_sentence_th", "option_a_th",
    "option_b_th", "option_c_th", "correct_option", "source_lessons",
]
VALID = [
    "pv_571bd53574593a96", "A cold", "เป็นหวัด", "4.9", "4.9_prepare_1",
    "Beginner", "Do you have a cold?", "คุณเป็นหวัดหรือเปล่า", "วิ่ง", "เป็นหวัด", "นั่ง", "B", "4.9",
]


def test_parses_reviewed_row_with_source_lessons():
    result = parse_rows([HEADERS, VALID])
    assert result[0].vocab["audio_lesson_external_id"] == "4.9"
    assert result[0].question == {
        "source_key": "pvq_571bd53574593a96",
        "context_sentence_en": "Do you have a cold?",
        "context_sentence_th": "คุณเป็นหวัดหรือเปล่า",
        "options_th": [
            {"label": "A", "text": "วิ่ง"},
            {"label": "B", "text": "เป็นหวัด"},
            {"label": "C", "text": "นั่ง"},
        ],
        "correct_option": "B",
        "is_active": True,
    }


@pytest.mark.parametrize("change,expected", [
    ({"correct_option": "A"}, "correct option differs"),
    ({"option_c_th": "วิ่ง"}, "Thai options must be distinct"),
    ({"source_lessons": "2.3"}, "source_lessons has no matching"),
    ({"proposed_stage": "Hard"}, "invalid proposed_stage"),
])
def test_rejects_invalid_rows(change, expected):
    row = dict(zip(HEADERS, VALID))
    row.update(change)
    with pytest.raises(ValueError, match=expected):
        parse_rows([HEADERS, [row[h] for h in HEADERS]])


def test_rejects_duplicate_source_keys():
    with pytest.raises(ValueError, match="duplicate record_id"):
        parse_rows([HEADERS, VALID, VALID])


def test_rejects_duplicate_meaning_with_different_record_id():
    other = VALID.copy()
    other[0] = "pv_0123456789abcdef"
    with pytest.raises(ValueError, match="duplicate English word and Thai meaning"):
        parse_rows([HEADERS, VALID, other])


def test_recovers_audio_when_sheet_columns_are_absent():
    omitted = {"audio_lesson_id", "audio_key"}
    headers = [name for name in HEADERS if name not in omitted]
    cells = dict(zip(HEADERS, VALID))
    result = parse_rows([headers, [cells[name] for name in headers]])
    assert result[0].vocab["audio_lesson_external_id"] == "4.9"
    assert result[0].vocab["audio_key"] == "4.9_prepare_1"


def test_question_writes_use_existing_primary_key_without_vocab_constraint():
    questions = [{"source_key": "q10", "vocab_id": 10, "correct_option": "A"},
                 {"source_key": "q11", "vocab_id": 11, "correct_option": "B"}]
    inserts, updates = split_question_writes(
        questions, [{"id": 99, "source_key": "q10", "vocab_id": 10}]
    )
    assert inserts == [{"source_key": "q11", "vocab_id": 11, "correct_option": "B"}]
    assert updates == [{"id": 99, "source_key": "q10", "vocab_id": 10, "correct_option": "A"}]


def test_question_writes_reject_ambiguous_existing_rows():
    with pytest.raises(ValueError, match="Multiple existing questions"):
        split_question_writes([{"source_key": "q10", "vocab_id": 10}],
                              [{"id": 1, "source_key": "q10", "vocab_id": 10},
                               {"id": 2, "source_key": "q11", "vocab_id": 10}])
