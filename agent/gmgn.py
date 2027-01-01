"""GMGN OpenAPI client (read-only). Docs: https://github.com/GMGNAI/gmgn-skills (docs/cli-usage.md).

Auth: the API key goes in the X-APIKEY header, plus a timestamp and a random client_id per request.
Rate limit: a leaky bucket per plan (Free 5/s, Plus 20/s, Pro 50/s) where each route costs a weight. Requests
are paced to fit the bucket, and on a 429 the client waits until the server's X-RateLimit-Reset instead of hammering (requests sent
during a cooldown extend the ban). The key is never logged.
"""
from __future__ import annotations

import os
import time
import uuid

import requests

from .common import log

BASE = "https://openapi.gmgn.ai"
# GMGN chain ids for our chain keys
CHAIN_IDS = {"solana": "sol", "bsc": "bsc", "base": "base", "robinhood": "robinhood"}
# Leaky bucket per plan: (refill per second, capacity). Each route costs a "weight".
PLANS = {"free": (5, 5), "plus": (20, 20), "pro": (50, 50)}
# Weights measured from X-RateLimit-Remaining with a full bucket (Dec 2026); some are above the documented ones.
WEIGHTS = {"/v1/market/rank": 4, "/v1/market/token_top_traders": 5, "/v1/trenches": 3, "/v1/market/token_kline": 3,
           "/v1/token/security": 2, "/v1/token/info": 2, "/v1/user/wallet_stats": 3, "/v1/user/wallet_activity": 4}


class PlanError(RuntimeError):
    """The route costs more than the plan allows (PLAN_UPGRADE_REQUIRED): retrying can never succeed."""


def normalize_trench_row(r: dict) -> dict:
    """Trenches rows name some fields differently from rank rows; add the rank-style names."""
    for rank_name, trench_name in (("creation_timestamp", "created_timestamp"), ("buys", "buys_24h"),
                                   ("sells", "sells_24h"), ("bundler_rate", "bundler_trader_amount_rate")):
        if r.get(rank_name) in (None, 0, "") and r.get(trench_name) not in (None, ""):
            r[rank_name] = r[trench_name]
    if "twitter_username" not in r and ("twitter_handle" in r or "twitter" in r):
        r["twitter_username"] = r.get("twitter_handle") or r.get("twitter") or ""
    return r


