"""
LLM Query Generation Engine.

Converts natural language business questions into validated SQL using Claude.

Pipeline:
  1. Prompt guardrail — block injections / off-topic
  2. Build system prompt — schema + rules + few-shot examples
  3. Call Claude API — generate SQL
  4. Extract SQL from response — handle markdown fences
  5. SQL guardrail — validate & sanitize
  6. Execute query — return DataFrame
  7. Summarize results — natural language answer
  8. Log everything

The system prompt is carefully engineered to:
  - Tell the LLM about the exact schema
  - Give it SQL dialect hints (SQLite)
  - Provide few-shot examples of good queries
  - Instruct it to return ONLY SQL, no explanation in the first response
  - Handle ambiguous questions gracefully
"""

from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd

from src.database.setup import get_schema_description
from src.guardrails.validator import SQLGuardrails, PromptGuardrails, ValidationResult
from src.logging_system.logger import (
    QueryLog, QueryLogger, QueryStatus,
    LLMCallLog, SQLExecutionLog, compute_cost,
)


# ── Few-shot examples embedded in system prompt ───────────────────────────────

FEW_SHOT_EXAMPLES = """
EXAMPLE QUESTIONS AND CORRECT SQL:

Q: Show me revenue by region last quarter
A: SELECT r.region_name, ROUND(SUM(o.total_amount), 2) AS revenue, COUNT(o.order_id) AS order_count
   FROM orders o JOIN regions r ON o.region_id = r.region_id
   WHERE o.status = 'completed'
   AND strftime('%Y-%m', o.order_date) BETWEEN
       strftime('%Y-%m', DATE('now', 'start of month', '-3 months'))
       AND strftime('%Y-%m', DATE('now', 'start of month', '-1 month'))
   GROUP BY r.region_name ORDER BY revenue DESC

Q: Which products have the highest gross margin?
A: SELECT p.product_name, p.category,
          ROUND(SUM(oi.line_total), 2) AS revenue,
          ROUND(SUM(oi.line_total - p.cost_price * oi.quantity), 2) AS gross_profit,
          ROUND(100.0 * (SUM(oi.line_total) - SUM(p.cost_price * oi.quantity)) / NULLIF(SUM(oi.line_total), 0), 1) AS margin_pct
   FROM order_items oi JOIN products p ON oi.product_id = p.product_id
   JOIN orders o ON oi.order_id = o.order_id
   WHERE o.status = 'completed'
   GROUP BY p.product_id ORDER BY margin_pct DESC LIMIT 10

Q: How many new customers signed up each month this year?
A: SELECT strftime('%Y-%m', signup_date) AS month, COUNT(*) AS new_customers
   FROM customers
   WHERE strftime('%Y', signup_date) = strftime('%Y', 'now')
   GROUP BY month ORDER BY month

Q: What is the average order value by customer segment?
A: SELECT c.segment, ROUND(AVG(o.total_amount), 2) AS avg_order_value,
          COUNT(DISTINCT o.order_id) AS total_orders,
          ROUND(SUM(o.total_amount), 2) AS total_revenue
   FROM orders o JOIN customers c ON o.customer_id = c.customer_id
   WHERE o.status = 'completed'
   GROUP BY c.segment ORDER BY avg_order_value DESC

Q: Show marketing ROI by acquisition channel
A: SELECT ms.channel,
          ROUND(SUM(ms.spend_usd), 2) AS total_spend,
          SUM(ms.conversions) AS total_conversions,
          ROUND(SUM(ms.spend_usd) / NULLIF(SUM(ms.conversions), 0), 2) AS cost_per_acquisition,
          COUNT(DISTINCT c.customer_id) AS customers_acquired
   FROM marketing_spend ms
   LEFT JOIN customers c ON c.acquisition_channel = ms.channel
   GROUP BY ms.channel ORDER BY cost_per_acquisition ASC
"""


