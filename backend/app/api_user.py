from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from .database import get_db
from .deps import enforce_rate_limit, get_current_user
from .models import Attempt, AttemptQuestion, ErrorReport, Question, Test, TestAttemptStat, User
from .schemas import AnswerSubmit, AttemptCreate, ClassificationSubmit, QuestionReportInput
from .services import (
    auto_finish_if_expired,
    create_attempt,
    create_mistake_attempt,
    finish_attempt_by_id,
    get_attempt,
    serialize_attempt,
    serialize_attempt_summary,
    serialize_test,
    submit_answer_by_id,
    submit_classification_by_id,
    user_stats,
)

router = APIRouter(prefix="/api", tags=["user"], dependencies=[Depends(enforce_rate_limit)])


@router.get("/me")
def me(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    return {
        "id": user.id,
        "telegram_id": user.telegram_id,
        "full_name": user.full_name,
        "username": user.username,
        "registered_at": user.registered_at.isoformat(),
        "stats": user_stats(db, user),
    }


@router.get("/tests")
def list_tests(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> list[dict]:  # noqa: ARG001
    tests = list(
        db.scalars(
            select(Test)
            .options(selectinload(Test.rules))
            .where(Test.is_active.is_(True))
            .order_by(Test.created_at.desc())
        ).unique()
    )
    return [serialize_test(test, include_rules=False) for test in tests]


@router.get("/attempts/active")
def active_attempt(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> dict | None:
    attempt = db.scalar(
        select(Attempt)
        .options(selectinload(Attempt.test))
        .where(Attempt.user_id == user.id, Attempt.finished_at.is_(None))
        .order_by(Attempt.started_at.desc())
    )
    if not attempt:
        return None
    auto_finish_if_expired(db, attempt)
    if attempt.finished_at:
        return None
    answered_count = db.scalar(
        select(func.count(AttemptQuestion.id)).where(
            AttemptQuestion.attempt_id == attempt.id,
            AttemptQuestion.selected_answer_id.is_not(None),
        )
    ) or 0
    return serialize_attempt_summary(attempt, int(answered_count))


@router.get("/attempts/history")
def attempt_history(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> list[dict]:
    rows = list(
        db.scalars(
            select(TestAttemptStat)
            .where(TestAttemptStat.user_id == user.id)
            .order_by(TestAttemptStat.finished_at.desc())
            .limit(20)
        )
    )
    return [
        {
            "id": row.id,
            "test_name": row.test_name_snapshot,
            "finished_at": row.finished_at.isoformat(),
            "total_questions": row.total_questions,
            "correct_count": row.correct_count,
            "percentage": row.percentage,
            "spent_seconds": row.spent_seconds,
        }
        for row in rows
    ]


@router.post("/attempts", status_code=201)
def start_attempt(payload: AttemptCreate, user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    test = db.scalar(
        select(Test)
        .options(selectinload(Test.rules))
        .where(Test.id == payload.test_id, Test.is_active.is_(True))
    )
    if not test:
        raise HTTPException(status_code=404, detail="Faol test topilmadi")
    attempt = create_attempt(db, user, test, payload.question_count, payload.feedback_mode)
    return serialize_attempt(attempt)


@router.post("/attempts/{source_attempt_id}/mistakes", status_code=201)
def retry_mistakes(
    source_attempt_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    return serialize_attempt(create_mistake_attempt(db, user, source_attempt_id))


@router.get("/attempts/{attempt_id}")
def attempt_detail(attempt_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    attempt = get_attempt(db, attempt_id, user.id)
    auto_finish_if_expired(db, attempt)
    return serialize_attempt(attempt)


@router.post("/attempts/{attempt_id}/answer")
def answer_question(
    attempt_id: int,
    payload: AnswerSubmit,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    return submit_answer_by_id(db, attempt_id, user.id, payload.question_id, payload.answer_id)


@router.post("/attempts/{attempt_id}/classification")
def classify_question(
    attempt_id: int,
    payload: ClassificationSubmit,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    return submit_classification_by_id(db, attempt_id, user, payload.question_id, payload.appeared)


@router.post("/questions/{question_id}/reports", status_code=201)
def report_question(
    question_id: int,
    payload: QuestionReportInput,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    question = db.scalar(
        select(Question)
        .options(selectinload(Question.answers), selectinload(Question.source))
        .where(Question.id == question_id)
    )
    if not question:
        raise HTTPException(status_code=404, detail="Savol topilmadi")

    if payload.attempt_id:
        attempt_question = db.scalar(
            select(AttemptQuestion)
            .join(Attempt, Attempt.id == AttemptQuestion.attempt_id)
            .where(
                Attempt.id == payload.attempt_id,
                Attempt.user_id == user.id,
                AttemptQuestion.question_id == question.id,
            )
        )
        if not attempt_question:
            raise HTTPException(status_code=403, detail="Bu savol ushbu foydalanuvchi testiga tegishli emas")

    report = ErrorReport(
        user_id=user.id,
        question_id=question.id,
        attempt_id=payload.attempt_id,
        message_text=payload.message.strip(),
        question_text_snapshot=question.question_text,
        source_name_snapshot=question.source.name if question.source else None,
        answers_snapshot=[
            {"id": answer.id, "text": answer.answer_text, "correct": answer.is_correct, "position": answer.position}
            for answer in question.answers
        ],
    )
    db.add(report)
    db.commit()
    db.refresh(report)
    return {"id": report.id, "status": report.status}


@router.post("/attempts/{attempt_id}/finish")
def finish(attempt_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    return finish_attempt_by_id(db, attempt_id, user.id)
