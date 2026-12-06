"""
PromptSQL — Bug Fix Regression Suite: Physical Tenant Table Name Leaking in Modification Confirmation

Verifies:
1. DELETE confirmation preview displays logical table name (`orders_(2)`), never physical (`orders_(2)_usr_<id>`).
2. `explain_impact` receives ONLY logical SQL and logical table name in LLM prompt and output.
3. Server-side `PendingModification.sql_to_execute` and actual DB execution still target physical table with intact WHERE & row counts.
4. UPDATE preview & execution display logical table name without `_usr_<id>`.
5. Unbounded warnings, DDL warnings (`DROP`/`TRUNCATE`/`ALTER`), and validation errors display logical names only.
6. Different datasets & tenants (`customers_vip_usr_<other>`) resolve their own logical names while tenant isolation remains enforced.
"""

import unittest
import uuid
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
from app.services.llm_service import (
    set_mock_ai_handler,
    get_recorded_ai_payloads,
    clear_recorded_ai_payloads,
)
from app.services.table_translator import (
    resolve_logical_table_name,
    sanitize_physical_table_references,
)
from app.services.modification_validator import validate_modification_sql


def _mock_mod_llm(system_prompt: str, user_prompt: str, payload_record: dict) -> str:
    sys_low = system_prompt.lower()
    u_low = user_prompt.lower()

    # Impact explainer path
    if "database impact analyst" in sys_low:
        # Echo table name seen in prompt cleanly (mimicking real LLM behavior)
        if "customers_vip" in u_low:
            return "This statement will update matching rows in the `customers_vip` table."
        if "delete" in u_low:
            return "This statement will permanently delete matching rows from the `orders_(2)` table."
        return "This statement will modify matching rows in the `orders_(2)` table."

    # Modification SQL generator path
    if "delete" in u_low and "cancelled" in u_low:
        return "DELETE FROM `orders_(2)` WHERE `status` = 'cancelled'"
    if "delete" in u_low and "all" in u_low:
        return "DELETE FROM `orders_(2)`"
    if "update" in u_low and "orders_(2)" in u_low:
        return "UPDATE `orders_(2)` SET `status` = 'archived' WHERE `status` = 'pending'"
    if "update" in u_low and "customers_vip" in u_low:
        return "UPDATE `customers_vip` SET `tier` = 'Platinum' WHERE `city` = 'Delhi'"
    if "delete" in u_low and "customers_vip" in u_low:
        return "DELETE FROM `customers_vip` WHERE `city` = 'Mumbai'"
    return "DELETE FROM `orders_(2)` WHERE `status` = 'cancelled'"


