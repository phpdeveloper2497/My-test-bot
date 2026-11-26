"""SQLite database layer for storing quizzes and questions."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from parser import ParsedQuestion

DB_PATH = Path(__file__).parent / "quiz_bot.db"


@dataclass
class QuizSummary:
    id: int
    title: str
    question_count: int
    created_at: str


@dataclass
class StoredQuestion:
    id: int
    number: int
    text: str
    options: list[str]
    correct_index: int


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db() -> None:
    with _connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS quizzes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                created_by INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS questions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                quiz_id INTEGER NOT NULL REFERENCES quizzes(id) ON DELETE CASCADE,
                number INTEGER NOT NULL,
                text TEXT NOT NULL,
                options_json TEXT NOT NULL,
                correct_index INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS active_sessions (
                user_id INTEGER PRIMARY KEY,
                session_json TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """
        )


def create_quiz(title: str, created_by: int, questions: list[ParsedQuestion]) -> int:
    with _connect() as conn:
        cur = conn.execute(
            "INSERT INTO quizzes (title, created_by) VALUES (?, ?)",
            (title, created_by),
        )
        quiz_id = cur.lastrowid
        conn.executemany(
            """
            INSERT INTO questions (quiz_id, number, text, options_json, correct_index)
            VALUES (?, ?, ?, ?, ?)
            """,
            [
                (
                    quiz_id,
                    q.number,
                    q.text,
                    json.dumps(q.options, ensure_ascii=False),
                    q.correct_index,
                )
                for q in questions
            ],
        )
        return int(quiz_id)


def list_quizzes() -> list[QuizSummary]:
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT q.id, q.title, q.created_at, COUNT(qs.id) AS q_count
            FROM quizzes q
            LEFT JOIN questions qs ON qs.quiz_id = q.id
            GROUP BY q.id
            ORDER BY q.id DESC
            """
        ).fetchall()
        return [
            QuizSummary(
                id=row["id"],
                title=row["title"],
                question_count=row["q_count"],
                created_at=row["created_at"],
            )
            for row in rows
        ]


def get_quiz_info(quiz_id: int) -> Optional[QuizSummary]:
    with _connect() as conn:
        row = conn.execute(
            """
            SELECT q.id, q.title, q.created_at, COUNT(qs.id) AS q_count
            FROM quizzes q
            LEFT JOIN questions qs ON qs.quiz_id = q.id
            WHERE q.id = ?
            GROUP BY q.id
            """,
            (quiz_id,),
        ).fetchone()
        if not row:
            return None
        return QuizSummary(
            id=row["id"],
            title=row["title"],
            question_count=row["q_count"],
            created_at=row["created_at"],
        )


def get_quiz_questions(quiz_id: int) -> list[StoredQuestion]:
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT id, number, text, options_json, correct_index
            FROM questions
            WHERE quiz_id = ?
            ORDER BY number ASC, id ASC
            """,
            (quiz_id,),
        ).fetchall()
        return [
            StoredQuestion(
                id=row["id"],
                number=row["number"],
                text=row["text"],
                options=json.loads(row["options_json"]),
                correct_index=row["correct_index"],
            )
            for row in rows
        ]


def delete_quiz(quiz_id: int) -> bool:
    with _connect() as conn:
        cur = conn.execute("DELETE FROM quizzes WHERE id = ?", (quiz_id,))
        return cur.rowcount > 0


def save_session_json(user_id: int, session_json: str) -> None:
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO active_sessions (user_id, session_json, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(user_id) DO UPDATE SET
                session_json = excluded.session_json,
                updated_at = CURRENT_TIMESTAMP
            """,
            (user_id, session_json),
        )


def load_session_json(user_id: int) -> Optional[str]:
    with _connect() as conn:
        row = conn.execute(
            "SELECT session_json FROM active_sessions WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        return row["session_json"] if row else None


def delete_session(user_id: int) -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM active_sessions WHERE user_id = ?", (user_id,))
