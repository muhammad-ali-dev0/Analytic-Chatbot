"""
Database Module — SQLite with realistic e-commerce sample data.

Schema simulates a mid-sized SaaS/e-commerce company with:
  - orders          : transactions with revenue, status, channel
  - customers       : demographics, segments, acquisition
  - products        : catalog with categories and margins
  - order_items     : line items linking orders to products
  - regions         : geographic hierarchy
  - marketing_spend : CAC / campaign spend by channel

This gives the LLM rich join opportunities and real business questions to answer.
"""

from __future__ import annotations

import random
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

# ── Schema DDL ─────────────────────────────────────────────────────────────────

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS regions (
    region_id   TEXT PRIMARY KEY,
    region_name TEXT NOT NULL,
    country     TEXT NOT NULL,
    timezone    TEXT
);

CREATE TABLE IF NOT EXISTS customers (
    customer_id        TEXT PRIMARY KEY,
    first_name         TEXT NOT NULL,
    last_name          TEXT NOT NULL,
    email              TEXT UNIQUE NOT NULL,
    region_id          TEXT REFERENCES regions(region_id),
    segment            TEXT CHECK(segment IN ('enterprise','mid-market','smb','consumer')),
    acquisition_channel TEXT,
    signup_date        DATE NOT NULL,
    is_active          INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS products (
    product_id   TEXT PRIMARY KEY,
    product_name TEXT NOT NULL,
    category     TEXT NOT NULL,
    subcategory  TEXT,
    unit_price   REAL NOT NULL,
    cost_price   REAL NOT NULL,
    is_active    INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS orders (
    order_id       TEXT PRIMARY KEY,
    customer_id    TEXT REFERENCES customers(customer_id),
    order_date     DATE NOT NULL,
    status         TEXT CHECK(status IN ('completed','pending','cancelled','refunded')),
    channel        TEXT CHECK(channel IN ('web','mobile','api','partner')),
    total_amount   REAL NOT NULL,
    discount_pct   REAL DEFAULT 0,
    region_id      TEXT REFERENCES regions(region_id)
);

CREATE TABLE IF NOT EXISTS order_items (
    item_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id    TEXT REFERENCES orders(order_id),
    product_id  TEXT REFERENCES products(product_id),
    quantity    INTEGER NOT NULL,
    unit_price  REAL NOT NULL,
    line_total  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS marketing_spend (
    spend_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    month     TEXT NOT NULL,
    channel   TEXT NOT NULL,
    spend_usd REAL NOT NULL,
    leads     INTEGER DEFAULT 0,
    conversions INTEGER DEFAULT 0
);

-- Helpful views for common business questions
CREATE VIEW IF NOT EXISTS v_revenue_by_region_month AS
SELECT
    r.region_name,
    strftime('%Y-%m', o.order_date) AS month,
    COUNT(DISTINCT o.order_id)      AS order_count,
    ROUND(SUM(o.total_amount), 2)   AS revenue,
    ROUND(AVG(o.total_amount), 2)   AS avg_order_value
FROM orders o
JOIN regions r ON o.region_id = r.region_id
WHERE o.status = 'completed'
GROUP BY r.region_name, strftime('%Y-%m', o.order_date);

CREATE VIEW IF NOT EXISTS v_customer_metrics AS
SELECT
    c.customer_id,
    c.first_name || ' ' || c.last_name AS full_name,
    c.segment,
    c.acquisition_channel,
    r.region_name,
    COUNT(DISTINCT o.order_id)          AS total_orders,
    ROUND(SUM(o.total_amount), 2)       AS lifetime_value,
    ROUND(AVG(o.total_amount), 2)       AS avg_order_value,
    MAX(o.order_date)                   AS last_order_date,
    MIN(o.order_date)                   AS first_order_date
FROM customers c
LEFT JOIN orders o ON c.customer_id = o.customer_id AND o.status = 'completed'
LEFT JOIN regions r ON c.region_id = r.region_id
GROUP BY c.customer_id;

CREATE VIEW IF NOT EXISTS v_product_performance AS
SELECT
    p.product_name,
    p.category,
    p.subcategory,
    SUM(oi.quantity)                      AS units_sold,
    ROUND(SUM(oi.line_total), 2)          AS total_revenue,
    ROUND(SUM(oi.line_total - p.cost_price * oi.quantity), 2) AS gross_profit,
    ROUND(AVG(oi.unit_price), 2)          AS avg_selling_price
FROM products p
JOIN order_items oi ON p.product_id = oi.product_id
JOIN orders o ON oi.order_id = o.order_id
WHERE o.status = 'completed'
GROUP BY p.product_id;
"""

# ── Seed data generators ───────────────────────────────────────────────────────

REGIONS = [
    ("r_ne",  "North East",  "USA",    "America/New_York"),
    ("r_se",  "South East",  "USA",    "America/New_York"),
    ("r_mw",  "Midwest",     "USA",    "America/Chicago"),
    ("r_sw",  "South West",  "USA",    "America/Denver"),
    ("r_we",  "West",        "USA",    "America/Los_Angeles"),
    ("r_uk",  "UK",          "UK",     "Europe/London"),
    ("r_eu",  "Europe",      "EU",     "Europe/Berlin"),
    ("r_ap",  "Asia Pacific","APAC",   "Asia/Singapore"),
]

PRODUCTS = [
    ("p_001", "Analytics Pro",      "Software",  "Analytics",  299.0,  45.0),
    ("p_002", "Analytics Enterprise","Software", "Analytics", 999.0, 120.0),
    ("p_003", "Data Connector Basic","Software", "Integration", 99.0,  15.0),
    ("p_004", "Data Connector Pro",  "Software", "Integration", 249.0,  30.0),
    ("p_005", "Dashboard Templates", "Software", "BI",          49.0,   5.0),
    ("p_006", "API Access Starter",  "Service",  "API",        149.0,  20.0),
    ("p_007", "API Access Pro",      "Service",  "API",        499.0,  60.0),
    ("p_008", "Consulting 1hr",      "Service",  "Professional",150.0, 30.0),
    ("p_009", "Training Package",    "Service",  "Education",  399.0,  80.0),
    ("p_010", "Storage Add-on 100GB","Hardware", "Storage",     79.0,  25.0),
]

FIRST_NAMES = ["Alice","Bob","Carol","David","Emma","Frank","Grace","Henry","Iris","Jack",
               "Karen","Liam","Maya","Noah","Olivia","Peter","Quinn","Rachel","Sam","Tara"]
LAST_NAMES  = ["Smith","Johnson","Williams","Brown","Jones","Garcia","Miller","Davis",
               "Wilson","Moore","Taylor","Anderson","Thomas","Jackson","White","Harris"]
CHANNELS    = ["web","mobile","api","partner"]
ACQ_CHANNELS= ["organic","paid_search","social","referral","email","event"]
SEGMENTS    = ["enterprise","mid-market","smb","consumer"]
STATUSES    = ["completed","completed","completed","completed","pending","cancelled","refunded"]


def build_database(db_path: str = "data/shopflow.db") -> str:
    """
    Create and seed the SQLite database. Idempotent — safe to call multiple times.
    Returns the db_path.
    """
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(str(path))
    cur  = conn.cursor()

    # Create schema
    cur.executescript(SCHEMA_SQL)

    # Skip seeding if already populated
    cur.execute("SELECT COUNT(*) FROM orders")
    if cur.fetchone()[0] > 0:
        conn.close()
        return str(path)

    rng = random.Random(42)

    # Regions
    cur.executemany(
        "INSERT OR IGNORE INTO regions VALUES (?,?,?,?)", REGIONS
    )

    # Products
    cur.executemany(
        "INSERT OR IGNORE INTO products VALUES (?,?,?,?,?,?,1)", PRODUCTS
    )

    # Customers — 500 rows
    customers = []
    for i in range(1, 501):
        cid      = f"cust_{i:04d}"
        fname    = rng.choice(FIRST_NAMES)
        lname    = rng.choice(LAST_NAMES)
        email    = f"{fname.lower()}.{lname.lower()}{i}@example.com"
        region   = rng.choice([r[0] for r in REGIONS])
        segment  = rng.choice(SEGMENTS)
        acq      = rng.choice(ACQ_CHANNELS)
        days_ago = rng.randint(30, 1095)
        signup   = (datetime.now() - timedelta(days=days_ago)).strftime("%Y-%m-%d")
        customers.append((cid, fname, lname, email, region, segment, acq, signup, 1))

    cur.executemany(
        "INSERT OR IGNORE INTO customers VALUES (?,?,?,?,?,?,?,?,?)", customers
    )

    # Orders + order_items — ~2000 orders over last 2 years
    order_rows = []
    item_rows  = []
    region_ids = [r[0] for r in REGIONS]

    for i in range(1, 2001):
        oid      = f"ord_{i:05d}"
        cid      = f"cust_{rng.randint(1,500):04d}"
        days_ago = rng.randint(1, 730)
        odate    = (datetime.now() - timedelta(days=days_ago)).strftime("%Y-%m-%d")
        status   = rng.choice(STATUSES)
        channel  = rng.choice(CHANNELS)
        region   = rng.choice(region_ids)
        disc     = rng.choice([0, 0, 0, 5, 10, 15, 20])

        # 1-4 items per order
        n_items = rng.randint(1, 4)
        order_total = 0.0
        for j in range(n_items):
            prod     = rng.choice(PRODUCTS)
            qty      = rng.randint(1, 5)
            up       = prod[4] * (1 - disc / 100)
            lt       = round(up * qty, 2)
            order_total += lt
            item_rows.append((oid, prod[0], qty, round(up, 2), lt))

        order_total = round(order_total, 2)
        order_rows.append((oid, cid, odate, status, channel, order_total, disc, region))

    cur.executemany(
        "INSERT OR IGNORE INTO orders VALUES (?,?,?,?,?,?,?,?)", order_rows
    )
    cur.executemany(
        "INSERT OR IGNORE INTO order_items(order_id,product_id,quantity,unit_price,line_total) VALUES (?,?,?,?,?)",
        item_rows
    )

    # Marketing spend — 24 months × 6 channels
    spend_rows = []
    for m in range(24):
        month_str = (datetime.now() - timedelta(days=30 * m)).strftime("%Y-%m")
        for ch in ACQ_CHANNELS:
            base_spend = {"organic": 2000, "paid_search": 15000, "social": 8000,
                          "referral": 1000, "email": 3000, "event": 5000}.get(ch, 3000)
            spend      = round(base_spend * rng.uniform(0.8, 1.3), 2)
            leads      = int(spend / rng.uniform(15, 40))
            conv       = int(leads * rng.uniform(0.05, 0.25))
            spend_rows.append((month_str, ch, spend, leads, conv))

    cur.executemany(
        "INSERT INTO marketing_spend(month,channel,spend_usd,leads,conversions) VALUES (?,?,?,?,?)",
        spend_rows
    )

    conn.commit()
    conn.close()
    return str(path)


def get_schema_description() -> str:
    """
    Return a human-readable schema description for inclusion in LLM prompts.
    This tells the LLM exactly what tables/columns are available.
    """
    return """
DATABASE SCHEMA — ShopFlow Analytics (SQLite)

TABLE: orders
  order_id       TEXT PK   — Unique order identifier (e.g. ord_00123)
  customer_id    TEXT FK   — References customers.customer_id
  order_date     DATE      — Date of order (YYYY-MM-DD)
  status         TEXT      — 'completed' | 'pending' | 'cancelled' | 'refunded'
  channel        TEXT      — 'web' | 'mobile' | 'api' | 'partner'
  total_amount   REAL      — Order total in USD
  discount_pct   REAL      — Discount percentage applied (0-20)
  region_id      TEXT FK   — References regions.region_id

TABLE: customers
  customer_id        TEXT PK  — Unique customer ID (e.g. cust_0042)
  first_name         TEXT
  last_name          TEXT
  email              TEXT
  region_id          TEXT FK  — References regions.region_id
  segment            TEXT     — 'enterprise' | 'mid-market' | 'smb' | 'consumer'
  acquisition_channel TEXT    — 'organic' | 'paid_search' | 'social' | 'referral' | 'email' | 'event'
  signup_date        DATE
  is_active          INTEGER  — 1=active, 0=inactive

TABLE: products
  product_id   TEXT PK
  product_name TEXT      — e.g. 'Analytics Pro', 'API Access Pro'
  category     TEXT      — 'Software' | 'Service' | 'Hardware'
  subcategory  TEXT      — e.g. 'Analytics', 'Integration', 'API', 'Professional'
  unit_price   REAL      — Selling price in USD
  cost_price   REAL      — Cost/COGS in USD
  is_active    INTEGER

TABLE: order_items
  item_id    INTEGER PK (auto)
  order_id   TEXT FK   — References orders.order_id
  product_id TEXT FK   — References products.product_id
  quantity   INTEGER
  unit_price REAL      — Actual selling price (may differ from list price)
  line_total REAL      — quantity × unit_price

TABLE: regions
  region_id   TEXT PK  — e.g. 'r_ne', 'r_we', 'r_eu'
  region_name TEXT     — e.g. 'North East', 'West', 'Europe', 'Asia Pacific'
  country     TEXT     — 'USA' | 'UK' | 'EU' | 'APAC'
  timezone    TEXT

TABLE: marketing_spend
  spend_id    INTEGER PK (auto)
  month       TEXT    — Format: YYYY-MM
  channel     TEXT    — 'organic' | 'paid_search' | 'social' | 'referral' | 'email' | 'event'
  spend_usd   REAL    — Marketing spend in USD
  leads       INTEGER — Number of leads generated
  conversions INTEGER — Number of paying conversions

VIEWS (pre-built for common questions):
  v_revenue_by_region_month  — region_name, month, order_count, revenue, avg_order_value
  v_customer_metrics         — customer totals: lifetime_value, total_orders, avg_order_value
  v_product_performance      — product sales: units_sold, total_revenue, gross_profit

NOTES:
  - Revenue questions should filter status = 'completed' unless asked otherwise
  - "Last quarter" = most recent full quarter based on order_date
  - "This year" = current calendar year
  - Monetary values are in USD
  - Use strftime('%Y-%m', order_date) for monthly grouping
  - Use strftime('%Y', order_date) for yearly grouping
  - For quarter: use CASE WHEN strftime('%m', order_date) IN ('01','02','03') THEN 'Q1' etc.
"""
