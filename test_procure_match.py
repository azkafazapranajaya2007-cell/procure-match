import csv
from pathlib import Path
import sqlite3
import tempfile
import unittest

from db import get_connection, init_db
from matching_engine import (
    STATUS_APPROVED,
    STATUS_HOLD_PRICE_VARIANCE,
    STATUS_HOLD_QTY_MISMATCH,
    STATUS_REJECTED_OVERBILLED,
    calculate_price_variance_pct,
    create_purchase_order,
    export_discrepancies_csv,
    find_duplicate_invoices,
    get_vendor_summary,
    list_audit_results,
    match_all_invoices,
    record_goods_receipt,
    record_vendor_invoice,
    run_three_way_match,
)


class TestProcureMatchEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test_procure.db"
        init_db(self.db_path)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_schema_tables_and_foreign_keys(self) -> None:
        with get_connection(self.db_path) as conn:
            tables = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            self.assertTrue(
                {
                    "purchase_orders",
                    "goods_receipts",
                    "vendor_invoices",
                    "audit_results",
                }.issubset(tables)
            )

            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    """
                    INSERT INTO goods_receipts (gr_number, po_number, received_qty, received_at)
                    VALUES ('GR-NO-PO', 'PO-UNKNOWN', 10, '2026-12-06T00:00:00Z')
                    """
                )

    def test_approved_exact_match(self) -> None:
        create_purchase_order(
            "PO-001", "PT Nusantara Jaya", "MAT-100", 50, 20000, db_path=self.db_path
        )
        record_goods_receipt("GR-001", "PO-001", 50, db_path=self.db_path)
        record_vendor_invoice(
            "INV-001", "PO-001", "PT Nusantara Jaya", 50, 20000, db_path=self.db_path
        )

        result = run_three_way_match("INV-001", db_path=self.db_path)
        self.assertEqual(result["status"], STATUS_APPROVED)
        self.assertEqual(result["price_variance_pct"], 0.0)

    def test_hold_qty_mismatch_partial_receipt(self) -> None:
        create_purchase_order(
            "PO-002", "CV Baja Utama", "MAT-200", 100, 15000, db_path=self.db_path
        )
        record_goods_receipt("GR-002", "PO-002", 70, db_path=self.db_path)
        record_vendor_invoice(
            "INV-002", "PO-002", "CV Baja Utama", 70, 15000, db_path=self.db_path
        )

        result = run_three_way_match("INV-002", db_path=self.db_path)
        self.assertEqual(result["status"], STATUS_HOLD_QTY_MISMATCH)

    def test_rejected_overbilled_beyond_po_or_gr(self) -> None:
        create_purchase_order(
            "PO-003", "PT Sinar Logam", "MAT-300", 40, 25000, db_path=self.db_path
        )
        record_goods_receipt("GR-003", "PO-003", 40, db_path=self.db_path)
        record_vendor_invoice(
            "INV-003", "PO-003", "PT Sinar Logam", 45, 25000, db_path=self.db_path
        )

        result = run_three_way_match("INV-003", db_path=self.db_path)
        self.assertEqual(result["status"], STATUS_REJECTED_OVERBILLED)

    def test_price_tolerance_boundary_and_hold(self) -> None:
        create_purchase_order(
            "PO-004", "PT Prima Supply", "MAT-400", 20, 100000, db_path=self.db_path
        )
        record_goods_receipt("GR-004", "PO-004", 20, db_path=self.db_path)
        record_vendor_invoice(
            "INV-004A", "PO-004", "PT Prima Supply", 20, 102000, db_path=self.db_path
        )
        record_vendor_invoice(
            "INV-004B", "PO-004", "PT Prima Supply", 20, 105000, db_path=self.db_path
        )

        # +2.00% variance is within +/-2.00% tolerance -> APPROVED
        res_ok = run_three_way_match(
            "INV-004A", price_tolerance_pct=2.0, db_path=self.db_path
        )
        self.assertEqual(res_ok["status"], STATUS_APPROVED)
        self.assertEqual(res_ok["price_variance_pct"], 2.0)

        # +5.00% variance exceeds +/-2.00% tolerance -> HOLD_PRICE_VARIANCE
        res_hold = run_three_way_match(
            "INV-004B", price_tolerance_pct=2.0, db_path=self.db_path
        )
        self.assertEqual(res_hold["status"], STATUS_HOLD_PRICE_VARIANCE)
        self.assertEqual(res_hold["price_variance_pct"], 5.0)

    def test_duplicate_invoice_detection(self) -> None:
        create_purchase_order(
            "PO-005", "PT Mitra Karya", "MAT-500", 10, 50000, db_path=self.db_path
        )
        record_goods_receipt("GR-005", "PO-005", 10, db_path=self.db_path)
        record_vendor_invoice(
            "INV-DUP-1", "PO-005", "PT Mitra Karya", 10, 50000, db_path=self.db_path
        )
        record_vendor_invoice(
            "INV-DUP-2", "PO-005", "PT Mitra Karya", 10, 50000, db_path=self.db_path
        )

        dupes = find_duplicate_invoices(db_path=self.db_path)
        self.assertEqual(len(dupes), 1)
        self.assertEqual(dupes[0]["duplicate_count"], 2)
        self.assertIn("INV-DUP-1", dupes[0]["invoice_numbers"])
        self.assertIn("INV-DUP-2", dupes[0]["invoice_numbers"])

    def test_vendor_summary_filter_and_csv_export(self) -> None:
        create_purchase_order(
            "PO-A", "Vendor Alpha", "SKU-A", 10, 10000, db_path=self.db_path
        )
        record_goods_receipt("GR-A", "PO-A", 10, db_path=self.db_path)
        record_vendor_invoice(
            "INV-A1", "PO-A", "Vendor Alpha", 10, 10000, db_path=self.db_path
        )
        record_vendor_invoice(
            "INV-A2", "PO-A", "Vendor Alpha", 10, 12000, db_path=self.db_path
        )

        all_res = match_all_invoices(price_tolerance_pct=1.0, db_path=self.db_path)
        self.assertEqual(len(all_res), 2)

        approved_rows = list_audit_results(
            status=STATUS_APPROVED, db_path=self.db_path
        )
        self.assertEqual(len(approved_rows), 1)

        summary = get_vendor_summary(db_path=self.db_path)
        self.assertEqual(len(summary), 1)
        self.assertEqual(summary[0]["vendor_name"], "Vendor Alpha")
        self.assertEqual(summary[0]["total_invoices"], 2)
        self.assertEqual(summary[0]["approved_count"], 1)
        self.assertEqual(summary[0]["hold_price_count"], 1)
        self.assertEqual(summary[0]["total_billed_amount"], 220000.0)

        csv_out = Path(self.temp_dir.name) / "discrepancies.csv"
        export_discrepancies_csv(csv_out, db_path=self.db_path)
        self.assertTrue(csv_out.exists())

        with csv_out.open("r", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["invoice_number"], "INV-A2")
        self.assertEqual(rows[0]["status"], STATUS_HOLD_PRICE_VARIANCE)

    def test_variance_calculation_helpers(self) -> None:
        self.assertEqual(calculate_price_variance_pct(100, 110), 10.0)
        self.assertEqual(calculate_price_variance_pct(100, 95), -5.0)
        with self.assertRaises(ValueError):
            calculate_price_variance_pct(-10, 100)


if __name__ == "__main__":
    unittest.main(verbosity=2)
