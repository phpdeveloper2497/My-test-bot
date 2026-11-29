"""Smart parser for medical/educational test files (.txt and .docx).

Supports:
1. Inline asterisk marker on the correct option: `C) Fekal-oral *`
2. End-of-file inline answer key: `1-C, 2-B, 3-A` or `1. C`
3. End-of-file table answer key: `| 1. A | 21. A | ... |` or Word (.docx) tables
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from docx import Document
from pypdf import PdfReader


@dataclass
class ParsedQuestion:
    number: int
    text: str
    options: list[str]
    correct_index: Optional[int] = None


@dataclass
class ParseResult:
    title: str
    questions: list[ParsedQuestion] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def valid_questions(self) -> list[ParsedQuestion]:
        return [
            q
            for q in self.questions
            if q.correct_index is not None and 0 <= q.correct_index < len(q.options) and len(q.options) >= 2
        ]


QUESTION_START_RE = re.compile(r"^\s*(\d{1,4})\s*[.)]\s*([^\d\s].*)$")
OPTION_START_RE = re.compile(r"^\s*(\*?)\s*([A-Fa-f])\s*(\*?)\s*[.)]\s*(.+)$")
KEY_HEADER_RE = re.compile(
    r"(javoblar\s*kaliti|test\s*javoblari|kalitlar|to['‘`]?g['‘`]?ri\s*javoblar|javoblar\s*:?\s*$)",
    re.IGNORECASE,
)
# Matches pairs like: 1-C, 1. A, 1) B, 1: D, 1 - A
KEY_PAIR_RE = re.compile(r"(?:^|[\s|,;])(\d{1,4})\s*[-.):]\s*([A-Fa-f])(?=$|[\s|,;])")

OPTION_LETTERS = "ABCDEF"


def _read_text_and_tables(file_path: Path) -> tuple[str, list[list[list[str]]]]:
    """Read plain text lines and optional Word tables from .txt, .docx, or .pdf."""
    suffix = file_path.suffix.lower()
    if suffix == ".docx":
        doc = Document(str(file_path))
        lines = [p.text for p in doc.paragraphs]
        tables: list[list[list[str]]] = []
        for table in doc.tables:
            t_rows: list[list[str]] = []
            for row in table.rows:
                t_rows.append([cell.text.strip() for cell in row.cells])
            tables.append(t_rows)
        return "\n".join(lines), tables

    if suffix == ".pdf":
        reader = PdfReader(str(file_path))
        pages_text = [page.extract_text() or "" for page in reader.pages]
        return "\n".join(pages_text), []

    # .txt or other plain-text format
    for enc in ("utf-8-sig", "utf-8", "cp1251", "latin-1"):
        try:
            return file_path.read_text(encoding=enc), []
        except UnicodeDecodeError:
            continue
    return file_path.read_text(encoding="utf-8", errors="replace"), []


def _extract_keys_from_text(text: str) -> dict[int, int]:
    """Extract {question_number: option_index} from answer key text."""
    keys: dict[int, int] = {}
    for match in KEY_PAIR_RE.finditer(text):
        q_num = int(match.group(1))
        letter = match.group(2).upper()
        if letter in OPTION_LETTERS:
            keys[q_num] = OPTION_LETTERS.index(letter)
    return keys


def _extract_keys_from_tables(tables: list[list[list[str]]]) -> dict[int, int]:
    """Extract {question_number: option_index} from Word tables."""
    keys: dict[int, int] = {}
    for table in tables:
        for row in table:
            # First try each cell individually (e.g. "1. A")
            joined = " | ".join(row)
            keys.update(_extract_keys_from_text(joined))
            # Also try pairs of adjacent cells: ["1", "A"]
            for i in range(len(row) - 1):
                c1 = row[i].strip().rstrip(".)")
                c2 = row[i + 1].strip().upper()
                if c1.isdigit() and len(c2) == 1 and c2 in OPTION_LETTERS:
                    keys[int(c1)] = OPTION_LETTERS.index(c2)
    return keys


def _clean_option_text(raw: str) -> tuple[str, bool]:
    """Remove trailing/leading `*` marker and return (cleaned_text, has_asterisk)."""
    s = raw.strip()
    has_star = False
    if s.endswith("*"):
        has_star = True
        s = s[:-1].rstrip()
    elif s.startswith("*"):
        has_star = True
        s = s[1:].lstrip()
    return s, has_star


def parse_questions_file(file_path: str | Path, fallback_title: str = "Test") -> ParseResult:
    """Parse a .txt or .docx file into structured questions."""
    path = Path(file_path)
    raw_text, tables = _read_text_and_tables(path)
    return parse_questions_text(raw_text, tables=tables, fallback_title=fallback_title)


def parse_questions_text(
    raw_text: str,
    tables: Optional[list[list[list[str]]]] = None,
    fallback_title: str = "Test",
) -> ParseResult:
    """Parse raw text (and optional tables) into a ParseResult."""
    lines = [line.rstrip() for line in raw_text.splitlines()]

    # Detect title from first non-empty line before question 1
    title = fallback_title
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if QUESTION_START_RE.match(stripped):
            break
        title = stripped[:120]
        break

    # Split out answer-key section if present
    question_lines: list[str] = []
    key_lines: list[str] = []
    in_key_section = False

    for line in lines:
        stripped = line.strip()
        if not in_key_section:
            if KEY_HEADER_RE.search(stripped):
                in_key_section = True
                key_lines.append(stripped)
                continue
            # Also detect pipe-table answer rows like `| 1. A | 21. A |`
            if stripped.startswith("|") and len(KEY_PAIR_RE.findall(stripped)) >= 2:
                in_key_section = True
                key_lines.append(stripped)
                continue
            # Also detect dense key lines like `1-C, 2-B, 3-A, ...`
            if len(KEY_PAIR_RE.findall(stripped)) >= 3 and not OPTION_START_RE.match(stripped):
                in_key_section = True
                key_lines.append(stripped)
                continue
            question_lines.append(line)
        else:
            key_lines.append(line)

    questions: list[ParsedQuestion] = []
    current_q: Optional[ParsedQuestion] = None
    last_option_letter_idx: Optional[int] = None

    for line in question_lines:
        stripped = line.strip()
        if not stripped:
            continue

        opt_match = OPTION_START_RE.match(stripped)
        if opt_match and current_q is not None:
            has_prefix_star = bool(opt_match.group(1) or opt_match.group(3))
            letter = opt_match.group(2).upper()
            opt_idx = OPTION_LETTERS.index(letter)
            opt_text, has_text_star = _clean_option_text(opt_match.group(4))
            has_star = has_prefix_star or has_text_star

            # Ensure options list aligns sequentially
            while len(current_q.options) < opt_idx:
                current_q.options.append("")
            if opt_idx == len(current_q.options):
                current_q.options.append(opt_text)
            else:
                current_q.options[opt_idx] = opt_text

            if has_star:
                current_q.correct_index = opt_idx
            last_option_letter_idx = opt_idx
            continue

        q_match = QUESTION_START_RE.match(stripped)
        if q_match:
            if current_q is not None:
                questions.append(current_q)
            q_num = int(q_match.group(1))
            q_text = q_match.group(2).strip()
            current_q = ParsedQuestion(number=q_num, text=q_text, options=[])
            last_option_letter_idx = None
            continue

        # Continuation line for either the current option or question text
        if current_q is not None:
            if last_option_letter_idx is not None and last_option_letter_idx < len(current_q.options):
                cont_text, has_star = _clean_option_text(stripped)
                current_q.options[last_option_letter_idx] = (
                    f"{current_q.options[last_option_letter_idx]} {cont_text}".strip()
                )
                if has_star:
                    current_q.correct_index = last_option_letter_idx
            elif not current_q.options:
                current_q.text = f"{current_q.text} {stripped}".strip()

    if current_q is not None:
        questions.append(current_q)

    # Extract keys from key_lines and Word tables
    keys: dict[int, int] = {}
    if key_lines:
        keys.update(_extract_keys_from_text("\n".join(key_lines)))
    if tables:
        keys.update(_extract_keys_from_tables(tables))

    warnings: list[str] = []
    errors: list[str] = []

    for q in questions:
        key_idx = keys.get(q.number)
        if q.correct_index is None and key_idx is not None:
            if 0 <= key_idx < len(q.options):
                q.correct_index = key_idx
            else:
                errors.append(
                    f"{q.number}-savol: kalitdagi javob ({OPTION_LETTERS[key_idx]}) variantlar sonidan tashqarida."
                )
        elif q.correct_index is not None and key_idx is not None and q.correct_index != key_idx:
            warnings.append(
                f"{q.number}-savol: '*' belgisi ({OPTION_LETTERS[q.correct_index]}) "
                f"va kalit ({OPTION_LETTERS[key_idx]}) mos emas; '*' tanlandi."
            )

        if len(q.options) < 2:
            errors.append(f"{q.number}-savol: kamida 2 ta javob varianti topilmadi.")
        elif q.correct_index is None:
            errors.append(f"{q.number}-savol: to‘g‘ri javob belgilanmagan ('*' ham, kalit ham topilmadi).")

    return ParseResult(title=title, questions=questions, warnings=warnings, errors=errors)
