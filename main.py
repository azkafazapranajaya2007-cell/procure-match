import argparse
from pathlib import Path
from typing import Dict, List, Optional

from db import DEFAULT_DB_PATH, init_db
from matching_engine import (
    VALID_STATUSES,
    add_invoice_line_item,
    add_po_line_item,
    create_purchase_order,
    decide_approval,
    evaluate_invoice_lines,
    export_audit_trail_csv,
    export_vendor_risk_report_csv,
    get_audit_history,
    get_vendor_risk_scores,
    list_approval_requests,
    list_audit_results,
    match_all_invoices,
    override_audit_status,
    record_credit_memo,
    record_goods_receipt,
    record_vendor_invoice,
    request_approval,
    run_three_way_match,
)


MESSAGES: Dict[str, Dict[str, str]] = {
    "ID": {
        "title": "=== PROCURE-MATCH CLI (3-Way Matching Engine) ===",
        "lang_active": "Bahasa aktif: Indonesia (ID)",
        "menu_1": "1. Buat Purchase Order (PO)",
        "menu_2": "2. Catat Goods Receipt (GR)",
        "menu_3": "3. Catat Vendor Invoice",
        "menu_4": "4. Jalankan 3-Way Match (1 Invoice)",
        "menu_5": "5. Jalankan 3-Way Match (Semua Invoice)",
        "menu_6": "6. Lihat Hasil Audit",
        "menu_7": "7. Ganti Bahasa (ID / EN)",
        "menu_8": "8. Catat Credit Memo / Retur",
        "menu_9": "9. Override Status Audit & Lihat Riwayat/Risiko",
        "menu_10": "10. Multi-Line, Approval Workflow & Ekspor Laporan",
        "menu_0": "0. Keluar",
        "choose": "Pilih menu: ",
        "invalid_choice": "Pilihan menu tidak valid.",
        "bye": "Sampai jumpa, Az! Selesai.",
        "po_num": "Nomor PO: ",
        "vendor": "Nama Vendor: ",
        "item": "Kode Item: ",
        "qty": "Jumlah (Qty): ",
        "price": "Harga Satuan: ",
        "currency": "Mata Uang [IDR]: ",
        "po_created": "PO berhasil dibuat: {po_number}",
        "gr_num": "Nomor GR: ",
        "gr_qty": "Jumlah Diterima (Qty): ",
        "gr_saved": "GR berhasil dicatat: {gr_number} (PO: {po_number})",
        "inv_num": "Nomor Invoice: ",
        "inv_qty": "Jumlah Ditagih (Qty): ",
        "inv_price": "Harga Satuan di Invoice: ",
        "inv_saved": "Invoice berhasil dicatat: {invoice_number} (PO: {po_number})",
        "match_done": "Hasil Match [{invoice_number}] -> {status} | Varians: {price_variance_pct:+.2f}% | Risiko: {risk_score:.0f} | {reason}",
        "batch_done": "Selesai memproses {count} invoice.",
        "no_audit": "Belum ada data hasil audit.",
        "filter_status": "Filter status (kosongkan untuk semua, mis. APPROVED / HOLD_QTY_MISMATCH / HOLD_PRICE_VARIANCE / REJECTED_OVERBILLED): ",
        "memo_num": "Nomor Credit Memo: ",
        "ret_qty": "Jumlah Retur (Qty): ",
        "memo_reason": "Alasan Retur: ",
        "memo_saved": "Credit Memo tersimpan: {memo_number} (-{returned_qty} qty)",
        "sub_action": "Aksi (1=Override Status, 2=Riwayat Audit, 3=Skor Risiko Vendor): ",
        "new_status": "Status Baru (APPROVED / HOLD_QTY_MISMATCH / HOLD_PRICE_VARIANCE / REJECTED_OVERBILLED): ",
        "override_reason": "Alasan Override: ",
        "override_done": "Status {invoice_number} diubah menjadi {status}",
        "m10_action": "Aksi (1=Tambah PO Line, 2=Tambah INV Line & Evaluasi, 3=Request/Decide Approval, 4=Export Risk & History CSV): ",
        "err_prefix": "Error: {msg}",
        "lang_switched": "Bahasa diubah menjadi: {lang}",
    },
    "EN": {
        "title": "=== PROCURE-MATCH CLI (3-Way Matching Engine) ===",
        "lang_active": "Active language: English (EN)",
        "menu_1": "1. Create Purchase Order (PO)",
        "menu_2": "2. Record Goods Receipt (GR)",
        "menu_3": "3. Record Vendor Invoice",
        "menu_4": "4. Run 3-Way Match (Single Invoice)",
        "menu_5": "5. Run 3-Way Match (All Invoices)",
        "menu_6": "6. View Audit Results",
        "menu_7": "7. Switch Language (ID / EN)",
        "menu_8": "8. Record Credit Memo / Return",
        "menu_9": "9. Override Audit Status & View History/Risk",
        "menu_10": "10. Multi-Line, Approval Workflow & Report Export",
        "menu_0": "0. Exit",
        "choose": "Select option: ",
        "invalid_choice": "Invalid menu option.",
        "bye": "See you, Az! Exiting.",
        "po_num": "PO Number: ",
        "vendor": "Vendor Name: ",
        "item": "Item Code: ",
        "qty": "Quantity (Qty): ",
        "price": "Unit Price: ",
        "currency": "Currency [IDR]: ",
        "po_created": "PO created: {po_number}",
        "gr_num": "GR Number: ",
        "gr_qty": "Received Qty: ",
        "gr_saved": "GR recorded: {gr_number} (PO: {po_number})",
        "inv_num": "Invoice Number: ",
        "inv_qty": "Billed Qty: ",
        "inv_price": "Billed Unit Price: ",
        "inv_saved": "Invoice recorded: {invoice_number} (PO: {po_number})",
        "match_done": "Match Result [{invoice_number}] -> {status} | Variance: {price_variance_pct:+.2f}% | Risk: {risk_score:.0f} | {reason}",
        "batch_done": "Processed {count} invoice(s).",
        "no_audit": "No audit records found.",
        "filter_status": "Filter status (leave blank for all, e.g. APPROVED / HOLD_QTY_MISMATCH / HOLD_PRICE_VARIANCE / REJECTED_OVERBILLED): ",
        "memo_num": "Credit Memo Number: ",
        "ret_qty": "Returned Qty: ",
        "memo_reason": "Return Reason: ",
        "memo_saved": "Credit Memo saved: {memo_number} (-{returned_qty} qty)",
        "sub_action": "Action (1=Override Status, 2=Audit History, 3=Vendor Risk): ",
        "new_status": "New Status (APPROVED / HOLD_QTY_MISMATCH / HOLD_PRICE_VARIANCE / REJECTED_OVERBILLED): ",
        "override_reason": "Override Reason: ",
        "override_done": "Updated {invoice_number} status to {status}",
        "m10_action": "Action (1=Add PO Line, 2=Add INV Line & Evaluate, 3=Request/Decide Approval, 4=Export Risk & History CSV): ",
        "err_prefix": "Error: {msg}",
        "lang_switched": "Language switched to: {lang}",
    },
}


