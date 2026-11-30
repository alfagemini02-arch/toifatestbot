from __future__ import annotations

import asyncio
import html
import logging
import random
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    ChatMemberUpdated,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    LinkPreviewOptions,
    MenuButtonWebApp,
    Message,
    PollAnswer,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
    WebAppInfo,
)
from sqlalchemy import case, delete, exists, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from .config import get_settings
from .database import SessionLocal, engine
from .models import (
    Broadcast,
    Answer,
    ErrorReport,
    GroupQuizAnswer,
    GroupQuizQuestion,
    GroupQuizSession,
    GroupQuizVote,
    Question,
    TelegramGroup,
    TelegramUpdateReceipt,
    Test,
    TestRule,
    User,
    utcnow,
)
from .security import create_webapp_login_token
from .services import admin_dashboard_stats, user_stats

logger = logging.getLogger(__name__)
settings = get_settings()
TASHKENT = ZoneInfo("Asia/Tashkent")
GROUP_CHAT_TYPES = {"group", "supergroup"}
GROUP_QUIZ_MAX_TESTS = 25
GROUP_QUIZ_LIVE_STATUSES = ("pending_start", "starting", "active", "paused", "stopping")
TELEGRAM_ALLOWED_UPDATES = ["message", "callback_query", "poll_answer", "my_chat_member"]

bot: Bot | None = None
dp: Dispatcher | None = None
router = Router()
resolved_bot_username = settings.bot_username.lstrip("@").casefold()
bot_username_confirmed = False
background_tasks: set[asyncio.Task] = set()
queued_update_ids: set[int] = set()
telegram_chat_locks: dict[int, asyncio.Lock] = {}
group_quiz_result_locks: dict[int, asyncio.Lock] = {}
telegram_chat_lock_users: dict[int, int] = {}
group_quiz_result_lock_users: dict[int, int] = {}
telegram_update_slots = asyncio.Semaphore(8)


def spawn_background(coro) -> asyncio.Task:  # noqa: ANN001
    task = asyncio.create_task(coro)
    background_tasks.add(task)
    task.add_done_callback(_background_done)
    return task


def _background_done(task: asyncio.Task) -> None:
    background_tasks.discard(task)
    if task.cancelled():
        return
    try:
        task.result()
    except Exception:  # noqa: BLE001
        logger.exception("Telegram fon vazifasida xatolik")


def _store_telegram_update(update_data: dict) -> tuple[int | None, bool]:
    update_id = update_data.get("update_id")
    if not isinstance(update_id, int):
        return None, True
    with SessionLocal() as db:
        receipt = db.get(TelegramUpdateReceipt, update_id)
        if receipt:
            if receipt.status == "failed":
                receipt.status = "pending"
                receipt.last_error = None
                db.commit()
                return update_id, True
            return update_id, receipt.status == "pending"
        db.add(TelegramUpdateReceipt(update_id=update_id, payload=update_data, status="pending"))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            receipt = db.get(TelegramUpdateReceipt, update_id)
            return update_id, bool(receipt and receipt.status == "pending")
    return update_id, True


async def queue_telegram_update(update_data: dict) -> None:
    update_id, should_process = await asyncio.to_thread(_store_telegram_update, update_data)
    if update_id is None:
        spawn_background(process_update(update_data))
        return
    if should_process and update_id not in queued_update_ids and len(queued_update_ids) < 200:
        queued_update_ids.add(update_id)
        spawn_background(process_stored_update(update_id))


async def process_stored_update(update_id: int) -> None:
    async with telegram_update_slots:
        await _process_stored_update(update_id)


async def _process_stored_update(update_id: int) -> None:
    try:
        with SessionLocal() as db:
            receipt = db.scalar(select(TelegramUpdateReceipt).where(TelegramUpdateReceipt.update_id == update_id).with_for_update())
            if not receipt or receipt.status in {"done", "processing"}:
                return
            receipt.status = "processing"
            receipt.attempts += 1
            receipt.last_error = None
            payload = receipt.payload
            attempt = receipt.attempts
            db.commit()
        try:
            message_data = payload.get("message") or payload.get("callback_query", {}).get("message") or payload.get("my_chat_member")
            chat_data = message_data.get("chat") if isinstance(message_data, dict) else None
            chat_id = chat_data.get("id") if isinstance(chat_data, dict) else None
            if isinstance(chat_id, int):
                lock = telegram_chat_locks.setdefault(chat_id, asyncio.Lock())
                telegram_chat_lock_users[chat_id] = telegram_chat_lock_users.get(chat_id, 0) + 1
                try:
                    async with lock:
                        await process_update(payload)
                finally:
                    remaining_users = telegram_chat_lock_users.get(chat_id, 1) - 1
                    if remaining_users <= 0:
                        telegram_chat_lock_users.pop(chat_id, None)
                        telegram_chat_locks.pop(chat_id, None)
                    else:
                        telegram_chat_lock_users[chat_id] = remaining_users
            else:
                await process_update(payload)
        except asyncio.CancelledError:
            with SessionLocal() as db:
                receipt = db.get(TelegramUpdateReceipt, update_id)
                if receipt and receipt.status == "processing":
                    receipt.status = "pending"
                    db.commit()
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("Telegram update %s bajarilmadi", update_id)
            with SessionLocal() as db:
                receipt = db.get(TelegramUpdateReceipt, update_id)
                if receipt:
                    receipt.status = "pending" if attempt < 5 else "failed"
                    receipt.last_error = str(exc)[:2000]
                    db.commit()
            if attempt < 5:
                await asyncio.sleep(min(60, 2**attempt))
                await _process_stored_update(update_id)
            return
        with SessionLocal() as db:
            receipt = db.get(TelegramUpdateReceipt, update_id)
            if receipt:
                receipt.status = "done"
                receipt.processed_at = utcnow()
                receipt.last_error = None
                db.commit()
    finally:
        queued_update_ids.discard(update_id)


async def recover_telegram_updates() -> None:
    stale_before = utcnow() - timedelta(minutes=5)
    with SessionLocal() as db:
        update_ids = list(
            db.scalars(
                select(TelegramUpdateReceipt.update_id)
                .where(
                    or_(
                        TelegramUpdateReceipt.status == "pending",
                        (
                            (TelegramUpdateReceipt.status == "processing")
                            & (TelegramUpdateReceipt.updated_at < stale_before)
                        ),
                    )
                )
                .order_by(TelegramUpdateReceipt.update_id)
                .limit(200)
            )
        )
        if update_ids:
            db.execute(
                TelegramUpdateReceipt.__table__.update()
                .where(
                    TelegramUpdateReceipt.update_id.in_(update_ids),
                    or_(
                        TelegramUpdateReceipt.status == "pending",
                        (
                            (TelegramUpdateReceipt.status == "processing")
                            & (TelegramUpdateReceipt.updated_at < stale_before)
                        ),
                    ),
                )
                .values(status="pending")
            )
            db.commit()
    for update_id in update_ids:
        if update_id not in queued_update_ids and len(queued_update_ids) < 200:
            queued_update_ids.add(update_id)
            spawn_background(process_stored_update(update_id))


async def telegram_recovery_loop() -> None:
    """Restart va vaqtinchalik xatolardan qolgan update'larni muntazam qayta oladi."""
    while True:
        await asyncio.sleep(30)
        try:
            await recover_telegram_updates()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("Telegram update navbatini tiklash bajarilmadi")


class Registration(StatesGroup):
    waiting_name = State()
    waiting_phone = State()


class ReportState(StatesGroup):
    waiting_report = State()


class BroadcastState(StatesGroup):
    waiting_message = State()
    waiting_confirmation = State()


def is_admin(telegram_id: int) -> bool:
    return telegram_id in settings.admin_id_set


def plain_text(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"[^\w\s']", "", value, flags=re.UNICODE).strip().casefold()


def button_is(*labels: str):  # noqa: ANN201
    normalized = {plain_text(label) for label in labels}
    return F.text.func(lambda value: plain_text(value) in normalized)


def addressed_group_command_is(*commands: str):  # noqa: ANN201
    expected = {command.casefold() for command in commands}

    def matches(value: str | None) -> bool:
        if not value:
            return False
        match = re.fullmatch(r"/([a-z0-9_]+)(?:@([a-z0-9_]+))?(?:\s+.*)?", value.strip(), flags=re.IGNORECASE)
        if not match or match.group(1).casefold() not in expected:
            return False
        mention = (match.group(2) or "").casefold()
        if not mention:
            return True
        if bot_username_confirmed:
            return mention == resolved_bot_username
        # getMe vaqtincha ishlamasa ham ushbu botga yuborilgan komanda jim qolmasin.
        return True

    return F.text.func(matches)


def normalized_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def webapp_entry_url() -> str:
    base_url = settings.normalized_webapp_url
    if base_url.endswith("/app"):
        return f"{base_url}/"
    if base_url.endswith("/app/"):
        return base_url
    return f"{base_url}/app/"


def user_webapp_url(telegram_id: int | None = None) -> str:
    webapp_url = webapp_entry_url()
    if telegram_id:
        separator = "&" if "?" in webapp_url else "?"
        webapp_url = f"{webapp_url}{separator}tg_login={create_webapp_login_token(telegram_id)}"
    return webapp_url


async def set_user_menu_button(message: Message) -> None:
    if not message.from_user or is_group_chat(message):
        return
    try:
        await message.bot.set_chat_menu_button(
            chat_id=message.chat.id,
            menu_button=MenuButtonWebApp(text="Testlarni boshlash", web_app=WebAppInfo(url=user_webapp_url(message.from_user.id))),
        )
    except Exception:  # noqa: BLE001
        logger.exception("Telegram menu button sozlanmadi")


def main_menu(admin: bool = False, telegram_id: int | None = None) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text="Testlarni boshlash", web_app=WebAppInfo(url=user_webapp_url(telegram_id)))],
        [KeyboardButton(text="Xatolik haqida xabar")],
        [KeyboardButton(text="Admin bilan aloqa")],
    ]
    if admin:
        rows.append([KeyboardButton(text="Batafsil statistika"), KeyboardButton(text="Barchaga xabar")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, input_field_placeholder="Kerakli bo'limni tanlang")


def phone_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="📱 Telefon raqamni yuborish", request_contact=True)]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


def get_user_by_tg(telegram_id: int) -> User | None:
    with SessionLocal() as db:
        return db.scalar(select(User).where(User.telegram_id == telegram_id))


def touch_user(telegram_id: int) -> None:
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.telegram_id == telegram_id))
        if user:
            user.last_active_at = utcnow()
            db.commit()


def is_group_chat(message: Message | None) -> bool:
    return bool(message and message.chat and message.chat.type in GROUP_CHAT_TYPES)


