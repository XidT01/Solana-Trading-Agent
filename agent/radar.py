"""Early radar: catches high-score coins while they're still small, before the move.

Between the analyzer's 5-minute cycles, this polls GMGN's trenches (new + about-to-graduate coins) on every chain
about once a minute. It remembers each young coin across polls, so it can see momentum: holders and smart-money
wallets joining, buys outpacing sells. A 🚀 EARLY alert goes out when a coin is still under `max_mcap_usd`, scores
well with no hard fails, smart money is in, and momentum is building. Tracked wallets buying it count extra.

Every alert (🚀 early and ⭐ high-score) records its market cap, and later polls record how high the coin went
after the alert, so the hit rate can be measured and the thresholds tuned (dashboard + daily report).

Run:  python -m agent.radar --until <unix seconds> [--dry-run]
"""
from __future__ import annotations

import argparse
import sys
import time

from .analyzer import ALERTS, CHAINS, launchpad_ok, launchpad_of, num, scorecard, update_outcomes
from .common import DATA, load_config, log, read_json, setup_logging, utcnow, write_json
from .digest import CHAINS as CHAIN_META, coin_link, esc, money, send
from .gmgn import CHAIN_IDS, Gmgn, PlanError

STATE = DATA / "radar_state.json"


def snapshot(row: dict, now: float) -> dict:
    return {"t": int(now), "mcap": round(num(row.get("market_cap"))), "holders": int(num(row.get("holder_count"))),
            "smart": int(num(row.get("smart_degen_count"))), "kol": int(num(row.get("renowned_count"))),
            "buys": int(num(row.get("buys"))), "sells": int(num(row.get("sells")))}


def momentum(hist: list[dict], window_s: int) -> dict:
    """Change over the last `window_s` seconds (or since first seen, if newer)."""
    last = hist[-1]
    base = next((h for h in hist if h["t"] >= last["t"] - window_s), hist[0])
    if base is last and len(hist) > 1:
        base = hist[-2]
    minutes = max(1.0, (last["t"] - base["t"]) / 60)
    return {
        "minutes": round(minutes, 1),
        "holders_pct": (last["holders"] - base["holders"]) / base["holders"] if base["holders"] else 0.0,
        "smart_added": last["smart"] - base["smart"],
        "mcap_pct": (last["mcap"] - base["mcap"]) / base["mcap"] if base["mcap"] else 0.0,
    }


def early_signal(row: dict, hist: list[dict], chain: str, cfg: dict, now: float, tracked_buyers: int) -> tuple[bool, dict]:
    """Decides whether a young coin is an early alert. Returns (fire, details)."""
    r = cfg["gmgn"]["radar"]
    card = scorecard(row, chain, cfg)
    last = hist[-1]
    created = num(row.get("open_timestamp")) or num(row.get("creation_timestamp"))
    age_min = (now - created) / 60 if created else None
    mom = momentum(hist, r["momentum_window_minutes"] * 60)
    buys, sells = last["buys"], last["sells"]
    d = {"card": card, "age_min": age_min, "mom": mom, "ratio": buys / sells if sells else float(buys > 0) * 9,
         "tracked": tracked_buyers}
    checks = [
        launchpad_ok(row, chain, cfg),
        age_min is not None and age_min <= r["max_age_minutes"],
        r["min_mcap_usd"] <= last["mcap"] <= r["max_mcap_usd"],
        not card["reject"] and card["score"] >= r["min_score"],
        last["holders"] >= r["min_holders"],
        last["smart"] >= r["min_smart_wallets"] or tracked_buyers >= 1,
        d["ratio"] >= r["min_buy_sell_ratio"],
        # momentum: fresh buyers arriving, or smart money joining, or one of our tracked wallets buying
        len(hist) >= 2 and (mom["holders_pct"] >= r["min_holder_growth"] or mom["smart_added"] >= r["min_smart_added"])
        or tracked_buyers >= 1,
    ]
    return all(checks), d


