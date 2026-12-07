from contextlib import closing
import csv
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import hmac
import ipaddress
import json
from pathlib import Path
import sqlite3
from typing import Any, Dict, List, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from db import DEFAULT_DB_PATH, get_connection, init_db

STATUS_APPROVED = "APPROVED"
STATUS_HOLD_QTY_MISMATCH = "HOLD_QTY_MISMATCH"
STATUS_HOLD_PRICE_VARIANCE = "HOLD_PRICE_VARIANCE"
STATUS_REJECTED_OVERBILLED = "REJECTED_OVERBILLED"

VALID_STATUSES = {
    STATUS_APPROVED,
    STATUS_HOLD_QTY_MISMATCH,
    STATUS_HOLD_PRICE_VARIANCE,
    STATUS_REJECTED_OVERBILLED,
}

APPROVAL_PENDING = "PENDING_APPROVAL"
APPROVAL_APPROVED = "APPROVED"
APPROVAL_REJECTED = "REJECTED"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _to_decimal(value: Any, field_name: str) -> Decimal:
    try:
        dec = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError) as exc:
        raise ValueError(f"Invalid numeric value for '{field_name}': {value}") from exc
    if dec.is_nan() or dec.is_infinite():
        raise ValueError(f"Non-finite numeric value for '{field_name}': {value}")
    return dec


def _round_2(val: Decimal) -> float:
    return float(val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def validate_webhook_url(webhook_url: Optional[str]) -> Optional[str]:
    """Validate external webhook URL and block loopback/private/link-local/metadata hosts."""
    if webhook_url is None:
        return None
    cleaned = str(webhook_url).strip()
    if not cleaned:
        return None
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Webhook URL must use http or https scheme.")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("Webhook URL must contain a valid hostname.")
    if host in {"localhost", "metadata.google.internal"} or host.endswith(".local"):
        raise ValueError(f"Webhook target host '{host}' is not allowed.")
    try:
        ip_obj = ipaddress.ip_address(host)
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        ):
            raise ValueError(f"Webhook target IP '{host}' is restricted.")
    except ValueError as exc:
        if "restricted" in str(exc):
            raise
    return cleaned


def calculate_price_variance_pct(
    po_unit_price: float | Decimal, billed_unit_price: float | Decimal
) -> float:
    po_price = _to_decimal(po_unit_price, "po_unit_price")
    inv_price = _to_decimal(billed_unit_price, "billed_unit_price")
    if po_price < 0:
        raise ValueError("PO unit price cannot be negative.")
    if inv_price < 0:
        raise ValueError("Billed unit price cannot be negative.")
    if po_price == 0:
        return 0.0 if inv_price == 0 else 100.0
    variance_pct = ((inv_price - po_price) / po_price) * Decimal("100")
    return _round_2(variance_pct)


def compute_tax_and_fx_totals(
    qty: int | float | Decimal,
    unit_price: float | Decimal,
    tax_rate_pct: float | Decimal = 0.0,
    fx_rate_to_base: float | Decimal = 1.0,
) -> Dict[str, float]:
    q = _to_decimal(qty, "qty")
    p = _to_decimal(unit_price, "unit_price")
    tax_pct = _to_decimal(tax_rate_pct, "tax_rate_pct")
    fx = _to_decimal(fx_rate_to_base, "fx_rate_to_base")
    if q < 0 or p < 0 or tax_pct < 0 or fx <= 0:
        raise ValueError("Invalid quantity, price, tax rate, or FX rate.")

    net_doc = q * p
    tax_doc = net_doc * (tax_pct / Decimal("100"))
    gross_doc = net_doc + tax_doc

    return {
        "net_amount_doc": _round_2(net_doc),
        "tax_amount_doc": _round_2(tax_doc),
        "gross_amount_doc": _round_2(gross_doc),
        "net_amount_base": _round_2(net_doc * fx),
        "tax_amount_base": _round_2(tax_doc * fx),
        "gross_amount_base": _round_2(gross_doc * fx),
    }


