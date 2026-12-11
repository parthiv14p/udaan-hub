from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from typing import Any, Iterator

from werkzeug.security import generate_password_hash

from .config import DB_PATH


def get_database_url() -> str:
    url = os.environ.get("DATABASE_URL", "").strip()
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    return url


def is_postgres() -> bool:
    return bool(get_database_url())


def _qmark_to_pyformat(sql: str, escape_percent: bool = True) -> str:
    """Convert SQLite '?' placeholders to PostgreSQL '%s' and escape literal '%'."""
    out: list[str] = []
    in_single = False
    i = 0
    while i < len(sql):
        ch = sql[i]
        if ch == "'":
            if in_single and i + 1 < len(sql) and sql[i + 1] == "'":
                out.append("''")
                i += 2
                continue
            in_single = not in_single
            out.append(ch)
        elif ch == "?" and not in_single:
            out.append("%s")
        elif ch == "%":
            out.append("%%" if escape_percent else "%")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


class _PgConn:
    """Thin compatibility wrapper making psycopg behave cleanly like sqlite3.Connection."""

    def __init__(self, raw_con: Any) -> None:
        self._con = raw_con

    def execute(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> Any:
        has_params = bool(params)
        pg_sql = _qmark_to_pyformat(sql, escape_percent=has_params)
        return self._con.execute(pg_sql, tuple(params) if has_params else None)

    def commit(self) -> None:
        self._con.commit()

    def rollback(self) -> None:
        self._con.rollback()

    def close(self) -> None:
        self._con.close()


@contextmanager
def db_conn() -> Iterator[Any]:
    """Yield a thread-safe SQLite or PostgreSQL connection with automatic commit/close."""
    db_url = get_database_url()
    if db_url:
        import psycopg
        from psycopg.rows import dict_row

        raw = psycopg.connect(db_url, row_factory=dict_row, connect_timeout=15)
        con: Any = _PgConn(raw)
        try:
            yield con
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()
        return

    con = sqlite3.connect(DB_PATH, timeout=15.0, check_same_thread=False)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA foreign_keys = ON")
        con.execute("PRAGMA busy_timeout = 15000")
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def init_sqlite_schema(con: sqlite3.Connection) -> None:
    """Create and migrate all SQLite tables on the given sqlite3 connection."""
    con.execute("PRAGMA journal_mode = WAL")
    con.execute("PRAGMA synchronous = NORMAL")
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS slabs (
            id INTEGER PRIMARY KEY,
            name TEXT UNIQUE NOT NULL,
            price INTEGER,
            is_open INTEGER NOT NULL DEFAULT 1,
            email_badge TEXT,
            email_subject TEXT,
            email_body TEXT
        );
        CREATE TABLE IF NOT EXISTS registrations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            email TEXT NOT NULL DEFAULT '',
            phone TEXT NOT NULL,
            slab_id INTEGER NOT NULL,
            amount INTEGER,
            payment_status TEXT NOT NULL DEFAULT 'Pending',
            payment_reference TEXT,
            payment_file TEXT,
            id_file TEXT,
            notes TEXT,
            room TEXT,
            transport TEXT,
            checked_in INTEGER NOT NULL DEFAULT 0,
            checked_in_at TEXT,
            qr_token TEXT UNIQUE NOT NULL,
            created_at TEXT NOT NULL,
            home_club TEXT,
            zone TEXT,
            food TEXT,
            payment_method TEXT,
            source_key TEXT UNIQUE,
            payment_file_url TEXT,
            id_file_url TEXT,
            email_sent_at TEXT,
            ocr_amount INTEGER,
            ocr_reference TEXT,
            ocr_status TEXT,
            review_note TEXT,
            FOREIGN KEY(slab_id) REFERENCES slabs(id)
        );
        CREATE TABLE IF NOT EXISTS announcements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS deleted_sources (
            key TEXT PRIMARY KEY
        );
        CREATE TABLE IF NOT EXISTS app_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS uploaded_files (
            filename TEXT PRIMARY KEY,
            content_type TEXT NOT NULL,
            data BLOB NOT NULL,
            created_at TEXT NOT NULL
        );
        """
    )

    existing_cols = {
        row["name"] for row in con.execute("PRAGMA table_info(registrations)").fetchall()
    }
    migrations = [
        ("home_club", "TEXT"),
        ("zone", "TEXT"),
        ("food", "TEXT"),
        ("payment_method", "TEXT"),
        ("source_key", "TEXT"),
        ("payment_file_url", "TEXT"),
        ("id_file_url", "TEXT"),
        ("email_sent_at", "TEXT"),
        ("ocr_amount", "INTEGER"),
        ("ocr_reference", "TEXT"),
        ("ocr_status", "TEXT"),
        ("review_note", "TEXT"),
        ("checked_in_at", "TEXT"),
    ]
    for col, definition in migrations:
        if col not in existing_cols:
            con.execute(f"ALTER TABLE registrations ADD COLUMN {col} {definition}")

    existing_slab_cols = {
        row["name"] for row in con.execute("PRAGMA table_info(slabs)").fetchall()
    }
    for col, definition in [
        ("email_badge", "TEXT"),
        ("email_subject", "TEXT"),
        ("email_body", "TEXT"),
    ]:
        if col not in existing_slab_cols:
            con.execute(f"ALTER TABLE slabs ADD COLUMN {col} {definition}")

    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_reg_source_key ON registrations(source_key)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_reg_payment_status ON registrations(payment_status)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_reg_checked_in ON registrations(checked_in)")


def _init_postgres_schema(con: _PgConn) -> None:
    statements = [
        """
        CREATE TABLE IF NOT EXISTS users (
            id SERIAL PRIMARY KEY,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS slabs (
            id SERIAL PRIMARY KEY,
            name TEXT UNIQUE NOT NULL,
            price INTEGER,
            is_open INTEGER NOT NULL DEFAULT 1,
            email_badge TEXT,
            email_subject TEXT,
            email_body TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS registrations (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL,
            email TEXT NOT NULL DEFAULT '',
            phone TEXT NOT NULL,
            slab_id INTEGER NOT NULL REFERENCES slabs(id),
            amount INTEGER,
            payment_status TEXT NOT NULL DEFAULT 'Pending',
            payment_reference TEXT,
            payment_file TEXT,
            id_file TEXT,
            notes TEXT,
            room TEXT,
            transport TEXT,
            checked_in INTEGER NOT NULL DEFAULT 0,
            checked_in_at TEXT,
            qr_token TEXT UNIQUE NOT NULL,
            created_at TEXT NOT NULL,
            home_club TEXT,
            zone TEXT,
            food TEXT,
            payment_method TEXT,
            source_key TEXT UNIQUE,
            payment_file_url TEXT,
            id_file_url TEXT,
            email_sent_at TEXT,
            ocr_amount INTEGER,
            ocr_reference TEXT,
            ocr_status TEXT,
            review_note TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS announcements (
            id SERIAL PRIMARY KEY,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS deleted_sources (
            key TEXT PRIMARY KEY
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS app_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS uploaded_files (
            filename TEXT PRIMARY KEY,
            content_type TEXT NOT NULL,
            data BYTEA NOT NULL,
            created_at TEXT NOT NULL
        )
        """,
        "ALTER TABLE slabs ADD COLUMN IF NOT EXISTS email_badge TEXT",
        "ALTER TABLE slabs ADD COLUMN IF NOT EXISTS email_subject TEXT",
        "ALTER TABLE slabs ADD COLUMN IF NOT EXISTS email_body TEXT",
        "CREATE INDEX IF NOT EXISTS idx_reg_payment_status ON registrations(payment_status)",
        "CREATE INDEX IF NOT EXISTS idx_reg_checked_in ON registrations(checked_in)",
    ]
    for stmt in statements:
        con.execute(stmt)


DEFAULT_SLAB_EMAILS: dict[str, tuple[str, str, str]] = {
    "OG Gang": (
        "OG GANG · FOUNDING CREW",
        "UDAAN : HIGH FIVE | Welcome OG Gang — Registration Confirmed!",
        "You're officially part of the OG Gang leading the energy for UDAAN : HIGH FIVE in Jaisalmer! "
        "Your founding-tier payment of {amount} has been verified and your seat is locked in.",
    ),
    "Slab 1": (
        "SLAB 1 · EARLY ACCESS PASS",
        "UDAAN : HIGH FIVE | Slab 1 Pass Confirmed!",
        "Thank you for locking in your Slab 1 pass for UDAAN : HIGH FIVE! "
        "Your registration payment of {amount} has been verified and your Jaisalmer conference pass is ready.",
    ),
    "Slab 2": (
        "SLAB 2 · GENERAL PASS",
        "UDAAN : HIGH FIVE | Slab 2 Registration Confirmed!",
        "Great news—your Slab 2 payment of {amount} has been verified and your pass for UDAAN : HIGH FIVE is confirmed! "
        "Get ready for inspiring sessions, fellowship, and unforgettable Jaisalmer evenings.",
    ),
    "Couple": (
        "COUPLE PASS · DUAL ACCESS",
        "UDAAN : HIGH FIVE | Couple Pass Confirmed!",
        "Both seats under your Couple Pass ({amount}) for UDAAN : HIGH FIVE are officially confirmed! "
        "We look forward to welcoming you both to Jaisalmer.",
    ),
}


def init_db() -> None:
    """Create tables and seed default admin/slabs on SQLite or PostgreSQL."""
    with db_conn() as con:
        if is_postgres():
            _init_postgres_schema(con)
        else:
            init_sqlite_schema(con)

        if not con.execute("SELECT id FROM users LIMIT 1").fetchone():
            username = os.environ.get("UDAAN_ADMIN_USER", "admin")
            password = os.environ.get("UDAAN_ADMIN_PASSWORD", "Udaan@123")
            con.execute(
                "INSERT INTO users(username, password_hash) VALUES(?, ?)",
                (username, generate_password_hash(password)),
            )

        defaults = [("OG Gang", 6255), ("Slab 1", 6555), ("Slab 2", None), ("Couple", None)]
        for name, price in defaults:
            badge, subj, body = DEFAULT_SLAB_EMAILS[name]
            con.execute(
                """
                INSERT INTO slabs(name, price, is_open, email_badge, email_subject, email_body)
                VALUES(?, ?, 1, ?, ?, ?)
                ON CONFLICT(name) DO NOTHING
                """,
                (name, price, badge, subj, body),
            )
            con.execute(
                """
                UPDATE slabs
                SET email_badge = COALESCE(email_badge, ?),
                    email_subject = COALESCE(email_subject, ?),
                    email_body = COALESCE(email_body, ?)
                WHERE name = ?
                """,
                (badge, subj, body, name),
            )


def get_setting(key: str, default: str = "") -> str:
    with db_conn() as con:
        row = con.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    with db_conn() as con:
        con.execute(
            "INSERT INTO app_settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def delete_setting(key: str) -> None:
    with db_conn() as con:
        con.execute("DELETE FROM app_settings WHERE key = ?", (key,))
