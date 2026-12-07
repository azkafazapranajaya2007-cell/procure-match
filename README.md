# procure-match

Zero-dependency Python 3 and SQLite 3-way procurement reconciliation engine (`PO -> GR -> Vendor Invoice`), spend analytics, approval workflow, audit trail, risk scoring, REST API, and local web dashboard.

## Key Features

* **3-Way Procurement Reconciliation (`matching_engine.py`)**
    * Evaluates purchase orders (`PO`), goods receipts (`GR`), net credit memos (`CM`), and vendor invoices (`Invoice`) using `Decimal` (`ROUND_HALF_UP`)
    * Supports staged partial goods receipts (`GR-1` + `GR-2`), configurable price tolerance (`±%`), priority tolerance rules (`tolerance_rules`), and multi-line item evaluation (`po_line_items`, `gr_line_items`, `invoice_line_items`)
    * Supports tax rates (`tax_rate_pct`), foreign-exchange conversion (`fx_rate_to_base`), and period-filtered batch matching (`period_prefix`, e.g., `2026-12`)
* **Spend Analytics, Anomaly Detection & Approval Queue**
    * Summarizes spend by currency and period (`GET /api/spend`), plus vendor summary & risk tiers (`LOW`, `MEDIUM`, `HIGH`)
    * Detects exact/near-duplicate invoices on a PO, vendor mismatches, and split invoicing
    * Provides manual status overrides (`POST /api/override`), approval requests/decisions (`GET/POST /api/approvals`) enriched with `risk_score` and `gross_amount_base`, `audit_history`, and `Idempotency-Key` support
* **Signed Webhooks & Security Guardrails**
    * Generates HMAC-SHA256 signatures (`X-Signature`) and supports webhook retries
    * Blocks loopback, private, link-local, and metadata hosts on webhook URLs, with optional `X-API-Key` enforcement on `POST` endpoints (`PROCURE_MATCH_API_KEY` or `--api-key`)
* **CSV Import/Export, Web Dashboard & CLI**
    * Imports `PO`, `GR`, and `Invoice` records from CSV and exports discrepancy, vendor risk, and audit history CSV reports
    * Includes a local browser dashboard (`api_server.py`) and CLI tooling (`cli.py`) designed for local Windows/Python execution

## Project Structure

    procure-match/
    |-- db.py                        # SQLite schema, indexes, migrations, and connection helper
    |-- matching_engine.py           # 3-way matching, tolerance rules, spend, approvals, webhooks, CSV
    |-- api_server.py                # HTTP JSON REST API, standard/ERP demo seeder, and web dashboard
    |-- cli.py                       # Command-line interface for procurement matching and reporting
    |-- test_procure_match.py        # Core unit and integration tests for matching engine
    |-- test_api_server.py           # API server and dashboard endpoint tests
    |-- test_erp_and_security.py     # Tolerance rules, SSRF guard, and ERP scenario tests
    |-- test_analytics_and_partial_gr.py # Staged partial GR, approval queue, batch & spend tests
    |-- README.md                    # Project documentation

## Quick Start (Local Python / Windows)

Run the full test suite without warnings:

    python -W default -m unittest discover -v

Start the local web dashboard and REST API server:

    python api_server.py --host 127.0.0.1 --port 8010 --db procure_match.db

Open `http://127.0.0.1:8010` in your browser, then click **Load Demo** or **Load ERP Demo** to populate sample data and run 3-way matching.

## API Overview

* **Health & Dashboard:** `GET /`, `GET /api/health`
* **Core & Batch Matching:** `POST /api/pos`, `POST /api/grs`, `POST /api/invoices`, `POST /api/match`, `GET /api/audit`
* **Multi-Line & Credit Memos:** `POST /api/po-lines`, `POST /api/gr-lines`, `POST /api/invoice-lines`, `POST /api/evaluate-lines`, `POST /api/credit-memos`
* **Rules, Approvals, Override & Webhooks:** `GET/POST /api/tolerance-rules`, `GET/POST /api/approvals`, `POST /api/override`, `POST /api/webhook`
* **Analytics & CSV:** `GET /api/spend`, `GET /api/vendors`, `GET /api/risks`, `GET /api/duplicates`, `GET /api/history`, `GET /api/template.csv`, `POST /api/import.csv`, `GET /api/discrepancies.csv`, `GET /api/reports/risks.csv`, `GET /api/reports/history.csv`