def limit_poll_text(value: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", value).strip()
    if len(text) <= limit:
        return text
    return f"{text[: max(0, limit - 3)].rstrip()}..."


async def safe_callback_answer(callback: CallbackQuery, text: str, show_alert: bool = False) -> None:
    """Eski callback Telegram tomonidan rad etilsa webhook'ni 500 bilan yiqitmaydi."""
    try:
        await callback.answer(text, show_alert=show_alert)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Callback javobi yuborilmadi: %s (%s)", text, exc)


def active_group_or_none(chat_id: int, title: str | None = None) -> TelegramGroup | None:
    with SessionLocal() as db:
        group = db.scalar(select(TelegramGroup).where(TelegramGroup.chat_id == chat_id))
        if group:
            group.last_seen_at = utcnow()
            if title and not group.title:
                group.title = title
            db.commit()
            db.refresh(group)
        if not group or not group.is_allowed:
            return None
        return group


async def user_can_manage_group_quiz(message: Message | None, user_id: int | None) -> bool:
    if not message:
        return False
    # Telegramda "anonim admin" nomidan yuborilgan xabarda from_user adminning
    # o'zi bo'lmaydi; sender_chat aynan shu guruh bo'lsa, bu admin xabari.
    if message.sender_chat and message.sender_chat.id == message.chat.id:
        return True
    if not user_id:
        return False
    if is_admin(user_id):
        return True
    try:
        member = await message.bot.get_chat_member(message.chat.id, user_id)
    except Exception:  # noqa: BLE001
        return False
    return member.status in {"administrator", "creator"}


def group_quiz_test_keyboard(tests: list[Test]) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=f"{test.name} ({sum(rule.question_count for rule in test.rules)} ta)", callback_data=f"gquiz:start:{test.id}")]
        for test in tests[:GROUP_QUIZ_MAX_TESTS]
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def group_vote_keyboard(session_id: int, vote_type: str, count: int, required: int) -> InlineKeyboardMarkup:
    label = "🚀 Boshlash uchun ovoz" if vote_type == "start" else "🛑 To'xtatish uchun ovoz"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"{label} · {count}/{required}", callback_data=f"gquiz:vote_{vote_type}:{session_id}")]
        ]
    )


def group_quiz_status_keyboard(session_id: int, status: str, pause_requested: bool = False) -> InlineKeyboardMarkup:
    if status == "paused":
        pause_text = "▶️ Admin: davom ettirish"
    elif pause_requested:
        pause_text = "↩️ Pauzani bekor qilish"
    else:
        pause_text = "⏸ Admin: pauza"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔄 Holatni yangilash", callback_data=f"gquiz:status:{session_id}")],
            [InlineKeyboardButton(text=pause_text, callback_data=f"gquiz:pause:{session_id}")],
            [InlineKeyboardButton(text="🛑 Admin: to'xtatish", callback_data=f"gquiz:admin_stop:{session_id}")],
        ]
    )


async def update_group_quiz_status(bot_obj: Bot, session_id: int) -> None:
    with SessionLocal() as db:
        session = db.get(GroupQuizSession, session_id)
        if not session:
            return
        chat_id = session.chat_id
        message_id = session.status_message_id
        title = session.test_name_snapshot
        status = session.status
        current = min(session.current_index + 1, session.total_questions) if session.total_questions else 0
        total = session.total_questions
        last_error = session.last_error
        if status == "pending_start":
            votes = db.scalar(
                select(func.count(GroupQuizVote.id)).where(
                    GroupQuizVote.session_id == session.id,
                    GroupQuizVote.vote_type == "start",
                )
            ) or 0
            detail = f"Boshlash ovozi: <b>{votes}/{session.start_vote_required}</b>"
        elif status == "starting":
            detail = "Savollar tayyorlanmoqda..."
        elif status == "active":
            detail = f"Joriy savol: <b>{current}/{total}</b>"
            deadline = normalized_utc(session.question_deadline)
            if deadline:
                detail += f"\nQolgan vaqt: <b>{max(0, int((deadline - utcnow()).total_seconds()))} soniya</b>"
            if session.pause_requested:
                detail += "\n⏸ Joriy savoldan keyin pauza qilinadi."
        elif status == "paused":
            detail = f"Pauzada. Keyingi savol: <b>{current}/{total}</b>"
        else:
            detail = "Natijalar hisoblanmoqda..."
        if last_error:
            detail += "\n⚠️ Oxirgi amal bajarilmadi, avtomatik qayta urinilmoqda."
        text_value = f"📊 <b>{html.escape(title)}</b>\n\n{detail}"
        markup = group_quiz_status_keyboard(session.id, status, session.pause_requested) if status in GROUP_QUIZ_LIVE_STATUSES else None

    if message_id:
        try:
            await bot_obj.edit_message_text(text_value, chat_id=chat_id, message_id=message_id, reply_markup=markup)
            return
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).casefold():
                return
            logger.info("Quiz holati xabarini yangilab bo'lmadi, yangi xabar yuboriladi: %s", exc)
        except Exception:  # noqa: BLE001
            logger.info("Quiz holati xabarini yangilab bo'lmadi, yangi xabar yuboriladi", exc_info=True)
    sent = await bot_obj.send_message(chat_id, text_value, reply_markup=markup)
    with SessionLocal() as db:
        session = db.get(GroupQuizSession, session_id)
        if session:
            session.status_message_id = sent.message_id
            db.commit()


def live_group_quiz_session(db, chat_id: int) -> GroupQuizSession | None:  # noqa: ANN001
    return db.scalar(
        select(GroupQuizSession)
        .where(GroupQuizSession.chat_id == chat_id, GroupQuizSession.status.in_(GROUP_QUIZ_LIVE_STATUSES))
        .order_by(GroupQuizSession.id.desc())
        .limit(1)
    )


def format_vote_window(seconds: int) -> str:
    if seconds % 60 == 0:
        return f"{seconds // 60} daqiqa"
    return f"{seconds} soniya"


def profile_link(user_id: int, username: str | None, full_name: str | None, max_length: int = 48) -> str:
    display_name = limit_poll_text(full_name or (f"@{username}" if username else str(user_id)), max_length)
    label = html.escape(display_name)
    if username and re.fullmatch(r"[A-Za-z0-9_]{5,32}", username):
        return f'<a href="https://t.me/{username}">{label}</a>'
    return f'<a href="tg://user?id={user_id}">{label}</a>'


def make_group_quiz_snapshot(question: Question) -> tuple[list[dict[str, object]], int]:
    answers = [
        {"id": answer.id, "text": answer.answer_text.strip(), "correct": answer.is_correct}
        for answer in question.answers
    ]
    correct = next((answer for answer in answers if answer["correct"]), None)
    if not correct:
        raise ValueError("Savolda to'g'ri javob belgilanmagan")
    incorrect = [answer for answer in answers if not answer["correct"]]
    random.shuffle(incorrect)
    selected = [correct, *incorrect[:9]]
    if len(selected) < 2:
        raise ValueError("Telegram quiz uchun kamida 2 ta variant kerak")
    random.shuffle(selected)
    correct_option_id = next(index for index, answer in enumerate(selected) if answer["correct"])
    return selected, correct_option_id


def group_quiz_poll_content(
    order_index: int,
    total: int,
    question_text: str,
    options: list[str],
) -> tuple[str, list[str], str | None]:
    normalized_question = re.sub(r"\s+", " ", question_text).strip()
    normalized_options = [re.sub(r"\s+", " ", option).strip() for option in options]
    regular_question = f"{order_index}/{total}. {normalized_question}"
    if len(regular_question) <= 300 and all(len(option) <= 100 for option in normalized_options):
        return regular_question, normalized_options, None

    labels = [chr(ord("A") + index) for index in range(len(normalized_options))]
    expanded_lines = [regular_question, ""]
    expanded_lines.extend(f"{label}) {option}" for label, option in zip(labels, normalized_options, strict=True))
    expanded_question = "\n".join(expanded_lines)
    if len(expanded_question) <= 300:
        return expanded_question, labels, None

    poll_question = f"{order_index}/{total}. Yuqoridagi savol uchun to'g'ri javobni tanlang."
    return poll_question, labels, expanded_question


async def send_group_quiz_context(bot_obj: Bot, chat_id: int, text: str) -> None:
    remaining = text
    while remaining:
        if len(remaining) <= 4000:
            chunk, remaining = remaining, ""
        else:
            split_at = remaining.rfind("\n", 0, 4000)
            if split_at < 1000:
                split_at = 4000
            chunk, remaining = remaining[:split_at], remaining[split_at:].lstrip("\n")
        await bot_obj.send_message(chat_id, chunk, parse_mode=None)


def load_group_quiz_test(db, test_id: int) -> Test | None:  # noqa: ANN001
    return db.scalar(
        select(Test)
        .options(selectinload(Test.rules))
        .where(Test.id == test_id, Test.is_active.is_(True), Test.test_mode == "exam")
    )


def build_group_quiz_snapshots(test_id: int) -> tuple[bool, list[tuple[int, str, list[dict[str, object]], int]]]:
    snapshots: list[tuple[int, str, list[dict[str, object]], int]] = []
    with SessionLocal() as db:
        test = load_group_quiz_test(db, test_id)
        if not test:
            return False, snapshots
        selected_questions: list[Question] = []
        for rule in test.rules:
            has_correct = exists(
                select(Answer.id).where(Answer.question_id == Question.id, Answer.is_correct.is_(True))
            )
            has_incorrect = exists(
                select(Answer.id).where(Answer.question_id == Question.id, Answer.is_correct.is_(False))
            )
            questions = list(
                db.scalars(
                    select(Question)
                    .options(selectinload(Question.answers))
                    .where(Question.source_id == rule.source_id, has_correct, has_incorrect)
                    .order_by(func.random())
                    .limit(rule.question_count)
                ).unique()
            )
            selected_questions.extend(questions)
        random.shuffle(selected_questions)
        for question in selected_questions:
            try:
                snapshot, correct_option_id = make_group_quiz_snapshot(question)
            except ValueError:
                continue
            snapshots.append((question.id, question.question_text, snapshot, correct_option_id))
    return True, snapshots


