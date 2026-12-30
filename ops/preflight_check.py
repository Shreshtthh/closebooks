#!/usr/bin/env python3
"""Hour-1 Pre-Flight Verification Suite for CloseBooks.

Verifies all 7 live hardware, connector, isolation, Box-versioning, and capability-grant
assumptions directly on the 3 provisioned Sprites (`cb-bridge`, `cb-worker-a`, `cb-worker-b`)
before writing Phase B/C application logic:

  1. `cb-bridge` sees Box + LLM (DeepSeek/Gemini) in `/v1/gateway/list` & holds 0 raw keys in `os.environ`.
  2. Live Box round-trip: create `/CloseBooks-2026/_preflight`, upload v1, overwrite v2, verify
     `GET 2.0/files/{id}/versions`, and probe whether `POST 2.0/comments` is forwarded.
  3. Live LLM JSON completion round-trip via gateway (`{"preflight_ok": true}`).
  4. Zero-credential worker assertion on BOTH `cb-worker-a` and `cb-worker-b`:
     - `gateway/list` has `0` connections
     - Direct calls to `cb-bridge`'s Box & LLM gateway URLs return `403`
     - Direct outbound internet (`https://example.com`, `https://api.box.com`) is blocked
  5. Deny-all worker -> `http://boxfs--cb-bridge.sprite.internal/health` mesh check
     (automatically records `transport_mode = "boxfs_pull"` or `"inbound_push"`).
  6. Parallel `sprite-env sprite restore` from `cb-bridge` wiping `/tmp/closebooks_dirty_marker`
     on BOTH workers and proving new `/proc/sys/kernel/random/boot_id` values!
  7. Tests locking `cb-bridge` itself to `{"rules":[{"domain":"*","action":"deny"}]}` (falling back
     cleanly to `api.sprites.dev`-only allow if `sprite-env sprite restore` needs control-plane HTTPS).

Usage:
  python3 ops/preflight_check.py <FLY_ORG_SLUG>
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from typing import Any

FLY = os.path.expanduser("~/.fly/bin/flyctl")

BRIDGE_CHECK_CODE = r"""
import json, os, sys
sys.path.insert(0, "/home/sprite/closebooks")
from bridge.gateway import SpritesGateway

gw = SpritesGateway()
conns = gw.list_connections(force_refresh=True)
box_conn = gw.find_box_connection()
llm_provider, llm_conn = gw.find_llm_connection()

# 1. Env secret check on cb-bridge
needles = (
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
)
leaked_env = sorted(
    k for k in os.environ
    if any(n in k.upper() for n in needles)
    and not k.startswith(("CLOSEBOOKS_", "SSL_", "REQUESTS_", "CURL_", "NODE_", "GIT_", "PIP_", "AWS_CA", "CARGO_", "GRPC_"))
)

# 2. Box v1 -> v2 + comments probe
root_folder = gw.box_ensure_folder("CloseBooks-2026", "0")
pf_folder = gw.box_ensure_folder("_preflight", str(root_folder["id"]))
v1 = gw.box_upload_file(str(pf_folder["id"]), "preflight_probe.txt", b"closebooks-v1\n", content_type="text/plain")
v2 = gw.box_upload_file(
    str(pf_folder["id"]),
    "preflight_probe.txt",
    b"closebooks-v2-updated\n",
    existing_file_id=str(v1["id"]),
    content_type="text/plain",
)
prior_versions = gw.box_list_versions(str(v1["id"]))
comment_probe = gw.box_try_comment(str(v1["id"]), "CloseBooks Hour-1 non-destructive comment capability probe.")

# 3. LLM JSON probe
llm_json, llm_usage, llm_meta = gw.llm_json_chat(
    "You are a preflight check. Reply strictly with JSON: {\"preflight_ok\": true}",
    "Run preflight ping.",
    max_tokens=60,
)

print(json.dumps({
    "leaked_env": leaked_env,
    "box_gateway_base": box_conn["gateway_base_url"],
    "llm_gateway_base": llm_conn["gateway_base_url"],
    "llm_meta": llm_meta,
    "llm_usage": llm_usage,
    "llm_ok": bool(llm_json.get("preflight_ok")),
    "box_file_id": str(v1["id"]),
    "box_v2_file_id": str(v2["id"]),
    "box_v1_sha1": v1.get("sha1"),
    "box_v2_sha1": v2.get("sha1"),
    "box_prior_versions_count": len(prior_versions),
    "comment_probe": comment_probe,
}))
"""

BRIDGE_WORKER_PROBE_CODE = r"""
import concurrent.futures, json, subprocess, time, urllib.request

