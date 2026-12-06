import re
import secrets
import datetime
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Header, status
from pydantic import BaseModel
from sqlalchemy.orm import Session
from sqlalchemy import inspect, text

from app.database.connection import SessionLocal, engine
from app.models.audit_log import AuditLog
from app.models.history import QueryHistory
from app.models.pending_modification import PendingModification
from app.services.intent_detector import detect_intent
from app.services.modification_sql_generator import generate_modification_sql
from app.services.modification_validator import validate_modification_sql
from app.services.impact_estimator import estimate_affected_rows
from app.services.impact_explainer import explain_impact
from app.services.modification_executor import execute_modification
from app.services.table_translator import (
    translate_modification_tables,
    resolve_logical_table_name,
    sanitize_physical_table_references,
)
from app.services.auth_service import get_current_user_id
from app.services.dataset_guard import (
    resolve_and_authorize_dataset,
    get_user_datasets,
    verify_all_referenced_tables,
    safe_quote_table_name,
    is_system_table
)
from app.utils.tz_helper import get_ist_time
from app.utils.json_helper import sanitize_for_json
from app.utils.error_sanitizer import sanitize_error_message
import json

router = APIRouter(prefix="/modification", tags=["Modification"])

MODIFICATION_TTL_MINUTES = 15
DEFAULT_STALE_EXECUTION_TIMEOUT_SECONDS = 60


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


class ModificationAskRequest(BaseModel):
    question: str


class ModificationExecuteRequest(BaseModel):
    confirmation_token: Optional[str] = None
    # Legacy fields accepted for API compatibility but NEVER trusted for execution
    sql: Optional[str] = None
    intent: Optional[str] = None
    table_name: Optional[str] = None
    question: Optional[str] = None


class ModificationCancelRequest(BaseModel):
    confirmation_token: Optional[str] = None


class ReconcileRequest(BaseModel):
    token: Optional[str] = None
    stale_timeout_seconds: Optional[int] = DEFAULT_STALE_EXECUTION_TIMEOUT_SECONDS


def is_query_still_running_in_db(sql_to_execute: str, table_name: str) -> bool:
    """
    Inspects MySQL processlist to determine if the SQL or target table is currently
    actively executing in the database engine.
    Ensures legitimate long-running DDL operations are not mistakenly declared as crashed.
    """
    try:
        with engine.connect() as conn:
            res = conn.execute(text(
                "SELECT ID, COMMAND, TIME, STATE, INFO FROM information_schema.processlist "
                "WHERE COMMAND != 'Sleep' AND INFO IS NOT NULL"
            )).fetchall()
            clean_target = table_name.lower().strip("`")
            for row in res:
                info = (row.INFO or "").lower()
                if clean_target in info and any(k in info for k in ["alter", "drop", "truncate", "update", "insert", "delete"]):
                    return True
        return False
    except Exception as e:
        print("Processlist inspection error:", e)
        return False


