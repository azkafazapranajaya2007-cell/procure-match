import argparse
import csv
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlparse

from db import DEFAULT_DB_PATH, init_db
from matching_engine import (
    VALID_STATUSES,
    add_invoice_line_item,
    add_po_line_item,
    create_purchase_order,
    decide_approval,
    dispatch_webhook_event,
    evaluate_invoice_lines,
    export_audit_trail_csv,
    export_discrepancies_csv,
    export_vendor_risk_report_csv,
    find_duplicate_invoices,
    get_audit_history,
    get_vendor_risk_scores,
    get_vendor_summary,
    import_records_csv,
    list_approval_requests,
    list_audit_results,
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


def seed_demo_data(db_path: Path, price_tolerance_pct: float = 1.0) -> Dict[str, Any]:
    """Seed sample PO, GR, Invoice, and Duplicate records for quick testing."""
    init_db(db_path)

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
    return {"seeded": True, "matched_count": len(matched)}


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>procure-match</title>
  <style>
    :root {
      --bg-main: #111315;
      --bg-card: #191c20;
      --pointer: #e5a93c;
      --pointer-ink: #111315;
      --pointer-glow: rgba(229, 169, 60, 0.16);
      --err-accent: #e06c75;
      --err-glow: rgba(224, 108, 117, 0.14);
      --text: #eceef1;
      --muted: #98a0a8;
      --line: #292e35;
      --control-h: 36px;
    }

    * {
      box-sizing: border-box;
      margin: 0;
      padding: 0;
    }

    body {
      font-family: ui-sans-serif, system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
      background: var(--bg-main);
      color: var(--text);
      padding: 22px;
      font-size: 14px;
      line-height: 1.45;
    }

    .container {
      max-width: 1240px;
      margin: 0 auto;
      display: flex;
      flex-direction: column;
      gap: 14px;
    }

    .topbar {
      background: var(--bg-card);
      border: 1px solid var(--line);
      border-radius: 10px;
      padding: 16px 20px;
      display: flex;
      flex-direction: column;
      gap: 14px;
    }

    .topbar-top {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
    }

    .brand-row {
      display: flex;
      align-items: center;
      gap: 10px;
    }

    .brand-mark {
      width: 10px;
      height: 10px;
      border-radius: 2px;
      background: var(--pointer);
      box-shadow: 0 0 12px var(--pointer);
    }

    .topbar h1 {
      font-size: 18px;
      font-weight: 700;
      letter-spacing: -0.015em;
    }

    .chain-pill {
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 11px;
      color: var(--pointer);
      background: var(--pointer-glow);
      border: 1px solid rgba(229, 169, 60, 0.35);
      padding: 2px 8px;
      border-radius: 999px;
    }

    .host-tag {
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 11.5px;
      color: var(--muted);
      background: var(--bg-main);
      border: 1px solid var(--line);
      padding: 3px 9px;
      border-radius: 6px;
    }

    .topbar-sub {
      color: var(--muted);
      font-size: 12.5px;
      margin-top: 2px;
    }

    .cmd-bar {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
      padding-top: 12px;
      border-top: 1px solid var(--line);
    }

    .cmd-group {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
    }

    .tol-group {
      height: var(--control-h);
      display: inline-flex;
      align-items: center;
      background: var(--bg-main);
      border: 1px solid var(--line);
      border-radius: 7px;
      padding: 0 10px;
      gap: 8px;
      font-size: 12px;
      color: var(--muted);
    }

    .tol-group input {
      width: 60px;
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

    input, select, button {
      font-family: inherit;
      font-size: 13px;
      border-radius: 7px;
    }

    input, select {
      height: var(--control-h);
      background: var(--bg-main);
      color: var(--text);
      border: 1px solid var(--line);
      padding: 0 11px;
      transition: border-color 0.15s ease, box-shadow 0.15s ease;
    }

    input:focus, select:focus {
      outline: none;
      border-color: var(--pointer);
      box-shadow: 0 0 0 2px var(--pointer-glow);
    }

    button {
      height: var(--control-h);
      padding: 0 12px;
      background: var(--bg-main);
      color: var(--text);
      border: 1px solid var(--line);
      font-weight: 500;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 6px;
      white-space: nowrap;
      transition: border-color 0.15s ease, background-color 0.15s ease, transform 0.08s ease;
    }

    button:hover {
      border-color: var(--pointer);
    }

    button:active {
      transform: translateY(1px);
    }

    button.primary {
      background: var(--pointer);
      color: var(--pointer-ink);
      border-color: var(--pointer);
      font-weight: 700;
    }

    button.primary:hover {
      filter: brightness(1.05);
    }

    button.mini-btn {
      height: 26px;
      padding: 0 8px;
      font-size: 11.5px;
      border-radius: 5px;
    }

    a {
      text-decoration: none;
    }

    .banner {
      display: none;
      background: var(--bg-card);
      border: 1px solid var(--line);
      border-left: 3px solid var(--pointer);
      border-radius: 8px;
      padding: 10px 14px;
      font-size: 13px;
      color: var(--text);
    }

    .banner.error {
      border-left-color: var(--err-accent);
      background: var(--err-glow);
    }

    .kpi-grid {
      display: grid;
      grid-template-columns: repeat(5, minmax(0, 1fr));
      gap: 12px;
    }

    @media (max-width: 960px) {
      .kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    }

    .kpi-card {
      background: var(--bg-card);
      border: 1px solid var(--line);
      border-radius: 10px;
      padding: 14px 16px;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
      min-height: 84px;
    }

    .kpi-top {
      display: flex;
      justify-content: space-between;
      align-items: center;
      color: var(--muted);
      font-size: 12px;
    }

    .kpi-num {
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 22px;
      font-weight: 700;
      margin-top: 6px;
      color: var(--text);
    }

    .kpi-num.accent {
      color: var(--pointer);
    }

    .entry-row {
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 12px;
      align-items: stretch;
    }

    @media (max-width: 960px) {
      .entry-row { grid-template-columns: 1fr; }
    }

    .form-card {
      background: var(--bg-card);
      border: 1px solid var(--line);
      border-radius: 10px;
      padding: 16px;
      display: flex;
      flex-direction: column;
      gap: 10px;
    }

    .form-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      padding-bottom: 8px;
      border-bottom: 1px solid var(--line);
    }

    .form-header h2 {
      font-size: 14px;
      font-weight: 650;
    }

    .step-code {
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 11px;
      color: var(--pointer);
    }

    .fields {
      display: flex;
      flex-direction: column;
      gap: 8px;
    }

    .form-card button[type="submit"] {
      margin-top: auto;
      width: 100%;
    }

    .panel {
      background: var(--bg-card);
      border: 1px solid var(--line);
      border-radius: 10px;
      padding: 16px;
    }

    .panel-head {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
      margin-bottom: 12px;
    }

    .panel-head h2 {
      font-size: 14.5px;
      font-weight: 650;
    }

    .filter-group {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      align-items: center;
    }

    .table-wrap {
      overflow-x: auto;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: var(--bg-main);
    }

    table {
      width: 100%;
      border-collapse: collapse;
      font-size: 13px;
    }

    th, td {
      padding: 9px 11px;
      border-bottom: 1px solid var(--line);
      text-align: left;
      white-space: nowrap;
    }

    th {
      color: var(--muted);
      font-size: 11.5px;
      font-weight: 600;
      background: var(--bg-card);
    }

    tbody tr:last-child td {
      border-bottom: none;
    }

    tbody tr:hover td {
      background: rgba(255, 255, 255, 0.02);
    }

    .mono {
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 12.5px;
    }

    .status-chip {
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 11px;
      font-weight: 600;
      padding: 2px 7px;
      border-radius: 5px;
      border: 1px solid var(--line);
      background: var(--bg-card);
      color: var(--text);
    }

    .status-chip.APPROVED {
      color: var(--pointer);
      border-color: rgba(229, 169, 60, 0.5);
      background: var(--pointer-glow);
    }

    .empty-cell {
      text-align: center !important;
      color: var(--muted);
      padding: 20px 12px !important;
      white-space: normal !important;
    }

    .bottom-grid {
      display: grid;
      grid-template-columns: 1fr 1.35fr;
      gap: 12px;
    }

    @media (max-width: 960px) {
      .bottom-grid { grid-template-columns: 1fr; }
    }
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
          <p class="topbar-sub">3-way procurement reconciliation &amp; discrepancy audit console</p>
        </div>
        <span id="hostBadge" class="host-tag">LOCALHOST</span>
      </div>

      <div class="cmd-bar">
        <div class="cmd-group">
          <label class="tol-group">
            <span>Tol (±%)</span>
            <input id="tolInput" type="number" step="0.1" min="0" value="0.0" />
          </label>
          <button class="primary" onclick="runMatchAll()">Run All Match</button>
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
          <a href="/api/discrepancies.csv" download="discrepancies.csv">
            <button type="button">Export CSV</button>
          </a>
          <a href="/api/reports/risks.csv" download="vendor_risks.csv">
            <button type="button">Risk CSV</button>
          </a>
          <a href="/api/reports/history.csv" download="audit_history.csv">
            <button type="button">History CSV</button>
          </a>
          <button type="button" onclick="loadDemoData()">Load Demo</button>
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
          <input name="gr_number" placeholder="GR Number (e.g. GR-301)" required />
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
        <div class="panel-head"><h2>Duplicate Invoices</h2></div>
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

    async function loadDemoData() {
      try {
        const tol = Number(document.getElementById("tolInput").value || 1.0);
        const res = await api("/api/demo", {
          method: "POST",
          body: JSON.stringify({ price_tolerance_pct: tol })
        });
        showBanner(`Demo data loaded (${res.matched_count} invoice(s) evaluated).`);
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
        const res = await api("/api/match", {
          method: "POST",
          body: JSON.stringify({ all: true, price_tolerance_pct: tol })
        });
        showBanner("Matched " + res.count + " invoice(s) at +/-" + tol + "% tolerance.");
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
        tbody.innerHTML = `<tr><td colspan="11" class="empty-cell">No matching audit records found. Click "Load Demo" or create a PO, GR, and Invoice to run 3-way matching.</td></tr>`;
        return;
      }

      tbody.innerHTML = filtered.map(r => `
        <tr>
          <td class="mono">${r.id}</td>
          <td class="mono">${r.invoice_number}</td>
          <td class="mono">${r.po_number}</td>
          <td>${r.vendor_name}</td>
          <td class="mono">${r.ordered_qty}/${r.received_qty}/${r.billed_qty}</td>
          <td class="mono">${r.po_unit_price}/${r.billed_unit_price}</td>
          <td class="mono">${Number(r.price_variance_pct).toFixed(2)}%</td>
          <td class="mono">${Number(r.risk_score || 0).toFixed(0)}</td>
          <td><span class="status-chip ${r.status}">${r.status}</span></td>
          <td>${r.reason}</td>
          <td><button type="button" class="mini-btn" onclick="rematchSingle('${String(r.invoice_number).replace(/'/g, "\\'")}')">Re-Match</button></td>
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
              <td>${v.vendor_name}</td>
              <td class="mono">${v.total_invoices}</td>
              <td class="mono">${v.approved_count}</td>
              <td class="mono">${Number(v.hold_qty_count) + Number(v.hold_price_count)}</td>
              <td class="mono">${v.rejected_count}</td>
              <td class="mono">${Number(rk.avg_risk_score).toFixed(0)} (${rk.risk_tier})</td>
              <td class="mono">${Number(v.total_billed_amount).toLocaleString()}</td>
            </tr>
          `;
        }).join("");
      }
    }

    async function loadDupes() {
      const dupes = await api("/api/duplicates");
      document.getElementById("kpiDupes").textContent = dupes.length;
      const tbody = document.getElementById("dupeBody");
      if (!dupes.length) {
        tbody.innerHTML = `<tr><td colspan="6" class="empty-cell">No duplicate invoice patterns detected.</td></tr>`;
      } else {
        tbody.innerHTML = dupes.map(d => `
          <tr>
            <td class="mono">${d.po_number}</td>
            <td>${d.vendor_name}</td>
            <td class="mono">${d.billed_qty}</td>
            <td class="mono">${d.billed_unit_price}</td>
            <td class="mono">${d.duplicate_count}</td>
            <td class="mono">${d.invoice_numbers}</td>
          </tr>
        `).join("");
      }
    }

    async function refreshAll() {
      await Promise.all([loadAudit(), loadVendors(), loadDupes()]);
    }

    refreshAll();
  </script>
