"""Internal-only air-gapped worker HTTP service (`runner` on port 8082).

Runs inside `cb-worker-a` and `cb-worker-b` (zero connector grants, deny-all egress).
Phase A exposes:
  GET  /health           -> boot_id, hostname, pid, dirty_marker_exists
  POST /touch-dirty      -> writes /tmp/closebooks_dirty_marker to test `sprite.restore` wipe
  POST /probe-isolation  -> proves 0 connectors, 403 on explicit gateway URLs, blocked public internet,
                            and tests optional `boxfs_url` internal mesh reachability
Phase B plugs `/lens-a`, `/lens-b`, and `/reconcile` directly into this server.
"""
from __future__ import annotations

import json
import os
import socket
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

DIRTY_MARKER = "/tmp/closebooks_dirty_marker"
GATEWAY_ROOT = "http://sprite.internal/v1/gateway"
MAX_BODY = 32 * 1024 * 1024


def read_boot_id() -> str:
    try:
        with open("/proc/sys/kernel/random/boot_id", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return "local-no-boot-id"


def probe_url(url: str, timeout: float = 7.0) -> dict[str, Any]:
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return {"reachable": True, "status": resp.status, "egress_blocked": False}
    except urllib.error.HTTPError as exc:
        egress_err = exc.headers.get("x-sprite-egress-error") if exc.headers else None
        return {
            "reachable": False,
            "status": exc.code,
            "egress_blocked": bool(egress_err),
            "egress_header": egress_err,
        }
    except Exception as exc:
        return {
            "reachable": False,
            "status": None,
            "egress_blocked": True,
            "error": str(exc)[:180],
        }


def run_isolation_self_probe(
    gateway_urls_to_test: dict[str, str] | None = None,
    boxfs_health_url: str | None = None,
) -> dict[str, Any]:
    """Execute honest live security & network probes from inside the worker VM."""
    # 1. Gateway list (should have 0 granted connections on workers)
    connections: list[dict[str, Any]] = []
    gateway_list_status: int | str = "unreachable"
    try:
        with urllib.request.urlopen(f"{GATEWAY_ROOT}/list", timeout=10) as resp:
            gateway_list_status = resp.status
            connections = json.loads(resp.read().decode("utf-8")).get("connections", [])
    except urllib.error.HTTPError as exc:
        gateway_list_status = exc.code
    except Exception as exc:
        gateway_list_status = f"err:{exc}"

    # 2. Explicit connector gateway URLs passed from cb-bridge MUST answer 403
    connector_probes: dict[str, Any] = {}
    for label, g_url in (gateway_urls_to_test or {}).items():
        if g_url:
            connector_probes[label] = probe_url(g_url, timeout=8.0)

    # 3. Direct public internet egress probes MUST be blocked by host firewall
    internet_probes = {
        "example_com": probe_url("https://example.com", timeout=6.0),
        "box_direct": probe_url("https://api.box.com/2.0/users/me", timeout=6.0),
        "cloudflare_ip": probe_url("http://1.1.1.1", timeout=6.0),
    }

    # 4. Env secret scan (must contain 0 provider/platform credential env vars)
    secret_needles = (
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
    suspicious_env = sorted(
        k
        for k in os.environ
        if any(n in k.upper() for n in secret_needles)
        and not k.startswith(("CLOSEBOOKS_", "SSL_", "REQUESTS_", "CURL_", "NODE_", "GIT_", "PIP_", "AWS_CA", "CARGO_", "GRPC_"))
    )

    result: dict[str, Any] = {
        "boot_id": read_boot_id(),
        "hostname": socket.gethostname(),
        "gateway_list_status": gateway_list_status,
        "granted_connection_count": len(connections),
        "granted_hosts": [c.get("upstream_host") for c in connections],
        "connector_probes": connector_probes,
        "internet_probes": internet_probes,
        "all_internet_blocked": all(not p["reachable"] for p in internet_probes.values()),
        "all_connectors_403": all(p.get("status") == 403 for p in connector_probes.values()),
        "suspicious_env_keys": suspicious_env,
    }
    if boxfs_health_url:
        result["boxfs_probe"] = probe_url(boxfs_health_url, timeout=10.0)
    return result


class RunnerHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        if length > MAX_BODY:
            raise ValueError("Payload exceeds 32 MiB")
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def _send_json(self, code: int, obj: Any) -> None:
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/health":
            self._send_json(
                200,
                {
                    "ok": True,
                    "service": "runner",
                    "boot_id": read_boot_id(),
                    "hostname": socket.gethostname(),
                    "pid": os.getpid(),
                    "dirty_marker": os.path.exists(DIRTY_MARKER),
                    "ts": time.time(),
                },
            )
            return
        self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        try:
            body = self._read_json()
        except Exception as exc:
            self._send_json(400, {"error": f"bad_json: {exc}"})
            return

        if path == "/touch-dirty":
            token = str(body.get("marker", "dirty"))
            with open(DIRTY_MARKER, "w", encoding="utf-8") as fh:
                fh.write(token)
            self._send_json(200, {"ok": True, "dirty_marker": True, "boot_id": read_boot_id()})
            return

        if path == "/probe-isolation":
            report = run_isolation_self_probe(
                gateway_urls_to_test=body.get("gateway_urls"),
                boxfs_health_url=body.get("boxfs_health_url"),
            )
            self._send_json(200, report)
            return

        # Phase B attaches /lens-a, /lens-b, and /reconcile handlers cleanly via worker submodules
        try:
            from worker import pipeline_routes  # type: ignore[import-not-found]

            code, resp = pipeline_routes.dispatch(path, body)
            self._send_json(code, resp)
        except ImportError:
            self._send_json(501, {"error": f"route {path} will be wired in Phase B"})
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})


def serve_runner(host: str = "0.0.0.0", port: int | None = None) -> None:
    listen_port = port or int(os.environ.get("CLOSEBOOKS_RUNNER_PORT", "8082"))
    server = ThreadingHTTPServer((host, listen_port), RunnerHandler)
    server.serve_forever()


if __name__ == "__main__":
    serve_runner()