def _t(lang: str, key: str) -> str:
    return MESSAGES.get(lang, MESSAGES["ID"])[key]


def _prompt_int(label: str) -> int:
    raw = input(label).strip()
    return int(raw)


def _prompt_float(label: str) -> float:
    raw = input(label).strip()
    return float(raw)


def _print_audit_rows(rows: List[Dict[str, object]]) -> None:
    print("-" * 88)
    for row in rows:
        print(
            f"#{row['id']} | INV: {row['invoice_number']} | PO: {row['po_number']} | "
            f"Vendor: {row['vendor_name']} | Status: {row['status']} | "
            f"Qty(PO/GR/INV): {row['ordered_qty']}/{row['received_qty']}/{row['billed_qty']} | "
            f"Var: {float(row['price_variance_pct']):+.2f}% | Risk: {float(row.get('risk_score') or 0.0):.0f}"
        )
        print(f"    Reason: {row['reason']}")
    print("-" * 88)


def run_cli(
    lang: str = "ID",
    db_path: Path = DEFAULT_DB_PATH,
    price_tolerance_pct: float = 0.0,
) -> None:
    current_lang = lang.upper() if lang.upper() in MESSAGES else "ID"
    init_db(db_path)

    while True:
        print()
        print(_t(current_lang, "title"))
        print(_t(current_lang, "lang_active"))
        print(_t(current_lang, "menu_1"))
        print(_t(current_lang, "menu_2"))
        print(_t(current_lang, "menu_3"))
        print(_t(current_lang, "menu_4"))
        print(_t(current_lang, "menu_5"))
        print(_t(current_lang, "menu_6"))
        print(_t(current_lang, "menu_7"))
        print(_t(current_lang, "menu_8"))
        print(_t(current_lang, "menu_9"))
        print(_t(current_lang, "menu_10"))
        print(_t(current_lang, "menu_0"))

        choice = input(_t(current_lang, "choose")).strip()

        try:
            if choice == "1":
                po_number = input(_t(current_lang, "po_num")).strip()
                vendor_name = input(_t(current_lang, "vendor")).strip()
                item_code = input(_t(current_lang, "item")).strip()
                ordered_qty = _prompt_int(_t(current_lang, "qty"))
                unit_price = _prompt_float(_t(current_lang, "price"))
                currency = input(_t(current_lang, "currency")).strip() or "IDR"
                created = create_purchase_order(
                    po_number=po_number,
                    vendor_name=vendor_name,
                    item_code=item_code,
                    ordered_qty=ordered_qty,
                    unit_price=unit_price,
                    currency=currency,
                    db_path=db_path,
                )
                print(_t(current_lang, "po_created").format(**created))

            elif choice == "2":
                gr_number = input(_t(current_lang, "gr_num")).strip()
                po_number = input(_t(current_lang, "po_num")).strip()
                received_qty = _prompt_int(_t(current_lang, "gr_qty"))
                recorded = record_goods_receipt(
                    gr_number=gr_number,
                    po_number=po_number,
                    received_qty=received_qty,
                    db_path=db_path,
                )
                print(_t(current_lang, "gr_saved").format(**recorded))

            elif choice == "3":
                invoice_number = input(_t(current_lang, "inv_num")).strip()
                po_number = input(_t(current_lang, "po_num")).strip()
                vendor_name = input(_t(current_lang, "vendor")).strip()
                billed_qty = _prompt_int(_t(current_lang, "inv_qty"))
                billed_unit_price = _prompt_float(_t(current_lang, "inv_price"))
                saved = record_vendor_invoice(
                    invoice_number=invoice_number,
                    po_number=po_number,
                    vendor_name=vendor_name,
                    billed_qty=billed_qty,
                    billed_unit_price=billed_unit_price,
                    db_path=db_path,
                )
                print(_t(current_lang, "inv_saved").format(**saved))

            elif choice == "4":
                invoice_number = input(_t(current_lang, "inv_num")).strip()
                result = run_three_way_match(
                    invoice_number=invoice_number,
                    price_tolerance_pct=price_tolerance_pct,
                    db_path=db_path,
                )
                print(_t(current_lang, "match_done").format(**result))

            elif choice == "5":
                results = match_all_invoices(
                    price_tolerance_pct=price_tolerance_pct,
                    db_path=db_path,
                )
                for res in results:
                    print(_t(current_lang, "match_done").format(**res))
                print(_t(current_lang, "batch_done").format(count=len(results)))

            elif choice == "6":
                status_input = input(_t(current_lang, "filter_status")).strip().upper()
                status_filter: Optional[str] = status_input if status_input else None
                if status_filter and status_filter not in VALID_STATUSES:
                    raise ValueError(f"Unknown status '{status_filter}'.")
                rows = list_audit_results(status=status_filter, db_path=db_path)
                if not rows:
                    print(_t(current_lang, "no_audit"))
                else:
                    _print_audit_rows(rows)

            elif choice == "7":
                current_lang = "EN" if current_lang == "ID" else "ID"
                print(_t(current_lang, "lang_switched").format(lang=current_lang))

            elif choice == "8":
                memo_number = input(_t(current_lang, "memo_num")).strip()
                po_number = input(_t(current_lang, "po_num")).strip()
                returned_qty = _prompt_int(_t(current_lang, "ret_qty"))
                reason = input(_t(current_lang, "memo_reason")).strip()
                saved_memo = record_credit_memo(
                    memo_number=memo_number,
                    po_number=po_number,
                    returned_qty=returned_qty,
                    reason=reason,
                    db_path=db_path,
                )
                print(_t(current_lang, "memo_saved").format(**saved_memo))

            elif choice == "9":
                sub = input(_t(current_lang, "sub_action")).strip()
                if sub == "1":
                    inv_num = input(_t(current_lang, "inv_num")).strip()
                    new_st = input(_t(current_lang, "new_status")).strip().upper()
                    ov_reason = input(_t(current_lang, "override_reason")).strip()
                    updated = override_audit_status(
                        invoice_number=inv_num,
                        new_status=new_st,
                        override_reason=ov_reason,
                        db_path=db_path,
                    )
                    print(_t(current_lang, "override_done").format(**updated))
                elif sub == "2":
                    inv_filter = input(_t(current_lang, "inv_num")).strip() or None
                    for h in get_audit_history(invoice_number=inv_filter, db_path=db_path):
                        print(
                            f"[{h['changed_at']}] {h['invoice_number']} | "
                            f"{h['previous_status']} -> {h['new_status']} ({h['actor']}): {h['reason']}"
                        )
                elif sub == "3":
                    for rk in get_vendor_risk_scores(db_path=db_path):
                        print(
                            f"{rk['vendor_name']} | Avg Risk: {rk['avg_risk_score']:.2f} "
                            f"({rk['risk_tier']}) | Approved: {rk['approved_count']}/{rk['total_invoices']}"
                        )
                else:
                    print(_t(current_lang, "invalid_choice"))

            elif choice == "10":
                sub = input(_t(current_lang, "m10_action")).strip()
                if sub == "1":
                    po_num = input(_t(current_lang, "po_num")).strip()
                    line_no = _prompt_int("Line No: ")
                    item_code = input(_t(current_lang, "item")).strip()
                    ordered_qty = _prompt_int(_t(current_lang, "qty"))
                    unit_price = _prompt_float(_t(current_lang, "price"))
                    line = add_po_line_item(po_num, line_no, item_code, ordered_qty, unit_price, db_path=db_path)
                    print(f"PO line saved: {line['po_number']} line #{line['line_no']}")
                elif sub == "2":
                    inv_num = input(_t(current_lang, "inv_num")).strip()
                    line_no = _prompt_int("Line No: ")
                    item_code = input(_t(current_lang, "item")).strip()
                    billed_qty = _prompt_int(_t(current_lang, "inv_qty"))
                    billed_price = _prompt_float(_t(current_lang, "inv_price"))
                    add_invoice_line_item(inv_num, line_no, item_code, billed_qty, billed_price, db_path=db_path)
                    ev = evaluate_invoice_lines(inv_num, price_tolerance_pct=price_tolerance_pct, db_path=db_path)
                    print(f"Lines evaluated [{inv_num}] -> {ev['overall_status']} | Gross Base: {ev['gross_amount_base']}")
                elif sub == "3":
                    mode = input("Sub (req / decide / list): ").strip().lower()
                    if mode == "req":
                        inv_num = input(_t(current_lang, "inv_num")).strip()
                        rsn = input("Reason: ").strip()
                        req = request_approval(inv_num, rsn, db_path=db_path)
                        print(f"Approval requested #{req['id']} ({req['status']})")
                    elif mode == "decide":
                        aid = _prompt_int("Approval ID: ")
                        dec = input("Decision (APPROVED / REJECTED): ").strip().upper()
                        by = input("Decided by [approver]: ").strip() or "approver"
                        notes = input("Notes: ").strip()
                        res_dec = decide_approval(aid, dec, decided_by=by, decision_notes=notes, db_path=db_path)
                        print(f"Approval #{res_dec['id']} -> {res_dec['status']}")
                    else:
                        for item in list_approval_requests(db_path=db_path):
                            print(f"#{item['id']} | {item['invoice_number']} | Risk: {item['risk_score']} | {item['status']}")
                elif sub == "4":
                    r_path = export_vendor_risk_report_csv(Path("reports/vendor_risks.csv"), db_path=db_path)
                    h_path = export_audit_trail_csv(Path("reports/audit_history.csv"), db_path=db_path)
                    print(f"Exported: {r_path} & {h_path}")
                else:
                    print(_t(current_lang, "invalid_choice"))

            elif choice == "0":
                print(_t(current_lang, "bye"))
                break

            else:
                print(_t(current_lang, "invalid_choice"))

        except Exception as exc:
            print(_t(current_lang, "err_prefix").format(msg=exc))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="procure-match CLI — 3-Way Invoice & PO Reconciliation Engine"
    )
    parser.add_argument(
        "--lang",
        choices=["ID", "EN", "id", "en"],
        default="ID",
        help="Initial UI language (default: ID)",
    )
    parser.add_argument(
        "--db",
        default=str(DEFAULT_DB_PATH),
        help="Path to SQLite database file",
    )
    parser.add_argument(
        "--tolerance",
        type=float,
        default=0.0,
        help="Allowed unit price variance percentage (default: 0.0)",
    )
    return parser


def main() -> None:
    args = build_parser().parse_args()
    run_cli(
        lang=args.lang.upper(),
        db_path=Path(args.db),
        price_tolerance_pct=args.tolerance,
    )


if __name__ == "__main__":
    main()
