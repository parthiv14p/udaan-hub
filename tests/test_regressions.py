"""Regression tests: each one reproduces a bug that was confirmed before it was fixed."""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_udaan_hub as base  # noqa: E402  (module import keeps its test case from being collected twice)

import udaan_hub.db as db_mod  # noqa: E402
import udaan_hub.routes as routes_mod  # noqa: E402
import udaan_hub.services as svc_mod  # noqa: E402


class RegressionTestCase(unittest.TestCase):
    tearDown = base.UdaanHubTestCase.tearDown

    def setUp(self) -> None:
        base.UdaanHubTestCase.setUp(self)
        html = self.client.get("/login").get_data(as_text=True)
        csrf = re.search(r'name="_csrf"\s+value="([^"]+)"', html).group(1)
        self.client.post("/login", data={"_csrf": csrf, "username": "admin", "password": "Udaan@123"})
        html = self.client.get("/").get_data(as_text=True)
        self.csrf = re.search(r'csrf-token"\s+content="([^"]+)"', html).group(1)

    def post(self, url: str, **data):
        return self.client.post(
            url, data={"_csrf": self.csrf, **data}, headers={"X-Requested-With": "XMLHttpRequest"}
        )

    def rows(self, sql: str, *args) -> list[dict]:
        with db_mod.db_conn() as con:
            return [dict(r) for r in con.execute(sql, args).fetchall()]

    def reg(self, rid: int) -> dict:
        return self.rows("SELECT * FROM registrations WHERE id = ?", rid)[0]

    def new_reg(self, **data) -> int:
        self.post("/registrations/new", **{"name": "Asha", "phone": "9800000001", "slab_id": 1, "amount": 6255, **data})
        return self.rows("SELECT MAX(id) AS i FROM registrations")[0]["i"]

    def new_invoice(self, **data) -> dict:
        return self.post("/invoices", **{"delegate_name": "Asha", "total_amount": 6255, **data}).get_json()["invoice"]

    def test_merge_keeps_partner_logistics_checkin_and_invoice(self) -> None:
        keep = self.new_reg(name="Keep")
        drop = self.new_reg(
            name="Drop", slab_id=4, amount=14555, partner_name="Mate", partner_food="Jain",
            guest_count=2, room="C-101", transport="Bus 1",
        )
        self.post(f"/checkin/{self.reg(drop)['qr_token']}")
        self.post(f"/desk/{drop}/kit")
        inv = self.new_invoice(registration_id=drop, invoice_status="Pending")
        self.assertEqual(self.post(f"/registrations/{keep}/merge", keep_id=keep, drop_id=drop, use_drop_slab="1").status_code, 200)

        merged = self.reg(keep)
        self.assertEqual((merged["partner_name"], merged["partner_food"], merged["guest_count"]), ("Mate", "Jain", 2))
        self.assertEqual((merged["room"], merged["transport"]), ("C-101", "Bus 1"))
        self.assertEqual((merged["checked_in"], merged["kit_issued"]), (1, 1))
        self.assertTrue(merged["checked_in_at"] and merged["kit_issued_at"])

        self.post(f"/invoices/{inv['id']}/status", status="Paid")
        self.assertEqual(self.rows("SELECT COUNT(*) AS n FROM registrations")[0]["n"], 1)
        self.assertEqual(self.reg(keep)["payment_status"], "Paid")

    def test_claiming_single_unclaimed_payment_does_not_inflate_guests(self) -> None:
        keep = self.new_reg()
        self.post("/payments/unclaimed", slab_id=4, amount=6255)
        drop = self.rows("SELECT MAX(id) AS i FROM registrations")[0]["i"]
        self.post(f"/registrations/{keep}/merge", keep_id=keep, drop_id=drop)
        self.assertEqual(self.reg(keep)["guest_count"], 1)

    def test_bulk_approve_and_edit_update_linked_invoice(self) -> None:
        a, b = self.new_reg(), self.new_reg(phone="9800000002")
        for rid in (a, b):
            self.new_invoice(registration_id=rid, invoice_status="Pending")
        self.post("/registrations/bulk-approve", rids=a)
        self.post(f"/registrations/{b}/edit", name="B", phone="9800000002", slab_id=1, payment_status="Paid")
        self.assertEqual({r["invoice_status"] for r in self.rows("SELECT invoice_status FROM invoices")}, {"Paid"})

    def test_unreadable_ocr_keeps_utr_and_edit_can_clear_it(self) -> None:
        rid = self.new_reg(ocr_reference="123456789012")
        res = self.post(f"/registrations/{rid}/ocr", ocr_text="blurry").get_json()
        self.assertEqual(res["row"]["ocr_reference"], "123456789012")
        self.assertEqual(self.reg(rid)["ocr_reference"], "123456789012")
        self.post(f"/registrations/{rid}/edit", name="Asha", phone="9800000001", slab_id=1, ocr_reference="")
        self.assertIsNone(self.reg(rid)["ocr_reference"])

    def test_couple_invoice_approval_keeps_names_separate(self) -> None:
        inv = self.new_invoice(
            delegate_name="Asha & Ravi", slab_key="couple", total_amount=14555, invoice_status="Pending", sync_to_hub="1"
        )
        self.post(f"/invoices/{inv['id']}/status", status="Paid")
        row = self.reg(inv["registration_id"])
        self.assertEqual((row["name"], row["partner_name"], row["payment_status"]), ("Asha", "Ravi", "Paid"))

    def test_bank_debits_are_never_credits(self) -> None:
        def credits(text: str) -> list[tuple[str, int]]:
            rep = svc_mod.reconcile_bank_statement_csv(text)
            return [(c["utr"], c["amount"]) for c in rep["unmatched_credits"]]

        self.assertEqual(
            credits(
                "Date,Narration,Debit,Credit,Balance\n"
                "01/12/2026,UPI OUT 111122223333,5000.00,0.00,20000.00\n"
                "01/12/2026,UPI IN 444455556666,0.00,6255.00,26255.00\n"
            ),
            [("444455556666", 6255)],
        )
        self.assertEqual(
            credits(
                "Date,Narration,Amount,Balance\n"
                "01/12/2026,UPI OUT 111122223333,-5000.00,20000.00\n"
                "01/12/2026,UPI IN 444455556666,6255.00,26255.00\n"
            ),
            [("444455556666", 6255)],
        )

    def test_operations_partial_save_and_unknown_id(self) -> None:
        rid = self.new_reg(room="R1", transport="Bus 1")
        self.assertEqual(self.post("/operations", rid=rid, room="R2").status_code, 200)
        self.assertEqual((self.reg(rid)["room"], self.reg(rid)["transport"]), ("R2", "Bus 1"))
        self.assertEqual(self.post("/operations", rid=99999, room="X").status_code, 404)

    def test_failing_dashboard_shows_error_page_not_redirect_loop(self) -> None:
        self.app.config.update(TESTING=False, PROPAGATE_EXCEPTIONS=False)
        with patch.object(routes_mod, "_fetch_dashboard_payload", side_effect=RuntimeError("boom")):
            res = self.client.get("/")
        self.assertEqual(res.status_code, 500)
        self.assertIn("Something went wrong", res.get_data(as_text=True))

    def test_totals_agree_when_amount_is_blank(self) -> None:
        rid = self.new_reg(payment_status="Paid")
        with db_mod.db_conn() as con:
            con.execute("UPDATE registrations SET amount = NULL WHERE id = ?", (rid,))
        pnl = routes_mod._fetch_financial_pnl()
        self.assertEqual(pnl["reg_paid"], 6255)
        self.assertEqual(pnl["reg_paid"], sum(s["paid_amt"] for s in pnl["slabs"]))
        with self.app.test_request_context():
            self.assertEqual(routes_mod._fetch_dashboard_payload()["revenue"], 6255)

    def test_csv_exports_neutralise_formulas(self) -> None:
        self.new_reg(name="=1+1")
        self.new_invoice(delegate_name="=1+1", sync_to_hub="0")
        for url in ("/invoices/export.csv", "/rooms.csv", "/reports.csv"):
            text = self.client.get(url).get_data(as_text=True)
            self.assertIn("'=1+1", text, url)
            self.assertNotIn(",=1+1", text, url)

    def test_live_event_is_published_after_commit(self) -> None:
        seen: list[int] = []

        def spy(event, *_a, **_k):
            if event == "registration_created":
                seen.append(self.rows("SELECT COUNT(*) AS n FROM registrations")[0]["n"])
            return 1

        with patch.object(routes_mod, "publish_event", side_effect=spy):
            self.new_reg()
        self.assertEqual(seen, [1])

    def test_admin_stays_signed_in_after_resetting_own_devices(self) -> None:
        self.app.config["TESTING"] = False
        self.client.get("/")
        self.post("/account", form_kind="team_reset_devices", uid=1)
        self.assertEqual(self.client.get("/").status_code, 200)

    def test_new_timestamps_carry_ist_offset(self) -> None:
        rid = self.new_reg()
        self.post(f"/checkin/{self.reg(rid)['qr_token']}")
        self.assertTrue(self.reg(rid)["created_at"].endswith("+05:30"))
        self.assertTrue(self.reg(rid)["checked_in_at"].endswith("+05:30"))

    def test_admin_sees_500_detail_while_pg_pool_discards_stale_conn(self) -> None:
        import queue
        import sys
        import time
        import types

        self.app.config.update(TESTING=False, PROPAGATE_EXCEPTIONS=False)
        with patch.object(routes_mod, "_fetch_dashboard_payload", side_effect=RuntimeError("db_boom_xyz")):
            res = self.client.get("/")
        self.assertEqual(res.status_code, 500)
        body = res.get_data(as_text=True)
        self.assertIn("Something went wrong", body)
        self.assertIn("RuntimeError: db_boom_xyz", body)

        # Viewer session must not see internal exception details on 500
        self.post("/account", form_kind="team_create", team_username="vcheck", team_password="vcheck@123", team_role="viewer")
        v_cli = self.app.test_client()
        l_html = v_cli.get("/login").get_data(as_text=True)
        v_csrf = re.search(r'name="_csrf"\s+value="([^"]+)"', l_html).group(1)
        v_cli.post("/login", data={"_csrf": v_csrf, "username": "vcheck", "password": "vcheck@123"})
        with patch.object(routes_mod, "_fetch_dashboard_payload", side_effect=RuntimeError("secret_trace")):
            v_res = v_cli.get("/")
        self.assertEqual(v_res.status_code, 500)
        self.assertNotIn("secret_trace", v_res.get_data(as_text=True))

        # Stale (>2s) pooled PG connection failing SELECT 1 is closed and replaced
        class _DeadConn:
            closed = False
            broken = False
            was_closed = False

            def execute(self, *_a, **_k):
                raise OSError("SSL connection closed")

            def close(self):
                self.was_closed = True

        class _FreshConn:
            closed = False
            broken = False

        dead = _DeadConn()
        fresh = _FreshConn()
        captured_kwargs = {}

        def _fake_connect(*_a, **kw):
            captured_kwargs.update(kw)
            return fresh

        fake_psycopg = types.ModuleType("psycopg")
        fake_psycopg.connect = _fake_connect
        fake_rows = types.ModuleType("psycopg.rows")
        fake_rows.dict_row = object()

        orig_pool = db_mod._PG_POOL
        orig_url = db_mod._PG_POOL_URL
        try:
            test_q: queue.LifoQueue = queue.LifoQueue(maxsize=4)
            test_q.put((dead, time.monotonic() - 3.0))
            db_mod._PG_POOL = test_q
            db_mod._PG_POOL_URL = "postgresql://demo/db"
            with patch.dict(sys.modules, {"psycopg": fake_psycopg, "psycopg.rows": fake_rows}):
                got = db_mod._acquire_pg_conn("postgresql://demo/db")
            self.assertIs(got, fresh)
            self.assertTrue(dead.was_closed)
            self.assertIn("prepare_threshold", captured_kwargs)
            self.assertIsNone(captured_kwargs["prepare_threshold"])
        finally:
            db_mod._PG_POOL = orig_pool
            db_mod._PG_POOL_URL = orig_url

    def test_cloud_postgres_url_quotes_and_idle_sync_interval(self) -> None:
        import os
        import app as app_mod

        with patch.dict(os.environ, {"DATABASE_URL": '  "postgres://u:p@host:6543/db"  '}, clear=False):
            self.assertEqual(db_mod.get_database_url(), "postgresql://u:p@host:6543/db")
            self.assertEqual(app_mod._auto_sync_interval_sec(), 900)
            with patch.dict(os.environ, {"UDAAN_AUTO_SYNC_INTERVAL_SEC": "120"}, clear=False):
                self.assertEqual(app_mod._auto_sync_interval_sec(), 120)
        with patch.dict(os.environ, {"DATABASE_URL": ""}, clear=False):
            self.assertEqual(app_mod._auto_sync_interval_sec(), 20)

    def test_supabase_session_pooler_upgrades_to_transaction_mode_with_fallback(self) -> None:
        import sys
        import types

        self.assertEqual(db_mod._PG_POOL.maxsize, 3)
        session_url = "postgresql://postgres.projref:pw@aws-1-us-east-2.pooler.supabase.com:5432/postgres?sslmode=require"
        candidates = db_mod._pg_connect_candidates(session_url)
        self.assertEqual(
            candidates,
            [
                "postgresql://postgres.projref:pw@aws-1-us-east-2.pooler.supabase.com:6543/postgres?sslmode=require",
                session_url,
            ],
        )

        tried_urls: list[str] = []
        fresh = object()

        def _fake_connect(url, **_kw):
            tried_urls.append(url)
            if ":6543/" in url:
                raise RuntimeError("6543 unreachable")
            return fresh

        fake_psycopg = types.ModuleType("psycopg")
        fake_psycopg.connect = _fake_connect
        fake_rows = types.ModuleType("psycopg.rows")
        fake_rows.dict_row = object()
        with patch.dict(sys.modules, {"psycopg": fake_psycopg, "psycopg.rows": fake_rows}):
            got = db_mod._acquire_pg_conn(session_url)
        self.assertIs(got, fresh)
        self.assertEqual(tried_urls, [candidates[0], session_url])


if __name__ == "__main__":
    unittest.main()
