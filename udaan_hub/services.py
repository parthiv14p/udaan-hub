from __future__ import annotations

import base64
import csv
import html
import io
import ipaddress
import mimetypes
import os
import re
import secrets
import shutil
import smtplib
import socket
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr
from pathlib import Path
from typing import Any

import requests
from werkzeug.utils import secure_filename

from .config import ALLOWED_EXTENSIONS, DEVELOPER_WATERMARK, ROOT, SLAB_SOURCES, STATIC_DIR, UPLOAD_DIR
from .db import (
    DEFAULT_SLAB_EMAILS,
    db_conn,
    format_ist_display,
    get_setting,
    init_db,
    init_sqlite_schema,
    invalidate_settings_cache,
    is_postgres,
    now_ist_iso,
    record_audit,
    set_setting,
)
from .realtime import publish_event


def allowed_file(filename: str) -> bool:
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def save_upload_bytes(raw_bytes: bytes, ext: str, content_type: str = "") -> str:
    clean_ext = ext.lower().lstrip(".")
    if clean_ext not in ALLOWED_EXTENSIONS:
        raise ValueError("Only PNG, JPG, JPEG, WEBP, and PDF files are allowed.")
    if len(raw_bytes) > 8 * 1024 * 1024:
        raise ValueError("Proof file is too large. Maximum file size is 8 MB.")

    name = secure_filename(f"{uuid.uuid4().hex}.{clean_ext}")
    (UPLOAD_DIR / name).write_bytes(raw_bytes)

    if is_postgres():
        ctype = content_type or mimetypes.guess_type(name)[0] or "application/octet-stream"
        with db_conn() as con:
            con.execute(
                """
                INSERT INTO uploaded_files(filename, content_type, data, created_at)
                VALUES(?, ?, ?, ?)
                ON CONFLICT(filename) DO UPDATE SET content_type = excluded.content_type, data = excluded.data
                """,
                (name, ctype, raw_bytes, now_ist_iso()),
            )
    return name


def save_upload(file: Any) -> str | None:
    if not file or not getattr(file, "filename", ""):
        return None
    if not allowed_file(file.filename):
        raise ValueError("Only PNG, JPG, JPEG, WEBP, and PDF files are allowed.")

    raw_bytes = file.read()
    ext = file.filename.rsplit(".", 1)[1].lower()
    ctype = getattr(file, "mimetype", "") or ""
    return save_upload_bytes(raw_bytes, ext, ctype)


def get_uploaded_file(filename: str) -> tuple[bytes, str] | None:
    safe = secure_filename(filename)
    if not safe or safe != filename:
        return None
    disk_path = UPLOAD_DIR / safe
    if disk_path.is_file():
        ctype = mimetypes.guess_type(safe)[0] or "application/octet-stream"
        return disk_path.read_bytes(), ctype

    with db_conn() as con:
        row = con.execute(
            "SELECT data, content_type FROM uploaded_files WHERE filename = ?",
            (safe,),
        ).fetchone()
    if row:
        return bytes(row["data"]), row["content_type"]
    return None


def normalize_phone_digits(phone: str) -> str:
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    if len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if len(digits) == 10:
        return "91" + digits
    return digits


def _pick_cell_ex_idx(
    headers: list[Any],
    values: list[Any],
    *needles: str,
    exclude: tuple[str, ...] = (),
    skip_indices: tuple[int, ...] = (),
) -> tuple[str, int]:
    """Find first non-empty matching cell + column index, avoiding exclusions and reused columns."""
    pairs = []
    for i, header in enumerate(headers or []):
        value = values[i] if i < len(values) else ""
        pairs.append((i, str(header or "").strip().lower(), str(value or "").strip()))

    def _allowed(idx: int, h: str) -> bool:
        return idx not in skip_indices and not any(ex in h for ex in exclude)

    for wanted in needles:
        w = wanted.lower()
        for idx, header, value in pairs:
            if header == w and value and _allowed(idx, header):
                return value, idx

    for wanted in needles:
        w = wanted.lower()
        for idx, header, value in pairs:
            if w in header and value and _allowed(idx, header):
                return value, idx
    return "", -1


def _pick_cell_ex(
    headers: list[Any],
    values: list[Any],
    *needles: str,
    exclude: tuple[str, ...] = (),
) -> str:
    """Find first non-empty matching cell, optionally avoiding partner/secondary column collisions."""
    val, _ = _pick_cell_ex_idx(headers, values, *needles, exclude=exclude)
    return val


def pick_cell(headers: list[Any], values: list[Any], *needles: str) -> str:
    """Find the first non-empty value whose header matches a requested label."""
    return _pick_cell_ex(headers, values, *needles)


def source_config(source_key: str) -> tuple[str, str]:
    return (
        get_setting(f"google_source_{source_key}_url").strip(),
        get_setting(f"google_source_{source_key}_token").strip(),
    )


def configured_sources() -> list[tuple[str, str, str, str]]:
    configured = []
    for source_key, slab_name in SLAB_SOURCES:
        url, token = source_config(source_key)
        if url and token:
            configured.append((source_key, slab_name, url, token))
    return configured


def legacy_connection_info() -> dict[str, Any]:
    legacy_url = get_setting("google_script_url").strip()
    legacy_token = get_setting("google_script_token").strip()
    if not legacy_url or not legacy_token:
        return {"connected": False, "url": ""}
    assigned_urls = {source_config(k)[0] for k, _ in SLAB_SOURCES}
    if legacy_url in assigned_urls:
        return {"connected": False, "url": legacy_url}
    return {"connected": True, "url": legacy_url}


_PRIMARY_EXCLUDE = (
    "partner 2",
    "guest 2",
    "person 2",
    "member 2",
    "delegate 2",
    "second guest",
    "second food",
    "second person",
    "companion",
    "spouse",
    "partner's",
    "partner name",
    "partner food",
)


_PARTNER_EXCLUDE = (
    "partner 1",
    "guest 1",
    "person 1",
    "member 1",
    "delegate 1",
    "first person",
    "primary",
    "your name",
)


_MOBILE_FALLBACK_RE = re.compile(r"(?<!\d)(?:\+?91[\s-]*)?([6-9]\d{9})(?!\d)")


_COUPLE_SPLIT_RE = re.compile(r"\s*(?:&|\+|/|\band\b)\s*", re.I)


def _parse_google_form_row(
    headers: list[Any],
    values: list[Any],
    slab_name: str,
    slab_price: int | None,
) -> dict[str, Any]:
    is_couple = "couple" in str(slab_name or "").lower()
    name, name_idx = _pick_cell_ex_idx(
        headers,
        values,
        "delegate 1 name",
        "participant 1 name",
        "partner 1 name",
        "person 1 name",
        "member 1 name",
        "guest 1 name",
        "lead name",
        "full name",
        "participant name",
        "your name",
        "partner 1",
        "delegate 1",
        "participant 1",
        "member 1",
        "person 1",
        "guest 1",
        "first person",
        "name",
        exclude=_PRIMARY_EXCLUDE,
    )
    if not name:
        name, name_idx = _pick_cell_ex_idx(headers, values, "full name", "participant name", "name")
    phone = _pick_cell_ex(
        headers,
        values,
        "mobile number",
        "whatsapp number",
        "whatsapp",
        "phone number",
        "contact number",
        "mobile no.",
        "mobile no",
        "contact no.",
        "contact no",
        "phone no.",
        "phone no",
        "mob no",
        "mobile",
        "phone",
        "contact",
        "cell",
        "telephone",
        exclude=_PRIMARY_EXCLUDE,
    ) or pick_cell(
        headers,
        values,
        "mobile number",
        "whatsapp number",
        "phone number",
        "mobile no",
        "phone no",
        "mobile",
        "phone",
        "contact number",
    )
    email = pick_cell(headers, values, "email address", "email", "e-mail")
    home_club = pick_cell(headers, values, "home club", "rotaract club", "club name", "club")
    zone = pick_cell(headers, values, "zone", "rotaract zone", "club zone")
    food, food_idx = _pick_cell_ex_idx(
        headers,
        values,
        "food preference",
        "meal preference",
        "person 1 food",
        "partner 1 food",
        "delegate 1 food",
        "food",
        exclude=_PRIMARY_EXCLUDE,
    )
    if not food:
        food, food_idx = _pick_cell_ex_idx(headers, values, "food preference", "food")
    payment_method = pick_cell(headers, values, "payment method", "mode of payment", "payment mode")
    payment_url = pick_cell(headers, values, "payment screenshot", "payment proof", "screenshot", "receipt", "upload payment")
    id_url = pick_cell(headers, values, "id proof", "identity proof")
    utr_ref = pick_cell(
        headers,
        values,
        "utr",
        "utr number",
        "utr no",
        "transaction id",
        "txn id",
        "upi reference",
        "upi ref",
        "payment reference",
        "reference number",
        "ref no",
    )
    raw_ts = pick_cell(headers, values, "timestamp", "submitted at", "submission time", "submitted time")
    if not phone:
        # Fallback: locate a valid 10-digit Indian mobile number across non-URL, non-UTR cells.
        for i, raw_val in enumerate(values or []):
            val = str(raw_val or "").strip()
            if not val or "http" in val.lower() or "@" in val or val == utr_ref or val == raw_ts:
                continue
            hdr = str(headers[i] if i < len(headers or []) else "").lower()
            if any(x in hdr for x in ("utr", "transaction", "txn", "reference", "amount", "fee", "price", "time", "date")):
                continue
            m = _MOBILE_FALLBACK_RE.search(val)
            if m:
                phone = m.group(1)
                break
    skip_name = (name_idx,) if name_idx >= 0 else ()
    partner_name, _ = _pick_cell_ex_idx(
        headers,
        values,
        "partner name",
        "partner 2 name",
        "partner 2 full name",
        "partner's full name",
        "partner's name",
        "companion name",
        "second guest name",
        "guest 2 name",
        "guest 2",
        "spouse name",
        "delegate 2 name",
        "person 2 name",
        "member 2 name",
        "second person name",
        "co-delegate",
        "partner 2",
        "2nd partner",
        "2nd delegate",
        "2nd person",
        "name 2",
        "full name 2",
        "partner",
        exclude=_PARTNER_EXCLUDE,
        skip_indices=skip_name,
    )
    # Fallback for Google Forms where Partner 1 & Partner 2 share a duplicate column title (e.g. "Full Name")
    if not partner_name:
        for i, h_raw in enumerate(headers or []):
            if i == name_idx:
                continue
            h_low = str(h_raw or "").strip().lower()
            val = str(values[i] if i < len(values) else "").strip()
            if not val or any(ex in h_low for ex in _PARTNER_EXCLUDE):
                continue
            if any(bad in h_low for bad in ("club", "email", "food", "meal", "zone", "payment", "screenshot", "utr", "id proof")):
                continue
            if any(good in h_low for good in ("name", "partner", "companion", "spouse", "guest 2", "delegate 2")):
                partner_name = val
                break
    # Fallback when Couple form uses a single combined box like "Rohan Shah & Meera Shah"
    if is_couple and not partner_name and name:
        split_parts = [p.strip() for p in _COUPLE_SPLIT_RE.split(name, maxsplit=1) if p.strip()]
        if len(split_parts) == 2:
            name, partner_name = split_parts[0], split_parts[1]

    skip_food = (food_idx,) if food_idx >= 0 else ()
    partner_food, _ = _pick_cell_ex_idx(
        headers,
        values,
        "partner food",
        "partner 2 food",
        "partner's food",
        "guest 2 food",
        "second food",
        "second guest food",
        "spouse food",
        "companion food",
        "delegate 2 food",
        "person 2 food",
        "food preference 2",
        "partner 2 meal",
        exclude=_PARTNER_EXCLUDE,
        skip_indices=skip_food,
    )
    if (is_couple or partner_name) and not partner_food:
        for i, h_raw in enumerate(headers or []):
            if i == food_idx:
                continue
            h_low = str(h_raw or "").strip().lower()
            val = str(values[i] if i < len(values) else "").strip()
            if val and not any(ex in h_low for ex in _PARTNER_EXCLUDE) and ("food" in h_low or "meal" in h_low):
                partner_food = val
                break
    is_patan_source = "patan" in str(slab_name or "").lower()
    if is_patan_source and not home_club:
        home_club = "Patan"
    is_couple_row = is_couple or bool(partner_name)
    effective_price = slab_price
    amt_cell = pick_cell(
        headers,
        values,
        "amount inr",
        "paid amount",
        "amount",
        "registration fee",
        "ticket price",
        "fee",
        "price",
    )
    parsed_amt = _parse_amount_cell(amt_cell, None)
    if parsed_amt is not None and (effective_price is None or is_patan_source or parsed_amt == 6777):
        effective_price = parsed_amt
    if effective_price is None and is_couple_row:
        effective_price = get_invoice_settings()["couple_price"]
    return {
        "name": name,
        "phone": phone,
        "email": email,
        "home_club": home_club,
        "zone": zone,
        "food": food,
        "payment_method": payment_method,
        "payment_url": payment_url,
        "id_url": id_url,
        "utr_ref": utr_ref,
        "raw_ts": raw_ts,
        "partner_name": partner_name,
        "partner_food": partner_food,
        "guest_count": 2 if is_couple_row else 1,
        "amount": effective_price,
    }


def _resolve_slab_row(con: Any, source_key: str, slab_name: str) -> Any:
    slab = con.execute("SELECT * FROM slabs WHERE name = ?", (slab_name,)).fetchone()
    if slab:
        return slab
    if source_key == "couple" or "couple" in str(slab_name or "").lower():
        slab = con.execute("SELECT * FROM slabs WHERE lower(name) LIKE '%couple%' ORDER BY id LIMIT 1").fetchone()
        if not slab:
            con.execute("INSERT INTO slabs (name, price, is_open) VALUES (?, ?, 1)", ("Couple", None))
            slab = con.execute("SELECT * FROM slabs WHERE name = 'Couple'").fetchone()
    elif source_key == "patan" or "patan" in str(slab_name or "").lower():
        slab = con.execute("SELECT * FROM slabs WHERE lower(name) LIKE '%patan%' ORDER BY id LIMIT 1").fetchone()
        if not slab:
            con.execute("INSERT INTO slabs (name, price, is_open) VALUES (?, ?, 1)", ("Patan", None))
            slab = con.execute("SELECT * FROM slabs WHERE name = 'Patan'").fetchone()
    return slab


def _row_tombstone_blocked(
    con: Any,
    source_key: str,
    mark: str,
    legacy_mark: str,
    has_raw_ts: bool,
) -> bool:
    scoped_mark = f"{source_key}:{mark}"
    scoped_legacy = f"{source_key}:{legacy_mark}"
    if has_raw_ts:
        # Timestamped submissions only respect exact submission tombstones (not generic row:N).
        row = con.execute(
            "SELECT 1 FROM deleted_sources WHERE key = ? OR key = ? LIMIT 1",
            (mark, scoped_mark),
        ).fetchone()
    else:
        row = con.execute(
            "SELECT 1 FROM deleted_sources WHERE key = ? OR key = ? OR key = ? OR key = ? LIMIT 1",
            (mark, scoped_mark, legacy_mark, scoped_legacy),
        ).fetchone()
    return bool(row)


