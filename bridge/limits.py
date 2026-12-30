"""Concurrency, rate-limiting, and daily model-spend circuit breakers for CloseBooks.

Protects the 2-worker hardware pool (`cb-worker-a`, `cb-worker-b`) from concurrent-judge
`sprite.restore` collisions and enforces hard daily LLM spend limits on top of Fly's
per-Sprite `spend-limit`.
"""
from __future__ import annotations

import threading
import time
from collections import defaultdict
from decimal import Decimal
from typing import Any

from bridge.memory import MemoryStore

# Only one active run may restore/use the 2 hardware worker Sprites at a time; others queue cleanly.
WORKER_POOL_LOCK = threading.Lock()

DAILY_MAX_LLM_USD = Decimal("1.50")
DAILY_MAX_RUNS = 150
IP_WINDOW_SECONDS = 600.0
IP_MAX_RUNS_PER_WINDOW = 15

# Conservative token rates (USD per 1M tokens) for honest penny cost telemetry
PROVIDER_RATES_PER_1M: dict[str, tuple[Decimal, Decimal]] = {
    "deepseek": (Decimal("0.27"), Decimal("1.10")),
    "gemini": (Decimal("0.15"), Decimal("0.60")),
    "openrouter": (Decimal("0.30"), Decimal("1.20")),
    "openai": (Decimal("0.15"), Decimal("0.60")),
    "anthropic": (Decimal("0.80"), Decimal("4.00")),
}

# Sprites 2 list pricing ($0.0385/CPU-hr, $0.021875/GB-hr) for ~12s burst across 3 Sprites
ESTIMATED_SPRITE_COMPUTE_USD_PER_RUN = Decimal("0.0018")


class RateAndSpendGuard:
    def __init__(self, memory: MemoryStore) -> None:
        self._memory = memory
        self._lock = threading.Lock()
        self._ip_hits: dict[str, list[float]] = defaultdict(list)

    @staticmethod
    def _today_utc() -> str:
        return time.strftime("%Y-%m-%d", time.gmtime())

    def check_ip_rate_limit(self, client_ip: str) -> bool:
        if not client_ip or client_ip in ("127.0.0.1", "::1", "local"):
            return True
        now = time.monotonic()
        with self._lock:
            hits = [t for t in self._ip_hits[client_ip] if (now - t) < IP_WINDOW_SECONDS]
            if len(hits) >= IP_MAX_RUNS_PER_WINDOW:
                self._ip_hits[client_ip] = hits
                return False
            hits.append(now)
            self._ip_hits[client_ip] = hits
            return True

    def estimate_llm_cost_usd(self, provider: str, usage: dict[str, int]) -> Decimal:
        in_rate, out_rate = PROVIDER_RATES_PER_1M.get(provider, (Decimal("0.30"), Decimal("1.20")))
        p_tok = Decimal(int(usage.get("prompt_tokens", 0)))
        c_tok = Decimal(int(usage.get("completion_tokens", 0)))
        usd = (p_tok * in_rate + c_tok * out_rate) / Decimal("1000000")
        return usd.quantize(Decimal("0.000001"))

    def get_daily_budget_state(self) -> dict[str, Any]:
        today = self._today_utc()
        saved = self._memory.get_state("daily_budget", {})
        if saved.get("day") != today:
            return {"day": today, "llm_usd": "0.000000", "runs": 0}
        return saved

    def allow_live_llm_call(self) -> bool:
        with self._lock:
            st = self.get_daily_budget_state()
            return Decimal(str(st["llm_usd"])) < DAILY_MAX_LLM_USD and int(st["runs"]) < DAILY_MAX_RUNS

    def record_run_cost(self, llm_usd: Decimal) -> dict[str, Any]:
        with self._lock:
            st = self.get_daily_budget_state()
            new_usd = (Decimal(str(st["llm_usd"])) + llm_usd).quantize(Decimal("0.000001"))
            updated = {
                "day": st["day"],
                "llm_usd": str(new_usd),
                "runs": int(st["runs"]) + 1,
            }
            self._memory.set_state("daily_budget", updated)
            return updated
