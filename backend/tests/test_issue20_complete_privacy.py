"""
PromptSQL — Issue 20: Complete Logical/Physical Table Name Privacy Regression Suite

Covers Sections 7 A-F:
A. Query History (old stored physical SQL + new records + undo execution still physical).
B. Audit API & Storage (old & new audit logs sanitized on read; internal DB intact).
C. Modification Execute API (logical `sql`, no `undo_sql` leak, sanitized `bookkeeping_err`, physical execution unchanged).
D. Fail-safe Logical Resolution & Sanitization (authorized datasets, unmapped same-tenant, foreign physical, system tables).
E. Multi-Dataset Prompt Resolution (`orders` & `orders_(2)` coexistence, active dataset respect, explicit override, ambiguity clarification).
F. Cross-Tenant Isolation across identically named logical datasets, history, and audit APIs.
"""

import datetime
import re
import unittest
import uuid
from unittest.mock import patch
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.main import app
from app.database.connection import engine, SessionLocal
from app.models.user import User
from app.models.audit_log import AuditLog
from app.models.history import QueryHistory
from app.models.pending_modification import PendingModification
from app.services.auth_service import hash_password, create_access_token
from app.services.table_manager import set_current_table
from app.services.llm_service import set_mock_ai_handler
from app.services.bulk_record_parser import resolve_target_table_from_prompt
from app.services.table_translator import (
    TableTranslationError,
    TranslationSecurityError,
    resolve_logical_table_name,
    sanitize_physical_table_references,
)


def _mock_issue20_llm(system_prompt: str, user_prompt: str, payload_record: dict) -> str:
    sys_low = system_prompt.lower()
    if "database impact analyst" in sys_low:
        m = re.search(r"Active Table:\s*([^\n]+)", user_prompt)
        tbl = m.group(1).strip() if m else "dataset"
        return f"This statement will modify matching records in `{tbl}`."

    m = re.search(r"ACTIVE TABLE NAME\s*=+\s*`([^`]+)`", user_prompt)
    tbl = m.group(1) if m else "orders"
    m_int = re.search(r"INTENT TYPE\s*=+\s*([A-Z]+)", user_prompt)
    intent_word = m_int.group(1) if m_int else "DELETE"
    if intent_word == "UPDATE":
        return f"UPDATE `{tbl}` SET `status` = 'archived' WHERE `status` = 'pending'"
    return f"DELETE FROM `{tbl}` WHERE `status` = 'cancelled'"