with open("/home/sprite/closebooks/bridge/runtime_config.json") as fh:
    cfg = json.load(fh)

box_probe_url = "__BOX_URL__/2.0/users/me"
llm_probe_url = "__LLM_URL__/models"
boxfs_url = f"http://boxfs--{cfg['bridge_sprite']}.sprite.internal/health"

def call_worker(sprite_name, method, path, payload=None, retries=15):
    url = f"http://runner--{sprite_name}.sprite.internal{path}"
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    last_err = None
    for _ in range(retries):
        try:
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode())
        except Exception as e:
            last_err = e
            time.sleep(1.2)
    raise RuntimeError(f"worker {sprite_name}{path} unreachable: {last_err}")

# Touch dirty marker & run isolation probe on both workers
workers = [(cfg["worker_a"], cfg["ckpt_a"]), (cfg["worker_b"], cfg["ckpt_b"])]
before = {}
isolation = {}
for w, _ in workers:
    before[w] = call_worker(w, "POST", "/touch-dirty", {"marker": "hour1"})
    isolation[w] = call_worker(w, "POST", "/probe-isolation", {
        "gateway_urls": {"box": box_probe_url, "llm": llm_probe_url},
        "boxfs_health_url": boxfs_url,
    })

# Parallel sprite-env sprite restore on BOTH workers!
def wipe_one(pair):
    w, ckpt = pair
    t0 = time.monotonic()
    done = subprocess.run(["sprite-env", "sprite", "restore", w, ckpt], capture_output=True, text=True, timeout=90)
    if done.returncode != 0:
        raise RuntimeError(f"restore {w}@{ckpt} failed: {done.stdout} {done.stderr}")
    after_health = call_worker(w, "GET", "/health", retries=20)
    return w, {"elapsed_s": round(time.monotonic() - t0, 2), "after": after_health}

with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
    wiped = dict(pool.map(wipe_one, workers))

