"""
PromptSQL — Issue 19.2: Independent Question Detection & Context Leakage Prevention Tests

Regression tests covering all 10 scenarios required by Issue 19.2:
1. Order count analysis (`Count orders grouped by order_id`) followed by
   "Which product has the highest average quantity per order?"
2. Revenue analysis followed by order-status analysis ("What is the total revenue?" -> "Count orders by status.")
3. Monthly revenue followed by product revenue ("Show revenue by month." -> "Show revenue by product.")
4. Average salary followed by employee count ("What is the average salary?" -> "What is the employee count?")
5. Independent questions using similar vocabulary
6. Genuine follow-ups preserving metrics ("What is the total revenue?" -> "Show it month-wise." -> "Which month had the highest revenue?")
7. Follow-ups changing dimensions ("What is the total revenue?" -> "Show the same for each product.")
8. Follow-ups adding filters ("Show it month-wise." -> "Show only completed orders.")
9. Independent question after multiple sequential follow-ups
10. Switching datasets and conversations + dev-only debug logging privacy/non-exposure
"""

import logging
import unittest
import uuid
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.main import app
from app.database.connection import engine, SessionLocal
from app.models.user import User
from app.models.conversation_context import ConversationContext
from app.models.history import QueryHistory
from app.services.auth_service import hash_password, create_access_token
from app.services.table_manager import set_current_table
from app.services.llm_service import (
    set_mock_ai_handler,
    get_recorded_ai_payloads,
    clear_recorded_ai_payloads,
)
from app.services.privacy_service import scan_and_save_dataset_privacy
from app.services.conversation_context_service import (
    ensure_conversation_context_table,
    get_conversation_context,
    clear_conversation_context,
    resolve_conversational_request,
)