def build_system_prompt() -> str:
    """Construct the full system prompt for the SQL generation LLM."""
    schema = get_schema_description()
    return f"""You are an expert data analyst assistant for ShopFlow, an e-commerce analytics platform.
Your job is to convert natural language business questions into accurate SQLite SQL queries.

{schema}

{FEW_SHOT_EXAMPLES}

RULES:
1. Return ONLY a valid SQLite SQL SELECT query — no explanation, no markdown, no comments
2. Always filter orders with status = 'completed' unless the user explicitly asks about other statuses
3. Use proper SQLite date functions: strftime(), DATE(), datetime()
4. For "last quarter": use the 3 months before the current month
5. For "this year": use strftime('%Y', order_date) = strftime('%Y', 'now')
6. Round monetary values to 2 decimal places using ROUND()
7. Use NULLIF() to prevent division by zero in ratio calculations
8. Always include ORDER BY for ranking/top queries
9. If the question is ambiguous, make the most reasonable assumption
10. If the question cannot be answered with the available schema, respond with exactly: CANNOT_ANSWER

SQL ONLY. No prose. No markdown fences. No explanation."""


def build_summary_prompt(question: str, sql: str, results_json: str) -> str:
    """Prompt to turn query results into a clear business answer."""
    return f"""You are a data analyst explaining query results to a business user.

User question: {question}

SQL that was run:
{sql}

Query results (JSON):
{results_json}

Write a clear, concise business summary of these results in 2-4 sentences.
- Use plain English, not SQL terminology
- Include specific numbers from the results
- Highlight the most important insight
- If results are empty, explain what that means
- Do not mention SQL, databases, or technical details"""


# ── Result dataclass ───────────────────────────────────────────────────────────

@dataclass
class QueryResponse:
    """Complete response from the analytics chatbot for one question."""
    question: str
    status: QueryStatus
    sql: str = ""
    sanitized_sql: str = ""
    dataframe: pd.DataFrame | None = None
    answer: str = ""
    validation_result: ValidationResult | None = None
    error_message: str = ""
    query_log: QueryLog | None = None

    @property
    def success(self) -> bool:
        return self.status == QueryStatus.SUCCESS

    @property
    def row_count(self) -> int:
        return len(self.dataframe) if self.dataframe is not None else 0


# ── Main engine ────────────────────────────────────────────────────────────────