def sync_one_google_sheet(
    source_key: str,
    slab_name: str,
    script_url: str,
    token: str,
    stats_out: dict[str, int] | None = None,
) -> tuple[int, int]:
    response = requests.get(script_url, params={"token": token}, timeout=35)
    response.raise_for_status()
    payload = response.json()
    if not payload.get("ok"):
        raise ValueError(payload.get("error", "Google Apps Script returned an error."))

    headers = payload.get("headers", [])
    rows = payload.get("rows", [])
    imported = 0
    skipped = 0
    deleted_skipped = 0
    incomplete_skipped = 0

    with db_conn() as con:
        slab = _resolve_slab_row(con, source_key, slab_name)
        if not slab:
            return 0, len(rows)

        for item in rows:
            row_number = item.get("rowNumber")
            values = item.get("values", [])
            if not row_number:
                skipped += 1
                continue

            parsed = _parse_google_form_row(headers, values, slab_name, slab["price"])
            name = parsed["name"]
            phone = parsed["phone"]
            raw_ts = parsed["raw_ts"]
            timestamp = raw_ts or now_ist_iso()

            if not name or not phone:
                skipped += 1
                incomplete_skipped += 1
                continue

            mark = f"{raw_ts}|{phone}" if raw_ts else f"row:{row_number}|{phone}"
            legacy_mark = f"row:{row_number}"
            source_key_value = f"google:{source_key}:{mark}"
            legacy_source_key = f"google:{source_key}:{legacy_mark}"

            exists = con.execute(
                """
                SELECT id, name, email, home_club, zone, food, guest_count, partner_name, partner_food, ocr_reference, payment_file_url
                FROM registrations
                WHERE source_key = ?
                   OR source_key = ?
                   OR (source_key LIKE ? AND created_at = ? AND phone = ?)
                LIMIT 1
                """,
                (source_key_value, legacy_source_key, "google:%", raw_ts, phone),
            ).fetchone()
            deleted = _row_tombstone_blocked(con, source_key, mark, legacy_mark, bool(raw_ts))

            if exists:
                # Backfill Couple Partner 1 / Partner 2, catering, or proof fields if partial columns were synced earlier.
                new_p_name = (parsed["partner_name"] or "").strip()
                new_p_food = (parsed["partner_food"] or "").strip()
                new_utr = (parsed["utr_ref"] or "").strip()
                new_pay_url = (parsed["payment_url"] or "").strip()
                new_email = (parsed["email"] or "").strip()
                new_club = (parsed["home_club"] or "").strip()
                new_zone = (parsed["zone"] or "").strip()
                new_food = (parsed["food"] or "").strip()
                cur_guests = int(exists["guest_count"] or 1)
                need_update = (
                    (new_p_name and not (exists["partner_name"] or "").strip())
                    or (new_p_food and not (exists["partner_food"] or "").strip())
                    or (parsed["guest_count"] > cur_guests)
                    or (new_utr and not (exists["ocr_reference"] or "").strip())
                    or (new_pay_url and not (exists["payment_file_url"] or "").strip())
                    or (new_email and not (exists["email"] or "").strip())
                    or (new_club and not (exists["home_club"] or "").strip())
                    or (new_zone and not (exists["zone"] or "").strip())
                    or (new_food and not (exists["food"] or "").strip())
                    or (name and exists["name"] != name and new_p_name and not (exists["partner_name"] or "").strip())
                )
                if need_update:
                    con.execute(
                        """
                        UPDATE registrations
                        SET name = ?,
                            guest_count = ?,
                            email = COALESCE(NULLIF(TRIM(COALESCE(email, '')), ''), ?),
                            home_club = COALESCE(NULLIF(TRIM(COALESCE(home_club, '')), ''), ?),
                            zone = COALESCE(NULLIF(TRIM(COALESCE(zone, '')), ''), ?),
                            food = COALESCE(NULLIF(TRIM(COALESCE(food, '')), ''), ?),
                            partner_name = COALESCE(NULLIF(TRIM(COALESCE(partner_name, '')), ''), ?),
                            partner_food = COALESCE(NULLIF(TRIM(COALESCE(partner_food, '')), ''), ?),
                            ocr_reference = COALESCE(NULLIF(TRIM(COALESCE(ocr_reference, '')), ''), ?),
                            payment_file_url = COALESCE(NULLIF(TRIM(COALESCE(payment_file_url, '')), ''), ?)
                        WHERE id = ?
                        """,
                        (
                            name if (new_p_name and not (exists["partner_name"] or "").strip()) else exists["name"],
                            max(cur_guests, int(parsed["guest_count"] or 1)),
                            new_email or "",
                            new_club or None,
                            new_zone or None,
                            new_food or None,
                            new_p_name or None,
                            new_p_food or None,
                            new_utr or None,
                            new_pay_url or None,
                            int(exists["id"]),
                        ),
                    )
                skipped += 1
                continue

            if deleted:
                skipped += 1
                deleted_skipped += 1
                continue

            row_slab = slab
            if parsed["amount"] == 6777 and int(parsed["guest_count"] or 1) <= 1 and "slab 2" not in str(slab["name"] or "").lower():
                s2_row = con.execute("SELECT * FROM slabs WHERE LOWER(name) = 'slab 2' ORDER BY id LIMIT 1").fetchone()
                if s2_row:
                    row_slab = s2_row
            is_patan_flag = 2 if (source_key == "patan" or "patan" in str(slab["name"] or "").lower()) else 0
            con.execute(
                """
                INSERT INTO registrations (
                    name, email, phone, slab_id, amount, payment_status,
                    payment_file_url, id_file_url, ocr_reference, home_club, zone, food,
                    payment_method, source_key, qr_token, created_at,
                    guest_count, partner_name, partner_food, is_patan
                ) VALUES (?, ?, ?, ?, ?, 'Pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name,
                    parsed["email"],
                    phone,
                    row_slab["id"],
                    parsed["amount"],
                    parsed["payment_url"],
                    parsed["id_url"],
                    parsed["utr_ref"] or None,
                    parsed["home_club"],
                    parsed["zone"],
                    parsed["food"],
                    parsed["payment_method"],
                    source_key_value,
                    secrets.token_urlsafe(20),
                    timestamp,
                    parsed["guest_count"],
                    parsed["partner_name"] or None,
                    parsed["partner_food"] or None,
                    is_patan_flag,
                ),
            )
            imported += 1

    if stats_out is not None:
        stats_out["deleted_skipped"] = stats_out.get("deleted_skipped", 0) + deleted_skipped
        stats_out["incomplete_skipped"] = stats_out.get("incomplete_skipped", 0) + incomplete_skipped

    return imported, skipped


def inspect_google_sheet(source_key: str) -> dict[str, Any]:
    """Fetch a connected slab sheet and audit headers, Couple fields, & row sync status."""
    slab_map = dict(SLAB_SOURCES)
    if source_key not in slab_map:
        raise ValueError("Unknown form source.")
    slab_name = slab_map[source_key]
    script_url, token = source_config(source_key)
    if not script_url or not token:
        raise ValueError(f"{slab_name} Web App URL or Access Token is not saved yet.")

    response = requests.get(script_url, params={"token": token}, timeout=25)
    response.raise_for_status()
    payload = response.json()
    if not payload.get("ok"):
        raise ValueError(payload.get("error", "Google Apps Script returned an error."))

    headers = [str(h or "").strip() for h in (payload.get("headers") or [])]
    rows = payload.get("rows") or []
    is_couple = "couple" in slab_name.lower()

    with db_conn() as con:
        slab = _resolve_slab_row(con, source_key, slab_name)
        existing_rows = con.execute(
            "SELECT id, source_key, created_at, phone, name, payment_status FROM registrations"
        ).fetchall()
        deleted_keys = {str(r["key"]) for r in con.execute("SELECT key FROM deleted_sources").fetchall()}

    by_source = {str(r["source_key"] or ""): dict(r) for r in existing_rows if r["source_key"]}
    by_ts_phone = {
        (str(r["created_at"] or ""), str(r["phone"] or "")): dict(r)
        for r in existing_rows
        if str(r["source_key"] or "").startswith("google:")
    }

    slab_price = slab["price"] if slab else None
    synced_count = 0
    pending_sync_count = 0
    incomplete_count = 0
    deleted_count = 0
    previews: list[dict[str, Any]] = []
    detected_flags = {
        "name": False,
        "phone": False,
        "email": False,
        "home_club": False,
        "zone": False,
        "food": False,
        "payment_url": False,
        "utr_ref": False,
        "partner_name": False,
        "partner_food": False,
    }

    # Check headers directly as well as parsed rows
    low_headers = " | ".join(h.lower() for h in headers)
    if any(k in low_headers for k in ("name", "partner 1", "delegate 1", "person 1")):
        detected_flags["name"] = True
    if any(k in low_headers for k in ("phone", "mobile", "whatsapp", "contact", "mob")):
        detected_flags["phone"] = True
    if "email" in low_headers or "e-mail" in low_headers:
        detected_flags["email"] = True
    if "club" in low_headers:
        detected_flags["home_club"] = True
    if "zone" in low_headers:
        detected_flags["zone"] = True
    if "food" in low_headers or "meal" in low_headers:
        detected_flags["food"] = True
    if any(k in low_headers for k in ("payment screenshot", "payment proof", "screenshot", "receipt")):
        detected_flags["payment_url"] = True
    if any(k in low_headers for k in ("utr", "transaction id", "txn", "reference", "ref no")):
        detected_flags["utr_ref"] = True
    if any(k in low_headers for k in ("partner", "companion", "guest 2", "spouse", "second guest")):
        detected_flags["partner_name"] = True
    if any(k in low_headers for k in ("partner food", "partner 2 food", "guest 2 food", "second food", "spouse food")):
        detected_flags["partner_food"] = True

    parsed_rows = []
    for item in rows:
        rn = item.get("rowNumber")
        vals = item.get("values") or []
        p = _parse_google_form_row(headers, vals, slab_name, slab_price)
        for k in detected_flags:
            if p.get(k):
                detected_flags[k] = True
        raw_ts = p["raw_ts"]
        phone = p["phone"]
        mark = f"{raw_ts}|{phone}" if raw_ts else f"row:{rn}|{phone}"
        legacy_mark = f"row:{rn}"
        src_k = f"google:{source_key}:{mark}"
        leg_k = f"google:{source_key}:{legacy_mark}"
        matched = by_source.get(src_k) or by_source.get(leg_k) or by_ts_phone.get((raw_ts, phone))
        scoped_mark = f"{source_key}:{mark}"
        scoped_legacy = f"{source_key}:{legacy_mark}"
        is_del = (
            mark in deleted_keys
            or scoped_mark in deleted_keys
            or (not raw_ts and (legacy_mark in deleted_keys or scoped_legacy in deleted_keys))
        )
        if not p["name"] or not phone:
            missing_lbl = "Missing Name & Phone" if (not p["name"] and not phone) else ("Missing Name" if not p["name"] else "Missing Phone")
            state = f"Incomplete ({missing_lbl})"
            incomplete_count += 1
        elif matched:
            state = f"Synced in Hub (UDAAN-{int(matched['id']):04d} · {matched['payment_status']})"
            synced_count += 1
        elif is_del:
            state = "Deleted in Hub (Skipped)"
            deleted_count += 1
            synced_count += 1
        else:
            state = "Ready to Sync"
            pending_sync_count += 1
        parsed_rows.append({"row_number": rn, "state": state, "synced": bool(matched), "deleted": bool(is_del and not matched), **p})

    for row in reversed(parsed_rows[-5:]):
        previews.append(row)

    return {
        "ok": True,
        "source_key": source_key,
        "slab_name": slab_name,
        "is_couple": is_couple,
        "headers": headers,
        "detected": detected_flags,
        "total_rows": len(rows),
        "synced_count": synced_count,
        "pending_sync_count": pending_sync_count,
        "deleted_count": deleted_count,
        "incomplete_count": incomplete_count,
        "previews": previews,
        "effective_price": _parse_google_form_row([], [], slab_name, slab_price)["amount"],
    }


def sync_google_sheets(notify: bool = True) -> tuple[int, int]:
    sources = configured_sources()
    if not sources:
        raise ValueError("Connect at least one slab form under Google Sync settings.")
    total_imported = 0
    total_skipped = 0
    sync_stats = {"deleted_skipped": 0, "incomplete_skipped": 0}
    errors: list[str] = []
    seen_endpoints: dict[tuple[str, str], str] = {}

    for source_key, slab_name, script_url, token in sources:
        endpoint_sig = (script_url.rstrip("/"), token)
        if endpoint_sig in seen_endpoints:
            first_slab = seen_endpoints[endpoint_sig]
            errors.append(
                f"{slab_name}: shares the exact same Apps Script URL as {first_slab} (skipped to prevent duplicate TBD entries — clear {slab_name} in Google Sync)"
            )
            continue
        seen_endpoints[endpoint_sig] = slab_name
        try:
            imported, skipped = sync_one_google_sheet(source_key, slab_name, script_url, token, stats_out=sync_stats)
            total_imported += imported
            total_skipped += skipped
        except Exception as exc:
            errors.append(f"{slab_name}: {exc}")

    now_str = now_ist_iso()
    set_setting("last_sync_at", now_str)

    if errors:
        msg = " | ".join(errors) + f" (Imported {total_imported}, skipped {total_skipped}.)"
        set_setting("last_sync_status", "warning")
        set_setting("last_sync_message", msg)
        if notify:
            publish_event("sync", msg, scope="sync")
        raise ValueError(msg)

    notes: list[str] = []
    if sync_stats["deleted_skipped"]:
        notes.append(f"{sync_stats['deleted_skipped']} skipped as previously deleted")
    if sync_stats["incomplete_skipped"]:
        notes.append(f"{sync_stats['incomplete_skipped']} missing Name/Phone")
    note_suffix = f" ({'; '.join(notes)})" if notes else ""
    msg = f"Synced: {total_imported} new, {total_skipped} unchanged{note_suffix}"
    set_setting("last_sync_status", "ok")
    set_setting("last_sync_message", msg)
    if notify and total_imported > 0:
        record_audit("Google Forms", "New form registration", f"{total_imported} new submission(s)", msg)
        publish_event(
            "registration_imported",
            f"Google Sync imported {total_imported} new registration(s).",
            scope="all",
            extra={"imported": total_imported},
        )
    elif notify:
        publish_event("sync", msg, scope="sync")
    return total_imported, total_skipped


def format_zone_label(raw_zone: str | None) -> str:
    val = (raw_zone or "").strip()
    if not val:
        return "Unassigned"
    if val.isdigit():
        return f"Zone {val}"
    m = re.fullmatch(r"zone\s*[-:]?\s*(\d+)", val, re.I)
    if m:
        return f"Zone {m.group(1)}"
    return val


def format_food_label(raw_food: str | None) -> str:
    val = (raw_food or "").strip()
    return val if val else "Unspecified"


def build_group_breakdowns(rows: list[Any]) -> dict[str, Any]:
    """Compute live registration counts divided by Zone, Food type, and Zone x Food matrix."""
    zone_map: dict[str, dict[str, Any]] = {}
    food_map: dict[str, dict[str, Any]] = {}
    matrix_map: dict[str, dict[str, dict[str, int]]] = {}

    for r in rows:
        if str(r["payment_status"] or "").strip() == "Rejected":
            continue
        keys = set(r.keys()) if hasattr(r, "keys") else set()
        z_label = format_zone_label(r["zone"])
        f_label = format_food_label(r["food"])
        is_paid = 1 if r["payment_status"] == "Paid" else 0
        is_pending = 1 if r["payment_status"] == "Pending" else 0
        is_checked = 1 if r["checked_in"] else 0

        raw_gc = r["guest_count"] if "guest_count" in keys else None
        guests = max(1, int(raw_gc)) if raw_gc else 1
        p_food_raw = (r["partner_food"] if "partner_food" in keys else "") or ""
        p_food_label = format_food_label(p_food_raw) if p_food_raw.strip() else ""

        z_entry = zone_map.setdefault(
            z_label, {"label": z_label, "total": 0, "paid": 0, "pending": 0, "checked_in": 0}
        )
        z_entry["total"] += guests
        z_entry["paid"] += is_paid * guests
        z_entry["pending"] += is_pending * guests
        z_entry["checked_in"] += is_checked * guests

        food_splits = (
            [(f_label, 1), (p_food_label, guests - 1)]
            if (guests > 1 and p_food_label)
            else [(f_label, guests)]
        )
        for plate_label, plate_count in food_splits:
            f_entry = food_map.setdefault(
                plate_label, {"label": plate_label, "total": 0, "paid": 0, "pending": 0, "checked_in": 0}
            )
            f_entry["total"] += plate_count
            f_entry["paid"] += is_paid * plate_count
            f_entry["pending"] += is_pending * plate_count
            f_entry["checked_in"] += is_checked * plate_count

            cell = matrix_map.setdefault(z_label, {}).setdefault(
                plate_label, {"total": 0, "paid": 0, "pending": 0, "checked_in": 0}
            )
            cell["total"] += plate_count
            cell["paid"] += is_paid * plate_count
            cell["pending"] += is_pending * plate_count
            cell["checked_in"] += is_checked * plate_count

    def _zone_sort(item: dict[str, Any]) -> tuple[int, str]:
        lbl = item["label"]
        if lbl == "Unassigned":
            return (2, lbl)
        m = re.search(r"(\d+)", lbl)
        return (0, f"{int(m.group(1)):04d}") if m else (1, lbl.lower())

    def _food_sort(item: dict[str, Any]) -> tuple[int, str]:
        lbl = item["label"]
        if lbl == "Unspecified":
            return (2, lbl)
        return (0, lbl.lower())

    zones_sorted = sorted(zone_map.values(), key=_zone_sort)
    foods_sorted = sorted(food_map.values(), key=_food_sort)
    matrix_rows = [
        {
            "label": z["label"],
            "total": z["total"],
            "cells": {
                f["label"]: matrix_map.get(z["label"], {}).get(
                    f["label"], {"total": 0, "paid": 0, "pending": 0, "checked_in": 0}
                )
                for f in foods_sorted
            },
        }
        for z in zones_sorted
    ]

    return {
        "zones": zones_sorted,
        "foods": foods_sorted,
        "matrix": matrix_rows,
    }


def _apply_email_placeholders(template: str, ctx: dict[str, str]) -> str:
    out = template or ""
    for key, val in ctx.items():
        out = out.replace("{" + key + "}", val)
    return out


def build_confirmation_email(row: Any) -> dict[str, str]:
    """Build modern, slab-wise confirmation email subject, plain text, and responsive HTML."""
    slab_name = str(row["slab_name"] or "Registration").strip()
    reg_id = int(row["id"] or 1)
    pass_code = f"UDAAN-{reg_id:04d}"
    name = str(row["name"] or "Participant").strip()
    partner_name = str((row["partner_name"] if "partner_name" in row.keys() else "") or "").strip()
    display_name = f"{name} & {partner_name}" if partner_name else name
    raw_amount = row["amount"] if row["amount"] is not None else row.get("slab_price") if isinstance(row, dict) else None
    amount_str = f"₹{int(raw_amount):,}" if raw_amount is not None else "As per registration"
    zone_label = format_zone_label(row["zone"] if "zone" in row.keys() else "")
    food_label = format_food_label(row["food"] if "food" in row.keys() else "")
    p_food_raw = str((row["partner_food"] if "partner_food" in row.keys() else "") or "").strip()
    if partner_name and p_food_raw:
        food_label = f"{food_label} + {format_food_label(p_food_raw)}"
    home_club = str((row["home_club"] if "home_club" in row.keys() else "") or "").strip()

    default_badge, default_subj, default_body = DEFAULT_SLAB_EMAILS.get(
        slab_name,
        (
            f"{slab_name.upper()} · CONFIRMED PASS",
            f"UDAAN : HIGH FIVE | {slab_name} Registration Confirmed!",
            "Your payment of {amount} for UDAAN : HIGH FIVE has been verified and your pass is confirmed!",
        ),
    )

    badge_raw = (row["email_badge"] if "email_badge" in row.keys() else None) or default_badge
    subj_raw = (row["email_subject"] if "email_subject" in row.keys() else None) or default_subj
    body_raw = (row["email_body"] if "email_body" in row.keys() else None) or default_body

    ctx = {
        "name": display_name,
        "slab": slab_name,
        "amount": amount_str,
        "id": pass_code,
        "zone": zone_label,
        "food": food_label,
    }
    badge = _apply_email_placeholders(badge_raw, ctx).strip()
    subject = _apply_email_placeholders(subj_raw, ctx).strip()
    body_msg = _apply_email_placeholders(body_raw, ctx).strip()

    text_lines = [
        f"Dear {display_name},",
        "",
        body_msg,
        "",
        "--- PASS DETAILS ---",
        f"Pass ID: {pass_code}",
        f"Category: {slab_name}",
        f"Verified Amount: {amount_str}",
        f"Zone: {zone_label}",
        f"Food Preference: {food_label}",
    ]
    if home_club:
        text_lines.append(f"Home Club: {home_club}")
    text_lines.extend(
        [
            "",
            f"Please carry a valid Photo ID and quote {pass_code} at the venue check-in desk.",
            "",
            "Warm regards,",
            "Team UDAAN : HIGH FIVE",
            "",
            DEVELOPER_WATERMARK,
        ]
    )
    text_body = "\n".join(text_lines)

    e_name = html.escape(display_name)
    e_badge = html.escape(badge)
    e_slab = html.escape(slab_name)
    e_amount = html.escape(amount_str)
    e_pass = html.escape(pass_code)
    e_zone = html.escape(zone_label)
    e_food = html.escape(food_label)
    e_club = html.escape(home_club)
    e_body_html = "<br>".join(html.escape(line) for line in body_msg.splitlines())

    club_row = (
        f"<tr><td style=\"padding:10px 0;border-top:1px solid #e2e8f0;color:#64748b;font-size:13px\">Home Club</td>"
        f"<td style=\"padding:10px 0;border-top:1px solid #e2e8f0;text-align:right;color:#0f172a;font-weight:600;font-size:13px\">{e_club}</td></tr>"
        if e_club
        else ""
    )

    html_body = f"""<!doctype html>
<html>
<body style="margin:0;padding:24px 12px;background:#f4f6fa;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#0f172a">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:580px;margin:0 auto;background:#ffffff;border-radius:18px;overflow:hidden;border:1px solid #e2e8f0;box-shadow:0 12px 32px rgba(15,23,42,0.08)">
    <tr>
      <td style="padding:28px 28px 24px;background:linear-gradient(135deg,#4c0519 0%,#9f1239 58%,#be123c 100%);color:#ffffff">
        <div style="display:inline-block;padding:5px 11px;border-radius:999px;background:rgba(255,255,255,0.16);border:1px solid rgba(253,224,71,0.45);color:#fde68a;font-size:11px;font-weight:700;letter-spacing:0.08em;text-transform:uppercase">{e_badge}</div>
        <h1 style="margin:12px 0 4px;font-size:24px;font-weight:800;letter-spacing:-0.02em;color:#ffffff">UDAAN : HIGH FIVE</h1>
        <p style="margin:0;color:rgba(255,255,255,0.85);font-size:13px">Jaisalmer · Official Registration Confirmation</p>
      </td>
    </tr>
    <tr>
      <td style="padding:26px 28px">
        <div style="display:inline-block;padding:5px 12px;border-radius:999px;background:#ecfdf5;color:#047857;font-size:12px;font-weight:700;margin-bottom:14px">✓ PAYMENT VERIFIED &amp; SEAT CONFIRMED</div>
        <h2 style="margin:0 0 10px;font-size:19px;color:#0f172a">Dear {e_name},</h2>
        <p style="margin:0 0 20px;font-size:14.5px;line-height:1.65;color:#334155">{e_body_html}</p>

        <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:14px;padding:16px 18px;margin-bottom:18px">
          <tr>
            <td style="padding:8px 0;color:#64748b;font-size:13px">Pass ID</td>
            <td style="padding:8px 0;text-align:right;color:#0f172a;font-family:monospace;font-weight:700;font-size:14px">{e_pass}</td>
          </tr>
          <tr>
            <td style="padding:10px 0;border-top:1px solid #e2e8f0;color:#64748b;font-size:13px">Registration Slab</td>
            <td style="padding:10px 0;border-top:1px solid #e2e8f0;text-align:right;color:#9f1239;font-weight:700;font-size:14px">{e_slab}</td>
          </tr>
          <tr>
            <td style="padding:10px 0;border-top:1px solid #e2e8f0;color:#64748b;font-size:13px">Verified Amount</td>
            <td style="padding:10px 0;border-top:1px solid #e2e8f0;text-align:right;color:#047857;font-weight:800;font-size:16px">{e_amount}</td>
          </tr>
          <tr>
            <td style="padding:10px 0;border-top:1px solid #e2e8f0;color:#64748b;font-size:13px">Zone</td>
            <td style="padding:10px 0;border-top:1px solid #e2e8f0;text-align:right;color:#0f172a;font-weight:600;font-size:13px">{e_zone}</td>
          </tr>
          <tr>
            <td style="padding:10px 0;border-top:1px solid #e2e8f0;color:#64748b;font-size:13px">Food Preference</td>
            <td style="padding:10px 0;border-top:1px solid #e2e8f0;text-align:right;color:#0f172a;font-weight:600;font-size:13px">{e_food}</td>
          </tr>
          {club_row}
        </table>

        <div style="padding:13px 16px;border-radius:12px;background:#fffbeb;border:1px solid #fde68a;color:#92400e;font-size:13px;line-height:1.55">
          <strong>Check-in Reminder:</strong> Please carry a valid Photo ID and mention Pass ID <strong>{e_pass}</strong> at the venue welcome desk.
        </div>

        <p style="margin:22px 0 0;font-size:13.5px;color:#475569">
          See you soon,<br>
          <strong style="color:#0f172a">Team UDAAN : HIGH FIVE</strong>
        </p>
        <div style="margin-top:16px;padding-top:12px;border-top:1px dashed #e2e8f0;font-size:11px;color:#64748b;text-align:center">
          Parthiv Patel | AI &amp; Software Developer | Founder : @KAVIQ
        </div>
      </td>
    </tr>
  </table>
</body>
</html>"""

    return {"subject": subject, "textBody": text_body, "htmlBody": html_body}


def send_payment_confirmation(registration_id: int) -> bool:
    with db_conn() as con:
        row = con.execute(
            """
            SELECT r.*, s.name AS slab_name, s.price AS slab_price,
                   s.email_badge, s.email_subject, s.email_body
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            WHERE r.id = ?
            """,
            (registration_id,),
        ).fetchone()
    if not row:
        raise ValueError("Registration not found.")

    available = sorted(configured_sources(), key=lambda x: not (x[1] == row["slab_name"]))
    if available:
        _, _, script_url, token = available[0]
    else:
        script_url = get_setting("google_script_url").strip()
        token = get_setting("google_script_token").strip()
    if not script_url or not token:
        raise ValueError("Connect at least one Google Apps Script Web App before sending confirmation emails.")
    if not (row["email"] or "").strip():
        raise ValueError("Participant email is missing. Add an email address before sending confirmation.")

    mail_parts = build_confirmation_email(row)
    sender_email = get_invoice_settings()["sender_email"]
    response = requests.post(
        script_url,
        json={
            "token": token,
            "action": "send_confirmation",
            "to": row["email"].strip(),
            "replyTo": sender_email,
            "senderEmail": sender_email,
            "participantName": row["name"],
            "slab": row["slab_name"],
            "amount": row["amount"],
            "registrationId": row["id"],
            "subject": mail_parts["subject"],
            "textBody": mail_parts["textBody"],
            "htmlBody": mail_parts["htmlBody"],
        },
        timeout=35,
    )
    response.raise_for_status()
    payload = response.json()
    if not payload.get("ok"):
        raise ValueError(payload.get("error", "Email service returned an error."))
    return True


def extract_drive_file_id(url: str) -> str | None:
    if not url:
        return None
    for pat in (
        r"/file/d/([A-Za-z0-9_-]{10,})",
        r"[?&]id=([A-Za-z0-9_-]{10,})",
        r"/d/([A-Za-z0-9_-]{10,})",
    ):
        m = re.search(pat, url)
        if m:
            return m.group(1)
    return None


def _guess_ext_from_mime_or_name(ctype: str, name: str = "") -> str:
    low_type = (ctype or "").lower()
    if "png" in low_type:
        return "png"
    if "jpeg" in low_type or "jpg" in low_type:
        return "jpg"
    if "webp" in low_type:
        return "webp"
    if "pdf" in low_type:
        return "pdf"
    if "." in name:
        cand = name.rsplit(".", 1)[1].lower()
        if cand in ALLOWED_EXTENSIONS:
            return cand
    return "png"


def fetch_drive_proof(rid: int) -> str:
    """Download a Google Drive proof image/PDF locally (and into DB) for inline preview & OCR."""
    with db_conn() as con:
        row = con.execute(
            """
            SELECT r.id, r.payment_file, r.payment_file_url, s.name AS slab_name
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            WHERE r.id = ?
            """,
            (rid,),
        ).fetchone()
    if not row:
        raise LookupError("Registration not found.")
    if row["payment_file"]:
        return row["payment_file"]

    drive_url = (row["payment_file_url"] or "").strip()
    file_id = extract_drive_file_id(drive_url)
    if not file_id:
        raise ValueError("No valid Google Drive file link or local proof attached.")

    raw_bytes: bytes | None = None
    ext = "png"
    ctype = ""

    # 1. Preferred: fetch via connected Apps Script (works on private Form upload folders).
    sources = sorted(configured_sources(), key=lambda x: not (x[1] == row["slab_name"]))
    for _, _, script_url, token in sources:
        try:
            resp = requests.post(
                script_url,
                json={"token": token, "action": "fetch_file", "fileId": file_id},
                timeout=25,
            )
            if resp.ok:
                data = resp.json()
                if data.get("ok") and data.get("base64"):
                    raw_bytes = base64.b64decode(data["base64"])
                    ctype = str(data.get("mimeType") or "")
                    ext = _guess_ext_from_mime_or_name(ctype, str(data.get("name") or ""))
                    break
        except Exception:
            continue

    # 2. Fallback: direct public Drive download URL if link sharing is public.
    if raw_bytes is None:
        try:
            dl = requests.get(
                f"https://drive.google.com/uc?export=download&id={file_id}",
                timeout=20,
                allow_redirects=True,
            )
            dl_type = (dl.headers.get("Content-Type") or "").lower()
            if dl.ok and (dl_type.startswith("image/") or "pdf" in dl_type):
                raw_bytes = dl.content
                ctype = dl_type
                ext = _guess_ext_from_mime_or_name(ctype)
        except Exception:
            pass

    if not raw_bytes:
        raise ValueError(
            "Drive proof is private. Update static/google_apps_script.gs in your Google Sheet's Apps Script "
            "(run authorizeServices & redeploy), or upload the screenshot directly below."
        )

    saved_name = save_upload_bytes(raw_bytes, ext, ctype)
    with db_conn() as con:
        con.execute("UPDATE registrations SET payment_file = ? WHERE id = ?", (saved_name, rid))
    publish_event("proof_cached", "Drive payment proof fetched", scope="payments", extra={"id": rid})
    return saved_name


def _find_tesseract_cmd() -> str | None:
    for candidate in (
        shutil.which("tesseract"),
        r"C:\Program Files\Tesseract-OCR\tesseract.exe",
        r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
        "/usr/bin/tesseract",
        "/usr/local/bin/tesseract",
    ):
        if candidate and Path(candidate).exists():
            return str(candidate)
    return None


def _preprocess_ocr_image(img: Any) -> Any:
    """Normalize dark-mode screenshots and upscale small text for higher OCR accuracy."""
    from PIL import Image, ImageOps, ImageStat

    gray = ImageOps.grayscale(img.convert("RGB"))
    if gray.width < 1100:
        scale = min(3.0, 1400.0 / max(1, gray.width))
        gray = gray.resize((int(gray.width * scale), int(gray.height * scale)), Image.Resampling.LANCZOS)
    mean_luma = ImageStat.Stat(gray).mean[0]
    if mean_luma < 120:
        gray = ImageOps.invert(gray)
    return gray


def apply_ocr_text(rid: int, text: str) -> dict[str, Any]:
    """Parse amount and 12-digit UTR from OCR text and persist results."""
    with db_conn() as con:
        row = con.execute("SELECT * FROM registrations WHERE id = ?", (rid,)).fetchone()
        slab_prices = {
            int(s["price"])
            for s in con.execute("SELECT price FROM slabs WHERE price IS NOT NULL").fetchall()
        }
    if not row:
        raise LookupError("Registration not found.")

    expected = row["amount"]
    known_prices = set(slab_prices) | {6777}
    if expected is not None:
        known_prices.add(int(expected))

    raw_matches = re.findall(
        r"(?:₹|INR|Rs\.?)\s*(\d[\d,]*(?:\.\d{1,2})?)|\b(\d{1,2},\d{3}(?:\.\d{2})?)\b",
        text,
        re.I,
    )
    prefixed_candidates: set[int] = set()
    unprefixed_candidates: set[int] = set()
    for a, b in raw_matches:
        val_str = (a or b).replace(",", "")
        try:
            val = int(float(val_str))
            if val <= 0:
                continue
            if a:
                prefixed_candidates.add(val)
            else:
                unprefixed_candidates.add(val)
        except ValueError:
            pass

    # Tesseract frequently misreads the Indian Rupee glyph '₹' as '2' or '7' before comma-formatted amounts
    # (e.g. '₹6,255' -> '26,255' or '₹6,555' -> '26,555'). Correct this when suffix matches a known slab price.
    def _fix_rupee_glyph_prefix(items: set[int]) -> set[int]:
        fixed: set[int] = set()
        for val in items:
            s = str(val)
            if val not in known_prices and len(s) >= 5 and s[0] in ("2", "7"):
                stripped = int(s[1:])
                if stripped in known_prices:
                    fixed.add(stripped)
                    continue
            fixed.add(val)
        return fixed

    candidates = _fix_rupee_glyph_prefix(prefixed_candidates) | _fix_rupee_glyph_prefix(unprefixed_candidates)

    if not candidates and expected:
        plain_nums = {
            int(float(n.replace(",", "")))
            for n in re.findall(r"\b(\d{3,6}(?:\.\d{1,2})?)\b", text)
        }
        if expected in plain_nums:
            candidates.add(expected)
        else:
            for n in plain_nums:
                s = str(n)
                if len(s) >= 5 and s[0] in ("2", "7") and int(s[1:]) == expected:
                    candidates.add(expected)
                    break

    detected: int | None = None
    if expected and expected in candidates:
        detected = expected
    elif len(candidates) == 1:
        detected = next(iter(candidates))
    elif candidates:
        # Prefer known slab prices if one matches cleanly, else plausible registration fees (>= 500)
        slab_hits = [c for c in candidates if c in known_prices]
        if len(slab_hits) == 1:
            detected = slab_hits[0]
        else:
            plausible = [c for c in candidates if 500 <= c <= 200000]
            if len(plausible) == 1:
                detected = plausible[0]

    phone_digits_12 = normalize_phone_digits(row["phone"] or "")
    m = re.search(
        r"(?:UTR|UPI(?:\s*(?:Ref|Reference|transaction|txn))?(?:\s*(?:ID|No\.?))?|Ref(?:erence)?(?:\s*No\.?)?)\D{0,25}(\d{12})\b",
        text,
        re.I,
    )
    utr = m.group(1) if m else None
    if not utr:
        for cand in re.findall(r"\b(\d{12})\b", text):
            if cand != phone_digits_12:
                utr = cand
                break

    with db_conn() as con:
        dup = (
            con.execute(
                "SELECT id FROM registrations WHERE ocr_reference = ? AND id != ?",
                (utr, rid),
            ).fetchone()
            if utr
            else None
        )
        if dup:
            status = f"Duplicate UTR warning: matches UDAAN-{dup['id']:04d}"
        elif detected is not None and expected is not None and detected != expected:
            status = f"Amount mismatch: read ₹{detected:,} vs ₹{expected:,}"
        elif detected is not None:
            status = "Amount read, verify transaction"
        elif utr:
            status = "UTR read, verify amount manually"
        else:
            status = "Unclear screenshot, verify manually"

        # An unreadable scan must never wipe a UTR already entered by the delegate or finance team.
        saved_utr = utr or row["ocr_reference"] or None
        con.execute(
            "UPDATE registrations SET ocr_amount = ?, ocr_reference = ?, ocr_status = ? WHERE id = ?",
            (detected, saved_utr, status, rid),
        )

    publish_event("payment_ocr", status, scope="payments", extra={"id": rid})
    has_issue = bool(dup or (detected is None and not utr) or (expected and detected is not None and detected != expected))
    category = "error" if has_issue else "success"
    return {
        "ok": not has_issue,
        "message": status,
        "category": category,
        "fallback": None,
        "row": {
            "ocr_amount": detected,
            "ocr_reference": saved_utr,
            "ocr_status": status,
        },
    }


def run_payment_ocr(rid: int, ocr_text: str | None = None) -> dict[str, Any]:
    """Run OCR on local or Drive-hosted proof; signals browser OCR fallback if Tesseract binary is absent."""
    if ocr_text is not None:
        return apply_ocr_text(rid, ocr_text)

    with db_conn() as con:
        row = con.execute("SELECT * FROM registrations WHERE id = ?", (rid,)).fetchone()
    if not row:
        raise LookupError("Registration not found.")

    filename = row["payment_file"]
    if not filename:
        if not row["payment_file_url"]:
            return {
                "ok": False,
                "message": "No payment screenshot attached yet. Upload one below to run OCR.",
                "category": "error",
                "fallback": None,
            }
        try:
            filename = fetch_drive_proof(rid)
        except Exception as exc:
            return {
                "ok": False,
                "message": str(exc),
                "category": "error",
                "fallback": None,
            }

    if filename.lower().endswith(".pdf"):
        return {
            "ok": False,
            "message": "PDF proof cannot be scanned directly by image OCR; please inspect the PDF manually.",
            "category": "error",
            "fallback": None,
        }

    loaded = get_uploaded_file(filename)
    if not loaded:
        return {
            "ok": False,
            "message": "Uploaded payment file could not be found.",
            "category": "error",
            "fallback": None,
        }
    raw_bytes, _ = loaded

    tesseract_cmd = _find_tesseract_cmd()
    if not tesseract_cmd:
        return {
            "ok": False,
            "message": "Running in-browser OCR…",
            "category": "info",
            "fallback": "browser_ocr",
            "image_url": f"/uploads/{filename}",
        }

    try:
        from PIL import Image
        import pytesseract

        pytesseract.pytesseract.tesseract_cmd = tesseract_cmd
        img = _preprocess_ocr_image(Image.open(io.BytesIO(raw_bytes)))
        text = pytesseract.image_to_string(img)
        return apply_ocr_text(rid, text)
    except ImportError:
        return {
            "ok": False,
            "message": "Running in-browser OCR…",
            "category": "info",
            "fallback": "browser_ocr",
            "image_url": f"/uploads/{filename}",
        }
    except Exception as exc:
        return {
            "ok": False,
            "message": f"OCR could not process this file: {exc}",
            "category": "error",
            "fallback": None,
        }


_LAN_CACHE_LOCK = threading.Lock()
_LAN_CACHE: dict[str, Any] = {"ts": 0.0, "ips": []}


def get_lan_ips() -> list[str]:
    """Return active private LAN IPv4 addresses suitable for iOS Wi-Fi access (cached 60s)."""
    now = time.monotonic()
    with _LAN_CACHE_LOCK:
        if _LAN_CACHE["ts"] > 0 and (now - float(_LAN_CACHE["ts"])) < 60.0:
            return list(_LAN_CACHE["ips"])

    ips: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(0.3)
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                ips.append(ip)
    except OSError:
        pass

    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            addr = info[4][0]
            try:
                ip_obj = ipaddress.ip_address(addr)
                if ip_obj.is_private and not ip_obj.is_loopback and not ip_obj.is_link_local:
                    if addr not in ips:
                        ips.append(addr)
            except ValueError:
                pass
    except OSError:
        pass

    with _LAN_CACHE_LOCK:
        _LAN_CACHE["ts"] = time.monotonic()
        _LAN_CACHE["ips"] = list(ips)
    return ips


def get_lan_urls(port: int) -> list[str]:
    return [f"http://{ip}:{port}" for ip in get_lan_ips()]


class TunnelManager:
    """Manager for launching cloudflared or ngrok quick tunnels for remote iOS HTTPS access."""

    CLOUDFLARED_WIN_URL = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._provider: str = ""
        self._public_url: str = ""
        self._status: str = "stopped"
        self._error: str = ""
        self._last_line: str = ""
        self._avail_cache: list[str] = []
        self._avail_ts: float = 0.0

    def _candidate_paths(self, tool: str) -> list[Path]:
        local_app = Path(os.environ.get("LOCALAPPDATA", "")) if os.environ.get("LOCALAPPDATA") else None
        bin_dir = ROOT / "bin"
        if tool == "cloudflared":
            paths = [
                bin_dir / "cloudflared.exe",
                Path(r"C:\Program Files (x86)\cloudflared\cloudflared.exe"),
                Path(r"C:\Program Files\cloudflared\cloudflared.exe"),
                Path(r"C:\ProgramData\chocolatey\bin\cloudflared.exe"),
                Path.home() / "scoop" / "shims" / "cloudflared.exe",
            ]
            if local_app:
                paths.append(local_app / "Microsoft" / "WinGet" / "Links" / "cloudflared.exe")
            return paths
        paths = [
            bin_dir / "ngrok.exe",
            Path(r"C:\Program Files\ngrok\ngrok.exe"),
            Path(r"C:\Program Files (x86)\ngrok\ngrok.exe"),
            Path(r"C:\ProgramData\chocolatey\bin\ngrok.exe"),
            Path.home() / "scoop" / "shims" / "ngrok.exe",
        ]
        if local_app:
            paths.append(local_app / "Microsoft" / "WinGet" / "Links" / "ngrok.exe")
        return paths

    def resolve_binary(self, tool: str) -> str | None:
        on_path = shutil.which(tool)
        if on_path:
            return on_path
        for candidate in self._candidate_paths(tool):
            if candidate.is_file():
                return str(candidate)
        return None

    def available_providers(self) -> list[str]:
        now = time.monotonic()
        if self._avail_ts > 0 and (now - self._avail_ts) < 60.0:
            return list(self._avail_cache)
        found = []
        for tool in ("cloudflared", "ngrok"):
            if self.resolve_binary(tool):
                found.append(tool)
        self._avail_cache = list(found)
        self._avail_ts = time.monotonic()
        return found

    def install_cloudflared(self) -> str:
        existing = self.resolve_binary("cloudflared")
        if existing:
            return existing
        bin_dir = ROOT / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        target = bin_dir / "cloudflared.exe"
        with requests.get(self.CLOUDFLARED_WIN_URL, stream=True, timeout=60) as resp:
            resp.raise_for_status()
            tmp = target.with_suffix(".tmp")
            with open(tmp, "wb") as f:
                for chunk in resp.iter_content(chunk_size=1024 * 128):
                    if chunk:
                        f.write(chunk)
            tmp.replace(target)
        self._avail_ts = 0.0
        return str(target)

    def state(self, include_available: bool = True) -> dict[str, Any]:
        with self._lock:
            running = self._proc is not None and self._proc.poll() is None
            if not running and self._status in ("running", "starting"):
                self._status = "error" if self._error else "stopped"
                self._public_url = ""
            return {
                "running": running,
                "provider": self._provider,
                "url": self._public_url,
                "status": self._status,
                "error": self._error,
                "available": self.available_providers() if include_available else [],
            }

    def start(self, port: int, provider: str = "auto") -> dict[str, Any]:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return self.state()

            available = self.available_providers()
            if not available:
                self._status = "error"
                self._error = "Neither cloudflared nor ngrok was found on this computer."
                raise RuntimeError(self._error)

            chosen = provider if provider in available else available[0]
            exe_path = self.resolve_binary(chosen)
            if not exe_path:
                self._status = "error"
                self._error = f"Could not locate {chosen} executable."
                raise RuntimeError(self._error)

            self._provider = chosen
            self._public_url = ""
            self._error = ""
            self._last_line = ""
            self._status = "starting"

            if chosen == "cloudflared":
                cmd = [exe_path, "tunnel", "--url", f"http://127.0.0.1:{port}", "--no-autoupdate"]
                self._proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                threading.Thread(target=self._watch_cloudflared, daemon=True).start()
            else:
                cmd = [exe_path, "http", str(port), "--log=stdout"]
                self._proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                threading.Thread(target=self._watch_ngrok, daemon=True).start()

        # Wait up to 12s for trycloudflare / ngrok URL capture so UI updates immediately.
        deadline = time.time() + 12.0
        while time.time() < deadline:
            st = self.state()
            if st["url"] or st["status"] == "error" or not st["running"]:
                break
            time.sleep(0.25)
        return self.state()

    def _watch_cloudflared(self) -> None:
        proc = self._proc
        if not proc or not proc.stdout:
            return
        url_re = re.compile(r"https://[a-zA-Z0-9.-]+\.trycloudflare\.com")
        for line in proc.stdout:
            clean = line.strip()
            if clean:
                with self._lock:
                    self._last_line = clean
            m = url_re.search(line)
            if m:
                with self._lock:
                    self._public_url = m.group(0)
                    self._status = "running"
                publish_event("tunnel", f"Remote HTTPS tunnel active: {m.group(0)}", scope="account")
        rc = proc.wait()
        with self._lock:
            if self._proc is proc:
                if rc != 0 and not self._public_url:
                    self._error = self._last_line or f"cloudflared exited with code {rc}"
                    self._status = "error"
                else:
                    self._status = "stopped"
                self._public_url = ""

    def _watch_ngrok(self) -> None:
        proc = self._proc
        if not proc or not proc.stdout:
            return
        url_re = re.compile(r"url=(https://[^\s]+)")
        for line in proc.stdout:
            clean = line.strip()
            if clean:
                with self._lock:
                    self._last_line = clean
            m = url_re.search(line)
            if m:
                with self._lock:
                    self._public_url = m.group(1)
                    self._status = "running"
                publish_event("tunnel", f"Remote HTTPS tunnel active: {m.group(1)}", scope="account")
        rc = proc.wait()
        with self._lock:
            if self._proc is proc:
                if rc != 0 and not self._public_url:
                    self._error = self._last_line or f"ngrok exited with code {rc}"
                    self._status = "error"
                else:
                    self._status = "stopped"
                self._public_url = ""

    def stop(self) -> dict[str, Any]:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
            self._proc = None
            self._public_url = ""
            self._status = "stopped"
            self._error = ""
            self._last_line = ""
        publish_event("tunnel", "Remote tunnel stopped.", scope="account")
        return self.state()


tunnel_manager = TunnelManager()


def get_public_base_url(fallback_root: str = "", port: int = 5000) -> str:
    """Resolve the best external/QR URL: active quick tunnel > saved custom URL > request root > LAN URL."""
    t_state = tunnel_manager.state()
    if t_state["running"] and t_state["url"]:
        return t_state["url"].rstrip("/")

    custom = get_setting("public_base_url").strip().rstrip("/")
    if custom:
        return custom

    clean_fallback = (fallback_root or "").strip().rstrip("/")
    if clean_fallback and not any(
        h in clean_fallback for h in ("//127.0.0.1", "//localhost", "//0.0.0.0")
    ):
        return clean_fallback

    lan_urls = get_lan_urls(port)
    if lan_urls:
        return lan_urls[0]

    return clean_fallback or f"http://127.0.0.1:{port}"


def _pick_ttf_font(size: int, bold: bool = False) -> Any:
    from PIL import ImageFont

    candidates = (
        [
            r"C:\Windows\Fonts\segoeuib.ttf",
            r"C:\Windows\Fonts\arialbd.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        ]
        if bold
        else [
            r"C:\Windows\Fonts\segoeui.ttf",
            r"C:\Windows\Fonts\arial.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        ]
    )
    for path in candidates:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _pdf_font_supports(font: Any, ch: str) -> bool:
    """Return True if font actually renders a distinct non-tofu glyph for ch."""
    try:
        return list(font.getmask(ch)) != list(font.getmask("\ufffd"))
    except Exception:
        return False


def _pdf_safe_str(text: Any, supports_rupee: bool, supports_dot: bool = True) -> str:
    s = str(text if text is not None else "")
    if not supports_rupee:
        s = s.replace("₹", "Rs.")
    if not supports_dot:
        s = s.replace("·", "|").replace("—", "-")
    return s


def _pdf_pill_colors(val: str) -> tuple[str, str, str] | None:
    """Map status/zone/food tokens to crisp colorful pill (fill, text, border)."""
    low = val.strip().lower()
    if not low or low in ("—", "-", "none"):
        return None
    if low in ("paid", "received", "checked in", "kit given", "given", "issued", "boarded", "surplus", "yes"):
        return ("#dcfce7", "#15803d", "#86efac")
    if low in ("pending", "pledged", "waiting", "awaiting", "need kit", "no", "pending review"):
        return ("#fef3c7", "#b45309", "#fcd34d")
    if low in ("rejected", "unpaid", "deficit", "over budget", "over"):
        return ("#fee2e2", "#b91c1c", "#fca5a5")
    if low == "zone 1":
        return ("#e0e7ff", "#3730a3", "#a5b4fc")
    if low == "zone 2":
        return ("#e0f2fe", "#0369a1", "#7dd3fc")
    if low == "zone 3":
        return ("#f3e8ff", "#6d28d9", "#d8b4fe")
    if "jain" in low and len(low) <= 18:
        return ("#fef9c3", "#854d0e", "#fde047")
    if low == "regular":
        return ("#ecfdf5", "#065f46", "#6ee7b7")
    return None


def _fit_text_ellipsis(draw: Any, text: str, font: Any, max_w: float) -> str:
    if max_w <= 12:
        return ""
    if draw.textlength(text, font=font) <= max_w:
        return text
    ell = "..."
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if draw.textlength(text[:mid] + ell, font=font) <= max_w:
            lo = mid
        else:
            hi = mid - 1
    return (text[:lo].rstrip() + ell) if lo > 0 else text[:1]


def render_colorful_report_pdf(
    title: str,
    subtitle: str,
    headers: list[str],
    rows: list[list[Any]],
    *,
    kpi_cards: list[tuple[str, str, str]] | None = None,
    totals_row: list[Any] | None = None,
    col_weights: list[float] | None = None,
    pill_cols: set[int] | None = None,
    landscape: bool = True,
) -> io.BytesIO:
    """Render a crisp, infinite-zoom multi-page vector A4 PDF report with wrapping & @KAVIQ watermark."""
    from .pdf_report import render_vector_report_pdf

    return render_vector_report_pdf(
        title=title,
        subtitle=subtitle,
        headers=headers,
        rows=rows,
        kpi_cards=kpi_cards,
        totals_row=totals_row,
        col_weights=col_weights,
        pill_cols=pill_cols,
        landscape=landscape,
    )


def render_multi_section_pdf(
    title: str,
    subtitle: str,
    sections: list[dict[str, Any]],
    *,
    kpi_cards: list[tuple[str, str, str]] | None = None,
    records_label: str | None = None,
    landscape: bool = True,
    minimal: bool = True,
    colorful_accent: bool = False,
) -> io.BytesIO:
    """Render a multi-section vector A4 PDF report (Slab sections, Summary & Zone breakdown)."""
    from .pdf_report import render_multi_section_vector_pdf

    return render_multi_section_vector_pdf(
        title=title,
        subtitle=subtitle,
        sections=sections,
        kpi_cards=kpi_cards,
        records_label=records_label,
        landscape=landscape,
        minimal=minimal,
        colorful_accent=colorful_accent,
    )


def render_pass_receipt_png(row: dict[str, Any], pass_url: str = "") -> io.BytesIO:
    """Render a 2x Retina executive sapphire & ice official pass/receipt card PNG for WhatsApp/download."""
    import qrcode
    from PIL import Image, ImageDraw

    s = 2
    w, h = 1040 * s, 580 * s
    img = Image.new("RGB", (w, h), "#f1f5fb")
    draw = ImageDraw.Draw(img)

    # Top Sapphire Executive Band with crisp accent border
    draw.rectangle([(0, 0), (w, 178 * s)], fill="#0d2563")
    draw.rectangle([(0, 172 * s), (w, 178 * s)], fill="#2563eb")

    f_badge = _pick_ttf_font(18 * s, bold=True)
    f_brand = _pick_ttf_font(38 * s, bold=True)
    f_sub = _pick_ttf_font(20 * s, bold=False)
    f_name = _pick_ttf_font(36 * s, bold=True)
    f_label = _pick_ttf_font(17 * s, bold=True)
    f_val = _pick_ttf_font(23 * s, bold=True)
    f_amt = _pick_ttf_font(34 * s, bold=True)
    f_foot = _pick_ttf_font(16 * s, bold=False)

    # Gold Pill Badge (auto-sized width; festive crimson-gold for Santa's Special)
    slab_name = str(row.get("slab_name") or "UDAAN PASS")
    is_santa_slab = "santa" in slab_name.lower()
    badge_txt = f"{slab_name.upper()} · OFFICIAL PASS"
    badge_w = int(draw.textlength(badge_txt, font=f_badge)) + 36 * s
    badge_fill = "#9f1239" if is_santa_slab else "#1d4ed8"
    badge_outline = "#fda4af" if is_santa_slab else "#93c5fd"
    draw.rounded_rectangle([(44 * s, 26 * s), (max(240 * s, 44 * s + badge_w), 62 * s)], radius=18 * s, fill=badge_fill, outline=badge_outline, width=1 * s)
    draw.text((62 * s, 34 * s), badge_txt, fill="#fde68a", font=f_badge)

    draw.text((44 * s, 76 * s), "UDAAN : HIGH FIVE", fill="#ffffff", font=f_brand)
    draw.text((44 * s, 126 * s), "Jaisalmer Conference · Official Registration & Payment Receipt", fill="#c7d8ff", font=f_sub)

    status = str(row.get("payment_status") or "Pending")
    if status == "Paid":
        pill_bg, pill_fg, status_txt = "#dcfce7", "#15803d", "PAYMENT VERIFIED"
    elif status == "Rejected":
        pill_bg, pill_fg, status_txt = "#fee2e2", "#b91c1c", "PAYMENT REJECTED"
    else:
        pill_bg, pill_fg, status_txt = "#fef3c7", "#b45309", "VERIFICATION PENDING"
    st_w = int(draw.textlength(status_txt, font=f_badge)) + 40 * s
    draw.rounded_rectangle([(996 * s - st_w, 34 * s), (996 * s, 78 * s)], radius=22 * s, fill=pill_bg)
    draw.text((996 * s - st_w + 20 * s, 46 * s), status_txt, fill=pill_fg, font=f_badge)

    banner_path = STATIC_DIR / "udaan-banner.png"
    if banner_path.is_file():
        try:
            draw.rounded_rectangle([(824 * s, 88 * s), (996 * s, 162 * s)], radius=14 * s, fill="#06070c", outline="#f5c451", width=1 * s)
            b_img = Image.open(banner_path).convert("RGB")
            b_w = 156 * s
            b_h = max(20 * s, int(round(b_w * b_img.height / max(1, b_img.width))))
            if b_h > 64 * s:
                b_h = 64 * s
                b_w = int(round(b_h * b_img.width / max(1, b_img.height)))
            b_res = b_img.resize((b_w, b_h), Image.Resampling.LANCZOS)
            img.paste(b_res, (824 * s + (172 * s - b_w) // 2, 88 * s + (74 * s - b_h) // 2))
        except Exception:
            pass

    # White Card Surface
    draw.rounded_rectangle([(40 * s, 198 * s), (1000 * s, 540 * s)], radius=22 * s, fill="#ffffff", outline="#dbe5f2", width=2 * s)

    rid = int(row.get("id") or 1)
    pass_code = f"UDAAN-{rid:04d}"
    name_txt = str(row.get("name") or "Participant")[:32]
    guests = max(1, int(row.get("guest_count") or 1))
    amt_raw = row.get("amount")
    amt_str = f"INR {int(amt_raw):,}" if amt_raw is not None else "TBD"
    zone_txt = format_zone_label(row.get("zone"))
    food_txt = format_food_label(row.get("food"))
    if guests > 1 and row.get("partner_food"):
        food_txt = f"{food_txt} + {format_food_label(row.get('partner_food'))}"
    club_txt = str(row.get("home_club") or "—")[:26]
    phone_txt = str(row.get("phone") or "Unclaimed / TBD")
    utr_txt = str(row.get("ocr_reference") or row.get("payment_reference") or "—")

    draw.text((70 * s, 224 * s), pass_code, fill="#2563eb", font=f_badge)
    draw.text((70 * s, 250 * s), name_txt, fill="#0b1530", font=f_name)
    if guests > 1:
        partner_info = f" ({guests} Guests{(' · ' + row['partner_name']) if row.get('partner_name') else ''})"
        draw.text((70 * s, 294 * s), partner_info[:44], fill="#475569", font=f_sub)

    # Detail Grid Left Side
    fields = [
        ("SLAB & GUESTS", f"{slab_name} ({guests}x)"),
        ("ZONE", zone_txt),
        ("FOOD PREFERENCE", food_txt[:24]),
        ("HOME CLUB", club_txt),
        ("PHONE", phone_txt[:22]),
        ("UTR / REFERENCE", utr_txt[:22]),
    ]
    start_y = 334 * s
    for idx, (lbl, val) in enumerate(fields):
        col = idx % 2
        r_idx = idx // 2
        fx = (70 + col * 320) * s
        fy = start_y + r_idx * 60 * s
        draw.text((fx, fy), lbl, fill="#64748b", font=f_label)
        draw.text((fx, fy + 22 * s), val, fill="#0f172a", font=f_val)

    # Right Payment & QR Panel
    draw.rounded_rectangle([(726 * s, 224 * s), (972 * s, 514 * s)], radius=18 * s, fill="#f8fbff", outline="#dbe5f2", width=2 * s)
    draw.text((748 * s, 240 * s), "AMOUNT", fill="#64748b", font=f_label)
    draw.text((748 * s, 264 * s), amt_str, fill="#047857" if status == "Paid" else "#1d4ed8", font=f_amt)

    qr_target = pass_url or f"UDAAN:{pass_code}:{name_txt}"
    qr = qrcode.QRCode(box_size=10, border=2)
    qr.add_data(qr_target)
    qr.make(fit=True)
    qr_img = qr.make_image(fill_color="#0b1e4a", back_color="#ffffff").convert("RGB").resize((172 * s, 172 * s), Image.Resampling.NEAREST)
    img.paste(qr_img, (763 * s, 314 * s))
    draw.text((776 * s, 490 * s), "SCAN PASS / ID", fill="#64748b", font=f_foot)

    draw.text((44 * s, 548 * s), "Parthiv Patel | AI & Software Developer | Founder : @KAVIQ", fill="#64748b", font=f_foot)

    out = io.BytesIO()
    img.save(out, format="PNG", dpi=(192, 192))
    out.seek(0)
    return out


def batch_run_payment_ocr(limit: int = 25, patan_only: bool = False) -> dict[str, Any]:
    """Run OCR across unscanned registrations; uses server Tesseract or queues browser OCR tasks."""
    patan_clause = "AND COALESCE(r.is_patan, 0) IN (1, 2)" if patan_only else ""
    with db_conn() as con:
        pending_rows = con.execute(
            f"""
            SELECT r.*, s.name AS slab_name
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            WHERE r.payment_status != 'Rejected'
              {patan_clause}
              AND (r.payment_file IS NOT NULL OR (r.payment_file_url IS NOT NULL AND r.payment_file_url != ''))
              AND (r.ocr_status IS NULL OR r.ocr_status = '' OR r.ocr_status = 'Not run')
            ORDER BY r.id DESC
            LIMIT ?
            """,
            (max(1, min(100, limit)),),
        ).fetchall()

    tesseract_cmd = _find_tesseract_cmd()
    processed = 0
    ok_count = 0
    issue_count = 0
    browser_tasks: list[dict[str, Any]] = []
    errors: list[str] = []

    for row in pending_rows:
        rid = int(row["id"])
        if tesseract_cmd:
            try:
                res = run_payment_ocr(rid)
                processed += 1
                if res.get("ok"):
                    ok_count += 1
                else:
                    issue_count += 1
            except Exception as exc:
                issue_count += 1
                errors.append(f"UDAAN-{rid:04d}: {exc}")
            continue

        filename = row["payment_file"]
        if not filename and row["payment_file_url"]:
            try:
                filename = fetch_drive_proof(rid)
            except Exception as exc:
                errors.append(f"{row['name']}: {exc}")
                continue
        if filename and not str(filename).lower().endswith(".pdf"):
            browser_tasks.append(
                {
                    "id": rid,
                    "name": row["name"],
                    "image_url": f"/uploads/{filename}",
                    "post_ocr_url": f"/registrations/{rid}/ocr",
                }
            )

    if tesseract_cmd:
        return {
            "ok": True,
            "mode": "server",
            "processed": processed,
            "matched": ok_count,
            "issues": issue_count,
            "errors": errors[:5],
            "message": f"Batch OCR finished: {processed} scanned ({ok_count} clean, {issue_count} flagged).",
        }
    return {
        "ok": True,
        "mode": "browser",
        "tasks": browser_tasks,
        "errors": errors[:5],
        "message": (
            f"Queued {len(browser_tasks)} image proof(s) for instant browser OCR."
            if browser_tasks
            else "No unscanned image proofs ready for OCR."
        ),
    }


def reconcile_bank_statement_csv(csv_text: str) -> dict[str, Any]:
    """Match uploaded Indian bank/UPI CSV credits (UTR + INR) against registrations."""
    text = (csv_text or "").lstrip("\ufeff").strip()
    if not text:
        raise ValueError("Please upload or paste a bank statement CSV/TSV.")

    first_lines = [ln for ln in text.splitlines() if ln.strip()]
    sample = "\n".join(first_lines[:10])
    delimiter = "\t" if ("\t" in sample and sample.count("\t") >= sample.count(",")) else ","
    raw_rows = [r for r in csv.reader(io.StringIO(text), delimiter=delimiter) if any(str(c).strip() for c in r)]
    if not raw_rows:
        raise ValueError("No readable rows found in the uploaded bank statement.")

    # Locate optional table header row (bank exports often begin with 3-8 account metadata lines).
    header_idx = -1
    for idx, r in enumerate(raw_rows[:25]):
        joined = " ".join(str(c or "").strip().lower() for c in r)
        if any(k in joined for k in ("credit", "deposit", "narration", "description", "particulars", "utr", "ref")):
            if len([c for c in r if str(c).strip()]) >= 3:
                header_idx = idx
                break

    headers = [str(c or "").strip() for c in raw_rows[header_idx]] if header_idx >= 0 else []
    data_rows = raw_rows[header_idx + 1 :] if header_idx >= 0 else raw_rows

    credits: list[dict[str, Any]] = []
    seen_utr_amt: set[tuple[str, int]] = set()
    for row in data_rows:
        joined_row = " | ".join(str(c or "").strip() for c in row if str(c or "").strip())
        if not joined_row:
            continue

        credit_amt: int | None = None
        if headers:
            cr_raw = pick_cell(headers, row, "credit", "deposit", "cr amount", "deposit amt", "credited")
            dr_raw = pick_cell(headers, row, "debit", "withdrawal", "dr amount", "withdrawal amt")
            type_raw = pick_cell(headers, row, "cr/dr", "dr/cr", "debit/credit", "credit/debit", "type", "txn type").lower()
            amt_raw = pick_cell(headers, row, "amount", "txn amount", "transaction amount")
            cr_val = _parse_amount_cell(cr_raw, None)
            if cr_val:
                credit_amt = cr_val
            elif cr_val == 0 or _parse_amount_cell(dr_raw, 0):
                # Banks print 0.00 in the credit column for money going out.
                continue
            elif type_raw in {"dr", "debit", "d"} or re.search(r"^\(?-|dr\.?$", amt_raw.strip(), re.I):
                continue
            elif amt_raw:
                credit_amt = _parse_amount_cell(amt_raw, None)
            utr_cell = pick_cell(headers, row, "utr", "ref no", "chq./ref.no.", "reference", "transaction id", "txn id")
            narr_cell = pick_cell(headers, row, "narration", "description", "particulars", "remarks", "details") or joined_row
            date_cell = pick_cell(headers, row, "txn date", "value date", "date", "posted")
        else:
            utr_cell = ""
            narr_cell = joined_row
            date_cell = row[0].strip() if row else ""
            # Heuristic: scan numeric cells for plausible INR amounts if no header
            for cell in reversed(row):
                parsed = _parse_amount_cell(cell, None)
                if parsed and 500 <= parsed <= 500000:
                    credit_amt = parsed
                    break

        utr_match = re.search(r"\b(\d{12})\b", f"{utr_cell} {narr_cell}")
        utr = utr_match.group(1) if utr_match else ""
        if not credit_amt or credit_amt <= 0:
            # Try scanning row cells for explicit rupee-sized amounts if header had sparse cols
            for cell in row:
                parsed = _parse_amount_cell(cell, None)
                if parsed and 500 <= parsed <= 500000 and str(parsed) != utr:
                    credit_amt = parsed
                    break
        if not credit_amt or credit_amt <= 0 or not utr:
            continue
        if (utr, credit_amt) in seen_utr_amt:
            continue
        seen_utr_amt.add((utr, credit_amt))
        credits.append({"utr": utr, "amount": credit_amt, "date": date_cell, "narration": narr_cell[:140]})

    with db_conn() as con:
        regs = con.execute(
            """
            SELECT r.*, s.name AS slab_name
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            WHERE r.payment_status != 'Rejected'
            ORDER BY r.id DESC
            """
        ).fetchall()
        slabs = con.execute("SELECT id, name, price FROM slabs ORDER BY id").fetchall()

    price_to_slab = {int(s["price"]): {"id": int(s["id"]), "name": s["name"]} for s in slabs if s["price"]}
    utr_index: dict[str, list[dict[str, Any]]] = {}
    for r in regs:
        d = dict(r)
        found_utrs: set[str] = set()
        for fld in (d.get("ocr_reference"), d.get("payment_reference"), d.get("notes")):
            for m in re.findall(r"\b(\d{12})\b", str(fld or "")):
                found_utrs.add(m)
        for u in found_utrs:
            utr_index.setdefault(u, []).append(d)

    exact_matches: list[dict[str, Any]] = []
    amount_mismatches: list[dict[str, Any]] = []
    already_paid: list[dict[str, Any]] = []
    unmatched_credits: list[dict[str, Any]] = []
    matched_reg_ids: set[int] = set()

    for cr in credits:
        hits = utr_index.get(cr["utr"], [])
        if not hits:
            slab_hint = price_to_slab.get(cr["amount"])
            unmatched_credits.append({**cr, "suggested_slab": slab_hint})
            continue
        for reg in hits:
            rid = int(reg["id"])
            if rid in matched_reg_ids:
                continue
            matched_reg_ids.add(rid)
            entry = {**cr, "reg": reg}
            if reg["payment_status"] == "Paid":
                already_paid.append(entry)
            elif reg.get("amount") is None or int(reg["amount"]) == int(cr["amount"]):
                exact_matches.append(entry)
            else:
                amount_mismatches.append(entry)

    return {
        "total_credits": len(credits),
        "exact_matches": exact_matches,
        "amount_mismatches": amount_mismatches,
        "already_paid": already_paid,
        "unmatched_credits": unmatched_credits,
    }


_TABLE_COLUMNS: list[tuple[str, list[str]]] = [
    (
        "users",
        [
            "id", "username", "password_hash", "role", "is_active",
            "max_devices", "session_version", "display_name", "designation",
            "bio", "phone", "instagram_handle", "avatar_file",
        ],
    ),
    ("user_devices", ["id", "user_id", "token_hash", "device_label", "ip_addr", "status", "last_seen_at", "created_at"]),
    ("slabs", ["id", "name", "price", "is_open", "email_badge", "email_subject", "email_body"]),
    (
        "registrations",
        [
            "id", "name", "email", "phone", "slab_id", "amount", "payment_status",
            "payment_reference", "payment_file", "id_file", "notes", "room",
            "transport", "checked_in", "checked_in_at", "qr_token", "created_at",
            "home_club", "zone", "food", "payment_method", "source_key",
            "payment_file_url", "id_file_url", "email_sent_at", "ocr_amount",
            "ocr_reference", "ocr_status", "review_note", "guest_count",
            "partner_name", "partner_food", "kit_issued", "kit_issued_at",
            "boarded", "boarded_at", "is_patan",
        ],
    ),
    ("announcements", ["id", "title", "body", "created_at"]),
    (
        "expenses",
        [
            "id", "title", "category", "vendor", "amount", "payment_status",
            "payment_method", "expense_date", "notes", "receipt_file", "created_at",
        ],
    ),
    (
        "sponsorships",
        [
            "id", "sponsor_name", "tier", "contact_person", "phone", "amount",
            "payment_status", "payment_method", "utr_reference", "received_date",
            "notes", "receipt_file", "created_at",
        ],
    ),
    ("audit_logs", ["id", "actor", "action", "target", "details", "created_at"]),
    (
        "invoices",
        [
            "id", "invoice_no", "registration_id", "delegate_name", "email", "phone",
            "slab_key", "slab_label", "entry_count", "unit_price", "total_amount",
            "invoice_status", "payment_method", "utr_ref", "notes", "emailed_at",
            "emailed_to", "zone", "food", "partner_food", "invoice_file",
            "is_direct_entry", "created_by", "created_at",
        ],
    ),
    ("deleted_sources", ["key"]),
    ("app_settings", ["key", "value"]),
]


def export_backup_zip_bytes() -> io.BytesIO:
    mem = io.BytesIO()
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "udaan_hub.db"
        extra_files: list[tuple[str, bytes]] = []

        if not is_postgres():
            with db_conn() as src:
                dst = sqlite3.connect(copy)
                try:
                    src.backup(dst)
                finally:
                    dst.close()
        else:
            dst = sqlite3.connect(copy)
            try:
                init_sqlite_schema(dst)
                with db_conn() as src:
                    for table, cols in _TABLE_COLUMNS:
                        col_sql = ", ".join(cols)
                        placeholders = ", ".join("?" for _ in cols)
                        rows = src.execute(f"SELECT {col_sql} FROM {table}").fetchall()
                        for r in rows:
                            dst.execute(
                                f"INSERT INTO {table} ({col_sql}) VALUES ({placeholders})",
                                tuple(r[c] for c in cols),
                            )
                    file_rows = src.execute(
                        "SELECT filename, content_type, data, created_at FROM uploaded_files"
                    ).fetchall()
                    for fr in file_rows:
                        raw = bytes(fr["data"])
                        dst.execute(
                            "INSERT INTO uploaded_files (filename, content_type, data, created_at) VALUES (?, ?, ?, ?)",
                            (fr["filename"], fr["content_type"], raw, fr["created_at"]),
                        )
                        extra_files.append((fr["filename"], raw))
                dst.commit()
            finally:
                dst.close()

        with zipfile.ZipFile(mem, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(copy, copy.name)
            written: set[str] = set()
            for fname, raw in extra_files:
                z.writestr(f"uploads/{fname}", raw)
                written.add(fname)
            if UPLOAD_DIR.is_dir():
                for f in UPLOAD_DIR.iterdir():
                    if f.is_file() and f.name not in written:
                        z.write(f, f"uploads/{f.name}")

    mem.seek(0)
    return mem


def restore_backup_zip_file(zip_file: Any) -> None:
    import mimetypes

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        zip_path = tmp_path / "upload.zip"
        zip_file.save(zip_path)

        with zipfile.ZipFile(zip_path, "r") as z:
            for member in z.infolist():
                target_path = (tmp_path / member.filename).resolve()
                if not str(target_path).startswith(str(tmp_path.resolve())):
                    raise ValueError("Unsafe file path detected in backup archive.")
            z.extractall(tmp_path)

        db_candidate = tmp_path / "udaan_hub.db"
        if not db_candidate.is_file():
            raise ValueError("Backup ZIP does not contain udaan_hub.db.")

        src = sqlite3.connect(db_candidate)
        src.row_factory = sqlite3.Row
        try:
            tables = {
                r[0]
                for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if not {"registrations", "slabs", "users"}.issubset(tables):
                raise ValueError("Backup database is missing required UDAAN HUB tables.")

            if not is_postgres():
                with db_conn() as dst:
                    src.backup(dst)
            else:
                init_sqlite_schema(src)
                with db_conn() as dst:
                    for del_table in (
                        "invoices", "user_devices", "registrations", "slabs", "users",
                        "announcements", "expenses", "sponsorships", "audit_logs", "deleted_sources", "app_settings", "uploaded_files",
                    ):
                        dst.execute(f"DELETE FROM {del_table}")

                    for table, cols in _TABLE_COLUMNS:
                        if table not in tables:
                            continue
                        existing_src_cols = {
                            r[1] for r in src.execute(f"PRAGMA table_info({table})").fetchall()
                        }
                        use_cols = [c for c in cols if c in existing_src_cols]
                        col_sql = ", ".join(use_cols)
                        placeholders = ", ".join("?" for _ in use_cols)
                        for r in src.execute(f"SELECT {col_sql} FROM {table}").fetchall():
                            dst.execute(
                                f"INSERT INTO {table} ({col_sql}) VALUES ({placeholders})",
                                tuple(r[c] for c in use_cols),
                            )

                    if "uploaded_files" in tables:
                        for fr in src.execute(
                            "SELECT filename, content_type, data, created_at FROM uploaded_files"
                        ).fetchall():
                            dst.execute(
                                """
                                INSERT INTO uploaded_files (filename, content_type, data, created_at)
                                VALUES (?, ?, ?, ?)
                                ON CONFLICT(filename) DO UPDATE SET content_type = excluded.content_type, data = excluded.data
                                """,
                                (fr["filename"], fr["content_type"], bytes(fr["data"]), fr["created_at"]),
                            )

                    for seq_table in ("users", "user_devices", "slabs", "registrations", "announcements", "expenses", "sponsorships", "audit_logs", "invoices"):
                        dst.execute(
                            f"SELECT setval(pg_get_serial_sequence('{seq_table}', 'id'), "
                            f"COALESCE((SELECT MAX(id) FROM {seq_table}), 1), "
                            f"(SELECT COUNT(*) > 0 FROM {seq_table}))"
                        )
        finally:
            src.close()

        init_db()
        invalidate_settings_cache()

        restored_uploads = tmp_path / "uploads"
        if restored_uploads.is_dir():
            for item in restored_uploads.iterdir():
                if item.is_file():
                    safe_name = secure_filename(item.name)
                    if not safe_name:
                        continue
                    shutil.copy2(item, UPLOAD_DIR / safe_name)
                    if is_postgres():
                        ctype = mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
                        with db_conn() as dst:
                            dst.execute(
                                """
                                INSERT INTO uploaded_files (filename, content_type, data, created_at)
                                VALUES (?, ?, ?, ?)
                                ON CONFLICT(filename) DO UPDATE SET content_type = excluded.content_type, data = excluded.data
                                """,
                                (safe_name, ctype, item.read_bytes(), now_ist_iso()),
                            )


def find_sources_for_token(token: str) -> list[tuple[str, str, str, str]]:
    clean = (token or "").strip()
    if not clean:
        return []
    return [src for src in configured_sources() if secrets.compare_digest(src[3], clean)]


def _parse_amount_cell(raw: str, fallback: int | None) -> int | None:
    cleaned = re.sub(r"(?:₹|INR|Rs\.?|,|\s)", "", raw or "", flags=re.I)
    if not cleaned:
        return fallback
    try:
        val = int(float(cleaned))
        return val if val >= 0 else fallback
    except ValueError:
        return fallback


def _parse_payment_status_cell(raw: str, mode: str) -> str:
    if mode == "paid":
        return "Paid"
    if mode == "pending":
        return "Pending"
    val = (raw or "").strip().lower()
    if val in {"paid", "yes", "y", "verified", "approved", "completed", "complete", "done", "1", "true", "received"}:
        return "Paid"
    if val in {"rejected", "failed", "declined", "cancelled", "canceled"}:
        return "Rejected"
    return "Pending"


def import_registrations_csv(
    csv_text: str,
    default_slab_id: int | None = None,
    force_slab: bool = False,
    payment_mode: str = "csv",
) -> tuple[int, int]:
    """Import historical or external CSV/TSV registrations (including closed slabs like OG Gang)."""
    text = (csv_text or "").lstrip("\ufeff").strip()
    if not text:
        raise ValueError("Please upload a CSV file or paste rows to import.")

    first_line = text.splitlines()[0]
    delimiter = "\t" if ("\t" in first_line and first_line.count("\t") >= first_line.count(",")) else ","
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    rows = [r for r in reader if any(str(c).strip() for c in r)]
    if len(rows) < 2:
        raise ValueError("CSV must contain a header row and at least one data row.")

    headers = [str(h or "").strip() for h in rows[0]]
    imported = 0
    skipped = 0

    with db_conn() as con:
        slabs = con.execute("SELECT * FROM slabs ORDER BY id").fetchall()
        slabs_by_id = {int(s["id"]): s for s in slabs}
        slabs_by_name = {str(s["name"]).strip().lower(): s for s in slabs}
        fallback_slab = slabs_by_id.get(default_slab_id) if default_slab_id else (slabs[0] if slabs else None)
        if not fallback_slab:
            raise ValueError("No registration slabs found.")

        existing_keys: set[tuple[str, int]] = set()
        for er in con.execute("SELECT phone, slab_id FROM registrations").fetchall():
            norm = normalize_phone_digits(er["phone"])
            if norm:
                existing_keys.add((norm, int(er["slab_id"])))

        for values in rows[1:]:
            name = pick_cell(headers, values, "full name", "participant name", "name")
            phone = pick_cell(headers, values, "mobile number", "phone number", "phone", "contact number", "whatsapp")
            if not name or not phone:
                skipped += 1
                continue

            email = pick_cell(headers, values, "email address", "email", "e-mail")
            slab_cell = pick_cell(headers, values, "slab type", "slab", "category", "tier")
            chosen_slab = fallback_slab
            if not force_slab and slab_cell:
                matched = slabs_by_name.get(slab_cell.strip().lower())
                if matched:
                    chosen_slab = matched

            slab_id = int(chosen_slab["id"])
            norm_phone = normalize_phone_digits(phone)
            if norm_phone and (norm_phone, slab_id) in existing_keys:
                skipped += 1
                continue

            amount_raw = pick_cell(headers, values, "amount inr", "amount", "fee", "paid amount")
            amount = _parse_amount_cell(amount_raw, chosen_slab["price"])
            if not force_slab and amount == 6777 and "slab 2" not in str(chosen_slab["name"]).lower():
                s2_match = slabs_by_name.get("slab 2")
                if s2_match:
                    chosen_slab = s2_match
                    slab_id = int(chosen_slab["id"])
                    if norm_phone and (norm_phone, slab_id) in existing_keys:
                        skipped += 1
                        continue
            status_raw = pick_cell(headers, values, "payment status", "status", "paid")
            payment_status = _parse_payment_status_cell(status_raw, payment_mode)

            home_club = pick_cell(headers, values, "home club", "club")
            zone = pick_cell(headers, values, "zone")
            food = pick_cell(headers, values, "food preference", "food")
            payment_method = pick_cell(headers, values, "payment method", "mode of payment")
            room = pick_cell(headers, values, "room", "cottage")
            transport = pick_cell(headers, values, "transport", "bus", "pickup")
            notes = pick_cell(headers, values, "notes", "note", "remarks")
            utr = pick_cell(headers, values, "utr", "reference", "transaction id", "ref")
            payment_url = pick_cell(headers, values, "payment screenshot", "payment proof")
            id_url = pick_cell(headers, values, "id proof", "identity proof")
            partner_name = pick_cell(headers, values, "partner name", "companion name", "guest 2")
            partner_food = pick_cell(headers, values, "partner food", "guest 2 food", "second food")
            guest_count = 2 if "couple" in str(chosen_slab["name"]).lower() else 1
            is_patan_flag = 2 if "patan" in str(chosen_slab["name"]).lower() else 0
            created_at = pick_cell(headers, values, "timestamp", "created at", "date") or now_ist_iso()

            con.execute(
                """
                INSERT INTO registrations (
                    name, email, phone, slab_id, amount, payment_status,
                    payment_file_url, id_file_url, home_club, zone, food,
                    payment_method, room, transport, notes, ocr_reference,
                    source_key, qr_token, created_at, guest_count, partner_name, partner_food, is_patan
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name,
                    email,
                    phone,
                    slab_id,
                    amount,
                    payment_status,
                    payment_url,
                    id_url,
                    home_club,
                    zone,
                    food,
                    payment_method,
                    room,
                    transport,
                    notes,
                    utr or None,
                    f"csv:{slab_id}:{norm_phone or secrets.token_hex(4)}:{secrets.token_hex(4)}",
                    secrets.token_urlsafe(20),
                    created_at,
                    guest_count,
                    partner_name or None,
                    partner_food or None,
                    is_patan_flag,
                ),
            )
            if norm_phone:
                existing_keys.add((norm_phone, slab_id))
            imported += 1

    if imported:
        record_audit("CSV Import", "New form registration", f"{imported} imported", f"Skipped {skipped}")
        publish_event(
            "registration_imported",
            f"Imported {imported} registration(s) via CSV/Sheet.",
            scope="all",
            extra={"imported": imported},
        )
    return imported, skipped