def _mock_issue19_2_llm(system_prompt: str, user_prompt: str, payload_record: dict) -> str:
    """
    Deterministic mock AI provider that verifies whether CONVERSATIONAL ANALYTICAL CONTEXT
    was injected or withheld cleanly and returns valid SQL matching the schema.
    """
    sys_low = system_prompt.lower()
    if "summarize sql query results" in sys_low:
        return "Summary generated cleanly."

    q_part = user_prompt.split("=========================\nQUESTION\n=========================\n")[-1]
    q_low = q_part.lower()

    has_ctx = "CONVERSATIONAL ANALYTICAL CONTEXT" in user_prompt
    ctx_block = ""
    if has_ctx:
        after_hdr = user_prompt.split("CONVERSATIONAL ANALYTICAL CONTEXT", 1)[1]
        parts = after_hdr.split("=========================")
        if len(parts) >= 2:
            ctx_block = parts[1].lower()

    is_hr = "hr_records" in user_prompt.lower()
    is_orders = "orders_v2" in user_prompt.lower()

    if is_orders:
        # Scenario 1 & 5: Independent product highest average quantity per order
        if "highest average quantity per order" in q_low:
            assert not has_ctx, f"Expected ZERO prior context for independent question, got: {ctx_block}"
            return (
                "SELECT `product_name`, AVG(`quantity`) AS avg_quantity_per_order "
                "FROM `orders_v2` GROUP BY `product_name` "
                "ORDER BY avg_quantity_per_order DESC LIMIT 1"
            )

        # Scenario 1 Turn 1: Count orders grouped by order_id
        if "count orders" in q_low and "order_id" in q_low:
            return (
                "SELECT `order_id`, COUNT(*) AS order_count "
                "FROM `orders_v2` GROUP BY `order_id` ORDER BY order_count DESC"
            )

        # Scenario 2 Turn 2: Count orders by status (independent)
        if "count orders by status" in q_low:
            assert not has_ctx, f"Independent order-status query should not receive prior revenue context: {ctx_block}"
            return (
                "SELECT `status`, COUNT(*) AS order_count "
                "FROM `orders_v2` GROUP BY `status` ORDER BY order_count DESC"
            )

        # Scenario 3 Turn 1: Show revenue by month
        if "show revenue by month" in q_low and not has_ctx:
            return (
                "SELECT DATE_FORMAT(`order_date`, '%Y-%m') AS month, SUM(`total_amount`) AS total_revenue "
                "FROM `orders_v2` GROUP BY DATE_FORMAT(`order_date`, '%Y-%m') ORDER BY month ASC"
            )

        # Scenario 3 Turn 2: Show revenue by product (independent - NO month leakage)
        if "revenue by product" in q_low:
            assert not has_ctx, f"Independent 'Show revenue by product' leaked context: {ctx_block}"
            return (
                "SELECT `product_name`, SUM(`total_amount`) AS total_revenue "
                "FROM `orders_v2` GROUP BY `product_name` ORDER BY total_revenue DESC"
            )

        # Scenario 5b: Average order discount by category (independent)
        if "average order discount by category" in q_low:
            assert not has_ctx, f"Independent discount query leaked context: {ctx_block}"
            return (
                "SELECT `category`, AVG(`discount_pct`) AS avg_discount "
                "FROM `orders_v2` GROUP BY `category` ORDER BY avg_discount DESC"
            )

        # Scenario 9 Turn 5: Average unit_price by category (independent after multiple follow-ups)
        if "average unit_price by category" in q_low or "average unit price by category" in q_low:
            assert not has_ctx, f"Independent query after multi-turn follow-up leaked context: {ctx_block}"
            return (
                "SELECT `category`, AVG(`unit_price`) AS avg_unit_price "
                "FROM `orders_v2` GROUP BY `category` ORDER BY avg_unit_price DESC"
            )

        # Follow-up: Top N after filters / month-wise
        if "top 2" in q_low or "top two" in q_low:
            assert has_ctx, "Follow-up top N must receive conversational context"
            where_sql = " WHERE `status` = 'Completed'" if "completed" in ctx_block else ""
            if "date_format" in ctx_block:
                return (
                    f"SELECT DATE_FORMAT(`order_date`, '%Y-%m') AS month, SUM(`total_amount`) AS total_revenue "
                    f"FROM `orders_v2`{where_sql} GROUP BY DATE_FORMAT(`order_date`, '%Y-%m') "
                    f"ORDER BY total_revenue DESC LIMIT 2"
                )
            return (
                f"SELECT `product_name`, SUM(`total_amount`) AS total_revenue "
                f"FROM `orders_v2`{where_sql} GROUP BY `product_name` ORDER BY total_revenue DESC LIMIT 2"
            )

        # Scenario 8: "Show only completed orders" (follow-up filter preserving metric & grouping)
        if "completed" in q_low and has_ctx:
            assert "total_amount" in ctx_block or "revenue" in ctx_block, "Filter follow-up must keep revenue metric"
            return (
                "SELECT DATE_FORMAT(`order_date`, '%Y-%m') AS month, SUM(`total_amount`) AS total_revenue "
                "FROM `orders_v2` WHERE `status` = 'Completed' "
                "GROUP BY DATE_FORMAT(`order_date`, '%Y-%m') ORDER BY month ASC"
            )

        # Scenario 6 Turn 3: "Which month had the highest revenue?"
        if "which month had the highest revenue" in q_low:
            assert has_ctx, "Temporal extremum follow-up must preserve context"
            return (
                "SELECT DATE_FORMAT(`order_date`, '%Y-%m') AS month, SUM(`total_amount`) AS total_revenue "
                "FROM `orders_v2` GROUP BY DATE_FORMAT(`order_date`, '%Y-%m') "
                "ORDER BY total_revenue DESC LIMIT 1"
            )

        # Scenario 6 Turn 2: "Show it month-wise."
        if "month-wise" in q_low or "month wise" in q_low:
            assert has_ctx and ("total_amount" in ctx_block or "revenue" in ctx_block)
            return (
                "SELECT DATE_FORMAT(`order_date`, '%Y-%m') AS month, SUM(`total_amount`) AS total_revenue "
                "FROM `orders_v2` GROUP BY DATE_FORMAT(`order_date`, '%Y-%m') ORDER BY month ASC"
            )

        # Scenario 7 Turn 2: "Show the same for each product."
        if "for each product" in q_low:
            assert has_ctx and ("total_amount" in ctx_block or "revenue" in ctx_block)
            return (
                "SELECT `product_name`, SUM(`total_amount`) AS total_revenue "
                "FROM `orders_v2` GROUP BY `product_name` ORDER BY total_revenue DESC"
            )

        # Default total revenue
        if "revenue" in q_low or "total_amount" in q_low:
            return "SELECT SUM(`total_amount`) AS total_revenue FROM `orders_v2`"

    if is_hr:
        if "employee count" in q_low or "how many employees" in q_low:
            assert not has_ctx, f"Employee count is independent and must not inherit salary AVG: {ctx_block}"
            return "SELECT COUNT(*) AS employee_count FROM `hr_records`"
        if "average salary" in q_low:
            return "SELECT AVG(`salary`) AS avg_salary FROM `hr_records`"

    return "SELECT COUNT(*) AS cnt FROM `orders_v2`"


