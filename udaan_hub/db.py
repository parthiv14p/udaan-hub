from __future__ import annotations

import os
import queue
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

IST = timezone(timedelta(hours=5, minutes=30))


def now_ist() -> datetime:
    """Current time in Indian Standard Time, whatever timezone the server runs in (cloud hosts use UTC)."""
    return datetime.now(IST)


def now_ist_iso() -> str:
    """Return current timestamp in Indian Standard Time (+05:30) down to seconds."""
    return now_ist().isoformat(timespec="seconds")


def format_ist_display(raw: Any) -> str:
    """Format any stored timestamp string into explicit local IST (14 Dec 2026, 08:40:15 PM IST)."""
    txt = str(raw or "").strip()
    if not txt:
        return "—"
    try:
        dt = datetime.fromisoformat(txt.replace("Z", "+00:00"))
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                dt = datetime.strptime(txt[:19], fmt)
                break
            except ValueError:
                dt = None
        if dt is None:
            return txt
    if dt.tzinfo is None:
        host_tz = datetime.now().astimezone().tzinfo or timezone.utc
        dt = dt.replace(tzinfo=host_tz)
    return dt.astimezone(IST).strftime("%d %b %Y, %I:%M:%S %p IST")

from werkzeug.security import generate_password_hash

from .config import DB_PATH

_PG_POOL_LOCK = threading.Lock()
_PG_POOL_URL = ""
# Keep idle pooled connections minimal so free-tier DBs (e.g. Supabase Session Pooler's 15-client cap)
# still leave headroom for zero-downtime Render deploys and companion services.
_PG_POOL: queue.LifoQueue[tuple[Any, float]] = queue.LifoQueue(maxsize=3)
_PG_IDLE_EVICT_SEC = 45.0
_SUPABASE_SESSION_RE = re.compile(r"(\.pooler\.supabase\.com):5432(?=/|\?|$)", re.IGNORECASE)

_SETTINGS_LOCK = threading.Lock()
_SETTINGS_CACHE: dict[str, Any] = {"db_key": "", "loaded_at": 0.0, "data": {}}
_SETTINGS_TTL_SEC = 4.0


def get_database_url() -> str:
    url = os.environ.get("DATABASE_URL", "").strip().strip('"').strip("'")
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


def _pg_connect_candidates(db_url: str) -> list[str]:
    """Prefer Supabase Transaction Pooler (:6543) when given Session Mode (:5432), falling back safely."""
    if os.environ.get("UDAAN_KEEP_POOLER_PORT", "").strip() != "1" and _SUPABASE_SESSION_RE.search(db_url):
        tx_url = _SUPABASE_SESSION_RE.sub(r"\1:6543", db_url, count=1)
        if tx_url != db_url:
            return [tx_url, db_url]
    return [db_url]


def _acquire_pg_conn(db_url: str) -> Any:
    import psycopg
    from psycopg.rows import dict_row

    global _PG_POOL_URL
    with _PG_POOL_LOCK:
        if _PG_POOL_URL != db_url:
            while not _PG_POOL.empty():
                try:
                    old_raw, _ = _PG_POOL.get_nowait()
                    old_raw.close()
                except Exception:
                    pass
            _PG_POOL_URL = db_url

    now = time.monotonic()
    while not _PG_POOL.empty():
        try:
            raw, last_used = _PG_POOL.get_nowait()
        except queue.Empty:
            break
        try:
            if getattr(raw, "closed", False) or getattr(raw, "broken", False) or (now - last_used) > _PG_IDLE_EVICT_SEC:
                raw.close()
                continue
            raw.execute("SELECT 1").fetchone()
            raw.commit()
            return raw
        except Exception:
            try:
                raw.close()
            except Exception:
                pass

    candidates = _pg_connect_candidates(db_url)
    last_exc: Exception | None = None
    for idx, target_url in enumerate(candidates):
        try:
            return psycopg.connect(target_url, row_factory=dict_row, connect_timeout=15, prepare_threshold=None)
        except Exception as exc:
            last_exc = exc
            if idx == len(candidates) - 1:
                time.sleep(0.35)
                return psycopg.connect(target_url, row_factory=dict_row, connect_timeout=15, prepare_threshold=None)
    assert last_exc is not None
    raise last_exc


