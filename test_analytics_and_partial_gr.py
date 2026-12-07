from pathlib import Path
import tempfile
import unittest

from matching_engine import (
    STATUS_APPROVED,
    STATUS_HOLD_QTY_MISMATCH,
    create_purchase_order,
    get_spend_analytics,
    list_approval_requests,
    match_all_invoices,
    record_goods_receipt,
    record_vendor_invoice,
    request_approval,
    run_three_way_match,
)


class TestAnalyticsAndPartialGR(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "partial_gr_test.db"

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_staged_partial_gr_then_full_invoice_and_spend_analytics(self) -> None:
        create_purchase_order(
            "PO-STAGE-1",
            "PT Sentosa Karya",
            "PART-100",
            ordered_qty=40,
            unit_price=30000.0,
            currency="IDR",
            tax_rate_pct=11.0,
            fx_rate_to_base=1.0,
            db_path=self.db_path,
        )
        # Tahap 1: GR-1 masuk 15 unit, invoice awal 15 unit (valid terhadap GR-1, tapi masih kurang dari PO 40)
        record_goods_receipt("GR-1", "PO-STAGE-1", received_qty=15, db_path=self.db_path)
        record_vendor_invoice(
            "INV-STAGE-1",
            "PO-STAGE-1",
            "PT Sentosa Karya",
            billed_qty=15,
            billed_unit_price=30000.0,
            db_path=self.db_path,
        )

        stage1 = run_three_way_match("INV-STAGE-1", db_path=self.db_path)
        self.assertEqual(stage1["status"], STATUS_HOLD_QTY_MISMATCH)
        self.assertEqual(stage1["received_qty"], 15)

        request_approval("INV-STAGE-1", "Partial receipt GR-1 in progress", db_path=self.db_path)
        approvals = list_approval_requests(db_path=self.db_path)
        self.assertEqual(len(approvals), 1)
        self.assertIn("gross_amount_base", approvals[0])
        self.assertGreater(approvals[0]["gross_amount_base"], 0)

        # Tahap 2: GR-2 masuk 25 unit (total GR = 40 unit), invoice final 40 unit di-match
        record_goods_receipt("GR-2", "PO-STAGE-1", received_qty=25, db_path=self.db_path)
        record_vendor_invoice(
            "INV-STAGE-2",
            "PO-STAGE-1",
            "PT Sentosa Karya",
            billed_qty=40,
            billed_unit_price=30000.0,
            db_path=self.db_path,
        )
        stage2 = run_three_way_match("INV-STAGE-2", db_path=self.db_path)
        self.assertEqual(stage2["status"], STATUS_APPROVED)
        self.assertEqual(stage2["received_qty"], 40)

        current_period = stage2["evaluated_at"][:7]
        batch_res = match_all_invoices(period_prefix=current_period, db_path=self.db_path)
        self.assertEqual(len(batch_res), 2)

        spend = get_spend_analytics(db_path=self.db_path)
        self.assertEqual(len(spend["by_currency"]), 1)
        self.assertEqual(spend["by_currency"][0]["currency"], "IDR")
        self.assertEqual(len(spend["by_period"]), 1)
        self.assertEqual(spend["by_period"][0]["period"], current_period)


if __name__ == "__main__":
    unittest.main(verbosity=2)
