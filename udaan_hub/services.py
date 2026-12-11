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
import socket
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

import requests
from werkzeug.utils import secure_filename

from .config import ALLOWED_EXTENSIONS, ROOT, SLAB_SOURCES, UPLOAD_DIR
from .db import (
    DEFAULT_SLAB_EMAILS,
    db_conn,
    get_setting,
    init_db,
    init_sqlite_schema,
    invalidate_settings_cache,
    is_postgres,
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
                (name, ctype, raw_bytes, datetime.now().isoformat(timespec="seconds")),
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


def pick_cell(headers: list[Any], values: list[Any], *needles: str) -> str:
    """Find the first non-empty value whose header matches a requested label."""
    pairs = []
    for i, header in enumerate(headers or []):
        value = values[i] if i < len(values) else ""
        pairs.append((str(header or "").strip().lower(), str(value or "").strip()))

    for wanted in needles:
        w = wanted.lower()
        for header, value in pairs:
            if header == w and value:
                return value

    for wanted in needles:
        w = wanted.lower()
        for header, value in pairs:
            if w in header and value:
                return value
    return ""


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


def sync_one_google_sheet(source_key: str, slab_name: str, script_url: str, token: str) -> tuple[int, int]:
    response = requests.get(script_url, params={"token": token}, timeout=35)
    response.raise_for_status()
    payload = response.json()
    if not payload.get("ok"):
        raise ValueError(payload.get("error", "Google Apps Script returned an error."))

    headers = payload.get("headers", [])
    rows = payload.get("rows", [])
    imported = 0
    skipped = 0

    with db_conn() as con:
        slab = con.execute("SELECT * FROM slabs WHERE name = ?", (slab_name,)).fetchone()
        if not slab:
            return 0, len(rows)

        for item in rows:
            row_number = item.get("rowNumber")
            values = item.get("values", [])
            if not row_number:
                skipped += 1
                continue

            name = pick_cell(headers, values, "full name", "participant name", "name")
            phone = pick_cell(headers, values, "mobile number", "phone number", "phone", "contact number")
            email = pick_cell(headers, values, "email address", "email", "e-mail")
            home_club = pick_cell(headers, values, "home club", "club")
            zone = pick_cell(headers, values, "zone")
            food = pick_cell(headers, values, "food preference", "food")
            payment_method = pick_cell(headers, values, "payment method", "mode of payment")
            payment_url = pick_cell(headers, values, "payment screenshot", "payment proof")
            id_url = pick_cell(headers, values, "id proof", "identity proof")
            raw_ts = pick_cell(headers, values, "timestamp", "submitted at")
            timestamp = raw_ts or datetime.now().isoformat(timespec="seconds")

            if not name or not phone:
                skipped += 1
                continue

            mark = f"{raw_ts}|{phone}" if raw_ts else f"row:{row_number}|{phone}"
            legacy_mark = f"row:{row_number}"
            source_key_value = f"google:{source_key}:{mark}"
            legacy_source_key = f"google:{source_key}:{legacy_mark}"

            exists = con.execute(
                """
                SELECT 1 FROM registrations
                WHERE source_key = ?
                   OR source_key = ?
                   OR (source_key LIKE ? AND created_at = ? AND phone = ?)
                LIMIT 1
                """,
                (source_key_value, legacy_source_key, "google:%", raw_ts, phone),
            ).fetchone()
            deleted = con.execute(
                "SELECT 1 FROM deleted_sources WHERE key = ? OR key = ? LIMIT 1",
                (mark, legacy_mark),
            ).fetchone()

            if exists or deleted:
                skipped += 1
                continue

            con.execute(
                """
                INSERT INTO registrations (
                    name, email, phone, slab_id, amount, payment_status,
                    payment_file_url, id_file_url, home_club, zone, food,
                    payment_method, source_key, qr_token, created_at
                ) VALUES (?, ?, ?, ?, ?, 'Pending', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name,
                    email,
                    phone,
                    slab["id"],
                    slab["price"],
                    payment_url,
                    id_url,
                    home_club,
                    zone,
                    food,
                    payment_method,
                    source_key_value,
                    secrets.token_urlsafe(20),
                    timestamp,
                ),
            )
            imported += 1

    return imported, skipped


def sync_google_sheets(notify: bool = True) -> tuple[int, int]:
    sources = configured_sources()
    if not sources:
        raise ValueError("Connect at least one slab form under Google Sync settings.")
    total_imported = 0
    total_skipped = 0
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
            imported, skipped = sync_one_google_sheet(source_key, slab_name, script_url, token)
            total_imported += imported
            total_skipped += skipped
        except Exception as exc:
            errors.append(f"{slab_name}: {exc}")

    now_str = datetime.now().isoformat(timespec="seconds")
    set_setting("last_sync_at", now_str)

    if errors:
        msg = " | ".join(errors) + f" (Imported {total_imported}, skipped {total_skipped}.)"
        set_setting("last_sync_status", "warning")
        set_setting("last_sync_message", msg)
        if notify:
            publish_event("sync", msg, scope="sync")
        raise ValueError(msg)

    msg = f"Synced: {total_imported} new, {total_skipped} unchanged"
    set_setting("last_sync_status", "ok")
    set_setting("last_sync_message", msg)
    if notify and total_imported > 0:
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
        z_label = format_zone_label(r["zone"])
        f_label = format_food_label(r["food"])
        is_paid = 1 if r["payment_status"] == "Paid" else 0
        is_pending = 1 if r["payment_status"] == "Pending" else 0
        is_checked = 1 if r["checked_in"] else 0

        z_entry = zone_map.setdefault(
            z_label, {"label": z_label, "total": 0, "paid": 0, "pending": 0, "checked_in": 0}
        )
        z_entry["total"] += 1
        z_entry["paid"] += is_paid
        z_entry["pending"] += is_pending
        z_entry["checked_in"] += is_checked

        f_entry = food_map.setdefault(
            f_label, {"label": f_label, "total": 0, "paid": 0, "pending": 0, "checked_in": 0}
        )
        f_entry["total"] += 1
        f_entry["paid"] += is_paid
        f_entry["pending"] += is_pending
        f_entry["checked_in"] += is_checked

        cell = matrix_map.setdefault(z_label, {}).setdefault(
            f_label, {"total": 0, "paid": 0, "pending": 0, "checked_in": 0}
        )
        cell["total"] += 1
        cell["paid"] += is_paid
        cell["pending"] += is_pending
        cell["checked_in"] += is_checked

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
    raw_amount = row["amount"] if row["amount"] is not None else row.get("slab_price") if isinstance(row, dict) else None
    amount_str = f"₹{int(raw_amount):,}" if raw_amount is not None else "As per registration"
    zone_label = format_zone_label(row["zone"] if "zone" in row.keys() else "")
    food_label = format_food_label(row["food"] if "food" in row.keys() else "")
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
        "name": name,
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
        f"Dear {name},",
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
        ]
    )
    text_body = "\n".join(text_lines)

    e_name = html.escape(name)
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
    response = requests.post(
        script_url,
        json={
            "token": token,
            "action": "send_confirmation",
            "to": row["email"].strip(),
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
    known_prices = set(slab_prices)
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

        con.execute(
            "UPDATE registrations SET ocr_amount = ?, ocr_reference = ?, ocr_status = ? WHERE id = ?",
            (detected, utr, status, rid),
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
            "ocr_reference": utr,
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


_TABLE_COLUMNS: list[tuple[str, list[str]]] = [
    ("users", ["id", "username", "password_hash"]),
    ("slabs", ["id", "name", "price", "is_open", "email_badge", "email_subject", "email_body"]),
    (
        "registrations",
        [
            "id", "name", "email", "phone", "slab_id", "amount", "payment_status",
            "payment_reference", "payment_file", "id_file", "notes", "room",
            "transport", "checked_in", "checked_in_at", "qr_token", "created_at",
            "home_club", "zone", "food", "payment_method", "source_key",
            "payment_file_url", "id_file_url", "email_sent_at", "ocr_amount",
            "ocr_reference", "ocr_status", "review_note",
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
                        "registrations", "slabs", "users",
                        "announcements", "expenses", "deleted_sources", "app_settings", "uploaded_files",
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

                    for seq_table in ("users", "slabs", "registrations", "announcements", "expenses"):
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
                                (safe_name, ctype, item.read_bytes(), datetime.now().isoformat(timespec="seconds")),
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
            created_at = pick_cell(headers, values, "timestamp", "created at", "date") or datetime.now().isoformat(timespec="seconds")

            con.execute(
                """
                INSERT INTO registrations (
                    name, email, phone, slab_id, amount, payment_status,
                    payment_file_url, id_file_url, home_club, zone, food,
                    payment_method, room, transport, notes, ocr_reference,
                    source_key, qr_token, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                ),
            )
            if norm_phone:
                existing_keys.add((norm_phone, slab_id))
            imported += 1

    if imported:
        publish_event(
            "registration_imported",
            f"Imported {imported} registration(s) via CSV/Sheet.",
            scope="all",
            extra={"imported": imported},
        )
    return imported, skipped
