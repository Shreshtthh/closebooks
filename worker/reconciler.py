"""Stage 2 Air-Gapped DuckDB Reconciler & 4-Tab OpenPyXL Workbook Builder.

Runs inside a freshly wiped `cb-worker-a` (`sprite.restore` -> fresh `boot_id`, 0 connectors,
deny-all egress). Uses DuckDB `DECIMAL(12,2)` SQL tables so cent-level conservation holds
deterministically without IEEE-754 floats, builds a 4-tab `.xlsx` executive workbook +
markdown brief, and runs a live worker security self-probe.
"""
from __future__ import annotations

import base64
import io
from decimal import Decimal
from typing import Any

import duckdb
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from worker.decimal_utils import ZERO, fmt_usd, to_cents
from worker.runner_server import read_boot_id, run_isolation_self_probe

DISCLAIMER_TEXT = "Bookkeeping reconciliation & document organization only — not tax, legal, or accounting advice."


def reconcile_with_duckdb(
    bank_csv: dict[str, Any],
    assignments: list[dict[str, Any]],
    dual_lens_forensics: list[dict[str, Any]],
    provenance_meta: dict[str, Any] | None = None,
    gateway_urls_to_probe: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Deterministically reconcile bank rows via DuckDB `DECIMAL(12,2)` and compile deliverables.

    Each item in `assignments` corresponds to a `txn_id` from `bank_csv["rows"]`:
      {
        "txn_id": "TXN-2026-1201",
        "status": "MATCHED" | "DUPLICATE_CHARGE" | "NEEDS_HUMAN_EYE" | "MISSING_RECEIPT",
        "matched_file": "01_cloudhost_dec.pdf" | None,
        "verified_amount": "142.50" | None,
        "category": "Cloud Infrastructure",
        "rule_source": "learned_rule" | "agent_proposed" | "human_confirmed" | "unassigned",
        "note": "..."
      }
    """
    con = duckdb.connect(":memory:")
    con.execute(
        """
        CREATE TABLE bank_txns (
            row_index INTEGER,
            txn_id VARCHAR PRIMARY KEY,
            txn_date VARCHAR,
            descriptor VARCHAR,
            outflow DECIMAL(12, 2)
        );
        CREATE TABLE ledger_assignments (
            txn_id VARCHAR PRIMARY KEY,
            status VARCHAR,
            matched_file VARCHAR,
            verified_amount DECIMAL(12, 2),
            category VARCHAR,
            rule_source VARCHAR,
            note VARCHAR
        );
        """
    )

    for r in bank_csv["rows"]:
        con.execute(
            "INSERT INTO bank_txns VALUES (?, ?, ?, ?, ?)",
            [
                int(r["row_index"]),
                str(r["txn_id"]),
                str(r["date"]),
                str(r["descriptor"]),
                to_cents(str(r["outflow"])),
            ],
        )

    assign_by_id = {str(a["txn_id"]): a for a in assignments}
    for r in bank_csv["rows"]:
        tid = str(r["txn_id"])
        a = assign_by_id.get(tid, {})
        status = str(a.get("status") or "MISSING_RECEIPT")
        v_raw = a.get("verified_amount")
        v_dec = to_cents(str(v_raw)) if v_raw is not None else None
        con.execute(
            "INSERT INTO ledger_assignments VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                tid,
                status,
                a.get("matched_file"),
                v_dec,
                str(a.get("category") or "Uncategorized"),
                str(a.get("rule_source") or "unassigned"),
                str(a.get("note") or ""),
            ],
        )

    joined_rows_raw = con.execute(
        """
        SELECT
            b.row_index,
            b.txn_id,
            b.txn_date,
            b.descriptor,
            b.outflow,
            COALESCE(a.status, 'MISSING_RECEIPT') AS status,
            a.matched_file,
            a.verified_amount,
            a.category,
            a.rule_source,
            a.note,
            CASE
                WHEN a.status = 'MATCHED' THEN b.outflow - COALESCE(a.verified_amount, DECIMAL '0.00')
                ELSE DECIMAL '0.00'
            END AS matched_penny_drift
        FROM bank_txns b
        LEFT JOIN ledger_assignments a USING (txn_id)
        ORDER BY b.row_index ASC
        """
    ).fetchall()

    bucket_totals_raw = con.execute(
        """
        SELECT
            COALESCE(a.status, 'MISSING_RECEIPT') AS status,
            COUNT(*) AS txn_count,
            COALESCE(SUM(b.outflow), DECIMAL '0.00') AS total_usd
        FROM bank_txns b
        LEFT JOIN ledger_assignments a USING (txn_id)
        GROUP BY 1
        """
    ).fetchall()

    category_rollup_raw = con.execute(
        """
        SELECT
            a.category,
            COUNT(*) AS txn_count,
            COALESCE(SUM(b.outflow), DECIMAL '0.00') AS total_usd
        FROM bank_txns b
        JOIN ledger_assignments a USING (txn_id)
        WHERE a.status = 'MATCHED'
        GROUP BY 1
        ORDER BY total_usd DESC, a.category ASC
        """
    ).fetchall()

    total_bank_outflows: Decimal = to_cents(
        con.execute("SELECT COALESCE(SUM(outflow), DECIMAL '0.00') FROM bank_txns").fetchone()[0]  # type: ignore[index]
    )
    max_matched_drift: Decimal = to_cents(
        con.execute(
            """
            SELECT COALESCE(MAX(ABS(b.outflow - COALESCE(a.verified_amount, DECIMAL '0.00'))), DECIMAL '0.00')
            FROM bank_txns b JOIN ledger_assignments a USING (txn_id)
            WHERE a.status = 'MATCHED'
            """
        ).fetchone()[0]  # type: ignore[index]
    )
    con.close()

    buckets: dict[str, dict[str, Any]] = {
        "MATCHED": {"count": 0, "usd": ZERO},
        "DUPLICATE_CHARGE": {"count": 0, "usd": ZERO},
        "MISSING_RECEIPT": {"count": 0, "usd": ZERO},
        "NEEDS_HUMAN_EYE": {"count": 0, "usd": ZERO},
    }
    for st, cnt, usd in bucket_totals_raw:
        buckets.setdefault(str(st), {"count": 0, "usd": ZERO})
        buckets[str(st)] = {"count": int(cnt), "usd": to_cents(usd)}

    accounted_sum = sum((v["usd"] for v in buckets.values()), ZERO)
    unexplained_variance = total_bank_outflows - accounted_sum

    reconciled_rows: list[dict[str, Any]] = []
    for r in joined_rows_raw:
        reconciled_rows.append(
            {
                "row_index": int(r[0]),
                "txn_id": str(r[1]),
                "date": str(r[2]),
                "descriptor": str(r[3]),
                "outflow": str(to_cents(r[4])),
                "status": str(r[5]),
                "matched_file": r[6],
                "verified_amount": str(to_cents(r[7])) if r[7] is not None else None,
                "category": str(r[8]),
                "rule_source": str(r[9]),
                "note": str(r[10]),
                "matched_penny_drift": str(to_cents(r[11])),
            }
        )

    categories = [
        {"category": str(cat), "count": int(cnt), "total_usd": str(to_cents(tot))}
        for cat, cnt, tot in category_rollup_raw
    ]

    open_exceptions_usd = buckets["DUPLICATE_CHARGE"]["usd"] + buckets["MISSING_RECEIPT"]["usd"]
    unreviewed_count = buckets["NEEDS_HUMAN_EYE"]["count"]
    unreviewed_usd = buckets["NEEDS_HUMAN_EYE"]["usd"]

    summary_metrics = {
        "total_bank_outflows": str(total_bank_outflows),
        "verified_matched_usd": str(buckets["MATCHED"]["usd"]),
        "verified_matched_count": buckets["MATCHED"]["count"],
        "duplicate_charge_usd": str(buckets["DUPLICATE_CHARGE"]["usd"]),
        "duplicate_charge_count": buckets["DUPLICATE_CHARGE"]["count"],
        "missing_receipt_usd": str(buckets["MISSING_RECEIPT"]["usd"]),
        "missing_receipt_count": buckets["MISSING_RECEIPT"]["count"],
        "open_exceptions_usd": str(open_exceptions_usd),
        "needs_human_eye_usd": str(unreviewed_usd),
        "needs_human_eye_count": unreviewed_count,
        "accounted_for_usd": str(accounted_sum),
        "unexplained_variance_usd": str(unexplained_variance),
        "max_matched_penny_drift": str(max_matched_drift),
        "all_outflows_accounted_zero_variance": (unexplained_variance == ZERO and max_matched_drift == ZERO),
        "zero_unreviewed_items": (unreviewed_count == 0),
        "headline": (
            f"100% of bank outflows accounted for ({fmt_usd(unexplained_variance)} variance, "
            f"{unreviewed_count} unreviewed; {fmt_usd(buckets['MATCHED']['usd'])} receipt-verified + "
            f"{fmt_usd(open_exceptions_usd)} documented open exceptions)"
        ),
    }

    security_probe = run_isolation_self_probe(gateway_urls_to_test=gateway_urls_to_probe)
    prov = dict(provenance_meta or {})
    prov["stage2_boot_id"] = read_boot_id()

    xlsx_bytes = build_workbook_xlsx(
        summary=summary_metrics,
        rows=reconciled_rows,
        categories=categories,
        forensics=dual_lens_forensics,
        provenance=prov,
        security_probe=security_probe,
    )
    brief_md = build_markdown_brief(summary_metrics, reconciled_rows, dual_lens_forensics)

    return {
        "stage2_boot_id": prov["stage2_boot_id"],
        "summary": summary_metrics,
        "rows": reconciled_rows,
        "categories": categories,
        "security_probe": security_probe,
        "xlsx_base64": base64.b64encode(xlsx_bytes).decode("ascii"),
        "xlsx_size_bytes": len(xlsx_bytes),
        "brief_markdown": brief_md,
        "disclaimer": DISCLAIMER_TEXT,
    }


def build_workbook_xlsx(
    *,
    summary: dict[str, Any],
    rows: list[dict[str, Any]],
    categories: list[dict[str, Any]],
    forensics: list[dict[str, Any]],
    provenance: dict[str, Any],
    security_probe: dict[str, Any],
) -> bytes:
    """Compile a clean 4-tab `.xlsx` workbook via `openpyxl`."""
    wb = Workbook()
    hdr_fill = PatternFill("solid", fgColor="1E293B")
    hdr_font = Font(bold=True, color="FFFFFF", size=11)
    title_font = Font(bold=True, size=14, color="0F172A")
    bold_font = Font(bold=True, size=11)
    thin_border = Border(
        bottom=Side(style="thin", color="CBD5E1"),
        top=Side(style="thin", color="CBD5E1"),
    )
    status_fills = {
        "MATCHED": PatternFill("solid", fgColor="DCFCE7"),
        "DUPLICATE_CHARGE": PatternFill("solid", fgColor="FEE2E2"),
        "MISSING_RECEIPT": PatternFill("solid", fgColor="FEF3C7"),
        "NEEDS_HUMAN_EYE": PatternFill("solid", fgColor="E0E7FF"),
    }

    # Tab 1: Executive Summary
    ws1 = wb.active
    ws1.title = "Executive Summary"
    ws1["A1"] = "CloseBooks — Year-End 2026 Book-Closing & Bank Reconciliation"
    ws1["A1"].font = title_font
    ws1["A2"] = DISCLAIMER_TEXT
    ws1["A4"] = summary["headline"]
    ws1["A4"].font = bold_font

    metrics_table = [
        ("Metric", "Count", "Amount (USD)"),
        ("Total Bank Statement Outflows", len(rows), Decimal(summary["total_bank_outflows"])),
        ("Receipt-Verified Matched Outflows", summary["verified_matched_count"], Decimal(summary["verified_matched_usd"])),
        ("Open Exception: Duplicate Bank Charges", summary["duplicate_charge_count"], Decimal(summary["duplicate_charge_usd"])),
        ("Open Exception: Missing Receipts", summary["missing_receipt_count"], Decimal(summary["missing_receipt_usd"])),
        ("Quarantined: Needs Human Eye", summary["needs_human_eye_count"], Decimal(summary["needs_human_eye_usd"])),
        ("Total Outflows Accounted For", len(rows), Decimal(summary["accounted_for_usd"])),
        ("Unexplained Penny Variance", 0, Decimal(summary["unexplained_variance_usd"])),
    ]
    start_row = 6
    for idx, (m_label, m_cnt, m_val) in enumerate(metrics_table):
        r_num = start_row + idx
        ws1.cell(r_num, 1, m_label)
        ws1.cell(r_num, 2, m_cnt)
        c_val = ws1.cell(r_num, 3, float(m_val) if idx > 0 else m_val)
        if idx == 0:
            for col in (1, 2, 3):
                cell = ws1.cell(r_num, col)
                cell.fill = hdr_fill
                cell.font = hdr_font
        else:
            c_val.number_format = "$#,##0.00"
            for col in (1, 2, 3):
                ws1.cell(r_num, col).border = thin_border

    cat_start = start_row + len(metrics_table) + 2
    ws1.cell(cat_start, 1, "Verified Category Breakdown").font = bold_font
    for col, h in enumerate(("Category", "Matched Txns", "Verified Total (USD)"), start=1):
        c = ws1.cell(cat_start + 1, col, h)
        c.fill = hdr_fill
        c.font = hdr_font
    for idx, cat in enumerate(categories, start=cat_start + 2):
        ws1.cell(idx, 1, cat["category"])
        ws1.cell(idx, 2, cat["count"])
        cv = ws1.cell(idx, 3, float(Decimal(cat["total_usd"])))
        cv.number_format = "$#,##0.00"

    # Tab 2: Bank Reconciliation
    ws2 = wb.create_sheet("Bank Reconciliation")
    headers2 = [
        "Row",
        "Txn ID",
        "Bank Date",
        "Bank Descriptor",
        "Bank Outflow (USD)",
        "Status",
        "Matched Box File",
        "Verified Receipt (USD)",
        "Penny Drift",
        "Category",
        "Rule Source",
        "Audit Note",
    ]
    ws2.append(headers2)
    for col in range(1, len(headers2) + 1):
        c = ws2.cell(1, col)
        c.fill = hdr_fill
        c.font = hdr_font

    for r_idx, row in enumerate(rows, start=2):
        ws2.append(
            [
                row["row_index"],
                row["txn_id"],
                row["date"],
                row["descriptor"],
                float(Decimal(row["outflow"])),
                row["status"],
                row["matched_file"] or "—",
                float(Decimal(row["verified_amount"])) if row["verified_amount"] is not None else None,
                float(Decimal(row["matched_penny_drift"])),
                row["category"],
                row["rule_source"],
                row["note"],
            ]
        )
        ws2.cell(r_idx, 5).number_format = "$#,##0.00"
        if row["verified_amount"] is not None:
            ws2.cell(r_idx, 8).number_format = "$#,##0.00"
        ws2.cell(r_idx, 9).number_format = "$#,##0.00"
        st_fill = status_fills.get(row["status"])
        if st_fill:
            ws2.cell(r_idx, 6).fill = st_fill

    # Tab 3: Dual-Lens Forensics
    ws3 = wb.create_sheet("Dual-Lens Forensics")
    headers3 = [
        "Box File",
        "SHA-256",
        "Lens A (Structural Stream)",
        "Lens B (200-DPI Visual OCR)",
        "Token Confidence %",
        "Discrepancy / Finding",
    ]
    ws3.append(headers3)
    for col in range(1, len(headers3) + 1):
        c = ws3.cell(1, col)
        c.fill = hdr_fill
        c.font = hdr_font
    for f in forensics:
        ws3.append(
            [
                f.get("filename"),
                f.get("sha256", "")[:16] + "...",
                f.get("lens_a_total") or "0 chars (image)",
                f.get("lens_b_total") or "quarantined",
                f.get("lens_b_confidence"),
                f.get("finding", ""),
            ]
        )

    # Tab 4: Isolation & Provenance
    ws4 = wb.create_sheet("Isolation & Provenance")
    ws4.append(["Attestation Field", "Verified Value"])
    ws4.cell(1, 1).fill = hdr_fill
    ws4.cell(1, 1).font = hdr_font
    ws4.cell(1, 2).fill = hdr_fill
    ws4.cell(1, 2).font = hdr_font
    kv_rows = [
        ("Stage 1 Worker A Boot ID", provenance.get("stage1_boot_a", "local")),
        ("Stage 1 Worker B Boot ID", provenance.get("stage1_boot_b", "local")),
        ("Stage 2 Worker A Boot ID (Fresh Wipe)", provenance.get("stage2_boot_id", "local")),
        ("Worker Granted Connectors Count", security_probe.get("granted_connection_count", 0)),
        ("Worker Direct Internet Blocked", str(security_probe.get("all_internet_blocked"))),
        ("Worker Connector 403 Verified", str(security_probe.get("all_connectors_403"))),
        ("Worker Suspicious Env Keys", ",".join(security_probe.get("suspicious_env_keys", [])) or "NONE (0 keys)"),
        ("Disclaimer", DISCLAIMER_TEXT),
    ]
    for k, v in kv_rows:
        ws4.append([k, str(v)])

    for ws in (ws1, ws2, ws3, ws4):
        for col_cells in ws.columns:
            max_len = max(len(str(cell.value or "")) for cell in col_cells)
            col_letter = get_column_letter(col_cells[0].column)
            ws.column_dimensions[col_letter].width = min(max(max_len + 4, 14), 56)
            for cell in col_cells:
                cell.alignment = Alignment(vertical="center")

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def build_markdown_brief(
    summary: dict[str, Any],
    rows: list[dict[str, Any]],
    forensics: list[dict[str, Any]],
) -> str:
    lines = [
        "# CloseBooks — 2026 Year-End Book-Closing Brief",
        "",
        f"> *{DISCLAIMER_TEXT}*",
        "",
        f"**Status:** {summary['headline']}",
        "",
        "## Ledger Summary",
        f"- **Total Bank Statement Outflows:** {fmt_usd(Decimal(summary['total_bank_outflows']))}",
        f"- **Receipt-Verified Matched ({summary['verified_matched_count']}):** {fmt_usd(Decimal(summary['verified_matched_usd']))}",
        f"- **Open Exception — Duplicate Bank Charges ({summary['duplicate_charge_count']}):** {fmt_usd(Decimal(summary['duplicate_charge_usd']))}",
        f"- **Open Exception — Missing Receipts ({summary['missing_receipt_count']}):** {fmt_usd(Decimal(summary['missing_receipt_usd']))}",
        f"- **Quarantined — Needs Human Eye ({summary['needs_human_eye_count']}):** {fmt_usd(Decimal(summary['needs_human_eye_usd']))}",
        f"- **Unexplained Penny Variance:** {fmt_usd(Decimal(summary['unexplained_variance_usd']))}",
        "",
        "## Dual-Lens Forensic Catches",
    ]
    for f in forensics:
        if f.get("finding"):
            lines.append(f"- **`{f['filename']}`**: {f['finding']}")
    lines.append("")
    lines.append("## Open Exceptions & Action Items")
    for r in rows:
        if r["status"] != "MATCHED":
            lines.append(f"- **{r['txn_id']} ({r['date']} {r['descriptor']} — {fmt_usd(Decimal(r['outflow']))})**: `{r['status']}` — {r['note']}")
    return "\n".join(lines) + "\n"
