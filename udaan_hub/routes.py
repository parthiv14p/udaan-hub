from __future__ import annotations

import csv
import io
import json
import queue
import re
import secrets
import shutil
import sqlite3
import tempfile
import zipfile
from datetime import datetime
from functools import wraps
from pathlib import Path
from typing import Any

import qrcode
from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    flash,
    jsonify,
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

from .config import SLAB_SOURCES, STATIC_DIR, UPLOAD_DIR, get_server_host_port
from .db import db_conn, delete_setting, get_setting, init_db, set_setting
from .realtime import broker, publish_event
from .services import (
    build_confirmation_email,
    build_group_breakdowns,
    export_backup_zip_bytes,
    find_sources_for_token,
    format_food_label,
    format_zone_label,
    get_lan_urls,
    get_public_base_url,
    get_uploaded_file,
    import_registrations_csv,
    legacy_connection_info,
    normalize_phone_digits,
    restore_backup_zip_file,
    run_payment_ocr,
    save_upload,
    send_payment_confirmation,
    source_config,
    sync_google_sheets,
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


def _attach_duplicate_flags(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    phone_counts: dict[str, int] = {}
    utr_counts: dict[str, int] = {}
    for item in rows:
        p = normalize_phone_digits(item.get("phone") or "")
        if p:
            phone_counts[p] = phone_counts.get(p, 0) + 1
        u = (item.get("ocr_reference") or "").strip()
        if u:
            utr_counts[u] = utr_counts.get(u, 0) + 1
    for item in rows:
        p = normalize_phone_digits(item.get("phone") or "")
        u = (item.get("ocr_reference") or "").strip()
        item["dup_phone"] = bool(p and phone_counts.get(p, 0) > 1)
        item["dup_utr"] = bool(u and utr_counts.get(u, 0) > 1)
    return rows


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
            if _is_json_request():
                return jsonify({"ok": False, "error": msg}), 400
            abort(400, msg)


@bp.app_context_processor
def inject_globals():
    _, port = get_server_host_port()
    badges = {"pending": 0, "total": 0, "checked_in": 0}
    if session.get("user_id"):
        try:
            with db_conn() as con:
                row = con.execute(
                    """
                    SELECT
                        COUNT(*) AS total,
                        COALESCE(SUM(CASE WHEN payment_status = 'Pending' THEN 1 ELSE 0 END), 0) AS pending,
                        COALESCE(SUM(CASE WHEN checked_in = 1 THEN 1 ELSE 0 END), 0) AS checked_in
                    FROM registrations
                    """
                ).fetchone()
                if row:
                    badges = {
                        "total": int(row["total"] or 0),
                        "pending": int(row["pending"] or 0),
                        "checked_in": int(row["checked_in"] or 0),
                    }
        except Exception:
            pass

    need_network_meta = request.endpoint in ("main.account", "main.google_sync", "main.passes", "main.desk")
    return {
        "csrf": csrf_token(),
        "now": datetime.now().strftime("%d %b %Y, %I:%M %p"),
        "badges": badges,
        "last_sync_at": get_setting("last_sync_at", ""),
        "last_sync_status": get_setting("last_sync_status", ""),
        "last_sync_message": get_setting("last_sync_message", ""),
        "tunnel_state": tunnel_manager.state(include_available=need_network_meta),
        "lan_urls": get_lan_urls(port) if need_network_meta else [],
        "public_url": get_public_base_url(request.url_root, port) if need_network_meta else "",
        "realtime_version": broker.version,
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


@bp.app_template_filter("zone_label")
def zone_label_filter(val: str | None) -> str:
    return format_zone_label(val)


@bp.app_template_filter("food_label")
def food_label_filter(val: str | None) -> str:
    return format_food_label(val)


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


@bp.route("/login", methods=["GET", "POST"])
def login():
    if session.get("user_id") and request.method == "GET":
        return redirect(url_for("main.dashboard"))
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        with db_conn() as con:
            user = con.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        if user and check_password_hash(user["password_hash"], password):
            session.clear()
            session.permanent = True
            session["user_id"] = user["id"]
            session["username"] = user["username"]
            session["csrf"] = secrets.token_urlsafe(24)
            nxt = request.args.get("next", "")
            safe = nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt
            return redirect(nxt if safe else url_for("main.dashboard"))
        flash("Incorrect username or password.", "error")
    return render_template("login.html")


@bp.get("/logout")
def logout():
    session.clear()
    return redirect(url_for("main.login"))


def _fetch_dashboard_payload() -> dict[str, Any]:
    with db_conn() as con:
        counts = con.execute(
            """
            SELECT
                COUNT(*) AS total,
                COALESCE(SUM(CASE WHEN payment_status = 'Paid' THEN 1 ELSE 0 END), 0) AS paid,
                COALESCE(SUM(CASE WHEN payment_status = 'Pending' THEN 1 ELSE 0 END), 0) AS pending,
                COALESCE(SUM(CASE WHEN payment_status = 'Rejected' THEN 1 ELSE 0 END), 0) AS rejected,
                COALESCE(SUM(CASE WHEN checked_in = 1 THEN 1 ELSE 0 END), 0) AS checked_in,
                COALESCE(SUM(CASE WHEN payment_status = 'Paid' THEN COALESCE(amount, 0) ELSE 0 END), 0) AS revenue,
                COALESCE(SUM(CASE WHEN payment_status != 'Rejected' THEN COALESCE(amount, 0) ELSE 0 END), 0) AS expected_revenue
            FROM registrations
            """
        ).fetchone()
        recent = con.execute(
            """
            SELECT r.*, s.name AS slab_name
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            ORDER BY r.id DESC
            LIMIT 8
            """
        ).fetchall()
        slabs = con.execute(
            """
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
            LEFT JOIN registrations r ON r.slab_id = s.id
            GROUP BY s.id, s.name, s.price, s.is_open, s.email_badge, s.email_subject, s.email_body
            ORDER BY s.id
            """
        ).fetchall()
        all_for_groups = con.execute(
            "SELECT zone, food, payment_status, checked_in FROM registrations"
        ).fetchall()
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
    expenses_total = int(exp_summary["exp_total"] or 0) if exp_summary else 0
    expenses_paid = int(exp_summary["exp_paid"] or 0) if exp_summary else 0
    expenses_pending = int(exp_summary["exp_pending"] or 0) if exp_summary else 0
    expenses_count = int(exp_summary["exp_count"] or 0) if exp_summary else 0
    net_balance = revenue_val - expenses_total
    margin_pct = round((net_balance / revenue_val) * 100, 1) if revenue_val > 0 else 0.0
    exp_cat_list = [{"category": str(c["category"]), "total": int(c["total"] or 0)} for c in exp_cats]

    return {
        "total": int(counts["total"] or 0),
        "paid": int(counts["paid"] or 0),
        "pending": int(counts["pending"] or 0),
        "rejected": int(counts["rejected"] or 0),
        "checked_in": int(counts["checked_in"] or 0),
        "revenue": revenue_val,
        "expected_revenue": expected_rev_val,
        "expenses_total": expenses_total,
        "expenses_paid": expenses_paid,
        "expenses_pending": expenses_pending,
        "expenses_count": expenses_count,
        "net_balance": net_balance,
        "margin_pct": margin_pct,
        "expense_categories": exp_cat_list,
        "recent_expenses": [dict(e) for e in recent_expenses],
        "recent": [dict(r) for r in recent],
        "slabs": slab_list,
        "notices": [dict(n) for n in notices],
        "zone_breakdown": breakdowns["zones"],
        "food_breakdown": breakdowns["foods"],
        "zone_food_matrix": breakdowns["matrix"],
        "chart_payload": {
            "total": int(counts["total"] or 0),
            "paid": int(counts["paid"] or 0),
            "pending": int(counts["pending"] or 0),
            "revenue": revenue_val,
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


@bp.get("/registrations")
@login_required
def registrations():
    q = request.args.get("q", "").strip()
    status_filter = request.args.get("status", "").strip()
    zone_filter = request.args.get("zone", "").strip()
    food_filter = request.args.get("food", "").strip()
    slab_filter = request.args.get("slab", "").strip()
    group_by = request.args.get("group", "").strip()
    if group_by not in {"", "zone", "food", "slab"}:
        group_by = ""

    with db_conn() as con:
        rows = con.execute(
            """
            SELECT r.*, s.name AS slab_name
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            WHERE (LOWER(r.name) LIKE LOWER(?) OR LOWER(r.email) LIKE LOWER(?) OR LOWER(r.phone) LIKE LOWER(?) OR LOWER(COALESCE(r.home_club, '')) LIKE LOWER(?))
            ORDER BY r.id DESC
            """,
            (f"%{q}%", f"%{q}%", f"%{q}%", f"%{q}%"),
        ).fetchall()
        slab_rows = con.execute("SELECT * FROM slabs ORDER BY id").fetchall()

    normalized: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        item["zone_label"] = format_zone_label(item.get("zone"))
        item["food_label"] = format_food_label(item.get("food"))
        normalized.append(item)
    _attach_duplicate_flags(normalized)

    breakdowns = build_group_breakdowns(rows)
    filtered_rows = [
        item
        for item in normalized
        if (not zone_filter or item["zone_label"].lower() == zone_filter.lower())
        and (not food_filter or item["food_label"].lower() == food_filter.lower())
        and (not slab_filter or str(item["slab_name"]).lower() == slab_filter.lower())
    ]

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
        )
        for k in ordered_keys:
            members = groups_dict[k]
            grouped_sections.append(
                {
                    "label": k,
                    "rows": members,
                    "paid": sum(1 for m in members if m["payment_status"] == "Paid"),
                    "pending": sum(1 for m in members if m["payment_status"] == "Pending"),
                }
            )

    slabs_summary = [
        {
            "name": s["name"],
            "price": s["price"],
            "total": sum(1 for item in normalized if item["slab_name"] == s["name"]),
            "paid": sum(1 for item in normalized if item["slab_name"] == s["name"] and item["payment_status"] == "Paid"),
        }
        for s in slab_rows
    ]

    return render_template(
        "registrations.html",
        rows=filtered_rows,
        slabs=slab_rows,
        slabs_summary=slabs_summary,
        q=q,
        status_filter=status_filter,
        zone_filter=zone_filter,
        food_filter=food_filter,
        slab_filter=slab_filter,
        group_by=group_by,
        grouped_sections=grouped_sections,
        zones_summary=breakdowns["zones"],
        foods_summary=breakdowns["foods"],
        zone_food_matrix=breakdowns["matrix"],
    )


@bp.route("/registrations/import", methods=["GET", "POST"])
@login_required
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
def registration_form(rid: int | None = None):
    with db_conn() as con:
        row = con.execute("SELECT * FROM registrations WHERE id = ?", (rid,)).fetchone() if rid else None
        slabs = con.execute("SELECT * FROM slabs ORDER BY id").fetchall()
    if rid and not row:
        abort(404)

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip()
        phone = request.form.get("phone", "").strip()
        slab_id = request.form.get("slab_id", type=int)
        home_club = request.form.get("home_club", "").strip()
        zone = request.form.get("zone", "").strip()
        food = request.form.get("food", "").strip()
        payment_method = request.form.get("payment_method", "").strip()
        room = request.form.get("room", "").strip() if "room" in request.form else (row["room"] or "" if row else "")
        transport = request.form.get("transport", "").strip() if "transport" in request.form else (row["transport"] or "" if row else "")
        notes = request.form.get("notes", "").strip()
        payment_status = request.form.get("payment_status", "").strip() or (row["payment_status"] if row else "Pending")
        if payment_status not in {"Pending", "Paid", "Rejected"}:
            payment_status = "Pending"

        draft = {
            "id": row["id"] if row else None,
            "name": name,
            "email": email,
            "phone": phone,
            "slab_id": slab_id,
            "home_club": home_club,
            "zone": zone,
            "food": food,
            "payment_method": payment_method,
            "room": room,
            "transport": transport,
            "notes": notes,
            "payment_status": payment_status,
            "payment_file": row["payment_file"] if row else None,
            "id_file": row["id_file"] if row else None,
            "payment_file_url": row["payment_file_url"] if row else None,
            "id_file_url": row["id_file_url"] if row else None,
        }

        if not name or not phone or not slab_id:
            flash("Name, phone, and registration slab are required.", "error")
            return render_template("registration_form.html", row=draft, slabs=slabs, is_edit=bool(row))

        slab = next((s for s in slabs if s["id"] == slab_id), None)
        if not slab:
            abort(400)
        if not row and not slab["is_open"]:
            flash("This registration slab is currently closed.", "error")
            return render_template("registration_form.html", row=draft, slabs=slabs, is_edit=False)
        if not row and slab["price"] is None:
            flash("This slab price is still TBD. Set a price in Slab Management first.", "error")
            return render_template("registration_form.html", row=draft, slabs=slabs, is_edit=False)

        try:
            payment_file = save_upload(request.files.get("payment_file"))
            id_file = save_upload(request.files.get("id_file"))
        except ValueError as exc:
            flash(str(exc), "error")
            return render_template("registration_form.html", row=draft, slabs=slabs, is_edit=bool(row))

        target_rid = rid
        with db_conn() as con:
            if row:
                new_amount = row["amount"]
                if row["slab_id"] != slab_id or (new_amount is None and slab["price"] is not None):
                    new_amount = slab["price"]
                con.execute(
                    """
                    UPDATE registrations SET
                        name = ?, email = ?, phone = ?, slab_id = ?, amount = ?,
                        payment_status = ?, home_club = ?, zone = ?, food = ?,
                        payment_method = ?, room = ?, transport = ?, notes = ?,
                        payment_file = COALESCE(?, payment_file),
                        id_file = COALESCE(?, id_file)
                    WHERE id = ?
                    """,
                    (
                        name,
                        email,
                        phone,
                        slab_id,
                        new_amount,
                        payment_status,
                        home_club,
                        zone,
                        food,
                        payment_method,
                        room,
                        transport,
                        notes,
                        payment_file,
                        id_file,
                        rid,
                    ),
                )
                publish_event("registration_updated", f"Updated registration: {name}", scope="all", extra={"id": rid})
                flash("Registration updated.", "success")
            else:
                inserted = con.execute(
                    """
                    INSERT INTO registrations (
                        name, email, phone, slab_id, amount, payment_status,
                        home_club, zone, food, payment_method, room, transport,
                        notes, payment_file, id_file, qr_token, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    RETURNING id
                    """,
                    (
                        name,
                        email,
                        phone,
                        slab_id,
                        slab["price"],
                        payment_status,
                        home_club,
                        zone,
                        food,
                        payment_method,
                        room,
                        transport,
                        notes,
                        payment_file,
                        id_file,
                        secrets.token_urlsafe(20),
                        datetime.now().isoformat(timespec="seconds"),
                    ),
                ).fetchone()
                target_rid = int(inserted["id"])
                publish_event(
                    "registration_created",
                    f"New registration: {name}",
                    scope="all",
                    extra={"id": target_rid},
                )
                flash("Registration saved.", "success")

        # Auto-run server OCR when a new local payment screenshot is uploaded and Tesseract is present.
        if payment_file and target_rid and not payment_file.lower().endswith(".pdf"):
            try:
                res = run_payment_ocr(target_rid)
                if res.get("fallback") is None and res.get("message"):
                    flash(f"OCR: {res['message']}", res.get("category", "success"))
            except Exception:
                pass

        return redirect(url_for("main.registrations"))

    return render_template("registration_form.html", row=row, slabs=slabs, is_edit=bool(row))


@bp.post("/registrations/<int:rid>/delete")
@login_required
def delete_registration(rid: int):
    deleted_name = ""
    with db_conn() as con:
        r = con.execute("SELECT * FROM registrations WHERE id = ?", (rid,)).fetchone()
        if r:
            deleted_name = r["name"]
            source_key = r["source_key"] or ""
            if source_key.startswith("google:"):
                parts = source_key.split(":", 2)
                keys = {f"{r['created_at']}|{r['phone']}"}
                if len(parts) == 3 and parts[2]:
                    keys.add(parts[2])
                for k in keys:
                    con.execute("INSERT INTO deleted_sources(key) VALUES(?) ON CONFLICT(key) DO NOTHING", (k,))
            con.execute("DELETE FROM registrations WHERE id = ?", (rid,))

    if deleted_name:
        publish_event("registration_deleted", f"Deleted registration: {deleted_name}", scope="all", extra={"id": rid})
    if _is_json_request():
        return jsonify({"ok": True, "id": rid})
    flash("Registration deleted.", "success")
    return redirect(url_for("main.registrations"))


@bp.get("/payments")
@login_required
def payments():
    with db_conn() as con:
        raw_rows = con.execute(
            """
            SELECT r.*, s.name AS slab_name
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            ORDER BY CASE r.payment_status WHEN 'Pending' THEN 0 WHEN 'Rejected' THEN 1 ELSE 2 END, r.id DESC
            """
        ).fetchall()
        counts = {
            row["payment_status"]: row["n"]
            for row in con.execute(
                "SELECT payment_status, COUNT(*) AS n FROM registrations GROUP BY payment_status"
            ).fetchall()
        }
    rows = _attach_duplicate_flags([dict(r) for r in raw_rows])
    return render_template("payments.html", rows=rows, counts=counts)


@bp.post("/registrations/bulk-approve")
@login_required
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
            approved_count = len(to_approve)

    for rid in to_approve:
        try:
            send_payment_confirmation(rid)
            sent_at = datetime.now().isoformat(timespec="seconds")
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
    if _is_json_request():
        return jsonify({"ok": True, "approved": approved_count, "emailed": emailed_count, "message": msg})
    flash(msg, "success")
    return redirect(url_for("main.registrations"))


@bp.route("/expenses", methods=["GET", "POST"])
@login_required
def expenses():
    if request.method == "POST":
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
        expense_date = request.form.get("expense_date", "").strip() or datetime.now().strftime("%Y-%m-%d")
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

        now_iso = datetime.now().isoformat(timespec="seconds")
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
        if _is_json_request():
            return jsonify({"ok": True, "message": msg})
        flash(msg, "success")
        return redirect(url_for("main.expenses"))

    edit_id = request.args.get("edit", type=int)
    cat_filter = request.args.get("category", "").strip()
    editing_row = None
    with db_conn() as con:
        rows = con.execute("SELECT * FROM expenses ORDER BY expense_date DESC, id DESC").fetchall()
        rev_row = con.execute(
            "SELECT COALESCE(SUM(CASE WHEN payment_status = 'Paid' THEN COALESCE(amount, 0) ELSE 0 END), 0) AS rev FROM registrations"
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
    collected_rev = int(rev_row["rev"] or 0) if rev_row else 0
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

    return render_template(
        "expenses.html",
        rows=filtered_expenses,
        all_count=len(all_expenses),
        categories=EXPENSE_CATEGORIES,
        category_summary=category_summary,
        cat_filter=cat_filter,
        editing_row=dict(editing_row) if editing_row else None,
        total_exp=total_exp,
        paid_exp=paid_exp,
        pending_exp=pending_exp,
        collected_rev=collected_rev,
        net_balance=net_balance,
        today_str=datetime.now().strftime("%Y-%m-%d"),
    )


@bp.post("/expenses/<int:eid>/toggle")
@login_required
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
def delete_expense(eid: int):
    with db_conn() as con:
        row = con.execute("SELECT title FROM expenses WHERE id = ?", (eid,)).fetchone()
        if not row:
            abort(404)
        con.execute("DELETE FROM expenses WHERE id = ?", (eid,))
    msg = f"Deleted expense: {row['title']}."
    publish_event("expense", msg, scope="all")
    if _is_json_request():
        return jsonify({"ok": True, "id": eid, "message": msg})
    flash(msg, "success")
    return redirect(url_for("main.expenses"))


@bp.get("/expenses.csv")
@login_required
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
        writer.writerow(
            ["'" + v if isinstance(v, str) and re.match(r"[=@\t]|[+-](?![\d ]+$)", v) else v for v in vals]
        )
    mem = io.BytesIO(output.getvalue().encode("utf-8-sig"))
    return send_file(mem, mimetype="text/csv", as_attachment=True, download_name="udaan-expenses.csv")


@bp.post("/registrations/<int:rid>/ocr")
@login_required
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
    return redirect(url_for("main.payments", selected=rid))


@bp.post("/registrations/<int:rid>/upload-proof")
@login_required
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
        return redirect(url_for("main.payments", selected=rid))

    if not saved:
        msg = "Choose an image or PDF proof file to upload."
        if _is_json_request():
            return jsonify({"ok": False, "error": msg}), 400
        flash(msg, "error")
        return redirect(url_for("main.payments", selected=rid))

    with db_conn() as con:
        con.execute("UPDATE registrations SET payment_file = ? WHERE id = ?", (saved, rid))
    publish_event("proof_uploaded", "Payment proof uploaded", scope="payments", extra={"id": rid})

    result = run_payment_ocr(rid)
    if _is_json_request():
        return jsonify(result)
    flash(result["message"], "error" if result.get("category") == "error" else "success")
    return redirect(url_for("main.payments", selected=rid))


@bp.post("/registrations/<int:rid>/review-note")
@login_required
def payment_review_note(rid: int):
    note = request.form.get("review_note", "").strip()[:1000]
    with db_conn() as con:
        con.execute("UPDATE registrations SET review_note = ? WHERE id = ?", (note, rid))
    publish_event("payment_note", "Review note saved", scope="payments", extra={"id": rid})
    if _is_json_request():
        return jsonify({"ok": True, "message": "Internal review note saved.", "review_note": note})
    flash("Internal review note saved.", "success")
    return redirect(url_for("main.payments", selected=rid))


@bp.post("/registrations/<int:rid>/payment/<action>")
@login_required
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

    email_sent_at = None
    msg = f"Payment status updated to {new_status}."
    category = "success"

    if action == "approve":
        try:
            send_payment_confirmation(rid)
            email_sent_at = datetime.now().isoformat(timespec="seconds")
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
    return redirect(url_for("main.payments", selected=rid))


@bp.post("/registrations/<int:rid>/send-confirmation")
@login_required
def resend_confirmation(rid: int):
    try:
        send_payment_confirmation(rid)
        sent_at = datetime.now().isoformat(timespec="seconds")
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
    return redirect(url_for("main.payments", selected=rid))


@bp.get("/uploads/<path:filename>")
@login_required
def uploaded_file(filename: str):
    if (UPLOAD_DIR / secure_filename(filename)).is_file():
        return send_from_directory(UPLOAD_DIR, filename, as_attachment=False)
    loaded = get_uploaded_file(filename)
    if not loaded:
        abort(404)
    raw_bytes, ctype = loaded
    return send_file(io.BytesIO(raw_bytes), mimetype=ctype, download_name=secure_filename(filename))


@bp.route("/slabs", methods=["GET", "POST"])
@login_required
def slabs():
    if request.method == "POST":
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
def operations():
    if request.method == "POST":
        rid = request.form.get("rid", type=int)
        room = request.form.get("room", "").strip() if "room" in request.form else (row["room"] or "" if row else "")
        transport = request.form.get("transport", "").strip() if "transport" in request.form else (row["transport"] or "" if row else "")
        with db_conn() as con:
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
    return render_template("desk.html", rows=rows)


def _set_checkin_state(token: str, checked_in: int) -> dict[str, Any]:
    ts = datetime.now().isoformat(timespec="seconds") if checked_in else None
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
def announcements():
    if request.method == "POST":
        title = request.form.get("title", "").strip()
        body = request.form.get("body", "").strip()
        if title and body:
            with db_conn() as con:
                con.execute(
                    "INSERT INTO announcements(title, body, created_at) VALUES(?, ?, ?)",
                    (title, body, datetime.now().isoformat(timespec="seconds")),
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
def delete_announcement(aid: int):
    with db_conn() as con:
        con.execute("DELETE FROM announcements WHERE id = ?", (aid,))
    publish_event("announcement_deleted", "Announcement removed", scope="all")
    flash("Announcement deleted.", "success")
    return redirect(url_for("main.announcements"))


@bp.route("/google-sync", methods=["GET", "POST"])
@login_required
def google_sync():
    if request.method == "POST":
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

        flash("Google Form connections saved.", "success")
        return redirect(url_for("main.google_sync"))

    sources = []
    with db_conn() as con:
        slab_prices = {r["name"]: r["price"] for r in con.execute("SELECT name, price FROM slabs").fetchall()}
    for source_key, slab_name in SLAB_SOURCES:
        url, token = source_config(source_key)
        sources.append(
            {
                "key": source_key,
                "name": slab_name,
                "url": url,
                "connected": bool(url and token),
                "price": slab_prices.get(slab_name),
            }
        )

    legacy = legacy_connection_info()
    return render_template(
        "google_sync.html",
        sources=sources,
        legacy_url=legacy["url"],
        legacy_connected=legacy["connected"],
    )


@bp.post("/google-sync/run")
@login_required
def google_sync_run():
    try:
        imported, skipped = sync_google_sheets(notify=True)
        msg = f"Sync complete: {imported} new imported, {skipped} already present or incomplete."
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
        publish_event(
            "registration_imported",
            f"Google Form received {total_imported} new submission(s).",
            scope="all",
            extra={"imported": total_imported},
        )
    return jsonify({"ok": True, "imported": total_imported, "skipped": total_skipped})


@bp.get("/reports.csv")
@login_required
def reports_csv():
    with db_conn() as con:
        rows = con.execute(
            """
            SELECT r.id, r.name, r.email, r.phone, s.name AS slab, r.amount,
                   r.payment_status, r.home_club, r.zone, r.food,
                   r.room, r.transport, r.checked_in, r.checked_in_at, r.created_at
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            ORDER BY r.id
            """
        ).fetchall()
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            "ID",
            "Name",
            "Email",
            "Phone",
            "Slab",
            "Amount INR",
            "Payment Status",
            "Home Club",
            "Zone",
            "Food",
            "Room",
            "Transport",
            "Checked In",
            "Checked In At",
            "Created At",
        ]
    )
    for row in rows:
        vals = [
            f"UDAAN-{row['id']:04d}",
            row["name"],
            row["email"],
            row["phone"],
            row["slab"],
            row["amount"],
            row["payment_status"],
            row["home_club"],
            row["zone"],
            row["food"],
            row["room"],
            row["transport"],
            row["checked_in"],
            row["checked_in_at"],
            row["created_at"],
        ]
        writer.writerow(
            ["'" + v if isinstance(v, str) and re.match(r"[=@\t]|[+-](?![\d ]+$)", v) else v for v in vals]
        )
    mem = io.BytesIO(output.getvalue().encode("utf-8-sig"))
    return send_file(mem, mimetype="text/csv", as_attachment=True, download_name="udaan-hub-report.csv")


@bp.get("/backup.zip")
@login_required
def backup():
    mem = export_backup_zip_bytes()
    return send_file(mem, as_attachment=True, download_name=f"udaan-backup-{datetime.now():%Y%m%d-%H%M}.zip")


@bp.post("/restore-backup")
@login_required
def restore_backup():
    f = request.files.get("backup_file")
    if not f or not f.filename or not f.filename.lower().endswith(".zip"):
        flash("Please choose a valid .zip backup file exported from UDAAN HUB.", "error")
        return redirect(url_for("main.account"))

    try:
        restore_backup_zip_file(f)
        publish_event("backup_restored", "Database and uploads restored from backup", scope="all")
        flash("Backup restored successfully! Data is now live across all connected devices.", "success")
    except Exception as exc:
        flash(f"Could not restore backup: {exc}", "error")
    return redirect(url_for("main.account"))


@bp.route("/account", methods=["GET", "POST"])
@login_required
def account():
    if request.method == "POST":
        form_kind = request.form.get("form_kind", "password")
        if form_kind == "public_url":
            custom_url = request.form.get("public_base_url", "").strip().rstrip("/")
            if custom_url and not re.match(r"^https?://", custom_url, re.I):
                flash("Public URL must start with https:// or http://", "error")
            else:
                set_setting("public_base_url", custom_url)
                publish_event("settings", "Public URL updated", scope="account")
                flash("Remote / QR base URL saved.", "success")
            return redirect(url_for("main.account"))

        new_pw = request.form.get("new", "")
        with db_conn() as con:
            u = con.execute("SELECT * FROM users WHERE id = ?", (session["user_id"],)).fetchone()
            if not u or not check_password_hash(u["password_hash"], request.form.get("old", "")):
                flash("Current password is incorrect.", "error")
            elif len(new_pw) < 8:
                flash("New password must be at least 8 characters.", "error")
            else:
                con.execute(
                    "UPDATE users SET password_hash = ? WHERE id = ?",
                    (generate_password_hash(new_pw), u["id"]),
                )
                flash("Password changed.", "success")
        return redirect(url_for("main.account"))

    _, port = get_server_host_port()
    return render_template(
        "account.html",
        custom_public_url=get_setting("public_base_url", ""),
        server_port=port,
    )


@bp.get("/api/pairing-qr")
@login_required
def pairing_qr():
    _, port = get_server_host_port()
    mode = request.args.get("mode", "auto")
    if mode == "lan":
        lan = get_lan_urls(port)
        target = lan[0] if lan else f"http://127.0.0.1:{port}"
    else:
        target = get_public_base_url(request.url_root, port)
    buf = _make_qr_png(target)
    return send_file(buf, mimetype="image/png")


@bp.post("/api/tunnel/start")
@login_required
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
def api_tunnel_stop():
    st = tunnel_manager.stop()
    if _is_json_request():
        return jsonify({"ok": True, "message": "Remote HTTPS tunnel stopped.", "tunnel": st})
    flash("Remote HTTPS tunnel stopped.", "success")
    return redirect(url_for("main.account"))


@bp.get("/api/state")
@login_required
def api_state():
    data = _fetch_dashboard_payload()
    _, port = get_server_host_port()
    data.update(
        {
            "ok": True,
            "version": broker.version,
            "last_sync_at": get_setting("last_sync_at", ""),
            "last_sync_status": get_setting("last_sync_status", ""),
            "last_sync_message": get_setting("last_sync_message", ""),
            "tunnel": tunnel_manager.state(),
            "lan_urls": get_lan_urls(port),
            "public_url": get_public_base_url(request.url_root, port),
        }
    )
    return jsonify(data)


@bp.get("/api/registrations")
@login_required
def api_registrations():
    q = request.args.get("q", "").strip()
    with db_conn() as con:
        rows = con.execute(
            """
            SELECT r.*, s.name AS slab_name
            FROM registrations r
            JOIN slabs s ON s.id = r.slab_id
            WHERE (LOWER(r.name) LIKE LOWER(?) OR LOWER(r.email) LIKE LOWER(?) OR LOWER(r.phone) LIKE LOWER(?) OR LOWER(COALESCE(r.home_club, '')) LIKE LOWER(?))
            ORDER BY r.id DESC
            """,
            (f"%{q}%", f"%{q}%", f"%{q}%", f"%{q}%"),
        ).fetchall()
    return jsonify({"ok": True, "version": broker.version, "rows": [dict(r) for r in rows]})


@bp.get("/api/stream")
@login_required
def api_stream():
    client_q = broker.subscribe()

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
