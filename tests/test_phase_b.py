"""Phase B end-to-end tests:
1. Generates & calibrates the 6-file YearEnd-2026 dataset against real `pdftotext`, `pdftoppm`, and `tesseract`.
2. Benchmarks `200 DPI` vs `300 DPI` OCR latency & accuracy.
3. Exercises real HTTP round-trips between `boxfs_server` (:8081) and `runner_server` (:8082) for `/lens-a`, `/lens-b`, and `/reconcile`.
4. Verifies DuckDB `DECIMAL(12,2)` conservation law on both v1 ($34.00 quarantined) and v2 ($34.00 confirmed, 0 unreviewed) plus 4-tab `.xlsx` workbook integrity.
"""
from __future__ import annotations

import base64
import io
import json
import threading
import time
import unittest
import urllib.request
from decimal import Decimal
from http.server import ThreadingHTTPServer

from openpyxl import load_workbook

from bridge.boxfs_server import BatchStore, make_boxfs_handler
from seed.generate_demo_pack import generate_pack_bytes, write_and_verify_pack
from worker.lens_visual import run_lens_b
from worker.runner_server import RunnerHandler


def _post_json(url: str, payload: dict[str, object]) -> dict[str, object]:
    raw = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=raw, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


class TestPhaseB(unittest.TestCase):
    def test_01_generate_and_calibrate_6_file_pack(self) -> None:
        result = write_and_verify_pack()
        docs_b = {d["filename"]: d for d in result["lens_b"]["documents"]}
        self.assertEqual(len(docs_b), 5)
        self.assertTrue(docs_b["05_smudged_cab_receipt.png"]["needs_human_eye"])

    def test_02_benchmark_200_vs_300_dpi_accuracy_and_speed(self) -> None:
        files = generate_pack_bytes()
        pdf_subset = {k: v for k, v in files.items() if k.endswith(".pdf")}

        t0 = time.monotonic()
        res_200 = run_lens_b(pdf_subset, dpi=200)
        dt_200 = time.monotonic() - t0

        t1 = time.monotonic()
        res_300 = run_lens_b(pdf_subset, dpi=300)
        dt_300 = time.monotonic() - t1

        totals_200 = {d["filename"]: d["primary_total"] for d in res_200["documents"]}
        totals_300 = {d["filename"]: d["primary_total"] for d in res_300["documents"]}
        self.assertEqual(totals_200, totals_300, "200 DPI must extract identical totals to 300 DPI")
        print(f"\n[BENCHMARK] 3 PDFs @ 200 DPI: {dt_200:.2f}s vs @ 300 DPI: {dt_300:.2f}s")

    def test_03_live_boxfs_to_worker_http_pipeline_and_xlsx_v1_to_v2(self) -> None:
        files = generate_pack_bytes()
        store = BatchStore()
        nonce = "batch_phaseb_test_9988776655"
        store.stage_batch(nonce, files)

        boxfs_srv = ThreadingHTTPServer(("127.0.0.1", 0), make_boxfs_handler(store))
        runner_srv = ThreadingHTTPServer(("127.0.0.1", 0), RunnerHandler)
        boxfs_url = f"http://127.0.0.1:{boxfs_srv.server_address[1]}"
        runner_url = f"http://127.0.0.1:{runner_srv.server_address[1]}"

        threading.Thread(target=boxfs_srv.serve_forever, daemon=True).start()
        threading.Thread(target=runner_srv.serve_forever, daemon=True).start()
        try:
            lens_a = _post_json(f"{runner_url}/lens-a", {"boxfs_base_url": boxfs_url, "batch_nonce": nonce})
            lens_b = _post_json(f"{runner_url}/lens-b", {"boxfs_base_url": boxfs_url, "batch_nonce": nonce, "dpi": 200})

            bank_csv = lens_a["bank_csv"]
            self.assertIsNotNone(bank_csv)

            forensics = [
                {
                    "filename": "02_hotel_scanner_app.pdf",
                    "sha256": "abc1234567890def",
                    "lens_a_total": "$130.00",
                    "lens_b_total": "$180.00",
                    "lens_b_confidence": 96.0,
                    "finding": "Corrupt PDF OCR layer ($130.00) overruled by 200-DPI visual scan ($180.00) matching bank CSV.",
                },
                {
                    "filename": "03_apex_design_invoice.pdf",
                    "sha256": "def1234567890abc",
                    "lens_a_total": "$400.00",
                    "lens_b_total": "$485.00",
                    "lens_b_confidence": 95.0,
                    "finding": "Rasterized +$85.00 Urgent Turnaround stamp rescued by Lens B ($485.00 matches bank CSV).",
                },
            ]

            # Pass 1 (v1): Cab receipt ($34.00) quarantined as NEEDS_HUMAN_EYE
            v1_assignments = [
                {"txn_id": "TXN-2026-1201", "status": "MATCHED", "matched_file": "01_cloudhost_dec.pdf", "verified_amount": "142.50", "category": "Cloud Infrastructure", "rule_source": "agent_proposed", "note": "Exact match"},
                {"txn_id": "TXN-2026-1202", "status": "DUPLICATE_CHARGE", "matched_file": "01_cloudhost_dec.pdf", "verified_amount": None, "category": "Duplicate Exception", "rule_source": "deterministic_gate", "note": "2nd identical debit on 2026-12-03 with single invoice #CH-8841"},
                {"txn_id": "TXN-2026-1203", "status": "MATCHED", "matched_file": "02_hotel_scanner_app.pdf", "verified_amount": "180.00", "category": "Travel & Lodging", "rule_source": "agent_proposed", "note": "Lens B rescued corrupt $130 PDF OCR layer"},
                {"txn_id": "TXN-2026-1204", "status": "MATCHED", "matched_file": "03_apex_design_invoice.pdf", "verified_amount": "485.00", "category": "Contract Design", "rule_source": "agent_proposed", "note": "Lens B rescued +$85 rasterized rush stamp"},
                {"txn_id": "TXN-2026-1205", "status": "MATCHED", "matched_file": "04_blue_bottle_photo.png", "verified_amount": "48.60", "category": "Client Meals", "rule_source": "agent_proposed", "note": "Matched across 1-day card settlement lag (Dec 17 -> Dec 18)"},
                {"txn_id": "TXN-2026-1206", "status": "MISSING_RECEIPT", "matched_file": None, "verified_amount": None, "category": "Uncategorized", "rule_source": "deterministic_gate", "note": "No receipt uploaded for $310.00 B&H Photo Video"},
                {"txn_id": "TXN-2026-1207", "status": "NEEDS_HUMAN_EYE", "matched_file": "05_smudged_cab_receipt.png", "verified_amount": None, "category": "Ground Transport", "rule_source": "quarantined", "note": "Smudged total digit (Subtotal $28 + Tip $6 = $34.00); awaiting human confirmation"},
            ]

            rec_v1 = _post_json(
                f"{runner_url}/reconcile",
                {"bank_csv": bank_csv, "assignments": v1_assignments, "dual_lens_forensics": forensics},
            )
            sum_v1 = rec_v1["summary"]  # type: ignore[index]
            self.assertTrue(sum_v1["all_outflows_accounted_zero_variance"])  # type: ignore[index]
            self.assertFalse(sum_v1["zero_unreviewed_items"])  # type: ignore[index]
            self.assertEqual(Decimal(sum_v1["verified_matched_usd"]), Decimal("856.10"))  # type: ignore[index]
            self.assertEqual(Decimal(sum_v1["needs_human_eye_usd"]), Decimal("34.00"))  # type: ignore[index]
            self.assertEqual(Decimal(sum_v1["open_exceptions_usd"]), Decimal("452.50"))  # type: ignore[index]
            self.assertEqual(Decimal(sum_v1["unexplained_variance_usd"]), Decimal("0.00"))  # type: ignore[index]

            # Pass 2 (v2): Human confirms $34.00 City Cab receipt -> 0 unreviewed, $890.10 matched, $452.50 open exceptions
            v2_assignments = [dict(a) for a in v1_assignments]
            v2_assignments[-1].update({"status": "MATCHED", "verified_amount": "34.00", "rule_source": "human_confirmed"})
            rec_v2 = _post_json(
                f"{runner_url}/reconcile",
                {"bank_csv": bank_csv, "assignments": v2_assignments, "dual_lens_forensics": forensics},
            )
            sum_v2 = rec_v2["summary"]  # type: ignore[index]
            self.assertTrue(sum_v2["all_outflows_accounted_zero_variance"])  # type: ignore[index]
            self.assertTrue(sum_v2["zero_unreviewed_items"])  # type: ignore[index]
            self.assertEqual(Decimal(sum_v2["verified_matched_usd"]), Decimal("890.10"))  # type: ignore[index]
            self.assertEqual(Decimal(sum_v2["needs_human_eye_usd"]), Decimal("0.00"))  # type: ignore[index]
            self.assertEqual(Decimal(sum_v2["unexplained_variance_usd"]), Decimal("0.00"))  # type: ignore[index]

            # Inspect generated 4-tab OpenPyXL workbook
            xlsx_raw = base64.b64decode(str(rec_v2["xlsx_base64"]))
            wb = load_workbook(io.BytesIO(xlsx_raw))
            self.assertEqual(
                wb.sheetnames,
                ["Executive Summary", "Bank Reconciliation", "Dual-Lens Forensics", "Isolation & Provenance"],
            )
            self.assertIn("100% of bank outflows accounted for", str(wb["Executive Summary"]["A4"].value))
        finally:
            boxfs_srv.shutdown()
            boxfs_srv.server_close()
            runner_srv.shutdown()
            runner_srv.server_close()


if __name__ == "__main__":
    unittest.main()
