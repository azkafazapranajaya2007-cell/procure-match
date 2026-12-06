import csv
from http.client import HTTPConnection
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest

from api_server import create_server


class TestProcureMatchAPI(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "api_test.db"
        self.server = create_server(host="127.0.0.1", port=0, db_path=self.db_path)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.temp_dir.cleanup()

    def _request(
        self, method: str, path: str, payload: dict | None = None
    ) -> tuple[int, str, dict]:
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            headers = {}
            body = None
            if payload is not None:
                body = json.dumps(payload)
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8")
            resp_headers = dict(resp.getheaders())
            return resp.status, raw, resp_headers
        finally:
            conn.close()

    def test_dashboard_and_health_endpoints(self) -> None:
        status, html, _ = self._request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("procure-match", html)

        status, body, _ = self._request("GET", "/api/health")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["status"], "ok")

    def test_end_to_end_po_gr_invoice_match_and_csv(self) -> None:
        s, _, _ = self._request(
            "POST",
            "/api/pos",
            {
                "po_number": "PO-API-1",
                "vendor_name": "PT API Jaya",
                "item_code": "ITM-API",
                "ordered_qty": 30,
                "unit_price": 10000,
            },
        )
        self.assertEqual(s, 201)

        s, _, _ = self._request(
            "POST",
            "/api/grs",
            {"gr_number": "GR-API-1", "po_number": "PO-API-1", "received_qty": 30},
        )
        self.assertEqual(s, 201)

        s, _, _ = self._request(
            "POST",
            "/api/invoices",
            {
                "invoice_number": "INV-API-1",
                "po_number": "PO-API-1",
                "vendor_name": "PT API Jaya",
                "billed_qty": 30,
                "billed_unit_price": 10000,
            },
        )
        self.assertEqual(s, 201)

        s, _, _ = self._request(
            "POST",
            "/api/invoices",
            {
                "invoice_number": "INV-API-2",
                "po_number": "PO-API-1",
                "vendor_name": "PT API Jaya",
                "billed_qty": 35,
                "billed_unit_price": 10000,
            },
        )
        self.assertEqual(s, 201)

        s, match_body, _ = self._request(
            "POST", "/api/match", {"all": True, "price_tolerance_pct": 0.0}
        )
        self.assertEqual(s, 200)
        self.assertEqual(json.loads(match_body)["count"], 2)

        s, audit_body, _ = self._request("GET", "/api/audit?status=REJECTED_OVERBILLED")
        self.assertEqual(s, 200)
        audit_rows = json.loads(audit_body)
        self.assertEqual(len(audit_rows), 1)
        self.assertEqual(audit_rows[0]["invoice_number"], "INV-API-2")

        s, vendor_body, _ = self._request("GET", "/api/vendors")
        self.assertEqual(s, 200)
        vendors = json.loads(vendor_body)
        self.assertEqual(vendors[0]["vendor_name"], "PT API Jaya")

        s, csv_body, _ = self._request("GET", "/api/discrepancies.csv")
        self.assertEqual(s, 200)
        parsed_csv = list(csv.DictReader(io.StringIO(csv_body)))
        self.assertEqual(len(parsed_csv), 1)
        self.assertEqual(parsed_csv[0]["invoice_number"], "INV-API-2")

    def test_csv_import_and_template_endpoints(self) -> None:
        s, tpl_body, _ = self._request("GET", "/api/template.csv?type=pos")
        self.assertEqual(s, 200)
        self.assertIn("po_number,vendor_name", tpl_body)

        po_csv = (
            "po_number,vendor_name,item_code,ordered_qty,unit_price\n"
            "PO-CSV-1,PT Import Maju,SKU-CSV-1,15,25000\n"
        )
        s, body, _ = self._request(
            "POST",
            "/api/import.csv",
            {"record_type": "pos", "csv_content": po_csv},
        )
        self.assertEqual(s, 200)
        self.assertEqual(json.loads(body)["imported"], 1)

        gr_csv = "gr_number,po_number,received_qty\nGR-CSV-1,PO-CSV-1,15\n"
        s, body, _ = self._request(
            "POST",
            "/api/import.csv",
            {"record_type": "grs", "csv_content": gr_csv},
        )
        self.assertEqual(s, 200)
        self.assertEqual(json.loads(body)["imported"], 1)

        inv_csv = (
            "invoice_number,po_number,vendor_name,billed_qty,billed_unit_price\n"
            "INV-CSV-1,PO-CSV-1,PT Import Maju,15,25000\n"
        )
        s, body, _ = self._request(
            "POST",
            "/api/import.csv",
            {"record_type": "invoices", "csv_content": inv_csv},
        )
        self.assertEqual(s, 200)
        self.assertEqual(json.loads(body)["imported"], 1)

    def test_demo_seed_and_duplicate_flag_in_match(self) -> None:
        s, body, _ = self._request("POST", "/api/demo", {"price_tolerance_pct": 1.0})
        self.assertEqual(s, 200)
        self.assertTrue(json.loads(body)["seeded"])

        s, match_body, _ = self._request(
            "POST",
            "/api/match",
            {"invoice_number": "INV-DEMO-DUP", "price_tolerance_pct": 1.0},
        )
        self.assertEqual(s, 200)
        matched_data = json.loads(match_body)
        self.assertTrue(matched_data["is_duplicate"])
        self.assertIn("Duplicate invoice pattern detected.", matched_data["reason"])

        s, audit_body, _ = self._request("GET", "/api/audit")
        self.assertEqual(s, 200)
        rows = json.loads(audit_body)
        dup_rows = [r for r in rows if r["invoice_number"] == "INV-DEMO-DUP"]
        self.assertEqual(len(dup_rows), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
