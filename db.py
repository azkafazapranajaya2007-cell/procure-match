import sqlite3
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
    status TEXT NOT NULL DEFAULT 'OPEN',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS goods_receipts (
    gr_number TEXT PRIMARY KEY,
    po_number TEXT NOT NULL,
    received_qty INTEGER NOT NULL CHECK (received_qty >= 0),
    received_at TEXT NOT NULL,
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
    status TEXT NOT NULL,
    reason TEXT NOT NULL,
    evaluated_at TEXT NOT NULL,
    FOREIGN KEY (invoice_number) REFERENCES vendor_invoices(invoice_number),
    FOREIGN KEY (po_number) REFERENCES purchase_orders(po_number)
);

CREATE INDEX IF NOT EXISTS idx_gr_po_number ON goods_receipts(po_number);
CREATE INDEX IF NOT EXISTS idx_inv_po_number ON vendor_invoices(po_number);
CREATE INDEX IF NOT EXISTS idx_audit_status ON audit_results(status);
CREATE INDEX IF NOT EXISTS idx_audit_vendor ON audit_results(vendor_name);
"""


def get_connection(db_path: Union[str, Path] = DEFAULT_DB_PATH) -> sqlite3.Connection:
    """Create and return a configured SQLite connection."""
    resolved_path = str(db_path) if db_path == ":memory:" else str(Path(db_path))
    conn = sqlite3.connect(resolved_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def init_db(db_path: Union[str, Path] = DEFAULT_DB_PATH) -> None:
    """Initialize all required tables and indexes."""
    with get_connection(db_path) as conn:
        conn.executescript(SCHEMA_SQL)
        conn.commit()
