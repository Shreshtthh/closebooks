"""Phase D HTTP + Async 202 + SSE + Box Download + /api/evidence Integration Tests."""
from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.request
from decimal import Decimal
from http.server import ThreadingHTTPServer
from pathlib import Path

from openpyxl import load_workbook

from bridge.boxfs_server import BatchStore, make_boxfs_handler
from bridge.gateway import SpritesGateway
from bridge.memory import MemoryStore
from bridge.orchestrator import CloseBooksOrchestrator
from bridge.server import make_workbench_handler
from seed.generate_demo_pack import generate_pack_bytes
from tests.test_phase_c import MockBoxAndDeepSeekServer
from worker.runner_server import RunnerHandler


class TestPhaseD(unittest.TestCase):
    def test_public_workbench_202_sse_qa_v2_xlsx_download_and_evidence(self) -> None:
        pack_files = generate_pack_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            mem = MemoryStore(str(Path(tmp) / "mem.db"))
            mock_cloud = MockBoxAndDeepSeekServer(pack_files)
            gw = SpritesGateway(urlopen_fn=mock_cloud.urlopen)
            bstore = BatchStore()

            boxfs_srv = ThreadingHTTPServer(("127.0.0.1", 0), make_boxfs_handler(bstore))
            wa_srv = ThreadingHTTPServer(("127.0.0.1", 0), RunnerHandler)
            wb_srv = ThreadingHTTPServer(("127.0.0.1", 0), RunnerHandler)
            for s in (boxfs_srv, wa_srv, wb_srv):
                threading.Thread(target=s.serve_forever, daemon=True).start()

            boots = {"n": 0}

            def fake_restore(sprite: str, ckpt: str) -> dict[str, object]:
                boots["n"] += 1
                return {"sprite": sprite, "checkpoint": ckpt, "elapsed_s": 0.01, "boot_id": f"boot-{sprite}-{boots['n']}"}

            orch = CloseBooksOrchestrator(
                memory=mem,
                gateway=gw,
                batch_store=bstore,
                local_mode=False,
                worker_urls=(
                    f"http://127.0.0.1:{wa_srv.server_address[1]}",
                    f"http://127.0.0.1:{wb_srv.server_address[1]}",
                ),
                boxfs_internal_url=f"http://127.0.0.1:{boxfs_srv.server_address[1]}",
                restore_fn=fake_restore,
            )
            orch.cfg["box_comments_supported"] = True

            web_srv = ThreadingHTTPServer(("127.0.0.1", 0), make_workbench_handler(orch))
            web_url = f"http://127.0.0.1:{web_srv.server_address[1]}"
            threading.Thread(target=web_srv.serve_forever, daemon=True).start()

            try:
                # 1. GET / serves self-hosted HTML and sets `cb_sid` cookie
                with urllib.request.urlopen(f"{web_url}/", timeout=10) as r:
                    self.assertEqual(r.status, 200)
                    set_cookie = r.headers.get("Set-Cookie", "")
                    self.assertIn("cb_sid=", set_cookie)
                    html = r.read().decode("utf-8")
                    self.assertIn("CloseBooks", html)

                sid_hdr = {"X-CloseBooks-Session": "judge_session_d01", "Content-Type": "application/json"}

                # 2. POST /api/run immediately answers 202 Accepted (<100s TTFB guarantee)
                req_run = urllib.request.Request(f"{web_url}/api/run", data=b"{}", headers=sid_hdr, method="POST")
                with urllib.request.urlopen(req_run, timeout=10) as r:
                    self.assertEqual(r.status, 202)
                    accepted = json.loads(r.read().decode())
                    run_id_1 = accepted["run_id"]

                # 3. Stream SSE `GET /api/run/<id>/stream` until `eof`
                sse_events: list[dict[str, object]] = []
                with urllib.request.urlopen(f"{web_url}/api/run/{run_id_1}/stream", timeout=60) as sse:
                    self.assertIn("text/event-stream", sse.headers.get("Content-Type", ""))
                    for raw_line in sse:
                        line = raw_line.decode("utf-8").strip()
                        if line.startswith("data: "):
                            ev = json.loads(line[6:])
                            sse_events.append(ev)
                            if ev.get("stage") == "eof":
                                break
                self.assertEqual(sse_events[-1]["status"], "completed")

                # 4. POST /api/answer confirms $34.00 City Cab -> streams v2 Box version bump
                ans_payload = json.dumps(
                    {
                        "txn_id": "TXN-2026-1207",
                        "matched_file": "05_smudged_cab_receipt.png",
                        "confirmed_amount": "34.00",
                        "category": "Ground Transport",
                        "merchant_pattern": "CITY CAB",
                        "save_merchant_rule": True,
                    }
                ).encode()
                req_ans = urllib.request.Request(f"{web_url}/api/answer", data=ans_payload, headers=sid_hdr, method="POST")
                with urllib.request.urlopen(req_ans, timeout=10) as r:
                    self.assertEqual(r.status, 202)
                    run_id_2 = json.loads(r.read().decode())["run_id"]

                with urllib.request.urlopen(f"{web_url}/api/run/{run_id_2}/stream", timeout=60) as sse2:
                    for raw_line in sse2:
                        line = raw_line.decode("utf-8").strip()
                        if line.startswith("data: ") and json.loads(line[6:]).get("stage") == "eof":
                            break

                # 5. GET /api/download/xlsx downloads valid 4-tab v2 workbook
                req_dl = urllib.request.Request(f"{web_url}/api/download/xlsx", headers={"X-CloseBooks-Session": "judge_session_d01"})
                with urllib.request.urlopen(req_dl, timeout=15) as r:
                    self.assertEqual(r.status, 200)
                    wb = load_workbook(io.BytesIO(r.read()))
                    self.assertEqual(len(wb.sheetnames), 4)

                # 6. GET /api/inbox-preview/02_hotel_scanner_app.pdf serves PDF bytes inline
                with urllib.request.urlopen(f"{web_url}/api/inbox-preview/02_hotel_scanner_app.pdf", timeout=10) as r:
                    self.assertEqual(r.status, 200)
                    self.assertTrue(r.read().startswith(b"%PDF"))

                # 7. GET /api/evidence returns checkable cryptographic & Box v2 lineage proof + Box deep links
                req_ev = urllib.request.Request(f"{web_url}/api/evidence", headers={"X-CloseBooks-Session": "judge_session_d01"})
                with urllib.request.urlopen(req_ev, timeout=10) as r:
                    ev_doc = json.loads(r.read().decode())
                    self.assertTrue(ev_doc["bridge_attestation"]["zero_secrets_in_bridge_env"])
                    latest = ev_doc["latest_verified_run"]
                    self.assertEqual(latest["box_commit"]["current_version"], 2)
                    self.assertTrue(str(latest["box_commit"]["xlsx_box_url"]).startswith("https://app.box.com/file/"))
                    self.assertIn("02_hotel_scanner_app.pdf", latest["box_commit"]["inbox_files"])
                    self.assertEqual(Decimal(latest["summary"]["verified_matched_usd"]), Decimal("890.10"))
                    self.assertEqual(Decimal(latest["summary"]["unexplained_variance_usd"]), Decimal("0.00"))

                # 8. Static CSS + JS serve cleanly & NDJSON CLI streaming (`?stream=ndjson`) works for curl judges
                for asset_path in ("/static/style.css", "/static/app.js"):
                    with urllib.request.urlopen(f"{web_url}{asset_path}", timeout=10) as r:
                        self.assertEqual(r.status, 200)
                        self.assertGreater(len(r.read()), 500)

                req_nd = urllib.request.Request(
                    f"{web_url}/api/run?stream=ndjson",
                    data=json.dumps({"reuse_stage1": True}).encode(),
                    headers=sid_hdr,
                    method="POST",
                )
                nd_stages: list[str] = []
                with urllib.request.urlopen(req_nd, timeout=60) as nd_resp:
                    for raw_line in nd_resp:
                        obj = json.loads(raw_line.decode("utf-8"))
                        nd_stages.append(str(obj.get("stage")))
                        if obj.get("stage") == "eof":
                            self.assertEqual(obj.get("status"), "completed")
                            break
                self.assertIn("accepted", nd_stages)
                self.assertIn("eof", nd_stages)
            finally:
                for s in (web_srv, boxfs_srv, wa_srv, wb_srv):
                    s.shutdown()
                    s.server_close()


if __name__ == "__main__":
    unittest.main()
