from fastapi import APIRouter, Depends, HTTPException, Header, status
from sqlalchemy.orm import Session
from pydantic import BaseModel
from datetime import datetime
from typing import List, Optional
import json

from app.database.connection import SessionLocal
from app.models.history import QueryHistory
from app.services.auth_service import get_current_user_id
from app.services.dataset_guard import (
    resolve_and_authorize_dataset,
    get_user_datasets,
    verify_all_referenced_tables,
    is_system_table
)
from app.services.table_translator import (
    resolve_logical_table_name,
    sanitize_physical_table_references,
)
from app.utils.error_sanitizer import sanitize_error_message

router = APIRouter(prefix="/history", tags=["History"])


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


class HistoryCreateSchema(BaseModel):
    user_id: Optional[str] = "default_user"
    table_name: str
    question: str
    generated_sql: str
    summary: str
    result_count: int
    records: list


class HistorySchema(BaseModel):
    id: int
    user_id: str
    table_name: str
    question: str
    generated_sql: str
    summary: str
    result_count: int
    result_json: Optional[str] = None
    timestamp: datetime

    class Config:
        from_attributes = True


def _serialize_history_presentation(
    row: QueryHistory,
    authorized_tables: List[str],
    user_id: str,
) -> dict:
    """Builds a user-facing QueryHistory representation using only logical table names."""
    logical_table = resolve_logical_table_name(
        row.table_name,
        authorized_tables=authorized_tables,
        user_id=user_id,
        strict=False,
        fallback_label="Unavailable Dataset",
    )
    safe_sql = sanitize_physical_table_references(
        row.generated_sql,
        authorized_tables=authorized_tables,
        user_id=user_id,
    )
    safe_summary = sanitize_physical_table_references(
        row.summary,
        authorized_tables=authorized_tables,
        user_id=user_id,
    )
    return {
        "id": row.id,
        "user_id": row.user_id,
        "table_name": logical_table,
        "question": row.question,
        "generated_sql": safe_sql or "",
        "summary": safe_summary or "",
        "result_count": row.result_count,
        "result_json": row.result_json,
        "timestamp": row.timestamp,
    }


@router.get("", response_model=List[HistorySchema])
def get_history(
    user_id: str = Depends(get_current_user_id),
    db: Session = Depends(get_db)
):
    rows = (
        db.query(QueryHistory)
        .filter(QueryHistory.user_id == user_id)
        .order_by(QueryHistory.timestamp.desc())
        .all()
    )
    user_datasets = get_user_datasets(user_id)
    return [_serialize_history_presentation(r, user_datasets, user_id) for r in rows]


@router.post("", response_model=HistorySchema)
def create_history_item(
    payload: HistoryCreateSchema,
    user_id: str = Depends(get_current_user_id),
    db: Session = Depends(get_db)
):
    # Validate table ownership and reject system tables
    verified_table = resolve_and_authorize_dataset(user_id=user_id, requested_table_name=payload.table_name)
    user_datasets = get_user_datasets(user_id)
    safe_sql_to_store = sanitize_physical_table_references(
        payload.generated_sql,
        authorized_tables=user_datasets,
        user_id=user_id,
    ) or payload.generated_sql

    db_item = QueryHistory(
        user_id=user_id,
        table_name=verified_table,
        question=payload.question,
        generated_sql=safe_sql_to_store,
        summary=payload.summary,
        result_count=payload.result_count,
        result_json=json.dumps(payload.records)
    )
    db.add(db_item)
    db.commit()
    db.refresh(db_item)
    return _serialize_history_presentation(db_item, user_datasets, user_id)


@router.post("/{id}/undo")
def undo_history_item(
    id: int,
    user_id: str = Depends(get_current_user_id),
    db: Session = Depends(get_db)
):
    # 1. Fetch query history item strictly belonging to authenticated user
    item = (
        db.query(QueryHistory)
        .filter(QueryHistory.id == id, QueryHistory.user_id == user_id)
        .first()
    )
    if not item:
        raise HTTPException(status_code=404, detail="Query history item not found or access denied.")
        
    if not item.undo_sql:
        raise HTTPException(status_code=400, detail="This query cannot be undone (no undo SQL statement is available).")

    # Guard against undoing operations on system tables
    if is_system_table(item.table_name):
        raise HTTPException(status_code=403, detail="Access denied. Cannot perform undo on protected system tables.")

    # Guard: verify undo SQL only references datasets owned by user
    user_datasets = get_user_datasets(user_id)
    verify_all_referenced_tables(item.undo_sql, user_id, user_datasets)
        
    from sqlalchemy import text
    from app.database.connection import engine
    from app.models.audit_log import AuditLog
    
    # 2. Execute undo SQL query transactionally
    try:
        queries = [q.strip() for q in item.undo_sql.split(";") if q.strip()]
        
        with engine.begin() as conn:
            for q in queries:
                conn.execute(text(q))
                
        # 3. Log the undo operation to Audit Logs
        try:
            db_log = AuditLog(
                user_id=user_id,
                operation="UNDO",
                table_name=item.table_name,
                generated_sql=item.undo_sql,
                rows_affected=len(queries),
                status="SUCCESS",
                error_message=None
            )
            db.add(db_log)
            db.commit()
        except Exception as audit_err:
            print("Failed logging undo operation to audit log:", audit_err)
            
        # 4. Delete the query history item
        db.delete(item)
        db.commit()
        
        try:
            from app.services.data_discovery_service import invalidate_insights_cache
            invalidate_insights_cache(user_id=user_id, table_name=item.table_name)
        except Exception:
            pass

        return {"success": True, "message": "Database changes successfully rolled back!"}
        
    except HTTPException:
        raise
    except Exception as e:
        # Log failure to Audit Logs (keep internal raw detail sanitized of credentials, sanitized for user exception)
        safe_err_msg = sanitize_physical_table_references(
            sanitize_error_message(str(e)),
            authorized_tables=user_datasets,
            user_id=user_id,
        ) or sanitize_error_message(str(e))
        try:
            db_log = AuditLog(
                user_id=user_id,
                operation="UNDO",
                table_name=item.table_name,
                generated_sql=item.undo_sql,
                rows_affected=0,
                status="FAILURE",
                error_message=sanitize_error_message(str(e))
            )
            db.add(db_log)
            db.commit()
        except Exception as audit_err:
            print("Failed logging failed undo operation to audit log:", sanitize_error_message(str(audit_err)))
            
        raise HTTPException(status_code=500, detail=f"Failed to undo database change: {safe_err_msg}")


@router.delete("/{id}")
def delete_history_item(
    id: int,
    user_id: str = Depends(get_current_user_id),
    db: Session = Depends(get_db)
):
    item = (
        db.query(QueryHistory)
        .filter(QueryHistory.id == id, QueryHistory.user_id == user_id)
        .first()
    )
    if not item:
        raise HTTPException(status_code=404, detail="History item not found")
    db.delete(item)
    db.commit()
    return {"success": True, "message": f"Deleted history item {id}"}


@router.delete("")
def clear_history(
    user_id: str = Depends(get_current_user_id),
    db: Session = Depends(get_db)
):
    db.query(QueryHistory).filter(QueryHistory.user_id == user_id).delete()
    db.commit()
    try:
        from app.services.conversation_context_service import clear_conversation_context
        clear_conversation_context(user_id=user_id)
    except Exception:
        pass
    return {"success": True, "message": "Cleared all history"}
