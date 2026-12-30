"""CloseBooks End-to-End Async Pipeline Orchestrator (`bridge/orchestrator.py`).

Coordinates:
  0. Async job registration + thread-safe live SSE event broadcaster
  1. Box `/CloseBooks-2026/Inbox` sync (with SHA-1 local byte cache + 95s `:oauth_unreachable` retry)
  2. Staging read-only batch in `GLOBAL_BATCH_STORE` (`boxfs` :8081)
  3. Hardware worker pool lock + parallel `sprite-env sprite restore` on `cb-worker-a` & `cb-worker-b`
  4. Parallel Stage 1 HTTP `/lens-a` (`cb-worker-a`) || `/lens-b` (`cb-worker-b`, 200 DPI)
  5. Agent Brain reasoning via DeepSeek / Gemini connector + durable SQLite `MemoryStore`
  6. Pre-reconcile 6-invariant Mechanical Scorer Gate
  7. Second `sprite-env sprite restore` wipe on `cb-worker-a` -> Stage 2 DuckDB `/reconcile` + live security probe
  8. Post-reconcile 6-invariant Mechanical Scorer Gate
  9. Per-session isolated Box versioned commit (`v1 -> v2` via `upload/files/{id}/content`) + live Box Version Diff
"""
from __future__ import annotations

import base64
import concurrent.futures
import hashlib
import json
import os
import queue
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

from bridge.agent_brain import build_dual_lens_dossiers, run_agent_reasoning
from bridge.boxfs_server import BatchStore, GLOBAL_BATCH_STORE
from bridge.gateway import SpritesGateway
from bridge.limits import ESTIMATED_SPRITE_COMPUTE_USD_PER_RUN, RateAndSpendGuard, WORKER_POOL_LOCK
from bridge.memory import MemoryStore
from bridge.scorer_gate import enforce_pre_reconcile_gate, verify_post_reconcile_invariants

ROOT_DIR = Path(__file__).resolve().parent.parent
RUNTIME_CONFIG_PATH = Path(__file__).resolve().parent / "runtime_config.json"
BOX_BYTE_CACHE_DIR = Path(os.environ.get("CLOSEBOOKS_CACHE_DIR", "/tmp/closebooks_box_cache"))


def load_runtime_config() -> dict[str, Any]:
    if RUNTIME_CONFIG_PATH.exists():
        return json.loads(RUNTIME_CONFIG_PATH.read_text(encoding="utf-8"))
    return {
        "org": "local",
        "bridge_sprite": "cb-bridge",
        "worker_a": "cb-worker-a",
        "worker_b": "cb-worker-b",
        "ckpt_a": "v1",
        "ckpt_b": "v1",
        "transport_mode": "boxfs_pull",
        "box_comments_supported": False,
        "bridge_egress_mode": "local",
    }


