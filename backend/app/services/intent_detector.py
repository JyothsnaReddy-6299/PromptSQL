import os
import re
from app.services.llm_service import call_llm


def _is_analytical_followup_or_chart_request(question: str) -> bool:
    """
    Identifies read-only analytical follow-ups (chart switches, filter changes, sorting,
    group-by adjustments) so they are never misclassified as DDL/DML database mutations.
    """
    q = (question or "").lower().strip()
    if re.search(r"\b(chart|graph|plot|visual|bar\s+chart|line\s+graph|pie\s+chart)\b", q):
        return True
    if re.search(r"\b(remove|clear|reset|drop|change|update|modify)\b.*\bfilter(s)?\b", q):
        return True
    if re.search(r"^(sort|order|rank|group|filter|show|compare|which)\b", q) and not re.search(
        r"\b(table|column|record|row|database|schema)\b.*\b(drop|delete|truncate|alter|update|insert)\b", q
    ):
        # Allow true DML like "update salary...", "delete row where..." to still be detected as DML
        if re.search(r"^(sort|order|group|filter|show|compare)\b", q):
            return True
    return False


def detect_intent(question: str) -> str:
    """
    Classifies a natural language query into one of:
    SELECT, INSERT, UPDATE, DELETE, MERGE, CREATE, ALTER, DROP, RENAME, TRUNCATE.
    """
    if _is_analytical_followup_or_chart_request(question):
        return "SELECT"

    prompt = f"""
    You are an expert SQL intent classifier.
    Classify the following natural language request into EXACTLY ONE of the following SQL intents:
    - SELECT (for retrieving, reading, querying, summarizing, or viewing data)
    - INSERT (for adding, appending, inserting new records or rows)
    - UPDATE (for modifying, updating, changing values of existing records or rows)
    - DELETE (for removing, deleting, erasing records or rows)
    - MERGE (for merging, upserting records)
    - CREATE (for creating tables, indexes, schemas)
    - ALTER (for modifying table structure, adding columns, changing types)
    - DROP (for deleting, dropping tables permanently)
    - RENAME (for renaming tables or columns)
    - TRUNCATE (for clearing, truncating, emptying tables)

    User Request: "{question}"

    Return ONLY the uppercase word of the intent. Do not include quotes, markdown, explanations, or any other words.
    Example output: UPDATE
    """

    try:
        system_prompt = "You are a precise SQL intent classifier. Output ONLY the uppercase intent word."
        intent = call_llm(system_prompt, prompt, temperature=0.0).upper()
        
        valid_intents = ["SELECT", "INSERT", "UPDATE", "DELETE", "MERGE", "CREATE", "ALTER", "DROP", "RENAME", "TRUNCATE"]
        
        if intent not in valid_intents:
            # Fallback based on keywords
            q_lower = question.lower()
            if any(w in q_lower for w in ["select", "show", "get", "list", "display", "find"]):
                return "SELECT"
            if any(w in q_lower for w in ["insert", "add", "append"]):
                return "INSERT"
            if any(w in q_lower for w in ["update", "modify", "change", "set"]):
                return "UPDATE"
            if any(w in q_lower for w in ["delete", "remove", "erase"]):
                return "DELETE"
            if any(w in q_lower for w in ["drop"]):
                return "DROP"
            if any(w in q_lower for w in ["truncate", "clear", "empty"]):
                return "TRUNCATE"
            if any(w in q_lower for w in ["alter", "add column", "drop column"]):
                return "ALTER"
            if any(w in q_lower for w in ["create"]):
                return "CREATE"
            if any(w in q_lower for w in ["rename"]):
                return "RENAME"
            return "SELECT"
        return intent
    except Exception as e:
        print("Intent detection error:", e)
        return "SELECT"