def reconcile_stale_modification(pending: PendingModification, db: Session) -> dict:
    """
    Safely reconciles a pending modification stuck in EXECUTING state:
    1. Checks if the query is still actively executing in MySQL engine (SHOW PROCESSLIST).
    2. Checks AuditLog for verified completion (SUCCESS or FAILURE).
    3. Inspects database schema/table state for DDL operations:
       - DROP: if table no longer exists -> EXECUTED.
       - ALTER ADD COLUMN: if column exists in table schema -> EXECUTED.
       - ALTER MODIFY COLUMN, ALTER DROP COLUMN, TRUNCATE: if structural evidence is ambiguous or absent -> UNKNOWN.
    4. Concurrency: Uses atomic status transition filter to prevent multi-worker race conditions.
    Never returns to PENDING. Never automatically reruns SQL.
    """
    # 0. Active database execution check: do not declare a currently running query as crashed
    if is_query_still_running_in_db(pending.sql_to_execute, pending.table_name):
        return {
            "token": pending.token,
            "reconciled": False,
            "status": "EXECUTING",
            "evidence": "Query is still actively executing in MySQL engine"
        }

    target_status = "UNKNOWN"
    status_message = "Execution timed out without conclusive evidence of completion or rollback. Manual reconciliation required."
    evidence_desc = "None (uncertain outcome)"
    executed_at = None

    # 1. Audit evidence check
    recent_audit = (
        db.query(AuditLog)
        .filter(
            AuditLog.user_id == pending.user_id,
            AuditLog.table_name == pending.table_name,
            AuditLog.generated_sql == pending.sql_to_execute
        )
        .order_by(AuditLog.id.desc())
        .first()
    )
    if recent_audit and recent_audit.timestamp >= (pending.started_executing_at or pending.created_at):
        if recent_audit.status == "SUCCESS":
            target_status = "EXECUTED"
            status_message = "Reconciled from verified AuditLog SUCCESS evidence."
            executed_at = recent_audit.timestamp
            evidence_desc = "AuditLog SUCCESS"
        elif recent_audit.status == "FAILURE":
            target_status = "FAILED"
            status_message = "Reconciled from verified AuditLog FAILURE evidence."
            evidence_desc = "AuditLog FAILURE"

    # 2. Structural DDL evidence check (only when audit log is absent)
    elif pending.intent == "DROP":
        try:
            inspector = inspect(engine)
            if pending.table_name not in inspector.get_table_names():
                target_status = "EXECUTED"
                status_message = "Reconciled: Target table no longer exists in database; DROP completed."
                executed_at = get_ist_time()
                evidence_desc = "Target table no longer exists in schema"
        except Exception as insp_err:
            print("Reconciliation inspection error on DROP:", insp_err)

    elif pending.intent == "ALTER":
        try:
            # Check for ALTER ADD COLUMN
            match_add = re.search(r"add\s+(?:column\s+)?`?([a-zA-Z0-9_]+)`?", pending.sql_to_execute, re.IGNORECASE)
            if match_add:
                col_added = match_add.group(1).lower()
                inspector = inspect(engine)
                cols = [c["name"].lower() for c in inspector.get_columns(pending.table_name)]
                if col_added in cols:
                    target_status = "EXECUTED"
                    status_message = f"Reconciled: Column `{col_added}` verified in table schema; ALTER completed."
                    executed_at = get_ist_time()
                    evidence_desc = f"Column {col_added} verified in schema"
            # For ALTER MODIFY COLUMN and ALTER DROP COLUMN, structural evidence alone without baseline
            # is insufficient to guarantee this exact operation ran; falls through to UNKNOWN.
        except Exception as insp_err:
            print("Reconciliation inspection error on ALTER:", insp_err)

    # For TRUNCATE TABLE: rowcount=0 alone cannot prove the table was truncated vs already empty; falls through to UNKNOWN.

    # 3. Atomic transition update to prevent concurrent worker conflicts
    rows_updated = (
        db.query(PendingModification)
        .filter(
            PendingModification.id == pending.id,
            PendingModification.status == "EXECUTING"
        )
        .update({
            "status": target_status,
            "status_message": status_message,
            "executed_at": executed_at
        })
    )
    db.commit()

    if rows_updated == 0:
        db.refresh(pending)
        return {
            "token": pending.token,
            "reconciled": False,
            "status": pending.status,
            "evidence": "Already reconciled by concurrent worker"
        }

    return {
        "token": pending.token,
        "reconciled": True,
        "status": target_status,
        "evidence": evidence_desc
    }


