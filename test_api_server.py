import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib import error as url_error
from urllib import request as url_request

from api_server import create_server


class TestProcureMatchAPI(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test_api.db"
        self.server = create_server(host="127.0.0.1", port=0, db_path=self.db_path)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"

        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.temp_dir.cleanup()

    def _request_json(
        self,
        method: str,
        path: str,
        payload: dict | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, object]:
        req_headers = {"Content-Type": "application/json"}
        if headers:
            req_headers.update(headers)
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = url_request.Request(
            f"{self.base_url}{path}",
            data=data,
            headers=req_headers,
            method=method,
        )
        try:
            with url_request.urlopen(req, timeout=5) as resp:
                return resp.getcode(), json.loads(resp.read().decode("utf-8"))
        except url_error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def _request_raw(self, method: str, path: str) -> tuple[int, str, dict[str, str]]:
        req = url_request.Request(f"{self.base_url}{path}", method=method)
        try:
            with url_request.urlopen(req, timeout=5) as resp:
                return resp.getcode(), resp.read().decode("utf-8"), dict(resp.headers)
        except url_error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8"), dict(exc.headers)

    def test_dashboard_and_health_endpoints(self) -> None:
        code, health = self._request_json("GET", "/api/health")
        self.assertEqual(code, 200)
        self.assertEqual(health["status"], "ok")

        html_code, html_body, headers = self._request_raw("GET", "/")
        self.assertEqual(html_code, 200)
        self.assertIn("text/html", headers.get("Content-Type", ""))
        self.assertIn("procure-match", html_body)

    def test_end_to_end_po_gr_invoice_match_and_csv(self) -> None:
        code, _ = self._request_json(
            "POST",
            "/api/pos",
            {
                "po_number": "PO-101",
                "vendor_name": "PT Maju Jaya",
                "item_code": "SKU-1",
                "ordered_qty": 10,
                "unit_price": 50000,
            },
        )
        self.assertEqual(code, 201)

        code, _ = self._request_json(
            "POST",
            "/api/grs",
            {"gr_number": "GR-101", "po_number": "PO-101", "received_qty": 10},
        )
        self.assertEqual(code, 201)

        code, _ = self._request_json(
            "POST",
            "/api/invoices",
            {
                "invoice_number": "INV-101",
                "po_number": "PO-101",
                "vendor_name": "PT Maju Jaya",
                "billed_qty": 10,
                "billed_unit_price": 50000,
            },
        )
        self.assertEqual(code, 201)

        code, match_res = self._request_json(
            "POST", "/api/match", {"invoice_number": "INV-101", "price_tolerance_pct": 0.0}
        )
        self.assertEqual(code, 200)
        self.assertEqual(match_res["status"], "APPROVED")

        code, audit_rows = self._request_json("GET", "/api/audit")
        self.assertEqual(code, 200)
        self.assertEqual(len(audit_rows), 1)

        csv_code, csv_body, _ = self._request_raw("GET", "/api/discrepancies.csv")
        self.assertEqual(csv_code, 200)
        self.assertIn("invoice_number", csv_body)

    def test_csv_import_and_template_endpoints(self) -> None:
        tpl_code, tpl_body, _ = self._request_raw("GET", "/api/template.csv?type=pos")
        self.assertEqual(tpl_code, 200)
        self.assertIn("po_number", tpl_body)

        csv_pos = (
            "po_number,vendor_name,item_code,ordered_qty,unit_price\n"
            "PO-CSV-1,PT Sentosa,ITM-1,25,12000\n"
        )
        imp_code, imp_res = self._request_json(
            "POST", "/api/import.csv", {"record_type": "pos", "csv_content": csv_pos}
        )
        self.assertEqual(imp_code, 200)
        self.assertEqual(imp_res["imported"], 1)

    def test_demo_seed_and_duplicate_flag_in_match(self) -> None:
        code, demo_res = self._request_json("POST", "/api/demo", {"price_tolerance_pct": 1.0})
        self.assertEqual(code, 200)
        self.assertTrue(demo_res["seeded"])

        dup_code, dupes = self._request_json("GET", "/api/duplicates")
        self.assertEqual(dup_code, 200)
        self.assertGreaterEqual(len(dupes), 1)

    def test_extended_endpoints_approvals_override_history_risks_webhook_and_idempotency(self) -> None:
        idem_headers = {"Idempotency-Key": "idem-po-ext-001"}
        po_payload = {
            "po_number": "PO-EXT-1",
            "vendor_name": "PT Ext Vendor",
            "item_code": "ITM-EXT",
            "ordered_qty": 10,
            "unit_price": 50000,
        }
        c1, d1 = self._request_json("POST", "/api/pos", po_payload, headers=idem_headers)
        c2, d2 = self._request_json("POST", "/api/pos", po_payload, headers=idem_headers)
        self.assertEqual(c1, 201)
        self.assertEqual(c2, 201)
        self.assertEqual(d1["po_number"], d2["po_number"])

        self._request_json("POST", "/api/grs", {"gr_number": "GR-EXT-1", "po_number": "PO-EXT-1", "received_qty": 8})
        self._request_json(
            "POST",
            "/api/invoices",
            {
                "invoice_number": "INV-EXT-1",
                "po_number": "PO-EXT-1",
                "vendor_name": "PT Ext Vendor",
                "billed_qty": 8,
                "billed_unit_price": 50000,
            },
        )
        self._request_json("POST", "/api/match", {"invoice_number": "INV-EXT-1"})

        cm_code, cm_res = self._request_json(
            "POST",
            "/api/credit-memos",
            {"memo_number": "CM-EXT-1", "po_number": "PO-EXT-1", "returned_qty": 1, "reason": "Defective"},
        )
        self.assertEqual(cm_code, 201)
        self.assertEqual(cm_res["returned_qty"], 1)

        ov_code, ov_res = self._request_json(
            "POST",
            "/api/override",
            {
                "invoice_number": "INV-EXT-1",
                "new_status": "APPROVED",
                "override_reason": "Approved by lead",
                "actor": "azka",
            },
        )
        self.assertEqual(ov_code, 200)
        self.assertEqual(ov_res["status"], "APPROVED")

        hist_code, hist_rows = self._request_json("GET", "/api/history?invoice_number=INV-EXT-1")
        self.assertEqual(hist_code, 200)
        self.assertGreaterEqual(len(hist_rows), 2)

        risk_code, risk_rows = self._request_json("GET", "/api/risks")
        self.assertEqual(risk_code, 200)
        self.assertGreaterEqual(len(risk_rows), 1)

        req_code, req_res = self._request_json(
            "POST",
            "/api/approvals",
            {"invoice_number": "INV-EXT-1", "reason": "Final check"},
        )
        self.assertEqual(req_code, 201)
        dec_code, dec_res = self._request_json(
            "POST",
            "/api/approvals",
            {"approval_id": req_res["id"], "decision": "APPROVED", "decided_by": "manager"},
        )
        self.assertEqual(dec_code, 200)
        self.assertEqual(dec_res["status"], "APPROVED")

        wh_code, wh_res = self._request_json(
            "POST",
            "/api/webhook",
            {"invoice_number": "INV-EXT-1", "event_type": "invoice.approved", "signing_secret": "sec-123"},
        )
        self.assertEqual(wh_code, 200)
        self.assertTrue(str(wh_res["signature_hmac"]).startswith("sha256="))

        rc1, rb1, _ = self._request_raw("GET", "/api/reports/risks.csv")
        rc2, rb2, _ = self._request_raw("GET", "/api/reports/history.csv?invoice_number=INV-EXT-1")
        self.assertEqual(rc1, 200)
        self.assertEqual(rc2, 200)
        self.assertIn("risk_tier", rb1)
        self.assertIn("new_status", rb2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
