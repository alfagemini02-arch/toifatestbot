from __future__ import annotations

from collections import defaultdict
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload
from starlette.concurrency import run_in_threadpool

from .config import get_settings
from .database import SessionLocal, engine, get_db
from .deps import get_current_admin
from .importers import ParsedQuestion, parse_uploaded_file
from .models import (
    Answer,
    Attempt,
    DailyTestStat,
    ErrorReport,
    GroupQuizSession,
    ImportChunkReceipt,
    Question,
    Source,
    TelegramGroup,
    TelegramUpdateReceipt,
    Test,
    TestAttemptStat,
    TestRule,
    utcnow,
)
from .schemas import (
    ImportCommitRequest,
    QuestionBulkDeleteRequest,
    QuestionInput,
    QuestionMoveRequest,
    ReportStatusUpdate,
    SourceCreate,
    SourceUpdate,
    TelegramGroupInput,
    TestInput,
)
from .services import admin_dashboard_stats, normalize_question_key, serialize_question, serialize_test

router = APIRouter(prefix="/api/admin", tags=["admin"], dependencies=[Depends(get_current_admin)])
settings = get_settings()


def _source_or_404(db: Session, source_id: int) -> Source:
    source = db.scalar(select(Source).where(Source.id == source_id))
    if not source:
        raise HTTPException(status_code=404, detail="Manba topilmadi")
    return source


def _question_or_404(db: Session, question_id: int) -> Question:
    question = db.scalar(
        select(Question)
        .options(selectinload(Question.answers), selectinload(Question.source))
        .where(Question.id == question_id)
    )
    if not question:
        raise HTTPException(status_code=404, detail="Savol topilmadi")
    return question


def _test_or_404(db: Session, test_id: int) -> Test:
    test = db.scalar(
        select(Test)
        .options(
            selectinload(Test.rules).selectinload(TestRule.source)
        )
        .where(Test.id == test_id)
    )
    if not test:
        raise HTTPException(status_code=404, detail="Test topilmadi")
    return test


def _question_counts(db: Session, source_ids: list[int] | None = None) -> dict[int, int]:
    query = select(Question.source_id, func.count(Question.id)).group_by(Question.source_id)
    if source_ids is not None:
        query = query.where(Question.source_id.in_(source_ids))
    return {
        source_id: int(count)
        for source_id, count in db.execute(query).all()
    }


def _report_or_404(db: Session, report_id: int) -> ErrorReport:
    report = db.scalar(select(ErrorReport).options(selectinload(ErrorReport.user)).where(ErrorReport.id == report_id))
    if not report:
        raise HTTPException(status_code=404, detail="Xatolik xabari topilmadi")
    return report


def _serialize_report(db: Session, report: ErrorReport, question_map: dict[int, Question] | None = None) -> dict:
    question_payload = None
    if report.question_id:
        question = question_map.get(report.question_id) if question_map is not None else db.scalar(
            select(Question)
            .options(selectinload(Question.answers), selectinload(Question.source))
            .where(Question.id == report.question_id)
        )
        if question:
            question_payload = serialize_question(question)
    return {
        "id": report.id,
        "status": report.status,
        "message_text": report.message_text,
        "created_at": report.created_at.isoformat(),
        "fixed_at": report.fixed_at.isoformat() if report.fixed_at else None,
        "attempt_id": report.attempt_id,
        "question_id": report.question_id,
        "question_text": question_payload["question_text"] if question_payload else report.question_text_snapshot,
        "source_name": question_payload["source_name"] if question_payload else report.source_name_snapshot,
        "answers": question_payload["answers"] if question_payload else (report.answers_snapshot or []),
        "question": question_payload,
        "user": {
            "id": report.user.id if report.user else None,
            "full_name": report.user.full_name if report.user else None,
            "telegram_id": report.user.telegram_id if report.user else None,
            "phone": report.user.phone if report.user else None,
            "username": report.user.username if report.user else None,
        },
    }


def _serialize_telegram_group(group: TelegramGroup) -> dict:
    return {
        "id": group.id,
        "chat_id": group.chat_id,
        "title": group.title,
        "is_allowed": group.is_allowed,
        "created_at": group.created_at.isoformat(),
        "updated_at": group.updated_at.isoformat(),
        "last_seen_at": group.last_seen_at.isoformat() if group.last_seen_at else None,
    }


