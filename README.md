# procure-match

Zero-dependency Python 3 and SQLite 3-way procurement reconciliation engine (`PO -> GR -> Vendor Invoice`), audit trail, risk scoring, REST API, and local web dashboard.

## Key Features

* **3-Way Procurement Reconciliation (`matching_engine.py`)**
    * Evaluates purchase orders (`PO`), goods receipts (`GR`), net credit memos (`CM`), and vendor invoices (`Invoice`) with decimal precision (`Decimal` / `ROUND_HALF_UP`)
    * Supports configurable price tolerance (`±%`), item/currency tolerance rules (`tolerance_rules`), and multi-line item evaluation (`po_line_items`, `gr_line_items`, `invoice_line_items`)
    * Handles tax rates (`tax_rate_pct`) and foreign-exchange conversion (`fx_rate_to_base`) into base currency amounts
* **Anomaly Detection, Risk Scoring & Governance**
    * Detects exact and near-duplicate invoices on a PO, vendor mismatches, and split-invoicing patterns
    * Computes per-invoice risk scores and vendor-level risk tiers (`LOW`, `MEDIUM`, `HIGH`)
    * Tracks state transitions in `audit_history`, supports manual status overrides (`override_audit_status`), approval workflows (`request_approval` / `decide_approval`), and `Idempotency-Key` protection
* **Signed Webhooks & Security Guardrails**
    * Generates HMAC-SHA256 signatures (`X-Signature`) for webhook deliveries and supports retry handling
    * Validates webhook URLs against loopback, private, link-local, and metadata targets, with optional `X-API-Key` enforcement on write endpoints (`PROCURE_MATCH_API_KEY` or `--api-key`)
* **CSV Import/Export, Web Dashboard & CLI**
    * Imports `PO`, `GR`, and `Invoice` records from CSV and exports discrepancy, vendor risk, and audit history CSV reports
    * Provides a local browser dashboard and JSON REST API via `api_server.py`, plus CLI workflows via `cli.py`

## Project Structure

    procure-match/
    |-- db.py                   # SQLite schema, indexes, migrations, and connection helper
    |-- matching_engine.py      # 3-way matching, tolerance rules, risk, approvals, webhooks, CSV
    |-- api_server.py           # HTTP JSON REST API, ERP/standard demo seeder, and web dashboard
    |-- cli.py                  # Command-line interface for procurement matching and reporting
    |-- test_procure_match.py   # Core unit and integration tests for matching engine
    |-- test_api_server.py      # API server and dashboard endpoint tests
    |-- test_erp_and_security.py# Tolerance rules, SSRF guard, and ERP scenario tests
    |-- README.md               # Project documentation

## Quick Start (Local Python)

Run the test suite first:

    python3 -m unittest discover -v

Start the local web dashboard and REST API server:

    python3 api_server.py --host 127.0.0.1 --port 8010 --db procure_match.db

Open `http://127.0.0.1:8010` in your browser, then click **Load Demo** or **Load ERP Demo** to populate sample records and run reconciliation.

## API Overview

* **Health & Dashboard:** `GET /`, `GET /api/health`
* **Core Procurement & Matching:** `POST /api/pos`, `POST /api/grs`, `POST /api/invoices`, `POST /api/match`, `GET /api/audit`
* **Multi-Line & Credit Memos:** `POST /api/po-lines`, `POST /api/gr-lines`, `POST /api/invoice-lines`, `POST /api/evaluate-lines`, `POST /api/credit-memos`
* **Rules, Approvals, Override & Webhooks:** `GET/POST /api/tolerance-rules`, `GET/POST /api/approvals`, `POST /api/override`, `POST /api/webhook`
* **Analytics & CSV:** `GET /api/vendors`, `GET /api/risks`, `GET /api/duplicates`, `GET /api/history`, `GET /api/template.csv`, `POST /api/import.csv`, `GET /api/discrepancies.csv`, `GET /api/reports/risks.csv`, `GET /api/reports/history.csv`

## Roadmap Ideas

* Add automated CI workflow (`.github/workflows/tests.yml`) to run `unittest` on every push and pull request
* Add a lightweight `Dockerfile` for containerized deployments alongside local Python runs
* Attach a dashboard screenshot (`docs/dashboard.png`) once final UI refinements are complete