class TestIssue19_2IndependentClassification(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ensure_conversation_context_table()
        cls.client = TestClient(app)
        cls.db = SessionLocal()

        unique = uuid.uuid4().hex[:8]
        cls.user = User(
            username=f"issue19_2_{unique}",
            password_hash=hash_password("TestPass123!"),
        )
        cls.db.add(cls.user)
        cls.db.commit()
        cls.db.refresh(cls.user)

        cls.uid = f"usr_{cls.user.id}"
        cls.token = create_access_token(cls.user.id)
        cls.headers = {"Authorization": f"Bearer {cls.token}"}

        cls.orders_tbl = f"orders_v2_{cls.uid}"
        cls.hr_tbl = f"hr_records_{cls.uid}"

        with engine.begin() as conn:
            conn.execute(text(f"DROP TABLE IF EXISTS `{cls.orders_tbl}`"))
            conn.execute(text(f"""
                CREATE TABLE `{cls.orders_tbl}` (
                    `id` INT AUTO_INCREMENT PRIMARY KEY,
                    `order_id` VARCHAR(32),
                    `customer_id` VARCHAR(32),
                    `product_name` VARCHAR(100),
                    `category` VARCHAR(100),
                    `quantity` INT,
                    `unit_price` DECIMAL(12,2),
                    `discount_pct` DECIMAL(5,2),
                    `total_amount` DECIMAL(12,2),
                    `order_date` DATE,
                    `status` VARCHAR(40),
                    `customer_email` VARCHAR(120)
                )
            """))
            conn.execute(text(f"""
                INSERT INTO `{cls.orders_tbl}`
                    (`order_id`, `customer_id`, `product_name`, `category`, `quantity`, `unit_price`, `discount_pct`, `total_amount`, `order_date`, `status`, `customer_email`)
                VALUES
                    ('ORD-101', 'CUST-1', 'Laptop Pro', 'Electronics', 2, 1000.00, 5.00, 1900.00, '2025-01-10', 'Completed', 'alice@example.invalid'),
                    ('ORD-102', 'CUST-2', 'Desk Chair', 'Furniture', 4, 250.00, 10.00, 900.00, '2025-01-20', 'Completed', 'bob@example.invalid'),
                    ('ORD-103', 'CUST-3', 'Monitor 27', 'Electronics', 3, 400.00, 0.00, 1200.00, '2025-02-05', 'Pending', 'carol@example.invalid'),
                    ('ORD-104', 'CUST-1', 'Desk Chair', 'Furniture', 6, 250.00, 5.00, 1425.00, '2025-02-18', 'Completed', 'alice@example.invalid'),
                    ('ORD-105', 'CUST-4', 'USB Hub', 'Accessories', 1, 50.00, 0.00, 50.00, '2025-03-02', 'Cancelled', 'dave@example.invalid')
            """))

            conn.execute(text(f"DROP TABLE IF EXISTS `{cls.hr_tbl}`"))
            conn.execute(text(f"""
                CREATE TABLE `{cls.hr_tbl}` (
                    `id` INT AUTO_INCREMENT PRIMARY KEY,
                    `emp_name` VARCHAR(100),
                    `department` VARCHAR(100),
                    `salary` DECIMAL(12,2)
                )
            """))
            conn.execute(text(f"""
                INSERT INTO `{cls.hr_tbl}` (`emp_name`, `department`, `salary`) VALUES
                ('Alice', 'Engineering', 120000.00),
                ('Bob', 'Sales', 80000.00),
                ('Carol', 'Marketing', 95000.00)
            """))

        scan_and_save_dataset_privacy(cls.uid, cls.orders_tbl)
        scan_and_save_dataset_privacy(cls.uid, cls.hr_tbl)
        set_current_table(cls.orders_tbl, user_id=cls.uid)

    @classmethod
    def tearDownClass(cls):
        set_mock_ai_handler(None)
        try:
            clear_conversation_context(cls.uid)
        except Exception:
            pass
        try:
            cls.db.query(QueryHistory).filter(QueryHistory.user_id == cls.uid).delete(synchronize_session=False)
            cls.db.query(User).filter(User.id == cls.user.id).delete(synchronize_session=False)
            cls.db.commit()
        except Exception:
            cls.db.rollback()
        finally:
            cls.db.close()

        try:
            with engine.begin() as conn:
                conn.execute(text(f"DROP TABLE IF EXISTS `{cls.orders_tbl}`"))
                conn.execute(text(f"DROP TABLE IF EXISTS `{cls.hr_tbl}`"))
        except Exception:
            pass

    def setUp(self):
        set_mock_ai_handler(_mock_issue19_2_llm)
        clear_recorded_ai_payloads()

    def _ask(self, question: str, cid: str, table: str = None):
        headers = dict(self.headers)
        if table:
            headers["X-Table-Name"] = table
        resp = self.client.post(
            "/ask",
            json={"question": question, "conversation_id": cid},
            headers=headers,
        )
        self.assertEqual(resp.status_code, 200, f"Ask failed ({resp.status_code}): {resp.text}")
        return resp.json()

    # ------------------------------------------------------------------
    # Test 1: Exact Issue 19.2 Reproduction
    # ------------------------------------------------------------------
    def test_01_order_count_then_product_highest_avg_quantity_is_independent(self):
        cid = f"conv_{uuid.uuid4().hex[:8]}"
        clear_conversation_context(self.uid, cid)

        r1 = self._ask("Count orders grouped by order_id", cid, self.orders_tbl)
        self.assertIn("COUNT(", r1["generated_sql"].upper())
        self.assertIn("order_id", r1["generated_sql"].lower())

        # Direct resolution check before Turn 2 execution
        res = resolve_conversational_request(
            user_id=self.uid,
            conversation_id=cid,
            sanitized_question="Which product has the highest average quantity per order?",
            active_table=self.orders_tbl,
        )
        self.assertEqual(res.classification, "INDEPENDENT")
        self.assertFalse(res.is_followup)
        self.assertEqual(res.context_summary_for_prompt, "")

        # End-to-end Turn 2 check
        r2 = self._ask("Which product has the highest average quantity per order?", cid, self.orders_tbl)
        sql2_low = r2["generated_sql"].lower()
        self.assertFalse(r2.get("is_followup"))
        self.assertIn("product_name", sql2_low)
        self.assertIn("avg(`quantity`)", sql2_low)
        self.assertIn("group by `product_name`", sql2_low)
        self.assertIn("limit 1", sql2_low)
        self.assertNotIn("order_id", sql2_low)
        self.assertNotIn("count(", sql2_low)
        self.assertEqual(r2["result"][0]["product_name"], "Desk Chair")

    # ------------------------------------------------------------------
    # Test 2: Revenue analysis followed by order-status analysis
    # ------------------------------------------------------------------
    def test_02_revenue_then_order_status_count_is_independent(self):
        cid = f"conv_{uuid.uuid4().hex[:8]}"
        self._ask("What is the total revenue?", cid, self.orders_tbl)

        res = resolve_conversational_request(
            user_id=self.uid,
            conversation_id=cid,
            sanitized_question="Count orders by status.",
            active_table=self.orders_tbl,
        )
        self.assertEqual(res.classification, "INDEPENDENT")
        self.assertFalse(res.is_followup)

        r2 = self._ask("Count orders by status.", cid, self.orders_tbl)
        self.assertFalse(r2.get("is_followup"))
        self.assertIn("status", r2["generated_sql"].lower())
        self.assertIn("count(", r2["generated_sql"].lower())
        self.assertNotIn("total_amount", r2["generated_sql"].lower())

    # ------------------------------------------------------------------
    # Test 3: Monthly revenue followed by product revenue
    # ------------------------------------------------------------------
    def test_03_monthly_revenue_then_product_revenue_has_no_month_leakage(self):
        cid = f"conv_{uuid.uuid4().hex[:8]}"
        self._ask("Show revenue by month.", cid, self.orders_tbl)

        res = resolve_conversational_request(
            user_id=self.uid,
            conversation_id=cid,
            sanitized_question="Show revenue by product.",
            active_table=self.orders_tbl,
        )
        self.assertEqual(res.classification, "INDEPENDENT")
        self.assertFalse(res.is_followup)

        r2 = self._ask("Show revenue by product.", cid, self.orders_tbl)
        self.assertFalse(r2.get("is_followup"))
        self.assertIn("product_name", r2["generated_sql"].lower())
        self.assertNotIn("date_format", r2["generated_sql"].lower())
        self.assertNotIn("order_date", r2["generated_sql"].lower())

    # ------------------------------------------------------------------
    # Test 4: Average salary followed by employee count
    # ------------------------------------------------------------------
    def test_04_average_salary_then_employee_count_is_independent(self):
        cid = f"conv_{uuid.uuid4().hex[:8]}"
        self._ask("What is the average salary?", cid, self.hr_tbl)

        res_count = resolve_conversational_request(
            user_id=self.uid,
            conversation_id=cid,
            sanitized_question="What is the employee count?",
            active_table=self.hr_tbl,
        )
        self.assertEqual(res_count.classification, "INDEPENDENT")
        self.assertFalse(res_count.is_followup)

        res_how_many = resolve_conversational_request(
            user_id=self.uid,
            conversation_id=cid,
            sanitized_question="How many employees are there?",
            active_table=self.hr_tbl,
        )
        self.assertEqual(res_how_many.classification, "INDEPENDENT")
        self.assertFalse(res_how_many.is_followup)

        r2 = self._ask("What is the employee count?", cid, self.hr_tbl)
        self.assertIn("count(", r2["generated_sql"].lower())
        self.assertNotIn("avg(", r2["generated_sql"].lower())
        self.assertNotIn("salary", r2["generated_sql"].lower())

    # ------------------------------------------------------------------
    # Test 5: Independent questions using similar vocabulary ("order", etc.)
    # ------------------------------------------------------------------
    def test_05_independent_questions_with_similar_vocabulary(self):
        cid = f"conv_{uuid.uuid4().hex[:8]}"
        self._ask("Count orders grouped by order_id", cid, self.orders_tbl)

        res1 = resolve_conversational_request(
            user_id=self.uid,
            conversation_id=cid,
            sanitized_question="What is the average order discount by category?",
            active_table=self.orders_tbl,
        )
        self.assertEqual(res1.classification, "INDEPENDENT")
        self.assertFalse(res1.is_followup)

        r2 = self._ask("What is the average order discount by category?", cid, self.orders_tbl)
        self.assertIn("avg(`discount_pct`)", r2["generated_sql"].lower())
        self.assertIn("category", r2["generated_sql"].lower())
        self.assertNotIn("order_id", r2["generated_sql"].lower())
        self.assertNotIn("count(", r2["generated_sql"].lower())

    # ------------------------------------------------------------------
    # Test 6: Genuine follow-ups preserving metrics
    # ------------------------------------------------------------------
    def test_06_genuine_followups_preserve_metric_and_temporal_context(self):
        cid = f"conv_{uuid.uuid4().hex[:8]}"
        self._ask("What is the total revenue?", cid, self.orders_tbl)

        res2 = resolve_conversational_request(
            user_id=self.uid,
            conversation_id=cid,
            sanitized_question="Show it month-wise.",
            active_table=self.orders_tbl,
        )
        self.assertEqual(res2.classification, "FOLLOW_UP")
        self.assertTrue(res2.is_followup)
        self.assertIn("total_amount", " ".join(res2.preserved_fields.get("metrics", [])).lower())

        r2 = self._ask("Show it month-wise.", cid, self.orders_tbl)
        self.assertTrue(r2.get("is_followup"))
        self.assertIn("order_date", r2["generated_sql"].lower())
        self.assertIn("sum(`total_amount`)", r2["generated_sql"].lower())

        res3 = resolve_conversational_request(
            user_id=self.uid,
            conversation_id=cid,
            sanitized_question="Which month had the highest revenue?",
            active_table=self.orders_tbl,
        )
        self.assertEqual(res3.classification, "FOLLOW_UP")
        self.assertTrue(res3.is_followup)

        r3 = self._ask("Which month had the highest revenue?", cid, self.orders_tbl)
        self.assertTrue(r3.get("is_followup"))
        self.assertIn("limit 1", r3["generated_sql"].lower())
        self.assertIn("order_date", r3["generated_sql"].lower())
        self.assertIn("sum(`total_amount`)", r3["generated_sql"].lower())

    # ------------------------------------------------------------------
    # Test 7: Follow-ups changing dimensions
    # ------------------------------------------------------------------
    def test_07_followup_dimension_change_preserves_metric(self):
        cid = f"conv_{uuid.uuid4().hex[:8]}"
        self._ask("What is the total revenue?", cid, self.orders_tbl)

        res = resolve_conversational_request(
            user_id=self.uid,
            conversation_id=cid,
            sanitized_question="Show the same for each product.",
            active_table=self.orders_tbl,
        )
        self.assertEqual(res.classification, "FOLLOW_UP")
        self.assertTrue(res.is_followup)

        r2 = self._ask("Show the same for each product.", cid, self.orders_tbl)
        self.assertTrue(r2.get("is_followup"))
        self.assertIn("product_name", r2["generated_sql"].lower())
        self.assertIn("sum(`total_amount`)", r2["generated_sql"].lower())

    # ------------------------------------------------------------------
    # Test 8: Follow-ups adding filters ("Show only completed orders.")
    # ------------------------------------------------------------------
    def test_08_followup_filter_completed_orders_preserves_metric_and_dim(self):
        cid = f"conv_{uuid.uuid4().hex[:8]}"
        self._ask("What is the total revenue?", cid, self.orders_tbl)
        self._ask("Show it month-wise.", cid, self.orders_tbl)

        res = resolve_conversational_request(
            user_id=self.uid,
            conversation_id=cid,
            sanitized_question="Show only completed orders.",
            active_table=self.orders_tbl,
        )
        self.assertEqual(res.classification, "FOLLOW_UP")
        self.assertTrue(res.is_followup)
        filters = res.preserved_fields.get("filters", [])
        self.assertTrue(
            any("completed" in f.get("sql", "").lower() and "status" in f.get("column", "") for f in filters),
            f"Expected status='Completed' filter in preserved_fields, got: {filters}",
        )

        r3 = self._ask("Show only completed orders.", cid, self.orders_tbl)
        self.assertTrue(r3.get("is_followup"))
        self.assertIn("completed", r3["generated_sql"].lower())
        self.assertIn("sum(`total_amount`)", r3["generated_sql"].lower())
        self.assertIn("order_date", r3["generated_sql"].lower())

    # ------------------------------------------------------------------
    # Test 9: Independent question after multiple sequential follow-ups
    # ------------------------------------------------------------------
    def test_09_independent_question_after_multi_turn_followups_no_leakage(self):
        cid = f"conv_{uuid.uuid4().hex[:8]}"
        self._ask("What is the total revenue?", cid, self.orders_tbl)
        self._ask("Show it month-wise.", cid, self.orders_tbl)
        self._ask("Show only completed orders.", cid, self.orders_tbl)
        r4 = self._ask("Show only the top 2.", cid, self.orders_tbl)
        self.assertTrue(r4.get("is_followup"))
        self.assertIn("limit 2", r4["generated_sql"].lower())

        # Now ask a completely new independent question
        res5 = resolve_conversational_request(
            user_id=self.uid,
            conversation_id=cid,
            sanitized_question="What is the average unit_price by category?",
            active_table=self.orders_tbl,
        )
        self.assertEqual(res5.classification, "INDEPENDENT")
        self.assertFalse(res5.is_followup)
        self.assertEqual(res5.context_summary_for_prompt, "")

        r5 = self._ask("What is the average unit_price by category?", cid, self.orders_tbl)
        self.assertFalse(r5.get("is_followup"))
        sql5_low = r5["generated_sql"].lower()
        self.assertIn("avg(`unit_price`)", sql5_low)
        self.assertIn("category", sql5_low)
        self.assertNotIn("sum(", sql5_low)
        self.assertNotIn("order_date", sql5_low)
        self.assertNotIn("completed", sql5_low)
        self.assertNotIn("limit 2", sql5_low)

    # ------------------------------------------------------------------
    # Test 10: Dataset/conversation isolation + dev debug logging & UI non-exposure
    # ------------------------------------------------------------------
    def test_10_dataset_conversation_isolation_and_debug_logging(self):
        cid_a = f"convA_{uuid.uuid4().hex[:8]}"
        cid_b = f"convB_{uuid.uuid4().hex[:8]}"

        self._ask("Count orders grouped by order_id", cid_a, self.orders_tbl)

        # Different conversation should have no prior context from cid_a
        res_other_conv_ind = resolve_conversational_request(
            user_id=self.uid,
            conversation_id=cid_b,
            sanitized_question="What is the total revenue?",
            active_table=self.orders_tbl,
        )
        self.assertEqual(res_other_conv_ind.classification, "INDEPENDENT")
        self.assertFalse(res_other_conv_ind.is_followup)
        self.assertEqual(res_other_conv_ind.context_summary_for_prompt, "")

        # Ambiguous anaphora in empty cid_b triggers clarification instead of leaking cid_a context
        res_other_conv_ambig = resolve_conversational_request(
            user_id=self.uid,
            conversation_id=cid_b,
            sanitized_question="Show it month-wise.",
            active_table=self.orders_tbl,
        )
        self.assertTrue(res_other_conv_ambig.needs_clarification)
        self.assertEqual(res_other_conv_ambig.context_summary_for_prompt, "")

        # Switching datasets on cid_a resets incompatible prior table context cleanly
        res_switched_ds = resolve_conversational_request(
            user_id=self.uid,
            conversation_id=cid_a,
            sanitized_question="What is the average salary?",
            active_table=self.hr_tbl,
        )
        self.assertEqual(res_switched_ds.classification, "INDEPENDENT")
        self.assertFalse(res_switched_ds.is_followup)
        self.assertEqual(res_switched_ds.context_summary_for_prompt, "")

        # Verify development debug logs emit structured classification fields without raw PII
        with self.assertLogs("promptsql.context_resolution", level="DEBUG") as captured_logs:
            res_ind = resolve_conversational_request(
                user_id=self.uid,
                conversation_id=cid_a,
                sanitized_question="Which product has the highest average quantity per order?",
                active_table=self.orders_tbl,
            )
            self.assertEqual(res_ind.classification, "INDEPENDENT")
            self.assertIn("previous_intent", res_ind.debug_info)
            self.assertIn("detected_intent", res_ind.debug_info)
            self.assertIn("preserved_fields", res_ind.debug_info)
            self.assertIn("modified_fields", res_ind.debug_info)

            # Also check PII redaction inside debug logging
            resolve_conversational_request(
                user_id=self.uid,
                conversation_id=cid_a,
                sanitized_question="Count orders for alice@example.invalid",
                active_table=self.orders_tbl,
            )

        joined_logs = "\n".join(captured_logs.output)
        self.assertIn("[CONTEXT RESOLUTION]", joined_logs)
        self.assertIn("classification=INDEPENDENT", joined_logs)
        self.assertNotIn("alice@example.invalid", joined_logs)

        # Ensure normal /ask UI payload never leaks internal debug fields
        r_ui = self._ask("Which product has the highest average quantity per order?", cid_a, self.orders_tbl)
        self.assertNotIn("debug_info", r_ui)
        self.assertNotIn("[CONTEXT RESOLUTION]", str(r_ui))


if __name__ == "__main__":
    unittest.main(verbosity=2)
