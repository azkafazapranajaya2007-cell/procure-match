# procure-match

3-way procurement reconciliation & discrepancy audit engine (`Purchase Order` -> `Goods Receipt` -> `Vendor Invoice`) built with Python and SQLite, including a JSON REST API and browser dashboard.

## Features

- **3-Way Matching Engine (`matching_engine.py`)**: Evaluates `billed_qty` and `billed_unit_price` against PO ordered quantity/price and cumulative GR received quantity with configurable price tolerance (`±%`).
- **Audit Classifications**:
  - `APPROVED`: Quantities match across PO, GR, and Invoice within price tolerance.
  - `HOLD_QTY_MISMATCH`: Partial/mismatched quantity without overbilling beyond PO/GR.
  - `HOLD_PRICE_VARIANCE`: Price variance exceeds allowed tolerance.
  - `REJECTED_OVERBILLED`: Billed quantity exceeds PO ordered quantity or GR received quantity.
- **Duplicate & Vendor Mismatch Checks**: Detects duplicate invoice patterns (`po_number`, `vendor_name`, `billed_qty`, `billed_unit_price`) and flags vendor mismatches against the linked PO.
- **CSV Import, Template & Discrepancy Export**: Import `pos`, `grs`, or `invoices` via CSV, download ready-to-use CSV templates, and export non-approved discrepancies as CSV.
- **Web Dashboard & REST API (`api_server.py`)**: Interactive console at `/` backed by `/api/health`, `/api/pos`, `/api/grs`, `/api/invoices`, `/api/match`, `/api/audit`, `/api/vendors`, `/api/duplicates`, `/api/import.csv`, `/api/template.csv`, `/api/discrepancies.csv`, and `/api/demo`.

## Run Server & Dashboard

```bash
python3 api_server.py --host 127.0.0.1 --port 8010