def build_upi_uri(vpa: str, payee_name: str, amount: int | None, reg_id: int, name: str = "") -> str:
    """Build standard NPCI UPI intent link with fixed exact rupee amount."""
    from urllib.parse import quote

    clean_vpa = (vpa or "").strip()
    clean_pn = (payee_name or "UDAAN HIGH FIVE").strip()[:60]
    note = f"UDAAN-{int(reg_id):04d} {(name or '').strip()}".strip()[:50]
    parts = [
        f"pa={quote(clean_vpa)}",
        f"pn={quote(clean_pn)}",
        "cu=INR",
        f"tn={quote(note)}",
    ]
    if amount is not None and int(amount) > 0:
        parts.insert(2, f"am={int(amount)}")
    return "upi://pay?" + "&".join(parts)


def render_upi_qr_png(upi_uri: str, name: str, amount: int | None, reg_id: int, vpa: str) -> io.BytesIO:
    """Render crisp, WhatsApp-shareable UPI payment QR card with exact amount."""
    import qrcode
    from PIL import Image, ImageDraw

    w, h = 540, 660
    img = Image.new("RGB", (w, h), "#ffffff")
    draw = ImageDraw.Draw(img)

    draw.rectangle([(0, 0), (w, 122)], fill="#0d2563")
    draw.rectangle([(0, 118), (w, 122)], fill="#2563eb")

    f_title = _pick_ttf_font(26, bold=True)
    f_sub = _pick_ttf_font(17, bold=False)
    f_amt = _pick_ttf_font(34, bold=True)
    f_lbl = _pick_ttf_font(18, bold=True)
    f_foot = _pick_ttf_font(15, bold=False)

    draw.text((28, 22), "UDAAN : HIGH FIVE · UPI PAY", fill="#ffffff", font=f_title)
    draw.text((28, 60), f"UDAAN-{int(reg_id):04d} · {str(name or 'Participant')[:32]}", fill="#cbd5e1", font=f_sub)

    amt_str = f"INR {int(amount):,}" if amount is not None else "Amount TBD"
    aw = int(draw.textlength(amt_str, font=f_amt))
    draw.text(((w - aw) // 2, 144), amt_str, fill="#047857", font=f_amt)

    qr = qrcode.QRCode(box_size=8, border=2)
    qr.add_data(upi_uri)
    qr.make(fit=True)
    qr_img = qr.make_image(fill_color="#0b1e4a", back_color="#ffffff").convert("RGB").resize((360, 360))
    img.paste(qr_img, ((w - 360) // 2, 204))

    vpa_txt = f"UPI ID: {vpa}"
    vw = int(draw.textlength(vpa_txt, font=f_lbl))
    draw.text(((w - vw) // 2, 576), vpa_txt, fill="#0f172a", font=f_lbl)

    hint = "Scan with GPay, PhonePe, Paytm or any UPI app (Exact Amount Locked)"
    hw = int(draw.textlength(hint, font=f_foot))
    draw.text(((w - hw) // 2, 606), hint, fill="#64748b", font=f_foot)

    wm = "Parthiv Patel | AI & Software Developer | Founder : @KAVIQ"
    ww = int(draw.textlength(wm, font=f_foot))
    draw.text(((w - ww) // 2, 632), wm, fill="#475569", font=f_foot)

    out = io.BytesIO()
    img.save(out, format="PNG")
    out.seek(0)
    return out


def format_catering_report(breakdowns: dict[str, Any], total_heads: int, total_passes: int, paid_passes: int, pending_passes: int) -> str:
    """Build clean WhatsApp-ready catering summary grouped by Food preference and Zone."""
    foods = breakdowns.get("foods") or []
    matrix = breakdowns.get("matrix") or []
    lines = [
        "*UDAAN : HIGH FIVE — Hotel Catering Count*",
        f"Total Guests: {int(total_heads)} ({int(total_passes)} Passes · Paid: {int(paid_passes)}, Pending: {int(pending_passes)})",
        "",
        "*Food Totals:*",
    ]
    for f in foods:
        lines.append(f"• {f['label']}: {f['total']} (Paid: {f['paid']}, Pending: {f['pending']})")
    lines.append("")
    lines.append("*Zone × Food Matrix:*")
    for row in matrix:
        parts = [f"{f['label']} {row['cells'].get(f['label'], {}).get('total', 0)}" for f in foods]
        lines.append(f"• {row['label']} ({row['total']}): " + " | ".join(parts))
    return "\n".join(lines)


def save_avatar_upload(file: Any) -> str | None:
    """Validate, auto-orient, square-crop to 400x400 JPEG, and persist profile avatar."""
    from PIL import Image, ImageOps

    if not file or not getattr(file, "filename", ""):
        return None
    ext = file.filename.rsplit(".", 1)[-1].lower() if "." in file.filename else ""
    if ext not in {"png", "jpg", "jpeg", "webp"}:
        raise ValueError("Profile photo must be PNG, JPG, JPEG, or WEBP.")

    raw_bytes = file.read()
    if not raw_bytes:
        return None
    if len(raw_bytes) > 8 * 1024 * 1024:
        raise ValueError("Profile photo is too large. Maximum file size is 8 MB.")

    try:
        im = Image.open(io.BytesIO(raw_bytes))
        im = ImageOps.exif_transpose(im)
        if im.mode in ("RGBA", "LA", "P"):
            bg = Image.new("RGB", im.size, (255, 255, 255))
            rgba = im.convert("RGBA")
            bg.paste(rgba, mask=rgba.split()[3])
            im = bg
        else:
            im = im.convert("RGB")
        w, h = im.size
        side = max(1, min(w, h))
        left = (w - side) // 2
        top = (h - side) // 2
        im = im.crop((left, top, left + side, top + side))
        im = im.resize((400, 400), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        im.save(out, format="JPEG", quality=88, optimize=True)
        return save_upload_bytes(out.getvalue(), "jpg", "image/jpeg")
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("Could not read image file for profile photo.") from exc


DEFAULT_INVOICE_SENDER_EMAIL = "kaviqstudio17@gmail.com"
_INVALID_CONTACT_TOKENS = {"", "none", "null", "nan", "n/a", "na", "-", "--"}


def clean_contact_value(val: Any, *, maxlen: int = 160) -> str:
    """Return stripped contact text, converting 'None'/'null'/'N/A' placeholders into ''."""
    s = str(val if val is not None else "").strip()
    if s.lower() in _INVALID_CONTACT_TOKENS:
        return ""
    return s[:maxlen]


def get_invoice_settings() -> dict[str, Any]:
    """Return UDAAN Invoice Desk configuration with synced Hub defaults."""
    single_price = 6555
    couple_price = 14555
    slab_catalog: list[dict[str, Any]] = []
    try:
        with db_conn() as con:
            rows = con.execute("SELECT id, name, price, is_open FROM slabs ORDER BY id").fetchall()
        for r in rows:
            p = int(r["price"]) if r["price"] is not None else None
            slab_catalog.append({"id": int(r["id"]), "name": str(r["name"]), "price": p, "is_open": int(r["is_open"] or 0)})
            low = str(r["name"] or "").strip().lower()
            if p and "santa" not in low and "couple" in low:
                couple_price = p
            elif p and "santa" not in low and ("slab 1" in low or "early" in low):
                single_price = p
    except Exception:
        pass

    def _int_setting(key: str, fallback: int) -> int:
        raw = get_setting(key, "").strip()
        return int(raw) if raw.isdigit() and int(raw) > 0 else fallback

    hub_vpa = get_setting("upi_vpa", "").strip()
    hub_payee = get_setting("upi_payee_name", "").strip()
    sender_email = (
        get_setting("invoice_sender_email", "").strip()
        or os.environ.get("UDAAN_INVOICE_SENDER_EMAIL", "").strip()
        or DEFAULT_INVOICE_SENDER_EMAIL
    )
    smtp_pw_set = bool(
        get_setting("invoice_smtp_app_password", "").strip()
        or os.environ.get("UDAAN_SMTP_APP_PASSWORD", "").strip()
    )
    inv_script_url = get_setting("invoice_apps_script_url", "").strip()
    inv_script_token = get_setting("invoice_apps_script_token", "").strip()
    delivery_mode = (
        f"Gmail SMTP ({sender_email})"
        if smtp_pw_set
        else ("Dedicated Gmail Apps Script" if (inv_script_url and inv_script_token) else f"Apps Script (Reply-To {sender_email})")
    )
    return {
        "single_label": get_setting("invoice_single_label", "").strip() or "Not Early Slab",
        "single_price": _int_setting("invoice_single_price", single_price),
        "couple_label": get_setting("invoice_couple_label", "").strip() or "Do Dil, Ek Bill",
        "couple_price": _int_setting("invoice_couple_price", couple_price),
        "upi_vpa": get_setting("invoice_upi_vpa", "").strip() or hub_vpa or "paytm.s2ueqzc@pty",
        "upi_payee": get_setting("invoice_upi_payee", "").strip() or hub_payee or "Paytm",
        "organizer": get_setting("invoice_organizer", "").strip() or "Rotaract Club of Patan",
        "dates": get_setting("invoice_dates", "").strip() or "8–10 January 2027",
        "venue": get_setting("invoice_venue", "").strip() or "SKK The Fern Jaisal, Jaisalmer, Rajasthan, India",
        "logo_file": get_setting("invoice_logo_file", "").strip(),
        "qr_file": get_setting("invoice_qr_file", "").strip(),
        "sender_email": sender_email,
        "smtp_password_set": smtp_pw_set,
        "invoice_script_url": inv_script_url,
        "invoice_script_token_set": bool(inv_script_token),
        "delivery_mode": delivery_mode,
        "slab_catalog": slab_catalog,
    }


def generate_invoice_number(existing_count: int = 0) -> str:
    """Create unique boarding-pass invoice number UH5-YYMMDD-NNN-XXXX."""
    dt = datetime.fromisoformat(now_ist_iso())
    ymd = dt.strftime("%y%m%d")
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    rnd = "".join(alphabet[b % len(alphabet)] for b in os.urandom(4))
    return f"UH5-{ymd}-{existing_count + 1:03d}-{rnd}"


def render_invoice_static_qr_png(upi_vpa: str, payee_name: str, amount: int | None = None, note: str = "UDAAN: HIGH FIVE") -> io.BytesIO:
    """Generate clean UPI QR PNG when no static image has been uploaded yet."""
    import qrcode
    from urllib.parse import quote

    parts = [f"pa={quote(upi_vpa or 'paytm.s2ueqzc@pty')}", f"pn={quote(payee_name or 'Paytm')}", "cu=INR", f"tn={quote(note)}"]
    if amount and int(amount) > 0:
        parts.insert(2, f"am={int(amount)}")
    qr = qrcode.QRCode(box_size=10, border=2)
    qr.add_data("upi://pay?" + "&".join(parts))
    qr.make(fit=True)
    im = qr.make_image(fill_color="#15183b", back_color="#ffffff").convert("RGB")
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    buf.seek(0)
    return buf


def build_invoice_email(inv: Any, settings: dict[str, Any] | None = None, reg: Any = None) -> dict[str, str]:
    """Build golden-hour Jaisalmer boarding-pass HTML & plain-text email for Pending or Paid invoices."""
    cfg = settings or get_invoice_settings()
    inv_d = dict(inv)
    reg_d = dict(reg) if reg else {}

    inv_no = str(inv_d.get("invoice_no") or "UH5-INVOICE").strip()
    name = str(inv_d.get("delegate_name") or "Delegate").strip()
    slab_label = str(inv_d.get("slab_label") or "Not Early Slab").strip()
    slab_key = str(inv_d.get("slab_key") or "single").strip().lower()
    entries = max(1, int(inv_d.get("entry_count") or 1))
    total_amt = int(inv_d.get("total_amount") or 0)
    amt_str = f"₹{total_amt:,}"
    is_paid = str(inv_d.get("invoice_status") or "Pending").strip().lower() == "paid"
    utr = str(inv_d.get("utr_ref") or reg_d.get("ocr_reference") or "").strip()
    pay_mode = str(inv_d.get("payment_method") or reg_d.get("payment_method") or "UPI").strip()
    reg_id = inv_d.get("registration_id")
    pass_id = f"UDAAN-{int(reg_id):04d}" if reg_id else inv_no
    created_disp = format_ist_display(inv_d.get("created_at") or now_ist_iso())
    entries_label = (
        f"{entries} {'couples' if entries > 1 else 'couple'}"
        if "couple" in slab_key or "do dil" in slab_label.lower()
        else f"{entries} {'delegates' if entries > 1 else 'delegate'}"
    )
    organizer = cfg["organizer"]
    dates = cfg["dates"]
    venue = cfg["venue"]
    upi_vpa = cfg["upi_vpa"]
    upi_payee = cfg["upi_payee"]
    sender_email = str(cfg.get("sender_email") or DEFAULT_INVOICE_SENDER_EMAIL).strip()
    e_sender = html.escape(sender_email)

    if is_paid:
        subject = f"UDAAN : HIGH FIVE | Paid Invoice & Receipt ({inv_no})"
        badge_txt = "PAYMENT VERIFIED · PAID"
        stamp_bg, stamp_fg, stamp_border = "#ecfdf5", "#047857", "#10b981"
        amt_caption = "Amount Paid"
        intro_line = (
            f"Thank you! Your payment of {amt_str} for UDAAN : HIGH FIVE ({slab_label}) "
            f"has been verified and recorded under invoice {inv_no}."
        )
        foot_note = (
            f"Official Paid Invoice · Pass / Ref: {pass_id}"
            + (f" · UTR: {utr}" if utr else "")
            + f" · Verified via {pay_mode}"
        )
    else:
        subject = f"UDAAN : HIGH FIVE | Payment Pending Invoice ({inv_no})"
        badge_txt = "PAYMENT PENDING"
        stamp_bg, stamp_fg, stamp_border = "#fef2f2", "#9f1239", "#e11d48"
        amt_caption = "Amount Payable"
        intro_line = (
            f"Here is your delegate payment invoice ({inv_no}) for UDAAN : HIGH FIVE ({slab_label}). "
            f"Please transfer the exact amount {amt_str} via UPI to {upi_vpa} ({upi_payee}) "
            "and share your payment screenshot with the organising team."
        )
        foot_note = f"UPI ID: {upi_vpa} · Payee: {upi_payee} · Exact Amount: {amt_str}"

    text_body = (
        f"Dear {name},\n\n"
        f"{intro_line}\n\n"
        f"Invoice No.: {inv_no}\n"
        f"Date: {created_disp}\n"
        f"Event: UDAAN : HIGH FIVE ({dates})\n"
        f"Venue: {venue}\n"
        f"Slab: {slab_label} ({entries_label})\n"
        f"{amt_caption}: {amt_str}\n"
        f"Status: {badge_txt}\n"
        + (f"UTR / Reference: {utr}\n" if utr else "")
        + f"Reference ID: {pass_id}\n\n"
        f"Organizer: {organizer}\n"
        f"Official Billing Email: {sender_email}\n"
        f"\n{DEVELOPER_WATERMARK}\n"
    )

    e_name = html.escape(name)
    e_inv = html.escape(inv_no)
    e_slab = html.escape(slab_label)
    e_entries = html.escape(entries_label)
    e_amt = html.escape(amt_str)
    e_org = html.escape(organizer)
    e_dates = html.escape(dates)
    e_venue = html.escape(venue)
    e_created = html.escape(created_disp)
    e_pass = html.escape(pass_id)
    e_vpa = html.escape(upi_vpa)
    e_payee = html.escape(upi_payee)
    e_utr = html.escape(utr)
    e_mode = html.escape(pay_mode)
    e_zone = html.escape(str(inv_d.get("zone") or "Zone 3"))
    p_food_str = str(inv_d.get("partner_food") or "").strip()
    food_disp = str(inv_d.get("food") or "Regular") + (f" + {p_food_str}" if p_food_str else "")
    e_food = html.escape(food_disp)

    if is_paid:
        html_body = f"""<!doctype html>
<html>
<body style="margin:0;padding:24px 12px;background:#efe3c8;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;color:#1e1522">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:600px;margin:0 auto;background:#041e19;border-radius:18px;overflow:hidden;box-shadow:0 16px 40px rgba(4,30,25,.28)">
    <tr>
      <td style="padding:26px 28px;background:linear-gradient(180deg,#041e19 0%,#093b30 52%,#13684c 92%,#e7b94c 100%);color:#fbefd3">
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0">
          <tr>
            <td>
              <div style="font-size:11px;font-weight:700;letter-spacing:0.16em;text-transform:uppercase;color:#ffe28a">&#10022; ROYAL EDITION &middot; ALL-ACCESS VIP RECEIPT &#10022;</div>
              <h1 style="margin:6px 0 0;font-size:26px;font-weight:800;color:#ffffff">PATAN &#9992; JAISALMER</h1>
              <div style="margin-top:4px;font-size:12.5px;color:#fbefd3">{e_dates} &middot; {e_venue}</div>
            </td>
            <td style="text-align:right;vertical-align:top">
              <div style="font-size:11px;font-weight:700;text-transform:uppercase;color:#ffe28a">RECEIPT NO.</div>
              <div style="font-family:monospace;font-size:14px;font-weight:800;color:#ffffff">{e_inv}</div>
              <div style="margin-top:4px;font-size:11px;color:#d8cdea">{e_created}</div>
            </td>
          </tr>
        </table>
      </td>
    </tr>
    <tr>
      <td style="padding:20px 22px">
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#fffdf6;border-radius:14px;padding:22px 24px">
          <tr>
            <td style="padding-bottom:14px">
              <span style="display:inline-block;padding:5px 14px;border-radius:999px;background:{stamp_bg};color:{stamp_fg};border:1.5px solid {stamp_border};font-size:11.5px;font-weight:800;letter-spacing:0.06em">{badge_txt}</span>
              <div style="margin-top:12px;font-size:11px;font-weight:700;letter-spacing:0.14em;text-transform:uppercase;color:#8c6d32">CONFIRMED VIP DELEGATE</div>
              <h2 style="margin:3px 0 0;font-size:24px;font-weight:800;color:#052820">{e_name}</h2>
            </td>
          </tr>
          <tr>
            <td style="padding:14px 16px;background:#062c24;border-radius:10px;color:#fbefd3">
              <table role="presentation" width="100%" cellspacing="0" cellpadding="0">
                <tr>
                  <td>
                    <div style="font-size:10px;font-weight:700;letter-spacing:0.12em;text-transform:uppercase;color:#ffe28a">PASS CATEGORY</div>
                    <div style="font-size:15px;font-weight:700;color:#ffffff">{e_slab}</div>
                  </td>
                  <td style="text-align:center">
                    <div style="font-size:10px;font-weight:700;letter-spacing:0.12em;text-transform:uppercase;color:#ffe28a">ENTRIES</div>
                    <div style="font-size:15px;font-weight:700;color:#ffffff">{e_entries}</div>
                  </td>
                  <td style="text-align:right">
                    <div style="font-size:10px;font-weight:700;letter-spacing:0.12em;text-transform:uppercase;color:#ffe28a">{amt_caption.upper()}</div>
                    <div style="font-size:20px;font-weight:800;color:#ffe28a">{e_amt}</div>
                  </td>
                </tr>
              </table>
            </td>
          </tr>
          <tr>
            <td style="padding-top:16px">
              <table role="presentation" width="100%" cellspacing="0" cellpadding="0">
                <tr>
                  <td style="padding:10px 0;color:#6c5a63;font-size:13px">Official Pass ID</td>
                  <td style="padding:10px 0;text-align:right;color:#052820;font-family:monospace;font-weight:700;font-size:13px">{e_pass}</td>
                </tr>
                <tr>
                  <td style="padding:10px 0;border-top:1px solid #eadcc0;color:#6c5a63;font-size:13px">Conference Zone &amp; Meal</td>
                  <td style="padding:10px 0;border-top:1px solid #eadcc0;text-align:right;color:#052820;font-weight:700;font-size:13px">{e_zone} &middot; {e_food}</td>
                </tr>
                <tr>
                  <td style="padding:10px 0;border-top:1px solid #eadcc0;color:#6c5a63;font-size:13px">Payment Mode</td>
                  <td style="padding:10px 0;border-top:1px solid #eadcc0;text-align:right;color:#052820;font-weight:700;font-size:13px">{e_mode}</td>
                </tr>
                {f'<tr><td style="padding:10px 0;border-top:1px solid #eadcc0;color:#6c5a63;font-size:13px">UTR / Reference</td><td style="padding:10px 0;border-top:1px solid #eadcc0;text-align:right;color:#047857;font-family:monospace;font-weight:700;font-size:13px">{e_utr}</td></tr>' if utr else ''}
              </table>
            </td>
          </tr>
          <tr>
            <td style="padding-top:14px">
              <div style="padding:12px 14px;border-radius:10px;background:#ecfdf5;border-left:4px solid #047857;font-size:12.5px;line-height:1.55;color:#064e3b">
                {html.escape(foot_note)}<br>
                <span style="color:#047857">Official Desk: <strong>{e_sender}</strong></span>
              </div>
            </td>
          </tr>
        </table>
      </td>
    </tr>
    <tr>
      <td style="padding:10px 22px 16px;text-align:center;font-size:11px;color:#d8cdea">
        {html.escape(DEVELOPER_WATERMARK)} &middot; Billing: {e_sender}
      </td>
    </tr>
  </table>
</body>
</html>"""
    else:
        html_body = f"""<!doctype html>
<html>
<body style="margin:0;padding:24px 12px;background:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;color:#0f172a">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:580px;margin:0 auto;background:#ffffff;border-radius:14px;overflow:hidden;border:1px solid #e2e8f0;border-top:5px solid #4f46e5;box-shadow:0 8px 24px rgba(15,23,42,.08)">
    <tr>
      <td style="padding:24px 26px 18px;border-bottom:1px solid #e2e8f0">
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0">
          <tr>
            <td>
              <div style="font-size:11px;font-weight:700;letter-spacing:0.12em;text-transform:uppercase;color:#4f46e5">UDAAN : HIGH FIVE &middot; {e_org}</div>
              <h1 style="margin:6px 0 2px;font-size:22px;font-weight:800;color:#0f172a">Payment Invoice</h1>
              <div style="font-size:12.5px;color:#64748b">{e_dates} &middot; {e_venue}</div>
            </td>
            <td style="text-align:right;vertical-align:top">
              <span style="display:inline-block;padding:4px 10px;border-radius:999px;background:#fff7ed;color:#c2410c;border:1px solid #fdba74;font-size:10.5px;font-weight:800;letter-spacing:0.06em">PAYMENT PENDING</span>
              <div style="margin-top:8px;font-family:monospace;font-size:13px;font-weight:700;color:#0f172a">{e_inv}</div>
              <div style="font-size:11px;color:#64748b">{e_created}</div>
            </td>
          </tr>
        </table>
      </td>
    </tr>
    <tr>
      <td style="padding:22px 26px">
        <div style="font-size:11px;font-weight:700;letter-spacing:0.1em;text-transform:uppercase;color:#64748b">Billed To</div>
        <h2 style="margin:3px 0 14px;font-size:20px;font-weight:800;color:#0f172a">{e_name}</h2>

        <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:14px 16px;margin-bottom:18px">
          <tr>
            <td style="padding:6px 0;color:#64748b;font-size:13px">Pass Category</td>
            <td style="padding:6px 0;text-align:right;font-weight:700;color:#0f172a;font-size:13px">{e_slab} ({e_entries})</td>
          </tr>
          <tr>
            <td style="padding:8px 0;border-top:1px solid #e2e8f0;color:#64748b;font-size:13px">Zone &amp; Meal</td>
            <td style="padding:8px 0;border-top:1px solid #e2e8f0;text-align:right;font-weight:700;color:#0f172a;font-size:13px">{e_zone} &middot; {e_food}</td>
          </tr>
          <tr>
            <td style="padding:10px 0 2px;border-top:1px solid #cbd5e1;color:#0f172a;font-weight:700;font-size:14px">{amt_caption}</td>
            <td style="padding:10px 0 2px;border-top:1px solid #cbd5e1;text-align:right;color:#4f46e5;font-weight:800;font-size:21px">{e_amt}</td>
          </tr>
        </table>

        <div style="padding:14px 16px;border-radius:10px;background:#eef2ff;border:1px solid #c7d2fe;font-size:13px;line-height:1.55;color:#1e293b">
          <div style="font-weight:800;color:#312e81;margin-bottom:6px">Quick UPI Payment Details</div>
          <div>UPI ID: <strong style="font-family:monospace">{e_vpa}</strong></div>
          <div>Payee: <strong>{e_payee}</strong> &middot; Reference: <strong>{e_pass}</strong></div>
          <div style="margin-top:6px;color:#475569;font-size:12px">Please pay exact <strong>{e_amt}</strong> using the QR in the attached invoice PDF and share your payment screenshot with <strong>{e_sender}</strong> or the organising team.</div>
        </div>
      </td>
    </tr>
    <tr>
      <td style="padding:12px 26px 18px;border-top:1px solid #f1f5f9;text-align:center;font-size:11px;color:#64748b">
        {html.escape(DEVELOPER_WATERMARK)} &middot; Issued by {e_sender}
      </td>
    </tr>
  </table>
</body>
</html>"""

    return {"subject": subject, "textBody": text_body, "htmlBody": html_body, "sender_email": sender_email}


def _send_via_gmail_smtp(
    *,
    sender_email: str,
    app_password: str,
    to_email: str,
    subject: str,
    text_body: str,
    html_body: str,
    pdf_bytes: bytes | None = None,
    pdf_filename: str | None = None,
) -> None:
    """Send multipart HTML/text email (plus optional PDF) via Gmail SMTP SSL."""
    msg = EmailMessage()
    msg["From"] = formataddr(("Team UDAAN : HIGH FIVE", sender_email))
    msg["To"] = to_email
    msg["Reply-To"] = sender_email
    msg["Subject"] = subject
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")
    if pdf_bytes and pdf_filename:
        msg.add_attachment(
            pdf_bytes,
            maintype="application",
            subtype="pdf",
            filename=pdf_filename,
        )
    clean_pw = "".join(app_password.split())
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=25) as srv:
            srv.login(sender_email, clean_pw)
            srv.send_message(msg)
    except smtplib.SMTPAuthenticationError as exc:
        raise ValueError(
            f"Gmail SMTP login rejected for {sender_email}. Check your 16-character Gmail App Password in Mail & QR Setup "
            "(2-Step Verification must be ON on your Google Account)."
        ) from exc
    except OSError as exc:
        raise ValueError(f"Could not connect to Gmail SMTP (smtp.gmail.com:465): {exc}") from exc


def _resolve_email_transport(cfg: dict[str, Any]) -> tuple[str, str, str, str]:
    """Return (mode, transport_label, script_url, script_token) for outgoing invoice mail."""
    sender_email = str(cfg.get("sender_email") or DEFAULT_INVOICE_SENDER_EMAIL).strip()
    smtp_pw = (
        get_setting("invoice_smtp_app_password", "").strip()
        or os.environ.get("UDAAN_SMTP_APP_PASSWORD", "").strip()
    )
    if smtp_pw:
        return ("smtp", f"Gmail SMTP ({sender_email})", "", smtp_pw)

    inv_script_url = get_setting("invoice_apps_script_url", "").strip()
    inv_script_token = get_setting("invoice_apps_script_token", "").strip()
    if inv_script_url and inv_script_token:
        return ("script", "Dedicated Gmail Apps Script", inv_script_url, inv_script_token)

    available = configured_sources()
    if available:
        _, src_label, script_url, token = available[0]
    else:
        src_label = "Google Sheet"
        script_url = get_setting("google_script_url").strip()
        token = get_setting("google_script_token").strip()
    return ("script", f"Apps Script ({src_label} · Reply-To {sender_email})", script_url, token)


def _send_via_apps_script(
    *,
    script_url: str,
    token: str,
    sender_email: str,
    payload_body: dict[str, Any],
) -> None:
    """POST send_confirmation payload to Google Apps Script with clear diagnostics."""
    try:
        response = requests.post(script_url, json=payload_body, timeout=30)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise ValueError(f"Could not reach Google Apps Script mailer: {exc}") from exc

    raw_attr = getattr(response, "text", "")
    raw_text = raw_attr.strip() if isinstance(raw_attr, str) else ""
    if raw_text.startswith("<"):
        raise ValueError(
            "Google Apps Script returned a permission/login HTML page instead of JSON. "
            f"Either open Mail & QR Setup and add a 16-character Gmail App Password for {sender_email} (recommended), "
            "or redeploy Apps Script with Execute as: Me & Who has access: Anyone."
        )
    try:
        res_json = response.json()
    except Exception as exc:
        raise ValueError(
            f"Apps Script returned invalid response instead of JSON ({raw_text[:120]}). "
            f"Add a Gmail App Password for {sender_email} in Mail & QR Setup for reliable direct sending."
        ) from exc

    if not res_json.get("ok"):
        err = str(res_json.get("error") or "Email service returned an error.").strip()
        low = err.lower()
        if "unsupported action" in low:
            raise ValueError(
                "Your connected Google Apps Script uses an older script without email sending support. "
                f"Update it with static/google_apps_script.gs + run authorizeServices, OR paste a 16-char Gmail App Password for {sender_email} in Mail & QR Setup."
            )
        if "permission" in low or "mailapp" in low or "authorization" in low:
            raise ValueError(
                "Google Apps Script needs MailApp permission: open Extensions -> Apps Script -> select authorizeServices -> Run, then Deploy -> New version "
                f"(or paste a 16-char Gmail App Password for {sender_email} in Mail & QR Setup)."
            )
        raise ValueError(err)


def send_invoice_email(
    invoice_id: int,
    to_email: str | None = None,
    pdf_base64: str | None = None,
    pdf_filename: str | None = None,
) -> dict[str, Any]:
    """Send Paid or Pending invoice email via kaviqstudio17@gmail.com (Gmail SMTP or Apps Script)."""
    with db_conn() as con:
        inv = con.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
        if not inv:
            raise ValueError("Invoice not found.")
        reg = (
            con.execute("SELECT * FROM registrations WHERE id = ?", (inv["registration_id"],)).fetchone()
            if inv["registration_id"]
            else None
        )

    target_email = (
        clean_contact_value(to_email)
        or clean_contact_value(inv["email"])
        or (clean_contact_value(reg["email"]) if reg else "")
    )
    if not target_email or "@" not in target_email:
        raise ValueError("Delegate email address is missing or invalid.")

    cfg = get_invoice_settings()
    sender_email = str(cfg.get("sender_email") or DEFAULT_INVOICE_SENDER_EMAIL).strip()
    mail_parts = build_invoice_email(inv, settings=cfg, reg=reg)

    safe_delegate = "".join(ch if ch.isalnum() else "_" for ch in str(inv["delegate_name"] or "Delegate")).strip("_")[:28] or "Delegate"
    default_fname = f"{safe_delegate}-{inv['invoice_no']}.pdf"
    clean_b64 = ""
    att_name = ""
    att_bytes: bytes | None = None
    if pdf_base64:
        clean_b64 = str(pdf_base64).split(",", 1)[-1].strip()
        if clean_b64 and len(clean_b64) <= 6_500_000:
            att_name = secure_filename(pdf_filename or default_fname) or default_fname
            try:
                att_bytes = base64.b64decode(clean_b64, validate=False)
            except Exception:
                att_bytes = None
                clean_b64 = ""

    # Fallback / Default crisp server-side Vector PDF (~5 KB) so emails NEVER miss their PDF or stall on browser canvas
    if not att_bytes:
        try:
            from .pdf_report import render_single_invoice_vector_pdf

            inv_dict = dict(inv)
            inv_dict["email"] = target_email
            att_bytes = render_single_invoice_vector_pdf(inv_dict, settings=cfg).getvalue()
            att_name = secure_filename(pdf_filename or default_fname) or default_fname
            clean_b64 = base64.b64encode(att_bytes).decode("ascii")
        except Exception:
            att_bytes = None
            clean_b64 = ""

    mode, transport_used, script_or_empty, secret_val = _resolve_email_transport(cfg)
    if mode == "smtp":
        _send_via_gmail_smtp(
            sender_email=sender_email,
            app_password=secret_val,
            to_email=target_email,
            subject=mail_parts["subject"],
            text_body=mail_parts["textBody"],
            html_body=mail_parts["htmlBody"],
            pdf_bytes=att_bytes,
            pdf_filename=att_name or None,
        )
    else:
        script_url, token = script_or_empty, secret_val
        if not script_url or not token:
            raise ValueError(
                f"Add a 16-character Gmail App Password for {sender_email} in Mail & QR Setup (recommended) "
                "or connect a Google Apps Script Web App before mailing invoices."
            )

        payload_body: dict[str, Any] = {
            "token": token,
            "action": "send_confirmation",
            "to": target_email,
            "replyTo": sender_email,
            "senderEmail": sender_email,
            "participantName": inv["delegate_name"],
            "slab": inv["slab_label"],
            "amount": inv["total_amount"],
            "registrationId": inv["registration_id"] or inv["invoice_no"],
            "subject": mail_parts["subject"],
            "textBody": mail_parts["textBody"],
            "htmlBody": mail_parts["htmlBody"],
        }
        if clean_b64 and att_name:
            payload_body["attachmentBase64"] = clean_b64
            payload_body["attachmentName"] = att_name

        _send_via_apps_script(
            script_url=script_url,
            token=token,
            sender_email=sender_email,
            payload_body=payload_body,
        )

    sent_at = now_ist_iso()
    with db_conn() as con:
        con.execute(
            """
            UPDATE invoices
            SET emailed_at = ?,
                emailed_to = ?,
                email = CASE WHEN LOWER(TRIM(COALESCE(email, ''))) IN ('', 'none', 'null', 'nan', 'n/a', '-') THEN ? ELSE email END
            WHERE id = ?
            """,
            (sent_at, target_email, target_email, invoice_id),
        )
    return {
        "emailed_at": sent_at,
        "emailed_to": target_email,
        "emailed_from": sender_email,
        "transport": transport_used,
        "subject": mail_parts["subject"],
        "attached_pdf": bool(att_bytes),
    }


def send_test_invoice_email(to_email: str | None = None) -> dict[str, Any]:
    """Send a crisp test invoice email (with sample Vector PDF) to verify active delivery."""
    cfg = get_invoice_settings()
    sender_email = str(cfg.get("sender_email") or DEFAULT_INVOICE_SENDER_EMAIL).strip()
    target = clean_contact_value(to_email) or sender_email
    if not target or "@" not in target:
        raise ValueError("Enter a valid recipient email address for the test email.")

    sample_inv = {
        "id": 0,
        "invoice_no": "UH5-TEST-001",
        "delegate_name": "Parthiv Patel (Test)",
        "email": target,
        "phone": "",
        "slab_key": "single",
        "slab_label": cfg["single_label"],
        "entry_count": 1,
        "unit_price": int(cfg["single_price"]),
        "total_amount": int(cfg["single_price"]),
        "invoice_status": "Paid",
        "payment_method": "UPI",
        "utr_ref": "TEST-MAIL-CHECK",
        "zone": "Zone 3",
        "food": "Regular",
        "partner_food": "",
        "registration_id": None,
        "created_at": now_ist_iso(),
    }
    mail_parts = build_invoice_email(sample_inv, settings=cfg)
    subject = f"UDAAN : HIGH FIVE | Test Email Delivery Working ({cfg['delivery_mode']})"

    from .pdf_report import render_single_invoice_vector_pdf

    pdf_bytes = render_single_invoice_vector_pdf(sample_inv, settings=cfg).getvalue()
    pdf_name = "UDAAN-Test-Receipt.pdf"
    mode, transport_used, script_or_empty, secret_val = _resolve_email_transport(cfg)
    if mode == "smtp":
        _send_via_gmail_smtp(
            sender_email=sender_email,
            app_password=secret_val,
            to_email=target,
            subject=subject,
            text_body=mail_parts["textBody"],
            html_body=mail_parts["htmlBody"],
            pdf_bytes=pdf_bytes,
            pdf_filename=pdf_name,
        )
    else:
        script_url, token = script_or_empty, secret_val
        if not script_url or not token:
            raise ValueError(
                f"No active mailer configured yet. Add a 16-character Gmail App Password for {sender_email} in Mail & QR Setup and save."
            )
        _send_via_apps_script(
            script_url=script_url,
            token=token,
            sender_email=sender_email,
            payload_body={
                "token": token,
                "action": "send_confirmation",
                "to": target,
                "replyTo": sender_email,
                "senderEmail": sender_email,
                "participantName": sample_inv["delegate_name"],
                "slab": sample_inv["slab_label"],
                "amount": sample_inv["total_amount"],
                "registrationId": "TEST-001",
                "subject": subject,
                "textBody": mail_parts["textBody"],
                "htmlBody": mail_parts["htmlBody"],
                "attachmentBase64": base64.b64encode(pdf_bytes).decode("ascii"),
                "attachmentName": pdf_name,
            },
        )
    return {
        "emailed_to": target,
        "emailed_from": sender_email,
        "transport": transport_used,
        "subject": subject,
    }


def resolve_invoice_slab_id(con: Any, slab_key: str, slab_label: str, unit_price: int | None = None) -> int:
    """Resolve the best matching Hub slab ID so Dashboard & catering math count under the right slab."""
    slabs = con.execute("SELECT id, name, price FROM slabs ORDER BY id").fetchall()
    if not slabs:
        raise ValueError("No slabs configured in database.")
    low_lbl = f"{slab_key} {slab_label}".lower()
    if "couple" in low_lbl or "do dil" in low_lbl:
        for s in slabs:
            if "couple" in str(s["name"]).lower():
                return int(s["id"])
    if "og" in low_lbl:
        for s in slabs:
            if "og" in str(s["name"]).lower():
                return int(s["id"])
    if "slab 2" in low_lbl or int(unit_price or 0) == 6777 or "6777" in low_lbl:
        for s in slabs:
            if "slab 2" in str(s["name"]).lower():
                return int(s["id"])
    for s in slabs:
        if str(s["name"] or "").strip().lower() == str(slab_label or "").strip().lower():
            return int(s["id"])
    if unit_price:
        for s in slabs:
            if s["price"] is not None and int(s["price"]) == int(unit_price):
                return int(s["id"])
    for s in slabs:
        if "slab 1" in str(s["name"]).lower():
            return int(s["id"])
    return int(slabs[0]["id"])


def _split_couple_name(raw_name: str) -> tuple[str, str]:
    """Split 'A & B' or 'A, B' into (primary, partner); partner is empty for a single name."""
    name = str(raw_name or "").strip()
    sep = "&" if "&" in name else ","
    parts = [p.strip() for p in name.split(sep, 1)]
    if len(parts) == 2 and parts[0] and parts[1]:
        return parts[0], parts[1]
    return name, ""


def sync_invoice_to_registration(con: Any, inv_row: Any, create_if_missing: bool = True) -> int | None:
    """Create or sync a direct Hub registration row from an invoice so Dashboard totals recalculate automatically."""
    inv = dict(inv_row)
    inv_id = int(inv["id"])
    inv_no = str(inv["invoice_no"])
    reg_id = int(inv["registration_id"]) if inv.get("registration_id") else None
    is_paid = str(inv.get("invoice_status") or "Pending").strip() == "Paid"
    pay_status = "Paid" if is_paid else "Pending"
    total_amt = int(inv.get("total_amount") or 0)
    utr = str(inv.get("utr_ref") or "").strip()[:40]
    pay_method = str(inv.get("payment_method") or "UPI").strip()[:80]
    zone = format_zone_label(inv.get("zone") or "Zone 3")
    if zone == "Unassigned":
        zone = "Zone 3"
    food = (inv.get("food") or "").strip() or "Regular"
    p_food = (inv.get("partner_food") or "").strip()
    is_couple = "couple" in f"{inv.get('slab_key', '')} {inv.get('slab_label', '')}".lower() or "do dil" in str(inv.get("slab_label", "")).lower()
    entries = max(1, int(inv.get("entry_count") or 1))
    guests = entries * 2 if is_couple else entries

    if reg_id:
        existing_reg = con.execute("SELECT * FROM registrations WHERE id = ?", (reg_id,)).fetchone()
        if existing_reg:
            is_invoice_origin = str(existing_reg["source_key"] or "").startswith("invoice:")
            if is_invoice_origin:
                slab_id = resolve_invoice_slab_id(con, str(inv.get("slab_key") or ""), str(inv.get("slab_label") or ""), int(inv.get("unit_price") or 0))
                upd_name = str(inv.get("delegate_name") or "").strip() or existing_reg["name"]
                upd_partner = ""
                if is_couple:
                    upd_name, upd_partner = _split_couple_name(upd_name)
                upd_partner = upd_partner or existing_reg["partner_name"] or ""
                con.execute(
                    """
                    UPDATE registrations
                    SET name = ?, email = ?, phone = ?, slab_id = ?, amount = ?,
                        payment_status = ?, payment_method = ?, ocr_reference = ?,
                        zone = ?, food = ?, partner_name = ?, partner_food = ?, guest_count = ?,
                        payment_file = COALESCE(NULLIF(?, ''), payment_file)
                    WHERE id = ?
                    """,
                    (
                        upd_name,
                        inv.get("email") or existing_reg["email"],
                        inv.get("phone") or existing_reg["phone"],
                        slab_id,
                        total_amt,
                        pay_status,
                        pay_method,
                        utr or existing_reg["ocr_reference"],
                        zone,
                        food,
                        upd_partner or None,
                        p_food or existing_reg["partner_food"] or None,
                        guests,
                        inv.get("invoice_file") or "",
                        reg_id,
                    ),
                )
            else:
                # Linked existing registration (e.g. Google Form submission): update payment state & amount cleanly without clobbering their zone/food
                con.execute(
                    """
                    UPDATE registrations
                    SET payment_status = ?,
                        amount = CASE WHEN COALESCE(amount, 0) <= 0 THEN ? ELSE amount END,
                        payment_method = COALESCE(NULLIF(?, ''), payment_method),
                        ocr_reference = COALESCE(NULLIF(?, ''), ocr_reference)
                    WHERE id = ?
                    """,
                    (pay_status, total_amt, pay_method, utr, reg_id),
                )
            return reg_id

    if not create_if_missing:
        return None

    slab_id = resolve_invoice_slab_id(con, str(inv.get("slab_key") or ""), str(inv.get("slab_label") or ""), int(inv.get("unit_price") or 0))
    raw_name = str(inv.get("delegate_name") or "Delegate").strip()
    primary_name, partner_name = _split_couple_name(raw_name) if is_couple else (raw_name, "")

    source_key = f"invoice:{inv_no}"
    qr_token = secrets.token_urlsafe(12)
    created_at = str(inv.get("created_at") or now_ist_iso())
    note_txt = f"Direct Invoice Entry ({inv_no})" + (f" · {inv['notes']}" if inv.get("notes") else "")

    con.execute(
        """
        INSERT INTO registrations (
            name, email, phone, slab_id, amount, payment_status, payment_method,
            ocr_reference, ocr_status, payment_file, zone, food, guest_count,
            partner_name, partner_food, notes, source_key, qr_token, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            primary_name,
            (inv.get("email") or "").strip(),
            (inv.get("phone") or "").strip(),
            slab_id,
            total_amt,
            pay_status,
            pay_method,
            utr or None,
            f"Verified via Invoice {inv_no}" if utr else f"Invoice {inv_no}",
            inv.get("invoice_file") or None,
            zone,
            food,
            guests,
            partner_name or None,
            (p_food or food) if (is_couple and partner_name) else (p_food or None),
            note_txt[:450],
            source_key,
            qr_token,
            created_at,
        ),
    )
    new_reg = con.execute("SELECT id FROM registrations WHERE source_key = ?", (source_key,)).fetchone()
    if new_reg:
        new_rid = int(new_reg["id"])
        con.execute("UPDATE invoices SET registration_id = ?, is_direct_entry = 1 WHERE id = ?", (new_rid, inv_id))
        return new_rid
    return None


def extract_pdf_text_lightweight(raw_bytes: bytes) -> str:
    """Best-effort pure-Python text extractor for standard text PDFs (image PDFs fall back to OCR)."""
    import zlib

    chunks: list[str] = []
    # Decompress FlateDecode streams cleanly without requiring third-party C libraries
    for m in re.finditer(rb"stream[\r\n]+(.*?)[\r\n]+endstream", raw_bytes, re.S):
        stream_data = m.group(1)
        try:
            plain = zlib.decompress(stream_data)
        except Exception:
            plain = stream_data
        for lit in re.findall(rb"\(([^()]{1,180})\)\s*(?:Tj|'|\"|\])", plain):
            try:
                decoded = lit.decode("utf-8", errors="ignore")
                if any(c.isalnum() for c in decoded):
                    chunks.append(decoded)
            except Exception:
                pass
    return " ".join(chunks)


def parse_invoice_text(raw_text: str, filename: str = "", settings: dict[str, Any] | None = None) -> dict[str, Any]:
    """Parse delegate name, invoice no, slab, entries, INR amount, email, phone, and status from invoice text."""
    cfg = settings or get_invoice_settings()
    txt = str(raw_text or "")
    lines = [" ".join(ln.split()).strip() for ln in txt.splitlines() if ln.strip()]
    low = txt.lower()

    # 1. Invoice No (UH5-YYMMDD-NNN-XXXX or generic INV-...)
    inv_no = ""
    m_no = re.search(r"\b(UH5[-_][A-Z0-9]{4,8}[-_][A-Z0-9]{2,6}(?:[-_][A-Z0-9]{2,8})?)\b", txt, re.I)
    if m_no:
        inv_no = m_no.group(1).upper().replace("_", "-")
    else:
        m_no2 = re.search(r"Invoice\s*no\.?\s*[:#-]?\s*([A-Z0-9-]{6,24})", txt, re.I)
        if m_no2:
            inv_no = m_no2.group(1).strip()

    # 2. Payment Status
    invoice_status = "Pending"
    if ("payment pending" not in low) and (
        "paid · verified" in low
        or "payment verified" in low
        or "paid invoice" in low
        or "amount paid" in low
        or re.search(r"\bpayment\s+status\s*[:\-]?\s*paid\b", low)
    ):
        invoice_status = "Paid"

    # 3. Slab & Entries
    slab_key = "single"
    slab_label = cfg["single_label"]
    if "do dil" in low or "couple" in low or str(cfg["couple_price"]) in low:
        slab_key = "couple"
        slab_label = cfg["couple_label"]
    elif "og gang" in low or "6255" in txt or "6,255" in txt:
        slab_key = "custom"
        slab_label = "OG Gang"
    elif "slab 2" in low or "6777" in txt or "6,777" in txt:
        slab_key = "custom"
        slab_label = "Slab 2"
    elif "not early" in low or "slab 1" in low or "single" in low:
        slab_key = "single"
        slab_label = cfg["single_label"]

    entry_count = 1
    m_ent = re.search(r"\b(\d{1,2})\s*(?:couples?|delegates?)\b", low)
    if m_ent:
        try:
            entry_count = max(1, min(20, int(m_ent.group(1))))
        except ValueError:
            entry_count = 1

    # 4. Amount extraction (favor Amount payable / Amount paid / Rs / ₹ lines, exclude dates/phones/UTRs)
    amount: int | None = None
    m_key_amt = re.search(
        r"(?:amount\s+payable|amount\s+paid|payment\s+amount|total)\D{0,20}(?:₹|rs\.?|inr)?\s*([1-9]\d{0,2}(?:,\d{2,3})+|[1-9]\d{3,6})\b",
        txt,
        re.I,
    )
    if m_key_amt:
        val = int(m_key_amt.group(1).replace(",", ""))
        if 500 <= val <= 500000 and val not in (2025, 2026, 2027):
            amount = val
    if amount is None:
        # Fallback to OCR INR amount finder + known slab prices
        candidates: list[int] = []
        for m in re.finditer(r"(?:₹|rs\.?|inr)\s*([1-9]\d{0,2}(?:,\d{2,3})+|[1-9]\d{3,6})", txt, re.I):
            val = int(m.group(1).replace(",", ""))
            if 500 <= val <= 500000 and val not in (2025, 2026, 2027):
                candidates.append(val)
        if not candidates:
            for m in re.finditer(r"\b([1-9]\d{0,2},\d{3}(?:,\d{3})*)\b", txt):
                val = int(m.group(1).replace(",", ""))
                if 500 <= val <= 500000:
                    candidates.append(val)
        if candidates:
            known_unit = cfg["couple_price"] if slab_key == "couple" else cfg["single_price"]
            exact_mult = [c for c in candidates if known_unit > 0 and c % known_unit == 0]
            amount = exact_mult[0] if exact_mult else max(candidates)
    if amount is None:
        unit_def = cfg["couple_price"] if slab_key == "couple" else cfg["single_price"]
        amount = unit_def * entry_count

    unit_price = max(1, round(amount / entry_count))

    # 5. Delegate Name extraction (line after DELEGATES / DELEGATE or filename fallback like Chintan_Patel-Udaan.pdf)
    delegate_name = ""
    skip_words = ("conference delegate", "rotaract", "skk", "jaisalmer", "patan", "invoice", "slab", "price", "payment")
    for idx, ln in enumerate(lines):
        if re.fullmatch(r"delegates?\s*:?", ln, re.I):
            for nxt in lines[idx + 1 : idx + 4]:
                if len(nxt) >= 2 and not any(sw in nxt.lower() for sw in skip_words) and not nxt.replace(",", "").isdigit():
                    delegate_name = re.sub(r"[^A-Za-z0-9 &.,'-]", " ", nxt).strip()
                    delegate_name = " ".join(delegate_name.split())
                    if delegate_name:
                        break
            if delegate_name:
                break
        m_inline = re.match(r"^(?:delegates?|participant|name)\s*[:\-]\s*(.+)$", ln, re.I)
        if m_inline:
            cand = re.sub(r"[^A-Za-z0-9 &.,'-]", " ", m_inline.group(1)).strip()
            if len(cand) >= 2 and not any(sw in cand.lower() for sw in skip_words):
                delegate_name = " ".join(cand.split())
                break

    if not delegate_name and filename:
        stem = Path(filename).stem
        stem = re.sub(r"[-_ ]*udaan[-_ ]*(?:invoice)?$", "", stem, flags=re.I)
        cleaned = " ".join(re.sub(r"[_]+", " ", stem).split()).strip(" -")
        if len(cleaned) >= 2 and not cleaned.isdigit() and not cleaned.lower().startswith("uh5"):
            delegate_name = cleaned

    # 6. Email, Phone, UTR
    m_email = re.search(r"([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})", txt)
    email = m_email.group(1) if m_email else ""
    m_phone = re.search(r"(?:\+91[\s-]?)?\b([6-9]\d{9})\b", txt)
    phone = m_phone.group(1) if m_phone else ""
    utr_ref = ""
    m_utr = re.search(r"(?:utr|ref|txn|upi)[^0-9]{0,12}(\d{12})\b", txt, re.I)
    if m_utr:
        utr_ref = m_utr.group(1)

    return {
        "invoice_no": inv_no,
        "delegate_name": delegate_name[:120],
        "slab_key": slab_key,
        "slab_label": slab_label,
        "entry_count": entry_count,
        "unit_price": unit_price,
        "total_amount": amount,
        "invoice_status": invoice_status,
        "email": email,
        "phone": phone,
        "utr_ref": utr_ref,
        "zone": "Zone 3",
        "food": "Regular",
    }