def clear_pg_pool() -> None:
    """Drain cached PostgreSQL connections after a transient socket/SSL error."""
    while not _PG_POOL.empty():
        try:
            raw, _ = _PG_POOL.get_nowait()
            raw.close()
        except Exception:
            pass


def run_db_retry(fn: Any) -> Any:
    """Run a DB callback cleanly, retrying once on transient PostgreSQL socket/SSL drops."""
    try:
        return fn()
    except Exception as exc:
        if not is_postgres():
            raise
        ename = type(exc).__name__.lower()
        msg = str(exc).lower()
        is_transient = (
            "operationalerror" in ename
            or "interfaceerror" in ename
            or any(k in msg for k in ("connection", "ssl", "eof", "server closed", "broken pipe", "timeout"))
        )
        if not is_transient:
            raise
        release_request_pg_conn()
        clear_pg_pool()
        return fn()


def load_or_create_db_secret_key(fallback: str) -> str:
    """Persist Flask secret key in app_settings so ephemeral cloud restarts keep sessions & CSRF valid."""
    env_key = os.environ.get("UDAAN_SECRET_KEY", "").strip()
    if env_key:
        return env_key
    try:
        existing = get_setting("_flask_secret_key", "").strip()
        if existing:
            return existing
        set_setting("_flask_secret_key", fallback)
        return fallback
    except Exception:
        return fallback


def _release_pg_conn(db_url: str, raw: Any) -> None:
    try:
        if getattr(raw, "closed", False) or getattr(raw, "broken", False):
            raw.close()
            return
        raw.rollback()
        with _PG_POOL_LOCK:
            same_url = _PG_POOL_URL == db_url
        if same_url:
            _PG_POOL.put_nowait((raw, time.monotonic()))
            return
    except Exception:
        pass
    try:
        raw.close()
    except Exception:
        pass


def release_request_pg_conn() -> None:
    """Return any request-scoped PostgreSQL connection to the pool at request teardown."""
    try:
        from flask import g, has_request_context

        if not has_request_context():
            return
        raw = getattr(g, "_udaan_pg_raw", None)
        db_url = getattr(g, "_udaan_pg_url", "")
        g._udaan_pg_raw = None
        g._udaan_pg_url = ""
        g._udaan_pg_depth = 0
        if raw is not None:
            _release_pg_conn(db_url or get_database_url(), raw)
    except Exception:
        pass


