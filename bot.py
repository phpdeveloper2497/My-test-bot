"""Telegram Quiz Bot with smart file import, question & option shuffling, and dual quiz modes."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import random
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    PollAnswer,
)
from dotenv import load_dotenv

import db
from parser import OPTION_LETTERS, ParseResult, parse_questions_file

load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS: set[int] = {
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}

router = Router()


def is_admin(user_id: int) -> bool:
    # If ADMIN_IDS is not configured, allow everyone to upload for easy local testing.
    return not ADMIN_IDS or user_id in ADMIN_IDS


@dataclass
class QuizConfig:
    quiz_id: int
    limit: Optional[int] = None  # None = all
    shuffle_questions: bool = True
    shuffle_options: bool = True
    mode: str = "inline"  # "inline" or "poll"
    time_per_question: Optional[int] = 25  # Default 25s, or 30, 45, None (unlimited)


@dataclass
class PreparedQuestion:
    number: int
    text: str
    options: list[str]
    correct_index: int


@dataclass
class ActiveSession:
    user_id: int
    chat_id: int
    quiz_title: str
    questions: list[PreparedQuestion]
    mode: str
    time_per_question: Optional[int] = None
    started_at: float = field(default_factory=time.time)
    paused: bool = False
    paused_at: Optional[float] = None
    paused_total: float = 0.0
    current_idx: int = 0
    correct_count: int = 0
    wrong_items: list[tuple[PreparedQuestion, Optional[int]]] = field(default_factory=list)
    active_poll_id: Optional[str] = None


@dataclass
class PendingUpload:
    title: str
    result: ParseResult


# In-memory state (per user)
user_configs: dict[int, QuizConfig] = {}
active_sessions: dict[int, ActiveSession] = {}
poll_to_user: dict[str, int] = {}
pending_uploads: dict[int, PendingUpload] = {}
timer_tasks: dict[int, asyncio.Task] = {}


def _cancel_timer(user_id: int) -> None:
    task = timer_tasks.pop(user_id, None)
    if task and not task.done():
        task.cancel()


def _save_session(session: ActiveSession) -> None:
    active_sessions[session.user_id] = session
    payload = {
        "user_id": session.user_id,
        "chat_id": session.chat_id,
        "quiz_title": session.quiz_title,
        "mode": session.mode,
        "time_per_question": session.time_per_question,
        "started_at": session.started_at,
        "paused": session.paused,
        "paused_at": session.paused_at,
        "paused_total": session.paused_total,
        "current_idx": session.current_idx,
        "correct_count": session.correct_count,
        "active_poll_id": session.active_poll_id,
        "questions": [
            {
                "number": q.number,
                "text": q.text,
                "options": q.options,
                "correct_index": q.correct_index,
            }
            for q in session.questions
        ],
        "wrong_items": [
            [
                {
                    "number": q.number,
                    "text": q.text,
                    "options": q.options,
                    "correct_index": q.correct_index,
                },
                chosen,
            ]
            for q, chosen in session.wrong_items
        ],
    }
    db.save_session_json(session.user_id, json.dumps(payload, ensure_ascii=False))


def _get_session(user_id: int) -> Optional[ActiveSession]:
    if user_id in active_sessions:
        return active_sessions[user_id]
    raw = db.load_session_json(user_id)
    if not raw:
        return None
    data = json.loads(raw)
    session = ActiveSession(
        user_id=data["user_id"],
        chat_id=data["chat_id"],
        quiz_title=data["quiz_title"],
        questions=[PreparedQuestion(**q) for q in data["questions"]],
        mode=data["mode"],
        time_per_question=data.get("time_per_question"),
        started_at=data.get("started_at", time.time()),
        paused=data.get("paused", False),
        paused_at=data.get("paused_at"),
        paused_total=data.get("paused_total", 0.0),
        current_idx=data["current_idx"],
        correct_count=data["correct_count"],
        wrong_items=[(PreparedQuestion(**q), chosen) for q, chosen in data["wrong_items"]],
        active_poll_id=data.get("active_poll_id"),
    )
    active_sessions[user_id] = session
    if session.active_poll_id:
        poll_to_user[session.active_poll_id] = user_id
    return session


def _clear_session(user_id: int) -> None:
    _cancel_timer(user_id)
    active_sessions.pop(user_id, None)
    db.delete_session(user_id)


def _prepare_questions(
    raw_questions: list[db.StoredQuestion],
    cfg: QuizConfig,
) -> list[PreparedQuestion]:
    items = list(raw_questions)
    if cfg.shuffle_questions:
        random.shuffle(items)
    if cfg.limit is not None and cfg.limit > 0:
        items = items[: cfg.limit]

    prepared: list[PreparedQuestion] = []
    for q in items:
        opts = list(q.options)
        correct_idx = q.correct_index
        if cfg.shuffle_options:
            tagged = [(opt, idx == correct_idx) for idx, opt in enumerate(opts)]
            random.shuffle(tagged)
            opts = [t[0] for t in tagged]
            correct_idx = next(i for i, t in enumerate(tagged) if t[1])
        prepared.append(
            PreparedQuestion(
                number=q.number,
                text=q.text,
                options=opts,
                correct_index=correct_idx,
            )
        )
    return prepared


def _main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📚 Testlar ro‘yxati", callback_data="list_quizzes")],
            [InlineKeyboardButton(text="📤 Fayldan test yuklash", callback_data="upload_help")],
        ]
    )


def _quizzes_list_kb(quizzes: list[db.QuizSummary]) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text=f"({q.question_count} ta) {q.title[:40]}",
                callback_data=f"select_quiz:{q.id}",
            )
        ]
        for q in quizzes
    ]
    rows.append([InlineKeyboardButton(text="🏠 Bosh menyu", callback_data="home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _quiz_config_kb(cfg: QuizConfig, total: int, user_id: int) -> InlineKeyboardMarkup:
    limit_choices: list[tuple[Optional[int], str]] = [
        (None, "Hammasi"),
        (25, "25 ta"),
        (50, "50 ta"),
        (100, "100 ta"),
    ]
    limit_row = [
        InlineKeyboardButton(
            text=f"✅ {label}" if cfg.limit == val else label,
            callback_data=f"cfg_limit:{'all' if val is None else val}",
        )
        for val, label in limit_choices
    ]

    timer_choices: list[tuple[Optional[int], str]] = [
        (25, "25s"),
        (30, "30s"),
        (45, "45s"),
        (None, "∞"),
    ]
    timer_row = [
        InlineKeyboardButton(
            text=f"✅ {label}" if cfg.time_per_question == val else label,
            callback_data=f"cfg_timer:{'inf' if val is None else val}",
        )
        for val, label in timer_choices
    ]

    sq_text = "🔀 Savollar: Aralash ✅" if cfg.shuffle_questions else "➡️ Savollar: Ketma-ket"
    so_text = "🔀 Javoblar: Aralash ✅" if cfg.shuffle_options else "➡️ Javoblar: Asl holida"

    rows = [
        limit_row,
        timer_row,
        [
            InlineKeyboardButton(text=sq_text, callback_data="cfg:sq"),
            InlineKeyboardButton(text=so_text, callback_data="cfg:so"),
        ],
        [InlineKeyboardButton(text="▶️ Testni boshlash", callback_data="start_session")],
    ]
    if is_admin(user_id):
        rows.append(
            [InlineKeyboardButton(text="🗑 Testni o‘chirish", callback_data=f"del_quiz:{cfg.quiz_id}")]
        )
    rows.append([InlineKeyboardButton(text="⬅️ Orqaga", callback_data="list_quizzes")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _format_config_text(info: db.QuizSummary) -> str:
    return (
        f"📘 <b>{html.escape(info.title)}</b>\n"
        f"📊 Jami savollar: <b>{info.question_count}</b> ta\n\n"
        f"1️⃣ <b>Savollar soni</b> (1-qator)\n"
        f"2️⃣ <b>Har bir savolga vaqt</b> (2-qator: 25s / 30s / 45s / ∞)\n"
        f"3️⃣ <b>Aralashtirish</b> (3-qator)"
    )


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    await message.answer(
        "👋 <b>Quiz Bot</b>ga xush kelibsiz!\n\n"
        "Bu bot <code>.txt</code>, <code>.docx</code> va <code>.pdf</code> fayllardan testlarni bir martada yuklab, "
        "savol va javoblarni aralashtirgan holda test ishlash imkonini beradi.",
        reply_markup=_main_menu_kb(),
    )


@router.message(Command("tests"))
async def cmd_tests(message: Message) -> None:
    quizzes = db.list_quizzes()
    if not quizzes:
        await message.answer(
            "Hozircha saqlangan testlar yo‘q. Menga `.txt` yoki `.docx` fayl yuboring!",
            reply_markup=_main_menu_kb(),
        )
        return
    await message.answer("📚 Mavjud testlar:", reply_markup=_quizzes_list_kb(quizzes))


@router.callback_query(F.data == "home")
async def cb_home(call: CallbackQuery) -> None:
    await call.message.edit_text(
        "🏠 <b>Bosh menyu</b>\nKerakli bo‘limni tanlang:",
        reply_markup=_main_menu_kb(),
    )
    await call.answer()


@router.callback_query(F.data == "upload_help")
async def cb_upload_help(call: CallbackQuery) -> None:
    await call.message.edit_text(
        "📤 <b>Fayl yuklash yo‘riqnomasi</b>\n\n"
        "Menga oddiy <code>.txt</code>, Word <code>.docx</code> yoki <code>.pdf</code> fayl yuboring.\n"
        "Bot quyidagi formatlarni avtomatik taniydi:\n"
        "• To‘g‘ri javob yonida <code>*</code> belgisi (masalan: <code>C) Fekal-oral *</code>)\n"
        "• Fayl oxirida matnli kalit (<code>1-C, 2-B, ...</code>)\n"
        "• Fayl oxirida jadval ko‘rinishidagi kalit (<code>| 1. A | 21. A |</code> yoki Word jadvali)",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="⬅️ Orqaga", callback_data="home")]]
        ),
    )
    await call.answer()


@router.callback_query(F.data == "list_quizzes")
async def cb_list_quizzes(call: CallbackQuery) -> None:
    quizzes = db.list_quizzes()
    if not quizzes:
        await call.message.edit_text(
            "Hozircha saqlangan testlar yo‘q. Menga `.txt` yoki `.docx` fayl yuboring!",
            reply_markup=_main_menu_kb(),
        )
        await call.answer()
        return
    await call.message.edit_text("📚 Mavjud testlar:", reply_markup=_quizzes_list_kb(quizzes))
    await call.answer()


@router.callback_query(F.data.startswith("select_quiz:"))
async def cb_select_quiz(call: CallbackQuery) -> None:
    quiz_id = int(call.data.split(":")[1])
    info = db.get_quiz_info(quiz_id)
    if not info:
        await call.answer("Test topilmadi.", show_alert=True)
        return
    cfg = QuizConfig(quiz_id=quiz_id)
    user_configs[call.from_user.id] = cfg
    await call.message.edit_text(
        _format_config_text(info),
        reply_markup=_quiz_config_kb(cfg, info.question_count, call.from_user.id),
    )
    await call.answer()


@router.callback_query(F.data.startswith("cfg:") | F.data.startswith("cfg_limit:") | F.data.startswith("cfg_timer:"))
async def cb_toggle_config(call: CallbackQuery) -> None:
    uid = call.from_user.id
    cfg = user_configs.get(uid)
    if not cfg:
        await call.answer("Avval testni tanlang.", show_alert=True)
        return
    info = db.get_quiz_info(cfg.quiz_id)
    if not info:
        await call.answer("Test topilmadi.", show_alert=True)
        return

    prefix, value = call.data.split(":", 1)
    if prefix == "cfg_limit":
        cfg.limit = None if value == "all" else int(value)
    elif prefix == "cfg_timer":
        cfg.time_per_question = None if value == "inf" else int(value)
    elif value == "sq":
        cfg.shuffle_questions = not cfg.shuffle_questions
    elif value == "so":
        cfg.shuffle_options = not cfg.shuffle_options

    await call.message.edit_text(
        _format_config_text(info),
        reply_markup=_quiz_config_kb(cfg, info.question_count, uid),
    )
    await call.answer()


@router.callback_query(F.data.startswith("del_quiz:"))
async def cb_delete_quiz(call: CallbackQuery) -> None:
    if not is_admin(call.from_user.id):
        await call.answer("Ruxsat yo‘q.", show_alert=True)
        return
    quiz_id = int(call.data.split(":")[1])
    db.delete_quiz(quiz_id)
    await call.answer("Test o‘chirildi.")
    await cb_list_quizzes(call)


@router.callback_query(F.data == "start_session")
async def cb_start_session(call: CallbackQuery, bot: Bot) -> None:
    uid = call.from_user.id
    cfg = user_configs.get(uid)
    if not cfg:
        await call.answer("Avval testni tanlang.", show_alert=True)
        return
    info = db.get_quiz_info(cfg.quiz_id)
    raw_questions = db.get_quiz_questions(cfg.quiz_id)
    if not info or not raw_questions:
        await call.answer("Savollar topilmadi.", show_alert=True)
        return

    prepared = _prepare_questions(raw_questions, cfg)
    session = ActiveSession(
        user_id=uid,
        chat_id=call.message.chat.id,
        quiz_title=info.title,
        questions=prepared,
        mode=cfg.mode,
        time_per_question=cfg.time_per_question,
    )
    _save_session(session)
    await call.answer("Test boshlandi!")
    await call.message.edit_text(
        f"🚀 <b>{html.escape(info.title)}</b> boshlandi!\n"
        f"Savollar soni: <b>{len(prepared)}</b> ta."
    )
    await _send_next_question(bot, session)


def _build_inline_question(
    pos: int,
    total: int,
    q: PreparedQuestion,
    remaining_seconds: Optional[int],
) -> tuple[str, InlineKeyboardMarkup]:
    opts_text = "\n".join(
        f"<b>{OPTION_LETTERS[i]})</b> {html.escape(opt)}"
        for i, opt in enumerate(q.options)
    )
    timer_badge = (
        f"  |  ⏱ <b>{remaining_seconds} sek qoldi</b>"
        if remaining_seconds is not None
        else ""
    )
    text = (
        f"❓ <b>Savol {pos}/{total}</b>{timer_badge}\n\n"
        f"{html.escape(q.text)}\n\n"
        f"{opts_text}"
    )
    if len(text) > 4000:
        text = text[:3997] + "..."
    buttons = [
        InlineKeyboardButton(
            text=OPTION_LETTERS[i],
            callback_data=f"ans:{pos - 1}:{i}",
        )
        for i in range(len(q.options))
    ]
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            buttons,
            [
                InlineKeyboardButton(text="⏸ Pauza", callback_data="pause_session"),
                InlineKeyboardButton(text="⏹ Testni tugatish", callback_data="stop_session"),
            ],
        ]
    )
    return text, kb


async def _schedule_question_timer(
    bot: Bot,
    user_id: int,
    expected_idx: int,
    seconds: int,
    msg_id: Optional[int],
    is_poll: bool,
) -> None:
    _cancel_timer(user_id)

    async def _timeout() -> None:
        try:
            deadline = time.monotonic() + seconds
            warned_10 = False
            warned_5 = False
            while True:
                remaining = int(round(deadline - time.monotonic()))
                if remaining <= 0:
                    break
                await asyncio.sleep(1)
                remaining = int(round(deadline - time.monotonic()))
                session = _get_session(user_id)
                if not session or session.paused or session.current_idx != expected_idx:
                    return
                if not is_poll and msg_id is not None:
                    should_edit = (
                        (remaining <= 10 and remaining > 5 and not warned_10)
                        or (remaining <= 5 and remaining > 0 and not warned_5)
                    )
                    if should_edit:
                        if remaining <= 10 and remaining > 5:
                            warned_10 = True
                        if remaining <= 5:
                            warned_5 = True
                        q = session.questions[expected_idx]
                        text, kb = _build_inline_question(
                            expected_idx + 1,
                            len(session.questions),
                            q,
                            remaining,
                        )
                        try:
                            await bot.edit_message_text(
                                chat_id=session.chat_id,
                                message_id=msg_id,
                                text=text,
                                reply_markup=kb,
                            )
                        except TelegramRetryAfter as e:
                            await asyncio.sleep(min(e.retry_after, 5))
                        except Exception:
                            pass

            session = _get_session(user_id)
            if not session or session.paused or session.current_idx != expected_idx:
                return
            q = session.questions[expected_idx]
            session.wrong_items.append((q, None))
            if is_poll and session.active_poll_id:
                poll_to_user.pop(session.active_poll_id, None)
                session.active_poll_id = None
            elif msg_id is not None:
                try:
                    await bot.edit_message_reply_markup(
                        chat_id=session.chat_id,
                        message_id=msg_id,
                        reply_markup=None,
                    )
                except Exception:
                    pass
            await bot.send_message(
                chat_id=session.chat_id,
                text=(
                    f"⏰ <b>Vaqt tugadi!</b>\n"
                    f"✔️ To‘g‘ri javob: <b>{OPTION_LETTERS[q.correct_index]}) "
                    f"{html.escape(q.options[q.correct_index])}</b>"
                ),
            )
            session.current_idx += 1
            _save_session(session)
            await _send_next_question(bot, session)
        except asyncio.CancelledError:
            pass

    timer_tasks[user_id] = asyncio.create_task(_timeout())


async def _send_next_question(bot: Bot, session: ActiveSession) -> None:
    if session.current_idx >= len(session.questions):
        await _finish_session(bot, session)
        return

    q = session.questions[session.current_idx]
    total = len(session.questions)
    pos = session.current_idx + 1

    # Check Telegram native poll limits (question <= 300 chars, each option <= 100 chars)
    can_use_poll = (
        session.mode == "poll"
        and len(q.text) <= 290
        and all(len(opt) <= 100 for opt in q.options)
        and 2 <= len(q.options) <= 12
    )

    if can_use_poll:
        poll_kwargs = {
            "chat_id": session.chat_id,
            "question": f"[{pos}/{total}] {q.text}"[:300],
            "options": q.options,
            "type": "quiz",
            "correct_option_id": q.correct_index,
            "is_anonymous": False,
        }
        if session.time_per_question is not None:
            poll_kwargs["open_period"] = session.time_per_question
        poll_msg = await bot.send_poll(**poll_kwargs)
        session.active_poll_id = poll_msg.poll.id
        poll_to_user[poll_msg.poll.id] = session.user_id
        _save_session(session)
        if session.time_per_question is not None:
            await _schedule_question_timer(
                bot,
                session.user_id,
                session.current_idx,
                session.time_per_question + 1,
                poll_msg.message_id,
                is_poll=True,
            )
        return

    # Inline button mode (supports any text length without truncation)
    text, kb = _build_inline_question(pos, total, q, session.time_per_question)
    try:
        sent_msg = await bot.send_message(chat_id=session.chat_id, text=text, reply_markup=kb)
    except TelegramRetryAfter as e:
        await asyncio.sleep(e.retry_after)
        sent_msg = await bot.send_message(chat_id=session.chat_id, text=text, reply_markup=kb)
    if session.time_per_question is not None:
        await _schedule_question_timer(
            bot,
            session.user_id,
            session.current_idx,
            session.time_per_question,
            sent_msg.message_id,
            is_poll=False,
        )


@router.callback_query(F.data.startswith("ans:"))
async def cb_inline_answer(call: CallbackQuery, bot: Bot) -> None:
    uid = call.from_user.id
    session = _get_session(uid)
    if not session:
        await call.answer("Faol test topilmadi.", show_alert=True)
        return

    _, q_idx_str, chosen_str = call.data.split(":")
    q_idx = int(q_idx_str)
    chosen = int(chosen_str)

    if q_idx != session.current_idx:
        await call.answer("Bu savolga allaqachon javob berilgan.")
        return

    _cancel_timer(uid)
    q = session.questions[q_idx]
    is_correct = chosen == q.correct_index
    if is_correct:
        session.correct_count += 1
        toast = f"✅ To‘g‘ri! ({OPTION_LETTERS[chosen]})"
        feedback = f"✅ <b>To‘g‘ri!</b> ({OPTION_LETTERS[chosen]})"
    else:
        session.wrong_items.append((q, chosen))
        toast = f"❌ Noto‘g‘ri! To‘g‘ri: {OPTION_LETTERS[q.correct_index]}"
        feedback = (
            f"❌ <b>Noto‘g‘ri!</b> Siz: {OPTION_LETTERS[chosen]}\n"
            f"✔️ To‘g‘ri javob: <b>{OPTION_LETTERS[q.correct_index]}) "
            f"{html.escape(q.options[q.correct_index])}</b>"
        )

    # Combine button removal + result into a single edit (avoids extra sendMessage flood)
    base_text, _ = _build_inline_question(q_idx + 1, len(session.questions), q, None)
    updated_text = f"{base_text}\n\n{feedback}"
    if len(updated_text) > 4000:
        updated_text = updated_text[:3997] + "..."
    try:
        await call.message.edit_text(text=updated_text, reply_markup=None)
    except TelegramBadRequest:
        pass
    except TelegramRetryAfter as e:
        await asyncio.sleep(e.retry_after)
        try:
            await call.message.edit_text(text=updated_text, reply_markup=None)
        except Exception:
            pass
    try:
        await call.answer(toast)
    except Exception:
        pass

    session.current_idx += 1
    _save_session(session)
    await _send_next_question(bot, session)


@router.poll_answer()
async def on_poll_answer(poll_answer: PollAnswer, bot: Bot) -> None:
    poll_id = poll_answer.poll_id
    uid = poll_to_user.pop(poll_id, None)
    if uid is None:
        return
    session = _get_session(uid)
    if not session or session.active_poll_id != poll_id:
        return

    _cancel_timer(uid)
    q = session.questions[session.current_idx]
    chosen = poll_answer.option_ids[0] if poll_answer.option_ids else None
    if chosen == q.correct_index:
        session.correct_count += 1
    else:
        session.wrong_items.append((q, chosen))

    session.active_poll_id = None
    session.current_idx += 1
    _save_session(session)
    await _send_next_question(bot, session)


@router.callback_query(F.data == "pause_session")
async def cb_pause_session(call: CallbackQuery) -> None:
    uid = call.from_user.id
    session = _get_session(uid)
    if not session:
        await call.answer("Faol test yo‘q.", show_alert=True)
        return
    _cancel_timer(uid)
    if not session.paused:
        session.paused = True
        session.paused_at = time.time()
        _save_session(session)

    await call.message.edit_text(
        f"⏸ <b>Test vaqtincha to‘xtatildi</b>\n\n"
        f"📘 <b>{html.escape(session.quiz_title)}</b>\n"
        f"📊 Jarayon: <b>{session.current_idx}/{len(session.questions)}</b> savol ishlandi\n"
        f"✅ To‘g‘ri: <b>{session.correct_count}</b>  |  ❌ Xato: <b>{len(session.wrong_items)}</b>",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="▶️ Davom ettirish", callback_data="resume_session")],
                [InlineKeyboardButton(text="⏹ Testni tugatish", callback_data="stop_session")],
            ]
        ),
    )
    await call.answer("Pauza qilindi.")


@router.callback_query(F.data == "resume_session")
async def cb_resume_session(call: CallbackQuery, bot: Bot) -> None:
    uid = call.from_user.id
    session = _get_session(uid)
    if not session:
        await call.answer("Faol test topilmadi.", show_alert=True)
        return
    if session.paused:
        if session.paused_at is not None:
            session.paused_total += time.time() - session.paused_at
        session.paused = False
        session.paused_at = None
        _save_session(session)

    await call.message.edit_text("▶️ <b>Test davom ettirilmoqda...</b>")
    await call.answer("Davom etamiz!")
    await _send_next_question(bot, session)


@router.callback_query(F.data == "stop_session")
async def cb_stop_session(call: CallbackQuery, bot: Bot) -> None:
    uid = call.from_user.id
    session = _get_session(uid)
    if not session:
        await call.answer("Faol test yo‘q.")
        return
    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
    try:
        await call.answer("Test to‘xtatildi.")
    except Exception:
        pass
    await _finish_session(bot, session, stopped_early=True)


def _format_duration(seconds: int) -> str:
    mins, secs = divmod(max(0, seconds), 60)
    hours, mins = divmod(mins, 60)
    if hours > 0:
        return f"{hours} soat {mins} daqiqa {secs} soniya"
    if mins > 0:
        return f"{mins} daqiqa {secs} soniya"
    return f"{secs} soniya"


async def _finish_session(bot: Bot, session: ActiveSession, stopped_early: bool = False) -> None:
    paused_extra = (time.time() - session.paused_at) if (session.paused and session.paused_at is not None) else 0.0
    total_paused = session.paused_total + paused_extra
    _clear_session(session.user_id)
    answered = session.current_idx
    total = len(session.questions)
    wrong_count = len(session.wrong_items)
    pct = (session.correct_count / answered * 100) if answered > 0 else 0.0
    elapsed = _format_duration(int(max(0.0, time.time() - session.started_at - total_paused)))

    header = "⏹ <b>Test yakunlandi (muddatidan oldin)</b>" if stopped_early else "🏁 <b>Test yakunlandi!</b>"
    summary = (
        f"{header}\n\n"
        f"📘 <b>{html.escape(session.quiz_title)}</b>\n"
        f"📝 Ishlangan savollar: <b>{answered}/{total}</b>\n"
        f"✅ To‘g‘ri javoblar: <b>{session.correct_count}</b>\n"
        f"❌ Xato javoblar: <b>{wrong_count}</b>\n"
        f"⏱ Ketgan vaqt: <b>{elapsed}</b>\n"
        f"📈 Natija: <b>{pct:.1f}%</b>"
    )
    await bot.send_message(chat_id=session.chat_id, text=summary, reply_markup=_main_menu_kb())


@router.message(F.document)
async def handle_document(message: Message, bot: Bot) -> None:
    if not is_admin(message.from_user.id):
        await message.answer("❌ Sizda test fayli yuklash huquqi yo‘q.")
        return

    doc = message.document
    filename = doc.file_name or "test.txt"
    ext = Path(filename).suffix.lower()
    if ext not in {".txt", ".docx", ".pdf"}:
        await message.answer("⚠️ Faqat <code>.txt</code>, <code>.docx</code> yoki <code>.pdf</code> fayllarni yuklang.")
        return

    status_msg = await message.answer("⏳ Fayl tahlil qilinmoqda...")

    with tempfile.TemporaryDirectory() as tmpdir:
        local_path = Path(tmpdir) / filename
        await bot.download(doc, destination=local_path)
        fallback_title = Path(filename).stem
        result = parse_questions_file(local_path, fallback_title=fallback_title)

    valid_count = len(result.valid_questions)
    total_count = len(result.questions)

    if valid_count == 0:
        err_preview = "\n".join(f"• {e}" for e in result.errors[:5]) or "Savollar topilmadi."
        await status_msg.edit_text(
            f"❌ Fayldan yaroqli savollar topilmadi.\n\n<b>Sabablar:</b>\n{html.escape(err_preview)}"
        )
        return

    pending_uploads[message.from_user.id] = PendingUpload(title=result.title, result=result)

    report = [
        "📄 <b>Fayl tahlili yakunlandi!</b>\n",
        f"📘 Nomi: <b>{html.escape(result.title)}</b>",
        f"✅ Tayyor savollar: <b>{valid_count} / {total_count}</b>",
    ]
    if result.warnings:
        report.append(f"⚠️ Ogohlantirishlar: <b>{len(result.warnings)}</b> ta")
    if result.errors:
        report.append(f"❌ Xatoliklar: <b>{len(result.errors)}</b> ta (bular o‘tkazib yuboriladi)")
        for err in result.errors[:5]:
            report.append(f"  • {html.escape(err)}")

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="💾 Bazaga saqlash", callback_data="upload:save"),
                InlineKeyboardButton(text="❌ Bekor qilish", callback_data="upload:cancel"),
            ]
        ]
    )
    await status_msg.edit_text("\n".join(report), reply_markup=kb)


@router.callback_query(F.data.startswith("upload:"))
async def cb_upload_confirm(call: CallbackQuery) -> None:
    uid = call.from_user.id
    pending = pending_uploads.pop(uid, None)
    if not pending:
        await call.answer("Yuklash muddati tugagan.", show_alert=True)
        return

    action = call.data.split(":")[1]
    if action == "cancel":
        await call.message.edit_text("❌ Yuklash bekor qilindi.", reply_markup=_main_menu_kb())
        await call.answer()
        return

    valid = pending.result.valid_questions
    quiz_id = db.create_quiz(pending.title, uid, valid)
    await call.message.edit_text(
        f"✅ <b>Saqlandi!</b>\n"
        f"📘 <b>{html.escape(pending.title)}</b> — <b>{len(valid)}</b> ta savol.\n"
        f"Endi «Testlar ro‘yxati» orqali testni boshlashingiz mumkin.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="▶️ Testni ochish", callback_data=f"select_quiz:{quiz_id}")],
                [InlineKeyboardButton(text="🏠 Bosh menyu", callback_data="home")],
            ]
        ),
    )
    await call.answer("Saqlandi!")


async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN topilmadi! .env faylini tekshiring.")
    db.init_db()
    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()
    dp.include_router(router)
    logger.info("Bot ishga tushdi...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
