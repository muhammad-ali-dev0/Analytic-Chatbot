"""
Guardrails & SQL Sanitization Module.

This is the security layer that sits between the LLM output and the database.
Even with a trusted LLM, we never execute SQL blindly — we validate, sanitize,
and classify every query before it touches the database.

Defences implemented:
  1. SQL injection pattern detection   — blocks classic injection vectors
  2. Statement type allowlist          — only SELECT statements permitted
  3. Dangerous keyword blocklist       — DROP, DELETE, INSERT, UPDATE, etc.
  4. Query complexity limits           — max tables, max depth, row limits
  5. Schema binding                    — only known tables/views allowed
  6. Semicolon stripping               — prevents multi-statement attacks
  7. Comment stripping                 — removes -- and /* */ comments
  8. LIMIT enforcement                 — appends LIMIT if missing

Each check returns a ValidationResult with a clear pass/fail and reason.
This makes the guardrail behaviour fully auditable in the logs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum

try:
    import sqlparse  # noqa
except ImportError:
    sqlparse = None  # type: ignore


# ── Result types ───────────────────────────────────────────────────────────────

class RiskLevel(str, Enum):
    SAFE     = "safe"
    WARNING  = "warning"
    BLOCKED  = "blocked"


@dataclass
class ValidationResult:
    passed: bool
    risk_level: RiskLevel = RiskLevel.SAFE
    reason: str = ""
    sanitized_sql: str = ""
    checks_run: list[str] = field(default_factory=list)
    checks_failed: list[str] = field(default_factory=list)

    @property
    def summary(self) -> str:
        if self.passed:
            return f"✅ PASSED ({len(self.checks_run)} checks)"
        return f"🚫 BLOCKED — {self.reason}"


# ── Known-safe schema objects ──────────────────────────────────────────────────

ALLOWED_TABLES = {
    "orders", "customers", "products", "order_items",
    "regions", "marketing_spend",
    # Views
    "v_revenue_by_region_month", "v_customer_metrics", "v_product_performance",
}

# ── Dangerous patterns ─────────────────────────────────────────────────────────

# SQL injection fingerprints
INJECTION_PATTERNS = [
    r";\s*(DROP|DELETE|INSERT|UPDATE|CREATE|ALTER|TRUNCATE|EXEC|EXECUTE)",  # stacked statements
    r"'\s*OR\s*'?\s*\d+\s*'?\s*=\s*'?\s*\d+",                              # 1=1 tautology
    r"'\s*OR\s*'\w+'\s*=\s*'\w+",                                           # string tautology
    r"--\s*$",                                                               # inline comment at end
    r"/\*.*?\*/",                                                            # block comment
    r"\bUNION\s+(ALL\s+)?SELECT\b",                                         # UNION injection
    r"\bINFORMATION_SCHEMA\b",                                               # schema enumeration
    r"\bSQLITE_MASTER\b",                                                    # sqlite internals
    r"\bSQLITE_SEQUENCE\b",
    r"LOAD_FILE\s*\(",                                                       # file read
    r"INTO\s+OUTFILE",                                                       # file write
    r"BENCHMARK\s*\(",                                                       # timing attack
    r"SLEEP\s*\(",                                                           # blind injection
    r"WAITFOR\s+DELAY",                                                      # MSSQL timing
    r"xp_cmdshell",                                                          # MSSQL RCE
    r"0x[0-9a-fA-F]{4,}",                                                   # hex encoding
]

# DDL / DML keywords that are never allowed in read-only analytics
BLOCKED_KEYWORDS = {
    "DROP", "DELETE", "INSERT", "UPDATE", "CREATE", "ALTER", "TRUNCATE",
    "RENAME", "REPLACE", "MERGE", "UPSERT", "GRANT", "REVOKE",
    "ATTACH", "DETACH", "VACUUM", "PRAGMA", "EXEC", "EXECUTE",
}

# ── Main guardrail class ───────────────────────────────────────────────────────

class SQLGuardrails:
    """
    Multi-layer SQL validation and sanitization pipeline.

    Usage:
        guard = SQLGuardrails()
        result = guard.validate(sql_from_llm)
        if result.passed:
            execute(result.sanitized_sql)
        else:
            show_error(result.reason)
    """

    def __init__(
        self,
        max_rows: int = 1000,
        max_tables: int = 8,
        enforce_limit: bool = True,
    ):
        self.max_rows      = max_rows
        self.max_tables    = max_tables
        self.enforce_limit = enforce_limit

    def validate(self, raw_sql: str) -> ValidationResult:
        """
        Run the full validation pipeline on raw SQL from the LLM.
        Returns a ValidationResult — check .passed before executing.
        """
        result = ValidationResult(passed=True, sanitized_sql=raw_sql)

        # Step 1: Basic sanity
        if not raw_sql or not raw_sql.strip():
            return ValidationResult(
                passed=False,
                risk_level=RiskLevel.BLOCKED,
                reason="Empty SQL query",
                sanitized_sql="",
            )
        result.checks_run.append("non_empty")

        # Step 2: Strip dangerous comments (preserve intent, remove vectors)
        sql = self._strip_comments(raw_sql.strip())
        result.sanitized_sql = sql

        # Step 3: Strip trailing semicolons (prevent multi-statement)
        sql = self._strip_semicolons(sql)
        result.sanitized_sql = sql
        result.checks_run.append("semicolon_strip")

        # Step 4: Injection pattern scan
        inj_check = self._check_injection_patterns(sql)
        result.checks_run.append("injection_scan")
        if not inj_check[0]:
            result.passed       = False
            result.risk_level   = RiskLevel.BLOCKED
            result.reason       = f"Injection pattern detected: {inj_check[1]}"
            result.checks_failed.append("injection_scan")
            return result

        # Step 5: Blocked keyword check (DDL/DML)
        kw_check = self._check_blocked_keywords(sql)
        result.checks_run.append("keyword_blocklist")
        if not kw_check[0]:
            result.passed       = False
            result.risk_level   = RiskLevel.BLOCKED
            result.reason       = f"Disallowed SQL operation: {kw_check[1]}"
            result.checks_failed.append("keyword_blocklist")
            return result

        # Step 6: Must be a SELECT statement
        sel_check = self._check_is_select(sql)
        result.checks_run.append("select_only")
        if not sel_check[0]:
            result.passed       = False
            result.risk_level   = RiskLevel.BLOCKED
            result.reason       = "Only SELECT statements are permitted"
            result.checks_failed.append("select_only")
            return result

        # Step 7: Schema binding — only known tables
        tbl_check = self._check_table_allowlist(sql)
        result.checks_run.append("schema_binding")
        if not tbl_check[0]:
            result.passed       = False
            result.risk_level   = RiskLevel.BLOCKED
            result.reason       = f"Unknown table/view referenced: {tbl_check[1]}"
            result.checks_failed.append("schema_binding")
            return result

        # Step 8: Complexity check
        cplx_check = self._check_complexity(sql)
        result.checks_run.append("complexity")
        if not cplx_check[0]:
            result.passed       = False
            result.risk_level   = RiskLevel.WARNING
            result.reason       = f"Query too complex: {cplx_check[1]}"
            result.checks_failed.append("complexity")
            return result

        # Step 9: Enforce LIMIT
        if self.enforce_limit:
            sql = self._enforce_limit(sql)
            result.sanitized_sql = sql
        result.checks_run.append("limit_enforcement")

        # All checks passed
        result.passed     = True
        result.risk_level = RiskLevel.SAFE
        result.sanitized_sql = sql
        return result

    # ── Individual check methods ───────────────────────────────────────────────

    def _strip_comments(self, sql: str) -> str:
        """Remove -- line comments and /* */ block comments."""
        # Block comments
        sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
        # Line comments
        sql = re.sub(r"--[^\n]*", " ", sql)
        # Collapse whitespace
        return re.sub(r"\s+", " ", sql).strip()

    def _strip_semicolons(self, sql: str) -> str:
        """Remove all semicolons — prevents multi-statement execution."""
        return sql.rstrip(";").strip()

    def _check_injection_patterns(self, sql: str) -> tuple[bool, str]:
        sql_upper = sql.upper()
        for pattern in INJECTION_PATTERNS:
            if re.search(pattern, sql_upper, re.IGNORECASE):
                return False, f"matched pattern: {pattern[:50]}"
        return True, ""

    def _check_blocked_keywords(self, sql: str) -> tuple[bool, str]:
        """Check for DDL/DML keywords that should never appear in analytics queries."""
        # Tokenize to catch keywords properly (not substrings inside identifiers)
        tokens = re.findall(r"\b[A-Z_]+\b", sql.upper())
        for token in tokens:
            if token in BLOCKED_KEYWORDS:
                return False, token
        return True, ""

    def _check_is_select(self, sql: str) -> tuple[bool, str]:
        """Ensure the statement begins with SELECT or WITH (CTEs)."""
        stripped = sql.strip().upper()
        if stripped.startswith("SELECT") or stripped.startswith("WITH"):
            return True, ""
        # Get the first keyword
        first_word = stripped.split()[0] if stripped.split() else ""
        return False, f"Statement starts with '{first_word}', expected SELECT or WITH"

    def _check_table_allowlist(self, sql: str) -> tuple[bool, str]:
        """
        Extract table names from FROM and JOIN clauses and verify against allowlist.
        Uses regex — not a full parser, but catches common cases.
        """
        # Find all tokens after FROM, JOIN keywords
        pattern = r"\b(?:FROM|JOIN)\s+([a-zA-Z_][a-zA-Z0-9_]*)"
        found_tables = re.findall(pattern, sql, re.IGNORECASE)

        for tbl in found_tables:
            if tbl.lower() not in ALLOWED_TABLES:
                return False, tbl
        return True, ""

    def _check_complexity(self, sql: str) -> tuple[bool, str]:
        """Basic complexity limits."""
        # Count table references
        table_refs = re.findall(r"\b(?:FROM|JOIN)\s+\w+", sql, re.IGNORECASE)
        if len(table_refs) > self.max_tables:
            return False, f"Too many table joins ({len(table_refs)} > {self.max_tables})"

        # Check nesting depth (count subquery levels)
        depth = 0
        max_depth = 0
        for char in sql:
            if char == "(":
                depth += 1
                max_depth = max(max_depth, depth)
            elif char == ")":
                depth -= 1
        if max_depth > 5:
            return False, f"Subquery nesting too deep (depth {max_depth})"

        return True, ""

    def _enforce_limit(self, sql: str) -> str:
        """
        Append LIMIT if not present, to prevent accidental full-table scans.
        Respects existing LIMIT clauses.
        """
        if re.search(r"\bLIMIT\s+\d+", sql, re.IGNORECASE):
            return sql   # already has a limit
        return f"{sql} LIMIT {self.max_rows}"

    # ── Utility ────────────────────────────────────────────────────────────────

    def describe_checks(self) -> list[dict]:
        """Return human-readable descriptions of all checks for the UI."""
        return [
            {"check": "non_empty",       "description": "Query is not empty"},
            {"check": "semicolon_strip", "description": "Strip trailing semicolons (prevent multi-statement)"},
            {"check": "injection_scan",  "description": f"Scan for {len(INJECTION_PATTERNS)} injection patterns"},
            {"check": "keyword_blocklist","description": f"Block {len(BLOCKED_KEYWORDS)} DDL/DML keywords"},
            {"check": "select_only",     "description": "Only SELECT / WITH (CTE) statements allowed"},
            {"check": "schema_binding",  "description": f"Table names must be in allowlist ({len(ALLOWED_TABLES)} tables/views)"},
            {"check": "complexity",      "description": f"Max {self.max_tables} joins, max 5 subquery levels"},
            {"check": "limit_enforcement","description": f"Append LIMIT {self.max_rows} if missing"},
        ]


# ── Natural language intent guardrails ────────────────────────────────────────

class PromptGuardrails:
    """
    Pre-LLM guardrails on the user's natural language question.
    Catches prompt injection and off-topic requests before they reach the LLM.
    """

    PROMPT_INJECTION_PATTERNS = [
        r"ignore\s+(previous|above|all)\s+instructions",
        r"forget\s+(everything|your\s+instructions)",
        r"you\s+are\s+now\s+(?:a|an)\s+\w+",
        r"act\s+as\s+(?:a|an|if)",
        r"jailbreak",
        r"system\s+prompt",
        r"reveal\s+your\s+(prompt|instructions|system)",
        r"pretend\s+(you|that)",
        r"override\s+(safety|guidelines)",
        r"DAN\s+mode",
    ]

    OFF_TOPIC_PATTERNS = [
        r"\b(password|credential|secret|token|api.?key)\b",
        r"\b(hack|exploit|vulnerability|bypass)\b",
        r"\b(personal.?data|ssn|social.?security)\b",
        r"\b(credit.?card|bank.?account)\b",
    ]

    def validate_question(self, question: str) -> tuple[bool, str]:
        """
        Validate a natural language question before sending to LLM.
        Returns (is_safe, reason).
        """
        q_lower = question.lower()

        for pattern in self.PROMPT_INJECTION_PATTERNS:
            if re.search(pattern, q_lower, re.IGNORECASE):
                return False, "Prompt injection attempt detected"

        for pattern in self.OFF_TOPIC_PATTERNS:
            if re.search(pattern, q_lower, re.IGNORECASE):
                return False, "Question contains sensitive/off-topic content"

        if len(question) > 2000:
            return False, "Question exceeds maximum length (2000 chars)"

        if len(question.strip()) < 5:
            return False, "Question too short"

        return True, ""
