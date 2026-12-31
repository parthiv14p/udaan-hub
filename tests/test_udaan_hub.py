from __future__ import annotations

import io
import json
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import requests
from werkzeug.serving import make_server

import udaan_hub.config as cfg
import udaan_hub.db as db_mod
import udaan_hub.realtime as rt_mod
import udaan_hub.routes as routes_mod
import udaan_hub.services as svc_mod


class UdaanHubTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        tmp_path = Path(self.tmpdir.name)
        self.orig_db = cfg.DB_PATH
        self.orig_upload = cfg.UPLOAD_DIR

        test_db = tmp_path / "test_udaan.db"
        test_uploads = tmp_path / "uploads"
        test_uploads.mkdir(parents=True, exist_ok=True)

        # Patch DB_PATH and UPLOAD_DIR across modules so production DB stays untouched.
        cfg.DB_PATH = test_db
        db_mod.DB_PATH = test_db
        cfg.UPLOAD_DIR = test_uploads
        svc_mod.UPLOAD_DIR = test_uploads
        routes_mod.UPLOAD_DIR = test_uploads
        with routes_mod._LOGIN_FAIL_LOCK:
            routes_mod._LOGIN_FAILS.clear()

        import app as app_mod

        db_mod.init_db()
        self.app = app_mod.create_app()
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def tearDown(self) -> None:
        cfg.DB_PATH = self.orig_db
        db_mod.DB_PATH = self.orig_db
        cfg.UPLOAD_DIR = self.orig_upload
        svc_mod.UPLOAD_DIR = self.orig_upload
        routes_mod.UPLOAD_DIR = self.orig_upload
        self.tmpdir.cleanup()

    def _get_csrf(self, html: str) -> str:
        import re

        m = re.search(r'name="_csrf"\s+value="([^"]+)"', html)
        if not m:
            m = re.search(r'name="csrf-token"\s+content="([^"]+)"', html)
        self.assertIsNotNone(m, "CSRF token should be present in rendered HTML")
        return m.group(1)

    def _login(self, password: str = "Udaan@123") -> str:
        res = self.client.get("/login")
        self.assertEqual(res.status_code, 200)
        csrf = self._get_csrf(res.get_data(as_text=True))
        login_res = self.client.post(
            "/login",
            data={"_csrf": csrf, "username": "admin", "password": password},
            follow_redirects=True,
        )
        self.assertEqual(login_res.status_code, 200)
        self.assertIn("Dashboard", login_res.get_data(as_text=True))
        return self._get_csrf(login_res.get_data(as_text=True))

    def test_health_and_pwa_assets(self) -> None:
        health = self.client.get("/health")
        self.assertEqual(health.status_code, 200)
        self.assertTrue(health.get_json()["ok"])

        sw = self.client.get("/service-worker.js")
        self.assertEqual(sw.status_code, 200)
        sw.close()

        manifest = self.client.get("/manifest.webmanifest")
        self.assertEqual(manifest.status_code, 200)
        manifest_data = json.loads(manifest.get_data(as_text=True))
        self.assertEqual(manifest_data["short_name"], "UDAAN HUB")
        manifest.close()

        for asset in (
            "/static/udaan-logo.png",
            "/static/udaan-banner.png",
            "/static/udaan-banner-white.png",
            "/static/icons/udaan.ico",
            "/static/icons/udaan-180.png",
            "/static/icons/udaan-192.png",
            "/static/icons/udaan-512.png",
            "/static/icons/udaan-maskable-512.png",
            "/static/css/app.css",
            "/static/js/app.js",
        ):
            r = self.client.get(asset)
            self.assertEqual(r.status_code, 200, f"Asset missing: {asset}")
            r.close()

        # Verify Gzip compression works on HTML pages and Login displays the white-background banner
        import gzip as _gzip
        gz_res = self.client.get("/login", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(gz_res.status_code, 200)
        self.assertEqual(gz_res.headers.get("Content-Encoding"), "gzip")
        login_html = _gzip.decompress(gz_res.get_data()).decode("utf-8")
        self.assertIn("udaan-banner-white.png", login_html)

    def test_all_pages_render_authenticated(self) -> None:
        self._login()
        pages = [
            "/",
            "/registrations",
            "/registrations/new",
            "/payments",
            "/slabs",
            "/operations",
            "/desk",
            "/passes",
            "/announcements",
            "/google-sync",
            "/account",
            "/invoices",
            "/rooms",
            "/clubs",
            "/travel",
            "/financial-report",
        ]
        for path in pages:
            res = self.client.get(path)
            self.assertEqual(res.status_code, 200, f"Expected 200 on {path}")

    def test_registration_crud_payment_checkin_and_exports(self) -> None:
        csrf = self._login()

        # Draft preservation when validation fails (missing phone)
        bad_res = self.client.post(
            "/registrations/new",
            data={"_csrf": csrf, "name": "Draft User", "email": "draft@example.com", "phone": "", "slab_id": "2"},
        )
        self.assertEqual(bad_res.status_code, 200)
        self.assertIn("Draft User", bad_res.get_data(as_text=True))

        # 1. Create registration with local image upload
        fake_png = io.BytesIO(
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
            b"\x00\x00\x00\x0cIDATx\x9cc```\x00\x00\x00\x04\x00\x01\xf6\x178U\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        create_res = self.client.post(
            "/registrations/new",
            data={
                "_csrf": csrf,
                "name": "Aarav Mehta",
                "phone": "09876543210",
                "email": "aarav@example.com",
                "slab_id": "2",
                "home_club": "RC Jaisalmer",
                "food": "Veg",
                "payment_file": (fake_png, "proof.png"),
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertEqual(create_res.status_code, 200)
        html = create_res.get_data(as_text=True)
        self.assertIn("Aarav Mehta", html)
        self.assertIn("https://wa.me/919876543210", html)

        with db_mod.db_conn() as con:
            row = con.execute("SELECT * FROM registrations WHERE name = 'Aarav Mehta'").fetchone()
            self.assertIsNotNone(row)
            rid = row["id"]
            token = row["qr_token"]

        # 2. Check /api/state & /api/registrations
        api_state = self.client.get("/api/state")
        self.assertEqual(api_state.status_code, 200)
        self.assertEqual(api_state.get_json()["total"], 1)

        api_regs = self.client.get("/api/registrations?q=Aarav")
        self.assertEqual(api_regs.status_code, 200)
        self.assertEqual(len(api_regs.get_json()["rows"]), 1)

        # 3. Edit registration fields & upload retrieval
        edit_res = self.client.post(
            f"/registrations/{rid}/edit",
            data={
                "_csrf": csrf,
                "name": "Aarav Mehta",
                "phone": "9876543210",
                "email": "aarav@example.com",
                "slab_id": "2",
                "payment_status": "Pending",
                "home_club": "RC Udaipur",
                "zone": "Zone 2",
                "food": "Jain",
                "room": "Cottage 12",
                "transport": "Bus A",
                "notes": "VIP",
            },
            follow_redirects=True,
        )
        self.assertEqual(edit_res.status_code, 200)
        self.assertIn("RC Udaipur", edit_res.get_data(as_text=True))

        # 4. Operations AJAX save
        ops_res = self.client.post(
            "/operations",
            data={"_csrf": csrf, "rid": str(rid), "room": "Suite 101", "transport": "Bus B"},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(ops_res.status_code, 200)
        self.assertTrue(ops_res.get_json()["ok"])

        # 5. Approve payment via AJAX JSON & save review note
        approve_res = self.client.post(
            f"/registrations/{rid}/payment/approve",
            headers={"X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": csrf},
        )
        self.assertEqual(approve_res.status_code, 200)
        self.assertEqual(approve_res.get_json()["payment_status"], "Paid")

        note_res = self.client.post(
            f"/registrations/{rid}/review-note",
            data={"_csrf": csrf, "review_note": "Checked bank ledger"},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(note_res.status_code, 200)
        self.assertEqual(note_res.get_json()["review_note"], "Checked bank ledger")

        # 6. Passes now include Aarav Mehta & QR endpoint works
        passes_res = self.client.get("/passes")
        self.assertIn("Aarav Mehta", passes_res.get_data(as_text=True))
        qr_res = self.client.get(f"/qr/{rid}")
        self.assertEqual(qr_res.status_code, 200)
        self.assertEqual(qr_res.mimetype, "image/png")
        qr_res.close()

        # 7. Check-in landing, Check-in and Undo Check-in via AJAX
        landing = self.client.get(f"/checkin/{token}")
        self.assertEqual(landing.status_code, 200)
        self.assertIn("Suite 101", landing.get_data(as_text=True))

        ci_res = self.client.post(
            f"/checkin/{token}",
            headers={"X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": csrf},
        )
        self.assertEqual(ci_res.status_code, 200)
        self.assertEqual(ci_res.get_json()["checked_in"], 1)

        co_res = self.client.post(
            f"/checkout/{token}",
            headers={"X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": csrf},
        )
        self.assertEqual(co_res.status_code, 200)
        self.assertEqual(co_res.get_json()["checked_in"], 0)

        # 8. CSV and ZIP Backup exports
        csv_res = self.client.get("/reports.csv")
        self.assertEqual(csv_res.status_code, 200)
        self.assertIn("Aarav Mehta", csv_res.get_data(as_text=True))
        csv_res.close()

        zip_res = self.client.get("/backup.zip")
        self.assertEqual(zip_res.status_code, 200)
        zip_res.close()

        # 9. Announcements create & delete
        ann_res = self.client.post(
            "/announcements",
            data={"_csrf": csrf, "title": "Bus Departure", "body": "Bus leaves at 8 AM"},
            follow_redirects=True,
        )
        self.assertIn("Bus Departure", ann_res.get_data(as_text=True))

        # 10. Pairing QR and custom public URL
        pair_res = self.client.get("/api/pairing-qr")
        self.assertEqual(pair_res.status_code, 200)
        self.assertEqual(pair_res.mimetype, "image/png")
        pair_res.close()

        pub_res = self.client.post(
            "/account",
            data={"_csrf": csrf, "form_kind": "public_url", "public_base_url": "https://udaan.example.com"},
            follow_redirects=True,
        )
        self.assertEqual(pub_res.status_code, 200)
        self.assertIn("https://udaan.example.com", pub_res.get_data(as_text=True))

    def test_slab_tbd_backfill_and_ocr_graceful_fallback(self) -> None:
        csrf = self._login()
        # Create TBD registration under Slab 2 (id=3) via direct DB insert (as Google sync would)
        with db_mod.db_conn() as con:
            cur = con.execute(
                """
                INSERT INTO registrations (name, email, phone, slab_id, amount, payment_status, qr_token, created_at)
                VALUES ('TBD Guest', 'tbd@example.com', '9111122222', 3, NULL, 'Pending', 'tbd-tok', '2026-12-11T10:00:00')
                """
            )
            rid = cur.lastrowid

        # Set Slab 2 price to 7200 with apply_pending=on
        slab_res = self.client.post(
            "/slabs",
            data={"_csrf": csrf, "slab_id": "3", "price": "7200", "is_open": "on", "apply_pending": "on"},
            follow_redirects=True,
        )
        self.assertEqual(slab_res.status_code, 200)
        with db_mod.db_conn() as con:
            row = con.execute("SELECT amount FROM registrations WHERE id = ?", (rid,)).fetchone()
            self.assertEqual(row["amount"], 7200)

        # OCR without local file returns friendly JSON message without crashing
        ocr_res = self.client.post(
            f"/registrations/{rid}/ocr",
            headers={"X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": csrf},
        )
        self.assertEqual(ocr_res.status_code, 200)
        self.assertFalse(ocr_res.get_json()["ok"])

    def test_realtime_broker_and_live_sse_http_stream(self) -> None:
        q = rt_mod.broker.subscribe()
        try:
            ver = rt_mod.publish_event("test_event", "Live ping", scope="all")
            self.assertGreaterEqual(ver, 1)
            msg = q.get(timeout=1.0)
            self.assertIn("event: update", msg)
            self.assertIn("Live ping", msg)
        finally:
            rt_mod.broker.unsubscribe(q)

        # Start real threaded WSGI server briefly to verify SSE handshake over HTTP
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]

        srv = make_server("127.0.0.1", port, self.app, threaded=True)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            sess = requests.Session()
            login_page = sess.get(f"http://127.0.0.1:{port}/login", timeout=3)
            csrf = self._get_csrf(login_page.text)
            sess.post(
                f"http://127.0.0.1:{port}/login",
                data={"_csrf": csrf, "username": "admin", "password": "Udaan@123"},
                timeout=3,
            )
            with sess.get(f"http://127.0.0.1:{port}/api/stream", stream=True, timeout=3) as stream_resp:
                self.assertEqual(stream_resp.status_code, 200)
                first_line = next(stream_resp.iter_lines(decode_unicode=True))
                self.assertEqual(first_line, "event: connected")
        finally:
            srv.shutdown()

    def test_google_sync_deduplicates_legacy_row_keys(self) -> None:
        self._login()
        db_mod.set_setting("google_source_slab_1_url", "https://script.google.com/macros/s/fake/exec")
        db_mod.set_setting("google_source_slab_1_token", "secret123")

        with db_mod.db_conn() as con:
            con.execute(
                """
                INSERT INTO registrations (name, email, phone, slab_id, amount, payment_status, source_key, qr_token, created_at)
                VALUES ('Legacy User', 'leg@example.com', '9999988888', 2, 6555, 'Paid', 'google:slab_1:row:2', 'tok123', '11/12/2026 02:19:11')
                """
            )

        class FakeResp:
            ok = True

            def raise_for_status(self) -> None:
                pass

            def json(self) -> dict:
                return {
                    "ok": True,
                    "headers": ["Timestamp", "Email Address", "Full Name", "Mobile Number"],
                    "rows": [
                        {"rowNumber": 2, "values": ["11/12/2026 02:19:11", "leg@example.com", "Legacy User", "9999988888"]},
                        {"rowNumber": 3, "values": ["11/12/2026 03:00:00", "new@example.com", "New User", "9888877777"]},
                    ],
                }

        with patch("udaan_hub.services.requests.get", return_value=FakeResp()):
            imported, skipped = svc_mod.sync_google_sheets(notify=False)
        self.assertEqual(imported, 1)
        self.assertEqual(skipped, 1)

    def test_tunnel_discovery_and_account_controls(self) -> None:
        self._login()
        # Account page renders Start HTTPS tunnel when provider is detected (e.g. Program Files (x86))
        with patch.object(svc_mod.tunnel_manager, "available_providers", return_value=["cloudflared"]):
            res = self.client.get("/account")
            self.assertEqual(res.status_code, 200)
            self.assertIn("Start HTTPS tunnel", res.get_data(as_text=True))

        # When neither tool is installed, renders Install & Start HTTPS tunnel button
        with patch.object(svc_mod.tunnel_manager, "available_providers", return_value=[]):
            res2 = self.client.get("/account")
            self.assertEqual(res2.status_code, 200)
            self.assertIn("Install & Start HTTPS tunnel", res2.get_data(as_text=True))

        # Windows standard path resolution finds Program Files (x86)\cloudflared\cloudflared.exe if present
        resolved = svc_mod.tunnel_manager.resolve_binary("cloudflared")
        if Path(r"C:\Program Files (x86)\cloudflared\cloudflared.exe").is_file():
            self.assertIsNotNone(resolved)

    def test_backup_restore_roundtrip(self) -> None:
        csrf = self._login()
        with db_mod.db_conn() as con:
            con.execute(
                """
                INSERT INTO registrations (name, email, phone, slab_id, amount, payment_status, qr_token, created_at)
                VALUES ('Migrated Guest', 'mig@example.com', '9123456789', 2, 6555, 'Paid', 'mig-tok', '2026-12-11T10:00:00')
                """
            )
        backup_res = self.client.get("/backup.zip")
        self.assertEqual(backup_res.status_code, 200)
        zip_bytes = backup_res.data
        backup_res.close()

        # Wipe registrations table, then restore from backup ZIP
        with db_mod.db_conn() as con:
            con.execute("DELETE FROM registrations")
            self.assertEqual(con.execute("SELECT COUNT(*) FROM registrations").fetchone()[0], 0)

        restore_res = self.client.post(
            "/restore-backup",
            data={"_csrf": csrf, "backup_file": (io.BytesIO(zip_bytes), "backup.zip")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertEqual(restore_res.status_code, 200)
        self.assertIn("Backup restored successfully", restore_res.get_data(as_text=True))

        with db_mod.db_conn() as con:
            row = con.execute("SELECT name FROM registrations WHERE qr_token = 'mig-tok'").fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row["name"], "Migrated Guest")

    def test_postgres_helpers_and_db_upload_fallback(self) -> None:
        # Placeholder translation preserves literal '?' inside strings and escapes '%' for psycopg
        sql = "SELECT * FROM registrations WHERE name LIKE '%foo?%' AND id = ? AND phone = ?"
        converted = db_mod._qmark_to_pyformat(sql)
        self.assertEqual(
            converted,
            "SELECT * FROM registrations WHERE name LIKE '%%foo?%%' AND id = %s AND phone = %s",
        )

        # Normalize postgres:// -> postgresql://
        with patch.dict("os.environ", {"DATABASE_URL": "postgres://user:pass@host/db"}):
            self.assertEqual(db_mod.get_database_url(), "postgresql://user:pass@host/db")
            self.assertTrue(db_mod.is_postgres())

        # Serving uploaded file falls back to uploaded_files DB table when disk file is absent
        csrf = self._login()
        with db_mod.db_conn() as con:
            con.execute(
                "INSERT INTO uploaded_files (filename, content_type, data, created_at) VALUES (?, ?, ?, ?)",
                ("db_proof.png", "image/png", b"\x89PNG\r\n\x1a\nDATA", "2026-12-11T12:00:00"),
            )
        file_res = self.client.get("/uploads/db_proof.png")
        self.assertEqual(file_res.status_code, 200)
        self.assertEqual(file_res.data, b"\x89PNG\r\n\x1a\nDATA")
        file_res.close()
        self.assertTrue(bool(csrf))

    def test_gunicorn_create_app_triggers_sync(self) -> None:
        import sys
        import app as app_mod

        with patch.dict(sys.modules, {"gunicorn": object()}):
            with patch.object(app_mod, "start_background_sync") as mock_sync:
                gun_app = app_mod.create_app()
                self.assertIsNotNone(gun_app)
                mock_sync.assert_called_once()

    def test_ocr_drive_fetch_browser_fallback_and_inline_upload(self) -> None:
        import base64

        csrf = self._login()
        db_mod.set_setting("google_source_slab_1_url", "https://script.google.com/macros/s/fake/exec")
        db_mod.set_setting("google_source_slab_1_token", "secret123")

        self.assertEqual(
            svc_mod.extract_drive_file_id("https://drive.google.com/open?id=1XrYSZQpMn8SiAy581xlbIzeV45E-ROxO"),
            "1XrYSZQpMn8SiAy581xlbIzeV45E-ROxO",
        )
        self.assertEqual(
            svc_mod.extract_drive_file_id("https://drive.google.com/file/d/1AbCDefGhIjKlMnOpQrStUv/view?usp=sharing"),
            "1AbCDefGhIjKlMnOpQrStUv",
        )

        with db_mod.db_conn() as con:
            r1 = con.execute(
                """
                INSERT INTO registrations (name, email, phone, slab_id, amount, payment_status, payment_file_url, qr_token, created_at)
                VALUES ('Drive Payer', 'dp@example.com', '9876543210', 2, 6555, 'Pending',
                        'https://drive.google.com/open?id=1XrYSZQpMn8SiAy581xlbIzeV45E-ROxO', 'tok-dp1', '2026-12-11T12:00:00')
                RETURNING id
                """
            ).fetchone()
            rid1 = r1["id"]
            r2 = con.execute(
                """
                INSERT INTO registrations (name, email, phone, slab_id, amount, payment_status, qr_token, created_at)
                VALUES ('Second Payer', 'sp@example.com', '9888877777', 2, 6555, 'Pending', 'tok-dp2', '2026-12-11T12:05:00')
                RETURNING id
                """
            ).fetchone()
            rid2 = r2["id"]

        fake_png_bytes = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
            b"\x00\x00\x00\x0cIDATx\x9cc```\x00\x00\x00\x04\x00\x01\xf6\x178U\x00\x00\x00\x00IEND\xaeB`\x82"
        )

        class FakeFetchResp:
            ok = True

            def json(self) -> dict:
                return {
                    "ok": True,
                    "name": "proof.png",
                    "mimeType": "image/png",
                    "base64": base64.b64encode(fake_png_bytes).decode(),
                }

        # Drive fetch + browser OCR fallback when server tesseract binary is absent
        with patch("udaan_hub.services.requests.post", return_value=FakeFetchResp()):
            with patch("udaan_hub.services._find_tesseract_cmd", return_value=None):
                ocr_res = self.client.post(
                    f"/registrations/{rid1}/ocr",
                    headers={"X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": csrf},
                )
                self.assertEqual(ocr_res.status_code, 200)
                payload = ocr_res.get_json()
                self.assertEqual(payload["fallback"], "browser_ocr")
                self.assertTrue(payload["image_url"].startswith("/uploads/"))

        # Phone number 919876543210 must not be mistaken for a UTR; real UTR & amount parse cleanly
        parse_res = self.client.post(
            f"/registrations/{rid1}/ocr",
            json={"ocr_text": "Phone 919876543210\nPaid ₹6,555 successfully\nUPI Ref ID: 432198765432"},
            headers={"X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": csrf},
        )
        self.assertEqual(parse_res.status_code, 200)
        parsed = parse_res.get_json()
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["row"]["ocr_amount"], 6555)
        self.assertEqual(parsed["row"]["ocr_reference"], "432198765432")

        # Inline upload on second registration + duplicate UTR detection
        up_res = self.client.post(
            f"/registrations/{rid2}/upload-proof",
            data={"_csrf": csrf, "payment_file": (io.BytesIO(fake_png_bytes), "second.png")},
            headers={"X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": csrf},
            content_type="multipart/form-data",
        )
        self.assertEqual(up_res.status_code, 200)

        dup_res = self.client.post(
            f"/registrations/{rid2}/ocr",
            json={"ocr_text": "₹6,555 UTR 432198765432"},
            headers={"X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": csrf},
        )
        self.assertEqual(dup_res.status_code, 200)
        self.assertIn("Duplicate UTR warning", dup_res.get_json()["message"])

        # Rupee symbol misread as leading '2' (e.g. '26,255' -> 6255 and '26,555' -> 6555)
        r2_fix = self.client.post(
            f"/registrations/{rid2}/ocr",
            json={"ocr_text": "Completed\n26,255\nUTR: 671009445980"},
            headers={"X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": csrf},
        )
        self.assertEqual(r2_fix.get_json()["row"]["ocr_amount"], 6255)
        self.assertIn("6,255", r2_fix.get_json()["message"])

        r1_fix = self.client.post(
            f"/registrations/{rid1}/ocr",
            json={"ocr_text": "Completed\n26,555\nUTR: 998877665544"},
            headers={"X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": csrf},
        )
        self.assertTrue(r1_fix.get_json()["ok"])
        self.assertEqual(r1_fix.get_json()["row"]["ocr_amount"], 6555)

    def test_duplicate_slab_url_guard_webhook_and_og_gang_import(self) -> None:
        csrf = self._login()

        # 1. Saving the exact same Apps Script URL on Slab 1 and Slab 2 must be blocked
        dup_save = self.client.post(
            "/google-sync",
            data={
                "_csrf": csrf,
                "url_slab_1": "https://script.google.com/macros/s/shared/exec",
                "token_slab_1": "tok123",
                "url_slab_2": "https://script.google.com/macros/s/shared/exec",
                "token_slab_2": "tok123",
            },
            follow_redirects=True,
        )
        self.assertEqual(dup_save.status_code, 200)
        self.assertIn("cannot reuse the same Apps Script URL", dup_save.get_data(as_text=True))

        # 2. Save valid Slab 1 connection and verify /api/google-webhook instant push
        self.client.post(
            "/google-sync",
            data={
                "_csrf": csrf,
                "url_slab_1": "https://script.google.com/macros/s/slab1/exec",
                "token_slab_1": "tok-live",
            },
            follow_redirects=True,
        )

        # Unauthorized webhook token returns 401
        bad_wh = self.client.post("/api/google-webhook", json={"token": "wrong"})
        self.assertEqual(bad_wh.status_code, 401)

        class FakeWebhookSheet:
            ok = True

            def raise_for_status(self) -> None:
                pass

            def json(self) -> dict:
                return {
                    "ok": True,
                    "headers": ["Timestamp", "Email", "Full Name", "Mobile Number"],
                    "rows": [
                        {"rowNumber": 2, "values": ["11/12/2026 15:00:00", "wh@example.com", "Webhook User", "9777766666"]}
                    ],
                }

        with patch("udaan_hub.services.requests.get", return_value=FakeWebhookSheet()):
            good_wh = self.client.post("/api/google-webhook", json={"token": "tok-live"})
            self.assertEqual(good_wh.status_code, 200)
            self.assertEqual(good_wh.get_json()["imported"], 1)

        # 3. Close OG Gang slab, then bulk-import historical OG Gang registrations + payments via CSV
        self.client.post(
            "/slabs",
            data={"_csrf": csrf, "slab_id": "1", "price": "6255"},
            follow_redirects=True,
        )
        imp_page = self.client.get("/registrations/import")
        self.assertEqual(imp_page.status_code, 200)

        tsv_data = (
            "Full Name\tMobile Number\tEmail\tHome Club\tPayment Status\tUTR\n"
            "OG Member One\t9666655555\tog1@example.com\tRC Jodhpur\tPaid\t671009445981\n"
            "OG Member Two\t9555544444\tog2@example.com\tRC Bikaner\tPending\t\n"
        )
        imp_res = self.client.post(
            "/registrations/import",
            data={
                "_csrf": csrf,
                "default_slab_id": "1",
                "force_slab": "on",
                "payment_mode": "csv",
                "csv_text": tsv_data,
            },
            follow_redirects=True,
        )
        self.assertEqual(imp_res.status_code, 200)
        html = imp_res.get_data(as_text=True)
        self.assertIn("2 registration(s) added", html)
        self.assertIn("OG Member One", html)

        # Re-importing the exact same data skips both duplicates cleanly
        imp_dup = self.client.post(
            "/registrations/import",
            data={
                "_csrf": csrf,
                "default_slab_id": "1",
                "force_slab": "on",
                "payment_mode": "csv",
                "csv_text": tsv_data,
            },
            follow_redirects=True,
        )
        self.assertIn("0 registration(s) added, 2 duplicate", imp_dup.get_data(as_text=True))

    def test_slab_wise_emails_and_zone_food_divisions(self) -> None:
        csrf = self._login()

        # 1. Customize OG Gang confirmation email + preview HTML
        slab_save = self.client.post(
            "/slabs",
            data={
                "_csrf": csrf,
                "slab_id": "1",
                "price": "6255",
                "is_open": "on",
                "email_badge": "OG CREW VIP",
                "email_subject": "Welcome {name} to {slab} ({amount})",
                "email_body": "Special OG perk for {id} in {zone} ({food}).",
            },
            follow_redirects=True,
        )
        self.assertEqual(slab_save.status_code, 200)
        self.assertIn("OG CREW VIP", slab_save.get_data(as_text=True))

        preview = self.client.get("/slabs/1/email-preview")
        self.assertEqual(preview.status_code, 200)
        prev_html = preview.get_data(as_text=True)
        self.assertIn("OG CREW VIP", prev_html)
        self.assertIn("₹6,255", prev_html)

        # 2. Seed registrations across 3 Zones and 2 Food types
        with db_mod.db_conn() as con:
            r_og = con.execute(
                """
                INSERT INTO registrations (name, email, phone, slab_id, amount, payment_status, zone, food, qr_token, created_at)
                VALUES ('Zone1 Regular', 'z1@example.com', '9100000001', 1, 6255, 'Paid', '1', 'Regular', 't1', '2026-12-11T10:00:00')
                RETURNING id
                """
            ).fetchone()
            con.execute(
                """
                INSERT INTO registrations (name, email, phone, slab_id, amount, payment_status, zone, food, qr_token, created_at)
                VALUES ('Zone2 Jain', 'z2@example.com', '9100000002', 2, 6555, 'Pending', 'Zone 2', 'Jain', 't2', '2026-12-11T10:01:00')
                """
            )
            con.execute(
                """
                INSERT INTO registrations (name, email, phone, slab_id, amount, payment_status, zone, food, qr_token, created_at)
                VALUES ('Zone3 Regular', 'z3@example.com', '9100000003', 2, 6555, 'Paid', '3', 'Regular', 't3', '2026-12-11T10:02:00')
                """
            )

        # 3. Verify confirmation email sends custom slab subject + htmlBody + textBody
        db_mod.set_setting("google_source_og_gang_url", "https://script.google.com/macros/s/og/exec")
        db_mod.set_setting("google_source_og_gang_token", "og-tok")
        captured_payloads: list[dict] = []

        class FakeMailResp:
            ok = True

            def raise_for_status(self) -> None:
                pass

            def json(self) -> dict:
                return {"ok": True}

        def fake_post(url, json=None, timeout=None):
            captured_payloads.append(json or {})
            return FakeMailResp()

        with patch("udaan_hub.services.requests.post", side_effect=fake_post):
            svc_mod.send_payment_confirmation(r_og["id"])

        self.assertEqual(len(captured_payloads), 1)
        sent = captured_payloads[0]
        self.assertEqual(sent["subject"], "Welcome Zone1 Regular to OG Gang (₹6,255)")
        self.assertIn("OG CREW VIP", sent["htmlBody"])
        self.assertIn("Zone 1", sent["htmlBody"])
        self.assertIn("₹6,255", sent["htmlBody"])

        # 4. Verify Dashboard & Registrations Zone (3 zones) and Food (2 types) divisions
        dash_html = self.client.get("/").get_data(as_text=True)
        for expected_txt in (
            "Revenue &amp; Registration Analytics",
            "Distribution Breakdown",
            "By Slab",
            "By Zone",
            "By Food",
            "Cashflow",
            "Zone 1",
            "Zone 2",
            "Zone 3",
            "Regular",
            "Jain",
        ):
            self.assertIn(expected_txt, dash_html)

        by_zone = self.client.get("/registrations?group=zone").get_data(as_text=True)
        self.assertIn("Zone 1", by_zone)
        self.assertIn("Zone 2", by_zone)
        self.assertIn("Zone 3", by_zone)

        only_jain = self.client.get("/registrations?food=Jain").get_data(as_text=True)
        self.assertIn("Zone2 Jain", only_jain)
        self.assertNotIn("Zone1 Regular", only_jain)

    def test_postgres_qmark_escapes_percent_in_literals(self):
        from udaan_hub.db import _PgConn, _qmark_to_pyformat

        sql = "SELECT 1 FROM registrations WHERE source_key LIKE 'google:%' AND phone = ?"
        self.assertEqual(
            _qmark_to_pyformat(sql, escape_percent=True),
            "SELECT 1 FROM registrations WHERE source_key LIKE 'google:%%' AND phone = %s",
        )
        self.assertEqual(
            _qmark_to_pyformat("SELECT 1 FROM registrations WHERE note LIKE '%vip%'", escape_percent=False),
            "SELECT 1 FROM registrations WHERE note LIKE '%vip%'",
        )

        calls: list[tuple[str, object]] = []

        class _FakeRawPg:
            def execute(self, query, params=None):
                calls.append((query, params))
                return self

        pg = _PgConn(_FakeRawPg())
        pg.execute(sql, ("9999999999",))
        pg.execute("SELECT 1 FROM registrations WHERE source_key LIKE 'google:%'")
        self.assertEqual(
            calls[0],
            ("SELECT 1 FROM registrations WHERE source_key LIKE 'google:%%' AND phone = %s", ("9999999999",)),
        )
        self.assertEqual(
            calls[1],
            ("SELECT 1 FROM registrations WHERE source_key LIKE 'google:%'", None),
        )

    def test_unique_charts_matrix_and_prefixed_rupee_ocr(self) -> None:
        self._login()
        with db_mod.db_conn() as con:
            r_id = con.execute(
                """
                INSERT INTO registrations (name, email, phone, slab_id, amount, payment_status, zone, food, checked_in, qr_token, created_at)
                VALUES ('Matrix Guest', 'mg@example.com', '9100000099', 2, 6555, 'Paid', '1', 'Jain', 1, 'mtx-tok', '2026-12-12T00:10:00')
                RETURNING id
                """
            ).fetchone()["id"]
            rows = con.execute("SELECT zone, food, payment_status, checked_in FROM registrations").fetchall()

        breakdowns = svc_mod.build_group_breakdowns(rows)
        self.assertEqual(len(breakdowns["matrix"]), 1)
        self.assertEqual(breakdowns["matrix"][0]["label"], "Zone 1")
        self.assertEqual(breakdowns["matrix"][0]["cells"]["Jain"]["paid"], 1)
        self.assertEqual(breakdowns["matrix"][0]["cells"]["Jain"]["checked_in"], 1)

        dash_html = self.client.get("/").get_data(as_text=True)
        for chart_id in (
            "udaan-charts-data",
            "apex-exec-primary",
            "apex-exec-donut",
            "Revenue &amp; Registration Analytics",
            "Distribution Breakdown",
        ):
            self.assertIn(chart_id, dash_html)
        self.assertNotIn("Check-in desk", dash_html)
        self.assertNotIn("Rooms &amp; transport", dash_html)
        self.assertNotIn("Entry passes", dash_html)
        self.assertNotIn("Zone × Food Catering Matrix", dash_html)

        fixed = svc_mod.apply_ocr_text(r_id, "Paid ₹26,255 via UPI\nUTR: 671009445980")
        self.assertEqual(fixed["row"]["ocr_amount"], 6255)

    def test_expense_tracker_duplicates_and_bulk_approve(self) -> None:
        csrf = self._login()

        # 1. Duplicate Phone & UTR flagging + Bulk Approve
        with db_mod.db_conn() as con:
            r1 = con.execute(
                """
                INSERT INTO registrations (name, email, phone, slab_id, amount, payment_status, ocr_reference, qr_token, created_at)
                VALUES ('Dup Guest One', 'd1@example.com', '+91 98765 43210', 2, 6555, 'Pending', '445566778899', 'qr-dup-1', '2026-12-12T00:01:00')
                RETURNING id
                """
            ).fetchone()["id"]
            r2 = con.execute(
                """
                INSERT INTO registrations (name, email, phone, slab_id, amount, payment_status, ocr_reference, qr_token, created_at)
                VALUES ('Dup Guest Two', 'd2@example.com', '9876543210', 2, 6555, 'Pending', '445566778899', 'qr-dup-2', '2026-12-12T00:02:00')
                RETURNING id
                """
            ).fetchone()["id"]

        reg_html = self.client.get("/registrations").get_data(as_text=True)
        self.assertIn("Dup Phone", reg_html)
        self.assertIn("Dup UTR", reg_html)
        self.assertIn("bulk-approve-form", reg_html)

        pay_html = self.client.get("/payments").get_data(as_text=True)
        self.assertIn("Dup Phone", pay_html)
        self.assertIn("Dup UTR", pay_html)

        bulk_res = self.client.post(
            "/registrations/bulk-approve",
            data={"_csrf": csrf, "rids": [str(r1), str(r2)]},
            headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(bulk_res.status_code, 200)
        bulk_json = bulk_res.get_json()
        self.assertTrue(bulk_json["ok"])
        self.assertEqual(bulk_json["approved"], 2)

        with db_mod.db_conn() as con:
            statuses = [
                r["payment_status"]
                for r in con.execute("SELECT payment_status FROM registrations WHERE id IN (?, ?)", (r1, r2)).fetchall()
            ]
        self.assertEqual(statuses, ["Paid", "Paid"])

        # 2. Expense Tracker CRUD, Toggle, CSV export & Dashboard Net Balance
        add_res = self.client.post(
            "/expenses",
            data={
                "_csrf": csrf,
                "title": "Main Ballroom Hall",
                "category": "Venue",
                "vendor": "Grand Regency",
                "amount": "8000",
                "payment_status": "Paid",
                "payment_method": "Bank",
                "expense_date": "2026-12-12",
                "notes": "Stage & Hall booking",
            },
            headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(add_res.status_code, 200)
        self.assertTrue(add_res.get_json()["ok"])

        add2_res = self.client.post(
            "/expenses",
            data={
                "_csrf": csrf,
                "title": "DJ & Audio System",
                "category": "Audio & Stage",
                "vendor": "ProAudio Co",
                "amount": "2000",
                "payment_status": "Pending",
                "expense_date": "2026-12-12",
            },
            headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(add2_res.status_code, 200)

        exp_html = self.client.get("/expenses").get_data(as_text=True)
        self.assertIn("Main Ballroom Hall", exp_html)
        self.assertIn("DJ &amp; Audio System", exp_html)
        self.assertIn("₹10,000", exp_html)

        # Dashboard should show collected ₹13,110 - ₹10,000 expenses = ₹3,110 Net Balance
        dash_html = self.client.get("/").get_data(as_text=True)
        self.assertIn("Net Balance", dash_html)
        self.assertIn("₹10,000", dash_html)
        self.assertIn("₹3,110", dash_html)

        with db_mod.db_conn() as con:
            e2_id = con.execute("SELECT id FROM expenses WHERE title = ?", ("DJ & Audio System",)).fetchone()["id"]

        tog_res = self.client.post(
            f"/expenses/{e2_id}/toggle",
            data={"_csrf": csrf},
            headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(tog_res.status_code, 200)
        self.assertEqual(tog_res.get_json()["payment_status"], "Paid")

        csv_res = self.client.get("/expenses.csv")
        self.assertEqual(csv_res.status_code, 200)
        csv_text = csv_res.get_data(as_text=True)
        self.assertIn("Main Ballroom Hall", csv_text)
        self.assertIn("Grand Regency", csv_text)
        csv_res.close()

        # Delete second expense, then verify backup/restore preserves remaining expenses
        del_res = self.client.post(
            f"/expenses/{e2_id}/delete",
            data={"_csrf": csrf},
            headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(del_res.status_code, 200)
        self.assertTrue(del_res.get_json()["ok"])

        backup_res = self.client.get("/backup.zip")
        self.assertEqual(backup_res.status_code, 200)
        zip_bytes = backup_res.data
        backup_res.close()

        with db_mod.db_conn() as con:
            con.execute("DELETE FROM expenses")
            self.assertEqual(con.execute("SELECT COUNT(*) FROM expenses").fetchone()[0], 0)

        restore_res = self.client.post(
            "/restore-backup",
            data={"_csrf": csrf, "backup_file": (io.BytesIO(zip_bytes), "backup.zip")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertEqual(restore_res.status_code, 200)
        self.assertIn("Backup restored successfully", restore_res.get_data(as_text=True))

        with db_mod.db_conn() as con:
            rows = con.execute("SELECT title FROM expenses").fetchall()
        self.assertEqual([r["title"] for r in rows], ["Main Ballroom Hall"])

    def test_one_of_one_upgrades_suite(self) -> None:
        csrf = self._login()

        # 1. Close OG Gang, then add Unclaimed Rs. 6255 Paid entry with no name or phone
        with db_mod.db_conn() as con:
            con.execute("UPDATE slabs SET is_open = 0 WHERE id = 1")
            con.execute("UPDATE slabs SET price = 12000 WHERE id = 4")

        unclaimed_res = self.client.post(
            "/registrations/new",
            data={
                "_csrf": csrf,
                "is_unclaimed": "on",
                "allow_closed": "on",
                "name": "",
                "phone": "",
                "slab_id": "1",
                "amount": "6255",
                "payment_status": "Paid",
                "payment_method": "UPI",
                "ocr_reference": "671009998877",
            },
            follow_redirects=True,
        )
        self.assertEqual(unclaimed_res.status_code, 200)
        unclaimed_html = unclaimed_res.get_data(as_text=True)
        self.assertIn("Unclaimed Payment", unclaimed_html)
        self.assertIn("₹6,255", unclaimed_html)

        # 2. Couple slab creates 2 guests with dual food preference (Regular + Jain)
        couple_res = self.client.post(
            "/registrations/new",
            data={
                "_csrf": csrf,
                "name": "Kabir Couple",
                "phone": "9811122233",
                "email": "kabir@example.com",
                "slab_id": "4",
                "zone": "Zone 1",
                "food": "Regular",
                "partner_name": "Meera Partner",
                "partner_food": "Jain",
                "payment_status": "Paid",
            },
            follow_redirects=True,
        )
        self.assertEqual(couple_res.status_code, 200)
        self.assertIn("2 Guests", couple_res.get_data(as_text=True))

        dash_html = self.client.get("/").get_data(as_text=True)
        self.assertIn("3 guests", dash_html)

        # Filtered CSV export includes Couple Jain attendee and excludes Unclaimed (not Jain)
        f_csv = self.client.get("/reports.csv?food=Jain&status=Paid")
        self.assertEqual(f_csv.status_code, 200)
        f_txt = f_csv.get_data(as_text=True)
        self.assertIn("Kabir Couple", f_txt)
        self.assertNotIn("Unclaimed Payment", f_txt)
        f_csv.close()

        # 3. Official Pass Receipt PNG renders cleanly
        with db_mod.db_conn() as con:
            kid = con.execute("SELECT id FROM registrations WHERE name = 'Kabir Couple'").fetchone()["id"]
            # Insert a Pending entry matching Bank statement UTR & another with local proof for Batch OCR
            pid = con.execute(
                """
                INSERT INTO registrations (name, email, phone, slab_id, amount, payment_status, ocr_reference, qr_token, created_at)
                VALUES ('Bank Match Guest', 'bm@example.com', '9822233344', 2, 6555, 'Pending', '556677889900', 'qr-bm-1', '2026-12-12T04:00:00')
                RETURNING id
                """
            ).fetchone()["id"]
            fake_png = svc_mod.save_upload_bytes(
                b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
                b"\x00\x00\x00\x0cIDATx\x9cc```\x00\x00\x00\x04\x00\x01\xf6\x178U\x00\x00\x00\x00IEND\xaeB`\x82",
                "png",
                "image/png",
            )
            con.execute(
                """
                INSERT INTO registrations (name, email, phone, slab_id, amount, payment_status, payment_file, qr_token, created_at)
                VALUES ('Batch OCR Guest', 'bo@example.com', '9833344455', 2, 6555, 'Pending', ?, 'qr-bo-1', '2026-12-12T04:05:00')
                """,
                (fake_png,),
            )

        png_res = self.client.get(f"/registrations/{kid}/receipt.png")
        self.assertEqual(png_res.status_code, 200)
        self.assertTrue(png_res.data.startswith(b"\x89PNG"))
        png_res.close()

        # 4. Bank Statement CSV Matcher matches exact UTR + flags unclaimed bank credit
        bank_csv = (
            "Date,Narration,UTR,Credit,Debit\n"
            "12-12-2026,UPI/556677889900/Bank Match,556677889900,6555,\n"
            "12-12-2026,UPI/112233445566/Mystery Sender,112233445566,6255,\n"
            "12-12-2026,NEFT/Vendor Charge,998877661122,,2000\n"
        )
        rec_res = self.client.post("/payments/reconcile", data={"_csrf": csrf, "csv_text": bank_csv})
        self.assertEqual(rec_res.status_code, 200)
        rec_html = rec_res.get_data(as_text=True)
        self.assertIn("Bank Match Guest", rec_html)
        self.assertIn("Mystery Sender", rec_html)
        self.assertIn("Create Unclaimed", rec_html)

        # 5. Batch OCR & Missing Confirmation Emails queue
        batch_res = self.client.post(
            "/payments/batch-ocr",
            data={"_csrf": csrf},
            headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(batch_res.status_code, 200)
        self.assertTrue(batch_res.get_json()["ok"])

        svc_mod.set_setting("google_source_slab_1_url", "https://script.google.com/macros/s/fake/exec")
        svc_mod.set_setting("google_source_slab_1_token", "tok1")
        with patch("udaan_hub.services.requests.post") as mock_post:
            class _OkMail:
                def raise_for_status(self): pass
                def json(self): return {"ok": True}
            mock_post.return_value = _OkMail()
            miss_res = self.client.post(
                "/payments/send-missing-emails",
                data={"_csrf": csrf},
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
            )
            self.assertEqual(miss_res.status_code, 200)
            self.assertGreaterEqual(miss_res.get_json()["sent"], 1)

        # 6. Expense Budgets & Audit Trail + Viewer Role Permission Enforcement
        b_res = self.client.post(
            "/expenses/budgets",
            data={"_csrf": csrf, "budget_0": "50000"},
            follow_redirects=True,
        )
        self.assertEqual(b_res.status_code, 200)
        self.assertIn("₹50,000", b_res.get_data(as_text=True))

        team_res = self.client.post(
            "/account",
            data={"_csrf": csrf, "form_kind": "team_create", "team_username": "zonelead", "team_password": "Viewer@123", "team_role": "viewer"},
            follow_redirects=True,
        )
        self.assertEqual(team_res.status_code, 200)
        self.assertIn("zonelead", team_res.get_data(as_text=True))

        act_html = self.client.get("/activity").get_data(as_text=True)
        self.assertIn("Added BoD member", act_html)
        self.assertIn("Bank statement reconciliation", act_html)

        # Switch session to Viewer and verify read succeeds while mutations return 403
        self.client.get("/logout")
        v_csrf = self._get_csrf(self.client.get("/login").get_data(as_text=True))
        v_login = self.client.post(
            "/login",
            data={"_csrf": v_csrf, "username": "zonelead", "password": "Viewer@123"},
            follow_redirects=True,
        )
        self.assertEqual(v_login.status_code, 200)
        v_token = self._get_csrf(v_login.get_data(as_text=True))
        self.assertEqual(self.client.get("/registrations").status_code, 200)
        forbidden = self.client.post(
            f"/registrations/{pid}/payment/approve",
            data={"_csrf": v_token},
            headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(forbidden.status_code, 403)
        del_forbidden = self.client.post(f"/registrations/{kid}/delete", data={"_csrf": v_token})
        self.assertEqual(del_forbidden.status_code, 403)

    def test_bod_allowlist_creator_notice_and_rate_limit(self) -> None:
        # 1. Public login page shows Parthiv creator credit and iPhone install guide, never starter password
        login_html = self.client.get("/login").get_data(as_text=True)
        self.assertNotIn("Udaan@123", login_html)
        self.assertIn("Parthiv", login_html)
        self.assertIn("Add to Home Screen", login_html)

        csrf = self._login()

        # 2. Bulk add allowlisted BoD members
        bulk = self.client.post(
            "/account",
            data={
                "_csrf": csrf,
                "form_kind": "team_bulk_create",
                "roster_text": "parthiv,parthiv@123,admin\nuser1,user1pass,finance\n",
            },
            follow_redirects=True,
        )
        self.assertEqual(bulk.status_code, 200)
        bulk_html = bulk.get_data(as_text=True)
        self.assertIn("parthiv", bulk_html)
        self.assertIn("user1", bulk_html)
        self.assertIn("Copy iPhone Invite", bulk_html)

        # 3. Allowlisted user1 logs in cleanly across both Phone & Desktop without device lock friction
        phone_a = self.app.test_client()
        pa_csrf = self._get_csrf(phone_a.get("/login").get_data(as_text=True))
        pa_login = phone_a.post(
            "/login",
            data={"_csrf": pa_csrf, "username": "user1", "password": "user1pass"},
            follow_redirects=True,
        )
        self.assertEqual(pa_login.status_code, 200)
        self.assertIn("UDAAN : HIGH FIVE Overview", pa_login.get_data(as_text=True))

        phone_b = self.app.test_client()
        pb_csrf = self._get_csrf(phone_b.get("/login").get_data(as_text=True))
        pb_login = phone_b.post(
            "/login",
            data={"_csrf": pb_csrf, "username": "user1", "password": "user1pass"},
            follow_redirects=True,
        )
        self.assertEqual(pb_login.status_code, 200)
        self.assertIn("UDAAN : HIGH FIVE Overview", pb_login.get_data(as_text=True))

        # 4. Unlisted user (user10) logging in with no record is automatically redirected to Create Visitor Account & Password
        outsider = self.app.test_client()
        o_csrf = self._get_csrf(outsider.get("/login").get_data(as_text=True))
        o_res = outsider.post(
            "/login",
            data={"_csrf": o_csrf, "username": "user10", "password": "anypassword"},
            follow_redirects=True,
        )
        o_html = o_res.get_data(as_text=True)
        self.assertEqual(o_res.status_code, 200)
        self.assertIn("Create Visitor Account", o_html)
        self.assertIn('value="user10"', o_html)
        # Still unauthenticated until they finish creating their Visitor account & password
        self.assertEqual(outsider.get("/registrations").status_code, 302)

        # 5. Pausing user1 terminates their live session immediately and blocks login
        with db_mod.db_conn() as con:
            user1_id = con.execute("SELECT id FROM users WHERE username = 'user1'").fetchone()["id"]
        self.client.post(
            "/account",
            data={"_csrf": csrf, "form_kind": "team_update", "uid": str(user1_id), "team_role": "finance", "is_active": "0"},
            follow_redirects=True,
        )
        self.assertEqual(phone_a.get("/registrations").status_code, 302)

        # 6. 5 wrong passwords for parthiv trigger 429 rate-limit lockout
        attacker = self.app.test_client()
        for _ in range(5):
            a_csrf = self._get_csrf(attacker.get("/login").get_data(as_text=True))
            attacker.post("/login", data={"_csrf": a_csrf, "username": "parthiv", "password": "wrong"})
        a_csrf_6 = self._get_csrf(attacker.get("/login").get_data(as_text=True))
        locked_res = attacker.post("/login", data={"_csrf": a_csrf_6, "username": "parthiv", "password": "wrong"})
        self.assertEqual(locked_res.status_code, 429)
        self.assertIn("Too many failed attempts", locked_res.get_data(as_text=True))

    def test_strict_role_permissions_admin_finance_viewer(self) -> None:
        admin_csrf = self._login()

        # Admin seeds a registration + creates Finance (finuser) and Viewer (viewuser) BoD accounts
        reg_res = self.client.post(
            "/registrations/new",
            data={
                "_csrf": admin_csrf,
                "name": "Role Check Guest",
                "phone": "9876500099",
                "email": "rolecheck@example.com",
                "slab_id": "2",
                "home_club": "RC Udaipur",
                "zone": "Zone 1",
                "food": "Regular",
            },
            follow_redirects=True,
        )
        self.assertEqual(reg_res.status_code, 200)
        with db_mod.db_conn() as con:
            rid = int(
                con.execute("SELECT id FROM registrations WHERE phone = '9876500099'").fetchone()["id"]
            )
            og_slab_id = int(con.execute("SELECT id FROM slabs ORDER BY id LIMIT 1").fetchone()["id"])

        bulk_res = self.client.post(
            "/account",
            data={
                "_csrf": admin_csrf,
                "form_kind": "team_bulk_create",
                "roster_text": "finuser,Finance@123,finance\nviewuser,Viewer@123,viewer",
            },
            follow_redirects=True,
        )
        self.assertEqual(bulk_res.status_code, 200)

        # ── 1. FINANCER: ONLY add / update money ─────────────────────────────
        fin_c = self.app.test_client()
        f_login_csrf = self._get_csrf(fin_c.get("/login").get_data(as_text=True))
        f_home = fin_c.post(
            "/login",
            data={"_csrf": f_login_csrf, "username": "finuser", "password": "Finance@123"},
            follow_redirects=True,
        )
        self.assertEqual(f_home.status_code, 200)
        f_csrf = self._get_csrf(f_home.get_data(as_text=True))

        # Allowed money reads & UI check
        pay_html = fin_c.get("/payments").get_data(as_text=True)
        self.assertIn("Update Money", pay_html)
        self.assertIn("Log Unclaimed", pay_html)
        self.assertNotIn("Edit details", pay_html)

        reg_list_html = fin_c.get("/registrations").get_data(as_text=True)
        self.assertIn("Update Money", reg_list_html)
        self.assertNotIn("Delete", reg_list_html)
        self.assertNotIn('href="/account"', reg_list_html)

        # Giving-Access / Account page must ONLY open for Admin
        self.assertEqual(fin_c.get("/account").status_code, 403)
        self.assertEqual(fin_c.post("/account", data={"_csrf": f_csrf}).status_code, 403)

        light_state = fin_c.get("/api/state?light=1")
        self.assertEqual(light_state.status_code, 200)
        self.assertEqual(light_state.get_json()["total"], 1)

        self.assertEqual(fin_c.get("/payments/reconcile").status_code, 200)
        self.assertNotIn("/registrations/new", fin_c.get("/payments/reconcile").get_data(as_text=True))

        # Allowed money updates
        upd_res = fin_c.post(
            f"/registrations/{rid}/payment/update",
            data={
                "_csrf": f_csrf,
                "amount": "6999",
                "payment_method": "NEFT",
                "ocr_reference": "FINUTR99887766",
                "payment_status": "Paid",
            },
            headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(upd_res.status_code, 200)
        self.assertTrue(upd_res.get_json()["ok"])
        with db_mod.db_conn() as con:
            r_row = con.execute("SELECT * FROM registrations WHERE id = ?", (rid,)).fetchone()
            self.assertEqual(r_row["name"], "Role Check Guest")
            self.assertEqual(r_row["phone"], "9876500099")
            self.assertEqual(int(r_row["amount"]), 6999)
            self.assertEqual(r_row["payment_method"], "NEFT")
            self.assertEqual(r_row["ocr_reference"], "FINUTR99887766")
            self.assertEqual(r_row["payment_status"], "Paid")

        unc_res = fin_c.post(
            "/payments/unclaimed",
            data={
                "_csrf": f_csrf,
                "slab_id": str(og_slab_id),
                "amount": "6255",
                "payment_method": "UPI",
                "ocr_reference": "OGFIN123456",
                "notes": "Logged by finuser",
            },
            headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(unc_res.status_code, 200)
        self.assertTrue(unc_res.get_json()["ok"])

        exp_add = fin_c.post(
            "/expenses",
            data={
                "_csrf": f_csrf,
                "title": "Stage Lights Advance",
                "category": "Decor & Stage",
                "vendor": "Raja Lights",
                "amount": "12000",
                "payment_status": "Pending",
                "payment_method": "UPI",
            },
            follow_redirects=False,
        )
        self.assertEqual(exp_add.status_code, 302)
        with db_mod.db_conn() as con:
            eid = int(
                con.execute("SELECT id FROM expenses WHERE title = 'Stage Lights Advance'").fetchone()["id"]
            )
        tog_res = fin_c.post(
            f"/expenses/{eid}/toggle",
            data={"_csrf": f_csrf},
            headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(tog_res.status_code, 200)
        self.assertEqual(tog_res.get_json()["payment_status"], "Paid")
        self.assertEqual(
            fin_c.post("/expenses/budgets", data={"_csrf": f_csrf, "budget_0": "40000"}).status_code,
            302,
        )

        # Financer MUST be blocked (403) from non-money / admin routes
        fin_blocked_gets = [
            "/registrations/new",
            f"/registrations/{rid}/edit",
            "/registrations/import",
            "/slabs",
            "/google-sync",
            "/backup.zip",
            "/activity",
            "/operations",
            "/desk",
            "/passes",
            "/announcements",
        ]
        for path in fin_blocked_gets:
            self.assertEqual(fin_c.get(path).status_code, 403, f"Expected 403 GET {path} for finance")

        fin_blocked_posts = [
            ("/registrations/new", {"_csrf": f_csrf, "name": "Hacked", "phone": "9999988888", "slab_id": "2"}),
            (f"/registrations/{rid}/edit", {"_csrf": f_csrf, "name": "Changed", "phone": "9876500099", "slab_id": "2"}),
            (f"/registrations/{rid}/delete", {"_csrf": f_csrf}),
            ("/registrations/import", {"_csrf": f_csrf}),
            ("/slabs", {"_csrf": f_csrf}),
            ("/google-sync", {"_csrf": f_csrf}),
            ("/google-sync/run", {"_csrf": f_csrf}),
            ("/restore-backup", {"_csrf": f_csrf}),
            (f"/expenses/{eid}/delete", {"_csrf": f_csrf}),
        ]
        for path, payload in fin_blocked_posts:
            res = fin_c.post(path, data=payload)
            self.assertEqual(res.status_code, 403, f"Expected 403 POST {path} for finance")

        # ── 2. VIEWER: STRICTLY READ-ONLY (view only, zero edit/update) ──────
        view_c = self.app.test_client()
        v_login_csrf = self._get_csrf(view_c.get("/login").get_data(as_text=True))
        v_home = view_c.post(
            "/login",
            data={"_csrf": v_login_csrf, "username": "viewuser", "password": "Viewer@123"},
            follow_redirects=True,
        )
        self.assertEqual(v_home.status_code, 200)
        v_csrf = self._get_csrf(v_home.get_data(as_text=True))

        self.assertEqual(view_c.get("/").status_code, 200)
        v_reg_html = view_c.get("/registrations").get_data(as_text=True)
        self.assertNotIn("Bulk Approve", v_reg_html)
        self.assertNotIn("Update Money", v_reg_html)

        v_pay_html = view_c.get("/payments").get_data(as_text=True)
        self.assertIn("Read-Only View", v_pay_html)
        self.assertNotIn("Approve payment", v_pay_html)
        self.assertNotIn("Update Money", v_pay_html)
        self.assertNotIn("Log Money Received", v_pay_html)
        self.assertNotIn("Save note", v_pay_html)

        v_exp_html = view_c.get("/expenses").get_data(as_text=True)
        self.assertIn("Stage Lights Advance", v_exp_html)
        self.assertNotIn("Add Expense", v_exp_html)
        self.assertNotIn("Set Budgets", v_exp_html)

        self.assertEqual(view_c.get("/reports.csv").status_code, 200)
        self.assertEqual(view_c.get("/expenses.csv").status_code, 200)
        self.assertNotIn('href="/account"', v_reg_html)
        self.assertEqual(view_c.get("/account").status_code, 403)
        self.assertEqual(view_c.post("/account", data={"_csrf": v_csrf}).status_code, 403)

        # Viewer MUST get 403 on ALL admin routes + ALL money mutations
        for path in ("/payments/reconcile", "/slabs", "/google-sync", "/backup.zip", "/activity", "/registrations/new", "/account"):
            self.assertEqual(view_c.get(path).status_code, 403, f"Expected 403 GET {path} for viewer")

        view_blocked_posts = [
            ("/expenses", {"_csrf": v_csrf, "title": "Rogue", "amount": "500"}),
            ("/expenses/budgets", {"_csrf": v_csrf, "budget_0": "99999"}),
            (f"/expenses/{eid}/toggle", {"_csrf": v_csrf}),
            (f"/expenses/{eid}/delete", {"_csrf": v_csrf}),
            ("/payments/unclaimed", {"_csrf": v_csrf, "slab_id": str(og_slab_id), "amount": "500"}),
            (f"/registrations/{rid}/payment/update", {"_csrf": v_csrf, "amount": "100", "payment_status": "Pending"}),
            (f"/registrations/{rid}/payment/approve", {"_csrf": v_csrf}),
            (f"/registrations/{rid}/payment/reject", {"_csrf": v_csrf}),
            (f"/registrations/{rid}/review-note", {"_csrf": v_csrf, "review_note": "no"}),
            ("/registrations/bulk-approve", {"_csrf": v_csrf, "rids": str(rid)}),
            ("/payments/batch-ocr", {"_csrf": v_csrf}),
        ]
        for path, payload in view_blocked_posts:
            res = view_c.post(path, data=payload)
            self.assertEqual(res.status_code, 403, f"Expected 403 POST {path} for viewer")

        # ── 3. ADMIN retains full access ─────────────────────────────────────
        self.assertEqual(self.client.get("/account").status_code, 200)
        self.assertIn('href="/account"', self.client.get("/").get_data(as_text=True))
        self.assertEqual(self.client.get("/slabs").status_code, 200)
        self.assertEqual(self.client.get("/activity").status_code, 200)
        del_exp = self.client.post(
            f"/expenses/{eid}/delete",
            data={"_csrf": admin_csrf},
            headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(del_exp.status_code, 200)

    def test_sponsorships_financial_totals_backup_and_roles(self) -> None:
        admin_csrf = self._login()

        # 1. Admin logs a Received sponsorship (₹50,000), a Pledged sponsorship (₹20,000), and an Expense (₹15,000)
        s1 = self.client.post(
            "/sponsorships",
            data={
                "_csrf": admin_csrf,
                "sponsor_name": "Royal Jewellers Udaipur",
                "tier": "Gold Sponsor",
                "contact_person": "Vikram Soni",
                "phone": "9829011122",
                "amount": "50000",
                "payment_status": "Received",
                "payment_method": "NEFT",
                "utr_reference": "SPONUTR112233",
                "notes": "Main stage banner",
            },
            follow_redirects=True,
        )
        self.assertEqual(s1.status_code, 200)
        self.assertIn("Royal Jewellers Udaipur", s1.get_data(as_text=True))

        s2 = self.client.post(
            "/sponsorships",
            data={
                "_csrf": admin_csrf,
                "sponsor_name": "Sunrise Foods",
                "tier": "Food & Beverage Partner",
                "amount": "20000",
                "payment_status": "Pledged",
            },
            follow_redirects=True,
        )
        self.assertEqual(s2.status_code, 200)

        self.client.post(
            "/expenses",
            data={
                "_csrf": admin_csrf,
                "title": "Welcome Kits",
                "category": "Printing & Kits",
                "amount": "15000",
                "payment_status": "Paid",
            },
            follow_redirects=True,
        )

        # Dashboard & Expenses reflect ₹50,000 received funds in -> ₹35,000 net balance
        dash_html = self.client.get("/").get_data(as_text=True)
        self.assertIn("Total Funds In", dash_html)
        self.assertIn("₹50,000", dash_html)
        self.assertIn("₹35,000", dash_html)
        self.assertIn("Royal Jewellers Udaipur", dash_html)

        exp_html = self.client.get("/expenses").get_data(as_text=True)
        self.assertIn("₹35,000", exp_html)
        self.assertIn("Sponsors ₹50,000", exp_html)

        with db_mod.db_conn() as con:
            pledged_id = int(
                con.execute("SELECT id FROM sponsorships WHERE sponsor_name = 'Sunrise Foods'").fetchone()["id"]
            )
            gold_id = int(
                con.execute("SELECT id FROM sponsorships WHERE sponsor_name = 'Royal Jewellers Udaipur'").fetchone()["id"]
            )

        # 2. CSV Export includes both sponsors
        csv_res = self.client.get("/sponsorships.csv")
        self.assertEqual(csv_res.status_code, 200)
        csv_text = csv_res.get_data(as_text=True)
        self.assertIn("Royal Jewellers Udaipur", csv_text)
        self.assertIn("Sunrise Foods", csv_text)

        # 3. Backup & Restore preserves sponsorships
        zip_bytes = self.client.get("/backup.zip").get_data()
        with db_mod.db_conn() as con:
            con.execute("DELETE FROM sponsorships")
        res_up = self.client.post(
            "/restore-backup",
            data={"_csrf": admin_csrf, "backup_file": (io.BytesIO(zip_bytes), "backup.zip")},
            follow_redirects=True,
        )
        self.assertEqual(res_up.status_code, 200)
        with db_mod.db_conn() as con:
            restored_cnt = int(con.execute("SELECT COUNT(*) FROM sponsorships").fetchone()[0])
            self.assertEqual(restored_cnt, 2)

        # 4. Seed Finance & Viewer accounts to verify strict role rules on Sponsorships
        self.client.post(
            "/account",
            data={
                "_csrf": admin_csrf,
                "form_kind": "team_bulk_create",
                "roster_text": "fin_sp,FinPass@1,finance\nview_sp,ViewPass@1,viewer",
            },
            follow_redirects=True,
        )

        # Finance: can add, edit, toggle; CANNOT delete (403)
        fc = self.app.test_client()
        fc_csrf = self._get_csrf(fc.get("/login").get_data(as_text=True))
        fc_home = fc.post("/login", data={"_csrf": fc_csrf, "username": "fin_sp", "password": "FinPass@1"}, follow_redirects=True)
        f_tok = self._get_csrf(fc_home.get_data(as_text=True))
        self.assertEqual(fc.get("/sponsorships").status_code, 200)
        tog = fc.post(
            f"/sponsorships/{pledged_id}/toggle",
            data={"_csrf": f_tok},
            headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(tog.status_code, 200)
        self.assertEqual(tog.get_json()["payment_status"], "Received")
        self.assertEqual(fc.post(f"/sponsorships/{gold_id}/delete", data={"_csrf": f_tok}).status_code, 403)

        # Viewer: can view /sponsorships & /sponsorships.csv; UI hides Add Sponsorship; ALL mutations return 403
        vc = self.app.test_client()
        vc_csrf = self._get_csrf(vc.get("/login").get_data(as_text=True))
        vc_home = vc.post("/login", data={"_csrf": vc_csrf, "username": "view_sp", "password": "ViewPass@1"}, follow_redirects=True)
        v_tok = self._get_csrf(vc_home.get_data(as_text=True))
        v_html = vc.get("/sponsorships").get_data(as_text=True)
        self.assertEqual(vc.get("/sponsorships").status_code, 200)
        self.assertIn("Royal Jewellers Udaipur", v_html)
        self.assertNotIn("Add Sponsorship", v_html)
        self.assertEqual(vc.get("/sponsorships.csv").status_code, 200)
        self.assertEqual(vc.post("/sponsorships", data={"_csrf": v_tok, "sponsor_name": "Rogue", "amount": "100"}).status_code, 403)
        self.assertEqual(vc.post(f"/sponsorships/{gold_id}/toggle", data={"_csrf": v_tok}).status_code, 403)
        self.assertEqual(vc.post(f"/sponsorships/{gold_id}/delete", data={"_csrf": v_tok}).status_code, 403)

        # Admin: can delete
        del_sp = self.client.post(
            f"/sponsorships/{gold_id}/delete",
            data={"_csrf": admin_csrf},
            headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(del_sp.status_code, 200)

    def test_upgrade_features_upi_merge_catering_audit_budgets_share(self) -> None:
        admin_csrf = self._login()

        # Seed Finance and Viewer users for strict role boundary checks
        self.client.post(
            "/account",
            data={
                "_csrf": admin_csrf,
                "form_kind": "team_bulk_create",
                "roster_text": "fin_upg,FinUpg@1,finance\nview_upg,ViewUpg@1,viewer",
            },
            follow_redirects=True,
        )

        with db_mod.db_conn() as con:
            pend_id = int(
                con.execute(
                    """
                    INSERT INTO registrations
                        (name, email, phone, slab_id, amount, payment_status, zone, food, guest_count, partner_name, partner_food, qr_token, created_at)
                    VALUES
                        ('Pending Couple', 'pc@example.com', '9876500011', 2, 6555, 'Pending', '1', 'Regular', 2, 'Partner One', 'Jain', 'tok-pend-1', '2026-12-12T01:00:00')
                    RETURNING id
                    """
                ).fetchone()["id"]
            )
            unclaimed_id = int(
                con.execute(
                    """
                    INSERT INTO registrations
                        (name, email, phone, slab_id, amount, payment_status, payment_method, ocr_reference, ocr_amount, ocr_status, qr_token, created_at)
                    VALUES
                        ('Unclaimed Payment', '', '', 1, 6255, 'Paid', 'UPI', '671009445980', 6255, 'Verified OCR (UPI)', 'tok-unc-1', '2026-12-12T01:01:00')
                    RETURNING id
                    """
                ).fetchone()["id"]
            )
            keep_id = int(
                con.execute(
                    """
                    INSERT INTO registrations
                        (name, email, phone, slab_id, amount, payment_status, zone, food, qr_token, created_at)
                    VALUES
                        ('Aarav Mehta', 'aarav@example.com', '9876543210', 2, 6555, 'Pending', '2', 'Jain', 'tok-keep-1', '2026-12-12T01:02:00')
                    RETURNING id
                    """
                ).fetchone()["id"]
            )
            dup_id = int(
                con.execute(
                    """
                    INSERT INTO registrations
                        (name, email, phone, slab_id, amount, payment_status, source_key, qr_token, created_at)
                    VALUES
                        ('Aarav Dup', '', '9876543210', 2, 6555, 'Pending', 'google:1:abc123xyz', 'tok-dup-1', '2026-12-12T01:03:00')
                    RETURNING id
                    """
                ).fetchone()["id"]
            )

        # 1. UPI Payment QR before configuration -> 404; Finance/Viewer blocked from setting UPI
        qr_before = self.client.get(f"/registrations/{pend_id}/upi-qr.png")
        self.assertEqual(qr_before.status_code, 404)
        qr_before.close()

        fc = self.app.test_client()
        fc_csrf = self._get_csrf(fc.get("/login").get_data(as_text=True))
        fc_home = fc.post("/login", data={"_csrf": fc_csrf, "username": "fin_upg", "password": "FinUpg@1"}, follow_redirects=True)
        f_tok = self._get_csrf(fc_home.get_data(as_text=True))
        self.assertEqual(fc.post("/settings/upi", data={"_csrf": f_tok, "upi_vpa": "bad@upi"}).status_code, 403)

        vc = self.app.test_client()
        vc_csrf = self._get_csrf(vc.get("/login").get_data(as_text=True))
        vc_home = vc.post("/login", data={"_csrf": vc_csrf, "username": "view_upg", "password": "ViewUpg@1"}, follow_redirects=True)
        v_tok = self._get_csrf(vc_home.get_data(as_text=True))
        self.assertEqual(vc.post("/settings/upi", data={"_csrf": v_tok, "upi_vpa": "bad@upi"}).status_code, 403)

        # Admin saves official UPI ID -> QR PNG renders & Pending WhatsApp includes exact amount
        upi_res = self.client.post(
            "/settings/upi",
            data={"_csrf": admin_csrf, "upi_vpa": "udaanclub@okicici", "upi_payee_name": "UDAAN HIGH FIVE"},
            headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(upi_res.status_code, 200)
        self.assertEqual(upi_res.get_json()["upi_vpa"], "udaanclub@okicici")

        qr_res = self.client.get(f"/registrations/{pend_id}/upi-qr.png")
        self.assertEqual(qr_res.status_code, 200)
        self.assertEqual(qr_res.mimetype, "image/png")
        self.assertTrue(qr_res.data.startswith(b"\x89PNG"))
        qr_res.close()

        pay_html = self.client.get("/payments").get_data(as_text=True)
        self.assertIn("id=\"preview-modal-share\"", pay_html)
        self.assertIn("data-share-text=", pay_html)
        self.assertIn("UPI Pay QR", pay_html)
        self.assertIn("WhatsApp UPI Pay", pay_html)
        self.assertIn("udaanclub%40okicici", pay_html)
        self.assertIn("am%3D6555", pay_html)
        self.assertIn("Claim to Person", pay_html)
        self.assertIn("Merge Dup", pay_html)

        # 2. Merge & Claim role enforcement + DB reconciliation + deleted_sources protection
        self.assertEqual(
            vc.post(f"/registrations/{keep_id}/merge", data={"_csrf": v_tok, "drop_id": str(unclaimed_id)}).status_code,
            403,
        )
        # Finance cannot merge a named duplicate participant
        self.assertEqual(
            fc.post(f"/registrations/{keep_id}/merge", data={"_csrf": f_tok, "drop_id": str(dup_id)}).status_code,
            403,
        )
        # Finance CAN claim Unclaimed Payment into Aarav Mehta (applying OG Gang slab + Paid ₹6,255)
        claim_res = fc.post(
            f"/registrations/{keep_id}/merge",
            data={"_csrf": f_tok, "drop_id": str(unclaimed_id), "use_drop_slab": "1"},
            headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(claim_res.status_code, 200)
        self.assertTrue(claim_res.get_json()["ok"])

        with db_mod.db_conn() as con:
            self.assertIsNone(con.execute("SELECT id FROM registrations WHERE id = ?", (unclaimed_id,)).fetchone())
            merged_row = con.execute("SELECT * FROM registrations WHERE id = ?", (keep_id,)).fetchone()
            self.assertEqual(merged_row["payment_status"], "Paid")
            self.assertEqual(merged_row["slab_id"], 1)
            self.assertEqual(merged_row["amount"], 6255)
            self.assertEqual(merged_row["ocr_reference"], "671009445980")

        # Admin CAN merge duplicate Google Sync row & preserve deleted_sources key
        dup_merge = self.client.post(
            f"/registrations/{keep_id}/merge",
            data={"_csrf": admin_csrf, "drop_id": str(dup_id)},
            headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(dup_merge.status_code, 200)
        with db_mod.db_conn() as con:
            self.assertIsNone(con.execute("SELECT id FROM registrations WHERE id = ?", (dup_id,)).fetchone())
            ds = con.execute("SELECT 1 FROM deleted_sources WHERE key = 'abc123xyz'").fetchone()
            self.assertIsNotNone(ds)

        # 3. Catering Sheet & 1-Tap Copy Report (accessible to all 3 roles; excludes Rejected entries)
        with db_mod.db_conn() as con:
            con.execute(
                """
                INSERT INTO registrations
                    (name, email, phone, slab_id, amount, payment_status, zone, food, guest_count, partner_name, partner_food, qr_token, created_at)
                VALUES
                    ('Cancelled Couple', 'rej@example.com', '9876500099', 4, 12500, 'Rejected', '3', 'Regular', 2, 'Rej Partner', 'Regular', 'tok-rej-1', '2026-12-12T01:09:00')
                """
            )
        for role_client in (self.client, fc, vc):
            c_res = role_client.get("/catering-sheet")
            self.assertEqual(c_res.status_code, 200)
            c_html = c_res.get_data(as_text=True)
            self.assertIn("Hotel Catering Sheet", c_html)
            self.assertIn("Zone × Food Kitchen Matrix", c_html)
            self.assertIn("Partner One", c_html)
            self.assertIn("Copy WhatsApp Report", c_html)
            self.assertNotIn("Rej Partner", c_html)
            self.assertNotIn("Zone 3", c_html)

        reg_html = self.client.get("/registrations").get_data(as_text=True)
        self.assertIn("Catering Sheet", reg_html)
        self.assertIn("Copy Catering", reg_html)

        # Also verify /api/merge-targets role gating and JSON payload
        self.assertEqual(vc.get("/api/merge-targets").status_code, 403)
        mt_res = self.client.get("/api/merge-targets")
        self.assertEqual(mt_res.status_code, 200)
        self.assertTrue(any(t["id"] == keep_id for t in mt_res.get_json()["targets"]))

        # 4. Dashboard Expense Budget Alerts (>=85% and >100%)
        self.client.post(
            "/expenses/budgets",
            data={"_csrf": admin_csrf, "budget_0": "10000", "budget_1": "10000"},
            follow_redirects=True,
        )
        self.client.post(
            "/expenses",
            data={"_csrf": admin_csrf, "title": "Hotel Advance", "category": "Venue", "amount": "11500", "payment_status": "Paid"},
            follow_redirects=True,
        )
        self.client.post(
            "/expenses",
            data={"_csrf": admin_csrf, "title": "Jain Breakfast", "category": "Food & Catering", "amount": "9000", "payment_status": "Pending"},
            follow_redirects=True,
        )
        dash_html = self.client.get("/").get_data(as_text=True)
        self.assertIn("OVER BUDGET", dash_html)
        self.assertIn("NEAR LIMIT", dash_html)
        self.assertIn("115.0%", dash_html)
        self.assertIn("90.0%", dash_html)
        self.assertIn("Catering Sheet", dash_html)

        # 5. Activity Audit Log category tags & search bar (Admin only)
        self.assertEqual(fc.get("/activity").status_code, 403)
        self.assertEqual(vc.get("/activity").status_code, 403)
        act_html = self.client.get("/activity").get_data(as_text=True)
        self.assertIn("data-live-search", act_html)
        self.assertIn("Expenses", act_html)
        self.assertIn("Registrations", act_html)
        self.assertIn("Updated official UPI ID", act_html)
        self.assertIn("Merged/claimed registration", act_html)

    def test_instagram_profile_and_team_directory(self) -> None:
        from PIL import Image

        admin_csrf = self._login()

        # Seed Finance and Viewer users
        self.client.post(
            "/account",
            data={
                "_csrf": admin_csrf,
                "form_kind": "team_bulk_create",
                "roster_text": "fin_prof,FinProf@1,finance\nview_prof,ViewProf@1,viewer",
            },
            follow_redirects=True,
        )

        # 1. Admin visits /profile, sees live Sign-Ins list, and uploads a profile photo + bio + IG handle
        prof_res = self.client.get("/profile")
        self.assertEqual(prof_res.status_code, 200)
        prof_html = prof_res.get_data(as_text=True)
        self.assertIn("@admin", prof_html)
        self.assertIn("profile-nav-pill", prof_html)
        self.assertIn("Recent Sign-Ins (1)", prof_html)

        img_buf = io.BytesIO()
        Image.new("RGB", (600, 300), (30, 90, 210)).save(img_buf, format="PNG")
        img_buf.seek(0)

        upd_res = self.client.post(
            "/profile/update",
            data={
                "_csrf": admin_csrf,
                "display_name": "Parthiv Patel",
                "designation": "Software Architect · Admin",
                "bio": "Built UDAAN HUB for Jaisalmer High Five",
                "phone": "+91 98290 55555",
                "instagram_handle": "https://instagram.com/parthiv.udaan/?utm_source=ig",
                "avatar": (img_buf, "avatar.png"),
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertEqual(upd_res.status_code, 200)
        upd_html = upd_res.get_data(as_text=True)
        self.assertIn("Parthiv Patel", upd_html)
        self.assertIn("Software Architect · Admin", upd_html)
        self.assertIn("@parthiv.udaan", upd_html)
        self.assertIn("https://instagram.com/parthiv.udaan", upd_html)
        self.assertIn("Profile updated!", upd_html)

        with db_mod.db_conn() as con:
            ad_row = con.execute("SELECT * FROM users WHERE username = 'admin'").fetchone()
            avatar_name = ad_row["avatar_file"]
            self.assertTrue(avatar_name and avatar_name.endswith(".jpg"))

        av_res = self.client.get(f"/uploads/{avatar_name}")
        self.assertEqual(av_res.status_code, 200)
        self.assertEqual(av_res.mimetype, "image/jpeg")
        av_res.close()

        # Invalid image file is rejected gracefully without clearing avatar
        bad_res = self.client.post(
            "/profile/update",
            data={
                "_csrf": admin_csrf,
                "display_name": "Parthiv Patel",
                "avatar": (io.BytesIO(b"not-an-image"), "bad.pdf"),
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertIn("Profile photo must be PNG, JPG, JPEG, or WEBP", bad_res.get_data(as_text=True))

        # 2. Admin can browse BoD directory & view Finance/Viewer profiles; non-admin CANNOT view BoD team or other users
        admin_dir = self.client.get("/profile").get_data(as_text=True)
        self.assertIn("BoD Team", admin_dir)
        self.assertIn("iOS &amp; BoD", admin_dir)
        self.assertIn("Google Sync", admin_dir)
        a_fin = self.client.get("/profile/fin_prof")
        self.assertEqual(a_fin.status_code, 200)
        a_fin_html = a_fin.get_data(as_text=True)
        self.assertIn("@fin_prof", a_fin_html)
        self.assertNotIn("Change My Password", a_fin_html)
        self.assertNotIn("Edit Profile", a_fin_html)
        self.assertEqual(self.client.get("/profile/does_not_exist").status_code, 404)

        vc = self.app.test_client()
        vc_csrf = self._get_csrf(vc.get("/login").get_data(as_text=True))
        vc_home = vc.post("/login", data={"_csrf": vc_csrf, "username": "view_prof", "password": "ViewProf@1"}, follow_redirects=True)
        self.assertEqual(vc_home.status_code, 200)

        v_own = vc.get("/profile").get_data(as_text=True)
        self.assertIn("@view_prof", v_own)
        self.assertIn("Change My Password", v_own)
        self.assertNotIn("BoD Team", v_own)
        self.assertNotIn("BoD Crew", v_own)

        # Strict check: Google Sync, iOS/BoD Access & other BoD profiles are completely hidden & blocked for non-admin
        self.assertEqual(vc.get("/profile/admin").status_code, 403)
        self.assertEqual(vc.get("/google-sync").status_code, 403)
        self.assertEqual(vc.get("/account").status_code, 403)
        self.assertEqual(vc.get("/api/pairing-qr").status_code, 403)
        self.assertEqual(vc.get("/backup.zip").status_code, 403)
        for path in ("/", "/registrations", "/payments", "/expenses", "/sponsorships", "/profile"):
            html = vc.get(path).get_data(as_text=True)
            self.assertNotIn("/google-sync", html)
            self.assertNotIn('href="/account"', html)
            self.assertNotIn("iOS &amp; BoD", html)
            self.assertNotIn("BoD Access", html)
            self.assertNotIn("Sync Forms", html)

        # 3. Finance can change their own password via /profile/password, and also never sees Google Sync or iOS/BoD Access
        fc = self.app.test_client()
        fc_csrf = self._get_csrf(fc.get("/login").get_data(as_text=True))
        fc_home = fc.post("/login", data={"_csrf": fc_csrf, "username": "fin_prof", "password": "FinProf@1"}, follow_redirects=True)
        f_tok = self._get_csrf(fc_home.get_data(as_text=True))
        self.assertEqual(fc.get("/profile/admin").status_code, 403)
        self.assertEqual(fc.get("/google-sync").status_code, 403)
        self.assertEqual(fc.get("/account").status_code, 403)
        for path in ("/", "/registrations", "/payments", "/expenses", "/sponsorships", "/profile"):
            html = fc.get(path).get_data(as_text=True)
            self.assertNotIn("/google-sync", html)
            self.assertNotIn('href="/account"', html)
            self.assertNotIn("iOS &amp; BoD", html)
            self.assertNotIn("BoD Access", html)
            self.assertNotIn("Sync Forms", html)
        pw_res = fc.post(
            "/profile/password",
            data={"_csrf": f_tok, "old": "FinProf@1", "new": "FinNew@999", "confirm": "FinNew@999"},
            follow_redirects=True,
        )
        self.assertIn("Password updated cleanly", pw_res.get_data(as_text=True))

        fc2 = self.app.test_client()
        fc2_csrf = self._get_csrf(fc2.get("/login").get_data(as_text=True))
        bad_login = fc2.post("/login", data={"_csrf": fc2_csrf, "username": "fin_prof", "password": "FinProf@1"}, follow_redirects=True)
        self.assertIn("Incorrect password", bad_login.get_data(as_text=True))
        ok_login = fc2.post("/login", data={"_csrf": self._get_csrf(bad_login.get_data(as_text=True)), "username": "fin_prof", "password": "FinNew@999"}, follow_redirects=True)
        self.assertIn("Dashboard", ok_login.get_data(as_text=True))

    def test_admin_only_notifications_sse_and_activity(self) -> None:
        admin_csrf = self._login()

        # Seed Finance and Viewer accounts
        self.client.post(
            "/account",
            data={
                "_csrf": admin_csrf,
                "form_kind": "team_bulk_create",
                "roster_text": "fin_notif,FinNotif@1,finance\nview_notif,ViewNotif@1,viewer",
            },
            follow_redirects=True,
        )

        # 1. Bell button & modal ONLY rendered for Admin, hidden from Finance & Viewer
        admin_dash = self.client.get("/").get_data(as_text=True)
        self.assertIn('id="admin-notif-btn"', admin_dash)
        self.assertIn('id="admin-notif-modal"', admin_dash)
        self.assertIn('data-role="admin"', admin_dash)

        fc = self.app.test_client()
        fc_csrf = self._get_csrf(fc.get("/login").get_data(as_text=True))
        fc_home = fc.post("/login", data={"_csrf": fc_csrf, "username": "fin_notif", "password": "FinNotif@1"}, follow_redirects=True)
        f_tok = self._get_csrf(fc_home.get_data(as_text=True))
        f_html = fc_home.get_data(as_text=True)
        self.assertNotIn("admin-notif-btn", f_html)
        self.assertNotIn("admin-notif-modal", f_html)
        self.assertEqual(fc.get("/api/admin/notifications").status_code, 403)
        self.assertEqual(fc.post("/api/admin/notifications/settings", data={"_csrf": f_tok, "generate": "1"}).status_code, 403)
        self.assertEqual(fc.post("/api/admin/notifications/test", data={"_csrf": f_tok}).status_code, 403)

        vc = self.app.test_client()
        vc_csrf = self._get_csrf(vc.get("/login").get_data(as_text=True))
        vc_home = vc.post("/login", data={"_csrf": vc_csrf, "username": "view_notif", "password": "ViewNotif@1"}, follow_redirects=True)
        v_tok = self._get_csrf(vc_home.get_data(as_text=True))
        v_html = vc_home.get_data(as_text=True)
        self.assertNotIn("admin-notif-btn", v_html)
        self.assertEqual(vc.get("/api/admin/notifications").status_code, 403)
        self.assertEqual(vc.post("/api/admin/notifications/test", data={"_csrf": v_tok}).status_code, 403)

        # 2. SSE isolation + Windows Desktop notifier callback + all activity/login/registration alerts
        desktop_calls: list[tuple[str, str, bool]] = []
        rt_mod.broker.set_desktop_notifier(lambda t, b, is_warn=False: desktop_calls.append((t, b, is_warn)))
        admin_q = rt_mod.broker.subscribe(role="admin")
        fin_q = rt_mod.broker.subscribe(role="finance")
        try:
            # Failed login + registration + Finance money edit
            bad_c = self.app.test_client()
            bad_csrf = self._get_csrf(bad_c.get("/login").get_data(as_text=True))
            bad_c.post("/login", data={"_csrf": bad_csrf, "username": "admin", "password": "wrong_password"})

            self.client.post(
                "/registrations/new",
                data={
                    "_csrf": admin_csrf,
                    "name": "Notif Guest",
                    "phone": "9829099887",
                    "email": "ng@example.com",
                    "slab_id": "2",
                    "zone": "1",
                    "food": "Regular",
                    "payment_status": "Pending",
                },
                follow_redirects=True,
            )

            admin_events = []
            while not admin_q.empty():
                admin_events.append(admin_q.get_nowait())
            fin_events = []
            while not fin_q.empty():
                fin_events.append(fin_q.get_nowait())

            joined_admin = "\n".join(admin_events)
            joined_fin = "\n".join(fin_events)
            self.assertIn("Security Alert", joined_admin)
            self.assertIn("New Registration!", joined_admin)
            self.assertNotIn("Security Alert", joined_fin)
            self.assertNotIn("admin_alert", joined_fin)
            self.assertTrue(any("New Registration!" in t for t, _, _ in desktop_calls))
        finally:
            rt_mod.broker.unsubscribe(admin_q)
            rt_mod.broker.unsubscribe(fin_q)
            rt_mod.broker.set_desktop_notifier(None)

        # 3. Feed pagination (since_id), topic settings, test dispatch, and ntfy push payload
        feed_res = self.client.get("/api/admin/notifications")
        self.assertEqual(feed_res.status_code, 200)
        feed_json = feed_res.get_json()
        self.assertTrue(feed_json["ok"])
        self.assertTrue(any(a["title"] == "New Registration!" for a in feed_json["alerts"]))
        self.assertTrue(any("BoD Sign-In" in a["title"] for a in feed_json["alerts"]))
        prev_id = feed_json["latest_id"]

        gen_res = self.client.post(
            "/api/admin/notifications/settings",
            json={"generate": "1"},
            headers={"X-CSRF-Token": admin_csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        self.assertEqual(gen_res.status_code, 200)
        topic = gen_res.get_json()["notify_topic"]
        self.assertTrue(topic.startswith("udaan-admin-"))

        test_res = self.client.post(
            "/api/admin/notifications/test",
            headers={"X-CSRF-Token": admin_csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        self.assertEqual(test_res.status_code, 200)

        catchup = self.client.get(f"/api/admin/notifications?since_id={prev_id}").get_json()
        self.assertGreaterEqual(len(catchup["new_alerts"]), 2)

        with patch("requests.post") as mock_post:
            mock_post.return_value.ok = True
            with patch.dict("os.environ", {"UDAAN_DISABLE_EXTERNAL_PUSH": ""}):
                ok_push = rt_mod.send_external_push_alert("BoD Sign-In", "@fin_notif signed in", "https://example.com/activity")
            self.assertTrue(ok_push)
            self.assertIn(topic, mock_post.call_args.args[0])
            self.assertEqual(mock_post.call_args.kwargs["headers"]["Title"], "BoD Sign-In")

    def test_member_bridge_api_lookup_and_sponsors(self) -> None:
        csrf = self._login()
        with db_mod.db_conn() as con:
            con.execute(
                """
                INSERT INTO registrations (name, email, phone, slab_id, amount, payment_status, zone, food, home_club, guest_count, partner_name, partner_food, qr_token, created_at)
                VALUES
                    ('Rohan Bridge', 'rb@example.com', '+91 98290 44556', 4, 12500, 'Paid', '1', 'Regular', 'RC Udaipur', 2, 'Priya Bridge', 'Jain', 'tok-br-1', '2026-12-12T00:00:00'),
                    ('Rejected Bridge', 'rj@example.com', '9829077889', 2, 6555, 'Rejected', '2', 'Jain', 'RC Jaipur', 1, NULL, NULL, 'tok-br-2', '2026-12-12T00:01:00')
                """
            )
            con.execute(
                "INSERT INTO sponsorships (sponsor_name, tier, amount, payment_status, created_at) VALUES ('Marwar Palace', 'Title Sponsor', 50000, 'Received', '2026-12-12T00:00:00')"
            )

        # Unconfigured or wrong bridge token -> 403 fail closed
        self.assertEqual(self.client.get("/api/bridge/member-lookup?phone=9829044556").status_code, 403)

        with patch.dict("os.environ", {"HUB_BRIDGE_TOKEN": "bridge-secret-123"}):
            self.assertEqual(self.client.get("/api/bridge/member-lookup?phone=9829044556").status_code, 403)
            self.assertEqual(
                self.client.get("/api/bridge/member-lookup?phone=9829044556", headers={"X-Bridge-Token": "wrong"}).status_code,
                403,
            )

            ok = self.client.get(
                "/api/bridge/member-lookup?phone=9829044556",
                headers={"Authorization": "Bearer bridge-secret-123"},
            )
            self.assertEqual(ok.status_code, 200)
            data = ok.get_json()
            self.assertTrue(data["found"])
            self.assertEqual(data["member"]["name"], "Rohan Bridge")
            self.assertEqual(data["member"]["partner_name"], "Priya Bridge")
            self.assertEqual(data["member"]["zone"], "Zone 1")

            rej = self.client.get(
                "/api/bridge/member-lookup?phone=9829077889",
                headers={"X-Bridge-Token": "bridge-secret-123"},
            ).get_json()
            self.assertFalse(rej["found"])

            sp = self.client.get("/api/bridge/sponsors", headers={"X-Bridge-Token": "bridge-secret-123"}).get_json()
            self.assertEqual(sp["sponsors"][0]["name"], "Marwar Palace")

    def test_sidebar_active_sync_and_live_ist_activity_log(self) -> None:
        self._login()
        # Server renders sidebar-link active on the matching subpage
        reg_html = self.client.get("/registrations").get_data(as_text=True)
        pay_html = self.client.get("/payments").get_data(as_text=True)
        self.assertIn('<a class="sidebar-link active" href="/registrations">', reg_html)
        self.assertIn('<a class="sidebar-link active" href="/payments">', pay_html)

        # softNavigate syncs .sidebar-nav so the blue highlight moves across pages
        js_src = self.client.get("/static/js/app.js?v=20").get_data(as_text=True)
        self.assertIn('doc.querySelector(".sidebar-nav")', js_src)

        # Audit logs record explicit IST offset (+05:30) and /activity renders live IST timestamps
        db_mod.record_audit("parthiv", "Checked live IST", "AuditRow", "Timestamp check")
        with db_mod.db_conn() as con:
            row = con.execute("SELECT created_at FROM audit_logs ORDER BY id DESC LIMIT 1").fetchone()
        self.assertIsNotNone(row)
        self.assertTrue(str(row["created_at"]).endswith("+05:30"))

        act_html = self.client.get("/activity").get_data(as_text=True)
        self.assertIn('data-activity-page="1"', act_html)
        self.assertIn("Live · Original Time (IST)", act_html)
        self.assertIn(" IST<", act_html)

        state_data = self.client.get("/api/state?light=1").get_json()
        self.assertGreater(state_data["latest_audit_id"], 0)

    def test_delete_and_bulk_delete_duplicate_or_fake_entries(self) -> None:
        csrf = self._login()
        with db_mod.db_conn() as con:
            con.execute(
                """
                INSERT INTO registrations (name, email, phone, slab_id, amount, payment_status, source_key, qr_token, created_at)
                VALUES
                    ('Real Member', 'real@example.com', '9829012345', 2, 6555, 'Paid', 'manual:1', 'tok-del-1', '2026-12-18T10:00:00'),
                    ('Dup Entry', 'dup@example.com', '9829012345', 2, 6555, 'Pending', 'google:slab_1:2026-12-18|9829012345', 'tok-del-2', '2026-12-18T10:01:00'),
                    ('Fake Bot Entry', 'fake@example.com', '9999900000', 2, 6555, 'Pending', 'google:slab_1:2026-12-18|9999900000', 'tok-del-3', '2026-12-18T10:02:00')
                """
            )
            ids = [int(r["id"]) for r in con.execute("SELECT id FROM registrations ORDER BY id").fetchall()]
        real_id, dup_id, fake_id = ids

        reg_html = self.client.get("/registrations").get_data(as_text=True)
        self.assertIn("Delete selected", reg_html)
        self.assertIn("Duplicates (2)", reg_html)

        pay_html = self.client.get("/payments").get_data(as_text=True)
        self.assertIn("Delete entry", pay_html)
        self.assertIn("Duplicates (2)", pay_html)

        # Single delete on Payments/Registrations removes entry + records Google Sync tombstone
        del_one = self.client.post(
            f"/registrations/{dup_id}/delete",
            headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        self.assertEqual(del_one.status_code, 200)
        self.assertTrue(del_one.get_json()["ok"])

        # Bulk delete removes selected fake entries + records tombstones
        bulk_del = self.client.post(
            "/registrations/bulk-delete",
            data={"_csrf": csrf, "rids": [str(fake_id)]},
            headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        self.assertEqual(bulk_del.status_code, 200)
        self.assertEqual(bulk_del.get_json()["deleted"], 1)

        with db_mod.db_conn() as con:
            rem = [int(r["id"]) for r in con.execute("SELECT id FROM registrations").fetchall()]
            tombstones = {str(r["key"]) for r in con.execute("SELECT key FROM deleted_sources").fetchall()}
        self.assertEqual(rem, [real_id])
        self.assertIn("2026-12-18|9829012345", tombstones)
        self.assertIn("2026-12-18|9999900000", tombstones)

        # Finance role must NOT be permitted to bulk-delete
        self.client.post(
            "/account",
            data={"_csrf": csrf, "form_kind": "team_bulk_create", "roster_text": "fin_del,Finance@123,finance"},
        )
        fin_c = self.app.test_client()
        f_csrf = self._get_csrf(fin_c.get("/login").get_data(as_text=True))
        fin_c.post("/login", data={"_csrf": f_csrf, "username": "fin_del", "password": "Finance@123"})
        fin_pay = fin_c.get("/payments").get_data(as_text=True)
        self.assertNotIn("Delete entry", fin_pay)
        fin_bulk_res = fin_c.post(
            "/registrations/bulk-delete",
            data={"_csrf": self._get_csrf(fin_pay), "rids": [str(real_id)]},
        )
        self.assertEqual(fin_bulk_res.status_code, 403)

    def test_admin_only_invoice_desk_pending_paid_email_and_delete(self) -> None:
        csrf = self._login()
        with db_mod.db_conn() as con:
            con.execute(
                """
                INSERT INTO registrations (name, email, phone, slab_id, amount, payment_status, payment_method, ocr_reference, qr_token, created_at)
                VALUES
                    ('Paid Delegate', 'paid@example.com', '9829011122', 2, 6555, 'Paid', 'UPI', '671009445980', 'tok-inv-1', '2026-12-19T09:00:00'),
                    ('Pending Delegate', 'pending@example.com', '9829033344', 4, 14555, 'Pending', 'UPI', NULL, 'tok-inv-2', '2026-12-19T09:05:00')
                """
            )
            paid_rid = int(con.execute("SELECT id FROM registrations WHERE email = 'paid@example.com'").fetchone()["id"])
        db_mod.set_setting("google_source_slab_1_url", "https://script.google.com/macros/s/test/exec")
        db_mod.set_setting("google_source_slab_1_token", "tok-secret-1")

        desk_html = self.client.get(f"/invoices?rid={paid_rid}").get_data(as_text=True)
        self.assertIn("Invoice Desk", desk_html)
        self.assertIn("Paid Delegate", desk_html)
        self.assertIn("Pending Bill", desk_html)
        self.assertIn("Paid Receipt", desk_html)

        # Asset endpoints serve logo and fallback static UPI QR cleanly
        logo_res = self.client.get("/invoices/asset/logo")
        self.assertEqual(logo_res.status_code, 200)
        logo_res.close()
        qr_res = self.client.get("/invoices/asset/qr")
        self.assertEqual(qr_res.status_code, 200)
        qr_res.close()

        # 1. Create standalone Couple Pending Bill
        pend_res = self.client.post(
            "/invoices",
            json={
                "delegate_name": "Karan & Riya",
                "email": "karan@example.com",
                "phone": "9876543210",
                "invoice_status": "Pending",
                "slab_key": "couple",
                "slab_label": "Do Dil, Ek Bill",
                "entry_count": 2,
                "unit_price": 14555,
            },
            headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        self.assertEqual(pend_res.status_code, 200)
        pend_inv = pend_res.get_json()["invoice"]
        self.assertEqual(pend_inv["total_amount"], 29110)
        self.assertEqual(pend_inv["invoice_status"], "Pending")
        self.assertTrue(pend_inv["invoice_no"].startswith("UH5-"))

        # 2. Create Paid Invoice & email it (including PDF attachment payload)
        with patch("requests.post") as mock_post:
            mock_post.return_value.ok = True
            mock_post.return_value.json.return_value = {"ok": True, "message": "Sent"}

            mail_reg = self.client.post(
                f"/registrations/{paid_rid}/email-invoice",
                headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
            )
            self.assertEqual(mail_reg.status_code, 200)
            mail_data = mail_reg.get_json()
            self.assertTrue(mail_data["ok"])
            self.assertEqual(mail_data["emailed_to"], "paid@example.com")
            sent_payload = mock_post.call_args.kwargs["json"]
            self.assertEqual(sent_payload["to"], "paid@example.com")
            self.assertIn("Paid Invoice", sent_payload["subject"])
            self.assertIn("671009445980", sent_payload["htmlBody"])

            # Direct email with PDF attachment from Invoice Desk
            mail_direct = self.client.post(
                f"/invoices/{pend_inv['id']}/email",
                json={"email": "karan@example.com", "pdf_base64": "JVBERi0xLjQK", "pdf_filename": "Karan_Riya-Udaan.pdf"},
                headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
            )
            self.assertEqual(mail_direct.status_code, 200)
            self.assertEqual(mock_post.call_args.kwargs["json"]["attachmentName"], "Karan_Riya-Udaan.pdf")

        # 3. Toggle Pending -> Paid and export CSV
        tog = self.client.post(
            f"/invoices/{pend_inv['id']}/status",
            json={"status": "Paid", "utr_ref": "UTR998877"},
            headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        self.assertEqual(tog.status_code, 200)
        self.assertEqual(tog.get_json()["invoice_status"], "Paid")

        csv_res = self.client.get("/invoices/export.csv")
        self.assertEqual(csv_res.status_code, 200)
        self.assertIn("Karan & Riya", csv_res.get_data(as_text=True))

        # 4. Admin Delete removes invoice cleanly
        del_res = self.client.post(
            f"/invoices/{pend_inv['id']}/delete",
            headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        self.assertEqual(del_res.status_code, 200)
        with db_mod.db_conn() as con:
            left = con.execute("SELECT id FROM invoices WHERE id = ?", (pend_inv["id"],)).fetchone()
        self.assertIsNone(left)

        # 5. Strict Admin-Only check: Finance and Viewer must get 403 and see zero Invoice links/buttons
        self.client.post(
            "/account",
            data={"_csrf": csrf, "form_kind": "team_bulk_create", "roster_text": "fin_inv,Finance@123,finance\nview_inv,Viewer@123,viewer"},
        )
        for uname, pw in (("fin_inv", "Finance@123"), ("view_inv", "Viewer@123")):
            cli = self.app.test_client()
            l_csrf = self._get_csrf(cli.get("/login").get_data(as_text=True))
            home_res = cli.post("/login", data={"_csrf": l_csrf, "username": uname, "password": pw}, follow_redirects=True)
            home_html = home_res.get_data(as_text=True)
            u_csrf = self._get_csrf(home_html)
            self.assertNotIn('href="/invoices"', home_html)
            self.assertEqual(cli.get("/invoices").status_code, 403)
            self.assertEqual(cli.post("/invoices", data={"_csrf": u_csrf, "delegate_name": "Test"}).status_code, 403)
            self.assertEqual(cli.post(f"/registrations/{paid_rid}/email-invoice", data={"_csrf": u_csrf}).status_code, 403)
            self.assertEqual(cli.post("/invoices/1/delete", data={"_csrf": u_csrf}).status_code, 403)

    def test_invoice_direct_entry_zone3_regular_approve_and_upload_parse(self) -> None:
        csrf = self._login()

        # 1. Upload & parse an external invoice (e.g. Chintan Patel PDF/text)
        fake_pdf = b"%PDF-1.4\n1 0 obj << /Type /Catalog >> endobj\ntrailer << /Root 1 0 R >>\n%%EOF"
        parse_res = self.client.post(
            "/invoices/parse",
            data={
                "_csrf": csrf,
                "invoice_file": (io.BytesIO(fake_pdf), "Chintan_Patel-Udaan.pdf"),
                "raw_text": (
                    "Payment invoice\n"
                    "Invoice no. UH5-261219-001-ABCD\n"
                    "DELEGATE\n"
                    "Chintan Patel\n"
                    "SLAB\n"
                    "Do Dil, Ek Bill\n"
                    "1 couple\n"
                    "AMOUNT PAYABLE\n"
                    "₹14,555\n"
                    "PAYMENT PENDING\n"
                ),
            },
            content_type="multipart/form-data",
            headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        self.assertEqual(parse_res.status_code, 200)
        p_json = parse_res.get_json()
        self.assertTrue(p_json["ok"])
        ex = p_json["extracted"]
        self.assertEqual(ex["delegate_name"], "Chintan Patel")
        self.assertEqual(ex["invoice_no"], "UH5-261219-001-ABCD")
        self.assertEqual(ex["slab_key"], "couple")
        self.assertEqual(ex["total_amount"], 14555)
        self.assertEqual(ex["invoice_status"], "Pending")
        self.assertEqual(ex["zone"], "Zone 3")
        self.assertEqual(ex["food"], "Regular")

        # 2. Save imported Pending Bill -> creates Direct Hub Entry with default Zone 3 & Regular
        create_res = self.client.post(
            "/invoices",
            json={
                "delegate_name": ex["delegate_name"],
                "invoice_no": ex["invoice_no"],
                "slab_key": ex["slab_key"],
                "slab_label": ex["slab_label"],
                "entry_count": 1,
                "unit_price": 14555,
                "total_amount": 14555,
                "invoice_status": "Pending",
                "invoice_file": p_json["saved_file"],
                "sync_to_hub": True,
            },
            headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        self.assertEqual(create_res.status_code, 200)
        inv = create_res.get_json()["invoice"]
        reg_id = inv["registration_id"]
        self.assertIsNotNone(reg_id)

        with db_mod.db_conn() as con:
            reg_row = con.execute("SELECT * FROM registrations WHERE id = ?", (reg_id,)).fetchone()
        self.assertEqual(reg_row["payment_status"], "Pending")
        self.assertEqual(reg_row["zone"], "Zone 3")
        self.assertEqual(reg_row["food"], "Regular")
        self.assertEqual(reg_row["guest_count"], 2)

        # Dashboard shows Pending (14,555 expected, 0 collected, Zone 3 headcount = 2)
        dash_before = self.client.get("/api/state").get_json()
        self.assertEqual(dash_before["pending"], 1)
        self.assertEqual(dash_before["paid"], 0)
        self.assertEqual(dash_before["revenue"], 0)
        self.assertEqual(dash_before["expected_revenue"], 14555)
        self.assertEqual(dash_before["headcount"], 2)

        # 3. Approve Pending Bill -> marks Paid & recalculates Dashboard Revenue & Catering immediately
        app_res = self.client.post(
            f"/invoices/{inv['id']}/status",
            json={"status": "Paid", "utr_ref": "998877665544"},
            headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        self.assertEqual(app_res.status_code, 200)
        dash_after = self.client.get("/api/state").get_json()
        self.assertEqual(dash_after["paid"], 1)
        self.assertEqual(dash_after["pending"], 0)
        self.assertEqual(dash_after["revenue"], 14555)
        self.assertEqual(dash_after["zone_food_matrix"][0]["label"], "Zone 3")
        self.assertEqual(dash_after["zone_food_matrix"][0]["cells"]["Regular"]["paid"], 2)

        # 4. Deleting the direct invoice removes both the invoice and its direct registration cleanly
        del_res = self.client.post(
            f"/invoices/{inv['id']}/delete",
            json={"remove_entry": "1"},
            headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        self.assertEqual(del_res.status_code, 200)
        dash_clean = self.client.get("/api/state").get_json()
        self.assertEqual(dash_clean["total"], 0)

        # 5. Zone 1/2/3 & Food options with Auto-Add After Paid + QR-free VIP Paid design check
        def_pend = self.client.post(
            "/invoices",
            json={
                "delegate_name": "Meera ZoneOne",
                "slab_key": "single",
                "slab_label": "Not Early Slab",
                "unit_price": 6555,
                "invoice_status": "Pending",
                "zone": "Zone 1",
                "food": "Jain",
                "email": "meera@example.com",
                "sync_to_hub": False,
            },
            headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        ).get_json()["invoice"]
        self.assertIsNone(def_pend["registration_id"])
        self.assertEqual(self.client.get("/api/state").get_json()["total"], 0)

        # Approving Paid automatically adds Meera to Hub in Zone 1 · Jain
        self.client.post(
            f"/invoices/{def_pend['id']}/status",
            json={"status": "Paid", "utr_ref": "VIP112233"},
            headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        dash_z1 = self.client.get("/api/state").get_json()
        self.assertEqual(dash_z1["paid"], 1)
        self.assertEqual(dash_z1["revenue"], 6555)
        self.assertEqual(dash_z1["zone_food_matrix"][0]["label"], "Zone 1")
        self.assertEqual(dash_z1["zone_food_matrix"][0]["cells"]["Jain"]["paid"], 1)

        # Verify Paid invoice JS removes QR image inside Paid stub
        _inv_js_r = self.client.get("/static/js/invoices.js?v=6")
        js_inv = _inv_js_r.get_data(as_text=True)
        _inv_js_r.close()
        paid_block = js_inv.split("const stubBody = isPaid", 1)[1].split(": `", 1)[0]
        self.assertNotIn('data-keep="qr"', paid_block)
        self.assertIn("OFFICIAL SEAT LOCKED · NO PAYMENT DUE", paid_block)

    def test_watermarks_invoice_edit_bulk_mail_rooms_and_clubs(self) -> None:
        import html as html_lib
        import re as re_mod

        wm = "Parthiv Patel | AI & Software Developer | Founder : @KAVIQ"

        def _plain(raw: str) -> str:
            return html_lib.unescape(re_mod.sub(r"<[^>]+>", "", raw))

        # 1. Developer watermark on login, dashboard, invoices page, and invoice JS PDF generator
        login_html = self.client.get("/login").get_data(as_text=True)
        self.assertIn(wm, _plain(login_html))

        csrf = self._login()
        self.assertIn(wm, _plain(self.client.get("/").get_data(as_text=True)))
        self.assertIn(wm, _plain(self.client.get("/invoices").get_data(as_text=True)))
        js_inv_res = self.client.get("/static/js/invoices.js?v=5")
        js_inv = html_lib.unescape(js_inv_res.get_data(as_text=True))
        js_inv_res.close()
        self.assertIn(wm, js_inv)

        # 2. Direct Paid Invoice + Inline Edit synced back to registrations + Emails + PNGs
        create_res = self.client.post(
            "/invoices",
            json={
                "delegate_name": "Kaviq Paid Guest",
                "email": "paidvip@example.com",
                "phone": "9898980001",
                "total_amount": 6555,
                "slab_label": "Early Bird",
                "zone": "Zone 3",
                "food": "Regular",
                "invoice_status": "Paid",
            },
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(create_res.status_code, 200)
        inv = create_res.get_json()["invoice"]
        iid = int(inv["id"])
        rid = int(inv["registration_id"])

        upd_res = self.client.post(
            f"/invoices/{iid}/update",
            json={
                "delegate_name": "Kaviq Paid Guest",
                "email": "updatedvip@example.com",
                "phone": "9898980001",
                "zone": "Zone 2",
                "food": "Jain",
                "partner_food": "Jain",
                "utr_ref": "UTR99887766",
                "total_amount": 6555,
            },
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(upd_res.status_code, 200)
        upd_json = upd_res.get_json()
        self.assertTrue(upd_json["ok"])
        self.assertEqual(upd_json["invoice"]["zone"], "Zone 2")
        self.assertEqual(upd_json["invoice"]["food"], "Jain")

        with db_mod.db_conn() as con:
            reg_row = con.execute(
                """
                SELECT r.*, s.name AS slab_name, s.email_badge, s.email_subject, s.email_body, s.price AS slab_price
                FROM registrations r
                JOIN slabs s ON s.id = r.slab_id
                WHERE r.id = ?
                """,
                (rid,),
            ).fetchone()
            inv_row = con.execute("SELECT * FROM invoices WHERE id = ?", (iid,)).fetchone()
        self.assertEqual(reg_row["zone"], "Zone 2")
        self.assertEqual(reg_row["food"], "Jain")
        self.assertEqual(reg_row["email"], "updatedvip@example.com")
        self.assertEqual(reg_row["ocr_reference"], "UTR99887766")

        conf_mail = svc_mod.build_confirmation_email(reg_row)
        inv_mail = svc_mod.build_invoice_email(inv_row, reg=reg_row)
        self.assertIn(wm, _plain(conf_mail["htmlBody"]))
        self.assertIn(wm, conf_mail["textBody"])
        self.assertIn(wm, _plain(inv_mail["htmlBody"]))
        self.assertIn(wm, inv_mail["textBody"])

        pass_png = self.client.get(f"/registrations/{rid}/receipt.png")
        self.assertEqual(pass_png.status_code, 200)
        pass_png.close()

        db_mod.set_setting("upi_vpa", "udaan@okaxis")
        qr_png = self.client.get(f"/registrations/{rid}/upi-qr.png")
        self.assertEqual(qr_png.status_code, 200)
        qr_png.close()

        # 3. Bulk email unsent Paid invoices
        db_mod.set_setting("google_source_og_gang_url", "https://script.google.com/macros/s/og/exec")
        db_mod.set_setting("google_source_og_gang_token", "og-tok")

        class FakeMailResp:
            ok = True

            def raise_for_status(self) -> None:
                pass

            def json(self) -> dict:
                return {"ok": True}

        with patch("udaan_hub.services.requests.post", return_value=FakeMailResp()):
            bulk1 = self.client.post("/invoices/email-unsent-paid", headers={"X-CSRF-Token": csrf})
            self.assertEqual(bulk1.status_code, 200)
            self.assertEqual(bulk1.get_json()["sent"], 1)

            bulk2 = self.client.post("/invoices/email-unsent-paid", headers={"X-CSRF-Token": csrf})
            self.assertEqual(bulk2.status_code, 200)
            self.assertEqual(bulk2.get_json()["sent"], 0)

        # 4. Duplicate form entry matching invoice phone flags 'Invoice Match' pill + seed couple & pending club member
        with db_mod.db_conn() as con:
            con.execute(
                """
                INSERT INTO registrations
                    (name, email, phone, slab_id, amount, payment_status, zone, food, home_club, source_key, qr_token, created_at)
                VALUES
                    ('Duplicate Form Entry', 'dup@example.com', '9898980001', 2, 6555, 'Pending', 'Zone 2', 'Regular', 'Rotaract Diamond', 'form:dup_inv_1', 'dup-inv-tok', '2026-12-19T12:00:00')
                """
            )
            con.execute(
                """
                INSERT INTO registrations
                    (name, email, phone, slab_id, amount, payment_status, zone, food, home_club, guest_count, partner_name, qr_token, created_at)
                VALUES
                    ('Couple Lead', 'cp@example.com', '9898980002', 2, 13000, 'Paid', 'Zone 1', 'Regular', 'Rotaract Diamond', 2, 'Couple Partner', 'cp-tok', '2026-12-19T12:01:00')
                """
            )

        reg_html = self.client.get("/registrations").get_data(as_text=True)
        self.assertIn("Invoice Match", reg_html)

        # 5. Hotel Rooms Allotment & CSV + Clubs Leaderboard
        auto_res = self.client.post(
            "/rooms/auto-couples",
            headers={
                "X-CSRF-Token": csrf,
                "X-Requested-With": "XMLHttpRequest",
                "Accept": "application/json",
            },
        )
        self.assertEqual(auto_res.status_code, 200)
        self.assertGreaterEqual(auto_res.get_json()["assigned"], 1)

        assign_res = self.client.post(
            "/rooms/assign",
            data={"_csrf": csrf, "rid": str(rid), "room": "205"},
            headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        self.assertEqual(assign_res.status_code, 200)
        self.assertEqual(assign_res.get_json()["room"], "205")

        rooms_html = self.client.get("/rooms").get_data(as_text=True)
        self.assertIn("C-101", rooms_html)
        self.assertIn("205", rooms_html)
        self.assertIn(wm, _plain(rooms_html))

        rooms_csv = self.client.get("/rooms.csv")
        self.assertEqual(rooms_csv.status_code, 200)
        csv_txt = rooms_csv.get_data(as_text=True)
        self.assertIn("205", csv_txt)
        self.assertIn("C-101", csv_txt)
        rooms_csv.close()

        clubs_html = self.client.get("/clubs").get_data(as_text=True)
        self.assertIn("Rotaract Diamond", clubs_html)
        self.assertIn("WhatsApp Dues", clubs_html)

        # 6. Role permissions: Finance blocked from /rooms; Viewer read-only on /rooms & /clubs
        self.client.post(
            "/account",
            data={
                "_csrf": csrf,
                "form_kind": "team_bulk_create",
                "roster_text": "fin_rm,Finance@123,finance\nview_rm,Viewer@123,viewer",
            },
            follow_redirects=True,
        )
        for uname, pw, expected_rooms_get in (("fin_rm", "Finance@123", 403), ("view_rm", "Viewer@123", 200)):
            cli = self.app.test_client()
            lg_csrf = self._get_csrf(cli.get("/login").get_data(as_text=True))
            lg = cli.post("/login", data={"_csrf": lg_csrf, "username": uname, "password": pw}, follow_redirects=True)
            u_csrf = self._get_csrf(lg.get_data(as_text=True))
            self.assertEqual(cli.get("/rooms").status_code, expected_rooms_get)
            self.assertEqual(cli.get("/clubs").status_code, 200)
            self.assertEqual(
                cli.post("/rooms/assign", data={"_csrf": u_csrf, "rid": str(rid), "room": "999"}).status_code,
                403,
            )
            self.assertEqual(
                cli.post(f"/invoices/{iid}/update", data={"_csrf": u_csrf, "zone": "Zone 1"}).status_code,
                403,
            )

    def test_dual_invoice_designs_mobile_and_smooth_ux(self) -> None:
        csrf = self._login()

        # 1. Whole-app Quick Jump command palette & Back-to-Top button present on authenticated pages
        home_html = self.client.get("/").get_data(as_text=True)
        self.assertIn('id="cmdk-modal"', home_html)
        self.assertIn('id="cmdk-open-btn"', home_html)
        self.assertIn('id="scroll-top-btn"', home_html)
        self.assertIn('id="topbar-logout-btn"', home_html)
        self.assertIn("app.css?v=37", home_html)
        self.assertIn("app.js?v=32", home_html)
        self.assertIn("invoices.js?v=11", home_html)

        css_res = self.client.get("/static/css/app.css?v=37")
        css_txt = css_res.get_data(as_text=True)
        css_res.close()
        self.assertIn("@view-transition", css_txt)
        self.assertIn(".inv-paper.inv-min", css_txt)
        self.assertIn(".inv-min-inner", css_txt)
        self.assertIn(".topbar-logout-btn", css_txt)
        self.assertIn("touch-action: manipulation", css_txt)

        inv_page = self.client.get("/invoices").get_data(as_text=True)
        self.assertIn("inv-structured-form", inv_page)
        self.assertIn('id="inv-act-zoom"', inv_page)
        self.assertIn('id="inv-hero-chip"', inv_page)

        inv_js_res = self.client.get("/static/js/invoices.js?v=11")
        inv_js = inv_js_res.get_data(as_text=True)
        inv_js_res.close()
        self.assertIn("buildPendingMinimalInvoiceHtml", inv_js)
        self.assertIn("FALLBACK_SVG_LOGO", inv_js)
        self.assertIn("inv-act-print", inv_js)
        self.assertIn("checkPaperTight", inv_js)

        # 2. Dual invoice email HTML templates: Minimal Pending Bill vs Royal VIP Paid Receipt
        pend_res = self.client.post(
            "/invoices",
            json={
                "delegate_name": "Pending Minimal Delegate",
                "email": "pendmin@example.com",
                "phone": "9876500011",
                "total_amount": 6555,
                "zone": "Zone 2",
                "food": "Jain",
                "invoice_status": "Pending",
            },
            headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        self.assertEqual(pend_res.status_code, 200)
        pend_inv = pend_res.get_json()["invoice"]

        paid_res = self.client.post(
            "/invoices",
            json={
                "delegate_name": "Paid Luxury VIP",
                "email": "paidlux@example.com",
                "phone": "9876500022",
                "total_amount": 14555,
                "slab_key": "couple",
                "slab_label": "Do Dil, Ek Bill",
                "zone": "Zone 1",
                "food": "Regular",
                "utr_ref": "UTR55443322",
                "invoice_status": "Paid",
            },
            headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        self.assertEqual(paid_res.status_code, 200)
        paid_inv = paid_res.get_json()["invoice"]

        pend_mail = svc_mod.build_invoice_email(pend_inv)
        paid_mail = svc_mod.build_invoice_email(paid_inv)
        self.assertIn("Quick UPI Payment Details", pend_mail["htmlBody"])
        self.assertNotIn("ALL-ACCESS VIP RECEIPT", pend_mail["htmlBody"])
        self.assertIn("ALL-ACCESS VIP RECEIPT", paid_mail["htmlBody"])
        self.assertNotIn("Quick UPI Payment Details", paid_mail["htmlBody"])

    def test_pdf_exports_pnl_travel_kit_and_pending_followup(self) -> None:
        csrf = self._login()

        # 1. Seed registration (Paid & Pending), expense, sponsorship & unlinked Pending Invoice
        with db_mod.db_conn() as con:
            r1_id = int(con.execute(
                """
                INSERT INTO registrations (name, email, phone, slab_id, amount, payment_status, zone, food, home_club, room, qr_token, created_at)
                VALUES ('Rohan Paid', 'rohan@example.com', '9876540001', 2, 6555, 'Paid', 'Zone 1', 'Regular', 'RC Patan', '101', 'tok-pdf-1', '2026-12-20T09:00:00')
                RETURNING id
                """
            ).fetchone()["id"])
            r2_id = int(con.execute(
                """
                INSERT INTO registrations (name, email, phone, slab_id, amount, payment_status, zone, food, home_club, qr_token, created_at)
                VALUES ('Meera Gate', 'meera@example.com', '9876540002', 2, 6555, 'Pending', 'Zone 2', 'Jain', 'RC Patan', 'tok-pdf-2', '2026-12-20T09:05:00')
                RETURNING id
                """
            ).fetchone()["id"])
            con.execute(
                "INSERT INTO expenses (title, category, vendor, amount, payment_status, created_at) VALUES ('Hotel Advance', 'Venue', 'The Fern', 4000, 'Paid', '2026-12-20T09:10:00')"
            )
            con.execute(
                "INSERT INTO sponsorships (sponsor_name, tier, amount, payment_status, created_at) VALUES ('Kaviq Gold', 'Gold Sponsor', 10000, 'Received', '2026-12-20T09:15:00')"
            )

        pend_inv = self.client.post(
            "/invoices",
            json={
                "delegate_name": "Pending Dash Bill",
                "email": "p_bill@example.com",
                "phone": "9876540009",
                "total_amount": 6555,
                "invoice_status": "Pending",
                "sync_to_hub": False,
            },
            headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        ).get_json()["invoice"]
        self.assertIsNotNone(pend_inv["id"])

        # 2. Dashboard displays Pending Invoices notice & Net P&L card
        dash_html = self.client.get("/").get_data(as_text=True)
        self.assertIn("INVOICES PENDING", dash_html)
        self.assertIn("Live Event Net P&amp;L &amp; Projected Cashflow", dash_html)
        self.assertIn("/financial-report.pdf", dash_html)

        # 3. Audited Financial P&L page shows exact Cash-In-Hand (6555 + 10000 - 4000 = 12,555)
        pnl_html = self.client.get("/financial-report").get_data(as_text=True)
        self.assertIn("₹12,555", pnl_html)
        self.assertIn("Kaviq Gold", pnl_html)

        # 4. Travel & Coaches assignment + boarding roll call
        coach_res = self.client.post(
            "/travel/assign",
            json={"rid": r1_id, "transport": "Bus 1 (AC Sleeper)"},
            headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        self.assertEqual(coach_res.status_code, 200)
        self.assertEqual(coach_res.get_json()["transport"], "Bus 1 (AC Sleeper)")

        board_res = self.client.post(
            "/travel/board",
            json={"rid": r1_id},
            headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        self.assertEqual(board_res.status_code, 200)
        self.assertEqual(board_res.get_json()["boarded"], 1)

        travel_html = self.client.get("/travel").get_data(as_text=True)
        self.assertIn("Bus 1 (AC Sleeper)", travel_html)
        self.assertIn("Boarded", travel_html)

        # 5. Venue Desk Welcome Kit toggle & Gate Payment Alert
        kit_res = self.client.post(
            f"/desk/{r1_id}/kit",
            headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        self.assertEqual(kit_res.status_code, 200)
        self.assertEqual(kit_res.get_json()["kit_issued"], 1)
        desk_html = self.client.get("/desk").get_data(as_text=True)
        self.assertIn("Kit Given", desk_html)
        self.assertIn("Gate Alert: Payment Pending", desk_html)

        # 6. Batch Mail Unsent Pending Invoices
        db_mod.set_setting("google_source_og_gang_url", "https://script.google.com/macros/s/og/exec")
        db_mod.set_setting("google_source_og_gang_token", "og-tok")

        class FakePendingMailResp:
            ok = True

            def raise_for_status(self) -> None:
                pass

            def json(self) -> dict:
                return {"ok": True}

        with patch("udaan_hub.services.requests.post", return_value=FakePendingMailResp()):
            pm_res = self.client.post("/invoices/email-unsent-pending", headers={"X-CSRF-Token": csrf})
            self.assertEqual(pm_res.status_code, 200)
            self.assertEqual(pm_res.get_json()["sent"], 1)

        # 7. ALL Colorful Structured PDF Exports return valid %PDF- binary documents
        for pdf_url in (
            "/reports.pdf",
            "/reports.pdf?status=Paid&zone=Zone+1",
            "/expenses.pdf",
            "/sponsorships.pdf",
            "/invoices/export.pdf",
            "/rooms.pdf",
            "/travel.pdf",
            "/financial-report.pdf",
        ):
            r_pdf = self.client.get(pdf_url)
            self.assertEqual(r_pdf.status_code, 200, f"Expected 200 on {pdf_url}")
            self.assertEqual(r_pdf.mimetype, "application/pdf", f"Expected application/pdf on {pdf_url}")
            pdf_bytes = r_pdf.get_data()
            r_pdf.close()
            self.assertTrue(pdf_bytes.startswith(b"%PDF-"), f"Invalid PDF magic bytes on {pdf_url}")

        # 8. Role guards on new routes
        self.client.post(
            "/account",
            data={
                "_csrf": csrf,
                "form_kind": "team_bulk_create",
                "roster_text": "fin_u2,FinU2@123,finance\nview_u2,ViewU2@123,viewer",
            },
            follow_redirects=True,
        )
        fin_cli = self.app.test_client()
        f_csrf = self._get_csrf(fin_cli.get("/login").get_data(as_text=True))
        fin_lg = fin_cli.post("/login", data={"_csrf": f_csrf, "username": "fin_u2", "password": "FinU2@123"}, follow_redirects=True)
        fin_csrf = self._get_csrf(fin_lg.get_data(as_text=True))
        self.assertEqual(fin_cli.get("/financial-report").status_code, 200)
        self.assertEqual(fin_cli.get("/financial-report.pdf").status_code, 200)
        self.assertEqual(fin_cli.get("/travel").status_code, 403)
        self.assertEqual(fin_cli.get("/travel.pdf").status_code, 403)
        self.assertEqual(fin_cli.get("/rooms.pdf").status_code, 403)
        self.assertEqual(fin_cli.post(f"/desk/{r2_id}/kit", data={"_csrf": fin_csrf}).status_code, 403)

        view_cli = self.app.test_client()
        v_csrf = self._get_csrf(view_cli.get("/login").get_data(as_text=True))
        view_lg = view_cli.post("/login", data={"_csrf": v_csrf, "username": "view_u2", "password": "ViewU2@123"}, follow_redirects=True)
        view_csrf = self._get_csrf(view_lg.get_data(as_text=True))
        self.assertEqual(view_cli.get("/travel").status_code, 200)
        self.assertEqual(view_cli.get("/travel.pdf").status_code, 200)
        self.assertEqual(view_cli.get("/financial-report").status_code, 403)
        self.assertEqual(view_cli.post("/travel/assign", data={"_csrf": view_csrf, "rid": str(r2_id), "transport": "Bus 2"}).status_code, 403)

    def test_couple_google_sync_save_and_inspect_fields(self) -> None:
        csrf = self._login()
        slab1_url = "https://script.google.com/macros/s/slab1-test/exec"
        couple_url = "https://script.google.com/macros/s/couple-test/exec"

        class FakeSheetResp:
            def __init__(self, payload: dict) -> None:
                self._payload = payload

            def raise_for_status(self) -> None:
                pass

            def json(self) -> dict:
                return self._payload

        slab1_payload = {
            "ok": True,
            "headers": [
                "Timestamp",
                "Full Name",
                "Mobile Number",
                "Email Address",
                "Home Club",
                "Zone",
                "Food Preference",
                "UTR Number",
            ],
            "rows": [
                {
                    "rowNumber": 2,
                    "values": [
                        "2026-12-20 10:00:00",
                        "Aarav Mehta",
                        "9898112233",
                        "aarav@example.com",
                        "Rotaract Elite",
                        "Zone 1",
                        "Regular",
                        "UTRSLAB1001",
                    ],
                }
            ],
        }
        couple_payload = {
            "ok": True,
            "headers": [
                "Timestamp",
                "Partner 1 Name",
                "Mobile Number",
                "Email Address",
                "Home Club",
                "Zone",
                "Food Preference",
                "Partner 2 Name",
                "Partner 2 Food",
                "UTR Number",
            ],
            "rows": [
                {
                    "rowNumber": 2,
                    "values": [
                        "2026-12-20 10:15:00",
                        "Rohan Shah",
                        "9876543210",
                        "rohan@example.com",
                        "Rotaract Surat",
                        "Zone 2",
                        "Regular",
                        "Meera Shah",
                        "Jain",
                        "UTRCOUPLE2026",
                    ],
                }
            ],
        }

        def fake_get(url: str, params=None, timeout=20, **kwargs):
            if "couple-test" in str(url):
                return FakeSheetResp(couple_payload)
            return FakeSheetResp(slab1_payload)

        with patch("udaan_hub.services.requests.get", side_effect=fake_get):
            save_res = self.client.post(
                "/google-sync",
                data={
                    "_csrf": csrf,
                    "url_og_gang": "",
                    "token_og_gang": "",
                    "url_slab_1": slab1_url,
                    "token_slab_1": "tok-s1",
                    "url_slab_2": "",
                    "token_slab_2": "",
                    "url_couple": couple_url,
                    "token_couple": "tok-cp",
                    "sync_now": "1",
                },
                follow_redirects=True,
            )
            self.assertEqual(save_res.status_code, 200)

        with db_mod.db_conn() as con:
            couple_row = con.execute(
                "SELECT * FROM registrations WHERE source_key LIKE 'google:couple:%'"
            ).fetchone()
            slab1_row = con.execute(
                "SELECT * FROM registrations WHERE source_key LIKE 'google:slab_1:%'"
            ).fetchone()

        self.assertIsNotNone(couple_row)
        self.assertEqual(couple_row["name"], "Rohan Shah")
        self.assertEqual(couple_row["partner_name"], "Meera Shah")
        self.assertEqual(couple_row["food"], "Regular")
        self.assertEqual(couple_row["partner_food"], "Jain")
        self.assertEqual(couple_row["zone"], "Zone 2")
        self.assertEqual(couple_row["ocr_reference"], "UTRCOUPLE2026")
        self.assertEqual(couple_row["guest_count"], 2)
        self.assertEqual(couple_row["amount"], 14555)

        self.assertIsNotNone(slab1_row)
        self.assertEqual(slab1_row["name"], "Aarav Mehta")
        self.assertEqual(slab1_row["guest_count"], 1)
        self.assertEqual(slab1_row["amount"], 6555)

        with patch("udaan_hub.services.requests.get", side_effect=fake_get):
            insp_cp = self.client.post(
                "/google-sync/inspect",
                json={"source_key": "couple"},
                headers={"X-CSRF-Token": csrf},
            )
            self.assertEqual(insp_cp.status_code, 200)
            cp_data = insp_cp.get_json()
            self.assertTrue(cp_data["ok"])
            self.assertEqual(len(cp_data["results"]), 1)
            cp_res = cp_data["results"][0]
            self.assertEqual(cp_res["source_key"], "couple")
            self.assertTrue(cp_res["is_couple"])
            self.assertTrue(cp_res["detected"]["name"])
            self.assertTrue(cp_res["detected"]["partner_name"])
            self.assertTrue(cp_res["detected"]["partner_food"])
            self.assertTrue(cp_res["detected"]["utr_ref"])
            self.assertEqual(cp_res["total_rows"], 1)
            self.assertEqual(cp_res["synced_count"], 1)
            self.assertEqual(cp_res["pending_sync_count"], 0)
            self.assertEqual(cp_res["incomplete_count"], 0)
            self.assertEqual(cp_res["previews"][0]["partner_name"], "Meera Shah")
            self.assertEqual(cp_res["previews"][0]["partner_food"], "Jain")
            self.assertTrue(cp_res["previews"][0]["synced"])
            self.assertIn("Synced in Hub", cp_res["previews"][0]["state"])

            insp_all = self.client.post(
                "/google-sync/inspect",
                json={"source_key": "all"},
                headers={"X-CSRF-Token": csrf},
            )
            self.assertEqual(insp_all.status_code, 200)
            all_data = insp_all.get_json()
            self.assertTrue(all_data["ok"])
            keys_seen = {r["source_key"] for r in all_data["results"]}
            self.assertIn("slab_1", keys_seen)
            self.assertIn("couple", keys_seen)

        gs_html = self.client.get("/google-sync").get_data(as_text=True)
        self.assertIn("Rohan Shah", gs_html)
        self.assertIn("Meera Shah", gs_html)
        self.assertIn("Regular + Jain", gs_html)
        self.assertIn("₹14,555", gs_html)
        self.assertIn("Couple rate", gs_html)

        # Role checks: only Admin may inspect live Google Sync feeds
        self.client.post(
            "/account",
            data={
                "_csrf": csrf,
                "form_kind": "team_bulk_create",
                "roster_text": "fin_gs,FinGs@123,finance\nview_gs,ViewGs@123,viewer",
            },
            follow_redirects=True,
        )
        for uname, pwd in (("fin_gs", "FinGs@123"), ("view_gs", "ViewGs@123")):
            cli = self.app.test_client()
            l_csrf = self._get_csrf(cli.get("/login").get_data(as_text=True))
            lg = cli.post("/login", data={"_csrf": l_csrf, "username": uname, "password": pwd}, follow_redirects=True)
            u_csrf = self._get_csrf(lg.get_data(as_text=True))
            resp = cli.post("/google-sync/inspect", json={"source_key": "couple"}, headers={"X-CSRF-Token": u_csrf})
            self.assertEqual(resp.status_code, 403)
            resp2 = cli.post("/google-sync/reset-deleted", headers={"X-CSRF-Token": u_csrf})
            self.assertEqual(resp2.status_code, 403)

    def test_couple_reimport_after_delete_and_flexible_headers(self) -> None:
        csrf = self._login()
        couple_url = "https://script.google.com/macros/s/couple-reimport/exec"
        db_mod.set_setting("google_source_couple_url", couple_url)
        db_mod.set_setting("google_source_couple_token", "tok-cp-2")

        # 1. Legacy unscoped 'row:2' deleted_sources from another slab MUST NOT block a timestamped Couple row #2
        with db_mod.db_conn() as con:
            con.execute("INSERT INTO deleted_sources(key) VALUES('row:2') ON CONFLICT(key) DO NOTHING")

        class FakeCoupleSheet:
            ok = True

            def __init__(self, payload: dict) -> None:
                self.payload = payload

            def raise_for_status(self) -> None:
                pass

            def json(self) -> dict:
                return self.payload

        # Flexible Couple form column headers ('Partner 1', 'Mobile No.', 'Partner 2', 'Partner 2 Meal')
        sheet_payload = {
            "ok": True,
            "headers": [
                "Submitted At",
                "Partner 1",
                "Mobile No.",
                "Email",
                "Club",
                "Zone",
                "Food",
                "Partner 2",
                "Partner 2 Food",
                "UTR No",
            ],
            "rows": [
                {
                    "rowNumber": 2,
                    "values": [
                        "2026-12-23 12:15:00",
                        "Devansh Patel",
                        "9825012345",
                        "devansh@example.com",
                        "RC Patan",
                        "Zone 1",
                        "Regular",
                        "Nidhi Patel",
                        "Jain",
                        "UTRDEVANSH99",
                    ],
                }
            ],
        }

        with patch("udaan_hub.services.requests.get", return_value=FakeCoupleSheet(sheet_payload)):
            imported, skipped = svc_mod.sync_google_sheets(notify=False)
        self.assertEqual(imported, 1)
        self.assertEqual(skipped, 0)

        with db_mod.db_conn() as con:
            reg = con.execute("SELECT * FROM registrations WHERE phone = '9825012345'").fetchone()
        self.assertIsNotNone(reg)
        self.assertEqual(reg["name"], "Devansh Patel")
        self.assertEqual(reg["partner_name"], "Nidhi Patel")
        self.assertEqual(reg["guest_count"], 2)
        self.assertEqual(reg["ocr_reference"], "UTRDEVANSH99")
        rid = int(reg["id"])

        # 2. Delete that Couple registration in Hub -> becomes deleted-skipped until reset-deleted runs
        del_res = self.client.post(
            f"/registrations/{rid}/delete",
            headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        self.assertEqual(del_res.status_code, 200)

        with patch("udaan_hub.services.requests.get", return_value=FakeCoupleSheet(sheet_payload)):
            imp2, skp2 = svc_mod.sync_google_sheets(notify=False)
            self.assertEqual(imp2, 0)
            self.assertEqual(skp2, 1)

            insp = self.client.post(
                "/google-sync/inspect",
                json={"source_key": "couple"},
                headers={"X-CSRF-Token": csrf},
            ).get_json()
            self.assertEqual(insp["results"][0]["deleted_count"], 1)
            self.assertTrue(insp["results"][0]["previews"][0]["deleted"])

            gs_page = self.client.get("/google-sync").get_data(as_text=True)
            self.assertIn("Allow Deleted", gs_page)

            # 3. Admin triggers Allow Deleted & Re-Sync -> clears blocklist & re-imports immediately
            reset_res = self.client.post(
                "/google-sync/reset-deleted",
                headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
            )
            self.assertEqual(reset_res.status_code, 200)
            rj = reset_res.get_json()
            self.assertTrue(rj["ok"])
            self.assertGreaterEqual(rj["cleared"], 1)
            self.assertEqual(rj["imported"], 1)

        with db_mod.db_conn() as con:
            restored = con.execute("SELECT * FROM registrations WHERE phone = '9825012345'").fetchone()
        self.assertIsNotNone(restored)
        self.assertEqual(restored["partner_name"], "Nidhi Patel")

    def test_couple_two_names_duplicate_headers_backfill_and_views(self) -> None:
        self._login()
        couple_url = "https://script.google.com/macros/s/couple-two-names/exec"
        db_mod.set_setting("google_source_couple_url", couple_url)
        db_mod.set_setting("google_source_couple_token", "tok-two-names")

        # Pre-seed an existing synced Couple row missing Partner 2 name/food (simulating partial old sync)
        with db_mod.db_conn() as con:
            couple_slab = con.execute("SELECT id FROM slabs WHERE name = 'Couple'").fetchone()
            con.execute(
                """
                INSERT INTO registrations (name, email, phone, slab_id, amount, payment_status, source_key, qr_token, created_at, guest_count)
                VALUES ('Siddharth Rao', 'sid@example.com', '9811122233', ?, 14555, 'Pending', 'google:couple:2026-12-23 10:00:00|9811122233', 'tok-bf-1', '2026-12-23 10:00:00', 1)
                """,
                (int(couple_slab["id"]),),
            )

        class FakeSheet:
            ok = True

            def __init__(self, payload: dict) -> None:
                self.payload = payload

            def raise_for_status(self) -> None:
                pass

            def json(self) -> dict:
                return self.payload

        # Row 2 tests backfill + duplicate "Full Name" / "Food Preference" columns;
        # Row 3 tests single combined cell split ("Kunal Shah & Tanya Shah")
        payload = {
            "ok": True,
            "headers": [
                "Timestamp",
                "Full Name",
                "Mobile No.",
                "Food Preference",
                "Zone",
                "Full Name",
                "Food Preference",
            ],
            "rows": [
                {
                    "rowNumber": 2,
                    "values": [
                        "2026-12-23 10:00:00",
                        "Siddharth Rao",
                        "9811122233",
                        "Regular",
                        "Zone 1",
                        "Ananya Nair",
                        "Jain",
                    ],
                },
                {
                    "rowNumber": 3,
                    "values": [
                        "2026-12-23 10:05:00",
                        "Kunal Shah & Tanya Shah",
                        "9811144455",
                        "Jain",
                        "Zone 2",
                        "",
                        "Regular",
                    ],
                },
            ],
        }

        with patch("udaan_hub.services.requests.get", return_value=FakeSheet(payload)):
            imp, _ = svc_mod.sync_google_sheets(notify=False)
        self.assertEqual(imp, 1)

        with db_mod.db_conn() as con:
            row1 = con.execute(
                "SELECT r.*, s.name AS slab_name FROM registrations r JOIN slabs s ON s.id = r.slab_id WHERE r.phone = '9811122233'"
            ).fetchone()
            row2 = con.execute(
                "SELECT r.*, s.name AS slab_name FROM registrations r JOIN slabs s ON s.id = r.slab_id WHERE r.phone = '9811144455'"
            ).fetchone()

        self.assertEqual(row1["name"], "Siddharth Rao")
        self.assertEqual(row1["partner_name"], "Ananya Nair")
        self.assertEqual(row1["partner_food"], "Jain")
        self.assertEqual(row1["guest_count"], 2)

        self.assertEqual(row2["name"], "Kunal Shah")
        self.assertEqual(row2["partner_name"], "Tanya Shah")
        self.assertEqual(row2["guest_count"], 2)

        # Partner 2 appears in Registrations (and search by Partner 2!), Payments, Dashboard, Desk & Email
        reg_search = self.client.get("/registrations?q=Tanya").get_data(as_text=True)
        self.assertIn("Kunal Shah", reg_search)
        self.assertIn("Tanya Shah", reg_search)
        self.assertNotIn("Siddharth Rao", reg_search)

        pay_html = self.client.get("/payments").get_data(as_text=True)
        self.assertIn("Siddharth Rao", pay_html)
        self.assertIn("Ananya Nair", pay_html)

        dash_html = self.client.get("/").get_data(as_text=True)
        self.assertIn("Kunal Shah &amp; Tanya Shah", dash_html)

        desk_html = self.client.get("/desk").get_data(as_text=True)
        self.assertIn("Kunal Shah &amp; Tanya Shah", desk_html)

        conf_mail = svc_mod.build_confirmation_email(row1)
        self.assertIn("Siddharth Rao & Ananya Nair", conf_mail["textBody"])
        self.assertIn("Regular + Jain", conf_mail["textBody"])

    def test_postgres_dict_row_parity_and_blank_name_resilience(self) -> None:
        import sqlite3

        def dict_factory(cursor, row):
            return {col[0]: row[idx] for idx, col in enumerate(cursor.description)}

        orig_connect = sqlite3.connect

        def pg_sim_connect(*args, **kwargs):
            con = orig_connect(*args, **kwargs)
            con.row_factory = dict_factory
            return con

        with patch("udaan_hub.db.sqlite3.connect", side_effect=pg_sim_connect):
            csrf = self._login()
            with db_mod.db_conn() as con:
                con.execute(
                    """
                    INSERT INTO registrations (name, email, phone, slab_id, amount, payment_status, source_key, qr_token, created_at)
                    VALUES ('   ', '', '', 4, NULL, 'Pending', 'manual:blank', 'qblank-pg', '2026-12-24T12:00:00')
                    """
                )
                con.execute("INSERT INTO deleted_sources(key) VALUES('slab_1:row:99') ON CONFLICT(key) DO NOTHING")

            # Routes that previously indexed tuple [0] on COUNT(*) in PostgreSQL dict_row mode
            gs = self.client.get("/google-sync")
            self.assertEqual(gs.status_code, 200)
            self.assertIn("1 deleted registration key(s)", gs.get_data(as_text=True))

            rst = self.client.post(
                "/google-sync/reset-deleted",
                headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
            )
            self.assertEqual(rst.status_code, 200)
            self.assertTrue(rst.get_json()["ok"])

            self.client.post(
                "/account",
                data={
                    "_csrf": csrf,
                    "form_kind": "team_bulk_create",
                    "roster_text": "adm_pg,AdmPg@123,admin",
                },
                follow_redirects=True,
            )
            with db_mod.db_conn() as con:
                adm2_id = con.execute("SELECT id FROM users WHERE username = 'adm_pg'").fetchone()["id"]
            upd = self.client.post(
                "/account",
                data={"_csrf": csrf, "form_kind": "team_update", "uid": str(adm2_id), "role": "finance"},
                follow_redirects=True,
            )
            self.assertEqual(upd.status_code, 200)
            dlt = self.client.post(
                "/account",
                data={"_csrf": csrf, "form_kind": "team_delete", "uid": str(adm2_id)},
                follow_redirects=True,
            )
            self.assertEqual(dlt.status_code, 200)

            # Pages with empty/whitespace registration names must never raise 500 UndefinedError
            for path in ("/", "/registrations", "/payments", "/desk", "/invoices"):
                res = self.client.get(path)
                self.assertEqual(res.status_code, 200, f"Unexpected status on {path}")

    def test_vector_pdf_reports_and_hd_pass_png(self) -> None:
        import zlib
        import re as re_mod
        from PIL import Image

        self._login()
        with db_mod.db_conn() as con:
            for idx in range(1, 30):
                con.execute(
                    """
                    INSERT INTO registrations
                        (name, email, phone, slab_id, guest_count, partner_name, partner_food,
                         amount, payment_status, zone, food, home_club, room, transport,
                         source_key, qr_token, created_at)
                    VALUES (?, ?, ?, 4, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '2026-12-26T10:00:00')
                    """,
                    (
                        f"Delegate Vector {idx:02d}",
                        f"vec{idx}@example.com",
                        f"989898{idx:04d}",
                        2 if idx % 4 == 0 else 1,
                        f"Partner {idx:02d}" if idx % 4 == 0 else "",
                        "Jain" if idx % 4 == 0 else "",
                        14555 if idx % 4 == 0 else 6555,
                        "Paid" if idx % 3 else "Pending",
                        f"Zone {((idx - 1) % 3) + 1}",
                        "Regular",
                        "Rotaract Club of Patan Heritage",
                        f"3{idx:02d}" if idx % 2 else "",
                        "Bus 1 (AC Sleeper)" if idx % 2 else "",
                        f"manual:vec:{idx}",
                        f"tok-vec-{idx}",
                    ),
                )
            rid = con.execute("SELECT id FROM registrations WHERE source_key = 'manual:vec:1'").fetchone()["id"]

        r_pdf = self.client.get("/reports.pdf")
        self.assertEqual(r_pdf.status_code, 200)
        raw_pdf = r_pdf.get_data()
        r_pdf.close()

        # Crisp vector PDF verification (searchable Helvetica Type1 fonts, multi-page compressed streams)
        self.assertTrue(raw_pdf.startswith(b"%PDF-1.4"))
        self.assertIn(b"/Subtype /Type1", raw_pdf)
        self.assertIn(b"/BaseFont /Helvetica-Bold", raw_pdf)
        self.assertNotIn(b"/Subtype /Image", raw_pdf)

        streams = re_mod.findall(rb"stream\n(.*?)\nendstream", raw_pdf, flags=re_mod.S)
        self.assertGreaterEqual(len(streams), 2)
        decompressed = b"\n".join(zlib.decompress(s) for s in streams)
        self.assertIn(b"Delegate Vector 01", decompressed)
        self.assertIn(b"Delegate Vector 29", decompressed)
        self.assertIn(b"Partner 04", decompressed)
        self.assertNotIn(b"Delegate Vector 03", decompressed)
        self.assertIn(b"Single Registrations", decompressed)
        self.assertIn(b"Couple Registrations", decompressed)
        self.assertIn(b"Phone & Club", decompressed)
        self.assertIn(b"Slab Counting & Revenue Summary", decompressed)
        self.assertIn(b"Zone-Wise Summary", decompressed)
        self.assertIn(b"Regular +", decompressed)
        self.assertIn(b"Page 1 of ", decompressed)
        self.assertIn(b"TOTAL SINGLE", decompressed)
        self.assertIn(b"TOTAL COUPLES", decompressed)
        self.assertIn(b"@KAVIQ", decompressed)

        desk_vec = self.client.get("/exports/desk.pdf")
        self.assertEqual(desk_vec.status_code, 200)
        desk_streams = re_mod.findall(rb"stream\n(.*?)\nendstream", desk_vec.get_data(), flags=re_mod.S)
        desk_vec.close()
        desk_txt = b"\n".join(zlib.decompress(s) for s in desk_streams)
        self.assertIn(b"Room No.", desk_txt)
        self.assertIn(b"Entry Tick", desk_txt)
        self.assertIn(b"Single Registrations", desk_txt)
        self.assertIn(b"Couple Registrations", desk_txt)
        self.assertNotIn(b"Phone & Club", desk_txt)

        # Filtered empty PDF renders cleanly
        r_empty = self.client.get("/reports.pdf?q=NO_MATCH_XYZ_999")
        self.assertEqual(r_empty.status_code, 200)
        empty_pdf = r_empty.get_data()
        r_empty.close()
        self.assertTrue(empty_pdf.startswith(b"%PDF-1.4"))
        self.assertNotIn(b"/Subtype /Image", empty_pdf)

        # All other PDF reports render vector PDFs too
        for ep in ("/expenses.pdf", "/sponsorships.pdf", "/invoices/export.pdf", "/rooms.pdf", "/travel.pdf", "/financial-report.pdf"):
            rr = self.client.get(ep)
            self.assertEqual(rr.status_code, 200, f"Unexpected status on {ep}")
            data = rr.get_data()
            rr.close()
            self.assertTrue(data.startswith(b"%PDF-1.4"), f"Invalid vector PDF on {ep}")
            self.assertNotIn(b"/Subtype /Image", data, f"Unexpected raster bitmap in {ep}")

        # Pass receipt PNG renders crisp 2x Retina (2080x1160)
        r_png = self.client.get(f"/registrations/{rid}/receipt.png")
        self.assertEqual(r_png.status_code, 200)
        png_bytes = r_png.get_data()
        r_png.close()
        im = Image.open(io.BytesIO(png_bytes))
        self.assertEqual(im.size, (2080, 1160))

        # Invoice client PDF builder uses crisp scale=3 & lossless PNG
        inv_js_r = self.client.get("/static/js/invoices.js?v=11")
        inv_js_txt = inv_js_r.get_data(as_text=True)
        inv_js_r.close()
        self.assertIn("captureCanvas(3)", inv_js_txt)
        self.assertIn('toDataURL("image/png")', inv_js_txt)

    def test_mobile_pwa_pdf_download_and_no_cache_exports(self) -> None:
        self._login()

        # Verify bumped SW cache & mobile download JS/CSS assets
        sw_res = self.client.get("/service-worker.js")
        sw_txt = sw_res.get_data(as_text=True)
        sw_res.close()
        self.assertIn("udaan-hub-static-v44", sw_txt)
        self.assertIn("/static/js/app.js?v=32", sw_txt)
        self.assertIn("/static/js/invoices.js?v=11", sw_txt)

        app_js_res = self.client.get("/static/js/app.js?v=32")
        app_js_txt = app_js_res.get_data(as_text=True)
        app_js_res.close()
        self.assertIn("smartMobileDownload", app_js_txt)
        self.assertIn("isExportDownloadLink", app_js_txt)
        self.assertIn("shareActivePreview", app_js_txt)
        self.assertIn("window.__udaanOpenPreview", app_js_txt)

        inv_js_res = self.client.get("/static/js/invoices.js?v=11")
        inv_js_txt = inv_js_res.get_data(as_text=True)
        inv_js_res.close()
        self.assertIn("window.__udaanOpenPreview", inv_js_txt)

        css_res = self.client.get("/static/css/app.css?v=37")
        css_txt = css_res.get_data(as_text=True)
        css_res.close()
        self.assertIn(".modal-mobile-hint", css_txt)
        self.assertIn(".modal-file-card", css_txt)

        # Verify all dynamic export PDFs, CSVs, and backup archive send no-store cache headers & attachments
        for ep, expected_ct in (
            ("/reports.pdf", "application/pdf"),
            ("/expenses.pdf", "application/pdf"),
            ("/sponsorships.pdf", "application/pdf"),
            ("/invoices/export.pdf", "application/pdf"),
            ("/rooms.pdf", "application/pdf"),
            ("/travel.pdf", "application/pdf"),
            ("/financial-report.pdf", "application/pdf"),
            ("/reports.csv", "text/csv"),
            ("/expenses.csv", "text/csv"),
            ("/sponsorships.csv", "text/csv"),
            ("/invoices/export.csv", "text/csv"),
            ("/rooms.csv", "text/csv"),
            ("/reports.xlsx", "spreadsheetml.sheet"),
            ("/reports/summary.xlsx", "spreadsheetml.sheet"),
            ("/patan.xlsx", "spreadsheetml.sheet"),
            ("/expenses.xlsx", "spreadsheetml.sheet"),
            ("/sponsorships.xlsx", "spreadsheetml.sheet"),
            ("/invoices/export.xlsx", "spreadsheetml.sheet"),
            ("/rooms.xlsx", "spreadsheetml.sheet"),
            ("/travel.xlsx", "spreadsheetml.sheet"),
            ("/catering-sheet.xlsx", "spreadsheetml.sheet"),
            ("/financial-report.xlsx", "spreadsheetml.sheet"),
            ("/export/all.xlsx", "spreadsheetml.sheet"),
            ("/backup.zip", "application/zip"),
        ):
            r = self.client.get(ep)
            self.assertEqual(r.status_code, 200, f"Unexpected HTTP status for {ep}")
            self.assertIn(expected_ct, r.headers.get("Content-Type", ""))
            self.assertIn("attachment", r.headers.get("Content-Disposition", ""))
            self.assertIn("no-store", r.headers.get("Cache-Control", ""))
            r.close()

        # Upload endpoint returns clean 404 for empty/missing safe paths
        missing_r = self.client.get("/uploads/nonexistent-proof.pdf")
        self.assertEqual(missing_r.status_code, 404)
        missing_r.close()

    def test_dedicated_patan_section_separation_sync_and_roles(self) -> None:
        csrf = self._login()

        # Seed a Main Hub registration (including an existing Patan home_club entry that must stay in Main)
        with db_mod.db_conn() as con:
            slab1 = con.execute("SELECT id, price FROM slabs WHERE name = 'Slab 1'").fetchone()
            con.execute(
                """
                INSERT INTO registrations (name, email, phone, slab_id, amount, payment_status, home_club, zone, food, guest_count, qr_token, created_at, is_patan)
                VALUES (?, ?, ?, ?, ?, 'Paid', ?, 'Zone 1', 'Regular', 1, 'tok-main-1', '2026-12-30T10:00:00+05:30', 0)
                """,
                ("Main Hub Patan Club Guest", "mainpatan@example.com", "9898000001", slab1["id"], 6555, "Patan"),
            )

        # Configure and sync dedicated Patan Google Form
        patan_sheet_payload = {
            "ok": True,
            "headers": [
                "Timestamp",
                "Delegate 1 Full Name",
                "Partner Name",
                "Mobile Number",
                "Email",
                "Zone",
                "Food Preference",
                "Partner Food",
                "Amount INR",
                "UTR Number",
            ],
            "rows": [
                {
                    "rowNumber": 2,
                    "values": [
                        "2026-12-30 11:00:00",
                        "Rajesh Patel",
                        "",
                        "9898111111",
                        "rajesh.patan@example.com",
                        "Zone 2",
                        "Jain",
                        "",
                        "5555",
                        "UTRPATAN001",
                    ],
                },
                {
                    "rowNumber": 3,
                    "values": [
                        "2026-12-30 11:05:00",
                        "Kiran Desai",
                        "Meera Desai",
                        "9898222222",
                        "kiran.patan@example.com",
                        "Zone 1",
                        "Regular",
                        "Jain",
                        "11000",
                        "UTRPATAN002",
                    ],
                },
            ],
        }

        class _FakeResp:
            def __init__(self, data: dict) -> None:
                self._data = data

            def raise_for_status(self) -> None:
                return None

            def json(self) -> dict:
                return self._data

        with patch("udaan_hub.services.requests.get", return_value=_FakeResp(patan_sheet_payload)):
            sync_res = self.client.post(
                "/google-sync",
                data={
                    "_csrf": csrf,
                    "url_patan": "https://script.google.com/macros/s/patan-form-exec-id/exec",
                    "token_patan": "patan-secret-123",
                    "sync_now": "1",
                },
                follow_redirects=True,
            )
            self.assertEqual(sync_res.status_code, 200)
            self.assertIn("2 new imported", sync_res.get_data(as_text=True))

        # Manual + Add Patan Entry (/registrations/new?patan=1) defaults to dual (Main + Patan)
        new_get = self.client.get("/registrations/new?patan=1")
        self.assertEqual(new_get.status_code, 200)
        new_html = new_get.get_data(as_text=True)
        self.assertIn('id="f-is-patan"', new_html)
        self.assertIn('id="f-is-patan-dual"', new_html)
        self.assertIn("checked", new_html)
        with db_mod.db_conn() as con:
            patan_slab = con.execute("SELECT id FROM slabs WHERE name = 'Patan'").fetchone()
            self.assertIsNotNone(patan_slab)
        # Entry with Patan + Also keep counted in Main Hub -> counts in BOTH Main & Patan
        add_dual_res = self.client.post(
            "/registrations/new",
            data={
                "_csrf": csrf,
                "is_patan": "on",
                "is_patan_dual": "on",
                "name": "Direct Patan Dual Guest",
                "phone": "9898333333",
                "email": "direct.patan@example.com",
                "slab_id": str(patan_slab["id"]),
                "amount": "6000",
                "payment_status": "Paid",
                "zone": "Zone 3",
                "food": "Regular",
                "guest_count": "1",
            },
            follow_redirects=False,
        )
        self.assertEqual(add_dual_res.status_code, 302)

        # Entry explicitly Patan-only (unchecking dual) stays excluded from Main Hub totals
        add_sep_res = self.client.post(
            "/registrations/new",
            data={
                "_csrf": csrf,
                "is_patan": "on",
                "name": "Direct Patan Only Guest",
                "phone": "9898444444",
                "email": "only.patan@example.com",
                "slab_id": str(patan_slab["id"]),
                "amount": "4000",
                "payment_status": "Paid",
                "zone": "Zone 3",
                "food": "Jain",
                "guest_count": "1",
            },
            follow_redirects=False,
        )
        self.assertEqual(add_sep_res.status_code, 302)
        self.assertIn("/patan", add_sep_res.headers.get("Location", ""))

        # Google Sync Patan rows + Dual Guest count in BOTH Main Hub and Patan; Patan-Only stays separate
        state = self.client.get("/api/state").get_json()
        self.assertEqual(state["total"], 4)  # 1 Slab1 Main + 2 Patan Google Form + 1 Patan Dual
        self.assertEqual(state["paid"], 2)   # 6555 + 6000 = 12555
        self.assertEqual(state["revenue"], 12555)
        self.assertEqual(state["patan_summary"]["total"], 4)  # 2 Patan Google + 1 Dual + 1 Patan-Only
        self.assertEqual(state["patan_summary"]["headcount"], 5)  # 1 + 2 (Couple) + 1 + 1
        self.assertEqual(state["patan_summary"]["paid_amount"], 10000)  # 6000 + 4000
        self.assertEqual(state["patan_summary"]["pending_amount"], 16555)
        self.assertEqual(state["patan_summary"]["separate_count"], 1)
        self.assertEqual(state["patan_summary"]["shared_count"], 3)

        dash_html = self.client.get("/").get_data(as_text=True)
        self.assertIn("PATAN SEPARATE", dash_html)
        reg_html = self.client.get("/registrations").get_data(as_text=True)
        self.assertIn("Main Hub Patan Club Guest", reg_html)
        self.assertIn("Rajesh Patel", reg_html)
        self.assertIn("Kiran Desai", reg_html)
        self.assertIn("Direct Patan Dual Guest", reg_html)
        self.assertNotIn("Direct Patan Only Guest", reg_html)

        pay_html = self.client.get("/payments").get_data(as_text=True)
        self.assertIn("Rajesh Patel", pay_html)
        self.assertNotIn("Direct Patan Only Guest", pay_html)
        self.assertIn("Review Patan Money", pay_html)

        pnl_html = self.client.get("/financial-report").get_data(as_text=True)
        self.assertIn("Patan Separate Ledger Excluded", pnl_html)
        self.assertIn("₹12,555", pnl_html)

        main_csv = self.client.get("/reports.csv").get_data(as_text=True)
        self.assertIn("Main Hub Patan Club Guest", main_csv)
        self.assertIn("Rajesh Patel", main_csv)
        self.assertNotIn("Direct Patan Only Guest", main_csv)

        # Patan Section & its exports show ONLY Patan entries
        patan_html = self.client.get("/patan").get_data(as_text=True)
        self.assertIn("Rajesh Patel", patan_html)
        self.assertIn("Kiran Desai", patan_html)
        self.assertIn("Meera Desai", patan_html)
        self.assertIn("Direct Patan Dual Guest", patan_html)
        self.assertIn("Direct Patan Only Guest", patan_html)
        self.assertIn("Patan Collection &amp; Slab Mix", patan_html)
        self.assertIn("Patan Plates by Zone &amp; Food", patan_html)
        self.assertIn("patan-progress-fill", patan_html)
        self.assertNotIn("Main Hub Patan Club Guest", patan_html)

        p_pdf = self.client.get("/patan.pdf")
        self.assertEqual(p_pdf.status_code, 200)
        self.assertTrue(p_pdf.get_data().startswith(b"%PDF"))
        p_pdf.close()

        p_csv = self.client.get("/patan.csv").get_data(as_text=True)
        self.assertIn("Rajesh Patel", p_csv)
        self.assertIn("Kiran Desai", p_csv)
        self.assertNotIn("Main Hub Patan Club Guest", p_csv)

        # Logistics (Catering, Rooms, Travel, Desk) and Member Bridge include every guest ONCE
        catering_html = self.client.get("/catering-sheet").get_data(as_text=True)
        self.assertIn("Includes 5 Patan guest", catering_html)
        self.assertIn("Kiran Desai", catering_html)
        rooms_html = self.client.get("/rooms").get_data(as_text=True)
        self.assertIn("Rajesh Patel", rooms_html)
        travel_html = self.client.get("/travel").get_data(as_text=True)
        self.assertIn("Rajesh Patel", travel_html)
        desk_html = self.client.get("/desk").get_data(as_text=True)
        self.assertIn("Rajesh Patel", desk_html)

        svc_mod.set_setting("hub_bridge_token", "bridge-test-tok")
        bridge_res = self.client.get(
            "/api/bridge/member-lookup?phone=9898222222",
            headers={"X-Bridge-Token": "bridge-test-tok"},
        )
        self.assertEqual(bridge_res.status_code, 200)
        bridge_json = bridge_res.get_json()
        self.assertTrue(bridge_json["found"])
        self.assertEqual(bridge_json["member"]["name"], "Kiran Desai")
        self.assertEqual(bridge_json["member"]["guest_count"], 2)

        # Test Toggle Patan <-> Main and dual toggle on existing Main entry
        with db_mod.db_conn() as con:
            rajesh = con.execute("SELECT id FROM registrations WHERE name = 'Rajesh Patel'").fetchone()
            self.assertIsNotNone(rajesh)
            rajesh_id = int(rajesh["id"])

        tog = self.client.post(f"/registrations/{rajesh_id}/toggle-patan", data={"_csrf": csrf}, headers={"Accept": "application/json"})
        self.assertEqual(tog.status_code, 200)
        self.assertEqual(tog.get_json()["is_patan"], 0)
        tog_back = self.client.post(f"/registrations/{rajesh_id}/toggle-patan", data={"_csrf": csrf, "mode": "dual"}, headers={"Accept": "application/json"})
        self.assertEqual(tog_back.status_code, 200)
        self.assertEqual(tog_back.get_json()["is_patan"], 2)

        # Verify adding Main Hub entry to Patan via dual mode
        with db_mod.db_conn() as con:
            main_row = con.execute("SELECT id FROM registrations WHERE name = 'Main Hub Patan Club Guest'").fetchone()
            main_id = int(main_row["id"])
        dual_res = self.client.post(
            f"/registrations/{main_id}/toggle-patan",
            data={"_csrf": csrf, "mode": "dual"},
            headers={"Accept": "application/json"},
        )
        self.assertEqual(dual_res.status_code, 200)
        self.assertEqual(dual_res.get_json()["is_patan"], 2)
        state_dual = self.client.get("/api/state").get_json()
        self.assertEqual(state_dual["total"], 4)  # Still in Main
        self.assertEqual(state_dual["revenue"], 12555)
        self.assertEqual(state_dual["patan_summary"]["total"], 5)  # Also counted in Patan (4 + 1)
        self.assertEqual(state_dual["patan_summary"]["paid_amount"], 16555)  # 10000 + 6555
        catering_dual = self.client.get("/catering-sheet").get_data(as_text=True)
        self.assertIn("Includes 6 Patan guest", catering_dual)
        # Switch back so role tests below stay clean
        self.client.post(f"/registrations/{main_id}/toggle-patan", data={"_csrf": csrf, "mode": "main"}, headers={"Accept": "application/json"})

        # Role checks: finance can manage Patan money; viewer is read-only
        from werkzeug.security import generate_password_hash

        with db_mod.db_conn() as con:
            con.execute(
                "INSERT INTO users(username, password_hash, role, is_active, max_devices, session_version) VALUES(?, ?, 'finance', 1, 0, 1)",
                ("finuser", generate_password_hash("Fin@12345")),
            )
            con.execute(
                "INSERT INTO users(username, password_hash, role, is_active, max_devices, session_version) VALUES(?, ?, 'viewer', 1, 0, 1)",
                ("viewuser", generate_password_hash("View@12345")),
            )

        self.client.get("/logout")
        fin_login = self.client.post("/login", data={"_csrf": self._get_csrf(self.client.get("/login").get_data(as_text=True)), "username": "finuser", "password": "Fin@12345"}, follow_redirects=True)
        fin_csrf = self._get_csrf(fin_login.get_data(as_text=True))
        self.assertEqual(self.client.get("/patan").status_code, 200)
        with patch("udaan_hub.routes.send_payment_confirmation"):
            app_res = self.client.post(
                f"/registrations/{rajesh_id}/payment/approve",
                data={"_csrf": fin_csrf},
                headers={"Accept": "application/json"},
            )
        self.assertEqual(app_res.status_code, 200)
        self.assertEqual(app_res.get_json()["payment_status"], "Paid")
        unc_res = self.client.post(
            "/payments/unclaimed",
            data={"_csrf": fin_csrf, "slab_id": str(patan_slab["id"]), "amount": "5000", "is_patan": "1"},
            headers={"Accept": "application/json"},
        )
        self.assertEqual(unc_res.status_code, 200)
        self.assertEqual(self.client.post(f"/registrations/{rajesh_id}/toggle-patan", data={"_csrf": fin_csrf}).status_code, 403)
        self.assertEqual(self.client.post(f"/registrations/{rajesh_id}/delete", data={"_csrf": fin_csrf}).status_code, 403)

        self.client.get("/logout")
        view_login = self.client.post("/login", data={"_csrf": self._get_csrf(self.client.get("/login").get_data(as_text=True)), "username": "viewuser", "password": "View@12345"}, follow_redirects=True)
        view_csrf = self._get_csrf(view_login.get_data(as_text=True))
        view_patan = self.client.get("/patan")
        self.assertEqual(view_patan.status_code, 200)
        self.assertEqual(self.client.get("/patan.pdf").status_code, 200)
        self.assertEqual(self.client.post(f"/registrations/{rajesh_id}/payment/pending", data={"_csrf": view_csrf}).status_code, 403)
        self.assertEqual(self.client.post("/payments/unclaimed", data={"_csrf": view_csrf, "slab_id": str(patan_slab["id"]), "amount": "1000", "is_patan": "1"}).status_code, 403)

    def test_santas_special_slab_migration_and_display(self) -> None:
        self._login()
        # Simulate pre-existing 6,222 (Slab 1, including a dual Patan entry) and 13,999 (Couple) entries
        with db_mod.db_conn() as con:
            slab1 = con.execute("SELECT id FROM slabs WHERE name = 'Slab 1'").fetchone()
            couple = con.execute("SELECT id FROM slabs WHERE name = 'Couple'").fetchone()
            self.assertIsNotNone(slab1)
            self.assertIsNotNone(couple)
            con.execute(
                """
                INSERT INTO registrations (name, email, phone, slab_id, amount, payment_status, home_club, zone, food, guest_count, source_key, qr_token, created_at, is_patan)
                VALUES (?, ?, ?, ?, ?, 'Paid', ?, 'Zone 1', 'Regular', 1, ?, ?, ?, ?)
                """,
                ("Santa Single", "ss@example.com", "9800011122", int(slab1["id"]), 6222, "Patan", "google:slab_1:25/12/2026|9800011122", "tok-santa-1", "25/12/2026 15:09:26", 2),
            )
            con.execute(
                """
                INSERT INTO registrations (name, partner_name, email, phone, slab_id, amount, payment_status, home_club, zone, food, guest_count, source_key, qr_token, created_at, is_patan)
                VALUES (?, ?, ?, ?, ?, ?, 'Paid', ?, 'Zone 2', 'Jain', 2, ?, ?, ?, 0)
                """,
                ("Santa Lead", "Santa Partner", "sc@example.com", "9800033344", int(couple["id"]), 13999, "Midtown", "google:couple:25/12/2026|9800033344", "tok-santa-2", "25/12/2026 23:24:29"),
            )
            changed = db_mod.migrate_santa_special_slabs(con)
            self.assertGreaterEqual(changed, 2)

            rows = con.execute(
                """
                SELECT r.name, r.amount, r.guest_count, r.is_patan, s.name AS slab_name
                FROM registrations r
                JOIN slabs s ON s.id = r.slab_id
                WHERE r.amount IN (6222, 13999)
                ORDER BY r.amount
                """
            ).fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["slab_name"], "Santa's Special")
        self.assertEqual(rows[0]["is_patan"], 2)
        self.assertEqual(rows[1]["slab_name"], "Santa's Special Couple")
        self.assertEqual(rows[1]["guest_count"], 2)

        # Visible across Dashboard, Registrations (filter + pills), Payments, Patan Section, P&L, Slabs, PDF & Pass PNG
        dash_html = self.client.get("/").get_data(as_text=True)
        self.assertIn("Santa&#39;s Special", dash_html)
        self.assertIn("Santa&#39;s Special Couple", dash_html)

        reg_html = self.client.get("/registrations?slab=Santa%27s+Special").get_data(as_text=True)
        self.assertIn("Santa Single", reg_html)
        self.assertIn("pill santa", reg_html)
        self.assertNotIn("Santa Lead", reg_html)

        patan_html = self.client.get("/patan").get_data(as_text=True)
        self.assertIn("Santa Single", patan_html)
        self.assertIn("Santa&#39;s Special", patan_html)

        pay_html = self.client.get("/payments").get_data(as_text=True)
        self.assertIn("Santa&#39;s Special Couple", pay_html)

        pnl_html = self.client.get("/financial-report").get_data(as_text=True)
        self.assertIn("Santa&#39;s Special", pnl_html)
        self.assertIn("₹6,222", pnl_html)
        self.assertIn("₹13,999", pnl_html)

        slabs_html = self.client.get("/slabs").get_data(as_text=True)
        self.assertIn("Santa&#39;s Special", slabs_html)
        self.assertIn("Santa&#39;s Special Couple", slabs_html)

        with db_mod.db_conn() as con:
            sid = int(con.execute("SELECT id FROM registrations WHERE amount = 6222").fetchone()["id"])
        png_res = self.client.get(f"/registrations/{sid}/receipt.png")
        self.assertEqual(png_res.status_code, 200)
        png_res.close()
        pdf_res = self.client.get("/reports.pdf?slab=Santa%27s+Special")
        self.assertEqual(pdf_res.status_code, 200)
        pdf_res.close()

        # Calling init_db() again must preserve any manual slab override once migrated flag is set
        with db_mod.db_conn() as con:
            slab1_id = int(con.execute("SELECT id FROM slabs WHERE name = 'Slab 1'").fetchone()["id"])
            con.execute("UPDATE registrations SET slab_id = ? WHERE id = ?", (slab1_id, sid))
        db_mod.init_db()
        with db_mod.db_conn() as con:
            rechecked = con.execute("SELECT slab_id FROM registrations WHERE id = ?", (sid,)).fetchone()
        self.assertEqual(int(rechecked["slab_id"]), slab1_id)

    def test_auto_signup_visitor_explore_and_admin_only_locks(self) -> None:
        admin_csrf = self._login()
        # Seed a Paid registration (with proof + email) & a finance BoD user
        with db_mod.db_conn() as con:
            con.execute(
                """
                INSERT INTO registrations (name, email, phone, slab_id, amount, payment_status, payment_file, zone, food, qr_token, created_at)
                VALUES ('Demo Guest', 'dg@example.com', '9898001122', 2, 6555, 'Paid', 'demo_proof.png', 'Zone 1', 'Regular', 'tok-dg-1', '2026-12-30T10:00:00+05:30')
                """
            )
            dg_id = int(con.execute("SELECT id FROM registrations WHERE phone = '9898001122'").fetchone()["id"])
        self.client.post(
            "/account",
            data={
                "_csrf": admin_csrf,
                "form_kind": "team_bulk_create",
                "roster_text": "fin_mail_chk,FinMail@123,finance",
            },
            follow_redirects=True,
        )

        # 1. Existing username cannot be taken over via /signup
        guest = self.app.test_client()
        g_csrf = self._get_csrf(guest.get("/signup").get_data(as_text=True))
        dup_res = guest.post(
            "/signup",
            data={
                "_csrf": g_csrf,
                "username": "admin",
                "password": "Hacked@123",
                "confirm_password": "Hacked@123",
            },
            follow_redirects=True,
        )
        self.assertIn("already exists", dup_res.get_data(as_text=True))
        self.assertEqual(guest.get("/").status_code, 302)

        # 2. New visitor typing unknown username into /login is automatically sent to Create Account & Password
        l_csrf = self._get_csrf(guest.get("/login").get_data(as_text=True))
        auto_res = guest.post(
            "/login",
            data={"_csrf": l_csrf, "username": "newguest99", "password": "TempPass99"},
            follow_redirects=True,
        )
        auto_html = auto_res.get_data(as_text=True)
        self.assertEqual(auto_res.status_code, 200)
        self.assertIn("Create Visitor Account", auto_html)
        self.assertIn('value="newguest99"', auto_html)

        # 3. Complete signup (even forging role='admin') -> strictly assigned 'visitor' role
        s_csrf = self._get_csrf(auto_html)
        done_res = guest.post(
            "/signup",
            data={
                "_csrf": s_csrf,
                "username": "newguest99",
                "display_name": "New Visitor",
                "role": "admin",
                "password": "Visit@1234",
                "confirm_password": "Visit@1234",
            },
            follow_redirects=True,
        )
        self.assertEqual(done_res.status_code, 200)
        dash_html = done_res.get_data(as_text=True)
        self.assertIn("Visitor Explore Mode", dash_html)
        self.assertNotIn("Export Registrations PDF Report", dash_html)
        self.assertNotIn('href="/account"', dash_html)
        self.assertNotIn('href="/google-sync"', dash_html)
        self.assertNotIn('href="/slabs"', dash_html)

        with db_mod.db_conn() as con:
            u_row = con.execute("SELECT role, display_name FROM users WHERE username = 'newguest99'").fetchone()
            audit_row = con.execute("SELECT action FROM audit_logs WHERE actor = 'newguest99' ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(u_row["role"], "visitor")
        self.assertEqual(u_row["display_name"], "New Visitor")
        self.assertIn("New Visitor", audit_row["action"])

        # 4. Visitor CAN explore main read views cleanly (without Download PDF / Edit / Admin links)
        for path in ("/", "/registrations", "/patan", "/payments", "/expenses", "/sponsorships", "/catering-sheet", "/rooms", "/travel", "/clubs", "/profile"):
            res = guest.get(path)
            self.assertEqual(res.status_code, 200, f"Expected 200 GET {path} for visitor")
            html_txt = res.get_data(as_text=True)
            self.assertNotIn("Download PDF Report", html_txt, f"Unexpected Download PDF on {path}")
            self.assertNotIn("Download Summary PDF", html_txt, f"Unexpected Download Summary PDF on {path}")
            self.assertNotIn("Download Patan PDF", html_txt, f"Unexpected Patan PDF on {path}")
            self.assertNotIn("Export Expenses PDF", html_txt, f"Unexpected Expenses PDF on {path}")
            self.assertNotIn("Export Sponsors PDF", html_txt, f"Unexpected Sponsors PDF on {path}")

        # 5. Visitor gets 403 Forbidden on ALL downloads, proofs, Admin panels & Mail endpoints
        visitor_blocked_gets = [
            "/reports.pdf",
            "/reports/summary.pdf",
            "/reports.xlsx",
            "/reports/summary.xlsx",
            "/patan.xlsx",
            "/expenses.xlsx",
            "/sponsorships.xlsx",
            "/invoices/export.xlsx",
            "/rooms.xlsx",
            "/travel.xlsx",
            "/catering-sheet.xlsx",
            "/financial-report.xlsx",
            "/export/all.xlsx",
            "/reports.csv",
            "/patan.pdf",
            "/patan.csv",
            "/expenses.pdf",
            "/expenses.csv",
            "/sponsorships.pdf",
            "/sponsorships.csv",
            "/rooms.pdf",
            "/rooms.csv",
            "/travel.pdf",
            "/financial-report",
            "/financial-report.pdf",
            "/invoices",
            "/invoices/email-preview",
            "/invoices/export.pdf",
            "/invoices/export.csv",
            "/invoices/1/pdf",
            "/backup.zip",
            f"/registrations/{dg_id}/receipt.png",
            f"/registrations/{dg_id}/upi-qr.png",
            f"/qr/{dg_id}",
            "/uploads/demo_proof.png",
            "/api/registrations",
            "/account",
            "/api/pairing-qr",
            "/google-sync",
            "/slabs",
            "/slabs/1/email-preview",
            "/activity",
            "/api/admin/notifications",
            "/registrations/new",
            "/payments/reconcile",
            "/desk",
            "/operations",
            "/passes",
            "/announcements",
        ]
        for path in visitor_blocked_gets:
            self.assertEqual(guest.get(path).status_code, 403, f"Expected 403 GET {path} for visitor")

        v_csrf = self._get_csrf(guest.get("/profile").get_data(as_text=True))
        visitor_blocked_posts = [
            ("/profile/update", {"_csrf": v_csrf, "display_name": "Tampered"}),
            ("/payments/send-missing-emails", {"_csrf": v_csrf}),
            (f"/registrations/{dg_id}/send-confirmation", {"_csrf": v_csrf}),
            ("/google-sync/run", {"_csrf": v_csrf}),
            ("/slabs", {"_csrf": v_csrf, "slab_id": "2", "price": "1"}),
            ("/account", {"_csrf": v_csrf}),
            ("/registrations/new", {"_csrf": v_csrf, "name": "Bad", "phone": "9000000000", "slab_id": "2"}),
            ("/payments/unclaimed", {"_csrf": v_csrf, "slab_id": "2", "amount": "500"}),
            ("/expenses", {"_csrf": v_csrf, "title": "Bad", "amount": "100"}),
            ("/rooms/assign", {"_csrf": v_csrf, "rid": str(dg_id), "room": "101"}),
        ]
        for path, payload in visitor_blocked_posts:
            self.assertEqual(guest.post(path, data=payload).status_code, 403, f"Expected 403 POST {path} for visitor")

        # 6. Finance is also blocked (403) from Admin-only Mail & Admin panels
        fin_cli = self.app.test_client()
        fc = self._get_csrf(fin_cli.get("/login").get_data(as_text=True))
        fl = fin_cli.post("/login", data={"_csrf": fc, "username": "fin_mail_chk", "password": "FinMail@123"}, follow_redirects=True)
        fin_csrf = self._get_csrf(fl.get_data(as_text=True))
        for adm_path in ("/account", "/api/pairing-qr", "/google-sync", "/slabs", "/slabs/1/email-preview", "/invoices", "/activity"):
            self.assertEqual(fin_cli.get(adm_path).status_code, 403, f"Expected 403 GET {adm_path} for finance")
        self.assertEqual(fin_cli.post("/payments/send-missing-emails", data={"_csrf": fin_csrf}).status_code, 403)
        self.assertEqual(fin_cli.post(f"/registrations/{dg_id}/send-confirmation", data={"_csrf": fin_csrf}).status_code, 403)

    def test_invoice_sender_email_preview_and_multi_section_slab_zone_pdf(self) -> None:
        import smtplib
        import zlib
        import re as re_mod
        from unittest.mock import patch
        import udaan_hub.db as db_mod
        import udaan_hub.services as svc_mod

        csrf = self._login()

        # 1. Default official invoice sender is kaviqstudio17@gmail.com
        cfg = svc_mod.get_invoice_settings()
        self.assertEqual(cfg["sender_email"], "kaviqstudio17@gmail.com")

        # Create a Pending and Paid invoice
        pend_res = self.client.post(
            "/invoices",
            json={
                "delegate_name": "Chintan Patel",
                "email": "chintan@example.com",
                "phone": "9876543211",
                "total_amount": 6555,
                "slab_key": "single",
                "slab_label": "Slab 1",
                "zone": "Zone 3",
                "food": "Regular",
                "invoice_status": "Pending",
            },
            headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        self.assertEqual(pend_res.status_code, 200)
        pend_id = int(pend_res.get_json()["invoice"]["id"])

        paid_res = self.client.post(
            "/invoices",
            json={
                "delegate_name": "Meera Shah",
                "email": "meera@example.com",
                "phone": "9876543222",
                "total_amount": 14555,
                "slab_key": "couple",
                "slab_label": "Do Dil, Ek Bill",
                "zone": "Zone 1",
                "food": "Jain",
                "utr_ref": "UTR88776655",
                "invoice_status": "Paid",
            },
            headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        self.assertEqual(paid_res.status_code, 200)
        paid_id = int(paid_res.get_json()["invoice"]["id"])

        # 2. Email Preview page renders authentic recipient view & envelope for both Pending & Paid
        prev_pend = self.client.get(f"/invoices/email-preview?id={pend_id}").get_data(as_text=True)
        self.assertIn("kaviqstudio17@gmail.com", prev_pend)
        self.assertIn("Chintan Patel", prev_pend)
        self.assertIn("Quick UPI Payment Details", prev_pend)

        prev_paid = self.client.get(f"/invoices/email-preview?id={paid_id}").get_data(as_text=True)
        self.assertIn("kaviqstudio17@gmail.com", prev_paid)
        self.assertIn("Meera Shah", prev_paid)
        self.assertIn("ALL-ACCESS VIP RECEIPT", prev_paid)

        # 3. Apps Script fallback forwards replyTo=kaviqstudio17@gmail.com
        db_mod.set_setting("google_script_url", "https://script.google.com/macros/s/demo/exec")
        db_mod.set_setting("google_script_token", "tok-demo")
        captured_posts: list[dict] = []

        class _FakeResp:
            ok = True

            def raise_for_status(self) -> None:
                pass

            def json(self) -> dict:
                return {"ok": True}

        def _fake_post(url, json=None, timeout=None):
            captured_posts.append({"url": url, "json": json})
            return _FakeResp()

        with patch("udaan_hub.services.requests.post", side_effect=_fake_post):
            mail_r = self.client.post(
                f"/invoices/{pend_id}/email",
                json={"email": "chintan@example.com"},
                headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
            )
        self.assertEqual(mail_r.status_code, 200)
        self.assertEqual(mail_r.get_json()["emailed_from"], "kaviqstudio17@gmail.com")
        self.assertEqual(captured_posts[0]["json"]["replyTo"], "kaviqstudio17@gmail.com")

        # 4. Saving Gmail App Password activates Direct Gmail SMTP without leaking password
        cfg_save = self.client.post(
            "/invoices/settings",
            data={
                "_csrf": csrf,
                "sender_email": "kaviqstudio17@gmail.com",
                "smtp_app_password": "abcd efgh ijkl mnop",
            },
            follow_redirects=True,
        )
        self.assertEqual(cfg_save.status_code, 200)
        cfg_html = cfg_save.get_data(as_text=True)
        self.assertNotIn("abcdefghijklmnop", cfg_html)

        smtp_calls: list[dict] = []

        class _FakeSMTP:
            def __init__(self, host, port, timeout=None):
                smtp_calls.append({"host": host, "port": port})

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def login(self, user, pw):
                smtp_calls.append({"login_user": user, "login_pw": pw})

            def send_message(self, msg):
                smtp_calls.append({"from": msg["From"], "to": msg["To"], "reply_to": msg["Reply-To"]})

        with patch.object(smtplib, "SMTP_SSL", _FakeSMTP):
            smtp_mail = self.client.post(
                f"/invoices/{paid_id}/email",
                json={"email": "meera@example.com"},
                headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
            )
        self.assertEqual(smtp_mail.status_code, 200)
        self.assertEqual(smtp_calls[1]["login_user"], "kaviqstudio17@gmail.com")
        self.assertEqual(smtp_calls[1]["login_pw"], "abcdefghijklmnop")
        self.assertIn("kaviqstudio17@gmail.com", smtp_calls[2]["from"])

        # 5. Registrations defaults to Slab grouping & PDF contains separate slab sections, Slab Summary totals & Zone breakdown
        with db_mod.db_conn() as con:
            og_id = int(con.execute("SELECT id FROM slabs WHERE LOWER(name) LIKE '%og%'").fetchone()["id"])
            s1_id = int(con.execute("SELECT id FROM slabs WHERE LOWER(name) LIKE '%slab 1%'").fetchone()["id"])
            santa_id = int(con.execute("SELECT id FROM slabs WHERE name = ?", ("Santa's Special",)).fetchone()["id"])
            con.execute(
                "INSERT INTO registrations (name, email, phone, slab_id, amount, payment_status, zone, food, qr_token, source_key, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("Aarav OG", "aarav@example.com", "9911000001", og_id, 6255, "Paid", "Zone 1", "Regular", "tok-multi-1", "manual:multi:1", "2026-12-30T10:00:00+05:30"),
            )
            con.execute(
                "INSERT INTO registrations (name, email, phone, slab_id, amount, payment_status, zone, food, qr_token, source_key, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("Diya S1", "diya@example.com", "9911000002", s1_id, 6555, "Paid", "Zone 2", "Jain", "tok-multi-2", "manual:multi:2", "2026-12-30T10:05:00+05:30"),
            )
            con.execute(
                "INSERT INTO registrations (name, email, phone, slab_id, amount, payment_status, zone, food, qr_token, source_key, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("Rishi Santa", "rishi@example.com", "9911000003", santa_id, 6222, "Pending", "Zone 3", "Regular", "tok-multi-3", "manual:multi:3", "2026-12-30T10:10:00+05:30"),
            )

        reg_default = self.client.get("/registrations").get_data(as_text=True)
        self.assertIn('aria-pressed="true">By Slab</a>', reg_default)
        self.assertIn("Download Summary PDF", reg_default)
        self.assertIn("Registrations PDF", reg_default)
        self.assertIn("6,255", reg_default)
        self.assertIn("Aarav OG", reg_default)
        self.assertIn("Rishi Santa", reg_default)

        reg_flat = self.client.get("/registrations?group=flat").get_data(as_text=True)
        self.assertIn('aria-pressed="true">All Mixed', reg_flat)

        # Dedicated 1-page minimal & colorful Slab + Zone Summary PDF (no delegate rows)
        sum_r = self.client.get("/reports/summary.pdf")
        self.assertEqual(sum_r.status_code, 200)
        self.assertEqual(sum_r.mimetype, "application/pdf")
        sum_raw = sum_r.get_data()
        sum_r.close()
        sum_streams = re_mod.findall(rb"stream\n(.*?)\nendstream", sum_raw, flags=re_mod.S)
        self.assertEqual(len(sum_streams), 1)
        sum_txt = zlib.decompress(sum_streams[0]).decode("latin-1", errors="replace")
        self.assertIn("Slab Counting & Revenue Summary", sum_txt)
        self.assertIn("Zone-Wise Summary", sum_txt)
        self.assertIn("Grand Total:", sum_txt)
        self.assertIn("Parthiv Patel", sum_txt)
        self.assertNotIn("Rishi Santa", sum_txt)
        self.assertNotIn("Meera Shah", sum_txt)

        patan_sum_r = self.client.get("/reports/summary.pdf?section=patan")
        self.assertEqual(patan_sum_r.status_code, 200)
        patan_sum_r.close()

        pdf_r = self.client.get("/reports.pdf")
        self.assertEqual(pdf_r.status_code, 200)
        raw_pdf = pdf_r.get_data()
        pdf_r.close()
        streams = re_mod.findall(rb"stream\n(.*?)\nendstream", raw_pdf, flags=re_mod.S)
        self.assertEqual(len(streams), 3)
        page_texts = [zlib.decompress(s).decode("latin-1", errors="replace") for s in streams]
        decompressed = "\n".join(page_texts)
        # Page 1: Part 1 Single Passes (Only Paid entries included & counted; Pending excluded)
        self.assertIn("Part 1", page_texts[0])
        self.assertIn("Single Registrations", page_texts[0])
        self.assertIn("Aarav OG", page_texts[0])
        self.assertIn("Diya S1", page_texts[0])
        self.assertNotIn("Rishi Santa", decompressed)
        self.assertIn("Phone & Club", page_texts[0])
        self.assertNotIn("Meera Shah", page_texts[0])
        # Page 2: Part 2 Couple Passes separated cleanly
        self.assertIn("Part 2", page_texts[1])
        self.assertIn("Couple Registrations", page_texts[1])
        self.assertIn("Meera Shah", page_texts[1])
        self.assertNotIn("Aarav OG", page_texts[1])
        # Page 3: Slab Counting & Revenue Summary + Zone-Wise Summary
        self.assertIn("Slab Counting & Revenue Summary", page_texts[2])
        self.assertIn("Zone-Wise Summary", page_texts[2])
        self.assertNotIn("Club TBD", decompressed)
        self.assertNotIn("UDAAN-00", decompressed)
        # Explicit ?status=all includes Pending if specifically requested
        all_pdf = self.client.get("/reports.pdf?status=all")
        all_streams = re_mod.findall(rb"stream\n(.*?)\nendstream", all_pdf.get_data(), flags=re_mod.S)
        all_pdf.close()
        self.assertIn("Rishi Santa", "\n".join(zlib.decompress(s).decode("latin-1", errors="replace") for s in all_streams))

        # 6. Simplified Minimal & Colorful Expense PDF (Category Summary + Bills, zero EXP- ID clutter)
        with db_mod.db_conn() as con:
            con.execute(
                "INSERT INTO expenses (title, category, amount, payment_status, payment_method, vendor, expense_date, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("Dunes DJ Setup", "Sound & DJ", 18000, "Paid", "UPI", "AudioPro", "2026-12-30", "2026-12-30T11:00:00+05:30"),
            )
        exp_pdf_r = self.client.get("/expenses.pdf")
        self.assertEqual(exp_pdf_r.status_code, 200)
        exp_raw = exp_pdf_r.get_data()
        exp_pdf_r.close()
        exp_streams = re_mod.findall(rb"stream\n(.*?)\nendstream", exp_raw, flags=re_mod.S)
        self.assertEqual(len(exp_streams), 1)
        exp_txt = zlib.decompress(exp_streams[0]).decode("latin-1", errors="replace")
        self.assertIn("Category-Wise Spending Summary", exp_txt)
        self.assertIn("All Expense Bills", exp_txt)
        self.assertIn("Sound & DJ", exp_txt)
        self.assertIn("Dunes DJ Setup", exp_txt)
        self.assertIn("Parthiv Patel", exp_txt)
        self.assertNotIn("EXP-00", exp_txt)

    def test_realtime_login_recovery_safe_next_and_spaced_username(self) -> None:
        import udaan_hub.db as db_mod
        from udaan_hub.realtime import broker

        start_ver = broker.version
        c = self.app.test_client()

        # 1. Stale CSRF on /login refreshes gracefully instead of rendering Error 400
        stale_res = c.post(
            "/login",
            data={"_csrf": "expired-token", "username": "Meet Patel", "password": "x"},
            follow_redirects=True,
        )
        self.assertEqual(stale_res.status_code, 200)
        self.assertIn("Login session refreshed", stale_res.get_data(as_text=True))

        # 2. Entering spaced/mixed-case new name + admin-only ?next=/account guides smoothly to signup
        fresh_csrf = self._get_csrf(c.get("/login?next=/account").get_data(as_text=True))
        step1 = c.post(
            "/login",
            data={"_csrf": fresh_csrf, "username": "Meet Patel", "password": "MyPass123", "next": "/account"},
            follow_redirects=True,
        )
        self.assertEqual(step1.status_code, 200)
        s1_html = step1.get_data(as_text=True)
        self.assertIn("Create Visitor Account", s1_html)
        self.assertIn('value="meet_patel"', s1_html)

        # 3. Completing signup ignores admin-only next=/account and opens Dashboard cleanly (never Error 403/500)
        s_csrf = self._get_csrf(s1_html)
        done = c.post(
            "/signup",
            data={
                "_csrf": s_csrf,
                "username": "Meet Patel",
                "password": "MyPass123",
                "confirm_password": "MyPass123",
                "next": "/account",
            },
            follow_redirects=True,
        )
        self.assertEqual(done.status_code, 200)
        done_html = done.get_data(as_text=True)
        self.assertIn("Visitor Explore Mode (@meet_patel)", done_html)
        self.assertNotIn("Error 403", done_html)
        self.assertNotIn("Error 500", done_html)
        self.assertGreater(broker.version, start_ver)

        with db_mod.db_conn() as con:
            u = con.execute("SELECT role, display_name FROM users WHERE username = 'meet_patel'").fetchone()
        self.assertEqual(u["role"], "visitor")
        self.assertEqual(u["display_name"], "Meet Patel")

    def test_invoice_one_click_create_missing_and_mail_all(self) -> None:
        from unittest.mock import patch
        import udaan_hub.db as db_mod

        csrf = self._login()

        with db_mod.db_conn() as con:
            s1_id = int(con.execute("SELECT id FROM slabs WHERE LOWER(name) LIKE '%slab 1%'").fetchone()["id"])
            c_id = int(con.execute("SELECT id FROM slabs WHERE LOWER(name) = 'couple'").fetchone()["id"])
            con.execute(
                """
                INSERT INTO registrations (name, email, phone, slab_id, amount, payment_status, zone, food, ocr_reference, qr_token, source_key, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                ("Paid Person", "paid.person@example.com", "9898010001", s1_id, 6555, "Paid", "Zone 1", "Regular", "UTR001", "tok-b1", "manual:b1", "2026-12-31T01:00:00+05:30"),
            )
            con.execute(
                """
                INSERT INTO registrations (name, partner_name, guest_count, email, phone, slab_id, amount, payment_status, zone, food, partner_food, qr_token, source_key, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                ("Pend Couple A", "Pend Couple B", 2, "pend.couple@example.com", "9898010002", c_id, 14555, "Pending", "Zone 2", "Jain", "Regular", "tok-b2", "manual:b2", "2026-12-31T01:05:00+05:30"),
            )

        desk_html = self.client.get("/invoices").get_data(as_text=True)
        self.assertIn("2 need invoice (1 Paid", desk_html)
        self.assertIn("Send All to Mail", desk_html)

        # 1. Create Paid missing invoice only -> 1 created, 1 Pending still missing
        res_paid = self.client.post(
            "/invoices/create-missing",
            json={"scope": "Paid"},
            headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        self.assertEqual(res_paid.status_code, 200)
        d_paid = res_paid.get_json()
        self.assertEqual(d_paid["created"], 1)
        self.assertEqual(d_paid["invoices"][0]["delegate_name"], "Paid Person")
        self.assertEqual(d_paid["invoices"][0]["invoice_status"], "Paid")
        self.assertEqual(d_paid["batch_stats"]["missing_total"], 1)
        self.assertEqual(d_paid["batch_stats"]["missing_pending_count"], 1)

        # 2. Create remaining missing (Pending) -> no duplicate of Paid Person
        res_all = self.client.post(
            "/invoices/create-missing",
            json={"scope": "all"},
            headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        self.assertEqual(res_all.status_code, 200)
        d_all = res_all.get_json()
        self.assertEqual(d_all["created"], 1)
        self.assertEqual(d_all["invoices"][0]["delegate_name"], "Pend Couple A & Pend Couple B")
        self.assertEqual(d_all["invoices"][0]["invoice_status"], "Pending")
        self.assertEqual(d_all["batch_stats"]["missing_total"], 0)
        self.assertEqual(d_all["batch_stats"]["unsent_email_count"], 2)

        # 3. 1-click Send All Unsent to Mail -> mails both Paid & Pending invoices
        db_mod.set_setting("google_script_url", "https://script.google.com/macros/s/batch/exec")
        db_mod.set_setting("google_script_token", "tok-batch")
        sent_to: list[str] = []

        class _FakeMailResp:
            ok = True

            def raise_for_status(self) -> None:
                pass

            def json(self) -> dict:
                return {"ok": True}

        def _capture_mail(url, json=None, timeout=None):
            sent_to.append(json["to"])
            return _FakeMailResp()

        with patch("udaan_hub.services.requests.post", side_effect=_capture_mail):
            mail_all = self.client.post(
                "/invoices/email-all-unsent",
                json={},
                headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
            )
        self.assertEqual(mail_all.status_code, 200)
        ma_json = mail_all.get_json()
        self.assertEqual(ma_json["sent"], 2)
        self.assertEqual(set(sent_to), {"paid.person@example.com", "pend.couple@example.com"})

    def test_single_invoice_vector_pdf_contact_sanitization_and_test_email(self) -> None:
        import zlib
        from unittest.mock import patch
        import udaan_hub.db as db_mod
        from udaan_hub.services import send_invoice_email

        csrf = self._login()

        # 1. Creating invoice with literal 'None' email/phone sanitizes cleanly to ''
        c_res = self.client.post(
            "/invoices",
            json={
                "delegate_name": "Clean Contact Delegate",
                "email": "None",
                "phone": "null",
                "total_amount": 6555,
                "zone": "Zone 3",
                "food": "Regular",
                "invoice_status": "Pending",
            },
            headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        self.assertEqual(c_res.status_code, 200)
        inv = c_res.get_json()["invoice"]
        self.assertEqual(inv["email"], "")
        self.assertEqual(inv["phone"], "")

        # 2. Vector PDF endpoint returns crisp standalone A4 PDF for Pending invoice
        pdf_res = self.client.get(f"/invoices/{inv['id']}/pdf")
        self.assertEqual(pdf_res.status_code, 200)
        self.assertEqual(pdf_res.mimetype, "application/pdf")
        pdf_bytes = pdf_res.get_data()
        pdf_res.close()
        self.assertTrue(pdf_bytes.startswith(b"%PDF-1.4"))
        # Decompress streams to assert Pending invoice content + watermark
        streams = [
            zlib.decompress(m.group(1)).decode("latin1", errors="ignore")
            for m in __import__("re").finditer(rb"stream\r?\n(.*?)\r?\nendstream", pdf_bytes, __import__("re").S)
        ]
        joined = "\n".join(streams)
        self.assertIn("PAYMENT PENDING", joined)
        self.assertIn("Clean Contact Delegate", joined)
        self.assertIn("Parthiv Patel", joined)

        # 3. Updating invoice to include real email works and attaches vector PDF automatically on send_invoice_email
        u_res = self.client.post(
            f"/invoices/{inv['id']}/update",
            json={"email": "clean@example.com", "phone": "9876543210"},
            headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        self.assertEqual(u_res.status_code, 200)

        sent_messages: list = []

        class _FakeSmtp:
            def __init__(self, *a, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def login(self, user, pw):
                pass

            def send_message(self, msg):
                sent_messages.append(msg)

        db_mod.set_setting("invoice_smtp_app_password", "abcd efgh ijkl mnop")
        with patch("udaan_hub.services.smtplib.SMTP_SSL", _FakeSmtp):
            mail_out = send_invoice_email(int(inv["id"]))
        self.assertTrue(mail_out["attached_pdf"])
        self.assertEqual(len(sent_messages), 1)
        attachments = list(sent_messages[0].iter_attachments())
        self.assertEqual(len(attachments), 1)
        self.assertEqual(attachments[0].get_content_type(), "application/pdf")
        self.assertTrue(attachments[0].get_payload(decode=True).startswith(b"%PDF-1.4"))

        # 4. POST /invoices/test-email sends sample receipt PDF & reports transport
        with patch("udaan_hub.services.smtplib.SMTP_SSL", _FakeSmtp):
            t_res = self.client.post(
                "/invoices/test-email",
                json={"to_email": "verify@example.com"},
                headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
            )
        self.assertEqual(t_res.status_code, 200)
        tj = t_res.get_json()
        self.assertTrue(tj["ok"])
        self.assertEqual(tj["emailed_to"], "verify@example.com")
        self.assertIn("Gmail SMTP", tj["transport"])
        self.assertEqual(len(sent_messages), 2)

        # 5. Friendly error message when Google Apps Script returns HTML permission prompt
        db_mod.delete_setting("invoice_smtp_app_password")
        db_mod.set_setting("google_script_url", "https://script.google.com/macros/s/test-bad/exec")
        db_mod.set_setting("google_script_token", "tok")

        class _HtmlResp:
            text = "<!doctype html><html><body>Authorization required</body></html>"

            def raise_for_status(self):
                pass

            def json(self):
                raise ValueError("not json")

        with patch("udaan_hub.services.requests.post", return_value=_HtmlResp()):
            bad_res = self.client.post(
                "/invoices/test-email",
                json={"to_email": "verify@example.com"},
                headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
            )
        self.assertEqual(bad_res.status_code, 400)
        self.assertIn("Gmail App Password", bad_res.get_json()["error"])

    def test_excel_xlsx_workbooks_for_all_sections_and_master_workbook(self) -> None:
        import zipfile
        import xml.etree.ElementTree as ET
        import udaan_hub.db as db_mod

        csrf = self._login()
        with db_mod.db_conn() as con:
            s1_id = int(con.execute("SELECT id FROM slabs WHERE LOWER(name) LIKE '%slab 1%'").fetchone()["id"])
            c_id = int(con.execute("SELECT id FROM slabs WHERE LOWER(name) = 'couple'").fetchone()["id"])
            con.execute(
                "INSERT INTO registrations (name, email, phone, slab_id, amount, payment_status, zone, food, home_club, qr_token, source_key, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("=1+1 Excel Delegate", "xl@example.com", "9898011223", s1_id, 6555, "Paid", "Zone 1", "Regular", "RC Patan", "tok-xl-1", "manual:xl:1", "2026-12-31T02:00:00+05:30"),
            )
            con.execute(
                "INSERT INTO registrations (name, partner_name, guest_count, email, phone, slab_id, amount, payment_status, zone, food, partner_food, home_club, qr_token, source_key, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("Couple Lead XL", "Couple Partner XL", 2, "cxl@example.com", "9898011224", c_id, 14555, "Paid", "Zone 2", "Regular", "Jain", "RC Patan", "tok-xl-2", "manual:xl:2", "2026-12-31T02:02:00+05:30"),
            )
            con.execute(
                "INSERT INTO expenses (title, category, amount, payment_status, payment_method, vendor, expense_date, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("Jaisalmer Lighting", "Decor & Stage", 24000, "Paid", "UPI", "GlowCo", "2026-12-31", "2026-12-31T02:05:00+05:30"),
            )

        res = self.client.get("/export/all.xlsx")
        self.assertEqual(res.status_code, 200)
        self.assertIn("spreadsheetml.sheet", res.headers.get("Content-Type", ""))
        raw_xlsx = res.get_data()
        res.close()

        zf = zipfile.ZipFile(io.BytesIO(raw_xlsx))
        names = set(zf.namelist())
        for req_part in ("[Content_Types].xml", "_rels/.rels", "xl/workbook.xml", "xl/styles.xml", "xl/sharedStrings.xml"):
            self.assertIn(req_part, names)

        # Every XML part in workbook parses cleanly with valid XML
        for part in names:
            if part.endswith(".xml") or part.endswith(".rels"):
                ET.fromstring(zf.read(part))

        wb_xml = zf.read("xl/workbook.xml").decode("utf-8")
        for expected_tab in (
            "Slab Summary", "Zone Summary", "Single Passes", "Couple Passes",
            "Patan Single", "Patan Couple",
            "Catering Sheet", "Hotel Rooms", "Travel Manifest",
            "Expense Categories", "Expenses", "Sponsorships", "Invoices", "P&amp;L Balance Sheet",
        ):
            self.assertIn(expected_tab, wb_xml)

        sst = zf.read("xl/sharedStrings.xml").decode("utf-8")
        self.assertIn("'=1+1 Excel Delegate", sst)
        self.assertIn("Couple Partner XL", sst)
        self.assertIn("Jaisalmer Lighting", sst)
        self.assertIn("Parthiv Patel", sst)

        # Dedicated /reports.xlsx separates Single Passes (sheet 1) & Couple Passes (sheet 2) cleanly
        reg_xl_res = self.client.get("/reports.xlsx")
        self.assertEqual(reg_xl_res.status_code, 200)
        reg_zf = zipfile.ZipFile(io.BytesIO(reg_xl_res.get_data()))
        reg_xl_res.close()
        reg_wb = reg_zf.read("xl/workbook.xml").decode("utf-8")
        for tab_name in ("Single Passes", "Couple Passes", "Slab Summary", "Zone Summary"):
            self.assertIn(tab_name, reg_wb)
        reg_sst_root = ET.fromstring(reg_zf.read("xl/sharedStrings.xml"))
        sst_list = ["".join(t.text or "" for t in si.iter("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t")) for si in reg_sst_root]

        def _sheet_strings(sheet_path: str) -> str:
            s_root = ET.fromstring(reg_zf.read(sheet_path))
            ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
            vals = []
            for c in s_root.iter(f"{ns}c"):
                if c.attrib.get("t") == "s":
                    v = c.find(f"{ns}v")
                    if v is not None and v.text is not None:
                        vals.append(sst_list[int(v.text)])
            return "\n".join(vals)

        s1_txt = _sheet_strings("xl/worksheets/sheet1.xml")
        s2_txt = _sheet_strings("xl/worksheets/sheet2.xml")
        self.assertIn("'=1+1 Excel Delegate", s1_txt)
        self.assertNotIn("Couple Lead XL", s1_txt)
        self.assertIn("Couple Lead XL", s2_txt)
        self.assertIn("Couple Partner XL", s2_txt)
        self.assertNotIn("'=1+1 Excel Delegate", s2_txt)

        # Also verify UI buttons appear on Dashboard, Registrations, Expenses & Account
        for page_path, marker in (
            ("/", "Export All Excel"),
            ("/registrations", "UDAAN-Registrations.xlsx"),
            ("/expenses", "UDAAN-Expenses.xlsx"),
            ("/account", "UDAAN-HUB-Master-Excel.xlsx"),
        ):
            html_out = self.client.get(page_path).get_data(as_text=True)
            self.assertIn(marker, html_out)

    def test_slab_2_6777_migration_and_auto_classification(self) -> None:
        from unittest.mock import patch
        import udaan_hub.db as db_mod
        from udaan_hub.services import import_registrations_csv, sync_one_google_sheet

        csrf = self._login()

        # 1. Existing 6,777 registrations stored under another slab migrate cleanly into Slab 2
        with db_mod.db_conn() as con:
            s1 = con.execute("SELECT id FROM slabs WHERE LOWER(name) = 'slab 1'").fetchone()
            s2 = con.execute("SELECT id, price FROM slabs WHERE LOWER(name) = 'slab 2'").fetchone()
            self.assertIsNotNone(s2)
            self.assertEqual(s2["price"], 6777)
            con.execute(
                "INSERT INTO registrations (name, email, phone, slab_id, amount, payment_status, zone, food, qr_token, source_key, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("Old 6777 Entry", "old6777@example.com", "9898067771", int(s1["id"]), 6777, "Paid", "Zone 1", "Regular", "tok-6777-1", "manual:old6777", "2026-12-30T10:00:00+05:30"),
            )
            moved = db_mod.migrate_slab_2_6777_entries(con)
            self.assertGreaterEqual(moved, 1)

        # 2. Manual creation with amount=6777 even if Slab 1 selected maps to Slab 2
        res_m = self.client.post(
            "/registrations/new",
            data={
                "_csrf": csrf,
                "name": "Manual 6777",
                "phone": "9898067772",
                "slab_id": str(int(s1["id"])),
                "amount": "6777",
                "payment_status": "Paid",
                "zone": "Zone 2",
                "food": "Jain",
            },
            follow_redirects=True,
        )
        self.assertEqual(res_m.status_code, 200)

        # 3. Payment update to amount=6777 reassigns registration to Slab 2
        with db_mod.db_conn() as con:
            con.execute(
                "INSERT INTO registrations (name, email, phone, slab_id, amount, payment_status, zone, food, qr_token, source_key, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("Upd 6777", "upd@example.com", "9898067773", int(s1["id"]), 6555, "Pending", "Zone 3", "Regular", "tok-6777-3", "manual:upd6777", "2026-12-30T10:05:00+05:30"),
            )
            upd_rid = int(con.execute("SELECT id FROM registrations WHERE source_key = 'manual:upd6777'").fetchone()["id"])
        u_res = self.client.post(
            f"/registrations/{upd_rid}/payment/update",
            json={"amount": 6777, "payment_status": "Paid"},
            headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        self.assertEqual(u_res.status_code, 200)

        # 4. Google Sheet sync & CSV import with amount=6777 route into Slab 2
        class _FakeSheetResp:
            def raise_for_status(self) -> None:
                pass

            def json(self) -> dict:
                return {
                    "ok": True,
                    "headers": ["Timestamp", "Full Name", "Phone Number", "Email Address", "Amount INR"],
                    "rows": [{"rowNumber": 2, "values": ["31/12/2026 11:00:00", "Sheet 6777", "9898067774", "sheet@example.com", "6777"]}],
                }

        with patch("udaan_hub.services.requests.get", return_value=_FakeSheetResp()):
            sync_one_google_sheet("slab_1", "Slab 1", "https://script.google.com/macros/s/test6777/exec", "tok6777")

        import_registrations_csv("Full Name,Phone Number,Slab,Amount INR,Status\nCSV 6777,9898067775,Slab 1,6777,Paid\n")

        # 5. Direct invoice for 6777 labels & links as Slab 2
        inv_res = self.client.post(
            "/invoices",
            json={"delegate_name": "Inv 6777", "email": "inv6@example.com", "total_amount": 6777, "invoice_status": "Paid", "zone": "Zone 3", "food": "Regular"},
            headers={"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        self.assertEqual(inv_res.status_code, 200)
        self.assertEqual(inv_res.get_json()["invoice"]["slab_label"], "Slab 2")

        with db_mod.db_conn() as con:
            s2_id = int(con.execute("SELECT id FROM slabs WHERE LOWER(name) = 'slab 2'").fetchone()["id"])
            rows_6777 = con.execute("SELECT name, slab_id FROM registrations WHERE amount = 6777 ORDER BY id").fetchall()
        names = {r["name"]: int(r["slab_id"]) for r in rows_6777}
        for nm in ("Old 6777 Entry", "Manual 6777", "Upd 6777", "Sheet 6777", "CSV 6777", "Inv 6777"):
            self.assertEqual(names.get(nm), s2_id, f"Expected {nm} in Slab 2")

        reg_html = self.client.get("/registrations?slab=Slab+2").get_data(as_text=True)
        self.assertIn("6 Reg", reg_html)

    def test_exports_center_zone_slab_matrix_and_event_desk(self) -> None:
        import re as re_mod
        import zipfile
        import zlib
        import xml.etree.ElementTree as ET
        import udaan_hub.db as db_mod
        from werkzeug.security import generate_password_hash

        self._login()
        with db_mod.db_conn() as con:
            og_id = int(con.execute("SELECT id FROM slabs WHERE LOWER(name) LIKE '%og%'").fetchone()["id"])
            s1_id = int(con.execute("SELECT id FROM slabs WHERE LOWER(name) = 'slab 1'").fetchone()["id"])
            c_id = int(con.execute("SELECT id FROM slabs WHERE LOWER(name) = 'couple'").fetchone()["id"])
            con.execute(
                "INSERT INTO registrations (name, email, phone, slab_id, amount, payment_status, zone, food, home_club, qr_token, source_key, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("Z1 Single OG", "z1og@example.com", "9898011101", og_id, 6255, "Paid", "Zone 1", "Regular", "RC Alpha", "tok-exp-1", "manual:exp:1", "2026-12-31T03:00:00+05:30"),
            )
            con.execute(
                "INSERT INTO registrations (name, email, phone, slab_id, amount, payment_status, zone, food, home_club, qr_token, source_key, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("Z2 Single S1", "z2s1@example.com", "9898011102", s1_id, 6555, "Pending", "Zone 2", "Jain", "RC Beta", "tok-exp-2", "manual:exp:2", "2026-12-31T03:05:00+05:30"),
            )
            con.execute(
                "INSERT INTO registrations (name, partner_name, guest_count, email, phone, slab_id, amount, payment_status, zone, food, partner_food, home_club, qr_token, source_key, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("Z3 Couple A", "Z3 Couple B", 2, "z3c@example.com", "9898011103", c_id, 14555, "Paid", "Zone 3", "Regular", "Jain", "RC Gamma", "tok-exp-3", "manual:exp:3", "2026-12-31T03:10:00+05:30"),
            )

        # 1. Dedicated Export Center page loads and links all 4 formats (Zone, Slab, Slab+Zone, Event Desk)
        hub_html = self.client.get("/exports").get_data(as_text=True)
        for expected_txt in (
            "PDF &amp; Excel Export Center",
            "Zone-Wise Report",
            "Slab-Wise Report",
            "Slab + Zone Combined Report",
            "Registration Desk Sheet (Event Day)",
            "/exports/zone.pdf",
            "/exports/zone.xlsx",
            "/exports/slab.pdf",
            "/exports/slab.xlsx",
            "/exports/slab-zone.pdf",
            "/exports/slab-zone.xlsx",
            "/exports/desk.pdf",
            "/exports/desk.xlsx",
        ):
            self.assertIn(expected_txt, hub_html)

        def _pdf_text(path: str) -> list[str]:
            r = self.client.get(path)
            self.assertEqual(r.status_code, 200, f"Expected 200 on {path}")
            self.assertEqual(r.mimetype, "application/pdf")
            raw = r.get_data()
            r.close()
            streams = re_mod.findall(rb"stream\n(.*?)\nendstream", raw, flags=re_mod.S)
            self.assertGreaterEqual(len(streams), 1)
            return [zlib.decompress(s).decode("latin-1", errors="replace") for s in streams]

        def _xlsx_tabs(path: str) -> tuple[str, str]:
            r = self.client.get(path)
            self.assertEqual(r.status_code, 200, f"Expected 200 on {path}")
            self.assertIn("spreadsheetml.sheet", r.headers.get("Content-Type", ""))
            zf = zipfile.ZipFile(io.BytesIO(r.get_data()))
            r.close()
            wb = zf.read("xl/workbook.xml").decode("utf-8")
            sst = zf.read("xl/sharedStrings.xml").decode("utf-8")
            for p in zf.namelist():
                if p.endswith(".xml") or p.endswith(".rels"):
                    ET.fromstring(zf.read(p))
            return wb, sst

        # 2. Zone-Wise PDF + Excel (Paid Only — unpaid Pending entry Z2 Single S1 excluded & not counted)
        z_pages = _pdf_text("/exports/zone.pdf")
        z_joined = "\n".join(z_pages)
        self.assertGreaterEqual(len(z_pages), 3)
        self.assertIn("Zone-Wise Summary", z_pages[0])
        self.assertIn("Z1 Single OG", z_joined)
        self.assertIn("Z3 Couple A", z_joined)
        self.assertNotIn("Z2 Single S1", z_joined)
        z_wb, z_sst = _xlsx_tabs("/exports/zone.xlsx")
        for tab in ("Zone Summary", "Zone 1", "Zone 3"):
            self.assertIn(tab, z_wb)
        self.assertNotIn("Zone 2", z_wb)
        self.assertNotIn("Z2 Single S1", z_sst)

        # 3. Slab-Wise PDF + Excel (Paid Only)
        s_pages = _pdf_text("/exports/slab.pdf")
        s_joined = "\n".join(s_pages)
        self.assertIn("OG Gang", s_pages[0])
        self.assertIn("Z1 Single OG", s_pages[0])
        self.assertNotIn("Z2 Single S1", s_joined)
        self.assertIn("Slab Counting & Revenue Summary", s_joined)
        s_wb, s_sst = _xlsx_tabs("/exports/slab.xlsx")
        for tab in ("Slab Summary", "OG Gang", "Couple"):
            self.assertIn(tab, s_wb)
        self.assertNotIn("Z2 Single S1", s_sst)

        # 4. Slab + Zone Combined PDF + Excel (Paid Only)
        sz_pages = _pdf_text("/exports/slab-zone.pdf")
        sz_joined = "\n".join(sz_pages)
        self.assertIn("Slab Counting & Revenue Summary", sz_joined)
        self.assertIn("Zone-Wise Summary", sz_joined)
        self.assertIn("Cross Breakdown Matrix", sz_joined)
        self.assertIn("OG Gang", sz_joined)
        self.assertNotIn("Z2 Single S1", sz_joined)
        sz_wb, sz_sst = _xlsx_tabs("/exports/slab-zone.xlsx")
        for tab in ("Slab Summary", "Zone Summary", "Slab x Zone Matrix", "Slab+Zone Roster"):
            self.assertIn(tab, sz_wb)
        self.assertIn("Z3 Couple A &amp; Z3 Couple B", sz_sst)
        self.assertNotIn("Z2 Single S1", sz_sst)

        # 5. Registration Desk PDF + Excel (Paid Only, Single & Couple split, Room No. + Entry Tick)
        d_pages = _pdf_text("/exports/desk.pdf")
        self.assertEqual(len(d_pages), 2)
        self.assertIn("Part 1", d_pages[0])
        self.assertIn("Z1 Single OG", d_pages[0])
        self.assertNotIn("Z2 Single S1", d_pages[0])
        self.assertIn("Room No.", d_pages[0])
        self.assertIn("Entry Tick", d_pages[0])
        self.assertNotIn("Z3 Couple A", d_pages[0])
        self.assertNotIn("Phone & Club", d_pages[0])
        self.assertIn("Part 2", d_pages[1])
        self.assertIn("Z3 Couple A", d_pages[1])
        self.assertIn("Z3 Couple B", d_pages[1])
        self.assertNotIn("Z1 Single OG", d_pages[1])
        d_wb, d_sst = _xlsx_tabs("/exports/desk.xlsx")
        self.assertIn("Single Desk Sheet", d_wb)
        self.assertIn("Couple Desk Sheet", d_wb)
        self.assertNotIn("Z2 Single S1", d_sst)

        # Operational PDFs/Excels (Rooms, Travel, Catering) also exclude unpaid Pending entries
        self.assertNotIn("Z2 Single S1", "\n".join(_pdf_text("/rooms.pdf")))
        self.assertNotIn("Z2 Single S1", "\n".join(_pdf_text("/travel.pdf")))
        self.assertNotIn("Z2 Single S1", _xlsx_tabs("/reports.xlsx")[1])
        self.assertNotIn("Z2 Single S1", _xlsx_tabs("/rooms.xlsx")[1])
        self.assertNotIn("Z2 Single S1", _xlsx_tabs("/travel.xlsx")[1])

        # Explicit ?status=Pending shows Pending only when explicitly chosen
        pend_pages = _pdf_text("/exports/desk.pdf?status=Pending")
        self.assertIn("Z2 Single S1", "\n".join(pend_pages))
        self.assertNotIn("Z1 Single OG", "\n".join(pend_pages))

        # 6. Empty filter stays graceful across all new formats
        _pdf_text("/exports/slab-zone.pdf?q=NO_SUCH_DELEGATE_999")
        _xlsx_tabs("/exports/zone.xlsx?q=NO_SUCH_DELEGATE_999")

        # 7. Visitor role cannot download any /exports route
        with db_mod.db_conn() as con:
            con.execute(
                "INSERT INTO users(username, password_hash, role, is_active, max_devices, session_version) VALUES(?, ?, 'visitor', 1, 0, 1)",
                ("visit_exp", generate_password_hash("Visit@123")),
            )
        vc = self.app.test_client()
        v_csrf = self._get_csrf(vc.get("/login").get_data(as_text=True))
        vc.post("/login", data={"_csrf": v_csrf, "username": "visit_exp", "password": "Visit@123"}, follow_redirects=True)
        for blocked_ep in ("/exports", "/exports/zone.pdf", "/exports/slab.xlsx", "/exports/slab-zone.pdf", "/exports/desk.pdf"):
            self.assertEqual(vc.get(blocked_ep).status_code, 403, f"Expected 403 for visitor on {blocked_ep}")


if __name__ == "__main__":
    unittest.main()
