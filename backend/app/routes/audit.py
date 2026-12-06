from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy.orm import Session
from pydantic import BaseModel
from datetime import datetime
from typing import List, Optional

from app.database.connection import SessionLocal
from app.models.audit_log import AuditLog

from app.services.auth_service import get_current_user_id
from app.services.dataset_guard import get_user_datasets
from app.services.table_translator import (
    resolve_logical_table_name,
    sanitize_physical_table_references,
)
from app.utils.error_sanitizer import sanitize_error_message

router = APIRouter(prefix="/audit", tags=["Audit"])


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


class AuditLogSchema(BaseModel):
    id: int
    user_id: str
    timestamp: datetime
    operation: str
    table_name: str
    generated_sql: str
    rows_affected: int
    status: str
    error_message: Optional[str] = None

    class Config:
        from_attributes = True


@router.get("", response_model=List[AuditLogSchema])
def get_audit_logs(
    user_id: str = Depends(get_current_user_id),
    db: Session = Depends(get_db)
):
    """
    Returns audit history logs ordered by timestamp desc for presentation.
    Internal AuditLog database rows remain intact while user-facing responses resolve
    authorized physical table references to logical dataset names.
    """
    rows = (
        db.query(AuditLog)
        .filter(AuditLog.user_id == user_id)
        .order_by(AuditLog.timestamp.desc())
        .all()
    )
    user_datasets = get_user_datasets(user_id)
    presentation_logs = []
    for row in rows:
        logical_table = resolve_logical_table_name(
            row.table_name,
            authorized_tables=user_datasets,
            user_id=user_id,
            strict=False,
            fallback_label="Unavailable Dataset",
        )
        safe_sql = sanitize_physical_table_references(
            row.generated_sql,
            authorized_tables=user_datasets,
            user_id=user_id,
        )
        safe_error = (
            sanitize_physical_table_references(
                sanitize_error_message(row.error_message),
                authorized_tables=user_datasets,
                user_id=user_id,
            )
            if row.error_message
            else None
        )
        presentation_logs.append({
            "id": row.id,
            "user_id": row.user_id,
            "timestamp": row.timestamp,
            "operation": row.operation,
            "table_name": logical_table,
            "generated_sql": safe_sql or "",
            "rows_affected": row.rows_affected,
            "status": row.status,
            "error_message": safe_error,
        })
    return presentation_logs


@router.delete("/{log_id}")
def delete_audit_log(
    log_id: int,
    user_id: str = Depends(get_current_user_id),
    db: Session = Depends(get_db)
):
    log = db.query(AuditLog).filter(AuditLog.id == log_id, AuditLog.user_id == user_id).first()
    if not log:
        raise HTTPException(status_code=404, detail="Audit log not found")
    db.delete(log)
    db.commit()
    return {"success": True, "message": f"Audit log {log_id} deleted successfully"}