async def send_group_quiz_question(bot_obj: Bot, session_id: int) -> None:
    should_finish = False
    with SessionLocal() as db:
        session = db.scalar(
            select(GroupQuizSession)
            .where(GroupQuizSession.id == session_id, GroupQuizSession.status == "active")
            .with_for_update()
        )
        if not session:
            return
        expected_index = session.current_index
        question = db.scalar(
            select(GroupQuizQuestion).where(
                GroupQuizQuestion.session_id == session.id,
                GroupQuizQuestion.order_index == expected_index + 1,
            )
        )
        if not question:
            session.status = "stopping"
            session.finished_at = utcnow()
            db.commit()
            should_finish = True
        elif question.message_id or question.last_error == "sending":
            return
        else:
            question.delivery_attempts += 1
            question.last_error = "sending"
            question_id = question.id
            chat_id = session.chat_id
            seconds = session.question_seconds
            title = session.test_name_snapshot
            order_index = question.order_index
            total = session.total_questions
            question_text = question.question_text_snapshot
            options = [str(answer["text"]) for answer in question.answers_snapshot]
            correct_option_id = question.correct_option_id
            db.commit()

    if should_finish:
        await send_group_quiz_results(bot_obj, session_id)
        return

    try:
        poll_question, poll_options, context_text = group_quiz_poll_content(
            order_index,
            total,
            question_text,
            options,
        )
        if context_text:
            await send_group_quiz_context(bot_obj, chat_id, context_text)
        poll_message = await bot_obj.send_poll(
            chat_id=chat_id,
            question=poll_question,
            options=poll_options,
            type="quiz",
            correct_option_id=correct_option_id,
            is_anonymous=False,
            allows_multiple_answers=False,
            open_period=seconds,
            explanation=limit_poll_text(title, 200),
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("Guruh quiz savoli yuborilmadi")
        with SessionLocal() as db:
            question_row = db.get(GroupQuizQuestion, question_id)
            session = db.get(GroupQuizSession, session_id)
            if question_row:
                question_row.last_error = str(exc)[:2000]
                attempts = question_row.delivery_attempts
            else:
                attempts = 3
            if session:
                session.last_error = str(exc)[:2000]
            db.commit()
        if attempts < 3:
            spawn_background(retry_group_quiz_question(bot_obj, session_id, expected_index, min(30, 5 * attempts)))
        try:
            await update_group_quiz_status(bot_obj, session_id)
        except Exception:  # noqa: BLE001
            logger.info("Quiz xatosi holat xabariga yozilmadi", exc_info=True)
        return

    accepted_delivery = False
    with SessionLocal() as db:
        session = db.scalar(select(GroupQuizSession).where(GroupQuizSession.id == session_id).with_for_update())
        question_row = db.get(GroupQuizQuestion, question_id)
        if session and session.status == "active" and session.current_index == expected_index and question_row:
            question_row.poll_id = poll_message.poll.id if poll_message.poll else None
            question_row.message_id = poll_message.message_id
            sent_at = utcnow()
            question_row.sent_at = sent_at
            question_row.last_error = None
            session.last_error = None
            session.question_deadline = sent_at + timedelta(seconds=seconds)
            db.commit()
            accepted_delivery = True
    if not accepted_delivery:
        try:
            await bot_obj.stop_poll(chat_id, poll_message.message_id)
        except Exception:  # noqa: BLE001
            pass
        return
    spawn_background(advance_group_quiz_later(bot_obj, session_id, expected_index, seconds))
    try:
        await update_group_quiz_status(bot_obj, session_id)
    except Exception:  # noqa: BLE001
        logger.info("Quiz holati yangilanmadi; savol taymeri davom etadi", exc_info=True)


async def retry_group_quiz_question(bot_obj: Bot, session_id: int, expected_index: int, seconds: int) -> None:
    await asyncio.sleep(seconds)
    with SessionLocal() as db:
        session = db.get(GroupQuizSession, session_id)
        if not session or session.status != "active" or session.current_index != expected_index:
            return
        question = db.scalar(
            select(GroupQuizQuestion).where(
                GroupQuizQuestion.session_id == session_id,
                GroupQuizQuestion.order_index == expected_index + 1,
            )
        )
        if not question or question.message_id:
            return
        question.last_error = None
        session.last_error = None
        db.commit()
    await send_group_quiz_question(bot_obj, session_id)


async def prepare_group_quiz_session(bot_obj: Bot, session_id: int) -> bool:
    with SessionLocal() as db:
        session = db.scalar(select(GroupQuizSession).where(GroupQuizSession.id == session_id).with_for_update())
        if not session or session.status != "starting":
            return False
        test_id = session.test_id or 0
        chat_id = session.chat_id

    test_found, snapshots = await asyncio.to_thread(build_group_quiz_snapshots, test_id)

    if not snapshots:
        with SessionLocal() as db:
            session = db.scalar(select(GroupQuizSession).where(GroupQuizSession.id == session_id).with_for_update())
            if session and session.status == "starting":
                db.delete(session)
                db.commit()
        message = "Test topilmadi yoki endi faol emas." if not test_found else "Telegram quiz uchun yaroqli savol topilmadi."
        await bot_obj.send_message(chat_id, message)
        return False

    with SessionLocal() as db:
        session = db.scalar(select(GroupQuizSession).where(GroupQuizSession.id == session_id).with_for_update())
        if not session or session.status != "starting":
            return False
        db.execute(delete(GroupQuizQuestion).where(GroupQuizQuestion.session_id == session.id))
        for order_index, (question_id, question_text, snapshot, correct_option_id) in enumerate(snapshots, start=1):
            db.add(
                GroupQuizQuestion(
                    session_id=session.id,
                    question_id=question_id,
                    order_index=order_index,
                    question_text_snapshot=question_text,
                    answers_snapshot=snapshot,
                    correct_option_id=correct_option_id,
                )
            )
        valid_count = len(snapshots)
        session.total_questions = valid_count
        session.current_index = 0
        session.status = "active"
        session.started_at = utcnow()
        session.start_vote_deadline = None
        session.start_vote_message_id = None
        session.last_error = None
        db.commit()

    await send_group_quiz_question(bot_obj, session_id)
    return True


async def expire_start_vote(bot_obj: Bot, session_id: int, seconds: int) -> None:
    await asyncio.sleep(seconds + 1)
    with SessionLocal() as db:
        session = db.scalar(select(GroupQuizSession).where(GroupQuizSession.id == session_id).with_for_update())
        if not session or session.status != "pending_start":
            return
        deadline = normalized_utc(session.start_vote_deadline)
        if deadline and deadline > utcnow():
            return
        chat_id = session.chat_id
        message_id = session.start_vote_message_id
        required = session.start_vote_required
        count = db.scalar(select(func.count(GroupQuizVote.id)).where(GroupQuizVote.session_id == session.id, GroupQuizVote.vote_type == "start")) or 0
        db.delete(session)
        db.commit()
    if message_id:
        try:
            await bot_obj.edit_message_text(
                f"⌛ <b>Quiz boshlanmadi</b>\n\nKerakli {required} ta ovozdan {count} tasi yig'ildi. Keyingi /start@{resolved_bot_username} buyrug'ini kutaman.",
                chat_id=chat_id,
                message_id=message_id,
            )
        except Exception:  # noqa: BLE001
            logger.exception("Boshlash ovozi yakun xabari yangilanmadi")


async def expire_stop_vote(bot_obj: Bot, session_id: int, seconds: int) -> None:
    await asyncio.sleep(seconds + 1)
    with SessionLocal() as db:
        session = db.scalar(select(GroupQuizSession).where(GroupQuizSession.id == session_id).with_for_update())
        if not session or session.status not in {"active", "paused"}:
            return
        deadline = normalized_utc(session.stop_vote_deadline)
        if not deadline or deadline > utcnow():
            return
        chat_id = session.chat_id
        message_id = session.stop_vote_message_id
        required = session.stop_vote_required
        count = db.scalar(select(func.count(GroupQuizVote.id)).where(GroupQuizVote.session_id == session.id, GroupQuizVote.vote_type == "stop")) or 0
        db.execute(delete(GroupQuizVote).where(GroupQuizVote.session_id == session.id, GroupQuizVote.vote_type == "stop"))
        session.stop_vote_deadline = None
        session.stop_vote_message_id = None
        db.commit()
    if message_id:
        try:
            await bot_obj.edit_message_text(
                f"▶️ <b>Quiz davom etadi</b>\n\nTo'xtatish uchun kerakli {required} ta ovozdan {count} tasi yig'ildi.",
                chat_id=chat_id,
                message_id=message_id,
            )
        except Exception:  # noqa: BLE001
            logger.exception("To'xtatish ovozi yakun xabari yangilanmadi")


async def advance_group_quiz_later(bot_obj: Bot, session_id: int, expected_index: int, seconds: int) -> None:
    # Telegram taymerni ko'rsatadi; server taymeri uzilishdan tiklash va
    # keyingi savolga ishonchli o'tish uchun zaxira nazorat bo'lib qoladi.
    await asyncio.sleep(seconds)
    with SessionLocal() as db:
        session = db.get(GroupQuizSession, session_id)
        if not session or session.status != "active" or session.current_index != expected_index:
            return
        question = db.scalar(
            select(GroupQuizQuestion).where(
                GroupQuizQuestion.session_id == session_id,
                GroupQuizQuestion.order_index == expected_index + 1,
            )
        )
        if not question or not question.message_id:
            return
        chat_id = session.chat_id
        poll_message_id = question.message_id

    poll_closed = False
    for close_attempt in range(1, 4):
        try:
            await bot_obj.stop_poll(chat_id, poll_message_id)
            poll_closed = True
            break
        except TelegramBadRequest as exc:
            error_text = str(exc).casefold()
            if any(marker in error_text for marker in ("poll has already been closed", "message to stop poll not found", "message not found")):
                poll_closed = True
                break
            logger.warning("Guruh quiz pollini yopish rad etildi: session_id=%s error=%s", session_id, exc)
            if close_attempt < 3:
                await asyncio.sleep(1)
        except Exception:  # noqa: BLE001
            logger.warning(
                "Guruh quiz pollini yopish urinishi bajarilmadi: session_id=%s attempt=%s",
                session_id,
                close_attempt,
                exc_info=True,
            )
            if close_attempt < 3:
                await asyncio.sleep(1)

    if not poll_closed:
        with SessionLocal() as db:
            session = db.get(GroupQuizSession, session_id)
            if session and session.status == "active" and session.current_index == expected_index:
                session.last_error = "Telegram pollini yopib bo'lmadi; avtomatik qayta uriniladi"
                db.commit()
        spawn_background(advance_group_quiz_later(bot_obj, session_id, expected_index, 3))
        return

    # Poll yopilishidan sal oldin yuborilgan oxirgi poll_answer bazaga yozilsin.
    await asyncio.sleep(1)
    should_finish = False
    should_pause = False
    with SessionLocal() as db:
        session = db.scalar(
            select(GroupQuizSession)
            .where(GroupQuizSession.id == session_id, GroupQuizSession.status == "active")
            .with_for_update()
        )
        if not session or session.current_index != expected_index:
            return
        delivered = db.scalar(
            select(GroupQuizQuestion.id).where(
                GroupQuizQuestion.session_id == session_id,
                GroupQuizQuestion.order_index == expected_index + 1,
                GroupQuizQuestion.message_id.is_not(None),
            )
        )
        if not delivered:
            return
        next_index = session.current_index + 1
        if next_index >= session.total_questions:
            session.status = "stopping"
            session.finished_at = utcnow()
            db.commit()
            should_finish = True
        else:
            session.current_index = next_index
            session.question_deadline = None
            if session.pause_requested:
                session.pause_requested = False
                session.status = "paused"
                should_pause = True
            db.commit()
    if should_finish:
        await send_group_quiz_results(bot_obj, session_id)
        return
    if should_pause:
        try:
            await update_group_quiz_status(bot_obj, session_id)
        except Exception:  # noqa: BLE001
            logger.info("Quiz pauza holati xabarga yozilmadi", exc_info=True)
        return
    await send_group_quiz_question(bot_obj, session_id)


async def send_group_quiz_results(bot_obj: Bot, session_id: int, stopped_early: bool = False) -> None:
    """Bitta quiz natijasini taymer va admin bir paytda ikki marta yuborishidan saqlaydi."""
    result_lock = group_quiz_result_locks.setdefault(session_id, asyncio.Lock())
    group_quiz_result_lock_users[session_id] = group_quiz_result_lock_users.get(session_id, 0) + 1
    try:
        async with result_lock:
            await _send_group_quiz_results(bot_obj, session_id, stopped_early)
    finally:
        remaining_users = group_quiz_result_lock_users.get(session_id, 1) - 1
        if remaining_users <= 0:
            group_quiz_result_lock_users.pop(session_id, None)
            group_quiz_result_locks.pop(session_id, None)
        else:
            group_quiz_result_lock_users[session_id] = remaining_users


async def _send_group_quiz_results(bot_obj: Bot, session_id: int, stopped_early: bool = False) -> None:
    with SessionLocal() as db:
        session = db.scalar(select(GroupQuizSession).where(GroupQuizSession.id == session_id).with_for_update())
        if not session:
            return
        if session.result_delivered_at and session.result_message_id:
            session.status = "finished"
            session.last_error = None
            db.commit()
            return
        session.status = "stopping"
        session.result_attempts += 1
        result_attempt = session.result_attempts
        last_poll = db.scalar(
            select(GroupQuizQuestion)
            .where(GroupQuizQuestion.session_id == session_id, GroupQuizQuestion.message_id.is_not(None))
            .order_by(GroupQuizQuestion.order_index.desc())
            .limit(1)
        )
        if session.result_snapshot:
            snapshot = session.result_snapshot
            leaderboard = list(snapshot.get("leaderboard") or [])
            participant_count = int(snapshot.get("participant_count") or len(leaderboard))
            stopped_early = bool(snapshot.get("stopped_early"))
        else:
            if engine.dialect.name == "postgresql":
                time_total = func.coalesce(
                    func.sum(func.extract("epoch", GroupQuizAnswer.answered_at - GroupQuizQuestion.sent_at)),
                    0,
                )
            else:
                time_total = func.count(GroupQuizAnswer.id) * 0
            correct_total = func.sum(case((GroupQuizAnswer.is_correct.is_(True), 1), else_=0))
            answered_total = func.count(GroupQuizAnswer.id)
            participant_count = int(
                db.scalar(
                    select(func.count(func.distinct(GroupQuizAnswer.user_tg_id))).where(
                        GroupQuizAnswer.session_id == session_id
                    )
                )
                or 0
            )
            score_rows = db.execute(
                select(
                    GroupQuizAnswer.user_tg_id,
                    func.max(GroupQuizAnswer.username),
                    func.max(GroupQuizAnswer.full_name),
                    correct_total,
                    answered_total,
                    time_total,
                )
                .join(GroupQuizQuestion, GroupQuizQuestion.id == GroupQuizAnswer.quiz_question_id)
                .where(GroupQuizAnswer.session_id == session_id)
                .group_by(GroupQuizAnswer.user_tg_id)
                .order_by(correct_total.desc(), time_total.asc(), answered_total.desc())
                .limit(25)
            ).all()
            leaderboard = [
                {
                    "user_id": row[0],
                    "username": row[1],
                    "name": row[2],
                    "correct": int(row[3] or 0),
                    "answered": int(row[4] or 0),
                    "seconds": max(0, int(row[5] or 0)),
                }
                for row in score_rows
            ]
            snapshot = {
                "leaderboard": leaderboard,
                "participant_count": participant_count,
                "stopped_early": stopped_early,
            }
            session.result_snapshot = snapshot
        chat_id = session.chat_id
        title = session.test_name_snapshot
        total_questions = session.total_questions
        stop_vote_message_id = session.stop_vote_message_id
        status_message_id = session.status_message_id
        last_poll_message_id = last_poll.message_id if last_poll else None
        db.commit()

    if stop_vote_message_id:
        try:
            await bot_obj.edit_message_text(
                "🛑 <b>Quiz to'xtatildi.</b> Natijalar hisoblandi." if stopped_early else "✅ <b>Quiz tabiiy yakunlandi.</b>",
                chat_id=chat_id,
                message_id=stop_vote_message_id,
            )
        except Exception:  # noqa: BLE001
            pass

    if last_poll_message_id:
        try:
            await bot_obj.stop_poll(chat_id, last_poll_message_id)
        except Exception:  # noqa: BLE001
            pass

    lines = [
        "🏁✨ <b>QUIZ YAKUNLANDI!</b> ✨🏁",
        f"📘 <b>{html.escape(title)}</b>",
        "🛑 Test muddatidan oldin to'xtatildi." if stopped_early else "✅ Barcha savollar yakunlandi.",
    ]
    if not leaderboard:
        lines.extend(["", "Hech kim javob bermadi."])
    else:
        lines.extend(["", "🏆 <b>YAKUNIY LEADERBOARD</b> 🏆", "📝 ishlangan/jami · ✅ to'g'ri · ⏱ vaqt", ""])
        medals = ["🥇", "🥈", "🥉"]
        for index, row in enumerate(leaderboard[:25], start=1):
            medal = medals[index - 1] if index <= 3 else f"{index}."
            seconds_total = int(row["seconds"])
            time_text = f"{seconds_total // 60}:{seconds_total % 60:02d}"
            username = row["username"] if isinstance(row["username"], str) else None
            full_name = row["name"] if isinstance(row["name"], str) else None
            person = profile_link(int(row["user_id"]), username, full_name, max_length=16)
            lines.append(
                f"{medal} {person} · 📝{row['answered']}/{total_questions} · "
                f"✅{row['correct']} · ⏱{time_text}"
            )
        if participant_count > 25:
            lines.append(f"\n👥 Yana {participant_count - 25} ta ishtirokchi")
    result_text = "\n".join(lines)

    delivery_error: Exception | None = None
    try:
        # Natija eski holat xabarini almashtirmaydi. Guruh a'zolariga darhol
        # bildirishnoma borishi va profil nomlari ko'k havola bo'lib ko'rinishi
        # uchun har doim alohida yangi HTML xabar yuboriladi.
        result_message = await bot_obj.send_message(
            chat_id,
            result_text,
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    except Exception as exc:  # noqa: BLE001
        delivery_error = exc

    if delivery_error:
        logger.error("Guruh quiz natijasi yuborilmadi: %s", delivery_error)
        with SessionLocal() as db:
            session = db.get(GroupQuizSession, session_id)
            if session:
                session.last_error = str(delivery_error)[:2000]
                db.commit()
        if result_attempt < 5:
            spawn_background(retry_group_quiz_results(bot_obj, session_id, min(60, 5 * result_attempt)))
        return

    with SessionLocal() as db:
        session = db.get(GroupQuizSession, session_id)
        if session:
            session.result_message_id = result_message.message_id
            session.result_delivered_at = utcnow()
            session.last_error = None
            db.commit()

    if status_message_id:
        try:
            await bot_obj.edit_message_text(
                "✅ <b>Test yakunlandi.</b> Yakuniy natija quyidagi yangi xabarda chiqarildi.",
                chat_id=chat_id,
                message_id=status_message_id,
                reply_markup=None,
            )
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc).casefold():
                logger.info("Quiz holati yakunlangan deb yangilanmadi: %s", exc)
        except Exception:  # noqa: BLE001
            logger.info("Quiz holati yakunlangan deb yangilanmadi", exc_info=True)

    with SessionLocal() as db:
        session = db.get(GroupQuizSession, session_id)
        if session:
            session.status = "finished"
            session.finished_at = session.finished_at or utcnow()
            session.question_deadline = None
            db.commit()


async def retry_group_quiz_results(bot_obj: Bot, session_id: int, seconds: int) -> None:
    await asyncio.sleep(seconds)
    await send_group_quiz_results(bot_obj, session_id)


async def publish_bot_commands(bot_obj: Bot) -> None:
    try:
        await bot_obj.set_my_commands(
            [
                BotCommand(command="start", description="Botni yoki guruh testini boshlash"),
                BotCommand(command="group_id", description="Guruh ID raqamini ko'rsatish"),
                BotCommand(command="stop", description="Guruh quizini to'xtatish"),
                BotCommand(command="help", description="Yordam"),
            ]
        )
    except Exception:  # noqa: BLE001
        logger.exception("Telegram bot komandalarini sozlab bo'lmadi")


@router.message(Command("cancel"), F.chat.type == "private")
async def cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await set_user_menu_button(message)
    await message.answer("Amal bekor qilindi.", reply_markup=main_menu(is_admin(message.from_user.id), message.from_user.id))


@router.message(Command("help"), F.chat.type == "private")
async def help_command(message: Message) -> None:
    await set_user_menu_button(message)
    await message.answer(
        "<b>Yo'riqnoma</b>\n\n"
        "📝 Testlarni boshlash — Mini App'ni ochadi.\n"
        "⚠️ Xatolik haqida xabar — screenshot yoki izohni adminga yuboradi.\n"
        "/cancel — joriy amalni bekor qiladi.",
        reply_markup=main_menu(is_admin(message.from_user.id), message.from_user.id),
    )


@router.my_chat_member()
async def bot_group_membership(event: ChatMemberUpdated) -> None:
    if event.chat.type not in GROUP_CHAT_TYPES:
        return
    status = event.new_chat_member.status
    if status not in {"member", "administrator"}:
        return
    group = active_group_or_none(event.chat.id, event.chat.title)
    try:
        if group:
            await event.bot.send_message(
                event.chat.id,
                "Bot guruh quiz uchun ulandi.\n"
                f"Test boshlash: /start@{resolved_bot_username}\n"
                f"Testni to'xtatish: /stop@{resolved_bot_username}\n"
                f"Guruh ID: /group_id@{resolved_bot_username}",
            )
        else:
            await event.bot.send_message(
                event.chat.id,
                "Bot guruhga qo'shildi, lekin bu guruhga hali ruxsat berilmagan.\n"
                f"Admin paneldagi <b>Guruhlar</b> bo'limiga shu ID ni qo'shing:\n<code>{event.chat.id}</code>",
            )
    except Exception:  # noqa: BLE001
        logger.exception("Guruhga ulanish xabari yuborilmadi")


@router.message(CommandStart(), F.chat.type == "private")
async def start(message: Message, state: FSMContext) -> None:
    if not message.from_user:
        return
    user = get_user_by_tg(message.from_user.id)
    if user:
        touch_user(message.from_user.id)
        await set_user_menu_button(message)
        await state.clear()
        await message.answer(
            f"Assalomu alaykum, <b>{html.escape(user.full_name)}</b>! Test botiga xush kelibsiz.",
            reply_markup=main_menu(is_admin(message.from_user.id), message.from_user.id),
        )
        return
    await state.set_state(Registration.waiting_name)
    await message.answer(
        "Assalomu alaykum! 👋\n\nTest botiga xush kelibsiz. Iltimos, ism-familiyangizni kiriting:",
        reply_markup=ReplyKeyboardRemove(),
    )


@router.message(Registration.waiting_name, F.text, F.chat.type == "private")
async def registration_name(message: Message, state: FSMContext) -> None:
    name = (message.text or "").strip()
    if len(name) < 3:
        await message.answer("Ism-familiya kamida 3 ta belgidan iborat bo'lishi kerak.")
        return
    await state.update_data(full_name=name)
    await state.set_state(Registration.waiting_phone)
    await message.answer(
        f"Rahmat, <b>{html.escape(name)}</b>! Endi telefon raqamingizni yuboring 📱",
        reply_markup=phone_keyboard(),
    )


@router.message(Registration.waiting_phone, F.chat.type == "private")
async def registration_phone(message: Message, state: FSMContext) -> None:
    phone: str | None = None
    if message.contact:
        if message.contact.user_id != message.from_user.id:
            await message.answer("Faqat o'zingizga tegishli kontaktni yuboring.")
            return
        phone = message.contact.phone_number
    elif message.text and re.fullmatch(r"\+?\d{9,15}", message.text.replace(" ", "")):
        phone = message.text.replace(" ", "")
    if not phone:
        await message.answer("Telefon raqamni tugma orqali yuboring yoki +998901234567 ko'rinishida kiriting.")
        return

    data = await state.get_data()
    with SessionLocal() as db:
        user = User(
            telegram_id=message.from_user.id,
            full_name=data["full_name"],
            phone=phone if phone.startswith("+") else f"+{phone}",
            username=message.from_user.username,
            last_active_at=utcnow(),
        )
        db.add(user)
        db.commit()
    await state.clear()
    await set_user_menu_button(message)
    await message.answer(
        "✅ Ro'yxatdan muvaffaqiyatli o'tdingiz!",
        reply_markup=main_menu(is_admin(message.from_user.id), message.from_user.id),
    )


@router.message(button_is("Statistika"), F.chat.type == "private")
async def personal_stats(message: Message) -> None:
    await set_user_menu_button(message)
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.telegram_id == message.from_user.id))
        stats = user_stats(db, user) if user else None
    if not stats:
        await message.answer("Avval /start orqali ro'yxatdan o'ting.")
        return
    await message.answer(
        "📊 <b>Statistika</b>\n\n"
        f"✅ Yakunlangan testlar: <b>{stats['count']} ta</b>\n"
        f"📈 O'rtacha natija: <b>{stats['average']}%</b>\n"
        f"🏆 Eng yaxshi natija: <b>{stats['best_percentage']}%</b>\n"
        f"📅 Bugun: <b>{stats['today']} ta</b>"
    )


