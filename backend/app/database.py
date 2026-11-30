from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import get_settings


class Base(DeclarativeBase):
    pass


def normalize_database_url(url: str) -> str:
    value = url.strip()
    if value.startswith("postgres://"):
        value = "postgresql://" + value[len("postgres://") :]
    if value.startswith("postgresql://") and not value.startswith("postgresql+psycopg://"):
        value = "postgresql+psycopg://" + value[len("postgresql://") :]
    return value


settings = get_settings()
database_url = normalize_database_url(settings.database_url)

if database_url.startswith("sqlite"):
    sqlite_path = database_url.split("///", 1)[-1]
    if sqlite_path and sqlite_path != ":memory:":
        Path(sqlite_path).parent.mkdir(parents=True, exist_ok=True)

engine_kwargs: dict[str, object] = {
    "pool_pre_ping": True,
    "future": True,
}
if database_url.startswith("sqlite"):
    engine_kwargs["connect_args"] = {"check_same_thread": False}
else:
    # Bitta Render worker uchun kichik pool Supabase ulanish limitini asraydi.
    engine_kwargs.update({"pool_size": 3, "max_overflow": 2, "pool_recycle": 1800, "pool_timeout": 15})

engine = create_engine(database_url, **engine_kwargs)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


@event.listens_for(Engine, "connect")
def _configure_connection(dbapi_connection, connection_record) -> None:  # noqa: ANN001, ARG001
    cursor = dbapi_connection.cursor()
    if database_url.startswith("sqlite"):
        cursor.execute("PRAGMA foreign_keys=ON")
    else:
        cursor.execute("SET lock_timeout TO '5s'")
        cursor.execute("SET statement_timeout TO '30s'")
        cursor.execute("SET idle_in_transaction_session_timeout TO '30s'")
    cursor.close()
    if not database_url.startswith("sqlite"):
        dbapi_connection.commit()


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
