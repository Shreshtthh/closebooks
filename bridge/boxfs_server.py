"""Internal-only read-only Box snapshot service (`boxfs` on port 8081).

Exposes staged per-run file batches at:
  GET /health
  GET /batch/<nonce>/manifest.json
  GET /batch/<nonce>/files/<filename>

Accessible ONLY to Sprites granted the `boxfs` service (`http://boxfs--cb-bridge.sprite.internal`).
Workers cannot list arbitrary nonces, write, or traverse outside a staged batch.
"""
from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import shutil
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote

_NONCE_RE = re.compile(r"^[a-zA-Z0-9_-]{16,96}$")
DEFAULT_STAGE_ROOT = Path(os.environ.get("CLOSEBOOKS_BOXFS_DIR", "/tmp/closebooks_boxfs_batches"))


class BatchStore:
    """Cross-process filesystem-backed read-only batch staging store with TTL cleanup.

    Shared seamlessly across `bridge.server` (:8080), `bridge.cli_cron`, and `bridge.boxfs_server` (:8081).
    """

    def __init__(self, ttl_seconds: int = 900, root_dir: Path | str | None = None) -> None:
        self._ttl = ttl_seconds
        self._lock = threading.Lock()
        self._root = Path(root_dir) if root_dir is not None else DEFAULT_STAGE_ROOT
        self._root.mkdir(parents=True, exist_ok=True)

    def _valid_nonce_dir(self, nonce: str) -> Path | None:
        if not nonce or not _NONCE_RE.match(nonce):
            return None
        cand = (self._root / nonce).resolve()
        if cand.parent != self._root.resolve():
            return None
        return cand

    def stage_batch(self, nonce: str, files: dict[str, bytes]) -> dict[str, Any]:
        batch_dir = self._valid_nonce_dir(nonce)
        if batch_dir is None:
            raise ValueError("Batch nonce must be 16-96 URL-safe alphanumeric/underscore/hyphen chars")

        manifest: list[dict[str, Any]] = []
        clean_files: dict[str, bytes] = {}
        for raw_name, payload in sorted(files.items()):
            safe_name = posixpath.basename(raw_name.strip())
            if not safe_name or safe_name in (".", "..") or safe_name != raw_name.strip():
                raise ValueError(f"Unsafe filename rejected by boxfs: {raw_name!r}")
            clean_files[safe_name] = payload
            manifest.append(
                {
                    "name": safe_name,
                    "size": len(payload),
                    "sha256": hashlib.sha256(payload).hexdigest(),
                }
            )

        with self._lock:
            self._prune_locked()
            files_subdir = batch_dir / "files"
            files_subdir.mkdir(parents=True, exist_ok=True)
            for safe_name, payload in clean_files.items():
                (files_subdir / safe_name).write_bytes(payload)
            meta = {"created_at": time.time(), "manifest": manifest}
            (batch_dir / "manifest.json").write_text(json.dumps(meta), encoding="utf-8")

        return {"nonce": nonce, "file_count": len(manifest), "manifest": manifest}

    def release_batch(self, nonce: str) -> None:
        batch_dir = self._valid_nonce_dir(nonce)
        if batch_dir is None:
            return
        with self._lock:
            shutil.rmtree(batch_dir, ignore_errors=True)

    def get_manifest(self, nonce: str) -> list[dict[str, Any]] | None:
        batch_dir = self._valid_nonce_dir(nonce)
        if batch_dir is None:
            return None
        with self._lock:
            self._prune_locked()
            mfile = batch_dir / "manifest.json"
            if not mfile.is_file():
                return None
            try:
                data = json.loads(mfile.read_text(encoding="utf-8"))
                return list(data.get("manifest", []))
            except Exception:
                return None

    def get_file(self, nonce: str, filename: str) -> bytes | None:
        batch_dir = self._valid_nonce_dir(nonce)
        if batch_dir is None:
            return None
        safe_name = posixpath.basename(filename)
        if not safe_name or safe_name != filename or safe_name in (".", ".."):
            return None
        with self._lock:
            self._prune_locked()
            target = (batch_dir / "files" / safe_name).resolve()
            if target.parent != (batch_dir / "files").resolve() or not target.is_file():
                return None
            return target.read_bytes()

    def _prune_locked(self) -> None:
        cutoff = time.time() - self._ttl
        if not self._root.exists():
            return
        for entry in self._root.iterdir():
            if not entry.is_dir():
                continue
            mfile = entry / "manifest.json"
            try:
                created = json.loads(mfile.read_text(encoding="utf-8")).get("created_at", 0) if mfile.exists() else entry.stat().st_mtime
                if float(created) < cutoff:
                    shutil.rmtree(entry, ignore_errors=True)
            except Exception:
                pass


GLOBAL_BATCH_STORE = BatchStore()


def make_boxfs_handler(store: BatchStore = GLOBAL_BATCH_STORE) -> type[BaseHTTPRequestHandler]:
    class BoxFSHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:  # quiet unless error
            return

        def _send_json(self, code: int, obj: Any) -> None:
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            path = unquote(self.path.split("?", 1)[0])
            if path == "/health":
                self._send_json(200, {"ok": True, "service": "boxfs", "mode": "read_only"})
                return

            parts = [p for p in path.split("/") if p]
            if len(parts) == 3 and parts[0] == "batch" and parts[2] == "manifest.json":
                manifest = store.get_manifest(parts[1])
                if manifest is None:
                    self._send_json(404, {"error": "batch_not_found"})
                    return
                self._send_json(200, {"files": manifest})
                return

            if len(parts) == 4 and parts[0] == "batch" and parts[2] == "files":
                raw = store.get_file(parts[1], parts[3])
                if raw is None:
                    self._send_json(404, {"error": "file_not_found"})
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return

            self._send_json(404, {"error": "not_found"})

    return BoxFSHandler


def serve_boxfs(host: str = "0.0.0.0", port: int | None = None) -> None:
    listen_port = port or int(os.environ.get("CLOSEBOOKS_BOXFS_PORT", "8081"))
    server = ThreadingHTTPServer((host, listen_port), make_boxfs_handler())
    server.serve_forever()


if __name__ == "__main__":
    serve_boxfs()
