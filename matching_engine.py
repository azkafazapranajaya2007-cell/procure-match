import csv
import hashlib
import hmac
import json
import re
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union
from urllib import error as url_error
from urllib import request as url_request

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


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _to_decimal(value: Union[int, float, str, Decimal]) -> Decimal:
    return Decimal(str(value))


def _round_pct(value: Decimal) -> float:
    return float(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _round_money(value: Decimal) -> float:
    return float(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _normalize_invoice_stem(invoice_number: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]", "", invoice_number).upper()
    return re.sub(r"(?:REV|V|COPY|DUP|R|A|B|C|1|2|3)$", "", cleaned) or cleaned


def compute_webhook_signature(payload_json: str, secret: str) -> str:
    """Compute HMAC-SHA256 hex digest for a webhook payload."""
    digest = hmac.new(
        secret.encode("utf-8"),
        payload_json.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"sha256={digest}"


def calculate_price_variance_pct(
    po_unit_price: Union[int, float, Decimal],
    billed_unit_price: Union[int, float, Decimal],
) -> float:
    """Calculate percentage price variance: ((billed - po) / po) * 100."""
    po_price = _to_decimal(po_unit_price)
    billed_price = _to_decimal(billed_unit_price)

    if po_price < Decimal("0") or billed_price < Decimal("0"):
        raise ValueError("Unit prices cannot be negative.")

    if po_price == Decimal("0"):
        return 0.0 if billed_price == Decimal("0") else 100.0

    diff_pct = ((billed_price - po_price) / po_price) * Decimal("100")
    return _round_pct(diff_pct)


def compute_tax_and_fx_totals(
    billed_qty: int,
    billed_unit_price: float,
    tax_rate_pct: float = 0.0,
    fx_rate_to_base: float = 1.0,
) -> Dict[str, float]:
    """Compute net, tax, and gross invoice amounts converted to base currency."""
    if billed_qty <= 0:
        raise ValueError("billed_qty must be greater than 0.")
    if billed_unit_price < 0:
        raise ValueError("billed_unit_price cannot be negative.")
    if tax_rate_pct < 0:
        raise ValueError("tax_rate_pct cannot be negative.")
    if fx_rate_to_base <= 0:
        raise ValueError("fx_rate_to_base must be greater than 0.")

    qty = _to_decimal(billed_qty)
    price = _to_decimal(billed_unit_price)
    tax_rate = _to_decimal(tax_rate_pct) / Decimal("100")
    fx = _to_decimal(fx_rate_to_base)

    net_local = qty * price
    tax_local = net_local * tax_rate
    gross_local = net_local + tax_local

    return {
        "net_amount_local": _round_money(net_local),
        "tax_amount_local": _round_money(tax_local),
        "gross_amount_local": _round_money(gross_local),
        "net_amount_base": _round_money(net_local * fx),
        "tax_amount_base": _round_money(tax_local * fx),
        "gross_amount_base": _round_money(gross_local * fx),
    }


def add_tolerance_rule(
    rule_name: str,
    tolerance_pct: float,
    item_code: Optional[str] = None,
    currency: Optional[str] = None,
    min_invoice_amount: float = 0.0,
    max_invoice_amount: Optional[float] = None,
    priority: int = 100,
    db_path: Union[str, Path] = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    """Create or replace a tiered price tolerance rule."""
    if not rule_name or not rule_name.strip():
        raise ValueError("rule_name is required.")
    if tolerance_pct < 0:
        raise ValueError("tolerance_pct cannot be negative.")
    if min_invoice_amount < 0:
        raise ValueError("min_invoice_amount cannot be negative.")
    if max_invoice_amount is not None and max_invoice_amount < min_invoice_amount:
        raise ValueError("max_invoice_amount cannot be less than min_invoice_amount.")

    clean_name = rule_name.strip()
    clean_item = item_code.strip() if item_code and item_code.strip() else None
    clean_curr = currency.strip().upper() if currency and currency.strip() else None
    min_amt = float(min_invoice_amount)
    max_amt = float(max_invoice_amount) if max_invoice_amount is not None else None
    tol_val = float(tolerance_pct)
    prio_val = int(priority)

    init_db(db_path)
    with closing(get_connection(db_path)) as conn:
        with conn:
            conn.execute(
                """
                INSERT INTO tolerance_rules (
                    rule_name, item_code, currency, min_invoice_amount,
                    max_invoice_amount, tolerance_pct, priority
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(rule_name) DO UPDATE SET
                    item_code = excluded.item_code,
                    currency = excluded.currency,
                    min_invoice_amount = excluded.min_invoice_amount,
                    max_invoice_amount = excluded.max_invoice_amount,
                    tolerance_pct = excluded.tolerance_pct,
                    priority = excluded.priority
                """,
                (clean_name, clean_item, clean_curr, min_amt, max_amt, tol_val, prio_val),
            )

    return {
        "rule_name": clean_name,
        "item_code": clean_item,
        "currency": clean_curr,
        "min_invoice_amount": min_amt,
        "max_invoice_amount": max_amt,
        "tolerance_pct": tol_val,
        "priority": prio_val,
    }


def get_effective_tolerance_pct(
    item_code: str,
    currency: str,
    invoice_amount: float,
    default_tolerance_pct: float = 0.0,
    db_path: Union[str, Path] = DEFAULT_DB_PATH,
) -> float:
    """Resolve effective price tolerance (%) from matching tiered rules or fallback."""
    if default_tolerance_pct < 0:
        raise ValueError("default_tolerance_pct cannot be negative.")

    clean_item = item_code.strip().lower()
    clean_curr = currency.strip().upper()
    amount = float(invoice_amount)

    init_db(db_path)
    with closing(get_connection(db_path)) as conn:
        rules = conn.execute(
            "SELECT * FROM tolerance_rules ORDER BY priority ASC, id ASC"
        ).fetchall()

    for rule in rules:
        if rule["item_code"] and str(rule["item_code"]).strip().lower() != clean_item:
            continue
        if rule["currency"] and str(rule["currency"]).strip().upper() != clean_curr:
            continue
        if amount < float(rule["min_invoice_amount"]):
            continue
        if rule["max_invoice_amount"] is not None and amount > float(rule["max_invoice_amount"]):
            continue
        return float(rule["tolerance_pct"])

    return float(default_tolerance_pct)


def create_purchase_order(
    po_number: str,
    vendor_name: str,
    item_code: str,
    ordered_qty: int,
    unit_price: float,
    currency: str = "IDR",
    tax_rate_pct: float = 0.0,
    fx_rate_to_base: float = 1.0,
    db_path: Union[str, Path] = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    """Insert a new Purchase Order record."""
    if not po_number or not po_number.strip():
        raise ValueError("po_number is required.")
    if not vendor_name or not vendor_name.strip():
        raise ValueError("vendor_name is required.")
    if not item_code or not item_code.strip():
        raise ValueError("item_code is required.")
    if ordered_qty <= 0:
        raise ValueError("ordered_qty must be greater than 0.")
    if unit_price < 0:
        raise ValueError("unit_price cannot be negative.")
    if tax_rate_pct < 0:
        raise ValueError("tax_rate_pct cannot be negative.")
    if fx_rate_to_base <= 0:
        raise ValueError("fx_rate_to_base must be greater than 0.")

    created_at = _utc_now_iso()
    init_db(db_path)
    with closing(get_connection(db_path)) as conn:
        with conn:
            conn.execute(
                """
                INSERT INTO purchase_orders (
                    po_number, vendor_name, item_code, ordered_qty,
                    unit_price, currency, tax_rate_pct, fx_rate_to_base,
                    status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?)
                """,
                (
                    po_number.strip(),
                    vendor_name.strip(),
                    item_code.strip(),
                    int(ordered_qty),
                    float(unit_price),
                    currency.strip().upper(),
                    float(tax_rate_pct),
                    float(fx_rate_to_base),
                    created_at,
                ),
            )

    return {
        "po_number": po_number.strip(),
        "vendor_name": vendor_name.strip(),
        "item_code": item_code.strip(),
        "ordered_qty": int(ordered_qty),
        "unit_price": float(unit_price),
        "currency": currency.strip().upper(),
        "tax_rate_pct": float(tax_rate_pct),
        "fx_rate_to_base": float(fx_rate_to_base),
        "status": "OPEN",
        "created_at": created_at,
    }


def add_po_line_item(
    po_number: str,
    line_no: int,
    item_code: str,
    ordered_qty: int,
    unit_price: float,
    tax_rate_pct: Optional[float] = None,
    db_path: Union[str, Path] = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    """Add or replace a line item on an existing Purchase Order."""
    if line_no <= 0:
        raise ValueError("line_no must be greater than 0.")
    if not item_code or not item_code.strip():
        raise ValueError("item_code is required.")
    if ordered_qty <= 0:
        raise ValueError("ordered_qty must be greater than 0.")
    if unit_price < 0:
        raise ValueError("unit_price cannot be negative.")
    if tax_rate_pct is not None and tax_rate_pct < 0:
        raise ValueError("tax_rate_pct cannot be negative.")

    clean_po = po_number.strip()
    clean_item = item_code.strip()
    tax_val = float(tax_rate_pct) if tax_rate_pct is not None else None

    init_db(db_path)
    with closing(get_connection(db_path)) as conn:
        po_row = conn.execute(
            "SELECT po_number FROM purchase_orders WHERE po_number = ?",
            (clean_po,),
        ).fetchone()
        if po_row is None:
            raise ValueError(f"Purchase order '{po_number}' does not exist.")

        with conn:
            conn.execute(
                """
                INSERT INTO po_line_items (
                    po_number, line_no, item_code, ordered_qty, unit_price, tax_rate_pct
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(po_number, line_no) DO UPDATE SET
                    item_code = excluded.item_code,
                    ordered_qty = excluded.ordered_qty,
                    unit_price = excluded.unit_price,
                    tax_rate_pct = excluded.tax_rate_pct
                """,
                (clean_po, int(line_no), clean_item, int(ordered_qty), float(unit_price), tax_val),
            )

    return {
        "po_number": clean_po,
        "line_no": int(line_no),
        "item_code": clean_item,
        "ordered_qty": int(ordered_qty),
        "unit_price": float(unit_price),
        "tax_rate_pct": tax_val,
    }


def record_goods_receipt(
    gr_number: str,
    po_number: str,
    received_qty: int,
    received_at: Optional[str] = None,
    db_path: Union[str, Path] = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    """Record a Goods Receipt (GR) against an existing Purchase Order."""
    if not gr_number or not gr_number.strip():
        raise ValueError("gr_number is required.")
    if received_qty < 0:
        raise ValueError("received_qty cannot be negative.")

    timestamp = received_at or _utc_now_iso()
    init_db(db_path)
    with closing(get_connection(db_path)) as conn:
        po_row = conn.execute(
            "SELECT po_number FROM purchase_orders WHERE po_number = ?",
            (po_number.strip(),),
        ).fetchone()
        if po_row is None:
            raise ValueError(f"Purchase order '{po_number}' does not exist.")

        with conn:
            conn.execute(
                """
                INSERT INTO goods_receipts (gr_number, po_number, received_qty, received_at)
                VALUES (?, ?, ?, ?)
                """,
                (gr_number.strip(), po_number.strip(), int(received_qty), timestamp),
            )

    return {
        "gr_number": gr_number.strip(),
        "po_number": po_number.strip(),
        "received_qty": int(received_qty),
        "received_at": timestamp,
    }


def add_gr_line_item(
    gr_number: str,
    line_no: int,
    item_code: str,
    received_qty: int,
    db_path: Union[str, Path] = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    """Add or replace a line item on an existing Goods Receipt."""
    if line_no <= 0:
        raise ValueError("line_no must be greater than 0.")
    if not item_code or not item_code.strip():
        raise ValueError("item_code is required.")
    if received_qty < 0:
        raise ValueError("received_qty cannot be negative.")

    clean_gr = gr_number.strip()
    clean_item = item_code.strip()

    init_db(db_path)
    with closing(get_connection(db_path)) as conn:
        gr_row = conn.execute(
            "SELECT gr_number, po_number FROM goods_receipts WHERE gr_number = ?",
            (clean_gr,),
        ).fetchone()
        if gr_row is None:
            raise ValueError(f"Goods receipt '{gr_number}' does not exist.")

        po_num = str(gr_row["po_number"])
        with conn:
            conn.execute(
                """
                INSERT INTO gr_line_items (
                    gr_number, po_number, line_no, item_code, received_qty
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(gr_number, line_no) DO UPDATE SET
                    item_code = excluded.item_code,
                    received_qty = excluded.received_qty
                """,
                (clean_gr, po_num, int(line_no), clean_item, int(received_qty)),
            )

    return {
        "gr_number": clean_gr,
        "po_number": po_num,
        "line_no": int(line_no),
        "item_code": clean_item,
        "received_qty": int(received_qty),
    }


def record_credit_memo(
    memo_number: str,
    po_number: str,
    returned_qty: int,
    invoice_number: Optional[str] = None,
    item_code: Optional[str] = None,
    line_no: Optional[int] = None,
    reason: str = "",
    created_at: Optional[str] = None,
    db_path: Union[str, Path] = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    """Record a credit memo / returned goods quantity against a PO (and optional invoice/line/item)."""
    if not memo_number or not memo_number.strip():
        raise ValueError("memo_number is required.")
    if returned_qty <= 0:
        raise ValueError("returned_qty must be greater than 0.")
    if line_no is not None and int(line_no) <= 0:
        raise ValueError("line_no must be greater than 0.")

    clean_memo = memo_number.strip()
    clean_po = po_number.strip()
    clean_inv = invoice_number.strip() if invoice_number and invoice_number.strip() else None
    clean_item = item_code.strip() if item_code and item_code.strip() else None
    clean_line = int(line_no) if line_no is not None else None
    timestamp = created_at or _utc_now_iso()

    init_db(db_path)
    with closing(get_connection(db_path)) as conn:
        po_row = conn.execute(
            "SELECT po_number FROM purchase_orders WHERE po_number = ?",
            (clean_po,),
        ).fetchone()
        if po_row is None:
            raise ValueError(f"Purchase order '{po_number}' does not exist.")

        if clean_inv is not None:
            inv_row = conn.execute(
                "SELECT invoice_number, po_number FROM vendor_invoices WHERE invoice_number = ?",
                (clean_inv,),
            ).fetchone()
            if inv_row is None:
                raise ValueError(f"Invoice '{clean_inv}' does not exist.")
            if inv_row["po_number"] != clean_po:
                raise ValueError(
                    f"Invoice '{clean_inv}' belongs to PO '{inv_row['po_number']}', not '{clean_po}'."
                )

        with conn:
            conn.execute(
                """
                INSERT INTO credit_memos (
                    memo_number, po_number, invoice_number, item_code,
                    line_no, returned_qty, reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_memo,
                    clean_po,
                    clean_inv,
                    clean_item,
                    clean_line,
                    int(returned_qty),
                    reason.strip(),
                    timestamp,
                ),
            )

    return {
        "memo_number": clean_memo,
        "po_number": clean_po,
        "invoice_number": clean_inv,
        "item_code": clean_item,
        "line_no": clean_line,
        "returned_qty": int(returned_qty),
        "reason": reason.strip(),
        "created_at": timestamp,
    }


def record_vendor_invoice(
    invoice_number: str,
    po_number: str,
    vendor_name: str,
    billed_qty: int,
    billed_unit_price: float,
    invoice_date: Optional[str] = None,
    strict_vendor: bool = False,
    db_path: Union[str, Path] = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    """Record a Vendor Invoice against an existing Purchase Order."""
    if not invoice_number or not invoice_number.strip():
        raise ValueError("invoice_number is required.")
    if not vendor_name or not vendor_name.strip():
        raise ValueError("vendor_name is required.")
    if billed_qty <= 0:
        raise ValueError("billed_qty must be greater than 0.")
    if billed_unit_price < 0:
        raise ValueError("billed_unit_price cannot be negative.")

    clean_inv = invoice_number.strip()
    clean_po = po_number.strip()
    clean_vendor = vendor_name.strip()
    inv_date = invoice_date or _utc_now_iso()

    init_db(db_path)
    with closing(get_connection(db_path)) as conn:
        po_row = conn.execute(
            "SELECT po_number, vendor_name FROM purchase_orders WHERE po_number = ?",
            (clean_po,),
        ).fetchone()
        if po_row is None:
            raise ValueError(f"Purchase order '{po_number}' does not exist.")

        po_vendor = str(po_row["vendor_name"]).strip()
        vendor_mismatch = po_vendor.lower() != clean_vendor.lower()
        if strict_vendor and vendor_mismatch:
            raise ValueError(
                f"Vendor '{clean_vendor}' does not match PO '{clean_po}' vendor '{po_vendor}'."
            )

        with conn:
            conn.execute(
                """
                INSERT INTO vendor_invoices (
                    invoice_number, po_number, vendor_name, billed_qty,
                    billed_unit_price, invoice_date
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_inv,
                    clean_po,
                    clean_vendor,
                    int(billed_qty),
                    float(billed_unit_price),
                    inv_date,
                ),
            )

    return {
        "invoice_number": clean_inv,
        "po_number": clean_po,
        "vendor_name": clean_vendor,
        "po_vendor_name": po_vendor,
        "vendor_mismatch": vendor_mismatch,
        "billed_qty": int(billed_qty),
        "billed_unit_price": float(billed_unit_price),
        "invoice_date": inv_date,
    }


def add_invoice_line_item(
    invoice_number: str,
    line_no: int,
    item_code: str,
    billed_qty: int,
    billed_unit_price: float,
    db_path: Union[str, Path] = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    """Add or replace a line item on an existing Vendor Invoice."""
    if line_no <= 0:
        raise ValueError("line_no must be greater than 0.")
    if not item_code or not item_code.strip():
        raise ValueError("item_code is required.")
    if billed_qty <= 0:
        raise ValueError("billed_qty must be greater than 0.")
    if billed_unit_price < 0:
        raise ValueError("billed_unit_price cannot be negative.")

    clean_inv = invoice_number.strip()
    clean_item = item_code.strip()

    init_db(db_path)
    with closing(get_connection(db_path)) as conn:
        inv_row = conn.execute(
            "SELECT invoice_number, po_number FROM vendor_invoices WHERE invoice_number = ?",
            (clean_inv,),
        ).fetchone()
        if inv_row is None:
            raise ValueError(f"Invoice '{invoice_number}' does not exist.")

        po_num = str(inv_row["po_number"])
        with conn:
            conn.execute(
                """
                INSERT INTO invoice_line_items (
                    invoice_number, po_number, line_no, item_code, billed_qty, billed_unit_price
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(invoice_number, line_no) DO UPDATE SET
                    item_code = excluded.item_code,
                    billed_qty = excluded.billed_qty,
                    billed_unit_price = excluded.billed_unit_price
                """,
                (clean_inv, po_num, int(line_no), clean_item, int(billed_qty), float(billed_unit_price)),
            )

    return {
        "invoice_number": clean_inv,
        "po_number": po_num,
        "line_no": int(line_no),
        "item_code": clean_item,
        "billed_qty": int(billed_qty),
        "billed_unit_price": float(billed_unit_price),
    }


def evaluate_invoice_lines(
    invoice_number: str,
    price_tolerance_pct: float = 0.0,
    db_path: Union[str, Path] = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    """Evaluate multi-line invoice items against PO lines, GR lines/receipts, credit memos, tax, and FX."""
    if price_tolerance_pct < 0:
        raise ValueError("price_tolerance_pct cannot be negative.")

    clean_inv = invoice_number.strip()
    init_db(db_path)
    with closing(get_connection(db_path)) as conn:
        inv_row = conn.execute(
            "SELECT * FROM vendor_invoices WHERE invoice_number = ?",
            (clean_inv,),
        ).fetchone()
        if inv_row is None:
            raise ValueError(f"Invoice '{invoice_number}' not found.")

        po_num = str(inv_row["po_number"])
        po_row = conn.execute(
            "SELECT * FROM purchase_orders WHERE po_number = ?",
            (po_num,),
        ).fetchone()
        if po_row is None:
            raise ValueError(f"Linked PO '{po_num}' not found.")

        po_lines_by_no = {
            int(r["line_no"]): dict(r)
            for r in conn.execute(
                "SELECT * FROM po_line_items WHERE po_number = ? ORDER BY line_no ASC",
                (po_num,),
            ).fetchall()
        }
        po_lines_by_item = {
            str(r["item_code"]).strip().lower(): dict(r)
            for r in po_lines_by_no.values()
        }

        gr_lines_rows = conn.execute(
            "SELECT * FROM gr_line_items WHERE po_number = ?",
            (po_num,),
        ).fetchall()
        gr_by_line: Dict[int, int] = {}
        gr_by_item: Dict[str, int] = {}
        for grl in gr_lines_rows:
            l_key = int(grl["line_no"])
            i_key = str(grl["item_code"]).strip().lower()
            qty_val = int(grl["received_qty"])
            gr_by_line[l_key] = gr_by_line.get(l_key, 0) + qty_val
            gr_by_item[i_key] = gr_by_item.get(i_key, 0) + qty_val

        total_gr_header = int(
            conn.execute(
                "SELECT COALESCE(SUM(received_qty), 0) AS total_received FROM goods_receipts WHERE po_number = ?",
                (po_num,),
            ).fetchone()["total_received"]
        )

        memo_rows = conn.execute(
            """
            SELECT * FROM credit_memos
            WHERE po_number = ?
              AND (invoice_number IS NULL OR invoice_number = ?)
            """,
            (po_num, clean_inv),
        ).fetchall()

        inv_lines = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM invoice_line_items WHERE invoice_number = ? ORDER BY line_no ASC",
                (clean_inv,),
            ).fetchall()
        ]

    currency = str(po_row["currency"] or "IDR").upper()
    default_tax = float(po_row["tax_rate_pct"] or 0.0)
    fx_rate = float(po_row["fx_rate_to_base"] or 1.0)

    line_evaluations: List[Dict[str, Any]] = []
    total_net_base = Decimal("0.00")
    total_tax_base = Decimal("0.00")
    total_gross_base = Decimal("0.00")
    discrepancies: List[str] = []

    for il in inv_lines:
        lno = int(il["line_no"])
        item_str = str(il["item_code"]).strip()
        item_lower = item_str.lower()
        billed_qty = int(il["billed_qty"])
        billed_price = float(il["billed_unit_price"])

        po_line = po_lines_by_no.get(lno) or po_lines_by_item.get(item_lower)
        line_tax = (
            float(po_line["tax_rate_pct"])
            if (po_line and po_line["tax_rate_pct"] is not None)
            else default_tax
        )

        totals = compute_tax_and_fx_totals(
            billed_qty=billed_qty,
            billed_unit_price=billed_price,
            tax_rate_pct=line_tax,
            fx_rate_to_base=fx_rate,
        )
        total_net_base += _to_decimal(totals["net_amount_base"])
        total_tax_base += _to_decimal(totals["tax_amount_base"])
        total_gross_base += _to_decimal(totals["gross_amount_base"])

        if gr_lines_rows:
            raw_received = gr_by_line.get(lno, gr_by_item.get(item_lower, 0))
        else:
            raw_received = total_gr_header

        returned_qty = 0
        for m in memo_rows:
            m_line = int(m["line_no"]) if m["line_no"] is not None else None
            m_item = str(m["item_code"]).strip().lower() if m["item_code"] else None
            if m_line is not None and m_line == lno:
                returned_qty += int(m["returned_qty"])
            elif m_item is not None and m_item == item_lower:
                returned_qty += int(m["returned_qty"])
            elif m_line is None and m_item is None and len(inv_lines) == 1:
                returned_qty += int(m["returned_qty"])

        net_received = max(0, raw_received - returned_qty)

        if po_line is None:
            line_status = STATUS_REJECTED_OVERBILLED
            line_reason = f"Line {lno} ({item_str}) not found on PO '{po_num}'."
            variance_pct = 0.0
            po_qty = 0
        else:
            po_qty = int(po_line["ordered_qty"])
            po_price = float(po_line["unit_price"])
            variance_pct = calculate_price_variance_pct(po_price, billed_price)
            eff_tol = get_effective_tolerance_pct(
                item_code=item_str,
                currency=currency,
                invoice_amount=totals["gross_amount_base"],
                default_tolerance_pct=price_tolerance_pct,
                db_path=db_path,
            )
            if billed_qty > po_qty or billed_qty > net_received:
                line_status = STATUS_REJECTED_OVERBILLED
                line_reason = (
                    f"Line {lno} ({item_str}) billed ({billed_qty}) > PO ({po_qty}) "
                    f"or net GR ({net_received})."
                )
            elif not (po_qty == net_received == billed_qty):
                line_status = STATUS_HOLD_QTY_MISMATCH
                line_reason = (
                    f"Line {lno} ({item_str}) qty mismatch PO ({po_qty}), "
                    f"net GR ({net_received}), INV ({billed_qty})."
                )
            elif abs(_to_decimal(variance_pct)) > _to_decimal(eff_tol):
                line_status = STATUS_HOLD_PRICE_VARIANCE
                line_reason = (
                    f"Line {lno} ({item_str}) price variance {variance_pct:+.2f}% "
                    f"> +/-{eff_tol:.2f}%."
                )
            else:
                line_status = STATUS_APPROVED
                line_reason = f"Line {lno} ({item_str}) matched."

        if line_status != STATUS_APPROVED:
            discrepancies.append(line_reason)

        line_evaluations.append(
            {
                "line_no": lno,
                "item_code": item_str,
                "ordered_qty": po_qty,
                "received_qty": net_received,
                "returned_qty": returned_qty,
                "billed_qty": billed_qty,
                "billed_unit_price": billed_price,
                "price_variance_pct": variance_pct,
                "net_amount_base": totals["net_amount_base"],
                "tax_amount_base": totals["tax_amount_base"],
                "gross_amount_base": totals["gross_amount_base"],
                "status": line_status,
                "reason": line_reason,
            }
        )

    if any(x["status"] == STATUS_REJECTED_OVERBILLED for x in line_evaluations):
        overall_status = STATUS_REJECTED_OVERBILLED
    elif any(x["status"] == STATUS_HOLD_QTY_MISMATCH for x in line_evaluations):
        overall_status = STATUS_HOLD_QTY_MISMATCH
    elif any(x["status"] == STATUS_HOLD_PRICE_VARIANCE for x in line_evaluations):
        overall_status = STATUS_HOLD_PRICE_VARIANCE
    else:
        overall_status = STATUS_APPROVED

    return {
        "invoice_number": clean_inv,
        "po_number": po_num,
        "line_count": len(line_evaluations),
        "overall_status": overall_status,
        "net_amount_base": _round_money(total_net_base),
        "tax_amount_base": _round_money(total_tax_base),
        "gross_amount_base": _round_money(total_gross_base),
        "discrepancies": discrepancies,
        "lines": line_evaluations,
    }


def find_duplicate_invoices(
    db_path: Union[str, Path] = DEFAULT_DB_PATH,
) -> List[Dict[str, Any]]:
    """Detect invoices sharing the same PO, vendor, billed quantity, and unit price."""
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
            ORDER BY po_number, vendor_name
            """
        ).fetchall()
    return [dict(row) for row in rows]


def detect_invoice_anomalies(
    invoice_number: str,
    db_path: Union[str, Path] = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    """Detect duplicate, near-duplicate invoice numbers, and split invoicing patterns."""
    clean_inv = invoice_number.strip()
    init_db(db_path)
    with closing(get_connection(db_path)) as conn:
        inv_row = conn.execute(
            "SELECT * FROM vendor_invoices WHERE invoice_number = ?",
            (clean_inv,),
        ).fetchone()
        if inv_row is None:
            raise ValueError(f"Invoice '{invoice_number}' not found.")

        po_row = conn.execute(
            "SELECT * FROM purchase_orders WHERE po_number = ?",
            (inv_row["po_number"],),
        ).fetchone()

        same_po_rows = conn.execute(
            """
            SELECT invoice_number, vendor_name, billed_qty, billed_unit_price, invoice_date
            FROM vendor_invoices
            WHERE po_number = ?
            """,
            (inv_row["po_number"],),
        ).fetchall()

    is_exact_duplicate = False
    for r in same_po_rows:
        if (
            r["invoice_number"] != clean_inv
            and str(r["vendor_name"]).strip().lower() == str(inv_row["vendor_name"]).strip().lower()
            and int(r["billed_qty"]) == int(inv_row["billed_qty"])
            and float(r["billed_unit_price"]) == float(inv_row["billed_unit_price"])
        ):
            is_exact_duplicate = True
            break

    target_stem = _normalize_invoice_stem(clean_inv)
    near_duplicates: List[str] = []
    for r in same_po_rows:
        if r["invoice_number"] == clean_inv:
            continue
        other_stem = _normalize_invoice_stem(str(r["invoice_number"]))
        if other_stem == target_stem:
            near_duplicates.append(str(r["invoice_number"]))

    other_invoices_same_po = [r for r in same_po_rows if r["invoice_number"] != clean_inv]
    split_invoice_suspected = False
    if po_row is not None and len(other_invoices_same_po) >= 1:
        ordered_qty = int(po_row["ordered_qty"])
        if int(inv_row["billed_qty"]) < ordered_qty:
            split_invoice_suspected = True

    flags: List[str] = []
    if is_exact_duplicate:
        flags.append("EXACT_DUPLICATE")
    if near_duplicates:
        flags.append(f"NEAR_DUPLICATE({','.join(near_duplicates)})")
    if split_invoice_suspected:
        flags.append("SPLIT_INVOICING")

    return {
        "invoice_number": clean_inv,
        "po_number": inv_row["po_number"],
        "is_exact_duplicate": is_exact_duplicate,
        "near_duplicate_invoices": near_duplicates,
        "split_invoice_suspected": split_invoice_suspected,
        "flags": flags,
    }


def _classify_match(
    ordered_qty: int,
    received_qty: int,
    billed_qty: int,
    cumulative_billed_qty: int,
    po_unit_price: float,
    billed_unit_price: float,
    price_tolerance_pct: float,
    returned_qty: int = 0,
    is_duplicate: bool = False,
) -> Tuple[str, str, float]:
    """Determine 3-way matching status, reason, and price variance percentage."""
    if price_tolerance_pct < 0:
        raise ValueError("price_tolerance_pct cannot be negative.")

    variance_pct = calculate_price_variance_pct(po_unit_price, billed_unit_price)
    tolerance = _to_decimal(price_tolerance_pct)
    abs_variance = abs(_to_decimal(variance_pct))
    effective_received_qty = max(0, received_qty - max(0, returned_qty))

    if billed_qty > ordered_qty or billed_qty > effective_received_qty:
        return (
            STATUS_REJECTED_OVERBILLED,
            (
                f"Billed qty ({billed_qty}) exceeds PO ordered qty ({ordered_qty}) "
                f"or net GR received qty ({effective_received_qty})."
            ),
            variance_pct,
        )

    if not (ordered_qty == effective_received_qty == billed_qty):
        return (
            STATUS_HOLD_QTY_MISMATCH,
            (
                f"Quantity mismatch across PO ({ordered_qty}), net GR ({effective_received_qty}), "
                f"and Invoice ({billed_qty})."
            ),
            variance_pct,
        )

    if abs_variance > tolerance:
        return (
            STATUS_HOLD_PRICE_VARIANCE,
            (
                f"Price variance {variance_pct:+.2f}% exceeds allowed tolerance "
                f"+/-{float(tolerance):.2f}% (PO: {po_unit_price}, Invoice: {billed_unit_price})."
            ),
            variance_pct,
        )

    if (
        not is_duplicate
        and (cumulative_billed_qty > ordered_qty or cumulative_billed_qty > effective_received_qty)
    ):
        return (
            STATUS_REJECTED_OVERBILLED,
            (
                f"Cumulative billed qty ({cumulative_billed_qty}) exceeds PO ordered qty "
                f"({ordered_qty}) or net GR received qty ({effective_received_qty})."
            ),
            variance_pct,
        )

    return (
        STATUS_APPROVED,
        "PO, GR, and Invoice match within allowed quantity and price tolerance.",
        variance_pct,
    )


def request_approval(
    invoice_number: str,
    reason: str,
    db_path: Union[str, Path] = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    """Create a pending approval request for a high-risk or held invoice."""
    clean_inv = invoice_number.strip()
    if not reason or not reason.strip():
        raise ValueError("reason is required to request approval.")

    init_db(db_path)
    with closing(get_connection(db_path)) as conn:
        audit_row = conn.execute(
            """
            SELECT * FROM audit_results
            WHERE invoice_number = ?
            ORDER BY id DESC LIMIT 1
            """,
            (clean_inv,),
        ).fetchone()
        if audit_row is None:
            raise ValueError(f"No audit result found for invoice '{invoice_number}'.")

        requested_at = _utc_now_iso()
        with conn:
            cursor = conn.execute(
                """
                INSERT INTO approval_requests (
                    invoice_number, po_number, vendor_name, risk_score,
                    status, requested_reason, requested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_inv,
                    audit_row["po_number"],
                    audit_row["vendor_name"],
                    float(audit_row["risk_score"] or 0.0),
                    APPROVAL_PENDING,
                    reason.strip(),
                    requested_at,
                ),
            )
            req_id = cursor.lastrowid

    return {
        "id": req_id,
        "invoice_number": clean_inv,
        "po_number": audit_row["po_number"],
        "vendor_name": audit_row["vendor_name"],
        "risk_score": float(audit_row["risk_score"] or 0.0),
        "status": APPROVAL_PENDING,
        "requested_reason": reason.strip(),
        "requested_at": requested_at,
    }


def list_approval_requests(
    status: Optional[str] = None,
    db_path: Union[str, Path] = DEFAULT_DB_PATH,
) -> List[Dict[str, Any]]:
    """Fetch approval workflow requests optionally filtered by status."""
    init_db(db_path)
    with closing(get_connection(db_path)) as conn:
        if status and status.strip():
            rows = conn.execute(
                "SELECT * FROM approval_requests WHERE status = ? ORDER BY id DESC",
                (status.strip().upper(),),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM approval_requests ORDER BY id DESC"
            ).fetchall()
    return [dict(r) for r in rows]


def decide_approval(
    approval_id: int,
    decision: str,
    decided_by: str = "approver",
    decision_notes: str = "",
    db_path: Union[str, Path] = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    """Approve or reject a pending approval request and sync audit status/history."""
    norm_dec = decision.strip().upper()
    if norm_dec not in {APPROVAL_APPROVED, APPROVAL_REJECTED}:
        raise ValueError("decision must be 'APPROVED' or 'REJECTED'.")

    init_db(db_path)
    with closing(get_connection(db_path)) as conn:
        req_row = conn.execute(
            "SELECT * FROM approval_requests WHERE id = ?",
            (int(approval_id),),
        ).fetchone()
        if req_row is None:
            raise ValueError(f"Approval request #{approval_id} not found.")

        decided_at = _utc_now_iso()
        clean_actor = decided_by.strip() or "approver"
        clean_notes = decision_notes.strip()
        target_audit_status = (
            STATUS_APPROVED if norm_dec == APPROVAL_APPROVED else STATUS_REJECTED_OVERBILLED
        )

        with conn:
            conn.execute(
                """
                UPDATE approval_requests
                SET status = ?, decision_notes = ?, decided_by = ?, decided_at = ?
                WHERE id = ?
                """,
                (norm_dec, clean_notes, clean_actor, decided_at, int(approval_id)),
            )

        override_audit_status(
            invoice_number=str(req_row["invoice_number"]),
            new_status=target_audit_status,
            override_reason=clean_notes or f"Workflow {norm_dec} on approval #{approval_id}",
            actor=clean_actor,
            db_path=db_path,
        )

        updated = conn.execute(
            "SELECT * FROM approval_requests WHERE id = ?",
            (int(approval_id),),
        ).fetchone()

    return dict(updated)


def dispatch_webhook_event(
    invoice_number: str,
    event_type: str = "invoice.approved",
    webhook_url: Optional[str] = None,
    signing_secret: Optional[str] = None,
    max_retries: int = 3,
    timeout_sec: float = 3.0,
    db_path: Union[str, Path] = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    """Build and log (and optionally POST with HMAC signature) a webhook payload."""
    if max_retries < 0:
        raise ValueError("max_retries cannot be negative.")

    clean_inv = invoice_number.strip()
    init_db(db_path)
    with closing(get_connection(db_path)) as conn:
        audit_row = conn.execute(
            """
            SELECT * FROM audit_results
            WHERE invoice_number = ?
            ORDER BY id DESC LIMIT 1
            """,
            (clean_inv,),
        ).fetchone()
        if audit_row is None:
            raise ValueError(f"No audit result found for invoice '{invoice_number}'.")

    payload = {
        "event": event_type,
        "invoice_number": audit_row["invoice_number"],
        "po_number": audit_row["po_number"],
        "vendor_name": audit_row["vendor_name"],
        "status": audit_row["status"],
        "currency": audit_row["currency"],
        "net_amount_base": audit_row["net_amount_base"],
        "tax_amount_base": audit_row["tax_amount_base"],
        "gross_amount_base": audit_row["gross_amount_base"],
        "risk_score": audit_row["risk_score"],
        "timestamp": _utc_now_iso(),
    }
    payload_json = json.dumps(payload)
    signature_hmac = (
        compute_webhook_signature(payload_json, signing_secret.strip())
        if signing_secret and signing_secret.strip()
        else None
    )
    delivered_at = _utc_now_iso()
    clean_url = webhook_url.strip() if webhook_url and webhook_url.strip() else None

    delivery_status = "RECORDED_DRY_RUN"
    http_status: Optional[int] = None
    response_body = "Logged locally without external dispatch."

    if clean_url:
        headers = {"Content-Type": "application/json"}
        if signature_hmac:
            headers["X-Signature"] = signature_hmac
        req = url_request.Request(
            clean_url,
            data=payload_json.encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with closing(url_request.urlopen(req, timeout=timeout_sec)) as resp:
                http_status = int(resp.getcode())
                response_body = resp.read().decode("utf-8", errors="replace")[:500]
                delivery_status = "DELIVERED" if 200 <= http_status < 300 else "FAILED"
        except url_error.URLError as exc:
            delivery_status = "FAILED"
            response_body = str(exc)[:500]

    with closing(get_connection(db_path)) as conn:
        with conn:
            cursor = conn.execute(
                """
                INSERT INTO webhook_deliveries (
                    invoice_number, po_number, event_type, target_url,
                    payload_json, signature_hmac, delivery_status, http_status,
                    response_body, retry_count, max_retries, delivered_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    audit_row["invoice_number"],
                    audit_row["po_number"],
                    event_type,
                    clean_url,
                    payload_json,
                    signature_hmac,
                    delivery_status,
                    http_status,
                    response_body,
                    int(max_retries),
                    delivered_at,
                ),
            )
            delivery_id = cursor.lastrowid

    return {
        "id": delivery_id,
        "invoice_number": audit_row["invoice_number"],
        "po_number": audit_row["po_number"],
        "event_type": event_type,
        "target_url": clean_url,
        "signature_hmac": signature_hmac,
        "delivery_status": delivery_status,
        "http_status": http_status,
        "response_body": response_body,
        "retry_count": 0,
        "max_retries": int(max_retries),
        "payload": payload,
        "delivered_at": delivered_at,
    }


def retry_webhook_event(
    delivery_id: int,
    webhook_url: Optional[str] = None,
    signing_secret: Optional[str] = None,
    timeout_sec: float = 3.0,
    db_path: Union[str, Path] = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    """Retry a previously recorded webhook delivery up to max_retries."""
    init_db(db_path)
    with closing(get_connection(db_path)) as conn:
        row = conn.execute(
            "SELECT * FROM webhook_deliveries WHERE id = ?",
            (int(delivery_id),),
        ).fetchone()
        if row is None:
            raise ValueError(f"Webhook delivery #{delivery_id} not found.")

        current_retries = int(row["retry_count"] or 0)
        max_retries = int(row["max_retries"] or 3)
        if current_retries >= max_retries:
            raise ValueError(f"Webhook delivery #{delivery_id} reached max_retries ({max_retries}).")

        next_retry = current_retries + 1
        target_url = (
            webhook_url.strip() if webhook_url and webhook_url.strip() else row["target_url"]
        )
        payload_str = str(row["payload_json"])
        sig_val = (
            compute_webhook_signature(payload_str, signing_secret.strip())
            if signing_secret and signing_secret.strip()
            else row["signature_hmac"]
        )
        delivered_at = _utc_now_iso()

        if target_url:
            headers = {"Content-Type": "application/json"}
            if sig_val:
                headers["X-Signature"] = str(sig_val)
            req = url_request.Request(
                target_url,
                data=payload_str.encode("utf-8"),
                headers=headers,
                method="POST",
            )
            try:
                with closing(url_request.urlopen(req, timeout=timeout_sec)) as resp:
                    http_status: Optional[int] = int(resp.getcode())
                    response_body = resp.read().decode("utf-8", errors="replace")[:500]
                    delivery_status = "DELIVERED" if 200 <= http_status < 300 else "FAILED"
            except url_error.URLError as exc:
                http_status = None
                delivery_status = "FAILED"
                response_body = str(exc)[:500]
        else:
            http_status = None
            delivery_status = "RECORDED_DRY_RUN"
            response_body = f"Retry #{next_retry} logged in dry-run mode."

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
                    sig_val,
                    delivery_status,
                    http_status,
                    response_body,
                    next_retry,
                    delivered_at,
                    int(delivery_id),
                ),
            )
        updated = conn.execute(
            "SELECT * FROM webhook_deliveries WHERE id = ?",
            (int(delivery_id),),
        ).fetchone()

    return dict(updated)


def run_three_way_match(
    invoice_number: str,
    price_tolerance_pct: float = 0.0,
    replace_existing: bool = True,
    actor: str = "system",
    webhook_url: Optional[str] = None,
    signing_secret: Optional[str] = None,
    auto_approval_risk_threshold: Optional[float] = None,
    db_path: Union[str, Path] = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    """Run 3-way matching for a single vendor invoice, save result, and append audit history."""
    if price_tolerance_pct < 0:
        raise ValueError("price_tolerance_pct cannot be negative.")

    clean_inv = invoice_number.strip()
    init_db(db_path)
    with closing(get_connection(db_path)) as conn:
        inv_row = conn.execute(
            "SELECT * FROM vendor_invoices WHERE invoice_number = ?",
            (clean_inv,),
        ).fetchone()
        if inv_row is None:
            raise ValueError(f"Invoice '{invoice_number}' not found.")

        po_row = conn.execute(
            "SELECT * FROM purchase_orders WHERE po_number = ?",
            (inv_row["po_number"],),
        ).fetchone()
        if po_row is None:
            raise ValueError(f"Linked PO '{inv_row['po_number']}' not found.")

        gr_row = conn.execute(
            """
            SELECT COALESCE(SUM(received_qty), 0) AS total_received
            FROM goods_receipts
            WHERE po_number = ?
            """,
            (inv_row["po_number"],),
        ).fetchone()

        memo_row = conn.execute(
            """
            SELECT COALESCE(SUM(returned_qty), 0) AS total_returned
            FROM credit_memos
            WHERE po_number = ?
              AND (invoice_number IS NULL OR invoice_number = ?)
            """,
            (inv_row["po_number"], clean_inv),
        ).fetchone()

        cum_row = conn.execute(
            """
            SELECT COALESCE(SUM(billed_qty), 0) AS cumulative_billed
            FROM vendor_invoices
            WHERE po_number = ?
              AND (
                  invoice_date < ?
                  OR (invoice_date = ? AND invoice_number <= ?)
              )
            """,
            (
                inv_row["po_number"],
                inv_row["invoice_date"],
                inv_row["invoice_date"],
                clean_inv,
            ),
        ).fetchone()

        dupe_row = conn.execute(
            """
            SELECT COUNT(*) AS match_group_count
            FROM vendor_invoices
            WHERE po_number = ?
              AND vendor_name = ?
              AND billed_qty = ?
              AND billed_unit_price = ?
            """,
            (
                inv_row["po_number"],
                inv_row["vendor_name"],
                inv_row["billed_qty"],
                inv_row["billed_unit_price"],
            ),
        ).fetchone()

        prev_audit = conn.execute(
            """
            SELECT status FROM audit_results
            WHERE invoice_number = ?
            ORDER BY id DESC LIMIT 1
            """,
            (clean_inv,),
        ).fetchone()
        previous_status = str(prev_audit["status"]) if prev_audit else None

        ordered_qty = int(po_row["ordered_qty"])
        received_qty = int(gr_row["total_received"])
        returned_qty = int(memo_row["total_returned"])
        effective_received_qty = max(0, received_qty - returned_qty)
        billed_qty = int(inv_row["billed_qty"])
        cumulative_billed_qty = int(cum_row["cumulative_billed"])
        po_unit_price = float(po_row["unit_price"])
        billed_unit_price = float(inv_row["billed_unit_price"])
        currency = str(po_row["currency"] or "IDR").upper()
        tax_rate_pct = float(po_row["tax_rate_pct"] or 0.0)
        fx_rate_to_base = float(po_row["fx_rate_to_base"] or 1.0)

        totals = compute_tax_and_fx_totals(
            billed_qty=billed_qty,
            billed_unit_price=billed_unit_price,
            tax_rate_pct=tax_rate_pct,
            fx_rate_to_base=fx_rate_to_base,
        )
        effective_tolerance_pct = get_effective_tolerance_pct(
            item_code=str(po_row["item_code"]),
            currency=currency,
            invoice_amount=totals["gross_amount_base"],
            default_tolerance_pct=price_tolerance_pct,
            db_path=db_path,
        )
        is_duplicate = int(dupe_row["match_group_count"]) > 1
        vendor_mismatch = (
            str(po_row["vendor_name"]).strip().lower()
            != str(inv_row["vendor_name"]).strip().lower()
        )

        status, base_reason, variance_pct = _classify_match(
            ordered_qty=ordered_qty,
            received_qty=received_qty,
            billed_qty=billed_qty,
            cumulative_billed_qty=cumulative_billed_qty,
            po_unit_price=po_unit_price,
            billed_unit_price=billed_unit_price,
            price_tolerance_pct=effective_tolerance_pct,
            returned_qty=returned_qty,
            is_duplicate=is_duplicate,
        )

        anomalies = detect_invoice_anomalies(clean_inv, db_path=db_path)
        anomaly_flags_str = ", ".join(anomalies["flags"])

        risk_points = 0.0
        if status == STATUS_REJECTED_OVERBILLED:
            risk_points += 45.0
        elif status in {STATUS_HOLD_QTY_MISMATCH, STATUS_HOLD_PRICE_VARIANCE}:
            risk_points += 25.0
        if is_duplicate:
            risk_points += 30.0
        if anomalies["near_duplicate_invoices"]:
            risk_points += 15.0
        if anomalies["split_invoice_suspected"]:
            risk_points += 10.0
        if vendor_mismatch:
            risk_points += 25.0
        risk_score = min(100.0, round(risk_points, 2))

        notes: List[str] = [base_reason]
        if returned_qty > 0:
            notes.append(f"Credit memo applied (-{returned_qty} qty).")
        if is_duplicate:
            notes.append("Duplicate invoice pattern detected.")
        if anomalies["near_duplicate_invoices"]:
            notes.append(
                f"Near-duplicate invoice numbers: {', '.join(anomalies['near_duplicate_invoices'])}."
            )
        if anomalies["split_invoice_suspected"]:
            notes.append("Potential split invoicing detected across PO.")
        if vendor_mismatch:
            notes.append(f"Vendor mismatch vs PO ({po_row['vendor_name']}).")
        reason = " ".join(notes)

        evaluated_at = _utc_now_iso()
        with conn:
            if replace_existing:
                conn.execute(
                    "DELETE FROM audit_results WHERE invoice_number = ?",
                    (clean_inv,),
                )

            cursor = conn.execute(
                """
                INSERT INTO audit_results (
                    invoice_number, po_number, vendor_name,
                    ordered_qty, received_qty, billed_qty,
                    po_unit_price, billed_unit_price, price_variance_pct,
                    currency, tax_rate_pct, fx_rate_to_base,
                    net_amount_base, tax_amount_base, gross_amount_base,
                    risk_score, anomaly_flags,
                    status, reason, evaluated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    inv_row["invoice_number"],
                    inv_row["po_number"],
                    inv_row["vendor_name"],
                    ordered_qty,
                    effective_received_qty,
                    billed_qty,
                    po_unit_price,
                    billed_unit_price,
                    variance_pct,
                    currency,
                    tax_rate_pct,
                    fx_rate_to_base,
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

            conn.execute(
                """
                INSERT INTO audit_history (
                    invoice_number, po_number, previous_status,
                    new_status, reason, actor, changed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    inv_row["invoice_number"],
                    inv_row["po_number"],
                    previous_status,
                    status,
                    reason,
                    actor.strip() or "system",
                    evaluated_at,
                ),
            )
            audit_id = cursor.lastrowid

    approval_req: Optional[Dict[str, Any]] = None
    if auto_approval_risk_threshold is not None and risk_score >= float(auto_approval_risk_threshold):
        approval_req = request_approval(
            invoice_number=clean_inv,
            reason=f"Risk score {risk_score:.2f} >= threshold {float(auto_approval_risk_threshold):.2f}: {reason}",
            db_path=db_path,
        )

    webhook_result: Optional[Dict[str, Any]] = None
    if status == STATUS_APPROVED and webhook_url:
        webhook_result = dispatch_webhook_event(
            invoice_number=clean_inv,
            event_type="invoice.approved",
            webhook_url=webhook_url,
            signing_secret=signing_secret,
            db_path=db_path,
        )

    return {
        "id": audit_id,
        "invoice_number": inv_row["invoice_number"],
        "po_number": inv_row["po_number"],
        "vendor_name": inv_row["vendor_name"],
        "ordered_qty": ordered_qty,
        "received_qty": effective_received_qty,
        "raw_received_qty": received_qty,
        "returned_qty": returned_qty,
        "billed_qty": billed_qty,
        "cumulative_billed_qty": cumulative_billed_qty,
        "po_unit_price": po_unit_price,
        "billed_unit_price": billed_unit_price,
        "effective_tolerance_pct": effective_tolerance_pct,
        "price_variance_pct": variance_pct,
        "currency": currency,
        "tax_rate_pct": tax_rate_pct,
        "fx_rate_to_base": fx_rate_to_base,
        "net_amount_base": totals["net_amount_base"],
        "tax_amount_base": totals["tax_amount_base"],
        "gross_amount_base": totals["gross_amount_base"],
        "risk_score": risk_score,
        "anomaly_flags": anomalies["flags"],
        "is_duplicate": is_duplicate,
        "vendor_mismatch": vendor_mismatch,
        "status": status,
        "reason": reason,
        "evaluated_at": evaluated_at,
        "approval_request": approval_req,
        "webhook": webhook_result,
    }


def override_audit_status(
    invoice_number: str,
    new_status: str,
    override_reason: str,
    actor: str = "auditor",
    db_path: Union[str, Path] = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    """Manually override an evaluated invoice status with justification and audit trail."""
    clean_inv = invoice_number.strip()
    normalized_status = new_status.strip().upper()
    if normalized_status not in VALID_STATUSES:
        raise ValueError(f"Invalid target status: '{new_status}'.")
    if not override_reason or not override_reason.strip():
        raise ValueError("override_reason is required for manual exception override.")

    init_db(db_path)
    with closing(get_connection(db_path)) as conn:
        row = conn.execute(
            """
            SELECT * FROM audit_results
            WHERE invoice_number = ?
            ORDER BY id DESC LIMIT 1
            """,
            (clean_inv,),
        ).fetchone()
        if row is None:
            raise ValueError(f"No audit result found for invoice '{invoice_number}'.")

        previous_status = str(row["status"])
        clean_reason = override_reason.strip()
        clean_actor = actor.strip() or "auditor"
        changed_at = _utc_now_iso()
        combined_reason = f"{row['reason']} [Override by {clean_actor}: {clean_reason}]"

        with conn:
            conn.execute(
                """
                UPDATE audit_results
                SET status = ?,
                    reason = ?,
                    override_status = ?,
                    override_reason = ?,
                    overridden_by = ?,
                    overridden_at = ?
                WHERE id = ?
                """,
                (
                    normalized_status,
                    combined_reason,
                    normalized_status,
                    clean_reason,
                    clean_actor,
                    changed_at,
                    row["id"],
                ),
            )
            conn.execute(
                """
                INSERT INTO audit_history (
                    invoice_number, po_number, previous_status,
                    new_status, reason, actor, changed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_inv,
                    row["po_number"],
                    previous_status,
                    normalized_status,
                    f"Manual override: {clean_reason}",
                    clean_actor,
                    changed_at,
                ),
            )
        updated = conn.execute(
            "SELECT * FROM audit_results WHERE id = ?",
            (row["id"],),
        ).fetchone()

    return dict(updated)


def match_all_invoices(
    price_tolerance_pct: float = 0.0,
    replace_existing: bool = True,
    actor: str = "system",
    webhook_url: Optional[str] = None,
    signing_secret: Optional[str] = None,
    auto_approval_risk_threshold: Optional[float] = None,
    db_path: Union[str, Path] = DEFAULT_DB_PATH,
) -> List[Dict[str, Any]]:
    """Run 3-way matching across all recorded vendor invoices."""
    if price_tolerance_pct < 0:
        raise ValueError("price_tolerance_pct cannot be negative.")

    init_db(db_path)
    with closing(get_connection(db_path)) as conn:
        rows = conn.execute(
            "SELECT invoice_number FROM vendor_invoices ORDER BY invoice_date, invoice_number"
        ).fetchall()

    results: List[Dict[str, Any]] = []
    for row in rows:
        results.append(
            run_three_way_match(
                invoice_number=row["invoice_number"],
                price_tolerance_pct=price_tolerance_pct,
                replace_existing=replace_existing,
                actor=actor,
                webhook_url=webhook_url,
                signing_secret=signing_secret,
                auto_approval_risk_threshold=auto_approval_risk_threshold,
                db_path=db_path,
            )
        )
    return results


def get_audit_history(
    invoice_number: Optional[str] = None,
    db_path: Union[str, Path] = DEFAULT_DB_PATH,
) -> List[Dict[str, Any]]:
    """Fetch immutable audit status transition history."""
    init_db(db_path)
    with closing(get_connection(db_path)) as conn:
        if invoice_number and invoice_number.strip():
            rows = conn.execute(
                """
                SELECT * FROM audit_history
                WHERE invoice_number = ?
                ORDER BY id ASC
                """,
                (invoice_number.strip(),),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM audit_history ORDER BY id DESC"
            ).fetchall()
    return [dict(row) for row in rows]


def get_vendor_risk_scores(
    db_path: Union[str, Path] = DEFAULT_DB_PATH,
) -> List[Dict[str, Any]]:
    """Calculate vendor risk score and risk tier based on evaluated audit results."""
    init_db(db_path)
    with closing(get_connection(db_path)) as conn:
        rows = conn.execute(
            """
            SELECT
                vendor_name,
                COUNT(*) AS total_invoices,
                SUM(CASE WHEN status = 'APPROVED' THEN 1 ELSE 0 END) AS approved_count,
                SUM(CASE WHEN status = 'REJECTED_OVERBILLED' THEN 1 ELSE 0 END) AS rejected_count,
                SUM(CASE WHEN status IN ('HOLD_QTY_MISMATCH', 'HOLD_PRICE_VARIANCE') THEN 1 ELSE 0 END) AS hold_count,
                ROUND(AVG(risk_score), 2) AS avg_risk_score,
                ROUND(MAX(risk_score), 2) AS max_risk_score,
                ROUND(SUM(gross_amount_base), 2) AS total_gross_amount_base
            FROM audit_results
            GROUP BY vendor_name
            ORDER BY avg_risk_score DESC, vendor_name ASC
            """
        ).fetchall()

    result: List[Dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        avg_score = float(d.get("avg_risk_score") or 0.0)
        if avg_score >= 60.0:
            tier = "HIGH"
        elif avg_score >= 25.0:
            tier = "MEDIUM"
        else:
            tier = "LOW"
        d["risk_tier"] = tier
        result.append(d)
    return result


def list_audit_results(
    status: Optional[str] = None,
    db_path: Union[str, Path] = DEFAULT_DB_PATH,
) -> List[Dict[str, Any]]:
    """Fetch audit results optionally filtered by status."""
    init_db(db_path)
    with closing(get_connection(db_path)) as conn:
        if status:
            normalized = status.strip().upper()
            if normalized not in VALID_STATUSES:
                raise ValueError(f"Invalid status filter: '{status}'.")
            rows = conn.execute(
                "SELECT * FROM audit_results WHERE status = ? ORDER BY id DESC",
                (normalized,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM audit_results ORDER BY id DESC"
            ).fetchall()
    return [dict(row) for row in rows]


def get_vendor_summary(
    db_path: Union[str, Path] = DEFAULT_DB_PATH,
) -> List[Dict[str, Any]]:
    """Aggregate match counts and billed totals per vendor."""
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
                ROUND(SUM(billed_qty * billed_unit_price), 2) AS total_billed_amount
            FROM audit_results
            GROUP BY vendor_name
            ORDER BY vendor_name
            """
        ).fetchall()
    return [dict(row) for row in rows]


def export_discrepancies_csv(
    output_path: Union[str, Path],
    db_path: Union[str, Path] = DEFAULT_DB_PATH,
) -> Path:
    """Export all non-APPROVED audit results to a CSV file."""
    init_db(db_path)
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)

    with closing(get_connection(db_path)) as conn:
        rows = conn.execute(
            """
            SELECT * FROM audit_results
            WHERE status != 'APPROVED'
            ORDER BY id ASC
            """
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
        "currency",
        "tax_rate_pct",
        "fx_rate_to_base",
        "net_amount_base",
        "tax_amount_base",
        "gross_amount_base",
        "risk_score",
        "anomaly_flags",
        "status",
        "reason",
        "override_status",
        "override_reason",
        "overridden_by",
        "overridden_at",
        "evaluated_at",
    ]

    with target.open("w", newline="", encoding="utf-8") as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(dict(row))

    return target


def export_vendor_risk_report_csv(
    output_path: Union[str, Path],
    db_path: Union[str, Path] = DEFAULT_DB_PATH,
) -> Path:
    """Export vendor risk scores and tiers to a CSV report."""
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    rows = get_vendor_risk_scores(db_path=db_path)

    fieldnames = [
        "vendor_name",
        "total_invoices",
        "approved_count",
        "hold_count",
        "rejected_count",
        "avg_risk_score",
        "max_risk_score",
        "risk_tier",
        "total_gross_amount_base",
    ]
    with target.open("w", newline="", encoding="utf-8") as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    return target


def export_audit_trail_csv(
    output_path: Union[str, Path],
    invoice_number: Optional[str] = None,
    db_path: Union[str, Path] = DEFAULT_DB_PATH,
) -> Path:
    """Export immutable audit status history to a CSV report."""
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    rows = get_audit_history(invoice_number=invoice_number, db_path=db_path)

    fieldnames = [
        "id",
        "invoice_number",
        "po_number",
        "previous_status",
        "new_status",
        "reason",
        "actor",
        "changed_at",
    ]
    with target.open("w", newline="", encoding="utf-8") as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    return target


def import_records_csv(
    record_type: str,
    csv_content: str,
    db_path: Union[str, Path] = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    """Import PO, GR, or Invoice rows from CSV text and return summary counts."""
    normalized_type = record_type.strip().lower()
    if normalized_type not in {"pos", "grs", "invoices"}:
        raise ValueError(
            "Invalid record_type. Expected one of: 'pos', 'grs', 'invoices'."
        )

    reader = csv.DictReader(csv_content.splitlines())
    if not reader.fieldnames:
        raise ValueError("CSV file is empty or missing a header row.")

    imported = 0
    errors: List[Dict[str, Any]] = []

    for idx, raw_row in enumerate(reader, start=2):
        row = {
            (k.strip().lower() if k else ""): (v.strip() if isinstance(v, str) else "")
            for k, v in raw_row.items()
        }
        try:
            if normalized_type == "pos":
                create_purchase_order(
                    po_number=row["po_number"],
                    vendor_name=row["vendor_name"],
                    item_code=row["item_code"],
                    ordered_qty=int(row["ordered_qty"]),
                    unit_price=float(row["unit_price"]),
                    currency=row.get("currency") or "IDR",
                    tax_rate_pct=float(row["tax_rate_pct"]) if row.get("tax_rate_pct") else 0.0,
                    fx_rate_to_base=float(row["fx_rate_to_base"]) if row.get("fx_rate_to_base") else 1.0,
                    db_path=db_path,
                )
            elif normalized_type == "grs":
                record_goods_receipt(
                    gr_number=row["gr_number"],
                    po_number=row["po_number"],
                    received_qty=int(row["received_qty"]),
                    received_at=row.get("received_at") or None,
                    db_path=db_path,
                )
            elif normalized_type == "invoices":
                record_vendor_invoice(
                    invoice_number=row["invoice_number"],
                    po_number=row["po_number"],
                    vendor_name=row["vendor_name"],
                    billed_qty=int(row["billed_qty"]),
                    billed_unit_price=float(row["billed_unit_price"]),
                    invoice_date=row.get("invoice_date") or None,
                    db_path=db_path,
                )
            imported += 1
        except Exception as exc:
            errors.append({"row": idx, "error": str(exc)})

    return {
        "record_type": normalized_type,
        "imported": imported,
        "failed": len(errors),
        "errors": errors,
    }
