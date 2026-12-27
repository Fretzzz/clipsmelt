"""Engine and session helpers."""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from .config import get_settings
from .models import Base

_engine: Engine | None = None
_Session: sessionmaker | None = None


def _make_engine(url: str) -> Engine:
    kwargs = {}
    if url.startswith("sqlite"):
        path = url.replace("sqlite:///", "", 1)
        if path and path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}   # wait for a busy writer
    eng = create_engine(url, future=True, **kwargs)
    if url.startswith("sqlite"):
        @event.listens_for(eng, "connect")
        def _fk_on(dbapi_conn, _):  # enforce FKs and allow concurrent readers
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA journal_mode=WAL")
            cur.close()
    return eng


def _add_missing_columns(eng: Engine) -> None:
    """Databases made by an older version get new nullable columns; nothing is changed or removed."""
    from sqlalchemy import inspect, text
    for table, column, kind in (("posts", "caption", "TEXT"), ("platform_accounts", "cap_chosen", "BOOLEAN")):
        if column not in {c["name"] for c in inspect(eng).get_columns(table)}:
            with eng.begin() as con:
                con.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {kind}"))


def init_engine(url: str | None = None) -> Engine:
    global _engine, _Session
    _engine = _make_engine(url or get_settings().database_url)
    _Session = sessionmaker(bind=_engine, expire_on_commit=False, future=True)
    Base.metadata.create_all(_engine)
    _add_missing_columns(_engine)
    return _engine


def engine() -> Engine:
    if _engine is None:
        init_engine()
    return _engine  # type: ignore[return-value]


@contextmanager
def session_scope() -> Iterator[Session]:
    if _Session is None:
        init_engine()
    s: Session = _Session()  # type: ignore[misc]
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()