@router.message(button_is("Xatolik haqida xabar"), F.chat.type == "private")
async def report_begin(message: Message, state: FSMContext) -> None:
    await set_user_menu_button(message)
    user = get_user_by_tg(message.from_user.id)
    if not user:
        await message.answer("Avval /start orqali ro'yxatdan o'ting.")
        return
    await state.set_state(ReportState.waiting_report)
    await message.answer(
        "⚠️ <b>Xatolik haqida xabar berish</b>\n\n"
        "Testdagi xatolik screenshotini va mazmunini bitta xabarda yuboring. "
        "Faqat matn yuborish ham mumkin.\n\nBekor qilish: /cancel",
        reply_markup=ReplyKeyboardRemove(),
    )


@router.message(ReportState.waiting_report, F.chat.type == "private")
async def report_receive(message: Message, state: FSMContext) -> None:
    user_details: tuple[str, int, str] | None = None
    report_id: int | None = None
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.telegram_id == message.from_user.id))
        if user:
            text = message.caption or message.text or "Media fayl yuborildi"
            report = ErrorReport(user_id=user.id, message_text=text, telegram_msg_id=message.message_id)
            db.add(report)
            db.commit()
            db.refresh(report)
            report_id = report.id
            user_details = (user.full_name, user.telegram_id, user.phone)

    if not user_details or report_id is None:
        await state.clear()
        await message.answer("Foydalanuvchi topilmadi. /start ni bosing.")
        return

    full_name, telegram_id, phone = user_details
    admin_msg_ids: list[int] = []
    for admin_id in settings.admin_id_set:
        try:
            header = await message.bot.send_message(
                admin_id,
                "🚨 <b>XATOLIK ANIQLANDI!</b>\n\n"
                f"👤 Foydalanuvchi: {html.escape(full_name)}\n"
                f"🆔 ID: <code>{telegram_id}</code>\n"
                f"📱 Tel: {html.escape(phone)}\n"
                f"🕐 Vaqt: {datetime.now(TASHKENT).strftime('%d.%m.%Y %H:%M')}",
            )
            copied = await message.bot.copy_message(
                chat_id=admin_id,
                from_chat_id=message.chat.id,
                message_id=message.message_id,
                reply_to_message_id=header.message_id,
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[[InlineKeyboardButton(text="✅ Xatolik to'g'irlandi", callback_data=f"fix_report:{report_id}")]]
                ),
            )
            admin_msg_ids.append(copied.message_id)
        except Exception:  # noqa: BLE001
            logger.exception("Xatolik xabarini adminga yuborib bo'lmadi")
    with SessionLocal() as db:
        report = db.get(ErrorReport, report_id)
        if report:
            report.admin_msg_ids = admin_msg_ids
            db.commit()

    await state.clear()
    await message.answer(
        "✅ Xabaringiz adminga yuborildi. Xatolik to'g'irlangach sizga xabar beramiz!",
        reply_markup=main_menu(is_admin(message.from_user.id), message.from_user.id),
    )


