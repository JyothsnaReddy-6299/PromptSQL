import os
from typing import Collection, Optional
from app.services.llm_service import call_llm
from app.services.table_translator import (
    resolve_logical_table_name,
    sanitize_physical_table_references,
)


def explain_impact(
    sql: str,
    table_name: str,
    intent: str,
    estimated_rows: Optional[int],
    physical_table_name: Optional[str] = None,
    authorized_tables: Optional[Collection[str]] = None,
    user_id: Optional[str] = None,
) -> str:
    """
    Generates a brief human-readable explanation of the query's impact before execution.
    Always references the user-facing logical table name and never exposes internal
    physical tenant table names (e.g. `_usr_8`).
    """
    phys_ref = physical_table_name or table_name
    friendly_name = resolve_logical_table_name(
        phys_ref,
        authorized_tables=authorized_tables,
        user_id=user_id,
    )
    if friendly_name == phys_ref and "_usr_" not in table_name.lower():
        friendly_name = table_name.strip().strip("`")

    logical_sql = sanitize_physical_table_references(
        sql,
        physical_table_name=phys_ref if phys_ref != friendly_name else None,
        logical_table_name=friendly_name,
        authorized_tables=authorized_tables,
        user_id=user_id,
    ) or sql

    est_display = f"{estimated_rows} rows" if estimated_rows is not None else "Unknown (unreliable)"

    prompt = f"""
    Explain the impact of the following database modification statement before it is executed.
    
    Query Details:
    - Operation Type: {intent}
    - Active Table: {friendly_name}
    - Estimated Affected Rows: {est_display}
    - Generated SQL: {logical_sql}
    
    Rules:
    - Briefly explain what this statement will change in the database.
    - When naming the table, use ONLY `{friendly_name}` (never alter it or add suffixes).
    - Highlight safety notes (e.g. if UPDATE/DELETE is updating all rows, or if dropping a table).
    - Give examples of rows affected: e.g. "This query will delete {est_display}."
    - For DROP or TRUNCATE, clearly mention that the data loss is permanent and cannot be rolled back.
    - Be clear, professional, and concise. Maximum 2 sentences.
    - Return ONLY the explanation text. No greeting, no quotes, no markdown.
    """
    
    try:
        system_prompt = "You are a database impact analyst. Provide a short 1-2 sentence warning/explanation of the query's impact."
        explanation = call_llm(system_prompt, prompt, temperature=0.1)
    except Exception:
        # Deterministic fallback explanations
        if intent == "DELETE":
            if estimated_rows is not None:
                explanation = f"This operation will delete {estimated_rows} record(s) from table '{friendly_name}'."
            else:
                explanation = f"This operation will delete matching records from table '{friendly_name}'. Impact could not be estimated reliably."
        elif intent == "UPDATE":
            if estimated_rows is not None:
                explanation = f"This operation will update {estimated_rows} record(s) in table '{friendly_name}'."
            else:
                explanation = f"This operation will update matching records in table '{friendly_name}'. Impact could not be estimated reliably."
        elif intent == "INSERT":
            if estimated_rows is not None:
                explanation = f"This operation will insert {estimated_rows} record(s) into table '{friendly_name}'."
            else:
                explanation = f"This operation will insert records into table '{friendly_name}'."
        elif intent == "DROP":
            rows_str = f"all {estimated_rows} records and schema structure" if estimated_rows is not None else "the table and all records"
            explanation = f"CRITICAL: This operation will permanently DROP table '{friendly_name}', erasing {rows_str}. This action commits immediately and cannot be rolled back."
        elif intent == "TRUNCATE":
            rows_str = f"all {estimated_rows} records" if estimated_rows is not None else "all records"
            explanation = f"CRITICAL: This operation will TRUNCATE table '{friendly_name}', permanently deleting {rows_str}. This action commits immediately and cannot be rolled back."
        elif intent == "ALTER":
            explanation = f"This operation will modify the schema definition of table '{friendly_name}'. MySQL DDL commits immediately and cannot be rolled back."
        else:
            explanation = f"This operation will perform a {intent} action on table '{friendly_name}'."

    return sanitize_physical_table_references(
        explanation,
        physical_table_name=phys_ref if phys_ref != friendly_name else None,
        logical_table_name=friendly_name,
        authorized_tables=authorized_tables,
        user_id=user_id,
    ) or explanation