@contextmanager
def db_conn() -> Iterator[Any]:
    """Yield a thread-safe SQLite or request-reused pooled PostgreSQL connection."""
    db_url = get_database_url()
    if db_url:
        try:
            from flask import g, has_request_context
            in_req = has_request_context()
        except Exception:
            g = None  # type: ignore[assignment]
            in_req = False

        if in_req and g is not None:
            raw = getattr(g, "_udaan_pg_raw", None)
            if raw is None or getattr(g, "_udaan_pg_url", "") != db_url or getattr(raw, "closed", False) or getattr(raw, "broken", False):
                if raw is not None:
                    _release_pg_conn(getattr(g, "_udaan_pg_url", db_url), raw)
                raw = _acquire_pg_conn(db_url)
                g._udaan_pg_raw = raw
                g._udaan_pg_url = db_url
                g._udaan_pg_depth = 0
            depth = int(getattr(g, "_udaan_pg_depth", 0) or 0)
            g._udaan_pg_depth = depth + 1
            con: Any = _PgConn(raw)
            try:
                yield con
                if depth == 0:
                    con.commit()
            except Exception:
                try:
                    con.rollback()
                except Exception:
                    pass
                g._udaan_pg_raw = None
                _release_pg_conn(db_url, raw)
                raise
            finally:
                g._udaan_pg_depth = max(0, int(getattr(g, "_udaan_pg_depth", 1) or 1) - 1)
            return

        raw = _acquire_pg_conn(db_url)
        con = _PgConn(raw)
        try:
            yield con
            con.commit()
        except Exception:
            try:
                con.rollback()
            except Exception:
                pass
            raise
        finally:
            _release_pg_conn(db_url, raw)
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
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'admin',
            is_active INTEGER NOT NULL DEFAULT 1,
            max_devices INTEGER NOT NULL DEFAULT 0,
            session_version INTEGER NOT NULL DEFAULT 1,
            display_name TEXT,
            designation TEXT,
            bio TEXT,
            phone TEXT,
            instagram_handle TEXT,
            avatar_file TEXT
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
            guest_count INTEGER NOT NULL DEFAULT 1,
            partner_name TEXT,
            partner_food TEXT,
            kit_issued INTEGER NOT NULL DEFAULT 0,
            kit_issued_at TEXT,
            boarded INTEGER NOT NULL DEFAULT 0,
            boarded_at TEXT,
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
        CREATE TABLE IF NOT EXISTS expenses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'Venue',
            vendor TEXT NOT NULL DEFAULT '',
            amount INTEGER NOT NULL DEFAULT 0,
            payment_status TEXT NOT NULL DEFAULT 'Paid',
            payment_method TEXT NOT NULL DEFAULT '',
            expense_date TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            receipt_file TEXT,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            actor TEXT NOT NULL DEFAULT 'admin',
            action TEXT NOT NULL,
            target TEXT NOT NULL DEFAULT '',
            details TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS user_devices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            token_hash TEXT UNIQUE NOT NULL,
            device_label TEXT NOT NULL DEFAULT '',
            ip_addr TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'approved',
            last_seen_at TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS uploaded_files (
            filename TEXT PRIMARY KEY,
            content_type TEXT NOT NULL,
            data BLOB NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sponsorships (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sponsor_name TEXT NOT NULL,
            tier TEXT NOT NULL DEFAULT 'Gold Sponsor',
            contact_person TEXT NOT NULL DEFAULT '',
            phone TEXT NOT NULL DEFAULT '',
            amount INTEGER NOT NULL DEFAULT 0,
            payment_status TEXT NOT NULL DEFAULT 'Received',
            payment_method TEXT NOT NULL DEFAULT '',
            utr_reference TEXT NOT NULL DEFAULT '',
            received_date TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            receipt_file TEXT,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS invoices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            invoice_no TEXT UNIQUE NOT NULL,
            registration_id INTEGER,
            delegate_name TEXT NOT NULL,
            email TEXT NOT NULL DEFAULT '',
            phone TEXT NOT NULL DEFAULT '',
            slab_key TEXT NOT NULL DEFAULT 'single',
            slab_label TEXT NOT NULL DEFAULT 'Not Early Slab',
            entry_count INTEGER NOT NULL DEFAULT 1,
            unit_price INTEGER NOT NULL DEFAULT 0,
            total_amount INTEGER NOT NULL DEFAULT 0,
            invoice_status TEXT NOT NULL DEFAULT 'Pending',
            payment_method TEXT NOT NULL DEFAULT '',
            utr_ref TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            emailed_at TEXT,
            emailed_to TEXT,
            zone TEXT NOT NULL DEFAULT 'Zone 3',
            food TEXT NOT NULL DEFAULT 'Regular',
            partner_food TEXT NOT NULL DEFAULT '',
            invoice_file TEXT,
            is_direct_entry INTEGER NOT NULL DEFAULT 1,
            created_by TEXT NOT NULL DEFAULT 'admin',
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
        ("guest_count", "INTEGER NOT NULL DEFAULT 1"),
        ("partner_name", "TEXT"),
        ("partner_food", "TEXT"),
        ("kit_issued", "INTEGER NOT NULL DEFAULT 0"),
        ("kit_issued_at", "TEXT"),
        ("boarded", "INTEGER NOT NULL DEFAULT 0"),
        ("boarded_at", "TEXT"),
        ("is_patan", "INTEGER NOT NULL DEFAULT 0"),
    ]
    for col, definition in migrations:
        if col not in existing_cols:
            con.execute(f"ALTER TABLE registrations ADD COLUMN {col} {definition}")

    existing_user_cols = {
        row["name"] for row in con.execute("PRAGMA table_info(users)").fetchall()
    }
    for col, definition in [
        ("role", "TEXT NOT NULL DEFAULT 'admin'"),
        ("is_active", "INTEGER NOT NULL DEFAULT 1"),
        ("max_devices", "INTEGER NOT NULL DEFAULT 0"),
        ("session_version", "INTEGER NOT NULL DEFAULT 1"),
        ("display_name", "TEXT"),
        ("designation", "TEXT"),
        ("bio", "TEXT"),
        ("phone", "TEXT"),
        ("instagram_handle", "TEXT"),
        ("avatar_file", "TEXT"),
    ]:
        if col not in existing_user_cols:
            con.execute(f"ALTER TABLE users ADD COLUMN {col} {definition}")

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

    existing_inv_cols = {
        row["name"] for row in con.execute("PRAGMA table_info(invoices)").fetchall()
    }
    for col, definition in [
        ("zone", "TEXT NOT NULL DEFAULT 'Zone 3'"),
        ("food", "TEXT NOT NULL DEFAULT 'Regular'"),
        ("partner_food", "TEXT NOT NULL DEFAULT ''"),
        ("invoice_file", "TEXT"),
        ("is_direct_entry", "INTEGER NOT NULL DEFAULT 1"),
    ]:
        if col not in existing_inv_cols:
            con.execute(f"ALTER TABLE invoices ADD COLUMN {col} {definition}")

    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_reg_source_key ON registrations(source_key)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_reg_slab_id ON registrations(slab_id)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_reg_payment_status ON registrations(payment_status)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_reg_checked_in ON registrations(checked_in)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_expenses_status ON expenses(payment_status)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_expenses_category ON expenses(category)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_sponsors_status ON sponsorships(payment_status)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_invoices_reg_id ON invoices(registration_id)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_invoices_status ON invoices(invoice_status)")


def _init_postgres_schema(con: _PgConn) -> None:
    statements = [
        """
        CREATE TABLE IF NOT EXISTS users (
            id SERIAL PRIMARY KEY,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'admin',
            is_active INTEGER NOT NULL DEFAULT 1,
            max_devices INTEGER NOT NULL DEFAULT 0,
            session_version INTEGER NOT NULL DEFAULT 1,
            display_name TEXT,
            designation TEXT,
            bio TEXT,
            phone TEXT,
            instagram_handle TEXT,
            avatar_file TEXT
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
            review_note TEXT,
            guest_count INTEGER NOT NULL DEFAULT 1,
            partner_name TEXT,
            partner_food TEXT,
            kit_issued INTEGER NOT NULL DEFAULT 0,
            kit_issued_at TEXT,
            boarded INTEGER NOT NULL DEFAULT 0,
            boarded_at TEXT,
            is_patan INTEGER NOT NULL DEFAULT 0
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
        CREATE TABLE IF NOT EXISTS expenses (
            id SERIAL PRIMARY KEY,
            title TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'Venue',
            vendor TEXT NOT NULL DEFAULT '',
            amount INTEGER NOT NULL DEFAULT 0,
            payment_status TEXT NOT NULL DEFAULT 'Paid',
            payment_method TEXT NOT NULL DEFAULT '',
            expense_date TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            receipt_file TEXT,
            created_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS audit_logs (
            id SERIAL PRIMARY KEY,
            actor TEXT NOT NULL DEFAULT 'admin',
            action TEXT NOT NULL,
            target TEXT NOT NULL DEFAULT '',
            details TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS user_devices (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            token_hash TEXT UNIQUE NOT NULL,
            device_label TEXT NOT NULL DEFAULT '',
            ip_addr TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'approved',
            last_seen_at TEXT NOT NULL,
            created_at TEXT NOT NULL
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
        """
        CREATE TABLE IF NOT EXISTS sponsorships (
            id SERIAL PRIMARY KEY,
            sponsor_name TEXT NOT NULL,
            tier TEXT NOT NULL DEFAULT 'Gold Sponsor',
            contact_person TEXT NOT NULL DEFAULT '',
            phone TEXT NOT NULL DEFAULT '',
            amount INTEGER NOT NULL DEFAULT 0,
            payment_status TEXT NOT NULL DEFAULT 'Received',
            payment_method TEXT NOT NULL DEFAULT '',
            utr_reference TEXT NOT NULL DEFAULT '',
            received_date TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            receipt_file TEXT,
            created_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS invoices (
            id SERIAL PRIMARY KEY,
            invoice_no TEXT UNIQUE NOT NULL,
            registration_id INTEGER,
            delegate_name TEXT NOT NULL,
            email TEXT NOT NULL DEFAULT '',
            phone TEXT NOT NULL DEFAULT '',
            slab_key TEXT NOT NULL DEFAULT 'single',
            slab_label TEXT NOT NULL DEFAULT 'Not Early Slab',
            entry_count INTEGER NOT NULL DEFAULT 1,
            unit_price INTEGER NOT NULL DEFAULT 0,
            total_amount INTEGER NOT NULL DEFAULT 0,
            invoice_status TEXT NOT NULL DEFAULT 'Pending',
            payment_method TEXT NOT NULL DEFAULT '',
            utr_ref TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            emailed_at TEXT,
            emailed_to TEXT,
            zone TEXT NOT NULL DEFAULT 'Zone 3',
            food TEXT NOT NULL DEFAULT 'Regular',
            partner_food TEXT NOT NULL DEFAULT '',
            invoice_file TEXT,
            is_direct_entry INTEGER NOT NULL DEFAULT 1,
            created_by TEXT NOT NULL DEFAULT 'admin',
            created_at TEXT NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_invoices_reg_id ON invoices(registration_id)",
        "CREATE INDEX IF NOT EXISTS idx_invoices_status ON invoices(invoice_status)",
        "ALTER TABLE invoices ADD COLUMN IF NOT EXISTS zone TEXT NOT NULL DEFAULT 'Zone 3'",
        "ALTER TABLE invoices ADD COLUMN IF NOT EXISTS food TEXT NOT NULL DEFAULT 'Regular'",
        "ALTER TABLE invoices ADD COLUMN IF NOT EXISTS partner_food TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE invoices ADD COLUMN IF NOT EXISTS invoice_file TEXT",
        "ALTER TABLE invoices ADD COLUMN IF NOT EXISTS is_direct_entry INTEGER NOT NULL DEFAULT 1",
        "ALTER TABLE slabs ADD COLUMN IF NOT EXISTS email_badge TEXT",
        "ALTER TABLE slabs ADD COLUMN IF NOT EXISTS email_subject TEXT",
        "ALTER TABLE slabs ADD COLUMN IF NOT EXISTS email_body TEXT",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS role TEXT NOT NULL DEFAULT 'admin'",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_active INTEGER NOT NULL DEFAULT 1",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS max_devices INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS session_version INTEGER NOT NULL DEFAULT 1",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS display_name TEXT",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS designation TEXT",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS bio TEXT",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS phone TEXT",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS instagram_handle TEXT",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_file TEXT",
        "ALTER TABLE registrations ADD COLUMN IF NOT EXISTS guest_count INTEGER NOT NULL DEFAULT 1",
        "ALTER TABLE registrations ADD COLUMN IF NOT EXISTS partner_name TEXT",
        "ALTER TABLE registrations ADD COLUMN IF NOT EXISTS partner_food TEXT",
        "ALTER TABLE registrations ADD COLUMN IF NOT EXISTS kit_issued INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE registrations ADD COLUMN IF NOT EXISTS kit_issued_at TEXT",
        "ALTER TABLE registrations ADD COLUMN IF NOT EXISTS boarded INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE registrations ADD COLUMN IF NOT EXISTS boarded_at TEXT",
        "ALTER TABLE registrations ADD COLUMN IF NOT EXISTS is_patan INTEGER NOT NULL DEFAULT 0",
        "CREATE INDEX IF NOT EXISTS idx_reg_slab_id ON registrations(slab_id)",
        "CREATE INDEX IF NOT EXISTS idx_reg_is_patan ON registrations(is_patan)",
        "CREATE INDEX IF NOT EXISTS idx_reg_payment_status ON registrations(payment_status)",
        "CREATE INDEX IF NOT EXISTS idx_reg_checked_in ON registrations(checked_in)",
        "CREATE INDEX IF NOT EXISTS idx_expenses_status ON expenses(payment_status)",
        "CREATE INDEX IF NOT EXISTS idx_expenses_category ON expenses(category)",
        "CREATE INDEX IF NOT EXISTS idx_sponsors_status ON sponsorships(payment_status)",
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
    "Patan": (
        "PATAN CONTINGENT · UDAAN PASS",
        "UDAAN : HIGH FIVE | Patan Registration Confirmed!",
        "Your Patan contingent payment of {amount} has been verified and your Jaisalmer conference pass for UDAAN : HIGH FIVE is confirmed!",
    ),
    "Santa's Special": (
        "SANTA'S SPECIAL · CHRISTMAS OFFER",
        "UDAAN : HIGH FIVE | Santa's Special Pass Confirmed!",
        "Ho ho ho! Your Santa's Special offer payment of {amount} has been verified and your Jaisalmer conference pass for UDAAN : HIGH FIVE is locked in!",
    ),
    "Santa's Special Couple": (
        "SANTA'S SPECIAL COUPLE · CHRISTMAS OFFER",
        "UDAAN : HIGH FIVE | Santa's Special Couple Pass Confirmed!",
        "Ho ho ho! Both seats under your Santa's Special Couple Pass ({amount}) for UDAAN : HIGH FIVE are officially confirmed for Jaisalmer!",
    ),
}


def migrate_santa_special_slabs(con: Any) -> int:
    """Assign existing 6,222 / 13,999 Christmas launch entries to dedicated Santa's Special slabs."""
    santa_single = con.execute("SELECT id FROM slabs WHERE name = ?", ("Santa's Special",)).fetchone()
    santa_couple = con.execute("SELECT id FROM slabs WHERE name = ?", ("Santa's Special Couple",)).fetchone()
    updated = 0
    if santa_single:
        res = con.execute(
            """
            UPDATE registrations
            SET slab_id = ?
            WHERE amount = 6222
              AND slab_id NOT IN (SELECT id FROM slabs WHERE LOWER(name) LIKE '%santa%')
            """,
            (int(santa_single["id"]),),
        )
        updated += int(res.rowcount or 0) if getattr(res, "rowcount", None) is not None else 0
    if santa_couple:
        res = con.execute(
            """
            UPDATE registrations
            SET slab_id = ?,
                guest_count = CASE WHEN COALESCE(guest_count, 1) < 2 THEN 2 ELSE guest_count END
            WHERE amount = 13999
              AND slab_id NOT IN (SELECT id FROM slabs WHERE LOWER(name) LIKE '%santa%')
            """,
            (int(santa_couple["id"]),),
        )
        updated += int(res.rowcount or 0) if getattr(res, "rowcount", None) is not None else 0
    return updated


def migrate_slab_2_6777_entries(con: Any) -> int:
    """Ensure Slab 2 has price 6,777 and assign all existing 6,777 entries & single invoices into Slab 2."""
    slab_2 = con.execute("SELECT id, price FROM slabs WHERE LOWER(name) = 'slab 2' ORDER BY id LIMIT 1").fetchone()
    if not slab_2:
        return 0
    s2_id = int(slab_2["id"])
    if slab_2["price"] is None:
        con.execute("UPDATE slabs SET price = 6777, is_open = 1 WHERE id = ?", (s2_id,))
    res = con.execute(
        """
        UPDATE registrations
        SET slab_id = ?
        WHERE amount = 6777
          AND COALESCE(guest_count, 1) <= 1
          AND slab_id != ?
        """,
        (s2_id, s2_id),
    )
    updated = int(res.rowcount or 0) if getattr(res, "rowcount", None) is not None else 0
    con.execute(
        """
        UPDATE invoices
        SET slab_label = 'Slab 2'
        WHERE total_amount = 6777
          AND COALESCE(entry_count, 1) = 1
          AND LOWER(COALESCE(slab_key, 'single')) != 'couple'
          AND LOWER(TRIM(COALESCE(slab_label, ''))) != 'slab 2'
        """
    )
    return updated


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
                "INSERT INTO users(username, password_hash, role, is_active, max_devices, session_version) VALUES(?, ?, 'admin', 1, 0, 1)",
                (username, generate_password_hash(password)),
            )

        team_seed = os.environ.get("UDAAN_TEAM_USERS", "").strip()
        if team_seed:
            for item in team_seed.split(";"):
                parts = [p.strip() for p in item.split(",")]
                if len(parts) >= 2 and parts[0] and parts[1]:
                    t_user = parts[0].lower()
                    t_pw = parts[1]
                    t_role = parts[2] if len(parts) >= 3 and parts[2] in ("admin", "finance", "viewer") else "finance"
                    t_max = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 0
                    con.execute(
                        "INSERT INTO users(username, password_hash, role, is_active, max_devices, session_version) VALUES(?, ?, ?, 1, ?, 1) "
                        "ON CONFLICT(username) DO NOTHING",
                        (t_user, generate_password_hash(t_pw), t_role, t_max),
                    )

        defaults = [
            ("OG Gang", 6255, 1),
            ("Slab 1", 6555, 1),
            ("Slab 2", 6777, 1),
            ("Couple", None, 1),
            ("Patan", None, 1),
            ("Santa's Special", 6222, 0),
            ("Santa's Special Couple", 13999, 0),
        ]
        for name, price, default_open in defaults:
            badge, subj, body = DEFAULT_SLAB_EMAILS[name]
            con.execute(
                """
                INSERT INTO slabs(name, price, is_open, email_badge, email_subject, email_body)
                VALUES(?, ?, ?, ?, ?, ?)
                ON CONFLICT(name) DO NOTHING
                """,
                (name, price, default_open, badge, subj, body),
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

        santa_migrated = con.execute(
            "SELECT value FROM app_settings WHERE key = 'santa_special_slab_migrated_v1'"
        ).fetchone()
        if not santa_migrated or str(santa_migrated["value"] or "") != "1":
            migrate_santa_special_slabs(con)
            con.execute(
                """
                INSERT INTO app_settings(key, value) VALUES('santa_special_slab_migrated_v1', '1')
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """
            )

        slab2_migrated = con.execute(
            "SELECT value FROM app_settings WHERE key = 'slab_2_6777_migrated_v1'"
        ).fetchone()
        if not slab2_migrated or str(slab2_migrated["value"] or "") != "1":
            migrate_slab_2_6777_entries(con)
            con.execute(
                """
                INSERT INTO app_settings(key, value) VALUES('slab_2_6777_migrated_v1', '1')
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """
            )


def invalidate_settings_cache() -> None:
    with _SETTINGS_LOCK:
        _SETTINGS_CACHE["loaded_at"] = 0.0
        _SETTINGS_CACHE["data"] = {}


def _all_settings_cached() -> dict[str, str]:
    db_key = get_database_url() or str(DB_PATH)
    now = time.monotonic()
    with _SETTINGS_LOCK:
        if (
            _SETTINGS_CACHE["db_key"] == db_key
            and (now - float(_SETTINGS_CACHE["loaded_at"])) < _SETTINGS_TTL_SEC
        ):
            return dict(_SETTINGS_CACHE["data"])

    with db_conn() as con:
        rows = con.execute("SELECT key, value FROM app_settings").fetchall()
    data = {str(r["key"]): str(r["value"]) for r in rows}
    with _SETTINGS_LOCK:
        _SETTINGS_CACHE["db_key"] = db_key
        _SETTINGS_CACHE["loaded_at"] = time.monotonic()
        _SETTINGS_CACHE["data"] = data
    return dict(data)


def get_setting(key: str, default: str = "") -> str:
    return _all_settings_cached().get(key, default)


def set_setting(key: str, value: str) -> None:
    with db_conn() as con:
        con.execute(
            "INSERT INTO app_settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
    invalidate_settings_cache()


def delete_setting(key: str) -> None:
    with db_conn() as con:
        con.execute("DELETE FROM app_settings WHERE key = ?", (key,))
    invalidate_settings_cache()


_AUDIT_LISTENERS: list[Any] = []


def register_audit_listener(fn: Any) -> None:
    """Register a callback notified whenever record_audit commits a new entry."""
    if fn not in _AUDIT_LISTENERS:
        _AUDIT_LISTENERS.append(fn)


def record_audit(
    actor: str,
    action: str,
    target: str = "",
    details: str = "",
    con: Any = None,
) -> None:
    """Persist an audit trail event cleanly, reusing an open connection when provided."""
    try:
        clean_actor = (actor or "system")[:80]
        clean_action = (action or "event")[:120]
        clean_target = (target or "")[:160]
        clean_details = (details or "")[:500]
        created_at = now_ist_iso()
        params = (clean_actor, clean_action, clean_target, clean_details, created_at)
        sql = "INSERT INTO audit_logs (actor, action, target, details, created_at) VALUES (?, ?, ?, ?, ?) RETURNING id"
        audit_id = 0
        if con is not None:
            row = con.execute(sql, params).fetchone()
            audit_id = int(row["id"] or 0) if row else 0
        else:
            with db_conn() as own_con:
                row = own_con.execute(sql, params).fetchone()
                audit_id = int(row["id"] or 0) if row else 0

        if _AUDIT_LISTENERS:
            payload = {
                "id": audit_id,
                "actor": clean_actor,
                "action": clean_action,
                "target": clean_target,
                "details": clean_details,
                "created_at": created_at,
            }
            for fn in list(_AUDIT_LISTENERS):
                try:
                    fn(payload)
                except Exception:
                    pass
    except Exception:
        pass