@router.callback_query(F.data.startswith("fix_report:"))
async def fix_report(callback: CallbackQuery) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        await callback.answer("Ruxsat yo'q", show_alert=True)
        return
    report_id = int(callback.data.split(":", 1)[1])
    outcome = "updated"
    user_telegram_id: int | None = None
    with SessionLocal() as db:
        report = db.scalar(select(ErrorReport).where(ErrorReport.id == report_id))
        if not report:
            outcome = "missing"
        elif report.status == "fixed":
            outcome = "already_fixed"
        else:
            report.status = "fixed"
            report.fixed_at = utcnow()
            report.fixed_by = callback.from_user.id
            user_telegram_id = db.scalar(select(User.telegram_id).where(User.id == report.user_id))
            db.commit()
    if outcome == "missing":
        await safe_callback_answer(callback, "Xabar topilmadi", show_alert=True)
        return
    if outcome == "already_fixed":
        await safe_callback_answer(callback, "Bu xatolik avval to'g'irlangan")
        return
    if callback.message:
        await callback.message.edit_reply_markup(
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text=f"✅ To'g'irlandi ({datetime.now(TASHKENT).strftime('%d.%m.%Y')})", callback_data="already_fixed")]]
            )
        )
    if user_telegram_id:
        try:
            await callback.bot.send_message(user_telegram_id, "✅ Siz yuborgan xatolik to'g'irlandi!\nE'tiboringiz uchun rahmat! 🙏")
        except TelegramForbiddenError:
            pass
    await safe_callback_answer(callback, "Xatolik to'g'irlangan deb belgilandi")


@router.callback_query(F.data == "already_fixed")
async def already_fixed(callback: CallbackQuery) -> None:
    await callback.answer("Bu xatolik to'g'irlangan")


@router.message(button_is("Admin bilan aloqa"), F.chat.type == "private")
async def contact_admin(message: Message) -> None:
    await set_user_menu_button(message)
    username = settings.admin_username.lstrip("@")
    if not username:
        await message.answer("Admin username hali sozlanmagan.")
        return
    await message.answer(
        "👨‍💻 <b>Admin bilan bog'lanish</b>\n\nSavol va takliflaringiz bo'lsa, adminga yozishingiz mumkin:",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="✍️ Adminga yozish", url=f"https://t.me/{username}")]]
        ),
    )


@router.message(button_is("Batafsil statistika"), F.chat.type == "private")
async def detailed_stats(message: Message) -> None:
    await set_user_menu_button(message)
    if not is_admin(message.from_user.id):
        return
    with SessionLocal() as db:
        stats = admin_dashboard_stats(db)
    popular = stats["popular_test"]
    popular_text = f"{html.escape(popular['name'])} ({popular['count']} marta)" if popular else "—"
    await message.answer(
        "📈 <b>BATAFSIL STATISTIKA</b>\n\n"
        "👥 <b>FOYDALANUVCHILAR</b>\n"
        f"├ Bugun: {stats['users']['today']} ta\n"
        f"├ Shu hafta: {stats['users']['week']} ta\n"
        f"└ Jami: {stats['users']['total']} ta\n\n"
        "📝 <b>TESTLAR</b>\n"
        f"├ Bugun ishlangan: {stats['attempts']['today']} ta\n"
        f"├ Jami ishlangan: {stats['attempts']['total']} ta\n"
        f"├ O'rtacha natija: {stats['attempts']['average']}%\n"
        f"└ Eng ko'p: {popular_text}\n\n"
        "⚠️ <b>XATOLIKLAR</b>\n"
        f"├ Ochiq: {stats['reports']['open']} ta\n"
        f"└ To'g'irlangan: {stats['reports']['fixed']} ta\n\n"
        f"🕐 {datetime.now(TASHKENT).strftime('%d.%m.%Y %H:%M')}"
    )


@router.message(button_is("Barchaga xabar"), F.chat.type == "private")
async def broadcast_begin(message: Message, state: FSMContext) -> None:
    await set_user_menu_button(message)
    if not is_admin(message.from_user.id):
        return
    await state.set_state(BroadcastState.waiting_message)
    await message.answer("📢 Yubormoqchi bo'lgan xabaringizni yuboring. Matn, rasm, video yoki fayl mumkin.\nBekor qilish: /cancel")


@router.message(BroadcastState.waiting_message, F.chat.type == "private")
async def broadcast_preview(message: Message, state: FSMContext) -> None:
    if not is_admin(message.from_user.id):
        await state.clear()
        return
    await state.update_data(source_chat_id=message.chat.id, source_message_id=message.message_id)
    await state.set_state(BroadcastState.waiting_confirmation)
    await message.answer("Quyidagi xabar yuborilsinmi?")
    await message.bot.copy_message(chat_id=message.chat.id, from_chat_id=message.chat.id, message_id=message.message_id)
    await message.answer(
        "Tasdiqlang:",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[
                InlineKeyboardButton(text="✅ Yuborish", callback_data="broadcast_send"),
                InlineKeyboardButton(text="❌ Bekor qilish", callback_data="broadcast_cancel"),
            ]]
        ),
    )


@router.callback_query(F.data == "broadcast_cancel")
async def broadcast_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.answer("Bekor qilindi")
    if callback.message:
        await callback.message.edit_text("❌ Xabar yuborish bekor qilindi.")