class TestIssue20CompleteTableNamePrivacy(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)
        cls.db = SessionLocal()

        u1 = uuid.uuid4().hex[:8]
        u2 = uuid.uuid4().hex[:8]
        cls.user_a = User(username=f"i20_a_{u1}", password_hash=hash_password("Pass123!"))
        cls.user_b = User(username=f"i20_b_{u2}", password_hash=hash_password("Pass123!"))
        cls.db.add(cls.user_a)
        cls.db.add(cls.user_b)
        cls.db.commit()
        cls.db.refresh(cls.user_a)
        cls.db.refresh(cls.user_b)

        cls.uid_a = f"usr_{cls.user_a.id}"
        cls.uid_b = f"usr_{cls.user_b.id}"
        cls.headers_a = {"Authorization": f"Bearer {create_access_token(cls.user_a.id)}"}
        cls.headers_b = {"Authorization": f"Bearer {create_access_token(cls.user_b.id)}"}

        cls.logical_names = ["orders", "orders_(2)", "sales_data_2026", "customer_records"]
        cls.phys_a = {name: f"{name}_{cls.uid_a}" for name in cls.logical_names}
        cls.phys_b_orders2 = f"orders_(2)_{cls.uid_b}"
        cls.all_tables = list(cls.phys_a.values()) + [cls.phys_b_orders2]

        with engine.begin() as conn:
            for tbl in cls.all_tables:
                conn.execute(text(f"DROP TABLE IF EXISTS `{tbl}`"))
                conn.execute(text(f"""
                    CREATE TABLE `{tbl}` (
                        `id` INT AUTO_INCREMENT PRIMARY KEY,
                        `code` VARCHAR(32),
                        `status` VARCHAR(40),
                        `amount` DECIMAL(10,2)
                    )
                """))

            # User A datasets with distinct row counts per table
            conn.execute(text(f"INSERT INTO `{cls.phys_a['orders']}` (`code`, `status`, `amount`) VALUES ('O-1', 'cancelled', 10.00), ('O-2', 'ok', 20.00)"))
            conn.execute(text(f"INSERT INTO `{cls.phys_a['orders_(2)']}` (`code`, `status`, `amount`) VALUES ('O2-1', 'cancelled', 100.00), ('O2-2', 'cancelled', 200.00), ('O2-3', 'pending', 300.00)"))
            conn.execute(text(f"INSERT INTO `{cls.phys_a['sales_data_2026']}` (`code`, `status`, `amount`) VALUES ('S-1', 'cancelled', 50.00)"))
            conn.execute(text(f"INSERT INTO `{cls.phys_a['customer_records']}` (`code`, `status`, `amount`) VALUES ('C-1', 'cancelled', 75.00)"))

            # User B identical logical name `orders_(2)` with different data
            conn.execute(text(f"INSERT INTO `{cls.phys_b_orders2}` (`code`, `status`, `amount`) VALUES ('B-1', 'cancelled', 900.00), ('B-2', 'pending', 800.00), ('B-3', 'pending', 700.00), ('B-4', 'ok', 600.00)"))

        set_current_table(cls.phys_a["orders_(2)"], user_id=cls.uid_a)
        set_current_table(cls.phys_b_orders2, user_id=cls.uid_b)

    @classmethod
    def tearDownClass(cls):
        set_mock_ai_handler(None)
        try:
            with engine.begin() as conn:
                for tbl in cls.all_tables:
                    conn.execute(text(f"DROP TABLE IF EXISTS `{tbl}`"))
            for uid in (cls.uid_a, cls.uid_b):
                cls.db.query(PendingModification).filter(PendingModification.user_id == uid).delete(synchronize_session=False)
                cls.db.query(AuditLog).filter(AuditLog.user_id == uid).delete(synchronize_session=False)
                cls.db.query(QueryHistory).filter(QueryHistory.user_id == uid).delete(synchronize_session=False)
            cls.db.query(User).filter(User.id.in_([cls.user_a.id, cls.user_b.id])).delete(synchronize_session=False)
            cls.db.commit()
        finally:
            cls.db.close()

    def setUp(self):
        set_mock_ai_handler(_mock_issue20_llm)

    def tearDown(self):
        set_mock_ai_handler(None)

    # ------------------------------------------------------------------
    # A. History Privacy (Pre-existing legacy rows + new records + undo)
    # ------------------------------------------------------------------
    def test_01_query_history_sanitizes_old_and_new_records_and_preserves_undo(self):
        # Insert a legacy QueryHistory row containing physical table name & physical SQL
        p_tbl = self.phys_a["orders_(2)"]
        legacy_ts = datetime.datetime(2026, 1, 15, 10, 30, 0)
        db = SessionLocal()
        try:
            legacy = QueryHistory(
                user_id=self.uid_a,
                table_name=p_tbl,
                question="Legacy delete test",
                generated_sql=f"DELETE FROM `{p_tbl}` WHERE `status` = 'cancelled'",
                summary=f"Deleted rows from `{p_tbl}` successfully.",
                result_count=2,
                result_json="[]",
                timestamp=legacy_ts,
            )
            db.add(legacy)
            db.commit()
            db.refresh(legacy)
            legacy_id = legacy.id
        finally:
            db.close()

        # Fetch /api/history -> legacy record must expose ONLY logical `orders_(2)`, timestamp preserved
        hist_res = self.client.get("/api/history", headers=self.headers_a)
        self.assertEqual(hist_res.status_code, 200)
        items = hist_res.json()
        legacy_view = next((h for h in items if h["id"] == legacy_id), None)
        self.assertIsNotNone(legacy_view)
        self.assertEqual(legacy_view["table_name"], "orders_(2)")
        self.assertEqual(legacy_view["generated_sql"], "DELETE FROM `orders_(2)` WHERE `status` = 'cancelled'")
        self.assertNotIn(self.uid_a, legacy_view["generated_sql"])
        self.assertNotIn(self.uid_a, legacy_view["summary"])
        self.assertIn("2026-01-15", legacy_view["timestamp"])

        # Execute a new modification (`sales_data_2026`), verify history & undo rollback
        ask_res = self.client.post(
            "/api/modification/ask",
            json={"question": "Delete cancelled rows from sales_data_2026"},
            headers={**self.headers_a, "X-Table-Name": self.phys_a["sales_data_2026"]},
        ).json()
        self.assertTrue(ask_res["success"])
        exec_res = self.client.post(
            "/api/modification/execute",
            json={"confirmation_token": ask_res["confirmation_token"]},
            headers=self.headers_a,
        ).json()
        self.assertTrue(exec_res["success"])
        new_hist_id = exec_res["history_id"]

        hist_after = self.client.get("/api/history", headers=self.headers_a).json()
        new_view = next((h for h in hist_after if h["id"] == new_hist_id), None)
        self.assertIsNotNone(new_view)
        self.assertEqual(new_view["table_name"], "sales_data_2026")
        self.assertEqual(new_view["generated_sql"], "DELETE FROM `sales_data_2026` WHERE `status` = 'cancelled'")
        self.assertNotIn(self.uid_a, new_view["generated_sql"])

        # Verify internal undo still restores physical MySQL table accurately
        undo_res = self.client.post(f"/api/history/{new_hist_id}/undo", headers=self.headers_a)
        self.assertEqual(undo_res.status_code, 200, undo_res.text)
        with engine.connect() as conn:
            restored_cnt = conn.execute(text(f"SELECT COUNT(*) FROM `{self.phys_a['sales_data_2026']}`")).scalar()
        self.assertEqual(restored_cnt, 1)

    # ------------------------------------------------------------------
    # B. Audit API Privacy (Old rows sanitized in API; DB stays intact)
    # ------------------------------------------------------------------
    def test_02_audit_api_sanitizes_legacy_logs_while_preserving_internal_db(self):
        p_tbl = self.phys_a["customer_records"]
        db = SessionLocal()
        try:
            old_audit = AuditLog(
                user_id=self.uid_a,
                operation="DELETE",
                table_name=p_tbl,
                generated_sql=f"DELETE FROM `{p_tbl}` WHERE `status` = 'cancelled'",
                rows_affected=1,
                status="FAILURE",
                error_message=f"Simulated lock wait timeout on table `{p_tbl}`",
            )
            db.add(old_audit)
            db.commit()
            db.refresh(old_audit)
            audit_id = old_audit.id
        finally:
            db.close()

        res = self.client.get("/api/audit", headers=self.headers_a)
        self.assertEqual(res.status_code, 200)
        logs = res.json()
        target = next((l for l in logs if l["id"] == audit_id), None)
        self.assertIsNotNone(target)
        self.assertEqual(target["table_name"], "customer_records")
        self.assertEqual(target["generated_sql"], "DELETE FROM `customer_records` WHERE `status` = 'cancelled'")
        self.assertIn("`customer_records`", target["error_message"])
        self.assertNotIn(self.uid_a, target["table_name"])
        self.assertNotIn(self.uid_a, target["generated_sql"])
        self.assertNotIn(self.uid_a, target["error_message"])

        # Verify internal DB record remains intact (not mutated to logical name)
        db2 = SessionLocal()
        try:
            raw_row = db2.query(AuditLog).filter(AuditLog.id == audit_id).first()
            self.assertEqual(raw_row.table_name, p_tbl)
            self.assertIn(p_tbl, raw_row.generated_sql)
            self.assertIn(p_tbl, raw_row.error_message)
        finally:
            db2.close()

    # ------------------------------------------------------------------
    # C. Execute API Privacy (`sql`, no `undo_sql`, sanitized `bookkeeping_err`)
    # ------------------------------------------------------------------
    def test_03_execute_api_returns_logical_sql_and_sanitized_bookkeeping_err(self):
        p_orders2 = self.phys_a["orders_(2)"]
        ask_res = self.client.post(
            "/api/modification/ask",
            json={"question": "Update pending rows to archived"},
            headers={**self.headers_a, "X-Table-Name": p_orders2},
        ).json()
        self.assertTrue(ask_res["success"])
        token = ask_res["confirmation_token"]

        # Simulate a bookkeeping error referencing the physical table name while SQL execution succeeds
        with patch("app.routes.modification.sanitize_for_json", side_effect=RuntimeError(f"History serialization error on `{p_orders2}`")):
            exec_res = self.client.post(
                "/api/modification/execute",
                json={"confirmation_token": token},
                headers=self.headers_a,
            )

        self.assertEqual(exec_res.status_code, 200, exec_res.text)
        body = exec_res.json()
        self.assertTrue(body["success"])
        self.assertEqual(body["bookkeeping_status"], "BOOKKEEPING_FAILED")
        self.assertEqual(body["sql"], "UPDATE `orders_(2)` SET `status` = 'archived' WHERE `status` = 'pending'")
        self.assertEqual(body["target_dataset"], "orders_(2)")
        self.assertNotIn("undo_sql", body)
        self.assertNotIn(self.uid_a, body["sql"])
        self.assertNotIn(self.uid_a, body["message"])
        self.assertIn("`orders_(2)`", body["warning"])
        self.assertNotIn(self.uid_a, body["warning"])

        # Verify actual MySQL physical table WAS updated
        with engine.connect() as conn:
            archived = conn.execute(text(f"SELECT COUNT(*) FROM `{p_orders2}` WHERE `status` = 'archived'")).scalar()
        self.assertEqual(archived, 1)

    # ------------------------------------------------------------------
    # D. Fail-Safe Resolution & Sanitizer Guarantees
    # ------------------------------------------------------------------
    def test_04_resolution_fails_safely_for_unmapped_foreign_and_system_tables(self):
        auth_a = list(self.phys_a.values())

        # All 4 valid datasets resolve dynamically
        for logical, physical in self.phys_a.items():
            self.assertEqual(
                resolve_logical_table_name(physical, authorized_tables=auth_a, user_id=self.uid_a, strict=True),
                logical,
            )

        # Unmapped same-tenant table (not in authorized_tables) must NOT strip suffix blindly
        with self.assertRaises(TableTranslationError):
            resolve_logical_table_name(f"ghost_tbl_{self.uid_a}", authorized_tables=auth_a, user_id=self.uid_a, strict=True)
        self.assertEqual(
            resolve_logical_table_name(f"ghost_tbl_{self.uid_a}", authorized_tables=auth_a, user_id=self.uid_a, strict=False),
            "Unavailable Dataset",
        )

        # Foreign physical table must fail closed
        with self.assertRaises(TranslationSecurityError):
            resolve_logical_table_name(self.phys_b_orders2, authorized_tables=auth_a, user_id=self.uid_a, strict=True)
        foreign_safe = resolve_logical_table_name(self.phys_b_orders2, authorized_tables=auth_a, user_id=self.uid_a, strict=False)
        self.assertNotIn(self.uid_b, foreign_safe)

        # System table must not be exposed as user dataset
        with self.assertRaises(TranslationSecurityError):
            resolve_logical_table_name("users", authorized_tables=auth_a, user_id=self.uid_a, strict=True)
        self.assertEqual(
            resolve_logical_table_name("users", authorized_tables=auth_a, user_id=self.uid_a, strict=False),
            "[internal_table]",
        )

        # Sanitizer replaces authorized physical names -> logical, masks unknown `_usr_` names, preserves logical names
        msg = f"Check `{self.phys_a['orders_(2)']}` and `{self.phys_b_orders2}` and `user_records` and `orders`."
        cleaned = sanitize_physical_table_references(msg, authorized_tables=auth_a, user_id=self.uid_a)
        self.assertIn("`orders_(2)`", cleaned)
        self.assertNotIn(self.uid_a, cleaned)
        self.assertNotIn(self.uid_b, cleaned)
        self.assertIn("[dataset]", cleaned)
        self.assertIn("`user_records`", cleaned)
        self.assertIn("`orders`", cleaned)

    # ------------------------------------------------------------------
    # E. Multi-Dataset Prompt Resolution (`orders` vs `orders_(2)`)
    # ------------------------------------------------------------------
    def test_05_multi_dataset_resolution_active_override_and_ambiguity(self):
        auth_a = list(self.phys_a.values())
        active_orders2 = self.phys_a["orders_(2)"]
        orders_phys = self.phys_a["orders"]

        # 1. Generic noun "orders" respects active `orders_(2)` instead of hijacking `orders`
        tbl1, err1, _ = resolve_target_table_from_prompt(
            "Delete cancelled orders",
            self.uid_a,
            auth_a,
            current_active_table=active_orders2,
        )
        self.assertIsNone(err1)
        self.assertEqual(tbl1, active_orders2)

        # 2. Explicit targeting clause ("from orders") overrides active `orders_(2)` cleanly
        tbl2, err2, _ = resolve_target_table_from_prompt(
            "Delete cancelled rows from orders",
            self.uid_a,
            auth_a,
            current_active_table=active_orders2,
        )
        self.assertIsNone(err2)
        self.assertEqual(tbl2, orders_phys)

        # 3. Ambiguous prompt without active dataset between `orders` and `orders_(2)` asks clarification
        tbl3, err3, opts3 = resolve_target_table_from_prompt(
            "Delete cancelled orders",
            self.uid_a,
            auth_a,
            current_active_table=None,
        )
        self.assertIsNone(tbl3)
        self.assertEqual(err3, "ambiguous")
        self.assertIn("orders", opts3)
        self.assertIn("orders_(2)", opts3)

        # 4. E2E API verification: `orders_(2)` active + "Delete cancelled orders" deletes ONLY `orders_(2)`
        ask_a = self.client.post(
            "/api/modification/ask",
            json={"question": "Delete cancelled orders"},
            headers={**self.headers_a, "X-Table-Name": active_orders2},
        ).json()
        self.assertTrue(ask_a["success"])
        self.assertEqual(ask_a["target_dataset"], "orders_(2)")
        self.assertEqual(ask_a["estimated_rows"], 2)

    # ------------------------------------------------------------------
    # F. Cross-Tenant Isolation Across History, Audit, and Modifications
    # ------------------------------------------------------------------
    def test_06_cross_tenant_identical_logical_name_isolation(self):
        # User B creates preview & executes DELETE on User B's `orders_(2)`
        b_ask = self.client.post(
            "/api/modification/ask",
            json={"question": "Delete cancelled orders"},
            headers={**self.headers_b, "X-Table-Name": self.phys_b_orders2},
        ).json()
        self.assertEqual(b_ask["target_dataset"], "orders_(2)")
        self.assertEqual(b_ask["estimated_rows"], 1)

        # User A cannot execute User B's confirmation token
        cross_exec = self.client.post(
            "/api/modification/execute",
            json={"confirmation_token": b_ask["confirmation_token"]},
            headers=self.headers_a,
        )
        self.assertEqual(cross_exec.status_code, 403)

        # User B executes legitimately; User A's `orders_(2)` cancelled rows remain untouched
        b_exec = self.client.post(
            "/api/modification/execute",
            json={"confirmation_token": b_ask["confirmation_token"]},
            headers=self.headers_b,
        ).json()
        self.assertTrue(b_exec["success"])
        self.assertEqual(b_exec["rows_affected"], 1)
        self.assertEqual(b_exec["sql"], "DELETE FROM `orders_(2)` WHERE `status` = 'cancelled'")
        self.assertNotIn(self.uid_b, str(b_exec))

        with engine.connect() as conn:
            a_cancelled = conn.execute(text(f"SELECT COUNT(*) FROM `{self.phys_a['orders_(2)']}` WHERE `status` = 'cancelled'")).scalar()
            b_cancelled = conn.execute(text(f"SELECT COUNT(*) FROM `{self.phys_b_orders2}` WHERE `status` = 'cancelled'")).scalar()
        self.assertEqual(a_cancelled, 2)
        self.assertEqual(b_cancelled, 0)

        # User A's history and audit endpoints never return User B's records or identifiers
        a_hist = self.client.get("/api/history", headers=self.headers_a).json()
        a_audit = self.client.get("/api/audit", headers=self.headers_a).json()
        self.assertTrue(all(r["user_id"] == self.uid_a for r in a_hist))
        self.assertTrue(all(r["user_id"] == self.uid_a for r in a_audit))
        self.assertNotIn(self.uid_b, str(a_hist))
        self.assertNotIn(self.uid_b, str(a_audit))


if __name__ == "__main__":
    unittest.main(verbosity=2)
