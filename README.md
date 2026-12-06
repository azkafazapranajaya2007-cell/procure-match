# procure-match

3-way procurement reconciliation & discrepancy audit engine (**Purchase Order -> Goods Receipt -> Vendor Invoice**) built with Python standard library (`sqlite3`, `json`, `csv`, `decimal`, `hmac`, `hashlib`, `http.server`) and SQLite, featuring a bilingual (`ID` / `EN`) CLI, JSON REST API, and interactive local web dashboard.

## Overview

In procurement and accounts payable workflows, invoices are often processed without verifying whether goods were actually ordered (`PO`), received (`GR`), and priced within agreed tolerances. `procure-match` automates 3-way reconciliation across Purchase Orders, Goods Receipts, and Vendor Invoices, flags billing discrepancies, detects duplicate invoice patterns and vendor mismatches, summarizes vendor performance, and exports discrepancy and audit reports for audit review.

## Key Features

- **3-Way Matching Engine (`matching_engine.py`)**: Evaluates `billed_qty` and `billed_unit_price` against PO ordered quantities/prices and net cumulative GR received quantities (after accounting for credit memos/returns) with configurable or tiered price tolerance (`±%`), plus automatic re-matching updates per invoice.
- **Multi-Line PO, GR, Invoice & Credit Memo Support**: Add and evaluate line items (`po_line_items`, `gr_line_items`, `invoice_line_items`, `evaluate_invoice_lines`, `/api/po-lines`, `/api/gr-lines`, `/api/invoice-lines`, `/api/evaluate-lines`) with per-line item/line-no matching against PO, net GR, credit memos, variance, tolerance, and tax/FX totals.
- **Audit Classifications**:
  - `APPROVED`: PO, GR, and Invoice quantities match within allowed price tolerance (`±%`).
  - `HOLD_QTY_MISMATCH`: Partial or mismatched quantity across PO, GR, and Invoice without overbilling beyond PO or net GR.
  - `HOLD_PRICE_VARIANCE`: Unit price variance exceeds the configured tolerance (`±%`).
  - `REJECTED_OVERBILLED`: Billed quantity exceeds PO ordered quantity or net cumulative GR received quantity.
- **Credit Memos, Approval Workflow, Manual Override & Immutable Audit History**: Record return/credit memos (`record_credit_memo`, including optional `item_code` and `line_no`), run approval requests/decisions (`request_approval`, `decide_approval`, `/api/approvals`), apply auditable manual status overrides (`override_audit_status`), and inspect status transition logs (`get_audit_history` / `/api/history`).
- **Anomaly Detection & Vendor Risk Scoring**: Detects duplicate invoice groups (`find_duplicate_invoices`), flags near-duplicate or split invoice patterns (`detect_invoice_anomalies`), and computes vendor risk scores & tiers (`get_vendor_risk_scores` / `/api/risks`).
- **Tax, Base Currency FX, HMAC Webhook Signing & Idempotency**: Calculates net, tax, and gross totals converted to base currency (`compute_tax_and_fx_totals`), dispatches or retries signed webhook events (`dispatch_webhook_event`, `retry_webhook_event` with optional HMAC-SHA256 `X-Signature` / `/api/webhook`), and supports `Idempotency-Key` on `POST` endpoints.
- **CSV Import, Templates & Reports Export**: Import `pos`, `grs`, or `invoices` via CSV, download starter CSV templates (`/api/template.csv?type=pos|grs|invoices`), and export discrepancies (`/api/discrepancies.csv`), vendor risk reports (`/api/reports/risks.csv`), and audit trails (`/api/reports/history.csv`).
- **Bilingual CLI (`main.py`)**: Interactive command-line interface supporting `ID` and `EN` modes, including credit memos, manual status overrides, audit history, vendor risk views, multi-line items, approval workflow, and report exports.
- **Local Web Dashboard & REST API (`api_server.py`)**: Runs locally (`127.0.0.1`) with reusable socket binding (`SO_REUSEADDR`), KPI summary cards, symmetric PO/GR/Invoice entry forms, credit memo/override/approval/webhook panels, vendor summary & risk metrics, audit trail preview, search and status filters, one-click demo data seeding (`/api/demo`), and per-row re-match actions.

## Project Structure

- `db.py` — SQLite schema initialization (`purchase_orders`, `po_line_items`, `goods_receipts`, `gr_line_items`, `vendor_invoices`, `invoice_line_items`, `credit_memos`, `tolerance_rules`, `approval_requests`, `webhook_deliveries`, `idempotency_keys`, `audit_results`, `audit_history`), automatic migrations, and connection helpers.
- `matching_engine.py` — Core 3-way matching rules, multi-line evaluation with GR/credit memos, tolerance rules, approval workflow, manual override, anomaly detection, vendor risk scoring, tax/FX helpers, HMAC webhook dispatch & retry, and CSV import/export logic.
- `main.py` — Bilingual (`ID` / `EN`) CLI entry point.
- `api_server.py` — JSON REST API (`ReusableThreadingHTTPServer`), idempotency handling, and local browser dashboard UI.
- `test_procure_match.py` — Unit tests for matching engine rules, edge cases, multi-line GR/credit memos, HMAC webhooks, approval workflow, and CSV reports.
- `test_api_server.py` — Integration tests for API endpoints, CSV import/export, templates, demo seeding, approvals, overrides, history, risks, webhooks, and idempotency.

## Quick Start (Local)

1. Run the automated test suite:

    python3 -m unittest discover -v

2. Run the bilingual interactive CLI (`ID` or `EN`):

    python3 main.py --lang ID --db procure_match.db --tolerance 2.0

3. Start the local server and dashboard:

    python3 api_server.py --host 127.0.0.1 --port 8010 --db procure_match.db

4. Open `[http://127.0.0.1:8010](http://127.0.0.1:8010)` in your browser.
