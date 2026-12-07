from pathlib import Path
import tempfile
import unittest

from api_server import seed_demo_data
from matching_engine import (
    STATUS_APPROVED,
    STATUS_REJECTED_OVERBILLED,
    add_tolerance_rule,
    create_purchase_order,
    dispatch_webhook_event,
    record_goods_receipt,
    record_vendor_invoice,
    resolve_tolerance_pct,
    run_three_way_match,
)


class TestERPAndSecurity(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "erp_test.db"

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_tolerance_rule_resolution_and_match(self) -> None:
        add_tolerance_rule(
            "Item Specific Tol",
            tolerance_pct=5.0,
            item_code="ITM-1",
            currency="IDR",
            priority=10,
            db_path=self.db_path,
        )
        tol = resolve_tolerance_pct(
            1.0, item_code="ITM-1", currency="IDR", invoice_amount=10400.0, db_path=self.db_path
        )
        self.assertEqual(tol, 5.0)

        create_purchase_order("PO-T1", "PT Khusus", "ITM-1", 10, 1000.0, db_path=self.db_path)
        record_goods_receipt("GR-T1", "PO-T1", 10, db_path=self.db_path)
        record_vendor_invoice("INV-T1", "PO-T1", "PT Khusus", 10, 1040.0, db_path=self.db_path)

        res = run_three_way_match("INV-T1", price_tolerance_pct=1.0, db_path=self.db_path)
        self.assertEqual(res["status"], STATUS_APPROVED)

    def test_webhook_ssrf_blocked(self) -> None:
        create_purchase_order("PO-S1", "PT Aman", "ITM-9", 5, 10000.0, db_path=self.db_path)
        record_goods_receipt("GR-S1", "PO-S1", 5, db_path=self.db_path)
        record_vendor_invoice("INV-S1", "PO-S1", "PT Aman", 5, 10000.0, db_path=self.db_path)
        run_three_way_match("INV-S1", db_path=self.db_path)

        with self.assertRaises(ValueError):
            dispatch_webhook_event(
                "INV-S1",
                webhook_url="http://127.0.0.1:8080/hook",
                db_path=self.db_path,
            )

    def test_erp_scenario_seed_and_reconciliation(self) -> None:
        info = seed_demo_data(self.db_path, price_tolerance_pct=1.0, mode="erp")
        self.assertEqual(info["mode"], "erp")
        self.assertEqual(info["matched_count"], 5)
        self.assertEqual(info["multiline_status"], STATUS_APPROVED)

        over = run_three_way_match("INV-ERP-OVER", price_tolerance_pct=1.0, db_path=self.db_path)
        self.assertEqual(over["status"], STATUS_REJECTED_OVERBILLED)


if __name__ == "__main__":
    unittest.main(verbosity=2)
