#!/usr/bin/env python3
"""Upload the calibrated 6-file `YearEnd-2026` pack into `/CloseBooks-2026/Inbox` on Box.

Designed to run INSIDE `cb-bridge` (or invoked remotely via `flyctl sprites exec -s cb-bridge`)
so Box OAuth tokens never leave Fly's off-Sprite connector gateway!

Usage (from laptop after `ops/provision.sh`):
  python3 seed/upload_seed_to_box.py <FLY_ORG_SLUG>
Usage (directly inside `cb-bridge`):
  python3 seed/upload_seed_to_box.py --in-sprite
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

FLY = os.path.expanduser("~/.fly/bin/flyctl")


def seed_inside_sprite(pack_dir: Path) -> dict[str, object]:
    from bridge.gateway import SpritesGateway

    gw = SpritesGateway()
    cb_root = gw.box_ensure_folder("CloseBooks-2026", "0")
    inbox = gw.box_ensure_folder("Inbox", str(cb_root["id"]))
    _ = gw.box_ensure_folder("Output", str(cb_root["id"]))

    uploaded: list[dict[str, str]] = []
    for fpath in sorted(pack_dir.iterdir()):
        if not fpath.is_file():
            continue
        item = gw.box_upload_file(
            parent_folder_id=str(inbox["id"]),
            filename=fpath.name,
            file_bytes=fpath.read_bytes(),
        )
        uploaded.append({"name": fpath.name, "box_file_id": str(item["id"]), "sha1": str(item.get("sha1", ""))})

    return {
        "root_folder_id": str(cb_root["id"]),
        "inbox_folder_id": str(inbox["id"]),
        "uploaded": uploaded,
    }


def main() -> int:
    pack_dir = ROOT / "seed" / "generated_pack"
    if "--in-sprite" in sys.argv:
        res = seed_inside_sprite(pack_dir)
        print(json.dumps(res, indent=2))
        return 0

    if len(sys.argv) < 2:
        print("Usage: python3 seed/upload_seed_to_box.py <fly-org-slug> | --in-sprite", file=sys.stderr)
        return 1

    org = sys.argv[1]
    if not pack_dir.exists() or len(list(pack_dir.iterdir())) < 6:
        from seed.generate_demo_pack import write_and_verify_pack

        write_and_verify_pack(pack_dir)

    print(f"==> Pushing 6 calibrated demo files to cb-bridge and seeding Box in org '{org}'...")
    subprocess.run(
        [FLY, "sprites", "file", "push", "-o", org, "-s", "cb-bridge", "-r", "-p", str(ROOT / "seed"), "/home/sprite/closebooks/seed"],
        check=True,
    )
    subprocess.run(
        [FLY, "sprites", "exec", "-o", org, "-s", "cb-bridge", "--no-port-forward", "--", "sudo", "chown", "-R", "sprite:sprite", "/home/sprite/closebooks/seed"],
        check=True,
    )
    done = subprocess.run(
        [
            FLY,
            "sprites",
            "exec",
            "-o",
            org,
            "-s",
            "cb-bridge",
            "--no-port-forward",
            "--timeout",
            "3m",
            "--",
            "python3",
            "/home/sprite/closebooks/seed/upload_seed_to_box.py",
            "--in-sprite",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    print(done.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