</body>
</html>
"""


def create_handler(db_path: Path):
    init_db(db_path)

    class ProcureMatchHandler(BaseHTTPRequestHandler):
        server_db_path = db_path

        def log_message(self, format: str, *args: Any) -> None:
            return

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
            parsed = urlparse(self.path)
            path = parsed.path

            try:
                data = self._read_json_body()

                if path == "/api/pos":
                    created = create_purchase_order(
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
                    self._send_json(created, 201)
                    return

                if path == "/api/po-lines":
                    line = add_po_line_item(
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
                    self._send_json(line, 201)
                    return

                if path == "/api/grs":
                    recorded = record_goods_receipt(
                        gr_number=str(data["gr_number"]),
                        po_number=str(data["po_number"]),
                        received_qty=int(data["received_qty"]),
                        received_at=data.get("received_at"),
                        db_path=self.server_db_path,
                    )
                    self._send_json(recorded, 201)
                    return

                if path == "/api/credit-memos":
                    memo = record_credit_memo(
                        memo_number=str(data["memo_number"]),
                        po_number=str(data["po_number"]),
                        returned_qty=int(data["returned_qty"]),
                        invoice_number=data.get("invoice_number"),
                        reason=str(data.get("reason", "")),
                        db_path=self.server_db_path,
                    )
                    self._send_json(memo, 201)
                    return

                if path == "/api/invoices":
                    saved = record_vendor_invoice(
                        invoice_number=str(data["invoice_number"]),
                        po_number=str(data["po_number"]),
                        vendor_name=str(data["vendor_name"]),
                        billed_qty=int(data["billed_qty"]),
                        billed_unit_price=float(data["billed_unit_price"]),
                        invoice_date=data.get("invoice_date"),
                        db_path=self.server_db_path,
                    )
                    self._send_json(saved, 201)
                    return

                if path == "/api/invoice-lines":
                    line = add_invoice_line_item(
                        invoice_number=str(data["invoice_number"]),
                        line_no=int(data["line_no"]),
                        item_code=str(data["item_code"]),
                        billed_qty=int(data["billed_qty"]),
                        billed_unit_price=float(data["billed_unit_price"]),
                        db_path=self.server_db_path,
                    )
                    self._send_json(line, 201)
                    return

                if path == "/api/evaluate-lines":
                    inv_num = str(data.get("invoice_number", "")).strip()
                    tol = float(data.get("price_tolerance_pct", 0.0))
                    res = evaluate_invoice_lines(
                        invoice_number=inv_num,
                        price_tolerance_pct=tol,
                        db_path=self.server_db_path,
                    )
                    self._send_json(res, 200)
                    return

                if path == "/api/approvals":
                    if "approval_id" in data:
                        decided = decide_approval(
                            approval_id=int(data["approval_id"]),
                            decision=str(data["decision"]),
                            decided_by=str(data.get("decided_by", "approver")),
                            decision_notes=str(data.get("decision_notes", "")),
                            db_path=self.server_db_path,
                        )
                        self._send_json(decided, 200)
                        return

                    created_req = request_approval(
                        invoice_number=str(data["invoice_number"]),
                        reason=str(data["reason"]),
                        db_path=self.server_db_path,
                    )
                    self._send_json(created_req, 201)
                    return

                if path == "/api/override":
                    updated = override_audit_status(
                        invoice_number=str(data["invoice_number"]),
                        new_status=str(data["new_status"]),
                        override_reason=str(data["override_reason"]),
                        actor=str(data.get("actor", "auditor")),
                        db_path=self.server_db_path,
                    )
                    self._send_json(updated, 200)
                    return

                if path == "/api/webhook":
                    if data.get("retry") is True and "delivery_id" in data:
                        retried = retry_webhook_event(
                            delivery_id=int(data["delivery_id"]),
                            webhook_url=data.get("webhook_url"),
                            db_path=self.server_db_path,
                        )
                        self._send_json(retried, 200)
                        return

                    wh = dispatch_webhook_event(
                        invoice_number=str(data["invoice_number"]),
                        event_type=str(data.get("event_type", "invoice.approved")),
                        webhook_url=data.get("webhook_url"),
                        max_retries=int(data.get("max_retries", 3)),
                        db_path=self.server_db_path,
                    )
                    self._send_json(wh, 200)
                    return

                if path == "/api/import.csv":
                    record_type = str(data.get("record_type", "")).strip()
                    csv_content = str(data.get("csv_content", ""))
                    summary = import_records_csv(
                        record_type=record_type,
                        csv_content=csv_content,
                        db_path=self.server_db_path,
                    )
                    self._send_json(summary, 200)
                    return

                if path == "/api/demo":
                    tol = float(data.get("price_tolerance_pct", 1.0))
                    summary = seed_demo_data(db_path=self.server_db_path, price_tolerance_pct=tol)
                    self._send_json(summary, 200)
                    return

                if path == "/api/match":
                    tol = float(data.get("price_tolerance_pct", 0.0))
                    threshold = (
                        float(data["auto_approval_risk_threshold"])
                        if data.get("auto_approval_risk_threshold") is not None
                        else None
                    )
                    if bool(data.get("all", False)):
                        results = match_all_invoices(
                            price_tolerance_pct=tol,
                            auto_approval_risk_threshold=threshold,
                            db_path=self.server_db_path,
                        )
                        self._send_json({"count": len(results), "results": results}, 200)
                        return

                    invoice_number = str(data.get("invoice_number", "")).strip()
                    if not invoice_number:
                        raise ValueError("invoice_number is required when 'all' is not true.")
                    res = run_three_way_match(
                        invoice_number=invoice_number,
                        price_tolerance_pct=tol,
                        auto_approval_risk_threshold=threshold,
                        db_path=self.server_db_path,
                    )
                    self._send_json(res, 200)
                    return

                self._send_json({"error": "Not found"}, 404)

            except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
                self._send_json({"error": str(exc)}, 400)
            except Exception as exc:
                self._send_json({"error": f"Internal error: {exc}"}, 500)

    return ProcureMatchHandler


def create_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    db_path: Path = DEFAULT_DB_PATH,
) -> ThreadingHTTPServer:
    handler_cls = create_handler(db_path)
    return ThreadingHTTPServer((host, port), handler_cls)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="procure-match JSON REST API & Visual Dashboard"
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, help="Bind port (default: 8000)")
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH), help="SQLite DB path")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    server = create_server(host=args.host, port=args.port, db_path=Path(args.db))
    print(f"procure-match dashboard & API running at http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down procure-match server...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