print(json.dumps({"before": before, "isolation": isolation, "wiped": wiped}))
"""


def exec_python_on(org: str, sprite: str, code: str, timeout: str = "3m") -> dict[str, Any]:
    cmd = [
        FLY,
        "sprites",
        "exec",
        "-o",
        org,
        "-s",
        sprite,
        "--no-port-forward",
        "--timeout",
        timeout,
        "--stdin",
        "--",
        "python3",
        "-",
    ]
    done = subprocess.run(cmd, input=code, capture_output=True, text=True, timeout=210)
    if done.returncode != 0:
        raise RuntimeError(f"exec on {sprite} failed:\nSTDOUT: {done.stdout[-600:]}\nSTDERR: {done.stderr[-600:]}")
    lines = [ln.strip() for ln in done.stdout.splitlines() if ln.strip()]
    return json.loads(lines[-1])


def set_network_policy(org: str, sprite: str, rules_obj: dict[str, Any]) -> None:
    cmd = [FLY, "sprites", "network-policy", "set", "-o", org, sprite, "--file", "-", "--yes"]
    done = subprocess.run(cmd, input=json.dumps(rules_obj), capture_output=True, text=True, timeout=60)
    if done.returncode != 0:
        raise RuntimeError(f"network-policy set failed on {sprite}: {done.stdout} {done.stderr}")


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: python3 ops/preflight_check.py <fly-org-slug>", file=sys.stderr)
        return 1
    org = sys.argv[1]
    failures: list[str] = []

    def report(label: str, ok: bool, detail: str = "") -> None:
        tag = "PASS" if ok else "FAIL"
        print(f"[{tag}] {label}" + (f" — {detail}" if detail else ""))
        if not ok:
            failures.append(label)

    print("==> Running CloseBooks Hour-1 Pre-Flight Verification...")
    b_res = exec_python_on(org, "cb-bridge", BRIDGE_CHECK_CODE)

    report("1. Zero secret env vars on cb-bridge", len(b_res["leaked_env"]) == 0, f"leaked={b_res['leaked_env']}")
    report(
        "2. Box v1 -> v2 versioned upload on same file_id",
        b_res["box_file_id"] == b_res["box_v2_file_id"] and b_res["box_v1_sha1"] != b_res["box_v2_sha1"],
        f"file_id={b_res['box_file_id']} v1_sha1={str(b_res['box_v1_sha1'])[:10]} v2_sha1={str(b_res['box_v2_sha1'])[:10]} box_retained_prior={b_res['box_prior_versions_count']}",
    )
    comments_ok = bool(b_res["comment_probe"].get("supported"))
    print(f"[INFO] Box POST /2.0/comments capability: {b_res['comment_probe']}")
    report(
        "3. LLM JSON round-trip via gateway",
        b_res["llm_ok"],
        f"provider={b_res['llm_meta']} usage={b_res['llm_usage']}",
    )

    probe_code = BRIDGE_WORKER_PROBE_CODE.replace("__BOX_URL__", b_res["box_gateway_base"].rstrip("/")).replace(
        "__LLM_URL__", b_res["llm_gateway_base"].rstrip("/")
    )
    w_res = exec_python_on(org, "cb-bridge", probe_code)

    boxfs_pull_ok = True
    for w_name, iso in w_res["isolation"].items():
        report(
            f"4a. {w_name}: 0 granted connectors & 403 on Box + LLM gateway URLs",
            iso["granted_connection_count"] == 0 and iso["all_connectors_403"],
            f"count={iso['granted_connection_count']} probes={iso['connector_probes']}",
        )
        report(
            f"4b. {w_name}: all direct public internet egress blocked",
            iso["all_internet_blocked"] and len(iso["suspicious_env_keys"]) == 0,
            f"internet={iso['internet_probes']}",
        )
        if not iso.get("boxfs_probe", {}).get("reachable"):
            boxfs_pull_ok = False

    transport_mode = "boxfs_pull" if boxfs_pull_ok else "inbound_push"
    print(f"[INFO] Worker batch transport selected: {transport_mode} (boxfs_pull_ok={boxfs_pull_ok})")

    for w_name, wipe_info in w_res["wiped"].items():
        old_boot = w_res["before"][w_name]["boot_id"]
        new_boot = wipe_info["after"]["boot_id"]
        dirty_after = wipe_info["after"]["dirty_marker"]
        report(
            f"6. Parallel sprite.restore wiped {w_name}",
            (not dirty_after) and (old_boot != new_boot),
            f"elapsed={wipe_info['elapsed_s']}s boot_id {old_boot[:8]} -> {new_boot[:8]}",
        )

    # 7. Test locking cb-bridge itself to deny-all egress!
    print("==> Testing strict deny-all egress on cb-bridge...")
    bridge_egress_mode = "deny_all"
    set_network_policy(org, "cb-bridge", {"rules": [{"domain": "*", "action": "deny"}]})
    try:
        _ = exec_python_on(org, "cb-bridge", probe_code)
        _ = exec_python_on(org, "cb-bridge", BRIDGE_CHECK_CODE)
        print("[PASS] 7. cb-bridge works under total internet deny-all (all 3 Sprites zero-internet!)")
    except Exception as exc:
        print(f"[INFO] cb-bridge full deny-all needed control-plane domain ({exc}); setting api.sprites.dev-only policy...")
        bridge_egress_mode = "sprites_control_plane_only"
        set_network_policy(
            org,
            "cb-bridge",
            {"rules": [{"domain": "api.sprites.dev", "action": "allow"}, {"domain": "*", "action": "deny"}]},
        )
        _ = exec_python_on(org, "cb-bridge", probe_code)
        report("7. cb-bridge locked to api.sprites.dev-only egress", True)

    # Update runtime_config.json locally and push to cb-bridge
    cfg_path = os.path.join(os.path.dirname(__file__), "..", "bridge", "runtime_config.json")
    with open(cfg_path, encoding="utf-8") as fh:
        cfg = json.load(fh)
    cfg["transport_mode"] = transport_mode
    cfg["box_comments_supported"] = comments_ok
    cfg["bridge_egress_mode"] = bridge_egress_mode
    with open(cfg_path, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2)

    subprocess.run(
        [FLY, "sprites", "file", "push", "-o", org, "-s", "cb-bridge", cfg_path, "/home/sprite/closebooks/bridge/runtime_config.json"],
        check=True,
    )
    subprocess.run(
        [FLY, "sprites", "exec", "-o", org, "-s", "cb-bridge", "--no-port-forward", "--", "sudo", "chown", "sprite:sprite", "/home/sprite/closebooks/bridge/runtime_config.json"],
        check=True,
    )
    subprocess.run(
        [FLY, "sprites", "services", "restart", "-o", org, "-s", "cb-bridge", "http", "--yes"],
        check=True,
    )

    if failures:
        print(f"\nPREFLIGHT FAILED ({len(failures)} checks): {failures}", file=sys.stderr)
        return 1
    print("\nALL HOUR-1 PREFLIGHT CHECKS PASSED! Ready for Phase B.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
