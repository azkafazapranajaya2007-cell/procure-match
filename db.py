import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Union


DEFAULT_DB_PATH = Path(__file__).resolve().parent / "procure_match.db"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS purchase_orders (
    po_number TEXT PRIMARY KEY,
    vendor_name TEXT NOT NULL,
    item_code TEXT NOT NULL,
    ordered_qty INTEGER NOT NULL CHECK (ordered_qty > 0),
    unit_price REAL NOT NULL CHECK (unit_price >= 0),
    currency TEXT NOT NULL DEFAULT 'IDR',
    tax_rate_pct REAL NOT NULL DEFAULT 0.0 CHECK (tax_rate_pct >= 0),
    fx_rate_to_base REAL NOT NULL DEFAULT 1.0 CHECK (fx_rate_to_base > 0),
    status TEXT NOT NULL DEFAULT 'OPEN',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS po_line_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    po_number TEXT NOT NULL,
    line_no INTEGER NOT NULL CHECK (line_no > 0),
    item_code TEXT NOT NULL,
    ordered_qty INTEGER NOT NULL CHECK (ordered_qty > 0),
    unit_price REAL NOT NULL CHECK (unit_price >= 0),
    tax_rate_pct REAL,
    UNIQUE(po_number, line_no),
    FOREIGN KEY (po_number) REFERENCES purchase_orders(po_number)
);

CREATE TABLE IF NOT EXISTS goods_receipts (
    gr_number TEXT PRIMARY KEY,
    po_number TEXT NOT NULL,
    received_qty INTEGER NOT NULL CHECK (received_qty >= 0),
    received_at TEXT NOT NULL,
    FOREIGN KEY (po_number) REFERENCES purchase_orders(po_number)
);

CREATE TABLE IF NOT EXISTS gr_line_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    gr_number TEXT NOT NULL,
    po_number TEXT NOT NULL,
    line_no INTEGER NOT NULL CHECK (line_no > 0),
    item_code TEXT NOT NULL,
    received_qty INTEGER NOT NULL CHECK (received_qty >= 0),
    UNIQUE(gr_number, line_no),
    FOREIGN KEY (gr_number) REFERENCES goods_receipts(gr_number),
    FOREIGN KEY (po_number) REFERENCES purchase_orders(po_number)
);

CREATE TABLE IF NOT EXISTS vendor_invoices (
    invoice_number TEXT PRIMARY KEY,
    po_number TEXT NOT NULL,
    vendor_name TEXT NOT NULL,
    billed_qty INTEGER NOT NULL CHECK (billed_qty > 0),
    billed_unit_price REAL NOT NULL CHECK (billed_unit_price >= 0),
    invoice_date TEXT NOT NULL,
    FOREIGN KEY (po_number) REFERENCES purchase_orders(po_number)
);

CREATE TABLE IF NOT EXISTS invoice_line_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_number TEXT NOT NULL,
    po_number TEXT NOT NULL,
    line_no INTEGER NOT NULL CHECK (line_no > 0),
    item_code TEXT NOT NULL,
    billed_qty INTEGER NOT NULL CHECK (billed_qty > 0),
    billed_unit_price REAL NOT NULL CHECK (billed_unit_price >= 0),
    UNIQUE(invoice_number, line_no),
    FOREIGN KEY (invoice_number) REFERENCES vendor_invoices(invoice_number),
    FOREIGN KEY (po_number) REFERENCES purchase_orders(po_number)
);

CREATE TABLE IF NOT EXISTS credit_memos (
    memo_number TEXT PRIMARY KEY,
    po_number TEXT NOT NULL,
    invoice_number TEXT,
    item_code TEXT,
    line_no INTEGER,
    returned_qty INTEGER NOT NULL CHECK (returned_qty > 0),
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY (po_number) REFERENCES purchase_orders(po_number),
    FOREIGN KEY (invoice_number) REFERENCES vendor_invoices(invoice_number)
);

CREATE TABLE IF NOT EXISTS tolerance_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rule_name TEXT NOT NULL UNIQUE,
    item_code TEXT,
    currency TEXT,
    min_invoice_amount REAL NOT NULL DEFAULT 0.0 CHECK (min_invoice_amount >= 0),
    max_invoice_amount REAL,
    tolerance_pct REAL NOT NULL CHECK (tolerance_pct >= 0),
    priority INTEGER NOT NULL DEFAULT 100
);