@router.post("/ask")
def ask_modification(
    payload: ModificationAskRequest,
    x_table_name: Optional[str] = Header(None),
    db: Session = Depends(get_db),
    user_id: str = Depends(get_current_user_id)
):
    """
    Step 1 of Modification Flow (Server-Side Preview Generation):
    - Authenticates the user and resolves authorized active dataset.
    - Generates physical SQL statement on backend.
    - Performs AST validation (no statement chaining, no admin commands, no cross-tenant refs).
    - Estimates affected rows and flags unreliable estimates cleanly.
    - Persists an immutable PendingModification record with confirmation token.
    - Returns preview details to client for user approval.
    """
    # 1. Detect Intent first
    intent = detect_intent(payload.question)
    if intent not in ["UPDATE", "INSERT", "DELETE", "MERGE", "ALTER", "DROP", "TRUNCATE", "CREATE"]:
        return {
            "success": True,
            "is_modification": False,
            "requires_confirmation": False,
            "message": "This request does not appear to be a data or schema modification."
        }

    user_datasets = get_user_datasets(user_id)

    # 2. Contextual Target Table Resolution (strictly validate supplied X-Table-Name header first)
    verified_active_header: Optional[str] = None
    if x_table_name and x_table_name.strip():
        verified_active_header = resolve_and_authorize_dataset(
            user_id=user_id,
            requested_table_name=x_table_name
        )

    from app.services.bulk_record_parser import (
        resolve_target_table_from_prompt,
        parse_and_validate_records_for_insert
    )

    candidate_table, err_type, options = resolve_target_table_from_prompt(
        question=payload.question,
        user_id=user_id,
        user_datasets=user_datasets,
        current_active_table=verified_active_header
    )

    if err_type == "cross_tenant_denied":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied. You do not have permission to access another user's dataset."
        )

    if err_type == "ambiguous" and len(options or []) > 1:
        return {
            "success": True,
            "needs_clarification": True,
            "requires_confirmation": False,
            "message": f"Multiple potential target tables found ({', '.join(options)}). Please specify which table you want to modify.",
            "clarification_options": options
        }

    if candidate_table:
        table_name = candidate_table
    elif verified_active_header:
        table_name = verified_active_header
    else:
        table_name = resolve_and_authorize_dataset(
            user_id=user_id,
            requested_table_name=x_table_name
        )

    friendly_name = resolve_logical_table_name(
        table_name,
        authorized_tables=user_datasets,
        user_id=user_id,
        strict=True,
    )

    # 3. Generate physical SQL and structured preview
    is_bulk_insert = False
    preview_columns = []
    preview_records = []
    invalid_records = []
    missing_fields = []

    if intent == "INSERT":
        bulk_res = parse_and_validate_records_for_insert(
            question=payload.question,
            physical_table_name=table_name,
            friendly_name=friendly_name
        )
        if not bulk_res.get("success", False):
            err_msg = sanitize_physical_table_references(
                bulk_res.get("error", "Failed to parse records for insertion."),
                physical_table_name=table_name,
                logical_table_name=friendly_name,
                authorized_tables=user_datasets,
                user_id=user_id,
            )
            return {
                "success": False,
                "error": err_msg,
                "requires_confirmation": False,
                "invalid_records": bulk_res.get("invalid_records", [])
            }

        sql = bulk_res["friendly_sql"]
        physical_sql = bulk_res["physical_sql"]
        is_bulk_insert = True
        preview_columns = bulk_res["preview_columns"]
        preview_records = bulk_res["preview_records"]
        invalid_records = bulk_res["invalid_records"]
        missing_fields = bulk_res["missing_fields"]
        est_rows = bulk_res["valid_records_count"]
        impact_text = bulk_res["impact_text"]
        is_reliable = True
    else:
        try:
            sql = generate_modification_sql(payload.question, table_name, intent)
        except Exception as e:
            safe_msg = sanitize_error_message(str(e))
            safe_msg = sanitize_physical_table_references(
                safe_msg,
                physical_table_name=table_name,
                logical_table_name=friendly_name,
                authorized_tables=user_datasets,
                user_id=user_id,
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed generating SQL for modification: {safe_msg}"
            )

        # Translate only table references into physical table name using AST (never mutate matching column names)
        physical_sql = translate_modification_tables(
            sql=sql,
            friendly_name=friendly_name,
            physical_table_name=table_name,
            authorized_tables=user_datasets
        )

        # Estimate affected rows (cleanly distinguish reliable from unreliable)
        est_result = estimate_affected_rows(physical_sql, table_name, intent, user_id, user_datasets)
        est_rows = est_result["estimated_rows"]
        is_reliable = est_result["reliable"]

        # Generate natural language impact explanation using ONLY the logical SQL & logical table name
        impact_text = explain_impact(
            sql=sql,
            table_name=friendly_name,
            intent=intent,
            estimated_rows=est_rows,
            physical_table_name=table_name,
            authorized_tables=user_datasets,
            user_id=user_id,
        )
        if not is_reliable:
            impact_text = "Impact could not be estimated reliably. " + impact_text

    impact_text = sanitize_physical_table_references(
        impact_text,
        physical_table_name=table_name,
        logical_table_name=friendly_name,
        authorized_tables=user_datasets,
        user_id=user_id,
    ) or impact_text

    # 4. Strict AST Validation (physical SQL validated internally; warnings/errors use logical table name)
    verify_all_referenced_tables(physical_sql, user_id, user_datasets)
    validation = validate_modification_sql(
        physical_sql,
        table_name,
        intent,
        user_datasets,
        display_table_name=friendly_name,
    )

    if not validation["valid"]:
        safe_err = sanitize_physical_table_references(
            validation["error"],
            physical_table_name=table_name,
            logical_table_name=friendly_name,
            authorized_tables=user_datasets,
            user_id=user_id,
        )
        return {
            "success": False,
            "error": safe_err,
            "requires_confirmation": False
        }

    safe_warning = sanitize_physical_table_references(
        validation["warning"],
        physical_table_name=table_name,
        logical_table_name=friendly_name,
        authorized_tables=user_datasets,
        user_id=user_id,
    )

    # 5. Execution Policy: separate DML vs DDL
    is_ddl = intent.upper() in ["ALTER", "DROP", "TRUNCATE", "CREATE"]
    policy = "DDL" if is_ddl else "DML"

    # 6. Create server-side PendingModification record
    confirmation_token = secrets.token_hex(32)
    created_at = get_ist_time()
    expires_at = created_at + datetime.timedelta(minutes=MODIFICATION_TTL_MINUTES)

    pending_record = PendingModification(
        token=confirmation_token,
        user_id=user_id,
        table_name=table_name,
        question=payload.question,
        intent=intent,
        execution_policy=policy,
        sql_to_execute=physical_sql,
        estimated_rows=est_rows,
        impact_explanation=impact_text,
        warning=safe_warning,
        status="PENDING",
        created_at=created_at,
        expires_at=expires_at
    )
    db.add(pending_record)
    db.commit()

    display_sql = sanitize_physical_table_references(
        sql,
        physical_table_name=table_name,
        logical_table_name=friendly_name,
        authorized_tables=user_datasets,
        user_id=user_id,
    ) or sql

    return {
        "success": True,
        "intent": intent,
        "policy": policy,
        "sql": display_sql,
        "table_name": table_name,
        "target_dataset": friendly_name,
        "requires_confirmation": True,
        "warning": safe_warning,
        "impact_explanation": impact_text,
        "estimated_rows": est_rows,
        "reliable_estimate": is_reliable,
        "confirmation_token": confirmation_token,
        "expires_at": expires_at.isoformat(),
        # Bulk Preview Data
        "is_bulk_insert": is_bulk_insert,
        "total_records": (len(preview_records) + len(invalid_records)) if is_bulk_insert else est_rows,
        "valid_records_count": len(preview_records) if is_bulk_insert else est_rows,
        "invalid_records_count": len(invalid_records),
        "preview_columns": preview_columns,
        "preview_records": preview_records,
        "invalid_records": invalid_records,
        "missing_fields": missing_fields
    }


