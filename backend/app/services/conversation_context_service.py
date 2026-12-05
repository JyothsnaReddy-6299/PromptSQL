"""
PromptSQL — Context-Aware Conversational Analytics Engine (Issue 19)

Provides:
1. Structured per-user, per-conversation analytical state persistence in MySQL (`conversation_contexts`).
2. SQLGlot AST extraction of metrics, aggregations, dimensions, filters, sort orders, limits, and dates.
3. Follow-up vs. independent question classification.
4. Deterministic + schema-aware follow-up resolution (metric/filter preservation, dimension swaps,
   filter add/replace/remove without duplication, sorting, top-N, MoM/YoY period comparisons,
   and ambiguity clarification).
5. Context-aware chart suitability validation (chronological sorting, DOB exclusion, scalar guards,
   nominal line-graph warnings, and alternative suggestions).
6. Strict Privacy Guardian sanitization and tenant isolation.
"""

import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple, Set
import sqlglot
from sqlglot import exp
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from app.core.config import get_settings
from app.database.connection import engine, SessionLocal
from app.models.conversation_context import ConversationContext
from app.services.privacy_redactor import redact_text_for_ai
from app.services.privacy_service import get_dataset_column_policies
from app.utils.tz_helper import get_ist_time


# Birth-date / static personal date columns that must NEVER be treated as business-event time axes
BIRTH_DATE_KEYWORDS = (
    "dob",
    "birth_date",
    "birthdate",
    "date_of_birth",
    "birthday",
    "bday",
)

# Number words mapping for Top-N / Bottom-N extraction
WORD_TO_INT = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "fifteen": 15, "twenty": 20, "fifty": 50,
}

# Preferred business-event date keywords in priority order
EVENT_DATE_PRIORITY_KEYWORDS = (
    "order_date", "sale_date", "sales_date", "transaction_date", "txn_date",
    "invoice_date", "payment_date", "purchase_date", "created_at", "event_date",
    "hire_date", "join_date", "enrollment_date", "date", "timestamp",
)


@dataclass
class ConversationState:
    conversation_id: str
    user_id: str
    table_name: str
    friendly_name: str
    previous_question: Optional[str] = None
    resolved_intent: Optional[str] = None
    metrics: List[str] = field(default_factory=list)
    aggregations: List[str] = field(default_factory=list)
    dimensions: List[str] = field(default_factory=list)
    filters: List[Dict[str, str]] = field(default_factory=list)
    date_column: Optional[str] = None
    date_range: Optional[Dict[str, str]] = None
    sort_order: Optional[str] = None
    limit_value: Optional[int] = None
    previous_sql: Optional[str] = None
    result_metadata: Dict[str, Any] = field(default_factory=dict)
    previous_result_summary: Optional[Dict[str, Any]] = None
    visualization_type: Optional[str] = None
    aliases: Dict[str, str] = field(default_factory=dict)
    turn_count: int = 0


@dataclass
class ResolvedAnalyticsRequest:
    is_followup: bool
    resolved_question: str
    context_summary_for_prompt: str = ""
    is_chart_only_followup: bool = False
    requested_chart_type: Optional[str] = None
    reusable_sql: Optional[str] = None
    needs_clarification: bool = False
    clarification_prompt: Optional[str] = None
    clarification_options: List[str] = field(default_factory=list)
    clarification_context: Optional[Dict[str, Any]] = None
    visualization_plan: Optional[Dict[str, Any]] = None
    resolved_intent: str = "analytics"
    preserved_fields: Dict[str, Any] = field(default_factory=dict)
    classification: str = "INDEPENDENT"
    debug_info: Dict[str, Any] = field(default_factory=dict)


logger = logging.getLogger("promptsql.context_resolution")


def _log_context_resolution_debug(
    classification: str,
    previous_intent: Optional[str],
    detected_intent: str,
    preserved_fields: List[str],
    modified_fields: List[str],
    resolved_question: str,
    reason: str = ""
) -> Dict[str, Any]:
    """
    Records structured classification and field-resolution visibility for development
    debugging without exposing raw sensitive literals or technical internals to the UI.
    """
    safe_resolved_q = _sanitize_context_string(resolved_question) or ""
    debug_payload = {
        "classification": classification,
        "previous_intent": previous_intent or "NONE",
        "detected_intent": detected_intent,
        "preserved_fields": preserved_fields,
        "modified_fields": modified_fields,
        "resolved_question": safe_resolved_q,
        "reason": reason,
    }
    try:
        if not get_settings().is_production:
            msg = (
                f"[CONTEXT RESOLUTION] classification={classification} | "
                f"prev_intent={debug_payload['previous_intent']} -> detected_intent={detected_intent} | "
                f"preserved={preserved_fields} | modified={modified_fields} | "
                f"reason={reason} | resolved_q={safe_resolved_q}"
            )
            logger.debug(msg)
            print(msg)
    except Exception:
        pass
    return debug_payload


# ---------------------------------------------------------------------------
# 1. Context Persistence & Tenant-Isolated Storage
# ---------------------------------------------------------------------------

# Server-side ephemeral parameter store for multi-turn bound parameters (Issue 19 Section 7).
# NEVER persisted to logs or LLM prompts; isolated strictly by (user_id, conversation_id).
_SESSION_PARAM_LOCK = threading.Lock()
_SESSION_PARAM_STORE: Dict[Tuple[str, str], Dict[str, Any]] = {}
_SESSION_PARAM_TTL_SECONDS = 900  # 15 minutes


def save_session_bound_parameters(
    user_id: str,
    conversation_id: Optional[str],
    table_name: str,
    param_store: Optional[Dict[str, str]],
) -> None:
    if not user_id or not conversation_id or not param_store:
        return
    key = (str(user_id).strip(), str(conversation_id).strip()[:100])
    with _SESSION_PARAM_LOCK:
        existing = _SESSION_PARAM_STORE.get(key)
        merged = dict(existing.get("params", {})) if existing and existing.get("table_name") == table_name else {}
        merged.update(param_store)
        _SESSION_PARAM_STORE[key] = {
            "table_name": table_name,
            "params": merged,
            "timestamp": time.time(),
        }


def get_session_bound_parameters(
    user_id: str,
    conversation_id: Optional[str],
    table_name: str,
) -> Dict[str, str]:
    if not user_id or not conversation_id:
        return {}
    key = (str(user_id).strip(), str(conversation_id).strip()[:100])
    with _SESSION_PARAM_LOCK:
        entry = _SESSION_PARAM_STORE.get(key)
        if not entry:
            return {}
        if time.time() - entry.get("timestamp", 0) > _SESSION_PARAM_TTL_SECONDS or entry.get("table_name") != table_name:
            _SESSION_PARAM_STORE.pop(key, None)
            return {}
        return dict(entry.get("params", {}))


def clear_session_bound_parameters(user_id: str, conversation_id: Optional[str] = None) -> None:
    if not user_id:
        return
    clean_uid = str(user_id).strip()
    with _SESSION_PARAM_LOCK:
        if conversation_id:
            _SESSION_PARAM_STORE.pop((clean_uid, str(conversation_id).strip()[:100]), None)
        else:
            for k in [k for k in _SESSION_PARAM_STORE if k[0] == clean_uid]:
                _SESSION_PARAM_STORE.pop(k, None)

