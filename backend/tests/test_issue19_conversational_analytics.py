"""
PromptSQL — Issue 19: Context-Aware Conversational Analytics Test Suite

Covers all 16 scenarios end-to-end against MySQL + SQLGlot AST translation/validation
+ Privacy Guardian boundary redaction + FastAPI TestClient:
1. Basic independent questions.
2. Follow-up question referring to a previous metric ("Show it month-wise." using event date, never DOB).
3. Follow-up question changing the grouping dimension ("Show the same for each product.").
4. Follow-up question adding a filter ("Now filter only Bengaluru.").
5. Follow-up question removing or replacing a filter ("Instead for Mumbai" / "Remove the Mumbai filter").
6. Follow-up question changing the sorting ("Sort it from highest to lowest.").
7. Follow-up question requesting top N records ("Show only the top three.").
8. Follow-up question requesting a different chart type (valid line/bar + unsuitable nominal/DOB/scalar rejection).
9. Follow-up question requiring month-over-month comparison ("Compare it with the previous month.").
10. Independent question after an existing conversation.
11. Switching between two conversations & resetting context.
12. Switching datasets (does not inherit incompatible table names/metrics/filters).
13. Ambiguous follow-up requiring clarification.
14. Privacy Guardian protection of conversational context & outgoing AI payloads.
15. Tenant isolation of conversation context.
16. SQL validation and read-only restrictions on context-generated SQL.
"""

import json
import os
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
)


