"""Database session + utilities"""

import os
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker, Session
from src.db.models import Base

# SQLite database path
DB_PATH = os.getenv('DB_PATH', '/app/data/appstore.db')

# Ensure directory exists
os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)

# Create engine
DATABASE_URL = f"sqlite:///{DB_PATH}"
engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False},
    echo=False
)

# Session factory
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def _ensure_github_import_health_columns():
    """Add repository health-check columns to existing SQLite tables if missing."""
    expected_columns = {
        "repo_status": "VARCHAR(30)",
        "last_check_status_code": "INTEGER",
        "last_check_error": "VARCHAR(500)",
        "last_checked_at": "DATETIME",
    }
    with engine.begin() as conn:
        rows = conn.execute(text("PRAGMA table_info(github_imported_apps)")).fetchall()
        existing = {row[1] for row in rows}
        for col_name, col_type in expected_columns.items():
            if col_name not in existing:
                conn.execute(
                    text(f"ALTER TABLE github_imported_apps ADD COLUMN {col_name} {col_type}")
                )


def init_db():
    """Crea tutte le tabelle se non esistono"""
    Base.metadata.create_all(bind=engine)
    _ensure_github_import_health_columns()


def get_db() -> Session:
    """Dependency per FastAPI - ritorna sesione DB"""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_db_sync() -> Session:
    """Ottieni sesione DB senza async (per background tasks)"""
    return SessionLocal()
