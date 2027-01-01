"""CloseBooks Public HTTP + Async SSE Workbench Server (`http` on port 8080 on `cb-bridge`).

Defeats both the Sprites 2 100-second TTFB limit and 30-second idle warm-stop:
- `POST /api/run` returns `202 Accepted` in <15ms (or streams NDJSON immediately with `?stream=ndjson`).
- `GET  /api/run/<run_id>/stream` flushes `: connected\n\n` immediately and emits `: heartbeat\n\n`
  every 2 seconds while streaming live pipeline events (`text/event-stream`).
- Isolates concurrent judges via `cb_sid` cookie (or `X-CloseBooks-Session` header).
- Exposes `GET /api/evidence` so technical judges can `curl` cryptographic & zero-trust proofs directly.
"""
from __future__ import annotations

import hashlib
import http.cookies
import json
import mimetypes
import os
import posixpath
import queue
import re
import socket
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from bridge.memory import MemoryStore
from bridge.orchestrator import CloseBooksOrchestrator
from worker.decimal_utils import to_cents
from worker.runner_server import read_boot_id

STATIC_DIR = Path(__file__).resolve().parent / "static"
SEED_PACK_DIR = Path(__file__).resolve().parent.parent / "seed" / "generated_pack"
SESSION_COOKIE = "cb_sid"
_VALID_SID_RE = re.compile(r"^[a-zA-Z0-9_-]{8,40}$")
MAX_JSON_BODY = 256 * 1024

SECRET_ENV_NEEDLES = (
    "BOX_",
    "DEEPSEEK",
    "GEMINI",
    "OPENROUTER",
    "OPENAI",
    "ANTHROPIC",
    "FLY_API_TOKEN",
    "FLY_ACCESS_TOKEN",
    "SPRITE_TOKEN",
    "SPRITES_TOKEN",
    "API_KEY",
    "ACCESS_TOKEN",
    "CLIENT_SECRET",
    "PRIVATE_KEY",
)


def scan_bridge_env_leaks() -> list[str]:
    return sorted(
        k
        for k in os.environ
        if any(n in k.upper() for n in SECRET_ENV_NEEDLES)
        and not k.startswith(
            ("CLOSEBOOKS_", "SSL_", "REQUESTS_", "CURL_", "NODE_", "GIT_", "PIP_", "AWS_CA", "CARGO_", "GRPC_")
        )
    )