class Gmgn:
    def __init__(self, api_key: str | None = None, plan: str = "free", timeout: float = 30):
        self.key = api_key or os.environ.get("GMGN_API_KEY") or ""
        self.s = requests.Session()
        self.s.headers.update({"X-APIKEY": self.key, "User-Agent": "memecoin-analyzer/2.0"})
        rate, self.capacity = PLANS.get(plan, PLANS["free"])
        self.rate = rate * 0.85  # stay a little under the plan's refill rate
        # Start as if the bucket were empty: the previous cycle (a separate process) may have just drained it.
        self.tokens, self.at = 0.0, time.monotonic()
        self.timeout = timeout
        self.calls = 0

    # ------------------------------------------------------------------ transport
    def _pace(self, weight: float):
        """Waits until our model of GMGN's bucket holds `weight`, then spends it."""
        now = time.monotonic()
        self.tokens = min(self.capacity, self.tokens + (now - self.at) * self.rate)
        self.at = now
        if self.tokens < weight:
            time.sleep((weight - self.tokens) / self.rate)
            self.tokens, self.at = weight, time.monotonic()
        self.tokens -= weight

    def request(self, method: str, path: str, query: dict | None = None, body: dict | None = None,
                retries: int = 4):
        """Returns the response's `data`, or None on failure."""
        weight = min(WEIGHTS.get(path, 3), self.capacity)
        for attempt in range(retries + 1):
            self._pace(weight)
            q = dict(query or {}, timestamp=int(time.time()), client_id=str(uuid.uuid4()))
            try:
                r = self.s.request(method, BASE + path, params=q, json=body, timeout=self.timeout)
            except requests.RequestException as e:
                log.warning("GMGN %s: %s", path, type(e).__name__)
                time.sleep(min(2 ** attempt, 20))
                continue
            self.calls += 1
            try:
                j = r.json()
            except ValueError:
                j = {}
            code = str(j.get("code", "")) if isinstance(j, dict) else ""
            remaining = r.headers.get("X-RateLimit-Remaining")
            if remaining is not None:  # the server's count is the truth: resync our model
                try:
                    self.tokens = min(self.tokens, float(remaining))
                except ValueError:
                    pass
            if r.status_code == 429:
                reset = float(r.headers.get("X-RateLimit-Reset") or time.time() + 5)
                self.rate = max(0.5, self.rate * 0.7)  # slow down for the rest of the run
                self.tokens = 0
                wait = max(1.0, reset - time.time()) + 1
                log.warning("GMGN rate limited on %s (%s); waiting %.0fs", path, j.get("message") or code, wait)
                time.sleep(min(wait, 330))
                continue
            if r.status_code == 403 and "PLAN_UPGRADE" in (code + str(j.get("message"))):
                raise PlanError(f"{path} needs a higher GMGN plan")
            if not r.ok:
                log.warning("GMGN %s HTTP %s: %s", path, r.status_code, str(j.get("message") or r.text)[:160])
                if r.status_code >= 500:
                    time.sleep(min(2 ** attempt, 20))
                    continue
                return None
            if code not in ("0", ""):
                log.warning("GMGN %s error %s: %s", path, code, str(j.get("message"))[:160])
                return None
            return j.get("data")
        return None

    # ------------------------------------------------------------------ endpoints
    def rank(self, chain: str, interval: str = "1h", limit: int = 100) -> list[dict]:
        d = self.request("GET", "/v1/market/rank", {"chain": chain, "interval": interval, "limit": limit}) or {}
        inner = d.get("data") if isinstance(d.get("data"), dict) else d
        return (inner or {}).get("rank") or []

    def trenches(self, chain: str, limit: int = 80) -> dict[str, list[dict]]:
        """{'new_creation': [...], 'near_completion': [...], 'completed': [...]} (each a rank-style item)."""
        sec = {"filters": ["offchain", "onchain"], "launchpad_platform_v2": True, "limit": limit}
        d = self.request("POST", "/v1/trenches", {"chain": chain},
                         {"version": "v2", "new_creation": sec, "near_completion": sec, "completed": sec}) or {}
        out = {k: v for k, v in d.items() if isinstance(v, list)}
        if "pump" in out and "near_completion" not in out:  # older responses name this category "pump"
            out["near_completion"] = out.pop("pump")
        for rows in out.values():
            for r in rows:
                normalize_trench_row(r)
        return out

    def token_info(self, chain: str, token: str) -> dict:
        return self.request("GET", "/v1/token/info", {"chain": chain, "address": token}) or {}

    def token_security(self, chain: str, token: str) -> dict:
        return self.request("GET", "/v1/token/security", {"chain": chain, "address": token}) or {}

    def top_traders(self, chain: str, token: str, limit: int = 100, order_by: str | None = None) -> list[dict]:
        """order_by: amount_percentage (default) / profit (realised USD) / unrealized_profit / buy_volume_cur."""
        q = {"chain": chain, "address": token, "limit": limit}
        if order_by:
            q.update(order_by=order_by, direction="desc")
        d = self.request("GET", "/v1/market/token_top_traders", q) or {}
        return d.get("list") or []

    def kline(self, chain: str, token: str, resolution: str = "15m") -> list[dict]:
        """Candles, oldest first. Note: the API's `time` is in milliseconds (the docs say seconds)."""
        d = self.request("GET", "/v1/market/token_kline", {"chain": chain, "address": token, "resolution": resolution}) or {}
        return sorted(d.get("list") or [], key=lambda c: c.get("time") or 0)

    def wallet_stats(self, chain: str, wallet: str, period: str = "30d") -> dict:
        return self.request("GET", "/v1/user/wallet_stats", {"chain": chain, "wallet_address": wallet, "period": period}) or {}

    def wallet_activity(self, chain: str, wallet: str, limit: int = 20) -> list[dict]:
        d = self.request("GET", "/v1/user/wallet_activity", {"chain": chain, "wallet_address": wallet, "limit": limit}) or {}
        return d.get("activities") or []
