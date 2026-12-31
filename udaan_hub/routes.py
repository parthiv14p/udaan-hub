from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import os
import queue
import re
import secrets
import shutil
import sqlite3
import tempfile
import threading
import time
import traceback
import zipfile
from functools import wraps
from pathlib import Path
from typing import Any
from urllib.parse import quote

from markupsafe import escape
import qrcode
from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    flash,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    send_file,
    send_from_directory,
    session,
    stream_with_context,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

from .config import DEVELOPER_WATERMARK, SLAB_SOURCES, STATIC_DIR, UPLOAD_DIR, get_server_host_port
from . import db as _db_mod
from .db import (
    db_conn,
    delete_setting,
    format_ist_display,
    get_database_url,
    get_setting,
    init_db,
    now_ist,
    now_ist_iso,
    record_audit,
    release_request_pg_conn,
    run_db_retry,
    set_setting,
)
from .excel_export import render_excel_workbook
from .pdf_report import render_single_invoice_vector_pdf
from .realtime import broker, format_admin_alert, publish_event, send_external_push_alert
from .services import (
    batch_run_payment_ocr,
    build_confirmation_email,
    build_group_breakdowns,
    build_invoice_email,
    build_upi_uri,
    clean_contact_value,
    configured_sources,
    export_backup_zip_bytes,
    extract_pdf_text_lightweight,
    find_sources_for_token,
    format_catering_report,
    format_food_label,
    format_zone_label,
    generate_invoice_number,
    get_invoice_settings,
    get_lan_urls,
    get_public_base_url,
    get_uploaded_file,
    import_registrations_csv,
    inspect_google_sheet,
    legacy_connection_info,
    normalize_phone_digits,
    parse_invoice_text,
    reconcile_bank_statement_csv,
    render_colorful_report_pdf,
    render_invoice_static_qr_png,
    render_multi_section_pdf,
    render_pass_receipt_png,
    render_upi_qr_png,
    restore_backup_zip_file,
    run_payment_ocr,
    save_avatar_upload,
    save_upload,
    send_invoice_email,
    send_payment_confirmation,
    send_test_invoice_email,
    source_config,
    sync_google_sheets,
    sync_invoice_to_registration,
    sync_one_google_sheet,
    tunnel_manager,
)

bp = Blueprint("main", __name__)

EXPENSE_CATEGORIES = (
    "Venue",
    "Food & Catering",
    "Sound & DJ",
    "Printing & Kits",
    "Decor & Stage",
    "Travel & Logistics",
    "Marketing & Media",
    "Miscellaneous",
)

SPONSOR_TIERS = (
    "Title Sponsor",
    "Platinum Sponsor",
    "Gold Sponsor",
    "Silver Sponsor",
    "Food & Beverage Partner",
    "Gift / Kit Partner",
    "Stall / Expo",
    "Cash Contribution",
    "Other",
)

ROLE_LABELS = {
    "admin": "Admin (Full Access)",
    "finance": "Financer (Add / Update Money Only)",
    "viewer": "Viewer (BoD Read-Only)",
    "visitor": "Visitor (Explore Only · No Edits or Downloads)",
}


def _csv_safe(vals: list[Any]) -> list[Any]:
    """Prefix text cells that a spreadsheet would otherwise execute as a formula."""
    return ["'" + v if isinstance(v, str) and re.match(r"[=@\t]|[+-](?![\d ]+$)", v) else v for v in vals]


def _send_no_cache_file(
    buf: io.BytesIO,
    *,
    mimetype: str | None = None,
    download_name: str,
    as_attachment: bool = True,
):
    kwargs: dict[str, Any] = {"as_attachment": as_attachment, "download_name": download_name}
    if mimetype:
        kwargs["mimetype"] = mimetype
    resp = make_response(send_file(buf, **kwargs))
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    return resp


def _actor_name() -> str:
    return str(session.get("username") or "admin")


_MAIN_REG_COND = "COALESCE(r.is_patan, 0) IN (0, 2)"
_PATAN_REG_COND = "COALESCE(r.is_patan, 0) IN (1, 2)"
_MAIN_VISIBLE_SLABS_COND = (
    "((LOWER(s.name) != 'patan' AND (s.is_open = 1 OR LOWER(s.name) NOT LIKE '%santa%')) OR EXISTS ("
    "SELECT 1 FROM registrations r2 WHERE r2.slab_id = s.id AND COALESCE(r2.is_patan, 0) IN (0, 2)))"
)


def _after_reg_redirect(fallback: str) -> str:
    explicit = _safe_next_url(request.form.get("next"), "")
    if explicit:
        return explicit
    ref = (request.referrer or "").strip()
    if "/patan" in ref:
        return url_for("main.patan_section")
    return fallback


def _fetch_patan_summary(con: Any) -> dict[str, int]:
    row = con.execute(
        f"""
        SELECT
            COUNT(*) AS total,
            COALESCE(SUM(CASE WHEN r.payment_status != 'Rejected' THEN COALESCE(r.guest_count, 1) ELSE 0 END), 0) AS headcount,
            COALESCE(SUM(CASE WHEN r.payment_status = 'Paid' THEN 1 ELSE 0 END), 0) AS paid,
            COALESCE(SUM(CASE WHEN r.payment_status = 'Pending' THEN 1 ELSE 0 END), 0) AS pending,
            COALESCE(SUM(CASE WHEN r.payment_status = 'Rejected' THEN 1 ELSE 0 END), 0) AS rejected,
            COALESCE(SUM(CASE WHEN r.checked_in = 1 THEN 1 ELSE 0 END), 0) AS checked_in,
            COALESCE(SUM(CASE WHEN r.payment_status = 'Paid' THEN COALESCE(r.amount, s.price, 0) ELSE 0 END), 0) AS paid_amount,
            COALESCE(SUM(CASE WHEN r.payment_status = 'Pending' THEN COALESCE(r.amount, s.price, 0) ELSE 0 END), 0) AS pending_amount,
            COALESCE(SUM(CASE WHEN r.payment_status != 'Rejected' THEN COALESCE(r.amount, s.price, 0) ELSE 0 END), 0) AS expected_amount,
            COALESCE(SUM(CASE WHEN r.payment_status = 'Paid' AND (r.email_sent_at IS NULL OR r.email_sent_at = '') AND TRIM(COALESCE(r.email, '')) != '' THEN 1 ELSE 0 END), 0) AS missing_emails,
            COALESCE(SUM(CASE WHEN COALESCE(r.is_patan, 0) = 1 THEN 1 ELSE 0 END), 0) AS separate_count,
            COALESCE(SUM(CASE WHEN COALESCE(r.is_patan, 0) = 1 AND r.payment_status != 'Rejected' THEN COALESCE(r.guest_count, 1) ELSE 0 END), 0) AS separate_heads,
            COALESCE(SUM(CASE WHEN COALESCE(r.is_patan, 0) = 1 AND r.payment_status = 'Paid' THEN COALESCE(r.amount, s.price, 0) ELSE 0 END), 0) AS separate_paid_amount,
            COALESCE(SUM(CASE WHEN COALESCE(r.is_patan, 0) = 1 AND r.payment_status = 'Pending' THEN COALESCE(r.amount, s.price, 0) ELSE 0 END), 0) AS separate_pending_amount,
            COALESCE(SUM(CASE WHEN COALESCE(r.is_patan, 0) = 2 THEN 1 ELSE 0 END), 0) AS shared_count,
            COALESCE(SUM(CASE WHEN COALESCE(r.is_patan, 0) = 2 AND r.payment_status != 'Rejected' THEN COALESCE(r.guest_count, 1) ELSE 0 END), 0) AS shared_heads,
            COALESCE(SUM(CASE WHEN COALESCE(r.is_patan, 0) = 2 AND r.payment_status = 'Paid' THEN COALESCE(r.amount, s.price, 0) ELSE 0 END), 0) AS shared_paid_amount,
            COALESCE(SUM(CASE WHEN COALESCE(r.is_patan, 0) = 2 AND r.payment_status = 'Pending' THEN COALESCE(r.amount, s.price, 0) ELSE 0 END), 0) AS shared_pending_amount
        FROM registrations r
        LEFT JOIN slabs s ON s.id = r.slab_id
        WHERE {_PATAN_REG_COND}
        """
    ).fetchone()
    keys = (
        "total",
        "headcount",
        "paid",
        "pending",
        "rejected",
        "checked_in",
        "paid_amount",
        "pending_amount",
        "expected_amount",
        "missing_emails",
        "separate_count",
        "separate_heads",
        "separate_paid_amount",
        "separate_pending_amount",
        "shared_count",
        "shared_heads",
        "shared_paid_amount",
        "shared_pending_amount",
    )
    if not row:
        out = {k: 0 for k in keys}
        out["paid_pct"] = 0
        return out
    out = {k: int(row[k] or 0) for k in keys}
    exp = out["expected_amount"]
    out["paid_pct"] = int(round((out["paid_amount"] / exp) * 100)) if exp > 0 else (100 if out["paid"] > 0 and out["pending"] == 0 else 0)
    return out


def _load_expense_budgets() -> dict[str, int]:
    try:
        raw = json.loads(get_setting("expense_budgets", "{}") or "{}")
        if isinstance(raw, dict):
            return {
                str(k): max(0, int(v))
                for k, v in raw.items()
                if str(k) in EXPENSE_CATEGORIES and str(v).isdigit() and int(v) > 0
            }
    except Exception:
        pass
    return {}


def _attach_duplicate_flags(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    phone_counts: dict[str, int] = {}
    utr_counts: dict[str, int] = {}
    invoice_phones: set[str] = set()
    for item in rows:
        p = normalize_phone_digits(item.get("phone") or "")
        if p:
            phone_counts[p] = phone_counts.get(p, 0) + 1
            if str(item.get("source_key") or "").startswith("invoice:"):
                invoice_phones.add(p)
        u = (item.get("ocr_reference") or "").strip()
        if u:
            utr_counts[u] = utr_counts.get(u, 0) + 1
    for item in rows:
        p = normalize_phone_digits(item.get("phone") or "")
        u = (item.get("ocr_reference") or "").strip()
        is_inv = str(item.get("source_key") or "").startswith("invoice:")
        item["dup_phone"] = bool(p and phone_counts.get(p, 0) > 1)
        item["dup_utr"] = bool(u and utr_counts.get(u, 0) > 1)
        item["dup_invoice"] = bool(p and (p in invoice_phones) and phone_counts.get(p, 0) > 1 and not is_inv)
    return rows


def _safe_next_url(next_val: str | None, fallback: str) -> str:
    val = (next_val or "").strip()
    if val.startswith("/") and not val.startswith("//"):
        return val
    return fallback


def _is_unclaimed_row(row: dict[str, Any] | Any) -> bool:
    keys = set(row.keys()) if hasattr(row, "keys") else set()
    name = str(row["name"] if "name" in keys else "").strip().lower()
    phone = str(row["phone"] if "phone" in keys else "")
    return name == "unclaimed payment" or not normalize_phone_digits(phone)


def _get_upi_settings() -> dict[str, str]:
    return {
        "upi_vpa": get_setting("upi_vpa", "").strip(),
        "upi_payee_name": (get_setting("upi_payee_name", "").strip() or "UDAAN HIGH FIVE"),
    }


def _attach_action_metadata(rows: list[dict[str, Any]], upi: dict[str, str]) -> list[dict[str, Any]]:
    vpa = upi.get("upi_vpa", "")
    payee = upi.get("upi_payee_name", "UDAAN HIGH FIVE")
    for item in rows:
        digits = normalize_phone_digits(item.get("phone") or "")
        eff_amt = item.get("amount") if item.get("amount") is not None else item.get("slab_price")
        item["effective_amount"] = eff_amt
        item["is_unclaimed"] = _is_unclaimed_row(item)
        amt_txt = f"₹{int(eff_amt):,}" if eff_amt is not None and eff_amt != "" else "TBD"
        slab_name = item.get("slab_name") or "Registration"
        rid = int(item["id"])
        if item.get("payment_status") == "Paid":
            msg = (
                f"Hello {item['name']}, your UDAAN : HIGH FIVE {slab_name} payment ({amt_txt}) is CONFIRMED! "
                f"Pass ID: UDAAN-{rid:04d} · Zone: {format_zone_label(item.get('zone'))} · Food: {format_food_label(item.get('food'))}. "
                f"See you in Jaisalmer!"
            )
        elif vpa and item.get("payment_status") == "Pending":
            upi_link = build_upi_uri(vpa, payee, eff_amt, rid, item.get("name") or "")
            msg = (
                f"Hello {item['name']}, your UDAAN : HIGH FIVE ({slab_name}) registration UDAAN-{rid:04d} "
                f"payment of {amt_txt} is pending. Please pay exact amount via UPI ID: {vpa} ({upi_link}) and share screenshot/UTR here."
            )
        else:
            msg = (
                f"Hello {item['name']}, your UDAAN : HIGH FIVE registration UDAAN-{rid:04d} "
                f"payment status is {item.get('payment_status') or 'Pending'} ({amt_txt})."
            )
        item["share_text"] = msg
        item["wa_url"] = f"https://wa.me/{digits}?text={quote(msg)}" if digits else ""
    return rows


def _build_merge_targets(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    targets = []
    for item in rows:
        eff_amt = item.get("amount") if item.get("amount") is not None else item.get("slab_price")
        targets.append(
            {
                "id": int(item["id"]),
                "name": item.get("name") or "",
                "phone": item.get("phone") or "",
                "slab_id": int(item["slab_id"]),
                "slab_name": item.get("slab_name") or "",
                "amount": eff_amt,
                "payment_status": item.get("payment_status") or "Pending",
                "ocr_reference": item.get("ocr_reference") or "",
                "is_unclaimed": _is_unclaimed_row(item),
            }
        )
    # Show named participants first so claiming Unclaimed Payments defaults cleanly to real guests
    targets.sort(key=lambda t: (1 if t["is_unclaimed"] else 0, -t["id"]))
    return targets


def _classify_audit_category(action: str) -> str:
    al = (action or "").lower()
    if "sponsorship" in al:
        return "Sponsorships"
    if "expense" in al or "budget" in al:
        return "Expenses"
    if any(k in al for k in ("payment", "ocr", "unclaimed", "confirmation", "emailed", "approved", "invoice")):
        return "Payments"
    if any(k in al for k in ("bod", "team", "phone", "password", "signed", "login", "unauthorized", "backup", "url", "upi", "slab")):
        return "Team"
    if "sync" in al:
        return "Sync"
    return "Registrations"


def _is_json_request() -> bool:
    return (
        request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or "application/json" in (request.headers.get("Accept") or "")
        or request.path.startswith("/api/")
    )


def csrf_token() -> str:
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(24)
    return session["csrf"]


def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("user_id"):
            if _is_json_request():
                return jsonify({"ok": False, "error": "Authentication required."}), 401
            return redirect(url_for("main.login", next=request.path))
        return fn(*args, **kwargs)

    return wrapper


def role_required(*allowed_roles: str):
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            role = str(session.get("role") or "viewer").strip().lower()
            if role not in allowed_roles:
                msg = "You do not have permission for this action."
                if _is_json_request():
                    return jsonify({"ok": False, "error": msg}), 403
                return render_template("error.html", code=403, message=msg), 403
            return fn(*args, **kwargs)

        return wrapper

    return decorator


@bp.before_app_request
def protect_mutations():
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        # Apps Script webhook authenticates via its own private ACCESS_TOKEN instead of browser session CSRF.
        if request.path == "/api/google-webhook":
            return
        sent = request.form.get("_csrf", "") or request.headers.get("X-CSRF-Token", "")
        if not sent and request.is_json:
            body = request.get_json(silent=True) or {}
            sent = body.get("_csrf", "")
        if not sent or sent != session.get("csrf"):
            msg = "Security token missing or expired. Refresh the page and try again."
            if request.path in {"/login", "/signup"} and not _is_json_request():
                session["csrf"] = secrets.token_urlsafe(24)
                flash("Login session refreshed — please submit again.", "error")
                return redirect(url_for("main.signup" if request.path == "/signup" else "main.login"))
            if _is_json_request():
                return jsonify({"ok": False, "error": msg}), 400
            abort(400, msg)


_LOGIN_FAIL_LOCK = threading.Lock()
_LOGIN_FAILS: dict[str, list[float]] = {}
_LOGIN_WINDOW_SEC = 900.0
_LOGIN_MAX_ATTEMPTS = 5


def _client_ip() -> str:
    return (request.headers.get("X-Forwarded-For") or request.remote_addr or "0.0.0.0").split(",")[0].strip()[:64]


def _device_label_from_ua(ua: str) -> str:
    low = (ua or "").lower()
    if "iphone" in low:
        return "iPhone (App/Safari)"
    if "ipad" in low:
        return "iPad"
    if "android" in low:
        return "Android Phone"
    if "windows" in low:
        return "Windows PC"
    if "macintosh" in low or "mac os" in low:
        return "Mac"
    return "Web Browser"


def _hash_device_token(raw: str) -> str:
    return hashlib.sha256((raw or "").encode("utf-8")).hexdigest()


def _is_login_rate_limited(ip: str, username: str) -> bool:
    now = time.monotonic()
    cutoff = now - _LOGIN_WINDOW_SEC
    keys = (f"{ip}|{username.lower()}", f"ip:{ip}")
    with _LOGIN_FAIL_LOCK:
        for idx, k in enumerate(keys):
            recent = [t for t in _LOGIN_FAILS.get(k, []) if t > cutoff]
            if recent:
                _LOGIN_FAILS[k] = recent
            else:
                _LOGIN_FAILS.pop(k, None)
            limit = _LOGIN_MAX_ATTEMPTS if idx == 0 else _LOGIN_MAX_ATTEMPTS * 3
            if len(recent) >= limit:
                return True
    return False


def _record_login_failure(ip: str, username: str) -> None:
    now = time.monotonic()
    cutoff = now - _LOGIN_WINDOW_SEC
    with _LOGIN_FAIL_LOCK:
        for k in (f"{ip}|{username.lower()}", f"ip:{ip}"):
            recent = [t for t in _LOGIN_FAILS.get(k, []) if t > cutoff]
            recent.append(now)
            _LOGIN_FAILS[k] = recent


def _clear_login_failures(ip: str, username: str) -> None:
    with _LOGIN_FAIL_LOCK:
        _LOGIN_FAILS.pop(f"{ip}|{username.lower()}", None)


_SESSION_CACHE_LOCK = threading.Lock()
_SESSION_CACHE: dict[tuple[str, int], tuple[str, int, int, float]] = {}
_SESSION_CACHE_TTL_SEC = 4.0
_BADGES_CACHE_LOCK = threading.Lock()
_BADGES_CACHE: dict[str, Any] = {"key": None, "badges": {"pending": 0, "total": 0, "checked_in": 0}}
_PROFILE_CACHE_LOCK = threading.Lock()
_PROFILE_CACHE: dict[tuple[str, int], tuple[dict[str, Any], float]] = {}


def _current_db_key() -> str:
    return get_database_url() or str(_db_mod.DB_PATH)


def _invalidate_user_cache(uid: int | None = None) -> None:
    with _SESSION_CACHE_LOCK:
        if uid is None:
            _SESSION_CACHE.clear()
        else:
            for k in [k for k in _SESSION_CACHE if k[1] == int(uid)]:
                _SESSION_CACHE.pop(k, None)
    with _PROFILE_CACHE_LOCK:
        if uid is None:
            _PROFILE_CACHE.clear()
        else:
            for k in [k for k in _PROFILE_CACHE if k[1] == int(uid)]:
                _PROFILE_CACHE.pop(k, None)


def _clean_instagram_handle(raw: str) -> str:
    txt = (raw or "").strip()
    if not txt:
        return ""
    if "instagram.com/" in txt.lower():
        txt = txt.split("instagram.com/", 1)[1]
    txt = txt.split("?", 1)[0].split("#", 1)[0].strip().strip("/").lstrip("@")
    txt = re.sub(r"[^A-Za-z0-9._]", "", txt)
    return txt[:40]


def _format_user_profile(row: Any) -> dict[str, Any]:
    d = dict(row)
    keys = set(d.keys())
    username = str(d.get("username") or "user")
    role = str(d.get("role") or "viewer")
    raw_dn = str(d.get("display_name") or "").strip() if "display_name" in keys else ""
    display_name = raw_dn or username.replace("_", " ").replace(".", " ").title()
    parts = [p for p in display_name.split() if p]
    if len(parts) >= 2:
        initials = (parts[0][0] + parts[1][0]).upper()
    elif parts:
        initials = parts[0][:2].upper()
    else:
        initials = username[:2].upper() or "U"
    designation = (str(d.get("designation") or "").strip() if "designation" in keys else "") or ROLE_LABELS.get(role, role.title())
    bio = str(d.get("bio") or "").strip() if "bio" in keys else ""
    phone = str(d.get("phone") or "").strip() if "phone" in keys else ""
    ig = _clean_instagram_handle(str(d.get("instagram_handle") or "") if "instagram_handle" in keys else "")
    avatar_file = str(d.get("avatar_file") or "").strip() if "avatar_file" in keys else ""
    avatar_url = url_for("main.uploaded_file", filename=avatar_file) if avatar_file else ""
    return {
        "id": int(d["id"]),
        "username": username,
        "role": role,
        "role_label": ROLE_LABELS.get(role, role.title()),
        "is_active": int(d["is_active"] if d.get("is_active") is not None else 1),
        "max_devices": int(d.get("max_devices") or 0),
        "display_name": display_name,
        "raw_display_name": raw_dn,
        "designation": designation,
        "bio": bio,
        "phone": phone,
        "wa_phone": normalize_phone_digits(phone),
        "instagram_handle": ig,
        "instagram_url": f"https://instagram.com/{ig}" if ig else "",
        "avatar_file": avatar_file,
        "avatar_url": avatar_url,
        "initials": initials,
    }


@bp.before_app_request
def enforce_active_session():
    uid = session.get("user_id")
    if not uid:
        return
    if request.path.startswith("/static/") or request.path in ("/health", "/login", "/signup", "/logout", "/service-worker.js", "/manifest.webmanifest"):
        return
    uid_int = int(uid)
    db_key = _current_db_key()
    use_cache = not current_app.config.get("TESTING", False)
    u_row: tuple[str, int, int] | None = None
    if use_cache:
        now = time.monotonic()
        with _SESSION_CACHE_LOCK:
            cached = _SESSION_CACHE.get((db_key, uid_int))
            if cached and (now - cached[3]) < _SESSION_CACHE_TTL_SEC:
                u_row = (cached[0], cached[1], cached[2])
    if u_row is None:
        def _fetch_u():
            with db_conn() as con:
                return con.execute(
                    "SELECT id, role, is_active, session_version FROM users WHERE id = ?",
                    (uid_int,),
                ).fetchone()

        u = run_db_retry(_fetch_u)
        if u:
            u_row = (
                str(u["role"] or "viewer").strip().lower(),
                int(u["is_active"] if u["is_active"] is not None else 1),
                int(u["session_version"] or 1),
            )
            if use_cache:
                with _SESSION_CACHE_LOCK:
                    _SESSION_CACHE[(db_key, uid_int)] = (*u_row, time.monotonic())
    if (
        not u_row
        or not u_row[1]
        or int(session.get("sv") or 1) != u_row[2]
    ):
        _invalidate_user_cache(uid_int)
        session.clear()
        if _is_json_request():
            return jsonify({"ok": False, "error": "Session expired or access paused. Sign in again."}), 401
        flash("Your session expired or access was updated. Contact Parthiv (Admin & Creator of this software) if needed.", "error")
        return redirect(url_for("main.login"))
    session["role"] = u_row[0]


@bp.teardown_app_request
def teardown_request_db(_exc: BaseException | None = None) -> None:
    release_request_pg_conn()


@bp.after_app_request
def optimize_http_response(response: Response) -> Response:
    if request.path.startswith("/static/"):
        response.headers.setdefault("Cache-Control", "public, max-age=604800")
    elif request.path.startswith("/uploads/") or request.path.startswith("/qr/"):
        response.headers.setdefault("Cache-Control", "private, max-age=3600")

    if (
        response.direct_passthrough
        or response.status_code != 200
        or response.mimetype == "text/event-stream"
        or "Content-Encoding" in response.headers
    ):
        return response

    accept_enc = request.headers.get("Accept-Encoding", "").lower()
    if "gzip" not in accept_enc:
        return response

    mime = (response.mimetype or "").lower()
    compressible = mime.startswith("text/") or mime in (
        "application/json",
        "application/javascript",
        "application/manifest+json",
        "image/svg+xml",
    )
    if not compressible:
        return response

    raw = response.get_data()
    if len(raw) < 512:
        return response

    compressed = gzip.compress(raw, compresslevel=5)
    if len(compressed) >= len(raw):
        return response

    response.set_data(compressed)
    response.headers["Content-Encoding"] = "gzip"
    response.headers["Content-Length"] = str(len(compressed))
    vary = response.headers.get("Vary", "")
    if "accept-encoding" not in vary.lower():
        response.headers["Vary"] = f"{vary}, Accept-Encoding".strip(", ")
    return response


@bp.app_context_processor
def inject_globals():
    _, port = get_server_host_port()
    badges = {"pending": 0, "total": 0, "checked_in": 0, "patan_total": 0, "patan_pending": 0}
    if session.get("user_id"):
        db_key = _current_db_key()
        cache_key = f"{db_key}|{broker.version}"
        use_cache = not current_app.config.get("TESTING", False)
        hit = None
        if use_cache:
            with _BADGES_CACHE_LOCK:
                if _BADGES_CACHE["key"] == cache_key:
                    hit = dict(_BADGES_CACHE["badges"])
        if hit is not None:
            badges = hit
        else:
            try:
                with db_conn() as con:
                    row = con.execute(
                        """
                        SELECT
                            COALESCE(SUM(CASE WHEN COALESCE(is_patan, 0) IN (0, 2) THEN 1 ELSE 0 END), 0) AS total,
                            COALESCE(SUM(CASE WHEN COALESCE(is_patan, 0) IN (0, 2) AND payment_status = 'Pending' THEN 1 ELSE 0 END), 0) AS pending,
                            COALESCE(SUM(CASE WHEN checked_in = 1 THEN 1 ELSE 0 END), 0) AS checked_in,
                            COALESCE(SUM(CASE WHEN COALESCE(is_patan, 0) IN (1, 2) THEN 1 ELSE 0 END), 0) AS patan_total,
                            COALESCE(SUM(CASE WHEN COALESCE(is_patan, 0) IN (1, 2) AND payment_status = 'Pending' THEN 1 ELSE 0 END), 0) AS patan_pending
                        FROM registrations
                        """
                    ).fetchone()
                    if row:
                        badges = {
                            "total": int(row["total"] or 0),
                            "pending": int(row["pending"] or 0),
                            "checked_in": int(row["checked_in"] or 0),
                            "patan_total": int(row["patan_total"] or 0),
                            "patan_pending": int(row["patan_pending"] or 0),
                        }
                        if use_cache:
                            with _BADGES_CACHE_LOCK:
                                _BADGES_CACHE["key"] = cache_key
                                _BADGES_CACHE["badges"] = dict(badges)
            except Exception:
                pass

    current_profile: dict[str, Any] = {
        "username": session.get("username", "admin"),
        "display_name": str(session.get("username", "admin")).title(),
        "designation": ROLE_LABELS.get(str(session.get("role") or "admin"), "Admin"),
        "avatar_url": "",
        "initials": str(session.get("username", "U"))[:2].upper(),
    }
    if session.get("user_id"):
        uid_int = int(session["user_id"])
        db_key = _current_db_key()
        use_cache = not current_app.config.get("TESTING", False)
        p_hit = None
        if use_cache:
            now_mono = time.monotonic()
            with _PROFILE_CACHE_LOCK:
                c = _PROFILE_CACHE.get((db_key, uid_int))
                if c and (now_mono - c[1]) < 8.0:
                    p_hit = dict(c[0])
        if p_hit is not None:
            current_profile = p_hit
        else:
            try:
                with db_conn() as con:
                    u_prof = con.execute(
                        "SELECT id, username, role, is_active, max_devices, display_name, designation, bio, phone, instagram_handle, avatar_file FROM users WHERE id = ?",
                        (uid_int,),
                    ).fetchone()
                    if u_prof:
                        current_profile = _format_user_profile(u_prof)
                        if use_cache:
                            with _PROFILE_CACHE_LOCK:
                                _PROFILE_CACHE[(db_key, uid_int)] = (dict(current_profile), time.monotonic())
            except Exception:
                pass

    cur_role = str(session.get("role") or "viewer").strip().lower() if session.get("user_id") else "viewer"
    is_admin = cur_role == "admin"
    need_network_meta = (
        is_admin
        and request.endpoint in ("main.account", "main.google_sync", "main.passes", "main.desk")
    )
    sync_at = ""
    sync_status = ""
    sync_msg = ""
    if is_admin:
        try:
            sync_at = get_setting("last_sync_at", "")
            sync_status = get_setting("last_sync_status", "")
            sync_msg = get_setting("last_sync_message", "")
        except Exception:
            pass
    return {
        "csrf": csrf_token(),
        "now": now_ist().strftime("%d %b %Y, %I:%M %p"),
        "badges": badges,
        "current_user": session.get("username", "admin"),
        "current_role": cur_role,
        "current_profile": current_profile,
        "last_sync_at": sync_at,
        "last_sync_status": sync_status,
        "last_sync_message": sync_msg,
        "tunnel_state": tunnel_manager.state(include_available=need_network_meta),
        "lan_urls": get_lan_urls(port) if need_network_meta else [],
        "public_url": get_public_base_url(request.url_root, port) if need_network_meta else "",
        "realtime_version": broker.version,
        "dev_watermark": DEVELOPER_WATERMARK,
    }


@bp.app_template_filter("wa_phone")
def wa_phone_filter(phone: str) -> str:
    return normalize_phone_digits(phone)


@bp.app_template_filter("inr")
def inr_filter(amount: Any) -> str:
    if amount is None or amount == "":
        return "TBD"
    try:
        return f"₹{int(amount):,}"
    except (TypeError, ValueError):
        return str(amount)


@bp.app_template_filter("ist")
def ist_filter(raw: Any) -> str:
    return format_ist_display(raw)


@bp.app_template_filter("zone_label")
def zone_label_filter(val: str | None) -> str:
    return format_zone_label(val)


@bp.app_template_filter("food_label")
def food_label_filter(val: str | None) -> str:
    return format_food_label(val)


@bp.app_template_filter("initials")
def initials_filter(name: Any) -> str:
    words = [w for w in str(name or "").split() if w]
    if not words:
        return "U"
    if len(words) > 1:
        return (words[0][:1] + words[1][:1]).upper()
    return (words[0][:2] if len(words[0]) > 1 else words[0][:1]).upper()


@bp.app_errorhandler(500)
def handle_internal_error(exc: BaseException):
    try:
        release_request_pg_conn()
    except Exception:
        pass
    real_exc = getattr(exc, "original_exception", None) or exc
    print(f"[UDAAN HUB] Unhandled 500 error on {request.path}: {type(real_exc).__name__}: {real_exc}")
    tb_txt = "".join(traceback.format_exception(type(real_exc), real_exc, real_exc.__traceback__))
    print(tb_txt)
    is_admin = bool(session.get("user_id")) and str(session.get("role") or "").strip().lower() == "admin"
    detail = f"{type(real_exc).__name__}: {str(real_exc)[:180]}" if is_admin else ""
    if _is_json_request() or request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": f"Server error: {type(real_exc).__name__}. Check Render logs for details."}), 500
    # Render in place: redirecting to the dashboard loops forever when the dashboard itself is failing.
    msg = "Something went wrong while loading this page. Please try again in a moment."
    try:
        return render_template("error.html", code=500, message=msg, error_detail=detail), 500
    except Exception:
        extra = f"<pre>{escape(detail)}</pre>" if detail else ""
        return Response(f"<h1>Error 500</h1><p>{msg}</p>{extra}", status=500, mimetype="text/html")


@bp.get("/health")
def health():
    return jsonify({"ok": True, "app": "udaan-hub", "version": broker.version})


@bp.get("/internal/bring-to-front")
def internal_bring_to_front():
    if (
        request.remote_addr not in ("127.0.0.1", "::1")
        or request.headers.get("X-Forwarded-For")
        or request.headers.get("CF-Connecting-IP")
    ):
        abort(403)
    restore_fn = current_app.config.get("DESKTOP_RESTORE_FN")
    if callable(restore_fn):
        restore_fn()
        return jsonify({"ok": True, "focused": True})
    return jsonify({"ok": True, "focused": False})


@bp.get("/service-worker.js")
def service_worker():
    response = send_from_directory(STATIC_DIR, "sw.js", mimetype="application/javascript")
    response.headers["Service-Worker-Allowed"] = "/"
    response.headers["Cache-Control"] = "no-cache"
    return response


@bp.get("/manifest.webmanifest")
def webmanifest():
    response = send_from_directory(STATIC_DIR, "manifest.webmanifest", mimetype="application/manifest+json")
    response.headers["Cache-Control"] = "no-cache"
    return response


def _safe_login_next(raw_next: str | None) -> str:
    nxt = (raw_next or "").strip()
    if nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt:
        return nxt
    return ""


def _is_next_allowed_for_role(next_path: str, role: str) -> bool:
    """Prevent post-login/signup redirects to pages the signed-in role cannot open."""
    if not next_path:
        return False
    clean = next_path.split("?", 1)[0].split("#", 1)[0].lower()
    if clean in {"", "/login", "/signup", "/logout"}:
        return False
    r = str(role or "viewer").strip().lower()
    if r == "admin":
        return True
    admin_only_prefixes = (
        "/account",
        "/slabs",
        "/google-sync",
        "/invoices",
        "/activity",
        "/desk",
        "/operations",
        "/passes",
        "/announcements",
        "/registrations/new",
        "/registrations/import",
        "/payments/reconcile",
        "/payments/unclaimed",
        "/payments/send-missing-emails",
        "/api/",
        "/backup.zip",
    )
    if any(clean == p or clean.startswith(p + "/") for p in admin_only_prefixes):
        return False
    if r == "visitor":
        visitor_blocked_prefixes = (
            "/reports.",
            "/reports/",
            "/exports",
            "/export/",
            "/patan.pdf",
            "/patan.csv",
            "/patan.xlsx",
            "/expenses.pdf",
            "/expenses.csv",
            "/sponsorships.pdf",
            "/sponsorships.csv",
            "/rooms.pdf",
            "/rooms.csv",
            "/travel.pdf",
            "/financial-report",
            "/uploads/",
            "/qr/",
        )
        if any(clean.startswith(p) for p in visitor_blocked_prefixes):
            return False
    if r == "finance" and (clean.startswith("/rooms") or clean.startswith("/travel")):
        return False
    return True


def _normalize_signup_username(raw_name: str) -> str:
    low = (raw_name or "").strip().lower()
    cleaned = re.sub(r"[^a-z0-9_.-]+", "_", low).strip("._-")
    return cleaned[:32]


def _handle_visitor_signup():
    raw_input = request.form.get("username", "").strip()
    username = _normalize_signup_username(raw_input)
    raw_dname = request.form.get("display_name", "").strip()[:60]
    display_name = raw_dname or (raw_input[:60] if (" " in raw_input and len(raw_input) <= 60) else "")
    password = request.form.get("password", "")
    confirm_password = request.form.get("confirm_password", "")
    safe_next = _safe_login_next(request.form.get("next") or request.args.get("next"))
    ip = _client_ip()
    ua_label = _device_label_from_ua(request.headers.get("User-Agent", ""))

    if _is_login_rate_limited(ip, username or "signup"):
        record_audit(username or "unknown", "Rate-limited visitor signup", ip, ua_label)
        flash("Too many attempts. Please wait 15 minutes or contact Parthiv (Admin).", "error")
        return render_template("login.html", signup_mode=True, prefill_username=username, prefill_display_name=display_name, next_url=safe_next), 429

    if not username or not re.fullmatch(r"[a-z0-9_.-]{2,32}", username):
        flash("Choose a username with at least 2 characters (letters, numbers, _, ., -).", "error")
        return render_template("login.html", signup_mode=True, prefill_username=username, prefill_display_name=display_name, next_url=safe_next), 400

    existing = run_db_retry(
        lambda: _find_user_by_username(username)
    )
    if existing:
        flash(f"Account '@{username}' already exists. Please sign in with your password or contact Parthiv (Admin).", "error")
        return render_template("login.html", signup_mode=False, prefill_username=username, next_url=safe_next)

    if len(password) < 6:
        flash("Password must be at least 6 characters.", "error")
        return render_template("login.html", signup_mode=True, prefill_username=username, prefill_display_name=display_name, next_url=safe_next), 400

    if password != confirm_password:
        flash("Password and Confirm Password do not match.", "error")
        return render_template("login.html", signup_mode=True, prefill_username=username, prefill_display_name=display_name, next_url=safe_next), 400

    pw_hash = generate_password_hash(password)

    def _create_visitor():
        with db_conn() as con:
            dup = con.execute("SELECT id FROM users WHERE LOWER(username) = LOWER(?)", (username,)).fetchone()
            if dup:
                return None
            con.execute(
                """
                INSERT INTO users(username, password_hash, role, is_active, max_devices, session_version, display_name)
                VALUES(?, ?, 'visitor', 1, 0, 1, ?)
                """,
                (username, pw_hash, display_name or None),
            )
            return con.execute("SELECT * FROM users WHERE LOWER(username) = LOWER(?)", (username,)).fetchone()

    try:
        created = run_db_retry(_create_visitor)
    except Exception as exc:
        ename = type(exc).__name__.lower()
        if "integrityerror" in ename or "uniqueviolation" in ename or "unique" in str(exc).lower():
            created = None
        else:
            raise

    if not created:
        flash(f"Account '@{username}' already exists. Sign in with your password.", "error")
        return render_template("login.html", signup_mode=False, prefill_username=username, next_url=safe_next)

    _clear_login_failures(ip, username)
    session.clear()
    session.permanent = True
    session["user_id"] = int(created["id"])
    session["username"] = created["username"]
    session["role"] = "visitor"
    session["sv"] = int(created["session_version"] or 1)
    session["csrf"] = secrets.token_urlsafe(24)
    record_audit(created["username"], "New Visitor signed up & signed in", ua_label, f"Role: visitor · IP: {ip}")
    publish_event("visitor_joined", f"New Visitor @{created['username']} joined (Explore Mode)", scope="admin")
    flash(f"Welcome @{created['username']}! Your Visitor account is active (Explore Only · Editing & Downloads disabled).", "success")
    dest = safe_next if _is_next_allowed_for_role(safe_next, "visitor") else url_for("main.dashboard")
    return redirect(dest)


def _find_user_by_username(username: str) -> Any:
    with db_conn() as con:
        return con.execute(
            "SELECT * FROM users WHERE LOWER(username) = LOWER(?)",
            (username,),
        ).fetchone()


@bp.route("/signup", methods=["GET", "POST"])
def signup():
    if request.method == "POST":
        return _handle_visitor_signup()
    if session.get("user_id") and request.args.get("switch") != "1":
        return redirect(url_for("main.dashboard"))
    return render_template(
        "login.html",
        signup_mode=True,
        prefill_username=request.args.get("username", "").strip().lower(),
        prefill_display_name=request.args.get("dname", "").strip()[:60],
        auto_signup=request.args.get("auto") == "1",
        next_url=_safe_login_next(request.args.get("next")),
    )


@bp.route("/login", methods=["GET", "POST"])
def login():
    if session.get("user_id") and request.method == "GET" and request.args.get("switch") != "1":
        return redirect(url_for("main.dashboard"))
    safe_next = _safe_login_next(request.form.get("next") if request.method == "POST" else request.args.get("next"))
    if request.method == "POST":
        if request.form.get("form_mode", "").strip().lower() == "signup":
            return _handle_visitor_signup()

        raw_input = request.form.get("username", "").strip()
        username = raw_input.lower()
        password = request.form.get("password", "")
        ip = _client_ip()
        ua_label = _device_label_from_ua(request.headers.get("User-Agent", ""))

        if _is_login_rate_limited(ip, username):
            record_audit(username or "unknown", "Rate-limited login", ip, ua_label)
            flash("Too many failed attempts. Please wait 15 minutes or contact Parthiv (Admin & Creator of this software).", "error")
            return render_template("login.html", prefill_username=username, next_url=safe_next), 429

        user = run_db_retry(lambda: _find_user_by_username(username))

        if not user:
            clean_uname = _normalize_signup_username(raw_input)
            if not clean_uname or not re.fullmatch(r"[a-z0-9_.-]{2,32}", clean_uname):
                flash(
                    "No account found for that username. Enter 2–32 letters/numbers (_, ., -) to create a Visitor account.",
                    "error",
                )
                return redirect(url_for("main.login", mode="signup", next=safe_next))
            flash(
                f"No account found for '@{clean_uname}'. Set & confirm your password below to create your new Visitor account and explore UDAAN HUB.",
                "success",
            )
            return redirect(
                url_for(
                    "main.login",
                    mode="signup",
                    username=clean_uname,
                    dname=raw_input[:60] if " " in raw_input else "",
                    auto="1",
                    next=safe_next,
                )
            )

        if not int(user["is_active"] if "is_active" in user.keys() and user["is_active"] is not None else 1):
            record_audit(user["username"], "Disabled BoD account blocked", ip, ua_label)
            flash("Access paused for this account. Contact Parthiv (Admin & Creator of this software) for access.", "error")
            return render_template("login.html", prefill_username=username, next_url=safe_next)

        if not check_password_hash(user["password_hash"], password):
            _record_login_failure(ip, username)
            record_audit(user["username"], "Wrong password attempt", ip, ua_label)
            flash(
                "Incorrect password. Double-check your password or contact Parthiv (Admin & Creator of this software) to reset it.",
                "error",
            )
            return render_template("login.html", prefill_username=username, next_url=safe_next)

        _clear_login_failures(ip, username)
        role_val = str(user["role"] if "role" in user.keys() and user["role"] else "viewer").strip().lower()
        session.clear()
        session.permanent = True
        session["user_id"] = int(user["id"])
        session["username"] = user["username"]
        session["role"] = role_val
        session["sv"] = int(user["session_version"] if "session_version" in user.keys() and user["session_version"] else 1)
        session["csrf"] = secrets.token_urlsafe(24)
        record_audit(user["username"], "Signed in", ua_label, f"Role: {role_val} · IP: {ip}")
        dest = safe_next if _is_next_allowed_for_role(safe_next, role_val) else url_for("main.dashboard")
        return redirect(dest)
    return render_template(
        "login.html",
        signup_mode=request.args.get("mode") == "signup",
        prefill_username=request.args.get("username", "").strip().lower(),
        prefill_display_name=request.args.get("dname", "").strip()[:60],
        auto_signup=request.args.get("auto") == "1",
        next_url=safe_next,
    )


@bp.get("/logout")
def logout():
    session.clear()
    return redirect(url_for("main.login"))


def _fetch_dashboard_payload() -> dict[str, Any]:
    with db_conn() as con:
        counts = con.execute(
            f"""
            SELECT
                COUNT(*) AS total,
                COALESCE(SUM(CASE WHEN payment_status != 'Rejected' THEN COALESCE(guest_count, 1) ELSE 0 END), 0) AS headcount,
                COALESCE(SUM(CASE WHEN payment_status = 'Paid' THEN 1 ELSE 0 END), 0) AS paid,
                COALESCE(SUM(CASE WHEN payment_status = 'Pending' THEN 1 ELSE 0 END), 0) AS pending,
                COALESCE(SUM(CASE WHEN payment_status = 'Rejected' THEN 1 ELSE 0 END), 0) AS rejected,
                COALESCE(SUM(CASE WHEN checked_in = 1 THEN 1 ELSE 0 END), 0) AS checked_in,
                COALESCE(SUM(CASE WHEN payment_status = 'Paid' THEN COALESCE(r.amount, s.price, 0) ELSE 0 END), 0) AS revenue,
                COALESCE(SUM(CASE WHEN payment_status != 'Rejected' THEN COALESCE(r.amount, s.price, 0) ELSE 0 END), 0) AS expected_revenue,
                COALESCE(SUM(CASE WHEN payment_status = 'Paid' AND (email_sent_at IS NULL OR email_sent_at = '') AND TRIM(COALESCE(email, '')) != '' THEN 1 ELSE 0 END), 0) AS missing_emails
            FROM registrations r
            LEFT JOIN slabs s ON s.id = r.slab_id
            WHERE {_MAIN_REG_COND}
            """
        ).fetchone()
        recent = con.execute(
            f"""
            SELECT r.*, s.name AS slab_name
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            WHERE {_MAIN_REG_COND}
            ORDER BY r.id DESC
            LIMIT 8
            """
        ).fetchall()
        slabs = con.execute(
            f"""
            SELECT
                s.*,
                COUNT(r.id) AS count,
                COALESCE(SUM(CASE WHEN r.payment_status = 'Paid' THEN 1 ELSE 0 END), 0) AS paid_count,
                COALESCE(SUM(CASE WHEN r.payment_status = 'Pending' THEN 1 ELSE 0 END), 0) AS pending_count,
                COALESCE(SUM(CASE WHEN r.payment_status = 'Rejected' THEN 1 ELSE 0 END), 0) AS rejected_count,
                COALESCE(SUM(CASE WHEN r.checked_in = 1 THEN 1 ELSE 0 END), 0) AS checked_in_count,
                COALESCE(SUM(CASE WHEN r.payment_status = 'Paid' THEN COALESCE(r.amount, s.price, 0) ELSE 0 END), 0) AS paid_revenue,
                COALESCE(SUM(CASE WHEN r.payment_status != 'Rejected' THEN COALESCE(r.amount, s.price, 0) ELSE 0 END), 0) AS expected_revenue
            FROM slabs s
            LEFT JOIN registrations r ON r.slab_id = s.id AND COALESCE(r.is_patan, 0) IN (0, 2)
            WHERE {_MAIN_VISIBLE_SLABS_COND}
            GROUP BY s.id, s.name, s.price, s.is_open, s.email_badge, s.email_subject, s.email_body
            ORDER BY s.id
            """
        ).fetchall()
        all_for_groups = con.execute(
            f"SELECT r.zone, r.food, r.payment_status, r.checked_in, r.guest_count, r.partner_food FROM registrations r WHERE {_MAIN_REG_COND}"
        ).fetchall()
        patan_summary = _fetch_patan_summary(con)
        notices = con.execute(
            "SELECT * FROM announcements ORDER BY id DESC LIMIT 4"
        ).fetchall()
        exp_summary = con.execute(
            """
            SELECT
                COUNT(*) AS exp_count,
                COALESCE(SUM(amount), 0) AS exp_total,
                COALESCE(SUM(CASE WHEN payment_status = 'Paid' THEN amount ELSE 0 END), 0) AS exp_paid,
                COALESCE(SUM(CASE WHEN payment_status != 'Paid' THEN amount ELSE 0 END), 0) AS exp_pending
            FROM expenses
            """
        ).fetchone()
        exp_cats = con.execute(
            "SELECT category, COALESCE(SUM(amount), 0) AS total FROM expenses GROUP BY category ORDER BY total DESC"
        ).fetchall()
        recent_expenses = con.execute(
            "SELECT * FROM expenses ORDER BY id DESC LIMIT 6"
        ).fetchall()
        spon_summary = con.execute(
            """
            SELECT
                COUNT(*) AS spon_count,
                COALESCE(SUM(amount), 0) AS spon_total,
                COALESCE(SUM(CASE WHEN payment_status = 'Received' THEN amount ELSE 0 END), 0) AS spon_received,
                COALESCE(SUM(CASE WHEN payment_status != 'Received' THEN amount ELSE 0 END), 0) AS spon_pledged
            FROM sponsorships
            """
        ).fetchone()
        recent_sponsorships = con.execute(
            "SELECT * FROM sponsorships ORDER BY id DESC LIMIT 6"
        ).fetchall()
        inv_pend = con.execute(
            "SELECT COUNT(*) AS cnt, COALESCE(SUM(total_amount), 0) AS amt FROM invoices WHERE invoice_status = 'Pending'"
        ).fetchone()
        patan_summary = _fetch_patan_summary(con)

    breakdowns = build_group_breakdowns(all_for_groups)
    slab_list = [
        {
            **dict(s),
            "count": int(s["count"] or 0),
            "paid_count": int(s["paid_count"] or 0),
            "pending_count": int(s["pending_count"] or 0),
            "rejected_count": int(s["rejected_count"] or 0),
            "checked_in_count": int(s["checked_in_count"] or 0),
            "paid_revenue": int(s["paid_revenue"] or 0),
            "expected_revenue": int(s["expected_revenue"] or 0),
        }
        for s in slabs
    ]
    revenue_val = int(counts["revenue"] or 0)
    expected_rev_val = int(counts["expected_revenue"] or 0)
    spon_received = int(spon_summary["spon_received"] or 0) if spon_summary else 0
    spon_pledged = int(spon_summary["spon_pledged"] or 0) if spon_summary else 0
    spon_total = int(spon_summary["spon_total"] or 0) if spon_summary else 0
    spon_count = int(spon_summary["spon_count"] or 0) if spon_summary else 0
    total_income = revenue_val + spon_received
    expenses_total = int(exp_summary["exp_total"] or 0) if exp_summary else 0
    expenses_paid = int(exp_summary["exp_paid"] or 0) if exp_summary else 0
    expenses_pending = int(exp_summary["exp_pending"] or 0) if exp_summary else 0
    expenses_count = int(exp_summary["exp_count"] or 0) if exp_summary else 0
    net_balance = total_income - expenses_total
    cash_in_hand = total_income - expenses_paid
    projected_income = expected_rev_val + spon_total
    projected_net = projected_income - expenses_total
    pending_invoices_count = int(inv_pend["cnt"] or 0) if inv_pend else 0
    pending_invoices_amount = int(inv_pend["amt"] or 0) if inv_pend else 0
    margin_pct = round((net_balance / total_income) * 100, 1) if total_income > 0 else 0.0
    exp_cat_list = [{"category": str(c["category"]), "total": int(c["total"] or 0)} for c in exp_cats]
    budgets = _load_expense_budgets()
    cat_totals = {c["category"]: c["total"] for c in exp_cat_list}
    budget_alerts = []
    for cat in EXPENSE_CATEGORIES:
        budget_amt = budgets.get(cat, 0)
        if budget_amt > 0:
            spent_amt = cat_totals.get(cat, 0)
            pct = round((spent_amt / budget_amt) * 100, 1)
            if pct >= 85.0:
                budget_alerts.append(
                    {
                        "category": cat,
                        "spent": spent_amt,
                        "budget": budget_amt,
                        "over_by": max(0, spent_amt - budget_amt),
                        "pct": pct,
                        "is_over": spent_amt > budget_amt,
                    }
                )
    budget_alerts.sort(key=lambda x: -x["pct"])

    total_heads = int(counts["headcount"] or 0)
    total_passes = int(counts["total"] or 0)
    paid_passes = int(counts["paid"] or 0)
    pending_passes = int(counts["pending"] or 0)
    active_passes = paid_passes + pending_passes
    catering_copy_text = format_catering_report(breakdowns, total_heads, active_passes, paid_passes, pending_passes)

    return {
        "total": total_passes,
        "headcount": total_heads,
        "paid": paid_passes,
        "pending": pending_passes,
        "rejected": int(counts["rejected"] or 0),
        "checked_in": int(counts["checked_in"] or 0),
        "missing_emails_count": int(counts["missing_emails"] or 0),
        "revenue": revenue_val,
        "expected_revenue": expected_rev_val,
        "spon_count": spon_count,
        "spon_total": spon_total,
        "spon_received": spon_received,
        "spon_pledged": spon_pledged,
        "total_income": total_income,
        "expenses_total": expenses_total,
        "expenses_paid": expenses_paid,
        "expenses_pending": expenses_pending,
        "expenses_count": expenses_count,
        "net_balance": net_balance,
        "cash_in_hand": cash_in_hand,
        "projected_income": projected_income,
        "projected_net": projected_net,
        "pending_invoices_count": pending_invoices_count,
        "pending_invoices_amount": pending_invoices_amount,
        "margin_pct": margin_pct,
        "expense_categories": exp_cat_list,
        "budget_alerts": budget_alerts,
        "catering_copy_text": catering_copy_text,
        "recent_expenses": [dict(e) for e in recent_expenses],
        "recent_sponsorships": [dict(sp) for sp in recent_sponsorships],
        "recent": [dict(r) for r in recent],
        "slabs": slab_list,
        "patan_summary": patan_summary,
        "notices": [dict(n) for n in notices],
        "zone_breakdown": breakdowns["zones"],
        "food_breakdown": breakdowns["foods"],
        "zone_food_matrix": breakdowns["matrix"],
        "chart_payload": {
            "total": int(counts["total"] or 0),
            "paid": int(counts["paid"] or 0),
            "pending": int(counts["pending"] or 0),
            "revenue": revenue_val,
            "spon_received": spon_received,
            "spon_pledged": spon_pledged,
            "total_income": total_income,
            "expected_revenue": expected_rev_val,
            "expenses_total": expenses_total,
            "expenses_paid": expenses_paid,
            "expenses_pending": expenses_pending,
            "net_balance": net_balance,
            "expense_categories": exp_cat_list,
            "slabs": [
                {
                    "name": s["name"],
                    "price": s["price"],
                    "count": s["count"],
                    "paid": s["paid_count"],
                    "pending": s["pending_count"],
                    "revenue": s["paid_revenue"],
                }
                for s in slab_list
            ],
            "zones": breakdowns["zones"],
            "foods": breakdowns["foods"],
            "matrix": breakdowns["matrix"],
        },
    }


@bp.get("/")
@login_required
def dashboard():
    data = _fetch_dashboard_payload()
    return render_template("dashboard.html", **data)


def _build_registrations_listing(
    con: Any,
    *,
    is_patan: bool,
    q: str = "",
    zone_filter: str = "",
    food_filter: str = "",
    slab_filter: str = "",
    group_by: str = "",
) -> dict[str, Any]:
    cond = _PATAN_REG_COND if is_patan else _MAIN_REG_COND
    rows = con.execute(
        f"""
        SELECT r.*, s.name AS slab_name, s.price AS slab_price
        FROM registrations r
        JOIN slabs s ON s.id = r.slab_id
        WHERE {cond}
          AND (
            LOWER(r.name) LIKE LOWER(?)
            OR LOWER(COALESCE(r.partner_name, '')) LIKE LOWER(?)
            OR LOWER(r.email) LIKE LOWER(?)
            OR LOWER(r.phone) LIKE LOWER(?)
            OR LOWER(COALESCE(r.home_club, '')) LIKE LOWER(?)
        )
        ORDER BY s.id ASC, r.id DESC
        """,
        (f"%{q}%", f"%{q}%", f"%{q}%", f"%{q}%", f"%{q}%"),
    ).fetchall()
    if is_patan:
        slab_rows = con.execute("SELECT * FROM slabs ORDER BY id").fetchall()
    else:
        slab_rows = con.execute(f"SELECT * FROM slabs s WHERE {_MAIN_VISIBLE_SLABS_COND} ORDER BY s.id").fetchall()

    upi = _get_upi_settings()
    normalized: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        item["zone_label"] = format_zone_label(item.get("zone"))
        item["food_label"] = format_food_label(item.get("food"))
        normalized.append(item)
    _attach_duplicate_flags(normalized)
    _attach_action_metadata(normalized, upi)

    breakdowns = build_group_breakdowns(rows)
    total_heads = sum(z["total"] for z in breakdowns["zones"])
    paid_passes = sum(1 for item in normalized if item["payment_status"] == "Paid")
    pending_passes = sum(1 for item in normalized if item["payment_status"] == "Pending")
    catering_copy_text = format_catering_report(breakdowns, total_heads, paid_passes + pending_passes, paid_passes, pending_passes)
    filtered_rows = [
        item
        for item in normalized
        if (not zone_filter or item["zone_label"].lower() == zone_filter.lower())
        and (not food_filter or item["food_label"].lower() == food_filter.lower())
        and (not slab_filter or str(item["slab_name"]).lower() == slab_filter.lower())
    ]
    dup_count = sum(1 for item in filtered_rows if item.get("dup_phone") or item.get("dup_utr"))

    grouped_sections: list[dict[str, Any]] = []
    if group_by:
        groups_dict: dict[str, list[dict[str, Any]]] = {}
        for item in filtered_rows:
            key = (
                item["zone_label"]
                if group_by == "zone"
                else item["food_label"]
                if group_by == "food"
                else item["slab_name"]
            )
            groups_dict.setdefault(key, []).append(item)
        ordered_keys = (
            [z["label"] for z in breakdowns["zones"] if z["label"] in groups_dict]
            if group_by == "zone"
            else [f["label"] for f in breakdowns["foods"] if f["label"] in groups_dict]
            if group_by == "food"
            else [s["name"] for s in slab_rows if s["name"] in groups_dict]
            + [k for k in groups_dict if k not in {s["name"] for s in slab_rows}]
        )
        slab_price_lookup = {s["name"]: s["price"] for s in slab_rows}
        for k in ordered_keys:
            members = groups_dict[k]
            active_m = [m for m in members if m["payment_status"] != "Rejected"]
            paid_amt_m = sum(int(m.get("effective_amount") or 0) for m in members if m["payment_status"] == "Paid")
            pend_amt_m = sum(int(m.get("effective_amount") or 0) for m in members if m["payment_status"] == "Pending")
            grouped_sections.append(
                {
                    "label": k,
                    "price": slab_price_lookup.get(k) if group_by == "slab" else None,
                    "rows": members,
                    "heads": sum(max(1, int(m.get("guest_count") or 1)) for m in active_m),
                    "paid": sum(1 for m in members if m["payment_status"] == "Paid"),
                    "pending": sum(1 for m in members if m["payment_status"] == "Pending"),
                    "paid_amount": paid_amt_m,
                    "pending_amount": pend_amt_m,
                    "total_amount": paid_amt_m + pend_amt_m,
                }
            )

    slabs_summary = []
    for s in slab_rows:
        s_items = [item for item in normalized if item["slab_name"] == s["name"]]
        s_active = [item for item in s_items if item["payment_status"] != "Rejected"]
        s_paid_amt = sum(int(item.get("effective_amount") or 0) for item in s_items if item["payment_status"] == "Paid")
        s_pend_amt = sum(int(item.get("effective_amount") or 0) for item in s_items if item["payment_status"] == "Pending")
        slabs_summary.append(
            {
                "name": s["name"],
                "price": s["price"],
                "total": len(s_items),
                "heads": sum(max(1, int(item.get("guest_count") or 1)) for item in s_active),
                "paid": sum(1 for item in s_items if item["payment_status"] == "Paid"),
                "pending": sum(1 for item in s_items if item["payment_status"] == "Pending"),
                "paid_amount": s_paid_amt,
                "pending_amount": s_pend_amt,
                "total_amount": s_paid_amt + s_pend_amt,
            }
        )
    reg_active = [item for item in normalized if item["payment_status"] != "Rejected"]
    paid_amt_all = sum(int(item.get("effective_amount") or 0) for item in normalized if item["payment_status"] == "Paid")
    pend_amt_all = sum(int(item.get("effective_amount") or 0) for item in normalized if item["payment_status"] == "Pending")
    reg_plates = sum(int(f.get("total") or 0) for f in breakdowns["foods"] if "jain" not in str(f.get("label") or "").lower() and "unspec" not in str(f.get("label") or "").lower())
    jain_plates = sum(int(f.get("total") or 0) for f in breakdowns["foods"] if "jain" in str(f.get("label") or "").lower())
    return {
        "rows": filtered_rows,
        "all_rows": normalized,
        "slabs": slab_rows,
        "slabs_summary": slabs_summary,
        "grouped_sections": grouped_sections,
        "zones_summary": breakdowns["zones"],
        "foods_summary": breakdowns["foods"],
        "zone_food_matrix": breakdowns["matrix"],
        "catering_copy_text": catering_copy_text,
        "upi_vpa": upi["upi_vpa"],
        "upi_payee_name": upi["upi_payee_name"],
        "dup_count": dup_count,
        "reg_kpis": {
            "total": len(reg_active),
            "heads": total_heads,
            "paid": paid_passes,
            "pending": pending_passes,
            "paid_amount": paid_amt_all,
            "pending_amount": pend_amt_all,
            "total_amount": paid_amt_all + pend_amt_all,
            "regular_plates": reg_plates,
            "jain_plates": jain_plates,
        },
    }


@bp.get("/registrations")
@login_required
def registrations():
    q = request.args.get("q", "").strip()
    status_filter = request.args.get("status", "").strip()
    zone_filter = request.args.get("zone", "").strip()
    food_filter = request.args.get("food", "").strip()
    slab_filter = request.args.get("slab", "").strip()
    raw_group = request.args.get("group")
    if raw_group is None:
        group_by = "slab"
    else:
        group_by = raw_group.strip().lower()
        if group_by in {"all", "flat"}:
            group_by = ""
        elif group_by not in {"", "zone", "food", "slab"}:
            group_by = "slab"

    with db_conn() as con:
        listing = _build_registrations_listing(
            con,
            is_patan=False,
            q=q,
            zone_filter=zone_filter,
            food_filter=food_filter,
            slab_filter=slab_filter,
            group_by=group_by,
        )
        patan_summary = _fetch_patan_summary(con)

    return render_template(
        "registrations.html",
        rows=listing["rows"],
        slabs=listing["slabs"],
        slabs_summary=listing["slabs_summary"],
        q=q,
        status_filter=status_filter,
        zone_filter=zone_filter,
        food_filter=food_filter,
        slab_filter=slab_filter,
        group_by=group_by,
        grouped_sections=listing["grouped_sections"],
        zones_summary=listing["zones_summary"],
        foods_summary=listing["foods_summary"],
        zone_food_matrix=listing["zone_food_matrix"],
        catering_copy_text=listing["catering_copy_text"],
        upi_vpa=listing["upi_vpa"],
        dup_count=listing["dup_count"],
        reg_kpis=listing["reg_kpis"],
        patan_summary=patan_summary,
    )


@bp.get("/patan")
@login_required
def patan_section():
    q = request.args.get("q", "").strip()
    status_filter = request.args.get("status", "").strip()
    zone_filter = request.args.get("zone", "").strip()
    food_filter = request.args.get("food", "").strip()
    slab_filter = request.args.get("slab", "").strip()
    group_by = request.args.get("group", "").strip()
    if group_by not in {"", "zone", "food", "slab"}:
        group_by = ""

    with db_conn() as con:
        listing = _build_registrations_listing(
            con,
            is_patan=True,
            q=q,
            zone_filter=zone_filter,
            food_filter=food_filter,
            slab_filter=slab_filter,
            group_by=group_by,
        )
        summary = _fetch_patan_summary(con)

    all_rows = listing["all_rows"]
    unscanned_count = sum(
        1
        for r in all_rows
        if r["payment_status"] != "Rejected"
        and (r.get("payment_file") or r.get("payment_file_url"))
        and not (r.get("ocr_status") or "").strip()
    )
    patan_slabs_breakdown: list[dict[str, Any]] = []
    for s in listing["slabs"]:
        s_rows = [r for r in all_rows if r["slab_name"] == s["name"] and r["payment_status"] != "Rejected"]
        if s_rows or "patan" in str(s["name"]).lower():
            patan_slabs_breakdown.append(
                {
                    "name": s["name"],
                    "count": len(s_rows),
                    "heads": sum(max(1, int(r.get("guest_count") or 1)) for r in s_rows),
                    "paid_amount": sum(int(r.get("effective_amount") or 0) for r in s_rows if r["payment_status"] == "Paid"),
                    "pending_amount": sum(int(r.get("effective_amount") or 0) for r in s_rows if r["payment_status"] == "Pending"),
                }
            )
    pending_lines = [
        f"• {r['name']}{' & ' + r['partner_name'] if r.get('partner_name') else ''} (₹{int(r.get('effective_amount') or 0):,})"
        for r in all_rows
        if r["payment_status"] == "Pending"
    ]
    wa_dues_text = ""
    wa_dues_url = ""
    if pending_lines:
        wa_dues_text = (
            "*UDAAN : HIGH FIVE — Patan Contingent Pending Dues*\n"
            f"Pending ({summary['pending']} passes · ₹{summary['pending_amount']:,}):\n"
            + "\n".join(pending_lines[:20])
        )
        wa_dues_url = f"https://wa.me/?text={quote(wa_dues_text)}"

    patan_url, patan_token = source_config("patan")
    patan_slab = next((s for s in listing["slabs"] if "patan" in str(s["name"]).lower()), None)
    return render_template(
        "patan.html",
        rows=listing["rows"],
        slabs=listing["slabs"],
        patan_slab=patan_slab,
        patan_slabs_breakdown=patan_slabs_breakdown,
        summary=summary,
        unscanned_count=unscanned_count,
        patan_sync_connected=bool(patan_url and patan_token),
        last_sync_at=get_setting("last_sync_at", ""),
        last_sync_status=get_setting("last_sync_status", ""),
        last_sync_message=get_setting("last_sync_message", ""),
        wa_dues_text=wa_dues_text,
        wa_dues_url=wa_dues_url,
        q=q,
        status_filter=status_filter,
        zone_filter=zone_filter,
        food_filter=food_filter,
        slab_filter=slab_filter,
        group_by=group_by,
        grouped_sections=listing["grouped_sections"],
        zones_summary=listing["zones_summary"],
        foods_summary=listing["foods_summary"],
        zone_food_matrix=listing["zone_food_matrix"],
        catering_copy_text=listing["catering_copy_text"],
        upi_vpa=listing["upi_vpa"],
        dup_count=listing["dup_count"],
    )


@bp.post("/registrations/<int:rid>/toggle-patan")
@login_required
@role_required("admin")
def toggle_patan_section(rid: int):
    mode = (request.form.get("mode") or request.args.get("mode") or "").strip().lower()
    with db_conn() as con:
        row = con.execute("SELECT id, name, is_patan FROM registrations WHERE id = ?", (rid,)).fetchone()
        if not row:
            abort(404)
        cur = int(row["is_patan"] or 0)
        if mode == "main":
            nxt = 0
        elif mode == "patan":
            nxt = 1
        elif mode == "dual":
            nxt = 2
        else:
            nxt = 0 if cur in (1, 2) else 1
        con.execute("UPDATE registrations SET is_patan = ? WHERE id = ?", (nxt, rid))
    dest_label = (
        "Both Main Hub & Patan Section"
        if nxt == 2
        else ("Patan Section" if nxt == 1 else "Main Hub")
    )
    msg = f"{row['name']} (UDAAN-{rid:04d}) updated to {dest_label}."
    record_audit(_actor_name(), f"Updated section: {dest_label}", f"UDAAN-{rid:04d} · {row['name']}")
    publish_event("registration_updated", msg, scope="all", extra={"id": rid, "is_patan": nxt})
    if _is_json_request():
        return jsonify({"ok": True, "id": rid, "is_patan": nxt, "message": msg})
    flash(msg, "success")
    return redirect(_after_reg_redirect(url_for("main.patan_section") if nxt in (1, 2) else url_for("main.registrations")))


@bp.route("/registrations/import", methods=["GET", "POST"])
@login_required
@role_required("admin")
def import_registrations():
    with db_conn() as con:
        slabs = con.execute("SELECT * FROM slabs ORDER BY id").fetchall()

    if request.method == "POST":
        default_slab_id = request.form.get("default_slab_id", type=int)
        force_slab = request.form.get("force_slab") == "on"
        payment_mode = request.form.get("payment_mode", "csv").strip()
        if payment_mode not in {"csv", "paid", "pending"}:
            payment_mode = "csv"

        csv_text = request.form.get("csv_text", "")
        uploaded = request.files.get("csv_file")
        if uploaded and getattr(uploaded, "filename", ""):
            raw = uploaded.read()
            try:
                csv_text = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                csv_text = raw.decode("latin-1", errors="replace")

        try:
            imported, skipped = import_registrations_csv(
                csv_text=csv_text,
                default_slab_id=default_slab_id,
                force_slab=force_slab,
                payment_mode=payment_mode,
            )
            flash(
                f"Import complete: {imported} registration(s) added, {skipped} duplicate or blank row(s) skipped.",
                "success",
            )
            return redirect(url_for("main.registrations"))
        except Exception as exc:
            flash(f"Import failed: {exc}", "error")

    return render_template("import_registrations.html", slabs=slabs)


@bp.route("/registrations/new", methods=["GET", "POST"])
@bp.route("/registrations/<int:rid>/edit", methods=["GET", "POST"])
@login_required
@role_required("admin")
def registration_form(rid: int | None = None):
    with db_conn() as con:
        row = con.execute("SELECT * FROM registrations WHERE id = ?", (rid,)).fetchone() if rid else None
        slabs = con.execute("SELECT * FROM slabs ORDER BY id").fetchall()
    if rid and not row:
        abort(404)

    if request.method == "POST":
        is_unclaimed = request.form.get("is_unclaimed") == "on"
        allow_closed = request.form.get("allow_closed") == "on" or is_unclaimed
        is_patan_checked = request.form.get("is_patan") == "on"
        is_patan_dual = request.form.get("is_patan_dual") == "on"
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip()
        phone = request.form.get("phone", "").strip()
        slab_id = request.form.get("slab_id", type=int)
        home_club = request.form.get("home_club", "").strip()
        zone = request.form.get("zone", "").strip()
        food = request.form.get("food", "").strip()
        payment_method = request.form.get("payment_method", "").strip()
        ocr_reference = request.form.get("ocr_reference", "").strip()[:40]
        override_amount = request.form.get("amount", type=int)
        partner_name = request.form.get("partner_name", "").strip()
        partner_food = request.form.get("partner_food", "").strip()
        raw_gc = request.form.get("guest_count", type=int)
        room = request.form.get("room", "").strip() if "room" in request.form else (row["room"] or "" if row else "")
        transport = request.form.get("transport", "").strip() if "transport" in request.form else (row["transport"] or "" if row else "")
        notes = request.form.get("notes", "").strip()
        default_status = "Paid" if is_unclaimed else (row["payment_status"] if row else "Pending")
        payment_status = request.form.get("payment_status", "").strip() or default_status
        if payment_status not in {"Pending", "Paid", "Rejected"}:
            payment_status = "Pending"

        if is_unclaimed and not name:
            name = "Unclaimed Payment"

        draft = {
            "id": row["id"] if row else None,
            "name": name,
            "email": email,
            "phone": phone,
            "slab_id": slab_id,
            "amount": override_amount,
            "home_club": home_club,
            "zone": zone,
            "food": food,
            "payment_method": payment_method,
            "ocr_reference": ocr_reference,
            "partner_name": partner_name,
            "partner_food": partner_food,
            "guest_count": raw_gc or 1,
            "room": room,
            "transport": transport,
            "notes": notes,
            "payment_status": payment_status,
            "payment_file": row["payment_file"] if row else None,
            "id_file": row["id_file"] if row else None,
            "payment_file_url": row["payment_file_url"] if row else None,
            "id_file_url": row["id_file_url"] if row else None,
            "is_patan": 2 if (is_patan_checked and is_patan_dual) else (1 if is_patan_checked else 0),
        }

        if not slab_id or (not is_unclaimed and (not name or not phone)):
            flash("Name, phone, and registration slab are required.", "error")
            return render_template("registration_form.html", row=draft, slabs=slabs, is_edit=bool(row), is_unclaimed=is_unclaimed, allow_closed=allow_closed, is_patan=is_patan_checked, is_patan_dual=is_patan_dual)

        slab = next((s for s in slabs if s["id"] == slab_id), None)
        if not slab:
            abort(400)
        if is_patan_checked and is_patan_dual:
            is_patan_flag = 2
        elif is_patan_checked:
            is_patan_flag = 1
        elif not row and "patan" in str(slab["name"] or "").lower():
            is_patan_flag = 2
        else:
            is_patan_flag = 0
        if not row and not slab["is_open"] and not allow_closed:
            flash("This registration slab is currently closed.", "error")
            return render_template("registration_form.html", row=draft, slabs=slabs, is_edit=False, is_unclaimed=is_unclaimed, allow_closed=allow_closed, is_patan=bool(is_patan_flag), is_patan_dual=(is_patan_flag == 2))
        if not row and slab["price"] is None and (override_amount is None or override_amount < 0):
            flash("This slab price is still TBD. Set a price in Slab Management first or enter Amount (INR).", "error")
            return render_template("registration_form.html", row=draft, slabs=slabs, is_edit=False, is_unclaimed=is_unclaimed, allow_closed=allow_closed, is_patan=bool(is_patan_flag), is_patan_dual=(is_patan_flag == 2))

        guest_count = raw_gc if (raw_gc and raw_gc >= 1) else (2 if "couple" in str(slab["name"]).lower() else 1)
        resolved_amount = (
            override_amount
            if override_amount is not None and override_amount >= 0
            else (row["amount"] if (row and row["slab_id"] == slab_id and row["amount"] is not None) else slab["price"])
        )
        # Anyone paying ₹6,777 as a single pass automatically counts under Slab 2 (keep Patan flag if Patan)
        if resolved_amount == 6777 and guest_count <= 1:
            s2_slab = next((s for s in slabs if str(s["name"] or "").strip().lower() == "slab 2"), None)
            if s2_slab and int(s2_slab["id"]) != int(slab["id"]):
                if "patan" in str(slab["name"] or "").lower() and is_patan_flag == 0:
                    is_patan_flag = 2
                slab = s2_slab
                slab_id = int(s2_slab["id"])

        try:
            payment_file = save_upload(request.files.get("payment_file"))
            id_file = save_upload(request.files.get("id_file"))
        except ValueError as exc:
            flash(str(exc), "error")
            return render_template("registration_form.html", row=draft, slabs=slabs, is_edit=bool(row), is_unclaimed=is_unclaimed, allow_closed=allow_closed, is_patan=bool(is_patan_flag), is_patan_dual=(is_patan_flag == 2))

        target_rid = rid
        audit_entry: tuple[str, str, str] | None = None
        with db_conn() as con:
            if row:
                new_utr = (ocr_reference or None) if "ocr_reference" in request.form else row["ocr_reference"]
                new_ocr_status = row["ocr_status"]
                if ocr_reference and not new_ocr_status:
                    new_ocr_status = "Manual UTR recorded"
                con.execute(
                    """
                    UPDATE registrations SET
                        name = ?, email = ?, phone = ?, slab_id = ?, amount = ?,
                        payment_status = ?, home_club = ?, zone = ?, food = ?,
                        payment_method = ?, room = ?, transport = ?, notes = ?,
                        ocr_reference = ?, ocr_status = ?,
                        guest_count = ?, partner_name = ?, partner_food = ?,
                        is_patan = ?,
                        payment_file = COALESCE(?, payment_file),
                        id_file = COALESCE(?, id_file)
                    WHERE id = ?
                    """,
                    (
                        name,
                        email,
                        phone,
                        slab_id,
                        resolved_amount,
                        payment_status,
                        home_club,
                        zone,
                        food,
                        payment_method,
                        room,
                        transport,
                        notes,
                        new_utr,
                        new_ocr_status,
                        guest_count,
                        partner_name or None,
                        partner_food or None,
                        is_patan_flag,
                        payment_file,
                        id_file,
                        rid,
                    ),
                )
                if payment_status != row["payment_status"]:
                    _sync_linked_invoice_status(con, [int(rid)], payment_status)
                audit_entry = ("Updated registration", f"UDAAN-{rid:04d} · {name}", f"{slab['name']} · {payment_status}")
                flash("Registration updated.", "success")
            else:
                init_ocr_status = "Manual UTR recorded" if ocr_reference else None
                inserted = con.execute(
                    """
                    INSERT INTO registrations (
                        name, email, phone, slab_id, amount, payment_status,
                        home_club, zone, food, payment_method, room, transport,
                        notes, ocr_reference, ocr_status, guest_count, partner_name,
                        partner_food, payment_file, id_file, is_patan, qr_token, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    RETURNING id
                    """,
                    (
                        name,
                        email,
                        phone,
                        slab_id,
                        resolved_amount,
                        payment_status,
                        home_club,
                        zone,
                        food,
                        payment_method,
                        room,
                        transport,
                        notes,
                        ocr_reference or None,
                        init_ocr_status,
                        guest_count,
                        partner_name or None,
                        partner_food or None,
                        payment_file,
                        id_file,
                        is_patan_flag,
                        secrets.token_urlsafe(20),
                        now_ist_iso(),
                    ),
                ).fetchone()
                target_rid = int(inserted["id"])
                audit_entry = ("Added registration", f"UDAAN-{target_rid:04d} · {name}", f"{slab['name']} · ₹{resolved_amount or 0} · {payment_status}")
                flash("Registration saved.", "success")

        # Notify other devices only after the record is committed, otherwise they reload stale data.
        if row:
            publish_event("registration_updated", f"Updated registration: {name}", scope="all", extra={"id": rid})
        else:
            publish_event("registration_created", f"New registration: {name}", scope="all", extra={"id": target_rid})

        if audit_entry:
            record_audit(_actor_name(), audit_entry[0], audit_entry[1], audit_entry[2])

        # Auto-run server OCR when a new local payment screenshot is uploaded and Tesseract is present.
        if payment_file and target_rid and not payment_file.lower().endswith(".pdf"):
            try:
                res = run_payment_ocr(target_rid)
                if res.get("fallback") is None and res.get("message"):
                    flash(f"OCR: {res['message']}", res.get("category", "success"))
            except Exception:
                pass

        return redirect(
            _safe_next_url(
                request.form.get("next"),
                url_for("main.patan_section") if is_patan_flag == 1 else url_for("main.registrations"),
            )
        )

    prefill_unclaimed = request.args.get("unclaimed") == "1"
    prefill_patan = request.args.get("patan") == "1"
    preset_row = dict(row) if row else None
    if not preset_row and (prefill_unclaimed or prefill_patan or request.args.get("slab_id") or request.args.get("amount") or request.args.get("utr")):
        og_slab = next((s for s in slabs if "og" in str(s["name"]).lower()), slabs[0] if slabs else None)
        patan_slab = next((s for s in slabs if "patan" in str(s["name"]).lower()), slabs[0] if slabs else None)
        default_pick = patan_slab if prefill_patan else og_slab
        req_slab_id = request.args.get("slab_id", type=int) or (int(default_pick["id"]) if (prefill_unclaimed or prefill_patan) and default_pick else None)
        preset_amt = request.args.get("amount", type=int)
        preset_row = {
            "name": "Unclaimed Payment" if prefill_unclaimed else "",
            "phone": "",
            "email": "",
            "slab_id": req_slab_id,
            "home_club": "Patan" if prefill_patan else "",
            "amount": preset_amt if preset_amt is not None else (default_pick["price"] if prefill_unclaimed and default_pick else None),
            "payment_status": "Paid" if prefill_unclaimed else "Pending",
            "payment_method": request.args.get("method", "UPI" if prefill_unclaimed else ""),
            "ocr_reference": request.args.get("utr", ""),
            "notes": request.args.get("notes", "Received without participant name yet — update when claimed." if prefill_unclaimed else ""),
            "guest_count": 2 if (req_slab_id and any(int(s["id"]) == req_slab_id and "couple" in str(s["name"]).lower() for s in slabs)) else 1,
            "is_patan": 2 if prefill_patan else 0,
        }

    raw_patan_val = int(row["is_patan"] or 0) if row else (2 if prefill_patan else 0)
    is_patan_state = raw_patan_val in (1, 2)
    is_patan_dual_state = raw_patan_val == 2
    return render_template(
        "registration_form.html",
        row=preset_row,
        slabs=slabs,
        is_edit=bool(row),
        is_unclaimed=prefill_unclaimed,
        allow_closed=prefill_unclaimed,
        is_patan=is_patan_state,
        is_patan_dual=is_patan_dual_state,
        next_url=_safe_next_url(
            request.args.get("next"),
            url_for("main.patan_section") if raw_patan_val == 1 else url_for("main.registrations"),
        ),
    )


@bp.get("/registrations/<int:rid>/receipt.png")
@login_required
@role_required("admin", "finance", "viewer")
def registration_receipt_png(rid: int):
    with db_conn() as con:
        row = con.execute(
            """
            SELECT r.*, s.name AS slab_name
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            WHERE r.id = ?
            """,
            (rid,),
        ).fetchone()
    if not row:
        abort(404)
    _, port = get_server_host_port()
    base = get_public_base_url(request.url_root, port).rstrip("/")
    pass_url = f"{base}/checkin/{row['qr_token']}"
    buf = render_pass_receipt_png(dict(row), pass_url=pass_url)
    return send_file(buf, mimetype="image/png", as_attachment=False, download_name=f"UDAAN-{rid:04d}-pass.png")


@bp.get("/registrations/<int:rid>/upi-qr.png")
@login_required
@role_required("admin", "finance", "viewer")
def registration_upi_qr(rid: int):
    upi = _get_upi_settings()
    if not upi["upi_vpa"]:
        return ("Official UPI ID is not configured yet. Ask Admin to set it on Payments.", 404)
    with db_conn() as con:
        row = con.execute(
            """
            SELECT r.*, s.name AS slab_name, s.price AS slab_price
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            WHERE r.id = ?
            """,
            (rid,),
        ).fetchone()
    if not row:
        abort(404)
    amt = row["amount"] if row["amount"] is not None else row["slab_price"]
    amt_int = int(amt) if amt is not None else None
    upi_uri = build_upi_uri(upi["upi_vpa"], upi["upi_payee_name"], amt_int, rid, row["name"])
    buf = render_upi_qr_png(upi_uri, row["name"], amt_int, rid, upi["upi_vpa"])
    return send_file(buf, mimetype="image/png", as_attachment=False, download_name=f"UDAAN-{rid:04d}-upi-qr.png")


@bp.post("/settings/upi")
@login_required
@role_required("admin")
def save_upi_settings():
    upi_vpa = request.form.get("upi_vpa", "").strip()[:120]
    upi_payee_name = (request.form.get("upi_payee_name", "").strip() or "UDAAN HIGH FIVE")[:60]
    next_url = _safe_next_url(request.form.get("next"), url_for("main.payments"))
    if upi_vpa and ("@" not in upi_vpa or " " in upi_vpa):
        if _is_json_request():
            return jsonify({"ok": False, "error": "Enter a valid UPI ID like club@okicici without spaces."}), 400
        flash("Enter a valid UPI ID like club@okicici without spaces.", "error")
        return redirect(next_url)
    set_setting("upi_vpa", upi_vpa)
    set_setting("upi_payee_name", upi_payee_name)
    record_audit(_actor_name(), "Updated official UPI ID", upi_vpa or "cleared", upi_payee_name)
    publish_event("settings_updated", "Updated official UPI QR settings", scope="all")
    if _is_json_request():
        return jsonify({"ok": True, "upi_vpa": upi_vpa, "upi_payee_name": upi_payee_name})
    flash(
        f"Saved official UPI ID ({upi_vpa}) for Pending payment QR & WhatsApp reminders."
        if upi_vpa
        else "Cleared official UPI ID.",
        "success",
    )
    return redirect(next_url)


@bp.post("/registrations/<int:rid>/merge")
@login_required
@role_required("admin", "finance")
def merge_registrations(rid: int):
    keep_id = request.form.get("keep_id", type=int) or rid
    drop_id = request.form.get("drop_id", type=int)
    use_drop_slab = request.form.get("use_drop_slab") == "1"
    next_url = _safe_next_url(request.form.get("next"), url_for("main.registrations"))

    if not drop_id or keep_id == drop_id:
        if _is_json_request():
            return jsonify({"ok": False, "error": "Choose two different registrations to merge."}), 400
        flash("Choose two different registrations to merge.", "error")
        return redirect(next_url)

    with db_conn() as con:
        keep_row = con.execute(
            "SELECT r.*, s.name AS slab_name, s.price AS slab_price FROM registrations r JOIN slabs s ON s.id = r.slab_id WHERE r.id = ?",
            (keep_id,),
        ).fetchone()
        drop_row = con.execute(
            "SELECT r.*, s.name AS slab_name, s.price AS slab_price FROM registrations r JOIN slabs s ON s.id = r.slab_id WHERE r.id = ?",
            (drop_id,),
        ).fetchone()
        if not keep_row or not drop_row:
            if _is_json_request():
                return jsonify({"ok": False, "error": "One of the selected registrations was not found."}), 404
            flash("One of the selected registrations was not found.", "error")
            return redirect(next_url)

        if session.get("role") == "finance" and not _is_unclaimed_row(drop_row):
            return ("Only Admin can merge named registrations. Finance can only claim Unclaimed Payments.", 403)

        keep_d = dict(keep_row)
        drop_d = dict(drop_row)
        if "Paid" in (keep_d["payment_status"], drop_d["payment_status"]):
            new_status = "Paid"
        elif keep_d["payment_status"] != "Rejected":
            new_status = keep_d["payment_status"]
        else:
            new_status = drop_d["payment_status"]

        new_slab_id = int(drop_d["slab_id"] if use_drop_slab else keep_d["slab_id"])
        drop_paid = drop_d["payment_status"] == "Paid"
        keep_paid = keep_d["payment_status"] == "Paid"

        if drop_paid and drop_d.get("amount") is not None and (not keep_paid or keep_d.get("amount") is None):
            new_amount = drop_d["amount"]
        elif keep_d.get("amount") is not None:
            new_amount = keep_d["amount"]
        else:
            new_amount = drop_d.get("amount")

        if drop_paid and drop_d.get("payment_method") and not keep_paid:
            new_method = drop_d["payment_method"]
        else:
            new_method = keep_d.get("payment_method") or drop_d.get("payment_method") or ""

        new_ocr_amount = (
            drop_d.get("ocr_amount")
            if drop_d.get("ocr_amount") is not None and (keep_d.get("ocr_amount") is None or (drop_paid and not keep_paid))
            else (keep_d.get("ocr_amount") if keep_d.get("ocr_amount") is not None else drop_d.get("ocr_amount"))
        )

        # Partner, logistics and gate progress belong to the person, so carry them over from the dropped record.
        new_guests = max(1, int(keep_d.get("guest_count") or 1))
        if use_drop_slab or (drop_d.get("partner_name") and not keep_d.get("partner_name")):
            new_guests = max(new_guests, int(drop_d.get("guest_count") or 1))

        def _either_flag(flag: str) -> tuple[int, Any]:
            if int(keep_d.get(flag) or 0):
                return 1, keep_d.get(f"{flag}_at")
            if int(drop_d.get(flag) or 0):
                return 1, drop_d.get(f"{flag}_at")
            return 0, None

        new_checked, new_checked_at = _either_flag("checked_in")
        new_kit, new_kit_at = _either_flag("kit_issued")
        new_boarded, new_boarded_at = _either_flag("boarded")

        notes_parts = []
        for raw_n in (keep_d.get("notes") or "", drop_d.get("notes") or ""):
            cleaned = raw_n.strip()
            if cleaned and cleaned not in notes_parts:
                notes_parts.append(cleaned)
        notes_parts.append(f"Claimed/Merged UDAAN-{drop_id:04d} ({drop_d['name']})")
        merged_notes = " | ".join(notes_parts)[:500]

        source_key = drop_d.get("source_key") or ""
        if source_key.startswith("google:"):
            parts = source_key.split(":", 2)
            keys = {f"{drop_d['created_at']}|{drop_d['phone']}"}
            if len(parts) == 3 and parts[2]:
                if parts[2].startswith("row:"):
                    keys.add(f"{parts[1]}:{parts[2]}")
                else:
                    keys.add(parts[2])
                    keys.add(f"{parts[1]}:{parts[2]}")
            for k in keys:
                con.execute("INSERT INTO deleted_sources(key) VALUES(?) ON CONFLICT(key) DO NOTHING", (k,))

        con.execute(
            """
            UPDATE registrations
            SET slab_id = ?,
                amount = ?,
                payment_status = ?,
                payment_method = ?,
                payment_reference = ?,
                payment_file = ?,
                payment_file_url = ?,
                id_file = ?,
                id_file_url = ?,
                email = ?,
                home_club = ?,
                zone = ?,
                food = ?,
                ocr_amount = ?,
                ocr_reference = ?,
                ocr_status = ?,
                email_sent_at = ?,
                notes = ?,
                guest_count = ?,
                partner_name = ?,
                partner_food = ?,
                room = ?,
                transport = ?,
                review_note = ?,
                checked_in = ?,
                checked_in_at = ?,
                kit_issued = ?,
                kit_issued_at = ?,
                boarded = ?,
                boarded_at = ?
            WHERE id = ?
            """,
            (
                new_slab_id,
                new_amount,
                new_status,
                new_method,
                keep_d.get("payment_reference") or drop_d.get("payment_reference") or None,
                keep_d.get("payment_file") or drop_d.get("payment_file") or None,
                keep_d.get("payment_file_url") or drop_d.get("payment_file_url") or None,
                keep_d.get("id_file") or drop_d.get("id_file") or None,
                keep_d.get("id_file_url") or drop_d.get("id_file_url") or None,
                keep_d.get("email") or drop_d.get("email") or "",
                keep_d.get("home_club") or drop_d.get("home_club") or None,
                keep_d.get("zone") or drop_d.get("zone") or None,
                keep_d.get("food") or drop_d.get("food") or None,
                new_ocr_amount,
                keep_d.get("ocr_reference") or drop_d.get("ocr_reference") or None,
                keep_d.get("ocr_status") or drop_d.get("ocr_status") or None,
                keep_d.get("email_sent_at") or drop_d.get("email_sent_at") or None,
                merged_notes,
                new_guests,
                keep_d.get("partner_name") or drop_d.get("partner_name") or None,
                keep_d.get("partner_food") or drop_d.get("partner_food") or None,
                keep_d.get("room") or drop_d.get("room") or None,
                keep_d.get("transport") or drop_d.get("transport") or None,
                keep_d.get("review_note") or drop_d.get("review_note") or None,
                new_checked,
                new_checked_at,
                new_kit,
                new_kit_at,
                new_boarded,
                new_boarded_at,
                keep_id,
            ),
        )
        # Repoint invoices first; an orphaned invoice would create a duplicate registration when next updated.
        con.execute("UPDATE invoices SET registration_id = ? WHERE registration_id = ?", (keep_id, drop_id))
        _sync_linked_invoice_status(con, [int(keep_id)], new_status)
        con.execute("DELETE FROM registrations WHERE id = ?", (drop_id,))

    msg = f"Merged UDAAN-{drop_id:04d} ({drop_d['name']}) into UDAAN-{keep_id:04d} ({keep_d['name']})."
    record_audit(_actor_name(), "Merged/claimed registration", f"UDAAN-{keep_id:04d} · {keep_d['name']}", msg)
    publish_event("registration_updated", msg, scope="all", extra={"keep_id": keep_id, "drop_id": drop_id})
    if _is_json_request():
        return jsonify({"ok": True, "keep_id": keep_id, "drop_id": drop_id, "message": msg})
    flash(msg, "success")
    return redirect(next_url)


@bp.get("/catering-sheet")
@login_required
def catering_sheet():
    with db_conn() as con:
        rows = con.execute(
            """
            SELECT r.*, s.name AS slab_name
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            ORDER BY r.id DESC
            """
        ).fetchall()
    breakdowns = build_group_breakdowns(rows)
    total_heads = sum(z["total"] for z in breakdowns["zones"])
    paid_heads = sum(z["paid"] for z in breakdowns["zones"])
    pending_heads = sum(z["pending"] for z in breakdowns["zones"])
    paid_passes = sum(1 for r in rows if r["payment_status"] == "Paid")
    pending_passes = sum(1 for r in rows if r["payment_status"] == "Pending")
    active_passes = paid_passes + pending_passes
    patan_heads = sum(
        max(1, int(r["guest_count"] or 1))
        for r in rows
        if int(r["is_patan"] or 0) in (1, 2) and r["payment_status"] != "Rejected"
    )
    catering_copy_text = format_catering_report(breakdowns, total_heads, active_passes, paid_passes, pending_passes)
    couple_notes = [
        {
            "id": r["id"],
            "name": r["name"],
            "partner_name": r["partner_name"] or "Partner",
            "zone": format_zone_label(r["zone"]),
            "food": format_food_label(r["food"]),
            "partner_food": format_food_label(r["partner_food"] or r["food"]),
            "payment_status": r["payment_status"],
        }
        for r in rows
        if (r["guest_count"] or 1) > 1 and r["payment_status"] != "Rejected"
    ]
    return render_template(
        "catering_sheet.html",
        zones=breakdowns["zones"],
        foods=breakdowns["foods"],
        matrix=breakdowns["matrix"],
        total_heads=total_heads,
        paid_heads=paid_heads,
        pending_heads=pending_heads,
        patan_heads=patan_heads,
        total_passes=active_passes,
        paid_passes=paid_passes,
        pending_passes=pending_passes,
        couple_notes=couple_notes,
        catering_copy_text=catering_copy_text,
        generated_at=now_ist().strftime("%d %b %Y, %I:%M %p"),
    )


def _sync_linked_invoice_status(con: Any, rids: list[int], status: str) -> None:
    """Keep invoices linked to registrations on the same Paid/Pending status."""
    if not rids or status not in ("Paid", "Pending"):
        return
    placeholders = ", ".join("?" for _ in rids)
    con.execute(
        f"UPDATE invoices SET invoice_status = ? WHERE registration_id IN ({placeholders})",
        (status, *rids),
    )


def _delete_registrations_by_ids(con: Any, rids: list[int]) -> list[tuple[int, str]]:
    """Permanently delete registrations and record Google Sync tombstones so they do not re-import."""
    clean_ids = sorted({int(rid) for rid in rids if rid and int(rid) > 0})
    if not clean_ids:
        return []
    placeholders = ", ".join("?" for _ in clean_ids)
    rows = con.execute(
        f"SELECT id, name, phone, created_at, source_key FROM registrations WHERE id IN ({placeholders})",
        tuple(clean_ids),
    ).fetchall()
    deleted: list[tuple[int, str]] = []
    for r in rows:
        deleted.append((int(r["id"]), str(r["name"] or f"UDAAN-{int(r['id']):04d}")))
        source_key = r["source_key"] or ""
        if source_key.startswith("google:"):
            parts = source_key.split(":", 2)
            keys = {f"{r['created_at']}|{r['phone']}"}
            if len(parts) == 3 and parts[2]:
                if parts[2].startswith("row:"):
                    keys.add(f"{parts[1]}:{parts[2]}")
                else:
                    keys.add(parts[2])
                    keys.add(f"{parts[1]}:{parts[2]}")
            for k in keys:
                con.execute("INSERT INTO deleted_sources(key) VALUES(?) ON CONFLICT(key) DO NOTHING", (k,))
    if deleted:
        del_ids = [item[0] for item in deleted]
        ph_del = ", ".join("?" for _ in del_ids)
        con.execute(f"DELETE FROM registrations WHERE id IN ({ph_del})", tuple(del_ids))
    return deleted


@bp.post("/registrations/<int:rid>/delete")
@login_required
@role_required("admin")
def delete_registration(rid: int):
    with db_conn() as con:
        deleted = _delete_registrations_by_ids(con, [rid])

    deleted_name = deleted[0][1] if deleted else ""
    if deleted_name:
        record_audit(_actor_name(), "Deleted registration", f"UDAAN-{rid:04d} · {deleted_name}")
        publish_event("registration_deleted", f"Deleted registration: {deleted_name}", scope="all", extra={"id": rid})
    msg = f"Permanently deleted {deleted_name}." if deleted_name else "Registration already removed."
    if _is_json_request():
        return jsonify({"ok": True, "id": rid, "message": msg})
    flash(msg, "success")
    return redirect(_after_reg_redirect(url_for("main.registrations")))


@bp.post("/registrations/bulk-delete")
@login_required
@role_required("admin")
def bulk_delete_registrations():
    raw_ids = request.form.getlist("rids")
    if not raw_ids and request.is_json:
        raw_ids = (request.get_json(silent=True) or {}).get("rids") or []
    rids: list[int] = []
    for val in raw_ids:
        try:
            rids.append(int(val))
        except (TypeError, ValueError):
            pass
    if not rids:
        msg = "Select at least one duplicate or fake registration to delete."
        if _is_json_request():
            return jsonify({"ok": False, "error": msg}), 400
        flash(msg, "error")
        return redirect(url_for("main.registrations"))

    with db_conn() as con:
        deleted = _delete_registrations_by_ids(con, rids)

    count = len(deleted)
    if count:
        sample = ", ".join(f"UDAAN-{rid:04d}" for rid, _ in deleted[:5])
        if count > 5:
            sample += f" +{count - 5} more"
        record_audit(_actor_name(), "Bulk deleted registrations", f"{count} removed", sample)
        publish_event("registrations_deleted", f"Deleted {count} duplicate/fake registration(s).", scope="all")
    msg = f"Permanently deleted {count} registration(s)." if count else "No matching registrations found."
    if _is_json_request():
        return jsonify({"ok": True, "deleted": count, "message": msg})
    flash(msg, "success")
    return redirect(_after_reg_redirect(url_for("main.registrations")))


@bp.post("/payments/unclaimed")
@login_required
@role_required("admin", "finance")
def create_unclaimed_payment():
    slab_id = request.form.get("slab_id", type=int)
    amount = request.form.get("amount", type=int)
    payment_method = request.form.get("payment_method", "UPI").strip() or "UPI"
    ocr_reference = request.form.get("ocr_reference", "").strip()[:40]
    notes = request.form.get("notes", "").strip()[:300] or "Unclaimed payment logged by Finance — update name when claimed."

    with db_conn() as con:
        slab = con.execute("SELECT * FROM slabs WHERE id = ?", (slab_id,)).fetchone() if slab_id else con.execute("SELECT * FROM slabs ORDER BY id LIMIT 1").fetchone()
        s2_row = con.execute("SELECT * FROM slabs WHERE LOWER(name) = 'slab 2' ORDER BY id LIMIT 1").fetchone()
    if not slab:
        abort(400)
    raw_is_patan = request.form.get("is_patan", "").strip().lower()
    if raw_is_patan == "2" or (not raw_is_patan and "patan" in str(slab["name"] or "").lower()):
        is_patan_flag = 2
    elif raw_is_patan in ("1", "on", "true"):
        is_patan_flag = 1
    else:
        is_patan_flag = 0
    resolved_amount = amount if (amount is not None and amount >= 0) else slab["price"]
    if resolved_amount == 6777 and s2_row and "couple" not in str(slab["name"] or "").lower():
        slab = s2_row
    if resolved_amount is None:
        msg = "Enter a valid INR amount for this payment."
        if _is_json_request():
            return jsonify({"ok": False, "error": msg}), 400
        flash(msg, "error")
        return redirect(_after_reg_redirect(url_for("main.patan_section") if is_patan_flag else url_for("main.payments")))

    with db_conn() as con:
        inserted = con.execute(
            """
            INSERT INTO registrations (
                name, email, phone, slab_id, amount, payment_status,
                payment_method, ocr_reference, ocr_status, notes,
                guest_count, is_patan, qr_token, created_at
            ) VALUES (?, '', '', ?, ?, 'Paid', ?, ?, ?, ?, ?, ?, ?, ?)
            RETURNING id
            """,
            (
                "Unclaimed Payment",
                slab["id"],
                resolved_amount,
                payment_method,
                ocr_reference or None,
                "Manual UTR recorded" if ocr_reference else None,
                notes,
                2 if "couple" in str(slab["name"]).lower() else 1,
                is_patan_flag,
                secrets.token_urlsafe(20),
                now_ist_iso(),
            ),
        ).fetchone()
        new_id = int(inserted["id"])

    msg = f"Logged Unclaimed Payment (UDAAN-{new_id:04d} · ₹{int(resolved_amount):,} · {slab['name']})."
    record_audit(_actor_name(), "Logged unclaimed money", f"UDAAN-{new_id:04d}", msg)
    publish_event("payment_updated", msg, scope="all", extra={"id": new_id})
    if _is_json_request():
        return jsonify({"ok": True, "id": new_id, "message": msg})
    flash(msg, "success")
    return redirect(_after_reg_redirect(url_for("main.patan_section") if is_patan_flag else url_for("main.payments", selected=new_id)))


@bp.post("/registrations/<int:rid>/payment/update")
@login_required
@role_required("admin", "finance")
def payment_money_update(rid: int):
    body = request.get_json(silent=True) or {}
    raw_amt = request.form.get("amount") if "amount" in request.form else body.get("amount")
    try:
        amount = int(raw_amt) if raw_amt not in (None, "") else None
    except (TypeError, ValueError):
        amount = None
    has_method = "payment_method" in request.form or "payment_method" in body
    payment_method = str(request.form.get("payment_method") if "payment_method" in request.form else (body.get("payment_method") or "")).strip()[:80]
    has_utr = "ocr_reference" in request.form or "ocr_reference" in body
    ocr_reference = str(request.form.get("ocr_reference") if "ocr_reference" in request.form else (body.get("ocr_reference") or "")).strip()[:40]
    payment_status = str(request.form.get("payment_status") or body.get("payment_status") or "").strip()
    if payment_status and payment_status not in {"Pending", "Paid", "Rejected"}:
        payment_status = ""

    with db_conn() as con:
        row = con.execute("SELECT * FROM registrations WHERE id = ?", (rid,)).fetchone()
        if not row:
            abort(404)
        final_amt = amount if (amount is not None and amount >= 0) else row["amount"]
        final_status = payment_status or row["payment_status"]
        final_utr = ocr_reference if has_utr else row["ocr_reference"]
        final_method = payment_method if has_method else row["payment_method"]
        new_ocr_status = row["ocr_status"]
        if ocr_reference and not new_ocr_status:
            new_ocr_status = "Manual UTR recorded"
        new_slab_id = int(row["slab_id"])
        if final_amt == 6777 and int(row["guest_count"] or 1) <= 1:
            s2_row = con.execute("SELECT id FROM slabs WHERE LOWER(name) = 'slab 2' ORDER BY id LIMIT 1").fetchone()
            if s2_row:
                new_slab_id = int(s2_row["id"])
        con.execute(
            """
            UPDATE registrations
            SET slab_id = ?, amount = ?, payment_method = ?, ocr_reference = ?, ocr_status = ?, payment_status = ?
            WHERE id = ?
            """,
            (new_slab_id, final_amt, final_method, final_utr or None, new_ocr_status, final_status, rid),
        )
        if final_status in ("Paid", "Pending"):
            if new_slab_id != int(row["slab_id"]):
                con.execute(
                    "UPDATE invoices SET invoice_status = ?, slab_label = 'Slab 2', utr_ref = COALESCE(NULLIF(?, ''), utr_ref) WHERE registration_id = ? AND COALESCE(entry_count, 1) = 1",
                    (final_status, final_utr or "", rid),
                )
            else:
                con.execute(
                    "UPDATE invoices SET invoice_status = ?, utr_ref = COALESCE(NULLIF(?, ''), utr_ref) WHERE registration_id = ?",
                    (final_status, final_utr or "", rid),
                )

    msg = f"Updated money details for {row['name']} ({final_status}, ₹{int(final_amt or 0):,})."
    record_audit(_actor_name(), "Updated payment amount/UTR", f"UDAAN-{rid:04d} · {row['name']}", msg)
    publish_event("payment_updated", msg, scope="all", extra={"id": rid})
    if _is_json_request():
        return jsonify({"ok": True, "id": rid, "message": msg})
    flash(msg, "success")
    return redirect(_after_reg_redirect(url_for("main.payments", selected=rid)))


@bp.get("/api/merge-targets")
@login_required
@role_required("admin", "finance")
def api_merge_targets():
    patan_scope = request.args.get("patan") == "1" or "/patan" in (request.referrer or "")
    cond = _PATAN_REG_COND if patan_scope else _MAIN_REG_COND
    with db_conn() as con:
        rows = con.execute(
            f"""
            SELECT r.id, r.name, r.phone, r.slab_id, r.amount, r.payment_status, r.ocr_reference,
                   s.name AS slab_name, s.price AS slab_price
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            WHERE {cond}
            ORDER BY r.id DESC
            """
        ).fetchall()
    return jsonify({"ok": True, "targets": _build_merge_targets([dict(r) for r in rows])})


@bp.get("/payments")
@login_required
def payments():
    with db_conn() as con:
        raw_rows = con.execute(
            f"""
            SELECT r.*, s.name AS slab_name, s.price AS slab_price
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            WHERE {_MAIN_REG_COND}
            ORDER BY CASE r.payment_status WHEN 'Pending' THEN 0 WHEN 'Rejected' THEN 1 ELSE 2 END, r.id DESC
            """
        ).fetchall()
        slabs = con.execute(f"SELECT s.id, s.name, s.price, s.is_open FROM slabs s WHERE {_MAIN_VISIBLE_SLABS_COND} ORDER BY s.id").fetchall()
        counts = {
            row["payment_status"]: row["n"]
            for row in con.execute(
                f"SELECT r.payment_status, COUNT(*) AS n FROM registrations r WHERE {_MAIN_REG_COND} GROUP BY r.payment_status"
            ).fetchall()
        }
        patan_summary = _fetch_patan_summary(con)
    upi = _get_upi_settings()
    rows = _attach_duplicate_flags([dict(r) for r in raw_rows])
    _attach_action_metadata(rows, upi)
    dup_count = sum(1 for r in rows if r.get("dup_phone") or r.get("dup_utr"))
    unscanned_count = sum(
        1
        for r in rows
        if r["payment_status"] != "Rejected"
        and (r.get("payment_file") or r.get("payment_file_url"))
        and not (r.get("ocr_status") or "").strip()
    )
    missing_emails_count = sum(
        1
        for r in rows
        if r["payment_status"] == "Paid"
        and (r.get("email") or "").strip()
        and not (r.get("email_sent_at") or "").strip()
    )
    return render_template(
        "payments.html",
        rows=rows,
        slabs=slabs,
        counts=counts,
        unscanned_count=unscanned_count,
        missing_emails_count=missing_emails_count,
        upi_vpa=upi["upi_vpa"],
        upi_payee_name=upi["upi_payee_name"],
        dup_count=dup_count,
        patan_summary=patan_summary,
    )


@bp.post("/payments/batch-ocr")
@login_required
@role_required("admin", "finance")
def batch_payment_ocr():
    patan_only = request.args.get("patan") == "1" or "/patan" in (request.referrer or "")
    result = batch_run_payment_ocr(limit=25, patan_only=patan_only)
    if result.get("mode") == "server" and result.get("processed"):
        record_audit(_actor_name(), "Batch OCR scan", details=result.get("message", ""))
    return jsonify(result)


@bp.post("/payments/send-missing-emails")
@login_required
@role_required("admin")
def send_missing_emails():
    patan_scope = request.form.get("patan") == "1" or "/patan" in (request.referrer or "")
    cond = _PATAN_REG_COND if patan_scope else _MAIN_REG_COND
    with db_conn() as con:
        targets = con.execute(
            f"""
            SELECT r.id, r.name FROM registrations r
            WHERE {cond}
              AND r.payment_status = 'Paid'
              AND TRIM(COALESCE(r.email, '')) != ''
              AND (r.email_sent_at IS NULL OR r.email_sent_at = '')
            ORDER BY r.id
            LIMIT 50
            """
        ).fetchall()
    sent = 0
    failed = 0
    for t in targets:
        rid = int(t["id"])
        try:
            send_payment_confirmation(rid)
            sent_at = now_ist_iso()
            with db_conn() as con:
                con.execute("UPDATE registrations SET email_sent_at = ? WHERE id = ?", (sent_at, rid))
            sent += 1
        except Exception:
            failed += 1
    msg = f"Sent {sent} missing confirmation email(s)." if sent else "No missing confirmation emails sent."
    if failed:
        msg += f" ({failed} failed — check Apps Script settings.)"
    if sent:
        record_audit(_actor_name(), "Sent missing confirmation emails", details=msg)
        publish_event("email_sent", msg, scope="payments")
    if _is_json_request():
        return jsonify({"ok": failed == 0 or sent > 0, "sent": sent, "failed": failed, "message": msg})
    flash(msg, "error" if failed and not sent else "success")
    return redirect(_after_reg_redirect(url_for("main.patan_section") if patan_scope else url_for("main.payments")))


@bp.route("/payments/reconcile", methods=["GET", "POST"])
@login_required
@role_required("admin", "finance")
def reconcile_payments():
    report = None
    sample_used = False
    if request.method == "POST":
        csv_text = request.form.get("csv_text", "")
        uploaded = request.files.get("statement_file")
        if uploaded and getattr(uploaded, "filename", ""):
            raw = uploaded.read()
            try:
                csv_text = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                csv_text = raw.decode("latin-1", errors="replace")
        try:
            report = reconcile_bank_statement_csv(csv_text)
            record_audit(
                _actor_name(),
                "Bank statement reconciliation",
                details=f"{report['total_credits']} credit(s), {len(report['exact_matches'])} exact match(es)",
            )
        except Exception as exc:
            flash(f"Could not parse bank statement: {exc}", "error")
    return render_template("bank_reconcile.html", report=report, sample_used=sample_used)


@bp.post("/registrations/bulk-approve")
@login_required
@role_required("admin", "finance")
def bulk_approve_registrations():
    raw_ids = request.form.getlist("rids")
    if not raw_ids and request.is_json:
        raw_ids = (request.get_json(silent=True) or {}).get("rids") or []
    rids = []
    for val in raw_ids:
        try:
            rids.append(int(val))
        except (TypeError, ValueError):
            pass
    if not rids:
        msg = "Select at least one registration to approve."
        if _is_json_request():
            return jsonify({"ok": False, "error": msg}), 400
        flash(msg, "error")
        return redirect(url_for("main.registrations"))

    approved_count = 0
    emailed_count = 0
    email_failures = 0
    with db_conn() as con:
        placeholders = ", ".join("?" for _ in rids)
        targets = con.execute(
            f"SELECT id, payment_status FROM registrations WHERE id IN ({placeholders})",
            tuple(rids),
        ).fetchall()
        to_approve = [int(t["id"]) for t in targets if t["payment_status"] != "Paid"]
        if to_approve:
            ph2 = ", ".join("?" for _ in to_approve)
            con.execute(
                f"UPDATE registrations SET payment_status = 'Paid' WHERE id IN ({ph2})",
                tuple(to_approve),
            )
            _sync_linked_invoice_status(con, to_approve, "Paid")
            approved_count = len(to_approve)

    for rid in to_approve:
        try:
            send_payment_confirmation(rid)
            sent_at = now_ist_iso()
            with db_conn() as con:
                con.execute("UPDATE registrations SET email_sent_at = ? WHERE id = ?", (sent_at, rid))
            emailed_count += 1
        except Exception:
            email_failures += 1

    msg = f"Approved {approved_count} payment(s)."
    if emailed_count:
        msg += f" Sent {emailed_count} confirmation email(s)."
    if email_failures:
        msg += f" ({email_failures} email(s) failed — verify Apps Script settings.)"
    publish_event("bulk_approved", msg, scope="all")
    if approved_count:
        record_audit(_actor_name(), "Bulk approved payments", details=f"{approved_count} approved · {emailed_count} emailed")
    if _is_json_request():
        return jsonify({"ok": True, "approved": approved_count, "emailed": emailed_count, "message": msg})
    flash(msg, "success")
    return redirect(_after_reg_redirect(url_for("main.registrations")))


@bp.route("/expenses", methods=["GET", "POST"])
@login_required
def expenses():
    if request.method == "POST":
        if str(session.get("role") or "admin") not in ("admin", "finance"):
            msg = "You do not have permission to add or edit expenses."
            if _is_json_request():
                return jsonify({"ok": False, "error": msg}), 403
            return render_template("error.html", code=403, message=msg), 403
        eid = request.form.get("eid", type=int)
        title = request.form.get("title", "").strip()
        category = request.form.get("category", "Venue").strip() or "Miscellaneous"
        if category not in EXPENSE_CATEGORIES:
            category = "Miscellaneous"
        vendor = request.form.get("vendor", "").strip()
        amount = request.form.get("amount", type=int)
        payment_status = request.form.get("payment_status", "Paid").strip()
        if payment_status not in {"Paid", "Pending"}:
            payment_status = "Paid"
        payment_method = request.form.get("payment_method", "").strip()
        expense_date = request.form.get("expense_date", "").strip() or now_ist().strftime("%Y-%m-%d")
        notes = request.form.get("notes", "").strip()

        if not title or amount is None or amount < 0:
            msg = "Expense item title and a valid amount (INR) are required."
            if _is_json_request():
                return jsonify({"ok": False, "error": msg}), 400
            flash(msg, "error")
            return redirect(url_for("main.expenses"))

        try:
            receipt_file = save_upload(request.files.get("receipt_file"))
        except ValueError as exc:
            if _is_json_request():
                return jsonify({"ok": False, "error": str(exc)}), 400
            flash(str(exc), "error")
            return redirect(url_for("main.expenses"))

        now_iso = now_ist_iso()
        with db_conn() as con:
            if eid:
                existing = con.execute("SELECT id FROM expenses WHERE id = ?", (eid,)).fetchone()
                if not existing:
                    abort(404)
                con.execute(
                    """
                    UPDATE expenses SET
                        title = ?, category = ?, vendor = ?, amount = ?,
                        payment_status = ?, payment_method = ?, expense_date = ?,
                        notes = ?, receipt_file = COALESCE(?, receipt_file)
                    WHERE id = ?
                    """,
                    (title, category, vendor, amount, payment_status, payment_method, expense_date, notes, receipt_file, eid),
                )
                msg = f"Updated expense: {title}."
            else:
                con.execute(
                    """
                    INSERT INTO expenses (
                        title, category, vendor, amount, payment_status,
                        payment_method, expense_date, notes, receipt_file, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (title, category, vendor, amount, payment_status, payment_method, expense_date, notes, receipt_file, now_iso),
                )
                msg = f"Added expense: {title} (₹{amount:,})."

        publish_event("expense", msg, scope="all")
        record_audit(_actor_name(), "Updated expense" if eid else "Added expense", title, f"₹{amount:,} · {category} · {payment_status}")
        if _is_json_request():
            return jsonify({"ok": True, "message": msg})
        flash(msg, "success")
        return redirect(url_for("main.expenses"))

    edit_id = request.args.get("edit", type=int) if str(session.get("role") or "admin") in ("admin", "finance") else None
    cat_filter = request.args.get("category", "").strip()
    editing_row = None
    with db_conn() as con:
        rows = con.execute("SELECT * FROM expenses ORDER BY expense_date DESC, id DESC").fetchall()
        rev_row = con.execute(
            f"SELECT COALESCE(SUM(CASE WHEN r.payment_status = 'Paid' THEN COALESCE(r.amount, s.price, 0) ELSE 0 END), 0) AS rev FROM registrations r LEFT JOIN slabs s ON s.id = r.slab_id WHERE {_MAIN_REG_COND}"
        ).fetchone()
        spon_row = con.execute(
            "SELECT COALESCE(SUM(CASE WHEN payment_status = 'Received' THEN COALESCE(amount, 0) ELSE 0 END), 0) AS rev FROM sponsorships"
        ).fetchone()
        avg_slab = con.execute(
            "SELECT price FROM slabs WHERE price IS NOT NULL ORDER BY CASE WHEN is_open = 1 THEN 0 ELSE 1 END, id LIMIT 1"
        ).fetchone()
        if edit_id:
            editing_row = con.execute("SELECT * FROM expenses WHERE id = ?", (edit_id,)).fetchone()

    all_expenses = [dict(r) for r in rows]
    filtered_expenses = [
        r for r in all_expenses if not cat_filter or r["category"].lower() == cat_filter.lower()
    ]
    total_exp = sum(int(r["amount"] or 0) for r in all_expenses)
    paid_exp = sum(int(r["amount"] or 0) for r in all_expenses if r["payment_status"] == "Paid")
    pending_exp = sum(int(r["amount"] or 0) for r in all_expenses if r["payment_status"] != "Paid")
    collected_reg_rev = int(rev_row["rev"] or 0) if rev_row else 0
    collected_spon_rev = int(spon_row["rev"] or 0) if spon_row else 0
    collected_rev = collected_reg_rev + collected_spon_rev
    net_balance = collected_rev - total_exp

    cat_map: dict[str, int] = {}
    for r in all_expenses:
        c = r["category"] or "Miscellaneous"
        cat_map[c] = cat_map.get(c, 0) + int(r["amount"] or 0)
    category_summary = sorted(
        [{"category": k, "total": v} for k, v in cat_map.items()],
        key=lambda x: x["total"],
        reverse=True,
    )

    budgets = _load_expense_budgets()
    budget_rows = []
    for c in EXPENSE_CATEGORIES:
        spent = cat_map.get(c, 0)
        limit = budgets.get(c, 0)
        if spent > 0 or limit > 0:
            pct = round((spent / limit) * 100, 1) if limit > 0 else 0.0
            budget_rows.append({"category": c, "spent": spent, "limit": limit, "pct": pct})
    total_budget = sum(budgets.values())
    avg_ticket = int(avg_slab["price"] or 6555) if avg_slab and avg_slab["price"] else 6555
    break_even_needed = ((abs(net_balance) + avg_ticket - 1) // avg_ticket) if net_balance < 0 else 0

    return render_template(
        "expenses.html",
        rows=filtered_expenses,
        all_count=len(all_expenses),
        categories=EXPENSE_CATEGORIES,
        category_summary=category_summary,
        budgets=budgets,
        budget_rows=budget_rows,
        total_budget=total_budget,
        break_even_needed=break_even_needed,
        avg_ticket=avg_ticket,
        cat_filter=cat_filter,
        editing_row=dict(editing_row) if editing_row else None,
        total_exp=total_exp,
        paid_exp=paid_exp,
        pending_exp=pending_exp,
        collected_rev=collected_rev,
        collected_reg_rev=collected_reg_rev,
        collected_spon_rev=collected_spon_rev,
        net_balance=net_balance,
        today_str=now_ist().strftime("%Y-%m-%d"),
    )


@bp.post("/expenses/budgets")
@login_required
@role_required("admin", "finance")
def save_expense_budgets():
    new_budgets: dict[str, int] = {}
    for idx, c in enumerate(EXPENSE_CATEGORIES):
        raw = request.form.get(f"budget_{idx}", "").strip().replace(",", "")
        if raw.isdigit() and int(raw) > 0:
            new_budgets[c] = int(raw)
    set_setting("expense_budgets", json.dumps(new_budgets))
    record_audit(_actor_name(), "Updated expense budgets", details=f"{len(new_budgets)} category budget(s) set")
    publish_event("expense", "Expense category budgets updated", scope="all")
    flash("Category budgets saved.", "success")
    return redirect(url_for("main.expenses"))


@bp.post("/expenses/<int:eid>/toggle")
@login_required
@role_required("admin", "finance")
def toggle_expense_status(eid: int):
    with db_conn() as con:
        row = con.execute("SELECT id, title, payment_status FROM expenses WHERE id = ?", (eid,)).fetchone()
        if not row:
            abort(404)
        nxt = "Pending" if row["payment_status"] == "Paid" else "Paid"
        con.execute("UPDATE expenses SET payment_status = ? WHERE id = ?", (nxt, eid))
    msg = f"{row['title']} marked {nxt}."
    publish_event("expense", msg, scope="all")
    if _is_json_request():
        return jsonify({"ok": True, "payment_status": nxt, "message": msg})
    flash(msg, "success")
    return redirect(url_for("main.expenses"))


@bp.post("/expenses/<int:eid>/delete")
@login_required
@role_required("admin")
def delete_expense(eid: int):
    with db_conn() as con:
        row = con.execute("SELECT title FROM expenses WHERE id = ?", (eid,)).fetchone()
        if not row:
            abort(404)
        con.execute("DELETE FROM expenses WHERE id = ?", (eid,))
    msg = f"Deleted expense: {row['title']}."
    record_audit(_actor_name(), "Deleted expense", row["title"])
    publish_event("expense", msg, scope="all")
    if _is_json_request():
        return jsonify({"ok": True, "id": eid, "message": msg})
    flash(msg, "success")
    return redirect(url_for("main.expenses"))


@bp.get("/expenses.csv")
@login_required
@role_required("admin", "finance", "viewer")
def expenses_csv():
    with db_conn() as con:
        rows = con.execute("SELECT * FROM expenses ORDER BY expense_date DESC, id DESC").fetchall()
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["ID", "Title", "Category", "Vendor", "Amount INR", "Status", "Payment Mode", "Date", "Notes"])
    for row in rows:
        vals = [
            f"EXP-{row['id']:04d}",
            row["title"],
            row["category"],
            row["vendor"],
            row["amount"],
            row["payment_status"],
            row["payment_method"],
            row["expense_date"],
            row["notes"],
        ]
        writer.writerow(_csv_safe(vals))
    mem = io.BytesIO(output.getvalue().encode("utf-8-sig"))
    return _send_no_cache_file(mem, mimetype="text/csv", download_name="udaan-expenses.csv")


@bp.route("/sponsorships", methods=["GET", "POST"])
@login_required
def sponsorships():
    if request.method == "POST":
        if str(session.get("role") or "admin") not in ("admin", "finance"):
            msg = "You do not have permission to add or update sponsorships."
            if _is_json_request():
                return jsonify({"ok": False, "error": msg}), 403
            return render_template("error.html", code=403, message=msg), 403

        sid = request.form.get("sid", type=int)
        sponsor_name = request.form.get("sponsor_name", "").strip()
        tier = request.form.get("tier", "Gold Sponsor").strip() or "Other"
        if tier not in SPONSOR_TIERS:
            tier = "Other"
        contact_person = request.form.get("contact_person", "").strip()
        phone = request.form.get("phone", "").strip()
        amount = request.form.get("amount", type=int)
        payment_status = request.form.get("payment_status", "Received").strip()
        if payment_status not in {"Received", "Pledged"}:
            payment_status = "Received"
        payment_method = request.form.get("payment_method", "").strip()
        utr_reference = request.form.get("utr_reference", "").strip()[:40]
        received_date = request.form.get("received_date", "").strip() or now_ist().strftime("%Y-%m-%d")
        notes = request.form.get("notes", "").strip()

        if not sponsor_name or amount is None or amount < 0:
            msg = "Sponsor name and a valid amount (INR) are required."
            if _is_json_request():
                return jsonify({"ok": False, "error": msg}), 400
            flash(msg, "error")
            return redirect(url_for("main.sponsorships"))

        try:
            receipt_file = save_upload(request.files.get("receipt_file"))
        except ValueError as exc:
            if _is_json_request():
                return jsonify({"ok": False, "error": str(exc)}), 400
            flash(str(exc), "error")
            return redirect(url_for("main.sponsorships"))

        now_iso = now_ist_iso()
        with db_conn() as con:
            if sid:
                existing = con.execute("SELECT id FROM sponsorships WHERE id = ?", (sid,)).fetchone()
                if not existing:
                    abort(404)
                con.execute(
                    """
                    UPDATE sponsorships SET
                        sponsor_name = ?, tier = ?, contact_person = ?, phone = ?, amount = ?,
                        payment_status = ?, payment_method = ?, utr_reference = ?,
                        received_date = ?, notes = ?, receipt_file = COALESCE(?, receipt_file)
                    WHERE id = ?
                    """,
                    (
                        sponsor_name, tier, contact_person, phone, amount,
                        payment_status, payment_method, utr_reference,
                        received_date, notes, receipt_file, sid,
                    ),
                )
                msg = f"Updated sponsorship: {sponsor_name} (₹{amount:,})."
            else:
                con.execute(
                    """
                    INSERT INTO sponsorships (
                        sponsor_name, tier, contact_person, phone, amount,
                        payment_status, payment_method, utr_reference,
                        received_date, notes, receipt_file, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sponsor_name, tier, contact_person, phone, amount,
                        payment_status, payment_method, utr_reference,
                        received_date, notes, receipt_file, now_iso,
                    ),
                )
                msg = f"Added sponsorship: {sponsor_name} (₹{amount:,})."

        publish_event("sponsorship", msg, scope="all")
        record_audit(
            _actor_name(),
            "Updated sponsorship" if sid else "Added sponsorship",
            sponsor_name,
            f"₹{amount:,} · {tier} · {payment_status}",
        )
        if _is_json_request():
            return jsonify({"ok": True, "message": msg})
        flash(msg, "success")
        return redirect(url_for("main.sponsorships"))

    edit_id = request.args.get("edit", type=int) if str(session.get("role") or "admin") in ("admin", "finance") else None
    tier_filter = request.args.get("tier", "").strip()
    editing_row = None
    with db_conn() as con:
        rows = con.execute("SELECT * FROM sponsorships ORDER BY CASE payment_status WHEN 'Pledged' THEN 0 ELSE 1 END, received_date DESC, id DESC").fetchall()
        reg_row = con.execute(
            f"SELECT COALESCE(SUM(CASE WHEN r.payment_status = 'Paid' THEN COALESCE(r.amount, s.price, 0) ELSE 0 END), 0) AS rev FROM registrations r LEFT JOIN slabs s ON s.id = r.slab_id WHERE {_MAIN_REG_COND}"
        ).fetchone()
        exp_row = con.execute("SELECT COALESCE(SUM(amount), 0) AS exp FROM expenses").fetchone()
        if edit_id:
            editing_row = con.execute("SELECT * FROM sponsorships WHERE id = ?", (edit_id,)).fetchone()

    all_sponsors = [dict(r) for r in rows]
    filtered_sponsors = [
        r for r in all_sponsors if not tier_filter or r["tier"].lower() == tier_filter.lower()
    ]
    total_spon = sum(int(r["amount"] or 0) for r in all_sponsors)
    received_spon = sum(int(r["amount"] or 0) for r in all_sponsors if r["payment_status"] == "Received")
    pledged_spon = sum(int(r["amount"] or 0) for r in all_sponsors if r["payment_status"] != "Received")
    reg_rev = int(reg_row["rev"] or 0) if reg_row else 0
    total_exp = int(exp_row["exp"] or 0) if exp_row else 0
    total_funds = reg_rev + received_spon
    net_balance = total_funds - total_exp

    tier_map: dict[str, int] = {}
    for r in all_sponsors:
        t = r["tier"] or "Other"
        tier_map[t] = tier_map.get(t, 0) + int(r["amount"] or 0)
    tier_summary = sorted(
        [{"tier": k, "total": v} for k, v in tier_map.items()],
        key=lambda x: x["total"],
        reverse=True,
    )

    return render_template(
        "sponsorships.html",
        rows=filtered_sponsors,
        all_count=len(all_sponsors),
        tiers=SPONSOR_TIERS,
        tier_summary=tier_summary,
        tier_filter=tier_filter,
        editing_row=dict(editing_row) if editing_row else None,
        total_spon=total_spon,
        received_spon=received_spon,
        pledged_spon=pledged_spon,
        reg_rev=reg_rev,
        total_funds=total_funds,
        total_exp=total_exp,
        net_balance=net_balance,
        today_str=now_ist().strftime("%Y-%m-%d"),
    )


@bp.post("/sponsorships/<int:sid>/toggle")
@login_required
@role_required("admin", "finance")
def toggle_sponsorship_status(sid: int):
    with db_conn() as con:
        row = con.execute("SELECT id, sponsor_name, payment_status FROM sponsorships WHERE id = ?", (sid,)).fetchone()
        if not row:
            abort(404)
        nxt = "Pledged" if row["payment_status"] == "Received" else "Received"
        con.execute("UPDATE sponsorships SET payment_status = ? WHERE id = ?", (nxt, sid))
    msg = f"{row['sponsor_name']} marked {nxt}."
    record_audit(_actor_name(), "Toggled sponsorship status", row["sponsor_name"], nxt)
    publish_event("sponsorship", msg, scope="all")
    if _is_json_request():
        return jsonify({"ok": True, "payment_status": nxt, "message": msg})
    flash(msg, "success")
    return redirect(url_for("main.sponsorships"))


@bp.post("/sponsorships/<int:sid>/delete")
@login_required
@role_required("admin")
def delete_sponsorship(sid: int):
    with db_conn() as con:
        row = con.execute("SELECT sponsor_name FROM sponsorships WHERE id = ?", (sid,)).fetchone()
        if not row:
            abort(404)
        con.execute("DELETE FROM sponsorships WHERE id = ?", (sid,))
    msg = f"Deleted sponsorship: {row['sponsor_name']}."
    record_audit(_actor_name(), "Deleted sponsorship", row["sponsor_name"])
    publish_event("sponsorship", msg, scope="all")
    if _is_json_request():
        return jsonify({"ok": True, "id": sid, "message": msg})
    flash(msg, "success")
    return redirect(url_for("main.sponsorships"))


@bp.get("/sponsorships.csv")
@login_required
@role_required("admin", "finance", "viewer")
def sponsorships_csv():
    with db_conn() as con:
        rows = con.execute("SELECT * FROM sponsorships ORDER BY received_date DESC, id DESC").fetchall()
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["ID", "Sponsor Name", "Tier", "Contact Person", "Phone", "Amount INR", "Status", "Mode", "UTR / Ref", "Date", "Notes"])
    for row in rows:
        vals = [
            f"SPN-{row['id']:04d}",
            row["sponsor_name"],
            row["tier"],
            row["contact_person"],
            row["phone"],
            row["amount"],
            row["payment_status"],
            row["payment_method"],
            row["utr_reference"],
            row["received_date"],
            row["notes"],
        ]
        writer.writerow(_csv_safe(vals))
    mem = io.BytesIO(output.getvalue().encode("utf-8-sig"))
    return _send_no_cache_file(mem, mimetype="text/csv", download_name="udaan-sponsorships.csv")


@bp.post("/registrations/<int:rid>/ocr")
@login_required
@role_required("admin", "finance")
def payment_ocr(rid: int):
    ocr_text = request.form.get("ocr_text")
    if ocr_text is None and request.is_json:
        ocr_text = (request.get_json(silent=True) or {}).get("ocr_text")

    try:
        result = run_payment_ocr(rid, ocr_text=ocr_text)
    except LookupError:
        abort(404)

    if _is_json_request():
        return jsonify(result)
    flash(result["message"], "error" if result.get("category") == "error" else "success")
    return redirect(_after_reg_redirect(url_for("main.payments", selected=rid)))


@bp.post("/registrations/<int:rid>/upload-proof")
@login_required
@role_required("admin", "finance")
def payment_upload_proof(rid: int):
    with db_conn() as con:
        row = con.execute("SELECT id FROM registrations WHERE id = ?", (rid,)).fetchone()
    if not row:
        abort(404)

    try:
        saved = save_upload(request.files.get("payment_file"))
    except ValueError as exc:
        if _is_json_request():
            return jsonify({"ok": False, "error": str(exc)}), 400
        flash(str(exc), "error")
        return redirect(_after_reg_redirect(url_for("main.payments", selected=rid)))

    if not saved:
        msg = "Choose an image or PDF proof file to upload."
        if _is_json_request():
            return jsonify({"ok": False, "error": msg}), 400
        flash(msg, "error")
        return redirect(_after_reg_redirect(url_for("main.payments", selected=rid)))

    with db_conn() as con:
        con.execute("UPDATE registrations SET payment_file = ? WHERE id = ?", (saved, rid))
    publish_event("proof_uploaded", "Payment proof uploaded", scope="payments", extra={"id": rid})

    result = run_payment_ocr(rid)
    if _is_json_request():
        return jsonify(result)
    flash(result["message"], "error" if result.get("category") == "error" else "success")
    return redirect(_after_reg_redirect(url_for("main.payments", selected=rid)))


@bp.post("/registrations/<int:rid>/review-note")
@login_required
@role_required("admin", "finance")
def payment_review_note(rid: int):
    note = request.form.get("review_note", "").strip()[:1000]
    with db_conn() as con:
        con.execute("UPDATE registrations SET review_note = ? WHERE id = ?", (note, rid))
    publish_event("payment_note", "Review note saved", scope="payments", extra={"id": rid})
    if _is_json_request():
        return jsonify({"ok": True, "message": "Internal review note saved.", "review_note": note})
    flash("Internal review note saved.", "success")
    return redirect(_after_reg_redirect(url_for("main.payments", selected=rid)))


@bp.post("/registrations/<int:rid>/payment/<action>")
@login_required
@role_required("admin", "finance")
def payment_action(rid: int, action: str):
    statuses = {"approve": "Paid", "reject": "Rejected", "pending": "Pending"}
    if action not in statuses:
        abort(404)
    new_status = statuses[action]
    name = ""
    with db_conn() as con:
        row = con.execute("SELECT name FROM registrations WHERE id = ?", (rid,)).fetchone()
        if not row:
            abort(404)
        name = row["name"]
        con.execute("UPDATE registrations SET payment_status = ? WHERE id = ?", (new_status, rid))
        if new_status in ("Paid", "Pending"):
            con.execute("UPDATE invoices SET invoice_status = ? WHERE registration_id = ?", (new_status, rid))

    email_sent_at = None
    msg = f"Payment status updated to {new_status}."
    category = "success"

    if action == "approve":
        try:
            send_payment_confirmation(rid)
            email_sent_at = now_ist_iso()
            with db_conn() as con:
                con.execute("UPDATE registrations SET email_sent_at = ? WHERE id = ?", (email_sent_at, rid))
            msg = "Payment approved and confirmation email sent."
        except Exception as exc:
            msg = f"Payment approved, but confirmation email was not sent: {exc}"
            category = "error"

    publish_event(
        "payment_updated",
        f"{name}: payment marked {new_status}",
        scope="all",
        extra={"id": rid, "payment_status": new_status},
    )
    record_audit(_actor_name(), f"Payment marked {new_status}", f"UDAAN-{rid:04d} · {name}")
    if _is_json_request():
        return jsonify(
            {
                "ok": True,
                "id": rid,
                "payment_status": new_status,
                "email_sent_at": email_sent_at,
                "message": msg,
                "category": category,
            }
        )
    flash(msg, category)
    return redirect(_after_reg_redirect(url_for("main.payments", selected=rid)))


@bp.post("/registrations/<int:rid>/send-confirmation")
@login_required
@role_required("admin")
def resend_confirmation(rid: int):
    try:
        send_payment_confirmation(rid)
        sent_at = now_ist_iso()
        with db_conn() as con:
            con.execute("UPDATE registrations SET email_sent_at = ? WHERE id = ?", (sent_at, rid))
        publish_event("email_sent", "Confirmation email sent", scope="payments", extra={"id": rid})
        if _is_json_request():
            return jsonify({"ok": True, "email_sent_at": sent_at, "message": "Confirmation email sent."})
        flash("Final confirmation email sent.", "success")
    except Exception as exc:
        if _is_json_request():
            return jsonify({"ok": False, "error": f"Confirmation email was not sent: {exc}"}), 400
        flash(f"Confirmation email was not sent: {exc}", "error")
    return redirect(_after_reg_redirect(url_for("main.payments", selected=rid)))


@bp.get("/uploads/<path:filename>")
@login_required
@role_required("admin", "finance", "viewer")
def uploaded_file(filename: str):
    safe_name = secure_filename(filename)
    if not safe_name:
        abort(404)
    if (UPLOAD_DIR / safe_name).is_file():
        return send_from_directory(UPLOAD_DIR, safe_name, as_attachment=False)
    loaded = get_uploaded_file(safe_name) or get_uploaded_file(filename)
    if not loaded:
        abort(404)
    raw_bytes, ctype = loaded
    return send_file(io.BytesIO(raw_bytes), mimetype=ctype, download_name=safe_name)


@bp.route("/slabs", methods=["GET", "POST"])
@login_required
@role_required("admin")
def slabs():
    if request.method == "POST":
        if str(session.get("role") or "admin") != "admin":
            flash("Only Admin accounts can modify slab pricing & confirmation templates.", "error")
            return redirect(url_for("main.slabs"))
        sid = request.form.get("slab_id", type=int)
        price_raw = request.form.get("price", "").strip()
        is_open = 1 if request.form.get("is_open") == "on" else 0
        apply_pending = request.form.get("apply_pending") == "on"
        email_badge = request.form.get("email_badge", "").strip()[:120]
        email_subject = request.form.get("email_subject", "").strip()[:240]
        email_body = request.form.get("email_body", "").strip()[:2500]

        if price_raw and (not price_raw.isdigit() or int(price_raw) < 1):
            flash("Enter a valid positive price, or leave blank for TBD.", "error")
        else:
            new_price = int(price_raw) if price_raw else None
            with db_conn() as con:
                con.execute(
                    """
                    UPDATE slabs
                    SET price = ?, is_open = ?, email_badge = ?, email_subject = ?, email_body = ?
                    WHERE id = ?
                    """,
                    (new_price, is_open, email_badge or None, email_subject or None, email_body or None, sid),
                )
                if new_price is not None and apply_pending:
                    con.execute(
                        "UPDATE registrations SET amount = ? WHERE slab_id = ? AND payment_status = 'Pending' AND amount IS NULL",
                        (new_price, sid),
                    )
            record_audit(_actor_name(), "Updated slab settings", f"Slab #{sid}")
            publish_event("slab_updated", "Slab pricing & email settings updated", scope="all")
            flash("Slab pricing & confirmation email template saved.", "success")
        return redirect(url_for("main.slabs"))

    with db_conn() as con:
        rows = con.execute(
            """
            SELECT s.*, COUNT(r.id) AS count
            FROM slabs s
            LEFT JOIN registrations r ON r.slab_id = s.id
            GROUP BY s.id, s.name, s.price, s.is_open, s.email_badge, s.email_subject, s.email_body
            ORDER BY s.id
            """
        ).fetchall()
    return render_template("slabs.html", rows=rows)


@bp.get("/slabs/<int:sid>/email-preview")
@login_required
@role_required("admin")
def slab_email_preview(sid: int):
    with db_conn() as con:
        slab = con.execute("SELECT * FROM slabs WHERE id = ?", (sid,)).fetchone()
    if not slab:
        abort(404)

    sample_row = {
        "id": 1,
        "name": "Aarav Mehta",
        "slab_name": slab["name"],
        "amount": slab["price"],
        "slab_price": slab["price"],
        "zone": "Zone 1",
        "food": "Regular",
        "home_club": "Rotaract Club",
        "email_badge": slab["email_badge"],
        "email_subject": slab["email_subject"],
        "email_body": slab["email_body"],
    }
    mail_parts = build_confirmation_email(sample_row)
    return Response(mail_parts["htmlBody"], mimetype="text/html")


@bp.route("/operations", methods=["GET", "POST"])
@login_required
@role_required("admin")
def operations():
    if request.method == "POST":
        rid = request.form.get("rid", type=int)
        with db_conn() as con:
            row = con.execute("SELECT room, transport FROM registrations WHERE id = ?", (rid,)).fetchone()
            if not row:
                abort(404)
            room = request.form["room"].strip() if "room" in request.form else (row["room"] or "")
            transport = request.form["transport"].strip() if "transport" in request.form else (row["transport"] or "")
            con.execute(
                "UPDATE registrations SET room = ?, transport = ? WHERE id = ?",
                (room, transport, rid),
            )
        publish_event("logistics_updated", "Room & transport updated", scope="all", extra={"id": rid})
        if _is_json_request():
            return jsonify({"ok": True, "id": rid, "room": room, "transport": transport, "message": "Logistics saved."})
        flash("Participant logistics updated.", "success")
        return redirect(url_for("main.operations"))

    with db_conn() as con:
        rows = con.execute(
            """
            SELECT r.*, s.name AS slab_name
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            ORDER BY r.checked_in ASC, r.name ASC
            """
        ).fetchall()
    return render_template("operations.html", rows=rows)


@bp.get("/desk")
@login_required
@role_required("admin")
def desk():
    with db_conn() as con:
        rows = con.execute(
            """
            SELECT r.*, s.name AS slab_name
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            ORDER BY r.checked_in ASC, r.name ASC
            """
        ).fetchall()
    kit_count = sum(1 for r in rows if int(r["kit_issued"] or 0) == 1)
    pending_gate_count = sum(1 for r in rows if r["payment_status"] not in ("Paid", "Rejected"))
    return render_template("desk.html", rows=rows, kit_count=kit_count, pending_gate_count=pending_gate_count)


@bp.post("/desk/<int:rid>/kit")
@login_required
@role_required("admin")
def toggle_kit_issued(rid: int):
    with db_conn() as con:
        row = con.execute("SELECT id, name, kit_issued FROM registrations WHERE id = ?", (rid,)).fetchone()
        if not row:
            abort(404)
        nxt = 0 if int(row["kit_issued"] or 0) else 1
        ts = now_ist_iso() if nxt else None
        con.execute("UPDATE registrations SET kit_issued = ?, kit_issued_at = ? WHERE id = ?", (nxt, ts, rid))
    verb = "issued Welcome Kit" if nxt else "marked Welcome Kit pending"
    record_audit(_actor_name(), "Updated welcome kit", f"UDAAN-{rid:04d} · {row['name']}", "Kit Given" if nxt else "Kit Pending")
    publish_event("kit_updated", f"{row['name']}: {verb}", scope="all")
    msg = f"{row['name']}: Welcome Kit marked {'Given' if nxt else 'Pending'}."
    if _is_json_request():
        return jsonify({"ok": True, "rid": rid, "kit_issued": nxt, "message": msg})
    flash(msg, "success")
    return redirect(request.referrer or url_for("main.desk"))


def _set_checkin_state(token: str, checked_in: int) -> dict[str, Any]:
    ts = now_ist_iso() if checked_in else None
    with db_conn() as con:
        r = con.execute("SELECT id, name FROM registrations WHERE qr_token = ?", (token,)).fetchone()
        if not r:
            raise LookupError("Participant not found.")
        con.execute(
            "UPDATE registrations SET checked_in = ?, checked_in_at = ? WHERE id = ?",
            (checked_in, ts, r["id"]),
        )
    verb = "checked in" if checked_in else "check-in undone"
    publish_event(
        "checkin_updated",
        f"{r['name']} {verb}",
        scope="all",
        extra={"id": r["id"], "checked_in": checked_in, "checked_in_at": ts},
    )
    return {"id": r["id"], "name": r["name"], "checked_in": checked_in, "checked_in_at": ts}


@bp.post("/checkin/<token>")
@login_required
@role_required("admin")
def checkin(token: str):
    try:
        info = _set_checkin_state(token, 1)
    except LookupError:
        abort(404)
    if _is_json_request():
        return jsonify({"ok": True, **info, "message": f"{info['name']} checked in."})
    flash(f"{info['name']} checked in.", "success")
    ref = request.referrer or ""
    if "/operations" in ref:
        return redirect(url_for("main.operations"))
    if f"/checkin/{token}" in ref:
        return redirect(url_for("main.checkin_landing", token=token))
    return redirect(url_for("main.desk"))


@bp.post("/checkout/<token>")
@login_required
@role_required("admin")
def checkout(token: str):
    try:
        info = _set_checkin_state(token, 0)
    except LookupError:
        abort(404)
    if _is_json_request():
        return jsonify({"ok": True, **info, "message": f"Check-in undone for {info['name']}."})
    flash(f"Check-in undone for {info['name']}.", "success")
    ref = request.referrer or ""
    if "/operations" in ref:
        return redirect(url_for("main.operations"))
    return redirect(url_for("main.desk"))


@bp.get("/checkin/<token>")
@login_required
@role_required("admin")
def checkin_landing(token: str):
    with db_conn() as con:
        row = con.execute(
            """
            SELECT r.*, s.name AS slab_name
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            WHERE r.qr_token = ?
            """,
            (token,),
        ).fetchone()
    if not row:
        abort(404)
    return render_template("checkin.html", row=row)


def _make_qr_png(url: str) -> io.BytesIO:
    qr = qrcode.QRCode(version=None, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=8, border=2)
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#0f172a", back_color="#ffffff")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf


@bp.get("/qr/<int:rid>")
@login_required
@role_required("admin", "finance", "viewer")
def qr_code(rid: int):
    with db_conn() as con:
        row = con.execute("SELECT qr_token, name FROM registrations WHERE id = ?", (rid,)).fetchone()
    if not row:
        abort(404)
    _, port = get_server_host_port()
    base = get_public_base_url(request.url_root, port)
    target = base.rstrip("/") + url_for("main.checkin_landing", token=row["qr_token"])
    buf = _make_qr_png(target)
    return send_file(buf, mimetype="image/png", download_name=f"udaan-qr-{rid:04d}.png")


@bp.get("/passes")
@login_required
@role_required("admin")
def passes():
    with db_conn() as con:
        rows = con.execute(
            """
            SELECT r.*, s.name AS slab_name
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            WHERE r.payment_status = 'Paid'
            ORDER BY r.name ASC
            """
        ).fetchall()
    return render_template("passes.html", rows=rows)


@bp.route("/announcements", methods=["GET", "POST"])
@login_required
@role_required("admin")
def announcements():
    if request.method == "POST":
        title = request.form.get("title", "").strip()
        body = request.form.get("body", "").strip()
        if title and body:
            with db_conn() as con:
                con.execute(
                    "INSERT INTO announcements(title, body, created_at) VALUES(?, ?, ?)",
                    (title, body, now_ist_iso()),
                )
            publish_event("announcement_created", f"Notice published: {title}", scope="all")
            flash("Announcement published.", "success")
        else:
            flash("Title and message are required.", "error")
        return redirect(url_for("main.announcements"))

    with db_conn() as con:
        rows = con.execute("SELECT * FROM announcements ORDER BY id DESC").fetchall()
    return render_template("announcements.html", rows=rows)


@bp.post("/announcements/<int:aid>/delete")
@login_required
@role_required("admin")
def delete_announcement(aid: int):
    with db_conn() as con:
        con.execute("DELETE FROM announcements WHERE id = ?", (aid,))
    publish_event("announcement_deleted", "Announcement removed", scope="all")
    flash("Announcement deleted.", "success")
    return redirect(url_for("main.announcements"))


@bp.route("/google-sync", methods=["GET", "POST"])
@login_required
@role_required("admin")
def google_sync():
    if request.method == "POST":
        if str(session.get("role") or "admin") != "admin":
            flash("Only Admin accounts can modify Google Form sync URLs.", "error")
            return redirect(url_for("main.google_sync"))
        if request.form.get("assign_legacy") == "yes":
            legacy_url = get_setting("google_script_url").strip()
            legacy_token = get_setting("google_script_token").strip()
            legacy_slab_key = request.form.get("legacy_slab", "").strip()
            valid_keys = {key for key, _ in SLAB_SOURCES}
            if not legacy_url or not legacy_token:
                flash("No previous single-form connection was found to assign.", "error")
            elif legacy_slab_key not in valid_keys:
                flash("Choose which slab the already-deployed Google Form belongs to.", "error")
            else:
                set_setting(f"google_source_{legacy_slab_key}_url", legacy_url)
                set_setting(f"google_source_{legacy_slab_key}_token", legacy_token)
                flash("Existing Google connection assigned to the selected slab form.", "success")
            return redirect(url_for("main.google_sync"))

        if request.form.get("dismiss_legacy") == "yes":
            delete_setting("google_script_url")
            delete_setting("google_script_token")
            flash("Legacy connection notice dismissed.", "success")
            return redirect(url_for("main.google_sync"))

        planned: list[tuple[str, str, str, str]] = []
        seen_urls: dict[str, str] = {}
        for source_key, slab_name in SLAB_SOURCES:
            url = request.form.get(f"url_{source_key}", "").strip()
            token_value = request.form.get(f"token_{source_key}", "").strip()
            _, existing_token = source_config(source_key)
            if url:
                norm_url = url.rstrip("/")
                if norm_url in seen_urls:
                    flash(
                        f"{slab_name} cannot reuse the same Apps Script URL as {seen_urls[norm_url]}. "
                        "Use a separate Google Form/Sheet per slab or leave unused slabs blank.",
                        "error",
                    )
                    return redirect(url_for("main.google_sync"))
                seen_urls[norm_url] = slab_name
                if not token_value and not existing_token:
                    flash(f"Please enter the access token for {slab_name}.", "error")
                    return redirect(url_for("main.google_sync"))
                planned.append((source_key, slab_name, url, token_value or existing_token))
            else:
                planned.append((source_key, slab_name, "", ""))

        for source_key, _, url, token_value in planned:
            set_setting(f"google_source_{source_key}_url", url)
            set_setting(f"google_source_{source_key}_token", token_value)

        if request.form.get("sync_now") == "1":
            try:
                imported, skipped = sync_google_sheets(notify=True)
                msg = f"Saved & synced: {imported} new imported, {skipped} unchanged."
                if imported:
                    record_audit(_actor_name(), "Synced Google Forms", details=msg)
                flash(msg, "success")
            except Exception as exc:
                flash(f"Connections saved, but sync hit an error: {exc}", "error")
        else:
            flash("Google Form connections saved.", "success")
        return redirect(url_for("main.google_sync"))

    sources = []
    inv_cfg = get_invoice_settings()
    with db_conn() as con:
        slab_prices = {r["name"]: r["price"] for r in con.execute("SELECT name, price FROM slabs").fetchall()}
        del_row = con.execute("SELECT COUNT(*) AS cnt FROM deleted_sources").fetchone()
        deleted_block_count = int(del_row["cnt"] or 0) if del_row else 0
        recent_google = con.execute(
            """
            SELECT r.id, r.name, r.partner_name, r.phone, r.zone, r.food, r.partner_food,
                   r.guest_count, r.amount, r.payment_status, r.payment_file_url,
                   r.source_key, r.created_at, s.name AS slab_name
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            WHERE r.source_key LIKE 'google:%'
            ORDER BY r.id DESC
            LIMIT 12
            """
        ).fetchall()
    for source_key, slab_name in SLAB_SOURCES:
        url, token = source_config(source_key)
        raw_p = slab_prices.get(slab_name)
        eff_p = raw_p if raw_p is not None else (inv_cfg["couple_price"] if "couple" in slab_name.lower() else None)
        sources.append(
            {
                "key": source_key,
                "name": slab_name,
                "url": url,
                "connected": bool(url and token),
                "price": eff_p,
                "price_is_fallback": raw_p is None and eff_p is not None,
            }
        )

    legacy = legacy_connection_info()
    return render_template(
        "google_sync.html",
        sources=sources,
        legacy_url=legacy["url"],
        legacy_connected=legacy["connected"],
        recent_google=[dict(r) for r in recent_google],
        deleted_block_count=deleted_block_count,
    )


@bp.post("/google-sync/inspect")
@login_required
@role_required("admin")
def google_sync_inspect():
    body = request.get_json(silent=True) or {}
    target = str(request.form.get("source_key") or body.get("source_key") or "all").strip()
    valid_keys = [k for k, _ in SLAB_SOURCES]
    if target != "all" and target not in valid_keys:
        return jsonify({"ok": False, "error": "Invalid form source key."}), 400

    targets = [k for k, _, _, _ in configured_sources()] if target == "all" else [target]
    if not targets:
        return jsonify({"ok": False, "error": "Connect at least one form URL and token first."}), 400

    results = []
    for key in targets:
        try:
            results.append(inspect_google_sheet(key))
        except Exception as exc:
            results.append({
                "ok": False,
                "source_key": key,
                "slab_name": dict(SLAB_SOURCES).get(key, key),
                "error": str(exc),
            })
    return jsonify({"ok": True, "results": results})


@bp.post("/google-sync/reset-deleted")
@login_required
@role_required("admin")
def google_sync_reset_deleted():
    with db_conn() as con:
        del_row = con.execute("SELECT COUNT(*) AS cnt FROM deleted_sources").fetchone()
        cleared = int(del_row["cnt"] or 0) if del_row else 0
        con.execute("DELETE FROM deleted_sources")

    imported = 0
    skipped = 0
    sync_err = ""
    if configured_sources():
        try:
            imported, skipped = sync_google_sheets(notify=True)
        except Exception as exc:
            sync_err = str(exc)

    msg = f"Cleared {cleared} deleted blocklist item(s); synced {imported} new submission(s)."
    if sync_err:
        msg = f"Cleared {cleared} deleted blocklist item(s), but sync reported: {sync_err}"
    record_audit(_actor_name(), "Cleared Google Sync blocklist", f"{cleared} cleared · {imported} synced", msg)
    if _is_json_request():
        return jsonify({
            "ok": not bool(sync_err),
            "cleared": cleared,
            "imported": imported,
            "skipped": skipped,
            "message": msg,
            "error": sync_err or None,
        }), (400 if sync_err else 200)
    flash(msg, "warning" if sync_err else "success")
    return redirect(request.referrer or url_for("main.google_sync"))


@bp.post("/google-sync/run")
@login_required
@role_required("admin")
def google_sync_run():
    try:
        imported, skipped = sync_google_sheets(notify=True)
        detail = get_setting("last_sync_message").strip()
        msg = detail or f"Sync complete: {imported} new imported, {skipped} unchanged."
        if imported:
            record_audit(_actor_name(), "Synced Google Forms", details=msg)
        if _is_json_request():
            return jsonify({"ok": True, "imported": imported, "skipped": skipped, "message": msg})
        flash(msg, "success")
    except Exception as exc:
        msg = f"Google Sheets sync failed: {exc}"
        if _is_json_request():
            return jsonify({"ok": False, "error": msg}), 400
        flash(msg, "error")
    return redirect(request.referrer or url_for("main.google_sync"))


@bp.post("/api/google-webhook")
def google_webhook():
    """Instant webhook called by Google Apps Script onFormSubmit trigger."""
    body = request.get_json(silent=True) or {}
    token = str(body.get("token") or request.form.get("token") or "").strip()
    matches = find_sources_for_token(token)
    if not matches:
        return jsonify({"ok": False, "error": "Unauthorized"}), 401

    total_imported = 0
    total_skipped = 0
    for source_key, slab_name, script_url, src_token in matches:
        try:
            imp, skp = sync_one_google_sheet(source_key, slab_name, script_url, src_token)
            total_imported += imp
            total_skipped += skp
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc)}), 500

    if total_imported > 0:
        record_audit("Google Webhook", "New form registration", f"{total_imported} instant form entry", f"Imported: {total_imported}")
        publish_event(
            "registration_imported",
            f"Google Form received {total_imported} new submission(s).",
            scope="all",
            extra={"imported": total_imported},
        )
    return jsonify({"ok": True, "imported": total_imported, "skipped": total_skipped})


def _query_filtered_registrations_export(
    section: str | None = None,
    *,
    default_paid_only: bool = False,
) -> tuple[list[Any], bool]:
    q = request.args.get("q", "").strip().lower()
    status_filter = request.args.get("status", "").strip().lower()
    effective_status = status_filter if status_filter else ("paid" if default_paid_only else "")
    zone_filter = request.args.get("zone", "").strip().lower()
    food_filter = request.args.get("food", "").strip().lower()
    slab_filter = request.args.get("slab", "").strip().lower()
    eff_section = (section or request.args.get("section", "main")).strip().lower()
    if eff_section == "patan":
        cond = _PATAN_REG_COND
    elif eff_section == "all":
        cond = "1=1"
    else:
        cond = _MAIN_REG_COND

    with db_conn() as con:
        rows = con.execute(
            f"""
            SELECT r.id, r.name, r.email, r.phone, r.slab_id, s.name AS slab, s.price AS slab_price, r.amount,
                   r.payment_status, r.payment_method, r.home_club, r.zone, r.food, r.guest_count,
                   r.partner_name, r.partner_food, r.ocr_reference,
                   r.room, r.transport, r.checked_in, r.checked_in_at, r.kit_issued, r.boarded, r.created_at
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            WHERE {cond}
            ORDER BY s.id ASC, r.id ASC
            """
        ).fetchall()

    filtered = []
    for row in rows:
        z_lbl = format_zone_label(row["zone"]).lower()
        f_lbl = format_food_label(row["food"]).lower()
        p_f_lbl = format_food_label(row["partner_food"]).lower() if row["partner_food"] else ""
        s_lbl = str(row["slab"] or "").lower()
        st_lbl = str(row["payment_status"] or "").lower()
        if q and not any(
            q in str(row[k] or "").lower()
            for k in ("name", "email", "phone", "home_club", "partner_name")
        ) and q not in f"udaan-{row['id']:04d}":
            continue
        if effective_status and effective_status != "all" and st_lbl != effective_status:
            continue
        if zone_filter and z_lbl != zone_filter:
            continue
        if food_filter and f_lbl != food_filter and p_f_lbl != food_filter:
            continue
        if slab_filter and s_lbl != slab_filter:
            continue
        filtered.append(row)
    has_filters = any((q, status_filter, zone_filter, food_filter, slab_filter))
    return filtered, has_filters


def _export_registrations_csv_response(section: str, base_name: str, filtered_name: str):
    filtered, has_filters = _query_filtered_registrations_export(section=section)

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            "ID",
            "Name",
            "Email",
            "Phone",
            "Slab",
            "Guests",
            "Amount INR",
            "Payment Status",
            "UTR Reference",
            "Home Club",
            "Zone",
            "Food",
            "Partner Name",
            "Partner Food",
            "Room",
            "Transport",
            "Checked In",
            "Checked In At",
            "Created At",
        ]
    )
    for row in filtered:
        vals = [
            f"UDAAN-{row['id']:04d}",
            row["name"],
            row["email"],
            row["phone"],
            row["slab"],
            row["guest_count"] or 1,
            row["amount"],
            row["payment_status"],
            row["ocr_reference"] or "",
            row["home_club"],
            format_zone_label(row["zone"]),
            format_food_label(row["food"]),
            row["partner_name"] or "",
            row["partner_food"] or "",
            row["room"],
            row["transport"],
            row["checked_in"],
            row["checked_in_at"],
            row["created_at"],
        ]
        writer.writerow(_csv_safe(vals))
    mem = io.BytesIO(output.getvalue().encode("utf-8-sig"))
    fname = filtered_name if has_filters else base_name
    return _send_no_cache_file(mem, mimetype="text/csv", download_name=fname)


def _build_slab_and_zone_summary_data(
    filtered: list[Any],
    catalog_rows: list[dict[str, Any]],
    *,
    section: str,
    has_filters: bool,
    paid_only: bool = True,
) -> dict[str, Any]:
    """Compute Slab Counting & Revenue Summary + Zone-Wise Summary tables shared by full & summary PDFs."""
    active_rows = (
        [r for r in filtered if r["payment_status"] == "Paid"]
        if paid_only
        else [r for r in filtered if r["payment_status"] != "Rejected"]
    )
    paid_rows = [r for r in active_rows if r["payment_status"] == "Paid"]
    pend_rows = [] if paid_only else [r for r in active_rows if r["payment_status"] == "Pending"]
    total_guests = sum(max(1, int(r["guest_count"] or 1)) for r in active_rows)
    paid_amt = sum(int(r["amount"] or 0) for r in paid_rows)
    pend_amt = sum(int(r["amount"] or 0) for r in pend_rows)
    total_amt = paid_amt + pend_amt
    checked_cnt = sum(1 for r in active_rows if int(r["checked_in"] or 0) == 1)
    single_cnt = sum(1 for r in active_rows if not _is_couple_registration(r))
    couple_cnt = sum(1 for r in active_rows if _is_couple_registration(r))

    slab_summary_rows: list[list[str]] = []
    sum_reg = 0
    sum_guests = 0
    sum_paid_cnt = 0
    sum_pend_cnt = 0
    sum_paid_amt = 0
    sum_pend_amt = 0
    for s in catalog_rows:
        sid = int(s["id"])
        s_rows = [r for r in active_rows if int(r["slab_id"]) == sid]
        if section == "patan" and not s_rows and "patan" not in str(s["name"]).lower():
            continue
        if has_filters and not s_rows:
            continue
        s_paid_cnt = sum(1 for r in s_rows if r["payment_status"] == "Paid")
        s_pend_cnt = 0 if paid_only else sum(1 for r in s_rows if r["payment_status"] == "Pending")
        s_guests = sum(max(1, int(r["guest_count"] or 1)) for r in s_rows)
        s_p_amt = sum(int(r["amount"] or 0) for r in s_rows if r["payment_status"] == "Paid")
        s_u_amt = 0 if paid_only else sum(int(r["amount"] or 0) for r in s_rows if r["payment_status"] == "Pending")
        s_tot = s_p_amt + s_u_amt
        unit_lbl = f"₹{int(s['price']):,}" if s["price"] is not None else "Custom"

        sum_reg += len(s_rows)
        sum_guests += s_guests
        sum_paid_cnt += s_paid_cnt
        sum_pend_cnt += s_pend_cnt
        sum_paid_amt += s_p_amt
        sum_pend_amt += s_u_amt

        if paid_only:
            slab_summary_rows.append([
                str(s["name"]),
                unit_lbl,
                f"{len(s_rows)}",
                f"{s_guests}",
                f"{s_paid_cnt} Paid",
                f"₹{s_p_amt:,}",
            ])
        else:
            slab_summary_rows.append([
                str(s["name"]),
                unit_lbl,
                f"{len(s_rows)}",
                f"{s_guests}",
                f"{s_paid_cnt} Paid / {s_pend_cnt} Pend",
                f"₹{s_p_amt:,}",
                f"₹{s_u_amt:,}",
                f"₹{s_tot:,}",
            ])

    if paid_only:
        slab_section = {
            "heading": "Slab Counting & Revenue Summary",
            "subheading": f"{sum_reg} Paid Registrations  ·  Grand Total:  ₹{sum_paid_amt:,}",
            "accent": "#4f46e5",
            "headers": ["Slab Name", "Slab Price", "Registrations", "Guest Heads", "Status", "Paid Money"],
            "rows": slab_summary_rows,
            "totals_row": [
                "TOTAL",
                "Paid Only",
                f"{sum_reg}",
                f"{sum_guests}",
                f"{sum_paid_cnt} Paid",
                f"₹{sum_paid_amt:,}",
            ],
            "col_weights": [1.85, 1.05, 1.00, 1.00, 1.25, 1.30],
            "pill_cols": {0, 4},
            "empty_msg": "No paid slab registrations match this filter.",
        }
    else:
        slab_section = {
            "heading": "Slab Counting & Revenue Summary",
            "subheading": f"{sum_reg} Registrations  ·  Grand Total:  ₹{sum_paid_amt + sum_pend_amt:,}",
            "accent": "#4f46e5",
            "headers": ["Slab Name", "Slab Price", "Registrations", "Guest Heads", "Paid / Pending", "Paid Money", "Pending Dues", "Total Money"],
            "rows": slab_summary_rows,
            "totals_row": [
                "TOTAL",
                "All Slabs",
                f"{sum_reg}",
                f"{sum_guests}",
                f"{sum_paid_cnt} Paid / {sum_pend_cnt} Pend",
                f"₹{sum_paid_amt:,}",
                f"₹{sum_pend_amt:,}",
                f"₹{sum_paid_amt + sum_pend_amt:,}",
            ],
            "col_weights": [1.75, 0.95, 0.92, 0.92, 1.45, 1.08, 1.08, 1.12],
            "pill_cols": {0, 4},
            "empty_msg": "No slab registrations match this filter.",
        }

    zone_agg: dict[str, dict[str, int]] = {}
    for r in active_rows:
        z_lbl = format_zone_label(r["zone"])
        z_d = zone_agg.setdefault(
            z_lbl,
            {"passes": 0, "guests": 0, "regular": 0, "jain": 0, "paid": 0, "pend": 0, "paid_amt": 0, "pend_amt": 0},
        )
        guests = max(1, int(r["guest_count"] or 1))
        z_d["passes"] += 1
        z_d["guests"] += guests
        f_main = format_food_label(r["food"])
        p_food_raw = str(r["partner_food"] or "").strip()
        f_splits = (
            [(f_main, 1), (format_food_label(p_food_raw), guests - 1)]
            if (guests > 1 and p_food_raw)
            else [(f_main, guests)]
        )
        for plate_lbl, plate_cnt in f_splits:
            if "jain" in plate_lbl.lower():
                z_d["jain"] += plate_cnt
            else:
                z_d["regular"] += plate_cnt
        amt = int(r["amount"] or 0)
        if r["payment_status"] == "Paid":
            z_d["paid"] += 1
            z_d["paid_amt"] += amt
        else:
            z_d["pend"] += 1
            z_d["pend_amt"] += amt

    ordered_zones = sorted(zone_agg.keys(), key=_zone_sort_key)
    zone_summary_rows: list[list[str]] = []
    z_tot_passes = z_tot_guests = z_tot_reg = z_tot_jain = z_tot_paid = z_tot_pend = z_tot_p_amt = z_tot_u_amt = 0
    for z_lbl in ordered_zones:
        d = zone_agg[z_lbl]
        z_tot = d["paid_amt"] + d["pend_amt"]
        z_tot_passes += d["passes"]
        z_tot_guests += d["guests"]
        z_tot_reg += d["regular"]
        z_tot_jain += d["jain"]
        z_tot_paid += d["paid"]
        z_tot_pend += d["pend"]
        z_tot_p_amt += d["paid_amt"]
        z_tot_u_amt += d["pend_amt"]
        if paid_only:
            zone_summary_rows.append([
                z_lbl,
                f"{d['passes']}",
                f"{d['guests']}",
                f"{d['regular']}",
                f"{d['jain']}",
                f"{d['paid']} Paid",
                f"₹{d['paid_amt']:,}",
            ])
        else:
            zone_summary_rows.append([
                z_lbl,
                f"{d['passes']}",
                f"{d['guests']}",
                f"{d['regular']}",
                f"{d['jain']}",
                f"{d['paid']} Paid / {d['pend']} Pend",
                f"₹{d['paid_amt']:,}",
                f"₹{d['pend_amt']:,}",
                f"₹{z_tot:,}",
            ])

    if paid_only:
        zone_section = {
            "heading": "Zone-Wise Summary — Passes, Food & Revenue",
            "subheading": f"{len(ordered_zones)} Zone(s)  ·  {z_tot_reg} Regular + {z_tot_jain} Jain Plates",
            "accent": "#059669",
            "headers": ["Zone", "Registrations", "Guests", "Regular", "Jain", "Status", "Paid Money"],
            "rows": zone_summary_rows,
            "totals_row": [
                "TOTAL",
                f"{z_tot_passes}",
                f"{z_tot_guests}",
                f"{z_tot_reg}",
                f"{z_tot_jain}",
                f"{z_tot_paid} Paid",
                f"₹{z_tot_p_amt:,}",
            ],
            "col_weights": [1.15, 0.95, 0.85, 0.90, 0.85, 1.20, 1.30],
            "pill_cols": {0, 5},
            "empty_msg": "No paid zone breakdown available for this filter.",
        }
        kpi_cards = [
            ("Paid Registrations", f"{len(paid_rows)} ({total_guests} Guests)", "#4f46e5"),
            ("Paid Revenue", f"₹{paid_amt:,}", "#10b981"),
            ("Single / Couple", f"{single_cnt} Single · {couple_cnt} Couple", "#8b5cf6"),
            ("Paid Food Plates", f"{z_tot_reg} Regular · {z_tot_jain} Jain", "#0ea5e9"),
        ]
    else:
        zone_section = {
            "heading": "Zone-Wise Summary — Passes, Food & Revenue",
            "subheading": f"{len(ordered_zones)} Zone(s)  ·  {z_tot_reg} Regular + {z_tot_jain} Jain Plates",
            "accent": "#059669",
            "headers": ["Zone", "Registrations", "Guests", "Regular", "Jain", "Paid / Pending", "Paid Money", "Pending Dues", "Total Money"],
            "rows": zone_summary_rows,
            "totals_row": [
                "TOTAL",
                f"{z_tot_passes}",
                f"{z_tot_guests}",
                f"{z_tot_reg}",
                f"{z_tot_jain}",
                f"{z_tot_paid} Paid / {z_tot_pend} Pend",
                f"₹{z_tot_p_amt:,}",
                f"₹{z_tot_u_amt:,}",
                f"₹{z_tot_p_amt + z_tot_u_amt:,}",
            ],
            "col_weights": [1.08, 0.88, 0.78, 0.84, 0.78, 1.45, 1.08, 1.08, 1.12],
            "pill_cols": {0, 5},
            "empty_msg": "No zone breakdown available for this filter.",
        }
        kpi_cards = [
            ("Registrations", f"{len(active_rows)} ({total_guests} Guests)", "#4f46e5"),
            ("Paid Collected", f"₹{paid_amt:,} ({len(paid_rows)} Paid)", "#10b981"),
            ("Pending Dues", f"₹{pend_amt:,} ({len(pend_rows)} Pend)", "#f59e0b"),
            ("Total Slab Money", f"₹{total_amt:,} · {z_tot_reg}R/{z_tot_jain}J", "#0ea5e9"),
        ]

    return {
        "slab_section": slab_section,
        "zone_section": zone_section,
        "kpi_cards": kpi_cards,
        "checked_cnt": checked_cnt,
        "total_guests": total_guests,
    }


def _zone_sort_key(lbl: str) -> tuple[int, str]:
    if lbl == "Unassigned":
        return (2, lbl)
    m = re.search(r"(\d+)", lbl)
    return (0, f"{int(m.group(1)):04d}") if m else (1, lbl.lower())


def _is_couple_registration(r: Any) -> bool:
    """Return True when registration is a Couple pass (2+ guests, partner name, or Couple slab)."""
    slab_low = str(r["slab"] or "").strip().lower()
    return (
        max(1, int(r["guest_count"] or 1)) >= 2
        or bool(str(r["partner_name"] or "").strip())
        or "couple" in slab_low
    )


def _load_export_context(section: str | None = None, *, default_paid_only: bool = True) -> dict[str, Any]:
    """Load filtered Paid-by-default registrations, slab catalog, summary stats, and Single/Couple splits."""
    eff_section = section if section in {"main", "patan"} else request.args.get("section", "main").strip().lower()
    if eff_section not in {"main", "patan"}:
        eff_section = "main"
    status_filter = request.args.get("status", "").strip().lower()
    paid_only_mode = default_paid_only and status_filter not in {"pending", "all", "rejected"}
    filtered, has_filters = _query_filtered_registrations_export(
        section=eff_section,
        default_paid_only=default_paid_only,
    )

    with db_conn() as con:
        if eff_section == "patan":
            catalog_rows = [dict(s) for s in con.execute("SELECT id, name, price FROM slabs ORDER BY id").fetchall()]
        else:
            catalog_rows = [
                dict(s)
                for s in con.execute(f"SELECT id, name, price FROM slabs s WHERE {_MAIN_VISIBLE_SLABS_COND} ORDER BY s.id").fetchall()
            ]
    seen_slab_ids = {int(s["id"]) for s in catalog_rows}
    for r in filtered:
        sid = int(r["slab_id"])
        if sid not in seen_slab_ids:
            seen_slab_ids.add(sid)
            catalog_rows.append({"id": sid, "name": r["slab"], "price": r["slab_price"]})

    summary_data = _build_slab_and_zone_summary_data(
        filtered,
        catalog_rows,
        section=eff_section,
        has_filters=has_filters,
        paid_only=paid_only_mode,
    )
    active_rows = list(filtered) if status_filter == "rejected" else [r for r in filtered if r["payment_status"] != "Rejected"]
    single_rows = sorted(
        [r for r in active_rows if not _is_couple_registration(r)],
        key=lambda r: (str(r["name"] or "").strip().lower(), int(r["id"] or 0)),
    )
    couple_rows = sorted(
        [r for r in active_rows if _is_couple_registration(r)],
        key=lambda r: (str(r["name"] or "").strip().lower(), int(r["id"] or 0)),
    )
    return {
        "section": eff_section,
        "paid_only": paid_only_mode,
        "filtered": filtered,
        "active_rows": active_rows,
        "has_filters": has_filters,
        "status_filter": status_filter,
        "catalog_rows": catalog_rows,
        "summary_data": summary_data,
        "single_rows": single_rows,
        "couple_rows": couple_rows,
    }


def _full_pdf_row_cells(
    sr: int,
    r: Any,
    *,
    include_slab: bool = True,
    include_zone: bool = True,
    include_type: bool = False,
) -> list[str]:
    p1 = str(r["name"] or "").strip()
    p2 = str(r["partner_name"] or "").strip()
    guest_lbl = f"{p1} & {p2}" if p2 else p1
    food_lbl = format_food_label(r["food"]) + (f" + {format_food_label(r['partner_food'])}" if r["partner_food"] else "")
    phone_txt = clean_contact_value(r["phone"], maxlen=30)
    club_txt = str(r["home_club"] or "").strip()
    contact_club = "  ·  ".join([p for p in (phone_txt, club_txt) if p]) or "—"
    amt_val = int(r["amount"] if r["amount"] is not None else (r["slab_price"] or 0))
    row = [str(sr), guest_lbl or "—"]
    if include_type:
        row.append("Couple" if _is_couple_registration(r) else "Single")
    if include_slab:
        row.append(str(r["slab"] or "—"))
    if include_zone:
        if include_slab or include_type:
            row.extend([contact_club, format_zone_label(r["zone"]), food_lbl])
        else:
            row.extend([contact_club, format_zone_label(r["zone"]), food_lbl])
    else:
        row.extend([food_lbl, contact_club])
    row.extend([f"₹{amt_val:,}", r["payment_status"]])
    return row


def _desk_pdf_row_cells(sr: int, r: Any, *, is_couple: bool) -> list[str]:
    p1 = str(r["name"] or "").strip()
    p2 = str(r["partner_name"] or "").strip()
    guest_lbl = f"{p1} & {p2}" if (is_couple and p2) else p1
    price_val = int(r["amount"] if r["amount"] is not None else (r["slab_price"] or 0))
    room_txt = str(r["room"] or "").strip()
    entry_val = "1" if int(r["checked_in"] or 0) == 1 else ""
    return [
        str(sr),
        guest_lbl or "—",
        str(r["slab"] or "—"),
        f"₹{price_val:,}",
        room_txt,
        entry_val,
    ]


def _export_registrations_pdf_response(section: str, *, title: str, subtitle_default: str, subtitle_filtered: str, base_name: str, filtered_name: str):
    """Complete Registrations PDF: Part 1 Single & Part 2 Couple full details + Slab & Zone Summaries."""
    ctx = _load_export_context(section)
    filtered = ctx["filtered"]
    has_filters = ctx["has_filters"]
    single_rows = ctx["single_rows"]
    couple_rows = ctx["couple_rows"]
    summary_data = ctx["summary_data"]

    def _part_metrics(rows_list: list[Any], *, couple: bool = False) -> tuple[int, int, int, int]:
        paid = [r for r in rows_list if r["payment_status"] == "Paid"]
        pend = [r for r in rows_list if r["payment_status"] == "Pending"]
        guests = sum(max(2 if couple else 1, int(r["guest_count"] or (2 if couple else 1))) for r in rows_list)
        p_amt = sum(int(r["amount"] or 0) for r in paid)
        t_amt = p_amt + sum(int(r["amount"] or 0) for r in pend)
        return guests, len(paid), len(pend), t_amt

    s_guests, s_paid, s_pend, s_tot = _part_metrics(single_rows, couple=False)
    c_guests, c_paid, c_pend, c_tot = _part_metrics(couple_rows, couple=True)

    sections: list[dict[str, Any]] = []
    include_single = bool(single_rows) or not has_filters or not couple_rows
    include_couple = bool(couple_rows) or not has_filters
    full_cols = [0.38, 2.05, 1.15, 1.65, 0.85, 1.00, 0.88, 0.82]

    if include_single:
        sections.append({
            "heading": "Part 1 · Single Registrations (Complete Roster)",
            "subheading": f"{len(single_rows)} Passes  ·  {s_guests} Guests  ·  Total:  ₹{s_tot:,}",
            "accent": "#4f46e5",
            "headers": ["No.", "Delegate Name", "Slab Name", "Phone & Club", "Zone", "Food", "Amount", "Status"],
            "rows": [_full_pdf_row_cells(i, r) for i, r in enumerate(single_rows, start=1)],
            "totals_row": [
                "", f"TOTAL SINGLE · {len(single_rows)} Passes ({s_guests} Guests)", "",
                f"{s_paid} Paid · {s_pend} Pending", "", "", f"₹{s_tot:,}", "",
            ],
            "col_weights": full_cols,
            "pill_cols": {2, 4, 5, 7},
            "empty_msg": "No single registrations match this filter.",
        })

    if include_couple:
        sections.append({
            "heading": "Part 2 · Couple Registrations (Complete Roster)",
            "subheading": f"{len(couple_rows)} Couples  ·  {c_guests} Guests  ·  Total:  ₹{c_tot:,}",
            "accent": "#e11d48",
            "start_new_page": include_single,
            "headers": ["No.", "Couple Names (Partner 1 & 2)", "Slab Name", "Phone & Club", "Zone", "Food", "Amount", "Status"],
            "rows": [_full_pdf_row_cells(i, r) for i, r in enumerate(couple_rows, start=1)],
            "totals_row": [
                "", f"TOTAL COUPLES · {len(couple_rows)} Passes ({c_guests} Guests)", "",
                f"{c_paid} Paid · {c_pend} Pending", "", "", f"₹{c_tot:,}", "",
            ],
            "col_weights": full_cols,
            "pill_cols": {2, 4, 5, 7},
            "empty_msg": "No couple registrations match this filter.",
        })

    slab_sec = dict(summary_data["slab_section"])
    slab_sec["start_new_page"] = bool(sections)
    sections.append(slab_sec)
    sections.append(summary_data["zone_section"])

    pdf_buf = render_multi_section_pdf(
        title=title,
        subtitle=subtitle_filtered if has_filters else f"{subtitle_default} · Single & Couple Split",
        kpi_cards=summary_data["kpi_cards"],
        sections=sections,
        records_label=f"Single: {len(single_rows)}   |   Couple: {len(couple_rows)}   |   Records: {len(filtered)}",
        minimal=True,
        colorful_accent=True,
    )
    fname = filtered_name if has_filters else base_name
    return _send_no_cache_file(pdf_buf, mimetype="application/pdf", download_name=fname)


@bp.get("/reports/summary.pdf")
@login_required
@role_required("admin", "finance", "viewer")
def export_summary_pdf():
    """Dedicated 1-page minimal & colorful Executive Slab Counting + Zone-Wise Revenue Summary PDF."""
    ctx = _load_export_context()
    is_patan = ctx["section"] == "patan"
    has_filters = ctx["has_filters"]
    summary_data = ctx["summary_data"]
    title = "Patan Section — Slab & Zone Summary" if is_patan else "UDAAN HUB — Slab & Zone Revenue Summary"
    subtitle = (
        "Filtered Minimal Executive Summary · Slabs, Catering Plates & Revenue"
        if has_filters
        else "Minimal Executive Summary · Paid Registrations, Slab Counting & Zone Revenue"
    )
    pdf_buf = render_multi_section_pdf(
        title=title,
        subtitle=subtitle,
        kpi_cards=summary_data["kpi_cards"],
        sections=[summary_data["slab_section"], summary_data["zone_section"]],
        records_label=f"Paid Passes: {len(ctx['active_rows'])}   |   Guests: {summary_data['total_guests']}",
        minimal=True,
        colorful_accent=True,
    )
    fname = (
        "UDAAN-Patan-Summary.pdf"
        if is_patan
        else ("UDAAN-Summary-Filtered.pdf" if has_filters else "UDAAN-Slab-Zone-Summary.pdf")
    )
    return _send_no_cache_file(pdf_buf, mimetype="application/pdf", download_name=fname)


@bp.get("/reports.csv")
@login_required
@role_required("admin", "finance", "viewer")
def reports_csv():
    section = request.args.get("section", "main").strip().lower()
    if section == "patan":
        return _export_registrations_csv_response("patan", "udaan-patan-report.csv", "udaan-patan-filtered.csv")
    return _export_registrations_csv_response("main", "udaan-hub-report.csv", "udaan-hub-filtered.csv")


@bp.get("/reports.pdf")
@login_required
@role_required("admin", "finance", "viewer")
def export_registrations_pdf():
    section = request.args.get("section", "main").strip().lower()
    if section == "patan":
        return export_patan_pdf()
    return _export_registrations_pdf_response(
        "main",
        title="Registrations & Delegate Report",
        subtitle_default="Complete Delegate Roster · Zones, Catering, Payments & Logistics",
        subtitle_filtered="Filtered View · Complete Zone, Food, Payment & Logistics Roster",
        base_name="UDAAN-Registrations-Report.pdf",
        filtered_name="UDAAN-Registrations-Filtered.pdf",
    )


@bp.get("/patan.csv")
@login_required
@role_required("admin", "finance", "viewer")
def export_patan_csv():
    return _export_registrations_csv_response("patan", "udaan-patan-report.csv", "udaan-patan-filtered.csv")


@bp.get("/patan.pdf")
@login_required
@role_required("admin", "finance", "viewer")
def export_patan_pdf():
    return _export_registrations_pdf_response(
        "patan",
        title="Patan Contingent — Revenue & Delegate Report",
        subtitle_default="Dedicated Patan Section · Separate Accounting Summary & Delegate Roster",
        subtitle_filtered="Patan Section (Filtered) · Separate Accounting & Logistics Roster",
        base_name="UDAAN-Patan-Report.pdf",
        filtered_name="UDAAN-Patan-Filtered.pdf",
    )


@bp.get("/backup.zip")
@login_required
@role_required("admin")
def backup():
    mem = export_backup_zip_bytes()
    return _send_no_cache_file(mem, mimetype="application/zip", download_name=f"udaan-backup-{now_ist():%Y%m%d-%H%M}.zip")


@bp.post("/restore-backup")
@login_required
@role_required("admin")
def restore_backup():
    f = request.files.get("backup_file")
    if not f or not f.filename or not f.filename.lower().endswith(".zip"):
        flash("Please choose a valid .zip backup file exported from UDAAN HUB.", "error")
        return redirect(url_for("main.account"))

    try:
        restore_backup_zip_file(f)
        record_audit(_actor_name(), "Restored backup archive", getattr(f, "filename", "backup.zip"))
        publish_event("backup_restored", "Database and uploads restored from backup", scope="all")
        flash("Backup restored successfully! Data is now live across all connected devices.", "success")
    except Exception as exc:
        flash(f"Could not restore backup: {exc}", "error")
    return redirect(url_for("main.account"))


@bp.route("/account", methods=["GET", "POST"])
@login_required
@role_required("admin")
def account():
    is_admin = str(session.get("role") or "admin") == "admin"
    if request.method == "POST":
        form_kind = request.form.get("form_kind", "password")
        if form_kind == "public_url":
            if not is_admin:
                flash("Only Admin accounts can change the public URL.", "error")
                return redirect(url_for("main.account"))
            custom_url = request.form.get("public_base_url", "").strip().rstrip("/")
            if custom_url and not re.match(r"^https?://", custom_url, re.I):
                flash("Public URL must start with https:// or http://", "error")
            else:
                set_setting("public_base_url", custom_url)
                record_audit(_actor_name(), "Updated public base URL", custom_url or "auto")
                publish_event("settings", "Public URL updated", scope="account")
                flash("Remote / QR base URL saved.", "success")
            return redirect(url_for("main.account"))

        if form_kind == "team_create":
            if not is_admin:
                flash("Only Admin accounts can add team members.", "error")
                return redirect(url_for("main.account"))
            uname = re.sub(r"\s+", "_", request.form.get("team_username", "").strip().lower())
            pw = request.form.get("team_password", "")
            role = request.form.get("team_role", "finance").strip()
            if role not in ROLE_LABELS:
                role = "finance"
            if not uname or not re.fullmatch(r"[a-z0-9_.-]{2,32}", uname):
                flash("Username must be 2–32 characters (letters, numbers, _, ., -).", "error")
            elif len(pw) < 6:
                flash("Password must be at least 6 characters.", "error")
            else:
                added_user = False
                with db_conn() as con:
                    exists = con.execute("SELECT 1 FROM users WHERE LOWER(username) = LOWER(?)", (uname,)).fetchone()
                    if exists:
                        flash(f"Username '{uname}' already exists.", "error")
                    else:
                        con.execute(
                            "INSERT INTO users(username, password_hash, role, is_active, max_devices, session_version) VALUES(?, ?, ?, 1, 0, 1)",
                            (uname, generate_password_hash(pw), role),
                        )
                        added_user = True
                if added_user:
                    record_audit(_actor_name(), "Added BoD member", uname, ROLE_LABELS[role])
                    flash(f"Added BoD member '{uname}' ({ROLE_LABELS[role]}).", "success")
            return redirect(url_for("main.account"))

        if form_kind == "team_bulk_create":
            if not is_admin:
                flash("Only Admin accounts can import BoD members.", "error")
                return redirect(url_for("main.account"))
            roster_text = request.form.get("roster_text", "")
            created_cnt = 0
            updated_cnt = 0
            skipped_cnt = 0
            with db_conn() as con:
                for raw_line in roster_text.splitlines():
                    line = raw_line.strip()
                    if not line or line.startswith("#"):
                        continue
                    parts = [p.strip() for p in re.split(r"[,\t|]+", line) if p.strip()]
                    if len(parts) < 2:
                        skipped_cnt += 1
                        continue
                    uname = re.sub(r"\s+", "_", parts[0].lower())
                    pw = parts[1]
                    role = parts[2].lower() if len(parts) >= 3 and parts[2].lower() in ROLE_LABELS else "finance"
                    if not re.fullmatch(r"[a-z0-9_.-]{2,32}", uname) or len(pw) < 6:
                        skipped_cnt += 1
                        continue
                    existing = con.execute("SELECT id FROM users WHERE LOWER(username) = LOWER(?)", (uname,)).fetchone()
                    if existing:
                        con.execute(
                            "UPDATE users SET password_hash = ?, role = ?, max_devices = 0, is_active = 1, session_version = session_version + 1 WHERE id = ?",
                            (generate_password_hash(pw), role, existing["id"]),
                        )
                        updated_cnt += 1
                    else:
                        con.execute(
                            "INSERT INTO users(username, password_hash, role, is_active, max_devices, session_version) VALUES(?, ?, ?, 1, 0, 1)",
                            (uname, generate_password_hash(pw), role),
                        )
                        created_cnt += 1
            record_audit(_actor_name(), "Updated BoD roster", details=f"{created_cnt} added, {updated_cnt} updated, {skipped_cnt} skipped")
            _invalidate_user_cache()
            flash(f"BoD roster saved: {created_cnt} added, {updated_cnt} updated ({skipped_cnt} skipped).", "success")
            return redirect(url_for("main.account"))

        if form_kind in ("team_role", "team_update"):
            if not is_admin:
                flash("Only Admin accounts can update team members.", "error")
                return redirect(url_for("main.account"))
            uid = request.form.get("uid", type=int)
            new_role = request.form.get("team_role", "finance").strip()
            new_max_dev = request.form.get("max_devices", type=int)
            new_active = request.form.get("is_active", type=int)
            reset_pw = request.form.get("reset_password", "")
            if reset_pw and len(reset_pw) < 6:
                flash("New team password must be at least 6 characters.", "error")
                return redirect(url_for("main.account"))
            if uid:
                changed_target = None
                with db_conn() as con:
                    target_u = con.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
                    if target_u:
                        final_role = new_role if new_role in ROLE_LABELS else target_u["role"]
                        final_active = target_u["is_active"] if new_active is None else (1 if new_active else 0)
                        final_max = target_u["max_devices"] if new_max_dev is None else max(0, min(5, new_max_dev))
                        if target_u["role"] == "admin" and (final_role != "admin" or not final_active):
                            cnt_row = con.execute("SELECT COUNT(*) AS cnt FROM users WHERE role = 'admin' AND is_active = 1").fetchone()
                            admin_cnt = int(cnt_row["cnt"] or 0) if cnt_row else 0
                            if admin_cnt <= 1:
                                flash("At least one active Admin account is required.", "error")
                                return redirect(url_for("main.account"))
                        pw_hash = generate_password_hash(reset_pw) if reset_pw else target_u["password_hash"]
                        bump_sv = 1 if (reset_pw or not final_active or final_role != target_u["role"]) else 0
                        con.execute(
                            "UPDATE users SET role = ?, max_devices = ?, is_active = ?, password_hash = ?, session_version = session_version + ? WHERE id = ?",
                            (final_role, final_max, final_active, pw_hash, bump_sv, uid),
                        )
                        if uid == session.get("user_id"):
                            session["role"] = final_role
                            if bump_sv:
                                session["sv"] = int(session.get("sv") or 1) + 1
                        changed_target = target_u["username"]
                if changed_target:
                    _invalidate_user_cache(uid)
                    record_audit(_actor_name(), "Updated team member", changed_target, f"Role: {new_role} · Devices: {new_max_dev}")
                    flash(f"Updated settings for '{changed_target}'.", "success")
            return redirect(url_for("main.account"))

        if form_kind == "team_reset_devices":
            if not is_admin:
                flash("Only Admin accounts can reset phone locks.", "error")
                return redirect(url_for("main.account"))
            uid = request.form.get("uid", type=int)
            if uid:
                target_name = ""
                with db_conn() as con:
                    tu = con.execute("SELECT username FROM users WHERE id = ?", (uid,)).fetchone()
                    if tu:
                        target_name = tu["username"]
                        con.execute("DELETE FROM user_devices WHERE user_id = ?", (uid,))
                        con.execute("UPDATE users SET session_version = session_version + 1 WHERE id = ?", (uid,))
                        if uid == session.get("user_id"):
                            session["sv"] = int(session.get("sv") or 1) + 1
                if target_name:
                    _invalidate_user_cache(uid)
                    record_audit(_actor_name(), "Reset phone lock", target_name, "Cleared registered phones & signed out active sessions")
                    flash(f"Cleared phone lock for '{target_name}'. Their next login will lock to that phone.", "success")
            return redirect(url_for("main.account"))

        if form_kind in ("device_revoke", "device_approve"):
            if not is_admin:
                flash("Only Admin accounts can manage registered devices.", "error")
                return redirect(url_for("main.account"))
            did = request.form.get("did", type=int)
            if did:
                info = ""
                with db_conn() as con:
                    dev = con.execute(
                        "SELECT d.*, u.username FROM user_devices d JOIN users u ON u.id = d.user_id WHERE d.id = ?",
                        (did,),
                    ).fetchone()
                    if dev:
                        info = f"{dev['username']} ({dev['device_label']})"
                        if form_kind == "device_revoke":
                            con.execute("UPDATE user_devices SET status = 'blocked' WHERE id = ?", (did,))
                            con.execute("UPDATE users SET session_version = session_version + 1 WHERE id = ?", (dev["user_id"],))
                        else:
                            con.execute("DELETE FROM user_devices WHERE id = ?", (did,))
                            con.execute("UPDATE users SET is_active = 1 WHERE id = ?", (dev["user_id"],))
                if info:
                    act = "Revoked device" if form_kind == "device_revoke" else "Cleared blocked device"
                    record_audit(_actor_name(), act, info)
                    flash(f"{act}: {info}.", "success")
            return redirect(url_for("main.account"))

        if form_kind == "team_delete":
            if not is_admin:
                flash("Only Admin accounts can remove team members.", "error")
                return redirect(url_for("main.account"))
            uid = request.form.get("uid", type=int)
            if uid == session.get("user_id"):
                flash("You cannot delete your own active account.", "error")
            elif uid:
                removed_user = None
                with db_conn() as con:
                    target_u = con.execute("SELECT username, role FROM users WHERE id = ?", (uid,)).fetchone()
                    if target_u:
                        if target_u["role"] == "admin":
                            cnt_row = con.execute("SELECT COUNT(*) AS cnt FROM users WHERE role = 'admin' AND is_active = 1").fetchone()
                            admin_cnt = int(cnt_row["cnt"] or 0) if cnt_row else 0
                            if admin_cnt <= 1:
                                flash("Cannot remove the only Admin account.", "error")
                                return redirect(url_for("main.account"))
                        con.execute("DELETE FROM users WHERE id = ?", (uid,))
                        removed_user = target_u["username"]
                if removed_user:
                    _invalidate_user_cache(uid)
                    record_audit(_actor_name(), "Removed team member", removed_user)
                    flash(f"Removed team account '{removed_user}'.", "success")
            return redirect(url_for("main.account"))

        new_pw = request.form.get("new", "")
        pw_changed = False
        with db_conn() as con:
            u = con.execute("SELECT * FROM users WHERE id = ?", (session["user_id"],)).fetchone()
            if not u or not check_password_hash(u["password_hash"], request.form.get("old", "")):
                flash("Current password is incorrect.", "error")
            elif len(new_pw) < 6:
                flash("New password must be at least 6 characters.", "error")
            else:
                con.execute(
                    "UPDATE users SET password_hash = ?, session_version = session_version + 1 WHERE id = ?",
                    (generate_password_hash(new_pw), u["id"]),
                )
                session["sv"] = int(u["session_version"] or 1) + 1
                pw_changed = True
        if pw_changed:
            _invalidate_user_cache(session.get("user_id"))
            record_audit(_actor_name(), "Changed account password")
            flash("Password changed.", "success")
        return redirect(url_for("main.account"))

    _, port = get_server_host_port()
    team_users = []
    blocked_devices = []
    using_default_pw = False
    with db_conn() as con:
        cur_u = con.execute("SELECT password_hash FROM users WHERE id = ?", (session["user_id"],)).fetchone()
        if cur_u and check_password_hash(cur_u["password_hash"], "Udaan@123"):
            using_default_pw = True
        if is_admin:
            raw_users = con.execute(
                "SELECT id, username, role, is_active, max_devices FROM users ORDER BY id"
            ).fetchall()
            raw_devs = con.execute(
                "SELECT id, user_id, device_label, ip_addr, status, last_seen_at FROM user_devices ORDER BY id DESC"
            ).fetchall()
            devs_by_user: dict[int, list[dict[str, Any]]] = {}
            for d in raw_devs:
                dd = dict(d)
                devs_by_user.setdefault(int(dd["user_id"]), []).append(dd)
            for u in raw_users:
                ud = dict(u)
                user_devs = devs_by_user.get(int(ud["id"]), [])
                ud["approved_devices"] = [x for x in user_devs if x["status"] == "approved"]
                ud["blocked_devices"] = [x for x in user_devs if x["status"] == "blocked"]
                team_users.append(ud)
            blocked_devices = [
                {
                    **dict(d),
                    "username": next((tu["username"] for tu in team_users if int(tu["id"]) == int(d["user_id"])), ""),
                }
                for d in raw_devs
                if d["status"] == "blocked"
            ]
    return render_template(
        "account.html",
        custom_public_url=get_setting("public_base_url", ""),
        server_port=port,
        team_users=team_users,
        blocked_devices=blocked_devices,
        using_default_pw=using_default_pw,
        role_labels=ROLE_LABELS,
    )


def _render_profile_page(target_username: str | None = None):
    uid = int(session["user_id"])
    cur_username = str(session.get("username") or "").strip().lower()
    is_admin = str(session.get("role") or "viewer").strip().lower() == "admin"
    if target_username and target_username.strip().lower() != cur_username and not is_admin:
        abort(403)

    with db_conn() as con:
        if target_username:
            user_row = con.execute(
                "SELECT * FROM users WHERE LOWER(username) = LOWER(?) AND COALESCE(is_active, 1) = 1",
                (target_username.strip(),),
            ).fetchone()
        else:
            user_row = con.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
        if not user_row:
            abort(404)

        prof = _format_user_profile(user_row)
        is_own = prof["id"] == uid

        raw_logs = con.execute(
            "SELECT * FROM audit_logs WHERE LOWER(actor) = LOWER(?) ORDER BY id DESC LIMIT 40",
            (prof["username"],),
        ).fetchall()
        actions_count_row = con.execute(
            "SELECT COUNT(*) AS n FROM audit_logs WHERE LOWER(actor) = LOWER(?)",
            (prof["username"],),
        ).fetchone()
        actions_count = int(actions_count_row["n"] or 0) if actions_count_row else 0

        bod_team = []
        if is_admin:
            team_rows = con.execute(
                """
                SELECT id, username, role, is_active, max_devices, display_name, designation, bio, phone, instagram_handle, avatar_file
                FROM users
                WHERE COALESCE(is_active, 1) = 1
                ORDER BY CASE role WHEN 'admin' THEN 0 WHEN 'finance' THEN 1 ELSE 2 END, id ASC
                """
            ).fetchall()
            bod_team = [_format_user_profile(r) for r in team_rows]

        recent_logins = []
        using_default_pw = False
        if is_own:
            recent_logins = [
                dict(d)
                for d in con.execute(
                    """
                    SELECT target, details, created_at
                    FROM audit_logs
                    WHERE LOWER(actor) = LOWER(?) AND (action = 'Signed in' OR action LIKE 'New Visitor%')
                    ORDER BY id DESC
                    LIMIT 12
                    """,
                    (prof["username"],),
                ).fetchall()
            ]
            using_default_pw = check_password_hash(user_row["password_hash"], "Udaan@123")

    actions_logs = []
    for r in raw_logs:
        item = dict(r)
        item["category"] = _classify_audit_category(item.get("action") or "")
        actions_logs.append(item)

    return render_template(
        "profile.html",
        profile=prof,
        is_own=is_own,
        actions_logs=actions_logs,
        actions_count=actions_count,
        bod_team=bod_team,
        recent_logins=recent_logins,
        using_default_pw=using_default_pw,
        role_labels=ROLE_LABELS,
    )


@bp.get("/profile")
@login_required
def profile():
    return _render_profile_page()


@bp.get("/profile/<username>")
@login_required
def member_profile(username: str):
    return _render_profile_page(username)


@bp.post("/profile/update")
@login_required
@role_required("admin", "finance", "viewer")
def update_own_profile():
    uid = int(session["user_id"])
    display_name = request.form.get("display_name", "").strip()[:60]
    designation = request.form.get("designation", "").strip()[:80]
    bio = request.form.get("bio", "").strip()[:240]
    phone = request.form.get("phone", "").strip()[:30]
    ig = _clean_instagram_handle(request.form.get("instagram_handle", ""))
    remove_avatar = request.form.get("remove_avatar") == "1"

    new_avatar: str | None = None
    avatar_upload = request.files.get("avatar")
    if avatar_upload and getattr(avatar_upload, "filename", ""):
        try:
            new_avatar = save_avatar_upload(avatar_upload)
        except ValueError as exc:
            if _is_json_request():
                return jsonify({"ok": False, "error": str(exc)}), 400
            flash(str(exc), "error")
            return redirect(url_for("main.profile"))

    with db_conn() as con:
        cur = con.execute("SELECT avatar_file, username FROM users WHERE id = ?", (uid,)).fetchone()
        if not cur:
            abort(404)
        final_avatar = None if remove_avatar else (new_avatar or cur["avatar_file"])
        con.execute(
            """
            UPDATE users
            SET display_name = ?,
                designation = ?,
                bio = ?,
                phone = ?,
                instagram_handle = ?,
                avatar_file = ?
            WHERE id = ?
            """,
            (
                display_name or None,
                designation or None,
                bio or None,
                phone or None,
                ig or None,
                final_avatar,
                uid,
            ),
        )

    _invalidate_user_cache(uid)
    record_audit(_actor_name(), "Updated profile", f"@{cur['username']}", display_name or cur["username"])
    publish_event("profile_updated", f"@{cur['username']} updated profile", scope="all")
    if _is_json_request():
        return jsonify({"ok": True})
    flash("Profile updated!", "success")
    return redirect(url_for("main.profile"))


@bp.post("/profile/password")
@login_required
def update_own_password():
    uid = int(session["user_id"])
    old_pw = request.form.get("old", "")
    new_pw = request.form.get("new", "")
    confirm_pw = request.form.get("confirm", "")

    with db_conn() as con:
        u = con.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
        if not u or not check_password_hash(u["password_hash"], old_pw):
            flash("Current password is incorrect.", "error")
            return redirect(url_for("main.profile"))
        if len(new_pw) < 6:
            flash("New password must be at least 6 characters.", "error")
            return redirect(url_for("main.profile"))
        if confirm_pw and new_pw != confirm_pw:
            flash("New password and confirmation do not match.", "error")
            return redirect(url_for("main.profile"))
        next_sv = int(u["session_version"] or 1) + 1
        con.execute(
            "UPDATE users SET password_hash = ?, session_version = ? WHERE id = ?",
            (generate_password_hash(new_pw), next_sv, uid),
        )
        session["sv"] = next_sv

    _invalidate_user_cache(uid)
    record_audit(_actor_name(), "Changed account password", f"@{u['username']}")
    flash("Password updated cleanly.", "success")
    return redirect(url_for("main.profile"))


@bp.get("/activity")
@login_required
@role_required("admin")
def activity():
    with db_conn() as con:
        logs = []
        for r in con.execute("SELECT * FROM audit_logs ORDER BY id DESC LIMIT 200").fetchall():
            item = dict(r)
            item["category"] = _classify_audit_category(item.get("action") or "")
            item["created_at_ist"] = format_ist_display(item.get("created_at"))
            logs.append(item)
    return render_template("activity.html", logs=logs)


@bp.get("/api/pairing-qr")
@login_required
@role_required("admin")
def pairing_qr():
    _, port = get_server_host_port()
    mode = request.args.get("mode", "auto")
    if mode == "lan":
        lan = get_lan_urls(port)
        target = lan[0] if lan else f"http://127.0.0.1:{port}"
    else:
        target = get_public_base_url(request.url_root, port)
    if request.args.get("target") == "login":
        target = target.rstrip("/") + "/login"
    buf = _make_qr_png(target)
    return send_file(buf, mimetype="image/png")


@bp.post("/api/tunnel/start")
@login_required
@role_required("admin")
def api_tunnel_start():
    _, port = get_server_host_port()
    provider = request.form.get("provider", "auto")
    try:
        st = tunnel_manager.start(port=port, provider=provider)
        if st["status"] == "error" or not st["running"]:
            err = st.get("error") or "Tunnel exited before assigning an HTTPS URL."
            if _is_json_request():
                return jsonify({"ok": False, "error": err, "tunnel": st}), 400
            flash(err, "error")
            return redirect(url_for("main.account"))
        msg = f"HTTPS tunnel active: {st['url']}" if st.get("url") else "HTTPS tunnel starting…"
        if _is_json_request():
            return jsonify({"ok": True, "message": msg, "tunnel": st})
        flash(msg, "success")
        return redirect(url_for("main.account"))
    except Exception as exc:
        if _is_json_request():
            return jsonify({"ok": False, "error": str(exc), "tunnel": tunnel_manager.state()}), 400
        flash(str(exc), "error")
        return redirect(url_for("main.account"))


@bp.post("/api/tunnel/install-start")
@login_required
@role_required("admin")
def api_tunnel_install_start():
    _, port = get_server_host_port()
    try:
        tunnel_manager.install_cloudflared()
        st = tunnel_manager.start(port=port, provider="cloudflared")
        if st["status"] == "error" or not st["running"]:
            err = st.get("error") or "Cloudflare Tunnel started but did not return an HTTPS URL."
            if _is_json_request():
                return jsonify({"ok": False, "error": err, "tunnel": st}), 400
            flash(err, "error")
            return redirect(url_for("main.account"))
        msg = f"Cloudflare installed & active: {st['url']}" if st.get("url") else "Cloudflare installed & tunnel starting…"
        if _is_json_request():
            return jsonify({"ok": True, "message": msg, "tunnel": st})
        flash(msg, "success")
        return redirect(url_for("main.account"))
    except Exception as exc:
        err = f"Could not install/start Cloudflare Tunnel: {exc}"
        if _is_json_request():
            return jsonify({"ok": False, "error": err, "tunnel": tunnel_manager.state()}), 400
        flash(err, "error")
        return redirect(url_for("main.account"))


@bp.post("/api/tunnel/stop")
@login_required
@role_required("admin")
def api_tunnel_stop():
    st = tunnel_manager.stop()
    if _is_json_request():
        return jsonify({"ok": True, "message": "Remote HTTPS tunnel stopped.", "tunnel": st})
    flash("Remote HTTPS tunnel stopped.", "success")
    return redirect(url_for("main.account"))


@bp.get("/api/state")
@login_required
def api_state():
    is_admin = str(session.get("role") or "viewer").strip().lower() == "admin"
    if request.args.get("light") == "1":
        with db_conn() as con:
            row = con.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN COALESCE(is_patan, 0) IN (0, 2) THEN 1 ELSE 0 END), 0) AS total,
                    COALESCE(SUM(CASE WHEN COALESCE(is_patan, 0) IN (0, 2) AND payment_status = 'Pending' THEN 1 ELSE 0 END), 0) AS pending,
                    COALESCE(SUM(CASE WHEN COALESCE(is_patan, 0) IN (1, 2) THEN 1 ELSE 0 END), 0) AS patan_total,
                    COALESCE(SUM(CASE WHEN COALESCE(is_patan, 0) IN (1, 2) AND payment_status = 'Pending' THEN 1 ELSE 0 END), 0) AS patan_pending
                FROM registrations
                """
            ).fetchone()
            audit_max_id = 0
            if is_admin:
                arow = con.execute("SELECT COALESCE(MAX(id), 0) AS max_id FROM audit_logs").fetchone()
                audit_max_id = int(arow["max_id"] or 0) if arow else 0
        return jsonify(
            {
                "ok": True,
                "version": broker.version,
                "latest_audit_id": audit_max_id,
                "total": int(row["total"] or 0) if row else 0,
                "pending": int(row["pending"] or 0) if row else 0,
                "patan_total": int(row["patan_total"] or 0) if row else 0,
                "patan_pending": int(row["patan_pending"] or 0) if row else 0,
                "last_sync_at": get_setting("last_sync_at", "") if is_admin else "",
                "last_sync_status": get_setting("last_sync_status", "") if is_admin else "",
                "last_sync_message": get_setting("last_sync_message", "") if is_admin else "",
            }
        )

    data = _fetch_dashboard_payload()
    _, port = get_server_host_port()
    data.update(
        {
            "ok": True,
            "version": broker.version,
            "last_sync_at": get_setting("last_sync_at", "") if is_admin else "",
            "last_sync_status": get_setting("last_sync_status", "") if is_admin else "",
            "last_sync_message": get_setting("last_sync_message", "") if is_admin else "",
            "tunnel": tunnel_manager.state() if is_admin else {},
            "lan_urls": get_lan_urls(port) if is_admin else [],
            "public_url": get_public_base_url(request.url_root, port) if is_admin else "",
        }
    )
    return jsonify(data)


@bp.get("/api/registrations")
@login_required
@role_required("admin", "finance", "viewer")
def api_registrations():
    q = request.args.get("q", "").strip()
    section = request.args.get("section", "main").strip().lower()
    cond = _PATAN_REG_COND if section == "patan" else ("1=1" if section == "all" else _MAIN_REG_COND)
    with db_conn() as con:
        rows = con.execute(
            f"""
            SELECT r.*, s.name AS slab_name
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            WHERE {cond}
              AND (
                LOWER(r.name) LIKE LOWER(?)
                OR LOWER(COALESCE(r.partner_name, '')) LIKE LOWER(?)
                OR LOWER(r.email) LIKE LOWER(?)
                OR LOWER(r.phone) LIKE LOWER(?)
                OR LOWER(COALESCE(r.home_club, '')) LIKE LOWER(?)
            )
            ORDER BY r.id DESC
            """,
            (f"%{q}%", f"%{q}%", f"%{q}%", f"%{q}%", f"%{q}%"),
        ).fetchall()
    return jsonify({"ok": True, "version": broker.version, "rows": [dict(r) for r in rows]})


def _verify_bridge_request() -> bool:
    configured = os.environ.get("HUB_BRIDGE_TOKEN", "").strip() or get_setting("hub_bridge_token", "").strip()
    if not configured:
        return False
    auth_hdr = request.headers.get("Authorization", "").strip()
    bearer = auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else ""
    sent = request.headers.get("X-Bridge-Token", "").strip() or bearer
    return bool(sent) and secrets.compare_digest(sent, configured)


@bp.get("/api/bridge/member-lookup")
def bridge_member_lookup():
    if not _verify_bridge_request():
        return jsonify({"ok": False, "error": "Unauthorized"}), 403
    raw_phone = request.args.get("phone", "").strip()
    digits = normalize_phone_digits(raw_phone)
    last10 = digits[-10:] if len(digits) >= 10 else digits
    if len(last10) < 7:
        return jsonify({"ok": False, "error": "Enter a valid phone number."}), 400

    with db_conn() as con:
        rows = con.execute(
            """
            SELECT r.id, r.name, r.phone, r.payment_status, r.zone, r.food, r.home_club,
                   r.guest_count, r.partner_name, r.partner_food, r.qr_token, s.name AS slab_name
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            WHERE r.payment_status != 'Rejected'
            ORDER BY CASE r.payment_status WHEN 'Paid' THEN 0 ELSE 1 END, r.id DESC
            """
        ).fetchall()

    match = None
    for row in rows:
        r_digits = normalize_phone_digits(row["phone"] or "")
        r_last10 = r_digits[-10:] if len(r_digits) >= 10 else r_digits
        if r_last10 == last10:
            match = row
            break

    if not match:
        return jsonify({"ok": True, "found": False})

    return jsonify(
        {
            "ok": True,
            "found": True,
            "member": {
                "reg_id": int(match["id"]),
                "pass_code": f"UDAAN-{int(match['id']):04d}",
                "name": match["name"],
                "phone": last10,
                "slab_name": match["slab_name"],
                "zone": format_zone_label(match["zone"]),
                "food": format_food_label(match["food"]),
                "home_club": match["home_club"] or "",
                "payment_status": match["payment_status"],
                "guest_count": int(match["guest_count"] or 1),
                "partner_name": match["partner_name"] or "",
                "partner_food": format_food_label(match["partner_food"]) if match["partner_food"] else "",
                "qr_token": match["qr_token"],
            },
        }
    )


@bp.get("/api/bridge/sponsors")
def bridge_sponsors():
    if not _verify_bridge_request():
        return jsonify({"ok": False, "error": "Unauthorized"}), 403
    with db_conn() as con:
        rows = con.execute(
            "SELECT sponsor_name, tier FROM sponsorships ORDER BY id DESC"
        ).fetchall()
    return jsonify(
        {
            "ok": True,
            "sponsors": [{"name": r["sponsor_name"], "tier": r["tier"]} for r in rows],
        }
    )


def _fetch_missing_invoice_registrations(con: Any, scope: str = "all") -> list[Any]:
    """Return Main Hub active registrations that do not yet have any linked invoice."""
    extra = ""
    params: list[Any] = []
    if scope in {"Paid", "Pending"}:
        extra = "AND r.payment_status = ?"
        params.append(scope)
    return con.execute(
        f"""
        SELECT r.*, s.name AS slab_name, s.price AS slab_price
        FROM registrations r
        JOIN slabs s ON s.id = r.slab_id
        WHERE r.payment_status != 'Rejected'
          AND {_MAIN_REG_COND}
          AND NOT EXISTS (
              SELECT 1 FROM invoices i WHERE i.registration_id = r.id
          )
          {extra}
        ORDER BY CASE r.payment_status WHEN 'Paid' THEN 0 ELSE 1 END, r.id ASC
        """,
        tuple(params),
    ).fetchall()


def _build_missing_invoice_stats(con: Any) -> dict[str, int]:
    """Compute counts of delegates still needing invoice creation plus unsent invoice mails."""
    missing = _fetch_missing_invoice_registrations(con, scope="all")
    m_paid = [r for r in missing if r["payment_status"] == "Paid"]
    m_pend = [r for r in missing if r["payment_status"] != "Paid"]
    unsent_row = con.execute(
        """
        SELECT COUNT(*) AS cnt
        FROM invoices i
        LEFT JOIN registrations r ON r.id = i.registration_id
        WHERE COALESCE(i.emailed_at, '') = ''
          AND (
            (COALESCE(i.email, '') LIKE '%@%' AND LOWER(TRIM(COALESCE(i.email, ''))) NOT IN ('none', 'null', 'nan', 'n/a', '-'))
            OR (COALESCE(r.email, '') LIKE '%@%' AND LOWER(TRIM(COALESCE(r.email, ''))) NOT IN ('none', 'null', 'nan', 'n/a', '-'))
          )
        """
    ).fetchone()
    return {
        "missing_total": len(missing),
        "missing_paid_count": len(m_paid),
        "missing_pending_count": len(m_pend),
        "missing_paid_amount": sum(int(r["amount"] if r["amount"] is not None else (r["slab_price"] or 0)) for r in m_paid),
        "missing_pending_amount": sum(int(r["amount"] if r["amount"] is not None else (r["slab_price"] or 0)) for r in m_pend),
        "unsent_email_count": int(unsent_row["cnt"] or 0) if unsent_row else 0,
    }


@bp.get("/invoices")
@login_required
@role_required("admin")
def invoices_desk():
    cfg = get_invoice_settings()
    prefill_rid = request.args.get("rid", type=int)
    prefill_status = request.args.get("status", "").strip()
    active_tab = request.args.get("tab", "create").strip().lower()
    if active_tab not in {"create", "upload", "settings"}:
        active_tab = "create"
    with db_conn() as con:
        inv_rows = [dict(r) for r in con.execute("SELECT * FROM invoices ORDER BY id DESC LIMIT 300").fetchall()]
        reg_rows = con.execute(
            f"""
            SELECT r.id, r.name, r.email, r.phone, r.amount, r.payment_status, r.payment_method,
                   r.ocr_reference, r.guest_count, r.partner_name, r.home_club,
                   s.name AS slab_name, s.price AS slab_price
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            WHERE r.payment_status != 'Rejected' AND {_MAIN_REG_COND}
            ORDER BY CASE r.payment_status WHEN 'Pending' THEN 0 ELSE 1 END, r.id DESC
            """
        ).fetchall()
        batch_stats = _build_missing_invoice_stats(con)

    for item in inv_rows:
        item["email"] = clean_contact_value(item.get("email"), maxlen=160)
        item["phone"] = clean_contact_value(item.get("phone"), maxlen=40)
        item["created_at_ist"] = format_ist_display(item.get("created_at"))
        item["emailed_at_ist"] = format_ist_display(item.get("emailed_at")) if item.get("emailed_at") else ""

    participants: list[dict[str, Any]] = []
    prefill: dict[str, Any] | None = None
    for rr in reg_rows:
        d = dict(rr)
        is_couple = "couple" in str(d.get("slab_name") or "").lower() or int(d.get("guest_count") or 1) > 1
        display_delegate = str(d.get("name") or "").strip()
        if is_couple and (d.get("partner_name") or "").strip():
            display_delegate = f"{display_delegate} & {str(d['partner_name']).strip()}"
        eff_amt = d.get("amount") if d.get("amount") is not None else d.get("slab_price")
        p_obj = {
            "id": int(d["id"]),
            "tag": f"UDAAN-{int(d['id']):04d}",
            "name": display_delegate,
            "email": clean_contact_value(d.get("email"), maxlen=160),
            "phone": clean_contact_value(d.get("phone"), maxlen=40),
            "slab_name": d.get("slab_name") or "",
            "slab_key": "couple" if is_couple else "single",
            "entry_count": 1,
            "amount": int(eff_amt) if eff_amt is not None else (cfg["couple_price"] if is_couple else cfg["single_price"]),
            "payment_status": "Paid" if d.get("payment_status") == "Paid" else "Pending",
            "payment_method": d.get("payment_method") or "UPI",
            "utr_ref": d.get("ocr_reference") or "",
        }
        participants.append(p_obj)
        if prefill_rid and int(d["id"]) == prefill_rid:
            prefill = dict(p_obj)
            if prefill_status in {"Pending", "Paid"}:
                prefill["payment_status"] = prefill_status

    pending_invs = [x for x in inv_rows if str(x.get("invoice_status") or "Pending") != "Paid"]
    paid_invs = [x for x in inv_rows if str(x.get("invoice_status") or "") == "Paid"]
    no_email_cnt = sum(1 for x in inv_rows if "@" not in str(x.get("email") or ""))
    stats = {
        "total_count": len(inv_rows),
        "pending_count": len(pending_invs),
        "pending_amount": sum(int(x.get("total_amount") or 0) for x in pending_invs),
        "paid_count": len(paid_invs),
        "paid_amount": sum(int(x.get("total_amount") or 0) for x in paid_invs),
        "emailed_count": sum(1 for x in inv_rows if (x.get("emailed_at") or "").strip()),
        "direct_count": sum(1 for x in inv_rows if x.get("registration_id")),
        "no_email_count": no_email_cnt,
    }
    return render_template(
        "invoices.html",
        invoices=inv_rows,
        participants=participants,
        prefill=prefill,
        cfg=cfg,
        stats=stats,
        batch_stats=batch_stats,
        active_tab=active_tab,
    )


@bp.post("/invoices/create-missing")
@login_required
@role_required("admin")
def create_missing_invoices():
    """One-click create invoices for all (or Paid/Pending) participants who have none yet."""
    body = request.get_json(silent=True) or {}
    scope = str(request.form.get("scope") or body.get("scope") or "all").strip()
    if scope not in {"all", "Paid", "Pending"}:
        scope = "all"

    cfg = get_invoice_settings()
    created_items: list[dict[str, Any]] = []
    with db_conn() as con:
        missing = _fetch_missing_invoice_registrations(con, scope=scope)
        max_row = con.execute("SELECT COALESCE(MAX(id), 0) AS mx FROM invoices").fetchone()
        seq_base = int(max_row["mx"] or 0) if max_row else 0
        created_at = now_ist_iso()

        for offset, reg in enumerate(missing):
            rid = int(reg["id"])
            is_couple = "couple" in str(reg["slab_name"] or "").lower() or int(reg["guest_count"] or 1) > 1
            delegate_name = str(reg["name"] or "Delegate").strip()
            if is_couple and (reg["partner_name"] or "").strip():
                delegate_name = f"{delegate_name} & {str(reg['partner_name']).strip()}"
            eff_amt = reg["amount"] if reg["amount"] is not None else reg["slab_price"]
            total_amt = int(eff_amt) if eff_amt is not None else (cfg["couple_price"] if is_couple else cfg["single_price"])
            inv_status = "Paid" if reg["payment_status"] == "Paid" else "Pending"
            zone = format_zone_label(reg["zone"])
            if zone == "Unassigned":
                zone = "Zone 3"
            food = format_food_label(reg["food"])
            if food == "Unspecified":
                food = "Regular"
            p_food = format_food_label(reg["partner_food"]) if (reg["partner_food"] or "").strip() else ""
            if p_food == "Unspecified":
                p_food = ""
            inv_no = generate_invoice_number(seq_base + offset)
            con.execute(
                """
                INSERT INTO invoices (
                    invoice_no, registration_id, delegate_name, email, phone,
                    slab_key, slab_label, entry_count, unit_price, total_amount,
                    invoice_status, payment_method, utr_ref, zone, food, partner_food,
                    is_direct_entry, notes, created_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                """,
                (
                    inv_no,
                    rid,
                    delegate_name[:140],
                    clean_contact_value(reg["email"], maxlen=160),
                    clean_contact_value(reg["phone"], maxlen=40),
                    "couple" if is_couple else "single",
                    str(reg["slab_name"] or (cfg["couple_label"] if is_couple else cfg["single_label"]))[:80],
                    total_amt,
                    total_amt,
                    inv_status,
                    str(reg["payment_method"] or "UPI")[:80],
                    str(reg["ocr_reference"] or "")[:60],
                    zone,
                    food,
                    p_food,
                    f"Batch issued for UDAAN-{rid:04d}",
                    _actor_name(),
                    created_at,
                ),
            )
            new_row = dict(con.execute("SELECT * FROM invoices WHERE invoice_no = ?", (inv_no,)).fetchone())
            new_row["created_at_ist"] = format_ist_display(new_row.get("created_at"))
            new_row["emailed_at_ist"] = ""
            created_items.append(new_row)

        batch_stats = _build_missing_invoice_stats(con)

    if created_items:
        paid_cnt = sum(1 for x in created_items if x["invoice_status"] == "Paid")
        pend_cnt = len(created_items) - paid_cnt
        record_audit(
            _actor_name(),
            "Batch created missing invoices",
            f"{len(created_items)} invoice(s) ({scope})",
            f"{paid_cnt} Paid · {pend_cnt} Pending",
        )
        publish_event("invoice_created", f"Created {len(created_items)} missing invoice(s)", scope="admin")
        msg = f"Created {len(created_items)} invoice(s): {paid_cnt} Paid & {pend_cnt} Pending!"
    else:
        msg = f"All {'active' if scope == 'all' else scope} registrations already have invoices!"

    if _is_json_request():
        return jsonify({
            "ok": True,
            "created": len(created_items),
            "invoices": created_items,
            "batch_stats": batch_stats,
            "message": msg,
        })
    flash(msg, "success")
    return redirect(url_for("main.invoices_desk"))


@bp.post("/invoices")
@login_required
@role_required("admin")
def create_invoice():
    body = request.get_json(silent=True) or {}
    raw_name = str(request.form.get("delegate_name") or body.get("delegate_name") or "").strip()
    delegate_name = " ".join(raw_name.split())[:140]
    if not delegate_name:
        return jsonify({"ok": False, "error": "Enter the delegate name first."}), 400

    cfg = get_invoice_settings()
    slab_key = str(request.form.get("slab_key") or body.get("slab_key") or "single").strip().lower()[:40]
    slab_label = str(request.form.get("slab_label") or body.get("slab_label") or "").strip()[:80]
    inv_status = str(request.form.get("invoice_status") or body.get("invoice_status") or "Pending").strip()
    inv_status = "Paid" if inv_status == "Paid" else "Pending"

    raw_entries = request.form.get("entry_count") or body.get("entry_count") or 1
    try:
        entry_count = max(1, min(20, int(raw_entries)))
    except (TypeError, ValueError):
        entry_count = 1

    raw_unit = request.form.get("unit_price") or body.get("unit_price")
    try:
        unit_price = int(raw_unit) if raw_unit not in (None, "") else None
    except (TypeError, ValueError):
        unit_price = None

    if slab_key == "couple":
        slab_label = slab_label or cfg["couple_label"]
        if unit_price is None or unit_price <= 0:
            unit_price = int(cfg["couple_price"])
    elif slab_key == "single":
        slab_label = slab_label or cfg["single_label"]
        if unit_price is None or unit_price <= 0:
            unit_price = int(cfg["single_price"])
    else:
        slab_label = slab_label or "Custom Pass"
        if unit_price is None or unit_price <= 0:
            unit_price = int(cfg["single_price"])

    raw_total = request.form.get("total_amount") or body.get("total_amount")
    try:
        total_amount = int(raw_total) if raw_total not in (None, "") and int(raw_total) > 0 else unit_price * entry_count
    except (TypeError, ValueError):
        total_amount = unit_price * entry_count
    if total_amount == 6777 and entry_count == 1 and slab_key != "couple":
        slab_label = "Slab 2"

    reg_id_raw = request.form.get("registration_id") or body.get("registration_id")
    try:
        registration_id = int(reg_id_raw) if reg_id_raw not in (None, "") and int(reg_id_raw) > 0 else None
    except (TypeError, ValueError):
        registration_id = None

    email = clean_contact_value(request.form.get("email") or body.get("email"), maxlen=160)
    phone = clean_contact_value(request.form.get("phone") or body.get("phone"), maxlen=40)
    payment_method = str(request.form.get("payment_method") or body.get("payment_method") or "UPI").strip()[:60]
    utr_ref = str(request.form.get("utr_ref") or body.get("utr_ref") or "").strip()[:60]
    notes = str(request.form.get("notes") or body.get("notes") or "").strip()[:300]
    zone = format_zone_label(str(request.form.get("zone") or body.get("zone") or "Zone 3"))
    if zone == "Unassigned":
        zone = "Zone 3"
    food = str(request.form.get("food") or body.get("food") or "Regular").strip()[:40] or "Regular"
    partner_food = str(request.form.get("partner_food") or body.get("partner_food") or "").strip()[:40]
    invoice_file = str(request.form.get("invoice_file") or body.get("invoice_file") or "").strip()[:160]
    req_inv_no = re.sub(r"[^A-Za-z0-9_-]", "", str(request.form.get("invoice_no") or body.get("invoice_no") or "").strip())[:32].upper()
    sync_flag_raw = request.form.get("sync_to_hub") if "sync_to_hub" in request.form else body.get("sync_to_hub")
    sync_to_hub = True if (inv_status == "Paid" or sync_flag_raw is None) else str(sync_flag_raw).strip().lower() not in {"0", "false", "no", "off"}
    created_at = now_ist_iso()

    with db_conn() as con:
        max_row = con.execute("SELECT COALESCE(MAX(id), 0) AS mx FROM invoices").fetchone()
        invoice_no = req_inv_no or generate_invoice_number(int(max_row["mx"] or 0) if max_row else 0)
        if req_inv_no:
            dup = con.execute("SELECT 1 FROM invoices WHERE invoice_no = ?", (invoice_no,)).fetchone()
            if dup:
                invoice_no = generate_invoice_number(int(max_row["mx"] or 0) if max_row else 0)
        if registration_id and (not email or not phone):
            reg_row = con.execute("SELECT email, phone FROM registrations WHERE id = ?", (registration_id,)).fetchone()
            if reg_row:
                email = email or clean_contact_value(reg_row["email"], maxlen=160)
                phone = phone or clean_contact_value(reg_row["phone"], maxlen=40)
        con.execute(
            """
            INSERT INTO invoices (
                invoice_no, registration_id, delegate_name, email, phone,
                slab_key, slab_label, entry_count, unit_price, total_amount,
                invoice_status, payment_method, utr_ref, notes,
                zone, food, partner_food, invoice_file, is_direct_entry,
                created_by, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                invoice_no,
                registration_id,
                delegate_name,
                email,
                phone,
                slab_key,
                slab_label,
                entry_count,
                unit_price,
                total_amount,
                inv_status,
                payment_method,
                utr_ref,
                notes,
                zone,
                food,
                partner_food,
                invoice_file or None,
                1 if (sync_to_hub and not registration_id) else 0,
                _actor_name(),
                created_at,
            ),
        )
        created_row = dict(con.execute("SELECT * FROM invoices WHERE invoice_no = ?", (invoice_no,)).fetchone())
        if sync_to_hub:
            linked_rid = sync_invoice_to_registration(con, created_row, create_if_missing=True)
            if linked_rid:
                created_row = dict(con.execute("SELECT * FROM invoices WHERE id = ?", (created_row["id"],)).fetchone())

    created_row["created_at_ist"] = format_ist_display(created_row.get("created_at"))
    hub_tag = f" · UDAAN-{int(created_row['registration_id']):04d}" if created_row.get("registration_id") else ""
    record_audit(_actor_name(), f"Created {inv_status} invoice", f"{invoice_no} · {delegate_name}{hub_tag}", f"₹{total_amount:,} ({slab_label}, {zone}, {food})")
    publish_event("invoice_created", f"Created invoice {invoice_no} for {delegate_name} ({zone} · {food})", scope="all")
    return jsonify({
        "ok": True,
        "invoice": created_row,
        "message": (
            f"Created {inv_status} invoice {invoice_no} & added Hub entry ({zone} · {food})."
            if sync_to_hub
            else f"Created Pending invoice {invoice_no} ({zone} · {food}). Will auto-add to Hub when marked Paid!"
        ),
    })


@bp.post("/invoices/parse")
@login_required
@role_required("admin")
def parse_uploaded_invoice():
    """Upload external invoice PDF/image, persist in DB, extract text & structured bill fields."""
    cfg = get_invoice_settings()
    uploaded = request.files.get("invoice_file")
    client_text = request.form.get("raw_text", "").strip()
    saved_file = request.form.get("saved_file", "").strip()
    filename = request.form.get("filename", "").strip()

    if uploaded and getattr(uploaded, "filename", ""):
        filename = uploaded.filename
        try:
            saved_file = save_upload(uploaded) or ""
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400

    if not saved_file and not client_text:
        return jsonify({"ok": False, "error": "Choose an invoice PDF or image screenshot first."}), 400

    combined_text = client_text
    if saved_file and not combined_text:
        loaded = get_uploaded_file(saved_file)
        if loaded:
            raw_bytes, _ = loaded
            if saved_file.lower().endswith(".pdf"):
                combined_text = extract_pdf_text_lightweight(raw_bytes)
            else:
                # Server Tesseract OCR when available
                try:
                    import pytesseract
                    from PIL import Image, ImageOps

                    with Image.open(io.BytesIO(raw_bytes)) as im:
                        im = ImageOps.exif_transpose(im).convert("L")
                        combined_text = pytesseract.image_to_string(im, config="--psm 6") or ""
                except Exception:
                    combined_text = ""

    parsed = parse_invoice_text(combined_text, filename=filename or saved_file, settings=cfg)
    needs_browser_ocr = not bool(combined_text.strip()) or not parsed.get("delegate_name")
    file_url = url_for("main.uploaded_file", filename=saved_file) if saved_file else ""
    return jsonify({
        "ok": True,
        "saved_file": saved_file,
        "file_url": file_url,
        "is_pdf": saved_file.lower().endswith(".pdf"),
        "needs_browser_ocr": needs_browser_ocr,
        "raw_text": combined_text[:3000],
        "extracted": parsed,
    })


@bp.post("/invoices/settings")
@login_required
@role_required("admin")
def save_invoice_settings():
    try:
        logo_file = request.files.get("invoice_logo")
        qr_file = request.files.get("invoice_qr")
        if logo_file and getattr(logo_file, "filename", ""):
            saved_logo = save_upload(logo_file)
            if saved_logo:
                set_setting("invoice_logo_file", saved_logo)
        if qr_file and getattr(qr_file, "filename", ""):
            saved_qr = save_upload(qr_file)
            if saved_qr:
                set_setting("invoice_qr_file", saved_qr)

        if request.form.get("reset_logo") == "1":
            delete_setting("invoice_logo_file")
        if request.form.get("reset_qr") == "1":
            delete_setting("invoice_qr_file")

        for form_key, setting_key, maxlen in (
            ("upi_vpa", "invoice_upi_vpa", 120),
            ("upi_payee", "invoice_upi_payee", 80),
            ("single_label", "invoice_single_label", 80),
            ("couple_label", "invoice_couple_label", 80),
            ("organizer", "invoice_organizer", 100),
            ("dates", "invoice_dates", 80),
            ("venue", "invoice_venue", 160),
            ("sender_email", "invoice_sender_email", 160),
        ):
            if form_key in request.form:
                val = request.form.get(form_key, "").strip()[:maxlen]
                if val:
                    set_setting(setting_key, val)

        if "smtp_app_password" in request.form:
            raw_smtp = "".join(request.form.get("smtp_app_password", "").split())[:128]
            if raw_smtp:
                set_setting("invoice_smtp_app_password", raw_smtp)
        if request.form.get("clear_smtp_password") == "1":
            delete_setting("invoice_smtp_app_password")

        if "invoice_script_url" in request.form:
            inv_url = request.form.get("invoice_script_url", "").strip()[:500]
            if inv_url:
                set_setting("invoice_apps_script_url", inv_url)
            else:
                delete_setting("invoice_apps_script_url")
        if "invoice_script_token" in request.form:
            inv_tok = request.form.get("invoice_script_token", "").strip()[:200]
            if inv_tok:
                set_setting("invoice_apps_script_token", inv_tok)

        for price_key, setting_key in (
            ("single_price", "invoice_single_price"),
            ("couple_price", "invoice_couple_price"),
        ):
            raw_p = request.form.get(price_key, "").strip()
            if raw_p.isdigit() and int(raw_p) > 0:
                set_setting(setting_key, raw_p)

        record_audit(_actor_name(), "Updated invoice branding/settings", "Invoice Desk", "Logo/QR/Mail defaults updated")
        publish_event("invoice_settings_updated", "Updated Invoice Desk branding", scope="admin")
        if _is_json_request():
            return jsonify({"ok": True, "cfg": get_invoice_settings(), "message": "Invoice Desk settings saved."})
        flash("Mail, QR & Invoice branding saved.", "success")
    except Exception as exc:
        if _is_json_request():
            return jsonify({"ok": False, "error": str(exc)}), 400
        flash(str(exc), "error")
    return redirect(url_for("main.invoices_desk", tab="settings"))


@bp.post("/invoices/test-email")
@login_required
@role_required("admin")
def test_invoice_email():
    body = request.get_json(silent=True) or {}
    to_email = clean_contact_value(request.form.get("to_email") or body.get("to_email"), maxlen=160)
    try:
        res = send_test_invoice_email(to_email=to_email or None)
        record_audit(
            _actor_name(),
            "Sent test invoice email",
            f"→ {res['emailed_to']}",
            f"Via {res['transport']}",
        )
        return jsonify({
            "ok": True,
            "emailed_from": res["emailed_from"],
            "emailed_to": res["emailed_to"],
            "transport": res["transport"],
            "message": f"Test email + sample PDF delivered to {res['emailed_to']} via {res['transport']}!",
        })
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@bp.get("/invoices/<int:iid>/pdf")
@login_required
@role_required("admin")
def download_invoice_vector_pdf(iid: int):
    cfg = get_invoice_settings()
    with db_conn() as con:
        row = con.execute("SELECT * FROM invoices WHERE id = ?", (iid,)).fetchone()
    if not row:
        abort(404)
    inv_dict = dict(row)
    inv_dict["email"] = clean_contact_value(inv_dict.get("email"), maxlen=160)
    inv_dict["phone"] = clean_contact_value(inv_dict.get("phone"), maxlen=40)
    pdf_buf = render_single_invoice_vector_pdf(inv_dict, settings=cfg)
    safe_name = "".join(ch if ch.isalnum() else "-" for ch in str(inv_dict.get("delegate_name") or "Delegate")).strip("-")[:32] or "Delegate"
    fname = f"{safe_name}-{inv_dict['invoice_no']}.pdf"
    resp = make_response(send_file(pdf_buf, mimetype="application/pdf", as_attachment=True, download_name=fname))
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp


@bp.get("/invoices/asset/<kind>")
@login_required
@role_required("admin")
def invoice_asset(kind: str):
    cfg = get_invoice_settings()
    if kind == "logo":
        fname = cfg.get("logo_file") or ""
        if fname:
            loaded = get_uploaded_file(fname)
            if loaded:
                resp = make_response(send_file(io.BytesIO(loaded[0]), mimetype=loaded[1]))
                resp.headers["Cache-Control"] = "no-store"
                return resp
        resp = make_response(send_from_directory(STATIC_DIR, "udaan-logo.png"))
        resp.headers["Cache-Control"] = "no-store"
        return resp
    if kind == "qr":
        fname = cfg.get("qr_file") or ""
        if fname:
            loaded = get_uploaded_file(fname)
            if loaded:
                resp = make_response(send_file(io.BytesIO(loaded[0]), mimetype=loaded[1]))
                resp.headers["Cache-Control"] = "no-store"
                return resp
        buf = render_invoice_static_qr_png(cfg["upi_vpa"], cfg["upi_payee"])
        resp = make_response(send_file(buf, mimetype="image/png"))
        resp.headers["Cache-Control"] = "no-store"
        return resp
    abort(404)


@bp.post("/invoices/<int:iid>/status")
@login_required
@role_required("admin")
def toggle_invoice_status(iid: int):
    body = request.get_json(silent=True) or {}
    req_status = str(request.form.get("status") or body.get("status") or "").strip()
    utr_ref = str(request.form.get("utr_ref") or body.get("utr_ref") or "").strip()[:60]
    with db_conn() as con:
        row = con.execute("SELECT * FROM invoices WHERE id = ?", (iid,)).fetchone()
        if not row:
            return jsonify({"ok": False, "error": "Invoice not found."}), 404
        next_status = req_status if req_status in {"Pending", "Paid"} else ("Pending" if row["invoice_status"] == "Paid" else "Paid")
        next_utr = utr_ref or str(row["utr_ref"] or "")
        con.execute("UPDATE invoices SET invoice_status = ?, utr_ref = ? WHERE id = ?", (next_status, next_utr, iid))
        updated_row = con.execute("SELECT * FROM invoices WHERE id = ?", (iid,)).fetchone()
        linked_rid = sync_invoice_to_registration(con, updated_row, create_if_missing=True)
    record_audit(_actor_name(), f"Approved/marked invoice {next_status}", f"{row['invoice_no']} · {row['delegate_name']}", f"₹{int(row['total_amount'] or 0):,} synced to Dashboard")
    publish_event("invoice_updated", f"Invoice {row['invoice_no']} {next_status} — Dashboard updated", scope="all")
    return jsonify({
        "ok": True,
        "id": iid,
        "registration_id": linked_rid,
        "invoice_status": next_status,
        "utr_ref": next_utr,
        "message": f"Approved Paid & calculated on Dashboard! ({row['delegate_name']})" if next_status == "Paid" else f"Marked {next_status} & synced to Hub.",
    })


@bp.get("/invoices/email-preview")
@login_required
@role_required("admin")
def invoice_email_preview():
    """Render an authentic inbox view of how Pending & Paid invoice emails look when opened."""
    cfg = get_invoice_settings()
    iid = request.args.get("id", type=int)
    req_status = request.args.get("status", "").strip()
    if req_status not in {"Pending", "Paid"}:
        req_status = ""

    with db_conn() as con:
        all_invs = [dict(r) for r in con.execute("SELECT * FROM invoices ORDER BY id DESC LIMIT 100").fetchall()]
        selected_inv = None
        if iid:
            selected_inv = next((x for x in all_invs if int(x["id"]) == iid), None)
        if selected_inv is None and req_status:
            selected_inv = next((x for x in all_invs if str(x.get("invoice_status")) == req_status), None)
        if selected_inv is None and all_invs and not req_status:
            selected_inv = all_invs[0]

        reg_row = None
        if selected_inv and selected_inv.get("registration_id"):
            reg_row = con.execute("SELECT * FROM registrations WHERE id = ?", (selected_inv["registration_id"],)).fetchone()

    use_status = req_status or (str(selected_inv.get("invoice_status")) if selected_inv else "Pending")
    if selected_inv and (not req_status or str(selected_inv.get("invoice_status")) == req_status):
        inv_sample = dict(selected_inv)
    else:
        base_is_paid = use_status == "Paid"
        inv_sample = {
            "id": selected_inv["id"] if selected_inv else 0,
            "invoice_no": (selected_inv or {}).get("invoice_no") or ("UH5-261231-015-VIP" if base_is_paid else "UH5-261231-015-DUE"),
            "delegate_name": request.args.get("name", "").strip() or (selected_inv or {}).get("delegate_name") or "Chintan Patel",
            "email": request.args.get("to", "").strip() or (selected_inv or {}).get("email") or "delegate@example.com",
            "slab_key": (selected_inv or {}).get("slab_key") or "single",
            "slab_label": request.args.get("slab", "").strip() or (selected_inv or {}).get("slab_label") or cfg["single_label"],
            "entry_count": (selected_inv or {}).get("entry_count") or 1,
            "total_amount": (selected_inv or {}).get("total_amount") or cfg["single_price"],
            "invoice_status": use_status,
            "payment_method": (selected_inv or {}).get("payment_method") or "UPI",
            "utr_ref": ((selected_inv or {}).get("utr_ref") or "671009445980") if base_is_paid else "",
            "zone": (selected_inv or {}).get("zone") or "Zone 3",
            "food": (selected_inv or {}).get("food") or "Regular",
            "partner_food": (selected_inv or {}).get("partner_food") or "",
            "registration_id": (selected_inv or {}).get("registration_id"),
            "created_at": (selected_inv or {}).get("created_at") or now_ist_iso(),
        }

    mail_parts = build_invoice_email(inv_sample, settings=cfg, reg=reg_row)
    clean_name = "".join(ch if ch.isalnum() else "_" for ch in str(inv_sample.get("delegate_name") or "Delegate")).strip("_")[:28] or "Delegate"
    preview_ctx = {
        "sender_email": cfg["sender_email"],
        "smtp_password_set": cfg["smtp_password_set"],
        "delivery_mode": cfg["delivery_mode"],
        "to_email": inv_sample.get("email") or "delegate@example.com",
        "subject": mail_parts["subject"],
        "htmlBody": mail_parts["htmlBody"],
        "textBody": mail_parts["textBody"],
        "status": use_status,
        "attachment_name": f"{clean_name}-Udaan.pdf",
    }
    return render_template(
        "invoice_email_preview.html",
        preview=preview_ctx,
        selected_inv=selected_inv,
        all_invoices=all_invs,
        cfg=cfg,
    )


@bp.post("/invoices/<int:iid>/email")
@login_required
@role_required("admin")
def email_invoice(iid: int):
    body = request.get_json(silent=True) or {}
    to_email = str(request.form.get("email") or body.get("email") or "").strip()[:160]
    pdf_b64 = body.get("pdf_base64") or request.form.get("pdf_base64") or ""
    pdf_name = body.get("pdf_filename") or request.form.get("pdf_filename") or ""
    try:
        res = send_invoice_email(iid, to_email=to_email or None, pdf_base64=pdf_b64 or None, pdf_filename=pdf_name or None)
        with db_conn() as con:
            inv_row = con.execute("SELECT invoice_no, delegate_name, invoice_status FROM invoices WHERE id = ?", (iid,)).fetchone()
        inv_tag = inv_row["invoice_no"] if inv_row else f"INV-{iid}"
        inv_st = inv_row["invoice_status"] if inv_row else "Invoice"
        record_audit(_actor_name(), f"Emailed {inv_st} invoice", f"{inv_tag} → {res['emailed_to']}", f"From {res['emailed_from']} ({res['transport']})")
        publish_event("invoice_emailed", f"Emailed {inv_tag} to {res['emailed_to']}", scope="admin")
        return jsonify({
            "ok": True,
            "emailed_at": res["emailed_at"],
            "emailed_at_ist": format_ist_display(res["emailed_at"]),
            "emailed_to": res["emailed_to"],
            "emailed_from": res["emailed_from"],
            "transport": res["transport"],
            "message": f"Invoice sent via {res['emailed_from']} to {res['emailed_to']}.",
        })
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@bp.post("/invoices/<int:iid>/delete")
@login_required
@role_required("admin")
def delete_invoice(iid: int):
    body = request.get_json(silent=True) or {}
    remove_entry = str(request.form.get("remove_entry") or body.get("remove_entry") or "1").strip().lower() not in {"0", "false", "no"}
    removed_reg_id = None
    with db_conn() as con:
        row = con.execute("SELECT id, invoice_no, delegate_name, registration_id FROM invoices WHERE id = ?", (iid,)).fetchone()
        if row:
            if remove_entry and row["registration_id"]:
                src_key = f"invoice:{row['invoice_no']}"
                match_reg = con.execute(
                    "SELECT id FROM registrations WHERE id = ? AND source_key = ?",
                    (int(row["registration_id"]), src_key),
                ).fetchone()
                if match_reg:
                    removed_reg_id = int(match_reg["id"])
                    con.execute("DELETE FROM registrations WHERE id = ?", (removed_reg_id,))
            con.execute("DELETE FROM invoices WHERE id = ?", (iid,))
    if row:
        record_audit(
            _actor_name(),
            "Deleted invoice",
            f"{row['invoice_no']} · {row['delegate_name']}",
            f"Removed direct Hub entry UDAAN-{removed_reg_id:04d}" if removed_reg_id else "",
        )
        publish_event("invoice_deleted", f"Deleted invoice {row['invoice_no']}", scope="all")
    msg = f"Deleted invoice {row['invoice_no']}" + (f" & direct entry UDAAN-{removed_reg_id:04d}." if removed_reg_id else ".") if row else "Invoice already removed."
    if _is_json_request():
        return jsonify({"ok": True, "id": iid, "removed_reg_id": removed_reg_id, "message": msg})
    flash(msg, "success")
    return redirect(url_for("main.invoices_desk"))


@bp.post("/registrations/<int:rid>/email-invoice")
@login_required
@role_required("admin")
def email_registration_invoice(rid: int):
    """One-click Admin action: generate (or reuse latest matching) invoice for a participant & email it."""
    cfg = get_invoice_settings()
    with db_conn() as con:
        reg = con.execute(
            "SELECT r.*, s.name AS slab_name, s.price AS slab_price FROM registrations r JOIN slabs s ON s.id = r.slab_id WHERE r.id = ?",
            (rid,),
        ).fetchone()
        if not reg:
            return jsonify({"ok": False, "error": "Registration not found."}), 404
        target_status = "Paid" if reg["payment_status"] == "Paid" else "Pending"
        existing = con.execute(
            "SELECT * FROM invoices WHERE registration_id = ? AND invoice_status = ? ORDER BY id DESC LIMIT 1",
            (rid, target_status),
        ).fetchone()
        if existing:
            iid = int(existing["id"])
            inv_no = str(existing["invoice_no"])
        else:
            is_couple = "couple" in str(reg["slab_name"] or "").lower() or int(reg["guest_count"] or 1) > 1
            delegate_name = str(reg["name"] or "Delegate").strip()
            if is_couple and (reg["partner_name"] or "").strip():
                delegate_name = f"{delegate_name} & {str(reg['partner_name']).strip()}"
            eff_amt = reg["amount"] if reg["amount"] is not None else reg["slab_price"]
            total_amt = int(eff_amt) if eff_amt is not None else (cfg["couple_price"] if is_couple else cfg["single_price"])
            max_row = con.execute("SELECT COALESCE(MAX(id), 0) AS mx FROM invoices").fetchone()
            inv_no = generate_invoice_number(int(max_row["mx"] or 0) if max_row else 0)
            created_at = now_ist_iso()
            con.execute(
                """
                INSERT INTO invoices (
                    invoice_no, registration_id, delegate_name, email, phone,
                    slab_key, slab_label, entry_count, unit_price, total_amount,
                    invoice_status, payment_method, utr_ref, notes, created_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    inv_no,
                    rid,
                    delegate_name,
                    str(reg["email"] or "").strip(),
                    str(reg["phone"] or "").strip(),
                    "couple" if is_couple else "single",
                    str(reg["slab_name"] or (cfg["couple_label"] if is_couple else cfg["single_label"])),
                    total_amt,
                    total_amt,
                    target_status,
                    str(reg["payment_method"] or "UPI"),
                    str(reg["ocr_reference"] or ""),
                    f"Auto-issued for UDAAN-{rid:04d}",
                    _actor_name(),
                    created_at,
                ),
            )
            iid = int(con.execute("SELECT id FROM invoices WHERE invoice_no = ?", (inv_no,)).fetchone()["id"])

    try:
        res = send_invoice_email(iid)
        record_audit(_actor_name(), f"Emailed {target_status} invoice", f"{inv_no} · {reg['name']}", f"Sent to {res['emailed_to']}")
        publish_event("invoice_emailed", f"Emailed {target_status} invoice to {res['emailed_to']}", scope="admin")
        msg = f"{target_status} invoice ({inv_no}) emailed to {res['emailed_to']}!"
        if _is_json_request():
            return jsonify({"ok": True, "invoice_no": inv_no, "emailed_to": res["emailed_to"], "message": msg})
        flash(msg, "success")
    except Exception as exc:
        msg = f"Invoice {inv_no} created, but email failed: {exc}"
        if _is_json_request():
            return jsonify({"ok": False, "error": msg}), 400
        flash(msg, "error")
    return redirect(request.referrer or url_for("main.payments", selected=rid))


@bp.get("/invoices/export.csv")
@login_required
@role_required("admin")
def export_invoices_csv():
    with db_conn() as con:
        rows = con.execute("SELECT * FROM invoices ORDER BY id DESC").fetchall()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Invoice No", "Date (IST)", "Delegate", "Email", "Phone", "Slab", "Entries", "Total INR", "Status", "UTR Ref", "Emailed To", "Emailed At"])
    for r in rows:
        writer.writerow(_csv_safe([
            r["invoice_no"],
            format_ist_display(r["created_at"]),
            r["delegate_name"],
            r["email"] or "",
            r["phone"] or "",
            r["slab_label"],
            r["entry_count"],
            r["total_amount"],
            r["invoice_status"],
            r["utr_ref"] or "",
            r["emailed_to"] or "",
            format_ist_display(r["emailed_at"]) if r["emailed_at"] else "",
        ]))
    out = ("\ufeff" + buf.getvalue()).encode("utf-8")
    return Response(
        out,
        mimetype="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="UDAAN-invoices.csv"',
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        },
    )


@bp.post("/invoices/<int:iid>/update")
@login_required
@role_required("admin")
def update_invoice(iid: int):
    body = request.get_json(silent=True) or {}
    with db_conn() as con:
        row = con.execute("SELECT * FROM invoices WHERE id = ?", (iid,)).fetchone()
        if not row:
            return jsonify({"ok": False, "error": "Invoice not found."}), 404
        delegate_name = " ".join(str(body.get("delegate_name") or request.form.get("delegate_name") or row["delegate_name"]).split())[:140] or row["delegate_name"]
        email = clean_contact_value(
            body.get("email") if "email" in body else (request.form.get("email") if "email" in request.form else row["email"]),
            maxlen=160,
        )
        phone = clean_contact_value(
            body.get("phone") if "phone" in body else (request.form.get("phone") if "phone" in request.form else row["phone"]),
            maxlen=40,
        )
        zone = format_zone_label(str(body.get("zone") or request.form.get("zone") or row["zone"] or "Zone 3"))
        if zone == "Unassigned":
            zone = "Zone 3"
        food = str(body.get("food") or request.form.get("food") or row["food"] or "Regular").strip()[:40] or "Regular"
        partner_food = str(body.get("partner_food") if "partner_food" in body else (request.form.get("partner_food") if "partner_food" in request.form else row["partner_food"]) or "").strip()[:40]
        utr_ref = str(body.get("utr_ref") if "utr_ref" in body else (request.form.get("utr_ref") if "utr_ref" in request.form else row["utr_ref"]) or "").strip()[:60]
        raw_amt = body.get("total_amount") if "total_amount" in body else request.form.get("total_amount")
        try:
            total_amount = int(raw_amt) if raw_amt not in (None, "") and int(raw_amt) > 0 else int(row["total_amount"] or 0)
        except (TypeError, ValueError):
            total_amount = int(row["total_amount"] or 0)
        entries = max(1, int(row["entry_count"] or 1))
        unit_price = max(1, round(total_amount / entries))

        con.execute(
            """
            UPDATE invoices
            SET delegate_name = ?, email = ?, phone = ?, zone = ?, food = ?, partner_food = ?,
                utr_ref = ?, total_amount = ?, unit_price = ?
            WHERE id = ?
            """,
            (delegate_name, email, phone, zone, food, partner_food, utr_ref, total_amount, unit_price, iid),
        )
        updated = dict(con.execute("SELECT * FROM invoices WHERE id = ?", (iid,)).fetchone())
        if updated.get("registration_id") or updated.get("invoice_status") == "Paid":
            sync_invoice_to_registration(con, updated, create_if_missing=(updated.get("invoice_status") == "Paid"))
            updated = dict(con.execute("SELECT * FROM invoices WHERE id = ?", (iid,)).fetchone())

    updated["created_at_ist"] = format_ist_display(updated.get("created_at"))
    updated["emailed_at_ist"] = format_ist_display(updated.get("emailed_at")) if updated.get("emailed_at") else ""
    record_audit(_actor_name(), "Updated invoice details", f"{updated['invoice_no']} · {delegate_name}", f"{zone} · {food} · ₹{total_amount:,}")
    publish_event("invoice_updated", f"Updated invoice {updated['invoice_no']} ({zone} · {food})", scope="all")
    return jsonify({"ok": True, "invoice": updated, "message": f"Updated {updated['invoice_no']} ({zone} · {food})."})


@bp.post("/invoices/email-unsent-paid")
@login_required
@role_required("admin")
def email_unsent_paid_invoices():
    return _bulk_email_invoices_by_status("Paid")


@bp.post("/invoices/email-unsent-pending")
@login_required
@role_required("admin")
def email_unsent_pending_invoices():
    return _bulk_email_invoices_by_status("Pending")


@bp.post("/invoices/email-all-unsent")
@login_required
@role_required("admin")
def email_all_unsent_invoices():
    return _bulk_email_invoices_by_status("ALL")


def _bulk_email_invoices_by_status(status: str = "ALL"):
    extra_sql = "AND i.invoice_status = ?" if status in {"Paid", "Pending"} else ""
    params: tuple[Any, ...] = (status,) if status in {"Paid", "Pending"} else ()
    with db_conn() as con:
        rows = con.execute(
            f"""
            SELECT i.id, i.invoice_no, i.invoice_status,
                   COALESCE(
                     CASE WHEN COALESCE(i.email, '') LIKE '%@%' AND LOWER(TRIM(COALESCE(i.email, ''))) NOT IN ('none', 'null', 'nan', 'n/a', '-') THEN TRIM(i.email) ELSE NULL END,
                     CASE WHEN COALESCE(r.email, '') LIKE '%@%' AND LOWER(TRIM(COALESCE(r.email, ''))) NOT IN ('none', 'null', 'nan', 'n/a', '-') THEN TRIM(r.email) ELSE NULL END,
                     ''
                   ) AS target_email
            FROM invoices i
            LEFT JOIN registrations r ON r.id = i.registration_id
            WHERE COALESCE(i.emailed_at, '') = ''
              AND (
                (COALESCE(i.email, '') LIKE '%@%' AND LOWER(TRIM(COALESCE(i.email, ''))) NOT IN ('none', 'null', 'nan', 'n/a', '-'))
                OR (COALESCE(r.email, '') LIKE '%@%' AND LOWER(TRIM(COALESCE(r.email, ''))) NOT IN ('none', 'null', 'nan', 'n/a', '-'))
              )
              {extra_sql}
            ORDER BY CASE i.invoice_status WHEN 'Paid' THEN 0 ELSE 1 END, i.id DESC
            LIMIT 100
            """,
            params,
        ).fetchall()
    kind_lbl = (
        "Paid VIP invoice(s)"
        if status == "Paid"
        else ("Pending bill(s)" if status == "Pending" else "invoice(s) (Paid & Pending)")
    )
    if not rows:
        return jsonify({
            "ok": True,
            "sent": 0,
            "failed": 0,
            "message": f"All {'unsent ' if status == 'ALL' else status + ' '}invoices with an email address have already been mailed.",
        })
    sent = 0
    failed = 0
    first_err = ""
    for r in rows:
        try:
            send_invoice_email(int(r["id"]), to_email=(str(r["target_email"] or "").strip() or None))
            sent += 1
        except Exception as exc:
            failed += 1
            if not first_err:
                first_err = str(exc)
    record_audit(
        _actor_name(),
        f"Bulk mailed {status} invoices",
        f"{sent} emailed",
        f"{failed} failed ({first_err[:120]})" if failed else "All succeeded",
    )
    publish_event("invoice_emailed", f"Bulk mailed {sent} {kind_lbl}.", scope="admin")
    msg = f"Mailed {sent} {kind_lbl}" + (f" ({failed} failed: {first_err})" if failed else "!")
    return jsonify({"ok": True, "sent": sent, "failed": failed, "first_error": first_err, "message": msg})


@bp.get("/rooms")
@login_required
def hotel_rooms():
    if str(session.get("role") or "viewer") == "finance":
        abort(403)
    with db_conn() as con:
        rows = con.execute(
            """
            SELECT r.id, r.name, r.phone, r.payment_status, r.zone, r.food, r.home_club,
                   r.guest_count, r.partner_name, r.partner_food, r.room, r.checked_in,
                   s.name AS slab_name
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            WHERE r.payment_status != 'Rejected'
            ORDER BY CASE WHEN COALESCE(r.room, '') = '' THEN 1 ELSE 0 END, COALESCE(r.room, ''), r.id DESC
            """
        ).fetchall()
    items: list[dict[str, Any]] = []
    rooms_used: set[str] = set()
    assigned_cnt = 0
    couple_rooms = 0
    total_heads = 0
    for r in rows:
        d = dict(r)
        d["zone_label"] = format_zone_label(d.get("zone"))
        d["food_label"] = format_food_label(d.get("food"))
        rm = (d.get("room") or "").strip()
        guests = max(1, int(d.get("guest_count") or 1))
        total_heads += guests
        if rm:
            assigned_cnt += 1
            rooms_used.add(rm.upper())
            if guests > 1:
                couple_rooms += 1
        items.append(d)
    return render_template(
        "rooms.html",
        rows=items,
        stats={
            "total_passes": len(items),
            "total_heads": total_heads,
            "assigned_count": assigned_cnt,
            "unassigned_count": len(items) - assigned_cnt,
            "distinct_rooms": len(rooms_used),
            "couple_rooms": couple_rooms,
        },
        generated_at=format_ist_display(now_ist_iso()),
    )


@bp.post("/rooms/assign")
@login_required
@role_required("admin")
def assign_room():
    body = request.get_json(silent=True) or {}
    rid = request.form.get("rid", type=int) or int(body.get("rid") or 0)
    room_val = str(request.form.get("room") if "room" in request.form else (body.get("room") or "")).strip()[:40]
    if not rid:
        return jsonify({"ok": False, "error": "Missing registration ID."}), 400
    with db_conn() as con:
        row = con.execute("SELECT id, name FROM registrations WHERE id = ?", (rid,)).fetchone()
        if not row:
            return jsonify({"ok": False, "error": "Registration not found."}), 404
        con.execute("UPDATE registrations SET room = ? WHERE id = ?", (room_val or None, rid))
    record_audit(_actor_name(), "Updated hotel room", f"UDAAN-{rid:04d} · {row['name']}", f"Room: {room_val or 'Cleared'}")
    publish_event("room_updated", f"Assigned room {room_val or 'cleared'} for {row['name']}", scope="all")
    if _is_json_request():
        return jsonify({"ok": True, "rid": rid, "room": room_val, "message": f"Saved room '{room_val or 'Unassigned'}' for {row['name']}."})
    flash(f"Saved room {room_val or 'Unassigned'} for {row['name']}.", "success")
    return redirect(url_for("main.hotel_rooms"))


@bp.post("/rooms/auto-couples")
@login_required
@role_required("admin")
def auto_assign_couple_rooms():
    with db_conn() as con:
        rows = con.execute(
            """
            SELECT r.id, r.room, r.guest_count, s.name AS slab_name
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            WHERE r.payment_status != 'Rejected'
              AND (COALESCE(r.guest_count, 1) > 1 OR LOWER(s.name) LIKE '%couple%')
            ORDER BY r.id
            """
        ).fetchall()
        existing_rooms = {
            str(x["room"]).strip().upper()
            for x in con.execute("SELECT room FROM registrations WHERE COALESCE(room, '') != ''").fetchall()
        }
        next_num = 101
        assigned = 0
        for r in rows:
            if (r["room"] or "").strip():
                continue
            while f"C-{next_num}" in existing_rooms:
                next_num += 1
            code = f"C-{next_num}"
            existing_rooms.add(code)
            con.execute("UPDATE registrations SET room = ? WHERE id = ?", (code, int(r["id"])))
            assigned += 1
    if assigned:
        record_audit(_actor_name(), "Auto-assigned couple rooms", f"{assigned} couple(s)", "Private Couple Rooms C-101+")
        publish_event("room_updated", f"Auto-assigned {assigned} private couple room(s).", scope="all")
    msg = f"Assigned {assigned} private couple room(s)!" if assigned else "All couple passes already have room numbers."
    if _is_json_request():
        return jsonify({"ok": True, "assigned": assigned, "message": msg})
    flash(msg, "success")
    return redirect(url_for("main.hotel_rooms"))


@bp.get("/rooms.csv")
@login_required
@role_required("admin", "viewer")
def export_rooms_csv():
    with db_conn() as con:
        rows = con.execute(
            """
            SELECT r.id, r.name, r.partner_name, r.phone, r.home_club, r.zone, r.food, r.partner_food,
                   r.guest_count, r.payment_status, r.room, r.checked_in, s.name AS slab_name
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            WHERE r.payment_status != 'Rejected'
            ORDER BY CASE WHEN COALESCE(r.room, '') = '' THEN 1 ELSE 0 END, COALESCE(r.room, ''), r.id
            """
        ).fetchall()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Pass ID", "Room No", "Primary Delegate", "Partner", "Guests", "Phone", "Home Club", "Slab", "Zone", "Food", "Payment", "Checked In"])
    for r in rows:
        w.writerow(_csv_safe([
            f"UDAAN-{int(r['id']):04d}",
            r["room"] or "Unassigned",
            r["name"],
            r["partner_name"] or "",
            int(r["guest_count"] or 1),
            r["phone"] or "",
            r["home_club"] or "",
            r["slab_name"],
            format_zone_label(r["zone"]),
            format_food_label(r["food"]) + (f" + {r['partner_food']}" if r["partner_food"] else ""),
            r["payment_status"],
            "Yes" if r["checked_in"] else "No",
        ]))
    return Response(
        ("\ufeff" + buf.getvalue()).encode("utf-8"),
        mimetype="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="UDAAN-rooming-sheet.csv"',
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        },
    )


@bp.get("/clubs")
@login_required
def clubs_leaderboard():
    with db_conn() as con:
        rows = con.execute(
            f"""
            SELECT r.id, r.name, r.phone, r.home_club, r.amount, r.payment_status, r.guest_count, s.price AS slab_price
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            WHERE r.payment_status != 'Rejected' AND {_MAIN_REG_COND}
            ORDER BY r.id DESC
            """
        ).fetchall()
    clubs_map: dict[str, dict[str, Any]] = {}
    for r in rows:
        club = (r["home_club"] or "").strip() or "Independent / Club TBD"
        key = club.lower()
        entry = clubs_map.setdefault(
            key,
            {
                "club": club,
                "passes": 0,
                "heads": 0,
                "paid_count": 0,
                "pending_count": 0,
                "paid_amount": 0,
                "pending_amount": 0,
                "pending_names": [],
            },
        )
        guests = max(1, int(r["guest_count"] or 1))
        amt = int(r["amount"] if r["amount"] is not None else (r["slab_price"] or 0))
        entry["passes"] += 1
        entry["heads"] += guests
        if r["payment_status"] == "Paid":
            entry["paid_count"] += 1
            entry["paid_amount"] += amt
        else:
            entry["pending_count"] += 1
            entry["pending_amount"] += amt
            entry["pending_names"].append(f"{r['name']} (₹{amt:,})")
    ranked = sorted(clubs_map.values(), key=lambda c: (-c["heads"], -c["paid_amount"], c["club"].lower()))
    for c in ranked:
        if c["pending_names"]:
            dues_txt = (
                f"*UDAAN : HIGH FIVE — Pending Payment Summary ({c['club']})*\n"
                f"Pending Delegates ({c['pending_count']} · Total ₹{c['pending_amount']:,}):\n"
                + "\n".join(f"• {nm}" for nm in c["pending_names"][:15])
            )
            c["wa_dues_url"] = f"https://wa.me/?text={quote(dues_txt)}"
            c["copy_dues_text"] = dues_txt
        else:
            c["wa_dues_url"] = ""
            c["copy_dues_text"] = ""
    return render_template(
        "clubs.html",
        clubs=ranked,
        total_clubs=len([c for c in ranked if c["club"] != "Independent / Club TBD"]),
        total_pending_dues=sum(c["pending_amount"] for c in ranked),
        total_collected=sum(c["paid_amount"] for c in ranked),
    )


@bp.get("/api/admin/notifications")
@login_required
@role_required("admin")
def api_admin_notifications():
    since_id = request.args.get("since_id", default=0, type=int) or 0
    with db_conn() as con:
        rows = con.execute("SELECT * FROM audit_logs ORDER BY id DESC LIMIT 35").fetchall()
    alerts = [format_admin_alert(dict(r)) for r in rows]
    latest_id = alerts[0]["id"] if alerts else 0
    new_alerts = [a for a in alerts if a["id"] > since_id] if since_id > 0 else []
    return jsonify(
        {
            "ok": True,
            "alerts": alerts,
            "new_alerts": new_alerts,
            "latest_id": latest_id,
            "notify_topic": get_setting("admin_notify_topic", "").strip(),
            "notify_server": (get_setting("admin_notify_server", "").strip() or "https://ntfy.sh"),
        }
    )


@bp.post("/api/admin/notifications/settings")
@login_required
@role_required("admin")
def api_admin_notification_settings():
    body = request.get_json(silent=True) or {}
    generate = (request.form.get("generate") or body.get("generate") or "") == "1"
    raw_topic = str(request.form.get("notify_topic") or body.get("notify_topic") or "").strip()[:160]
    raw_server = str(request.form.get("notify_server") or body.get("notify_server") or "").strip()[:160]

    if generate:
        topic = f"udaan-admin-{secrets.token_hex(6)}"
    else:
        topic = re.sub(r"\s+", "", raw_topic)
    server = raw_server.rstrip("/") if raw_server.lower().startswith(("https://", "http://")) else "https://ntfy.sh"

    set_setting("admin_notify_topic", topic)
    set_setting("admin_notify_server", server)
    record_audit(_actor_name(), "Updated Admin push alerts", topic or "disabled", server if topic else "Browser & Desktop alerts only")
    if _is_json_request():
        return jsonify({"ok": True, "notify_topic": topic, "notify_server": server})
    flash("Admin lock-screen push settings saved.", "success")
    return redirect(request.referrer or url_for("main.dashboard"))


@bp.post("/api/admin/notifications/test")
@login_required
@role_required("admin")
def api_admin_notification_test():
    record_audit(
        _actor_name(),
        "Test Admin Alert",
        "Desktop & iPhone",
        "Real-time login, registration & activity alerts are active!",
    )
    return jsonify({"ok": True, "message": "Test notification dispatched to Admin Desktop & iPhone!"})


@bp.get("/expenses.pdf")
@login_required
@role_required("admin", "finance", "viewer")
def export_expenses_pdf():
    with db_conn() as con:
        rows = con.execute("SELECT * FROM expenses ORDER BY expense_date DESC, id DESC").fetchall()
    paid_rows = [r for r in rows if r["payment_status"] == "Paid"]
    pend_rows = [r for r in rows if r["payment_status"] != "Paid"]
    paid_amt = sum(int(r["amount"] or 0) for r in paid_rows)
    pend_amt = sum(int(r["amount"] or 0) for r in pend_rows)
    tot_amt = paid_amt + pend_amt

    # Aggregate clean Category-Wise Summary first so anyone can read spending at a glance
    cat_agg: dict[str, dict[str, int]] = {}
    for r in rows:
        cat = str(r["category"] or "Miscellaneous").strip() or "Miscellaneous"
        entry = cat_agg.setdefault(cat, {"bills": 0, "paid": 0, "pend": 0})
        entry["bills"] += 1
        amt = int(r["amount"] or 0)
        if r["payment_status"] == "Paid":
            entry["paid"] += amt
        else:
            entry["pend"] += amt

    ordered_cats = sorted(cat_agg.keys(), key=lambda c: (-(cat_agg[c]["paid"] + cat_agg[c]["pend"]), c.lower()))
    cat_rows = [
        [
            c,
            f"{cat_agg[c]['bills']}",
            f"₹{cat_agg[c]['paid']:,}",
            f"₹{cat_agg[c]['pend']:,}",
            f"₹{cat_agg[c]['paid'] + cat_agg[c]['pend']:,}",
        ]
        for c in ordered_cats
    ]

    bill_rows = []
    for idx_b, r in enumerate(rows, start=1):
        desc_parts = [str(r["title"] or "").strip()]
        vendor = str(r["vendor"] or "").strip()
        notes = str(r["notes"] or "").strip()
        if vendor:
            desc_parts.append(vendor)
        if notes and notes.lower() != vendor.lower():
            desc_parts.append(notes)
        desc = "  ·  ".join([p for p in desc_parts if p]) or "Expense"
        dt = str(r["expense_date"] or "").strip()
        mode = str(r["payment_method"] or "").strip()
        dt_mode = "  ·  ".join([p for p in (dt, mode) if p]) or "—"
        bill_rows.append([
            str(idx_b),
            desc,
            str(r["category"] or "Miscellaneous").strip(),
            dt_mode,
            r["payment_status"],
            f"₹{int(r['amount'] or 0):,}",
        ])

    sections: list[dict[str, Any]] = [
        {
            "heading": "Category-Wise Spending Summary",
            "subheading": f"{len(ordered_cats)} Categories  ·  Total Spent:  ₹{tot_amt:,}",
            "accent": "#4f46e5",
            "headers": ["Category", "Bills", "Paid Amount", "Pending Bills", "Total Spent"],
            "rows": cat_rows,
            "totals_row": [
                "TOTAL",
                f"{len(rows)}",
                f"₹{paid_amt:,}",
                f"₹{pend_amt:,}",
                f"₹{tot_amt:,}",
            ],
            "col_weights": [1.8, 0.7, 1.15, 1.15, 1.2],
            "pill_cols": {0},
            "empty_msg": "No expenses logged yet.",
        },
        {
            "heading": "All Expense Bills",
            "subheading": f"{len(paid_rows)} Paid  ·  {len(pend_rows)} Pending",
            "accent": "#0ea5e9",
            "headers": ["No.", "Expense Description & Vendor", "Category", "Date & Mode", "Status", "Amount"],
            "rows": bill_rows,
            "totals_row": [
                "",
                f"TOTAL  ·  {len(rows)} Bills ({len(paid_rows)} Paid · {len(pend_rows)} Pending)",
                "",
                "",
                "",
                f"₹{tot_amt:,}",
            ],
            "col_weights": [0.42, 2.55, 1.25, 1.35, 0.85, 1.05],
            "pill_cols": {2, 4},
            "empty_msg": "No expense bills recorded yet.",
        },
    ]

    pdf_buf = render_multi_section_pdf(
        title="UDAAN HUB — Expenses Summary & Bills",
        subtitle="Simple Category Totals & Clear Vendor Expense Register",
        kpi_cards=[
            ("Total Expenses", f"₹{tot_amt:,}", "#4f46e5"),
            ("Paid Settled", f"₹{paid_amt:,} ({len(paid_rows)})", "#10b981"),
            ("Pending Bills", f"₹{pend_amt:,} ({len(pend_rows)})", "#f59e0b"),
            ("Logged Bills", f"{len(rows)} across {len(ordered_cats)} cat.", "#0ea5e9"),
        ],
        sections=sections,
        records_label=f"Bills: {len(rows)}   |   Total:  ₹{tot_amt:,}",
        minimal=True,
        colorful_accent=True,
    )
    return _send_no_cache_file(pdf_buf, mimetype="application/pdf", download_name="UDAAN-Expenses-Report.pdf")


@bp.get("/sponsorships.pdf")
@login_required
@role_required("admin", "finance", "viewer")
def export_sponsorships_pdf():
    with db_conn() as con:
        rows = con.execute("SELECT * FROM sponsorships ORDER BY received_date DESC, id DESC").fetchall()
    rec_amt = sum(int(r["amount"] or 0) for r in rows if r["payment_status"] == "Received")
    plg_amt = sum(int(r["amount"] or 0) for r in rows if r["payment_status"] != "Received")
    tot_amt = rec_amt + plg_amt
    table_rows = [
        [
            f"SPN-{int(r['id']):04d}",
            r["sponsor_name"],
            r["tier"],
            r["contact_person"] or "—",
            r["phone"] or "—",
            f"₹{int(r['amount'] or 0):,}",
            r["payment_status"],
            r["payment_method"] or "—",
            r["utr_reference"] or "—",
            r["received_date"] or "—",
        ]
        for r in rows
    ]
    pdf_buf = render_colorful_report_pdf(
        title="Sponsorships & Incoming Funds Report",
        subtitle="Confirmed Sponsor Tiers, Pledges & UTR Verification Ledger",
        kpi_cards=[
            ("Total Sponsors", str(len(rows)), "#4f46e5"),
            ("Received Cash", f"₹{rec_amt:,}", "#10b981"),
            ("Pledged / Pending", f"₹{plg_amt:,}", "#f59e0b"),
            ("Total Committed", f"₹{tot_amt:,}", "#0ea5e9"),
        ],
        headers=["ID", "Sponsor Name", "Tier", "Contact", "Phone", "Amount", "Status", "Mode", "UTR / Ref", "Date"],
        rows=table_rows,
        totals_row=["TOTAL", f"{len(rows)} Sponsors", "", "", "", f"₹{tot_amt:,}", f"Rec: ₹{rec_amt:,}", "", "", f"Pend: ₹{plg_amt:,}"],
        col_weights=[0.8, 1.8, 1.15, 1.1, 1.05, 1.0, 0.95, 0.85, 1.15, 0.95],
        pill_cols={6},
    )
    return _send_no_cache_file(pdf_buf, mimetype="application/pdf", download_name="UDAAN-Sponsorships-Report.pdf")


@bp.get("/invoices/export.pdf")
@login_required
@role_required("admin")
def export_invoices_pdf():
    with db_conn() as con:
        rows = con.execute("SELECT * FROM invoices ORDER BY id DESC").fetchall()
    paid_rows = [r for r in rows if r["invoice_status"] == "Paid"]
    pend_rows = [r for r in rows if r["invoice_status"] != "Paid"]
    paid_amt = sum(int(r["total_amount"] or 0) for r in paid_rows)
    pend_amt = sum(int(r["total_amount"] or 0) for r in pend_rows)
    table_rows = [
        [
            r["invoice_no"],
            r["delegate_name"],
            r["phone"] or "—",
            r["slab_label"],
            format_zone_label(r["zone"] or "Zone 3"),
            r["food"] or "Regular",
            f"₹{int(r['total_amount'] or 0):,}",
            r["invoice_status"],
            r["utr_ref"] or "—",
            r["emailed_to"] or (r["email"] or "—"),
        ]
        for r in rows
    ]
    pdf_buf = render_colorful_report_pdf(
        title="Invoice Desk Complete Ledger",
        subtitle="Minimal Pending Bills & Royal VIP Paid Receipts Audit",
        kpi_cards=[
            ("Total Invoices", str(len(rows)), "#4f46e5"),
            ("Paid Receipts", f"₹{paid_amt:,} ({len(paid_rows)})", "#10b981"),
            ("Pending Bills", f"₹{pend_amt:,} ({len(pend_rows)})", "#f59e0b"),
            ("Total Billed", f"₹{paid_amt + pend_amt:,}", "#8b5cf6"),
        ],
        headers=["Invoice No.", "Delegate Name", "Phone", "Slab", "Zone", "Food", "Amount", "Status", "UTR / Ref", "Email"],
        rows=table_rows,
        totals_row=["TOTAL", f"{len(rows)} Invoices", "", "", "", "", f"₹{paid_amt + pend_amt:,}", f"{len(paid_rows)} Paid", "", f"{len(pend_rows)} Pending"],
        col_weights=[1.35, 1.6, 1.05, 1.1, 0.8, 0.8, 0.95, 0.9, 1.05, 1.45],
        pill_cols={4, 5, 7},
    )
    return _send_no_cache_file(pdf_buf, mimetype="application/pdf", download_name="UDAAN-Invoices-Ledger.pdf")


@bp.get("/rooms.pdf")
@login_required
@role_required("admin", "viewer")
def export_rooms_pdf():
    with db_conn() as con:
        rows = con.execute(
            """
            SELECT r.id, r.name, r.partner_name, r.phone, r.home_club, r.zone, r.food, r.partner_food,
                   r.guest_count, r.payment_status, r.room, r.checked_in, s.name AS slab_name
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            WHERE r.payment_status = 'Paid'
            ORDER BY CASE WHEN COALESCE(r.room, '') = '' THEN 1 ELSE 0 END, COALESCE(r.room, ''), r.id
            """
        ).fetchall()
    assigned = sum(1 for r in rows if (r["room"] or "").strip())
    total_heads = sum(max(1, int(r["guest_count"] or 1)) for r in rows)
    table_rows = [
        [
            (r["room"] or "Unassigned"),
            f"UDAAN-{int(r['id']):04d}",
            r["name"],
            r["partner_name"] or "—",
            str(int(r["guest_count"] or 1)),
            r["phone"] or "—",
            r["home_club"] or "Club TBD",
            format_zone_label(r["zone"]),
            format_food_label(r["food"]) + (f"+{r['partner_food']}" if r["partner_food"] else ""),
            r["payment_status"],
        ]
        for r in rows
    ]
    pdf_buf = render_colorful_report_pdf(
        title="SKK The Fern Jaisal · Hotel Rooming Sheet",
        subtitle="Reception Check-In Allocation · Couple Suites & Delegate Rooms",
        kpi_cards=[
            ("Active Passes", str(len(rows)), "#4f46e5"),
            ("Total Guests", str(total_heads), "#0ea5e9"),
            ("Rooms Assigned", f"{assigned} / {len(rows)}", "#10b981"),
            ("Unassigned", str(len(rows) - assigned), "#f59e0b"),
        ],
        headers=["Room No.", "Pass ID", "Primary Delegate", "Partner", "Guests", "Phone", "Home Club", "Zone", "Food", "Payment"],
        rows=table_rows,
        totals_row=["TOTAL", f"{len(rows)} Passes", f"{assigned} Assigned", "", str(total_heads), "", "", "", "", f"{len(rows) - assigned} Pending"],
        col_weights=[0.95, 1.0, 1.65, 1.35, 0.65, 1.05, 1.35, 0.85, 0.9, 0.9],
        pill_cols={7, 8, 9},
    )
    return _send_no_cache_file(pdf_buf, mimetype="application/pdf", download_name="UDAAN-Rooming-Sheet.pdf")


def _fetch_financial_pnl() -> dict[str, Any]:
    with db_conn() as con:
        reg_tot = con.execute(
            f"""
            SELECT
                COUNT(*) AS active_passes,
                COALESCE(SUM(CASE WHEN payment_status = 'Paid' THEN 1 ELSE 0 END), 0) AS paid_passes,
                COALESCE(SUM(CASE WHEN payment_status = 'Pending' THEN 1 ELSE 0 END), 0) AS pending_passes,
                COALESCE(SUM(COALESCE(guest_count, 1)), 0) AS total_guests,
                COALESCE(SUM(CASE WHEN payment_status = 'Paid' THEN COALESCE(r.amount, s.price, 0) ELSE 0 END), 0) AS reg_paid,
                COALESCE(SUM(CASE WHEN payment_status = 'Pending' THEN COALESCE(r.amount, s.price, 0) ELSE 0 END), 0) AS reg_pending
            FROM registrations r
            LEFT JOIN slabs s ON s.id = r.slab_id
            WHERE r.payment_status != 'Rejected' AND {_MAIN_REG_COND}
            """
        ).fetchone()
        slab_rows = con.execute(
            f"""
            SELECT s.name, s.price,
                   COALESCE(SUM(CASE WHEN r.payment_status = 'Paid' THEN 1 ELSE 0 END), 0) AS paid_cnt,
                   COALESCE(SUM(CASE WHEN r.payment_status = 'Pending' THEN 1 ELSE 0 END), 0) AS pend_cnt,
                   COALESCE(SUM(CASE WHEN r.payment_status = 'Paid' THEN COALESCE(r.amount, s.price, 0) ELSE 0 END), 0) AS paid_amt,
                   COALESCE(SUM(CASE WHEN r.payment_status = 'Pending' THEN COALESCE(r.amount, s.price, 0) ELSE 0 END), 0) AS pend_amt
            FROM slabs s
            LEFT JOIN registrations r ON r.slab_id = s.id AND r.payment_status != 'Rejected' AND COALESCE(r.is_patan, 0) IN (0, 2)
            WHERE {_MAIN_VISIBLE_SLABS_COND}
            GROUP BY s.id, s.name, s.price
            ORDER BY s.id
            """
        ).fetchall()
        spon_rows = con.execute("SELECT * FROM sponsorships ORDER BY amount DESC, id DESC").fetchall()
        exp_rows = con.execute(
            """
            SELECT category,
                   COUNT(*) AS bills,
                   COALESCE(SUM(CASE WHEN payment_status = 'Paid' THEN amount ELSE 0 END), 0) AS paid_amt,
                   COALESCE(SUM(CASE WHEN payment_status != 'Paid' THEN amount ELSE 0 END), 0) AS pend_amt,
                   COALESCE(SUM(amount), 0) AS tot_amt
            FROM expenses
            GROUP BY category
            ORDER BY tot_amt DESC
            """
        ).fetchall()
        inv_pend = con.execute(
            "SELECT COUNT(*) AS cnt, COALESCE(SUM(total_amount), 0) AS amt FROM invoices WHERE invoice_status = 'Pending'"
        ).fetchone()
        patan_summary = _fetch_patan_summary(con)

    budgets = _load_expense_budgets()
    exp_list = []
    for row in exp_rows:
        d = dict(row)
        b = int(budgets.get(d["category"], 0) or 0)
        d["budget"] = b
        d["variance"] = (b - int(d["tot_amt"] or 0)) if b > 0 else 0
        exp_list.append(d)

    reg_paid = int(reg_tot["reg_paid"] or 0)
    reg_pending = int(reg_tot["reg_pending"] or 0)
    spon_received = sum(int(s["amount"] or 0) for s in spon_rows if s["payment_status"] == "Received")
    spon_pledged = sum(int(s["amount"] or 0) for s in spon_rows if s["payment_status"] != "Received")
    exp_paid = sum(int(e["paid_amt"] or 0) for e in exp_list)
    exp_pending = sum(int(e["pend_amt"] or 0) for e in exp_list)
    exp_total = exp_paid + exp_pending

    cash_received = reg_paid + spon_received
    cash_in_hand = cash_received - exp_paid
    net_current = cash_received - exp_total
    projected_income = cash_received + reg_pending + spon_pledged
    projected_net = projected_income - exp_total

    return {
        "reg_tot": dict(reg_tot),
        "slabs": [dict(s) for s in slab_rows],
        "sponsors": [dict(s) for s in spon_rows],
        "expense_cats": exp_list,
        "reg_paid": reg_paid,
        "reg_pending": reg_pending,
        "spon_received": spon_received,
        "spon_pledged": spon_pledged,
        "exp_paid": exp_paid,
        "exp_pending": exp_pending,
        "exp_total": exp_total,
        "cash_received": cash_received,
        "cash_in_hand": cash_in_hand,
        "net_current": net_current,
        "projected_income": projected_income,
        "projected_net": projected_net,
        "pending_invoices_count": int(inv_pend["cnt"] or 0) if inv_pend else 0,
        "pending_invoices_amount": int(inv_pend["amt"] or 0) if inv_pend else 0,
        "patan_summary": patan_summary,
    }


@bp.get("/financial-report")
@login_required
@role_required("admin", "finance")
def financial_report():
    pnl = _fetch_financial_pnl()
    return render_template("financial_report.html", generated_at=format_ist_display(now_ist_iso()), **pnl)


@bp.get("/financial-report.pdf")
@login_required
@role_required("admin", "finance")
def export_financial_pdf():
    pnl = _fetch_financial_pnl()
    rows: list[list[Any]] = []
    for s in pnl["slabs"]:
        rows.append([
            "Income · Registrations",
            s["name"],
            f"{int(s['paid_cnt'] or 0)} Paid / {int(s['pend_cnt'] or 0)} Pend",
            f"₹{int(s['paid_amt'] or 0):,}",
            f"₹{int(s['pend_amt'] or 0):,}",
            f"₹{int(s['paid_amt'] or 0) + int(s['pend_amt'] or 0):,}",
            "Paid" if int(s["pend_cnt"] or 0) == 0 else "Pending",
        ])
    rows.append([
        "Income · Sponsorships",
        f"{len(pnl['sponsors'])} Sponsor Deal(s)",
        "Confirmed + Pledged",
        f"₹{pnl['spon_received']:,}",
        f"₹{pnl['spon_pledged']:,}",
        f"₹{pnl['spon_received'] + pnl['spon_pledged']:,}",
        "Received" if pnl["spon_pledged"] == 0 else "Pending",
    ])
    for ec in pnl["expense_cats"]:
        rows.append([
            "Expense Category",
            ec["category"],
            f"{int(ec['bills'] or 0)} Bill(s)",
            f"-₹{int(ec['paid_amt'] or 0):,}",
            f"-₹{int(ec['pend_amt'] or 0):,}",
            f"-₹{int(ec['tot_amt'] or 0):,}",
            "Over Budget" if (ec["budget"] and int(ec["tot_amt"] or 0) > ec["budget"]) else ("Paid" if int(ec["pend_amt"] or 0) == 0 else "Pending"),
        ])

    net_tag = "Surplus" if pnl["projected_net"] >= 0 else "Deficit"
    pdf_buf = render_colorful_report_pdf(
        title="Audited Conference P&L & Net Balance Sheet",
        subtitle="Verified Income, Sponsorships, Category Spending & Projected Event Net",
        kpi_cards=[
            ("Actual Funds Received", f"₹{pnl['cash_received']:,}", "#4f46e5"),
            ("Cash In Hand", f"₹{pnl['cash_in_hand']:,}", "#10b981"),
            ("Total Expenses", f"₹{pnl['exp_total']:,}", "#ef4444"),
            ("Projected Final Net", f"₹{pnl['projected_net']:,}", "#0ea5e9" if pnl["projected_net"] >= 0 else "#ef4444"),
        ],
        headers=["Section", "Line Item / Category", "Volume", "Settled / Paid", "Pending / Due", "Projected Total", "Health"],
        rows=rows,
        totals_row=["NET BALANCE", "Current Cash vs Final Projection", "", f"₹{pnl['cash_in_hand']:,}", f"₹{pnl['reg_pending'] + pnl['spon_pledged']:,}", f"₹{pnl['projected_net']:,}", net_tag],
        col_weights=[1.35, 1.8, 1.25, 1.1, 1.1, 1.15, 0.9],
        pill_cols={6},
    )
    return _send_no_cache_file(pdf_buf, mimetype="application/pdf", download_name="UDAAN-Financial-Balance-Sheet.pdf")


TRAVEL_PRESETS = ("Bus 1 (AC Sleeper)", "Bus 2 (AC Seater)", "Train (Jaisalmer Exp)", "Self-Drive / Own", "Direct Jaisalmer")


@bp.get("/travel")
@login_required
def travel_manifest():
    if str(session.get("role") or "viewer") == "finance":
        abort(403)
    with db_conn() as con:
        rows = con.execute(
            """
            SELECT r.id, r.name, r.partner_name, r.phone, r.home_club, r.zone, r.guest_count,
                   r.payment_status, r.transport, r.boarded, r.boarded_at, r.room, s.name AS slab_name
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            WHERE r.payment_status != 'Rejected'
            ORDER BY CASE WHEN COALESCE(r.transport, '') = '' THEN 1 ELSE 0 END, COALESCE(r.transport, ''), r.boarded DESC, r.id DESC
            """
        ).fetchall()
    items = []
    coaches: dict[str, dict[str, int]] = {}
    boarded_cnt = 0
    assigned_cnt = 0
    total_heads = 0
    for r in rows:
        d = dict(r)
        d["zone_label"] = format_zone_label(d.get("zone"))
        heads = max(1, int(d.get("guest_count") or 1))
        total_heads += heads
        coach = (d.get("transport") or "").strip() or "Unassigned"
        if coach != "Unassigned":
            assigned_cnt += 1
        if int(d.get("boarded") or 0) == 1:
            boarded_cnt += 1
        c_stat = coaches.setdefault(coach, {"passes": 0, "heads": 0, "boarded": 0})
        c_stat["passes"] += 1
        c_stat["heads"] += heads
        if int(d.get("boarded") or 0) == 1:
            c_stat["boarded"] += 1
        items.append(d)
    return render_template(
        "travel.html",
        rows=items,
        coaches=coaches,
        presets=TRAVEL_PRESETS,
        stats={
            "total_passes": len(items),
            "total_heads": total_heads,
            "assigned": assigned_cnt,
            "unassigned": len(items) - assigned_cnt,
            "boarded": boarded_cnt,
        },
    )


@bp.post("/travel/assign")
@login_required
@role_required("admin")
def assign_travel():
    body = request.get_json(silent=True) or {}
    rid = request.form.get("rid", type=int) or int(body.get("rid") or 0)
    transport_val = str(request.form.get("transport") if "transport" in request.form else (body.get("transport") or "")).strip()[:80]
    if not rid:
        return jsonify({"ok": False, "error": "Missing registration ID."}), 400
    with db_conn() as con:
        row = con.execute("SELECT id, name FROM registrations WHERE id = ?", (rid,)).fetchone()
        if not row:
            return jsonify({"ok": False, "error": "Registration not found."}), 404
        con.execute("UPDATE registrations SET transport = ? WHERE id = ?", (transport_val or None, rid))
    record_audit(_actor_name(), "Updated travel coach", f"UDAAN-{rid:04d} · {row['name']}", transport_val or "Cleared")
    publish_event("travel_updated", f"Assigned coach {transport_val or 'cleared'} for {row['name']}", scope="all")
    msg = f"Saved coach '{transport_val or 'Unassigned'}' for {row['name']}."
    if _is_json_request():
        return jsonify({"ok": True, "rid": rid, "transport": transport_val, "message": msg})
    flash(msg, "success")
    return redirect(url_for("main.travel_manifest"))


@bp.post("/travel/board")
@login_required
@role_required("admin")
def toggle_boarded():
    body = request.get_json(silent=True) or {}
    rid = request.form.get("rid", type=int) or int(body.get("rid") or 0)
    if not rid:
        return jsonify({"ok": False, "error": "Missing registration ID."}), 400
    with db_conn() as con:
        row = con.execute("SELECT id, name, boarded FROM registrations WHERE id = ?", (rid,)).fetchone()
        if not row:
            return jsonify({"ok": False, "error": "Registration not found."}), 404
        nxt = 0 if int(row["boarded"] or 0) else 1
        ts = now_ist_iso() if nxt else None
        con.execute("UPDATE registrations SET boarded = ?, boarded_at = ? WHERE id = ?", (nxt, ts, rid))
    record_audit(_actor_name(), "Updated travel boarding", f"UDAAN-{rid:04d} · {row['name']}", "Boarded" if nxt else "Waiting")
    publish_event("travel_updated", f"{row['name']} marked {'Boarded' if nxt else 'Waiting'}", scope="all")
    msg = f"{row['name']} marked {'Boarded' if nxt else 'Waiting'}."
    if _is_json_request():
        return jsonify({"ok": True, "rid": rid, "boarded": nxt, "message": msg})
    flash(msg, "success")
    return redirect(url_for("main.travel_manifest"))


@bp.get("/travel.pdf")
@login_required
@role_required("admin", "viewer")
def export_travel_pdf():
    with db_conn() as con:
        rows = con.execute(
            """
            SELECT r.id, r.name, r.partner_name, r.phone, r.home_club, r.zone, r.guest_count,
                   r.payment_status, r.transport, r.boarded, s.name AS slab_name
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            WHERE r.payment_status = 'Paid'
            ORDER BY CASE WHEN COALESCE(r.transport, '') = '' THEN 1 ELSE 0 END, COALESCE(r.transport, ''), r.id
            """
        ).fetchall()
    assigned = sum(1 for r in rows if (r["transport"] or "").strip())
    boarded = sum(1 for r in rows if int(r["boarded"] or 0) == 1)
    total_heads = sum(max(1, int(r["guest_count"] or 1)) for r in rows)
    table_rows = [
        [
            r["transport"] or "Unassigned",
            f"UDAAN-{int(r['id']):04d}",
            r["name"] + (f" & {r['partner_name']}" if r["partner_name"] else ""),
            str(int(r["guest_count"] or 1)),
            r["phone"] or "—",
            r["home_club"] or "Club TBD",
            format_zone_label(r["zone"]),
            "Boarded" if int(r["boarded"] or 0) == 1 else "Waiting",
        ]
        for r in rows
    ]
    pdf_buf = render_colorful_report_pdf(
        title="Patan -> Jaisalmer Travel & Coach Manifest",
        subtitle="Bus / Train Allocation & Departure Boarding Roll Call",
        kpi_cards=[
            ("Active Passes", str(len(rows)), "#4f46e5"),
            ("Total Travellers", str(total_heads), "#0ea5e9"),
            ("Coaches Assigned", f"{assigned} / {len(rows)}", "#8b5cf6"),
            ("Boarded Count", f"{boarded} / {len(rows)}", "#10b981"),
        ],
        headers=["Coach / Mode", "Pass ID", "Delegate & Partner", "Guests", "Phone", "Home Club", "Zone", "Boarding"],
        rows=table_rows,
        totals_row=["TOTAL", f"{len(rows)} Passes", f"{assigned} Assigned", str(total_heads), "", "", "", f"{boarded} Boarded"],
        col_weights=[1.5, 1.0, 2.0, 0.7, 1.1, 1.4, 0.9, 1.0],
        pill_cols={6, 7},
    )
    return _send_no_cache_file(pdf_buf, mimetype="application/pdf", download_name="UDAAN-Travel-Manifest.pdf")


_XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _build_registrations_excel_sheets(
    section: str = "main",
    *,
    single_tab: str = "Single Passes",
    couple_tab: str = "Couple Passes",
    summary_prefix: str = "",
) -> dict[str, Any]:
    ctx = _load_export_context(section)
    has_filters = ctx["has_filters"]
    summary_data = ctx["summary_data"]
    single_src = ctx["single_rows"]
    couple_src = ctx["couple_rows"]

    def _part_totals(part_rows: list[Any], *, default_guests: int = 1) -> tuple[int, int, int]:
        act = [r for r in part_rows if r["payment_status"] != "Rejected"]
        p_amt = sum(int(r["amount"] or 0) for r in act if r["payment_status"] == "Paid")
        t_amt = sum(int(r["amount"] or 0) for r in act)
        g_cnt = sum(max(default_guests, int(r["guest_count"] or default_guests)) for r in act)
        return p_amt, t_amt, g_cnt

    s_paid_amt, s_tot_amt, s_guests = _part_totals(single_src, default_guests=1)
    c_paid_amt, c_tot_amt, c_guests = _part_totals(couple_src, default_guests=2)

    single_excel_rows = []
    for idx_r, r in enumerate(single_src, start=1):
        d_r = dict(r)
        amt_val = int(d_r["amount"] if d_r["amount"] is not None else (d_r["slab_price"] or 0))
        single_excel_rows.append([
            idx_r,
            d_r["name"],
            d_r["slab"],
            f"₹{amt_val:,}",
            d_r["room"] or "",
            "Checked In" if int(d_r["checked_in"] or 0) == 1 else "",
            d_r["payment_status"],
            format_zone_label(d_r["zone"]),
            format_food_label(d_r["food"]),
            clean_contact_value(d_r["phone"], maxlen=30),
            clean_contact_value(d_r["email"], maxlen=160),
            d_r["home_club"] or "",
            d_r.get("payment_method") or "UPI",
            d_r["ocr_reference"] or "",
            d_r["transport"] or "",
            format_ist_display(d_r["created_at"]),
        ])

    couple_excel_rows = []
    for idx_r, r in enumerate(couple_src, start=1):
        d_r = dict(r)
        amt_val = int(d_r["amount"] if d_r["amount"] is not None else (d_r["slab_price"] or 0))
        couple_excel_rows.append([
            idx_r,
            d_r["name"],
            d_r["partner_name"] or "",
            d_r["slab"],
            max(2, int(d_r["guest_count"] or 2)),
            f"₹{amt_val:,}",
            d_r["room"] or "",
            "Checked In" if int(d_r["checked_in"] or 0) == 1 else "",
            d_r["payment_status"],
            format_zone_label(d_r["zone"]),
            format_food_label(d_r["food"]),
            format_food_label(d_r["partner_food"]) if d_r["partner_food"] else "",
            clean_contact_value(d_r["phone"], maxlen=30),
            clean_contact_value(d_r["email"], maxlen=160),
            d_r["home_club"] or "",
            d_r.get("payment_method") or "UPI",
            d_r["ocr_reference"] or "",
            d_r["transport"] or "",
            format_ist_display(d_r["created_at"]),
        ])

    single_sheet = {
        "name": single_tab,
        "title": f"{'Patan Contingent · ' if section == 'patan' else ''}Single Passes Register",
        "subtitle": f"Part 1 (Single)  ·  {len(single_src)} Passes  ·  {s_guests} Guests  ·  Total: ₹{s_tot_amt:,}",
        "headers": [
            "No.", "Delegate Name", "Slab Name", "Price (INR)", "Room No.", "Entry Tick",
            "Payment", "Zone", "Food", "Phone", "Email", "Home Club", "Mode", "UTR Ref", "Travel", "Created IST",
        ],
        "rows": single_excel_rows,
        "totals_row": [
            "", f"TOTAL SINGLE ({len(single_src)} Passes / {s_guests} Guests)", "",
            f"₹{s_tot_amt:,}", "", "", f"Paid: ₹{s_paid_amt:,}", "", "", "", "", "", "", "", "", "",
        ],
        "pill_cols": {2, 5, 6, 7, 8},
        "bold_cols": {1},
    }

    couple_sheet = {
        "name": couple_tab,
        "title": f"{'Patan Contingent · ' if section == 'patan' else ''}Couple Passes Register",
        "subtitle": f"Part 2 (Couple)  ·  {len(couple_src)} Couples  ·  {c_guests} Guests  ·  Total: ₹{c_tot_amt:,}",
        "headers": [
            "No.", "Partner 1 (Delegate)", "Partner 2", "Slab Name", "Guests", "Price (INR)", "Room No.", "Entry Tick",
            "Payment", "Zone", "Food", "Partner Food", "Phone", "Email", "Home Club", "Mode", "UTR Ref", "Travel", "Created IST",
        ],
        "rows": couple_excel_rows,
        "totals_row": [
            "", f"TOTAL COUPLES ({len(couple_src)} Couples)", "", "", c_guests,
            f"₹{c_tot_amt:,}", "", "", f"Paid: ₹{c_paid_amt:,}", "", "", "", "", "", "", "", "", "", "",
        ],
        "pill_cols": {3, 7, 8, 9, 10, 11},
        "bold_cols": {1, 2},
    }

    slab_sec = summary_data["slab_section"]
    zone_sec = summary_data["zone_section"]
    slab_sheet = {
        "name": f"{summary_prefix}Slab Summary".strip(),
        "title": slab_sec["heading"],
        "subtitle": slab_sec["subheading"],
        "headers": slab_sec["headers"],
        "rows": slab_sec["rows"],
        "totals_row": slab_sec["totals_row"],
        "pill_cols": {0, 4},
    }
    zone_sheet = {
        "name": f"{summary_prefix}Zone Summary".strip(),
        "title": zone_sec["heading"],
        "subtitle": zone_sec["subheading"],
        "headers": zone_sec["headers"],
        "rows": zone_sec["rows"],
        "totals_row": zone_sec["totals_row"],
        "pill_cols": {0, 5},
    }
    return {
        "single_sheet": single_sheet,
        "couple_sheet": couple_sheet,
        "slab_sheet": slab_sheet,
        "zone_sheet": zone_sheet,
        "has_filters": has_filters,
    }


def _build_expenses_excel_sheets() -> list[dict[str, Any]]:
    with db_conn() as con:
        rows = con.execute("SELECT * FROM expenses ORDER BY expense_date DESC, id DESC").fetchall()
    paid_rows = [r for r in rows if r["payment_status"] == "Paid"]
    pend_rows = [r for r in rows if r["payment_status"] != "Paid"]
    paid_amt = sum(int(r["amount"] or 0) for r in paid_rows)
    pend_amt = sum(int(r["amount"] or 0) for r in pend_rows)
    tot_amt = paid_amt + pend_amt

    cat_agg: dict[str, dict[str, int]] = {}
    for r in rows:
        cat = str(r["category"] or "Miscellaneous").strip() or "Miscellaneous"
        entry = cat_agg.setdefault(cat, {"bills": 0, "paid": 0, "pend": 0})
        entry["bills"] += 1
        amt = int(r["amount"] or 0)
        if r["payment_status"] == "Paid":
            entry["paid"] += amt
        else:
            entry["pend"] += amt

    ordered_cats = sorted(cat_agg.keys(), key=lambda c: (-(cat_agg[c]["paid"] + cat_agg[c]["pend"]), c.lower()))
    cat_rows = [
        [c, cat_agg[c]["bills"], cat_agg[c]["paid"], cat_agg[c]["pend"], cat_agg[c]["paid"] + cat_agg[c]["pend"]]
        for c in ordered_cats
    ]
    bill_rows = [
        [
            idx_b,
            r["title"],
            r["category"],
            r["vendor"] or "",
            r["payment_method"] or "",
            r["expense_date"] or "",
            r["payment_status"],
            int(r["amount"] or 0),
            r["notes"] or "",
        ]
        for idx_b, r in enumerate(rows, start=1)
    ]
    return [
        {
            "name": "Expense Categories",
            "title": "Expense Category Summary",
            "subtitle": f"{len(ordered_cats)} Categories  ·  Total: ₹{tot_amt:,}",
            "headers": ["Category", "Bills", "Paid (INR)", "Pending (INR)", "Total Spent (INR)"],
            "rows": cat_rows,
            "totals_row": ["TOTAL", len(rows), paid_amt, pend_amt, tot_amt],
            "pill_cols": {0},
        },
        {
            "name": "Expenses",
            "title": "Expense Bills Register",
            "subtitle": f"{len(paid_rows)} Paid  ·  {len(pend_rows)} Pending",
            "headers": ["No.", "Expense Title", "Category", "Vendor", "Mode", "Date", "Status", "Amount (INR)", "Notes"],
            "rows": bill_rows,
            "totals_row": ["", f"TOTAL ({len(rows)} Bills)", "", "", "", "", f"{len(paid_rows)} Paid", tot_amt, ""],
            "pill_cols": {2, 6},
            "bold_cols": {1},
        },
    ]


def _build_sponsorships_excel_sheets() -> list[dict[str, Any]]:
    with db_conn() as con:
        rows = con.execute("SELECT * FROM sponsorships ORDER BY received_date DESC, id DESC").fetchall()
    rec_amt = sum(int(r["amount"] or 0) for r in rows if r["payment_status"] == "Received")
    plg_amt = sum(int(r["amount"] or 0) for r in rows if r["payment_status"] != "Received")
    tot_amt = rec_amt + plg_amt

    tier_map: dict[str, dict[str, int]] = {}
    for r in rows:
        t = str(r["tier"] or "Other").strip() or "Other"
        entry = tier_map.setdefault(t, {"cnt": 0, "rec": 0, "plg": 0})
        entry["cnt"] += 1
        amt = int(r["amount"] or 0)
        if r["payment_status"] == "Received":
            entry["rec"] += amt
        else:
            entry["plg"] += amt

    tier_rows = [
        [t, d["cnt"], d["rec"], d["plg"], d["rec"] + d["plg"]]
        for t, d in sorted(tier_map.items(), key=lambda kv: -(kv[1]["rec"] + kv[1]["plg"]))
    ]
    spon_rows = [
        [
            idx_s,
            r["sponsor_name"],
            r["tier"],
            r["contact_person"] or "",
            clean_contact_value(r["phone"], maxlen=30),
            r["payment_status"],
            r["payment_method"] or "",
            r["utr_reference"] or "",
            r["received_date"] or "",
            int(r["amount"] or 0),
            r["notes"] or "",
        ]
        for idx_s, r in enumerate(rows, start=1)
    ]
    return [
        {
            "name": "Sponsorships",
            "title": "Sponsorships & Funds Register",
            "subtitle": f"{len(rows)} Sponsors  ·  Received: ₹{rec_amt:,}  ·  Pledged: ₹{plg_amt:,}",
            "headers": ["No.", "Sponsor Name", "Tier", "Contact Person", "Phone", "Status", "Mode", "UTR Ref", "Date", "Amount (INR)", "Notes"],
            "rows": spon_rows,
            "totals_row": ["", f"TOTAL ({len(rows)} Sponsors)", "", "", "", f"Rec: ₹{rec_amt:,}", "", "", "", tot_amt, ""],
            "pill_cols": {5},
            "bold_cols": {1},
        },
        {
            "name": "Sponsor Tiers",
            "title": "Sponsorship Tier Summary",
            "subtitle": f"Total Committed: ₹{tot_amt:,}",
            "headers": ["Tier", "Sponsors", "Received (INR)", "Pledged (INR)", "Total Committed (INR)"],
            "rows": tier_rows,
            "totals_row": ["TOTAL", len(rows), rec_amt, plg_amt, tot_amt],
            "bold_cols": {0},
        },
    ]


def _build_invoices_excel_sheet() -> dict[str, Any]:
    with db_conn() as con:
        rows = con.execute("SELECT * FROM invoices ORDER BY id DESC").fetchall()
    paid_rows = [r for r in rows if r["invoice_status"] == "Paid"]
    pend_rows = [r for r in rows if r["invoice_status"] != "Paid"]
    paid_amt = sum(int(r["total_amount"] or 0) for r in paid_rows)
    pend_amt = sum(int(r["total_amount"] or 0) for r in pend_rows)
    inv_rows = [
        [
            idx_i,
            r["invoice_no"],
            r["delegate_name"],
            clean_contact_value(r["phone"], maxlen=30),
            clean_contact_value(r["email"], maxlen=160),
            r["slab_label"],
            max(1, int(r["entry_count"] or 1)),
            format_zone_label(r["zone"] or "Zone 3"),
            r["food"] or "Regular",
            int(r["total_amount"] or 0),
            r["invoice_status"],
            r["payment_method"] or "UPI",
            r["utr_ref"] or "",
            clean_contact_value(r["emailed_to"], maxlen=160),
            format_ist_display(r["emailed_at"]) if r["emailed_at"] else "",
            format_ist_display(r["created_at"]),
        ]
        for idx_i, r in enumerate(rows, start=1)
    ]
    return {
        "name": "Invoices",
        "title": "Invoice Desk Ledger",
        "subtitle": f"{len(paid_rows)} Paid (₹{paid_amt:,})  ·  {len(pend_rows)} Pending (₹{pend_amt:,})",
        "headers": [
            "No.", "Invoice No.", "Delegate Name", "Phone", "Email", "Slab", "Entries",
            "Zone", "Food", "Amount (INR)", "Status", "Mode", "UTR Ref", "Emailed To", "Emailed At", "Created IST",
        ],
        "rows": inv_rows,
        "totals_row": [
            "", f"TOTAL ({len(rows)})", "", "", "", "", "", "", "", paid_amt + pend_amt,
            f"{len(paid_rows)} Paid", "", "", "", "", "",
        ],
        "pill_cols": {5, 7, 8, 10},
        "bold_cols": {2},
    }


def _build_rooms_excel_sheet() -> dict[str, Any]:
    with db_conn() as con:
        rows = con.execute(
            """
            SELECT r.id, r.name, r.partner_name, r.phone, r.home_club, r.zone, r.food, r.partner_food,
                   r.guest_count, r.payment_status, r.room, r.checked_in, s.name AS slab_name
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            WHERE r.payment_status = 'Paid'
            ORDER BY CASE WHEN COALESCE(r.room, '') = '' THEN 1 ELSE 0 END, COALESCE(r.room, ''), r.id
            """
        ).fetchall()
    assigned = sum(1 for r in rows if (r["room"] or "").strip())
    total_heads = sum(max(1, int(r["guest_count"] or 1)) for r in rows)
    room_rows = [
        [
            idx_rm,
            r["room"] or "Unassigned",
            r["name"],
            r["partner_name"] or "",
            max(1, int(r["guest_count"] or 1)),
            clean_contact_value(r["phone"], maxlen=30),
            r["home_club"] or "",
            r["slab_name"],
            format_zone_label(r["zone"]),
            format_food_label(r["food"]) + (f" + {r['partner_food']}" if r["partner_food"] else ""),
            r["payment_status"],
            "Checked In" if int(r["checked_in"] or 0) == 1 else "Waiting",
        ]
        for idx_rm, r in enumerate(rows, start=1)
    ]
    return {
        "name": "Hotel Rooms",
        "title": "SKK The Fern Jaisal · Hotel Room Allotment",
        "subtitle": f"{assigned}/{len(rows)} Assigned  ·  {total_heads} Total Guests",
        "headers": ["No.", "Room No.", "Primary Delegate", "Partner", "Guests", "Phone", "Home Club", "Slab", "Zone", "Food", "Payment", "Check-In"],
        "rows": room_rows,
        "totals_row": ["", f"{assigned} Assigned", f"TOTAL ({len(rows)} Passes)", "", total_heads, "", "", "", "", "", "", ""],
        "pill_cols": {8, 9, 10, 11},
        "bold_cols": {1, 2},
    }


def _build_travel_excel_sheet() -> dict[str, Any]:
    with db_conn() as con:
        rows = con.execute(
            """
            SELECT r.id, r.name, r.partner_name, r.phone, r.home_club, r.zone, r.guest_count,
                   r.payment_status, r.transport, r.boarded, s.name AS slab_name
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            WHERE r.payment_status = 'Paid'
            ORDER BY CASE WHEN COALESCE(r.transport, '') = '' THEN 1 ELSE 0 END, COALESCE(r.transport, ''), r.id
            """
        ).fetchall()
    assigned = sum(1 for r in rows if (r["transport"] or "").strip())
    boarded = sum(1 for r in rows if int(r["boarded"] or 0) == 1)
    total_heads = sum(max(1, int(r["guest_count"] or 1)) for r in rows)
    tr_rows = [
        [
            idx_t,
            r["transport"] or "Unassigned",
            r["name"] + (f" & {r['partner_name']}" if r["partner_name"] else ""),
            max(1, int(r["guest_count"] or 1)),
            clean_contact_value(r["phone"], maxlen=30),
            r["home_club"] or "",
            r["slab_name"],
            format_zone_label(r["zone"]),
            r["payment_status"],
            "Boarded" if int(r["boarded"] or 0) == 1 else "Waiting",
        ]
        for idx_t, r in enumerate(rows, start=1)
    ]
    return {
        "name": "Travel Manifest",
        "title": "Patan -> Jaisalmer Travel & Coach Manifest",
        "subtitle": f"{assigned}/{len(rows)} Coaches Assigned  ·  {boarded} Boarded",
        "headers": ["No.", "Coach / Mode", "Delegate & Partner", "Guests", "Phone", "Home Club", "Slab", "Zone", "Payment", "Boarding"],
        "rows": tr_rows,
        "totals_row": ["", f"{assigned} Assigned", f"TOTAL ({len(rows)} Passes)", total_heads, "", "", "", "", "", f"{boarded} Boarded"],
        "pill_cols": {7, 8, 9},
        "bold_cols": {1, 2},
    }


def _build_catering_excel_sheet() -> dict[str, Any]:
    with db_conn() as con:
        rows = con.execute(
            """
            SELECT r.*, s.name AS slab_name
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            WHERE r.payment_status = 'Paid'
            ORDER BY r.id DESC
            """
        ).fetchall()
    breakdowns = build_group_breakdowns(rows)
    food_cols = [f["label"] for f in breakdowns["foods"]] or ["Regular", "Jain"]
    matrix_lookup = {m["label"]: m.get("cells", {}) for m in breakdowns["matrix"]}
    matrix_rows: list[list[Any]] = []
    tot_all = 0
    food_totals = [0] * len(food_cols)
    for z in breakdowns["zones"]:
        z_lbl = z["label"]
        f_cells = matrix_lookup.get(z_lbl, {})
        row_vals: list[Any] = [z_lbl, z["total"]]
        for f_i, f_lbl in enumerate(food_cols):
            cell_obj = f_cells.get(f_lbl, {})
            cnt = int(cell_obj.get("total", 0) or 0) if isinstance(cell_obj, dict) else int(cell_obj or 0)
            row_vals.append(cnt)
            food_totals[f_i] += cnt
        matrix_rows.append(row_vals)
        tot_all += z["total"]

    return {
        "name": "Catering Sheet",
        "title": "Hotel Catering & Kitchen Plate Matrix (Paid Guests Only)",
        "subtitle": f"Verified Paid Plates: {tot_all}  ·  {len(breakdowns['zones'])} Zone(s)",
        "headers": ["Zone", "Paid Plates", *food_cols],
        "rows": matrix_rows,
        "totals_row": ["TOTAL", tot_all, *food_totals],
        "pill_cols": {0},
    }


def _build_financial_excel_sheets() -> list[dict[str, Any]]:
    pnl = _fetch_financial_pnl()
    summary_rows = [
        ["Registrations Paid Revenue", pnl["reg_paid"]],
        ["Registrations Pending Dues", pnl["reg_pending"]],
        ["Sponsorships Received", pnl["spon_received"]],
        ["Sponsorships Pledged", pnl["spon_pledged"]],
        ["Total Cash Received (Actual Inflow)", pnl["cash_received"]],
        ["Total Expenses Paid", -pnl["exp_paid"]],
        ["Total Expenses Pending", -pnl["exp_pending"]],
        ["Total Conference Expenses", -pnl["exp_total"]],
        ["Current Cash In Hand (Received - Paid Exp)", pnl["cash_in_hand"]],
        ["Projected Final Net Balance", pnl["projected_net"]],
    ]
    line_rows: list[list[Any]] = []
    for s in pnl["slabs"]:
        p_amt = int(s["paid_amt"] or 0)
        u_amt = int(s["pend_amt"] or 0)
        line_rows.append([
            "Income · Registrations",
            s["name"],
            f"{int(s['paid_cnt'] or 0)} Paid / {int(s['pend_cnt'] or 0)} Pend",
            p_amt,
            u_amt,
            p_amt + u_amt,
            "Paid" if int(s["pend_cnt"] or 0) == 0 else "Pending",
        ])
    line_rows.append([
        "Income · Sponsorships",
        f"{len(pnl['sponsors'])} Sponsor Deal(s)",
        "Confirmed + Pledged",
        pnl["spon_received"],
        pnl["spon_pledged"],
        pnl["spon_received"] + pnl["spon_pledged"],
        "Received" if pnl["spon_pledged"] == 0 else "Pending",
    ])
    for ec in pnl["expense_cats"]:
        line_rows.append([
            "Expense Category",
            ec["category"],
            f"{int(ec['bills'] or 0)} Bill(s)",
            -int(ec["paid_amt"] or 0),
            -int(ec["pend_amt"] or 0),
            -int(ec["tot_amt"] or 0),
            "Over Budget" if (ec["budget"] and int(ec["tot_amt"] or 0) > ec["budget"]) else ("Paid" if int(ec["pend_amt"] or 0) == 0 else "Pending"),
        ])

    return [
        {
            "name": "P&L Balance Sheet",
            "title": "Conference Net P&L & Cash Position",
            "subtitle": f"Cash In Hand: ₹{pnl['cash_in_hand']:,}  ·  Projected Net: ₹{pnl['projected_net']:,}",
            "headers": ["Line Item", "Paid / Settled (INR)", "Pending (INR)", "Projected Total (INR)", "Health", "Section", "Volume"],
            "rows": [
                [r[1], r[3], r[4], r[5], r[6], r[0], r[2]] for r in line_rows
            ],
            "totals_row": [
                "NET BALANCE",
                pnl["cash_in_hand"],
                pnl["reg_pending"] + pnl["spon_pledged"] - pnl["exp_pending"],
                pnl["projected_net"],
                "Surplus" if pnl["projected_net"] >= 0 else "Deficit",
                "All Accounts",
                "",
            ],
            "pill_cols": {4},
            "bold_cols": {0},
        },
        {
            "name": "Cash Snapshot",
            "title": "Executive Financial Snapshot",
            "subtitle": "Headline Income, Expenses & Cash Surplus",
            "headers": ["Metric", "Amount (INR)"],
            "rows": summary_rows,
            "bold_cols": {0},
        },
    ]


@bp.get("/reports.xlsx")
@login_required
@role_required("admin", "finance", "viewer")
def export_registrations_xlsx():
    section = request.args.get("section", "main").strip().lower()
    if section == "patan":
        return export_patan_xlsx()
    bundle = _build_registrations_excel_sheets("main")
    buf = render_excel_workbook([bundle["single_sheet"], bundle["couple_sheet"], bundle["slab_sheet"], bundle["zone_sheet"]])
    fname = "UDAAN-Registrations-Filtered.xlsx" if bundle["has_filters"] else "UDAAN-Registrations.xlsx"
    return _send_no_cache_file(buf, mimetype=_XLSX_MIME, download_name=fname)


@bp.get("/reports/summary.xlsx")
@login_required
@role_required("admin", "finance", "viewer")
def export_summary_xlsx():
    section = request.args.get("section", "main").strip().lower()
    if section not in {"main", "patan"}:
        section = "main"
    bundle = _build_registrations_excel_sheets(section)
    buf = render_excel_workbook([bundle["slab_sheet"], bundle["zone_sheet"]])
    fname = "UDAAN-Patan-Summary.xlsx" if section == "patan" else "UDAAN-Slab-Zone-Summary.xlsx"
    return _send_no_cache_file(buf, mimetype=_XLSX_MIME, download_name=fname)


@bp.get("/patan.xlsx")
@login_required
@role_required("admin", "finance", "viewer")
def export_patan_xlsx():
    bundle = _build_registrations_excel_sheets("patan", single_tab="Patan Single", couple_tab="Patan Couple", summary_prefix="Patan ")
    buf = render_excel_workbook([bundle["single_sheet"], bundle["couple_sheet"], bundle["slab_sheet"], bundle["zone_sheet"]])
    fname = "UDAAN-Patan-Filtered.xlsx" if bundle["has_filters"] else "UDAAN-Patan-Section.xlsx"
    return _send_no_cache_file(buf, mimetype=_XLSX_MIME, download_name=fname)


@bp.get("/expenses.xlsx")
@login_required
@role_required("admin", "finance", "viewer")
def export_expenses_xlsx():
    buf = render_excel_workbook(_build_expenses_excel_sheets())
    return _send_no_cache_file(buf, mimetype=_XLSX_MIME, download_name="UDAAN-Expenses.xlsx")


@bp.get("/sponsorships.xlsx")
@login_required
@role_required("admin", "finance", "viewer")
def export_sponsorships_xlsx():
    buf = render_excel_workbook(_build_sponsorships_excel_sheets())
    return _send_no_cache_file(buf, mimetype=_XLSX_MIME, download_name="UDAAN-Sponsorships.xlsx")


@bp.get("/invoices/export.xlsx")
@login_required
@role_required("admin")
def export_invoices_xlsx():
    buf = render_excel_workbook([_build_invoices_excel_sheet()])
    return _send_no_cache_file(buf, mimetype=_XLSX_MIME, download_name="UDAAN-Invoices.xlsx")


@bp.get("/rooms.xlsx")
@login_required
@role_required("admin", "viewer")
def export_rooms_xlsx():
    buf = render_excel_workbook([_build_rooms_excel_sheet()])
    return _send_no_cache_file(buf, mimetype=_XLSX_MIME, download_name="UDAAN-Hotel-Rooms.xlsx")


@bp.get("/travel.xlsx")
@login_required
@role_required("admin", "viewer")
def export_travel_xlsx():
    buf = render_excel_workbook([_build_travel_excel_sheet()])
    return _send_no_cache_file(buf, mimetype=_XLSX_MIME, download_name="UDAAN-Travel-Manifest.xlsx")


@bp.get("/catering-sheet.xlsx")
@login_required
@role_required("admin", "finance", "viewer")
def export_catering_xlsx():
    buf = render_excel_workbook([_build_catering_excel_sheet()])
    return _send_no_cache_file(buf, mimetype=_XLSX_MIME, download_name="UDAAN-Catering-Sheet.xlsx")


@bp.get("/financial-report.xlsx")
@login_required
@role_required("admin", "finance")
def export_financial_xlsx():
    buf = render_excel_workbook(_build_financial_excel_sheets())
    return _send_no_cache_file(buf, mimetype=_XLSX_MIME, download_name="UDAAN-Financial-PnL.xlsx")


@bp.get("/export/all.xlsx")
@login_required
@role_required("admin", "finance", "viewer")
def export_all_excel():
    """Master multi-sheet Excel workbook covering all permitted UDAAN HUB modules in one file."""
    role = str(session.get("role") or "viewer").strip().lower()
    main_bundle = _build_registrations_excel_sheets("main")
    patan_bundle = _build_registrations_excel_sheets("patan", single_tab="Patan Single", couple_tab="Patan Couple", summary_prefix="Patan ")

    sheets: list[dict[str, Any]] = [
        main_bundle["slab_sheet"],
        main_bundle["zone_sheet"],
        main_bundle["single_sheet"],
        main_bundle["couple_sheet"],
        patan_bundle["single_sheet"],
        patan_bundle["couple_sheet"],
        _build_catering_excel_sheet(),
    ]
    if role in {"admin", "viewer"}:
        sheets.append(_build_rooms_excel_sheet())
        sheets.append(_build_travel_excel_sheet())
    sheets.extend(_build_expenses_excel_sheets())
    sheets.extend(_build_sponsorships_excel_sheets())
    if role == "admin":
        sheets.append(_build_invoices_excel_sheet())
    if role in {"admin", "finance"}:
        sheets.extend(_build_financial_excel_sheets())

    buf = render_excel_workbook(sheets)
    return _send_no_cache_file(buf, mimetype=_XLSX_MIME, download_name="UDAAN-HUB-Master-Excel.xlsx")


# =========================================================================
# Dedicated PDF & Excel Export Center (/exports & Zone / Slab / Matrix / Desk)
# =========================================================================


def _excel_pass_rows(rows_list: list[Any], *, couple_cols: bool = False) -> list[list[Any]]:
    out: list[list[Any]] = []
    for idx_r, r in enumerate(rows_list, start=1):
        d_r = dict(r)
        amt_val = int(d_r["amount"] if d_r["amount"] is not None else (d_r["slab_price"] or 0))
        if couple_cols:
            out.append([
                idx_r,
                d_r["name"],
                d_r["partner_name"] or "",
                "Couple" if _is_couple_registration(r) else "Single",
                d_r["slab"],
                max(1, int(d_r["guest_count"] or 1)),
                f"₹{amt_val:,}",
                d_r["payment_status"],
                format_zone_label(d_r["zone"]),
                format_food_label(d_r["food"]),
                format_food_label(d_r["partner_food"]) if d_r["partner_food"] else "",
                clean_contact_value(d_r["phone"], maxlen=30),
                clean_contact_value(d_r["email"], maxlen=160),
                d_r["home_club"] or "",
                d_r["room"] or "",
                "Checked In" if int(d_r["checked_in"] or 0) == 1 else "",
                d_r["ocr_reference"] or "",
                format_ist_display(d_r["created_at"]),
            ])
        else:
            p2 = str(d_r["partner_name"] or "").strip()
            disp_name = f"{d_r['name']} & {p2}" if p2 else d_r["name"]
            food_lbl = format_food_label(d_r["food"]) + (f" + {format_food_label(d_r['partner_food'])}" if d_r["partner_food"] else "")
            out.append([
                idx_r,
                disp_name,
                "Couple" if _is_couple_registration(r) else "Single",
                d_r["slab"],
                max(1, int(d_r["guest_count"] or 1)),
                f"₹{amt_val:,}",
                d_r["payment_status"],
                format_zone_label(d_r["zone"]),
                food_lbl,
                clean_contact_value(d_r["phone"], maxlen=30),
                clean_contact_value(d_r["email"], maxlen=160),
                d_r["home_club"] or "",
                d_r["room"] or "",
                "Checked In" if int(d_r["checked_in"] or 0) == 1 else "",
                d_r["ocr_reference"] or "",
                format_ist_display(d_r["created_at"]),
            ])
    return out


_GROUPED_EXCEL_HEADERS = [
    "No.", "Delegate Name", "Type", "Slab Name", "Guests", "Price (INR)", "Payment",
    "Zone", "Food", "Phone", "Email", "Home Club", "Room No.", "Entry Tick", "UTR Ref", "Created IST",
]


def _group_excel_totals(label: str, rows_list: list[Any]) -> list[Any]:
    act = [r for r in rows_list if r["payment_status"] != "Rejected"]
    g_cnt = sum(max(1, int(r["guest_count"] or 1)) for r in act)
    p_amt = sum(int(r["amount"] or 0) for r in act if r["payment_status"] == "Paid")
    t_amt = sum(int(r["amount"] or 0) for r in act)
    return [
        "", f"{label} ({len(rows_list)} Passes)", "", "", g_cnt,
        f"₹{t_amt:,}", f"Paid: ₹{p_amt:,}", "", "", "", "", "", "", "", "", "",
    ]


def _build_zone_wise_bundle(ctx: dict[str, Any]) -> dict[str, Any]:
    active_rows = ctx["active_rows"]
    grouped: dict[str, list[Any]] = {}
    for r in active_rows:
        z_lbl = format_zone_label(r["zone"])
        grouped.setdefault(z_lbl, []).append(r)

    ordered_zones = sorted(grouped.keys(), key=_zone_sort_key)
    zone_accents = ("#0ea5e9", "#4f46e5", "#8b5cf6", "#059669", "#d97706")
    pdf_sections: list[dict[str, Any]] = [ctx["summary_data"]["zone_section"]]
    xl_sheets: list[dict[str, Any]] = [{
        "name": "Zone Summary",
        "title": ctx["summary_data"]["zone_section"]["heading"],
        "subtitle": ctx["summary_data"]["zone_section"]["subheading"],
        "headers": ctx["summary_data"]["zone_section"]["headers"],
        "rows": ctx["summary_data"]["zone_section"]["rows"],
        "totals_row": ctx["summary_data"]["zone_section"]["totals_row"],
        "pill_cols": {0, 5},
    }]

    for idx_z, z_lbl in enumerate(ordered_zones):
        z_rows = sorted(grouped[z_lbl], key=lambda r: (str(r["name"] or "").strip().lower(), int(r["id"] or 0)))
        z_guests = sum(max(1, int(r["guest_count"] or 1)) for r in z_rows)
        z_paid = [r for r in z_rows if r["payment_status"] == "Paid"]
        z_pend = [r for r in z_rows if r["payment_status"] == "Pending"]
        z_tot = sum(int(r["amount"] or 0) for r in z_rows)
        z_paid_amt = sum(int(r["amount"] or 0) for r in z_paid)
        pdf_sections.append({
            "heading": f"{z_lbl} — Delegate List",
            "subheading": f"{len(z_rows)} Passes · {z_guests} Guests · Paid: ₹{z_paid_amt:,}",
            "accent": zone_accents[idx_z % len(zone_accents)],
            "start_new_page": True,
            "headers": ["No.", "Delegate Name", "Type", "Slab Name", "Food", "Phone & Club", "Amount", "Status"],
            "rows": [_full_pdf_row_cells(i, r, include_slab=True, include_zone=False, include_type=True) for i, r in enumerate(z_rows, start=1)],
            "totals_row": ["", f"TOTAL {z_lbl} · {len(z_rows)} Passes ({z_guests} Guests)", "", "", "", f"{len(z_paid)} Paid · {len(z_pend)} Pend", f"₹{z_tot:,}", ""],
            "col_weights": [0.40, 2.10, 0.78, 1.15, 0.98, 1.70, 0.88, 0.82],
            "pill_cols": {2, 3, 4, 7},
        })
        xl_sheets.append({
            "name": z_lbl,
            "title": f"{z_lbl} · Delegates",
            "subtitle": f"{len(z_rows)} Passes  ·  {z_guests} Guests  ·  Total: ₹{z_tot:,}",
            "headers": _GROUPED_EXCEL_HEADERS,
            "rows": _excel_pass_rows(z_rows),
            "totals_row": _group_excel_totals(f"TOTAL {z_lbl}", z_rows),
            "pill_cols": {2, 3, 6, 7, 8, 13},
            "bold_cols": {1},
        })

    return {"pdf_sections": pdf_sections, "excel_sheets": xl_sheets, "zone_count": len(ordered_zones)}


def _build_slab_wise_bundle(ctx: dict[str, Any]) -> dict[str, Any]:
    active_rows = ctx["active_rows"]
    catalog_rows = ctx["catalog_rows"]
    slab_accents = ("#4f46e5", "#0ea5e9", "#0f766e", "#8b5cf6", "#d97706", "#e11d48")
    pdf_sections: list[dict[str, Any]] = []
    xl_sheets: list[dict[str, Any]] = [{
        "name": "Slab Summary",
        "title": ctx["summary_data"]["slab_section"]["heading"],
        "subtitle": ctx["summary_data"]["slab_section"]["subheading"],
        "headers": ctx["summary_data"]["slab_section"]["headers"],
        "rows": ctx["summary_data"]["slab_section"]["rows"],
        "totals_row": ctx["summary_data"]["slab_section"]["totals_row"],
        "pill_cols": {0, 4},
    }]

    added = 0
    for idx_s, s in enumerate(catalog_rows):
        sid = int(s["id"])
        s_rows = sorted(
            [r for r in active_rows if int(r["slab_id"]) == sid],
            key=lambda r: (str(r["name"] or "").strip().lower(), int(r["id"] or 0)),
        )
        if not s_rows:
            continue
        added += 1
        s_guests = sum(max(1, int(r["guest_count"] or 1)) for r in s_rows)
        s_paid = [r for r in s_rows if r["payment_status"] == "Paid"]
        s_pend = [r for r in s_rows if r["payment_status"] == "Pending"]
        s_paid_amt = sum(int(r["amount"] or 0) for r in s_paid)
        s_tot = sum(int(r["amount"] or 0) for r in s_rows)
        unit_lbl = f"₹{int(s['price']):,}" if s["price"] is not None else "Custom"
        pdf_sections.append({
            "heading": f"{s['name']}  ({unit_lbl} per pass)",
            "subheading": f"{len(s_rows)} Passes  ·  {s_guests} Guests  ·  Paid: ₹{s_paid_amt:,}",
            "accent": slab_accents[idx_s % len(slab_accents)],
            "start_new_page": added > 1,
            "headers": ["No.", "Delegate Name", "Phone & Club", "Zone", "Food", "Amount", "Status"],
            "rows": [_full_pdf_row_cells(i, r, include_slab=False, include_zone=True) for i, r in enumerate(s_rows, start=1)],
            "totals_row": ["", f"TOTAL {s['name']} · {len(s_rows)} Passes ({s_guests} Guests)", f"{len(s_paid)} Paid · {len(s_pend)} Pend", "", "", f"₹{s_tot:,}", ""],
            "col_weights": [0.42, 2.30, 1.85, 0.90, 1.08, 0.95, 0.85],
            "pill_cols": {3, 4, 6},
        })
        xl_sheets.append({
            "name": str(s["name"]),
            "title": f"{s['name']} ({unit_lbl})",
            "subtitle": f"{len(s_rows)} Passes  ·  {s_guests} Guests  ·  Total: ₹{s_tot:,}",
            "headers": _GROUPED_EXCEL_HEADERS,
            "rows": _excel_pass_rows(s_rows),
            "totals_row": _group_excel_totals(f"TOTAL {s['name']}", s_rows),
            "pill_cols": {2, 3, 6, 7, 8, 13},
            "bold_cols": {1},
        })

    slab_summary = dict(ctx["summary_data"]["slab_section"])
    slab_summary["start_new_page"] = bool(added)
    pdf_sections.append(slab_summary)
    return {"pdf_sections": pdf_sections, "excel_sheets": xl_sheets, "slab_count": added}


def _build_slab_zone_bundle(ctx: dict[str, Any]) -> dict[str, Any]:
    active_rows = ctx["active_rows"]
    catalog_rows = ctx["catalog_rows"]
    slab_order = {int(s["id"]): idx for idx, s in enumerate(catalog_rows)}

    combos: dict[tuple[int, str], dict[str, Any]] = {}
    for r in active_rows:
        sid = int(r["slab_id"])
        z_lbl = format_zone_label(r["zone"])
        entry = combos.setdefault(
            (sid, z_lbl),
            {
                "slab_name": str(r["slab"]),
                "zone_lbl": z_lbl,
                "rows": [],
                "guests": 0,
                "regular": 0,
                "jain": 0,
                "paid": 0,
                "pend": 0,
                "paid_amt": 0,
                "pend_amt": 0,
            },
        )
        entry["rows"].append(r)
        guests = max(1, int(r["guest_count"] or 1))
        entry["guests"] += guests
        f_main = format_food_label(r["food"])
        p_food_raw = str(r["partner_food"] or "").strip()
        splits = [(f_main, 1), (format_food_label(p_food_raw), guests - 1)] if (guests > 1 and p_food_raw) else [(f_main, guests)]
        for pl, cnt in splits:
            if "jain" in pl.lower():
                entry["jain"] += cnt
            else:
                entry["regular"] += cnt
        amt = int(r["amount"] or 0)
        if r["payment_status"] == "Paid":
            entry["paid"] += 1
            entry["paid_amt"] += amt
        else:
            entry["pend"] += 1
            entry["pend_amt"] += amt

    paid_only = bool(ctx.get("paid_only", True))
    ordered_keys = sorted(combos.keys(), key=lambda k: (slab_order.get(k[0], 999), _zone_sort_key(k[1])))
    matrix_rows: list[list[str]] = []
    tot_p = tot_g = tot_r = tot_j = tot_pd = tot_pn = tot_pa = tot_ua = 0
    for key in ordered_keys:
        d = combos[key]
        p_cnt = len(d["rows"])
        t_amt = d["paid_amt"] + d["pend_amt"]
        tot_p += p_cnt
        tot_g += d["guests"]
        tot_r += d["regular"]
        tot_j += d["jain"]
        tot_pd += d["paid"]
        tot_pn += d["pend"]
        tot_pa += d["paid_amt"]
        tot_ua += d["pend_amt"]
        if paid_only:
            matrix_rows.append([
                d["slab_name"],
                d["zone_lbl"],
                str(p_cnt),
                str(d["guests"]),
                str(d["regular"]),
                str(d["jain"]),
                f"{d['paid']} Paid",
                f"₹{d['paid_amt']:,}",
            ])
        else:
            matrix_rows.append([
                d["slab_name"],
                d["zone_lbl"],
                str(p_cnt),
                str(d["guests"]),
                str(d["regular"]),
                str(d["jain"]),
                f"{d['paid']} Paid / {d['pend']} Pend",
                f"₹{d['paid_amt']:,}",
                f"₹{d['pend_amt']:,}",
                f"₹{t_amt:,}",
            ])

    if paid_only:
        matrix_section = {
            "heading": "Slab × Zone Cross Breakdown Matrix",
            "subheading": f"{len(ordered_keys)} Paid Slab+Zone Group(s)  ·  Total: ₹{tot_pa:,}",
            "accent": "#8b5cf6",
            "start_new_page": bool(active_rows),
            "headers": ["Slab Name", "Zone", "Paid Passes", "Guests", "Regular", "Jain", "Status", "Paid Money"],
            "rows": matrix_rows,
            "totals_row": [
                "TOTAL", "Paid Only", str(tot_p), str(tot_g), str(tot_r), str(tot_j),
                f"{tot_pd} Paid", f"₹{tot_pa:,}",
            ],
            "col_weights": [1.55, 1.00, 0.78, 0.72, 0.76, 0.68, 1.08, 1.18],
            "pill_cols": {0, 1, 6},
            "empty_msg": "No paid Slab + Zone records match this filter.",
        }
    else:
        matrix_section = {
            "heading": "Slab × Zone Cross Breakdown Matrix",
            "subheading": f"{len(ordered_keys)} Active Slab+Zone Group(s)  ·  Total: ₹{tot_pa + tot_ua:,}",
            "accent": "#8b5cf6",
            "start_new_page": bool(active_rows),
            "headers": ["Slab Name", "Zone", "Passes", "Guests", "Regular", "Jain", "Paid / Pending", "Paid Money", "Pending Dues", "Total Money"],
            "rows": matrix_rows,
            "totals_row": [
                "TOTAL", "All Groups", str(tot_p), str(tot_g), str(tot_r), str(tot_j),
                f"{tot_pd} Paid / {tot_pn} Pend", f"₹{tot_pa:,}", f"₹{tot_ua:,}", f"₹{tot_pa + tot_ua:,}",
            ],
            "col_weights": [1.45, 0.95, 0.65, 0.65, 0.68, 0.60, 1.25, 0.98, 0.98, 1.02],
            "pill_cols": {0, 1, 6},
            "empty_msg": "No Slab + Zone records match this filter.",
        }

    pdf_sections: list[dict[str, Any]] = [
        ctx["summary_data"]["slab_section"],
        ctx["summary_data"]["zone_section"],
        matrix_section,
    ]
    combo_accents = ("#8b5cf6", "#4f46e5", "#0ea5e9", "#059669", "#d97706")
    for idx_k, key in enumerate(ordered_keys):
        d = combos[key]
        grp_rows = sorted(d["rows"], key=lambda r: (str(r["name"] or "").strip().lower(), int(r["id"] or 0)))
        grp_tot = d["paid_amt"] + d["pend_amt"]
        pdf_sections.append({
            "heading": f"{d['slab_name']}  ·  {d['zone_lbl']}",
            "subheading": f"{len(grp_rows)} Passes · {d['guests']} Guests · Total: ₹{grp_tot:,}",
            "accent": combo_accents[idx_k % len(combo_accents)],
            "start_new_page": idx_k == 0,
            "headers": ["No.", "Delegate Name", "Type", "Food", "Phone & Club", "Amount", "Status"],
            "rows": [_full_pdf_row_cells(i, r, include_slab=False, include_zone=False, include_type=True) for i, r in enumerate(grp_rows, start=1)],
            "totals_row": ["", f"SUBTOTAL · {len(grp_rows)} Passes ({d['guests']} Guests)", "", f"{d['regular']}R / {d['jain']}J", f"{d['paid']} Paid · {d['pend']} Pend", f"₹{grp_tot:,}", ""],
            "col_weights": [0.42, 2.25, 0.82, 1.02, 1.80, 0.95, 0.85],
            "pill_cols": {2, 3, 6},
        })

    sorted_roster = sorted(
        active_rows,
        key=lambda r: (slab_order.get(int(r["slab_id"]), 999), _zone_sort_key(format_zone_label(r["zone"])), str(r["name"] or "").strip().lower(), int(r["id"] or 0)),
    )
    xl_sheets: list[dict[str, Any]] = [
        {
            "name": "Slab Summary",
            "title": ctx["summary_data"]["slab_section"]["heading"],
            "subtitle": ctx["summary_data"]["slab_section"]["subheading"],
            "headers": ctx["summary_data"]["slab_section"]["headers"],
            "rows": ctx["summary_data"]["slab_section"]["rows"],
            "totals_row": ctx["summary_data"]["slab_section"]["totals_row"],
            "pill_cols": {0, 4},
        },
        {
            "name": "Zone Summary",
            "title": ctx["summary_data"]["zone_section"]["heading"],
            "subtitle": ctx["summary_data"]["zone_section"]["subheading"],
            "headers": ctx["summary_data"]["zone_section"]["headers"],
            "rows": ctx["summary_data"]["zone_section"]["rows"],
            "totals_row": ctx["summary_data"]["zone_section"]["totals_row"],
            "pill_cols": {0, 5},
        },
        {
            "name": "Slab x Zone Matrix",
            "title": matrix_section["heading"],
            "subtitle": matrix_section["subheading"],
            "headers": matrix_section["headers"],
            "rows": matrix_rows,
            "totals_row": matrix_section["totals_row"],
            "pill_cols": {0, 1, 6},
        },
        {
            "name": "Slab+Zone Roster",
            "title": "All Delegates Grouped by Slab & Zone",
            "subtitle": f"{len(sorted_roster)} Passes  ·  {tot_g} Guests  ·  Total: ₹{tot_pa + tot_ua:,}",
            "headers": _GROUPED_EXCEL_HEADERS,
            "rows": _excel_pass_rows(sorted_roster),
            "totals_row": _group_excel_totals("GRAND TOTAL", sorted_roster),
            "pill_cols": {2, 3, 6, 7, 8, 13},
            "bold_cols": {1},
        },
    ]
    return {"pdf_sections": pdf_sections, "excel_sheets": xl_sheets}


def _build_desk_bundle(ctx: dict[str, Any]) -> dict[str, Any]:
    single_rows = ctx["single_rows"]
    couple_rows = ctx["couple_rows"]
    has_filters = ctx["has_filters"]

    single_amt = sum(int(r["amount"] if r["amount"] is not None else (r["slab_price"] or 0)) for r in single_rows)
    couple_amt = sum(int(r["amount"] if r["amount"] is not None else (r["slab_price"] or 0)) for r in couple_rows)
    single_guests = sum(max(1, int(r["guest_count"] or 1)) for r in single_rows)
    couple_guests = sum(max(2, int(r["guest_count"] or 2)) for r in couple_rows)
    total_guests = single_guests + couple_guests
    total_amt = single_amt + couple_amt

    pdf_sections: list[dict[str, Any]] = []
    include_single = bool(single_rows) or not has_filters or not couple_rows
    include_couple = bool(couple_rows) or not has_filters

    if include_single:
        pdf_sections.append({
            "heading": "Part 1 · Single Registrations — Registration Desk",
            "subheading": f"{len(single_rows)} Single Pass(es)  ·  Total:  ₹{single_amt:,}",
            "accent": "#4f46e5",
            "headers": ["No.", "Delegate Name", "Slab Name", "Price", "Room No.", "Entry Tick"],
            "rows": [_desk_pdf_row_cells(i, r, is_couple=False) for i, r in enumerate(single_rows, start=1)],
            "totals_row": ["", f"TOTAL SINGLE  ·  {len(single_rows)} Passes ({single_guests} Guests)", "", f"₹{single_amt:,}", "", ""],
            "col_weights": [0.42, 2.75, 1.38, 0.88, 1.45, 0.72],
            "pill_cols": {2},
            "box_cols": {4},
            "check_cols": {5},
            "min_row_h": 27.0,
            "empty_msg": "No single registrations match this filter.",
        })

    if include_couple:
        pdf_sections.append({
            "heading": "Part 2 · Couple Registrations — Registration Desk",
            "subheading": f"{len(couple_rows)} Couple(s) · {couple_guests} Guests  ·  Total:  ₹{couple_amt:,}",
            "accent": "#e11d48",
            "start_new_page": include_single,
            "headers": ["No.", "Couple Names (Partner 1 & 2)", "Slab Name", "Price", "Room No.", "Entry Tick"],
            "rows": [_desk_pdf_row_cells(i, r, is_couple=True) for i, r in enumerate(couple_rows, start=1)],
            "totals_row": ["", f"TOTAL COUPLES  ·  {len(couple_rows)} Passes ({couple_guests} Guests)", "", f"₹{couple_amt:,}", "", ""],
            "col_weights": [0.42, 2.75, 1.38, 0.88, 1.45, 0.72],
            "pill_cols": {2},
            "box_cols": {4},
            "check_cols": {5},
            "min_row_h": 27.0,
            "empty_msg": "No couple registrations match this filter.",
        })

    s_desk_rows = []
    for i, r in enumerate(single_rows, start=1):
        p = int(r["amount"] if r["amount"] is not None else (r["slab_price"] or 0))
        s_desk_rows.append([
            i, r["name"], r["slab"], f"₹{p:,}", r["room"] or "",
            "Checked In" if int(r["checked_in"] or 0) == 1 else "",
            r["payment_status"], format_zone_label(r["zone"]), clean_contact_value(r["phone"], maxlen=30),
        ])

    c_desk_rows = []
    for i, r in enumerate(couple_rows, start=1):
        p = int(r["amount"] if r["amount"] is not None else (r["slab_price"] or 0))
        c_desk_rows.append([
            i, r["name"], r["partner_name"] or "", r["slab"], max(2, int(r["guest_count"] or 2)),
            f"₹{p:,}", r["room"] or "", "Checked In" if int(r["checked_in"] or 0) == 1 else "",
            r["payment_status"], format_zone_label(r["zone"]), clean_contact_value(r["phone"], maxlen=30),
        ])

    xl_sheets = [
        {
            "name": "Single Desk Sheet",
            "title": "Event Day Desk Check-In · Part 1 (Single)",
            "subtitle": f"{len(single_rows)} Passes  ·  {single_guests} Guests  ·  Total: ₹{single_amt:,}",
            "headers": ["No.", "Delegate Name", "Slab Name", "Price (INR)", "Room No.", "Entry Tick", "Payment", "Zone", "Phone"],
            "rows": s_desk_rows,
            "totals_row": ["", f"TOTAL SINGLE ({len(single_rows)} Passes)", "", f"₹{single_amt:,}", "", "", "", "", ""],
            "pill_cols": {2, 5, 6, 7},
            "bold_cols": {1},
        },
        {
            "name": "Couple Desk Sheet",
            "title": "Event Day Desk Check-In · Part 2 (Couple)",
            "subtitle": f"{len(couple_rows)} Couples  ·  {couple_guests} Guests  ·  Total: ₹{couple_amt:,}",
            "headers": ["No.", "Partner 1 (Delegate)", "Partner 2", "Slab Name", "Guests", "Price (INR)", "Room No.", "Entry Tick", "Payment", "Zone", "Phone"],
            "rows": c_desk_rows,
            "totals_row": ["", f"TOTAL COUPLES ({len(couple_rows)} Couples)", "", "", couple_guests, f"₹{couple_amt:,}", "", "", "", "", ""],
            "pill_cols": {3, 7, 8, 9},
            "bold_cols": {1, 2},
        },
    ]

    desk_kpis = [
        ("Single Passes", f"{len(single_rows)} Passes · ₹{single_amt:,}", "#4f46e5"),
        ("Couple Passes", f"{len(couple_rows)} Couples ({couple_guests} Guests)", "#e11d48"),
        ("Total Guests", f"{total_guests} Total Heads", "#10b981"),
        ("Total Amount", f"₹{total_amt:,}", "#0ea5e9"),
    ]
    return {
        "pdf_sections": pdf_sections,
        "excel_sheets": xl_sheets,
        "kpis": desk_kpis,
        "records_label": f"Single: {len(single_rows)}   |   Couple: {len(couple_rows)}   |   Guests: {total_guests}",
    }


@bp.get("/exports")
@login_required
@role_required("admin", "finance", "viewer")
def exports_center():
    ctx = _load_export_context()
    section = ctx["section"]
    with db_conn() as con:
        all_rows = con.execute("SELECT DISTINCT zone FROM registrations").fetchall()
        slabs_all = con.execute("SELECT name FROM slabs ORDER BY id").fetchall()
    zones_set = {format_zone_label(r["zone"]) for r in all_rows}
    zones_list = sorted(zones_set, key=_zone_sort_key)
    slabs_list = [str(s["name"]) for s in slabs_all]

    active_rows = ctx["active_rows"]
    total_guests = sum(max(1, int(r["guest_count"] or 1)) for r in active_rows)
    total_amt = sum(int(r["amount"] or 0) for r in active_rows)
    active_zones = {format_zone_label(r["zone"]) for r in active_rows}
    active_slabs = {str(r["slab"]) for r in active_rows}

    return render_template(
        "exports.html",
        section=section,
        status_filter=request.args.get("status", "").strip(),
        zone_filter=request.args.get("zone", "").strip(),
        slab_filter=request.args.get("slab", "").strip(),
        q=request.args.get("q", "").strip(),
        has_filters=ctx["has_filters"],
        zones_list=zones_list,
        slabs_list=slabs_list,
        stats={
            "total_passes": len(active_rows),
            "single_count": len(ctx["single_rows"]),
            "couple_count": len(ctx["couple_rows"]),
            "total_guests": total_guests,
            "total_amount": total_amt,
            "zones_count": len(active_zones),
            "slabs_count": len(active_slabs),
        },
    )


@bp.get("/exports/zone.pdf")
@login_required
@role_required("admin", "finance", "viewer")
def export_zone_wise_pdf():
    ctx = _load_export_context()
    bundle = _build_zone_wise_bundle(ctx)
    sec_tag = "Patan Section" if ctx["section"] == "patan" else "Main Hub"
    pdf_buf = render_multi_section_pdf(
        title=f"Zone-Wise Registration Report ({sec_tag})",
        subtitle="Zone-Wise Counting Summary + Dedicated Page per Zone",
        kpi_cards=ctx["summary_data"]["kpi_cards"],
        sections=bundle["pdf_sections"],
        records_label=f"Zones: {bundle['zone_count']}   |   Active Passes: {len(ctx['active_rows'])}",
        minimal=True,
        colorful_accent=True,
    )
    fname = "UDAAN-Patan-Zone-Wise.pdf" if ctx["section"] == "patan" else "UDAAN-Zone-Wise-Report.pdf"
    return _send_no_cache_file(pdf_buf, mimetype="application/pdf", download_name=fname)


@bp.get("/exports/zone.xlsx")
@login_required
@role_required("admin", "finance", "viewer")
def export_zone_wise_xlsx():
    ctx = _load_export_context()
    bundle = _build_zone_wise_bundle(ctx)
    buf = render_excel_workbook(bundle["excel_sheets"])
    fname = "UDAAN-Patan-Zone-Wise.xlsx" if ctx["section"] == "patan" else "UDAAN-Zone-Wise-Report.xlsx"
    return _send_no_cache_file(buf, mimetype=_XLSX_MIME, download_name=fname)


@bp.get("/exports/slab.pdf")
@login_required
@role_required("admin", "finance", "viewer")
def export_slab_wise_pdf():
    ctx = _load_export_context()
    bundle = _build_slab_wise_bundle(ctx)
    sec_tag = "Patan Section" if ctx["section"] == "patan" else "Main Hub"
    pdf_buf = render_multi_section_pdf(
        title=f"Slab-Wise Registration Report ({sec_tag})",
        subtitle="1 Slab Per Page · Complete Delegate Roster & Slab Counting Totals",
        kpi_cards=ctx["summary_data"]["kpi_cards"],
        sections=bundle["pdf_sections"],
        records_label=f"Slabs: {bundle['slab_count']}   |   Active Passes: {len(ctx['active_rows'])}",
        minimal=True,
        colorful_accent=True,
    )
    fname = "UDAAN-Patan-Slab-Wise.pdf" if ctx["section"] == "patan" else "UDAAN-Slab-Wise-Report.pdf"
    return _send_no_cache_file(pdf_buf, mimetype="application/pdf", download_name=fname)


@bp.get("/exports/slab.xlsx")
@login_required
@role_required("admin", "finance", "viewer")
def export_slab_wise_xlsx():
    ctx = _load_export_context()
    bundle = _build_slab_wise_bundle(ctx)
    buf = render_excel_workbook(bundle["excel_sheets"])
    fname = "UDAAN-Patan-Slab-Wise.xlsx" if ctx["section"] == "patan" else "UDAAN-Slab-Wise-Report.xlsx"
    return _send_no_cache_file(buf, mimetype=_XLSX_MIME, download_name=fname)


@bp.get("/exports/slab-zone.pdf")
@login_required
@role_required("admin", "finance", "viewer")
def export_slab_zone_pdf():
    ctx = _load_export_context()
    bundle = _build_slab_zone_bundle(ctx)
    sec_tag = "Patan Section" if ctx["section"] == "patan" else "Main Hub"
    pdf_buf = render_multi_section_pdf(
        title=f"Slab + Zone Combined Report ({sec_tag})",
        subtitle="Slab Summary, Zone Summary, Slab × Zone Matrix & Grouped Rosters",
        kpi_cards=ctx["summary_data"]["kpi_cards"],
        sections=bundle["pdf_sections"],
        records_label=f"Active Passes: {len(ctx['active_rows'])}   |   Guests: {ctx['summary_data']['total_guests']}",
        minimal=True,
        colorful_accent=True,
    )
    fname = "UDAAN-Patan-Slab-And-Zone.pdf" if ctx["section"] == "patan" else "UDAAN-Slab-And-Zone-Report.pdf"
    return _send_no_cache_file(pdf_buf, mimetype="application/pdf", download_name=fname)


@bp.get("/exports/slab-zone.xlsx")
@login_required
@role_required("admin", "finance", "viewer")
def export_slab_zone_xlsx():
    ctx = _load_export_context()
    bundle = _build_slab_zone_bundle(ctx)
    buf = render_excel_workbook(bundle["excel_sheets"])
    fname = "UDAAN-Patan-Slab-And-Zone.xlsx" if ctx["section"] == "patan" else "UDAAN-Slab-And-Zone-Report.xlsx"
    return _send_no_cache_file(buf, mimetype=_XLSX_MIME, download_name=fname)


@bp.get("/exports/desk.pdf")
@login_required
@role_required("admin", "finance", "viewer")
def export_desk_pdf():
    ctx = _load_export_context()
    bundle = _build_desk_bundle(ctx)
    sec_tag = "Patan Desk" if ctx["section"] == "patan" else "Registration Desk"
    pdf_buf = render_multi_section_pdf(
        title=f"Event Day Check-In Sheet — {sec_tag}",
        subtitle="Part 1 Single & Part 2 Couple · Name, Slab, Price, Room No. Box & Entry Tick",
        kpi_cards=bundle["kpis"],
        sections=bundle["pdf_sections"],
        records_label=bundle["records_label"],
        minimal=True,
        colorful_accent=True,
    )
    fname = "UDAAN-Patan-Desk-CheckIn.pdf" if ctx["section"] == "patan" else "UDAAN-Registration-Desk-Sheet.pdf"
    return _send_no_cache_file(pdf_buf, mimetype="application/pdf", download_name=fname)


@bp.get("/exports/desk.xlsx")
@login_required
@role_required("admin", "finance", "viewer")
def export_desk_xlsx():
    ctx = _load_export_context()
    bundle = _build_desk_bundle(ctx)
    buf = render_excel_workbook(bundle["excel_sheets"])
    fname = "UDAAN-Patan-Desk-CheckIn.xlsx" if ctx["section"] == "patan" else "UDAAN-Registration-Desk-Sheet.xlsx"
    return _send_no_cache_file(buf, mimetype=_XLSX_MIME, download_name=fname)


@bp.get("/api/stream")
@login_required
def api_stream():
    role = str(session.get("role") or "viewer").strip().lower()
    client_q = broker.subscribe(role=role)

    @stream_with_context
    def generate():
        try:
            init_payload = json.dumps({"type": "connected", "version": broker.version})
            yield f"event: connected\ndata: {init_payload}\n\n"
            while True:
                try:
                    msg = client_q.get(timeout=20)
                    yield msg
                except queue.Empty:
                    yield ": ping\n\n"
        finally:
            broker.unsubscribe(client_q)

    resp = Response(generate(), mimetype="text/event-stream")
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["X-Accel-Buffering"] = "no"
    resp.headers["Connection"] = "keep-alive"
    return resp


@bp.app_errorhandler(413)
def too_large(e):
    msg = "Upload is too large. Maximum file size is 8 MB."
    if _is_json_request():
        return jsonify({"ok": False, "error": msg}), 413
    flash(msg, "error")
    return redirect(request.referrer or url_for("main.registrations"))


@bp.app_errorhandler(400)
def bad_request(e):
    msg = getattr(e, "description", "Bad request")
    if _is_json_request():
        return jsonify({"ok": False, "error": msg}), 400
    return render_template("error.html", code=400, message=msg), 400


@bp.app_errorhandler(404)
def not_found(e):
    if _is_json_request():
        return jsonify({"ok": False, "error": "Not found"}), 404
    return render_template("error.html", code=404, message="The requested page or record was not found."), 404
