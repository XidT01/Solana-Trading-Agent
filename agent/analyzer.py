"""24/7 memecoin analyzer built on the GMGN API (Solana, BSC, Base, Robinhood Chain).

One call of `run_cycle` (every ~5 minutes from the workflow):
  1. Live buy alerts: polls the activity of the best tracked wallets and sends a Telegram alert when one
     buys a new coin (plus a "cluster" alert when several tracked wallets buy the same coin).
  2. Discovery (every `discovery_minutes`): reads GMGN's trenches and trending lists for each chain,
     scores every coin (scorecard 0-100), records the market pulse, and queues coins that peaked at
     $100K+ from an allowed launchpad.
  3. Wallet tracker: for queued coins, reads GMGN's top traders and keeps wallets that entered below
     $30K market cap and realised 5x+ (10x+ highlighted), after anti-manipulation checks.
  4. Wallet profiles: 30-day win rate for every tracked wallet (GMGN wallet stats).

Run:  python -m agent.analyzer [--once] [--dry-run]       (needs GMGN_API_KEY; Telegram secrets optional)
Data stays in the same files the dashboard and reports already read (data/ and data/chains/<chain>/).
"""
from __future__ import annotations

import argparse
import re
import statistics
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone

from .common import DATA, load_config, log, read_json, setup_logging, utcnow, write_json
from .digest import CHAINS as CHAIN_META, coin_link, esc, money, send, short, wallet_link
from .gmgn import CHAIN_IDS, Gmgn, PlanError
from .report import data_dir, sol_usd_hint

CHAINS = ("solana", "bsc", "base", "robinhood")
STATE = DATA / "analyzer_state.json"
ALERTS = DATA / "alerts.json"
STOPWORDS = {"the", "coin", "token", "and", "for", "official", "inu", "sol", "base", "bsc", "of", "on", "to",
             "a", "in", "is", "it", "my", "by", "eth", "weth", "usd", "usdt", "usdc", "bnb", "wbnb", "wrapped"}


def num(x, default: float = 0.0) -> float:
    try:
        return float(x) if x not in (None, "") else default
    except (TypeError, ValueError):
        return default


