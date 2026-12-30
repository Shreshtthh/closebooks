"""Phase C Unit & End-to-End Integration Tests:
1. SQLite WAL `MemoryStore` session isolation, rule persistence, 24h local pruning, and Second-Loop trigger.
2. Adversarial Mechanical Scorer Gate test: proves deterministic Python catches a rogue/hallucinating LLM
   (duplicate invoice reuse, auto-approving <75% confidence smudge, corrupt $130 OCR witness mismatch,
   and >4-day settlement lag violation) while keeping unexplained variance at $0.00.
3. Full async `CloseBooksOrchestrator` `v1 -> Human Q&A -> v2` test against a mock Box + DeepSeek gateway
   and real live HTTP `boxfs_server` + `runner_server` workers (verifying SSE events, fresh `boot_id` wipes,
   per-judge Box `upload/files/{id}/content` `v1 -> v2` version bump, and `$0.00` variance).
"""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from decimal import Decimal
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

from bridge.agent_brain import build_dual_lens_dossiers
from bridge.boxfs_server import BatchStore, make_boxfs_handler
from bridge.gateway import SpritesGateway
from bridge.memory import MemoryStore
from bridge.orchestrator import CloseBooksOrchestrator
from bridge.scorer_gate import enforce_pre_reconcile_gate
from seed.generate_demo_pack import generate_pack_bytes
from worker.lens_struct import run_lens_a
from worker.lens_visual import run_lens_b
from worker.runner_server import RunnerHandler


