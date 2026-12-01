from collections.abc import Generator
from contextlib import contextmanager
from urllib.parse import urlparse

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from .config import is_local_url, settings
from .models import Base


def _normalize_database_url(url: str) -> str:
    """Ensure PostgreSQL URLs use an installed driver (psycopg or pg8000)."""
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


def _build_engine():
    raw_url = settings.DATABASE_URL
    if raw_url:
        db_url = _normalize_database_url(raw_url)
        connect_args = {}
        parsed = urlparse(db_url)
        if db_url.startswith("postgresql+pg8000://") and not is_local_url(db_url):
            connect_args["ssl_context"] = True
        elif db_url.startswith("postgresql+psycopg://") and not is_local_url(db_url):
            if "sslmode=" not in (parsed.query or ""):
                connect_args["sslmode"] = "require"
        return create_engine(
            db_url,
            pool_pre_ping=True,
            pool_recycle=300,
            connect_args=connect_args,
            echo=False,
        )

    sqlite_path = settings.DATA_DIR / "app.db"
    sqlite_path.parent.mkdir(parents=True, exist_ok=True)
    return create_engine(
        f"sqlite:///{sqlite_path}",
        connect_args={"check_same_thread": False},
        echo=False,
    )


DATABASE_URL = _normalize_database_url(settings.DATABASE_URL) if settings.DATABASE_URL else ""
engine = _build_engine()

SessionLocal = sessionmaker(
    bind=engine,
    autoflush=False,
    autocommit=False,
    expire_on_commit=False,
)


def init_db():
    Base.metadata.create_all(bind=engine)


@contextmanager
def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