class Radar:
    def __init__(self, cfg: dict, gm: Gmgn, dry_run: bool = False):
        self.cfg, self.r, self.gm, self.dry = cfg, cfg["gmgn"]["radar"], gm, dry_run
        self.state = read_json(STATE, {"coins": {}, "sent": {}})

    def tracked_buyers(self, alerts: list[dict], chain: str, token: str, now: float) -> int:
        window = self.r["tracked_buy_window_minutes"] * 60
        return len({a["wallet"] for a in alerts if a.get("type") == "buy" and a.get("chain") == chain
                    and a.get("token") == token and now - _ts(a["at"]) <= window})

    def poll(self) -> int:
        now_dt = utcnow()
        now = now_dt.timestamp()
        coins, sent = self.state["coins"], self.state["sent"]
        alerts = read_json(ALERTS, [])
        messages, fired = [], 0
        day = now_dt.date().isoformat()
        for chain in [c for c in CHAINS if c in self.cfg["gmgn"]["chains"]]:
            trenches = self.gm.trenches(CHAIN_IDS[chain])
            rows = {r["address"]: r for k in ("new_creation", "near_completion", "completed")
                    for r in trenches.get(k) or [] if r.get("address")}
            update_outcomes(alerts, chain, rows, now_dt)
            for addr, row in rows.items():
                key = f"{chain}:{addr}"
                hist = coins.setdefault(key, [])
                hist.append(snapshot(row, now))
                del hist[:-self.r["history_points"]]
                if key in sent:
                    continue
                fire, d = early_signal(row, hist, chain, self.cfg, now,
                                       self.tracked_buyers(alerts, chain, addr, now))
                if not fire:
                    continue
                per_day = f"{chain}:{day}"
                if self.state.setdefault("per_day", {}).get(per_day, 0) >= self.r["max_per_day_per_chain"]:
                    continue
                self.state["per_day"][per_day] = self.state["per_day"].get(per_day, 0) + 1
                sent[key] = now_dt.isoformat()
                messages.append(self.message(chain, row, hist[-1], d))
                alerts.append({"type": "early", "chain": chain, "token": addr, "symbol": row.get("symbol") or addr[:6],
                               "mcap": hist[-1]["mcap"],
                               "ath_at_alert": max([round(num(row.get("history_highest_market_cap")))] + [h["mcap"] for h in hist]),
                               "peak_after": hist[-1]["mcap"], "score": d["card"]["score"], "grade": d["card"]["grade"],
                               "smart": hist[-1]["smart"], "holders": hist[-1]["holders"], "tracked": d["tracked"],
                               "age_min": round(d["age_min"] or 0), "flags": d["card"]["flags"][:4],
                               "at": now_dt.isoformat()})
                fired += 1
        # forget coins not seen for an hour, and sent markers after two days
        cutoff = now - 3600
        self.state["coins"] = {k: h for k, h in coins.items() if h and h[-1]["t"] >= cutoff}
        self.state["sent"] = {k: v for k, v in sent.items() if now - _ts(v) < 2 * 86400}
        self.state["per_day"] = {k: v for k, v in self.state.get("per_day", {}).items() if k.endswith(day)}
        write_json(STATE, self.state)
        write_json(ALERTS, alerts[-800:])
        if messages:
            if self.dry:
                print("\n\n".join(messages))
            else:
                send(messages, None, what="early alert")
        return fired

    def message(self, chain: str, row: dict, last: dict, d: dict) -> str:
        c, card, mom = CHAIN_META[chain], d["card"], d["mom"]
        bits = [f"{last['smart']} smart wallets" + (f" (+{mom['smart_added']} in {mom['minutes']:g}m)" if mom["smart_added"] > 0 else "")]
        if d["tracked"]:
            bits.append(f"🔥 {d['tracked']} of our tracked wallets bought")
        bits.append(f"{last['holders']} holders" + (f" (+{mom['holders_pct']:.0%} in {mom['minutes']:g}m)" if mom["holders_pct"] > 0 else ""))
        bits.append(f"buys/sells {d['ratio']:.1f}")
        if last["kol"]:
            bits.append(f"{last['kol']} KOLs")
        flags = ("\n⚠️ " + esc(", ".join(card["flags"][:3]))) if card["flags"] else ""
        return (f"🚀 <b>EARLY</b> {coin_link(chain, row['address'], row.get('symbol'))} · {c['icon']} {c['name']} · "
                f"{esc(launchpad_of(row))}\n"
                f"<b>{money(last['mcap'])}</b> mcap · {round(d['age_min'] or 0)} min old · Score <b>{card['score']}</b> ({card['grade']})\n"
                + " · ".join(bits) + flags +
                f"\n<code>{esc(row['address'])}</code>")


def test_message() -> str:
    """A sample alert in the real format (made-up coin), to check Telegram delivery."""
    row = {"address": "TESTxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxpump", "symbol": "TEST", "launchpad_platform": "Pump.fun"}
    last = {"mcap": 21_400, "holders": 142, "smart": 5, "kol": 1, "buys": 318, "sells": 141}
    d = {"card": {"score": 88, "grade": "A", "flags": []}, "age_min": 24, "ratio": 318 / 141, "tracked": 1,
         "mom": {"minutes": 10, "holders_pct": 0.31, "smart_added": 2, "mcap_pct": 0.6}}
    return "🧪 <b>TEST ALERT</b> (sample coin, not real; this is what an early alert looks like)\n\n" + \
        Radar.message(None, "solana", row, last, d)


def _ts(iso: str) -> float:
    from datetime import datetime
    return datetime.fromisoformat(iso).timestamp()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--until", type=float, help="keep polling until this unix time (default: one poll)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--config")
    ap.add_argument("--test", action="store_true", help="send one sample EARLY alert to Telegram and exit")
    args = ap.parse_args(argv)
    setup_logging()
    cfg = load_config(args.config)
    if args.test:
        text = test_message()
        if args.dry_run:
            print(text)
            return 0
        return 0 if send([text], None, what="test alert") else 1
    if not cfg["gmgn"]["radar"]["enabled"]:
        return 0
    gm = Gmgn(plan=cfg["gmgn"].get("plan", "free"))
    if not gm.key:
        return 1
    radar = Radar(cfg, gm, args.dry_run)
    interval = cfg["gmgn"]["radar"]["interval_seconds"]
    while True:
        started = time.time()
        try:
            fired = radar.poll()
            if fired:
                log.info("radar: %d early alert(s)", fired)
        except PlanError as e:
            log.error("%s", e)
            return 1
        except Exception as e:  # one bad poll must not stop the radar
            log.warning("radar poll failed: %s: %s", type(e).__name__, e)
        if not args.until or time.time() + interval > args.until:
            break
        time.sleep(max(1.0, interval - (time.time() - started)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