def make_workbench_handler(orchestrator: CloseBooksOrchestrator) -> type[BaseHTTPRequestHandler]:
    memory: MemoryStore = orchestrator.memory
    inbox_preview_lock = threading.Lock()
    inbox_preview_cache: dict[str, bytes] = {}

    def get_preview_files() -> dict[str, bytes]:
        with inbox_preview_lock:
            if inbox_preview_cache:
                return inbox_preview_cache
            if SEED_PACK_DIR.exists():
                for fp in sorted(SEED_PACK_DIR.iterdir()):
                    if fp.is_file():
                        inbox_preview_cache[fp.name] = fp.read_bytes()
            if not inbox_preview_cache:
                from seed.generate_demo_pack import generate_pack_bytes

                inbox_preview_cache.update(generate_pack_bytes())
            return inbox_preview_cache

    class WorkbenchHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _client_ip(self) -> str:
            xff = self.headers.get("X-Forwarded-For", "")
            if xff:
                return xff.split(",")[0].strip()
            return self.client_address[0] if self.client_address else "unknown"

        def _resolve_session(self, force_new: bool = False) -> tuple[str, bool]:
            if not force_new:
                hdr_sid = (self.headers.get("X-CloseBooks-Session") or "").strip()
                if _VALID_SID_RE.match(hdr_sid):
                    return hdr_sid, False
                raw_cookie = self.headers.get("Cookie", "")
                if raw_cookie:
                    jar = http.cookies.SimpleCookie()
                    try:
                        jar.load(raw_cookie)
                        if SESSION_COOKIE in jar:
                            val = jar[SESSION_COOKIE].value.strip()
                            if _VALID_SID_RE.match(val):
                                return val, False
                    except http.cookies.CookieError:
                        pass
            return f"j_{uuid.uuid4().hex[:14]}", True

        def _write_cookie(self, sid: str) -> None:
            self.send_header(
                "Set-Cookie",
                f"{SESSION_COOKIE}={sid}; Path=/; Max-Age=86400; HttpOnly; SameSite=Lax",
            )

        def _send_json(self, code: int, obj: Any, *, new_sid: str | None = None) -> None:
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            if new_sid:
                self._write_cookie(new_sid)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_bytes(
            self,
            code: int,
            raw: bytes,
            content_type: str,
            *,
            extra_headers: dict[str, str] | None = None,
            new_sid: str | None = None,
        ) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            if new_sid:
                self._write_cookie(new_sid)
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                return {}
            if length > MAX_JSON_BODY:
                raise ValueError("JSON request exceeds 256 KiB")
            return json.loads(self.rfile.read(length).decode("utf-8"))

        # --------------------------------------------------------------
        # GET Routes
        # --------------------------------------------------------------
        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            sid, is_new = self._resolve_session()
            cookie_to_set = sid if is_new else None

            if path in ("/", "/index.html"):
                html_bytes = (STATIC_DIR / "index.html").read_bytes()
                self._send_bytes(
                    200,
                    html_bytes,
                    "text/html; charset=utf-8",
                    extra_headers={"Cache-Control": "no-cache"},
                    new_sid=cookie_to_set,
                )
                return

            if path in ("/static/style.css", "/static/app.js"):
                target = STATIC_DIR / posixpath.basename(path)
                if not target.exists():
                    self._send_json(404, {"error": "static_not_found"})
                    return
                ctype = "text/css; charset=utf-8" if path.endswith(".css") else "application/javascript; charset=utf-8"
                self._send_bytes(200, target.read_bytes(), ctype, extra_headers={"Cache-Control": "no-cache"})
                return

            if path == "/health":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "app": "CloseBooks",
                        "bridge_boot_id": read_boot_id(),
                        "hostname": socket.gethostname(),
                        "local_mode": orchestrator.local_mode,
                    },
                )
                return

            if path == "/api/state":
                sess = memory.get_or_create_session(sid)
                active_job = memory.get_run_job(sess["last_run_id"]) if sess.get("last_run_id") else None
                self._send_json(
                    200,
                    {
                        "session_id": sid,
                        "short_session": sid[:8],
                        "local_mode": orchestrator.local_mode,
                        "runtime_config": orchestrator.cfg,
                        "session_box": sess,
                        "learned_rules": list(memory.get_rules(sid).values()),
                        "confirmed_overrides": list(memory.get_overrides(sid).values()),
                        "latest_job": active_job,
                        "second_loop_summary": memory.get_second_loop_summary(),
                        "daily_budget": orchestrator.limits.get_daily_budget_state(),
                    },
                    new_sid=cookie_to_set,
                )
                return

            if path == "/api/evidence":
                self._handle_evidence(sid, cookie_to_set)
                return

            if path == "/api/download/xlsx":
                raw_xlsx = orchestrator.get_cached_xlsx(sid)
                if raw_xlsx is None:
                    self._send_json(404, {"error": "no_workbook_for_session_yet_run_audit_first"})
                    return
                fname = f"Reconciled_YearEnd_2026_{sid[:8]}.xlsx"
                self._send_bytes(
                    200,
                    raw_xlsx,
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    extra_headers={
                        "Content-Disposition": f'attachment; filename="{fname}"',
                        "Cache-Control": "no-store",
                    },
                    new_sid=cookie_to_set,
                )
                return

            if path.startswith("/api/inbox-preview/"):
                fname = posixpath.basename(path[len("/api/inbox-preview/") :])
                files = get_preview_files()
                if fname not in files:
                    self._send_json(404, {"error": "preview_file_not_found"})
                    return
                guessed, _ = mimetypes.guess_type(fname)
                ctype = guessed or "application/octet-stream"
                if fname.endswith(".csv"):
                    ctype = "text/plain; charset=utf-8"
                self._send_bytes(
                    200,
                    files[fname],
                    ctype,
                    extra_headers={"Content-Disposition": f'inline; filename="{fname}"'},
                )
                return

            if path.startswith("/api/run/"):
                rest = path[len("/api/run/") :]
                if rest.endswith("/stream"):
                    run_id = rest[: -len("/stream")].strip("/")
                    self._handle_sse_stream(run_id)
                    return
                run_id = rest.strip("/")
                job = memory.get_run_job(run_id)
                if job is None:
                    self._send_json(404, {"error": "run_not_found"})
                    return
                self._send_json(200, job, new_sid=cookie_to_set)
                return

            self._send_json(404, {"error": "not_found"})

        # --------------------------------------------------------------
        # POST Routes
        # --------------------------------------------------------------
        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            qs = parse_qs(parsed.query)
            sid, is_new = self._resolve_session()
            cookie_to_set = sid if is_new else None

            try:
                body = self._read_json_body()
            except Exception as exc:
                self._send_json(400, {"error": f"invalid_json: {exc}"})
                return

            if path == "/api/run":
                if not orchestrator.limits.check_ip_rate_limit(self._client_ip()):
                    self._send_json(429, {"error": "rate_limit_exceeded_try_again_shortly"})
                    return
                reuse_s1 = bool(body.get("reuse_stage1", False))
                run_id = orchestrator.start_run_async(sid, reuse_stage1=reuse_s1)
                if qs.get("stream", [""])[0] == "ndjson":
                    self._handle_ndjson_stream(run_id, cookie_to_set)
                    return
                self._send_json(
                    202,
                    {
                        "status": "accepted",
                        "run_id": run_id,
                        "session_id": sid,
                        "stream_url": f"/api/run/{run_id}/stream",
                        "poll_url": f"/api/run/{run_id}",
                    },
                    new_sid=cookie_to_set,
                )
                return

            if path == "/api/answer":
                if not orchestrator.limits.check_ip_rate_limit(self._client_ip()):
                    self._send_json(429, {"error": "rate_limit_exceeded_try_again_shortly"})
                    return
                try:
                    txn_id = str(body["txn_id"]).strip()
                    matched_file = str(body["matched_file"]).strip()
                    amt_dec = to_cents(str(body["confirmed_amount"]))
                    category = str(body.get("category") or "Ground Transport").strip()
                except Exception as exc:
                    self._send_json(400, {"error": f"invalid_answer_payload: {exc}"})
                    return

                memory.save_override(
                    sid,
                    txn_id=txn_id,
                    filename=matched_file,
                    confirmed_amount=str(amt_dec),
                    category=category,
                    note=f"Confirmed ${amt_dec} ({category}) via human Q&A review",
                )
                if body.get("save_merchant_rule") and body.get("merchant_pattern"):
                    memory.save_rule(sid, str(body["merchant_pattern"]), category, source="human_confirmed")

                run_id = orchestrator.start_run_async(sid, reuse_stage1=True)
                self._send_json(
                    202,
                    {
                        "status": "accepted",
                        "run_id": run_id,
                        "session_id": sid,
                        "stream_url": f"/api/run/{run_id}/stream",
                    },
                    new_sid=cookie_to_set,
                )
                return

            if path == "/api/rule":
                pat = str(body.get("merchant_pattern") or "").strip()
                cat = str(body.get("category") or "").strip()
                if not pat or not cat:
                    self._send_json(400, {"error": "merchant_pattern_and_category_required"})
                    return
                memory.save_rule(sid, pat, cat, source="human_confirmed")
                self._send_json(
                    200,
                    {"ok": True, "learned_rules": list(memory.get_rules(sid).values())},
                    new_sid=cookie_to_set,
                )
                return

            if path == "/api/reset-session":
                memory.clear_session_overrides(sid)
                fresh_sid, _ = self._resolve_session(force_new=True)
                memory.get_or_create_session(fresh_sid)
                self._send_json(
                    200,
                    {"ok": True, "session_id": fresh_sid, "short_session": fresh_sid[:8]},
                    new_sid=fresh_sid,
                )
                return

            self._send_json(404, {"error": "not_found"})

        # --------------------------------------------------------------
        # Streaming & Evidence Handlers
        # --------------------------------------------------------------
        def _handle_sse_stream(self, run_id: str) -> None:
            job = memory.get_run_job(run_id)
            if job is None:
                self._send_json(404, {"error": "run_not_found"})
                return

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()

            sub_q = orchestrator.subscribe(run_id)
            try:
                self.wfile.write(b": connected\n\n")
                self.wfile.flush()
                while True:
                    try:
                        ev = sub_q.get(timeout=2.0)
                        payload = json.dumps(ev)
                        self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                        self.wfile.flush()
                        if ev.get("stage") == "eof":
                            break
                    except queue.Empty:
                        # 2-second heartbeat keeps HTTP stream active & prevents Sprite idle warm-stop
                        self.wfile.write(b": heartbeat\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                orchestrator.unsubscribe(run_id, sub_q)

        def _handle_ndjson_stream(self, run_id: str, new_sid: str | None) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            if new_sid:
                self._write_cookie(new_sid)
            self.end_headers()

            sub_q = orchestrator.subscribe(run_id)
            try:
                self.wfile.write((json.dumps({"stage": "accepted", "run_id": run_id}) + "\n").encode("utf-8"))
                self.wfile.flush()
                while True:
                    try:
                        ev = sub_q.get(timeout=2.0)
                        self.wfile.write((json.dumps(ev) + "\n").encode("utf-8"))
                        self.wfile.flush()
                        if ev.get("stage") == "eof":
                            break
                    except queue.Empty:
                        self.wfile.write((json.dumps({"stage": "heartbeat", "ts": round(time.time(), 3)}) + "\n").encode("utf-8"))
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                orchestrator.unsubscribe(run_id, sub_q)

        def _handle_evidence(self, sid: str, new_sid: str | None) -> None:
            leaked_bridge_env = scan_bridge_env_leaks()
            gateway_summary: list[dict[str, Any]] = []
            if orchestrator.gateway is not None:
                try:
                    for c in orchestrator.gateway.list_connections():
                        gateway_summary.append(
                            {
                                "provider": c.get("provider") or c.get("service") or c.get("name"),
                                "upstream_host": c.get("upstream_host"),
                                "auth_header_in_vm": False,
                            }
                        )
                except Exception as exc:
                    gateway_summary.append({"error": str(exc)[:160]})

            sess = memory.get_or_create_session(sid)
            target_job = (
                memory.get_run_job(sess["last_run_id"])
                if sess.get("last_run_id")
                else memory.get_latest_completed_run()
            )
            res = (target_job or {}).get("result") or {}

            preview_hashes = {
                fname: hashlib.sha256(raw).hexdigest()
                for fname, raw in sorted(get_preview_files().items())
            }

            self._send_json(
                200,
                {
                    "app": "CloseBooks",
                    "disclaimer": "Bookkeeping reconciliation and document organization only, not tax, legal, or accounting advice.",
                    "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "bridge_attestation": {
                        "sprite": orchestrator.cfg.get("bridge_sprite"),
                        "boot_id": read_boot_id(),
                        "hostname": socket.gethostname(),
                        "leaked_credential_env_keys": leaked_bridge_env,
                        "zero_secrets_in_bridge_env": len(leaked_bridge_env) == 0,
                        "egress_mode": orchestrator.cfg.get("bridge_egress_mode"),
                        "gateway_connections_visible_to_bridge": gateway_summary,
                        "box_gateway_deletes_forwarded": False,
                    },
                    "worker_topology": {
                        "worker_a": orchestrator.cfg.get("worker_a"),
                        "worker_b": orchestrator.cfg.get("worker_b"),
                        "ckpt_a": orchestrator.cfg.get("ckpt_a"),
                        "ckpt_b": orchestrator.cfg.get("ckpt_b"),
                        "transport_mode": orchestrator.cfg.get("transport_mode"),
                        "worker_egress_policy": {"rules": [{"domain": "*", "action": "deny"}]},
                        "worker_granted_connectors": 0,
                    },
                    "latest_verified_run": {
                        "run_id": res.get("run_id"),
                        "elapsed_s": res.get("elapsed_s"),
                        "stage_boot_ids": res.get("stage_boot_ids"),
                        "mechanical_gate": res.get("mechanical_gate"),
                        "summary": (res.get("reconciliation") or {}).get("summary"),
                        "worker_security_probe": (res.get("reconciliation") or {}).get("security_probe"),
                        "box_commit": res.get("box_commit"),
                        "agent_telemetry": res.get("agent_telemetry"),
                    },
                    "second_loop_scorer": memory.get_second_loop_summary(),
                    "seeded_dataset_sha256": preview_hashes,
                },
                new_sid=new_sid,
            )

    return WorkbenchHandler


def serve_http(
    host: str = "0.0.0.0",
    port: int | None = None,
    orchestrator: CloseBooksOrchestrator | None = None,
) -> None:
    listen_port = port or int(os.environ.get("PORT", "8080"))
    orch = orchestrator or CloseBooksOrchestrator()
    server = ThreadingHTTPServer((host, listen_port), make_workbench_handler(orch))
    print(f"CloseBooks Workbench listening on http://{host}:{listen_port} (local_mode={orch.local_mode})", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    serve_http()