@router.get("/stats")
def stats(db: Session = Depends(get_db)) -> dict:
    return admin_dashboard_stats(db)


@router.get("/diagnostics")
def diagnostics(db: Session = Depends(get_db)) -> dict:
    pool = engine.pool
    def pool_value(name: str) -> int | None:
        method = getattr(pool, name, None)
        return int(method()) if callable(method) else None
    update_counts = {
        status: int(count)
        for status, count in db.execute(
            select(TelegramUpdateReceipt.status, func.count(TelegramUpdateReceipt.update_id))
            .where(TelegramUpdateReceipt.status.in_(("pending", "processing", "failed")))
            .group_by(TelegramUpdateReceipt.status)
        ).all()
    }
    return {
        "database": {
            "dialect": engine.dialect.name,
            "pool_size": pool_value("size"),
            "checked_out": pool_value("checkedout"),
            "overflow": pool_value("overflow"),
        },
        "telegram_updates": {status: update_counts.get(status, 0) for status in ("pending", "processing", "failed")},
        "live_group_quizzes": int(
            db.scalar(select(func.count(GroupQuizSession.id)).where(GroupQuizSession.status.in_(("pending_start", "starting", "active", "stopping")))) or 0
        ),
        "generated_at": utcnow().isoformat(),
    }


@router.get("/telegram-groups")
def list_telegram_groups(db: Session = Depends(get_db)) -> list[dict]:
    groups = list(db.scalars(select(TelegramGroup).order_by(TelegramGroup.created_at.desc())))
    return [_serialize_telegram_group(group) for group in groups]


@router.get("/group-quizzes")
def list_group_quizzes(db: Session = Depends(get_db)) -> list[dict]:
    sessions = list(
        db.scalars(
            select(GroupQuizSession)
            .where(GroupQuizSession.status.in_(("pending_start", "starting", "active", "stopping")))
            .order_by(GroupQuizSession.started_at.desc())
        )
    )
    return [
        {
            "id": session.id,
            "chat_id": session.chat_id,
            "test_name": session.test_name_snapshot,
            "status": session.status,
            "current_question": min(session.current_index + 1, session.total_questions),
            "total_questions": session.total_questions,
            "started_at": session.started_at.isoformat(),
            "updated_at": session.updated_at.isoformat() if session.updated_at else None,
            "last_error": session.last_error,
            "result_attempts": session.result_attempts,
            "question_deadline": session.question_deadline.isoformat() if session.question_deadline else None,
            "result_message_id": session.result_message_id,
            "result_delivered_at": session.result_delivered_at.isoformat() if session.result_delivered_at else None,
        }
        for session in sessions
    ]


@router.post("/group-quizzes/{session_id}/finish")
async def finish_group_quiz(session_id: int) -> dict:
    await run_in_threadpool(lambda: _mark_group_quiz_stopping(session_id))
    from . import bot as bot_module

    if not bot_module.bot:
        raise HTTPException(status_code=503, detail="Telegram bot ulanmagan")
    await bot_module.send_group_quiz_results(bot_module.bot, session_id, stopped_early=True)
    return {"finished": True}


def _mark_group_quiz_stopping(session_id: int) -> None:
    with SessionLocal() as db:
        session = db.scalar(select(GroupQuizSession).where(GroupQuizSession.id == session_id).with_for_update())
        if not session:
            raise HTTPException(status_code=404, detail="Guruh quizi topilmadi")
        session.status = "stopping"
        session.finished_at = session.finished_at or utcnow()
        db.commit()


@router.post("/telegram-groups", status_code=201)
def create_telegram_group(payload: TelegramGroupInput, db: Session = Depends(get_db)) -> dict:
    group = TelegramGroup(
        chat_id=payload.chat_id,
        title=payload.title.strip() if payload.title else None,
        is_allowed=payload.is_allowed,
    )
    db.add(group)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Bu guruh ID avval qo'shilgan") from exc
    db.refresh(group)
    return _serialize_telegram_group(group)


@router.put("/telegram-groups/{group_id}")
def update_telegram_group(group_id: int, payload: TelegramGroupInput, db: Session = Depends(get_db)) -> dict:
    group = db.scalar(select(TelegramGroup).where(TelegramGroup.id == group_id))
    if not group:
        raise HTTPException(status_code=404, detail="Guruh topilmadi")
    group.chat_id = payload.chat_id
    group.title = payload.title.strip() if payload.title else None
    group.is_allowed = payload.is_allowed
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Bu guruh ID boshqa yozuvda mavjud") from exc
    return _serialize_telegram_group(group)


