from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy import JSON, BigInteger, Boolean, Date, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True, nullable=False)
    full_name: Mapped[str] = mapped_column(String(255), nullable=False)
    phone: Mapped[str] = mapped_column(String(32), nullable=False)
    username: Mapped[str | None] = mapped_column(String(64))
    registered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True, nullable=False)
    last_active_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    is_blocked: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    attempts: Mapped[list[Attempt]] = relationship(back_populates="user")
    reports: Mapped[list[ErrorReport]] = relationship(back_populates="user")


class Admin(Base):
    __tablename__ = "admins"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(80), unique=True, index=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class Source(Base):
    __tablename__ = "sources"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    questions: Mapped[list[Question]] = relationship(back_populates="source", cascade="all, delete-orphan")
    rules: Mapped[list[TestRule]] = relationship(back_populates="source")


class Question(Base):
    __tablename__ = "source_questions"

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id", ondelete="CASCADE"), index=True, nullable=False)
    question_text: Mapped[str] = mapped_column(Text, nullable=False)
    normalized_key: Mapped[str | None] = mapped_column(String(64), index=True)
    question_type: Mapped[str] = mapped_column(String(40), default="multiple_choice", nullable=False)
    topic: Mapped[str | None] = mapped_column(String(255), index=True)
    difficulty: Mapped[str] = mapped_column(String(20), default="medium", index=True, nullable=False)
    explanation: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)

    source: Mapped[Source] = relationship(back_populates="questions")
    answers: Mapped[list[Answer]] = relationship(
        back_populates="question",
        cascade="all, delete-orphan",
        order_by="Answer.position",
    )

    __table_args__ = (
        Index("idx_question_source_text", "source_id", "question_text"),
        Index("idx_question_source_normalized", "source_id", "normalized_key"),
        Index("idx_question_source_topic", "source_id", "topic"),
        Index("idx_question_source_difficulty", "source_id", "difficulty"),
    )


class Answer(Base):
    __tablename__ = "source_answers"

    id: Mapped[int] = mapped_column(primary_key=True)
    question_id: Mapped[int] = mapped_column(ForeignKey("source_questions.id", ondelete="CASCADE"), index=True, nullable=False)
    answer_text: Mapped[str] = mapped_column(Text, nullable=False)
    is_correct: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    position: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    question: Mapped[Question] = relationship(back_populates="answers")


class Test(Base):
    __tablename__ = "tests"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    test_mode: Mapped[str] = mapped_column(String(30), default="exam", index=True, nullable=False)
    time_limit_minutes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    group_question_seconds: Mapped[int] = mapped_column(Integer, default=30, nullable=False)
    group_start_vote_count: Mapped[int] = mapped_column(Integer, default=10, nullable=False)
    group_start_vote_seconds: Mapped[int] = mapped_column(Integer, default=120, nullable=False)
    group_stop_vote_count: Mapped[int] = mapped_column(Integer, default=10, nullable=False)
    group_stop_vote_seconds: Mapped[int] = mapped_column(Integer, default=60, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)

    rules: Mapped[list[TestRule]] = relationship(back_populates="test", cascade="all, delete-orphan")
    attempts: Mapped[list[Attempt]] = relationship(back_populates="test")
    group_quiz_sessions: Mapped[list[GroupQuizSession]] = relationship(back_populates="test")


class TestRule(Base):
    __tablename__ = "test_rules"

    id: Mapped[int] = mapped_column(primary_key=True)
    test_id: Mapped[int] = mapped_column(ForeignKey("tests.id", ondelete="CASCADE"), index=True, nullable=False)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id", ondelete="RESTRICT"), index=True, nullable=False)
    question_count: Mapped[int] = mapped_column(Integer, nullable=False)

    test: Mapped[Test] = relationship(back_populates="rules")
    source: Mapped[Source] = relationship(back_populates="rules")

    __table_args__ = (UniqueConstraint("test_id", "source_id", name="uq_test_rule_source"),)


class TelegramGroup(Base):
    __tablename__ = "telegram_groups"

    id: Mapped[int] = mapped_column(primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True, nullable=False)
    title: Mapped[str | None] = mapped_column(String(255))
    is_allowed: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    quiz_sessions: Mapped[list[GroupQuizSession]] = relationship(back_populates="group")


