"""Durable SQLite WAL persistence for CloseBooks (`cb-bridge`).

Persists across Sprite sleeps, warm stops, and cold restarts:
- `learned_rules`: reusable merchant -> category rules (global owner + isolated visitor scopes)
- `confirmed_overrides`: human answers to `NEEDS_HUMAN_EYE` questions
- `visitor_sessions`: per-judge isolated Box workbook file IDs & `v1 -> v2` version lineage
- `run_jobs`: async run status, SSE stage history, and final verified result payloads
- `scorer_log`: Fly.io Second-Loop Scorer audit log when deterministic code overrules an LLM proposal
- `cron_state`: weekly Automation SHA-1 inbox watermark & daily spend counters

Note: Prunes expired (>24h) local visitor rows only — never sends `DELETE` to Box (blocked by gateway).
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

DEFAULT_DB_PATH = os.environ.get(
    "CLOSEBOOKS_DB_PATH",
    str(Path(__file__).resolve().parent.parent / "data" / "memory.db"),
)


class MemoryStore:
    """Thread-safe SQLite WAL store for durable agent state and per-visitor isolation."""

    def __init__(self, db_path: str = DEFAULT_DB_PATH) -> None:
        self.db_path = db_path
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.Lock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_schema(self) -> None:
        with self._write_lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS learned_rules (
                    scope TEXT NOT NULL,
                    merchant_pattern TEXT NOT NULL,
                    category TEXT NOT NULL,
                    source TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY (scope, merchant_pattern)
                );

                CREATE TABLE IF NOT EXISTS confirmed_overrides (
                    scope TEXT NOT NULL,
                    txn_id TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    confirmed_amount TEXT NOT NULL,
                    category TEXT NOT NULL,
                    note TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY (scope, txn_id)
                );

                CREATE TABLE IF NOT EXISTS visitor_sessions (
                    session_id TEXT PRIMARY KEY,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    box_xlsx_file_id TEXT,
                    box_prov_file_id TEXT,
                    box_version_count INTEGER NOT NULL DEFAULT 0,
                    last_run_id TEXT,
                    box_versions_json TEXT NOT NULL DEFAULT '[]'
                );

                CREATE TABLE IF NOT EXISTS run_jobs (
                    run_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    finished_at REAL,
                    events_json TEXT NOT NULL DEFAULT '[]',
                    result_json TEXT,
                    error TEXT
                );

                CREATE TABLE IF NOT EXISTS scorer_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    txn_id TEXT NOT NULL,
                    violation_code TEXT NOT NULL,
                    detail TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS cron_state (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )

    @staticmethod
    def scope_for(session_id: str | None) -> str:
        if not session_id or session_id == "owner":
            return "global"
        return f"session:{session_id}"

    # ------------------------------------------------------------------
    # Learned Merchant Rules & Human Q&A Overrides
    # ------------------------------------------------------------------
    def save_rule(
        self, session_id: str | None, merchant_pattern: str, category: str, source: str = "human_confirmed"
    ) -> None:
        scope = self.scope_for(session_id)
        norm_pat = merchant_pattern.strip().upper()
        if not norm_pat:
            return
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO learned_rules (scope, merchant_pattern, category, source, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(scope, merchant_pattern) DO UPDATE SET
                    category=excluded.category,
                    source=excluded.source,
                    created_at=excluded.created_at
                """,
                (scope, norm_pat, category.strip(), source, time.time()),
            )

    def get_rules(self, session_id: str | None) -> dict[str, dict[str, str]]:
        """Return merged rules (`global` base overlaid with visitor `session:<id>` rules)."""
        scope = self.scope_for(session_id)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT scope, merchant_pattern, category, source
                FROM learned_rules
                WHERE scope IN ('global', ?)
                ORDER BY CASE WHEN scope = 'global' THEN 0 ELSE 1 END ASC
                """,
                (scope,),
            ).fetchall()
        merged: dict[str, dict[str, str]] = {}
        for r in rows:
            merged[str(r["merchant_pattern"])] = {
                "merchant_pattern": str(r["merchant_pattern"]),
                "category": str(r["category"]),
                "source": str(r["source"]),
                "scope": str(r["scope"]),
            }
        return merged

    def save_override(
        self,
        session_id: str | None,
        txn_id: str,
        filename: str,
        confirmed_amount: str,
        category: str,
        note: str = "Confirmed by human reviewer",
    ) -> None:
        scope = self.scope_for(session_id)
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO confirmed_overrides
                    (scope, txn_id, filename, confirmed_amount, category, note, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(scope, txn_id) DO UPDATE SET
                    filename=excluded.filename,
                    confirmed_amount=excluded.confirmed_amount,
                    category=excluded.category,
                    note=excluded.note,
                    created_at=excluded.created_at
                """,
                (scope, txn_id.strip(), filename.strip(), confirmed_amount.strip(), category.strip(), note, time.time()),
            )

    def clear_session_overrides(self, session_id: str) -> None:
        """Allow a judge to reset their session back to clean v1 state in 1 click."""
        scope = self.scope_for(session_id)
        with self._write_lock, self._connect() as conn:
            conn.execute("DELETE FROM confirmed_overrides WHERE scope = ?", (scope,))
            conn.execute("DELETE FROM learned_rules WHERE scope = ?", (scope,))

    def get_overrides(self, session_id: str | None) -> dict[str, dict[str, str]]:
        scope = self.scope_for(session_id)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT txn_id, filename, confirmed_amount, category, note
                FROM confirmed_overrides
                WHERE scope IN ('global', ?)
                ORDER BY CASE WHEN scope = 'global' THEN 0 ELSE 1 END ASC
                """,
                (scope,),
            ).fetchall()
        return {
            str(r["txn_id"]): {
                "txn_id": str(r["txn_id"]),
                "filename": str(r["filename"]),
                "confirmed_amount": str(r["confirmed_amount"]),
                "category": str(r["category"]),
                "note": str(r["note"]),
            }
            for r in rows
        }

    # ------------------------------------------------------------------
    # Per-Session Box Workbook Version Tracking & Local 24h Pruning
    # ------------------------------------------------------------------
    def get_or_create_session(self, session_id: str) -> dict[str, Any]:
        now = time.time()
        with self._write_lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM visitor_sessions WHERE session_id = ?", (session_id,)).fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO visitor_sessions
                        (session_id, created_at, updated_at, box_version_count, box_versions_json)
                    VALUES (?, ?, ?, 0, '[]')
                    """,
                    (session_id, now, now),
                )
                row = conn.execute("SELECT * FROM visitor_sessions WHERE session_id = ?", (session_id,)).fetchone()
            else:
                conn.execute("UPDATE visitor_sessions SET updated_at = ? WHERE session_id = ?", (now, session_id))
        assert row is not None
        return {
            "session_id": str(row["session_id"]),
            "box_xlsx_file_id": row["box_xlsx_file_id"],
            "box_prov_file_id": row["box_prov_file_id"],
            "box_version_count": int(row["box_version_count"]),
            "last_run_id": row["last_run_id"],
            "box_versions": json.loads(row["box_versions_json"] or "[]"),
        }

    def update_session_box_state(
        self,
        session_id: str,
        *,
        box_xlsx_file_id: str | None,
        box_prov_file_id: str | None,
        version_snapshot: dict[str, Any],
        last_run_id: str,
    ) -> list[dict[str, Any]]:
        sess = self.get_or_create_session(session_id)
        history: list[dict[str, Any]] = list(sess["box_versions"])
        version_snapshot["version_number"] = len(history) + 1
        history.append(version_snapshot)
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE visitor_sessions
                SET updated_at = ?,
                    box_xlsx_file_id = COALESCE(?, box_xlsx_file_id),
                    box_prov_file_id = COALESCE(?, box_prov_file_id),
                    box_version_count = ?,
                    last_run_id = ?,
                    box_versions_json = ?
                WHERE session_id = ?
                """,
                (
                    time.time(),
                    box_xlsx_file_id,
                    box_prov_file_id,
                    len(history),
                    last_run_id,
                    json.dumps(history),
                    session_id,
                ),
            )
        return history

    def prune_expired_local_sessions(self, max_age_seconds: int = 86400) -> int:
        """Prune expired local SQLite visitor rows (>24h). Never deletes in Box."""
        cutoff = time.time() - max_age_seconds
        with self._write_lock, self._connect() as conn:
            expired = [
                str(r["session_id"])
                for r in conn.execute(
                    "SELECT session_id FROM visitor_sessions WHERE updated_at < ? AND session_id != 'owner'",
                    (cutoff,),
                ).fetchall()
            ]
            for sid in expired:
                scope = self.scope_for(sid)
                conn.execute("DELETE FROM confirmed_overrides WHERE scope = ?", (scope,))
                conn.execute("DELETE FROM learned_rules WHERE scope = ?", (scope,))
                conn.execute("DELETE FROM run_jobs WHERE session_id = ?", (sid,))
                conn.execute("DELETE FROM visitor_sessions WHERE session_id = ?", (sid,))
        return len(expired)

    # ------------------------------------------------------------------
    # Async Run Jobs (Survives SSE Reconnects & Warm Stops)
    # ------------------------------------------------------------------
    def create_run_job(self, run_id: str, session_id: str) -> None:
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO run_jobs (run_id, session_id, status, created_at, events_json)
                VALUES (?, ?, 'running', ?, '[]')
                """,
                (run_id, session_id, time.time()),
            )

    def append_run_event(self, run_id: str, event: dict[str, Any]) -> None:
        with self._write_lock, self._connect() as conn:
            row = conn.execute("SELECT events_json FROM run_jobs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None:
                return
            events = json.loads(row["events_json"] or "[]")
            events.append(event)
            conn.execute("UPDATE run_jobs SET events_json = ? WHERE run_id = ?", (json.dumps(events), run_id))

    def finish_run_job(
        self, run_id: str, *, status: str, result: dict[str, Any] | None = None, error: str | None = None
    ) -> None:
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE run_jobs
                SET status = ?, finished_at = ?, result_json = ?, error = ?
                WHERE run_id = ?
                """,
                (status, time.time(), json.dumps(result) if result is not None else None, error, run_id),
            )

    def get_run_job(self, run_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM run_jobs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            return None
        return {
            "run_id": str(row["run_id"]),
            "session_id": str(row["session_id"]),
            "status": str(row["status"]),
            "created_at": float(row["created_at"]),
            "finished_at": float(row["finished_at"]) if row["finished_at"] is not None else None,
            "events": json.loads(row["events_json"] or "[]"),
            "result": json.loads(row["result_json"]) if row["result_json"] else None,
            "error": row["error"],
        }

    def get_latest_completed_run(self) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT run_id FROM run_jobs WHERE status = 'completed' ORDER BY finished_at DESC LIMIT 1"
            ).fetchone()
        return self.get_run_job(str(row["run_id"])) if row else None

    # ------------------------------------------------------------------
    # Second-Loop Scorer Log & Cron State
    # ------------------------------------------------------------------
    def log_scorer_violation(self, run_id: str, txn_id: str, violation_code: str, detail: str) -> None:
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO scorer_log (run_id, created_at, txn_id, violation_code, detail)
                VALUES (?, ?, ?, ?, ?)
                """,
                (run_id, time.time(), txn_id, violation_code, detail),
            )

    def get_second_loop_summary(self) -> dict[str, Any]:
        """Aggregate Scorer overrides; when a violation recurs >=3 times, emit a prompt patch recommendation."""
        with self._connect() as conn:
            counts = conn.execute(
                """
                SELECT violation_code, COUNT(*) AS cnt
                FROM scorer_log
                GROUP BY violation_code
                ORDER BY cnt DESC
                """
            ).fetchall()
            recent = conn.execute(
                """
                SELECT run_id, txn_id, violation_code, detail, created_at
                FROM scorer_log
                ORDER BY id DESC LIMIT 10
                """
            ).fetchall()

        recommendations: list[str] = []
        by_code: dict[str, int] = {}
        for r in counts:
            code = str(r["violation_code"])
            cnt = int(r["cnt"])
            by_code[code] = cnt
            if cnt >= 3:
                recommendations.append(
                    f"Second-Loop Trigger ({code} seen {cnt}x): tighten agent system prompt to pre-filter `{code}` before calling Scorer."
                )

        return {
            "counts_by_code": by_code,
            "recent_rejections": [dict(r) for r in recent],
            "second_loop_recommendations": recommendations,
        }

    def get_state(self, key: str, default: Any = None) -> Any:
        with self._connect() as conn:
            row = conn.execute("SELECT value_json FROM cron_state WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value_json"]) if row else default

    def set_state(self, key: str, value: Any) -> None:
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO cron_state (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at
                """,
                (key, json.dumps(value), time.time()),
            )
