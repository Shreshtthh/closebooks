"""HTTP route dispatcher for `/lens-a`, `/lens-b`, and `/reconcile` on air-gapped workers.

Supports TWO batch-delivery transports seamlessly:
1. `boxfs_pull`: Worker fetches read-only staged files from `http://boxfs--cb-bridge.sprite.internal/batch/<nonce>/...`
2. `inbound_push`: Caller passes `{"files_b64": {"name": "..."}}` directly in the POST JSON body.
"""
from __future__ import annotations

import base64
import json
import urllib.parse
import urllib.request
from typing import Any

from worker.lens_struct import run_lens_a
from worker.lens_visual import run_lens_b
from worker.reconciler import reconcile_with_duckdb
from worker.runner_server import read_boot_id


def _load_batch_files(body: dict[str, Any]) -> dict[str, bytes]:
    if "files_b64" in body and isinstance(body["files_b64"], dict):
        return {str(k): base64.b64decode(v) for k, v in body["files_b64"].items()}

    boxfs_base = str(body.get("boxfs_base_url") or "").rstrip("/")
    nonce = str(body.get("batch_nonce") or "").strip()
    if not boxfs_base or not nonce:
        raise ValueError("Expected either `files_b64` or (`boxfs_base_url` + `batch_nonce`)")

    q_nonce = urllib.parse.quote(nonce, safe="")
    manifest_url = f"{boxfs_base}/batch/{q_nonce}/manifest.json"
    with urllib.request.urlopen(manifest_url, timeout=20) as resp:
        manifest = json.loads(resp.read().decode("utf-8")).get("files", [])

    files: dict[str, bytes] = {}
    for entry in manifest:
        fname = str(entry["name"])
        q_name = urllib.parse.quote(fname, safe="")
        file_url = f"{boxfs_base}/batch/{q_nonce}/files/{q_name}"
        with urllib.request.urlopen(file_url, timeout=30) as f_resp:
            files[fname] = f_resp.read()
    return files


def dispatch(path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    if path == "/lens-a":
        files = _load_batch_files(body)
        out = run_lens_a(files)
        out["boot_id"] = read_boot_id()
        return 200, out

    if path == "/lens-b":
        files = _load_batch_files(body)
        dpi = int(body.get("dpi", 200))
        out = run_lens_b(files, dpi=dpi)
        out["boot_id"] = read_boot_id()
        return 200, out

    if path == "/reconcile":
        out = reconcile_with_duckdb(
            bank_csv=body["bank_csv"],
            assignments=body["assignments"],
            dual_lens_forensics=body.get("dual_lens_forensics", []),
            provenance_meta=body.get("provenance_meta"),
            gateway_urls_to_probe=body.get("gateway_urls_to_probe"),
        )
        return 200, out

    return 404, {"error": f"unknown_worker_route: {path}"}