class GroupQuizSession(Base):
    __tablename__ = "group_quiz_sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    group_id: Mapped[int | None] = mapped_column(ForeignKey("telegram_groups.id", ondelete="SET NULL"), index=True)
    test_id: Mapped[int | None] = mapped_column(ForeignKey("tests.id", ondelete="SET NULL"), index=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    test_name_snapshot: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="active", index=True, nullable=False)
    current_index: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_questions: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    question_seconds: Mapped[int] = mapped_column(Integer, default=30, nullable=False)
    start_vote_required: Mapped[int] = mapped_column(Integer, default=10, nullable=False)
    start_vote_seconds: Mapped[int] = mapped_column(Integer, default=120, nullable=False)
    start_vote_deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    start_vote_message_id: Mapped[int | None] = mapped_column(BigInteger)
    stop_vote_required: Mapped[int] = mapped_column(Integer, default=10, nullable=False)
    stop_vote_seconds: Mapped[int] = mapped_column(Integer, default=60, nullable=False)
    stop_vote_deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    stop_vote_message_id: Mapped[int | None] = mapped_column(BigInteger)
    status_message_id: Mapped[int | None] = mapped_column(BigInteger)
    question_deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    pause_requested: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    started_by_tg_id: Mapped[int | None] = mapped_column(BigInteger)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    result_attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    result_message_id: Mapped[int | None] = mapped_column(BigInteger)
    result_delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)

    group: Mapped[TelegramGroup | None] = relationship(back_populates="quiz_sessions")
    test: Mapped[Test | None] = relationship(back_populates="group_quiz_sessions")
    questions: Mapped[list[GroupQuizQuestion]] = relationship(
        back_populates="session",
        cascade="all, delete-orphan",
        order_by="GroupQuizQuestion.order_index",
    )
    answers: Mapped[list[GroupQuizAnswer]] = relationship(back_populates="session", cascade="all, delete-orphan")
    votes: Mapped[list[GroupQuizVote]] = relationship(back_populates="session", cascade="all, delete-orphan")

    __table_args__ = (Index("idx_group_quiz_chat_status", "chat_id", "status"),)


class GroupQuizQuestion(Base):
    __tablename__ = "group_quiz_questions"

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("group_quiz_sessions.id", ondelete="CASCADE"), index=True, nullable=False)
    question_id: Mapped[int | None] = mapped_column(ForeignKey("source_questions.id", ondelete="SET NULL"), index=True)
    order_index: Mapped[int] = mapped_column(Integer, nullable=False)
    question_text_snapshot: Mapped[str] = mapped_column(Text, nullable=False)
    answers_snapshot: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False)
    correct_option_id: Mapped[int] = mapped_column(Integer, nullable=False)
    poll_id: Mapped[str | None] = mapped_column(String(128), unique=True, index=True)
    message_id: Mapped[int | None] = mapped_column(BigInteger)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delivery_attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text)

    session: Mapped[GroupQuizSession] = relationship(back_populates="questions")
    answers: Mapped[list[GroupQuizAnswer]] = relationship(back_populates="quiz_question", cascade="all, delete-orphan")

    __table_args__ = (UniqueConstraint("session_id", "order_index", name="uq_group_quiz_order"),)


class GroupQuizAnswer(Base):
    __tablename__ = "group_quiz_answers"

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("group_quiz_sessions.id", ondelete="CASCADE"), index=True, nullable=False)
    quiz_question_id: Mapped[int] = mapped_column(ForeignKey("group_quiz_questions.id", ondelete="CASCADE"), index=True, nullable=False)
    user_tg_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    username: Mapped[str | None] = mapped_column(String(64))
    full_name: Mapped[str | None] = mapped_column(String(255))
    option_id: Mapped[int] = mapped_column(Integer, nullable=False)
    is_correct: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    answered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    session: Mapped[GroupQuizSession] = relationship(back_populates="answers")
    quiz_question: Mapped[GroupQuizQuestion] = relationship(back_populates="answers")

    __table_args__ = (UniqueConstraint("session_id", "quiz_question_id", "user_tg_id", name="uq_group_quiz_user_answer"),)


class GroupQuizVote(Base):
    __tablename__ = "group_quiz_votes"

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("group_quiz_sessions.id", ondelete="CASCADE"), index=True, nullable=False)
    vote_type: Mapped[str] = mapped_column(String(12), index=True, nullable=False)
    user_tg_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    username: Mapped[str | None] = mapped_column(String(64))
    full_name: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    session: Mapped[GroupQuizSession] = relationship(back_populates="votes")

    __table_args__ = (UniqueConstraint("session_id", "vote_type", "user_tg_id", name="uq_group_quiz_vote"),)


