from fastapi import APIRouter, Header, Depends, HTTPException, status
from pydantic import BaseModel
from typing import Optional, Dict, Any, Tuple
import re

from app.services.dataset_guard import (
    resolve_and_authorize_dataset,
    get_user_datasets,
    verify_all_referenced_tables,
    is_system_table
)
from app.services.sql_generator import generate_sql
from app.services.table_translator import translate_query_tables, TableTranslationError
from app.services.sql_validator import validate_sql
from app.services.sql_regenerator import regenerate_sql
from app.services.sql_executor import execute_sql

from app.services.result_interpreter import interpret_result
from app.services.aggregate_summary import generate_aggregate_summary
from app.services.summary_generator import generate_summary
from app.services.auth_service import get_current_user_id
from app.services.privacy_redactor import (
    extract_sensitive_query_parameters,
    bind_query_parameters_ast,
    resolve_query_parameters_ast
)
from app.services.privacy_service import get_dataset_column_policies
from app.services.conversation_context_service import (
    get_conversation_context,
    save_conversation_context,
    clear_conversation_context,
    resolve_conversational_request,
    validate_and_build_visualization_plan,
    get_table_column_details,
    build_previous_result_comparison,
    save_session_bound_parameters,
    get_session_bound_parameters,
)
from app.core.config import get_settings
from app.utils.error_sanitizer import sanitize_error_message, get_safe_exception_message

router = APIRouter()


class AskRequest(BaseModel):
    question: str
    conversation_id: Optional[str] = None
    clarification_selection: Optional[str] = None
    clarification_context: Optional[dict] = None
    active_chart_type: Optional[str] = None


MAX_RETRIES = 2