CREATE TABLE IF NOT EXISTS approval_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_number TEXT NOT NULL,
    po_number TEXT NOT NULL,
    vendor_name TEXT NOT NULL,
    risk_score REAL NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL DEFAULT 'PENDING_APPROVAL',
    requested_reason TEXT NOT NULL,
    decision_notes TEXT NOT NULL DEFAULT '',
    decided_by TEXT,
    requested_at TEXT NOT NULL,
    decided_at TEXT,
    FOREIGN KEY (invoice_number) REFERENCES vendor_invoices(invoice_number),
    FOREIGN KEY (po_number) REFERENCES purchase_orders(po_number)
);

CREATE TABLE IF NOT EXISTS webhook_deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_number TEXT NOT NULL,
    po_number TEXT NOT NULL,
    event_type TEXT NOT NULL,
    target_url TEXT,
    payload_json TEXT NOT NULL,
    signature_hmac TEXT,
    delivery_status TEXT NOT NULL,
    http_status INTEGER,
    response_body TEXT,
    retry_count INTEGER NOT NULL DEFAULT 0,
    max_retries INTEGER NOT NULL DEFAULT 3,
    delivered_at TEXT NOT NULL,
    FOREIGN KEY (invoice_number) REFERENCES vendor_invoices(invoice_number),
    FOREIGN KEY (po_number) REFERENCES purchase_orders(po_number)
);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    idempotency_key TEXT PRIMARY KEY,
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_number TEXT NOT NULL,
    po_number TEXT NOT NULL,
    vendor_name TEXT NOT NULL,
    ordered_qty INTEGER NOT NULL,
    received_qty INTEGER NOT NULL,
    billed_qty INTEGER NOT NULL,
    po_unit_price REAL NOT NULL,
    billed_unit_price REAL NOT NULL,
    price_variance_pct REAL NOT NULL,
    currency TEXT NOT NULL DEFAULT 'IDR',
    tax_rate_pct REAL NOT NULL DEFAULT 0.0,
    fx_rate_to_base REAL NOT NULL DEFAULT 1.0,
    net_amount_base REAL NOT NULL DEFAULT 0.0,
    tax_amount_base REAL NOT NULL DEFAULT 0.0,
    gross_amount_base REAL NOT NULL DEFAULT 0.0,
    risk_score REAL NOT NULL DEFAULT 0.0,
    anomaly_flags TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    reason TEXT NOT NULL,
    override_status TEXT,
    override_reason TEXT,
    overridden_by TEXT,
    overridden_at TEXT,
    evaluated_at TEXT NOT NULL,
    FOREIGN KEY (invoice_number) REFERENCES vendor_invoices(invoice_number),
    FOREIGN KEY (po_number) REFERENCES purchase_orders(po_number)
);

CREATE TABLE IF NOT EXISTS audit_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_number TEXT NOT NULL,
    po_number TEXT NOT NULL,
    previous_status TEXT,
    new_status TEXT NOT NULL,
    reason TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT 'system',
    changed_at TEXT NOT NULL,
    FOREIGN KEY (invoice_number) REFERENCES vendor_invoices(invoice_number),
    FOREIGN KEY (po_number) REFERENCES purchase_orders(po_number)
);