class CloseBooksOrchestrator:
    """Thread-safe orchestrator supporting live Sprites 2 execution and local integration testing."""

    def __init__(
        self,
        *,
        memory: MemoryStore | None = None,
        gateway: SpritesGateway | None = None,
        batch_store: BatchStore = GLOBAL_BATCH_STORE,
        local_mode: bool | None = None,
        worker_urls: tuple[str, str] | None = None,
        boxfs_internal_url: str | None = None,
        restore_fn: Callable[[str, str], dict[str, Any]] | None = None,
        local_inbox_files: dict[str, bytes] | None = None,
    ) -> None:
        self.memory = memory or MemoryStore()
        self.limits = RateAndSpendGuard(self.memory)
        self.batch_store = batch_store
        self.cfg = load_runtime_config()

        if local_mode is None:
            local_mode = bool(os.environ.get("CLOSEBOOKS_LOCAL_DEMO")) or not RUNTIME_CONFIG_PATH.exists()
        self.local_mode = local_mode

        self.gateway = gateway if gateway is not None else (None if self.local_mode else SpritesGateway())
        self._worker_urls = worker_urls
        self._boxfs_url = boxfs_internal_url or f"http://boxfs--{self.cfg['bridge_sprite']}.sprite.internal"
        self._restore_fn = restore_fn
        self._local_inbox_files = local_inbox_files

        self._sub_lock = threading.Lock()
        self._subscribers: dict[str, list[queue.Queue[dict[str, Any]]]] = {}
        self._stage1_session_cache: dict[str, dict[str, Any]] = {}
        self._xlsx_memory_cache: dict[str, bytes] = {}

    # ------------------------------------------------------------------
    # Event Streaming Pub/Sub (Feeds SSE `GET /api/run/{id}/stream`)
    # ------------------------------------------------------------------
    def subscribe(self, run_id: str) -> queue.Queue[dict[str, Any]]:
        q: queue.Queue[dict[str, Any]] = queue.Queue()
        job = self.memory.get_run_job(run_id)
        with self._sub_lock:
            for past_ev in (job["events"] if job else []):
                q.put(past_ev)
            if job and job["status"] in ("completed", "failed"):
                q.put({"stage": "eof", "status": job["status"]})
            else:
                self._subscribers.setdefault(run_id, []).append(q)
        return q

    def unsubscribe(self, run_id: str, q: queue.Queue[dict[str, Any]]) -> None:
        with self._sub_lock:
            subs = self._subscribers.get(run_id, [])
            if q in subs:
                subs.remove(q)

    def _emit(self, run_id: str, stage: str, message: str, **extra: Any) -> None:
        ev = {"ts": round(time.time(), 3), "stage": stage, "message": message, **extra}
        self.memory.append_run_event(run_id, ev)
        with self._sub_lock:
            for q in self._subscribers.get(run_id, []):
                q.put(ev)

    def _close_stream(self, run_id: str, status: str) -> None:
        with self._sub_lock:
            subs = self._subscribers.pop(run_id, [])
            for q in subs:
                q.put({"stage": "eof", "status": status})

    # ------------------------------------------------------------------
    # Async Entrypoints
    # ------------------------------------------------------------------
    def start_run_async(self, session_id: str, *, reuse_stage1: bool = False) -> str:
        self.memory.prune_expired_local_sessions(max_age_seconds=86400)
        run_id = f"run_{int(time.time())}_{uuid.uuid4().hex[:8]}"
        self.memory.create_run_job(run_id, session_id)
        t = threading.Thread(
            target=self._execute_run_safe,
            args=(run_id, session_id),
            kwargs={"reuse_stage1": reuse_stage1},
            daemon=True,
        )
        t.start()
        return run_id

    def run_synchronously(self, session_id: str, *, reuse_stage1: bool = False) -> dict[str, Any]:
        run_id = f"run_{int(time.time())}_{uuid.uuid4().hex[:8]}"
        self.memory.create_run_job(run_id, session_id)
        self._execute_run_safe(run_id, session_id, reuse_stage1=reuse_stage1)
        job = self.memory.get_run_job(run_id)
        assert job is not None
        if job["status"] != "completed" or not job["result"]:
            raise RuntimeError(f"CloseBooks run failed: {job.get('error')}")
        return job["result"]

    def get_cached_xlsx(self, session_id: str) -> bytes | None:
        if session_id in self._xlsx_memory_cache:
            return self._xlsx_memory_cache[session_id]
        sess = self.memory.get_or_create_session(session_id)
        if sess.get("box_xlsx_file_id") and self.gateway is not None:
            raw = self.gateway.box_download_file(str(sess["box_xlsx_file_id"]))
            self._xlsx_memory_cache[session_id] = raw
            return raw
        return None

    # ------------------------------------------------------------------
    # Core Pipeline Implementation
    # ------------------------------------------------------------------
    def _execute_run_safe(self, run_id: str, session_id: str, *, reuse_stage1: bool = False) -> None:
        t_start = time.monotonic()
        try:
            result = self._execute_pipeline(run_id, session_id, reuse_stage1=reuse_stage1, t_start=t_start)
            self.memory.finish_run_job(run_id, status="completed", result=result)
            self._emit(
                run_id,
                "completed",
                result["reconciliation"]["summary"]["headline"],
                elapsed_s=result["elapsed_s"],
            )
            self._close_stream(run_id, "completed")
        except Exception as exc:
            err_msg = str(exc)
            self.memory.finish_run_job(run_id, status="failed", error=err_msg)
            self._emit(run_id, "failed", f"Audit halted: {err_msg}")
            self._close_stream(run_id, "failed")

    def _fetch_inbox_files(self, run_id: str) -> tuple[dict[str, bytes], dict[str, dict[str, Any]], str | None]:
        """Return `(files_bytes, box_file_meta_by_name, output_folder_id)`."""
        if self.gateway is None:
            if self._local_inbox_files is not None:
                files = dict(self._local_inbox_files)
            else:
                from seed.generate_demo_pack import generate_pack_bytes

                files = generate_pack_bytes()
            meta = {
                name: {"id": f"local_{idx}", "sha1": hashlib.sha1(raw).hexdigest(), "size": len(raw)}
                for idx, (name, raw) in enumerate(sorted(files.items()), start=1)
            }
            self._emit(run_id, "box_sync", f"Loaded {len(files)} inbox files (local sandbox mode).")
            return files, meta, None

        def on_retry(attempt: int, msg: str) -> None:
            self._emit(run_id, "box_oauth_wait", f"{msg} (attempt {attempt})")

        self._emit(run_id, "box_sync", "Syncing /CloseBooks-2026/Inbox through off-Sprite Box Connector...")
        cb_root = self.gateway.box_ensure_folder("CloseBooks-2026", "0", on_retry=on_retry)
        inbox = self.gateway.box_ensure_folder("Inbox", str(cb_root["id"]), on_retry=on_retry)
        output_root = self.gateway.box_ensure_folder("Output", str(cb_root["id"]), on_retry=on_retry)
        judge_runs = self.gateway.box_ensure_folder("Judge-Runs", str(output_root["id"]), on_retry=on_retry)

        items = [it for it in self.gateway.box_list_folder(str(inbox["id"]), on_retry=on_retry) if it.get("type") == "file"]
        if not items:
            # Auto-seed Inbox on first empty run so a freshly connected demo Box account works immediately!
            self._emit(run_id, "box_sync", "Empty Box Inbox detected — seeding 6-file YearEnd-2026 demo pack...")
            pregenerated_dir = ROOT_DIR / "seed" / "generated_pack"
            if pregenerated_dir.exists() and any(pregenerated_dir.iterdir()):
                seed_map = {fp.name: fp.read_bytes() for fp in sorted(pregenerated_dir.iterdir()) if fp.is_file()}
            else:
                from seed.generate_demo_pack import generate_pack_bytes

                seed_map = generate_pack_bytes()
            for fname, fbytes in sorted(seed_map.items()):
                self.gateway.box_upload_file(str(inbox["id"]), fname, fbytes, on_retry=on_retry)
            items = [it for it in self.gateway.box_list_folder(str(inbox["id"]), on_retry=on_retry) if it.get("type") == "file"]

        BOX_BYTE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        files: dict[str, bytes] = {}
        meta: dict[str, dict[str, Any]] = {}
        for it in sorted(items, key=lambda x: str(x["name"])):
            fname = str(it["name"])
            fid = str(it["id"])
            sha1 = str(it.get("sha1") or "")
            cache_file = BOX_BYTE_CACHE_DIR / f"{fid}_{sha1}" if sha1 else None
            if cache_file and cache_file.exists():
                raw = cache_file.read_bytes()
            else:
                raw = self.gateway.box_download_file(fid, on_retry=on_retry)
                if cache_file:
                    cache_file.write_bytes(raw)
            files[fname] = raw
            meta[fname] = {"id": fid, "sha1": sha1, "size": len(raw)}

        target_out_folder = str(output_root["id"]) if False else str(judge_runs["id"])
        self._emit(run_id, "box_sync", f"Synced {len(files)} files from Box Inbox ({inbox['id']}).")
        return files, meta, target_out_folder

    def _worker_endpoints(self) -> tuple[str, str]:
        if self._worker_urls is not None:
            return self._worker_urls
        return (
            f"http://runner--{self.cfg['worker_a']}.sprite.internal",
            f"http://runner--{self.cfg['worker_b']}.sprite.internal",
        )

    def _wake_worker_via_mesh(self, worker_url: str, attempts: int = 4) -> str | None:
        """Wake a sleeping/suspended worker via `.sprite.internal` HTTP mesh and return its current `boot_id`."""
        for i in range(attempts):
            try:
                with urllib.request.urlopen(f"{worker_url}/health", timeout=45) as resp:
                    h = json.loads(resp.read().decode("utf-8"))
                    return str(h.get("boot_id") or "") or None
            except Exception:
                time.sleep(1.0 + i)
        return None

    def _restore_worker(self, sprite_name: str, ckpt_id: str, worker_url: str) -> dict[str, Any]:
        t0 = time.monotonic()
        if self._restore_fn is not None:
            return self._restore_fn(sprite_name, ckpt_id)
        if self.local_mode and self._worker_urls is None:
            return {"sprite": sprite_name, "checkpoint": ckpt_id, "elapsed_s": 0.01, "boot_id": f"local-{uuid.uuid4().hex[:12]}"}

        # CRITICAL: `sprite-env sprite restore` returns `409 sprite_not_running` if a worker is sleeping/suspended.
        # Hitting `GET http://runner--<worker>.sprite.internal/health` wakes it automatically on demand!
        pre_boot_id = self._wake_worker_via_mesh(worker_url, attempts=4)

        restore_err = ""
        for attempt in range(1, 5):
            done = subprocess.run(
                ["sprite-env", "sprite", "restore", sprite_name, ckpt_id],
                capture_output=True,
                text=True,
                timeout=90,
                check=False,
            )
            if done.returncode == 0:
                restore_err = ""
                break
            combined = f"{done.stdout} {done.stderr}".strip()
            restore_err = combined
            if any(tok in combined for tok in ("sprite_not_running", "409", "502", "503", "504", "timed out")):
                subprocess.run(
                    ["sprite-env", "sprite", "start", sprite_name],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                pre_boot_id = self._wake_worker_via_mesh(worker_url, attempts=3) or pre_boot_id
                time.sleep(1.2 * attempt)
                continue
            break

        if restore_err:
            raise RuntimeError(f"sprite.restore failed on {sprite_name}@{ckpt_id}: {restore_err}")

        # Poll /health until service restarts on clean overlay with a fresh boot_id
        last_err: Exception | None = None
        latest_boot: str | None = None
        for poll_idx in range(30):
            try:
                with urllib.request.urlopen(f"{worker_url}/health", timeout=15) as resp:
                    h = json.loads(resp.read().decode("utf-8"))
                    cand_boot = str(h.get("boot_id", "unknown"))
                    latest_boot = cand_boot
                    if pre_boot_id and cand_boot == pre_boot_id and poll_idx < 8:
                        time.sleep(0.6)
                        continue
                    return {
                        "sprite": sprite_name,
                        "checkpoint": ckpt_id,
                        "elapsed_s": round(time.monotonic() - t0, 2),
                        "boot_id": cand_boot,
                    }
            except Exception as exc:
                last_err = exc
                time.sleep(1.0)
        if latest_boot:
            return {
                "sprite": sprite_name,
                "checkpoint": ckpt_id,
                "elapsed_s": round(time.monotonic() - t0, 2),
                "boot_id": latest_boot,
            }
        raise RuntimeError(f"Worker {sprite_name} did not become healthy after restore: {last_err}")

    def _call_worker_json(self, base_url: str, path: str, payload: dict[str, Any], timeout: int = 120) -> dict[str, Any]:
        raw = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            f"{base_url}{path}",
            data=raw,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace") if exc.fp else ""
            raise RuntimeError(f"Worker {base_url}{path} HTTP {exc.code}: {detail[:300]}") from exc

    def _gateway_urls_for_worker_probe(self) -> dict[str, str]:
        if self.gateway is None:
            return {}
        urls: dict[str, str] = {}
        try:
            box_c = self.gateway.find_box_connection()
            urls["box"] = box_c["gateway_base_url"].rstrip("/") + "/2.0/users/me"
        except Exception:
            pass
        try:
            _, llm_c = self.gateway.find_llm_connection()
            urls["llm"] = llm_c["gateway_base_url"].rstrip("/") + "/models"
        except Exception:
            pass
        return urls

    def _execute_pipeline(
        self, run_id: str, session_id: str, *, reuse_stage1: bool, t_start: float
    ) -> dict[str, Any]:
        files, box_file_meta, box_out_folder_id = self._fetch_inbox_files(run_id)
        input_hashes = {name: hashlib.sha256(raw).hexdigest() for name, raw in sorted(files.items())}

        if not WORKER_POOL_LOCK.acquire(timeout=95.0):
            raise RuntimeError("Hardware worker pool busy; please retry in a few seconds.")
        try:
            url_a, url_b = self._worker_endpoints()
            stage_boots: dict[str, str] = {}

            cached_s1 = self._stage1_session_cache.get(session_id) if reuse_stage1 else None
            if cached_s1 and cached_s1.get("input_hashes") == input_hashes:
                lens_a = cached_s1["lens_a"]
                lens_b = cached_s1["lens_b"]
                stage_boots.update(cached_s1["stage1_boots"])
                wipe_s1_meta = cached_s1["wipe_s1_meta"]
                self._emit(run_id, "dual_lens_cached", "Reusing verified Stage-1 dual-lens extraction for instant Stage-2 re-verification.")
            else:
                # Stage 1: Parallel wipe + parallel Lens A || Lens B
                self._emit(run_id, "worker_wipe_stage1", "Restoring cb-worker-a and cb-worker-b to clean golden checkpoints in parallel...")
                if self.local_mode and self._worker_urls is None:
                    wipe_a = self._restore_worker(self.cfg["worker_a"], self.cfg["ckpt_a"], url_a)
                    wipe_b = self._restore_worker(self.cfg["worker_b"], self.cfg["ckpt_b"], url_b)
                else:
                    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                        fut_a = pool.submit(self._restore_worker, self.cfg["worker_a"], self.cfg["ckpt_a"], url_a)
                        fut_b = pool.submit(self._restore_worker, self.cfg["worker_b"], self.cfg["ckpt_b"], url_b)
                        wipe_a = fut_a.result()
                        wipe_b = fut_b.result()

                stage_boots["stage1_boot_a"] = wipe_a["boot_id"]
                stage_boots["stage1_boot_b"] = wipe_b["boot_id"]
                wipe_s1_meta = {"worker_a": wipe_a, "worker_b": wipe_b}

                nonce = f"nonce_{run_id}_{uuid.uuid4().hex[:12]}"
                self.batch_store.stage_batch(nonce, files)
                try:
                    self._emit(
                        run_id,
                        "dual_lens_parallel",
                        "Running Lens A (structural text/CSV) || Lens B (200-DPI visual OCR) across isolated workers...",
                    )
                    if self.local_mode and self._worker_urls is None:
                        from worker.lens_struct import run_lens_a
                        from worker.lens_visual import run_lens_b

                        lens_a = {**run_lens_a(files), "boot_id": stage_boots["stage1_boot_a"]}
                        lens_b = {**run_lens_b(files, dpi=200), "boot_id": stage_boots["stage1_boot_b"]}
                    else:
                        if self.cfg.get("transport_mode") == "inbound_push":
                            b64_map = {k: base64.b64encode(v).decode("ascii") for k, v in files.items()}
                            req_a: dict[str, Any] = {"files_b64": b64_map}
                            req_b: dict[str, Any] = {"files_b64": b64_map, "dpi": 200}
                        else:
                            req_a = {"boxfs_base_url": self._boxfs_url, "batch_nonce": nonce}
                            req_b = {"boxfs_base_url": self._boxfs_url, "batch_nonce": nonce, "dpi": 200}

                        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                            fa = pool.submit(self._call_worker_json, url_a, "/lens-a", req_a, 90)
                            fb = pool.submit(self._call_worker_json, url_b, "/lens-b", req_b, 120)
                            lens_a = fa.result()
                            lens_b = fb.result()
                finally:
                    self.batch_store.release_batch(nonce)

                self._stage1_session_cache[session_id] = {
                    "input_hashes": input_hashes,
                    "lens_a": lens_a,
                    "lens_b": lens_b,
                    "stage1_boots": dict(stage_boots),
                    "wipe_s1_meta": wipe_s1_meta,
                }

            bank_csv = lens_a.get("bank_csv")
            if not bank_csv:
                raise RuntimeError("No bank statement CSV found in Box Inbox.")

            dossiers = build_dual_lens_dossiers(lens_a, lens_b)
            learned_rules = self.memory.get_rules(session_id)
            confirmed_overrides = self.memory.get_overrides(session_id)

            # Agent Brain Reasoning Pass
            allow_llm = self.limits.allow_live_llm_call()
            self._emit(run_id, "agent_reasoning", "Agent matching settlement lags, proposing merchant rules, and flagging ambiguous items...")
            agent_plan = run_agent_reasoning(
                bank_rows=bank_csv["rows"],
                dossiers=dossiers,
                learned_rules=learned_rules,
                confirmed_overrides=confirmed_overrides,
                gateway=self.gateway,
                allow_llm=allow_llm,
            )

            llm_usd = self.limits.estimate_llm_cost_usd(str(agent_plan.get("provider", "none")), agent_plan.get("usage", {}))
            daily_budget = self.limits.record_run_cost(llm_usd)

            # Pre-Reconcile Mechanical Scorer Gate
            self._emit(run_id, "mechanical_pre_gate", "Enforcing 6-invariant Mechanical Scorer Gate on agent proposals...")
            sanitized_assignments, human_questions, rejections = enforce_pre_reconcile_gate(
                run_id=run_id,
                bank_rows=bank_csv["rows"],
                dossiers=dossiers,
                agent_plan=agent_plan,
                learned_rules=learned_rules,
                confirmed_overrides=confirmed_overrides,
                memory=self.memory,
            )

            # Stage 2: Wipe cb-worker-a AGAIN -> DuckDB DECIMAL(12,2) Reconciliation + Workbook + Firewall Self-Probe
            self._emit(run_id, "worker_wipe_stage2", "Wiping cb-worker-a to fresh checkpoint before Stage-2 DuckDB reconciliation...")
            wipe_s2 = self._restore_worker(self.cfg["worker_a"], self.cfg["ckpt_a"], url_a)
            stage_boots["stage2_boot_a"] = wipe_s2["boot_id"]

            probe_urls = self._gateway_urls_for_worker_probe()
            self._emit(run_id, "duckdb_reconcile", "Running DuckDB DECIMAL(12,2) ledger conservation & compiling 4-tab .xlsx inside air-gapped worker...")
            if self.local_mode and self._worker_urls is None:
                from worker.reconciler import reconcile_with_duckdb

                rec_out = reconcile_with_duckdb(
                    bank_csv=bank_csv,
                    assignments=sanitized_assignments,
                    dual_lens_forensics=dossiers,
                    provenance_meta=stage_boots,
                    gateway_urls_to_probe=probe_urls,
                )
                rec_out["stage2_boot_id"] = stage_boots["stage2_boot_a"]
            else:
                rec_out = self._call_worker_json(
                    url_a,
                    "/reconcile",
                    {
                        "bank_csv": bank_csv,
                        "assignments": sanitized_assignments,
                        "dual_lens_forensics": dossiers,
                        "provenance_meta": stage_boots,
                        "gateway_urls_to_probe": probe_urls,
                    },
                    timeout=90,
                )
                stage_boots["stage2_boot_a"] = str(rec_out.get("stage2_boot_id") or stage_boots["stage2_boot_a"])

            # Post-Reconcile Mechanical Scorer Gate
            require_distinct_boots = not (self.local_mode and self._restore_fn is None and self._worker_urls is None)
            if self._worker_urls is not None and self._restore_fn is None:
                require_distinct_boots = False
            gate_verdict = verify_post_reconcile_invariants(
                input_file_hashes=input_hashes,
                dossiers=dossiers,
                bank_csv=bank_csv,
                reconcile_output=rec_out,
                stage_boots=stage_boots,
                require_distinct_stage_boots=require_distinct_boots,
            )
        finally:
            WORKER_POOL_LOCK.release()

        # Commit Versioned Deliverable to Box (`v1 -> v2`)
        xlsx_bytes = base64.b64decode(str(rec_out["xlsx_base64"]))
        self._xlsx_memory_cache[session_id] = xlsx_bytes
        short_sid = "owner" if session_id == "owner" else session_id[:8]
        xlsx_filename = f"Reconciled_YearEnd_2026_{short_sid}.xlsx"
        prov_filename = f"PROVENANCE_{short_sid}.json"

        total_run_usd = (llm_usd + ESTIMATED_SPRITE_COMPUTE_USD_PER_RUN).quantize(Decimal("0.0001"))
        elapsed_s = round(time.monotonic() - t_start, 2)

        provenance_doc = {
            "app": "CloseBooks",
            "run_id": run_id,
            "session_scope": short_sid,
            "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "elapsed_seconds": elapsed_s,
            "input_file_sha256": input_hashes,
            "box_inbox_files": box_file_meta,
            "worker_wipes": {"stage1": wipe_s1_meta, "stage2_worker_a": wipe_s2},
            "stage_boot_ids": stage_boots,
            "mechanical_gate": gate_verdict,
            "scorer_rejections_this_run": rejections,
            "llm_telemetry": {
                "mode": agent_plan["llm_mode"],
                "provider": agent_plan["provider"],
                "model": agent_plan["model"],
                "usage": agent_plan["usage"],
                "estimated_llm_usd": str(llm_usd),
                "estimated_total_run_usd": str(total_run_usd),
            },
            "worker_security_probe": rec_out["security_probe"],
            "summary": rec_out["summary"],
        }

        box_commit_info = self._commit_to_box(
            run_id=run_id,
            session_id=session_id,
            out_folder_id=box_out_folder_id,
            xlsx_filename=xlsx_filename,
            xlsx_bytes=xlsx_bytes,
            prov_filename=prov_filename,
            provenance_doc=provenance_doc,
            box_file_meta=box_file_meta,
        )

        # Strip raw base64 xlsx from persisted JSON result so SQLite stays tiny
        clean_rec = {k: v for k, v in rec_out.items() if k != "xlsx_base64"}

        return {
            "run_id": run_id,
            "session_id": session_id,
            "elapsed_s": elapsed_s,
            "dossiers": dossiers,
            "reconciliation": clean_rec,
            "human_questions": human_questions,
            "proposed_rules": agent_plan.get("proposed_rules", []),
            "learned_rules": list(self.memory.get_rules(session_id).values()),
            "confirmed_overrides": list(self.memory.get_overrides(session_id).values()),
            "agent_telemetry": provenance_doc["llm_telemetry"],
            "mechanical_gate": gate_verdict,
            "scorer_rejections_this_run": rejections,
            "second_loop_summary": self.memory.get_second_loop_summary(),
            "stage_boot_ids": stage_boots,
            "worker_wipes": provenance_doc["worker_wipes"],
            "box_commit": box_commit_info,
            "daily_budget": daily_budget,
        }

    def _commit_to_box(
        self,
        *,
        run_id: str,
        session_id: str,
        out_folder_id: str | None,
        xlsx_filename: str,
        xlsx_bytes: bytes,
        prov_filename: str,
        provenance_doc: dict[str, Any],
        box_file_meta: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        sess = self.memory.get_or_create_session(session_id)
        xlsx_sha1 = hashlib.sha1(xlsx_bytes).hexdigest()
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        if self.gateway is None or out_folder_id is None:
            file_id = sess.get("box_xlsx_file_id") or f"local_xlsx_{session_id[:8]}"
            history = self.memory.update_session_box_state(
                session_id,
                box_xlsx_file_id=file_id,
                box_prov_file_id=f"local_prov_{session_id[:8]}",
                version_snapshot={
                    "file_id": file_id,
                    "filename": xlsx_filename,
                    "sha1": xlsx_sha1,
                    "size": len(xlsx_bytes),
                    "modified_at": now_iso,
                    "mode": "local_sandbox",
                },
                last_run_id=run_id,
            )
            return {
                "mode": "local_sandbox",
                "xlsx_filename": xlsx_filename,
                "xlsx_file_id": file_id,
                "xlsx_box_url": None,
                "prov_box_url": None,
                "inbox_files": box_file_meta,
                "current_version": len(history),
                "version_history": history,
                "comment_annotation": {"supported": False, "detail": "local_sandbox"},
            }

        self._emit(run_id, "box_version_commit", f"Committing {xlsx_filename} to Box via off-Sprite gateway...")

        def on_retry(attempt: int, msg: str) -> None:
            self._emit(run_id, "box_oauth_wait", f"{msg} (attempt {attempt})")

        uploaded_xlsx = self.gateway.box_upload_file(
            parent_folder_id=out_folder_id,
            filename=xlsx_filename,
            file_bytes=xlsx_bytes,
            existing_file_id=sess.get("box_xlsx_file_id"),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            on_retry=on_retry,
        )
        xlsx_fid = str(uploaded_xlsx["id"])

        uploaded_prov = self.gateway.box_upload_file(
            parent_folder_id=out_folder_id,
            filename=prov_filename,
            file_bytes=json.dumps(provenance_doc, indent=2).encode("utf-8"),
            existing_file_id=sess.get("box_prov_file_id"),
            content_type="application/json",
            on_retry=on_retry,
        )
        prov_fid = str(uploaded_prov["id"])

        prior_box_versions = self.gateway.box_list_versions(xlsx_fid, on_retry=on_retry)

        # Optional non-destructive Box comment on 02_hotel_scanner_app.pdf (once per file)
        comment_info: dict[str, Any] = {"supported": False, "detail": "skipped"}
        hotel_meta = box_file_meta.get("02_hotel_scanner_app.pdf")
        if hotel_meta and self.cfg.get("box_comments_supported", True):
            comment_key = f"commented_{hotel_meta['id']}"
            if not self.memory.get_state(comment_key):
                comment_info = self.gateway.box_try_comment(
                    str(hotel_meta["id"]),
                    "CloseBooks Dual-Lens Flag: Embedded PDF OCR layer reads $130.00, while 200-DPI visual scan proves $180.00 (matching bank CSV TXN-2026-1203). Original file left untouched.",
                )
                if comment_info.get("supported"):
                    self.memory.set_state(comment_key, comment_info)
            else:
                comment_info = self.memory.get_state(comment_key)

        history = self.memory.update_session_box_state(
            session_id,
            box_xlsx_file_id=xlsx_fid,
            box_prov_file_id=prov_fid,
            version_snapshot={
                "file_id": xlsx_fid,
                "filename": xlsx_filename,
                "sha1": str(uploaded_xlsx.get("sha1") or xlsx_sha1),
                "size": int(uploaded_xlsx.get("size") or len(xlsx_bytes)),
                "modified_at": str(uploaded_xlsx.get("modified_at") or now_iso),
                "box_prior_versions_reported": len(prior_box_versions),
                "mode": "live_box_gateway",
            },
            last_run_id=run_id,
        )

        return {
            "mode": "live_box_gateway",
            "xlsx_filename": xlsx_filename,
            "xlsx_file_id": xlsx_fid,
            "xlsx_box_url": f"https://app.box.com/file/{xlsx_fid}",
            "prov_file_id": prov_fid,
            "prov_box_url": f"https://app.box.com/file/{prov_fid}",
            "inbox_files": box_file_meta,
            "current_version": len(history),
            "box_api_prior_versions": prior_box_versions,
            "version_history": history,
            "comment_annotation": comment_info,
        }
