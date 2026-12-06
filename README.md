# procure-match

3-way procurement reconciliation & discrepancy audit engine (**Purchase Order -> Goods Receipt -> Vendor Invoice**) built with Python standard library (`sqlite3`, `json`, `csv`, `decimal`, `http.server`) and SQLite, featuring a bilingual (`ID` / `EN`) CLI, JSON REST API, and interactive local web dashboard.

## Overview

In procurement and accounts payable workflows, invoices are often processed without verifying whether goods were actually ordered (`PO`), received (`GR`), and priced within agreed tolerances. `procure-match` automates 3-way reconciliation across Purchase Orders, Goods Receipts, and Vendor Invoices, flags billing discrepancies, detects duplicate invoice patterns and vendor mismatches, summarizes vendor performance, and exports discrepancy reports for audit review.

## Key Features

- **3-Way Matching Engine (`matching_engine.py`)**: Evaluates `billed_qty` and `billed_unit_price` against PO ordered quantities/prices and net cumulative GR received quantities (after accounting for credit memos/returns) with configurable or tiered price tolerance (`±%`), plus automatic re-matching updates per invoice.
- **Audit Classifications**:
  - `APPROVED`: PO, GR, and Invoice quantities match within allowed price tolerance (`±%`).
  - `HOLD_QTY_MISMATCH`: Partial or mismatched quantity across PO, GR, and Invoice without overbilling beyond PO or net GR.
  - `HOLD_PRICE_VARIANCE`: Unit price variance exceeds the configured tolerance (`±%`).
  - `REJECTED_OVERBILLED`: Billed quantity exceeds PO ordered quantity or net cumulative GR received quantity.
- **Credit Memos, Manual Override & Immutable Audit History**: Record return/credit memos (`record_credit_memo`), apply auditable manual status overrides (`override_audit_status`), and inspect status transition logs (`get_audit_history` / `/api/history`).
- **Anomaly Detection & Vendor Risk Scoring**: Detects duplicate invoice groups (`find_duplicate_invoices`), flags near-duplicate or split invoice patterns (`detect_invoice_anomalies`), and computes vendor risk scores & tiers (`get_vendor_risk_scores` / `/api/risks`).
- **Tax, Base Currency FX & Webhook Delivery**: Calculates net, tax, and gross totals converted to base currency (`compute_tax_and_fx_totals`) and records/dispatches webhook events (`dispatch_webhook_event` / `/api/webhook`).
- **CSV Import, Templates & Discrepancy Export**: Import `pos`, `grs`, or `invoices` via CSV, download starter CSV templates (`/api/template.csv?type=pos|grs|invoices`), and export non-approved records to `discrepancies.csv` (`/api/discrepancies.csv`).
- **Bilingual CLI (`main.py`)**: Interactive command-line interface supporting `ID` and `EN` modes, including credit memos, manual status overrides, audit history, and vendor risk views.
- **Local Web Dashboard & REST API (`api_server.py`)**: Runs locally (`127.0.0.1`) with KPI summary cards, symmetric PO/GR/Invoice entry forms, vendor summary & risk metrics, search and status filters, one-click demo data seeding (`/api/demo`), and per-row re-match actions.

## Project Structure

- `db.py` — SQLite schema initialization (`purchase_orders`, `goods_receipts`, `vendor_invoices`, `credit_memos`, `tolerance_rules`, `webhook_deliveries`, `audit_results`, `audit_history`) and connection helpers.
- `matching_engine.py` — Core 3-way matching rules, credit memos, tolerance rules, manual override, anomaly detection, vendor risk scoring, tax/FX helpers, webhook dispatch, and CSV import/export logic.
- `main.py` — Bilingual (`ID` / `EN`) CLI entry point.
- `api_server.py` — JSON REST API (`ThreadingHTTPServer`) and local browser dashboard UI.
- `test_procure_match.py` — Unit tests for matching engine rules, edge cases, Milestones 1–4 features, and reporting.
- `test_api_server.py` — Integration tests for API endpoints, CSV import/export, templates, and demo seeding.

## Quick Start (Local)

1. Run the automated test suite:

    python3 -m unittest discover -v

2. Run the bilingual interactive CLI (`ID` or `EN`):

    python3 main.py --lang ID --db procure_match.db --tolerance 2.0

3. Start the local server and dashboard:

    python3 api_server.py --host 127.0.0.1 --port 8010 --db procure_match.db

4. Open `[http://127.0.0.1:8010](http://127.0.0.1:8010)` in your browser.