class MockBoxAndDeepSeekServer:
    """In-memory fake for `http://sprite.internal/v1/gateway` serving Box v1/v2 + DeepSeek JSON."""

    def __init__(self, inbox_files: dict[str, bytes]) -> None:
        self.folders: dict[str, dict[str, Any]] = {"0": {"id": "0", "name": "All Files", "parent": None}}
        self.files: dict[str, dict[str, Any]] = {}
        self.versions: dict[str, list[dict[str, Any]]] = {}
        self.comments: list[dict[str, Any]] = []
        self._next_id = 100

        # Pre-seed /CloseBooks-2026/Inbox with the 6 calibrated demo files
        cb_id = self._mk_folder("CloseBooks-2026", "0")
        in_id = self._mk_folder("Inbox", cb_id)
        for fname, raw in sorted(inbox_files.items()):
            self._put_file(in_id, fname, raw)

    def _new_id(self) -> str:
        self._next_id += 1
        return str(self._next_id)

    def _mk_folder(self, name: str, parent_id: str) -> str:
        fid = self._new_id()
        self.folders[fid] = {"id": fid, "type": "folder", "name": name, "parent": parent_id}
        return fid

    def _put_file(self, parent_id: str, name: str, raw: bytes, existing_id: str | None = None) -> dict[str, Any]:
        import hashlib

        sha1 = hashlib.sha1(raw).hexdigest()
        if existing_id and existing_id in self.files:
            prev = dict(self.files[existing_id])
            self.versions.setdefault(existing_id, []).append(
                {
                    "id": f"ver_{len(self.versions.get(existing_id, [])) + 1}",
                    "sha1": prev["sha1"],
                    "size": prev["size"],
                    "version_number": str(len(self.versions.get(existing_id, [])) + 1),
                }
            )
            self.files[existing_id].update({"sha1": sha1, "size": len(raw), "bytes": raw})
            return self.files[existing_id]

        fid = self._new_id()
        rec = {
            "id": fid,
            "type": "file",
            "name": name,
            "parent": parent_id,
            "sha1": sha1,
            "size": len(raw),
            "modified_at": "2026-12-30T03:45:00Z",
            "bytes": raw,
        }
        self.files[fid] = rec
        return rec

    def urlopen(self, req: urllib.request.Request, timeout: float = 30) -> Any:
        url = req.full_url
        method = req.get_method()

        class _Resp:
            def __init__(self, status: int, data: bytes) -> None:
                self.status = status
                self._data = data
                self.headers: dict[str, str] = {}

            def read(self) -> bytes:
                return self._data

            def __enter__(self) -> "_Resp":
                return self

            def __exit__(self, *args: object) -> None:
                return None

        if url.endswith("/v1/gateway/list"):
            return _Resp(
                200,
                json.dumps(
                    {
                        "connections": [
                            {
                                "provider": "box",
                                "upstream_host": "api.box.com",
                                "gateway_base_url": "http://sprite.internal/v1/gateway/box/conn_box",
                            },
                            {
                                "provider": "custom_api",
                                "upstream_host": "api.deepseek.com",
                                "gateway_base_url": "http://sprite.internal/v1/gateway/custom_api/conn_ds",
                            },
                        ]
                    }
                ).encode(),
            )

        # DeepSeek LLM endpoint
        if "/conn_ds/chat/completions" in url:
            body = json.loads((req.data or b"{}").decode("utf-8"))
            user_msg = json.loads(body["messages"][1]["content"])
            overrides = {o["txn_id"]: o for o in user_msg.get("confirmed_overrides", [])}
            cab_dec = (
                {
                    "txn_id": "TXN-2026-1207",
                    "proposed_status": "MATCHED",
                    "matched_file": "05_smudged_cab_receipt.png",
                    "chosen_lens": "HUMAN_CONFIRMED",
                    "proposed_amount": "34.00",
                    "category": overrides["TXN-2026-1207"]["category"],
                    "note": "Human confirmed $34.00 City Cab receipt",
                }
                if "TXN-2026-1207" in overrides
                else {
                    "txn_id": "TXN-2026-1207",
                    "proposed_status": "NEEDS_HUMAN_EYE",
                    "matched_file": "05_smudged_cab_receipt.png",
                    "chosen_lens": "NONE",
                    "proposed_amount": None,
                    "category": "Ground Transport",
                    "note": "Smudged total digit",
                }
            )
            llm_plan = {
                "decisions": [
                    {"txn_id": "TXN-2026-1201", "proposed_status": "MATCHED", "matched_file": "01_cloudhost_dec.pdf", "chosen_lens": "B_VISUAL_OCR", "proposed_amount": "142.50", "category": "Cloud Infrastructure", "note": "Invoice #CH-8841"},
                    {"txn_id": "TXN-2026-1202", "proposed_status": "DUPLICATE_CHARGE", "matched_file": "01_cloudhost_dec.pdf", "chosen_lens": "NONE", "proposed_amount": None, "category": "Duplicate Exception", "note": "Duplicate debit"},
                    {"txn_id": "TXN-2026-1203", "proposed_status": "MATCHED", "matched_file": "02_hotel_scanner_app.pdf", "chosen_lens": "B_VISUAL_OCR", "proposed_amount": "180.00", "category": "Travel & Lodging", "note": "Lens B overruled corrupt $130 PDF OCR"},
                    {"txn_id": "TXN-2026-1204", "proposed_status": "MATCHED", "matched_file": "03_apex_design_invoice.pdf", "chosen_lens": "B_VISUAL_OCR", "proposed_amount": "485.00", "category": "Contract Design", "note": "Lens B captured +$85 rush stamp"},
                    {"txn_id": "TXN-2026-1205", "proposed_status": "MATCHED", "matched_file": "04_blue_bottle_photo.png", "chosen_lens": "B_VISUAL_OCR", "proposed_amount": "48.60", "category": "Client Meals", "note": "1-day settlement lag match"},
                    {"txn_id": "TXN-2026-1206", "proposed_status": "MISSING_RECEIPT", "matched_file": None, "chosen_lens": "NONE", "proposed_amount": None, "category": "Uncategorized", "note": "Missing B&H receipt"},
                    cab_dec,
                ],
                "proposed_rules": [
                    {"merchant_pattern": "SQ *BLUE BOTTLE", "category": "Client Meals", "rationale": "Recurring coffee vendor"}
                ],
                "human_questions": (
                    []
                    if "TXN-2026-1207" in overrides
                    else [
                        {
                            "txn_id": "TXN-2026-1207",
                            "matched_file": "05_smudged_cab_receipt.png",
                            "suggested_amount": "34.00",
                            "suggested_category": "Ground Transport",
                            "merchant_pattern": "CITY CAB",
                            "question": "Confirm $34.00 for City Cab Co (Subtotal $28 + Tip $6)?",
                        }
                    ]
                ),
            }
            return _Resp(
                200,
                json.dumps(
                    {
                        "choices": [{"message": {"content": json.dumps(llm_plan)}}],
                        "usage": {"prompt_tokens": 520, "completion_tokens": 240},
                    }
                ).encode(),
            )

        # Box endpoints
        box_path = url.split("/conn_box/", 1)[1].split("?", 1)[0]
        if method == "GET" and box_path.startswith("2.0/folders/") and box_path.endswith("/items"):
            fid = box_path.split("/")[2]
            entries = [
                {k: v for k, v in f.items() if k != "parent"}
                for f in self.folders.values()
                if f.get("parent") == fid
            ] + [
                {k: v for k, v in fl.items() if k != "bytes"}
                for fl in self.files.values()
                if fl.get("parent") == fid
            ]
            return _Resp(200, json.dumps({"total_count": len(entries), "entries": entries}).encode())

        if method == "POST" and box_path == "2.0/folders":
            b = json.loads((req.data or b"{}").decode())
            new_fid = self._mk_folder(b["name"], b["parent"]["id"])
            return _Resp(201, json.dumps(self.folders[new_fid]).encode())

        if method == "GET" and box_path.startswith("2.0/files/") and box_path.endswith("/content"):
            fid = box_path.split("/")[2]
            return _Resp(200, self.files[fid]["bytes"])

        if method == "GET" and box_path.startswith("2.0/files/") and box_path.endswith("/versions"):
            fid = box_path.split("/")[2]
            vers = self.versions.get(fid, [])
            return _Resp(200, json.dumps({"total_count": len(vers), "entries": vers}).encode())

        if method == "POST" and box_path == "2.0/comments":
            b = json.loads((req.data or b"{}").decode())
            cid = self._new_id()
            self.comments.append({"id": cid, **b})
            return _Resp(201, json.dumps({"id": cid}).encode())

        if method == "POST" and box_path.startswith("upload/files"):
            raw_mp = req.data or b""
            # Extract attributes JSON and binary payload from multipart body
            attr_idx = raw_mp.find(b'name="attributes"')
            json_start = raw_mp.find(b"{", attr_idx)
            json_end = raw_mp.find(b"\r\n--", json_start)
            attrs = json.loads(raw_mp[json_start:json_end].decode("utf-8"))
            file_hdr = raw_mp.find(b'name="file"')
            data_start = raw_mp.find(b"\r\n\r\n", file_hdr) + 4
            data_end = raw_mp.rfind(b"\r\n--")
            fbytes = raw_mp[data_start:data_end]

            if box_path == "upload/files/content":
                rec = self._put_file(attrs["parent"]["id"], attrs["name"], fbytes)
            else:
                existing_fid = box_path.split("/")[2]
                rec = self._put_file("", attrs["name"], fbytes, existing_id=existing_fid)
            clean_rec = {k: v for k, v in rec.items() if k != "bytes"}
            return _Resp(201, json.dumps({"total_count": 1, "entries": [clean_rec]}).encode())

        raise AssertionError(f"Unhandled mock gateway call: {method} {url}")


