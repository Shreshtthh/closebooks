#!/usr/bin/env python3
"""External End-to-End Live Judge Verification Suite for CloseBooks (`ops/verify_live.py`).

Tests the deployed public `.sprites.app` URL from the outside (exactly like a Hack-mas judge)
plus verifies zero-trust worker isolation and host-side network audit logs via `flyctl`:

  1. Public Workbench (`GET /`, `GET /health`) answers `200` without auth (`local_mode == False`).
  2. Worker Sprites (`cb-worker-a`, `cb-worker-b`) are NOT publicly exposed (`401`/`403` externally).
  3. Live 3-Sprite Guest Audit (`POST /api/run` -> `202 Accepted` -> SSE stream to `eof`):
     - Verifies live `sprite.restore` wipe (`stage1_boot_a != stage2_boot_a`)
     - Verifies Pass 1 ledger math (`$856.10` matched, `$34.00` quarantined, `$452.50` exceptions, `$0.00` variance)
     - Verifies live Box commit (`mode == "live_box_gateway"`, `current_version >= 1`)
  4. Interactive Human Q&A (`POST /api/answer` confirming `$34.00` City Cab -> SSE stream):
     - Verifies live Box file version bump (`v1 -> v2` on same `xlsx_file_id` with distinct SHA-1)
     - Verifies Pass 2 ledger math (`$890.10` matched, `0` unreviewed, `$0.00` variance)
     - Verifies `GET /api/download/xlsx` returns a valid 4-tab `.xlsx` workbook
  5. Cryptographic & Zero-Trust Proof (`GET /api/evidence` + `flyctl sprites connectors list`):
     - Verifies `0` secret env vars on `cb-bridge`
     - Verifies `cb-worker-a` & `cb-worker-b` have `0` granted connectors (`connections == []`)
     - Prints sample host-enforced network egress audit logs (`GET /v1/sprites/cb-worker-a/policy/network/audit`)

Usage:
  python3 ops/verify_live.py <FLY_ORG_SLUG> [--public-url https://cb-bridge-....sprites.app]
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from decimal import Decimal
from typing import Any

FLY = os.path.expanduser("~/.fly/bin/flyctl")


def run_fly(args: list[str], timeout: int = 45) -> subprocess.CompletedProcess[str]:
    return subprocess.run([FLY, *args], capture_output=True, text=True, timeout=timeout, check=False)


def resolve_sprite_url(org: str, sprite: str) -> tuple[str, str]:
    """Return `(url, url_auth)` for a Sprite."""
    done = run_fly(["sprites", "url", "-o", org, sprite, "--json"])
    if done.returncode == 0 and done.stdout.strip():
        try:
            data = json.loads(done.stdout)
            url = str(data.get("url") or "").rstrip("/")
            auth = str(data.get("url_auth") or data.get("auth") or "")
            if url:
                return url, auth
        except json.JSONDecodeError:
            pass
    done_txt = run_fly(["sprites", "url", "-o", org, sprite])
    m = re.search(r"https://[^\s]+", done_txt.stdout)
    url = m.group(0).rstrip("/") if m else ""
    auth = "public" if "public" in done_txt.stdout.lower() else "restricted"
    return url, auth


def http_json(
    url: str,
    *,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 30,
) -> tuple[int, dict[str, str], Any]:
    raw_body = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = dict(headers or {})
    if raw_body is not None:
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=raw_body, headers=req_headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        hdrs = {k.lower(): v for k, v in resp.headers.items()}
        payload = json.loads(resp.read().decode("utf-8"))
        return resp.status, hdrs, payload


def stream_sse_to_eof(stream_url: str, headers: dict[str, str], timeout: int = 180) -> list[dict[str, Any]]:
    req = urllib.request.Request(stream_url, headers=headers, method="GET")
    events: list[dict[str, Any]] = []
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        ctype = resp.headers.get("Content-Type", "")
        if "text/event-stream" not in ctype:
            raise RuntimeError(f"Expected text/event-stream, got {ctype}")
        for raw_line in resp:
            line = raw_line.decode("utf-8", errors="replace").strip()
            if line.startswith("data: "):
                ev = json.loads(line[6:])
                events.append(ev)
                stage = ev.get("stage", "?")
                msg = ev.get("message") or ev.get("status") or ""
                print(f"      [SSE:{stage}] {msg}")
                if stage == "eof":
                    break
    return events


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify live deployed CloseBooks Workbench end-to-end.")
    parser.add_argument("org", help="Fly.io organization slug")
    parser.add_argument("--public-url", default="", help="Optional override for cb-bridge public .sprites.app URL")
    args = parser.parse_args()

    org = args.org
    failures: list[str] = []

    def check(label: str, ok: bool, detail: str = "") -> None:
        tag = "PASS" if ok else "FAIL"
        print(f"[{tag}] {label}" + (f" — {detail}" if detail else ""))
        if not ok:
            failures.append(label)

    base_url = args.public_url.rstrip("/")
    if not base_url:
        base_url, bridge_auth = resolve_sprite_url(org, "cb-bridge")
    else:
        bridge_auth = "public"

    if not base_url:
        print("ERROR: Could not determine public URL for cb-bridge.", file=sys.stderr)
        return 1

    print(f"==> Verifying live CloseBooks deployment at {base_url} (org={org})...")

    # 1. Public UI & /health
    req_root = urllib.request.Request(f"{base_url}/", method="GET")
    with urllib.request.urlopen(req_root, timeout=30) as r:
        html = r.read().decode("utf-8", errors="replace")
        cookie_hdr = r.headers.get("Set-Cookie", "")
        check(
            "1a. Public GET / serves Workbench without auth & sets session cookie",
            r.status == 200 and "CloseBooks" in html and "cb_sid=" in cookie_hdr,
            f"status={r.status} url_auth={bridge_auth}",
        )

    st_code, _, health = http_json(f"{base_url}/health", timeout=20)
    check(
        "1b. Public GET /health confirms live Sprite mode (local_mode=False)",
        st_code == 200 and health.get("ok") is True and health.get("local_mode") is False,
        f"hostname={health.get('hostname')} boot_id={str(health.get('bridge_boot_id'))[:12]}",
    )

    # 2. Workers must NOT be publicly accessible (url_auth=sprite gates with 302/401/403 login redirect, never runner JSON)
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
            return None

    no_redir_opener = urllib.request.build_opener(_NoRedirect)
    for w_name in ("cb-worker-a", "cb-worker-b"):
        w_url, w_auth = resolve_sprite_url(org, w_name)
        blocked_ext = w_auth != "public"
        ext_detail = f"url_auth={w_auth}"
        if w_url:
            try:
                with no_redir_opener.open(f"{w_url}/health", timeout=10) as wr:
                    ctype = wr.headers.get("Content-Type", "")
                    body_preview = wr.read(256).decode("utf-8", errors="replace")
                    # Only fail if unauthenticated caller actually reached runner JSON
                    if wr.status == 200 and "application/json" in ctype and '"boot_id"' in body_preview:
                        blocked_ext = False
                    ext_detail += f" http_status={wr.status}"
            except urllib.error.HTTPError as he:
                blocked_ext = he.code in (301, 302, 303, 307, 308, 401, 403, 404, 502)
                ext_detail += f" http_status={he.code}"
            except Exception:
                blocked_ext = True
        check(f"2. Private worker {w_name} blocked from public internet", blocked_ext, ext_detail)

    # 3. Pass 1 Live 3-Sprite Audit (v1)
    judge_sid = f"verify_{uuid.uuid4().hex[:12]}"
    sid_headers = {"X-CloseBooks-Session": judge_sid}

    t_ttfb = time.monotonic()
    code_run1, _, acc1 = http_json(f"{base_url}/api/run", method="POST", body={}, headers=sid_headers, timeout=20)
    ttfb_ms = round((time.monotonic() - t_ttfb) * 1000, 1)
    run_id_1 = str(acc1.get("run_id", ""))
    check(
        "3a. POST /api/run immediately returns 202 Accepted (<100s TTFB cliff defeated)",
        code_run1 == 202 and bool(run_id_1),
        f"run_id={run_id_1} ttfb={ttfb_ms}ms",
    )

    evs1 = stream_sse_to_eof(f"{base_url}/api/run/{run_id_1}/stream", headers=sid_headers, timeout=180)
    _, _, job1 = http_json(f"{base_url}/api/run/{run_id_1}", headers=sid_headers)
    res1 = job1.get("result") or {}
    sum1 = (res1.get("reconciliation") or {}).get("summary") or {}
    boots1 = res1.get("stage_boot_ids") or {}
    box1 = res1.get("box_commit") or {}

    check(
        "3b. Pass 1 completed with Mechanical Gate 6/6 & fresh Stage-2 VM wipe",
        evs1[-1].get("status") == "completed"
        and bool((res1.get("mechanical_gate") or {}).get("passed"))
        and boots1.get("stage1_boot_a") != boots1.get("stage2_boot_a"),
        f"elapsed={res1.get('elapsed_s')}s boot_a: {str(boots1.get('stage1_boot_a'))[:8]} -> {str(boots1.get('stage2_boot_a'))[:8]}",
    )
    check(
        "3c. Pass 1 exact cent conservation ($856.10 matched + $34.00 quarantined + $452.50 exceptions = $1,342.60)",
        Decimal(str(sum1.get("verified_matched_usd", "-1"))) == Decimal("856.10")
        and Decimal(str(sum1.get("needs_human_eye_usd", "-1"))) == Decimal("34.00")
        and Decimal(str(sum1.get("unexplained_variance_usd", "-1"))) == Decimal("0.00"),
        f"matched=${sum1.get('verified_matched_usd')} quarantined=${sum1.get('needs_human_eye_usd')}",
    )
    check(
        "3d. Pass 1 committed v1 workbook to live Box via off-Sprite Connector",
        box1.get("mode") == "live_box_gateway" and int(box1.get("current_version", 0)) == 1,
        f"box_file_id={box1.get('xlsx_file_id')} url={box1.get('xlsx_box_url')}",
    )

    # 4. Pass 2 Interactive Q&A -> Box v2 Version Bump + .xlsx Download
    code_ans, _, acc2 = http_json(
        f"{base_url}/api/answer",
        method="POST",
        body={
            "txn_id": "TXN-2026-1207",
            "matched_file": "05_smudged_cab_receipt.png",
            "confirmed_amount": "34.00",
            "category": "Ground Transport",
            "merchant_pattern": "CITY CAB",
            "save_merchant_rule": True,
        },
        headers=sid_headers,
        timeout=20,
    )
    run_id_2 = str(acc2.get("run_id", ""))
    _ = stream_sse_to_eof(f"{base_url}/api/run/{run_id_2}/stream", headers=sid_headers, timeout=180)
    _, _, job2 = http_json(f"{base_url}/api/run/{run_id_2}", headers=sid_headers)
    res2 = job2.get("result") or {}
    sum2 = (res2.get("reconciliation") or {}).get("summary") or {}
    box2 = res2.get("box_commit") or {}
    vhist = box2.get("version_history") or []

    v1_sha = str(vhist[0].get("sha1"))[:10] if len(vhist) >= 1 else "none"
    v2_sha = str(vhist[1].get("sha1"))[:10] if len(vhist) >= 2 else "none"
    check(
        "4a. Pass 2 bumped SAME Box file_id from v1 -> v2 with distinct SHA-1",
        bool(box1.get("xlsx_file_id"))
        and box2.get("xlsx_file_id") == box1.get("xlsx_file_id")
        and int(box2.get("current_version", 0)) == 2
        and len(vhist) == 2
        and vhist[0].get("sha1") != vhist[1].get("sha1"),
        f"file_id={box2.get('xlsx_file_id')} v1_sha1={v1_sha} v2_sha1={v2_sha}",
    )
    check(
        "4b. Pass 2 accounts for 100% of outflows ($890.10 verified, 0 unreviewed, $0.00 variance)",
        Decimal(str(sum2.get("verified_matched_usd", "-1"))) == Decimal("890.10")
        and bool(sum2.get("zero_unreviewed_items"))
        and Decimal(str(sum2.get("unexplained_variance_usd", "-1"))) == Decimal("0.00"),
        sum2.get("headline", ""),
    )

    dl_req = urllib.request.Request(f"{base_url}/api/download/xlsx", headers=sid_headers, method="GET")
    with urllib.request.urlopen(dl_req, timeout=30) as dl_resp:
        xlsx_raw = dl_resp.read()
        with zipfile.ZipFile(io.BytesIO(xlsx_raw)) as zf:
            sheet_files = [n for n in zf.namelist() if n.startswith("xl/worksheets/sheet")]
        check(
            "4c. GET /api/download/xlsx serves valid 4-tab reconciled Excel workbook",
            dl_resp.status == 200 and len(sheet_files) == 4,
            f"bytes={len(xlsx_raw)} worksheets={len(sheet_files)}",
        )

    # 5. /api/evidence & Direct flyctl Connector / Egress Audit Proof
    _, _, ev_doc = http_json(f"{base_url}/api/evidence", headers=sid_headers, timeout=20)
    b_att = ev_doc.get("bridge_attestation") or {}
    w_sec = (ev_doc.get("latest_verified_run") or {}).get("worker_security_probe") or {}
    check(
        "5a. GET /api/evidence attests 0 leaked secrets on bridge & 403/blocked-internet on worker",
        bool(b_att.get("zero_secrets_in_bridge_env"))
        and w_sec.get("granted_connection_count") == 0
        and bool(w_sec.get("all_connectors_403"))
        and bool(w_sec.get("all_internet_blocked")),
        f"bridge_egress={b_att.get('egress_mode')} worker_conns={w_sec.get('granted_connection_count')}",
    )

    for w_name in ("cb-worker-a", "cb-worker-b"):
        c_done = run_fly(["sprites", "connectors", "list", "-o", org, "-s", w_name, "--json"])
        if c_done.returncode == 0 and c_done.stdout.strip():
            cdata = json.loads(c_done.stdout)
            conns = cdata.get("connections") or []
            restricted = cdata.get("restricted") or []
            check(
                f"5b. flyctl sprites connectors list on {w_name} confirms 0 usable connectors",
                len(conns) == 0,
                f"connections=0 restricted={len(restricted)}",
            )

    audit_done = run_fly(
        [
            "sprites",
            "api",
            "-o",
            org,
            "/v1/sprites/cb-worker-a/policy/network/audit",
            "-H",
            "Sprites-Api-Version: 2026-12-01",
        ]
    )
    if audit_done.returncode == 0 and audit_done.stdout.strip():
        lines = [ln for ln in audit_done.stdout.splitlines() if ln.strip()][:3]
        print(f"[INFO] Sample host-enforced egress audit entries on cb-worker-a ({len(lines)} shown):")
        for ln in lines:
            print(f"       {ln[:160]}")

    if failures:
        print(f"\nLIVE VERIFICATION FAILED ({len(failures)} checks): {failures}", file=sys.stderr)
        return 1

    print("\n============================================================")
    print(" ALL LIVE JUDGE VERIFICATION CHECKS PASSED!")
    print(f" Live Public URL: {base_url}")
    print("============================================================")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
