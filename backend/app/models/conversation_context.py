from sqlalchemy import Column, Integer, String, Text, DateTime, UniqueConstraint
from app.database.connection import Base
from app.utils.tz_helper import get_ist_time


class ConversationContext(Base):
    """
    Persists structured analytical conversation state isolated by authenticated user_id
    and conversation_id (Issue 19).

    Privacy Guardian guarantee:
    - Stores only sanitized questions, structured analytical metadata (metrics, dimensions,
      aggregations, sanitized filter clauses, sort/limit), parameterized SQL, and aggregate
      result metadata (row counts, column names, result types).
    - Never stores raw sensitive dataset rows or unmasked PII values.
    """
    __tablename__ = "conversation_contexts"
    __table_args__ = (
        UniqueConstraint("user_id", "conversation_id", name="uq_user_conversation_context"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    conversation_id = Column(String(100), nullable=False, index=True)
    user_id = Column(String(50), nullable=False, index=True)
    table_name = Column(String(100), nullable=False)
    friendly_name = Column(String(100), nullable=True)

    previous_question = Column(Text, nullable=True)
    resolved_intent = Column(String(64), nullable=True)
    metrics_json = Column(Text, nullable=True)
    aggregations_json = Column(Text, nullable=True)
    dimensions_json = Column(Text, nullable=True)
    filters_json = Column(Text, nullable=True)
    date_column = Column(String(100), nullable=True)
    date_range_json = Column(Text, nullable=True)
    sort_order = Column(String(255), nullable=True)
    limit_value = Column(Integer, nullable=True)
    previous_sql = Column(Text, nullable=True)
    result_metadata_json = Column(Text, nullable=True)
    previous_result_summary_json = Column(Text, nullable=True)
    visualization_type = Column(String(32), nullable=True)
    aliases_json = Column(Text, nullable=True)

    turn_count = Column(Integer, default=0, nullable=False)
    created_at = Column(DateTime, default=get_ist_time, nullable=False)
    updated_at = Column(DateTime, default=get_ist_time, onupdate=get_ist_time, nullable=False)
