#!/usr/bin/env python3
"""Weekly Sprites 2 Automation Entrypoint (`python3 -m bridge.cli_cron`).

Invoked every Monday at 9:00 AM (`America/Los_Angeles`) by `weekly-close` Automation
with `--after sleep_if_woken`:
1. Wakes `cb-bridge`, checks `/CloseBooks-2026/Inbox` SHA-1 fingerprints via Box gateway.
2. Skips work and returns to sleep immediately if no files changed (unless `--force`).
3. Otherwise runs the full 3-Sprite dual-lens audit under `session_id="owner"`, commits
   the updated owner workbook + `Needs_Your_Answer.md` to Box, records the new SHA-1
   watermark in durable SQLite, and exits cleanly so the Sprite suspends.
"""
from __future__ import annotations

import json
import sys
import time

from bridge.gateway import SpritesGateway
from bridge.memory import MemoryStore
from bridge.orchestrator import CloseBooksOrchestrator


def run_scheduled_close(force: bool = False) -> dict[str, object]:
    memory = MemoryStore()
    orchestrator = CloseBooksOrchestrator(memory=memory)

    if orchestrator.gateway is not None:
        gw: SpritesGateway = orchestrator.gateway
        cb_root = gw.box_ensure_folder("CloseBooks-2026", "0")
        inbox = gw.box_ensure_folder("Inbox", str(cb_root["id"]))
        items = [it for it in gw.box_list_folder(str(inbox["id"])) if it.get("type") == "file"]
        current_fingerprint = {str(it["name"]): str(it.get("sha1", "")) for it in items}
        last_fingerprint = memory.get_state("weekly_cron_inbox_sha1", {})

        if not force and current_fingerprint and current_fingerprint == last_fingerprint:
            status = {
                "ran_audit": False,
                "reason": "inbox_unchanged_since_last_close",
                "file_count": len(current_fingerprint),
                "checked_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            memory.set_state("weekly_cron_last_check", status)
            return status

        result = orchestrator.run_synchronously("owner")
        # Upload concise Needs_Your_Answer.md if any items remain quarantined
        questions = result.get("human_questions", [])
        if questions:
            output_dir = gw.box_ensure_folder("Output", str(cb_root["id"]))
            md_lines = [
                "# CloseBooks — Action Needed From Weekly Close",
                "",
                f"Generated: {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}",
                "",
            ]
            for idx, q in enumerate(questions, start=1):
                md_lines.append(f"{idx}. **{q['txn_id']} (`{q['matched_file']}`)**: {q['question']}")
            gw.box_upload_file(
                parent_folder_id=str(output_dir["id"]),
                filename="Needs_Your_Answer.md",
                file_bytes=("\n".join(md_lines) + "\n").encode("utf-8"),
                content_type="text/markdown",
            )

        memory.set_state("weekly_cron_inbox_sha1", current_fingerprint)
        summary = {
            "ran_audit": True,
            "run_id": result["run_id"],
            "headline": result["reconciliation"]["summary"]["headline"],
            "questions_pending": len(questions),
            "box_version": result["box_commit"]["current_version"],
        }
        memory.set_state("weekly_cron_last_check", summary)
        return summary

    # Local fallback test mode
    result = orchestrator.run_synchronously("owner")
    return {"ran_audit": True, "mode": "local", "run_id": result["run_id"]}


def main() -> int:
    force = "--force" in sys.argv
    out = run_scheduled_close(force=force)
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
