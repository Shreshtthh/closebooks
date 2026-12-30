#!/usr/bin/env python3
"""Configure & lock down CloseBooks Sprites Connectors via `flyctl sprites api`.

1. Optionally creates/updates the `deepseek` Custom API connector (`https://api.deepseek.com`)
   if `DEEPSEEK_API_KEY` is passed in the local environment (key is sent straight to Fly's
   encrypted connector store and never touches any Sprite).
2. Enforces least-privilege `access_policy` on both the Box OAuth connector and active LLM
   connector(s):
     - `allow_all: false`
     - `sprite_labels: ["cb-vault"]` (workers NEVER match!)
     - Box `allowed_endpoints`: `["/2.0/folders/*", "/2.0/files/*", "/2.0/comments*", "/2.0/users/me", "/upload/files/*"]`

Usage:
  DEEPSEEK_API_KEY=sk-... python3 ops/setup_connectors.py <FLY_ORG_SLUG>
  python3 ops/setup_connectors.py <FLY_ORG_SLUG>   # if connectors were already added in Dashboard
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.parse
from typing import Any

FLY = os.path.expanduser("~/.fly/bin/flyctl")


def sprites_api(org: str, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    cmd = [
        FLY,
        "sprites",
        "api",
        "-o",
        org,
        path,
        "-X",
        method,
        "-H",
        "Sprites-Api-Version: 2026-12-01",
    ]
    if body is not None:
        cmd.extend(["-H", "Content-Type: application/json", "-d", json.dumps(body)])
    done = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if done.returncode != 0:
        raise RuntimeError(f"API {method} {path} failed ({done.returncode}): {done.stdout} {done.stderr}")
    return json.loads(done.stdout) if done.stdout.strip() else {}


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: [DEEPSEEK_API_KEY=sk-...] python3 ops/setup_connectors.py <fly-org-slug>", file=sys.stderr)
        return 1
    org = sys.argv[1]

    deepseek_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if deepseek_key:
        print("==> Upserting `deepseek` Custom API connector (stored encrypted off-Sprite)...")
        qs = urllib.parse.urlencode(
            {
                "name": "deepseek",
                "base_api_url": "https://api.deepseek.com",
                "access_token": deepseek_key,
                "auth_type": "bearer",
                "test_url": "https://api.deepseek.com/models",
            }
        )
        # Try JSON body first; fall back to query params per OpenAPI spec
        try:
            sprites_api(
                org,
                "POST",
                "/v1/oauth/connections/custom_api",
                {
                    "name": "deepseek",
                    "base_api_url": "https://api.deepseek.com",
                    "access_token": deepseek_key,
                    "auth_type": "bearer",
                    "test_url": "https://api.deepseek.com/models",
                },
            )
        except RuntimeError:
            sprites_api(org, "POST", f"/v1/oauth/connections/custom_api?{qs}")
        print("    `deepseek` Custom API connector stored.")

    print("==> Auditing organization connectors and locking access policies to label `cb-vault`...")
    listing = sprites_api(org, "GET", "/v1/oauth/connections")
    connections = listing.get("connections") or listing.get("data") or []
    if not connections:
        print("WARNING: No connectors found in org yet. Add Box OAuth in Fly Dashboard -> Sprites -> Connectors.")
        return 0

    locked_box = False
    locked_llm = False
    for conn in connections:
        cid = conn.get("id")
        provider = (conn.get("provider") or conn.get("service") or "").lower()
        name = (
            conn.get("name")
            or conn.get("provider_account_name")
            or conn.get("provider_account_id")
            or ""
        ).lower()
        pinfo = conn.get("provider_info") or {}
        host = (
            conn.get("upstream_host")
            or conn.get("base_api_url")
            or pinfo.get("base_api_url")
            or ""
        ).lower()

        if provider == "box" or "box.com" in host:
            policy = {
                "allow_all": False,
                "sprite_labels": ["cb-vault"],
                "allowed_endpoints": [
                    "/2.0/folders",
                    "/2.0/folders/*",
                    "/2.0/files",
                    "/2.0/files/*",
                    "/2.0/comments",
                    "/2.0/comments/*",
                    "/2.0/users/me",
                    "/upload/files/*",
                ],
            }
            sprites_api(org, "PUT", f"/v1/oauth/connections/{cid}", {"access_policy": policy})
            print(f"    Locked Box connector ({cid}) -> label=['cb-vault'], least-privilege endpoints.")
            locked_box = True
        elif any(k in host or k in provider or k in name for k in ("deepseek", "gemini", "generativelanguage", "openrouter", "openai", "anthropic")):
            policy = {
                "allow_all": False,
                "sprite_labels": ["cb-vault"],
            }
            sprites_api(org, "PUT", f"/v1/oauth/connections/{cid}", {"access_policy": policy})
            print(f"    Locked LLM connector ({cid}: {provider or name}) -> label=['cb-vault'], allow_all=False.")
            locked_llm = True

    print(f"==> Summary: box_locked={locked_box}, llm_locked={locked_llm}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