def _mock_analytics_llm(system_prompt: str, user_prompt: str, payload_record: dict) -> str:
    """
    Deterministic mock AI provider simulating realistic Text-to-SQL and Summary generation.
    Inspects the actual prompt passed to the LLM (including CONVERSATIONAL ANALYTICAL CONTEXT)
    so tests verify that context is genuinely transmitted and parsed cleanly.
    """
    sys_low = system_prompt.lower()

    # Summary generator path
    if "summarize sql query results" in sys_low:
        return "Summary generated cleanly for the returned dataset records."

    # SQL generator / regenerator path
    q_match = user_prompt.split("=========================\nQUESTION\n=========================\n")[-1]
    q_low = q_match.lower()
    ctx_block = ""
    if "CONVERSATIONAL ANALYTICAL CONTEXT" in user_prompt:
        after_hdr = user_prompt.split("CONVERSATIONAL ANALYTICAL CONTEXT", 1)[1]
        parts = after_hdr.split("=========================")
        if len(parts) >= 2:
            ctx_block = parts[1]
    ctx_low = ctx_block.lower()

    # Read active table from prompt
    is_hr = "hr_staff" in user_prompt.lower()
    is_sales = "sales_orders" in user_prompt.lower()

    # Scenario 16: Malicious SQL attempt test marker
    if "force_unsafe_drop_test" in q_low:
        return "DROP TABLE sales_orders;"
    if "force_cross_tenant_test" in q_low:
        return "SELECT * FROM other_secret_usr_99999;"

    if is_sales:
        # Scenario 9: Month-over-Month comparison
        if "month-over-month" in q_low or "compare it with the previous month" in q_low:
            assert "sum(" in ctx_low or "revenue" in ctx_low, "Context must preserve metric for MoM"
            return (
                "WITH period_metrics AS ("
                "SELECT DATE_FORMAT(`order_date`, '%Y-%m') AS month, SUM(`revenue`) AS total_revenue "
                "FROM `sales_orders` GROUP BY DATE_FORMAT(`order_date`, '%Y-%m')"
                ") SELECT month, total_revenue, "
                "LAG(total_revenue) OVER (ORDER BY month) AS previous_month, "
                "CASE WHEN LAG(total_revenue) OVER (ORDER BY month) IS NULL THEN NULL "
                "WHEN LAG(total_revenue) OVER (ORDER BY month) = 0 THEN NULL "
                "ELSE ROUND((total_revenue - LAG(total_revenue) OVER (ORDER BY month)) / LAG(total_revenue) OVER (ORDER BY month) * 100, 2) END AS growth_percentage "
                "FROM period_metrics ORDER BY month ASC"
            )

        # Scenario 2: Month-wise follow-up
        if "month-wise" in q_low or "date_format(`order_date`" in q_low:
            assert "sum(" in ctx_low or "revenue" in ctx_low, "Month-wise follow-up must receive previous revenue metric"
            return (
                "SELECT DATE_FORMAT(`order_date`, '%Y-%m') AS month, SUM(`revenue`) AS total_revenue "
                "FROM `sales_orders` GROUP BY DATE_FORMAT(`order_date`, '%Y-%m') ORDER BY month ASC"
            )

        # Scenario 3: Grouping change ("for each product")
        if "for each product" in q_low or "group by) to `product`" in q_low:
            assert "sum(" in ctx_low or "revenue" in ctx_low
            where_clause = " WHERE `city` = 'Mumbai'" if "`city` = 'mumbai'" in ctx_low else (
                " WHERE `city` = 'Bengaluru'" if "`city` = 'bengaluru'" in ctx_low else ""
            )
            return f"SELECT `product`, SUM(`revenue`) AS total_revenue FROM `sales_orders`{where_clause} GROUP BY `product` ORDER BY total_revenue DESC"

        # Scenario 4 & 5: Filter add / replace / remove
        if "remove all active where filters" in q_low or "remove the specified filter" in q_low or "remove the mumbai filter" in q_low:
            if "product" in ctx_low:
                return "SELECT `product`, SUM(`revenue`) AS total_revenue FROM `sales_orders` GROUP BY `product` ORDER BY total_revenue DESC"
            return "SELECT SUM(`revenue`) AS total_revenue FROM `sales_orders`"

        if "bengaluru" in q_low:
            if "product" in ctx_low:
                return "SELECT `product`, SUM(`revenue`) AS total_revenue FROM `sales_orders` WHERE `city` = 'Bengaluru' GROUP BY `product`"
            return "SELECT SUM(`revenue`) AS total_revenue FROM `sales_orders` WHERE `city` = 'Bengaluru'"

        if "mumbai" in q_low:
            # Must NOT keep Bengaluru filter in Active Filters!
            active_filters_line = ""
            for line in ctx_low.splitlines():
                if line.startswith("active filters:"):
                    active_filters_line = line
                    break
            assert "`city` = 'bengaluru'" not in active_filters_line, "Old Bengaluru filter must be replaced by Mumbai in Active Filters"
            assert "`city` = 'mumbai'" in active_filters_line, "New Mumbai filter must appear in Active Filters"
            if "product" in ctx_low:
                return "SELECT `product`, SUM(`revenue`) AS total_revenue FROM `sales_orders` WHERE `city` = 'Mumbai' GROUP BY `product`"
            return "SELECT SUM(`revenue`) AS total_revenue FROM `sales_orders` WHERE `city` = 'Mumbai'"

        # Scenario 10: Independent question
        if "total quantity" in q_low:
            return "SELECT SUM(`quantity`) AS total_quantity FROM `sales_orders`"

        # Scenario 14: Privacy Guardian query with email placeholder
        if "[email_param_" in q_low:
            if "count" in q_low:
                return "SELECT COUNT(*) AS order_count FROM `sales_orders` WHERE `customer_email` = '[EMAIL_PARAM_1]'"
            return "SELECT `order_id`, `product`, `revenue`, `city` FROM `sales_orders` WHERE `customer_email` = '[EMAIL_PARAM_1]'"

        if "sort" in q_low and (":email_param_" in ctx_low or "[email_param_" in ctx_low):
            return "SELECT `order_id`, `product`, `revenue`, `city` FROM `sales_orders` WHERE `customer_email` = :email_param_1 ORDER BY `revenue` DESC"

        # Scenario 1: Initial total revenue
        if "total revenue" in q_low:
            return "SELECT SUM(`revenue`) AS total_revenue FROM `sales_orders`"

    if is_hr:
        # Scenario 7: Top 3
        if "limit 3" in q_low or "top three" in q_low:
            assert "avg(" in ctx_low and "department" in ctx_low, "Top 3 must preserve AVG(salary) and department"
            return "SELECT `department`, AVG(`salary`) AS avg_salary FROM `hr_staff` GROUP BY `department` ORDER BY avg_salary DESC LIMIT 3"

        # Scenario 6: Sort highest to lowest
        if "highest to lowest" in q_low or "primary_metric desc" in q_low:
            assert "avg(" in ctx_low and "department" in ctx_low, "Sort follow-up must preserve AVG(salary) and department"
            return "SELECT `department`, AVG(`salary`) AS avg_salary FROM `hr_staff` GROUP BY `department` ORDER BY avg_salary DESC"

        # Initial HR query: average salary by department
        if "average salary by department" in q_low:
            return "SELECT `department`, AVG(`salary`) AS avg_salary FROM `hr_staff` GROUP BY `department`"

        # Independent HR query: count employees
        if "how many employees" in q_low:
            return "SELECT COUNT(*) AS employee_count FROM `hr_staff`"

    return "SELECT COUNT(*) AS total_count FROM `sales_orders`"