class AnalyticsChatbot:
    """
    End-to-end analytics chatbot:
      NL question → LLM → SQL → Guardrails → DB → NL answer

    Usage:
        bot = AnalyticsChatbot(db_path="data/shopflow.db", api_key="sk-ant-...")
        response = bot.ask("What were the top 5 products by revenue last month?")
        print(response.answer)
        print(response.dataframe)
    """

    def __init__(
        self,
        db_path: str = "data/shopflow.db",
        api_key: str | None = None,
        model: str = "claude-3-5-sonnet-20241022",
        log_path: str = "data/query_logs.db",
        session_id: str = "default",
    ):
        self._db_path    = db_path
        self._model      = model
        self._session_id = session_id
        self._api_key    = api_key

        self._sql_guard    = SQLGuardrails(max_rows=500)
        self._prompt_guard = PromptGuardrails()
        self._logger       = QueryLogger(log_path)
        self._system_prompt = build_system_prompt()

    # ── Public API ─────────────────────────────────────────────────────────────

    def ask(self, question: str) -> QueryResponse:
        """
        Main entry point. Takes a natural language question, returns a full response.
        All steps are logged regardless of success/failure.
        """
        qlog = QueryLog(session_id=self._session_id, user_question=question, question_length=len(question))
        t_start = time.perf_counter()

        try:
            response = self._pipeline(question, qlog)
        except Exception as e:
            response = QueryResponse(
                question=question,
                status=QueryStatus.LLM_ERROR,
                error_message=str(e),
                query_log=qlog,
            )
            qlog.status = QueryStatus.LLM_ERROR

        qlog.total_latency_ms = (time.perf_counter() - t_start) * 1000
        qlog.total_cost_usd   = qlog.llm.cost_usd if qlog.llm else 0.0
        qlog.status           = response.status
        qlog.answer_length    = len(response.answer)
        response.query_log    = qlog
        self._logger.log(qlog)

        return response

    # ── Pipeline steps ─────────────────────────────────────────────────────────

    def _pipeline(self, question: str, qlog: QueryLog) -> QueryResponse:
        # ── Step 1: Prompt guardrail ───────────────────────────────────────────
        safe, reason = self._prompt_guard.validate_question(question)
        qlog.prompt_safe = safe
        qlog.prompt_block_reason = reason

        if not safe:
            return QueryResponse(
                question=question,
                status=QueryStatus.BLOCKED_PROMPT,
                error_message=f"Question blocked: {reason}",
                answer=f"⚠️ I can't process that request: {reason}",
            )

        # ── Step 2: Generate SQL via LLM ──────────────────────────────────────
        sql_raw, llm_log = self._call_llm(question)
        qlog.llm = llm_log

        if not sql_raw:
            return QueryResponse(
                question=question,
                status=QueryStatus.NO_SQL_GENERATED,
                error_message="LLM did not return SQL",
                answer="I wasn't able to generate a SQL query for that question. Try rephrasing.",
            )

        if sql_raw.strip().upper() == "CANNOT_ANSWER":
            return QueryResponse(
                question=question,
                status=QueryStatus.NO_SQL_GENERATED,
                sql=sql_raw,
                answer="I don't have the data needed to answer that question with the available schema.",
            )

        # ── Step 3: SQL guardrails ────────────────────────────────────────────
        validation = self._sql_guard.validate(sql_raw)

        sql_log = SQLExecutionLog(
            raw_sql=sql_raw,
            sanitized_sql=validation.sanitized_sql,
            validation_passed=validation.passed,
            validation_reason=validation.reason,
            checks_run=validation.checks_run,
            checks_failed=validation.checks_failed,
            rows_returned=0,
            execution_ms=0.0,
        )
        qlog.sql = sql_log

        if not validation.passed:
            return QueryResponse(
                question=question,
                status=QueryStatus.BLOCKED_SQL,
                sql=sql_raw,
                validation_result=validation,
                error_message=validation.reason,
                answer=f"⚠️ The generated SQL was blocked by security guardrails: {validation.reason}",
            )

        # ── Step 4: Execute query ─────────────────────────────────────────────
        df, exec_ms, db_error = self._execute_sql(validation.sanitized_sql)
        sql_log.execution_ms  = exec_ms

        if db_error:
            sql_log.db_error = db_error
            return QueryResponse(
                question=question,
                status=QueryStatus.DB_ERROR,
                sql=sql_raw,
                sanitized_sql=validation.sanitized_sql,
                validation_result=validation,
                error_message=db_error,
                answer=f"⚠️ Database error: {db_error}",
            )

        sql_log.rows_returned = len(df)

        # ── Step 5: Generate natural language summary ─────────────────────────
        answer = self._summarize_results(question, validation.sanitized_sql, df)

        return QueryResponse(
            question=question,
            status=QueryStatus.SUCCESS,
            sql=sql_raw,
            sanitized_sql=validation.sanitized_sql,
            dataframe=df,
            answer=answer,
            validation_result=validation,
        )

    def _call_llm(self, question: str) -> tuple[str, LLMCallLog]:
        """Call Claude API to generate SQL. Returns (sql_string, log)."""
        import anthropic

        client = anthropic.Anthropic(api_key=self._api_key)
        t0     = time.perf_counter()

        message = client.messages.create(
            model=self._model,
            max_tokens=1024,
            system=self._system_prompt,
            messages=[{"role": "user", "content": question}],
        )

        latency_ms    = (time.perf_counter() - t0) * 1000
        input_tokens  = message.usage.input_tokens
        output_tokens = message.usage.output_tokens
        cost          = compute_cost(self._model, input_tokens, output_tokens)

        raw_text = message.content[0].text if message.content else ""
        sql      = self._extract_sql(raw_text)

        llm_log = LLMCallLog(
            model=self._model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=latency_ms,
            cost_usd=cost,
            prompt_chars=len(question),
            response_chars=len(raw_text),
        )
        return sql, llm_log

    def _extract_sql(self, text: str) -> str:
        """
        Extract SQL from LLM response. Handles:
          - Plain SQL
          - ```sql ... ``` markdown fences
          - ```...``` without language tag
        """
        text = text.strip()

        # Strip markdown code fences
        fence_match = re.search(r"```(?:sql)?\s*([\s\S]+?)```", text, re.IGNORECASE)
        if fence_match:
            return fence_match.group(1).strip()

        # If it looks like SQL (starts with SELECT or WITH), return as-is
        if re.match(r"^\s*(SELECT|WITH)\s", text, re.IGNORECASE):
            return text

        # Try to find SQL block within mixed text
        sql_match = re.search(r"(SELECT\s[\s\S]+?)(?:\n\n|$)", text, re.IGNORECASE)
        if sql_match:
            return sql_match.group(1).strip()

        return text  # Return whatever we got — guardrails will handle it

    def _execute_sql(self, sql: str) -> tuple[pd.DataFrame, float, str]:
        """Execute SQL against the analytics database. Returns (df, latency_ms, error)."""
        t0 = time.perf_counter()
        try:
            conn = sqlite3.connect(self._db_path)
            df   = pd.read_sql_query(sql, conn)
            conn.close()
            return df, (time.perf_counter() - t0) * 1000, ""
        except Exception as e:
            return pd.DataFrame(), (time.perf_counter() - t0) * 1000, str(e)

    def _summarize_results(self, question: str, sql: str, df: pd.DataFrame) -> str:
        """Call Claude again to produce a plain-English summary of the results."""
        import anthropic

        if df.empty:
            return "The query returned no results. This could mean there's no data matching your criteria."

        # Limit rows sent to LLM for summarization (keep costs low)
        results_sample = df.head(20).to_json(orient="records", date_format="iso")

        try:
            client  = anthropic.Anthropic(api_key=self._api_key)
            message = client.messages.create(
                model=self._model,
                max_tokens=512,
                messages=[{
                    "role": "user",
                    "content": build_summary_prompt(question, sql, results_sample)
                }],
            )
            return message.content[0].text.strip()
        except Exception as e:
            # Fallback — generate summary from data without LLM
            return self._fallback_summary(df)

    def _fallback_summary(self, df: pd.DataFrame) -> str:
        """Produce a basic summary without a second LLM call."""
        n_rows = len(df)
        n_cols = len(df.columns)
        cols   = ", ".join(df.columns[:5])
        return (
            f"Query returned {n_rows} row{'s' if n_rows != 1 else ''} "
            f"with {n_cols} column{'s' if n_cols != 1 else ''} ({cols}{'...' if n_cols > 5 else ''})."
        )

    # ── Utilities ──────────────────────────────────────────────────────────────

    @property
    def logger(self) -> QueryLogger:
        return self._logger

    def get_suggested_questions(self) -> list[str]:
        """Return example questions users can click to explore the data."""
        return [
            "Show me total revenue by region for last quarter",
            "Which are the top 5 products by revenue this year?",
            "What is the average order value by customer segment?",
            "Show monthly revenue trend for the past 12 months",
            "Which acquisition channel has the best conversion rate?",
            "How many new customers signed up each month this year?",
            "What is the revenue split between web, mobile, and API channels?",
            "Show me the top 10 customers by lifetime value",
            "What products have the highest gross profit margin?",
            "Compare revenue this year vs last year by region",
        ]