CREATE INDEX IF NOT EXISTS idx_po_lines_po ON po_line_items(po_number);
CREATE INDEX IF NOT EXISTS idx_gr_lines_gr ON gr_line_items(gr_number);
CREATE INDEX IF NOT EXISTS idx_gr_lines_po ON gr_line_items(po_number);
CREATE INDEX IF NOT EXISTS idx_inv_lines_inv ON invoice_line_items(invoice_number);
CREATE INDEX IF NOT EXISTS idx_gr_po_number ON goods_receipts(po_number);
CREATE INDEX IF NOT EXISTS idx_inv_po_number ON vendor_invoices(po_number);
CREATE INDEX IF NOT EXISTS idx_memo_po_number ON credit_memos(po_number);
CREATE INDEX IF NOT EXISTS idx_tol_priority ON tolerance_rules(priority ASC, id ASC);
CREATE INDEX IF NOT EXISTS idx_approval_inv ON approval_requests(invoice_number);
CREATE INDEX IF NOT EXISTS idx_webhook_inv ON webhook_deliveries(invoice_number);
CREATE INDEX IF NOT EXISTS idx_audit_status ON audit_results(status);
CREATE INDEX IF NOT EXISTS idx_audit_vendor ON audit_results(vendor_name);
CREATE INDEX IF NOT EXISTS idx_history_invoice ON audit_history(invoice_number);
"""


def _ensure_columns(conn: sqlite3.Connection) -> None:
    """Safely add columns when upgrading an existing SQLite database."""
    po_cols = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(purchase_orders)").fetchall()
    }
    if "tax_rate_pct" not in po_cols:
        conn.execute(
            "ALTER TABLE purchase_orders ADD COLUMN tax_rate_pct REAL NOT NULL DEFAULT 0.0"
        )
    if "fx_rate_to_base" not in po_cols:
        conn.execute(
            "ALTER TABLE purchase_orders ADD COLUMN fx_rate_to_base REAL NOT NULL DEFAULT 1.0"
        )

    memo_cols = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(credit_memos)").fetchall()
    }
    if "item_code" not in memo_cols:
        conn.execute("ALTER TABLE credit_memos ADD COLUMN item_code TEXT")
    if "line_no" not in memo_cols:
        conn.execute("ALTER TABLE credit_memos ADD COLUMN line_no INTEGER")

    wh_cols = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(webhook_deliveries)").fetchall()
    }
    if "signature_hmac" not in wh_cols:
        conn.execute("ALTER TABLE webhook_deliveries ADD COLUMN signature_hmac TEXT")
    if "retry_count" not in wh_cols:
        conn.execute(
            "ALTER TABLE webhook_deliveries ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0"
        )
    if "max_retries" not in wh_cols:
        conn.execute(
            "ALTER TABLE webhook_deliveries ADD COLUMN max_retries INTEGER NOT NULL DEFAULT 3"
        )

    audit_cols = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(audit_results)").fetchall()
    }
    migrations = {
        "currency": "ALTER TABLE audit_results ADD COLUMN currency TEXT NOT NULL DEFAULT 'IDR'",
        "tax_rate_pct": "ALTER TABLE audit_results ADD COLUMN tax_rate_pct REAL NOT NULL DEFAULT 0.0",
        "fx_rate_to_base": "ALTER TABLE audit_results ADD COLUMN fx_rate_to_base REAL NOT NULL DEFAULT 1.0",
        "net_amount_base": "ALTER TABLE audit_results ADD COLUMN net_amount_base REAL NOT NULL DEFAULT 0.0",
        "tax_amount_base": "ALTER TABLE audit_results ADD COLUMN tax_amount_base REAL NOT NULL DEFAULT 0.0",
        "gross_amount_base": "ALTER TABLE audit_results ADD COLUMN gross_amount_base REAL NOT NULL DEFAULT 0.0",
        "risk_score": "ALTER TABLE audit_results ADD COLUMN risk_score REAL NOT NULL DEFAULT 0.0",
        "anomaly_flags": "ALTER TABLE audit_results ADD COLUMN anomaly_flags TEXT NOT NULL DEFAULT ''",
        "override_status": "ALTER TABLE audit_results ADD COLUMN override_status TEXT",
        "override_reason": "ALTER TABLE audit_results ADD COLUMN override_reason TEXT",
        "overridden_by": "ALTER TABLE audit_results ADD COLUMN overridden_by TEXT",
        "overridden_at": "ALTER TABLE audit_results ADD COLUMN overridden_at TEXT",
    }
    for col_name, ddl in migrations.items():
        if col_name not in audit_cols:
            conn.execute(ddl)


def get_connection(db_path: Union[str, Path] = DEFAULT_DB_PATH) -> sqlite3.Connection:
    """Create and return a configured SQLite connection."""
    resolved_path = str(db_path) if db_path == ":memory:" else str(Path(db_path))
    conn = sqlite3.connect(resolved_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def init_db(db_path: Union[str, Path] = DEFAULT_DB_PATH) -> None:
    """Initialize all required tables, migrations, and indexes."""
    with closing(get_connection(db_path)) as conn:
        with conn:
            conn.executescript(SCHEMA_SQL)
            _ensure_columns(conn)