class TestIssue19ConversationalAnalytics(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ensure_conversation_context_table()
        cls.client = TestClient(app)
        cls.db = SessionLocal()

        cls.user_a = User(
            username=f"i19_user_a_{uuid.uuid4().hex[:8]}",
            password_hash=hash_password("TestPassword123!")
        )
        cls.user_b = User(
            username=f"i19_user_b_{uuid.uuid4().hex[:8]}",
            password_hash=hash_password("TestPassword123!")
        )
        cls.db.add(cls.user_a)
        cls.db.add(cls.user_b)
        cls.db.commit()
        cls.db.refresh(cls.user_a)
        cls.db.refresh(cls.user_b)

        cls.uid_a = f"usr_{cls.user_a.id}"
        cls.uid_b = f"usr_{cls.user_b.id}"

        cls.token_a = create_access_token(cls.user_a.id)
        cls.headers_a = {"Authorization": f"Bearer {cls.token_a}"}

        cls.token_b = create_access_token(cls.user_b.id)
        cls.headers_b = {"Authorization": f"Bearer {cls.token_b}"}

        cls.sales_tbl = f"sales_orders_{cls.uid_a}"
        cls.hr_tbl = f"hr_staff_{cls.uid_a}"
        cls.other_user_tbl = f"sales_orders_{cls.uid_b}"

        with engine.begin() as conn:
            conn.execute(text(f"DROP TABLE IF EXISTS `{cls.sales_tbl}`"))
            conn.execute(text(f"""
                CREATE TABLE `{cls.sales_tbl}` (
                    `id` INT AUTO_INCREMENT PRIMARY KEY,
                    `order_id` VARCHAR(20),
                    `product` VARCHAR(100),
                    `city` VARCHAR(100),
                    `revenue` DECIMAL(12,2),
                    `quantity` INT,
                    `order_date` DATE,
                    `customer_dob` DATE,
                    `customer_email` VARCHAR(120)
                )
            """))
            conn.execute(text(f"""
                INSERT INTO `{cls.sales_tbl}` (`order_id`, `product`, `city`, `revenue`, `quantity`, `order_date`, `customer_dob`, `customer_email`) VALUES
                ('O1', 'Laptop', 'Bengaluru', 50000, 1, '2024-01-10', '1992-05-01', 'rahul@example.invalid'),
                ('O2', 'Phone', 'Bengaluru', 20000, 2, '2024-01-15', '1995-07-12', 'priya@example.invalid'),
                ('O3', 'Laptop', 'Mumbai', 60000, 1, '2024-02-05', '1988-03-20', 'amit@example.invalid'),
                ('O4', 'Tablet', 'Mumbai', 30000, 3, '2024-02-20', '1990-11-11', 'sara@example.invalid'),
                ('O5', 'Phone', 'Delhi', 15000, 1, '2024-03-08', '1994-01-05', 'rahul@example.invalid')
            """))

            conn.execute(text(f"DROP TABLE IF EXISTS `{cls.hr_tbl}`"))
            conn.execute(text(f"""
                CREATE TABLE `{cls.hr_tbl}` (
                    `id` INT AUTO_INCREMENT PRIMARY KEY,
                    `emp_name` VARCHAR(100),
                    `department` VARCHAR(100),
                    `salary` DECIMAL(12,2),
                    `birth_date` DATE
                )
            """))
            conn.execute(text(f"""
                INSERT INTO `{cls.hr_tbl}` (`emp_name`, `department`, `salary`, `birth_date`) VALUES
                ('Alice', 'Engineering', 120000, '1990-01-01'),
                ('Bob', 'Engineering', 100000, '1991-02-02'),
                ('Charlie', 'Sales', 80000, '1992-03-03'),
                ('Diana', 'Marketing', 95000, '1993-04-04'),
                ('Evan', 'Support', 60000, '1994-05-05')
            """))

            conn.execute(text(f"DROP TABLE IF EXISTS `{cls.other_user_tbl}`"))
            conn.execute(text(f"""
                CREATE TABLE `{cls.other_user_tbl}` (
                    `id` INT AUTO_INCREMENT PRIMARY KEY,
                    `revenue` DECIMAL(12,2)
                )
            """))
            conn.execute(text(f"INSERT INTO `{cls.other_user_tbl}` (`revenue`) VALUES (999999)"))

        scan_and_save_dataset_privacy(cls.uid_a, cls.sales_tbl)
        scan_and_save_dataset_privacy(cls.uid_a, cls.hr_tbl)
        set_current_table(cls.sales_tbl, user_id=cls.uid_a)
        set_current_table(cls.other_user_tbl, user_id=cls.uid_b)

    @classmethod
    def tearDownClass(cls):
        set_mock_ai_handler(None)
        try:
            clear_conversation_context(cls.uid_a)
            clear_conversation_context(cls.uid_b)
        except Exception:
            pass
        try:
            cls.db.query(QueryHistory).filter(QueryHistory.user_id.in_([cls.uid_a, cls.uid_b])).delete(synchronize_session=False)
            cls.db.query(User).filter(User.id.in_([cls.user_a.id, cls.user_b.id])).delete(synchronize_session=False)
            cls.db.commit()
        except Exception:
            cls.db.rollback()
        finally:
            cls.db.close()

        try:
            with engine.begin() as conn:
                conn.execute(text(f"DROP TABLE IF EXISTS `{cls.sales_tbl}`"))
                conn.execute(text(f"DROP TABLE IF EXISTS `{cls.hr_tbl}`"))
                conn.execute(text(f"DROP TABLE IF EXISTS `{cls.other_user_tbl}`"))
        except Exception:
            pass

    def setUp(self):
        set_mock_ai_handler(_mock_analytics_llm)
        clear_recorded_ai_payloads()

    def tearDown(self):
        set_mock_ai_handler(None)

    def _ask(self, question: str, conv_id: str, table: str = None, headers: dict = None):
        hdrs = dict(headers or self.headers_a)
        hdrs["X-Table-Name"] = table or self.sales_tbl
        return self.client.post(
            "/ask",
            headers=hdrs,
            json={"question": question, "conversation_id": conv_id},
        )

    # -------------------------------------------------------------------------
    # Scenarios 1, 2, 3, 4, 5, 8, 9, 10 (Sales multi-turn conversation)
    # -------------------------------------------------------------------------
    def test_01_to_05_08_09_10_multi_turn_sales_analytics_and_chart_switching(self):
        cid = f"conv_sales_{uuid.uuid4().hex[:8]}"

        # Scenario 1: Basic independent question
        r1 = self._ask("What is the total revenue?", cid).json()
        self.assertTrue(r1["success"])
        self.assertFalse(r1["is_followup"])
        self.assertEqual(float(r1["result"][0]["total_revenue"]), 175000.0)

        # Scenario 8b (negative check): Chart on single scalar aggregate must explain why unsuitable
        r_scalar_chart = self._ask("Change it to a bar chart.", cid).json()
        self.assertTrue(r_scalar_chart["success"])
        self.assertFalse(r_scalar_chart["visualization"]["is_suitable"])
        self.assertIn("single scalar", r_scalar_chart["summary"].lower())

        # Scenario 2: Follow-up referring to previous metric ("Show it month-wise.")
        r2 = self._ask("Show it month-wise.", cid).json()
        self.assertTrue(r2["success"])
        self.assertTrue(r2["is_followup"])
        self.assertIn("order_date", r2["generated_sql"].lower())
        self.assertNotIn("dob", r2["generated_sql"].lower())
        months = [row["month"] for row in r2["result"]]
        self.assertEqual(months, ["2024-01", "2024-02", "2024-03"])

        # Scenario 8a: Request line graph on chronological monthly data -> suitable & chronological
        r_line = self._ask("Show it as a line graph.", cid).json()
        self.assertTrue(r_line["success"])
        self.assertTrue(r_line["visualization"]["is_suitable"])
        self.assertEqual(r_line["visualization"]["chart_type"], "line")
        self.assertEqual(r_line["visualization"]["recommended_tab"], "chart")

        # Scenario 9: Month-over-Month comparison
        r_mom = self._ask("Compare it with the previous month.", cid).json()
        self.assertTrue(r_mom["success"])
        self.assertTrue(r_mom["is_followup"])
        self.assertIn("lag", r_mom["generated_sql"].lower())
        self.assertEqual(len(r_mom["result"]), 3)
        self.assertIsNone(r_mom["result"][0]["previous_month"])
        self.assertEqual(float(r_mom["result"][1]["previous_month"]), 70000.0)

        # Scenario 3: Change grouping dimension ("Show the same for each product.")
        r3 = self._ask("Show the same for each product.", cid).json()
        self.assertTrue(r3["success"])
        self.assertTrue(r3["is_followup"])
        products = {row["product"]: float(row["total_revenue"]) for row in r3["result"]}
        self.assertEqual(products["Laptop"], 110000.0)
        self.assertEqual(products["Phone"], 35000.0)

        # Scenario 8c: Line graph on nominal 'product' dimension must warn and suggest bar chart
        r_bad_line = self._ask("Show it as a line graph.", cid).json()
        self.assertTrue(r_bad_line["success"])
        self.assertFalse(r_bad_line["visualization"]["is_suitable"])
        self.assertIn("bar chart", r_bad_line["summary"].lower())

        # Scenario 8d: Switch to bar chart on 'product' -> valid!
        r_bar = self._ask("Change the chart to a bar chart.", cid).json()
        self.assertTrue(r_bar["success"])
        self.assertTrue(r_bar["visualization"]["is_suitable"])
        self.assertEqual(r_bar["visualization"]["chart_type"], "bar")
        self.assertEqual(r_bar["visualization"]["recommended_tab"], "chart")

        # Scenario 4: Add a filter ("Now filter only Bengaluru.")
        r4 = self._ask("Now filter only Bengaluru.", cid).json()
        self.assertTrue(r4["success"])
        self.assertTrue(r4["is_followup"])
        bengaluru_prods = {row["product"]: float(row["total_revenue"]) for row in r4["result"]}
        self.assertEqual(bengaluru_prods, {"Laptop": 50000.0, "Phone": 20000.0})

        # Scenario 5a: Replace filter ("Instead for Mumbai") — must NOT duplicate Bengaluru + Mumbai
        r5a = self._ask("Instead for Mumbai", cid).json()
        self.assertTrue(r5a["success"])
        mumbai_prods = {row["product"]: float(row["total_revenue"]) for row in r5a["result"]}
        self.assertEqual(mumbai_prods, {"Laptop": 60000.0, "Tablet": 30000.0})

        # Scenario 5b: Remove filter ("Remove the Mumbai filter")
        r5b = self._ask("Remove the Mumbai filter", cid).json()
        self.assertTrue(r5b["success"])
        all_prods = {row["product"]: float(row["total_revenue"]) for row in r5b["result"]}
        self.assertEqual(all_prods["Laptop"], 110000.0)

        # Scenario 10: Independent question after existing conversation
        r10 = self._ask("What is the total quantity sold?", cid).json()
        self.assertTrue(r10["success"])
        self.assertFalse(r10["is_followup"])
        self.assertEqual(float(r10["result"][0]["total_quantity"]), 8.0)

    # -------------------------------------------------------------------------
    # Scenarios 6 & 7: Sorting & Top-N preservation
    # -------------------------------------------------------------------------
    def test_06_07_sorting_and_top_n_followup(self):
        cid = f"conv_hr_{uuid.uuid4().hex[:8]}"

        # Turn 1: Average salary by department
        r1 = self._ask("What is the average salary by department?", cid, table=self.hr_tbl).json()
        self.assertTrue(r1["success"])
        self.assertEqual(len(r1["result"]), 4)

        # Turn 2: Sort highest to lowest
        r2 = self._ask("Sort it from highest to lowest.", cid, table=self.hr_tbl).json()
        self.assertTrue(r2["success"])
        self.assertTrue(r2["is_followup"])
        depts = [row["department"] for row in r2["result"]]
        self.assertEqual(depts, ["Engineering", "Marketing", "Sales", "Support"])

        # Turn 3: Top three
        r3 = self._ask("Show only the top three.", cid, table=self.hr_tbl).json()
        self.assertTrue(r3["success"])
        self.assertTrue(r3["is_followup"])
        top3_depts = [row["department"] for row in r3["result"]]
        self.assertEqual(top3_depts, ["Engineering", "Marketing", "Sales"])

    # -------------------------------------------------------------------------
    # Scenario 11 & 12: Conversation Switching & Dataset Switching Isolation
    # -------------------------------------------------------------------------
    def test_11_12_conversation_and_dataset_switching(self):
        cid_1 = f"conv_1_{uuid.uuid4().hex[:8]}"
        cid_2 = f"conv_2_{uuid.uuid4().hex[:8]}"

        # Conversation 1 on Sales
        self._ask("What is the total revenue?", cid_1, table=self.sales_tbl)
        ctx1 = get_conversation_context(self.uid_a, cid_1)
        self.assertIsNotNone(ctx1)
        self.assertEqual(ctx1.table_name, self.sales_tbl)

        # Conversation 2 on HR
        self._ask("What is the average salary by department?", cid_2, table=self.hr_tbl)
        ctx2 = get_conversation_context(self.uid_a, cid_2)
        self.assertIsNotNone(ctx2)
        self.assertEqual(ctx2.table_name, self.hr_tbl)

        # Switch back to Conversation 1: still knows Sales revenue!
        r_back = self._ask("Show it month-wise.", cid_1, table=self.sales_tbl).json()
        self.assertTrue(r_back["success"])
        self.assertIn("order_date", r_back["generated_sql"].lower())

        # Dataset Switch inside cid_2 (switch from HR -> Sales):
        # Asking a follow-up right after switching datasets must NOT leak HR salary/department into Sales!
        r_switch = self._ask("Sort it from highest to lowest.", cid_2, table=self.sales_tbl).json()
        self.assertTrue(r_switch["success"])
        self.assertTrue(r_switch.get("needs_clarification"), "Switching datasets must clear incompatible prior state")

        # Clearing conversation 1 deletes its context cleanly
        res_del = self.client.delete(f"/ask/context/{cid_1}", headers=self.headers_a).json()
        self.assertTrue(res_del["cleared"])
        self.assertIsNone(get_conversation_context(self.uid_a, cid_1))

    # -------------------------------------------------------------------------
    # Scenario 13: Ambiguous Follow-up & Birth-Date Semantic Rejection
    # -------------------------------------------------------------------------
    def test_13_ambiguous_followup_and_birth_date_clarification(self):
        cid = f"conv_ambig_{uuid.uuid4().hex[:8]}"
        self._ask("What is the average salary by department?", cid, table=self.hr_tbl)

        # 1. Vague follow-up -> clarification required
        r_vague = self._ask("Now filter it", cid, table=self.hr_tbl).json()
        self.assertTrue(r_vague["success"])
        self.assertTrue(r_vague["needs_clarification"])
        self.assertIsNone(r_vague["generated_sql"])

        # 2. Month-wise on HR table that ONLY has `birth_date` (no event date) -> clarification / refusal!
        r_dob = self._ask("Show it month-wise.", cid, table=self.hr_tbl).json()
        self.assertTrue(r_dob["success"])
        self.assertTrue(r_dob["needs_clarification"])
        self.assertIn("birth-date", r_dob["clarification_prompt"].lower())
        self.assertIsNone(r_dob["generated_sql"])

    # -------------------------------------------------------------------------
    # Scenario 14: Privacy Guardian Protection of Conversational Context
    # -------------------------------------------------------------------------
    def test_14_privacy_guardian_protection(self):
        cid = f"conv_priv_{uuid.uuid4().hex[:8]}"
        clear_recorded_ai_payloads()

        # Turn 1 includes a sensitive email address
        r1 = self._ask("Show orders for rahul@example.invalid", cid, table=self.sales_tbl).json()
        self.assertTrue(r1["success"])
        self.assertEqual(len(r1["result"]), 2)
        self.assertEqual(r1["result"][0]["order_id"], "O1")

        # Turn 2 follow-up preserving filter on that email
        r2 = self._ask("Sort it from highest to lowest.", cid, table=self.sales_tbl).json()
        self.assertTrue(r2["success"])
        self.assertEqual([row["order_id"] for row in r2["result"]], ["O1", "O5"])

        # 1. Verify raw email NEVER crossed AI boundary in Turn 1 or Turn 2
        for rec in get_recorded_ai_payloads():
            combined = f"{rec.get('system_prompt', '')} {rec.get('user_prompt', '')}"
            self.assertNotIn("rahul@example.invalid", combined)

        # 2. Verify stored conversation context contains NO raw sensitive email
        ctx = get_conversation_context(self.uid_a, cid)
        self.assertIsNotNone(ctx)
        serialized = json.dumps({
            "q": ctx.previous_question,
            "sql": ctx.previous_sql,
            "filters": ctx.filters,
            "meta": ctx.result_metadata,
        })
        self.assertNotIn("rahul@example.invalid", serialized)

    # -------------------------------------------------------------------------
    # Scenario 15: Tenant Isolation of Conversation Context
    # -------------------------------------------------------------------------
    def test_15_tenant_isolation_of_conversation_context(self):
        cid = f"conv_shared_{uuid.uuid4().hex[:8]}"

        # User A creates conversation context
        r_a = self._ask("What is the total revenue?", cid, table=self.sales_tbl, headers=self.headers_a).json()
        self.assertTrue(r_a["success"])

        # User B tries to inspect User A's conversation_id
        r_get_b = self.client.get(f"/ask/context/{cid}", headers=self.headers_b).json()
        self.assertFalse(r_get_b["exists"])
        self.assertIsNone(r_get_b["context"])

        # User B tries to delete User A's conversation_id
        r_del_b = self.client.delete(f"/ask/context/{cid}", headers=self.headers_b).json()
        self.assertFalse(r_del_b["cleared"])

        # User A's context remains intact
        self.assertIsNotNone(get_conversation_context(self.uid_a, cid))

        # User B sends a follow-up with User A's conversation_id -> must NOT see User A's revenue context!
        r_b = self._ask("Show it month-wise.", cid, table=self.other_user_tbl, headers=self.headers_b).json()
        self.assertTrue(r_b["needs_clarification"])

    # -------------------------------------------------------------------------
    # Scenario 16: SQL Validation & Read-Only Enforcement on Context SQL
    # -------------------------------------------------------------------------
    def test_16_sql_validation_and_readonly_restrictions(self):
        cid = f"conv_sec_{uuid.uuid4().hex[:8]}"
        self._ask("What is the total revenue?", cid, table=self.sales_tbl)

        # Force unsafe DROP SQL during follow-up -> must be blocked by sql_generator / AST validator
        r_drop = self._ask("force_unsafe_drop_test for it", cid, table=self.sales_tbl).json()
        self.assertFalse(r_drop["success"])

        # Force cross-tenant table SQL -> must be rejected by AST table translator / dataset guard
        r_cross = self._ask("force_cross_tenant_test for it", cid, table=self.sales_tbl).json()
        self.assertFalse(r_cross["success"])


if __name__ == "__main__":
    unittest.main()