@router.delete("/telegram-groups/{group_id}")
def delete_telegram_group(group_id: int, db: Session = Depends(get_db)) -> dict:
    group = db.scalar(select(TelegramGroup).where(TelegramGroup.id == group_id))
    if not group:
        raise HTTPException(status_code=404, detail="Guruh topilmadi")
    db.delete(group)
    db.commit()
    return {"deleted": True}


@router.get("/reports")
def list_reports(
    status: str = "open",
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 30,
    db: Session = Depends(get_db),
) -> dict:
    query = select(ErrorReport).options(selectinload(ErrorReport.user))
    count_query = select(func.count(ErrorReport.id))
    if status != "all":
        query = query.where(ErrorReport.status == status)
        count_query = count_query.where(ErrorReport.status == status)
    total = db.scalar(count_query) or 0
    reports = list(
        db.scalars(query.order_by(ErrorReport.created_at.desc()).offset((page - 1) * page_size).limit(page_size))
    )
    question_ids = {report.question_id for report in reports if report.question_id}
    question_map = {
        question.id: question
        for question in db.scalars(
            select(Question)
            .options(selectinload(Question.answers), selectinload(Question.source))
            .where(Question.id.in_(question_ids))
        ).unique()
    } if question_ids else {}
    return {
        "items": [_serialize_report(db, report, question_map) for report in reports],
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": max(1, (total + page_size - 1) // page_size),
    }


@router.put("/reports/{report_id}/status")
def update_report_status(report_id: int, payload: ReportStatusUpdate, db: Session = Depends(get_db)) -> dict:
    report = _report_or_404(db, report_id)
    report.status = payload.status
    report.fixed_at = utcnow() if payload.status == "fixed" else None
    db.commit()
    return _serialize_report(db, report)


@router.delete("/reports/{report_id}")
def delete_report(report_id: int, db: Session = Depends(get_db)) -> dict:
    report = _report_or_404(db, report_id)
    db.delete(report)
    db.commit()
    return {"deleted": True}


@router.get("/sources")
def list_sources(db: Session = Depends(get_db)) -> list[dict]:
    question_counts = select(Question.source_id, func.count(Question.id).label("count")).group_by(Question.source_id).subquery()
    rule_counts = select(TestRule.source_id, func.count(TestRule.id).label("count")).group_by(TestRule.source_id).subquery()
    rows = db.execute(
        select(Source, func.coalesce(question_counts.c.count, 0), func.coalesce(rule_counts.c.count, 0))
        .outerjoin(question_counts, question_counts.c.source_id == Source.id)
        .outerjoin(rule_counts, rule_counts.c.source_id == Source.id)
        .order_by(Source.name)
    ).all()
    return [
        {
            "id": source.id,
            "name": source.name,
            "created_at": source.created_at.isoformat(),
            "question_count": count,
            "used_in_tests": used,
        }
        for source, count, used in rows
    ]


@router.post("/sources", status_code=201)
def create_source(payload: SourceCreate, db: Session = Depends(get_db)) -> dict:
    clean_name = payload.name.strip()
    if db.scalar(select(Source.id).where(func.lower(Source.name) == clean_name.casefold())):
        raise HTTPException(status_code=409, detail="Bunday nomli manba mavjud")
    source = Source(name=clean_name)
    db.add(source)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Bunday nomli manba mavjud") from exc
    db.refresh(source)
    return {"id": source.id, "name": source.name}


@router.put("/sources/{source_id}")
def update_source(source_id: int, payload: SourceUpdate, db: Session = Depends(get_db)) -> dict:
    source = _source_or_404(db, source_id)
    clean_name = payload.name.strip()
    duplicate_id = db.scalar(select(Source.id).where(func.lower(Source.name) == clean_name.casefold(), Source.id != source_id))
    if duplicate_id:
        raise HTTPException(status_code=409, detail="Bunday nomli manba mavjud")
    source.name = clean_name
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Bunday nomli manba mavjud") from exc
    return {"id": source.id, "name": source.name}


