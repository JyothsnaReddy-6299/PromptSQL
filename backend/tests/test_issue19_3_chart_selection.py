"""
PromptSQL — Issue 19.3: Chat Result Presentation & Intelligent Chart Selection Tests

Covers:
1. Result-shape classification (Case A scalar_kpi, Case B multi_kpi, Case C categorical_grouped,
   Case D time_series, Case E top_n, Case F tabular) without dataset-specific hardcoding.
2. Prevention of degenerate self-axis charts (x_key == y_key) on single scalar COUNT/SUM queries.
3. All 8 orders-dataset scenarios required in Issue 19.3 Section 5 end-to-end via `/ask`.
4. Time-series guards (single time point, duplicate dates, birth dates rejected from line charts).
5. Many-category horizontal bar adaptation preserving full underlying SQL records.
6. Arbitrary non-ecommerce schemas verifying zero column-name hardcoding.
"""

import unittest
import uuid
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.main import app
from app.database.connection import engine, SessionLocal
from app.models.user import User
from app.models.history import QueryHistory
from app.services.auth_service import hash_password, create_access_token
from app.services.table_manager import set_current_table
from app.services.llm_service import set_mock_ai_handler
from app.services.privacy_service import scan_and_save_dataset_privacy
from app.services.conversation_context_service import (
    ensure_conversation_context_table,
    clear_conversation_context,
    validate_and_build_visualization_plan,
)


def _mock_issue19_3_llm(system_prompt: str, user_prompt: str, payload_record: dict) -> str:
    sys_low = system_prompt.lower()
    if "summarize sql query results" in sys_low:
        return "Summary generated cleanly."

    q_part = user_prompt.split("=========================\nQUESTION\n=========================\n")[-1]
    q_low = q_part.lower()

    if "orders_v3" in user_prompt.lower():
        if "how many shipped orders" in q_low:
            return "SELECT COUNT(*) AS total_shipped_orders FROM `orders_v3` WHERE `status` = 'shipped'"
        if "total revenue, total orders and average order value" in q_low:
            return (
                "SELECT SUM(`total_amount`) AS total_revenue, "
                "COUNT(*) AS total_orders, "
                "AVG(`total_amount`) AS average_order_value "
                "FROM `orders_v3`"
            )
        if "what is the total revenue" in q_low:
            return "SELECT SUM(`total_amount`) AS total_revenue FROM `orders_v3`"
        if "how many orders are there in each status" in q_low:
            return (
                "SELECT `status`, COUNT(*) AS order_count "
                "FROM `orders_v3` GROUP BY `status` ORDER BY order_count DESC"
            )
        if "monthly revenue" in q_low:
            return (
                "SELECT DATE_FORMAT(`order_date`, '%Y-%m') AS month, "
                "SUM(`total_amount`) AS total_revenue "
                "FROM `orders_v3` GROUP BY DATE_FORMAT(`order_date`, '%Y-%m') ORDER BY month ASC"
            )
        if "top five products by revenue" in q_low:
            return (
                "SELECT `product_name`, SUM(`total_amount`) AS total_revenue "
                "FROM `orders_v3` GROUP BY `product_name` "
                "ORDER BY total_revenue DESC LIMIT 5"
            )
        if "average quantity for each product" in q_low:
            return (
                "SELECT `product_name`, AVG(`quantity`) AS avg_quantity "
                "FROM `orders_v3` GROUP BY `product_name` ORDER BY avg_quantity DESC"
            )
        if "show all orders" in q_low:
            return "SELECT * FROM `orders_v3`"

    return "SELECT COUNT(*) AS cnt FROM `orders_v3`"