@router.post("/cancel")
def cancel_modification_query(
    payload: ModificationCancelRequest,
    db: Session = Depends(get_db),
    user_id: str = Depends(get_current_user_id)
):
    """
    Cancels a pending modification before execution:
    - Validates tenant ownership of confirmation token.
    - Transitions pending record status to CANCELLED.
    - Prevents any future execution using this token.
    - Completely preserves database table data unchanged.
    """
    token = payload.confirmation_token
    if not token or not token.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A valid confirmation token is required to cancel."
        )

    clean_token = token.strip()
    pending = db.query(PendingModification).filter(PendingModification.token == clean_token).first()
    if not pending:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Pending modification not found."
        )

    if pending.user_id != user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied. You do not own this pending modification."
        )

    if pending.status == "EXECUTED":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot cancel a modification that has already been executed."
        )

    if pending.status == "CANCELLED":
        return {
            "success": True,
            "message": "Modification was already cancelled.",
            "status": "CANCELLED"
        }

    pending.status = "CANCELLED"
    pending.status_message = "Modification cancelled by user. No data was changed."
    db.commit()

    return {
        "success": True,
        "message": "Modification cancelled successfully. No changes were made.",
        "status": "CANCELLED"
    }


@router.post("/execute")
def execute_modification_query(
    payload: ModificationExecuteRequest,
    db: Session = Depends(get_db),
    user_id: str = Depends(get_current_user_id)
):
    """
    Step 2 of Modification Flow (Secure Execution via Confirmation Token):
    - Authenticates the user.
    - Retrieves pending modification record via confirmation token.
    - Verifies tenant ownership and ensures token is unexpired and unexecuted.
    - Recovers/reconciles stale EXECUTING records instead of blindly re-running.
    - Completely ignores any client-supplied SQL statements.
    - Re-validates the original server-stored SQL immediately prior to execution.
    - Executes query with distinct DML (transactional rollback) vs DDL (implicit commit) policies.
    - Records audit log and query history with verified status distinction.
    """
    token = payload.confirmation_token

    if not token or not token.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A valid confirmation token from a server preview is required for execution."
        )

    clean_token = token.strip()

    # 1. Retrieve the pending modification from server-side database storage
    pending = db.query(PendingModification).filter(PendingModification.token == clean_token).first()
    if not pending:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Pending modification not found. Please generate a new preview."
        )

    # 2. Strict Tenant Authorization: verify the token belongs to the authenticated user
    if pending.user_id != user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied. You do not own this pending modification."
        )

    # 3. Check expiration
    now = get_ist_time()
    if now > pending.expires_at:
        pending.status = "EXPIRED"
        pending.status_message = "Modification expired before execution."
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This modification confirmation has expired. Please request a fresh preview."
        )

    # 4. Check status to prevent duplicate or replayed execution
    if pending.status == "EXECUTED":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This modification has already been executed."
        )

    if pending.status in ["FAILED", "EXPIRED", "BOOKKEEPING_FAILED"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Modification cannot be executed (current status: {pending.status})."
        )

    if pending.status == "UNKNOWN":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Modification outcome is uncertain and cannot be re-executed. Reconciliation or administrative review is required."
        )

    # Check for stale or ongoing EXECUTING status
    if pending.status == "EXECUTING":
        started = pending.started_executing_at or pending.created_at
        elapsed_seconds = (now - started).total_seconds()

        # Check if still running in MySQL database engine regardless of elapsed time
        if is_query_still_running_in_db(pending.sql_to_execute, pending.table_name):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"This modification is currently still executing in the database engine (elapsed: {int(elapsed_seconds)}s). Please wait for completion."
            )

        if elapsed_seconds > DEFAULT_STALE_EXECUTION_TIMEOUT_SECONDS:
            reconcile_result = reconcile_stale_modification(pending, db)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Modification was stuck in EXECUTING and has been reconciled (status: {pending.status}: {pending.status_message}). It cannot be re-executed."
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="This modification is currently being processed by another worker. Please wait."
            )

    if pending.status != "PENDING":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Modification cannot be executed (current status: {pending.status})."
        )

    # 5. Atomic state transition to prevent race conditions and concurrent double-execution
    rows_locked = (
        db.query(PendingModification)
        .filter(
            PendingModification.id == pending.id,
            PendingModification.status == "PENDING"
        )
        .update({
            "status": "EXECUTING",
            "started_executing_at": now
        })
    )
    db.commit()

    if rows_locked == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This modification is currently being processed or has already executed."
        )

    # 6. Retrieve original validated SQL from server storage (NEVER trust client-supplied SQL!)
    table_name = pending.table_name
    physical_sql = pending.sql_to_execute
    intent = pending.intent
    user_datasets = get_user_datasets(user_id)
    friendly_name = resolve_logical_table_name(
        table_name,
        authorized_tables=user_datasets,
        user_id=user_id,
    )

    # 7. Re-verify table ownership and re-validate SQL immediately before execution
    try:
        resolve_and_authorize_dataset(user_id=user_id, requested_table_name=table_name)
        verify_all_referenced_tables(physical_sql, user_id, user_datasets)
        validation = validate_modification_sql(
            physical_sql,
            table_name,
            intent,
            user_datasets,
            display_table_name=friendly_name,
        )
        if not validation["valid"]:
            safe_err = sanitize_physical_table_references(
                validation["error"],
                physical_table_name=table_name,
                logical_table_name=friendly_name,
                authorized_tables=user_datasets,
                user_id=user_id,
            )
            pending.status = "FAILED"
            pending.status_message = safe_err
            db.commit()
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=safe_err)
    except HTTPException:
        pending.status = "FAILED"
        pending.status_message = "Re-validation failed prior to execution."
        db.commit()
        raise

    # 8. Execute query with separate DML vs DDL execution policies
    try:
        result = execute_modification(
            physical_sql,
            table_name,
            intent,
            friendly_name=friendly_name,
        )
    except Exception as unexpected_err:
        # Unexpected infrastructure crash during execution -> outcome UNKNOWN
        pending.status = "UNKNOWN"
        pending.status_message = f"Execution interrupted by unexpected error: {str(unexpected_err)}"
        db.commit()
        try:
            db_log = AuditLog(
                user_id=user_id,
                operation=intent,
                table_name=table_name,
                generated_sql=physical_sql,
                rows_affected=0,
                status="UNKNOWN",
                error_message=str(unexpected_err)
            )
            db.add(db_log)
            db.commit()
        except Exception:
            pass
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Execution was interrupted. Outcome is uncertain and cannot be replayed automatically."
        )

    # 9. Update state & save audit / history records
    logical_sql = sanitize_physical_table_references(
        physical_sql,
        physical_table_name=table_name,
        logical_table_name=friendly_name,
        authorized_tables=user_datasets,
        user_id=user_id,
    ) or physical_sql

    if result["success"]:
        # If dataset was permanently dropped, clear active dataset state for this user
        if intent == "DROP":
            try:
                from app.services.table_manager import get_current_table, clear_current_table
                if get_current_table(user_id=user_id) == table_name:
                    clear_current_table(user_id=user_id)
            except Exception:
                pass

        bookkeeping_err = None

        try:
            pending.status = "EXECUTED"
            pending.actual_rows_affected = result["rows_affected"]
            pending.executed_at = get_ist_time()
            pending.status_message = "Executed successfully."
            db.commit()
        except Exception as e:
            bookkeeping_err = f"Failed updating pending status: {e}"

        # Save to Audit Log (internal physical table_name & physical_sql preserved)
        try:
            db_log = AuditLog(
                user_id=user_id,
                operation=intent,
                table_name=table_name,
                generated_sql=physical_sql,
                rows_affected=result["rows_affected"],
                status="SUCCESS",
                error_message=None
            )
            db.add(db_log)
            db.commit()
        except Exception as audit_err:
            print("Audit logging error:", sanitize_error_message(str(audit_err)))
            bookkeeping_err = (bookkeeping_err or "") + f" Audit log error: {audit_err}"

        # Extract internal undo SQL before stripping it from client payload
        internal_undo_sql = result.pop("undo_sql", None)

        # Save to Query History (user-facing generated_sql stored cleanly as logical SQL; internal undo_sql preserved)
        try:
            db_history = QueryHistory(
                user_id=user_id,
                table_name=table_name,
                question=pending.question,
                generated_sql=logical_sql,
                summary=result["message"],
                result_count=result["rows_affected"],
                result_json=json.dumps(sanitize_for_json(result.get("records", []))),
                undo_sql=internal_undo_sql
            )
            db.add(db_history)
            db.commit()
            db.refresh(db_history)
            result["history_id"] = db_history.id
        except Exception as history_err:
            print("Failed logging modification query to history:", sanitize_error_message(str(history_err)))
            bookkeeping_err = (bookkeeping_err or "") + f" Query history error: {history_err}"

        if bookkeeping_err:
            safe_bookkeeping_err = sanitize_physical_table_references(
                sanitize_error_message(bookkeeping_err),
                physical_table_name=table_name,
                logical_table_name=friendly_name,
                authorized_tables=user_datasets,
                user_id=user_id,
            ) or sanitize_error_message(bookkeeping_err)
            try:
                db.rollback()
                db.query(PendingModification).filter(PendingModification.id == pending.id).update({
                    "status": "BOOKKEEPING_FAILED",
                    "status_message": safe_bookkeeping_err,
                    "actual_rows_affected": result["rows_affected"],
                    "executed_at": get_ist_time()
                })
                db.commit()
            except Exception as update_err:
                print("Failed updating status to BOOKKEEPING_FAILED:", sanitize_error_message(str(update_err)))
            result["bookkeeping_status"] = "BOOKKEEPING_FAILED"
            result["warning"] = "SQL executed and committed successfully, but post-execution bookkeeping encountered an error: " + safe_bookkeeping_err
        else:
            result["bookkeeping_status"] = "COMPLETED"

        # Ensure presentation fields returned to client contain only logical SQL/names
        result["sql"] = logical_sql
        result["target_dataset"] = friendly_name
        result["message"] = sanitize_physical_table_references(
            result.get("message"),
            physical_table_name=table_name,
            logical_table_name=friendly_name,
            authorized_tables=user_datasets,
            user_id=user_id,
        )

        try:
            from app.services.data_discovery_service import invalidate_insights_cache
            invalidate_insights_cache(user_id=user_id, table_name=table_name)
        except Exception:
            pass

        return result
    else:
        raw_err = result.get("error")
        safe_user_err = sanitize_physical_table_references(
            sanitize_error_message(raw_err),
            physical_table_name=table_name,
            logical_table_name=friendly_name,
            authorized_tables=user_datasets,
            user_id=user_id,
        )
        pending.status = "FAILED"
        pending.status_message = safe_user_err
        pending.actual_rows_affected = 0
        db.commit()

        # Log failed attempt in Audit Log (internal physical table/SQL preserved)
        try:
            db_log = AuditLog(
                user_id=user_id,
                operation=intent,
                table_name=table_name,
                generated_sql=physical_sql,
                rows_affected=0,
                status="FAILURE",
                error_message=raw_err
            )
            db.add(db_log)
            db.commit()
        except Exception as audit_err:
            print("Audit logging error on failure:", sanitize_error_message(str(audit_err)))

        result.pop("undo_sql", None)
        result["sql"] = logical_sql
        result["target_dataset"] = friendly_name
        result["error"] = safe_user_err
        result["message"] = sanitize_physical_table_references(
            result.get("message"),
            physical_table_name=table_name,
            logical_table_name=friendly_name,
            authorized_tables=user_datasets,
            user_id=user_id,
        )
        return result


