import argparse
from contextlib import closing
from datetime import datetime, timezone
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlparse

from db import DEFAULT_DB_PATH, get_connection, init_db
from matching_engine import (
    VALID_STATUSES,
    add_gr_line_item,
    add_invoice_line_item,
    add_po_line_item,
    add_tolerance_rule,
    create_purchase_order,
    decide_approval,
    dispatch_webhook_event,
    evaluate_invoice_lines,
    export_audit_trail_csv,
    export_discrepancies_csv,
    export_vendor_risk_report_csv,
    find_duplicate_invoices,
    get_audit_history,
    get_spend_analytics,
    get_vendor_risk_scores,
    get_vendor_summary,
    import_records_csv,
    list_approval_requests,
    list_audit_results,
    list_tolerance_rules,
    match_all_invoices,
    override_audit_status,
    record_credit_memo,
    record_goods_receipt,
    record_vendor_invoice,
    request_approval,
    retry_webhook_event,
    run_three_way_match,
)

MAX_BODY_BYTES = 2 * 1024 * 1024  # 2 MB limit for JSON/CSV payloads

CSV_TEMPLATES: Dict[str, str] = {
    "pos": (
        "po_number,vendor_name,item_code,ordered_qty,unit_price,currency,tax_rate_pct,fx_rate_to_base\n"
        "PO-901,PT Sumber Makmur,ITM-901,50,25000,IDR,11.0,1.0\n"
        "PO-902,CV Karya Mandiri,ITM-902,100,40000,IDR,11.0,1.0\n"
    ),
    "grs": (
        "gr_number,po_number,received_qty\n"
        "GR-901,PO-901,50\n"
        "GR-902,PO-902,80\n"
    ),
    "invoices": (
        "invoice_number,po_number,vendor_name,billed_qty,billed_unit_price\n"
        "INV-901,PO-901,PT Sumber Makmur,50,25000\n"
        "INV-902,PO-902,CV Karya Mandiri,80,40000\n"
    ),
}


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True


def _get_idempotent_response(
    db_path: Path, key: str, method: str, path: str
) -> Optional[tuple[int, Any]]:
    init_db(db_path)
    with closing(get_connection(db_path)) as conn:
        row = conn.execute(
            """
            SELECT method, path, status_code, response_json
            FROM idempotency_keys
            WHERE idempotency_key = ?
            """,
            (key,),
        ).fetchone()
        if row is None:
            return None
        if str(row["method"]) != method or str(row["path"]) != path:
            raise ValueError("Idempotency-Key reused with a different endpoint or method.")
        return int(row["status_code"]), json.loads(str(row["response_json"]))


def _save_idempotent_response(
    db_path: Path, key: str, method: str, path: str, status_code: int, payload: Any
) -> None:
    init_db(db_path)
    created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    encoded = json.dumps(payload, ensure_ascii=False)
    with closing(get_connection(db_path)) as conn:
        with conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO idempotency_keys (
                    idempotency_key, method, path, status_code, response_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (key, method, path, int(status_code), encoded, created_at),
            )


