import csv
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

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


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _to_decimal(value: Union[int, float, str, Decimal]) -> Decimal:
    return Decimal(str(value))


def _round_pct(value: Decimal) -> float:
    return float(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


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


def create_purchase_order(
    po_number: str,
    vendor_name: str,
    item_code: str,
    ordered_qty: int,
    unit_price: float,
    currency: str = "IDR",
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

    created_at = _utc_now_iso()
    init_db(db_path)
    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO purchase_orders (
                po_number, vendor_name, item_code, ordered_qty,
                unit_price, currency, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'OPEN', ?)
            """,
            (
                po_number.strip(),
                vendor_name.strip(),
                item_code.strip(),
                int(ordered_qty),
                float(unit_price),
                currency.strip().upper(),
                created_at,
            ),
        )
        conn.commit()

    return {
        "po_number": po_number.strip(),
        "vendor_name": vendor_name.strip(),
        "item_code": item_code.strip(),
        "ordered_qty": int(ordered_qty),
        "unit_price": float(unit_price),
        "currency": currency.strip().upper(),
        "status": "OPEN",
        "created_at": created_at,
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
    with get_connection(db_path) as conn:
        po_row = conn.execute(
            "SELECT po_number FROM purchase_orders WHERE po_number = ?",
            (po_number.strip(),),
        ).fetchone()
        if po_row is None:
            raise ValueError(f"Purchase order '{po_number}' does not exist.")

        conn.execute(
            """
            INSERT INTO goods_receipts (gr_number, po_number, received_qty, received_at)
            VALUES (?, ?, ?, ?)
            """,
            (gr_number.strip(), po_number.strip(), int(received_qty), timestamp),
        )
        conn.commit()

    return {
        "gr_number": gr_number.strip(),
        "po_number": po_number.strip(),
        "received_qty": int(received_qty),
        "received_at": timestamp,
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
    with get_connection(db_path) as conn:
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
        conn.commit()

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


def find_duplicate_invoices(
    db_path: Union[str, Path] = DEFAULT_DB_PATH,
) -> List[Dict[str, Any]]:
    """Detect invoices sharing the same PO, vendor, billed quantity, and unit price."""
    init_db(db_path)
    with get_connection(db_path) as conn:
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


def _classify_match(
    ordered_qty: int,
    received_qty: int,
    billed_qty: int,
    po_unit_price: float,
    billed_unit_price: float,
    price_tolerance_pct: float,
) -> Tuple[str, str, float]:
    """Determine 3-way matching status, reason, and price variance percentage."""
    if price_tolerance_pct < 0:
        raise ValueError("price_tolerance_pct cannot be negative.")

    variance_pct = calculate_price_variance_pct(po_unit_price, billed_unit_price)
    tolerance = _to_decimal(price_tolerance_pct)
    abs_variance = abs(_to_decimal(variance_pct))

    if billed_qty > ordered_qty or billed_qty > received_qty:
        return (
            STATUS_REJECTED_OVERBILLED,
            (
                f"Billed qty ({billed_qty}) exceeds PO ordered qty ({ordered_qty}) "
                f"or GR received qty ({received_qty})."
            ),
            variance_pct,
        )

    if not (ordered_qty == received_qty == billed_qty):
        return (
            STATUS_HOLD_QTY_MISMATCH,
            (
                f"Quantity mismatch across PO ({ordered_qty}), GR ({received_qty}), "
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

    return (
        STATUS_APPROVED,
        "PO, GR, and Invoice match within allowed quantity and price tolerance.",
        variance_pct,
    )


def run_three_way_match(
    invoice_number: str,
    price_tolerance_pct: float = 0.0,
    replace_existing: bool = True,
    db_path: Union[str, Path] = DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    """Run 3-way matching for a single vendor invoice and save to audit_results."""
    if price_tolerance_pct < 0:
        raise ValueError("price_tolerance_pct cannot be negative.")

    clean_inv = invoice_number.strip()
    init_db(db_path)
    with get_connection(db_path) as conn:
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

        ordered_qty = int(po_row["ordered_qty"])
        received_qty = int(gr_row["total_received"])
        billed_qty = int(inv_row["billed_qty"])
        po_unit_price = float(po_row["unit_price"])
        billed_unit_price = float(inv_row["billed_unit_price"])
        is_duplicate = int(dupe_row["match_group_count"]) > 1
        vendor_mismatch = (
            str(po_row["vendor_name"]).strip().lower()
            != str(inv_row["vendor_name"]).strip().lower()
        )

        status, base_reason, variance_pct = _classify_match(
            ordered_qty=ordered_qty,
            received_qty=received_qty,
            billed_qty=billed_qty,
            po_unit_price=po_unit_price,
            billed_unit_price=billed_unit_price,
            price_tolerance_pct=price_tolerance_pct,
        )

        notes: List[str] = [base_reason]
        if is_duplicate:
            notes.append("Duplicate invoice pattern detected.")
        if vendor_mismatch:
            notes.append(
                f"Vendor mismatch vs PO ({po_row['vendor_name']})."
            )
        reason = " ".join(notes)

        if replace_existing:
            conn.execute(
                "DELETE FROM audit_results WHERE invoice_number = ?",
                (clean_inv,),
            )

        evaluated_at = _utc_now_iso()
        cursor = conn.execute(
            """
            INSERT INTO audit_results (
                invoice_number, po_number, vendor_name,
                ordered_qty, received_qty, billed_qty,
                po_unit_price, billed_unit_price, price_variance_pct,
                status, reason, evaluated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                inv_row["invoice_number"],
                inv_row["po_number"],
                inv_row["vendor_name"],
                ordered_qty,
                received_qty,
                billed_qty,
                po_unit_price,
                billed_unit_price,
                variance_pct,
                status,
                reason,
                evaluated_at,
            ),
        )
        conn.commit()
        audit_id = cursor.lastrowid

    return {
        "id": audit_id,
        "invoice_number": inv_row["invoice_number"],
        "po_number": inv_row["po_number"],
        "vendor_name": inv_row["vendor_name"],
        "ordered_qty": ordered_qty,
        "received_qty": received_qty,
        "billed_qty": billed_qty,
        "po_unit_price": po_unit_price,
        "billed_unit_price": billed_unit_price,
        "price_variance_pct": variance_pct,
        "is_duplicate": is_duplicate,
        "vendor_mismatch": vendor_mismatch,
        "status": status,
        "reason": reason,
        "evaluated_at": evaluated_at,
    }


def match_all_invoices(
    price_tolerance_pct: float = 0.0,
    replace_existing: bool = True,
    db_path: Union[str, Path] = DEFAULT_DB_PATH,
) -> List[Dict[str, Any]]:
    """Run 3-way matching across all recorded vendor invoices."""
    if price_tolerance_pct < 0:
        raise ValueError("price_tolerance_pct cannot be negative.")

    init_db(db_path)
    with get_connection(db_path) as conn:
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
                db_path=db_path,
            )
        )
    return results


def list_audit_results(
    status: Optional[str] = None,
    db_path: Union[str, Path] = DEFAULT_DB_PATH,
) -> List[Dict[str, Any]]:
    """Fetch audit results optionally filtered by status."""
    init_db(db_path)
    with get_connection(db_path) as conn:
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
    with get_connection(db_path) as conn:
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

    with get_connection(db_path) as conn:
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
        "status",
        "reason",
        "evaluated_at",
    ]

    with target.open("w", newline="", encoding="utf-8") as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow(dict(row))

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