@router.post("/reconcile")
def reconcile_stale_records(
    payload: ReconcileRequest,
    db: Session = Depends(get_db),
    user_id: str = Depends(get_current_user_id)
):
    """
    Administrative & user reconciliation mechanism for stuck or stale EXECUTING records:
    - If a specific token is given, verifies ownership and reconciles that record.
    - If no token is given, scans the authenticated user's records stuck in EXECUTING
      beyond the configured timeout and transitions them based on evidence.
    """
    now = get_ist_time()
    timeout = payload.stale_timeout_seconds or DEFAULT_STALE_EXECUTION_TIMEOUT_SECONDS
    cutoff = now - datetime.timedelta(seconds=timeout)

    reconciled_items = []

    if payload.token:
        pending = db.query(PendingModification).filter(PendingModification.token == payload.token.strip()).first()
        if not pending:
            raise HTTPException(status_code=404, detail="Modification record not found.")
        if pending.user_id != user_id:
            raise HTTPException(status_code=403, detail="Access denied.")
        if pending.status != "EXECUTING":
            return {"message": f"Modification is not in EXECUTING state (current: {pending.status}).", "items": []}

        res = reconcile_stale_modification(pending, db)
        reconciled_items.append(res)
    else:
        stale_records = (
            db.query(PendingModification)
            .filter(
                PendingModification.user_id == user_id,
                PendingModification.status == "EXECUTING",
                (PendingModification.started_executing_at < cutoff) | (PendingModification.started_executing_at == None)
            )
            .all()
        )
        for rec in stale_records:
            res = reconcile_stale_modification(rec, db)
            reconciled_items.append(res)

    return {
        "success": True,
        "reconciled_count": len(reconciled_items),
        "items": reconciled_items
    }