@router.delete("/sources/{source_id}")
def delete_source(source_id: int, db: Session = Depends(get_db)) -> dict:
    source = _source_or_404(db, source_id)
    used = db.scalar(select(func.count(TestRule.id)).where(TestRule.source_id == source_id)) or 0
    if used:
        tests = list(
            db.scalars(
                select(Test.name).join(TestRule, TestRule.test_id == Test.id).where(TestRule.source_id == source_id)
            )
        )
        raise HTTPException(status_code=409, detail=f"Manba testlarda ishlatilmoqda: {', '.join(tests)}")
    db.delete(source)
    db.commit()
    return {"deleted": True}


@router.get("/sources/{source_id}/questions")
def source_questions(
    source_id: int,
    search: str = "",
    topic: str = "",
    difficulty: str = "",
    answer_count: str = "",
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=0, le=100)] = 20,
    db: Session = Depends(get_db),
) -> dict:
    source = _source_or_404(db, source_id)
    answer_count_subquery = select(func.count(Answer.id)).where(Answer.question_id == Question.id).correlate(Question).scalar_subquery()
    query = select(Question).options(selectinload(Question.answers), selectinload(Question.source)).where(Question.source_id == source_id)
    count_query = select(func.count(func.distinct(Question.id))).select_from(Question).outerjoin(Answer).where(Question.source_id == source_id)
    if search.strip():
        pattern = f"%{search.strip()}%"
        condition = or_(Question.question_text.ilike(pattern), Answer.answer_text.ilike(pattern))
        query = query.outerjoin(Answer).where(condition).distinct()
        count_query = count_query.where(condition)
    if topic.strip():
        query = query.where(Question.topic == topic.strip())
        count_query = count_query.where(Question.topic == topic.strip())
    if difficulty.strip():
        query = query.where(Question.difficulty == difficulty.strip())
        count_query = count_query.where(Question.difficulty == difficulty.strip())
    parsed_answer_count = int(answer_count) if answer_count.strip().isdigit() else None
    if parsed_answer_count:
        query = query.where(answer_count_subquery == parsed_answer_count)
        count_query = count_query.where(answer_count_subquery == parsed_answer_count)
    total = db.scalar(count_query) or 0
    ordered = query.order_by(Question.id.desc())
    effective_page_size = page_size or 100
    ordered = ordered.offset((page - 1) * effective_page_size).limit(effective_page_size)
    questions = list(db.scalars(ordered).unique())
    topics = [value for value in db.scalars(select(Question.topic).where(Question.source_id == source_id, Question.topic.is_not(None)).distinct().order_by(Question.topic))]
    answer_count_rows = db.execute(
        select(func.count(Answer.id).label("answer_count"))
        .select_from(Question)
        .join(Answer, Answer.question_id == Question.id)
        .where(Question.source_id == source_id)
        .group_by(Question.id)
    ).all()
    answer_counts = sorted({row[0] for row in answer_count_rows})
    return {
        "source": {"id": source.id, "name": source.name},
        "items": [serialize_question(question) for question in questions],
        "page": page,
        "page_size": effective_page_size,
        "total": total,
        "pages": max(1, (total + effective_page_size - 1) // effective_page_size),
        "filters": {"topics": topics, "difficulties": ["easy", "medium", "hard"], "answer_counts": answer_counts},
    }


@router.get("/sources/{source_id}/duplicates")
def source_duplicates(source_id: int, db: Session = Depends(get_db)) -> dict:
    source = _source_or_404(db, source_id)
    duplicate_keys = list(
        db.scalars(
            select(Question.normalized_key)
            .where(Question.source_id == source_id, Question.normalized_key.is_not(None))
            .group_by(Question.normalized_key)
            .having(func.count(Question.id) > 1)
        )
    )
    light_groups: dict[str, list[int]] = defaultdict(list)
    if duplicate_keys:
        for question_id, normalized_key in db.execute(
            select(Question.id, Question.normalized_key)
            .where(Question.source_id == source_id, Question.normalized_key.in_(duplicate_keys))
            .order_by(Question.id)
        ).all():
            if normalized_key:
                light_groups[normalized_key].append(question_id)
    duplicate_ids = [question_id for ids in light_groups.values() for question_id in ids]
    loaded = {
        question.id: question
        for question in db.scalars(
            select(Question)
            .options(selectinload(Question.answers), selectinload(Question.source))
            .where(Question.id.in_(duplicate_ids))
        ).unique()
    } if duplicate_ids else {}
    duplicate_groups = [
        {
            "key": key,
            "count": len(ids),
            "keep_id": ids[0],
            "items": [serialize_question(loaded[question_id]) for question_id in ids if question_id in loaded],
        }
        for key, ids in light_groups.items()
        if len(ids) > 1
    ]
    duplicate_groups.sort(key=lambda group: group["count"], reverse=True)
    return {
        "source": {"id": source.id, "name": source.name},
        "groups": duplicate_groups,
        "group_count": len(duplicate_groups),
        "duplicate_question_count": sum(group["count"] for group in duplicate_groups),
        "delete_candidate_count": sum(group["count"] - 1 for group in duplicate_groups),
    }


@router.post("/sources/{source_id}/duplicates/deduplicate")
def deduplicate_source(source_id: int, db: Session = Depends(get_db)) -> dict:
    _source_or_404(db, source_id)
    duplicate_keys = list(
        db.scalars(
            select(Question.normalized_key)
            .where(Question.source_id == source_id, Question.normalized_key.is_not(None))
            .group_by(Question.normalized_key)
            .having(func.count(Question.id) > 1)
        )
    )
    groups: dict[str, list[int]] = defaultdict(list)
    if duplicate_keys:
        for question_id, normalized_key in db.execute(
            select(Question.id, Question.normalized_key)
            .where(Question.source_id == source_id, Question.normalized_key.in_(duplicate_keys))
            .order_by(Question.id)
        ).all():
            if normalized_key:
                groups[normalized_key].append(question_id)
    delete_ids: list[int] = []
    for ids in groups.values():
        delete_ids.extend(ids[1:])
    if delete_ids:
        db.execute(delete(Question).where(Question.id.in_(delete_ids)))
        db.commit()
    return {"deleted": len(delete_ids), "kept": len(groups)}


@router.get("/questions/{question_id}")
def get_question(question_id: int, db: Session = Depends(get_db)) -> dict:
    return serialize_question(_question_or_404(db, question_id))


@router.post("/questions", status_code=201)
def create_question(payload: QuestionInput, db: Session = Depends(get_db)) -> dict:
    _source_or_404(db, payload.source_id)
    question = Question(
        source_id=payload.source_id,
        question_text=payload.question_text.strip(),
        normalized_key=normalize_question_key(payload.question_text),
        topic=payload.topic.strip() if payload.topic else None,
        difficulty=payload.difficulty,
        explanation=payload.explanation.strip() if payload.explanation else None,
    )
    db.add(question)
    db.flush()
    for position, answer in enumerate(payload.answers):
        db.add(Answer(question_id=question.id, answer_text=answer.text.strip(), is_correct=answer.correct, position=position))
    db.commit()
    return serialize_question(_question_or_404(db, question.id))


@router.put("/questions/{question_id}")
def update_question(question_id: int, payload: QuestionInput, db: Session = Depends(get_db)) -> dict:
    question = _question_or_404(db, question_id)
    _source_or_404(db, payload.source_id)
    question.source_id = payload.source_id
    question.question_text = payload.question_text.strip()
    question.normalized_key = normalize_question_key(payload.question_text)
    question.topic = payload.topic.strip() if payload.topic else None
    question.difficulty = payload.difficulty
    question.explanation = payload.explanation.strip() if payload.explanation else None
    db.execute(delete(Answer).where(Answer.question_id == question.id))
    for position, answer in enumerate(payload.answers):
        db.add(Answer(question_id=question.id, answer_text=answer.text.strip(), is_correct=answer.correct, position=position))
    db.commit()
    return serialize_question(_question_or_404(db, question.id))


@router.delete("/questions/{question_id}")
def delete_question(question_id: int, db: Session = Depends(get_db)) -> dict:
    question = _question_or_404(db, question_id)
    db.delete(question)
    db.commit()
    return {"deleted": True}


@router.post("/questions/bulk-delete")
def bulk_delete_questions(payload: QuestionBulkDeleteRequest, db: Session = Depends(get_db)) -> dict:
    existing_ids = set(db.scalars(select(Question.id).where(Question.id.in_(payload.question_ids))))
    missing = [question_id for question_id in payload.question_ids if question_id not in existing_ids]
    if missing:
        raise HTTPException(status_code=404, detail=f"{len(missing)} ta savol topilmadi")
    db.execute(delete(Question).where(Question.id.in_(payload.question_ids)))
    db.commit()
    return {"deleted": len(payload.question_ids)}


@router.post("/questions/move")
def move_questions(payload: QuestionMoveRequest, db: Session = Depends(get_db)) -> dict:
    target_source = _source_or_404(db, payload.target_source_id)
    questions = list(db.scalars(select(Question).where(Question.id.in_(payload.question_ids))))
    found_ids = {question.id for question in questions}
    missing = [question_id for question_id in payload.question_ids if question_id not in found_ids]
    if missing:
        raise HTTPException(status_code=404, detail=f"{len(missing)} ta savol topilmadi")

    moved = 0
    for question in questions:
        if question.source_id != target_source.id:
            question.source_id = target_source.id
            question.normalized_key = normalize_question_key(question.question_text)
            moved += 1
    db.commit()
    return {"moved": moved, "target_source": {"id": target_source.id, "name": target_source.name}}


@router.get("/search")
def global_search(
    q: Annotated[str, Query(min_length=1)],
    source_id: int | None = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 50,
    db: Session = Depends(get_db),
) -> dict:
    pattern = f"%{q.strip()}%"
    condition = or_(Question.question_text.ilike(pattern), Answer.answer_text.ilike(pattern))
    base = select(Question).options(selectinload(Question.answers), selectinload(Question.source)).outerjoin(Answer).where(condition)
    count_query = select(func.count(func.distinct(Question.id))).select_from(Question).outerjoin(Answer).where(condition)
    if source_id:
        base = base.where(Question.source_id == source_id)
        count_query = count_query.where(Question.source_id == source_id)
    total = db.scalar(count_query) or 0
    items = list(
        db.scalars(base.distinct().order_by(Question.id.desc()).offset((page - 1) * page_size).limit(page_size)).unique()
    )
    return {"items": [serialize_question(item) for item in items], "total": total, "page": page, "page_size": page_size}


def _validate_test_rules(db: Session, payload: TestInput) -> None:
    source_ids = [rule.source_id for rule in payload.rules]
    rows = db.execute(
        select(Source.id, Source.name, func.count(Question.id))
        .outerjoin(Question, Question.source_id == Source.id)
        .where(Source.id.in_(source_ids))
        .group_by(Source.id, Source.name)
    ).all()
    available_by_source = {source_id: (name, int(count)) for source_id, name, count in rows}
    missing = set(source_ids) - set(available_by_source)
    if missing:
        raise HTTPException(status_code=404, detail="Tanlangan manbalardan biri topilmadi")
    for rule in payload.rules:
        source_name, available = available_by_source[rule.source_id]
        if rule.question_count > available:
            raise HTTPException(
                status_code=422,
                detail=f"'{source_name}' manbasida {available} ta savol bor, {rule.question_count} ta so'ralgan",
            )


def _write_test_rules(db: Session, test: Test, payload: TestInput) -> None:
    db.execute(delete(TestRule).where(TestRule.test_id == test.id))
    for rule in payload.rules:
        db.add(TestRule(test_id=test.id, source_id=rule.source_id, question_count=rule.question_count))


@router.get("/tests")
def list_admin_tests(db: Session = Depends(get_db)) -> list[dict]:
    tests = list(
        db.scalars(
            select(Test)
            .options(selectinload(Test.rules).selectinload(TestRule.source))
            .order_by(Test.created_at.desc())
        ).unique()
    )
    attempt_counts = {
        test_id: int(count or 0)
        for test_id, count in db.execute(
            select(DailyTestStat.test_id, func.sum(DailyTestStat.attempt_count)).group_by(DailyTestStat.test_id)
        ).all()
        if test_id is not None
    }
    question_counts = _question_counts(db)
    return [
        {**serialize_test(test, available_counts=question_counts), "attempt_count": attempt_counts.get(test.id, 0)}
        for test in tests
    ]


@router.get("/tests/{test_id}")
def get_admin_test(test_id: int, db: Session = Depends(get_db)) -> dict:
    return serialize_test(_test_or_404(db, test_id), available_counts=_question_counts(db))


@router.post("/tests", status_code=201)
def create_test(payload: TestInput, db: Session = Depends(get_db)) -> dict:
    _validate_test_rules(db, payload)
    test = Test(
        name=payload.name.strip(),
        test_mode=payload.test_mode,
        time_limit_minutes=payload.time_limit_minutes,
        group_question_seconds=payload.group_question_seconds,
        group_start_vote_count=payload.group_start_vote_count,
        group_start_vote_seconds=payload.group_start_vote_seconds,
        group_stop_vote_count=payload.group_stop_vote_count,
        group_stop_vote_seconds=payload.group_stop_vote_seconds,
        is_active=payload.is_active,
    )
    db.add(test)
    try:
        db.flush()
        _write_test_rules(db, test, payload)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Bunday nomli test mavjud") from exc
    return serialize_test(_test_or_404(db, test.id), available_counts=_question_counts(db, [rule.source_id for rule in payload.rules]))


@router.put("/tests/{test_id}")
def update_test(test_id: int, payload: TestInput, db: Session = Depends(get_db)) -> dict:
    test = _test_or_404(db, test_id)
    _validate_test_rules(db, payload)
    test.name = payload.name.strip()
    test.test_mode = payload.test_mode
    test.time_limit_minutes = payload.time_limit_minutes
    test.group_question_seconds = payload.group_question_seconds
    test.group_start_vote_count = payload.group_start_vote_count
    test.group_start_vote_seconds = payload.group_start_vote_seconds
    test.group_stop_vote_count = payload.group_stop_vote_count
    test.group_stop_vote_seconds = payload.group_stop_vote_seconds
    test.is_active = payload.is_active
    try:
        _write_test_rules(db, test, payload)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Bunday nomli test mavjud") from exc
    db.expire(test, ["rules"])
    return serialize_test(_test_or_404(db, test.id), available_counts=_question_counts(db, [rule.source_id for rule in payload.rules]))


@router.delete("/tests/{test_id}")
def delete_test(test_id: int, db: Session = Depends(get_db)) -> dict:
    test = _test_or_404(db, test_id)
    db.execute(delete(Attempt).where(Attempt.test_id == test_id))
    db.execute(delete(TestAttemptStat).where(TestAttemptStat.test_id == test_id))
    db.delete(test)
    db.commit()
    return {"deleted": True}


@router.post("/import/parse")
async def parse_import(
    file: Annotated[UploadFile, File(...)],
    source_id: Annotated[int | None, Form()] = None,
    db_mode: Annotated[str, Form()] = "single",
) -> dict:
    filename = file.filename or ""
    suffix = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
    if suffix not in {"txt", "docx", "db", "sqlite", "sqlite3"}:
        raise HTTPException(status_code=415, detail="Faqat .txt, .docx va .db fayllar qabul qilinadi")
    content = await file.read(settings.upload_limit_bytes + 1)
    if len(content) > settings.upload_limit_bytes:
        raise HTTPException(status_code=413, detail=f"Fayl hajmi {settings.max_upload_mb} MB dan oshmasligi kerak")
    try:
        parsed = await run_in_threadpool(lambda: parse_uploaded_file(filename, content, db_mode=db_mode))
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if len(parsed) > 5_000:
        raise HTTPException(status_code=413, detail="Bitta importda eng ko‘pi 5 000 ta savol bo‘lishi mumkin")
    await run_in_threadpool(lambda: _mark_import_database_duplicates(parsed, source_id, db_mode))

    valid_count = sum(1 for item in parsed if item.valid)
    return {
        "parsed": [item.to_dict() for item in parsed],
        "stats": {
            "total": len(parsed),
            "valid": valid_count,
            "problematic": len(parsed) - valid_count,
            "duplicates_in_file": sum(1 for item in parsed if item.duplicate_in_file),
            "duplicates_in_database": sum(1 for item in parsed if item.duplicate_in_database),
        },
    }


def _mark_import_database_duplicates(parsed: list[ParsedQuestion], source_id: int | None, db_mode: str) -> None:
    with SessionLocal() as db:
        if source_id:
            _source_or_404(db, source_id)
            incoming_keys = {normalize_question_key(item.question) for item in parsed}
            existing: set[str] = set()
            incoming_list = list(incoming_keys)
            for start in range(0, len(incoming_list), 500):
                existing.update(
                    db.scalars(
                        select(Question.normalized_key).where(
                            Question.source_id == source_id,
                            Question.normalized_key.in_(incoming_list[start : start + 500]),
                        )
                    )
                )
            for item in parsed:
                item.duplicate_in_database = normalize_question_key(item.question) in existing
        elif db_mode == "full":
            source_names = {item.source_name.casefold() for item in parsed if item.source_name}
            incoming_keys = {normalize_question_key(item.question) for item in parsed}
            source_groups: dict[str, set[str]] = defaultdict(set)
            incoming_list = list(incoming_keys)
            for start in range(0, len(incoming_list), 500):
                for source_name, normalized_key in db.execute(
                    select(Source.name, Question.normalized_key)
                    .join(Question, Question.source_id == Source.id)
                    .where(
                        func.lower(Source.name).in_(source_names),
                        Question.normalized_key.in_(incoming_list[start : start + 500]),
                    )
                ).all():
                    source_groups[source_name.casefold()].add(normalized_key)
            for item in parsed:
                if item.source_name:
                    item.duplicate_in_database = normalize_question_key(item.question) in source_groups[item.source_name.casefold()]


def _resolve_import_source(db: Session, requested_name: str) -> Source:
    base_name = requested_name.strip() or "Import"
    source = db.scalar(select(Source).where(func.lower(Source.name) == base_name.lower()))
    if source:
        return source
    source = Source(name=base_name)
    try:
        with db.begin_nested():
            db.add(source)
            db.flush()
    except IntegrityError:
        source = db.scalar(select(Source).where(func.lower(Source.name) == base_name.lower()))
        if not source:
            raise
    return source


@router.post("/import/commit")
def commit_import(payload: ImportCommitRequest, db: Session = Depends(get_db)) -> dict:
    previous = db.scalar(
        select(ImportChunkReceipt).where(
            ImportChunkReceipt.operation_id == payload.operation_id,
            ImportChunkReceipt.chunk_index == payload.chunk_index,
        )
    )
    if previous:
        return {"added": previous.added, "skipped": previous.skipped, "replayed": True}
    if not payload.create_sources_from_file and not payload.source_id and not payload.new_source_name:
        raise HTTPException(status_code=422, detail="Manba tanlang yoki yangi manba nomini kiriting")

    default_source: Source | None = None
    if not payload.create_sources_from_file:
        default_source = _source_or_404(db, payload.source_id) if payload.source_id else _resolve_import_source(db, payload.new_source_name or "Import")

    added = 0
    skipped = 0
    source_cache: dict[str, Source] = {}
    existing_by_source: dict[int, set[str]] = {}
    incoming_keys = {normalize_question_key(item.question) for item in payload.questions}
    for item in payload.questions:
        parsed = ParsedQuestion(
            question=item.question.strip(),
            answers=[],
            valid=item.valid,
            problems=list(item.problems),
            duplicate_in_file=item.duplicate_in_file,
            duplicate_in_database=item.duplicate_in_database,
            source_name=item.source_name,
        )
        if (
            not parsed.valid
            or not item.question.strip()
            or len(item.answers) < 2
            or any(not answer.text.strip() for answer in item.answers)
            or sum(1 for answer in item.answers if answer.correct) != 1
        ):
            skipped += 1
            continue
        if payload.skip_duplicates and (item.duplicate_in_file or item.duplicate_in_database):
            skipped += 1
            continue

        if payload.create_sources_from_file:
            source_name = (item.source_name or payload.new_source_name or "Import").strip()
            key = source_name.casefold()
            source = source_cache.get(key)
            if not source:
                source = _resolve_import_source(db, source_name)
                source_cache[key] = source
        else:
            source = default_source
        assert source is not None

        if payload.skip_duplicates:
            if source.id not in existing_by_source:
                existing_by_source[source.id] = set(
                    db.scalars(
                        select(Question.normalized_key).where(
                            Question.source_id == source.id,
                            Question.normalized_key.in_(incoming_keys),
                        )
                    )
                )
            normalized = normalize_question_key(item.question)
            if normalized in existing_by_source[source.id]:
                skipped += 1
                continue
            existing_by_source[source.id].add(normalized)

        question = Question(
            source_id=source.id,
            question_text=item.question.strip(),
            normalized_key=normalize_question_key(item.question),
            answers=[
                Answer(answer_text=answer.text.strip(), is_correct=answer.correct, position=position)
                for position, answer in enumerate(item.answers)
            ],
        )
        db.add(question)
        added += 1
    db.add(ImportChunkReceipt(operation_id=payload.operation_id, chunk_index=payload.chunk_index, added=added, skipped=skipped))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        previous = db.scalar(
            select(ImportChunkReceipt).where(
                ImportChunkReceipt.operation_id == payload.operation_id,
                ImportChunkReceipt.chunk_index == payload.chunk_index,
            )
        )
        if previous:
            return {"added": previous.added, "skipped": previous.skipped, "replayed": True}
        raise
    return {"added": added, "skipped": skipped, "replayed": False}