class TestIssue19_3ResultPresentationAndChartSelection(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ensure_conversation_context_table()
        cls.client = TestClient(app)
        cls.db = SessionLocal()

        unique = uuid.uuid4().hex[:8]
        cls.user = User(
            username=f"issue19_3_{unique}",
            password_hash=hash_password("TestPass123!"),
        )
        cls.db.add(cls.user)
        cls.db.commit()
        cls.db.refresh(cls.user)

        cls.uid = f"usr_{cls.user.id}"
        cls.token = create_access_token(cls.user.id)
        cls.headers = {"Authorization": f"Bearer {cls.token}"}
        cls.orders_tbl = f"orders_v3_{cls.uid}"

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
                    `status` VARCHAR(40)
                )
            """))
            conn.execute(text(f"""
                INSERT INTO `{cls.orders_tbl}`
                    (`order_id`, `customer_id`, `product_name`, `category`, `quantity`, `unit_price`, `discount_pct`, `total_amount`, `order_date`, `status`)
                VALUES
                    ('ORD-1', 'C1', 'Laptop Pro', 'Electronics', 2, 1200.00, 5.00, 2280.00, '2025-01-05', 'completed'),
                    ('ORD-2', 'C2', 'Desk Chair', 'Furniture', 4, 250.00, 0.00, 1000.00, '2025-01-14', 'shipped'),
                    ('ORD-3', 'C3', 'Monitor 27', 'Electronics', 3, 400.00, 10.00, 1080.00, '2025-02-02', 'shipped'),
                    ('ORD-4', 'C4', 'Mechanical Keyboard', 'Accessories', 5, 120.00, 0.00, 600.00, '2025-02-19', 'pending'),
                    ('ORD-5', 'C5', 'Standing Desk', 'Furniture', 1, 700.00, 0.00, 700.00, '2025-03-04', 'cancelled'),
                    ('ORD-6', 'C1', 'USB-C Dock', 'Accessories', 6, 80.00, 5.00, 456.00, '2025-03-18', 'completed')
            """))

        scan_and_save_dataset_privacy(cls.uid, cls.orders_tbl)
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
        except Exception:
            pass

    def setUp(self):
        set_mock_ai_handler(_mock_issue19_3_llm)

    def _ask(self, question: str, cid: str):
        resp = self.client.post(
            "/ask",
            json={"question": question, "conversation_id": cid},
            headers={**self.headers, "X-Table-Name": self.orders_tbl},
        )
        self.assertEqual(resp.status_code, 200, f"Ask failed: {resp.text}")
        return resp.json()

    # ------------------------------------------------------------------
    # Unit Tests: Result-Shape Classifier & Generalization
    # ------------------------------------------------------------------
    def test_01_scalar_count_reproduction_never_assigns_same_axis(self):
        plan = validate_and_build_visualization_plan(
            sql="SELECT COUNT(*) AS total_shipped_orders FROM orders WHERE status = 'shipped';",
            records=[{"total_shipped_orders": 416}],
            question="What is the total number of shipped orders?",
        )
        self.assertEqual(plan["result_shape"], "scalar_kpi")
        self.assertEqual(plan["presentation_mode"], "kpi")
        self.assertEqual(plan["recommended_tab"], "kpi")
        self.assertFalse(plan["is_suitable"])
        self.assertIsNone(plan["x_key"])
        self.assertIsNone(plan["y_key"])
        self.assertEqual(len(plan["kpis"]), 1)
        self.assertEqual(plan["kpis"][0]["label"], "Total Shipped Orders")
        self.assertEqual(plan["kpis"][0]["formatted_value"], "416")

    def test_02_multi_metric_single_row_returns_multi_kpi_cards(self):
        plan = validate_and_build_visualization_plan(
            sql=(
                "SELECT SUM(total_amount) AS total_revenue, "
                "COUNT(*) AS total_orders, "
                "AVG(total_amount) AS average_order_value FROM orders"
            ),
            records=[{"total_revenue": 250000, "total_orders": 1200, "average_order_value": 208.3333}],
            question="Show total revenue, total orders and average order value.",
        )
        self.assertEqual(plan["result_shape"], "multi_kpi")
        self.assertEqual(plan["presentation_mode"], "kpi")
        self.assertEqual(plan["recommended_tab"], "kpi")
        self.assertFalse(plan["is_suitable"])
        self.assertEqual(len(plan["kpis"]), 3)
        self.assertEqual([k["label"] for k in plan["kpis"]], ["Total Revenue", "Total Orders", "Average Order Value"])
        self.assertEqual([k["formatted_value"] for k in plan["kpis"]], ["250,000", "1,200", "208.33"])

    def test_03_single_time_point_and_duplicate_dates_never_build_line_chart(self):
        # Single valid time point
        plan_one = validate_and_build_visualization_plan(
            sql="SELECT DATE_FORMAT(order_date, '%Y-%m') AS month, SUM(total_amount) AS monthly_revenue FROM orders GROUP BY month",
            records=[{"month": "2025-01", "monthly_revenue": 3280}, {"month": None, "monthly_revenue": 100}],
            question="Show monthly revenue.",
        )
        self.assertNotEqual(plan_one["chart_type"], "line")
        self.assertFalse(plan_one["is_suitable"])

        # Multi-point monthly_revenue alias must classify monthly_revenue as measure and month as x_key
        plan_multi = validate_and_build_visualization_plan(
            sql="SELECT DATE_FORMAT(order_date, '%Y-%m') AS month, SUM(total_amount) AS monthly_revenue FROM orders GROUP BY month ORDER BY month ASC",
            records=[
                {"month": "2025-01", "monthly_revenue": 3280},
                {"month": "2025-02", "monthly_revenue": 1680},
                {"month": "2025-03", "monthly_revenue": 1156},
            ],
            question="Show monthly revenue.",
        )
        self.assertEqual(plan_multi["result_shape"], "time_series")
        self.assertEqual(plan_multi["chart_type"], "line")
        self.assertEqual(plan_multi["x_key"], "month")
        self.assertEqual(plan_multi["y_key"], "monthly_revenue")
        self.assertTrue(plan_multi["is_suitable"])

        # Duplicate date rows with secondary categorical column -> falls back cleanly from broken single-line
        plan_dup = validate_and_build_visualization_plan(
            sql="SELECT month, status, COUNT(*) AS cnt FROM orders GROUP BY month, status",
            records=[
                {"month": "2025-01", "status": "Completed", "cnt": 10},
                {"month": "2025-01", "status": "Shipped", "cnt": 5},
                {"month": "2025-02", "status": "Completed", "cnt": 8},
            ],
        )
        self.assertNotEqual(plan_dup["chart_type"], "line")

    def test_04_arbitrary_dataset_works_without_hardcoded_column_names(self):
        # Custom hospital clinic dataset (no 'revenue', 'product_name', 'order_date', 'status')
        clinic_cat = validate_and_build_visualization_plan(
            sql="SELECT triage_tier, AVG(wait_minutes) AS avg_wait FROM clinic_visits GROUP BY triage_tier",
            records=[
                {"triage_tier": "Emergency", "avg_wait": 4.5},
                {"triage_tier": "Urgent", "avg_wait": 18.2},
                {"triage_tier": "Routine", "avg_wait": 34.0},
            ],
            question="What is the average wait time per triage tier?",
        )
        self.assertEqual(clinic_cat["result_shape"], "categorical_grouped")
        self.assertEqual(clinic_cat["chart_type"], "bar")
        self.assertEqual(clinic_cat["x_key"], "triage_tier")
        self.assertEqual(clinic_cat["y_key"], "avg_wait")

        # High-cardinality arbitrary categories -> prefers horizontal_bar & preserves underlying record count
        many_rows = [{"specialty": f"Clinic Unit {i}", "patient_visits": 200 - i * 5} for i in range(15)]
        high_card = validate_and_build_visualization_plan(
            sql="SELECT specialty, COUNT(*) AS patient_visits FROM clinic_visits GROUP BY specialty",
            records=many_rows,
        )
        self.assertEqual(high_card["chart_type"], "horizontal_bar")
        self.assertEqual(high_card["y_key"], "specialty")
        self.assertEqual(high_card["x_key"], "patient_visits")
        self.assertEqual(high_card["max_display_items"], 12)
        self.assertEqual(len(many_rows), 15)  # Original records untouched

    # ------------------------------------------------------------------
    # End-to-End Tests via /ask for All 8 Orders Dataset Scenarios (Sec 5)
    # ------------------------------------------------------------------
    def test_05_e2e_all_8_orders_dataset_questions(self):
        cid = f"conv_19_3_{uuid.uuid4().hex[:8]}"

        # 1. "How many shipped orders are there?" -> KPI card
        r1 = self._ask("How many shipped orders are there?", cid)
        v1 = r1["visualization"]
        self.assertEqual(v1["result_shape"], "scalar_kpi")
        self.assertEqual(v1["presentation_mode"], "kpi")
        self.assertEqual(v1["recommended_tab"], "kpi")
        self.assertFalse(v1["is_suitable"])
        self.assertEqual(v1["kpis"][0]["formatted_value"], "2")

        # 2. "What is the total revenue?" -> KPI card
        r2 = self._ask("What is the total revenue?", cid)
        v2 = r2["visualization"]
        self.assertEqual(v2["result_shape"], "scalar_kpi")
        self.assertEqual(v2["presentation_mode"], "kpi")
        self.assertFalse(v2["is_suitable"])
        self.assertEqual(v2["kpis"][0]["label"], "Total Revenue")

        # 3. "How many orders are there in each status?" -> Bar chart
        r3 = self._ask("How many orders are there in each status?", cid)
        v3 = r3["visualization"]
        self.assertEqual(v3["result_shape"], "categorical_grouped")
        self.assertEqual(v3["chart_type"], "bar")
        self.assertEqual(v3["recommended_tab"], "chart")
        self.assertTrue(v3["is_suitable"])
        self.assertEqual(v3["x_key"], "status")
        self.assertEqual(v3["y_key"], "order_count")

        # 4. "Show monthly revenue." -> Line chart
        r4 = self._ask("Show monthly revenue.", cid)
        v4 = r4["visualization"]
        self.assertEqual(v4["result_shape"], "time_series")
        self.assertEqual(v4["chart_type"], "line")
        self.assertEqual(v4["recommended_tab"], "chart")
        self.assertTrue(v4["is_suitable"])
        self.assertTrue(v4["chronological"])
        self.assertEqual(v4["x_key"], "month")
        self.assertEqual(v4["y_key"], "total_revenue")

        # 5. "Which are the top five products by revenue?" -> Horizontal bar chart
        r5 = self._ask("Which are the top five products by revenue?", cid)
        v5 = r5["visualization"]
        self.assertEqual(v5["result_shape"], "top_n")
        self.assertEqual(v5["chart_type"], "horizontal_bar")
        self.assertEqual(v5["recommended_tab"], "chart")
        self.assertTrue(v5["is_suitable"])
        self.assertEqual(v5["y_key"], "product_name")
        self.assertEqual(v5["x_key"], "total_revenue")
        self.assertEqual(v5["sort_direction"], "desc")

        # 6. "What is the average quantity for each product?" -> Bar chart
        r6 = self._ask("What is the average quantity for each product?", cid)
        v6 = r6["visualization"]
        self.assertEqual(v6["result_shape"], "categorical_grouped")
        self.assertEqual(v6["chart_type"], "bar")
        self.assertEqual(v6["recommended_tab"], "chart")
        self.assertTrue(v6["is_suitable"])
        self.assertEqual(v6["x_key"], "product_name")
        self.assertEqual(v6["y_key"], "avg_quantity")

        # 7. "Show all orders." -> Table, NOT a chart
        r7 = self._ask("Show all orders.", cid)
        v7 = r7["visualization"]
        self.assertEqual(v7["result_shape"], "tabular")
        self.assertEqual(v7["presentation_mode"], "table")
        self.assertEqual(v7["chart_type"], "table")
        self.assertEqual(v7["recommended_tab"], "table")
        self.assertFalse(v7["is_suitable"])

        # 8. "Show total revenue, total orders and average order value." -> Multiple KPI cards
        r8 = self._ask("Show total revenue, total orders and average order value.", cid)
        v8 = r8["visualization"]
        self.assertEqual(v8["result_shape"], "multi_kpi")
        self.assertEqual(v8["presentation_mode"], "kpi")
        self.assertEqual(v8["recommended_tab"], "kpi")
        self.assertFalse(v8["is_suitable"])
        self.assertEqual(len(v8["kpis"]), 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
