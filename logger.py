"""
Structured Logging & Cost Tracking Module.

Every query goes through a complete audit trail:
  1. User question received
  2. Prompt guardrail result
  3. LLM call — tokens in/out, model, latency
  4. SQL validation result — all checks
  5. Database execution — rows returned, latency
  6. Final answer delivered

Cost tracking uses Anthropic's current published pricing.
All logs are stored in SQLite alongside query results for the dashboard.

This is critical for production BI chatbots:
  - Audit trail for compliance
  - Cost attribution per user/session
  - Performance monitoring
  - Debugging failed queries
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any


# ── Pricing constants (per million tokens, as of 2024) ────────────────────────

MODEL_PRICING = {
    # model_name: (input_cost_per_1M, output_cost_per_1M)
    "claude-3-5-sonnet-20241022": (3.00,  15.00),
    "claude-3-5-haiku-20241022":  (0.80,   4.00),
    "claude-3-opus-20240229":     (15.00,  75.00),
    "claude-3-haiku-20240307":    (0.25,   1.25),
    # Fallback
    "default":                    (3.00,  15.00),
}


def compute_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    """Compute USD cost for a single LLM call."""
    pricing = MODEL_PRICING.get(model, MODEL_PRICING["default"])
    input_cost  = (input_tokens  / 1_000_000) * pricing[0]
    output_cost = (output_tokens / 1_000_000) * pricing[1]
    return round(input_cost + output_cost, 6)


# ── Log entry models ───────────────────────────────────────────────────────────

class QueryStatus(str, Enum):
    SUCCESS          = "success"
    BLOCKED_PROMPT   = "blocked_prompt"
    BLOCKED_SQL      = "blocked_sql"
    LLM_ERROR        = "llm_error"
    DB_ERROR         = "db_error"
    NO_SQL_GENERATED = "no_sql_generated"


@dataclass
class LLMCallLog:
    model: str
    input_tokens: int
    output_tokens: int
    latency_ms: float
    cost_usd: float
    prompt_chars: int
    response_chars: int


@dataclass
class SQLExecutionLog:
    raw_sql: str
    sanitized_sql: str
    validation_passed: bool
    validation_reason: str
    checks_run: list[str]
    checks_failed: list[str]
    rows_returned: int
    execution_ms: float
    db_error: str = ""


@dataclass
class QueryLog:
    """Complete audit record for a single chatbot interaction."""
    query_id: str = field(default_factory=lambda: str(uuid.uuid4())[:8])
    session_id: str = ""
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    # Input
    user_question: str = ""
    question_length: int = 0

    # Prompt guardrail
    prompt_safe: bool = True
    prompt_block_reason: str = ""

    # LLM
    llm: LLMCallLog | None = None

    # SQL
    sql: SQLExecutionLog | None = None

    # Output
    status: QueryStatus = QueryStatus.SUCCESS
    answer_length: int = 0
    total_latency_ms: float = 0.0
    total_cost_usd: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        d = {
            "query_id": self.query_id,
            "session_id": self.session_id,
            "timestamp": self.timestamp,
            "user_question": self.user_question,
            "question_length": self.question_length,
            "prompt_safe": self.prompt_safe,
            "prompt_block_reason": self.prompt_block_reason,
            "status": self.status.value,
            "answer_length": self.answer_length,
            "total_latency_ms": round(self.total_latency_ms, 1),
            "total_cost_usd": self.total_cost_usd,
        }
        if self.llm:
            d.update({
                "llm_model": self.llm.model,
                "llm_input_tokens": self.llm.input_tokens,
                "llm_output_tokens": self.llm.output_tokens,
                "llm_latency_ms": round(self.llm.latency_ms, 1),
                "llm_cost_usd": self.llm.cost_usd,
            })
        if self.sql:
            d.update({
                "sql_validation_passed": self.sql.validation_passed,
                "sql_validation_reason": self.sql.validation_reason,
                "sql_rows_returned": self.sql.rows_returned,
                "sql_execution_ms": round(self.sql.execution_ms, 1),
                "raw_sql": self.sql.raw_sql[:500],  # truncate for storage
                "sanitized_sql": self.sql.sanitized_sql[:500],
            })
        return d


# ── Logger class ───────────────────────────────────────────────────────────────

class QueryLogger:
    """
    Persists query audit logs to SQLite.
    Also provides aggregation methods for the cost dashboard.
    """

    LOG_SCHEMA = """
    CREATE TABLE IF NOT EXISTS query_logs (
        query_id            TEXT PRIMARY KEY,
        session_id          TEXT,
        timestamp           TEXT,
        user_question       TEXT,
        question_length     INTEGER,
        prompt_safe         INTEGER,
        prompt_block_reason TEXT,
        status              TEXT,
        answer_length       INTEGER,
        total_latency_ms    REAL,
        total_cost_usd      REAL,
        llm_model           TEXT,
        llm_input_tokens    INTEGER,
        llm_output_tokens   INTEGER,
        llm_latency_ms      REAL,
        llm_cost_usd        REAL,
        sql_validation_passed INTEGER,
        sql_validation_reason TEXT,
        sql_rows_returned   INTEGER,
        sql_execution_ms    REAL,
        raw_sql             TEXT,
        sanitized_sql       TEXT
    );
    """

    def __init__(self, db_path: str = "data/query_logs.db"):
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _init_db(self) -> None:
        with sqlite3.connect(str(self._db_path)) as conn:
            conn.executescript(self.LOG_SCHEMA)

    def log(self, entry: QueryLog) -> None:
        """Persist a single query log entry."""
        d = entry.to_dict()
        cols   = ", ".join(d.keys())
        pholds = ", ".join(["?"] * len(d))
        vals   = list(d.values())
        with sqlite3.connect(str(self._db_path)) as conn:
            conn.execute(f"INSERT OR REPLACE INTO query_logs ({cols}) VALUES ({pholds})", vals)

    # ── Analytics ──────────────────────────────────────────────────────────────

    def get_recent_logs(self, limit: int = 50) -> list[dict]:
        with sqlite3.connect(str(self._db_path)) as conn:
            conn.row_factory = sqlite3.Row
            cur = conn.execute(
                "SELECT * FROM query_logs ORDER BY timestamp DESC LIMIT ?", (limit,)
            )
            return [dict(row) for row in cur.fetchall()]

    def get_cost_summary(self) -> dict[str, Any]:
        """Aggregate cost and usage stats for the dashboard."""
        with sqlite3.connect(str(self._db_path)) as conn:
            conn.row_factory = sqlite3.Row

            # Total stats
            cur = conn.execute("""
                SELECT
                    COUNT(*)                        AS total_queries,
                    SUM(total_cost_usd)             AS total_cost,
                    AVG(total_cost_usd)             AS avg_cost_per_query,
                    MAX(total_cost_usd)             AS max_cost,
                    SUM(llm_input_tokens)           AS total_input_tokens,
                    SUM(llm_output_tokens)          AS total_output_tokens,
                    AVG(total_latency_ms)           AS avg_latency_ms,
                    SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) AS successful,
                    SUM(CASE WHEN status LIKE 'blocked%' THEN 1 ELSE 0 END) AS blocked,
                    SUM(CASE WHEN status LIKE '%error' THEN 1 ELSE 0 END) AS errors
                FROM query_logs
            """)
            totals = dict(cur.fetchone() or {})

            # Cost by model
            cur = conn.execute("""
                SELECT llm_model, COUNT(*) AS queries, ROUND(SUM(llm_cost_usd),4) AS cost
                FROM query_logs WHERE llm_model IS NOT NULL
                GROUP BY llm_model
            """)
            by_model = [dict(r) for r in cur.fetchall()]

            # Daily cost trend (last 14 days)
            cur = conn.execute("""
                SELECT DATE(timestamp) AS day,
                       COUNT(*) AS queries,
                       ROUND(SUM(total_cost_usd),4) AS daily_cost
                FROM query_logs
                WHERE timestamp >= DATE('now', '-14 days')
                GROUP BY DATE(timestamp)
                ORDER BY day
            """)
            daily = [dict(r) for r in cur.fetchall()]

            # Status breakdown
            cur = conn.execute("""
                SELECT status, COUNT(*) AS count
                FROM query_logs GROUP BY status
            """)
            by_status = [dict(r) for r in cur.fetchall()]

            return {
                "totals": totals,
                "by_model": by_model,
                "daily_trend": daily,
                "by_status": by_status,
            }

    def get_cost_projection(self, queries_per_day: int, model: str = "claude-3-5-sonnet-20241022") -> dict:
        """
        Estimate monthly cost for a given query volume and model.
        Uses actual average token counts from logs if available, otherwise estimates.
        """
        with sqlite3.connect(str(self._db_path)) as conn:
            cur = conn.execute(
                "SELECT AVG(llm_input_tokens), AVG(llm_output_tokens) FROM query_logs WHERE llm_model = ?",
                (model,)
            )
            row = cur.fetchone()

        avg_in  = row[0] if row and row[0] else 600   # typical for analytics prompts
        avg_out = row[1] if row and row[1] else 200   # typical for SQL + brief explanation

        pricing = MODEL_PRICING.get(model, MODEL_PRICING["default"])
        cost_per_query = (avg_in / 1_000_000 * pricing[0]) + (avg_out / 1_000_000 * pricing[1])

        return {
            "model": model,
            "avg_input_tokens": round(avg_in),
            "avg_output_tokens": round(avg_out),
            "cost_per_query_usd": round(cost_per_query, 5),
            "daily_cost_usd": round(cost_per_query * queries_per_day, 4),
            "monthly_cost_usd": round(cost_per_query * queries_per_day * 30, 2),
            "annual_cost_usd": round(cost_per_query * queries_per_day * 365, 2),
        }
