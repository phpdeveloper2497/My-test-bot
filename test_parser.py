"""Unit tests for parser.py and shuffling logic."""

from __future__ import annotations

import tempfile
from pathlib import Path

from docx import Document

import db
from bot import QuizConfig, _prepare_questions
from parser import parse_questions_file, parse_questions_text

SAMPLE_STAR_AND_KEY = """YUQUMLI KASALLIKLAR FANIDAN 200 TA TEST SAVOLLARI
1. Ichak infeksiyalari asosan qanday yo‘l bilan yuqadi?
A) Transmissiv
B) Parenteral
C) Fekal-oral *
D) Havo-tomchi
2. Ichak infeksiyalarining asosiy yuqish omili qaysi?
A) Shovqin
B) Ifloslangan suv va oziq-ovqat *
C) Toza havo
D) Quyosh nuri
3. Dizenteriya kasalligining qo‘zg‘atuvchisi nima?
A) Shigella *
B) Vibrion
C) Stafilokokk
D) Salmonella
JAVOBLAR KALITI
1-C, 2-B, 3-A
"""

SAMPLE_TABLE_KEY = """OFTALMOLOGIYA FANIDAN TEST SAVOLLARI
Tibbiyot texnikumi o‘quvchilari uchun  |  III kurs, V-semestr
Ko‘rsatma: Har bir savol uchun bitta to‘g‘ri javobni belgilang.
1. Ko‘z kasalliklarini o‘rganuvchi tibbiyot sohasi nima deb ataladi?
A) Oftalmologiya
B) Otolaringologiya
C) Nevrologiya
D) Kardiologiya
2. Ko‘z olmasining eng tashqi himoya qavati qanday nomlanadi?
A) Tomirli parda
B) Fibroz parda (sklera va shox parda)
C) To‘r parda
D) Shishasimon tana
3. Fibroz pardaning oldingi tiniq va shaffof qismi nima deb ataladi?
A) Sklera
B) Rangdor parda
C) Shox parda
D) Gavhar
OFTALMOLOGIYA FANIDAN TEST JAVOBLARI (KALITLAR)
| 1. A   | 2. B   | 3. C   |
"""


def test_star_format() -> None:
    res = parse_questions_text(SAMPLE_STAR_AND_KEY)
    assert len(res.valid_questions) == 3, f"Expected 3, got {len(res.valid_questions)}"
    assert not res.errors, f"Unexpected errors: {res.errors}"
    assert res.valid_questions[0].correct_index == 2
    assert res.valid_questions[0].options[2] == "Fekal-oral"
    assert res.valid_questions[1].correct_index == 1
    assert res.valid_questions[2].correct_index == 0


def test_table_format() -> None:
    res = parse_questions_text(SAMPLE_TABLE_KEY)
    assert len(res.valid_questions) == 3, f"Expected 3, got {len(res.valid_questions)}"
    assert not res.errors, f"Unexpected errors: {res.errors}"
    assert res.valid_questions[0].correct_index == 0
    assert res.valid_questions[1].correct_index == 1
    assert res.valid_questions[2].correct_index == 2


def test_docx_with_table() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        p = Path(tmpdir) / "test.docx"
        doc = Document()
        doc.add_paragraph("1. Test savol?")
        doc.add_paragraph("A) Noto'g'ri")
        doc.add_paragraph("B) To'g'ri javob")
        doc.add_paragraph("C) Boshqa")
        doc.add_paragraph("D) Yana biri")
        tbl = doc.add_table(rows=1, cols=2)
        tbl.cell(0, 0).text = "1"
        tbl.cell(0, 1).text = "B"
        doc.save(str(p))

        res = parse_questions_file(p)
        assert len(res.valid_questions) == 1
        assert res.valid_questions[0].correct_index == 1
        assert res.valid_questions[0].options[1] == "To'g'ri javob"


def test_shuffle_preserves_correct_answer() -> None:
    res = parse_questions_text(SAMPLE_STAR_AND_KEY)
    stored = [
        db.StoredQuestion(
            id=i + 1,
            number=q.number,
            text=q.text,
            options=q.options,
            correct_index=q.correct_index or 0,
        )
        for i, q in enumerate(res.valid_questions)
    ]
    expected_answers = {q.number: q.options[q.correct_index] for q in stored}

    cfg = QuizConfig(quiz_id=1, shuffle_questions=True, shuffle_options=True)
    for _ in range(10):
        prepared = _prepare_questions(stored, cfg)
        assert len(prepared) == 3
        for pq in prepared:
            assert pq.options[pq.correct_index] == expected_answers[pq.number]


def test_prefix_star_format() -> None:
    sample = """PEDIATRIYA TEST
1. Savol bir?
A) Bir
*B) Ikki
C) Uch
D) To'rt
2. Savol ikki?
*A) Birinchi
B) Ikkinchi
C) Uchinchi
D) To'rtinchi
"""
    res = parse_questions_text(sample)
    assert len(res.valid_questions) == 2, f"Expected 2, got {len(res.valid_questions)}"
    assert not res.errors, f"Unexpected errors: {res.errors}"
    assert res.valid_questions[0].correct_index == 1
    assert res.valid_questions[0].options[1] == "Ikki"
    assert res.valid_questions[1].correct_index == 0
    assert res.valid_questions[1].options[0] == "Birinchi"


if __name__ == "__main__":
    test_star_format()
    test_table_format()
    test_docx_with_table()
    test_shuffle_preserves_correct_answer()
    test_prefix_star_format()
    print("All tests passed!")