def _safe_json_loads(raw: Optional[str], default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def ensure_conversation_context_table(db_engine: Engine = engine) -> None:
    """Ensures `conversation_contexts` exists cleanly in the target database."""
    try:
        ConversationContext.__table__.create(bind=db_engine, checkfirst=True)
    except Exception:
        pass


def get_conversation_context(
    user_id: str,
    conversation_id: Optional[str],
    db_session=None
) -> Optional[ConversationState]:
    """
    Retrieves structured conversation context strictly scoped to (user_id, conversation_id).
    Returns None if not found or if conversation_id is missing.
    """
    if not user_id or not conversation_id or not str(conversation_id).strip():
        return None

    clean_uid = str(user_id).strip()
    clean_cid = str(conversation_id).strip()[:100]

    ensure_conversation_context_table()
    owns_session = db_session is None
    db = db_session or SessionLocal()
    try:
        row = (
            db.query(ConversationContext)
            .filter(
                ConversationContext.user_id == clean_uid,
                ConversationContext.conversation_id == clean_cid,
            )
            .first()
        )
        if not row:
            return None

        return ConversationState(
            conversation_id=row.conversation_id,
            user_id=row.user_id,
            table_name=row.table_name,
            friendly_name=row.friendly_name or (row.table_name.split("_usr_")[0] if "_usr_" in row.table_name else row.table_name),
            previous_question=row.previous_question,
            resolved_intent=row.resolved_intent,
            metrics=_safe_json_loads(row.metrics_json, []),
            aggregations=_safe_json_loads(row.aggregations_json, []),
            dimensions=_safe_json_loads(row.dimensions_json, []),
            filters=_safe_json_loads(row.filters_json, []),
            date_column=row.date_column,
            date_range=_safe_json_loads(row.date_range_json, None),
            sort_order=row.sort_order,
            limit_value=row.limit_value,
            previous_sql=row.previous_sql,
            result_metadata=_safe_json_loads(row.result_metadata_json, {}),
            previous_result_summary=_safe_json_loads(row.previous_result_summary_json, None),
            visualization_type=row.visualization_type,
            aliases=_safe_json_loads(row.aliases_json, {}),
            turn_count=row.turn_count or 0,
        )
    except Exception:
        return None
    finally:
        if owns_session:
            db.close()


def _sanitize_context_string(text_val: Optional[str]) -> Optional[str]:
    if not text_val:
        return text_val
    redacted, _ = redact_text_for_ai(str(text_val))
    return redacted


def _build_safe_result_metadata(
    records: List[Dict[str, Any]],
    result_type: str,
    policies: Optional[Dict[str, Dict[str, Any]]] = None
) -> Dict[str, Any]:
    """
    Constructs aggregate-only result metadata for conversation memory.
    Strictly excludes raw row records and redacts/omits sensitive/restricted column values.
    """
    policies = policies or {}
    columns = list(records[0].keys()) if records else []
    numeric_cols = []
    label_cols = []

    if records:
        first_row = records[0]
        for col in columns:
            val = first_row.get(col)
            pol = (policies.get(col, {}) or {}).get("policy", "normal")
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                numeric_cols.append(col)
            else:
                # Try numeric parse
                try:
                    if val is not None and str(val).strip() != "":
                        float(str(val).replace(",", ""))
                        numeric_cols.append(col)
                        continue
                except (ValueError, TypeError):
                    pass
                if pol == "normal":
                    label_cols.append(col)

    # Capture safe scalar summary for single-row non-sensitive aggregate comparison ("Compare with previous result")
    safe_scalar_metrics: Dict[str, Any] = {}
    if records and len(records) == 1 and result_type in ("AGGREGATE", "GROUP_AGGREGATE"):
        for col in numeric_cols:
            pol_info = policies.get(col, {}) or {}
            if pol_info.get("policy", "normal") == "normal":
                try:
                    safe_scalar_metrics[col] = float(records[0][col]) if records[0][col] is not None else None
                except (ValueError, TypeError):
                    pass

    return {
        "row_count": len(records),
        "columns": columns,
        "numeric_columns": numeric_cols,
        "label_columns": label_cols,
        "result_type": result_type,
        "scalar_metrics": safe_scalar_metrics,
    }


def save_conversation_context(
    user_id: str,
    conversation_id: Optional[str],
    table_name: str,
    sanitized_question: str,
    generated_sql: str,
    records: List[Dict[str, Any]],
    result_type: str,
    resolved_intent: str = "analytics",
    visualization_type: Optional[str] = None,
    schema_columns: Optional[List[Dict[str, Any]]] = None,
    db_session=None
) -> Optional[ConversationState]:
    """
    Updates and persists structured analytical context after a successful query execution.
    Enforces Privacy Guardian sanitization before storage.
    """
    if not user_id or not conversation_id or not str(conversation_id).strip():
        return None

    clean_uid = str(user_id).strip()
    clean_cid = str(conversation_id).strip()[:100]
    friendly_name = table_name.split("_usr_")[0] if "_usr_" in table_name else table_name

    ensure_conversation_context_table()
    policies = {}
    try:
        policies = get_dataset_column_policies(user_id=clean_uid, table_name=table_name) or {}
    except Exception:
        policies = {}

    extracted = extract_sql_analytical_state(generated_sql, schema_columns=schema_columns)

    # Redact any potential sensitive literal from stored question, SQL, and filters
    safe_question = _sanitize_context_string(sanitized_question)
    safe_sql = _sanitize_context_string(generated_sql)
    safe_filters = []
    for f in extracted.get("filters", []):
        safe_filters.append({
            "column": f.get("column", ""),
            "sql": _sanitize_context_string(f.get("sql", "")) or "",
        })

    result_meta = _build_safe_result_metadata(records, result_type, policies=policies)

    owns_session = db_session is None
    db = db_session or SessionLocal()
    try:
        row = (
            db.query(ConversationContext)
            .filter(
                ConversationContext.user_id == clean_uid,
                ConversationContext.conversation_id == clean_cid,
            )
            .first()
        )

        # Preserve prior scalar metrics snapshot as previous_result_summary for comparison turns
        prev_result_summary = None
        if row and row.table_name == table_name and row.result_metadata_json:
            old_meta = _safe_json_loads(row.result_metadata_json, {})
            if old_meta.get("scalar_metrics"):
                prev_result_summary = {
                    "question": row.previous_question,
                    "scalar_metrics": old_meta.get("scalar_metrics"),
                    "row_count": old_meta.get("row_count"),
                }

        now = get_ist_time()
        if not row:
            row = ConversationContext(
                conversation_id=clean_cid,
                user_id=clean_uid,
                table_name=table_name,
                friendly_name=friendly_name,
                turn_count=1,
                created_at=now,
            )
            db.add(row)
        else:
            if row.table_name != table_name:
                row.turn_count = 1
                prev_result_summary = None
            else:
                row.turn_count = (row.turn_count or 0) + 1
            row.table_name = table_name
            row.friendly_name = friendly_name

        row.previous_question = safe_question
        row.resolved_intent = resolved_intent
        row.metrics_json = json.dumps(extracted.get("metrics", []))
        row.aggregations_json = json.dumps(extracted.get("aggregations", []))
        row.dimensions_json = json.dumps(extracted.get("dimensions", []))
        row.filters_json = json.dumps(safe_filters)
        row.date_column = extracted.get("date_column")
        row.date_range_json = json.dumps(extracted.get("date_range")) if extracted.get("date_range") else None
        row.sort_order = extracted.get("sort_order")
        row.limit_value = extracted.get("limit_value")
        row.previous_sql = safe_sql
        row.result_metadata_json = json.dumps(result_meta)
        row.previous_result_summary_json = json.dumps(prev_result_summary) if prev_result_summary else None
        row.visualization_type = visualization_type or row.visualization_type
        row.aliases_json = json.dumps(extracted.get("aliases", {}))
        row.updated_at = now

        db.commit()
        db.refresh(row)

        return ConversationState(
            conversation_id=row.conversation_id,
            user_id=row.user_id,
            table_name=row.table_name,
            friendly_name=row.friendly_name or friendly_name,
            previous_question=row.previous_question,
            resolved_intent=row.resolved_intent,
            metrics=extracted.get("metrics", []),
            aggregations=extracted.get("aggregations", []),
            dimensions=extracted.get("dimensions", []),
            filters=safe_filters,
            date_column=extracted.get("date_column"),
            date_range=extracted.get("date_range"),
            sort_order=extracted.get("sort_order"),
            limit_value=extracted.get("limit_value"),
            previous_sql=row.previous_sql,
            result_metadata=result_meta,
            previous_result_summary=prev_result_summary,
            visualization_type=row.visualization_type,
            aliases=extracted.get("aliases", {}),
            turn_count=row.turn_count,
        )
    except Exception:
        db.rollback()
        return None
    finally:
        if owns_session:
            db.close()


def clear_conversation_context(
    user_id: str,
    conversation_id: Optional[str] = None,
    db_session=None
) -> bool:
    """
    Clears conversation context strictly scoped to authenticated user_id.
    If conversation_id is provided, deletes only that conversation's context.
    """
    if not user_id:
        return False

    clean_uid = str(user_id).strip()
    ensure_conversation_context_table()
    owns_session = db_session is None
    db = db_session or SessionLocal()
    try:
        q = db.query(ConversationContext).filter(ConversationContext.user_id == clean_uid)
        if conversation_id and str(conversation_id).strip():
            q = q.filter(ConversationContext.conversation_id == str(conversation_id).strip()[:100])
        deleted = q.delete(synchronize_session=False)
        db.commit()
        clear_session_bound_parameters(user_id=clean_uid, conversation_id=conversation_id)
        return deleted > 0
    except Exception:
        db.rollback()
        return False
    finally:
        if owns_session:
            db.close()


# ---------------------------------------------------------------------------
# 2. SQLGlot AST Extraction Helpers
# ---------------------------------------------------------------------------

def _split_where_conjuncts(where_expr: Optional[exp.Expression]) -> List[exp.Expression]:
    if where_expr is None:
        return []
    inner = where_expr.this if isinstance(where_expr, exp.Where) else where_expr
    if isinstance(inner, exp.And):
        return _split_where_conjuncts(inner.left) + _split_where_conjuncts(inner.right)
    return [inner]


def _extract_primary_column_from_expr(expr_node: exp.Expression) -> str:
    cols = list(expr_node.find_all(exp.Column))
    if cols:
        return cols[0].name
    return ""


def _is_birth_date_col(col_name: str) -> bool:
    norm = col_name.lower().strip().replace(" ", "_").replace("-", "_")
    return any(kw in norm for kw in BIRTH_DATE_KEYWORDS)


def extract_sql_analytical_state(
    sql: Optional[str],
    schema_columns: Optional[List[Dict[str, Any]]] = None
) -> Dict[str, Any]:
    """
    Parses a MySQL SELECT/WITH query via SQLGlot AST to extract structured analytical components.
    """
    state: Dict[str, Any] = {
        "metrics": [],
        "aggregations": [],
        "dimensions": [],
        "filters": [],
        "date_column": None,
        "date_range": None,
        "sort_order": None,
        "limit_value": None,
        "aliases": {},
    }
    if not sql or not isinstance(sql, str):
        return state

    schema_date_cols = set()
    if schema_columns:
        for c in schema_columns:
            cname = str(c.get("name", ""))
            ctype = str(c.get("type", "")).lower()
            if any(dt in ctype for dt in ("date", "time", "timestamp")) or (
                any(k in cname.lower() for k in ("date", "_at", "month", "year")) and not _is_birth_date_col(cname)
            ):
                schema_date_cols.add(cname.lower())

    try:
        tree = sqlglot.parse_one(sql, read="mysql")
    except Exception:
        return state

    # Inspect outermost Select (or primary CTE + outer Select)
    main_select = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
    if not main_select:
        return state

    agg_types = (exp.Sum, exp.Avg, exp.Count, exp.Min, exp.Max)
    agg_names_found: List[str] = []
    metrics_found: List[str] = []
    aliases_found: Dict[str, str] = {}
    dimensions_found: List[str] = []

    # Collect GROUP BY expressions across main select
    group_node = main_select.args.get("group")
    group_sqls = set()
    if group_node and getattr(group_node, "expressions", None):
        for g_expr in group_node.expressions:
            g_sql = g_expr.sql(dialect="mysql")
            group_sqls.add(g_sql.lower())
            dimensions_found.append(g_sql)

    # Walk SELECT projections for metrics, aggregations, aliases, and date expressions
    for sel in main_select.selects:
        alias_name = sel.alias_or_name if hasattr(sel, "alias_or_name") else ""
        inner = sel.this if isinstance(sel, exp.Alias) else sel
        inner_sql = inner.sql(dialect="mysql")
        if isinstance(sel, exp.Alias) and sel.alias:
            aliases_found[sel.alias] = inner_sql

        has_agg = any(isinstance(n, agg_types) or isinstance(n, exp.Window) for n in inner.walk())
        if has_agg:
            metrics_found.append(sel.sql(dialect="mysql"))
            for n in inner.walk():
                if isinstance(n, exp.Sum) and "SUM" not in agg_names_found:
                    agg_names_found.append("SUM")
                elif isinstance(n, exp.Avg) and "AVG" not in agg_names_found:
                    agg_names_found.append("AVG")
                elif isinstance(n, exp.Count) and "COUNT" not in agg_names_found:
                    agg_names_found.append("COUNT")
                elif isinstance(n, exp.Min) and "MIN" not in agg_names_found:
                    agg_names_found.append("MIN")
                elif isinstance(n, exp.Max) and "MAX" not in agg_names_found:
                    agg_names_found.append("MAX")
        else:
            # Check if this non-aggregated expression is a dimension referenced by GROUP BY (either by expr or alias)
            if group_node:
                if (alias_name and alias_name.lower() in group_sqls) or inner_sql.lower() in group_sqls:
                    # Replace generic alias in dimensions_found with more informative expression if temporal
                    if alias_name and alias_name.lower() in group_sqls and inner_sql.lower() != alias_name.lower():
                        dimensions_found = [
                            inner_sql if d.lower() == alias_name.lower() else d
                            for d in dimensions_found
                        ]

    # Also check CTEs if outer query wraps CTE metrics (e.g. MoM growth CTE)
    if not metrics_found:
        for agg_node in tree.find_all(agg_types):
            metrics_found.append(agg_node.sql(dialect="mysql"))
            cls_name = type(agg_node).__name__.upper()
            if cls_name not in agg_names_found:
                agg_names_found.append(cls_name)

    # Extract WHERE filters across all SELECT scopes
    filters_found: List[Dict[str, str]] = []
    seen_filter_sql = set()
    for sel_scope in tree.find_all(exp.Select):
        where_node = sel_scope.args.get("where")
        for cond in _split_where_conjuncts(where_node):
            c_sql = cond.sql(dialect="mysql")
            if c_sql not in seen_filter_sql:
                seen_filter_sql.add(c_sql)
                col_name = _extract_primary_column_from_expr(cond)
                filters_found.append({"column": col_name, "sql": c_sql})

    # Detect date column used in query
    date_func_types = tuple(
        getattr(exp, n)
        for n in ("Year", "Month", "Quarter", "Day", "TimeToStr", "StrToTime", "DateTrunc", "Anonymous")
        if hasattr(exp, n)
    )
    date_col_used: Optional[str] = None
    for col_node in tree.find_all(exp.Column):
        cname = col_node.name
        if _is_birth_date_col(cname):
            continue
        parent = col_node.parent
        in_date_func = False
        while parent is not None:
            if date_func_types and isinstance(parent, date_func_types):
                func_name = getattr(parent, "this", "")
                if not isinstance(parent, exp.Anonymous) or str(func_name).upper() in ("DATE_FORMAT", "YEAR", "MONTH", "QUARTER", "DATE"):
                    in_date_func = True
                    break
            parent = parent.parent
        if in_date_func or cname.lower() in schema_date_cols:
            date_col_used = cname
            break

    # Extract ORDER BY
    order_node = main_select.args.get("order")
    sort_order_str = None
    if order_node:
        sort_order_str = ", ".join(o.sql(dialect="mysql") for o in order_node.expressions)

    # Extract LIMIT
    limit_node = main_select.args.get("limit")
    limit_val = None
    if limit_node and getattr(limit_node, "expression", None):
        try:
            limit_val = int(limit_node.expression.this)
        except Exception:
            pass

    state["metrics"] = metrics_found
    state["aggregations"] = agg_names_found
    state["dimensions"] = dimensions_found
    state["filters"] = filters_found
    state["date_column"] = date_col_used
    state["sort_order"] = sort_order_str
    state["limit_value"] = limit_val
    state["aliases"] = aliases_found
    return state


# ---------------------------------------------------------------------------
# 3. Schema Introspection Helpers (Safe, Read-Only, No Sensitive Exposure)
# ---------------------------------------------------------------------------

def get_table_column_details(physical_table: str, db_engine: Engine = engine) -> List[Dict[str, Any]]:
    try:
        insp = inspect(db_engine)
        cols = insp.get_columns(physical_table)
        return [{"name": c["name"], "type": str(c.get("type", ""))} for c in cols]
    except Exception:
        return []


def select_business_event_date_column(
    schema_columns: List[Dict[str, Any]],
    preferred_column: Optional[str] = None
) -> Tuple[Optional[str], bool]:
    """
    Finds a valid business-event date column from schema, strictly excluding birth dates.
    Returns (selected_column, has_only_birth_date).
    """
    has_birth_date = False
    date_candidates: List[Tuple[int, str]] = []

    for col in schema_columns:
        cname = col["name"]
        ctype = str(col.get("type", "")).lower()
        clower = cname.lower()

        if _is_birth_date_col(cname):
            has_birth_date = True
            continue

        is_date_type = any(t in ctype for t in ("date", "time", "timestamp"))
        is_date_name = any(k in clower for k in ("_date", "date_", "created_at", "updated_at", "timestamp")) or clower == "date"

        if is_date_type or is_date_name:
            if preferred_column and clower == preferred_column.lower():
                return cname, False
            # Compute priority rank
            rank = 100
            for idx, kw in enumerate(EVENT_DATE_PRIORITY_KEYWORDS):
                if kw in clower:
                    rank = idx
                    break
            date_candidates.append((rank, cname))

    if not date_candidates:
        return None, has_birth_date

    date_candidates.sort(key=lambda x: x[0])
    return date_candidates[0][1], False


def _match_schema_column_from_phrase(
    phrase: str,
    schema_columns: List[Dict[str, Any]]
) -> Optional[str]:
    """Matches a user phrase like 'product' or 'department' to an actual column in schema."""
    p_lower = phrase.lower().strip()
    p_tokens = set(re.findall(r"[a-z0-9]+", p_lower))
    if not p_tokens:
        return None

    best_col = None
    best_score = 0

    for col in schema_columns:
        cname = col["name"]
        c_lower = cname.lower()
        c_clean = c_lower.replace("_", " ")
        c_tokens = set(re.findall(r"[a-z0-9]+", c_lower))

        score = 0
        if c_lower == p_lower or c_clean == p_lower:
            score = 100
        elif c_clean in p_lower or p_lower in c_clean:
            score = 60
        else:
            overlap = p_tokens & c_tokens
            if overlap:
                score = len(overlap) * 25
            else:
                # Singular/plural fuzzy match (e.g. products -> product_name)
                for pt in p_tokens:
                    pt_sing = pt[:-1] if pt.endswith("s") and len(pt) > 3 else pt
                    for ct in c_tokens:
                        ct_sing = ct[:-1] if ct.endswith("s") and len(ct) > 3 else ct
                        if pt_sing == ct_sing and len(pt_sing) > 2:
                            score = max(score, 20)

        if score > best_score:
            best_score = score
            best_col = cname

    return best_col if best_score >= 20 else None


def _find_matching_categorical_column_for_value(
    value_str: str,
    physical_table: str,
    schema_columns: List[Dict[str, Any]],
    policies: Dict[str, Dict[str, Any]],
    db_engine: Engine = engine
) -> Optional[str]:
    """
    Safely probes non-sensitive string columns in the authorized table using parameterized
    queries to determine which column owns a filter value like 'Bengaluru' or 'Mumbai'.
    """
    clean_val = value_str.strip()
    if not clean_val:
        return None

    safe_tbl = f"`{physical_table.replace('`', '``')}`"
    for col in schema_columns:
        cname = col["name"]
        ctype = str(col.get("type", "")).lower()
        pol = (policies.get(cname, {}) or {}).get("policy", "normal")
        if pol != "normal":
            continue
        if not any(st in ctype for st in ("char", "text", "varchar", "str")):
            continue

        safe_col = f"`{cname.replace('`', '``')}`"
        try:
            with db_engine.connect() as conn:
                hit = conn.execute(
                    text(f"SELECT 1 FROM {safe_tbl} WHERE LOWER({safe_col}) = LOWER(:val) LIMIT 1"),
                    {"val": clean_val}
                ).scalar()
                if hit:
                    return cname
        except Exception:
            continue
    return None


# ---------------------------------------------------------------------------
# 4. Context-Aware Chart Suitability & Visualization Planning
# ---------------------------------------------------------------------------

def _humanize_column_label(col_name: Optional[str]) -> str:
    """Converts a SQL column/alias name into a clean, readable display label."""
    if not col_name:
        return ""
    cleaned = col_name.strip().strip("`").strip('"')
    cleaned = re.sub(r"\s+", " ", cleaned.replace("_", " ")).strip()
    return " ".join(w.capitalize() if w.lower() not in ("pct", "id", "sku", "kpi", "mom", "yoy") else w.upper() for w in cleaned.split())


def _format_kpi_display_value(val: Any) -> str:
    """Formats numeric scalar KPI values cleanly without assuming a specific currency symbol."""
    if val is None:
        return "—"
    if isinstance(val, bool):
        return str(val)
    try:
        num = float(str(val).replace(",", ""))
        if num.is_integer():
            return f"{int(num):,}"
        return f"{num:,.2f}"
    except (ValueError, TypeError):
        return str(val)


def _is_identifier_col_name(col_name: str) -> bool:
    cl = (col_name or "").strip().lower()
    return bool(re.match(r"^(id|.*_id|.*_code|.*_key|zip|zipcode|postal_code|phone|mobile|ssn|pin)$", cl))


def _is_temporal_value_sample(values: List[Any]) -> bool:
    """Detects ISO dates, YYYY-MM months, YYYY-QN quarters, or 4-digit years in non-null sample values."""
    non_null = [str(v).strip() for v in values if v is not None and str(v).strip() != ""]
    if not non_null:
        return False
    date_re = re.compile(
        r"^("
        r"\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2})?)?|"
        r"\d{4}-\d{2}|"
        r"\d{4}-Q[1-4]|"
        r"(19|20)\d{2}"
        r")$"
    )
    matched = sum(1 for s in non_null if date_re.match(s))
    return matched >= max(1, int(0.8 * len(non_null)))


def _parse_temporal_sort_key(val: Any) -> Optional[Tuple[int, ...]]:
    """Returns a chronological tuple key for date/month/quarter/year strings, or None if invalid."""
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    m_iso = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
    if m_iso:
        return (int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
    m_ym = re.match(r"^(\d{4})-(\d{2})$", s)
    if m_ym:
        return (int(m_ym.group(1)), int(m_ym.group(2)), 1)
    m_q = re.match(r"^(\d{4})-Q([1-4])$", s, re.IGNORECASE)
    if m_q:
        return (int(m_q.group(1)), int(m_q.group(2)) * 3, 1)
    m_y = re.match(r"^((?:19|20)\d{2})$", s)
    if m_y:
        return (int(m_y.group(1)), 1, 1)
    return None


def _is_temporal_label_name(col_name: str, sql: Optional[str] = None) -> bool:
    if not col_name:
        return False
    cl = col_name.lower()
    if _is_birth_date_col(cl):
        return False
    if sql and re.search(rf"\b(DATE_FORMAT|YEAR|MONTH|QUARTER|WEEK|DATE)\s*\([^)]*\)\s+AS\s+`?{re.escape(col_name)}`?", sql, re.IGNORECASE):
        return True
    if re.search(r"(amount|revenue|sales|price|cost|salary|count|total|sum|avg|average|min|max|qty|quantity|discount|profit|margin|rate|ratio|pct|score)", cl):
        return False
    temporal_markers = ("date", "month", "year", "quarter", "week", "day", "period", "time", "created_at", "ym")
    return any(m in cl for m in temporal_markers)


def _inspect_result_columns(
    records: List[Dict[str, Any]],
    sql: Optional[str] = None,
    sql_state: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Inspects sample rows across records (not only row 0) to classify numeric measures,
    categorical dimensions, and temporal columns accurately.
    """
    keys = list(records[0].keys())
    sample_rows = records[:50]
    sql_metrics_text = " ".join((sql_state or {}).get("metrics") or []).lower()
    has_agg = bool((sql_state or {}).get("aggregations") or (sql_metrics_text != ""))

    numeric_cols: List[str] = []
    measure_cols: List[str] = []
    non_numeric_cols: List[str] = []
    temporal_cols: List[str] = []

    for k in keys:
        non_null_vals = [r.get(k) for r in sample_rows if r.get(k) is not None and str(r.get(k)).strip() != ""]

        is_num = False
        if non_null_vals:
            parsed_ok = True
            for v in non_null_vals:
                if isinstance(v, bool):
                    parsed_ok = False
                    break
                if isinstance(v, (int, float)):
                    continue
                try:
                    float(str(v).replace(",", ""))
                except (ValueError, TypeError):
                    parsed_ok = False
                    break
            is_num = parsed_ok

        is_temp_name = _is_temporal_label_name(k, sql=sql)
        is_temp_vals = _is_temporal_value_sample(non_null_vals) if not _is_birth_date_col(k) else False

        if is_num:
            # Treat numeric columns as temporal ONLY when SQL explicitly projected a date part
            # (e.g. YEAR(order_date), MONTH(order_date)) OR sample values are 4-digit years with temporal name.
            is_sql_date_part = bool(
                sql and re.search(rf"\b(YEAR|MONTH|QUARTER|WEEK)\s*\([^)]*\)\s+AS\s+`?{re.escape(k)}`?", sql, re.IGNORECASE)
            )
            if is_sql_date_part or (is_temp_name and is_temp_vals):
                temporal_cols.append(k)
                non_numeric_cols.append(k)
                continue

            numeric_cols.append(k)
            is_agg_alias = has_agg and (
                k.lower() in sql_metrics_text
                or any(tok in k.lower() for tok in ("count", "sum", "total", "avg", "average", "min", "max", "rate", "ratio", "margin", "pct"))
            )
            if not _is_identifier_col_name(k) or is_agg_alias:
                measure_cols.append(k)
        else:
            if is_temp_name or is_temp_vals:
                temporal_cols.append(k)
            non_numeric_cols.append(k)

    return {
        "keys": keys,
        "numeric_cols": numeric_cols,
        "measure_cols": measure_cols,
        "non_numeric_cols": non_numeric_cols,
        "temporal_cols": temporal_cols,
    }


def _classify_result_shape(
    sql: Optional[str],
    records: List[Dict[str, Any]],
    question: Optional[str] = None,
    dimensions: Optional[List[str]] = None,
    schema_columns: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Classifies the actual SQL result into one of 6 analytical presentation shapes:
    - scalar_kpi: Single scalar aggregate value (or 1-row single-entity extremum metric)
    - multi_kpi: Single row containing multiple aggregated metrics
    - time_series: Chronological grouped metrics with >= 2 distinct valid time points
    - top_n: Ranked grouped top/bottom-N category comparison
    - categorical_grouped: Aggregated/grouped categorical comparison (>= 2 categories)
    - tabular: Ungrouped records, text-only results, or tables unsuitable for charting
    """
    sql_state = extract_sql_analytical_state(sql or "", schema_columns=schema_columns)
    col_info = _inspect_result_columns(records, sql=sql, sql_state=sql_state)

    keys = col_info["keys"]
    measure_cols = col_info["measure_cols"]
    numeric_cols = col_info["numeric_cols"]
    non_numeric_cols = col_info["non_numeric_cols"]
    temporal_cols = col_info["temporal_cols"]

    sql_dims = dimensions or sql_state.get("dimensions") or []
    sql_aggs = sql_state.get("aggregations") or []
    has_group_by = bool(sql_dims or (sql and re.search(r"\bGROUP\s+BY\b", sql, re.IGNORECASE)))
    is_agg_query = bool(sql_aggs or sql_state.get("metrics") or (sql and re.search(r"\b(COUNT|SUM|AVG|MIN|MAX)\s*\(", sql, re.IGNORECASE)))
    limit_val = sql_state.get("limit_value")
    q_low = (question or "").lower()

    # Select best semantic dimension (label_col) and numeric metric (value_col) — NEVER equal
    label_col = temporal_cols[0] if temporal_cols else (non_numeric_cols[0] if non_numeric_cols else "")
    value_col = next((c for c in measure_cols if c != label_col), "")

    # Case A: Single scalar value (1 row, 1 metric column; OR 1 row extremum with 1 label + 1 metric)
    if len(records) == 1:
        if len(keys) == 1 and numeric_cols:
            col = keys[0]
            val = records[0].get(col)
            return {
                "result_shape": "scalar_kpi",
                "kpis": [{
                    "key": col,
                    "label": _humanize_column_label(col),
                    "value": val,
                    "formatted_value": _format_kpi_display_value(val),
                }],
                "label_col": "",
                "value_col": col,
                "is_temporal": False,
                "valid_time_points": 0,
                "has_duplicate_dates": False,
                "is_agg_query": is_agg_query,
                "has_group_by": has_group_by,
                "limit_val": limit_val,
                "col_info": col_info,
            }

        # Case B: Single row with multiple meaningful aggregated metrics (and NO categorical/ID text cols)
        if len(measure_cols) >= 2 and len(non_numeric_cols) == 0 and (is_agg_query or len(measure_cols) == len(keys)):
            kpis = [
                {
                    "key": c,
                    "label": _humanize_column_label(c),
                    "value": records[0].get(c),
                    "formatted_value": _format_kpi_display_value(records[0].get(c)),
                }
                for c in measure_cols
            ]
            return {
                "result_shape": "multi_kpi",
                "kpis": kpis,
                "label_col": "",
                "value_col": measure_cols[0],
                "is_temporal": False,
                "valid_time_points": 0,
                "has_duplicate_dates": False,
                "is_agg_query": is_agg_query,
                "has_group_by": has_group_by,
                "limit_val": limit_val,
                "col_info": col_info,
            }

        # Single-row grouped extremum (e.g. LIMIT 1 -> 1 label col + 1 metric col) -> scalar highlight KPI
        if len(non_numeric_cols) == 1 and len(measure_cols) == 1 and (is_agg_query or has_group_by):
            lbl = non_numeric_cols[0]
            met = measure_cols[0]
            val = records[0].get(met)
            lbl_val = records[0].get(lbl)
            return {
                "result_shape": "scalar_kpi",
                "kpis": [{
                    "key": met,
                    "label": _humanize_column_label(met),
                    "value": val,
                    "formatted_value": _format_kpi_display_value(val),
                    "subtitle": f"{_humanize_column_label(lbl)}: {lbl_val}",
                }],
                "label_col": lbl,
                "value_col": met,
                "is_temporal": False,
                "valid_time_points": 0,
                "has_duplicate_dates": False,
                "is_agg_query": is_agg_query,
                "has_group_by": has_group_by,
                "limit_val": limit_val,
                "col_info": col_info,
            }

        # Any other single row (e.g. SELECT * ... LIMIT 1 raw record) -> tabular
        return {
            "result_shape": "tabular",
            "kpis": [],
            "label_col": label_col,
            "value_col": value_col,
            "is_temporal": False,
            "valid_time_points": 0,
            "has_duplicate_dates": False,
            "is_agg_query": is_agg_query,
            "has_group_by": has_group_by,
            "limit_val": limit_val,
            "col_info": col_info,
        }

    # Multi-row results: check Case F (Tabular unsuitable for charts) first
    # Raw ungrouped queries like SELECT * FROM orders (no GROUP BY/aggregation, >3 columns or ID-heavy raw rows)
    has_raw_id = any(_is_identifier_col_name(k) for k in keys)
    is_raw_ungrouped = (not has_group_by and not is_agg_query) and (
        len(keys) > 3
        or has_raw_id
        or len(non_numeric_cols) >= 2
        or not label_col
        or not value_col
    )

    if not label_col or not value_col or label_col == value_col or is_raw_ungrouped:
        return {
            "result_shape": "tabular",
            "kpis": [],
            "label_col": label_col,
            "value_col": value_col,
            "is_temporal": False,
            "valid_time_points": 0,
            "has_duplicate_dates": False,
            "is_agg_query": is_agg_query,
            "has_group_by": has_group_by,
            "limit_val": limit_val,
            "col_info": col_info,
        }

    # Inspect temporal suitability if label_col is temporal
    is_temporal_col = label_col in temporal_cols
    valid_time_vals = []
    has_duplicate_dates = False
    if is_temporal_col:
        raw_time_vals = [r.get(label_col) for r in records]
        valid_time_vals = [
            str(v).strip()
            for v in raw_time_vals
            if v is not None and str(v).strip() != "" and (
                _parse_temporal_sort_key(v) is not None or _is_temporal_label_name(label_col, sql=sql)
            )
        ]
        # Distinct valid time points; require >= 2 and no duplicate x-values across rows
        unique_times = set(valid_time_vals)
        has_duplicate_dates = len(valid_time_vals) != len(unique_times)
        if len(unique_times) >= 2 and not has_duplicate_dates:
            return {
                "result_shape": "time_series",
                "kpis": [],
                "label_col": label_col,
                "value_col": value_col,
                "is_temporal": True,
                "valid_time_points": len(unique_times),
                "has_duplicate_dates": False,
                "is_agg_query": is_agg_query,
                "has_group_by": has_group_by,
                "limit_val": limit_val,
                "col_info": col_info,
            }

        # Temporal column had duplicate dates -> prefer categorical breakdown if another categorical column exists
        non_temp_cats = [c for c in non_numeric_cols if c not in temporal_cols]
        if has_duplicate_dates and non_temp_cats and (has_group_by or is_agg_query):
            label_col = non_temp_cats[0]
            is_temporal_col = False
        elif len(set(valid_time_vals)) < 2:
            # Only 1 meaningful time point -> unsuitable for multi-point line/chart
            return {
                "result_shape": "tabular",
                "kpis": [],
                "label_col": label_col,
                "value_col": value_col,
                "is_temporal": True,
                "valid_time_points": len(set(valid_time_vals)),
                "has_duplicate_dates": has_duplicate_dates,
                "is_agg_query": is_agg_query,
                "has_group_by": has_group_by,
                "limit_val": limit_val,
                "col_info": col_info,
            }

    # Case E: Top-N / Bottom-N ranked grouped comparison (e.g. "top 5 products by revenue")
    top_n_q, top_dir_q = _extract_top_n(q_low)
    has_order_by = bool(sql_state.get("sort_order") or (sql and re.search(r"\bORDER\s+BY\b", sql, re.IGNORECASE)))
    is_top_n_sql = (limit_val is not None and 2 <= limit_val <= 25 and has_order_by)
    if (has_group_by or is_agg_query) and (top_n_q is not None or is_top_n_sql):
        sort_dir = "asc" if (top_dir_q == "ASC" or (sql_state.get("sort_order") and "ASC" in sql_state["sort_order"].upper() and "DESC" not in sql_state["sort_order"].upper())) else "desc"
        return {
            "result_shape": "top_n",
            "kpis": [],
            "label_col": label_col,
            "value_col": value_col,
            "is_temporal": False,
            "valid_time_points": 0,
            "has_duplicate_dates": False,
            "is_agg_query": is_agg_query,
            "has_group_by": has_group_by,
            "limit_val": limit_val or top_n_q,
            "sort_direction": sort_dir,
            "col_info": col_info,
        }

    # Case C: Categorical grouped results
    if has_group_by or is_agg_query or (len(keys) == 2 and label_col and value_col):
        return {
            "result_shape": "categorical_grouped",
            "kpis": [],
            "label_col": label_col,
            "value_col": value_col,
            "is_temporal": False,
            "valid_time_points": 0,
            "has_duplicate_dates": False,
            "is_agg_query": is_agg_query,
            "has_group_by": has_group_by,
            "limit_val": limit_val,
            "col_info": col_info,
        }

    return {
        "result_shape": "tabular",
        "kpis": [],
        "label_col": label_col,
        "value_col": value_col,
        "is_temporal": False,
        "valid_time_points": 0,
        "has_duplicate_dates": False,
        "is_agg_query": is_agg_query,
        "has_group_by": has_group_by,
        "limit_val": limit_val,
        "col_info": col_info,
    }


def validate_and_build_visualization_plan(
    sql: Optional[str],
    records: List[Dict[str, Any]],
    requested_chart_type: Optional[str] = None,
    dimensions: Optional[List[str]] = None,
    schema_columns: Optional[List[Dict[str, Any]]] = None,
    question: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Classifies query results by shape (scalar_kpi, multi_kpi, categorical_grouped,
    time_series, top_n, tabular) and selects an intelligent visualization plan:
    - Prevents bogus axis-self charts on single scalar or multi-KPI aggregates.
    - Recommends clean KPI cards for Case A/B, line charts for valid Case D time series,
      horizontal bar charts for Case E Top-N or high-cardinality categories,
      bar charts for Case C categorical comparisons, and tables for Case F raw records.
    - Prevents time-series charts on birth dates or unordered nominal categories.
    """
    dimensions = dimensions or []
    chart_requests = ("bar", "horizontal_bar", "line", "pie")

    if not records:
        return {
            "result_shape": "empty",
            "presentation_mode": "table",
            "chart_type": "table",
            "recommended_tab": "table",
            "is_suitable": False if requested_chart_type in chart_requests else True,
            "unsuitable_reason": "No records were returned to visualize." if requested_chart_type in chart_requests else None,
            "suggested_alternative": "Broaden or remove filters to retrieve matching records." if requested_chart_type in chart_requests else None,
            "chronological": False,
            "kpis": [],
        }

    cls = _classify_result_shape(
        sql=sql,
        records=records,
        question=question,
        dimensions=dimensions,
        schema_columns=schema_columns,
    )
    shape = cls["result_shape"]
    label_col = cls["label_col"]
    value_col = cls["value_col"]
    is_temporal = cls["is_temporal"]
    kpis = cls["kpis"]

    # Detect DOB misuse in SQL or dimension/label column
    uses_dob = _is_birth_date_col(label_col) or any(_is_birth_date_col(d) for d in dimensions)
    if not uses_dob and sql:
        for bkw in BIRTH_DATE_KEYWORDS:
            if re.search(rf"\b{re.escape(bkw)}\b", sql, re.IGNORECASE) and requested_chart_type == "line":
                uses_dob = True
                break

    if uses_dob and (requested_chart_type == "line" or (sql and re.search(r"\b(DATE_FORMAT|YEAR|MONTH|GROUP BY)\b", sql, re.IGNORECASE))):
        event_col, _ = select_business_event_date_column(schema_columns or [])
        alt = (
            f"Use a bar chart for categorical comparisons or group by a business-event date column such as '{event_col}'."
            if event_col else
            "Use a bar chart grouped by a categorical business dimension instead of a birth date."
        )
        return {
            "result_shape": "tabular",
            "presentation_mode": "table",
            "chart_type": "table",
            "recommended_tab": "table",
            "is_suitable": False,
            "unsuitable_reason": f"Birth date column ('{label_col}') represents a static personal attribute rather than a business event, so it is unsuitable for trend visualization.",
            "suggested_alternative": alt,
            "x_key": None,
            "y_key": None,
            "label_key": label_col or None,
            "value_key": value_col or None,
            "chronological": False,
            "kpis": [],
        }

    # Explicit table request
    if requested_chart_type == "table":
        return {
            "result_shape": shape,
            "presentation_mode": "table",
            "chart_type": "table",
            "recommended_tab": "table",
            "is_suitable": True,
            "unsuitable_reason": None,
            "suggested_alternative": None,
            "x_key": value_col if shape == "top_n" else (label_col or None),
            "y_key": label_col if shape == "top_n" else (value_col or None),
            "label_key": label_col or None,
            "value_key": value_col or None,
            "chronological": is_temporal,
            "kpis": kpis,
        }

    # Case A & B: Scalar KPI or Multi-Metric KPI -> NEVER build a bar/line/pie chart!
    if shape in ("scalar_kpi", "multi_kpi"):
        unsuitable_msg = (
            "A single scalar summary metric cannot be meaningfully plotted as a chart."
            if shape == "scalar_kpi" else
            "Single-row multi-metric summaries are best presented as KPI cards rather than an axis chart."
        )
        return {
            "result_shape": shape,
            "presentation_mode": "kpi",
            "chart_type": "kpi",
            "recommended_tab": "kpi",
            "is_suitable": False,
            "unsuitable_reason": unsuitable_msg,
            "suggested_alternative": "Break down the metric by a category or time period (for example, 'Show it month-wise' or 'Show the same by category') before charting.",
            "x_key": None,
            "y_key": None,
            "label_key": label_col or None,
            "value_key": value_col or None,
            "chronological": False,
            "kpis": kpis,
            "title": kpis[0]["label"] if len(kpis) == 1 else "Key Metrics Summary",
        }

    # Case F: Unsuitable tabular results -> NEVER auto-chart; reject explicit chart requests cleanly
    if shape == "tabular":
        if not value_col:
            reason = "The current query results do not include a numeric metric column required for charting."
            alt = "Aggregate a numeric column or count records by a grouping dimension first."
        elif cls["is_temporal"] and cls["valid_time_points"] < 2:
            reason = "At least two valid, distinct time periods are required to render a time-series chart."
            alt = "Broaden the date range so multiple chronological periods are returned."
        else:
            reason = "These ungrouped tabular records are best inspected in Table View rather than an aggregate chart."
            alt = "Summarize or group the records by a category or time period before visualizing as a chart."

        return {
            "result_shape": "tabular",
            "presentation_mode": "table",
            "chart_type": "table",
            "recommended_tab": "table",
            "is_suitable": False,
            "unsuitable_reason": reason if requested_chart_type in chart_requests else None,
            "suggested_alternative": alt if requested_chart_type in chart_requests else None,
            "x_key": None,
            "y_key": None,
            "label_key": label_col or None,
            "value_key": value_col or None,
            "chronological": False,
            "kpis": [],
        }

    # Chartable shapes: time_series, top_n, categorical_grouped
    lbl_title = _humanize_column_label(label_col)
    val_title = _humanize_column_label(value_col)

    # Explicit chart request validation on chartable shapes
    if requested_chart_type in chart_requests:
        if requested_chart_type == "line":
            if not is_temporal or cls["valid_time_points"] < 2 or cls["has_duplicate_dates"]:
                return {
                    "result_shape": shape,
                    "presentation_mode": "chart",
                    "chart_type": "bar",
                    "recommended_tab": "table",
                    "is_suitable": False,
                    "unsuitable_reason": f"A line graph is intended for continuous or chronological time-series data, which can be misleading for unordered categories like '{label_col}'.",
                    "suggested_alternative": "A bar chart is recommended for comparing unordered categories.",
                    "x_key": label_col,
                    "y_key": value_col,
                    "label_key": label_col,
                    "value_key": value_col,
                    "x_label": lbl_title,
                    "y_label": val_title,
                    "title": f"{val_title} by {lbl_title}",
                    "chronological": False,
                    "kpis": [],
                }
            return {
                "result_shape": "time_series",
                "presentation_mode": "chart",
                "chart_type": "line",
                "recommended_tab": "chart",
                "is_suitable": True,
                "unsuitable_reason": None,
                "suggested_alternative": None,
                "x_key": label_col,
                "y_key": value_col,
                "label_key": label_col,
                "value_key": value_col,
                "x_label": lbl_title,
                "y_label": val_title,
                "title": f"{val_title} Over Time ({lbl_title})",
                "chronological": True,
                "sort_direction": "asc",
                "kpis": [],
            }

        if requested_chart_type == "pie":
            has_negative = False
            for r in records:
                try:
                    if float(str(r.get(value_col, 0)).replace(",", "")) < 0:
                        has_negative = True
                        break
                except Exception:
                    pass
            if len(records) > 8 or has_negative:
                reason = (
                    "Pie charts cannot display negative metric values accurately."
                    if has_negative else
                    f"A pie chart is hard to read with {len(records)} categories."
                )
                return {
                    "result_shape": shape,
                    "presentation_mode": "chart",
                    "chart_type": "bar",
                    "recommended_tab": "table",
                    "is_suitable": False,
                    "unsuitable_reason": reason,
                    "suggested_alternative": "A bar chart is recommended for clear comparison across many categories or negative values.",
                    "x_key": label_col,
                    "y_key": value_col,
                    "label_key": label_col,
                    "value_key": value_col,
                    "x_label": lbl_title,
                    "y_label": val_title,
                    "title": f"{val_title} by {lbl_title}",
                    "chronological": False,
                    "kpis": [],
                }
            return {
                "result_shape": shape,
                "presentation_mode": "chart",
                "chart_type": "pie",
                "recommended_tab": "chart",
                "is_suitable": True,
                "unsuitable_reason": None,
                "suggested_alternative": None,
                "x_key": label_col,
                "y_key": value_col,
                "label_key": label_col,
                "value_key": value_col,
                "x_label": lbl_title,
                "y_label": val_title,
                "title": f"{val_title} Share by {lbl_title}",
                "chronological": False,
                "kpis": [],
            }

        if requested_chart_type == "horizontal_bar":
            return {
                "result_shape": shape,
                "presentation_mode": "chart",
                "chart_type": "horizontal_bar",
                "recommended_tab": "chart",
                "is_suitable": True,
                "unsuitable_reason": None,
                "suggested_alternative": None,
                "x_key": value_col,
                "y_key": label_col,
                "label_key": label_col,
                "value_key": value_col,
                "x_label": val_title,
                "y_label": lbl_title,
                "title": f"{val_title} by {lbl_title}",
                "chronological": False,
                "sort_direction": cls.get("sort_direction", "desc"),
                "max_display_items": 12,
                "kpis": [],
            }

        # Explicit Bar chart
        return {
            "result_shape": shape,
            "presentation_mode": "chart",
            "chart_type": "bar",
            "recommended_tab": "chart",
            "is_suitable": True,
            "unsuitable_reason": None,
            "suggested_alternative": None,
            "x_key": label_col,
            "y_key": value_col,
            "label_key": label_col,
            "value_key": value_col,
            "x_label": lbl_title,
            "y_label": val_title,
            "title": f"{val_title} by {lbl_title}",
            "chronological": is_temporal,
            "max_display_items": 12 if len(records) > 12 else None,
            "kpis": [],
        }

    # Automatic Intelligent Chart Selection (when no explicit chart type was requested)
    # Case D: Valid multi-point Time Series -> Line chart
    if shape == "time_series":
        return {
            "result_shape": "time_series",
            "presentation_mode": "chart",
            "chart_type": "line",
            "recommended_tab": "chart",
            "is_suitable": True,
            "unsuitable_reason": None,
            "suggested_alternative": None,
            "x_key": label_col,
            "y_key": value_col,
            "label_key": label_col,
            "value_key": value_col,
            "x_label": lbl_title,
            "y_label": val_title,
            "title": f"{val_title} Over Time ({lbl_title})",
            "chronological": True,
            "sort_direction": "asc",
            "kpis": [],
        }

    # Case E: Top-N / Bottom-N ranked comparison -> Horizontal Bar chart (category on Y, measure on X)
    if shape == "top_n":
        return {
            "result_shape": "top_n",
            "presentation_mode": "chart",
            "chart_type": "horizontal_bar",
            "recommended_tab": "chart",
            "is_suitable": True,
            "unsuitable_reason": None,
            "suggested_alternative": None,
            "x_key": value_col,
            "y_key": label_col,
            "label_key": label_col,
            "value_key": value_col,
            "x_label": val_title,
            "y_label": lbl_title,
            "title": f"Top {len(records)} {lbl_title} by {val_title}" if cls.get("sort_direction", "desc") == "desc" else f"Bottom {len(records)} {lbl_title} by {val_title}",
            "chronological": False,
            "sort_direction": cls.get("sort_direction", "desc"),
            "max_display_items": 12,
            "kpis": [],
        }

    # Case C: Categorical grouped results -> Bar chart by default; Horizontal bar for many categories (> 10)
    many_categories = len(records) > 10
    if many_categories:
        return {
            "result_shape": "categorical_grouped",
            "presentation_mode": "chart",
            "chart_type": "horizontal_bar",
            "recommended_tab": "chart",
            "is_suitable": True,
            "unsuitable_reason": None,
            "suggested_alternative": None,
            "x_key": value_col,
            "y_key": label_col,
            "label_key": label_col,
            "value_key": value_col,
            "x_label": val_title,
            "y_label": lbl_title,
            "title": f"{val_title} by {lbl_title}",
            "chronological": False,
            "sort_direction": "desc",
            "max_display_items": 12,
            "kpis": [],
        }

    return {
        "result_shape": "categorical_grouped",
        "presentation_mode": "chart",
        "chart_type": "bar",
        "recommended_tab": "chart",
        "is_suitable": True,
        "unsuitable_reason": None,
        "suggested_alternative": None,
        "x_key": label_col,
        "y_key": value_col,
        "label_key": label_col,
        "value_key": value_col,
        "x_label": lbl_title,
        "y_label": val_title,
        "title": f"{val_title} by {lbl_title}",
        "chronological": False,
        "kpis": [],
    }


# ---------------------------------------------------------------------------
# 5. Follow-Up Classification & Context Resolution Engine
# ---------------------------------------------------------------------------

def _extract_top_n(q_lower: str) -> Tuple[Optional[int], Optional[str]]:
    """Extracts Top/Bottom N count and direction ('DESC' or 'ASC')."""
    m = re.search(
        r"\b(top|bottom|highest|lowest|first|last)\s+(\d+|one|two|three|four|five|six|seven|eight|nine|ten|fifteen|twenty|fifty)\b",
        q_lower,
    )
    if not m:
        return None, None
    kind = m.group(1)
    num_tok = m.group(2)
    n = int(num_tok) if num_tok.isdigit() else WORD_TO_INT.get(num_tok)
    if not n or n <= 0:
        return None, None
    direction = "ASC" if kind in ("bottom", "lowest", "last") else "DESC"
    return n, direction


def _detect_requested_chart_type(q_lower: str) -> Optional[str]:
    if re.search(r"\bhorizontal\s+bar(\s*(chart|graph|plot))?\b", q_lower):
        return "horizontal_bar"
    if re.search(r"\b(line\s*(chart|graph|plot)|trend\s*(line|chart|graph))\b", q_lower):
        return "line"
    if re.search(r"\b(bar\s*(chart|graph|plot)|column\s*(chart|graph))\b", q_lower):
        return "bar"
    if re.search(r"\b(pie\s*(chart|graph)|donut\s*(chart|graph))\b", q_lower):
        return "pie"
    if re.search(r"\b(table\s*view|as\s+a?\s*table|show\s+table)\b", q_lower):
        return "table"
    return None


def _is_pure_chart_switch(q_lower: str, requested_chart: Optional[str]) -> bool:
    if not requested_chart:
        return False
    # Check if user ALSO asks to change grouping, filters, sorting, or top-N
    has_analytical_change = bool(
        re.search(r"\b(by\s+[a-z_]+|for\s+each|month[- ]?wise|yearly|filter|only|top\s+\d+|top\s+[a-z]+|sort|where)\b", q_lower)
    )
    # Exceptions: "display it as a bar chart", "change the chart to a bar chart", "show it as a line graph"
    if has_analytical_change:
        return False
    return True


def _is_ambiguous_vague_followup(q_lower: str) -> bool:
    stripped = re.sub(r"[?.!,]+$", "", q_lower.strip())
    vague_phrases = {
        "filter it", "now filter it", "change it", "modify it", "update it",
        "group it", "sort it", "break it down", "what about the other one",
        "compare them", "compare it", "show more", "details", "show details",
        "filter", "sort", "group",
    }
    if stripped in vague_phrases:
        return True
    if re.match(r"^(now\s+)?(filter|change|group|sort|break\s+down)\s+(it|this|that|them)$", stripped):
        return True
    return False


def _has_anaphora_reference(q_lower: str) -> bool:
    """
    Returns True when the question contains explicit linguistic references to a prior
    query or result (e.g. 'it', 'the same', 'those', 'previous result', 'instead').
    """
    if re.search(r"\b(it|its|the same|same|those|these|above|previous result|previous one|instead)\b", q_lower):
        return True
    # Standalone pronoun 'this' / 'that' referencing prior output (not 'this month', 'this dataset')
    if re.search(r"\b(compare|filter|sort|group|plot|visualize|show|change|convert)\s+(this|that)\b", q_lower):
        return True
    return False


def _extract_question_signals(
    q_lower: str,
    schema_cols: List[Dict[str, Any]]
) -> Dict[str, Any]:
    """
    Extracts semantic intent signals (aggregations, numeric metric columns,
    grouping dimensions, temporal markers, and filter/sort/limit modifiers) from
    an incoming question relative to the active schema.
    """
    has_anaphora = _has_anaphora_reference(q_lower)

    aggregations: Set[str] = set()
    if re.search(r"\b(average|avg|mean)\b", q_lower):
        aggregations.add("AVG")
    if re.search(r"\b(total|sum)\b", q_lower):
        aggregations.add("SUM")
    if re.search(r"\b(count|how many|number of)\b", q_lower):
        aggregations.add("COUNT")
    if re.search(r"\b(maximum|max)\b", q_lower):
        aggregations.add("MAX")
    if re.search(r"\b(minimum|min)\b", q_lower):
        aggregations.add("MIN")

    # Separate dimension-introducing clauses ('by X', 'for each X', 'per X', 'which X has/had')
    dim_phrases: List[str] = []
    for m in re.finditer(r"\b(?:for\s+each|per|by|across|group(?:ed)?\s+by)\s+([a-z0-9_\s]+?)(?:\s+(?:with|where|only|in|from|and|as|sorted|ordered|top|limit)|[?.!]|$)", q_lower):
        phrase = m.group(1).strip()
        if phrase and phrase not in ("highest to lowest", "lowest to highest", "asc", "desc"):
            dim_phrases.append(phrase)

    which_match = re.search(r"\bwhich\s+([a-z0-9_]+)\s+(?:had|has|was|is)\b", q_lower)
    which_subject = which_match.group(1).strip() if which_match else None
    if which_subject and which_subject not in ("one",):
        dim_phrases.append(which_subject)

    # Identify schema metric/numeric columns mentioned outside pure grouping phrases
    q_without_dims = re.sub(r"\b(?:for\s+each|per|by|across|group(?:ed)?\s+by)\s+[a-z0-9_]+", " ", q_lower)
    q_tokens = set(re.findall(r"[a-z0-9_]+", q_without_dims))
    # Add singularized tokens
    for tok in list(q_tokens):
        if tok.endswith("s") and len(tok) > 3:
            q_tokens.add(tok[:-1])

    metric_cols: List[str] = []
    numeric_types = ("int", "decimal", "numeric", "float", "double", "real", "bigint", "smallint")
    for col in schema_cols:
        cname = col["name"]
        clower = cname.lower()
        ctype = str(col.get("type", "")).lower()
        # Skip generic IDs when identifying measures
        if clower in ("id", "order_id", "customer_id", "user_id") or clower.endswith("_id"):
            continue
        is_num = any(nt in ctype for nt in numeric_types)
        if not is_num:
            continue
        c_tokens = set(re.findall(r"[a-z0-9]+", clower))
        if clower in q_without_dims or clower.replace("_", " ") in q_without_dims or (c_tokens & q_tokens):
            metric_cols.append(cname)

    # Also detect common conceptual metric nouns if schema column uses alias (e.g. 'revenue' -> 'total_amount')
    for m_word in ("revenue", "sales", "salary", "quantity", "amount", "discount", "profit", "cost", "price", "score"):
        if re.search(rf"\b{m_word}\b", q_without_dims) and not any(m_word in mc.lower() for mc in metric_cols):
            metric_cols.append(m_word)

    # Check if dimension phrases match schema columns or temporal units
    temporal_units = {"month", "months", "monthly", "year", "years", "yearly", "quarter", "quarters", "quarterly", "week", "weekly", "day", "daily"}
    matched_dims: List[str] = []
    has_temporal_dim = bool(re.search(r"\b(month[- ]?wise|monthly|year[- ]?wise|yearly|quarter[- ]?wise|quarterly|week[- ]?wise|weekly|day[- ]?wise|daily|by\s+month|by\s+year|which\s+month|which\s+year)\b", q_lower))
    has_non_temporal_dim = False
    for dp in dim_phrases:
        dp_words = set(dp.split())
        if dp_words & temporal_units:
            has_temporal_dim = True
            continue
        col_match = _match_schema_column_from_phrase(dp, schema_cols)
        if col_match:
            matched_dims.append(col_match)
            has_non_temporal_dim = True
        elif dp and dp not in ("highest to lowest", "lowest to highest"):
            has_non_temporal_dim = True

    return {
        "has_anaphora": has_anaphora,
        "aggregations": aggregations,
        "metric_cols": metric_cols,
        "matched_dims": matched_dims,
        "has_temporal_dim": has_temporal_dim,
        "has_non_temporal_dim": has_non_temporal_dim,
        "has_explicit_dim": bool(matched_dims or has_temporal_dim or has_non_temporal_dim),
        "has_explicit_metric": bool(aggregations or metric_cols),
        "which_subject": which_subject,
    }


def _has_followup_markers(q_lower: str) -> bool:
    patterns = [
        r"\b(it|its|the same|same|those|these|above|previous result|previous one|instead)\b",
        r"\b(compare|filter|sort|group|plot|visualize|show|change|convert)\s+(this|that)\b",
        r"\b(month[- ]?wise|monthly|year[- ]?wise|yearly|quarter[- ]?wise|quarterly|week[- ]?wise|weekly|day[- ]?wise|daily)\b",
        r"^(show|break\s*down|group|split|view|display|compare)?\s*(the\s+same\s+)?(for\s+each|per|by|across)\b",
        r"\bfor each\b",
        r"^(now\s+)?(filter|only|just|exclude|without|remove|clear|drop|reset)\b",
        r"^(show|display|view|give|include|keep)\s+(only|just)\b",
        r"\bonly\s+(for|in|from|the)\b",
        r"^(sort|order|rank|arrange)\b",
        r"\b(highest\s+to\s+lowest|lowest\s+to\s+highest|descending|ascending)\b",
        r"^(show|display)?\s*(only\s+)?(the\s+)?(top|bottom|first|last)\s+(\d+|one|two|three|four|five|six|seven|eight|nine|ten|fifteen|twenty)\b",
        r"\bwhich\s+(month|year|quarter|day|one)\s+(had|has|was|is)\s+(the\s+)?(highest|lowest|most|least|best|worst)\b",
        r"\bcompare\s+(it|this|that)?\s*with\s+(the\s+)?previous\b",
        r"\b(what|how)\s+about\b",
        r"\b(previous|last)\s+(month|year|quarter|week|result)\b",
        r"\b(line\s*(chart|graph)|bar\s*(chart|graph)|pie\s*(chart|graph))\b",
    ]
    return any(re.search(p, q_lower) for p in patterns)


def _is_explicitly_independent(q_lower: str) -> bool:
    """
    Detects clearly standalone questions when no prior context exists or when phrased
    as complete standalone interrogatives without anaphora.
    """
    if _has_anaphora_reference(q_lower):
        return False

    standalone_starts = (
        "how many ", "how much ", "list all ", "list ", "get all ",
        "what is the total ", "what is the average ", "what is the avg ",
        "what is the sum ", "what is the count ", "what is the max ",
        "what is the min ", "what are the ", "count all ", "find all ",
        "calculate the ", "show all ",
    )
    if q_lower.startswith(standalone_starts):
        return True

    # "Which <entity> has/had..." is standalone unless asking about a temporal extremum
    m_which = re.match(r"^which\s+([a-z0-9_]+)\b", q_lower)
    if m_which and m_which.group(1) not in ("month", "year", "quarter", "day", "week", "one"):
        return True
    return False


def _classify_against_context(
    q_lower: str,
    ctx: ConversationState,
    signals: Dict[str, Any],
    requested_chart: Optional[str],
) -> Tuple[str, str]:
    """
    Classifies an incoming question as 'INDEPENDENT' or 'FOLLOW_UP' relative to ctx
    using semantic comparison of aggregations, metrics, dimensions, and anaphora.
    Returns (classification, reason).
    """
    # 1. Pure chart switch -> FOLLOW_UP
    if _is_pure_chart_switch(q_lower, requested_chart):
        return "FOLLOW_UP", "Pure chart visualization switch referencing current results"

    # 2. Explicit anaphora ("it", "the same", "instead", etc.) -> FOLLOW_UP
    if signals["has_anaphora"]:
        return "FOLLOW_UP", "Explicit anaphoric back-reference to previous turn"

    # 3. Incomplete elliptical modifiers lacking a new analytical objective -> FOLLOW_UP
    is_elliptical_filter = bool(
        re.search(r"^(now\s+)?(filter|only|just|exclude|without|remove|clear|drop|reset)\b", q_lower)
        or re.search(r"^(show|display|view|keep)\s+(only|just)\b", q_lower)
        or re.search(r"\b(remove|clear|reset|drop)\b.*\bfilter", q_lower)
    )
    if is_elliptical_filter and not signals["aggregations"] and not signals["metric_cols"]:
        return "FOLLOW_UP", "Filter modification without a new analytical objective"

    if re.search(r"^(sort|order|rank|arrange)\b|\b(highest\s+to\s+lowest|lowest\s+to\s+highest|descending|ascending)\b", q_lower) and not signals["has_explicit_metric"]:
        return "FOLLOW_UP", "Sorting modifier without new metric"

    if re.search(r"^(show|display)?\s*(only\s+)?(the\s+)?(top|bottom|first|last)\s+(\d+|one|two|three|four|five|six|seven|eight|nine|ten|fifteen|twenty)\b", q_lower) and not signals["has_explicit_metric"]:
        return "FOLLOW_UP", "Top/Bottom-N slice modifier preserving previous metric and grouping"

    if re.search(r"\b(what|how)\s+about\b|\bcompare\s+with\s+(the\s+)?previous\b|\b(previous|last)\s+(month|year|quarter|week|result)\b", q_lower):
        return "FOLLOW_UP", "Period shift or comparison referencing previous analysis"

    # Bare grouping modifier with NO metric named (e.g. "Month-wise.", "By department.", "For each product.")
    if signals["has_explicit_dim"] and not signals["has_explicit_metric"] and not signals["which_subject"]:
        return "FOLLOW_UP", "Grouping dimension modifier without new metric"

    # 4. Semantic divergence check -> INDEPENDENT when analytical objective changes!
    prev_aggs = {a.upper() for a in (ctx.aggregations or [])}
    prev_metrics_str = " ".join(ctx.metrics or []).lower()
    prev_q_lower = (ctx.previous_question or "").lower()
    prev_dims_str = " ".join(ctx.dimensions or []).lower()

    # 4a. Different aggregation function (e.g., COUNT -> AVG, AVG -> COUNT, SUM -> COUNT)
    if signals["aggregations"] and prev_aggs and not (signals["aggregations"] & prev_aggs):
        return "INDEPENDENT", f"New aggregation {sorted(signals['aggregations'])} differs from previous {sorted(prev_aggs)}"

    # 4b. Different metric column/concept introduced (e.g., revenue -> quantity, count -> quantity)
    if signals["metric_cols"]:
        new_metrics = []
        for mc in signals["metric_cols"]:
            mc_low = mc.lower()
            in_prev = (mc_low in prev_metrics_str) or (mc_low in prev_q_lower)
            if not in_prev:
                new_metrics.append(mc)
        if new_metrics and (len(new_metrics) == len(signals["metric_cols"])):
            return "INDEPENDENT", f"Introduces new metric(s) {new_metrics} distinct from previous context"

    # 4c. Temporal extremum over SAME metric & temporal dimension -> FOLLOW_UP
    # (e.g. "What is the total revenue?" -> "Show it month-wise." -> "Which month had the highest revenue?")
    if signals["which_subject"] in ("month", "year", "quarter", "day", "week"):
        if not signals["aggregations"] or not prev_aggs or (signals["aggregations"] & prev_aggs):
            return "FOLLOW_UP", "Temporal extremum query preserving active metric"

    # 4d. Self-contained query with BOTH metric/aggregation AND a non-temporal dimension -> INDEPENDENT
    # (e.g. "Show revenue by product" after "Show revenue by month",
    #  "Which product has the highest average quantity per order?" after "Count orders by order_id")
    if signals["has_explicit_metric"] and (signals["has_non_temporal_dim"] or signals["which_subject"]):
        # Only keep as follow-up if it explicitly shares the EXACT same non-temporal dimension or has anaphora
        return "INDEPENDENT", "Self-contained analytical request specifying its own metric and dimension"

    # 4e. Explicit standalone question (e.g. "How many employees...", "What is the total...")
    if _is_explicitly_independent(q_lower):
        return "INDEPENDENT", "Standalone complete analytical question"

    if not _has_followup_markers(q_lower):
        return "INDEPENDENT", "No follow-up markers detected"

    return "FOLLOW_UP", "Contextual follow-up marker matched"


def _format_context_summary_for_prompt(
    prev_state: ConversationState,
    preserved_metrics: List[str],
    preserved_dimensions: List[str],
    preserved_filters: List[Dict[str, str]],
    sort_order: Optional[str],
    limit_value: Optional[int],
    date_column: Optional[str],
    change_instruction: str,
) -> str:
    """Builds a structured, privacy-sanitized context block for the SQL generator prompt."""
    lines = [
        f"Previous Sanitized Question: {prev_state.previous_question or 'N/A'}",
        f"Previous Friendly SQL: {prev_state.previous_sql or 'N/A'}",
        f"Preserved Metrics / Aggregations: {', '.join(preserved_metrics) if preserved_metrics else 'None'}",
        f"Grouping Dimensions: {', '.join(preserved_dimensions) if preserved_dimensions else 'None'}",
        f"Active Filters: {', '.join(f['sql'] for f in preserved_filters) if preserved_filters else 'None'}",
        f"Date Column: {date_column or 'None'}",
        f"Sort Order: {sort_order or 'None'}",
        f"Limit: {limit_value if limit_value is not None else 'None'}",
        f"Requested Follow-up Action: {change_instruction}",
    ]
    if prev_state.previous_result_summary and prev_state.previous_result_summary.get("scalar_metrics"):
        lines.append(
            f"Previous Turn Aggregate Summary: {json.dumps(prev_state.previous_result_summary)}"
        )
    return "\n".join(lines)


def resolve_conversational_request(
    user_id: str,
    conversation_id: Optional[str],
    sanitized_question: str,
    active_table: str,
    active_chart_type: Optional[str] = None,
    db_engine: Engine = engine
) -> ResolvedAnalyticsRequest:
    """
    Core Context Resolution Engine (Issue 19):
    1. Loads prior ConversationState for (user_id, conversation_id).
    2. Checks dataset compatibility (resets stale state if user switched datasets).
    3. Distinguishes independent questions from follow-up modifications.
    4. Handles chart-only follow-ups + semantic chart validation.
    5. Resolves metrics, dimensions, filters (add/replace/remove without duplication),
       sorting, top-N, and period comparisons cleanly.
    6. Returns clear clarification prompt when context is insufficient or ambiguous.
    """
    clean_q = (sanitized_question or "").strip()
    q_lower = clean_q.lower()
    schema_cols = get_table_column_details(active_table, db_engine=db_engine)
    schema_col_names = [c["name"] for c in schema_cols if c["name"].lower() != "id"]

    ctx = get_conversation_context(user_id=user_id, conversation_id=conversation_id)

    # Dataset switch safety check: do not inherit incompatible metrics, filters, or tables
    if ctx and ctx.table_name != active_table:
        ctx = None

    requested_chart = _detect_requested_chart_type(q_lower)

    # 1. Check ambiguous vague follow-ups immediately
    if _is_ambiguous_vague_followup(q_lower):
        sample_opts = [f"Group by {c}" for c in schema_col_names[:3]]
        dbg = _log_context_resolution_debug(
            classification="FOLLOW_UP",
            previous_intent=ctx.resolved_intent if ctx else None,
            detected_intent="clarification_required",
            preserved_fields=[],
            modified_fields=[],
            resolved_question=clean_q,
            reason="Ambiguous vague follow-up phrase",
        )
        return ResolvedAnalyticsRequest(
            is_followup=True,
            resolved_question=clean_q,
            needs_clarification=True,
            clarification_prompt=(
                "Your follow-up is a bit too general to apply safely. "
                "Please specify which column, filter value, or sorting order you would like to use."
            ),
            clarification_options=sample_opts,
            clarification_context={
                "type": "conversational_ambiguity",
                "user_id": user_id,
                "active_table": active_table,
                "conversation_id": conversation_id,
                "original_question": clean_q,
            },
            classification="FOLLOW_UP",
            debug_info=dbg,
        )

    signals = _extract_question_signals(q_lower, schema_cols)

    # 2. If NO prior context exists in this conversation
    if not ctx or not ctx.previous_sql:
        needs_prior_ctx = signals["has_anaphora"] or (
            _has_followup_markers(q_lower)
            and not signals["has_explicit_metric"]
            and not _is_explicitly_independent(q_lower)
        )
        if needs_prior_ctx:
            dbg = _log_context_resolution_debug(
                classification="FOLLOW_UP",
                previous_intent=None,
                detected_intent="clarification_missing_context",
                preserved_fields=[],
                modified_fields=[],
                resolved_question=clean_q,
                reason="Follow-up marker detected without prior conversation context",
            )
            return ResolvedAnalyticsRequest(
                is_followup=True,
                resolved_question=clean_q,
                needs_clarification=True,
                clarification_prompt=(
                    "There is no previous analytical result in this conversation to reference. "
                    "Please tell me which metric or column you would like to analyze first."
                ),
                clarification_options=[
                    f"Show total records in {active_table.split('_usr_')[0]}",
                    *(f"Count by {c}" for c in schema_col_names[:2]),
                ],
                clarification_context={
                    "type": "missing_prior_context",
                    "user_id": user_id,
                    "active_table": active_table,
                    "conversation_id": conversation_id,
                    "original_question": clean_q,
                },
                classification="FOLLOW_UP",
                debug_info=dbg,
            )

        dbg = _log_context_resolution_debug(
            classification="INDEPENDENT",
            previous_intent=None,
            detected_intent="independent",
            preserved_fields=[],
            modified_fields=["new_analysis"],
            resolved_question=clean_q,
            reason="Initial turn or no prior compatible context",
        )
        return ResolvedAnalyticsRequest(
            is_followup=False,
            resolved_question=clean_q,
            requested_chart_type=requested_chart,
            resolved_intent="independent",
            classification="INDEPENDENT",
            debug_info=dbg,
        )

    # 3. Prior context exists: Semantic Independent vs. Follow-Up Classification
    classification, class_reason = _classify_against_context(
        q_lower=q_lower,
        ctx=ctx,
        signals=signals,
        requested_chart=requested_chart,
    )
    if classification == "INDEPENDENT":
        dbg = _log_context_resolution_debug(
            classification="INDEPENDENT",
            previous_intent=ctx.resolved_intent,
            detected_intent="independent",
            preserved_fields=[],
            modified_fields=["metrics", "dimensions", "filters", "sort_order", "limit_value"],
            resolved_question=clean_q,
            reason=class_reason,
        )
        return ResolvedAnalyticsRequest(
            is_followup=False,
            resolved_question=clean_q,
            requested_chart_type=requested_chart,
            resolved_intent="independent",
            classification="INDEPENDENT",
            debug_info=dbg,
        )

    # 4. Handle pure chart-only follow-up ("Show it as a line graph", "Change it to a bar chart")
    if _is_pure_chart_switch(q_lower, requested_chart):
        dbg = _log_context_resolution_debug(
            classification="FOLLOW_UP",
            previous_intent=ctx.resolved_intent,
            detected_intent="chart_change",
            preserved_fields=["metrics", "dimensions", "filters", "date_column", "sort_order", "limit_value"],
            modified_fields=["visualization_type"],
            resolved_question=ctx.previous_question or clean_q,
            reason=class_reason,
        )
        return ResolvedAnalyticsRequest(
            is_followup=True,
            is_chart_only_followup=True,
            requested_chart_type=requested_chart,
            reusable_sql=ctx.previous_sql,
            resolved_question=ctx.previous_question or clean_q,
            resolved_intent="chart_change",
            preserved_fields={
                "metrics": ctx.metrics,
                "dimensions": ctx.dimensions,
                "filters": ctx.filters,
                "date_column": ctx.date_column,
                "sort_order": ctx.sort_order,
                "limit_value": ctx.limit_value,
            },
            classification="FOLLOW_UP",
            debug_info=dbg,
        )

    # 5. Resolve Analytical Follow-Up Deltas against ConversationState
    preserved_metrics = list(ctx.metrics or [])
    preserved_aggs = list(ctx.aggregations or [])
    preserved_dims = list(ctx.dimensions or [])
    preserved_filters = [dict(f) for f in (ctx.filters or [])]
    date_col = ctx.date_column
    sort_order = ctx.sort_order
    limit_val = ctx.limit_value
    change_notes: List[str] = []
    resolved_intent = "followup"

    policies = {}
    try:
        policies = get_dataset_column_policies(user_id=user_id, table_name=active_table) or {}
    except Exception:
        policies = {}

    metric_label = preserved_metrics[0] if preserved_metrics else (ctx.previous_question or "the previous metric")

    # 5a. Check for explicit birth-date trend request (reject cleanly)
    if any(re.search(rf"\b{re.escape(bkw)}\b", q_lower) for bkw in BIRTH_DATE_KEYWORDS) and (
        "trend" in q_lower or "month" in q_lower or "year" in q_lower or "line" in q_lower or "over time" in q_lower
    ):
        event_col, _ = select_business_event_date_column(schema_cols)
        msg = (
            "Birth dates represent static personal attributes and should not be used for time-series trends."
        )
        if event_col:
            msg += f" Would you like to analyze by `{event_col}` instead?"
        dbg = _log_context_resolution_debug(
            classification="FOLLOW_UP",
            previous_intent=ctx.resolved_intent,
            detected_intent="invalid_birth_date_trend",
            preserved_fields=["metrics", "filters"],
            modified_fields=["date_column"],
            resolved_question=clean_q,
            reason=f"{class_reason}; birth_date_trend_clarification",
        )
        return ResolvedAnalyticsRequest(
            is_followup=True,
            resolved_question=clean_q,
            needs_clarification=True,
            clarification_prompt=msg,
            clarification_options=[f"Show it month-wise using {event_col}"] if event_col else [],
            clarification_context={
                "type": "invalid_birth_date_trend",
                "user_id": user_id,
                "active_table": active_table,
                "conversation_id": conversation_id,
                "original_question": clean_q,
            },
            classification="FOLLOW_UP",
            debug_info=dbg,
        )

    # 5b. Temporal Grouping ("Show it month-wise", "by month", "yearly", "quarterly", "which month had highest")
    is_month_wise = bool(re.search(r"\b(month[- ]?wise|monthly|by\s+month|per\s+month|which\s+month)\b", q_lower))
    is_year_wise = bool(re.search(r"\b(year[- ]?wise|yearly|by\s+year|per\s+year|which\s+year)\b", q_lower))
    is_quarter_wise = bool(re.search(r"\b(quarter[- ]?wise|quarterly|by\s+quarter|per\s+quarter)\b", q_lower))
    is_mom = bool(re.search(r"\b(compare.*previous\s+month|month[- ]over[- ]month|\bmom\b)\b", q_lower))
    is_prev_year = bool(re.search(r"\b(previous\s+year|last\s+year|prior\s+year|yoy|year[- ]over[- ]year)\b", q_lower))

    if is_month_wise or is_year_wise or is_quarter_wise or is_mom or is_prev_year:
        event_date_col, only_dob = select_business_event_date_column(schema_cols, preferred_column=date_col)
        if not event_date_col:
            reason = (
                "This dataset only contains a birth-date column, which cannot be used as a business event date for time-based trends."
                if only_dob else
                "I could not find a date/timestamp column in this dataset for time-based analysis."
            )
            dbg = _log_context_resolution_debug(
                classification="FOLLOW_UP",
                previous_intent=ctx.resolved_intent,
                detected_intent="missing_event_date",
                preserved_fields=["metrics", "filters"],
                modified_fields=["date_column"],
                resolved_question=clean_q,
                reason=f"{class_reason}; missing_event_date_clarification",
            )
            return ResolvedAnalyticsRequest(
                is_followup=True,
                resolved_question=clean_q,
                needs_clarification=True,
                clarification_prompt=f"{reason} Which column would you like to group or filter by instead?",
                clarification_options=[f"Group by {c}" for c in schema_col_names[:3]],
                clarification_context={
                    "type": "missing_event_date",
                    "user_id": user_id,
                    "active_table": active_table,
                    "conversation_id": conversation_id,
                    "original_question": clean_q,
                },
                classification="FOLLOW_UP",
                debug_info=dbg,
            )
        date_col = event_date_col

    if is_mom:
        resolved_intent = "period_comparison_mom"
        preserved_dims = [f"DATE_FORMAT(`{date_col}`, '%Y-%m')"]
        sort_order = "month ASC"
        change_notes.append(
            f"Compute Month-over-Month comparison of {metric_label} using `{date_col}` "
            f"(CTE grouped by DATE_FORMAT(`{date_col}`, '%Y-%m') ordered chronologically ASC, "
            f"with LAG() previous_month and NULL-safe growth_percentage)."
        )
    elif is_prev_year:
        resolved_intent = "period_shift_year"
        if "compare" in q_lower or "yoy" in q_lower:
            preserved_dims = [f"YEAR(`{date_col}`)"]
            sort_order = "year ASC"
            change_notes.append(
                f"Compare {metric_label} year-over-year using YEAR(`{date_col}`) ordered chronologically ASC with LAG()."
            )
        else:
            # Shift filter or query to previous year relative to dataset's max year or previous filtered year
            # Remove existing year filter on date_col to avoid duplication
            preserved_filters = [
                f for f in preserved_filters
                if f.get("column", "").lower() != date_col.lower()
            ]
            # Look up distinct years in table cleanly
            prev_year_val = None
            try:
                safe_tbl = f"`{active_table.replace('`', '``')}`"
                safe_dcol = f"`{date_col.replace('`', '``')}`"
                with db_engine.connect() as conn:
                    years = [
                        r[0] for r in conn.execute(
                            text(f"SELECT DISTINCT YEAR({safe_dcol}) AS yr FROM {safe_tbl} WHERE {safe_dcol} IS NOT NULL ORDER BY yr DESC LIMIT 5")
                        ).fetchall() if r[0] is not None
                    ]
                if len(years) >= 2:
                    prev_year_val = int(years[1])
                elif len(years) == 1:
                    prev_year_val = int(years[0]) - 1
            except Exception:
                prev_year_val = None

            if prev_year_val:
                preserved_filters.append({
                    "column": date_col,
                    "sql": f"YEAR(`{date_col}`) = {prev_year_val}",
                })
                change_notes.append(
                    f"Preserve {metric_label} and dimensions; filter `{date_col}` to the previous year ({prev_year_val}) without duplicating previous date filters."
                )
            else:
                change_notes.append(
                    f"Preserve {metric_label} and dimensions; filter to the previous year using `{date_col}` (YEAR(`{date_col}`) = YEAR(CURDATE()) - 1 or second most recent year)."
                )
    elif is_month_wise:
        resolved_intent = "temporal_breakdown"
        preserved_dims = [f"DATE_FORMAT(`{date_col}`, '%Y-%m')"]
        if re.search(r"\bwhich\s+month\b.*\b(highest|most|best|top|max)\b", q_lower):
            sort_order = "metric DESC"
            limit_val = 1
            change_notes.append(
                f"Group {metric_label} by month (`DATE_FORMAT(`{date_col}`, '%Y-%m')`) and find the single month with the highest value (ORDER BY metric DESC LIMIT 1)."
            )
        elif re.search(r"\bwhich\s+month\b.*\b(lowest|least|worst|bottom|min)\b", q_lower):
            sort_order = "metric ASC"
            limit_val = 1
            change_notes.append(
                f"Group {metric_label} by month (`DATE_FORMAT(`{date_col}`, '%Y-%m')`) and find the single month with the lowest value (ORDER BY metric ASC LIMIT 1)."
            )
        else:
            sort_order = "month ASC"
            change_notes.append(
                f"Preserve metric {metric_label} and active filters; group by month using `DATE_FORMAT(`{date_col}`, '%Y-%m') AS month` and sort chronologically ascending."
            )
    elif is_year_wise:
        resolved_intent = "temporal_breakdown"
        preserved_dims = [f"YEAR(`{date_col}`)"]
        sort_order = "year ASC"
        change_notes.append(
            f"Preserve metric {metric_label} and active filters; group by YEAR(`{date_col}`) AS year and sort chronologically ascending."
        )
    elif is_quarter_wise:
        resolved_intent = "temporal_breakdown"
        preserved_dims = [f"CONCAT(YEAR(`{date_col}`), '-Q', QUARTER(`{date_col}`))"]
        sort_order = "quarter ASC"
        change_notes.append(
            f"Preserve metric {metric_label} and active filters; group by quarter using `{date_col}` and sort chronologically ascending."
        )

    # 5c. Categorical Grouping Change ("Show the same for each product", "by department", "across categories")
    if not (is_month_wise or is_year_wise or is_quarter_wise or is_mom):
        dim_match = re.search(
            r"\b(?:for\s+each|per|by|across|group\s+by)\s+([a-zA-Z0-9_\s]+?)(?:\s+(?:with|where|only|in|from|and|as\s+a|sorted|ordered|top|limit)|[?.!]|$)",
            q_lower,
        )
        if dim_match:
            candidate_dim_phrase = dim_match.group(1).strip()
            # Ignore generic time words already handled or chart phrases
            if candidate_dim_phrase not in ("highest to lowest", "lowest to highest", "asc", "desc", "month", "year", "quarter"):
                matched_dim_col = _match_schema_column_from_phrase(candidate_dim_phrase, schema_cols)
                if matched_dim_col:
                    preserved_dims = [matched_dim_col]
                    resolved_intent = "dimension_change"
                    # If prior sort order referenced an old dimension, clear it cleanly
                    if sort_order and all(m.lower() not in sort_order.lower() for m in ("sum(", "avg(", "count(", "min(", "max(", "desc", "asc")):
                        sort_order = None
                    change_notes.append(
                        f"Preserve metric {metric_label} and existing filters; change grouping dimension (GROUP BY) to `{matched_dim_col}`."
                    )

    # 5d. Filter Removal / Reset ("Remove the Bengaluru filter", "Clear filters", "For all cities")
    if re.search(r"\b(remove|clear|reset|drop)\b.*\bfilter", q_lower) or re.search(r"\bwithout\s+(the\s+)?[a-z0-9_]+\s+filter\b", q_lower) or re.search(r"\bfor\s+all\s+(cities|categories|products|departments|regions|statuses)\b", q_lower):
        resolved_intent = "filter_removal"
        # Check if user named a specific filter value or column to remove
        removed_any = False
        new_filters = []
        for f in preserved_filters:
            f_sql_low = f.get("sql", "").lower()
            f_col_low = f.get("column", "").lower()
            # Extract quoted literal inside filter
            lit_m = re.search(r"['\"]([^'\"]+)['\"]", f_sql_low)
            lit_val = lit_m.group(1) if lit_m else ""
            if (lit_val and lit_val in q_lower) or (f_col_low and f_col_low in q_lower):
                removed_any = True
                continue
            new_filters.append(f)

        if removed_any:
            preserved_filters = new_filters
            change_notes.append("Remove the specified filter while preserving metrics, dimensions, and other active filters.")
        else:
            preserved_filters = []
            change_notes.append("Remove all active WHERE filters while preserving the previous metric, grouping, and sorting.")

    # 5e. Filter Addition / Replacement ("Now filter only Bengaluru", "Show only completed orders", "Instead for Chennai")
    else:
        has_top_n_kw = _extract_top_n(q_lower)[0] is not None
        filt_match = None if has_top_n_kw else re.search(
            r"\b(?:now\s+filter(?:\s+only)?|filter(?:\s+only|\s+by|\s+for)?|(?:show|display|view|keep)\s+(?:only|just)|only\s+(?:in|for|from)|instead\s+(?:for|in|only)|just\s+(?:for|in))\s+([a-zA-Z0-9_\s\-\[\]\.@]+?)(?:[?.!]|$)",
            clean_q,
            re.IGNORECASE,
        )
        if filt_match:
            raw_filter_target = filt_match.group(1).strip()
            # Check if it's "col = val" or "col is val" or just "val"
            eq_match = re.match(r"^([a-zA-Z0-9_ ]+?)\s*(?:=|is|equals)\s*['\"]?(.+?)['\"]?$", raw_filter_target, re.IGNORECASE)
            target_col = None
            target_val = raw_filter_target
            if eq_match:
                target_col = _match_schema_column_from_phrase(eq_match.group(1), schema_cols)
                target_val = eq_match.group(2).strip()
            else:
                target_col = _find_matching_categorical_column_for_value(
                    raw_filter_target,
                    physical_table=active_table,
                    schema_columns=schema_cols,
                    policies=policies,
                    db_engine=db_engine,
                )
                if not target_col:
                    # Retry without trailing generic entity noun (e.g. "completed orders" -> "completed")
                    stripped_target = re.sub(
                        r"\s+(?:orders|records|rows|items|entries|transactions|employees|customers|sales|products)$",
                        "",
                        raw_filter_target,
                        flags=re.IGNORECASE,
                    ).strip()
                    if stripped_target and stripped_target != raw_filter_target:
                        target_col = _find_matching_categorical_column_for_value(
                            stripped_target,
                            physical_table=active_table,
                            schema_columns=schema_cols,
                            policies=policies,
                            db_engine=db_engine,
                        )
                        if target_col:
                            target_val = stripped_target

            if target_col and target_val:
                resolved_intent = "filter_update"
                safe_val = target_val.replace("'", "''")
                # Replace any existing filter on the SAME column so we never duplicate/contradict filters
                preserved_filters = [
                    f for f in preserved_filters
                    if f.get("column", "").lower() != target_col.lower()
                ]
                preserved_filters.append({
                    "column": target_col,
                    "sql": f"`{target_col}` = '{safe_val}'",
                })
                change_notes.append(
                    f"Preserve metric {metric_label} and grouping dimensions; apply filter `{target_col}` = '{safe_val}' (replacing any prior filter on `{target_col}` without duplicating)."
                )
            elif raw_filter_target:
                resolved_intent = "filter_update"
                change_notes.append(
                    f"Preserve metric {metric_label} and grouping dimensions; filter records matching '{raw_filter_target}' (replace any conflicting filter on the same column rather than duplicating)."
                )

    # 5f. Sorting Changes ("Sort it from highest to lowest", "Sort ascending")
    if re.search(r"\b(sort|order|rank)\b|\bhighest\s+to\s+lowest\b|\blowest\s+to\s+highest\b|\bdescending\b|\bascending\b", q_lower):
        resolved_intent = "sort_change"
        if re.search(r"\b(lowest\s+to\s+highest|ascending|\basc\b|smallest\s+to\s+largest)\b", q_lower):
            sort_order = "primary_metric ASC"
            change_notes.append(
                f"Preserve {metric_label}, dimensions ({', '.join(preserved_dims) or 'none'}), and filters; sort ORDER BY primary metric ASC (lowest to highest)."
            )
        else:
            sort_order = "primary_metric DESC"
            change_notes.append(
                f"Preserve {metric_label}, dimensions ({', '.join(preserved_dims) or 'none'}), and filters; sort ORDER BY primary metric DESC (highest to lowest)."
            )

    # 5g. Top N / Bottom N ("Show only the top three", "Show the top five", "Display only the top five categories")
    top_n, top_dir = _extract_top_n(q_lower)
    if top_n is not None:
        resolved_intent = "top_n"
        limit_val = top_n
        sort_order = f"primary_metric {top_dir}"
        change_notes.append(
            f"Preserve {metric_label}, dimensions ({', '.join(preserved_dims) or 'none'}), and active filters; "
            f"order by primary metric {top_dir} and apply LIMIT {top_n}."
        )

    # 5h. Compare with previous result ("Compare this with the previous result")
    if re.search(r"\bcompare\s+(this|it|current)?\s*with\s+(the\s+)?previous\s+result\b", q_lower):
        resolved_intent = "compare_previous_result"
        change_notes.append(
            "Compare the current turn's analytical query/result with the previous turn's result metadata cleanly."
        )

    # Build consolidated analytical instruction for SQL generator
    if not change_notes:
        change_notes.append(f"Apply follow-up request '{clean_q}' while preserving compatible context from previous SQL.")

    change_instruction = " ".join(change_notes)

    # Construct an explicit, unambiguous self-contained resolved_question
    parts = [clean_q]
    if preserved_metrics:
        parts.append(f"[Context Metric: {', '.join(preserved_metrics)}]")
    if preserved_dims and not any(d in clean_q for d in preserved_dims):
        parts.append(f"[Context Grouping: {', '.join(preserved_dims)}]")
    if preserved_filters:
        parts.append(f"[Active Filters: {' AND '.join(f['sql'] for f in preserved_filters)}]")
    else:
        parts.append("[Active Filters: NONE]")
    if sort_order:
        parts.append(f"[Sort: {sort_order}]")
    if limit_val is not None:
        parts.append(f"[Limit: {limit_val}]")
    if date_col:
        parts.append(f"[Event Date Column: {date_col}]")

    resolved_question_str = f"{clean_q} — {change_instruction}"
    context_summary_for_prompt = _format_context_summary_for_prompt(
        prev_state=ctx,
        preserved_metrics=preserved_metrics,
        preserved_dimensions=preserved_dims,
        preserved_filters=preserved_filters,
        sort_order=sort_order,
        limit_value=limit_val,
        date_column=date_col,
        change_instruction=change_instruction,
    )

    preserved_field_names: List[str] = []
    modified_field_names: List[str] = []
    if preserved_metrics == list(ctx.metrics or []) and preserved_metrics:
        preserved_field_names.append("metrics")
    elif preserved_metrics != list(ctx.metrics or []):
        modified_field_names.append("metrics")

    if preserved_dims == list(ctx.dimensions or []):
        if preserved_dims:
            preserved_field_names.append("dimensions")
    else:
        modified_field_names.append("dimensions")

    if preserved_filters == [dict(f) for f in (ctx.filters or [])]:
        if preserved_filters:
            preserved_field_names.append("filters")
    else:
        modified_field_names.append("filters")

    if date_col == ctx.date_column:
        if date_col:
            preserved_field_names.append("date_column")
    else:
        modified_field_names.append("date_column")

    if sort_order == ctx.sort_order:
        if sort_order:
            preserved_field_names.append("sort_order")
    else:
        modified_field_names.append("sort_order")

    if limit_val == ctx.limit_value:
        if limit_val is not None:
            preserved_field_names.append("limit_value")
    else:
        modified_field_names.append("limit_value")

    if requested_chart and requested_chart != ctx.visualization_type:
        modified_field_names.append("visualization_type")

    dbg = _log_context_resolution_debug(
        classification="FOLLOW_UP",
        previous_intent=ctx.resolved_intent,
        detected_intent=resolved_intent,
        preserved_fields=preserved_field_names,
        modified_fields=modified_field_names,
        resolved_question=resolved_question_str,
        reason=class_reason,
    )

    return ResolvedAnalyticsRequest(
        is_followup=True,
        resolved_question=resolved_question_str,
        context_summary_for_prompt=context_summary_for_prompt,
        is_chart_only_followup=False,
        requested_chart_type=requested_chart,
        resolved_intent=resolved_intent,
        preserved_fields={
            "metrics": preserved_metrics,
            "aggregations": preserved_aggs,
            "dimensions": preserved_dims,
            "filters": preserved_filters,
            "date_column": date_col,
            "sort_order": sort_order,
            "limit_value": limit_val,
            "context_tags": " ".join(parts),
        },
        classification="FOLLOW_UP",
        debug_info=dbg,
    )


def build_previous_result_comparison(
    user_id: str,
    conversation_id: Optional[str],
    active_table: str
) -> Optional[Dict[str, Any]]:
    """
    Compares the most recent stored scalar aggregate result against the turn immediately
    preceding it when both exist and belong to the same user, conversation, and dataset.
    Handles zero previous values safely without invalid division.
    """
    ctx = get_conversation_context(user_id=user_id, conversation_id=conversation_id)
    if not ctx or ctx.table_name != active_table:
        return None

    curr_scalars = (ctx.result_metadata or {}).get("scalar_metrics") or {}
    prev_summary = ctx.previous_result_summary or {}
    prev_scalars = prev_summary.get("scalar_metrics") or {}

    if not curr_scalars or not prev_scalars:
        return None

    comparisons = []
    for k, curr_val in curr_scalars.items():
        if k in prev_scalars and curr_val is not None and prev_scalars[k] is not None:
            prev_val = prev_scalars[k]
            diff = curr_val - prev_val
            if prev_val == 0:
                pct_str = "N/A (previous value was 0)"
            else:
                pct = (diff / prev_val) * 100.0
                pct_str = f"{pct:+.2f}%"
            comparisons.append({
                "metric": k,
                "previous_value": prev_val,
                "current_value": curr_val,
                "difference": round(diff, 4),
                "percentage_change": pct_str,
            })

    if not comparisons:
        return None

    lines = [f"Comparison against previous query ({prev_summary.get('question', 'previous turn')}):"]
    for c in comparisons:
        lines.append(
            f"- **{c['metric']}**: Current = **{c['current_value']:,.2f}**, "
            f"Previous = **{c['previous_value']:,.2f}**, "
            f"Change = **{c['difference']:+,.2f}** ({c['percentage_change']})"
        )

    return {
        "summary": "\n".join(lines),
        "records": comparisons,
        "previous_sql": ctx.previous_sql,
    }