def iso(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat() if ts else None


def hours_since(stamp: str | None, now: datetime) -> float:
    if not stamp:
        return 1e9
    return (now - datetime.fromisoformat(stamp)).total_seconds() / 3600


# ---------------------------------------------------------------------------------------------- scorecard
def scorecard(row: dict, chain: str, cfg: dict) -> dict:
    """0-100 quality score with plain-language flags, plus hard `reject` reasons.

    `row` is a GMGN rank/trenches item (or a token security record, which has a subset of the fields).
    """
    s = cfg["gmgn"]["scorecard"]
    score, flags, reject = 100, [], []

    def band(value, warn, bad, label, pen_warn, pen_bad):
        nonlocal score
        if value >= bad:
            score -= pen_bad
            flags.append(f"{label} {value:.0%}")
        elif value >= warn:
            score -= pen_warn
            flags.append(f"{label} {value:.0%}")

    if num(row.get("is_honeypot")) or num(row.get("honeypot")):
        reject.append("honeypot")
    rug = num(row.get("rug_ratio"))
    if rug >= s["reject_rug_ratio"]:
        reject.append(f"rug_risk_{rug:.0%}")
    band(rug, 0.1, 0.3, "rug risk", 10, 25)
    band(num(row.get("top_10_holder_rate")), 0.3, 0.5, "top 10 hold", 10, 25)
    dev = num(row.get("dev_team_hold_rate"))
    band(dev, 0.05, 0.2, "dev team holds", 8, 20)
    bundlers = num(row.get("bundler_rate"))
    band(bundlers, 0.15, 0.3, "bundlers", 10, 20)
    insiders = num(row.get("rat_trader_amount_rate"))
    band(insiders, 0.15, 0.3, "insiders", 10, 20)
    band(num(row.get("top70_sniper_hold_rate")), 0.15, 0.3, "snipers hold", 7, 15)
    for value, limit, name in ((dev, s["reject_dev_team_hold"], "dev_team_holds"),
                               (bundlers, s["reject_bundler_rate"], "bundled"),
                               (insiders, s["reject_insider_rate"], "insider_traded")):
        if value >= limit:
            reject.append(f"{name}_{value:.0%}")
    if row.get("is_wash_trading") in (True, 1, "1", "true"):
        score -= 25
        flags.append("wash trading")
        reject.append("wash_trading")
    sell_tax = num(row.get("sell_tax"))
    if sell_tax >= 0.05:
        score -= 25
        flags.append(f"sell tax {sell_tax:.0%}")
        if sell_tax >= s["reject_sell_tax"]:
            reject.append(f"sell_tax_{sell_tax:.0%}")
    if chain == "solana":
        for field, label in (("renounced_mint", "mint not renounced"), ("renounced_freeze_account", "can freeze wallets")):
            if row.get(field) in (0, False, "0"):
                score -= 20
                flags.append(label)
                reject.append(label.replace(" ", "_"))
    if "twitter_username" in row or "website" in row or "telegram" in row:
        if not (row.get("twitter_username") or row.get("website") or row.get("telegram")):
            score -= 5
            flags.append("no socials")
        if num(row.get("twitter_rename_count")) >= 3:
            score -= 5
            flags.append("X handle renamed")
        # (a shared logo is not used: GMGN counts it on the original as well as the copies)
        if num(row.get("twitter_dup")) >= 3:
            score -= 5
            flags.append(f"X account reused by {int(num(row.get('twitter_dup')))} coins")
        if num(row.get("twitter_create_token_count")) >= 10:
            score -= 5
            flags.append(f"X account launched {int(num(row.get('twitter_create_token_count')))} coins")
    mcap, liq = num(row.get("market_cap")), num(row.get("liquidity"))
    if mcap and liq / mcap > cfg["safety"]["max_liquidity_to_mcap"]:
        reject.append("never_pumped")  # supply still sits unsold in the pool; "mcap" is just the launch price
    if mcap >= 100_000 and "liquidity" in row and liq / mcap < s["min_liquidity_to_mcap"]:
        reject.append("thin_liquidity")  # e.g. $900M "mcap" on $2M liquidity: a price nobody can sell into
    smart = num(row.get("smart_degen_count"))
    if smart >= 5:
        score += 5
    if num(row.get("renowned_count")) >= 3:
        score += 3
    score = max(0, min(100, round(score)))
    if reject:
        score = min(score, 40)  # a hard fail is always grade D, however clean the rest looks
    grade = "A" if score >= 80 else "B" if score >= 65 else "C" if score >= 50 else "D"
    return {"score": score, "grade": grade, "flags": flags, "reject": reject}


def launchpad_of(row: dict) -> str:
    return str(row.get("launchpad_platform") or row.get("launchpad") or "").strip()


def launchpad_ok(row: dict, chain: str, cfg: dict) -> bool:
    lp = launchpad_of(row).lower().replace(".", "").replace(" ", "_")
    allowed = cfg["gmgn"]["launchpads"].get(chain) or []
    return bool(lp) and any(a == lp or lp.startswith(a) for a in allowed)


def coin_record(row: dict, chain: str, now: datetime) -> dict:
    created = num(row.get("open_timestamp")) or num(row.get("creation_timestamp"))
    addr = row["address"]
    return {
        "mint": addr, "chain": chain, "symbol": row.get("symbol") or short(addr), "name": row.get("name") or "",
        "origin": launchpad_of(row) or "unknown", "launchpad_status": row.get("launchpad_status"),
        "mcap_usd": round(num(row.get("market_cap"))), "peak_mcap_usd": round(num(row.get("history_highest_market_cap"))),
        "liquidity_usd": round(num(row.get("liquidity"))), "volume_24h": round(num(row.get("volume"))),
        "holders": int(num(row.get("holder_count"))), "price_usd": num(row.get("price")),
        "total_supply": num(row.get("total_supply")), "created_at": iso(created),
        "age_hours": round((now.timestamp() - created) / 3600, 1) if created else None,
        "smart_degen_count": int(num(row.get("smart_degen_count"))), "renowned_count": int(num(row.get("renowned_count"))),
        "top10_pct": round(num(row.get("top_10_holder_rate")) * 100, 1),
        "bundler_pct": round(num(row.get("bundler_rate")) * 100, 1),
        "insider_pct": round(num(row.get("rat_trader_amount_rate")) * 100, 1),
        "dev_pct": round(num(row.get("dev_team_hold_rate")) * 100, 1),
        "twitter": row.get("twitter_username") or None, "website": row.get("website") or None,
        "telegram": row.get("telegram") or None,
        "url": f"https://gmgn.ai/{CHAIN_IDS[chain]}/token/{addr}",
    }


# ---------------------------------------------------------------------------------------------- peak check
def check_candles(candles: list[dict], supply: float, created_ts: float, cfg: dict) -> tuple[float | None, list[str]]:
    """Confirms the peak from 15-min candles. Returns (confirmed peak mcap or None if unknown, reasons).

    A real $100K needs a candle *close* at the target, or two separate candle highs there: one wick from a
    single dust trade doesn't count. Only judged when the candles reach back to the launch (GMGN may return
    only the recent part of a long history, which would miss the peak).
    """
    if not candles or not supply:
        return None, []
    target, max_entry = cfg["wallets"]["target_mcap_usd"], cfg["wallets"]["max_entry_mcap_usd"]
    first_ms = num(candles[0].get("time"))
    if not created_ts or first_ms / 1000 > created_ts + 3600:
        return None, []
    closes = [num(c.get("close")) * supply for c in candles]
    highs = [num(c.get("high")) * supply for c in candles]
    reasons = []
    if num(candles[0].get("open")) * supply > max_entry * 1.5:
        reasons.append("launched_above_entry_cap")
    peak = max(closes)
    if peak < target and sum(h >= target for h in highs) >= 2:
        peak = target
    if peak < target:
        reasons.append(f"spike_peak_only_{money(peak)}")
    return round(peak), reasons


# ---------------------------------------------------------------------------------------------- wallets
def qualify(t: dict, coin: dict, cfg: dict) -> tuple[dict | None, str]:
    """Turns one GMGN top-trader row into a hit (same fields as the dashboard's wallet hits), or (None, why)."""
    w, g = cfg["wallets"], cfg["gmgn"]
    tags = set(t.get("tags") or [])
    token_tags = set(t.get("maker_token_tags") or [])
    if t.get("addr_type") not in (0, None):
        return None, "not_a_wallet"
    if tags & set(g["exclude_wallet_tags"]):
        return None, "bot"
    if token_tags & set(g["exclude_token_tags"]):
        return None, "flagged_" + sorted(token_tags & set(g["exclude_token_tags"]))[0]
    if t.get("is_suspicious"):
        return None, "suspicious"
    bought = num(t.get("buy_amount_cur")) or num(t.get("accu_amount"))
    if num(t.get("history_transfer_in_amount")) > 0.01 * max(bought, 1) or "transfer_in" in token_tags:
        return None, "received_tokens"  # cost basis unknown
    if w.get("exclude_transfer_out") and num(t.get("history_transfer_out_amount")) > 0.01 * max(bought, 1):
        return None, "transferred_out"
    usd_in, usd_out = num(t.get("history_bought_cost")), num(t.get("history_sold_income"))
    if usd_in < g["min_buy_usd"]:
        return None, "dust"
    entry = num(t.get("avg_cost")) * coin["total_supply"]
    if not entry or entry >= w["max_entry_mcap_usd"]:
        return None, "late_entry"
    held_value = num(t.get("usd_value"))
    realised, total = usd_out / usd_in, (usd_out + held_value) / usd_in
    multiple = realised if w["pnl_mode"] == "realised" else total
    if multiple < w["min_multiple"]:
        return None, "below_multiple"
    still = num(t.get("amount_cur")) / bought if bought else 0
    return {
        "wallet": t["address"], "mint": coin["mint"], "symbol": coin["symbol"], "origin": coin["origin"],
        "avg_entry_mcap": round(entry), "first_entry_mcap": round(entry),
        "first_buy_time": int(num(t.get("start_holding_at"))) or None,
        "multiple": round(multiple, 2), "realised_multiple": round(realised, 2), "total_multiple": round(total, 2),
        "tier": f"{w['highlight_multiple']:g}x+" if multiple >= w["highlight_multiple"] else f"{w['min_multiple']:g}x+",
        "usd_in": round(usd_in, 2), "usd_out": round(usd_out, 2), "pnl_usd": round(num(t.get("realized_profit")), 2),
        "unrealised_usd": round(held_value, 2), "still_holding_pct": round(min(still, 1) * 100, 1),
        "n_trades": int(num(t.get("buy_tx_count_cur")) + num(t.get("sell_tx_count_cur"))),
        "funder": (t.get("native_transfer") or {}).get("from_address"),
        "funder_name": (t.get("native_transfer") or {}).get("name"),
        "wallet_tags": sorted(tags), "qualified": True, "transferred_out": False, "source": "gmgn",
    }, "ok"


def integrity(hits: list[dict], cfg: dict) -> list[str]:
    """Coin-level manipulation checks on the winning wallets."""
    i = cfg["integrity"]
    reasons = []
    times = sorted(h["first_buy_time"] for h in hits if h.get("first_buy_time"))
    n = i["bundle_min_wallets"]
    if any(times[k + n - 1] - times[k] <= i["bundle_window_seconds"] for k in range(len(times) - n + 1)):
        reasons.append("bundled_launch")
    funders = Counter(h["funder"] for h in hits if h.get("funder") and not h.get("funder_name"))
    top = funders.most_common(1)
    if top and top[0][1] >= i["shared_funder_min_wallets"]:
        reasons.append(f"shared_funder_{top[0][1]}_wallets")  # one source funded several "winners": a farm
    return reasons


def profile_from_stats(stats: dict, now: datetime, bot_tags=("sandwich_bot", "wash_trader", "snipe_bot")) -> dict | None:
    """30-day profile. `bot` = GMGN tags it as a bot, or it trades far more than a person could
    (1,500+ coins or 6,000+ swaps in 30 days; GMGN stops counting coins at 2,000)."""
    p = stats.get("pnl_stat") or {}
    if not stats:
        return None
    traded = int(num(p.get("token_num")))
    wins = int(num(p.get("pnl_0x_2x_num")) + num(p.get("pnl_2x_5x_num")) + num(p.get("pnl_gt_5x_num")))
    swaps = int(num(stats.get("buy")) + num(stats.get("sell")))
    tags = sorted((stats.get("common") or {}).get("tags") or [])
    return {"tags": tags, "bot_tagged": bool(set(tags) & set(bot_tags)),
        "win_rate": round(num(p.get("winrate")), 3), "coins_traded": traded, "wins": wins,
        "losses": int(num(p.get("pnl_lt_nd5_num")) + num(p.get("pnl_nd5_0x_num"))),
        "big_wins": int(num(p.get("pnl_gt_5x_num"))), "realised_pnl_usd": round(num(stats.get("realized_profit")), 2),
        "swaps": swaps, "bot": bool(set(tags) & set(bot_tags)) or traded >= 1500 or swaps >= 6000,
        "period": "30d", "source": "gmgn",
        "profiled_at": now.isoformat(),
    }


def quality_reasons(hits: list[dict], prof: dict, tokens: dict, cfg: dict, now: datetime) -> list[str]:
    """Why a tracked wallet should be dropped (empty = keep). Needs its 30-day GMGN profile."""
    q = cfg["gmgn"]["wallet_quality"]
    if prof.get("source") != "gmgn":
        return []
    swaps, coins = prof.get("swaps") or 0, prof.get("coins_traded") or 0
    wr, pnl = prof.get("win_rate") or 0, prof.get("realised_pnl_usd") or 0
    reasons = []
    if prof.get("bot"):
        reasons.append("bot")
    recent = any((h.get("first_buy_time") or 0) > now.timestamp() - 30 * 86400 for h in hits)
    if swaps <= q["inactive_max_swaps"] and not recent:  # (GMGN's stats can lag for wallets trading right now)
        reasons.append("inactive_30d")
    if (swaps >= q["bot_min_swaps"] or coins >= q["bot_min_coins"]) and not (wr >= q["bot_keep_min_win_rate"] and pnl > 0):
        reasons.append("near_bot")
    if len({h["mint"] for h in hits}) < 2:  # repeat winners are only dropped for the two rules above
        if coins >= q["spray_min_coins"] and wr < q["spray_max_win_rate"] and pnl < 0:
            reasons.append("losing_sprayer")
        biggest = max((h.get("usd_in") if h.get("usd_in") is not None else (h.get("sol_in") or 0) * sol_usd_hint())
                      for h in hits)
        if biggest < q["lottery_max_buy_usd"]:
            reasons.append("lottery_ticket")
        if all((tokens.get(h["mint"]) or {}).get("reject") for h in hits) \
                and not (wr >= q["rug_keep_min_win_rate"] and pnl > 0):
            reasons.append("rug_only")
        if pnl < -q["max_30d_loss_usd"]:
            reasons.append("big_30d_loser")
    return reasons


def update_outcomes(alerts: list[dict], chain: str, rows: dict[str, dict], now: datetime, days: float = 3) -> None:
    """Records how high each 🚀 early / ⭐ high-score alert's coin went *after* the alert (for the hit rate).
    Uses the current market cap, and GMGN's all-time high once it passes the high at alert time."""
    cutoff = (now - timedelta(days=days)).isoformat()
    for a in alerts:
        if a.get("type") not in ("early", "scorecard") or a.get("chain") != chain or a["at"] < cutoff:
            continue
        row = rows.get(a["token"])
        if not row:
            continue
        a.setdefault("peak_after", a.get("mcap") or 0)
        cand = num(row.get("market_cap"))
        ath, ath0 = num(row.get("history_highest_market_cap")), a.get("ath_at_alert")
        if ath0 is not None and ath > ath0:
            cand = max(cand, ath)
        if cand > a["peak_after"]:
            a["peak_after"] = round(cand)
            a["peak_at"] = now.isoformat()
        a["mcap_now"] = round(num(row.get("market_cap")))


def alert_performance(alerts: list[dict], since_iso: str, until_iso: str | None = None) -> dict:
    """Hit rate of early / high-score alerts: how many ran 2x / 5x / 10x above the market cap at alert time."""
    out = {}
    for kind in ("early", "scorecard"):
        xs = [a["peak_after"] / a["mcap"] for a in alerts if a.get("type") == kind and a.get("mcap") and "peak_after" in a
              and a["at"] >= since_iso and (until_iso is None or a["at"] <= until_iso)]
        if xs:
            xs.sort()
            out[kind] = {"n": len(xs), "2x": sum(x >= 2 for x in xs), "5x": sum(x >= 5 for x in xs),
                         "10x": sum(x >= 10 for x in xs), "median": round(xs[len(xs) // 2], 2)}
    return out


# ---------------------------------------------------------------------------------------------- pulse
def words_of(rows: list[dict]) -> Counter:
    c = Counter()
    for r in rows:
        text = f"{r.get('name') or ''} {r.get('symbol') or ''}".lower()
        for wd in set(re.findall(r"[a-z][a-z0-9]{2,}", text)) - STOPWORDS:
            c[wd] += 1
    return c


def update_pulse(pulse: dict, day: str, chain: str, trenches: dict, ranked: list[dict], runners: dict) -> None:
    d = pulse.setdefault(day, {"samples": 0, "new_sum": 0, "near_sum": 0, "graduated": [], "launchpads": {},
                               "words": {}, "hold_sum": 0.0, "hold_n": 0, "runners": {}})
    d["samples"] += 1
    d["new_sum"] += len(trenches.get("new_creation") or [])
    d["near_sum"] += len(trenches.get("near_completion") or [])
    grads = trenches.get("completed") or []
    seen = set(d["graduated"])
    fresh = [r for r in grads if r["address"] not in seen]
    d["graduated"] = (d["graduated"] + [r["address"] for r in fresh])[-3000:]
    lp = Counter(d["launchpads"])
    lp.update(launchpad_of(r) or "other" for r in fresh)
    d["launchpads"] = dict(lp.most_common(12))
    for r in grads:
        ath = num(r.get("history_highest_market_cap"))
        if ath:
            d["hold_sum"] += min(1.0, num(r.get("market_cap")) / ath)
            d["hold_n"] += 1
    w = Counter(d["words"])
    w.update(words_of(fresh + [r for r in ranked if r["address"] in runners and r["address"] not in d["runners"]]))
    d["words"] = dict(w.most_common(40))
    for addr, info in runners.items():
        best = d["runners"].get(addr)
        if not best or info["peak"] > best["peak"]:
            d["runners"][addr] = info
    if len(d["runners"]) > 400:
        d["runners"] = dict(sorted(d["runners"].items(), key=lambda kv: -kv[1]["peak"])[:400])


def pulse_summary(pulse: dict, day: str) -> dict | None:
    d = pulse.get(day)
    if not d or not d["samples"]:
        return None
    runners = sorted(d["runners"].values(), key=lambda r: -r["peak"])
    prev = [len(pulse[k]["runners"]) for k in sorted(pulse) if k < day][-7:]
    avg = statistics.mean(prev) if prev else None
    n = len(runners)
    mood = ("Hot" if n >= 1.3 * avg else "Cold" if n <= 0.7 * avg else "Warm") if avg else None  # needs history
    return {
        "mood": mood, "runners_100k": n, "runners_avg_7d": round(avg, 1) if avg is not None else None,
        "graduated": len(d["graduated"]), "launchpads": sorted(d["launchpads"].items(), key=lambda kv: -kv[1])[:4],
        "hold_rate": round(d["hold_sum"] / d["hold_n"], 2) if d["hold_n"] else None,
        "narratives": [k for k, v in sorted(d["words"].items(), key=lambda kv: -kv[1]) if v >= 2][:6],
        "top_runners": runners[:3],
    }


# ---------------------------------------------------------------------------------------------- the cycle
class Analyzer:
    def __init__(self, cfg: dict, gm: Gmgn, now: datetime | None = None, dry_run: bool = False):
        self.cfg, self.g, self.gm, self.dry = cfg, cfg["gmgn"], gm, dry_run
        self.now = now or utcnow()
        self.state = read_json(STATE, {})
        self.alerts = read_json(ALERTS, [])
        self.rows: dict[str, dict[str, dict]] = {c: {} for c in CHAINS}  # this cycle's GMGN rows by address
        self.messages: list[str] = []

    # -- storage helpers
    def load(self, chain: str, name: str, default):
        return read_json(data_dir(chain) / name, default)

    def save(self, chain: str, name: str, obj) -> None:
        write_json(data_dir(chain) / name, obj)

    def chains(self) -> list[str]:
        return [c for c in CHAINS if c in self.g["chains"]]

    # -- 1. discovery
    def discover(self, chain: str) -> dict:
        cid, now, w = CHAIN_IDS[chain], self.now, self.cfg["wallets"]
        trenches = self.gm.trenches(cid)
        ranked = []
        for interval in self.g["rank_intervals"]:
            ranked += self.gm.rank(cid, interval, 100)
        rows = {r["address"]: r for r in [*ranked, *(r for v in trenches.values() for r in v)] if r.get("address")}
        self.rows[chain] = rows
        tokens = self.load(chain, "tokens.json", {})
        stats = Counter(discovered=len(rows))
        runners = {}
        for addr, row in rows.items():
            peak = num(row.get("history_highest_market_cap"))
            rec_old = tokens.get(addr)
            created = num(row.get("open_timestamp")) or num(row.get("creation_timestamp"))
            age_h = (now.timestamp() - created) / 3600 if created else None
            card = scorecard(row, chain, self.cfg)
            if (peak >= w["target_mcap_usd"] and launchpad_ok(row, chain, self.cfg) and (age_h or 0) <= 24 * 7
                    and not card["reject"]):
                runners[addr] = {"symbol": row.get("symbol"), "peak": round(peak), "launchpad": launchpad_of(row)}
            if peak < self.g["track_min_peak_usd"] or (age_h is not None and age_h > 24 * self.g["max_coin_age_days"]):
                continue
            rec = {**(rec_old or {}), **coin_record(row, chain, now), **card, "seen_at": now.isoformat()}
            rec.setdefault("first_seen", now.isoformat())
            if not launchpad_ok(row, chain, self.cfg):
                rec.update(verdict="rejected", reasons=[f"launchpad_{rec['origin'] or 'unknown'}"], checked_at=now.isoformat())
                stats["launchpad_rejected"] += 1 if not rec_old else 0
            elif card["reject"] and (rec_old or {}).get("verdict") != "analyzed":
                if (rec_old or {}).get("verdict") != "rejected":
                    stats["safety_rejected"] += 1
                    rec["checked_at"] = now.isoformat()
                rec.update(verdict="rejected", reasons=card["reject"])
            elif peak >= w["target_mcap_usd"]:
                if rec.get("verdict") not in ("analyzed", "rejected", "queued"):
                    rec.update(verdict="queued", reasons=[], crossed_at=now.isoformat())
            else:
                rec.setdefault("verdict", "watching")
            tokens[addr] = rec
            self.maybe_scorecard_alert(chain, rec, rec_old)
        self.save(chain, "tokens.json", self.prune(tokens))
        update_outcomes(self.alerts, chain, rows, now)
        pulse = self.load(chain, "pulse.json", {})
        update_pulse(pulse, now.date().isoformat(), chain, trenches, ranked, runners)
        self.save(chain, "pulse.json", {k: pulse[k] for k in sorted(pulse)[-35:]})
        stats["below_target_peak"] = sum(num(r.get("history_highest_market_cap")) < w["target_mcap_usd"] for r in rows.values())
        return stats

    def prune(self, tokens: dict) -> dict:
        keep = {}
        for k, t in tokens.items():
            age = hours_since(t.get("seen_at") or t.get("checked_at"), self.now)
            if t.get("verdict") == "analyzed" or t.get("wallets") or age < 24 * self.g["keep_unanalysed_days"]:
                keep[k] = t
        return keep

    # -- 2. wallet tracker
    def due(self, t: dict) -> bool:
        passes = t.get("passes") or []
        if t.get("verdict") == "queued":
            return True
        if t.get("verdict") != "analyzed" or not passes or len(passes) > len(self.g["recheck_hours"]):
            return False  # (coins analysed by the old on-chain scanner have no passes: leave them be)
        return hours_since(t.get("crossed_at"), self.now) >= self.g["recheck_hours"][len(passes) - 1]

    def analyze(self, chain: str, stats: Counter) -> None:
        cid, now = CHAIN_IDS[chain], self.now
        tokens = self.load(chain, "tokens.json", {})
        wallets = self.load(chain, "wallets.json", {})
        known_bots = {a for a, p in self.load(chain, "wallet_profiles.json", {}).items() if p.get("bot")}
        removed = self.load(chain, "removed_wallets.json", {})
        restored = 0
        queue = sorted((t for t in tokens.values() if self.due(t)),
                       key=lambda t: (t.get("verdict") != "queued", -(t.get("peak_mcap_usd") or 0)))
        for t in queue[: self.g["max_coins_per_cycle"]]:
            created_ts = datetime.fromisoformat(t["created_at"]).timestamp() if t.get("created_at") else 0
            first_pass = t["verdict"] == "queued"
            if first_pass:
                peak, why = check_candles(self.gm.kline(cid, t["mint"], "15m"), t["total_supply"], created_ts, self.cfg)
                if peak:
                    t["confirmed_peak_mcap"] = peak
                if why:
                    t.update(verdict="skipped" if why == ["launched_above_entry_cap"] else "rejected",
                             reasons=why, checked_at=now.isoformat())
                    stats["integrity_rejected" if t["verdict"] == "rejected" else "skipped"] += 1
                    continue
            traders = self.gm.top_traders(cid, t["mint"], 100, order_by="profit")
            hits, why = [], Counter()
            for row in traders:
                hit, reason = qualify(row, t, self.cfg)
                if hit and hit["wallet"] in known_bots:
                    hit, reason = None, "bot"
                if hit:
                    hits.append(hit)
                else:
                    why[reason] += 1
            bad = integrity(hits, self.cfg)
            t["passes"] = (t.get("passes") or []) + [now.isoformat()]
            t["traders_checked"] = len(traders)
            t["early_buyers_checked"] = len(traders)
            t["skip_counts"] = dict(why.most_common(8))
            if bad:
                t.update(verdict="rejected", reasons=bad, checked_at=now.isoformat(), wallets=[])
                stats["integrity_rejected"] += 1
                continue
            old = {h["wallet"]: h for h in t.get("wallets") or []}
            merged = []
            for h in hits:
                prev = old.pop(h["wallet"], None)
                h["found_at"] = prev["found_at"] if prev else now.isoformat()
                merged.append(h)
            merged += [h for h in old.values() if h["wallet"] not in known_bots]  # earlier winners stay
            # A wallet removed by the quality rules: its old win stays removed, but a win on a new coin brings it
            # back with its earlier hits, as a repeat winner (then judged again at the next quality check).
            keep = []
            for h in merged:
                gone = removed.get(h["wallet"])
                if gone and any(x["mint"] == h["mint"] for x in gone["hits"]):
                    continue
                if gone:
                    wallets[h["wallet"]] = {"hits": gone["hits"]}
                    del removed[h["wallet"]]
                    restored += 1
                keep.append(h)
            merged = keep
            merged.sort(key=lambda h: -h["multiple"])
            new = [h for h in merged if h["found_at"] == now.isoformat()]
            t.update(verdict="analyzed", reasons=[], wallets=merged)
            if first_pass or new:
                t["checked_at"] = now.isoformat()  # counts the coin in today's report
            stats["analyzed"] += 1 if first_pass else 0
            stats["wallets_found"] += len(new)
            for h in merged:
                entry = wallets.setdefault(h["wallet"], {"hits": []})
                entry["hits"] = [x for x in entry["hits"] if x["mint"] != h["mint"]] + [h]
            log.info("%s %s: %d traders, %d winners (%d new)%s", chain, t["symbol"], len(traders), len(merged), len(new),
                     f" skipped {dict(why.most_common(4))}" if traders else "")
        self.save(chain, "tokens.json", tokens)
        self.save(chain, "wallets.json", wallets)
        if restored:
            self.save(chain, "removed_wallets.json", removed)
            log.info("%s: %d removed wallet(s) won again and are back", chain, restored)

    # -- 3. wallet profiles (win rate)
    def refresh_profiles(self, chain: str) -> int:
        cid = CHAIN_IDS[chain]
        wallets = self.load(chain, "wallets.json", {})
        profiles = self.load(chain, "wallet_profiles.json", {})
        stale = [a for a in wallets
                 if (profiles.get(a) or {}).get("source") != "gmgn"
                 or hours_since(profiles[a].get("profiled_at"), self.now) >= self.g["profile_refresh_hours"]]
        # never-profiled wallets first, then the most recent winners
        stale.sort(key=lambda a: max(h["found_at"] for h in wallets[a]["hits"]), reverse=True)
        stale.sort(key=lambda a: (profiles.get(a) or {}).get("source") == "gmgn")
        done, bots = 0, set()
        for a in stale[: self.g["max_profiles_per_cycle"]]:
            p = profile_from_stats(self.gm.wallet_stats(cid, a, "30d"), self.now, self.g["exclude_wallet_tags"])
            if p:
                profiles[a] = p
                done += 1
                if p["bot"]:
                    bots.add(a)
        if done:
            self.save(chain, "wallet_profiles.json", profiles)
        self.apply_quality(chain)
        return done

    def apply_quality(self, chain: str) -> dict[str, list[str]]:
        """Drops tracked wallets whose 30-day record fails the quality rules (no API calls).
        They move to removed_wallets.json with the reasons and their hits, so nothing is lost."""
        wallets = self.load(chain, "wallets.json", {})
        profiles = self.load(chain, "wallet_profiles.json", {})
        tokens = self.load(chain, "tokens.json", {})
        drop = {}
        for a, w in wallets.items():
            why = quality_reasons(w["hits"], profiles.get(a) or {}, tokens, self.cfg, self.now)
            if why:
                drop[a] = why
        if not drop:
            return {}
        removed = self.load(chain, "removed_wallets.json", {})
        for a, why in drop.items():
            removed[a] = {"reasons": why, "removed_at": self.now.isoformat(), "hits": wallets.pop(a)["hits"]}
        for t in tokens.values():
            if any(h["wallet"] in drop for h in t.get("wallets") or []):
                t["wallets_removed"] = (t.get("wallets_removed") or 0) + sum(h["wallet"] in drop for h in t["wallets"])
                t["wallets"] = [h for h in t["wallets"] if h["wallet"] not in drop]
        self.save(chain, "wallets.json", wallets)
        self.save(chain, "tokens.json", tokens)
        self.save(chain, "removed_wallets.json", removed)
        log.info("%s: removed %d wallet(s): %s", chain, len(drop), dict(Counter(r for v in drop.values() for r in v)))
        return drop

    # -- 4. live buy alerts
    def watched(self, chain: str) -> list[str]:
        """Best tracked wallets, by repeat wins, best multiple and win rate. Bots are left out."""
        a = self.g["alerts"]
        wallets = self.load(chain, "wallets.json", {})
        profiles = self.load(chain, "wallet_profiles.json", {})
        rows = []
        for addr, w in wallets.items():
            p = profiles.get(addr) or {}
            if p.get("source") != "gmgn":
                continue  # not checked for bots yet (wallets are profiled within ~15 minutes of being found)
            wr = p.get("win_rate")
            if p.get("bot") or ((p.get("coins_traded") or 0) >= 10 and wr is not None and wr < a["min_win_rate"]):
                continue
            best = max(h["multiple"] for h in w["hits"])
            rows.append((len(w["hits"]), best, wr or 0, addr))
        rows.sort(reverse=True)
        return [r[3] for r in rows[: a["max_wallets_per_chain"]]]

    def wallet_summary(self, chain: str, addr: str, wallets: dict, profiles: dict) -> str:
        hits = (wallets.get(addr) or {}).get("hits") or []
        p = profiles.get(addr) or {}
        bits = []
        if hits:
            bits.append(f"{len(hits)} win{'s' if len(hits) != 1 else ''}, best {max(h['multiple'] for h in hits):.1f}x")
        if p.get("coins_traded"):
            bits.append(f"WR {round(p['win_rate'] * 100)}%")
        return f" ({' · '.join(bits)})" if bits else ""

    def coin_card(self, chain: str, token: str) -> dict:
        row = self.rows[chain].get(token)
        if row is None:
            tokens = self.load(chain, "tokens.json", {})
            if token in tokens and hours_since(tokens[token].get("seen_at"), self.now) < 1:
                return tokens[token]
            sec = self.gm.token_security(CHAIN_IDS[chain], token) or {}
            card = scorecard(sec, chain, self.cfg)
            # GMGN's security record lacks holder/bundler/insider data, so no score: only basic checks
            return {"score": None, "grade": None, "basic": True, "flags": card["flags"], "reject": card["reject"]}
        return scorecard(row, chain, self.cfg)

    def poll_alerts(self) -> int:
        a = self.g["alerts"]
        if not a["enabled"]:
            return 0
        seen = self.state.setdefault("activity_seen", {})
        alerted = self.state.setdefault("alerted", {})
        cutoff = (self.now - timedelta(days=7)).isoformat()
        self.state["alerted"] = alerted = {k: v for k, v in alerted.items() if v >= cutoff}
        lines, buys = [], []
        for chain in self.chains():
            cid = CHAIN_IDS[chain]
            wallets = self.load(chain, "wallets.json", {})
            profiles = self.load(chain, "wallet_profiles.json", {})
            for addr in self.watched(chain):
                key = f"{chain}:{addr}"
                acts = self.gm.wallet_activity(cid, addr, 20)
                if not acts:
                    continue
                last = seen.get(key)
                seen[key] = max(int(num(x.get("timestamp"))) for x in acts)
                if last is None:
                    continue  # first look at this wallet: remember where we are, don't alert on old trades
                for x in sorted(acts, key=lambda x: num(x.get("timestamp"))):
                    ts = int(num(x.get("timestamp")))
                    tok = (x.get("token") or {})
                    taddr = tok.get("address")
                    if ts <= last or x.get("event_type") != "buy" or not taddr or taddr in a["ignore_tokens"]:
                        continue
                    usd = num(x.get("cost_usd")) or num(x.get("buy_cost_usd"))
                    mcap = num(x.get("price_usd")) * num(tok.get("total_supply"))
                    if usd < a["min_buy_usd"] or (mcap and mcap > a["max_mcap_usd"]):
                        continue
                    k = f"{chain}:{addr}:{taddr}"
                    if k in alerted:
                        continue
                    alerted[k] = self.now.isoformat()
                    buys.append({"chain": chain, "wallet": addr, "token": taddr, "symbol": tok.get("symbol") or short(taddr),
                                 "usd": round(usd), "mcap": round(mcap), "at": iso(ts),
                                 "who": self.wallet_summary(chain, addr, wallets, profiles)})
        if not buys:
            return 0
        by_token: dict[tuple, list] = {}
        recent = [x for x in self.alerts if x.get("type") == "buy" and hours_since(x["at"], self.now) * 60 <= a["cluster_minutes"]]
        for b in buys:
            by_token.setdefault((b["chain"], b["token"]), []).append(b)
        for (chain, token), group in by_token.items():
            card = self.coin_card(chain, token)
            earlier = {x["wallet"] for x in recent if x["chain"] == chain and x["token"] == token}
            everyone = earlier | {b["wallet"] for b in group}
            c = CHAIN_META[chain]
            risk = (f"Score <b>{card['score']}/100</b> ({card['grade']})" if card.get("score") is not None
                    else "Too new to score · basic safety checks " + ("failed" if card.get("reject") else "passed"))
            if card.get("reject"):
                risk += " · ⛔ " + esc(", ".join(card["reject"][:3]))
            elif card.get("flags"):
                risk += " · ⚠️ " + esc(", ".join(card["flags"][:3]))
            b0 = group[0]
            head = (f"🚨 <b>{len(everyone)} tracked wallets</b> bought {coin_link(chain, token, b0['symbol'])}"
                    if len(everyone) >= 2 else f"🔔 Tracked wallet bought {coin_link(chain, token, b0['symbol'])}")
            body = [f"{head} · {c['icon']} {c['name']}"]
            for b in group:
                body.append(f"• {wallet_link(chain, b['wallet'])}{esc(b['who'])} · <b>{money(b['usd'])}</b>"
                            + (f" at {money(b['mcap'])} mcap" if b["mcap"] else ""))
            body.append(risk)
            lines.append("\n".join(body))
            for b in group:
                self.alerts.append({**b, "type": "buy", "cluster": len(everyone), "score": card.get("score"),
                                    "grade": card.get("grade"), "flags": card.get("flags", [])[:4],
                                    "reject": card.get("reject", [])[:3]})
        self.messages += lines[: a["max_per_cycle"]]
        return len(buys)

    def maybe_scorecard_alert(self, chain: str, rec: dict, old: dict | None) -> None:
        a = self.g["scorecard_alerts"]
        if not a["enabled"] or rec.get("reject") or rec.get("verdict") == "rejected":
            return
        if old and old.get("scorecard_alerted"):
            rec["scorecard_alerted"] = old["scorecard_alerted"]
            return
        if not (rec["score"] >= a["min_score"] and rec["smart_degen_count"] >= a["min_smart_wallets"]
                and a["min_mcap_usd"] <= rec["mcap_usd"] <= a["max_mcap_usd"] and (rec["age_hours"] or 99) <= a["max_age_hours"]):
            return
        day = self.now.date().isoformat()
        count = self.state.setdefault("scorecard_alerts", {}).get(f"{chain}:{day}", 0)
        if count >= a["max_per_day_per_chain"]:
            return
        self.state["scorecard_alerts"][f"{chain}:{day}"] = count + 1
        rec["scorecard_alerted"] = self.now.isoformat()
        c = CHAIN_META[chain]
        flags = (" · ⚠️ " + esc(", ".join(rec["flags"][:3]))) if rec["flags"] else ""
        self.messages.append(
            f"⭐ <b>High-score coin</b> {coin_link(chain, rec['mint'], rec['symbol'])} · {c['icon']} {c['name']}\n"
            f"Score <b>{rec['score']}/100</b> ({rec['grade']}) · {money(rec['mcap_usd'])} mcap · "
            f"{rec['age_hours']:.1f}h old · {rec['smart_degen_count']} smart wallets holding · {esc(rec['origin'])}{flags}")
        self.alerts.append({"type": "scorecard", "chain": chain, "token": rec["mint"], "symbol": rec["symbol"],
                            "mcap": rec["mcap_usd"], "ath_at_alert": rec["peak_mcap_usd"], "peak_after": rec["mcap_usd"],
                            "score": rec["score"], "grade": rec["grade"],
                            "smart": rec["smart_degen_count"], "at": self.now.isoformat(), "flags": rec["flags"][:4]})

    # -- the whole cycle
    def run_cycle(self, discovery_due: bool | None = None) -> dict:
        now = self.now
        if discovery_due is None:
            discovery_due = hours_since(self.state.get("last_discovery"), now) * 60 >= self.g["discovery_minutes"] - 1
        summary = {"at": now.isoformat()}
        try:
            summary["alerts"] = self.poll_alerts()
            if discovery_due:
                self.state["last_discovery"] = now.isoformat()
                for chain in self.chains():
                    calls = self.gm.calls
                    stats = self.discover(chain)
                    self.analyze(chain, stats)
                    stats["profiled"] = self.refresh_profiles(chain)
                    run = {"at": now.isoformat(), "source": "gmgn", "api_calls": self.gm.calls - calls,
                           **{k: stats.get(k, 0) for k in ("discovered", "analyzed", "wallets_found", "safety_rejected",
                                                           "launchpad_rejected", "integrity_rejected", "skipped",
                                                           "below_target_peak", "profiled")}}
                    runs = self.load(chain, "runs.json", [])
                    self.save(chain, "runs.json", (runs + [run])[-3000:])
                    summary[chain] = run
                    log.info("%s cycle: %s", chain, run)
        except PlanError as e:
            log.error("%s", e)
            print(f"::error::{e}")
        finally:
            write_json(STATE, self.state)
            write_json(ALERTS, self.alerts[-800:])
            if self.messages:
                if self.dry:
                    print("\n\n".join(self.messages))
                else:
                    send(self.messages, None, what="alert")
        return summary


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="print Telegram alerts instead of sending them")
    ap.add_argument("--discover", action="store_true", help="run discovery now even if not due")
    ap.add_argument("--config")
    args = ap.parse_args(argv)
    setup_logging()
    cfg = load_config(args.config)
    gm = Gmgn(plan=cfg["gmgn"].get("plan", "free"))
    if not gm.key:
        print("::error::GMGN_API_KEY is not set; add it under Settings → Secrets and variables → Actions")
        return 1
    Analyzer(cfg, gm, dry_run=args.dry_run).run_cycle(True if args.discover else None)
    log.info("GMGN API calls this cycle: %d", gm.calls)
    return 0


if __name__ == "__main__":
    sys.exit(main())