def seed_demo_data(
    db_path: Path, price_tolerance_pct: float = 1.0, mode: str = "standard"
) -> Dict[str, Any]:
    """Seed sample PO, GR, Invoice, Credit Memo, Multi-Line, and FX/Tax ERP records."""
    init_db(db_path)

    if mode == "erp":
        erp_pos = [
            ("PO-ERP-USD", "Global Sensor Corp", "SEN-USD-1", 20, 120.0, "USD", 11.0, 16000.0),
            ("PO-ERP-RET", "PT Baja Presisi", "STL-200", 50, 40000.0, "IDR", 11.0, 1.0),
            ("PO-ERP-OVER", "CV Mandiri Logistik", "LOG-300", 30, 50000.0, "IDR", 11.0, 1.0),
            ("PO-ERP-LINE", "PT Multi Komponen", "COMP-MIX", 15, 25000.0, "IDR", 11.0, 1.0),
            ("PO-PARTIAL-1", "PT Sentosa Karya", "PART-100", 40, 30000.0, "IDR", 11.0, 1.0),
        ]
        for args in erp_pos:
            try:
                create_purchase_order(*args, db_path=db_path)
            except Exception:
                pass

        for gr_args in [
            ("GR-ERP-USD", "PO-ERP-USD", 20),
            ("GR-ERP-RET", "PO-ERP-RET", 50),
            ("GR-ERP-OVER", "PO-ERP-OVER", 30),
            ("GR-ERP-LINE", "PO-ERP-LINE", 15),
            ("GR-PART-1", "PO-PARTIAL-1", 15),
            ("GR-PART-2", "PO-PARTIAL-1", 25),
        ]:
            try:
                record_goods_receipt(*gr_args, db_path=db_path)
            except Exception:
                pass

        try:
            record_credit_memo(
                "CM-ERP-1",
                "PO-ERP-RET",
                5,
                invoice_number="INV-ERP-RET",
                reason="Defective steel batch return",
                db_path=db_path,
            )
        except Exception:
            pass

        for inv_args in [
            ("INV-ERP-USD", "PO-ERP-USD", "Global Sensor Corp", 20, 120.0),
            ("INV-ERP-RET", "PO-ERP-RET", "PT Baja Presisi", 50, 40000.0),
            ("INV-ERP-OVER", "PO-ERP-OVER", "CV Mandiri Logistik", 36, 50000.0),
            ("INV-ERP-LINE", "PO-ERP-LINE", "PT Multi Komponen", 15, 25000.0),
            ("INV-PART-FULL", "PO-PARTIAL-1", "PT Sentosa Karya", 40, 30000.0),
        ]:
            try:
                record_vendor_invoice(*inv_args, db_path=db_path)
            except Exception:
                pass

        for l_no, itm, q, p in [
            (1, "ITM-A", 10, 25000.0),
            (2, "ITM-B", 5, 25000.0),
        ]:
            try:
                add_po_line_item("PO-ERP-LINE", l_no, itm, q, p, tax_rate_pct=11.0, db_path=db_path)
                add_gr_line_item("GR-ERP-LINE", l_no, itm, q, db_path=db_path)
                add_invoice_line_item("INV-ERP-LINE", l_no, itm, q, p, db_path=db_path)
            except Exception:
                pass

        matched = match_all_invoices(price_tolerance_pct=price_tolerance_pct, db_path=db_path)
        line_eval = evaluate_invoice_lines(
            "INV-ERP-LINE", price_tolerance_pct=price_tolerance_pct, db_path=db_path
        )
        return {
            "seeded": True,
            "mode": "erp",
            "matched_count": len(matched),
            "multiline_status": line_eval["overall_status"],
            "multiline_gross_base": line_eval["gross_amount_base"],
        }

    demo_pos = [
        ("PO-DEMO-1", "PT Nusantara Jaya", "SKU-101", 50, 20000, "IDR"),
        ("PO-DEMO-2", "CV Baja Utama", "SKU-202", 100, 15000, "IDR"),
        ("PO-DEMO-3", "PT Prima Supply", "SKU-303", 20, 100000, "IDR"),
        ("PO-DEMO-4", "PT Sinar Logam", "SKU-404", 40, 25000, "IDR"),
    ]
    for args in demo_pos:
        try:
            create_purchase_order(*args, db_path=db_path)
        except Exception:
            pass

    demo_grs = [
        ("GR-DEMO-1", "PO-DEMO-1", 50),
        ("GR-DEMO-2", "PO-DEMO-2", 75),
        ("GR-DEMO-3", "PO-DEMO-3", 20),
        ("GR-DEMO-4", "PO-DEMO-4", 40),
    ]
    for args in demo_grs:
        try:
            record_goods_receipt(*args, db_path=db_path)
        except Exception:
            pass

    demo_invoices = [
        ("INV-DEMO-1", "PO-DEMO-1", "PT Nusantara Jaya", 50, 20000),
        ("INV-DEMO-DUP", "PO-DEMO-1", "PT Nusantara Jaya", 50, 20000),
        ("INV-DEMO-2", "PO-DEMO-2", "CV Baja Utama", 75, 15000),
        ("INV-DEMO-3", "PO-DEMO-3", "PT Prima Supply", 20, 106000),
        ("INV-DEMO-4", "PO-DEMO-4", "PT Sinar Logam", 48, 25000),
    ]
    for args in demo_invoices:
        try:
            record_vendor_invoice(*args, db_path=db_path)
        except Exception:
            pass

    matched = match_all_invoices(price_tolerance_pct=price_tolerance_pct, db_path=db_path)
    return {"seeded": True, "mode": "standard", "matched_count": len(matched)}


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>procure-match</title>
  <style>
    :root {
      --bg-main: #101215;
      --bg-card: #181b20;
      --bg-subtle: #13161a;
      --pointer: #e5a93c;
      --pointer-ink: #111315;
      --pointer-glow: rgba(229, 169, 60, 0.16);
      --err-accent: #e06c75;
      --err-glow: rgba(224, 108, 117, 0.14);
      --text: #eceef1;
      --muted: #98a0a8;
      --line: #292e36;
      --control-h: 36px;
    }

    * { box-sizing: border-box; margin: 0; padding: 0; }

    body {
      font-family: ui-sans-serif, system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
      background: var(--bg-main);
      color: var(--text);
      padding: 24px 28px;
      font-size: 13.5px;
      line-height: 1.45;
    }

    .container {
      width: 100%;
      max-width: 1440px;
      margin: 0 auto;
      display: flex;
      flex-direction: column;
      gap: 14px;
    }

    .topbar, .panel, .form-card, .kpi-card {
      background: var(--bg-card);
      border: 1px solid var(--line);
      border-radius: 10px;
    }

    .topbar { padding: 16px 20px; display: flex; flex-direction: column; gap: 12px; }
    .topbar-top { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 12px; }
    .brand-row { display: flex; align-items: center; gap: 10px; }
    .brand-mark { width: 10px; height: 10px; border-radius: 2px; background: var(--pointer); box-shadow: 0 0 12px var(--pointer); }
    .topbar h1 { font-size: 18px; font-weight: 700; letter-spacing: -0.015em; }
    .chain-pill { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 11px; color: var(--pointer); background: var(--pointer-glow); border: 1px solid rgba(229, 169, 60, 0.35); padding: 2px 8px; border-radius: 999px; }
    .host-tag { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 11.5px; color: var(--muted); background: var(--bg-subtle); border: 1px solid var(--line); padding: 4px 10px; border-radius: 6px; }
    .topbar-sub { color: var(--muted); font-size: 12.5px; margin-top: 2px; }

    .cmd-bar { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; padding-top: 12px; border-top: 1px solid var(--line); }
    .cmd-group { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }

    .tol-group {
      height: var(--control-h);
      display: inline-flex;
      align-items: center;
      background: var(--bg-subtle);
      border: 1px solid var(--line);
      border-radius: 7px;
      padding: 0 10px;
      gap: 8px;
      font-size: 12px;
      color: var(--muted);
    }

    .tol-group input {
      width: 64px;
      height: 26px;
      background: var(--bg-card);
      border: 1px solid var(--line);
      border-radius: 5px;
      padding: 0 6px;
      text-align: right;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 12.5px;
      color: var(--text);
    }

    input, select, button { font-family: inherit; font-size: 13px; border-radius: 7px; }
    input, select { height: var(--control-h); background: var(--bg-subtle); color: var(--text); border: 1px solid var(--line); padding: 0 11px; }
    input:focus, select:focus { outline: none; border-color: var(--pointer); box-shadow: 0 0 0 2px var(--pointer-glow); }

    button {
      height: var(--control-h);
      padding: 0 12px;
      background: var(--bg-subtle);
      color: var(--text);
      border: 1px solid var(--line);
      font-weight: 500;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 6px;
      white-space: nowrap;
    }

    button:hover { border-color: var(--pointer); }
    button.primary { background: var(--pointer); color: var(--pointer-ink); border-color: var(--pointer); font-weight: 700; }
    button.mini-btn { height: 26px; padding: 0 9px; font-size: 11.5px; border-radius: 5px; }
    a { text-decoration: none; }

    .banner {
      display: none;
      background: var(--bg-card);
      border: 1px solid var(--line);
      border-left: 3px solid var(--pointer);
      border-radius: 8px;
      padding: 10px 14px;
      font-size: 13px;
    }

    .banner.error { border-left-color: var(--err-accent); background: var(--err-glow); }

    .kpi-grid { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 12px; }
    @media (max-width: 960px) { .kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
    .kpi-card { padding: 14px 16px; display: flex; flex-direction: column; justify-content: space-between; min-height: 82px; }
    .kpi-top { display: flex; justify-content: space-between; align-items: center; color: var(--muted); font-size: 12px; }
    .kpi-num { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 22px; font-weight: 700; margin-top: 6px; }
    .kpi-num.accent { color: var(--pointer); }

    .entry-row { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; align-items: stretch; }
    @media (max-width: 960px) { .entry-row { grid-template-columns: 1fr; } }

    .form-card { padding: 16px; display: flex; flex-direction: column; gap: 10px; }
    .form-header { display: flex; justify-content: space-between; align-items: center; padding-bottom: 8px; border-bottom: 1px solid var(--line); }
    .form-header h2 { font-size: 14px; font-weight: 650; }
    .step-code { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 11px; color: var(--pointer); }
    .fields { display: flex; flex-direction: column; gap: 8px; }
    .form-card button[type="submit"] { margin-top: auto; width: 100%; }

    .panel { padding: 16px; display: flex; flex-direction: column; gap: 12px; }
    .panel-head { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; }
    .panel-head h2 { font-size: 14.5px; font-weight: 650; }
    .filter-group { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }

    .table-wrap {
      width: 100%;
      overflow-x: auto;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: var(--bg-subtle);
    }

    .table-scroll-y { max-height: 165px; overflow-y: auto; }

    table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
    th, td { padding: 8px 10px; border-bottom: 1px solid var(--line); text-align: left; vertical-align: top; }
    th {
      color: var(--muted);
      font-size: 11px;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.03em;
      background: var(--bg-card);
      position: sticky;
      top: 0;
      z-index: 1;
      white-space: nowrap;
    }
    td.nowrap { white-space: nowrap; }
    td.reason-col { min-width: 200px; max-width: 340px; white-space: normal; color: #cfd5dc; }
    tbody tr:last-child td { border-bottom: none; }
    tbody tr:hover td { background: rgba(255, 255, 255, 0.02); }

    .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; }
    .status-chip {
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 10.5px;
      font-weight: 600;
      padding: 2px 7px;
      border-radius: 5px;
      border: 1px solid var(--line);
      background: var(--bg-card);
      display: inline-block;
      white-space: nowrap;
    }
    .status-chip.APPROVED { color: var(--pointer); border-color: rgba(229, 169, 60, 0.5); background: var(--pointer-glow); }
    .empty-cell { text-align: center !important; color: var(--muted); padding: 18px 12px !important; }

    .ops-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
    @media (max-width: 960px) { .ops-grid { grid-template-columns: 1fr; } }

    .bottom-grid {
      display: grid;
      grid-template-columns: minmax(0, 1fr) minmax(0, 1.35fr);
      gap: 12px;
      align-items: stretch;
    }
    @media (max-width: 1080px) { .bottom-grid { grid-template-columns: 1fr; } }
    .bottom-grid > .panel { height: 100%; }
    .bottom-grid > .panel > .table-wrap:last-child {
      flex: 1;
      max-height: 290px;
      overflow-y: auto;
    }

    .inline-form { display: grid; grid-template-columns: repeat(auto-fit, minmax(125px, 1fr)); gap: 8px; align-items: center; }
    .sub-label { font-size: 11.5px; color: var(--muted); font-weight: 600; }
    .action-row { display: flex; gap: 6px; }
  </style>
</head>
<body>
  <div class="container">
    <header class="topbar">
      <div class="topbar-top">
        <div>
          <div class="brand-row">
            <span class="brand-mark"></span>
            <h1>procure-match</h1>
            <span class="chain-pill">PO &rarr; GR &rarr; INVOICE</span>
          </div>
          <p class="topbar-sub">3-way procurement reconciliation, spend analytics &amp; discrepancy audit console</p>
        </div>
        <span id="hostBadge" class="host-tag">LOCALHOST</span>
      </div>

      <div class="cmd-bar">
        <div class="cmd-group">
          <label class="tol-group">
            <span>Tol (±%)</span>
            <input id="tolInput" type="number" step="0.1" min="0" value="0.0" />
          </label>
          <input id="periodInput" type="text" placeholder="Period (e.g. 2026-12)" style="width:155px;" />
          <button class="primary" onclick="runMatchAll()">Run Batch Match</button>
        </div>

        <div class="cmd-group">
          <select id="importTypeSelect" title="CSV record type">
            <option value="pos">PO CSV</option>
            <option value="grs">GR CSV</option>
            <option value="invoices">Invoice CSV</option>
          </select>
          <button type="button" onclick="triggerCsvImport()">Import CSV</button>
          <input id="csvFileInput" type="file" accept=".csv,text/csv" style="display:none;" onchange="handleCsvFile(event)" />
          <button type="button" onclick="downloadTemplateCsv()">Template CSV</button>
          <a href="/api/discrepancies.csv" download="discrepancies.csv"><button type="button">Export CSV</button></a>
          <a href="/api/reports/risks.csv" download="vendor_risks.csv"><button type="button">Risk CSV</button></a>
          <a href="/api/reports/history.csv" download="audit_history.csv"><button type="button">History CSV</button></a>
          <button type="button" onclick="loadDemoData('standard')">Load Demo</button>
          <button type="button" onclick="loadDemoData('erp')">Load ERP Demo</button>
          <button type="button" onclick="refreshAll()">Refresh</button>
        </div>
      </div>
    </header>

    <div id="banner" class="banner"></div>

    <section class="kpi-grid">
      <div class="kpi-card">
        <div class="kpi-top"><span>Total Audited</span><span class="mono">ALL</span></div>
        <div id="kpiTotal" class="kpi-num">0</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-top"><span>Approved</span><span class="mono">OK</span></div>
        <div id="kpiApproved" class="kpi-num accent">0</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-top"><span>On Hold</span><span class="mono">HOLD</span></div>
        <div id="kpiHold" class="kpi-num">0</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-top"><span>Rejected</span><span class="mono">REJ</span></div>
        <div id="kpiRejected" class="kpi-num">0</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-top"><span>Duplicate Groups</span><span class="mono">DUP</span></div>
        <div id="kpiDupes" class="kpi-num">0</div>
      </div>
    </section>

    <section class="entry-row">
      <form class="form-card" onsubmit="submitPO(event)">
        <div class="form-header">
          <h2>Create Purchase Order</h2>
          <span class="step-code">STEP 01</span>
        </div>
        <div class="fields">
          <input name="po_number" placeholder="PO Number (e.g. PO-301)" required />
          <input name="vendor_name" placeholder="Vendor Name (e.g. PT Maju Jaya)" required />
          <input name="item_code" placeholder="Item Code (e.g. SKU-101)" required />
          <input name="ordered_qty" type="number" min="1" placeholder="Ordered Qty" required />
          <input name="unit_price" type="number" step="0.01" min="0" placeholder="Unit Price" required />
        </div>
        <button type="submit" class="primary">Save PO</button>
      </form>

      <form class="form-card" onsubmit="submitGR(event)">
        <div class="form-header">
          <h2>Record Goods Receipt</h2>
          <span class="step-code">STEP 02</span>
        </div>
        <div class="fields">
          <input name="gr_number" placeholder="GR Number (e.g. GR-1 / GR-2)" required />
          <input name="po_number" placeholder="PO Number (e.g. PO-301)" required />
          <input name="received_qty" type="number" min="0" placeholder="Received Qty" required />
        </div>
        <button type="submit" class="primary">Save GR</button>
      </form>

      <form class="form-card" onsubmit="submitInvoice(event)">
        <div class="form-header">
          <h2>Record &amp; Match Invoice</h2>
          <span class="step-code">STEP 03</span>
        </div>
        <div class="fields">
          <input name="invoice_number" placeholder="Invoice Number (e.g. INV-301)" required />
          <input name="po_number" placeholder="PO Number (e.g. PO-301)" required />
          <input name="vendor_name" placeholder="Vendor Name" required />
          <input name="billed_qty" type="number" min="1" placeholder="Billed Qty" required />
          <input name="billed_unit_price" type="number" step="0.01" min="0" placeholder="Billed Unit Price" required />
        </div>
        <button type="submit" class="primary">Save &amp; Run 3-Way Match</button>
      </form>
    </section>

    <section class="panel">
      <div class="panel-head">
        <h2>Audit Results</h2>
        <div class="filter-group">
          <input id="searchInput" type="search" placeholder="Filter invoice, PO, vendor..." oninput="renderAuditRows()" style="width:220px;" />
          <select id="statusFilter" onchange="loadAudit()">
            <option value="">All Statuses</option>
            <option value="APPROVED">APPROVED</option>
            <option value="HOLD_QTY_MISMATCH">HOLD_QTY_MISMATCH</option>
            <option value="HOLD_PRICE_VARIANCE">HOLD_PRICE_VARIANCE</option>
            <option value="REJECTED_OVERBILLED">REJECTED_OVERBILLED</option>
          </select>
        </div>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>ID</th>
              <th>Invoice</th>
              <th>PO</th>
              <th>Vendor</th>
              <th>Qty (PO/GR/INV)</th>
              <th>Price (PO/INV)</th>
              <th>Var %</th>
              <th>Risk</th>
              <th>Status</th>
              <th>Reason</th>
              <th>Action</th>
            </tr>
          </thead>
          <tbody id="auditBody"></tbody>
        </table>
      </div>
    </section>

    <section class="ops-grid">
      <div class="panel">
        <div class="panel-head"><h2>Credit Memo &amp; Override</h2></div>
        <form class="inline-form" onsubmit="submitCreditMemo(event)">
          <input name="memo_number" placeholder="Memo # (CM-1)" required />
          <input name="po_number" placeholder="PO #" required />
          <input name="returned_qty" type="number" min="1" placeholder="Return Qty" required />
          <input name="reason" placeholder="Reason" />
          <button type="submit">Add Credit Memo</button>
        </form>
        <form class="inline-form" onsubmit="submitOverride(event)">
          <input name="invoice_number" placeholder="Invoice #" required />
          <select name="new_status">
            <option value="APPROVED">APPROVED</option>
            <option value="HOLD_QTY_MISMATCH">HOLD_QTY_MISMATCH</option>
            <option value="HOLD_PRICE_VARIANCE">HOLD_PRICE_VARIANCE</option>
            <option value="REJECTED_OVERBILLED">REJECTED_OVERBILLED</option>
          </select>
          <input name="override_reason" placeholder="Override justification" required />
          <button type="submit">Apply Override</button>
        </form>
      </div>

      <div class="panel">
        <div class="panel-head"><h2>Approval Queue &amp; Webhook</h2></div>
        <form class="inline-form" onsubmit="submitApprovalRequest(event)">
          <input name="invoice_number" placeholder="Invoice #" required />
          <input name="reason" placeholder="Approval reason" required />
          <button type="submit">Request Approval</button>
        </form>
        <form class="inline-form" onsubmit="submitWebhook(event)">
          <input name="invoice_number" placeholder="Invoice #" required />
          <input name="event_type" placeholder="Event [invoice.approved]" />
          <input name="webhook_url" placeholder="Target URL (optional)" />
          <button type="submit">Dispatch Webhook</button>
        </form>
        <div class="table-wrap table-scroll-y">
          <table>
            <thead>
              <tr>
                <th>#</th>
                <th>Invoice</th>
                <th>Risk</th>
                <th>Gross Base</th>
                <th>Reason</th>
                <th>Status</th>
                <th>Action</th>
              </tr>
            </thead>
            <tbody id="approvalBody"></tbody>
          </table>
        </div>
      </div>
    </section>

    <section class="ops-grid">
      <div class="panel">
        <div class="panel-head"><h2>Spend Analytics (Currency &amp; Period)</h2></div>
        <div class="sub-label">By Currency</div>
        <div class="table-wrap table-scroll-y">
          <table>
            <thead>
              <tr>
                <th>Curr</th>
                <th>Inv</th>
                <th>Doc Amt</th>
                <th>Gross Base</th>
                <th>At Risk</th>
              </tr>
            </thead>
            <tbody id="spendCurrBody"></tbody>
          </table>
        </div>
        <div class="sub-label">By Period (YYYY-MM)</div>
        <div class="table-wrap table-scroll-y">
          <table>
            <thead>
              <tr>
                <th>Period</th>
                <th>Inv</th>
                <th>OK</th>
                <th>Exc</th>
                <th>Gross Base</th>
              </tr>
            </thead>
            <tbody id="spendPeriodBody"></tbody>
          </table>
        </div>
      </div>

      <div class="panel">
        <div class="panel-head"><h2>Tolerance Rules &amp; Multi-Line</h2></div>
        <form class="inline-form" onsubmit="submitToleranceRule(event)">
          <input name="rule_name" placeholder="Rule Name" required />
          <input name="item_code" placeholder="Item (optional)" />
          <input name="currency" placeholder="Curr (optional)" />
          <input name="tolerance_pct" type="number" step="0.1" min="0" placeholder="Tol %" required />
          <button type="submit">Save Rule</button>
        </form>
        <div class="table-wrap table-scroll-y">
          <table>
            <thead>
              <tr>
                <th>Rule</th>
                <th>Item</th>
                <th>Curr</th>
                <th>Tol %</th>
                <th>Prio</th>
              </tr>
            </thead>
            <tbody id="rulesBody"></tbody>
          </table>
        </div>
        <form class="inline-form" onsubmit="submitInvoiceLine(event)">
          <input name="invoice_number" placeholder="Invoice #" required />
          <input name="line_no" type="number" min="1" placeholder="Line #" required />
          <input name="item_code" placeholder="Item Code" required />
          <input name="billed_qty" type="number" min="1" placeholder="Qty" required />
          <input name="billed_unit_price" type="number" step="0.01" min="0" placeholder="Price" required />
          <button type="submit">Add Line</button>
        </form>
        <div class="inline-form">
          <input id="evalInvInput" placeholder="Invoice # to evaluate lines" />
          <button type="button" onclick="runEvaluateLines()">Evaluate Lines</button>
        </div>
        <div id="lineEvalOut" class="mono" style="color:var(--muted); font-size:12px;">No line evaluation run yet.</div>
      </div>
    </section>

    <section class="bottom-grid">
      <div class="panel">
        <div class="panel-head"><h2>Vendor Summary &amp; Risk</h2></div>
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Vendor</th>
                <th>Total</th>
                <th>OK</th>
                <th>Hold</th>
                <th>Rej</th>
                <th>Risk</th>
                <th>Billed</th>
              </tr>
            </thead>
            <tbody id="vendorBody"></tbody>
          </table>
        </div>
      </div>

      <div class="panel">
        <div class="panel-head"><h2>Duplicate Invoices &amp; Audit Trail</h2></div>
        <div class="sub-label">Duplicate Groups</div>
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>PO</th>
                <th>Vendor</th>
                <th>Qty</th>
                <th>Price</th>
                <th>Count</th>
                <th>Invoices</th>
              </tr>
            </thead>
            <tbody id="dupeBody"></tbody>
          </table>
        </div>
        <div class="sub-label">Recent Audit Trail</div>
        <div class="table-wrap table-scroll-y">
          <table>
            <thead>
              <tr>
                <th>Invoice</th>
                <th>Transition</th>
                <th>Actor</th>
                <th>Reason</th>
              </tr>
            </thead>
            <tbody id="historyBody"></tbody>
          </table>
        </div>
      </div>
    </section>
  </div>

  <script>
    let latestAuditRows = [];

    document.getElementById("hostBadge").textContent = "LOCAL // " + window.location.host;

    function showBanner(msg, isError = false) {
      const el = document.getElementById("banner");
      el.style.display = "block";
      el.className = isError ? "banner error" : "banner";
      el.textContent = msg;
    }

    async function api(path, options = {}) {
      const res = await fetch(path, {
        cache: "no-store",
        headers: { "Content-Type": "application/json" },
        ...options
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "Request failed");
      return data;
    }

    function formToObj(form) {
      const obj = {};
      for (const [k, v] of new FormData(form).entries()) {
        obj[k] = v;
      }
      return obj;
    }

    function triggerCsvImport() {
      document.getElementById("csvFileInput").click();
    }

    function downloadTemplateCsv() {
      const t = document.getElementById("importTypeSelect").value;
      window.location.href = `/api/template.csv?type=${encodeURIComponent(t)}`;
    }

    async function loadDemoData(mode = "standard") {
      try {
        const tol = Number(document.getElementById("tolInput").value || 1.0);
        const res = await api("/api/demo", {
          method: "POST",
          body: JSON.stringify({ price_tolerance_pct: tol, mode })
        });
        showBanner(`Demo (${res.mode}) loaded (${res.matched_count} invoice(s) evaluated).`);
        await refreshAll();
      } catch (err) { showBanner("Error: " + err.message, true); }
    }

    async function handleCsvFile(e) {
      const file = e.target.files && e.target.files[0];
      if (!file) return;
      try {
        const csvContent = await file.text();
        const recordType = document.getElementById("importTypeSelect").value;
        const result = await api("/api/import.csv", {
          method: "POST",
          body: JSON.stringify({ record_type: recordType, csv_content: csvContent })
        });
        showBanner(
          `CSV (${recordType}): imported ${result.imported}, failed ${result.failed}.`,
          result.failed > 0
        );
        await refreshAll();
      } catch (err) {
        showBanner("Error: " + err.message, true);
      } finally {
        e.target.value = "";
      }
    }

    async function submitPO(e) {
      e.preventDefault();
      try {
        const d = formToObj(e.target);
        d.ordered_qty = Number(d.ordered_qty);
        d.unit_price = Number(d.unit_price);
        await api("/api/pos", { method: "POST", body: JSON.stringify(d) });
        e.target.reset();
        showBanner("PO saved: " + d.po_number);
        await refreshAll();
      } catch (err) { showBanner("Error: " + err.message, true); }
    }

    async function submitGR(e) {
      e.preventDefault();
      try {
        const d = formToObj(e.target);
        d.received_qty = Number(d.received_qty);
        await api("/api/grs", { method: "POST", body: JSON.stringify(d) });
        e.target.reset();
        showBanner("GR recorded: " + d.gr_number);
        await refreshAll();
      } catch (err) { showBanner("Error: " + err.message, true); }
    }

    async function submitInvoice(e) {
      e.preventDefault();
      try {
        const d = formToObj(e.target);
        d.billed_qty = Number(d.billed_qty);
        d.billed_unit_price = Number(d.billed_unit_price);
        await api("/api/invoices", { method: "POST", body: JSON.stringify(d) });
        const tol = Number(document.getElementById("tolInput").value || 0);
        const match = await api("/api/match", {
          method: "POST",
          body: JSON.stringify({ invoice_number: d.invoice_number, price_tolerance_pct: tol })
        });
        e.target.reset();
        showBanner("Invoice " + d.invoice_number + " -> " + match.status);
        await refreshAll();
      } catch (err) { showBanner("Error: " + err.message, true); }
    }

    async function submitCreditMemo(e) {
      e.preventDefault();
      try {
        const d = formToObj(e.target);
        d.returned_qty = Number(d.returned_qty);
        await api("/api/credit-memos", { method: "POST", body: JSON.stringify(d) });
        e.target.reset();
        showBanner("Credit memo saved: " + d.memo_number);
        await refreshAll();
      } catch (err) { showBanner("Error: " + err.message, true); }
    }

    async function submitOverride(e) {
      e.preventDefault();
      try {
        const d = formToObj(e.target);
        await api("/api/override", { method: "POST", body: JSON.stringify(d) });
        e.target.reset();
        showBanner("Override applied on " + d.invoice_number + " -> " + d.new_status);
        await refreshAll();
      } catch (err) { showBanner("Error: " + err.message, true); }
    }

    async function submitApprovalRequest(e) {
      e.preventDefault();
      try {
        const d = formToObj(e.target);
        const req = await api("/api/approvals", { method: "POST", body: JSON.stringify(d) });
        e.target.reset();
        showBanner("Approval requested #" + req.id + " for " + d.invoice_number);
        await refreshAll();
      } catch (err) { showBanner("Error: " + err.message, true); }
    }

    async function decideApprovalAction(approvalId, decision) {
      try {
        const updated = await api("/api/approvals", {
          method: "POST",
          body: JSON.stringify({ approval_id: approvalId, decision, decided_by: "dashboard_lead" })
        });
        showBanner(`Approval #${approvalId} -> ${updated.status}`);
        await refreshAll();
      } catch (err) { showBanner("Error: " + err.message, true); }
    }

    async function submitWebhook(e) {
      e.preventDefault();
      try {
        const d = formToObj(e.target);
        const payload = {
          invoice_number: d.invoice_number,
          event_type: d.event_type || "invoice.approved",
          webhook_url: d.webhook_url || null
        };
        const wh = await api("/api/webhook", { method: "POST", body: JSON.stringify(payload) });
        e.target.reset();
        showBanner("Webhook #" + wh.id + " -> " + wh.delivery_status);
      } catch (err) { showBanner("Error: " + err.message, true); }
    }

    async function submitToleranceRule(e) {
      e.preventDefault();
      try {
        const d = formToObj(e.target);
        d.tolerance_pct = Number(d.tolerance_pct);
        await api("/api/tolerance-rules", { method: "POST", body: JSON.stringify(d) });
        e.target.reset();
        showBanner("Tolerance rule saved: " + d.rule_name);
        await refreshAll();
      } catch (err) { showBanner("Error: " + err.message, true); }
    }

    async function submitInvoiceLine(e) {
      e.preventDefault();
      try {
        const d = formToObj(e.target);
        d.line_no = Number(d.line_no);
        d.billed_qty = Number(d.billed_qty);
        d.billed_unit_price = Number(d.billed_unit_price);
        await api("/api/invoice-lines", { method: "POST", body: JSON.stringify(d) });
        document.getElementById("evalInvInput").value = d.invoice_number;
        e.target.reset();
        showBanner("Added line #" + d.line_no + " to " + d.invoice_number);
      } catch (err) { showBanner("Error: " + err.message, true); }
    }

    async function runEvaluateLines() {
      try {
        const inv = (document.getElementById("evalInvInput").value || "").trim();
        const tol = Number(document.getElementById("tolInput").value || 0);
        const res = await api("/api/evaluate-lines", {
          method: "POST",
          body: JSON.stringify({ invoice_number: inv, price_tolerance_pct: tol })
        });
        document.getElementById("lineEvalOut").textContent =
          `Invoice ${res.invoice_number}: status=${res.overall_status}, lines=${res.line_count}, gross_base=${res.gross_amount_base}`;
      } catch (err) { showBanner("Error: " + err.message, true); }
    }

    async function rematchSingle(invoiceNumber) {
      try {
        const tol = Number(document.getElementById("tolInput").value || 0);
        const match = await api("/api/match", {
          method: "POST",
          body: JSON.stringify({ invoice_number: invoiceNumber, price_tolerance_pct: tol })
        });
        showBanner("Re-matched " + invoiceNumber + " -> " + match.status);
        await refreshAll();
      } catch (err) { showBanner("Error: " + err.message, true); }
    }

    async function runMatchAll() {
      try {
        const tol = Number(document.getElementById("tolInput").value || 0);
        const periodPrefix = (document.getElementById("periodInput").value || "").trim() || null;
        const res = await api("/api/match", {
          method: "POST",
          body: JSON.stringify({ all: true, price_tolerance_pct: tol, period_prefix: periodPrefix })
        });
        const pLabel = periodPrefix ? ` [period ${periodPrefix}]` : "";
        showBanner("Batch matched " + res.count + " invoice(s)" + pLabel + " at +/-" + tol + "% tol.");
        await refreshAll();
      } catch (err) { showBanner("Error: " + err.message, true); }
    }

    function renderAuditRows() {
      const q = (document.getElementById("searchInput").value || "").trim().toLowerCase();
      const tbody = document.getElementById("auditBody");
      const filtered = q
        ? latestAuditRows.filter(r =>
            String(r.invoice_number).toLowerCase().includes(q) ||
            String(r.po_number).toLowerCase().includes(q) ||
            String(r.vendor_name).toLowerCase().includes(q) ||
            String(r.status).toLowerCase().includes(q)
          )
        : latestAuditRows;

      if (!filtered.length) {
        tbody.innerHTML = `<tr><td colspan="11" class="empty-cell">No matching audit records found. Click "Load Demo" or "Load ERP Demo" to run 3-way matching.</td></tr>`;
        return;
      }

      tbody.innerHTML = filtered.map(r => `
        <tr>
          <td class="mono nowrap">${r.id}</td>
          <td class="mono nowrap">${r.invoice_number}</td>
          <td class="mono nowrap">${r.po_number}</td>
          <td class="nowrap">${r.vendor_name}</td>
          <td class="mono nowrap">${r.ordered_qty}/${r.received_qty}/${r.billed_qty}</td>
          <td class="mono nowrap">${r.po_unit_price}/${r.billed_unit_price}</td>
          <td class="mono nowrap">${Number(r.price_variance_pct).toFixed(2)}%</td>
          <td class="mono nowrap">${Number(r.risk_score || 0).toFixed(0)}</td>
          <td class="nowrap"><span class="status-chip ${r.status}">${r.status}</span></td>
          <td class="reason-col">${r.reason}</td>
          <td class="nowrap"><button type="button" class="mini-btn" onclick="rematchSingle('${String(r.invoice_number).replace(/'/g, "\\'")}')">Re-Match</button></td>
        </tr>
      `).join("");
    }

    async function loadAudit() {
      const status = document.getElementById("statusFilter").value;
      const q = status ? "?status=" + encodeURIComponent(status) : "";
      const rows = await api("/api/audit" + q);
      latestAuditRows = rows;
      renderAuditRows();

      if (!status) {
        document.getElementById("kpiTotal").textContent = rows.length;
        document.getElementById("kpiApproved").textContent = rows.filter(r => r.status === "APPROVED").length;
        document.getElementById("kpiHold").textContent = rows.filter(r => r.status.startsWith("HOLD_")).length;
        document.getElementById("kpiRejected").textContent = rows.filter(r => r.status === "REJECTED_OVERBILLED").length;
      }
    }

    async function loadApprovalsRulesAndSpend() {
      const [approvals, rules, spend] = await Promise.all([
        api("/api/approvals"),
        api("/api/tolerance-rules"),
        api("/api/spend")
      ]);

      const aBody = document.getElementById("approvalBody");
      if (!approvals.length) {
        aBody.innerHTML = `<tr><td colspan="7" class="empty-cell">No approval requests yet.</td></tr>`;
      } else {
        aBody.innerHTML = approvals.slice(0, 6).map(a => `
          <tr>
            <td class="mono nowrap">#${a.id}</td>
            <td class="mono nowrap">${a.invoice_number}</td>
            <td class="mono nowrap">${Number(a.risk_score || 0).toFixed(0)}</td>
            <td class="mono nowrap">${Number(a.gross_amount_base || 0).toLocaleString()}</td>
            <td class="reason-col">${a.requested_reason}</td>
            <td class="mono nowrap">${a.status}</td>
            <td class="nowrap">
              ${a.status === "PENDING_APPROVAL"
                ? `<div class="action-row">
                    <button type="button" class="mini-btn primary" onclick="decideApprovalAction(${a.id}, 'APPROVED')">Approve</button>
                    <button type="button" class="mini-btn" onclick="decideApprovalAction(${a.id}, 'REJECTED')">Reject</button>
                   </div>`
                : `<span class="mono" style="color:var(--muted);">${a.decided_by || "-"}</span>`
              }
            </td>
          </tr>
        `).join("");
      }

      const rBody = document.getElementById("rulesBody");
      if (!rules.length) {
        rBody.innerHTML = `<tr><td colspan="5" class="empty-cell">No custom tolerance rules configured.</td></tr>`;
      } else {
        rBody.innerHTML = rules.map(r => `
          <tr>
            <td class="nowrap">${r.rule_name}</td>
            <td class="mono nowrap">${r.item_code || "*"}</td>
            <td class="mono nowrap">${r.currency || "*"}</td>
            <td class="mono nowrap">±${Number(r.tolerance_pct).toFixed(2)}%</td>
            <td class="mono nowrap">${r.priority}</td>
          </tr>
        `).join("");
      }

      const scBody = document.getElementById("spendCurrBody");
      const currRows = spend.by_currency || [];
      if (!currRows.length) {
        scBody.innerHTML = `<tr><td colspan="5" class="empty-cell">No spend records yet.</td></tr>`;
      } else {
        scBody.innerHTML = currRows.map(c => `
          <tr>
            <td class="mono nowrap">${c.currency}</td>
            <td class="mono nowrap">${c.invoice_count}</td>
            <td class="mono nowrap">${Number(c.total_doc_amount).toLocaleString()}</td>
            <td class="mono nowrap">${Number(c.total_gross_base).toLocaleString()}</td>
            <td class="mono nowrap">${Number(c.at_risk_gross_base).toLocaleString()}</td>
          </tr>
        `).join("");
      }

      const spBody = document.getElementById("spendPeriodBody");
      const periodRows = spend.by_period || [];
      if (!periodRows.length) {
        spBody.innerHTML = `<tr><td colspan="5" class="empty-cell">No period spend records yet.</td></tr>`;
      } else {
        spBody.innerHTML = periodRows.map(p => `
          <tr>
            <td class="mono nowrap">${p.period}</td>
            <td class="mono nowrap">${p.invoice_count}</td>
            <td class="mono nowrap">${p.approved_count}</td>
            <td class="mono nowrap">${p.exception_count}</td>
            <td class="mono nowrap">${Number(p.total_gross_base).toLocaleString()}</td>
          </tr>
        `).join("");
      }
    }

    async function loadVendors() {
      const [vendors, risks] = await Promise.all([api("/api/vendors"), api("/api/risks")]);
      const riskMap = {};
      for (const item of risks) {
        riskMap[item.vendor_name] = item;
      }
      const tbody = document.getElementById("vendorBody");
      if (!vendors.length) {
        tbody.innerHTML = `<tr><td colspan="7" class="empty-cell">No vendor audit metrics yet.</td></tr>`;
      } else {
        tbody.innerHTML = vendors.map(v => {
          const rk = riskMap[v.vendor_name] || { avg_risk_score: 0, risk_tier: "LOW" };
          return `
            <tr>
              <td class="nowrap">${v.vendor_name}</td>
              <td class="mono nowrap">${v.total_invoices}</td>
              <td class="mono nowrap">${v.approved_count}</td>
              <td class="mono nowrap">${Number(v.hold_qty_count) + Number(v.hold_price_count)}</td>
              <td class="mono nowrap">${v.rejected_count}</td>
              <td class="mono nowrap">${Number(rk.avg_risk_score).toFixed(0)} (${rk.risk_tier})</td>
              <td class="mono nowrap">${Number(v.total_gross_base || v.total_billed_amount).toLocaleString()}</td>
            </tr>
          `;
        }).join("");
      }
    }

    async function loadDupesAndHistory() {
      const [dupes, history] = await Promise.all([api("/api/duplicates"), api("/api/history")]);
      document.getElementById("kpiDupes").textContent = dupes.length;
      const tbody = document.getElementById("dupeBody");
      if (!dupes.length) {
        tbody.innerHTML = `<tr><td colspan="6" class="empty-cell">No duplicate invoice patterns detected.</td></tr>`;
      } else {
        tbody.innerHTML = dupes.map(d => `
          <tr>
            <td class="mono nowrap">${d.po_number}</td>
            <td class="nowrap">${d.vendor_name}</td>
            <td class="mono nowrap">${d.billed_qty}</td>
            <td class="mono nowrap">${d.billed_unit_price}</td>
            <td class="mono nowrap">${d.duplicate_count}</td>
            <td class="mono nowrap">${d.invoice_numbers}</td>
          </tr>
        `).join("");
      }

      const hBody = document.getElementById("historyBody");
      if (!history.length) {
        hBody.innerHTML = `<tr><td colspan="4" class="empty-cell">No audit history entries yet.</td></tr>`;
      } else {
        hBody.innerHTML = history.slice(0, 6).map(h => `
          <tr>
            <td class="mono nowrap">${h.invoice_number}</td>
            <td class="mono nowrap">${h.previous_status || "NEW"} &rarr; ${h.new_status}</td>
            <td class="mono nowrap">${h.actor}</td>
            <td class="reason-col">${h.reason}</td>
          </tr>
        `).join("");
      }
    }

async function refreshAll() {
      await Promise.all([
        loadAudit(),
        loadApprovalsRulesAndSpend(),
        loadVendors(),
        loadDupesAndHistory()
      ]);
      showBanner("Dashboard refreshed.");
    }

    refreshAll();
  </script>
</body>
</html>
"""


def create_handler(db_path: Path, api_key: Optional[str] = None):
    init_db(db_path)
    expected_key = api_key if api_key is not None else os.environ.get("PROCURE_MATCH_API_KEY")

    class ProcureMatchHandler(BaseHTTPRequestHandler):
        server_db_path = db_path

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _check_api_key(self) -> bool:
            if not expected_key:
                return True
            provided = self.headers.get("X-API-Key", "")
            if hmac.compare_digest(provided, expected_key):
                return True
            self._send_json({"error": "Unauthorized: invalid or missing X-API-Key"}, 401)
            return False

        def _send_json(self, payload: Any, status_code: int = 200) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, html: str, status_code: int = 200) -> None:
            body = html.encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_csv_file(self, csv_path: Path, download_name: str) -> None:
            csv_bytes = csv_path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", f'attachment; filename="{download_name}"')
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(csv_bytes)))
            self.end_headers()
            self.wfile.write(csv_bytes)

        def _read_json_body(self) -> Dict[str, Any]:
            content_length = int(self.headers.get("Content-Length", "0"))
            if content_length <= 0:
                return {}
            if content_length > MAX_BODY_BYTES:
                raise ValueError("Request body exceeds maximum allowed size.")
            raw = self.rfile.read(content_length).decode("utf-8")
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("JSON body must be an object.")
            return data

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)

            try:
                if path in ("/", "/index.html"):
                    self._send_html(DASHBOARD_HTML, 200)
                    return

                if path == "/api/health":
                    self._send_json(
                        {"status": "ok", "service": "procure-match-api", "db": str(self.server_db_path)},
                        200,
                    )
                    return

                if path == "/api/audit":
                    status_param: Optional[str] = None
                    if "status" in query and query["status"][0].strip():
                        status_param = query["status"][0].strip().upper()
                        if status_param not in VALID_STATUSES:
                            self._send_json({"error": f"Invalid status: {status_param}"}, 400)
                            return
                    rows = list_audit_results(status=status_param, db_path=self.server_db_path)
                    self._send_json(rows, 200)
                    return

                if path == "/api/history":
                    inv_param = query.get("invoice_number", [""])[0].strip() or None
                    self._send_json(
                        get_audit_history(invoice_number=inv_param, db_path=self.server_db_path),
                        200,
                    )
                    return

                if path == "/api/approvals":
                    st_param = query.get("status", [""])[0].strip() or None
                    self._send_json(
                        list_approval_requests(status=st_param, db_path=self.server_db_path),
                        200,
                    )
                    return

                if path == "/api/tolerance-rules":
                    self._send_json(list_tolerance_rules(db_path=self.server_db_path), 200)
                    return

                if path == "/api/spend":
                    self._send_json(get_spend_analytics(db_path=self.server_db_path), 200)
                    return

                if path == "/api/vendors":
                    self._send_json(get_vendor_summary(db_path=self.server_db_path), 200)
                    return

                if path == "/api/risks":
                    self._send_json(get_vendor_risk_scores(db_path=self.server_db_path), 200)
                    return

                if path == "/api/duplicates":
                    self._send_json(find_duplicate_invoices(db_path=self.server_db_path), 200)
                    return

                if path == "/api/template.csv":
                    t = query.get("type", ["pos"])[0].strip().lower()
                    if t not in CSV_TEMPLATES:
                        self._send_json({"error": "Invalid template type"}, 400)
                        return
                    tpl_bytes = CSV_TEMPLATES[t].encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/csv; charset=utf-8")
                    self.send_header("Content-Disposition", f'attachment; filename="template_{t}.csv"')
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(tpl_bytes)))
                    self.end_headers()
                    self.wfile.write(tpl_bytes)
                    return

                if path == "/api/discrepancies.csv":
                    with tempfile.TemporaryDirectory() as tmp:
                        csv_path = Path(tmp) / "discrepancies.csv"
                        export_discrepancies_csv(csv_path, db_path=self.server_db_path)
                        self._send_csv_file(csv_path, "discrepancies.csv")
                    return

                if path == "/api/reports/risks.csv":
                    with tempfile.TemporaryDirectory() as tmp:
                        csv_path = Path(tmp) / "vendor_risks.csv"
                        export_vendor_risk_report_csv(csv_path, db_path=self.server_db_path)
                        self._send_csv_file(csv_path, "vendor_risks.csv")
                    return

                if path == "/api/reports/history.csv":
                    inv_param = query.get("invoice_number", [""])[0].strip() or None
                    with tempfile.TemporaryDirectory() as tmp:
                        csv_path = Path(tmp) / "audit_history.csv"
                        export_audit_trail_csv(
                            csv_path,
                            invoice_number=inv_param,
                            db_path=self.server_db_path,
                        )
                        self._send_csv_file(csv_path, "audit_history.csv")
                    return

                self._send_json({"error": "Not found"}, 404)

            except ValueError as exc:
                self._send_json({"error": str(exc)}, 400)
            except Exception as exc:
                self._send_json({"error": f"Internal error: {exc}"}, 500)

        def do_POST(self) -> None:
            if not self._check_api_key():
                return
            parsed = urlparse(self.path)
            path = parsed.path

            try:
                data = self._read_json_body()
                idem_key = (
                    self.headers.get("Idempotency-Key")
                    or str(data.get("idempotency_key") or "")
                ).strip()

                if idem_key:
                    cached = _get_idempotent_response(
                        self.server_db_path, idem_key, "POST", path
                    )
                    if cached is not None:
                        self._send_json(cached[1], cached[0])
                        return

                payload_out: Any
                status_out: int

                if path == "/api/pos":
                    payload_out = create_purchase_order(
                        po_number=str(data["po_number"]),
                        vendor_name=str(data["vendor_name"]),
                        item_code=str(data["item_code"]),
                        ordered_qty=int(data["ordered_qty"]),
                        unit_price=float(data["unit_price"]),
                        currency=str(data.get("currency", "IDR")),
                        tax_rate_pct=float(data.get("tax_rate_pct", 0.0)),
                        fx_rate_to_base=float(data.get("fx_rate_to_base", 1.0)),
                        db_path=self.server_db_path,
                    )
                    status_out = 201

                elif path == "/api/po-lines":
                    payload_out = add_po_line_item(
                        po_number=str(data["po_number"]),
                        line_no=int(data["line_no"]),
                        item_code=str(data["item_code"]),
                        ordered_qty=int(data["ordered_qty"]),
                        unit_price=float(data["unit_price"]),
                        tax_rate_pct=(
                            float(data["tax_rate_pct"])
                            if data.get("tax_rate_pct") is not None
                            else None
                        ),
                        db_path=self.server_db_path,
                    )
                    status_out = 201

                elif path == "/api/grs":
                    payload_out = record_goods_receipt(
                        gr_number=str(data["gr_number"]),
                        po_number=str(data["po_number"]),
                        received_qty=int(data["received_qty"]),
                        received_at=data.get("received_at"),
                        db_path=self.server_db_path,
                    )
                    status_out = 201

                elif path == "/api/gr-lines":
                    payload_out = add_gr_line_item(
                        gr_number=str(data["gr_number"]),
                        line_no=int(data["line_no"]),
                        item_code=str(data["item_code"]),
                        received_qty=int(data["received_qty"]),
                        db_path=self.server_db_path,
                    )
                    status_out = 201

                elif path == "/api/credit-memos":
                    payload_out = record_credit_memo(
                        memo_number=str(data["memo_number"]),
                        po_number=str(data["po_number"]),
                        returned_qty=int(data["returned_qty"]),
                        invoice_number=data.get("invoice_number"),
                        item_code=data.get("item_code"),
                        line_no=(
                            int(data["line_no"])
                            if data.get("line_no") is not None
                            else None
                        ),
                        reason=str(data.get("reason", "")),
                        db_path=self.server_db_path,
                    )
                    status_out = 201

                elif path == "/api/invoices":
                    payload_out = record_vendor_invoice(
                        invoice_number=str(data["invoice_number"]),
                        po_number=str(data["po_number"]),
                        vendor_name=str(data["vendor_name"]),
                        billed_qty=int(data["billed_qty"]),
                        billed_unit_price=float(data["billed_unit_price"]),
                        invoice_date=data.get("invoice_date"),
                        db_path=self.server_db_path,
                    )
                    status_out = 201

                elif path == "/api/invoice-lines":
                    payload_out = add_invoice_line_item(
                        invoice_number=str(data["invoice_number"]),
                        line_no=int(data["line_no"]),
                        item_code=str(data["item_code"]),
                        billed_qty=int(data["billed_qty"]),
                        billed_unit_price=float(data["billed_unit_price"]),
                        db_path=self.server_db_path,
                    )
                    status_out = 201

                elif path == "/api/evaluate-lines":
                    inv_num = str(data.get("invoice_number", "")).strip()
                    tol = float(data.get("price_tolerance_pct", 0.0))
                    payload_out = evaluate_invoice_lines(
                        invoice_number=inv_num,
                        price_tolerance_pct=tol,
                        db_path=self.server_db_path,
                    )
                    status_out = 200

                elif path == "/api/tolerance-rules":
                    payload_out = add_tolerance_rule(
                        rule_name=str(data["rule_name"]),
                        tolerance_pct=float(data["tolerance_pct"]),
                        item_code=data.get("item_code"),
                        currency=data.get("currency"),
                        min_invoice_amount=float(data.get("min_invoice_amount", 0.0)),
                        max_invoice_amount=(
                            float(data["max_invoice_amount"])
                            if data.get("max_invoice_amount") not in (None, "")
                            else None
                        ),
                        priority=int(data.get("priority", 100)),
                        db_path=self.server_db_path,
                    )
                    status_out = 201

                elif path == "/api/approvals":
                    if "approval_id" in data:
                        payload_out = decide_approval(
                            approval_id=int(data["approval_id"]),
                            decision=str(data["decision"]),
                            decided_by=str(data.get("decided_by", "approver")),
                            decision_notes=str(data.get("decision_notes", "")),
                            db_path=self.server_db_path,
                        )
                        status_out = 200
                    else:
                        payload_out = request_approval(
                            invoice_number=str(data["invoice_number"]),
                            reason=str(data["reason"]),
                            db_path=self.server_db_path,
                        )
                        status_out = 201

                elif path == "/api/override":
                    payload_out = override_audit_status(
                        invoice_number=str(data["invoice_number"]),
                        new_status=str(data["new_status"]),
                        override_reason=str(data["override_reason"]),
                        actor=str(data.get("actor", "auditor")),
                        db_path=self.server_db_path,
                    )
                    status_out = 200

                elif path == "/api/webhook":
                    if data.get("retry") is True and "delivery_id" in data:
                        payload_out = retry_webhook_event(
                            delivery_id=int(data["delivery_id"]),
                            webhook_url=data.get("webhook_url"),
                            signing_secret=data.get("signing_secret"),
                            db_path=self.server_db_path,
                        )
                        status_out = 200
                    else:
                        payload_out = dispatch_webhook_event(
                            invoice_number=str(data["invoice_number"]),
                            event_type=str(data.get("event_type", "invoice.approved")),
                            webhook_url=data.get("webhook_url"),
                            signing_secret=data.get("signing_secret"),
                            max_retries=int(data.get("max_retries", 3)),
                            db_path=self.server_db_path,
                        )
                        status_out = 200

                elif path == "/api/import.csv":
                    record_type = str(data.get("record_type", "")).strip()
                    csv_content = str(data.get("csv_content", ""))
                    payload_out = import_records_csv(
                        record_type=record_type,
                        csv_content=csv_content,
                        db_path=self.server_db_path,
                    )
                    status_out = 200

                elif path == "/api/demo":
                    tol = float(data.get("price_tolerance_pct", 1.0))
                    mode = str(data.get("mode", "standard")).strip().lower()
                    payload_out = seed_demo_data(
                        db_path=self.server_db_path, price_tolerance_pct=tol, mode=mode
                    )
                    status_out = 200

                elif path == "/api/match":
                    tol = float(data.get("price_tolerance_pct", 0.0))
                    period_prefix = (
                        str(data["period_prefix"]).strip()
                        if data.get("period_prefix")
                        else None
                    )
                    threshold = (
                        float(data["auto_approval_risk_threshold"])
                        if data.get("auto_approval_risk_threshold") is not None
                        else None
                    )
                    if bool(data.get("all", False)):
                        results = match_all_invoices(
                            price_tolerance_pct=tol,
                            signing_secret=data.get("signing_secret"),
                            auto_approval_risk_threshold=threshold,
                            period_prefix=period_prefix,
                            db_path=self.server_db_path,
                        )
                        payload_out = {"count": len(results), "results": results}
                        status_out = 200
                    else:
                        invoice_number = str(data.get("invoice_number", "")).strip()
                        if not invoice_number:
                            raise ValueError("invoice_number is required when 'all' is not true.")
                        payload_out = run_three_way_match(
                            invoice_number=invoice_number,
                            price_tolerance_pct=tol,
                            signing_secret=data.get("signing_secret"),
                            auto_approval_risk_threshold=threshold,
                            db_path=self.server_db_path,
                        )
                        status_out = 200

                else:
                    self._send_json({"error": "Not found"}, 404)
                    return

                if idem_key:
                    _save_idempotent_response(
                        self.server_db_path, idem_key, "POST", path, status_out, payload_out
                    )
                self._send_json(payload_out, status_out)

            except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
                self._send_json({"error": str(exc)}, 400)
            except Exception as exc:
                self._send_json({"error": f"Internal error: {exc}"}, 500)

    return ProcureMatchHandler


def create_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    db_path: Path = DEFAULT_DB_PATH,
    api_key: Optional[str] = None,
) -> ReusableThreadingHTTPServer:
    handler_cls = create_handler(db_path, api_key=api_key)
    return ReusableThreadingHTTPServer((host, port), handler_cls)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="procure-match JSON REST API & Visual Dashboard"
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, help="Bind port (default: 8000)")
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH), help="SQLite DB path")
    parser.add_argument("--api-key", default=None, help="Optional X-API-Key for POST endpoints")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    server = create_server(
        host=args.host, port=args.port, db_path=Path(args.db), api_key=args.api_key
    )
    print(f"procure-match dashboard & API running at http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down procure-match server...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