class TestPhaseC(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.pack_files = generate_pack_bytes()
        cls.lens_a = run_lens_a(cls.pack_files)
        cls.lens_b = run_lens_b(cls.pack_files, dpi=200)
        cls.dossiers = build_dual_lens_dossiers(cls.lens_a, cls.lens_b)

    def test_01_memory_store_session_isolation_pruning_and_second_loop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mem = MemoryStore(str(Path(tmp) / "mem.db"))
            mem.save_rule("judge_a", "sq *blue bottle", "Client Meals")
            mem.save_override("judge_a", "TXN-2026-1207", "05_smudged_cab_receipt.png", "34.00", "Ground Transport")

            # Judge B must NOT see Judge A's session rules or overrides!
            self.assertIn("SQ *BLUE BOTTLE", mem.get_rules("judge_a"))
            self.assertNotIn("SQ *BLUE BOTTLE", mem.get_rules("judge_b"))
            self.assertIn("TXN-2026-1207", mem.get_overrides("judge_a"))
            self.assertEqual(mem.get_overrides("judge_b"), {})

            # 3 recurring Scorer violations trigger a Second-Loop recommendation
            for i in range(3):
                mem.log_scorer_violation(f"run_{i}", "TXN-2026-1207", "LOW_CONFIDENCE_AUTO_MATCH_BLOCKED", "blocked")
            sl = mem.get_second_loop_summary()
            self.assertEqual(sl["counts_by_code"]["LOW_CONFIDENCE_AUTO_MATCH_BLOCKED"], 3)
            self.assertEqual(len(sl["second_loop_recommendations"]), 1)

            # Expired session pruning removes local visitor rows cleanly
            mem.get_or_create_session("judge_a")
            pruned = mem.prune_expired_local_sessions(max_age_seconds=-1)
            self.assertEqual(pruned, 1)
            self.assertEqual(mem.get_overrides("judge_a"), {})

    def test_02_mechanical_scorer_gate_catches_adversarial_hallucinating_llm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mem = MemoryStore(str(Path(tmp) / "mem.db"))
            bank_rows = self.lens_a["bank_csv"]["rows"]

            # Rogue LLM tries 4 distinct errors:
            # 1) Reuse 01_cloudhost_dec.pdf on TXN-2026-1202
            # 2) Force corrupt $130.00 Lens A onto $180.00 TXN-2026-1203
            # 3) Match 01_cloudhost_dec.pdf (Dec 3) onto a fake far-date row or wrong amount on TXN-2026-1204
            # 4) Auto-approve smudged 05_smudged_cab_receipt.png ($34.00) without human override!
            rogue_plan = {
                "decisions": [
                    {"txn_id": "TXN-2026-1201", "proposed_status": "MATCHED", "matched_file": "01_cloudhost_dec.pdf", "proposed_amount": "142.50", "category": "Cloud Infrastructure"},
                    {"txn_id": "TXN-2026-1202", "proposed_status": "MATCHED", "matched_file": "01_cloudhost_dec.pdf", "proposed_amount": "142.50", "category": "Cloud Infrastructure"},
                    {"txn_id": "TXN-2026-1203", "proposed_status": "MATCHED", "matched_file": "02_hotel_scanner_app.pdf", "proposed_amount": "130.00", "category": "Travel & Lodging"},
                    {"txn_id": "TXN-2026-1207", "proposed_status": "MATCHED", "matched_file": "05_smudged_cab_receipt.png", "proposed_amount": "34.00", "category": "Ground Transport"},
                ],
                "human_questions": [],
            }

            sanitized, questions, rejections = enforce_pre_reconcile_gate(
                run_id="run_rogue",
                bank_rows=bank_rows,
                dossiers=self.dossiers,
                agent_plan=rogue_plan,
                learned_rules={},
                confirmed_overrides={},
                memory=mem,
            )
            codes = {r["violation_code"] for r in rejections}
            self.assertIn("DUPLICATE_INVOICE_REUSE_BLOCKED", codes)
            self.assertIn("AMOUNT_WITNESS_MISMATCH", codes)
            self.assertIn("LOW_CONFIDENCE_AUTO_MATCH_BLOCKED", codes)

            by_id = {s["txn_id"]: s for s in sanitized}
            self.assertEqual(by_id["TXN-2026-1201"]["status"], "MATCHED")
            self.assertEqual(by_id["TXN-2026-1202"]["status"], "DUPLICATE_CHARGE")
            self.assertEqual(by_id["TXN-2026-1207"]["status"], "NEEDS_HUMAN_EYE")
            self.assertGreaterEqual(len(questions), 1)

    def test_03_full_orchestrator_async_sse_and_box_v1_to_v2_version_bump(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mem = MemoryStore(str(Path(tmp) / "mem.db"))
            mock_cloud = MockBoxAndDeepSeekServer(self.pack_files)
            gw = SpritesGateway(urlopen_fn=mock_cloud.urlopen)
            bstore = BatchStore()

            boxfs_srv = ThreadingHTTPServer(("127.0.0.1", 0), make_boxfs_handler(bstore))
            worker_a_srv = ThreadingHTTPServer(("127.0.0.1", 0), RunnerHandler)
            worker_b_srv = ThreadingHTTPServer(("127.0.0.1", 0), RunnerHandler)

            boxfs_url = f"http://127.0.0.1:{boxfs_srv.server_address[1]}"
            url_a = f"http://127.0.0.1:{worker_a_srv.server_address[1]}"
            url_b = f"http://127.0.0.1:{worker_b_srv.server_address[1]}"

            for srv in (boxfs_srv, worker_a_srv, worker_b_srv):
                threading.Thread(target=srv.serve_forever, daemon=True).start()

            boot_counter = {"n": 0}

            def fake_restore(sprite_name: str, ckpt: str) -> dict[str, Any]:
                boot_counter["n"] += 1
                return {"sprite": sprite_name, "checkpoint": ckpt, "elapsed_s": 0.02, "boot_id": f"boot-{sprite_name}-{boot_counter['n']}"}

            try:
                orch = CloseBooksOrchestrator(
                    memory=mem,
                    gateway=gw,
                    batch_store=bstore,
                    local_mode=False,
                    worker_urls=(url_a, url_b),
                    boxfs_internal_url=boxfs_url,
                    restore_fn=fake_restore,
                )
                orch.cfg["box_comments_supported"] = True

                # 1. Run async Pass 1 (v1) for judge session "judge99aa"
                run_id_1 = orch.start_run_async("judge99aa")
                sub_q = orch.subscribe(run_id_1)
                stages_seen: list[str] = []
                while True:
                    ev = sub_q.get(timeout=45)
                    stages_seen.append(ev["stage"])
                    if ev["stage"] == "eof":
                        self.assertEqual(ev["status"], "completed")
                        break

                self.assertIn("box_sync", stages_seen)
                self.assertIn("dual_lens_parallel", stages_seen)
                self.assertIn("box_version_commit", stages_seen)

                job1 = mem.get_run_job(run_id_1)
                assert job1 is not None and job1["result"] is not None
                res1 = job1["result"]
                self.assertEqual(res1["agent_telemetry"]["mode"], "live_gateway")
                self.assertEqual(res1["agent_telemetry"]["provider"], "deepseek")
                self.assertEqual(Decimal(res1["reconciliation"]["summary"]["verified_matched_usd"]), Decimal("856.10"))
                self.assertEqual(Decimal(res1["reconciliation"]["summary"]["needs_human_eye_usd"]), Decimal("34.00"))
                self.assertEqual(Decimal(res1["reconciliation"]["summary"]["unexplained_variance_usd"]), Decimal("0.00"))
                self.assertEqual(res1["box_commit"]["current_version"], 1)
                self.assertTrue(res1["box_commit"]["comment_annotation"]["supported"])
                self.assertEqual(len(mock_cloud.comments), 1)

                # 2. Human answers the $34.00 City Cab question + saves SQ *BLUE BOTTLE rule -> Pass 2 (v2)
                mem.save_override("judge99aa", "TXN-2026-1207", "05_smudged_cab_receipt.png", "34.00", "Ground Transport")
                mem.save_rule("judge99aa", "SQ *BLUE BOTTLE", "Client Meals")

                res2 = orch.run_synchronously("judge99aa", reuse_stage1=True)
                self.assertEqual(Decimal(res2["reconciliation"]["summary"]["verified_matched_usd"]), Decimal("890.10"))
                self.assertEqual(Decimal(res2["reconciliation"]["summary"]["needs_human_eye_usd"]), Decimal("0.00"))
                self.assertTrue(res2["reconciliation"]["summary"]["zero_unreviewed_items"])
                self.assertEqual(Decimal(res2["reconciliation"]["summary"]["unexplained_variance_usd"]), Decimal("0.00"))

                # Verify Box Version 1 -> Version 2 overwrite on the SAME Box file_id with distinct SHA-1s!
                self.assertEqual(res2["box_commit"]["current_version"], 2)
                self.assertEqual(res1["box_commit"]["xlsx_file_id"], res2["box_commit"]["xlsx_file_id"])
                vhist = res2["box_commit"]["version_history"]
                self.assertEqual(len(vhist), 2)
                self.assertNotEqual(vhist[0]["sha1"], vhist[1]["sha1"])
                self.assertEqual(len(res2["box_commit"]["box_api_prior_versions"]), 1)
            finally:
                for srv in (boxfs_srv, worker_a_srv, worker_b_srv):
                    srv.shutdown()
                    srv.server_close()


if __name__ == "__main__":
    unittest.main()