class TestModificationTableNamePrivacy(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)
        cls.db = SessionLocal()

        u_a = uuid.uuid4().hex[:8]
        u_b = uuid.uuid4().hex[:8]
        cls.user_a = User(username=f"modpriv_a_{u_a}", password_hash=hash_password("Pass123!"))
        cls.user_b = User(username=f"modpriv_b_{u_b}", password_hash=hash_password("Pass123!"))
        cls.db.add(cls.user_a)
        cls.db.add(cls.user_b)
        cls.db.commit()
        cls.db.refresh(cls.user_a)
        cls.db.refresh(cls.user_b)

        cls.uid_a = f"usr_{cls.user_a.id}"
        cls.uid_b = f"usr_{cls.user_b.id}"

        cls.token_a = create_access_token(cls.user_a.id)
        cls.token_b = create_access_token(cls.user_b.id)
        cls.headers_a = {"Authorization": f"Bearer {cls.token_a}"}
        cls.headers_b = {"Authorization": f"Bearer {cls.token_b}"}

        # Logical `orders_(2)` -> Physical `orders_(2)_usr_<id>`
        cls.logical_a = "orders_(2)"
        cls.physical_a = f"{cls.logical_a}_{cls.uid_a}"

        # User B with different dataset & suffix: `customers_vip_usr_<id>`
        cls.logical_b = "customers_vip"
        cls.physical_b = f"{cls.logical_b}_{cls.uid_b}"

        with engine.begin() as conn:
            conn.execute(text(f"DROP TABLE IF EXISTS `{cls.physical_a}`"))
            conn.execute(text(f"""
                CREATE TABLE `{cls.physical_a}` (
                    `id` INT AUTO_INCREMENT PRIMARY KEY,
                    `order_id` VARCHAR(32),
                    `status` VARCHAR(40),
                    `total_amount` DECIMAL(12,2)
                )
            """))
            conn.execute(text(f"""
                INSERT INTO `{cls.physical_a}` (`order_id`, `status`, `total_amount`) VALUES
                ('O-1', 'cancelled', 100.00),
                ('O-2', 'cancelled', 250.00),
                ('O-3', 'completed', 500.00),
                ('O-4', 'pending', 150.00)
            """))

            conn.execute(text(f"DROP TABLE IF EXISTS `{cls.physical_b}`"))
            conn.execute(text(f"""
                CREATE TABLE `{cls.physical_b}` (
                    `id` INT AUTO_INCREMENT PRIMARY KEY,
                    `name` VARCHAR(64),
                    `city` VARCHAR(64),
                    `tier` VARCHAR(32)
                )
            """))
            conn.execute(text(f"""
                INSERT INTO `{cls.physical_b}` (`name`, `city`, `tier`) VALUES
                ('Asha', 'Delhi', 'Gold'),
                ('Vikram', 'Mumbai', 'Silver')
            """))

        set_current_table(cls.physical_a, user_id=cls.uid_a)
        set_current_table(cls.physical_b, user_id=cls.uid_b)

    @classmethod
    def tearDownClass(cls):
        set_mock_ai_handler(None)
        try:
            with engine.begin() as conn:
                conn.execute(text(f"DROP TABLE IF EXISTS `{cls.physical_a}`"))
                conn.execute(text(f"DROP TABLE IF EXISTS `{cls.physical_b}`"))
            for uid in (cls.uid_a, cls.uid_b):
                cls.db.query(PendingModification).filter(PendingModification.user_id == uid).delete(synchronize_session=False)
                cls.db.query(AuditLog).filter(AuditLog.user_id == uid).delete(synchronize_session=False)
                cls.db.query(QueryHistory).filter(QueryHistory.user_id == uid).delete(synchronize_session=False)
            cls.db.query(User).filter(User.id.in_([cls.user_a.id, cls.user_b.id])).delete(synchronize_session=False)
            cls.db.commit()
        finally:
            cls.db.close()

    def setUp(self):
        set_mock_ai_handler(_mock_mod_llm)
        clear_recorded_ai_payloads()

    def tearDown(self):
        set_mock_ai_handler(None)

    def test_01_delete_preview_and_execution_never_expose_physical_table_name(self):
        resp = self.client.post(
            "/api/modification/ask",
            json={"question": "Delete all cancelled orders"},
            headers={**self.headers_a, "X-Table-Name": self.physical_a},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()

        self.assertTrue(data["success"])
        self.assertEqual(data["intent"], "DELETE")
        self.assertEqual(data["target_dataset"], self.logical_a)
        self.assertEqual(data["estimated_rows"], 2)

        # User-facing preview fields MUST expose logical `orders_(2)` and NEVER `_usr_<id>`
        self.assertIn(self.logical_a, data["impact_explanation"])
        self.assertNotIn(self.uid_a, data["impact_explanation"])
        self.assertNotIn(self.physical_a, data["impact_explanation"])
        self.assertIn(self.logical_a, data["sql"])
        self.assertNotIn(self.uid_a, data["sql"])
        if data.get("warning"):
            self.assertNotIn(self.uid_a, data["warning"])

        # Verify LLM boundary payloads sent to explain_impact did NOT receive physical table name
        payloads = get_recorded_ai_payloads()
        impact_prompts = [p["user_prompt"] for p in payloads if "database impact analyst" in p["system_prompt"].lower()]
        self.assertTrue(impact_prompts, "Expected impact explainer LLM call")
        for p in impact_prompts:
            self.assertNotIn(self.physical_a, p)
            self.assertIn(self.logical_a, p)

        # Verify server-side PendingModification executes against the physical table with intact WHERE
        token = data["confirmation_token"]
        fresh_db = SessionLocal()
        try:
            pending = fresh_db.query(PendingModification).filter(PendingModification.token == token).first()
            self.assertIsNotNone(pending)
            self.assertEqual(pending.table_name, self.physical_a)
            self.assertIn(self.physical_a, pending.sql_to_execute)
            self.assertIn("cancelled", pending.sql_to_execute.lower())
        finally:
            fresh_db.close()

        # Execute and verify physical DB effect + logical confirmation text
        exec_res = self.client.post(
            "/api/modification/execute",
            json={"confirmation_token": token},
            headers=self.headers_a,
        )
        self.assertEqual(exec_res.status_code, 200, exec_res.text)
        exec_data = exec_res.json()
        self.assertTrue(exec_data["success"])
        self.assertEqual(exec_data["rows_affected"], 2)
        self.assertIn(self.logical_a, exec_data["message"])
        self.assertNotIn(self.uid_a, exec_data["message"])

        with engine.connect() as conn:
            remaining = conn.execute(text(f"SELECT COUNT(*) FROM `{self.physical_a}`")).scalar()
        self.assertEqual(remaining, 2)

    def test_02_update_preview_and_execution_display_logical_name(self):
        resp = self.client.post(
            "/api/modification/ask",
            json={"question": "Update pending orders in orders_(2) to archived"},
            headers={**self.headers_a, "X-Table-Name": self.physical_a},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()

        self.assertTrue(data["success"])
        self.assertEqual(data["intent"], "UPDATE")
        self.assertEqual(data["target_dataset"], self.logical_a)
        self.assertEqual(data["estimated_rows"], 1)
        self.assertIn(self.logical_a, data["impact_explanation"])
        self.assertNotIn(self.uid_a, data["impact_explanation"])
        self.assertNotIn(self.uid_a, data["sql"])

        exec_res = self.client.post(
            "/api/modification/execute",
            json={"confirmation_token": data["confirmation_token"]},
            headers=self.headers_a,
        )
        self.assertEqual(exec_res.status_code, 200, exec_res.text)
        exec_data = exec_res.json()
        self.assertEqual(exec_data["rows_affected"], 1)
        self.assertIn(self.logical_a, exec_data["message"])
        self.assertNotIn(self.uid_a, exec_data["message"])

    def test_03_ddl_warnings_and_validation_errors_hide_physical_suffix(self):
        for intent, sql_stmt in [
            ("DROP", f"DROP TABLE `{self.physical_a}`"),
            ("TRUNCATE", f"TRUNCATE TABLE `{self.physical_a}`"),
            ("ALTER", f"ALTER TABLE `{self.physical_a}` ADD COLUMN `note` TEXT"),
        ]:
            val = validate_modification_sql(
                sql_stmt,
                self.physical_a,
                intent,
                [self.physical_a],
                display_table_name=self.logical_a,
            )
            self.assertTrue(val["valid"])
            self.assertIn(self.logical_a, val["warning"])
            self.assertNotIn(self.uid_a, val["warning"])

        # Validation error for non-existent column must also display logical name only
        bad_col = validate_modification_sql(
            f"DELETE FROM `{self.physical_a}` WHERE `nonexistent_col` = 1",
            self.physical_a,
            "DELETE",
            [self.physical_a],
            display_table_name=self.logical_a,
        )
        self.assertFalse(bad_col["valid"])
        self.assertIn(self.logical_a, bad_col["error"])
        self.assertNotIn(self.uid_a, bad_col["error"])

    def test_04_other_tenant_dataset_suffix_and_isolation(self):
        # User B (`customers_vip_usr_<uid_b>`) gets logical `customers_vip`
        resp_b = self.client.post(
            "/api/modification/ask",
            json={"question": "Update tier to Platinum for customers in Delhi in customers_vip"},
            headers={**self.headers_b, "X-Table-Name": self.physical_b},
        )
        self.assertEqual(resp_b.status_code, 200, resp_b.text)
        data_b = resp_b.json()
        self.assertEqual(data_b["target_dataset"], self.logical_b)
        self.assertIn(self.logical_b, data_b["impact_explanation"])
        self.assertNotIn(self.uid_b, data_b["impact_explanation"])

        # Cross-tenant execution attempt on User B's token by User A must fail with 403
        cross_res = self.client.post(
            "/api/modification/execute",
            json={"confirmation_token": data_b["confirmation_token"]},
            headers=self.headers_a,
        )
        self.assertEqual(cross_res.status_code, 403)

    def test_05_authoritative_logical_resolution_and_sanitizer(self):
        resolved = resolve_logical_table_name(
            self.physical_a,
            authorized_tables=[self.physical_a],
            user_id=self.uid_a,
        )
        self.assertEqual(resolved, self.logical_a)

        # Foreign user suffix fails safely (strict raises TranslationSecurityError; non-strict masks to generic label)
        from app.services.table_translator import TranslationSecurityError
        with self.assertRaises(TranslationSecurityError):
            resolve_logical_table_name(
                "orders_(2)_usr_99999",
                authorized_tables=[self.physical_a],
                user_id=self.uid_a,
                strict=True,
            )

        foreign = resolve_logical_table_name(
            "orders_(2)_usr_99999",
            authorized_tables=[self.physical_a],
            user_id=self.uid_a,
            strict=False,
        )
        self.assertNotIn("99999", foreign)
        self.assertNotIn("_usr_", foreign)

        cleaned = sanitize_physical_table_references(
            f"Will delete 1,267 rows from `{self.physical_a}` table.",
            physical_table_name=self.physical_a,
            logical_table_name=self.logical_a,
        )
        self.assertEqual(cleaned, "Will delete 1,267 rows from `orders_(2)` table.")


if __name__ == "__main__":
    unittest.main(verbosity=2)