class Attempt(Base):
    __tablename__ = "attempts"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    test_id: Mapped[int] = mapped_column(ForeignKey("tests.id", ondelete="RESTRICT"), index=True, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    total_questions: Mapped[int] = mapped_column(Integer, nullable=False)
    correct_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    feedback_mode: Mapped[str] = mapped_column(String(20), default="practice", nullable=False)

    user: Mapped[User] = relationship(back_populates="attempts")
    test: Mapped[Test] = relationship(back_populates="attempts")
    questions: Mapped[list[AttemptQuestion]] = relationship(
        back_populates="attempt",
        cascade="all, delete-orphan",
        order_by="AttemptQuestion.order_index",
    )


class AttemptQuestion(Base):
    __tablename__ = "attempt_questions"

    id: Mapped[int] = mapped_column(primary_key=True)
    attempt_id: Mapped[int] = mapped_column(ForeignKey("attempts.id", ondelete="CASCADE"), index=True, nullable=False)
    question_id: Mapped[int | None] = mapped_column(ForeignKey("source_questions.id", ondelete="SET NULL"), index=True)
    order_index: Mapped[int] = mapped_column(Integer, nullable=False)
    question_text_snapshot: Mapped[str] = mapped_column(Text, nullable=False)
    explanation_snapshot: Mapped[str | None] = mapped_column(Text)
    answers_snapshot: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False)
    selected_answer_id: Mapped[int | None] = mapped_column(Integer)
    is_correct: Mapped[bool | None] = mapped_column(Boolean)

    attempt: Mapped[Attempt] = relationship(back_populates="questions")

    __table_args__ = (UniqueConstraint("attempt_id", "order_index", name="uq_attempt_order"),)


class TestAttemptStat(Base):
    __tablename__ = "test_attempt_stats"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True)
    test_id: Mapped[int | None] = mapped_column(ForeignKey("tests.id", ondelete="SET NULL"), index=True)
    test_name_snapshot: Mapped[str] = mapped_column(String(255), nullable=False)
    finished_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True, nullable=False)
    total_questions: Mapped[int] = mapped_column(Integer, nullable=False)
    correct_count: Mapped[int] = mapped_column(Integer, nullable=False)
    percentage: Mapped[int] = mapped_column(Integer, nullable=False)
    spent_seconds: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    __table_args__ = (Index("idx_attempt_stat_user_finished", "user_id", "finished_at"),)


class TelegramUpdateReceipt(Base):
    __tablename__ = "telegram_update_receipts"

    update_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (Index("idx_telegram_update_status_updated", "status", "updated_at"),)


class ImportChunkReceipt(Base):
    __tablename__ = "import_chunk_receipts"

    id: Mapped[int] = mapped_column(primary_key=True)
    operation_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    added: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    skipped: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True, nullable=False)

    __table_args__ = (UniqueConstraint("operation_id", "chunk_index", name="uq_import_operation_chunk"),)


class DailyTestStat(Base):
    __tablename__ = "daily_test_stats"

    id: Mapped[int] = mapped_column(primary_key=True)
    stat_date: Mapped[date] = mapped_column(Date, index=True, nullable=False)
    test_key: Mapped[str] = mapped_column(String(280), nullable=False)
    test_id: Mapped[int | None] = mapped_column(ForeignKey("tests.id", ondelete="SET NULL"), index=True)
    test_name_snapshot: Mapped[str] = mapped_column(String(255), nullable=False)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_questions: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_correct: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_percentage: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_spent_seconds: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    __table_args__ = (UniqueConstraint("stat_date", "test_key", name="uq_daily_test_stat"),)


class AttemptResultCache(Base):
    __tablename__ = "attempt_result_cache"

    attempt_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    result: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)


class QuestionClassificationVote(Base):
    __tablename__ = "question_classification_votes"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    question_id: Mapped[int] = mapped_column(ForeignKey("source_questions.id", ondelete="CASCADE"), index=True, nullable=False)
    test_id: Mapped[int | None] = mapped_column(ForeignKey("tests.id", ondelete="SET NULL"), index=True)
    vote: Mapped[str] = mapped_column(String(20), index=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("user_id", "question_id", name="uq_classification_user_question"),
        Index("idx_classification_question_vote", "question_id", "vote"),
    )


class ErrorReport(Base):
    __tablename__ = "error_reports"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    question_id: Mapped[int | None] = mapped_column(ForeignKey("source_questions.id", ondelete="SET NULL"), index=True)
    attempt_id: Mapped[int | None] = mapped_column(ForeignKey("attempts.id", ondelete="SET NULL"), index=True)
    message_text: Mapped[str | None] = mapped_column(Text)
    question_text_snapshot: Mapped[str | None] = mapped_column(Text)
    source_name_snapshot: Mapped[str | None] = mapped_column(String(255))
    answers_snapshot: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON)
    telegram_msg_id: Mapped[int | None] = mapped_column(BigInteger)
    admin_msg_ids: Mapped[list[int]] = mapped_column(JSON, default=list, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="open", index=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    fixed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fixed_by: Mapped[int | None] = mapped_column(BigInteger)

    user: Mapped[User] = relationship(back_populates="reports")


class Broadcast(Base):
    __tablename__ = "broadcasts"

    id: Mapped[int] = mapped_column(primary_key=True)
    admin_tg_id: Mapped[int | None] = mapped_column(BigInteger)
    content_type: Mapped[str | None] = mapped_column(String(40))
    sent_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    failed_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