def _bind_all_params(sql_query: str, param_store: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    if not param_store:
        return sql_query, {}
    bound_sql, exec_params = bind_query_parameters_ast(sql_query, param_store)
    for token, real_val in param_store.items():
        pname = token.strip("[]").lower()
        if f":{pname}" in bound_sql and pname not in exec_params:
            exec_params[pname] = real_val
    return bound_sql, exec_params


@router.get("/ask/context/{conversation_id}")
def get_conversation_analytics_context(
    conversation_id: str,
    user_id: str = Depends(get_current_user_id)
):
    """
    Returns sanitized analytical conversation context scoped to the authenticated user.
    Never exposes raw dataset records or sensitive values.
    """
    ctx = get_conversation_context(user_id=user_id, conversation_id=conversation_id)
    if not ctx:
        return {"success": True, "exists": False, "context": None}

    return {
        "success": True,
        "exists": True,
        "context": {
            "conversation_id": ctx.conversation_id,
            "table_name": ctx.table_name,
            "friendly_name": ctx.friendly_name,
            "previous_question": ctx.previous_question,
            "resolved_intent": ctx.resolved_intent,
            "metrics": ctx.metrics,
            "aggregations": ctx.aggregations,
            "dimensions": ctx.dimensions,
            "filters": ctx.filters,
            "date_column": ctx.date_column,
            "sort_order": ctx.sort_order,
            "limit_value": ctx.limit_value,
            "previous_sql": ctx.previous_sql,
            "result_metadata": ctx.result_metadata,
            "visualization_type": ctx.visualization_type,
            "turn_count": ctx.turn_count,
        },
    }


@router.delete("/ask/context/{conversation_id}")
def delete_conversation_analytics_context(
    conversation_id: str,
    user_id: str = Depends(get_current_user_id)
):
    """
    Clears stored analytical conversation state for the authenticated user and conversation_id.
    """
    cleared = clear_conversation_context(user_id=user_id, conversation_id=conversation_id)
    return {"success": True, "cleared": cleared, "conversation_id": conversation_id}


@router.post("/ask/context/reset")
def reset_conversation_analytics_context(
    conversation_id: Optional[str] = None,
    user_id: str = Depends(get_current_user_id)
):
    """Clears conversation context for the authenticated user."""
    cleared = clear_conversation_context(user_id=user_id, conversation_id=conversation_id)
    return {"success": True, "cleared": cleared}


@router.post("/ask")
def ask_question(
    payload: AskRequest,
    x_table_name: Optional[str] = Header(None),
    user_id: str = Depends(get_current_user_id)
):
    # -----------------------------------------
    # Resolve and authorize requested dataset
    # -----------------------------------------
    table_name = resolve_and_authorize_dataset(user_id=user_id, requested_table_name=x_table_name)
    all_user_tables = get_user_datasets(user_id)
    conversation_id = (payload.conversation_id or "").strip() or None

    # -----------------------------------------
    # Resolve clarification follow-up if pending for this user and dataset
    # -----------------------------------------
    from app.services.relationship_service import (
        get_pending_clarification,
        clear_pending_clarification,
        save_pending_clarification,
        resolve_clarification_followup
    )

    effective_question = payload.question
    pending = payload.clarification_context or get_pending_clarification(user_id=user_id, table_name=table_name)
    if pending:
        clarification_input = payload.clarification_selection or payload.question
        if pending.get("type") in (
            "conversational_ambiguity",
            "missing_prior_context",
            "invalid_birth_date_trend",
            "missing_event_date",
        ):
            effective_question = clarification_input
            clear_pending_clarification(user_id=user_id, table_name=table_name)
        else:
            combined_question = resolve_clarification_followup(pending, clarification_input)
            if combined_question:
                effective_question = combined_question
                clear_pending_clarification(user_id=user_id, table_name=table_name)
            else:
                clear_pending_clarification(user_id=user_id, table_name=table_name)

    # -----------------------------------------
    # Privacy Guardian: Protect Sensitive Literals
    # -----------------------------------------
    # Extract sensitive values (emails, phones, PAN, Aadhaar) into server-side parameter store
    sanitized_question, param_store = extract_sensitive_query_parameters(effective_question)
    if conversation_id:
        if param_store:
            save_session_bound_parameters(user_id, conversation_id, table_name, param_store)
        session_params = get_session_bound_parameters(user_id, conversation_id, table_name)
        if session_params:
            merged_param_store = dict(session_params)
            merged_param_store.update(param_store)
            param_store = merged_param_store

    # -----------------------------------------
    # Context-Aware Conversational Resolution (Issue 19)
    # -----------------------------------------
    conv_resolved = resolve_conversational_request(
        user_id=user_id,
        conversation_id=conversation_id,
        sanitized_question=sanitized_question,
        active_table=table_name,
        active_chart_type=payload.active_chart_type,
    )

    if conv_resolved.needs_clarification:
        save_pending_clarification(
            user_id=user_id,
            table_name=table_name,
            context_data=conv_resolved.clarification_context,
        )
        return {
            "success": True,
            "needs_clarification": True,
            "clarification_prompt": conv_resolved.clarification_prompt,
            "clarification_options": conv_resolved.clarification_options,
            "clarification_context": conv_resolved.clarification_context,
            "summary": conv_resolved.clarification_prompt,
            "generated_sql": None,
            "count": 0,
            "result": [],
            "is_truncated": False,
            "conversation_id": conversation_id,
            "is_followup": True,
        }

    # Handle deterministic comparison with previous turn's aggregate result if requested
    if conv_resolved.resolved_intent == "compare_previous_result" and conversation_id:
        prev_cmp = build_previous_result_comparison(
            user_id=user_id,
            conversation_id=conversation_id,
            active_table=table_name,
        )
        if prev_cmp:
            return {
                "success": True,
                "summary": prev_cmp["summary"],
                "generated_sql": prev_cmp["previous_sql"],
                "count": len(prev_cmp["records"]),
                "result": prev_cmp["records"],
                "is_truncated": False,
                "needs_clarification": False,
                "conversation_id": conversation_id,
                "is_followup": True,
                "resolved_question": conv_resolved.resolved_question,
                "visualization": validate_and_build_visualization_plan(
                    sql=prev_cmp["previous_sql"],
                    records=prev_cmp["records"],
                    question=sanitized_question,
                ),
            }

    # Dynamic Schema Discovery, Relationship Inference & Query Context Resolution
    from app.services.relationship_service import resolve_query_context
    query_context = resolve_query_context(
        question=conv_resolved.resolved_question,
        user_id=user_id,
        active_table=table_name
    )
    if conv_resolved.context_summary_for_prompt:
        query_context.conversational_context_prompt = conv_resolved.context_summary_for_prompt

    # If ambiguity requires relationship clarification, do not execute an arbitrary query
    if query_context.needs_clarification:
        save_pending_clarification(
            user_id=user_id,
            table_name=table_name,
            context_data=query_context.clarification_context_data
        )
        return {
            "success": True,
            "needs_clarification": True,
            "clarification_prompt": query_context.clarification_prompt,
            "clarification_options": query_context.clarification_options,
            "clarification_context": query_context.clarification_context_data,
            "summary": query_context.clarification_prompt,
            "generated_sql": None,
            "count": 0,
            "result": [],
            "is_truncated": False,
            "ambiguity_warning": query_context.ambiguity_warning,
            "conversation_id": conversation_id,
        }

    user_tables = list(query_context.physical_tables)
    if table_name not in user_tables:
        user_tables.append(table_name)

    print("\n==============================")
    print("Current Table :", table_name)
    print("User Tables   :", user_tables)
    print("Question      :", sanitized_question)
    print("Follow-Up     :", conv_resolved.is_followup)
    print("Multi-Table   :", query_context.is_multi_table)

    schema_cols = get_table_column_details(table_name)

    try:
        exec_params: Dict[str, Any] = {}

        # -----------------------------------------
        # Generate or Reuse SQL (Always Validated!)
        # -----------------------------------------
        if conv_resolved.is_chart_only_followup and conv_resolved.reusable_sql:
            # Never execute SQL from memory directly — still passes through AST translation,
            # AST read-only validation, and tenant table verification below!
            sql_query = conv_resolved.reusable_sql
        else:
            sql_query = generate_sql(
                conv_resolved.resolved_question,
                table_name,
                user_id,
                context=query_context
            )

        # True driver-level parameter binding: map sensitive tokens to placeholders (:param_name)
        sql_query, exec_params = _bind_all_params(sql_query, param_store)

        print("\nGenerated SQL")
        print(sql_query)

        # -----------------------------------------
        # Translate & Validate SQL (AST-Based)
        # -----------------------------------------
        validated_physical_sql: Optional[str] = None
        last_error_message: str = ""

        for _ in range(MAX_RETRIES):
            # 1. Translate friendly table references to physical table names via SQLGlot AST
            try:
                candidate_physical_sql = translate_query_tables(
                    sql_query=sql_query,
                    authorized_tables=user_tables,
                    user_id=user_id
                )
            except TableTranslationError as trans_err:
                last_error_message = str(trans_err)
                print("\nTable Translation Failed:")
                print(last_error_message)

                # Sanitize physical table names so LLM sees friendly names
                sanitized_message = last_error_message
                for t in user_tables:
                    friendly_tbl = t.split("_usr_")[0]
                    sanitized_message = sanitized_message.replace(t, friendly_tbl)

                sql_query = regenerate_sql(
                    conv_resolved.resolved_question,
                    table_name,
                    sql_query,
                    sanitized_message,
                    user_id,
                    context=query_context
                )
                sql_query, exec_params = _bind_all_params(sql_query, param_store)
                print("\nRegenerated SQL:")
                print(sql_query)
                continue

            # 2. Validate translated physical SQL using AST validator
            valid, message = validate_sql(
                candidate_physical_sql,
                user_tables
            )

            if valid:
                validated_physical_sql = candidate_physical_sql
                break

            last_error_message = message
            print("\nValidation Failed")
            print(message)

            # Sanitize physical table name in error message so LLM sees friendly name
            sanitized_message = message
            for t in user_tables:
                friendly_tbl = t.split("_usr_")[0]
                sanitized_message = sanitized_message.replace(t, friendly_tbl)

            sql_query = regenerate_sql(
                conv_resolved.resolved_question,
                table_name,
                sql_query,
                sanitized_message,
                user_id,
                context=query_context
            )
            sql_query, exec_params = _bind_all_params(sql_query, param_store)

            print("\nRegenerated SQL")
            print(sql_query)

        else:
            return {
                "success": False,
                "error": last_error_message
            }

        # -----------------------------------------
        # Execute SQL with Genuine Parameter Binding
        # -----------------------------------------
        # CRITICAL: The SQL executed is byte-for-byte the exact same SQL that was validated!
        physical_sql = validated_physical_sql

        # Multi-table authorization verification: every referenced table must be authorized
        verify_all_referenced_tables(physical_sql, user_id, user_tables)

        if exec_params:
            exec_res = execute_sql(physical_sql, parameters=exec_params)
        else:
            exec_res = execute_sql(physical_sql)
        records = exec_res.records
        is_truncated = exec_res.is_truncated
        truncation_reason = exec_res.truncation_reason
        result_size_bytes = exec_res.result_size_bytes
        returned_rows = getattr(exec_res, "returned_rows", len(records))
        total_rows = getattr(exec_res, "total_rows", (len(records) if not is_truncated else None))

        print("\nReturned Records :", len(records))
        # Note: Do not print raw record rows to stdout to prevent log leakage (Issue 16.1)

        # -----------------------------------------
        # Context-Aware Visualization Validation (Issue 19 Section 5)
        # -----------------------------------------
        preserved_dims = conv_resolved.preserved_fields.get("dimensions") if conv_resolved.is_followup else None
        viz_plan = validate_and_build_visualization_plan(
            sql=sql_query,
            records=records,
            requested_chart_type=conv_resolved.requested_chart_type,
            dimensions=preserved_dims,
            schema_columns=schema_cols,
            question=sanitized_question,
        )

        # -----------------------------------------
        # Decide summary type
        # -----------------------------------------
        result_type = interpret_result(
            sql_query,
            records
        )

        print("\nResult Type :", result_type)

        # -----------------------------------------
        # Generate Summary
        # -----------------------------------------
        dataset_policies = get_dataset_column_policies(user_id=user_id, table_name=table_name)

        if conv_resolved.is_chart_only_followup:
            if not viz_plan.get("is_suitable", True):
                summary = (
                    f"{viz_plan.get('unsuitable_reason', 'The requested chart type is not suitable for these results.')} "
                    f"{viz_plan.get('suggested_alternative', '')}"
                ).strip()
            else:
                ctype = viz_plan.get("chart_type", "chart")
                summary = (
                    f"Updated visualization to **{ctype}** view"
                    + (f" ({viz_plan.get('y_key')} by {viz_plan.get('x_key')})" if viz_plan.get("x_key") and viz_plan.get("y_key") else "")
                    + (" sorted chronologically." if viz_plan.get("chronological") else ".")
                )
        elif result_type in ["AGGREGATE", "GROUP_AGGREGATE"]:
            print("Using Aggregate Summary")
            summary = generate_aggregate_summary(
                sanitized_question,
                sql_query,
                records,
                is_truncated=is_truncated
            )
            if conv_resolved.requested_chart_type and not viz_plan.get("is_suitable", True):
                summary += f"\n\nNote: {viz_plan.get('unsuitable_reason')} {viz_plan.get('suggested_alternative', '')}"
        else:
            print("Using LLM Summary")
            summary = generate_summary(
                sanitized_question,
                records,
                is_truncated=is_truncated,
                policies=dataset_policies,
                sql=sql_query
            )
            if conv_resolved.requested_chart_type and not viz_plan.get("is_suitable", True):
                summary += f"\n\nNote: {viz_plan.get('unsuitable_reason')} {viz_plan.get('suggested_alternative', '')}"

        print("\nSummary")
        print(summary)

        # -----------------------------------------
        # Persist Structured Conversation Context (Issue 19)
        # -----------------------------------------
        if conversation_id:
            save_conversation_context(
                user_id=user_id,
                conversation_id=conversation_id,
                table_name=table_name,
                sanitized_question=sanitized_question,
                generated_sql=sql_query,
                records=records,
                result_type=result_type,
                resolved_intent=conv_resolved.resolved_intent,
                visualization_type=viz_plan.get("chart_type"),
                schema_columns=schema_cols,
            )

        # -----------------------------------------
        # Save to Query History (Bounded payload, Sanitized Query)
        # -----------------------------------------
        try:
            from app.database.connection import SessionLocal
            from app.models.history import QueryHistory
            import json

            # Apply bounded history persistence: cap stored records to protect database storage
            MAX_HISTORY_ROWS = 50
            MAX_HISTORY_BYTES = 128 * 1024  # 128 KB
            history_sample = records[:MAX_HISTORY_ROWS]
            history_payload = json.dumps(history_sample)
            while len(history_payload.encode("utf-8")) > MAX_HISTORY_BYTES and len(history_sample) > 1:
                history_sample = history_sample[:len(history_sample) // 2]
                history_payload = json.dumps(history_sample)

            db_session = SessionLocal()
            # Enforce multi-turn privacy: store sanitized_question so sensitive canaries cannot re-enter LLM context (Issue 17.5)
            db_history = QueryHistory(
                user_id=user_id,
                table_name=table_name,
                question=sanitized_question,
                generated_sql=sql_query,
                summary=summary,
                result_count=returned_rows,
                result_json=history_payload
            )
            db_session.add(db_history)
            db_session.commit()
            db_session.close()
        except Exception as history_err:
            print("\nFailed logging query history:", sanitize_error_message(str(history_err)))

        # -----------------------------------------
        # Response
        # -----------------------------------------
        return {
            "success": True,
            "summary": summary,
            "generated_sql": sql_query,
            "count": len(records),
            "result": records,
            "is_truncated": is_truncated,
            "truncation_reason": truncation_reason,
            "returned_rows": returned_rows,
            "total_rows": total_rows,
            "result_size_bytes": result_size_bytes,
            "ambiguity_warning": query_context.ambiguity_warning,
            "needs_clarification": False,
            "conversation_id": conversation_id,
            "is_followup": conv_resolved.is_followup,
            "resolved_question": conv_resolved.resolved_question if conv_resolved.is_followup else None,
            "visualization": viz_plan,
        }

    except HTTPException:
        raise
    except Exception as e:
        settings = get_settings()
        safe_msg = get_safe_exception_message(
            e,
            is_production=settings.is_production,
            context="query"
        )
        print("\nException (sanitized):", safe_msg)
        return {
            "success": False,
            "error": safe_msg
        }