def add_tolerance_rule(
    rule_name: str,
    tolerance_pct: float,
    item_code: Optional[str] = None,
    currency: Optional[str] = None,
    min_invoice_amount: float = 0.0,
    max_invoice_amount: Optional[float] = None,
    priority: int = 100,
    db_path: Path = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    init_db(db_path)
    name = str(rule_name).strip()
    if not name:
        raise ValueError("rule_name is required.")
    tol = _to_decimal(tolerance_pct, "tolerance_pct")
    if tol < 0:
        raise ValueError("tolerance_pct cannot be negative.")
    min_amt = _to_decimal(min_invoice_amount, "min_invoice_amount")
    if min_amt < 0:
        raise ValueError("min_invoice_amount cannot be negative.")
    max_amt = (
        _to_decimal(max_invoice_amount, "max_invoice_amount")
        if max_invoice_amount is not None and str(max_invoice_amount).strip() != ""
        else None
    )
    if max_amt is not None and max_amt < min_amt:
        raise ValueError("max_invoice_amount cannot be less than min_invoice_amount.")

    prio = int(priority)
    i_clean = str(item_code).strip() if item_code and str(item_code).strip() else None
    c_clean = (
        str(currency).strip().upper()
        if currency and str(currency).strip()
        else None
    )

    with closing(get_connection(db_path)) as conn:
        with conn:
            cur = conn.execute(
                """
                INSERT INTO tolerance_rules (
                    rule_name, item_code, currency, min_invoice_amount,
                    max_invoice_amount, tolerance_pct, priority
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name,
                    i_clean,
                    c_clean,
                    float(min_amt),
                    float(max_amt) if max_amt is not None else None,
                    float(tol),
                    prio,
                ),
            )
            row = conn.execute(
                "SELECT * FROM tolerance_rules WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
    return dict(row)


def list_tolerance_rules(db_path: Path = DEFAULT_DB_PATH) -> List[Dict[str, Any]]:
    init_db(db_path)
    with closing(get_connection(db_path)) as conn:
        rows = conn.execute(
            "SELECT * FROM tolerance_rules ORDER BY priority ASC, id ASC"
        ).fetchall()
    return [dict(r) for r in rows]


def resolve_tolerance_pct(
    default_tolerance_pct: float | Decimal,
    item_code: Optional[str] = None,
    currency: Optional[str] = None,
    invoice_amount: Optional[float | Decimal] = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> float:
    """Resolve most specific matching tolerance rule by priority, falling back to default."""
    init_db(db_path)
    base_tol = _to_decimal(default_tolerance_pct, "default_tolerance_pct")
    if base_tol < 0:
        raise ValueError("tolerance_pct cannot be negative.")
    i_norm = (item_code or "").strip().lower()
    c_norm = (currency or "").strip().upper()
    amt = (
        _to_decimal(invoice_amount, "invoice_amount")
        if invoice_amount is not None
        else None
    )

    with closing(get_connection(db_path)) as conn:
        rules = conn.execute(
            "SELECT * FROM tolerance_rules ORDER BY priority ASC, id ASC"
        ).fetchall()

    best_score = -1
    chosen_tol = base_tol
    for r in rules:
        ri = (r["item_code"] or "").strip().lower()
        rc = (r["currency"] or "").strip().upper()
        r_min = Decimal(str(r["min_invoice_amount"]))
        r_max = (
            Decimal(str(r["max_invoice_amount"]))
            if r["max_invoice_amount"] is not None
            else None
        )

        score = 0
        if ri:
            if i_norm and ri == i_norm:
                score += 2
            else:
                continue
        if rc:
            if c_norm and rc == c_norm:
                score += 1
            else:
                continue
        if amt is not None:
            if amt < r_min:
                continue
            if r_max is not None and amt > r_max:
                continue
            if r["max_invoice_amount"] is not None or float(r_min) > 0:
                score += 1

        if score > best_score:
            best_score = score
            chosen_tol = Decimal(str(r["tolerance_pct"]))

    return _round_2(chosen_tol)


def create_purchase_order(
    po_number: str,
    vendor_name: str,
    item_code: str,
    ordered_qty: int,
    unit_price: float,
    currency: str = "IDR",
    tax_rate_pct: float = 0.0,
    fx_rate_to_base: float = 1.0,
    db_path: Path = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    init_db(db_path)
    po_num = str(po_number).strip()
    vendor = str(vendor_name).strip()
    item = str(item_code).strip()
    if not po_num or not vendor or not item:
        raise ValueError("po_number, vendor_name, and item_code are required.")
    qty = int(ordered_qty)
    if qty <= 0:
        raise ValueError("ordered_qty must be greater than 0.")
    price = _to_decimal(unit_price, "unit_price")
    if price < 0:
        raise ValueError("unit_price cannot be negative.")
    tax_pct = _to_decimal(tax_rate_pct, "tax_rate_pct")
    fx_rate = _to_decimal(fx_rate_to_base, "fx_rate_to_base")
    if tax_pct < 0 or fx_rate <= 0:
        raise ValueError("Invalid tax_rate_pct or fx_rate_to_base.")

    curr = str(currency).strip().upper() or "IDR"
    created_at = _now_iso()

    with closing(get_connection(db_path)) as conn:
        with conn:
            conn.execute(
                """
                INSERT INTO purchase_orders (
                    po_number, vendor_name, item_code, ordered_qty, unit_price,
                    currency, tax_rate_pct, fx_rate_to_base, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?)
                """,
                (
                    po_num,
                    vendor,
                    item,
                    qty,
                    float(price),
                    curr,
                    float(tax_pct),
                    float(fx_rate),
                    created_at,
                ),
            )
            row = conn.execute(
                "SELECT * FROM purchase_orders WHERE po_number = ?", (po_num,)
            ).fetchone()
    return dict(row)


def add_po_line_item(
    po_number: str,
    line_no: int,
    item_code: str,
    ordered_qty: int,
    unit_price: float,
    tax_rate_pct: Optional[float] = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    init_db(db_path)
    po_num = str(po_number).strip()
    l_no = int(line_no)
    item = str(item_code).strip()
    qty = int(ordered_qty)
    price = _to_decimal(unit_price, "unit_price")
    if not po_num or l_no <= 0 or not item or qty <= 0 or price < 0:
        raise ValueError("Invalid PO line item fields.")

    with closing(get_connection(db_path)) as conn:
        po_row = conn.execute(
            "SELECT po_number, tax_rate_pct FROM purchase_orders WHERE po_number = ?",
            (po_num,),
        ).fetchone()
        if po_row is None:
            raise ValueError(f"Purchase order '{po_num}' does not exist.")
        eff_tax = (
            _to_decimal(tax_rate_pct, "tax_rate_pct")
            if tax_rate_pct is not None
            else Decimal(str(po_row["tax_rate_pct"]))
        )
        with conn:
            conn.execute(
                """
                INSERT INTO po_line_items (
                    po_number, line_no, item_code, ordered_qty, unit_price, tax_rate_pct
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (po_num, l_no, item, qty, float(price), float(eff_tax)),
            )
            row = conn.execute(
                "SELECT * FROM po_line_items WHERE po_number = ? AND line_no = ?",
                (po_num, l_no),
            ).fetchone()
    return dict(row)


def record_goods_receipt(
    gr_number: str,
    po_number: str,
    received_qty: int,
    received_at: Optional[str] = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    init_db(db_path)
    gr_num = str(gr_number).strip()
    po_num = str(po_number).strip()
    if not gr_num or not po_num:
        raise ValueError("gr_number and po_number are required.")
    qty = int(received_qty)
    if qty < 0:
        raise ValueError("received_qty cannot be negative.")
    ts = str(received_at).strip() if received_at else _now_iso()

    with closing(get_connection(db_path)) as conn:
        po_exists = conn.execute(
            "SELECT 1 FROM purchase_orders WHERE po_number = ?", (po_num,)
        ).fetchone()
        if po_exists is None:
            raise ValueError(
                f"Cannot record GR '{gr_num}': PO '{po_num}' does not exist."
            )
        with conn:
            conn.execute(
                """
                INSERT INTO goods_receipts (gr_number, po_number, received_qty, received_at)
                VALUES (?, ?, ?, ?)
                """,
                (gr_num, po_num, qty, ts),
            )
            row = conn.execute(
                "SELECT * FROM goods_receipts WHERE gr_number = ?", (gr_num,)
            ).fetchone()
    return dict(row)


def add_gr_line_item(
    gr_number: str,
    line_no: int,
    item_code: str,
    received_qty: int,
    db_path: Path = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    init_db(db_path)
    gr_num = str(gr_number).strip()
    l_no = int(line_no)
    item = str(item_code).strip()
    qty = int(received_qty)
    if not gr_num or l_no <= 0 or not item or qty < 0:
        raise ValueError("Invalid GR line item fields.")

    with closing(get_connection(db_path)) as conn:
        gr_row = conn.execute(
            "SELECT gr_number, po_number FROM goods_receipts WHERE gr_number = ?",
            (gr_num,),
        ).fetchone()
        if gr_row is None:
            raise ValueError(f"Goods receipt '{gr_num}' does not exist.")
        po_num = str(gr_row["po_number"])
        with conn:
            conn.execute(
                """
                INSERT INTO gr_line_items (
                    gr_number, po_number, line_no, item_code, received_qty
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (gr_num, po_num, l_no, item, qty),
            )
            row = conn.execute(
                "SELECT * FROM gr_line_items WHERE gr_number = ? AND line_no = ?",
                (gr_num, l_no),
            ).fetchone()
    return dict(row)


def record_credit_memo(
    memo_number: str,
    po_number: str,
    returned_qty: int,
    invoice_number: Optional[str] = None,
    item_code: Optional[str] = None,
    line_no: Optional[int] = None,
    reason: str = "",
    created_at: Optional[str] = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    init_db(db_path)
    m_num = str(memo_number).strip()
    po_num = str(po_number).strip()
    qty = int(returned_qty)
    if not m_num or not po_num:
        raise ValueError("memo_number and po_number are required.")
    if qty <= 0:
        raise ValueError("returned_qty must be greater than 0.")
    inv_clean = (
        str(invoice_number).strip()
        if invoice_number and str(invoice_number).strip()
        else None
    )
    item_clean = (
        str(item_code).strip() if item_code and str(item_code).strip() else None
    )
    l_no_clean = int(line_no) if line_no is not None else None
    ts = str(created_at).strip() if created_at else _now_iso()

    with closing(get_connection(db_path)) as conn:
        po_exists = conn.execute(
            "SELECT 1 FROM purchase_orders WHERE po_number = ?", (po_num,)
        ).fetchone()
        if po_exists is None:
            raise ValueError(f"Purchase order '{po_num}' does not exist.")
        with conn:
            conn.execute(
                """
                INSERT INTO credit_memos (
                    memo_number, po_number, invoice_number, item_code, line_no,
                    returned_qty, reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    m_num,
                    po_num,
                    inv_clean,
                    item_clean,
                    l_no_clean,
                    qty,
                    str(reason).strip(),
                    ts,
                ),
            )
            row = conn.execute(
                "SELECT * FROM credit_memos WHERE memo_number = ?", (m_num,)
            ).fetchone()
    return dict(row)


def record_vendor_invoice(
    invoice_number: str,
    po_number: str,
    vendor_name: str,
    billed_qty: int,
    billed_unit_price: float,
    invoice_date: Optional[str] = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    init_db(db_path)
    inv_num = str(invoice_number).strip()
    po_num = str(po_number).strip()
    vendor = str(vendor_name).strip()
    if not inv_num or not po_num or not vendor:
        raise ValueError("invoice_number, po_number, and vendor_name are required.")
    qty = int(billed_qty)
    if qty <= 0:
        raise ValueError("billed_qty must be greater than 0.")
    price = _to_decimal(billed_unit_price, "billed_unit_price")
    if price < 0:
        raise ValueError("billed_unit_price cannot be negative.")
    inv_dt = str(invoice_date).strip() if invoice_date else _now_iso()

    with closing(get_connection(db_path)) as conn:
        po_exists = conn.execute(
            "SELECT 1 FROM purchase_orders WHERE po_number = ?", (po_num,)
        ).fetchone()
        if po_exists is None:
            raise ValueError(
                f"Cannot record invoice '{inv_num}': PO '{po_num}' does not exist."
            )
        with conn:
            conn.execute(
                """
                INSERT INTO vendor_invoices (
                    invoice_number, po_number, vendor_name, billed_qty, billed_unit_price, invoice_date
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (inv_num, po_num, vendor, qty, float(price), inv_dt),
            )
            row = conn.execute(
                "SELECT * FROM vendor_invoices WHERE invoice_number = ?", (inv_num,)
            ).fetchone()
    return dict(row)


def add_invoice_line_item(
    invoice_number: str,
    line_no: int,
    item_code: str,
    billed_qty: int,
    billed_unit_price: float,
    db_path: Path = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    init_db(db_path)
    inv_num = str(invoice_number).strip()
    l_no = int(line_no)
    item = str(item_code).strip()
    qty = int(billed_qty)
    price = _to_decimal(billed_unit_price, "billed_unit_price")
    if not inv_num or l_no <= 0 or not item or qty <= 0 or price < 0:
        raise ValueError("Invalid invoice line item fields.")

    with closing(get_connection(db_path)) as conn:
        inv_row = conn.execute(
            "SELECT invoice_number, po_number FROM vendor_invoices WHERE invoice_number = ?",
            (inv_num,),
        ).fetchone()
        if inv_row is None:
            raise ValueError(f"Vendor invoice '{inv_num}' does not exist.")
        po_num = str(inv_row["po_number"])
        with conn:
            conn.execute(
                """
                INSERT INTO invoice_line_items (
                    invoice_number, po_number, line_no, item_code, billed_qty, billed_unit_price
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (inv_num, po_num, l_no, item, qty, float(price)),
            )
            row = conn.execute(
                "SELECT * FROM invoice_line_items WHERE invoice_number = ? AND line_no = ?",
                (inv_num, l_no),
            ).fetchone()
    return dict(row)


def _record_audit_history(
    conn: sqlite3.Connection,
    invoice_number: str,
    po_number: str,
    previous_status: Optional[str],
    new_status: str,
    actor: str,
    reason: str,
    changed_at: str,
) -> None:
    conn.execute(
        """
        INSERT INTO audit_history (
            invoice_number, po_number, previous_status, new_status, reason, actor, changed_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (invoice_number, po_number, previous_status, new_status, reason, actor, changed_at),
    )


def get_audit_history(
    invoice_number: Optional[str] = None, db_path: Path = DEFAULT_DB_PATH
) -> List[Dict[str, Any]]:
    init_db(db_path)
    with closing(get_connection(db_path)) as conn:
        if invoice_number and invoice_number.strip():
            rows = conn.execute(
                """
                SELECT * FROM audit_history
                WHERE invoice_number = ?
                ORDER BY id DESC
                """,
                (invoice_number.strip(),),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM audit_history ORDER BY id DESC"
            ).fetchall()
    return [dict(r) for r in rows]


def find_duplicate_invoices(db_path: Path = DEFAULT_DB_PATH) -> List[Dict[str, Any]]:
    init_db(db_path)
    with closing(get_connection(db_path)) as conn:
        rows = conn.execute(
            """
            SELECT
                po_number,
                vendor_name,
                billed_qty,
                billed_unit_price,
                COUNT(*) AS duplicate_count,
                GROUP_CONCAT(invoice_number, ', ') AS invoice_numbers
            FROM vendor_invoices
            GROUP BY po_number, vendor_name, billed_qty, billed_unit_price
            HAVING COUNT(*) > 1
            ORDER BY duplicate_count DESC, po_number ASC
            """
        ).fetchall()
    return [dict(r) for r in rows]


def detect_invoice_anomalies(
    invoice_number: str, db_path: Path = DEFAULT_DB_PATH
) -> Dict[str, Any]:
    init_db(db_path)
    inv_num = str(invoice_number).strip()
    with closing(get_connection(db_path)) as conn:
        inv = conn.execute(
            "SELECT * FROM vendor_invoices WHERE invoice_number = ?", (inv_num,)
        ).fetchone()
        if inv is None:
            raise ValueError(f"Invoice '{inv_num}' not found.")

        same_po_invs = conn.execute(
            """
            SELECT invoice_number, vendor_name, billed_qty, billed_unit_price, invoice_date
            FROM vendor_invoices
            WHERE po_number = ? AND invoice_number != ?
            """,
            (inv["po_number"], inv_num),
        ).fetchall()

        po = conn.execute(
            "SELECT * FROM purchase_orders WHERE po_number = ?", (inv["po_number"],)
        ).fetchone()

    flags: List[str] = []
    near_duplicates: List[str] = []
    for other in same_po_invs:
        same_qty = int(other["billed_qty"]) == int(inv["billed_qty"])
        same_price = (
            abs(float(other["billed_unit_price"]) - float(inv["billed_unit_price"])) < 1e-6
        )
        if same_qty and same_price:
            flags.append("EXACT_DUPLICATE_ON_PO")
            near_duplicates.append(str(other["invoice_number"]))
        elif same_qty or same_price:
            flags.append("NEAR_DUPLICATE_ON_PO")
            near_duplicates.append(str(other["invoice_number"]))

    if (
        po is not None
        and str(po["vendor_name"]).strip().lower() != str(inv["vendor_name"]).strip().lower()
    ):
        flags.append("VENDOR_MISMATCH_VS_PO")

    if len(same_po_invs) >= 2:
        flags.append("POSSIBLE_SPLIT_INVOICING")

    risk_score = min(100.0, float(len(flags) * 25))
    return {
        "invoice_number": inv_num,
        "po_number": str(inv["po_number"]),
        "anomaly_flags": flags,
        "near_duplicate_invoices": near_duplicates,
        "anomaly_risk_score": risk_score,
    }


def _compute_invoice_risk_score(
    status: str,
    abs_var_pct: Decimal,
    ordered_qty: int,
    net_received_qty: int,
    billed_qty: int,
    anomaly_score: float,
) -> float:
    score = Decimal("0")
    if status == STATUS_REJECTED_OVERBILLED:
        score += Decimal("55")
    elif status in (STATUS_HOLD_QTY_MISMATCH, STATUS_HOLD_PRICE_VARIANCE):
        score += Decimal("30")
    else:
        score += Decimal("5")

    if ordered_qty > 0 and billed_qty > ordered_qty:
        over_pct = (
            Decimal(billed_qty - ordered_qty) / Decimal(ordered_qty)
        ) * Decimal("100")
        score += min(Decimal("25"), over_pct)
    if net_received_qty < ordered_qty:
        score += Decimal("10")

    score += min(Decimal("20"), abs_var_pct * Decimal("2"))
    score += Decimal(str(anomaly_score)) * Decimal("0.35")
    if score > Decimal("100"):
        score = Decimal("100")
    return _round_2(score)


def evaluate_invoice_lines(
    invoice_number: str,
    price_tolerance_pct: float = 0.0,
    db_path: Path = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    init_db(db_path)
    inv_num = str(invoice_number).strip()
    if not inv_num:
        raise ValueError("invoice_number is required.")
    base_tol = _to_decimal(price_tolerance_pct, "price_tolerance_pct")
    if base_tol < 0:
        raise ValueError("price_tolerance_pct cannot be negative.")

    with closing(get_connection(db_path)) as conn:
        inv = conn.execute(
            "SELECT * FROM vendor_invoices WHERE invoice_number = ?", (inv_num,)
        ).fetchone()
        if inv is None:
            raise ValueError(f"Invoice '{inv_num}' not found.")
        po = conn.execute(
            "SELECT * FROM purchase_orders WHERE po_number = ?", (inv["po_number"],)
        ).fetchone()
        if po is None:
            raise ValueError(f"PO '{inv['po_number']}' not found.")

        inv_lines = conn.execute(
            "SELECT * FROM invoice_line_items WHERE invoice_number = ? ORDER BY line_no ASC",
            (inv_num,),
        ).fetchall()
        po_lines = conn.execute(
            "SELECT * FROM po_line_items WHERE po_number = ?", (inv["po_number"],)
        ).fetchall()
        gr_lines = conn.execute(
            """
            SELECT gli.item_code, gli.line_no, gli.received_qty
            FROM gr_line_items gli
            JOIN goods_receipts gr ON gr.gr_number = gli.gr_number
            WHERE gr.po_number = ?
            """,
            (inv["po_number"],),
        ).fetchall()
        cm_rows = conn.execute(
            """
            SELECT item_code, line_no, returned_qty
            FROM credit_memos
            WHERE po_number = ? AND (invoice_number IS NULL OR invoice_number = ?)
            """,
            (inv["po_number"], inv_num),
        ).fetchall()

    po_by_line = {int(r["line_no"]): r for r in po_lines}
    po_by_item = {str(r["item_code"]): r for r in po_lines}

    gr_qty_by_line: Dict[int, int] = {}
    gr_qty_by_item: Dict[str, int] = {}
    for g in gr_lines:
        l_no = int(g["line_no"])
        itm = str(g["item_code"])
        rq = int(g["received_qty"])
        gr_qty_by_line[l_no] = gr_qty_by_line.get(l_no, 0) + rq
        gr_qty_by_item[itm] = gr_qty_by_item.get(itm, 0) + rq

    cm_qty_by_line: Dict[int, int] = {}
    cm_qty_by_item: Dict[str, int] = {}
    for c in cm_rows:
        rq = int(c["returned_qty"])
        if c["line_no"] is not None:
            l_no = int(c["line_no"])
            cm_qty_by_line[l_no] = cm_qty_by_line.get(l_no, 0) + rq
        if c["item_code"]:
            itm = str(c["item_code"])
            cm_qty_by_item[itm] = cm_qty_by_item.get(itm, 0) + rq

    fx_rate = Decimal(str(po["fx_rate_to_base"]))
    default_tax = Decimal(str(po["tax_rate_pct"]))
    currency = str(po["currency"] or "IDR")

    evaluated_lines: List[Dict[str, Any]] = []
    net_doc_total = Decimal("0")
    tax_doc_total = Decimal("0")
    gross_doc_total = Decimal("0")
    net_base_total = Decimal("0")
    tax_base_total = Decimal("0")
    gross_base_total = Decimal("0")
    statuses_found: List[str] = []

    for line in inv_lines:
        l_no = int(line["line_no"])
        itm = str(line["item_code"])
        b_qty = int(line["billed_qty"])
        b_price = Decimal(str(line["billed_unit_price"]))

        po_l = po_by_line.get(l_no) or po_by_item.get(itm)
        if po_l is not None:
            o_qty = int(po_l["ordered_qty"])
            o_price = Decimal(str(po_l["unit_price"]))
            tax_pct = Decimal(str(po_l["tax_rate_pct"]))
        else:
            o_qty = int(po["ordered_qty"])
            o_price = Decimal(str(po["unit_price"]))
            tax_pct = default_tax

        raw_gr = gr_qty_by_line.get(l_no, gr_qty_by_item.get(itm, 0))
        ret_qty = cm_qty_by_line.get(l_no, cm_qty_by_item.get(itm, 0))
        net_gr = max(0, raw_gr - ret_qty)
        line_amt = Decimal(b_qty) * b_price
        eff_tol = Decimal(
            str(
                resolve_tolerance_pct(
                    base_tol,
                    item_code=itm,
                    currency=currency,
                    invoice_amount=line_amt,
                    db_path=db_path,
                )
            )
        )

        var_pct = Decimal(str(calculate_price_variance_pct(o_price, b_price)))
        if b_qty > o_qty or b_qty > net_gr:
            l_status = STATUS_REJECTED_OVERBILLED
        elif abs(var_pct) > eff_tol:
            l_status = STATUS_HOLD_PRICE_VARIANCE
        elif b_qty != o_qty or b_qty != net_gr:
            l_status = STATUS_HOLD_QTY_MISMATCH
        else:
            l_status = STATUS_APPROVED

        statuses_found.append(l_status)
        totals = compute_tax_and_fx_totals(
            b_qty, b_price, tax_rate_pct=tax_pct, fx_rate_to_base=fx_rate
        )
        net_doc_total += Decimal(str(totals["net_amount_doc"]))
        tax_doc_total += Decimal(str(totals["tax_amount_doc"]))
        gross_doc_total += Decimal(str(totals["gross_amount_doc"]))
        net_base_total += Decimal(str(totals["net_amount_base"]))
        tax_base_total += Decimal(str(totals["tax_amount_base"]))
        gross_base_total += Decimal(str(totals["gross_amount_base"]))

        evaluated_lines.append(
            {
                "line_no": l_no,
                "item_code": itm,
                "ordered_qty": o_qty,
                "received_qty": net_gr,
                "billed_qty": b_qty,
                "po_unit_price": _round_2(o_price),
                "billed_unit_price": _round_2(b_price),
                "price_variance_pct": float(var_pct),
                "tolerance_pct": float(eff_tol),
                "status": l_status,
                **totals,
            }
        )

    if STATUS_REJECTED_OVERBILLED in statuses_found:
        overall = STATUS_REJECTED_OVERBILLED
    elif STATUS_HOLD_PRICE_VARIANCE in statuses_found:
        overall = STATUS_HOLD_PRICE_VARIANCE
    elif STATUS_HOLD_QTY_MISMATCH in statuses_found:
        overall = STATUS_HOLD_QTY_MISMATCH
    else:
        overall = STATUS_APPROVED

    return {
        "invoice_number": inv_num,
        "po_number": str(inv["po_number"]),
        "line_count": len(evaluated_lines),
        "overall_status": overall,
        "net_amount_doc": _round_2(net_doc_total),
        "tax_amount_doc": _round_2(tax_doc_total),
        "gross_amount_doc": _round_2(gross_doc_total),
        "net_amount_base": _round_2(net_base_total),
        "tax_amount_base": _round_2(tax_base_total),
        "gross_amount_base": _round_2(gross_base_total),
        "lines": evaluated_lines,
    }


def run_three_way_match(
    invoice_number: str,
    price_tolerance_pct: float = 0.0,
    signing_secret: Optional[str] = None,
    auto_approval_risk_threshold: Optional[float] = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    init_db(db_path)
    inv_num = str(invoice_number).strip()
    if not inv_num:
        raise ValueError("invoice_number is required.")
    base_tol = _to_decimal(price_tolerance_pct, "price_tolerance_pct")
    if base_tol < 0:
        raise ValueError("price_tolerance_pct cannot be negative.")

    with closing(get_connection(db_path)) as conn:
        inv_row = conn.execute(
            "SELECT * FROM vendor_invoices WHERE invoice_number = ?", (inv_num,)
        ).fetchone()
        if inv_row is None:
            raise ValueError(f"Invoice '{inv_num}' not found.")

        po_num = str(inv_row["po_number"])
        po_row = conn.execute(
            "SELECT * FROM purchase_orders WHERE po_number = ?", (po_num,)
        ).fetchone()
        if po_row is None:
            raise ValueError(f"Associated PO '{po_num}' not found.")

        gr_row = conn.execute(
            "SELECT COALESCE(SUM(received_qty), 0) AS total_received FROM goods_receipts WHERE po_number = ?",
            (po_num,),
        ).fetchone()
        cm_row = conn.execute(
            """
            SELECT COALESCE(SUM(returned_qty), 0) AS total_returned
            FROM credit_memos
            WHERE po_number = ? AND (invoice_number IS NULL OR invoice_number = ?)
            """,
            (po_num, inv_num),
        ).fetchone()

        prev_audit = conn.execute(
            "SELECT status FROM audit_results WHERE invoice_number = ? ORDER BY id DESC LIMIT 1",
            (inv_num,),
        ).fetchone()

    ordered_qty = int(po_row["ordered_qty"])
    raw_received_qty = int(gr_row["total_received"]) if gr_row else 0
    returned_qty = int(cm_row["total_returned"]) if cm_row else 0
    received_qty = max(0, raw_received_qty - returned_qty)
    billed_qty = int(inv_row["billed_qty"])

    po_price = Decimal(str(po_row["unit_price"]))
    billed_price = Decimal(str(inv_row["billed_unit_price"]))
    item_code = str(po_row["item_code"])
    vendor_name = str(inv_row["vendor_name"])
    currency = str(po_row["currency"] or "IDR")
    tax_rate = Decimal(str(po_row["tax_rate_pct"]))
    fx_rate = Decimal(str(po_row["fx_rate_to_base"]))
    inv_amount = Decimal(billed_qty) * billed_price

    eff_tol = Decimal(
        str(
            resolve_tolerance_pct(
                base_tol,
                item_code=item_code,
                currency=currency,
                invoice_amount=inv_amount,
                db_path=db_path,
            )
        )
    )
    var_pct = Decimal(str(calculate_price_variance_pct(po_price, billed_price)))
    abs_var_pct = abs(var_pct)

    if billed_qty > ordered_qty or billed_qty > received_qty:
        status = STATUS_REJECTED_OVERBILLED
        reason = (
            f"Billed qty ({billed_qty}) exceeds PO ordered qty ({ordered_qty}) "
            f"or net GR received qty ({received_qty})."
        )
    elif abs_var_pct > eff_tol:
        status = STATUS_HOLD_PRICE_VARIANCE
        reason = (
            f"Price variance {var_pct:+.2f}% exceeds allowed tolerance +/-{eff_tol:.2f}% "
            f"(PO: {po_price}, Invoice: {billed_price})."
        )
    elif billed_qty != ordered_qty or billed_qty != received_qty:
        status = STATUS_HOLD_QTY_MISMATCH
        reason = (
            f"Quantity mismatch across PO ({ordered_qty}), net GR ({received_qty}), "
            f"and Invoice ({billed_qty})."
        )
    else:
        status = STATUS_APPROVED
        reason = "PO, GR, and Invoice match within allowed quantity and price tolerance."

    anomalies = detect_invoice_anomalies(inv_num, db_path=db_path)
    anomaly_flags_str = ", ".join(anomalies["anomaly_flags"])
    if anomaly_flags_str:
        reason = f"{reason} Anomaly flags: {anomaly_flags_str}."

    risk_score = _compute_invoice_risk_score(
        status=status,
        abs_var_pct=abs_var_pct,
        ordered_qty=ordered_qty,
        net_received_qty=received_qty,
        billed_qty=billed_qty,
        anomaly_score=float(anomalies["anomaly_risk_score"]),
    )

    totals = compute_tax_and_fx_totals(
        qty=billed_qty,
        unit_price=billed_price,
        tax_rate_pct=tax_rate,
        fx_rate_to_base=fx_rate,
    )

    evaluated_at = _now_iso()
    prev_status_str = str(prev_audit["status"]) if prev_audit else None

    with closing(get_connection(db_path)) as conn:
        with conn:
            existing = conn.execute(
                "SELECT id FROM audit_results WHERE invoice_number = ? ORDER BY id DESC LIMIT 1",
                (inv_num,),
            ).fetchone()
            if existing is not None:
                conn.execute(
                    """
                    UPDATE audit_results SET
                        po_number = ?, vendor_name = ?, ordered_qty = ?, received_qty = ?,
                        billed_qty = ?, po_unit_price = ?, billed_unit_price = ?,
                        price_variance_pct = ?, currency = ?, tax_rate_pct = ?,
                        fx_rate_to_base = ?, net_amount_base = ?, tax_amount_base = ?,
                        gross_amount_base = ?, risk_score = ?, anomaly_flags = ?,
                        status = ?, reason = ?, evaluated_at = ?
                    WHERE id = ?
                    """,
                    (
                        po_num,
                        vendor_name,
                        ordered_qty,
                        received_qty,
                        billed_qty,
                        float(po_price),
                        float(billed_price),
                        float(var_pct),
                        currency,
                        float(tax_rate),
                        float(fx_rate),
                        totals["net_amount_base"],
                        totals["tax_amount_base"],
                        totals["gross_amount_base"],
                        risk_score,
                        anomaly_flags_str,
                        status,
                        reason,
                        evaluated_at,
                        int(existing["id"]),
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO audit_results (
                        invoice_number, po_number, vendor_name, ordered_qty, received_qty,
                        billed_qty, po_unit_price, billed_unit_price, price_variance_pct,
                        currency, tax_rate_pct, fx_rate_to_base, net_amount_base,
                        tax_amount_base, gross_amount_base, risk_score, anomaly_flags,
                        status, reason, evaluated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        inv_num,
                        po_num,
                        vendor_name,
                        ordered_qty,
                        received_qty,
                        billed_qty,
                        float(po_price),
                        float(billed_price),
                        float(var_pct),
                        currency,
                        float(tax_rate),
                        float(fx_rate),
                        totals["net_amount_base"],
                        totals["tax_amount_base"],
                        totals["gross_amount_base"],
                        risk_score,
                        anomaly_flags_str,
                        status,
                        reason,
                        evaluated_at,
                    ),
                )
            _record_audit_history(
                conn,
                invoice_number=inv_num,
                po_number=po_num,
                previous_status=prev_status_str,
                new_status=status,
                actor="system",
                reason=reason,
                changed_at=evaluated_at,
            )
            row = conn.execute(
                "SELECT * FROM audit_results WHERE invoice_number = ? ORDER BY id DESC LIMIT 1",
                (inv_num,),
            ).fetchone()

    result = dict(row)
    result["tolerance_used_pct"] = float(eff_tol)
    result["anomaly_flags"] = anomalies["anomaly_flags"]
    result["totals"] = totals

    if auto_approval_risk_threshold is not None and status != STATUS_APPROVED:
        th = float(auto_approval_risk_threshold)
        if risk_score <= th:
            request_approval(
                inv_num,
                reason=f"Auto-routed for approval (risk {risk_score} <= {th}).",
                db_path=db_path,
            )

    if status == STATUS_APPROVED and signing_secret:
        dispatch_webhook_event(
            inv_num,
            event_type="invoice.approved",
            signing_secret=signing_secret,
            db_path=db_path,
        )

    return result


def match_all_invoices(
    price_tolerance_pct: float = 0.0,
    signing_secret: Optional[str] = None,
    auto_approval_risk_threshold: Optional[float] = None,
    period_prefix: Optional[str] = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> List[Dict[str, Any]]:
    """Batch-match all invoices, optionally filtered by evaluated_at prefix (e.g., '2026-12')."""
    init_db(db_path)
    with closing(get_connection(db_path)) as conn:
        if period_prefix and period_prefix.strip():
            prefix = f"{period_prefix.strip()}%"
            rows = conn.execute(
                """
                SELECT vi.invoice_number
                FROM vendor_invoices vi
                LEFT JOIN audit_results ar ON ar.invoice_number = vi.invoice_number
                WHERE vi.invoice_date LIKE ? OR ar.evaluated_at LIKE ?
                ORDER BY vi.rowid ASC
                """,
                (prefix, prefix),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT invoice_number FROM vendor_invoices ORDER BY rowid ASC"
            ).fetchall()

    results: List[Dict[str, Any]] = []
    for r in rows:
        results.append(
            run_three_way_match(
                str(r["invoice_number"]),
                price_tolerance_pct=price_tolerance_pct,
                signing_secret=signing_secret,
                auto_approval_risk_threshold=auto_approval_risk_threshold,
                db_path=db_path,
            )
        )
    return results


def override_audit_status(
    invoice_number: str,
    new_status: str,
    override_reason: str,
    actor: str = "auditor",
    db_path: Path = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    init_db(db_path)
    inv_num = str(invoice_number).strip()
    target_status = str(new_status).strip().upper()
    reason_clean = str(override_reason).strip()
    actor_clean = str(actor).strip() or "auditor"

    if target_status not in VALID_STATUSES:
        raise ValueError(f"Invalid target status '{target_status}'.")
    if not reason_clean:
        raise ValueError("override_reason is required for manual status override.")

    changed_at = _now_iso()
    with closing(get_connection(db_path)) as conn:
        existing = conn.execute(
            "SELECT * FROM audit_results WHERE invoice_number = ? ORDER BY id DESC LIMIT 1",
            (inv_num,),
        ).fetchone()
        if existing is None:
            raise ValueError(f"Audit result for invoice '{inv_num}' not found.")
        prev_status = str(existing["status"])
        po_num = str(existing["po_number"])
        combined_reason = f"[OVERRIDE by {actor_clean}] {reason_clean}"

        with conn:
            conn.execute(
                """
                UPDATE audit_results
                SET status = ?, reason = ?, override_status = ?, override_reason = ?,
                    overridden_by = ?, overridden_at = ?, evaluated_at = ?
                WHERE id = ?
                """,
                (
                    target_status,
                    combined_reason,
                    target_status,
                    reason_clean,
                    actor_clean,
                    changed_at,
                    changed_at,
                    int(existing["id"]),
                ),
            )
            _record_audit_history(
                conn,
                invoice_number=inv_num,
                po_number=po_num,
                previous_status=prev_status,
                new_status=target_status,
                actor=actor_clean,
                reason=combined_reason,
                changed_at=changed_at,
            )
            updated = conn.execute(
                "SELECT * FROM audit_results WHERE id = ?", (int(existing["id"]),)
            ).fetchone()
    return dict(updated)


def request_approval(
    invoice_number: str,
    reason: str,
    db_path: Path = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    init_db(db_path)
    inv_num = str(invoice_number).strip()
    reason_clean = str(reason).strip()
    if not inv_num or not reason_clean:
        raise ValueError("invoice_number and reason are required.")
    now = _now_iso()

    with closing(get_connection(db_path)) as conn:
        inv = conn.execute(
            "SELECT invoice_number, po_number, vendor_name FROM vendor_invoices WHERE invoice_number = ?",
            (inv_num,),
        ).fetchone()
        if inv is None:
            raise ValueError(f"Invoice '{inv_num}' does not exist.")
        aud = conn.execute(
            "SELECT risk_score FROM audit_results WHERE invoice_number = ? ORDER BY id DESC LIMIT 1",
            (inv_num,),
        ).fetchone()
        risk_val = float(aud["risk_score"]) if aud else 0.0

        with conn:
            cur = conn.execute(
                """
                INSERT INTO approval_requests (
                    invoice_number, po_number, vendor_name, risk_score, status,
                    requested_reason, requested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    inv_num,
                    str(inv["po_number"]),
                    str(inv["vendor_name"]),
                    risk_val,
                    APPROVAL_PENDING,
                    reason_clean,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM approval_requests WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
    return dict(row)


def decide_approval(
    approval_id: int,
    decision: str,
    decided_by: str = "approver",
    decision_notes: str = "",
    db_path: Path = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    init_db(db_path)
    req_id = int(approval_id)
    dec_clean = str(decision).strip().upper()
    if dec_clean not in (APPROVAL_APPROVED, APPROVAL_REJECTED):
        raise ValueError("decision must be APPROVED or REJECTED.")
    actor = str(decided_by).strip() or "approver"
    notes = str(decision_notes).strip()
    now = _now_iso()

    with closing(get_connection(db_path)) as conn:
        req = conn.execute(
            "SELECT * FROM approval_requests WHERE id = ?", (req_id,)
        ).fetchone()
        if req is None:
            raise ValueError(f"Approval request #{req_id} not found.")
        inv_num = str(req["invoice_number"])
        po_num = str(req["po_number"])

        with conn:
            conn.execute(
                """
                UPDATE approval_requests
                SET status = ?, decided_by = ?, decision_notes = ?, decided_at = ?
                WHERE id = ?
                """,
                (dec_clean, actor, notes, now, req_id),
            )
            if dec_clean == APPROVAL_APPROVED:
                aud = conn.execute(
                    "SELECT id, status FROM audit_results WHERE invoice_number = ? ORDER BY id DESC LIMIT 1",
                    (inv_num,),
                ).fetchone()
                if aud is not None:
                    prev_st = str(aud["status"])
                    reason_txt = f"[APPROVAL #{req_id} by {actor}] {notes or 'Approved'}"
                    conn.execute(
                        """
                        UPDATE audit_results
                        SET status = ?, reason = ?, evaluated_at = ?
                        WHERE id = ?
                        """,
                        (STATUS_APPROVED, reason_txt, now, int(aud["id"])),
                    )
                    _record_audit_history(
                        conn,
                        invoice_number=inv_num,
                        po_number=po_num,
                        previous_status=prev_st,
                        new_status=STATUS_APPROVED,
                        actor=actor,
                        reason=reason_txt,
                        changed_at=now,
                    )

            updated = conn.execute(
                "SELECT * FROM approval_requests WHERE id = ?", (req_id,)
            ).fetchone()
    return dict(updated)


def list_approval_requests(
    status: Optional[str] = None, db_path: Path = DEFAULT_DB_PATH
) -> List[Dict[str, Any]]:
    """Return approval requests enriched with latest audit gross_amount_base and currency."""
    init_db(db_path)
    base_sql = """
        SELECT
            ar.*,
            COALESCE(latest_aud.gross_amount_base, 0.0) AS gross_amount_base,
            COALESCE(latest_aud.currency, 'IDR') AS currency,
            COALESCE(latest_aud.status, 'UNMATCHED') AS audit_status
        FROM approval_requests ar
        LEFT JOIN audit_results latest_aud
            ON latest_aud.id = (
                SELECT id FROM audit_results
                WHERE invoice_number = ar.invoice_number
                ORDER BY id DESC LIMIT 1
            )
    """
    with closing(get_connection(db_path)) as conn:
        if status and status.strip():
            rows = conn.execute(
                f"{base_sql} WHERE ar.status = ? ORDER BY ar.id DESC",
                (status.strip().upper(),),
            ).fetchall()
        else:
            rows = conn.execute(f"{base_sql} ORDER BY ar.id DESC").fetchall()
    return [dict(r) for r in rows]


def get_spend_analytics(db_path: Path = DEFAULT_DB_PATH) -> Dict[str, Any]:
    """Summarize spend by currency and accounting period (YYYY-MM) from audit_results."""
    init_db(db_path)
    with closing(get_connection(db_path)) as conn:
        by_currency = conn.execute(
            """
            SELECT
                COALESCE(currency, 'IDR') AS currency,
                COUNT(*) AS invoice_count,
                COALESCE(SUM(billed_qty * billed_unit_price), 0.0) AS total_doc_amount,
                COALESCE(SUM(net_amount_base), 0.0) AS total_net_base,
                COALESCE(SUM(tax_amount_base), 0.0) AS total_tax_base,
                COALESCE(SUM(gross_amount_base), 0.0) AS total_gross_base,
                COALESCE(SUM(CASE WHEN status = 'APPROVED' THEN gross_amount_base ELSE 0.0 END), 0.0) AS approved_gross_base,
                COALESCE(SUM(CASE WHEN status != 'APPROVED' THEN gross_amount_base ELSE 0.0 END), 0.0) AS at_risk_gross_base
            FROM audit_results
            GROUP BY COALESCE(currency, 'IDR')
            ORDER BY total_gross_base DESC, currency ASC
            """
        ).fetchall()

        by_period = conn.execute(
            """
            SELECT
                SUBSTR(evaluated_at, 1, 7) AS period,
                COUNT(*) AS invoice_count,
                COALESCE(SUM(net_amount_base), 0.0) AS total_net_base,
                COALESCE(SUM(tax_amount_base), 0.0) AS total_tax_base,
                COALESCE(SUM(gross_amount_base), 0.0) AS total_gross_base,
                SUM(CASE WHEN status = 'APPROVED' THEN 1 ELSE 0 END) AS approved_count,
                SUM(CASE WHEN status != 'APPROVED' THEN 1 ELSE 0 END) AS exception_count
            FROM audit_results
            GROUP BY SUBSTR(evaluated_at, 1, 7)
            ORDER BY period DESC
            """
        ).fetchall()

    return {
        "by_currency": [dict(r) for r in by_currency],
        "by_period": [dict(r) for r in by_period],
    }


def compute_webhook_signature(payload_json: str, secret: str) -> str:
    digest = hmac.new(
        secret.encode("utf-8"), payload_json.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return f"sha256={digest}"


def dispatch_webhook_event(
    invoice_number: str,
    event_type: str = "invoice.approved",
    webhook_url: Optional[str] = None,
    signing_secret: Optional[str] = None,
    max_retries: int = 3,
    db_path: Path = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    init_db(db_path)
    inv_num = str(invoice_number).strip()
    ev_type = str(event_type).strip() or "invoice.approved"
    clean_url = validate_webhook_url(webhook_url)
    now = _now_iso()

    with closing(get_connection(db_path)) as conn:
        aud = conn.execute(
            "SELECT * FROM audit_results WHERE invoice_number = ? ORDER BY id DESC LIMIT 1",
            (inv_num,),
        ).fetchone()
        if aud is None:
            raise ValueError(f"Audit result for invoice '{inv_num}' not found.")

    po_num = str(aud["po_number"])
    payload_obj = {
        "event": ev_type,
        "invoice_number": inv_num,
        "po_number": po_num,
        "status": str(aud["status"]),
        "risk_score": float(aud["risk_score"] or 0.0),
        "timestamp": now,
    }
    payload_str = json.dumps(payload_obj, ensure_ascii=False, separators=(",", ":"))
    sig = (
        compute_webhook_signature(payload_str, signing_secret)
        if signing_secret
        else None
    )

    delivery_status = "RECORDED_DRY_RUN"
    http_status: Optional[int] = None
    response_body: Optional[str] = None

    if clean_url:
        headers = {
            "Content-Type": "application/json",
            "X-ProcureMatch-Event": ev_type,
        }
        if sig:
            headers["X-Signature"] = sig
        req = Request(
            clean_url, data=payload_str.encode("utf-8"), headers=headers, method="POST"
        )
        try:
            with urlopen(req, timeout=5) as resp:
                http_status = int(getattr(resp, "status", 200))
                response_body = resp.read(256).decode("utf-8", errors="replace")
                delivery_status = (
                    "DELIVERED" if 200 <= http_status < 300 else "FAILED"
                )
        except (HTTPError, URLError, OSError) as exc:
            delivery_status = "FAILED"
            response_body = str(exc)

    with closing(get_connection(db_path)) as conn:
        with conn:
            cur = conn.execute(
                """
                INSERT INTO webhook_deliveries (
                    invoice_number, po_number, event_type, target_url, payload_json,
                    signature_hmac, delivery_status, http_status, response_body,
                    retry_count, max_retries, delivered_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    inv_num,
                    po_num,
                    ev_type,
                    clean_url,
                    payload_str,
                    sig,
                    delivery_status,
                    http_status,
                    response_body,
                    int(max_retries),
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM webhook_deliveries WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
    return dict(row)


def retry_webhook_event(
    delivery_id: int,
    webhook_url: Optional[str] = None,
    signing_secret: Optional[str] = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    init_db(db_path)
    d_id = int(delivery_id)
    now = _now_iso()

    with closing(get_connection(db_path)) as conn:
        row = conn.execute(
            "SELECT * FROM webhook_deliveries WHERE id = ?", (d_id,)
        ).fetchone()
        if row is None:
            raise ValueError(f"Webhook delivery #{d_id} not found.")

        retry_count = int(row["retry_count"]) + 1
        max_retries = int(row["max_retries"])
        if retry_count > max_retries:
            raise ValueError(
                f"Webhook delivery #{d_id} exceeded max_retries ({max_retries})."
            )

        target_url = validate_webhook_url(webhook_url or row["target_url"])
        payload_str = str(row["payload_json"])
        sig = (
            compute_webhook_signature(payload_str, signing_secret)
            if signing_secret
            else row["signature_hmac"]
        )

        delivery_status = "RECORDED_DRY_RUN"
        http_status: Optional[int] = None
        response_body: Optional[str] = None

        if target_url:
            headers = {
                "Content-Type": "application/json",
                "X-ProcureMatch-Event": str(row["event_type"]),
            }
            if sig:
                headers["X-Signature"] = str(sig)
            req = Request(
                target_url, data=payload_str.encode("utf-8"), headers=headers, method="POST"
            )
            try:
                with urlopen(req, timeout=5) as resp:
                    http_status = int(getattr(resp, "status", 200))
                    response_body = resp.read(256).decode("utf-8", errors="replace")
                    delivery_status = (
                        "DELIVERED" if 200 <= http_status < 300 else "FAILED"
                    )
            except (HTTPError, URLError, OSError) as exc:
                delivery_status = "FAILED"
                response_body = str(exc)

        with conn:
            conn.execute(
                """
                UPDATE webhook_deliveries
                SET target_url = ?, signature_hmac = ?, delivery_status = ?,
                    http_status = ?, response_body = ?, retry_count = ?, delivered_at = ?
                WHERE id = ?
                """,
                (
                    target_url,
                    sig,
                    delivery_status,
                    http_status,
                    response_body,
                    retry_count,
                    now,
                    d_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM webhook_deliveries WHERE id = ?", (d_id,)
            ).fetchone()
    return dict(updated)


def list_audit_results(
    status: Optional[str] = None, db_path: Path = DEFAULT_DB_PATH
) -> List[Dict[str, Any]]:
    init_db(db_path)
    with closing(get_connection(db_path)) as conn:
        if status and status.strip():
            st = status.strip().upper()
            if st not in VALID_STATUSES:
                raise ValueError(f"Unsupported status filter '{st}'.")
            rows = conn.execute(
                """
                SELECT * FROM audit_results
                WHERE status = ?
                ORDER BY id DESC
                """,
                (st,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM audit_results ORDER BY id DESC"
            ).fetchall()
    return [dict(r) for r in rows]


def get_vendor_summary(db_path: Path = DEFAULT_DB_PATH) -> List[Dict[str, Any]]:
    init_db(db_path)
    with closing(get_connection(db_path)) as conn:
        rows = conn.execute(
            """
            SELECT
                vendor_name,
                COUNT(*) AS total_invoices,
                SUM(CASE WHEN status = 'APPROVED' THEN 1 ELSE 0 END) AS approved_count,
                SUM(CASE WHEN status = 'HOLD_QTY_MISMATCH' THEN 1 ELSE 0 END) AS hold_qty_count,
                SUM(CASE WHEN status = 'HOLD_PRICE_VARIANCE' THEN 1 ELSE 0 END) AS hold_price_count,
                SUM(CASE WHEN status = 'REJECTED_OVERBILLED' THEN 1 ELSE 0 END) AS rejected_count,
                COALESCE(SUM(billed_qty * billed_unit_price), 0) AS total_billed_amount,
                COALESCE(SUM(gross_amount_base), 0) AS total_gross_base
            FROM audit_results
            GROUP BY vendor_name
            ORDER BY vendor_name ASC
            """
        ).fetchall()
    return [dict(r) for r in rows]


def get_vendor_risk_scores(db_path: Path = DEFAULT_DB_PATH) -> List[Dict[str, Any]]:
    init_db(db_path)
    with closing(get_connection(db_path)) as conn:
        rows = conn.execute(
            """
            SELECT
                vendor_name,
                COUNT(*) AS total_invoices,
                COALESCE(AVG(risk_score), 0) AS avg_risk_score,
                COALESCE(MAX(risk_score), 0) AS max_risk_score
            FROM audit_results
            GROUP BY vendor_name
            ORDER BY avg_risk_score DESC, vendor_name ASC
            """
        ).fetchall()

    results: List[Dict[str, Any]] = []
    for r in rows:
        avg_score = _round_2(Decimal(str(r["avg_risk_score"])))
        if avg_score >= 60:
            tier = "HIGH"
        elif avg_score >= 25:
            tier = "MEDIUM"
        else:
            tier = "LOW"
        results.append(
            {
                "vendor_name": str(r["vendor_name"]),
                "total_invoices": int(r["total_invoices"]),
                "avg_risk_score": avg_score,
                "max_risk_score": _round_2(Decimal(str(r["max_risk_score"]))),
                "risk_tier": tier,
            }
        )
    return results


def export_discrepancies_csv(
    output_path: str | Path, db_path: Path = DEFAULT_DB_PATH
) -> Path:
    init_db(db_path)
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    with closing(get_connection(db_path)) as conn:
        rows = conn.execute(
            """
            SELECT
                id, invoice_number, po_number, vendor_name, ordered_qty, received_qty,
                billed_qty, po_unit_price, billed_unit_price, price_variance_pct,
                risk_score, status, reason, evaluated_at
            FROM audit_results
            WHERE status != ?
            ORDER BY id ASC
            """,
            (STATUS_APPROVED,),
        ).fetchall()

    fieldnames = [
        "id",
        "invoice_number",
        "po_number",
        "vendor_name",
        "ordered_qty",
        "received_qty",
        "billed_qty",
        "po_unit_price",
        "billed_unit_price",
        "price_variance_pct",
        "risk_score",
        "status",
        "reason",
        "evaluated_at",
    ]
    with out.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for r in rows:
            writer.writerow({k: r[k] for k in fieldnames})
    return out


def export_vendor_risk_report_csv(
    output_path: str | Path, db_path: Path = DEFAULT_DB_PATH
) -> Path:
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    risks = get_vendor_risk_scores(db_path=db_path)
    fieldnames = [
        "vendor_name",
        "total_invoices",
        "avg_risk_score",
        "max_risk_score",
        "risk_tier",
    ]
    with out.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in risks:
            writer.writerow(row)
    return out


def export_audit_trail_csv(
    output_path: str | Path,
    invoice_number: Optional[str] = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> Path:
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    history = get_audit_history(invoice_number=invoice_number, db_path=db_path)
    fieldnames = [
        "id",
        "invoice_number",
        "po_number",
        "previous_status",
        "new_status",
        "actor",
        "reason",
        "changed_at",
    ]
    with out.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in history:
            writer.writerow({k: row[k] for k in fieldnames})
    return out


def import_records_csv(
    record_type: str,
    csv_content: str,
    db_path: Path = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    init_db(db_path)
    rtype = str(record_type).strip().lower()
    if rtype not in ("pos", "grs", "invoices"):
        raise ValueError("record_type must be one of: pos, grs, invoices.")

    reader = csv.DictReader(csv_content.splitlines())
    if not reader.fieldnames:
        raise ValueError("CSV content is empty or missing headers.")

    imported = 0
    failed = 0
    errors: List[Dict[str, Any]] = []

    for idx, row in enumerate(reader, start=2):
        cleaned = {
            str(k).strip(): (str(v).strip() if v is not None else "")
            for k, v in row.items()
            if k is not None
        }
        if not any(cleaned.values()):
            continue
        try:
            if rtype == "pos":
                create_purchase_order(
                    po_number=cleaned["po_number"],
                    vendor_name=cleaned["vendor_name"],
                    item_code=cleaned["item_code"],
                    ordered_qty=int(cleaned["ordered_qty"]),
                    unit_price=float(cleaned["unit_price"]),
                    currency=cleaned.get("currency") or "IDR",
                    tax_rate_pct=float(cleaned.get("tax_rate_pct") or 0.0),
                    fx_rate_to_base=float(cleaned.get("fx_rate_to_base") or 1.0),
                    db_path=db_path,
                )
            elif rtype == "grs":
                record_goods_receipt(
                    gr_number=cleaned["gr_number"],
                    po_number=cleaned["po_number"],
                    received_qty=int(cleaned["received_qty"]),
                    received_at=cleaned.get("received_at") or None,
                    db_path=db_path,
                )
            elif rtype == "invoices":
                record_vendor_invoice(
                    invoice_number=cleaned["invoice_number"],
                    po_number=cleaned["po_number"],
                    vendor_name=cleaned["vendor_name"],
                    billed_qty=int(cleaned["billed_qty"]),
                    billed_unit_price=float(cleaned["billed_unit_price"]),
                    invoice_date=cleaned.get("invoice_date") or None,
                    db_path=db_path,
                )
            imported += 1
        except Exception as exc:
            failed += 1
            errors.append({"row": idx, "error": str(exc)})

    return {
        "record_type": rtype,
        "imported": imported,
        "failed": failed,
        "errors": errors,
    }