@router.callback_query(F.data == "broadcast_send")
async def broadcast_send(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        await callback.answer("Ruxsat yo'q", show_alert=True)
        return
    data = await state.get_data()
    source_chat_id = data.get("source_chat_id")
    source_message_id = data.get("source_message_id")
    if not source_chat_id or not source_message_id:
        await callback.answer("Xabar topilmadi", show_alert=True)
        return
    await callback.answer("Yuborish boshlandi")
    progress = await callback.message.edit_text("📢 Yuborilmoqda...") if callback.message else None
    await state.clear()
    spawn_background(
        run_broadcast(
            callback.bot,
            callback.from_user.id,
            int(source_chat_id),
            int(source_message_id),
            progress,
        )
    )


async def run_broadcast(
    bot_obj: Bot,
    admin_tg_id: int,
    source_chat_id: int,
    source_message_id: int,
    progress: Message | None,
) -> None:

    with SessionLocal() as db:
        telegram_ids = list(db.scalars(select(User.telegram_id).where(User.is_blocked.is_(False))))
    sent = 0
    failed = 0
    blocked_ids: list[int] = []
    for index, telegram_id in enumerate(telegram_ids, start=1):
        try:
            await bot_obj.copy_message(chat_id=telegram_id, from_chat_id=source_chat_id, message_id=source_message_id)
            sent += 1
        except TelegramRetryAfter as exc:
            await asyncio.sleep(exc.retry_after)
            try:
                await bot_obj.copy_message(chat_id=telegram_id, from_chat_id=source_chat_id, message_id=source_message_id)
                sent += 1
            except Exception:  # noqa: BLE001
                failed += 1
        except TelegramForbiddenError:
            failed += 1
            blocked_ids.append(telegram_id)
        except Exception:  # noqa: BLE001
            failed += 1
        if index % 25 == 0:
            await asyncio.sleep(1)
        else:
            await asyncio.sleep(0.05)
        if progress and index % 100 == 0:
            await progress.edit_text(f"📢 Yuborilmoqda... {index}/{len(telegram_ids)}")

    with SessionLocal() as db:
        if blocked_ids:
            for user in db.scalars(select(User).where(User.telegram_id.in_(blocked_ids))):
                user.is_blocked = True
        db.add(Broadcast(admin_tg_id=admin_tg_id, content_type="copy_message", sent_count=sent, failed_count=failed))
        db.commit()
    if progress:
        await progress.edit_text(f"✅ Yuborildi: {sent} ta\n❌ Yetib bormadi: {failed} ta")


@router.message(addressed_group_command_is("start", "quiz", "testlar", "guruh_test"))
async def group_quiz_menu(message: Message) -> None:
    if not is_group_chat(message):
        await message.answer("Bu buyruq faqat Telegram guruhlarida ishlaydi.")
        return
    group = active_group_or_none(message.chat.id, message.chat.title)
    if not group:
        await message.answer(
            "Bu guruhda test o'tkazishga ruxsat berilmagan.\n"
            f"Admin paneldagi <b>Guruhlar</b> bo'limiga shu ID ni qo'shing:\n<code>{message.chat.id}</code>"
        )
        return
    admin_requested = await user_can_manage_group_quiz(message, message.from_user.id if message.from_user else None)
    force_start_session_id: int | None = None
    force_vote_message_id: int | None = None
    active_status: str | None = None
    tests: list[Test] = []
    with SessionLocal() as db:
        active_session = db.scalar(
            select(GroupQuizSession)
            .where(GroupQuizSession.chat_id == message.chat.id, GroupQuizSession.status.in_(GROUP_QUIZ_LIVE_STATUSES))
            .order_by(GroupQuizSession.id.desc())
            .with_for_update()
            .limit(1)
        )
        if active_session:
            if active_session.status in {"pending_start", "starting"} and admin_requested:
                if active_session.status == "pending_start":
                    active_session.status = "starting"
                force_start_session_id = active_session.id
                force_vote_message_id = active_session.start_vote_message_id
                db.commit()
            else:
                active_status = active_session.status
        if force_start_session_id is None:
            if active_status is None:
                tests = list(
                    db.scalars(
                        select(Test)
                        .options(selectinload(Test.rules))
                        .where(Test.is_active.is_(True), Test.test_mode == "exam")
                        .order_by(Test.created_at.desc())
                    )
                )
    if active_status is not None:
        status_text = {
            "pending_start": "boshlash uchun ovoz kutilmoqda",
            "starting": "quiz boshlanmoqda",
            "active": "quiz davom etmoqda",
            "paused": "quiz pauzada",
            "stopping": "quiz yakunlanmoqda",
        }.get(active_status, "boshqa test jarayoni mavjud")
        await message.answer(f"Bu guruhda hozir {status_text}. Bir vaqtda faqat bitta test ishlaydi.")
        return
    if force_start_session_id is not None:
        if force_vote_message_id:
            try:
                await message.bot.edit_message_text(
                    "👑 <b>Guruh admini testni darhol boshladi.</b>\n\nOvoz kutish bekor qilindi.",
                    chat_id=message.chat.id,
                    message_id=force_vote_message_id,
                )
            except Exception:  # noqa: BLE001
                pass
        await message.answer("👑 Guruh admini ovoz kutayotgan testni darhol boshladi.")
        await prepare_group_quiz_session(message.bot, force_start_session_id)
        return
    if not tests:
        await message.answer("Hozircha aktiv oddiy test mavjud emas.")
        return
    await message.answer("Guruhda o'tkaziladigan testni tanlang:", reply_markup=group_quiz_test_keyboard(tests))


@router.message(addressed_group_command_is("group_id", "id"))
async def group_id_command(message: Message) -> None:
    if not is_group_chat(message):
        await message.answer("Bu komanda guruh ID sini olish uchun guruh ichida ishlatiladi.")
        return
    await message.answer(
        f"<b>Guruh ID:</b> <code>{message.chat.id}</code>\n"
        "Admin paneldagi <b>Guruhlar</b> bo'limiga aynan shu ID ni kiriting."
    )


@router.callback_query(F.data.startswith("gquiz:start:"))
async def group_quiz_start(callback: CallbackQuery) -> None:
    if not callback.message or not callback.from_user or not is_group_chat(callback.message):
        await safe_callback_answer(callback, "Bu amal faqat guruhda ishlaydi", show_alert=True)
        return
    group = active_group_or_none(callback.message.chat.id, callback.message.chat.title)
    if not group:
        await safe_callback_answer(callback, "Bu guruhga ruxsat berilmagan", show_alert=True)
        return
    starts_immediately = await user_can_manage_group_quiz(callback.message, callback.from_user.id)
    try:
        test_id = int(callback.data.rsplit(":", 1)[1])
    except (TypeError, ValueError):
        await safe_callback_answer(callback, "Test ID noto'g'ri", show_alert=True)
        return

    error_text: str | None = None
    session_id: int | None = None
    title = ""
    required = 0
    vote_seconds = 0
    with SessionLocal() as db:
        db.scalar(select(TelegramGroup).where(TelegramGroup.id == group.id).with_for_update())
        active_session = live_group_quiz_session(db, callback.message.chat.id)
        if active_session:
            error_text = "Bu guruhda boshqa test jarayoni bor"
        else:
            test = load_group_quiz_test(db, test_id)
            if not test:
                error_text = "Test topilmadi yoki aktiv emas"
            else:
                status = "starting" if starts_immediately else "pending_start"
                deadline = None if starts_immediately else utcnow() + timedelta(seconds=test.group_start_vote_seconds)
                session = GroupQuizSession(
                    group_id=group.id,
                    test_id=test.id,
                    chat_id=callback.message.chat.id,
                    test_name_snapshot=test.name,
                    status=status,
                    question_seconds=test.group_question_seconds,
                    start_vote_required=test.group_start_vote_count,
                    start_vote_seconds=test.group_start_vote_seconds,
                    start_vote_deadline=deadline,
                    stop_vote_required=test.group_stop_vote_count,
                    stop_vote_seconds=test.group_stop_vote_seconds,
                    started_by_tg_id=callback.from_user.id,
                )
                db.add(session)
                db.flush()
                db.commit()
                session_id = session.id
                title = test.name
                required = session.start_vote_required
                vote_seconds = session.start_vote_seconds

    if error_text:
        await safe_callback_answer(callback, error_text, show_alert=True)
        return
    if session_id is None:
        await safe_callback_answer(callback, "Test sessiyasini yaratib bo'lmadi", show_alert=True)
        return

    await safe_callback_answer(callback, "Test tanlandi")
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:  # noqa: BLE001
        pass
    if starts_immediately:
        await callback.message.answer("👑 Guruh admini testni darhol boshladi.")
        await prepare_group_quiz_session(callback.bot, session_id)
        return

    vote_message = await callback.message.answer(
        "🗳 <b>QUIZNI BOSHLASH UCHUN OVOZ BERING!</b>\n\n"
        f"📘 Test: <b>{html.escape(title)}</b>\n"
        f"👥 Kerakli ovoz: <b>{required} ta</b>\n"
        f"⏳ Vaqt: <b>{format_vote_window(vote_seconds)}</b>\n\n"
        "Yetarli ovoz yig'ilsa test avtomatik boshlanadi.",
        reply_markup=group_vote_keyboard(session_id, "start", 0, required),
    )
    with SessionLocal() as db:
        pending = db.scalar(select(GroupQuizSession).where(GroupQuizSession.id == session_id, GroupQuizSession.status == "pending_start"))
        if pending:
            pending.start_vote_message_id = vote_message.message_id
            db.commit()
    spawn_background(expire_start_vote(callback.bot, session_id, vote_seconds))


@router.callback_query(F.data.startswith("gquiz:vote_start:"))
async def group_quiz_start_vote(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message or not is_group_chat(callback.message):
        await safe_callback_answer(callback, "Bu ovoz guruh uchun", show_alert=True)
        return
    try:
        session_id = int(callback.data.rsplit(":", 1)[1])
    except (TypeError, ValueError):
        await safe_callback_answer(callback, "Ovoz ma'lumoti noto'g'ri", show_alert=True)
        return
    should_start = False
    outcome = "accepted"
    count = 0
    required = 0
    with SessionLocal() as db:
        session = db.scalar(select(GroupQuizSession).where(GroupQuizSession.id == session_id).with_for_update())
        deadline = normalized_utc(session.start_vote_deadline) if session else None
        if not session or session.chat_id != callback.message.chat.id or session.status != "pending_start" or not deadline or deadline <= utcnow():
            outcome = "expired"
        else:
            try:
                db.add(
                    GroupQuizVote(
                        session_id=session.id,
                        vote_type="start",
                        user_tg_id=callback.from_user.id,
                        username=callback.from_user.username,
                        full_name=callback.from_user.full_name,
                    )
                )
                db.flush()
            except IntegrityError:
                db.rollback()
                outcome = "duplicate"
            else:
                count = db.scalar(select(func.count(GroupQuizVote.id)).where(GroupQuizVote.session_id == session.id, GroupQuizVote.vote_type == "start")) or 0
                required = session.start_vote_required
                if count >= required:
                    session.status = "starting"
                    should_start = True
                db.commit()

    if outcome == "expired":
        await safe_callback_answer(callback, "Ovoz berish vaqti tugagan", show_alert=True)
        return
    if outcome == "duplicate":
        await safe_callback_answer(callback, "Siz avval ovoz bergansiz")
        return
    if should_start:
        await safe_callback_answer(callback, "Yetarli ovoz yig'ildi!")
        try:
            await callback.message.edit_text("✅ <b>Yetarli ovoz yig'ildi!</b>\n\nQuiz hozir boshlanadi... 🚀")
        except Exception:  # noqa: BLE001
            pass
        await prepare_group_quiz_session(callback.bot, session_id)
    else:
        await safe_callback_answer(callback, f"Ovozingiz qabul qilindi: {count}/{required}")
        try:
            await callback.message.edit_reply_markup(reply_markup=group_vote_keyboard(session_id, "start", count, required))
        except Exception:  # noqa: BLE001
            pass


@router.message(addressed_group_command_is("stop", "quiz_stop", "quiz_cancel", "stop_quiz"))
async def group_quiz_stop(message: Message) -> None:
    if not is_group_chat(message):
        return
    if not active_group_or_none(message.chat.id, message.chat.title):
        return
    stops_immediately = await user_can_manage_group_quiz(message, message.from_user.id if message.from_user else None)
    action = "missing"
    session_id: int | None = None
    vote_message_id: int | None = None
    required = 0
    vote_seconds = 0
    title = ""
    with SessionLocal() as db:
        session = db.scalar(
            select(GroupQuizSession)
            .where(GroupQuizSession.chat_id == message.chat.id, GroupQuizSession.status.in_(GROUP_QUIZ_LIVE_STATUSES))
            .order_by(GroupQuizSession.id.desc())
            .with_for_update()
            .limit(1)
        )
        if session:
            session_id = session.id
            if session.status in {"pending_start", "starting"}:
                if stops_immediately:
                    vote_message_id = session.start_vote_message_id
                    db.delete(session)
                    db.commit()
                    action = "cancel_start"
                else:
                    action = "waiting_start"
            elif session.status == "active":
                if stops_immediately:
                    session.status = "stopping"
                    session.finished_at = utcnow()
                    db.commit()
                    action = "stop_now"
                else:
                    current_deadline = normalized_utc(session.stop_vote_deadline)
                    if current_deadline and current_deadline > utcnow():
                        action = "vote_exists"
                    else:
                        db.execute(delete(GroupQuizVote).where(GroupQuizVote.session_id == session.id, GroupQuizVote.vote_type == "stop"))
                        session.stop_vote_deadline = utcnow() + timedelta(seconds=session.stop_vote_seconds)
                        session.stop_vote_message_id = None
                        required = session.stop_vote_required
                        vote_seconds = session.stop_vote_seconds
                        title = session.test_name_snapshot
                        db.commit()
                        action = "create_vote"
            elif session.status == "paused":
                if stops_immediately:
                    session.status = "stopping"
                    session.finished_at = utcnow()
                    db.commit()
                    action = "stop_now"
                else:
                    action = "paused_admin_only"
            else:
                action = "finishing"

    if action == "missing":
        await message.answer("Bu guruhda aktiv quiz yo'q.")
        return
    if action == "waiting_start":
        await message.answer("Quiz hali boshlanmagan yoki hozir tayyorlanmoqda. Uni faqat guruh admini /stop bilan bekor qila oladi.")
        return
    if action == "cancel_start":
        if vote_message_id:
            try:
                await message.bot.edit_message_text(
                    "👑 <b>Admin test boshlanishini bekor qildi.</b>",
                    chat_id=message.chat.id,
                    message_id=vote_message_id,
                )
            except Exception:  # noqa: BLE001
                pass
        await message.answer("👑 Admin test boshlanishini bekor qildi. Endi /start orqali yangi test tanlash mumkin.")
        return
    if action == "finishing":
        await message.answer("Quiz hozir yakunlanmoqda.")
        return
    if action == "paused_admin_only":
        await message.answer("Quiz pauzada. Uni faqat guruh admini /stop bilan yakunlay oladi.")
        return
    if action == "vote_exists":
        await message.answer("To'xtatish uchun ovoz berish allaqachon ochilgan. Yuqoridagi tugmani bosing.")
        return
    if action == "stop_now" and session_id is not None:
        await message.answer("👑 Guruh admini quizni darhol to'xtatdi.")
        await send_group_quiz_results(message.bot, session_id, stopped_early=True)
        return

    if action != "create_vote" or session_id is None:
        return
    vote_message = await message.answer(
        "🛑 <b>QUIZNI TO'XTATISH UCHUN OVOZ</b>\n\n"
        f"📘 Test: <b>{html.escape(title)}</b>\n"
        f"👥 Kerakli ovoz: <b>{required} ta</b>\n"
        f"⏳ Vaqt: <b>{format_vote_window(vote_seconds)}</b>\n\n"
        "Yetarli ovoz yig'ilmasa quiz davom etadi.",
        reply_markup=group_vote_keyboard(session_id, "stop", 0, required),
    )
    with SessionLocal() as db:
        session = db.scalar(select(GroupQuizSession).where(GroupQuizSession.id == session_id, GroupQuizSession.status == "active"))
        if session:
            session.stop_vote_message_id = vote_message.message_id
            db.commit()
    spawn_background(expire_stop_vote(message.bot, session_id, vote_seconds))


@router.callback_query(F.data.startswith("gquiz:vote_stop:"))
async def group_quiz_stop_vote(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message or not is_group_chat(callback.message):
        await safe_callback_answer(callback, "Bu ovoz guruh uchun", show_alert=True)
        return
    try:
        session_id = int(callback.data.rsplit(":", 1)[1])
    except (TypeError, ValueError):
        await safe_callback_answer(callback, "Ovoz ma'lumoti noto'g'ri", show_alert=True)
        return
    should_stop = False
    outcome = "accepted"
    count = 0
    required = 0
    with SessionLocal() as db:
        session = db.scalar(select(GroupQuizSession).where(GroupQuizSession.id == session_id).with_for_update())
        deadline = normalized_utc(session.stop_vote_deadline) if session else None
        if not session or session.chat_id != callback.message.chat.id or session.status not in {"active", "paused"} or not deadline or deadline <= utcnow():
            outcome = "expired"
        else:
            try:
                db.add(
                    GroupQuizVote(
                        session_id=session.id,
                        vote_type="stop",
                        user_tg_id=callback.from_user.id,
                        username=callback.from_user.username,
                        full_name=callback.from_user.full_name,
                    )
                )
                db.flush()
            except IntegrityError:
                db.rollback()
                outcome = "duplicate"
            else:
                count = db.scalar(select(func.count(GroupQuizVote.id)).where(GroupQuizVote.session_id == session.id, GroupQuizVote.vote_type == "stop")) or 0
                required = session.stop_vote_required
                if count >= required:
                    session.status = "stopping"
                    session.finished_at = utcnow()
                    should_stop = True
                db.commit()

    if outcome == "expired":
        await safe_callback_answer(callback, "Ovoz berish vaqti tugagan", show_alert=True)
        return
    if outcome == "duplicate":
        await safe_callback_answer(callback, "Siz avval ovoz bergansiz")
        return
    if should_stop:
        await safe_callback_answer(callback, "Quiz to'xtatiladi")
        try:
            await callback.message.edit_text("🛑 <b>Yetarli ovoz yig'ildi.</b>\n\nQuiz to'xtatildi, natijalar hisoblanmoqda... 🏆")
        except Exception:  # noqa: BLE001
            pass
        await send_group_quiz_results(callback.bot, session_id, stopped_early=True)
    else:
        await safe_callback_answer(callback, f"Ovozingiz qabul qilindi: {count}/{required}")
        try:
            await callback.message.edit_reply_markup(reply_markup=group_vote_keyboard(session_id, "stop", count, required))
        except Exception:  # noqa: BLE001
            pass


@router.callback_query(F.data.startswith("gquiz:pause:"))
async def group_quiz_pause_toggle(callback: CallbackQuery) -> None:
    if not callback.message or not callback.from_user or not is_group_chat(callback.message):
        await safe_callback_answer(callback, "Bu amal faqat guruhda ishlaydi", show_alert=True)
        return
    if not await user_can_manage_group_quiz(callback.message, callback.from_user.id):
        await safe_callback_answer(callback, "Faqat guruh admini boshqara oladi", show_alert=True)
        return
    try:
        session_id = int(callback.data.rsplit(":", 1)[1])
    except (TypeError, ValueError):
        await safe_callback_answer(callback, "Quiz ma'lumoti noto'g'ri", show_alert=True)
        return
    outcome = "missing"
    resume_question = False
    with SessionLocal() as db:
        session = db.scalar(
            select(GroupQuizSession)
            .where(GroupQuizSession.id == session_id, GroupQuizSession.chat_id == callback.message.chat.id)
            .with_for_update()
        )
        if session and session.status == "paused":
            session.status = "active"
            session.pause_requested = False
            session.last_error = None
            db.commit()
            outcome = "resumed"
            resume_question = True
        elif session and session.status == "active":
            if session.pause_requested:
                session.pause_requested = False
                outcome = "cancelled_request"
                db.commit()
            else:
                current = db.scalar(
                    select(GroupQuizQuestion).where(
                        GroupQuizQuestion.session_id == session.id,
                        GroupQuizQuestion.order_index == session.current_index + 1,
                    )
                )
                if current and current.message_id:
                    session.pause_requested = True
                    outcome = "requested"
                else:
                    session.status = "paused"
                    outcome = "paused"
                db.commit()
    if outcome == "missing":
        await safe_callback_answer(callback, "Faol quiz topilmadi", show_alert=True)
        return
    if resume_question:
        spawn_background(send_group_quiz_question(callback.bot, session_id))
    try:
        await update_group_quiz_status(callback.bot, session_id)
    except Exception:  # noqa: BLE001
        logger.info("Pauza holati xabarga yozilmadi", exc_info=True)
    messages = {
        "resumed": "Quiz davom ettirildi",
        "requested": "Joriy savoldan keyin pauza qilinadi",
        "paused": "Quiz pauza qilindi",
        "cancelled_request": "Pauza so‘rovi bekor qilindi",
    }
    await safe_callback_answer(callback, messages[outcome])


@router.callback_query(F.data.startswith("gquiz:status:"))
async def group_quiz_status_refresh(callback: CallbackQuery) -> None:
    if not callback.message:
        await safe_callback_answer(callback, "Quiz topilmadi", show_alert=True)
        return
    try:
        session_id = int(callback.data.rsplit(":", 1)[1])
    except (TypeError, ValueError):
        await safe_callback_answer(callback, "Quiz ma'lumoti noto'g'ri", show_alert=True)
        return
    retry_question = False
    with SessionLocal() as db:
        session = db.scalar(
            select(GroupQuizSession)
            .where(GroupQuizSession.id == session_id)
            .with_for_update()
        )
        if session and session.status == "active":
            question = db.scalar(
                select(GroupQuizQuestion).where(
                    GroupQuizQuestion.session_id == session.id,
                    GroupQuizQuestion.order_index == session.current_index + 1,
                )
            )
            if question and not question.message_id and question.last_error not in {None, "sending"}:
                question.delivery_attempts = 0
                question.last_error = None
                session.last_error = None
                db.commit()
                retry_question = True
    await update_group_quiz_status(callback.bot, session_id)
    if retry_question:
        spawn_background(send_group_quiz_question(callback.bot, session_id))
        await safe_callback_answer(callback, "Savol qayta yuborilmoqda")
        return
    await safe_callback_answer(callback, "Holat yangilandi")


@router.callback_query(F.data.startswith("gquiz:admin_stop:"))
async def group_quiz_admin_stop(callback: CallbackQuery) -> None:
    if not callback.message or not callback.from_user or not is_group_chat(callback.message):
        await safe_callback_answer(callback, "Bu amal faqat guruhda ishlaydi", show_alert=True)
        return
    if not await user_can_manage_group_quiz(callback.message, callback.from_user.id):
        await safe_callback_answer(callback, "Faqat guruh admini to'xtata oladi", show_alert=True)
        return
    try:
        session_id = int(callback.data.rsplit(":", 1)[1])
    except (TypeError, ValueError):
        await safe_callback_answer(callback, "Quiz ma'lumoti noto'g'ri", show_alert=True)
        return
    action = "missing"
    with SessionLocal() as db:
        session = db.scalar(
            select(GroupQuizSession)
            .where(GroupQuizSession.id == session_id, GroupQuizSession.chat_id == callback.message.chat.id)
            .with_for_update()
        )
        if session and session.status in {"pending_start", "starting"}:
            db.delete(session)
            db.commit()
            action = "cancelled"
        elif session and session.status in {"active", "paused", "stopping"}:
            session.status = "stopping"
            session.finished_at = session.finished_at or utcnow()
            db.commit()
            action = "finish"
    if action == "missing":
        await safe_callback_answer(callback, "Aktiv quiz topilmadi", show_alert=True)
        return
    if action == "cancelled":
        await safe_callback_answer(callback, "Test boshlanishi bekor qilindi")
        try:
            await callback.message.edit_text("👑 <b>Admin test boshlanishini bekor qildi.</b>")
        except Exception:  # noqa: BLE001
            pass
        return
    await safe_callback_answer(callback, "Quiz to'xtatilmoqda")
    await send_group_quiz_results(callback.bot, session_id, stopped_early=True)


@router.poll_answer()
async def group_quiz_poll_answer(poll_answer: PollAnswer) -> None:
    if not poll_answer.option_ids:
        return
    stored = await asyncio.to_thread(store_group_quiz_poll_answer, poll_answer)
    if not stored:
        spawn_background(retry_group_quiz_poll_answer(poll_answer))


def store_group_quiz_poll_answer(poll_answer: PollAnswer) -> bool:
    selected_option = int(poll_answer.option_ids[0])
    user = poll_answer.user
    if not user:
        # Kanal/guruh nomidan anonim berilgan ovozda shaxsiy Telegram ID yo'q;
        # uni reytingga xavfsiz bog'lab bo'lmaydi, lekin update qayta aylanmaydi.
        logger.info("Anonim poll javobi reytingga qo'shilmadi: poll_id=%s", poll_answer.poll_id)
        return True
    with SessionLocal() as db:
        quiz_question = db.scalar(
            select(GroupQuizQuestion)
            .options(selectinload(GroupQuizQuestion.session))
            .where(GroupQuizQuestion.poll_id == poll_answer.poll_id)
        )
        if not quiz_question:
            return False
        if quiz_question.session.status != "active":
            return True
        existing = db.scalar(
            select(GroupQuizAnswer).where(
                GroupQuizAnswer.session_id == quiz_question.session_id,
                GroupQuizAnswer.quiz_question_id == quiz_question.id,
                GroupQuizAnswer.user_tg_id == user.id,
            )
        )
        is_correct_answer = selected_option == quiz_question.correct_option_id
        if existing:
            return True
        db.add(
            GroupQuizAnswer(
                session_id=quiz_question.session_id,
                quiz_question_id=quiz_question.id,
                user_tg_id=user.id,
                username=user.username,
                full_name=user.full_name,
                option_id=selected_option,
                is_correct=is_correct_answer,
            )
        )
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            return True
    return True


async def retry_group_quiz_poll_answer(poll_answer: PollAnswer) -> None:
    for attempt in range(1, 6):
        await asyncio.sleep(attempt)
        if await asyncio.to_thread(store_group_quiz_poll_answer, poll_answer):
            return
    logger.warning("Telegram poll javobi savol bilan bog'lanmadi: poll_id=%s", poll_answer.poll_id)


@router.message(F.text.startswith("/"), F.chat.type.in_(GROUP_CHAT_TYPES))
async def unknown_group_command(message: Message) -> None:
    logger.warning(
        "Guruh komandasi mos kelmadi: chat_id=%s text=%r resolved_username=%r confirmed=%s",
        message.chat.id,
        message.text,
        resolved_bot_username,
        bot_username_confirmed,
    )


@router.message(F.text)
async def unknown_text(message: Message) -> None:
    if is_group_chat(message):
        return
    await set_user_menu_button(message)
    if message.from_user and get_user_by_tg(message.from_user.id):
        await message.answer("Tugmalardan birini tanlang.", reply_markup=main_menu(is_admin(message.from_user.id), message.from_user.id))
        return
    await message.answer("Avval /start ni bosing va ro'yxatdan o'ting.")


async def recover_group_quizzes(bot_obj: Bot) -> None:
    recovery_actions: list[tuple[str, int, int, int]] = []
    cancelled_start_chats: list[int] = []
    expired_active_chats: list[int] = []
    now = utcnow()
    with SessionLocal() as db:
        sessions = list(
            db.scalars(
                select(GroupQuizSession)
                .where(GroupQuizSession.status.in_(GROUP_QUIZ_LIVE_STATUSES))
                .order_by(GroupQuizSession.id)
            ).unique()
        )
        for session in sessions:
            if session.status == "pending_start":
                deadline = normalized_utc(session.start_vote_deadline)
                seconds = max(0, int((deadline - now).total_seconds())) if deadline else 0
                recovery_actions.append(("start_vote", session.id, seconds, 0))
            elif session.status == "starting":
                # "starting" bir necha soniyalik o'tish holati. Server qayta
                # ishga tushganda uni avtomatik davom ettirish guruhda kutilmagan
                # quiz boshlanishiga olib keladi; xavfsiz yo'l — bekor qilish.
                cancelled_start_chats.append(session.chat_id)
                db.delete(session)
            elif session.status == "stopping":
                recovery_actions.append(("finish", session.id, 0, 0))
            elif session.status == "active":
                started_at = normalized_utc(session.started_at)
                expected_lifetime_seconds = max(
                    15 * 60,
                    session.total_questions * (session.question_seconds + 10) + 10 * 60,
                )
                if started_at and (now - started_at).total_seconds() > expected_lifetime_seconds:
                    expired_active_chats.append(session.chat_id)
                    db.delete(session)
                    continue
                current = db.scalar(
                    select(GroupQuizQuestion).where(
                        GroupQuizQuestion.session_id == session.id,
                        GroupQuizQuestion.order_index == session.current_index + 1,
                    )
                )
                if not current or not current.sent_at:
                    if current and current.last_error == "sending":
                        current.last_error = None
                    recovery_actions.append(("send", session.id, 0, session.current_index))
                else:
                    deadline = normalized_utc(session.question_deadline)
                    if deadline:
                        seconds = max(0, int((deadline - now).total_seconds()))
                    else:
                        sent_at = normalized_utc(current.sent_at) or now
                        elapsed = max(0, int((now - sent_at).total_seconds()))
                        seconds = max(0, session.question_seconds - elapsed)
                    recovery_actions.append(("advance", session.id, seconds, session.current_index))
                stop_deadline = normalized_utc(session.stop_vote_deadline)
                if stop_deadline:
                    stop_seconds = max(0, int((stop_deadline - now).total_seconds()))
                    recovery_actions.append(("stop_vote", session.id, stop_seconds, 0))
            elif session.status == "paused":
                stop_deadline = normalized_utc(session.stop_vote_deadline)
                if stop_deadline:
                    stop_seconds = max(0, int((stop_deadline - now).total_seconds()))
                    recovery_actions.append(("stop_vote", session.id, stop_seconds, 0))
        if cancelled_start_chats or expired_active_chats or recovery_actions:
            db.commit()

    for action, session_id, seconds, expected_index in recovery_actions:
        if action == "start_vote":
            spawn_background(expire_start_vote(bot_obj, session_id, seconds))
        elif action == "finish":
            spawn_background(send_group_quiz_results(bot_obj, session_id, stopped_early=True))
        elif action == "send":
            spawn_background(send_group_quiz_question(bot_obj, session_id))
        elif action == "advance":
            spawn_background(advance_group_quiz_later(bot_obj, session_id, expected_index, seconds))
        elif action == "stop_vote":
            spawn_background(expire_stop_vote(bot_obj, session_id, seconds))
    for chat_id in cancelled_start_chats:
        spawn_background(
            bot_obj.send_message(
                chat_id,
                "⚠️ Server qayta ishga tushgani uchun tugallanmagan test boshlanishi bekor qilindi. "
                f"Yangi test uchun /start@{resolved_bot_username} ni bosing.",
            )
        )
    for chat_id in expired_active_chats:
        spawn_background(
            bot_obj.send_message(
                chat_id,
                "⚠️ Oldingi guruh testi uzoq uzilish sabab xavfsiz bekor qilindi. "
                f"Yangi test uchun /start@{resolved_bot_username} ni bosing.",
            )
        )
    if cancelled_start_chats:
        logger.warning("%s ta qotib qolgan starting quiz sessiyasi bekor qilindi", len(cancelled_start_chats))
    if expired_active_chats:
        logger.warning("%s ta eskirgan active quiz sessiyasi bekor qilindi", len(expired_active_chats))
    if recovery_actions:
        logger.info("%s ta guruh quiz tiklash amali rejalashtirildi", len(recovery_actions))


async def group_quiz_watchdog(bot_obj: Bot) -> None:
    """Jarayon tirik paytda ham muddati o'tgan quizlarni davom ettiradi."""
    while True:
        await asyncio.sleep(30)
        try:
            now = utcnow()
            with SessionLocal() as db:
                overdue = list(
                    db.execute(
                        select(GroupQuizSession.id, GroupQuizSession.status, GroupQuizSession.current_index)
                        .where(
                            or_(
                                GroupQuizSession.status == "stopping",
                                (
                                    (GroupQuizSession.status == "active")
                                    & (GroupQuizSession.question_deadline.is_not(None))
                                    & (GroupQuizSession.question_deadline <= now)
                                ),
                            )
                        )
                        .where(
                            or_(
                                GroupQuizSession.status != "stopping",
                                GroupQuizSession.result_attempts < 5,
                            )
                        )
                        .limit(100)
                    ).all()
                )
            for session_id, status, current_index in overdue:
                if status == "stopping":
                    spawn_background(send_group_quiz_results(bot_obj, session_id))
                else:
                    spawn_background(advance_group_quiz_later(bot_obj, session_id, current_index, 0))
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("Guruh quiz nazorati bajarilmadi")


async def setup_bot() -> None:
    global bot, bot_username_confirmed, dp, resolved_bot_username
    if not settings.bot_token:
        logger.warning("BOT_TOKEN mavjud emas, Telegram bot ishga tushmaydi")
        return
    bot = Bot(settings.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    try:
        identity = await bot.get_me()
        if identity.username:
            resolved_bot_username = identity.username.casefold()
            bot_username_confirmed = True
    except Exception:  # noqa: BLE001
        logger.exception("Bot username aniqlanmadi, BOT_USERNAME qiymati ishlatiladi")
    if dp is None:
        dp = Dispatcher()
        dp.include_router(router)
    await recover_group_quizzes(bot)
    await recover_telegram_updates()
    spawn_background(telegram_recovery_loop())
    spawn_background(group_quiz_watchdog(bot))
    if settings.normalized_webapp_url.startswith("https://") and settings.webhook_secret:
        webhook_url = f"{settings.normalized_webapp_url}/api/telegram/webhook"
        spawn_background(configure_telegram(bot, webhook_url))
    else:
        logger.warning("HTTPS WEBAPP_URL yoki WEBHOOK_SECRET yo'q. Webhook o'rnatilmadi")


async def configure_telegram(bot_obj: Bot, webhook_url: str) -> None:
    global bot_username_confirmed, resolved_bot_username
    for attempt in range(1, 11):
        try:
            identity = await bot_obj.get_me()
            if identity.username:
                resolved_bot_username = identity.username.casefold()
                bot_username_confirmed = True
            await publish_bot_commands(bot_obj)
            await bot_obj.set_webhook(
                webhook_url,
                secret_token=settings.webhook_secret,
                allowed_updates=TELEGRAM_ALLOWED_UPDATES,
                drop_pending_updates=False,
            )
            logger.info("Telegram webhook o'rnatildi: %s", webhook_url)
            return
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            delay = min(60, attempt * 5)
            logger.exception("Telegram sozlamasi bajarilmadi. %s soniyadan keyin qayta uriniladi", delay)
            await asyncio.sleep(delay)
    logger.error("Telegram webhook 10 urinishdan keyin ham o'rnatilmadi")


async def shutdown_bot() -> None:
    global bot
    for task in list(background_tasks):
        task.cancel()
    if background_tasks:
        await asyncio.gather(*background_tasks, return_exceptions=True)
    if bot:
        await bot.session.close()
        bot = None


async def process_update(update_data: dict) -> None:
    if not bot or not dp:
        raise RuntimeError("Bot sozlanmagan")
    message_data = update_data.get("message") or {}
    chat_data = message_data.get("chat") or {}
    text_value = message_data.get("text")
    if chat_data.get("type") in GROUP_CHAT_TYPES and isinstance(text_value, str) and text_value.startswith("/"):
        logger.info("Guruh komandasi qabul qilindi: chat_id=%s text=%r", chat_data.get("id"), text_value)
    update = Update.model_validate(update_data, context={"bot": bot})
    await dp.feed_update(bot, update)
