"""Nightly Telegram digest: one message covering every chain, built from that day's report files.

Run after the per-chain reports:  python -m agent.digest [--date YYYY-MM-DD] [--dry-run]
Needs TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID (otherwise it only prints the message).
"""
from __future__ import annotations

import argparse
import html
import os
import re
import sys
from datetime import date, timedelta

import requests

from .common import load_config, read_json, setup_logging, utcnow
from .report import data_dir

CHAINS = {
    "solana":    {"name": "Solana", "icon": "🟣", "unit": "USD", "gmgn": "sol", "explorer": None, "dex": "solana"},
    "bsc":       {"name": "BSC", "icon": "🟡", "unit": "USD", "gmgn": "bsc", "explorer": None, "dex": "bsc"},
    "base":      {"name": "Base", "icon": "🔵", "unit": "USD", "gmgn": "base", "explorer": None, "dex": "base"},
    "robinhood": {"name": "Robinhood", "icon": "🟢", "unit": "USD", "gmgn": "robinhood",
                  "explorer": "https://robinhoodchain.blockscout.com", "dex": "robinhood"},
}
MAX_LEN = 3900          # Telegram's limit is 4096 characters per message
TOP_WALLETS = 5         # new wallets listed per chain
BIDI = re.compile("[‎‏‪-‮⁦-⁩]")


def esc(s) -> str:
    return html.escape(BIDI.sub("", str(s or "")), quote=True)


def short(a: str) -> str:
    return f"{a[:4]}…{a[-4:]}" if a and len(a) > 10 else a or ""


def money(n: float) -> str:
    a = abs(n)
    if a >= 1e6:
        return f"${n / 1e6:.2f}M".replace(".00M", "M")
    if a >= 1e3:
        return f"${n / 1e3:.1f}K".replace(".0K", "K")
    return f"${n:,.0f}"


def pnl_text(h: dict, unit: str = "USD") -> str:
    """GMGN hits carry USD; hits from the old Solana scanner carry SOL."""
    v = h.get("pnl_usd", h.get("pnl_sol"))
    if v is None:
        return ""
    sign = "+" if v >= 0 else "−"
    return f"{sign}{money(abs(v))}" if "pnl_usd" in h else f"{sign}{abs(v):,.1f} SOL"


def wallet_link(chain: str, a: str) -> str:
    c = CHAINS[chain]
    url = f"https://gmgn.ai/{c['gmgn']}/address/{a}" if c["gmgn"] else f"{c['explorer']}/address/{a}"
    return f'<a href="{esc(url)}">{esc(short(a))}</a>'


def coin_link(chain: str, mint: str, symbol: str) -> str:
    c = CHAINS[chain]
    url = f"https://gmgn.ai/{c['gmgn']}/token/{mint}" if c["gmgn"] else f"https://dexscreener.com/{c['dex']}/{mint}"
    return f'<a href="{esc(url)}">{esc(symbol or short(mint))}</a>'


def plain_note(md: str, limit: int = 320) -> str:
    """First part of the AI summary as plain text (markdown stripped), cut at a sentence end."""
    text = re.sub(r"\*\*|`|^#+\s*|^\s*[-*]\s+", "", md, flags=re.M)
    text = re.sub(r"\n+", " ", text).strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    return (cut[:end + 1] if end > limit // 2 else cut.rstrip() + "…")


def win_rate_text(profiles: dict, wallet: str) -> str:
    p = profiles.get(wallet) or {}
    if not p.get("coins_traded"):
        return ""
    return f" · WR {round(p['win_rate'] * 100)}% ({p['coins_traded']})"


def pulse_line(p: dict | None) -> str:
    if not p:
        return ""
    mood = {"Hot": "🔥 Hot", "Warm": "🌤 Warm", "Cold": "🧊 Cold"}.get(p.get("mood"), "📡 Market")
    bits = [f"{p['runners_100k']} coins hit $100K"
            + (f" (7-day avg {p['runners_avg_7d']:g})" if p.get("runners_avg_7d") is not None else ""),
            f"{p['graduated']} graduated"]
    if p.get("hold_rate") is not None:
        bits.append(f"graduates hold {round(p['hold_rate'] * 100)}% of their peak")
    line = f"{mood} · " + " · ".join(bits)
    if p.get("launchpads"):
        line += "\n🚀 " + ", ".join(f"{esc(k)} {v}" for k, v in p["launchpads"][:3])
    if p.get("narratives"):
        line += "\n🗣 Narratives: " + ", ".join(esc(n) for n in p["narratives"][:5])
    return line


def alerts_line(alerts: list[dict], chain: str, day: str) -> str:
    todays = [a for a in alerts if a.get("chain") == chain and a.get("at", "").startswith(day)]
    buys = [a for a in todays if a.get("type") == "buy"]
    if not todays:
        return ""
    clusters = len({a["token"] for a in buys if a.get("cluster", 1) >= 2})
    stars = sum(a.get("type") == "scorecard" for a in todays)
    early = sum(a.get("type") == "early" for a in todays)
    bits = [f"{len(buys)} tracked-wallet buy{'s' if len(buys) != 1 else ''}"]
    if clusters:
        bits.append(f"{clusters} cluster{'s' if clusters != 1 else ''}")
    if early:
        bits.append(f"{early} early")
    if stars:
        bits.append(f"{stars} high-score coin{'s' if stars != 1 else ''}")
    return "🔔 Alerts: " + " · ".join(bits)


def chain_section(chain: str, r: dict | None, day: str, profiles: dict | None = None,
                  pulse: dict | None = None, alerts: list[dict] | None = None) -> str:
    profiles = profiles or {}
    c = CHAINS[chain]
    head = f"{c['icon']} <b>{c['name']}</b>"
    if not r or not r["stats"].get("runs"):
        return f"{head}\n<i>No scans today.</i>"
    s = r["stats"]
    lines = [f"{head}  ·  {s['analyzed']} coins analysed · {s['rejected']} unsafe removed"]
    for extra in (pulse_line(pulse), alerts_line(alerts or [], chain, day)):
        if extra:
            lines.append(extra)
    new = r.get("new_wallets") or []
    if new:
        tens = sum(1 for h in new if h["multiple"] >= 10)
        lines.append(f"🏆 <b>{len(new)} new wallet{'s' if len(new) != 1 else ''}</b>"
                     + (f" ({tens} at 10x+)" if tens else ""))
        for i, h in enumerate(new[:TOP_WALLETS], 1):
            star = "🔥 " if h["multiple"] >= 10 else ""
            lines.append(f"{i}. {star}{wallet_link(chain, h['wallet'])} <b>{h['multiple']:.1f}x</b> on "
                         f"{coin_link(chain, h['mint'], h['symbol'])} · entry {money(h['avg_entry_mcap'])} · "
                         f"{pnl_text(h, c['unit'])}{win_rate_text(profiles, h['wallet'])}")
        if len(new) > TOP_WALLETS:
            lines.append(f"<i>+{len(new) - TOP_WALLETS} more on the dashboard</i>")
    else:
        lines.append("No new wallets today.")
    repeat = [w for w in r.get("leaderboard") or [] if w["hits"] >= 2 and w["last_hit"].startswith(day)]
    for w in repeat[:3]:
        coins = ", ".join(esc(t) for t in w["tokens"][-4:])
        lines.append(f"🔁 Repeat winner {wallet_link(chain, w['wallet'])}: <b>{w['hits']} coins</b> ({coins}), "
                     f"median {w['median_multiple']:.1f}x{win_rate_text(profiles, w['wallet'])}")
    best = max(r.get("passed_tokens") or [], key=lambda t: t.get("wallets_found", 0), default=None)
    if best and best.get("wallets_found", 0) >= 2:
        lines.append(f"🎯 Most winners: {coin_link(chain, best['mint'], best['symbol'])} "
                     f"({best['wallets_found']} wallets)")
    if r.get("ai_summary"):
        lines.append(f"🧠 <i>{esc(plain_note(r['ai_summary']))}</i>")
    return "\n".join(lines)


def build_messages(day: str, reports: dict[str, dict | None], cfg: dict, profiles: dict | None = None,
                   pulses: dict | None = None, alerts: list[dict] | None = None,
                   alerts_perf: dict | None = None) -> list[str]:
    """profiles: {chain: {wallet: profile}} (a flat {wallet: profile} is taken as Solana's)."""
    profiles = profiles or {}
    if profiles and not set(profiles) <= set(CHAINS):
        profiles = {"solana": profiles}
    pulses = pulses or {}
    w = cfg["wallets"]
    nice = date.fromisoformat(day).strftime("%a %d %b")
    total = sum(len((r or {}).get("new_wallets") or []) for r in reports.values())
    tens = sum(1 for r in reports.values() for h in (r or {}).get("new_wallets") or [] if h["multiple"] >= 10)
    header = (f"📊 <b>Memecoin Analyzer Daily — {nice}</b>\n"
              f"<b>{total}</b> new wallet{'s' if total != 1 else ''} today"
              + (f", <b>{tens}</b> at 10x+" if tens else "") + "\n"
              f"<i>Coins that peaked at {money(w['target_mcap_usd'])}+ · entry under {money(w['max_entry_mcap_usd'])}"
              f" · {w['min_multiple']:g}x+ · WR = 30-day win rate (coins traded)</i>")
    sections = [chain_section(k, reports.get(k), day, profiles.get(k), pulses.get(k), alerts) for k in CHAINS]
    perf = (alerts_perf or {})
    lines = []
    for kind, label in (("early", "🚀 Early alerts"), ("scorecard", "⭐ High-score alerts")):
        p = perf.get(kind)
        if p:
            lines.append(f"{label} (last 7 days): {p['n']} sent · <b>{p['2x']}</b> ran 2x+ · <b>{p['5x']}</b> 5x+ · "
                         f"{p['10x']} 10x+ after the alert (median {p['median']:g}x)")
    if lines:
        sections.append("🎯 <b>Alert hit rate</b>\n" + "\n".join(lines))
    footer = "<i>Automated on-chain analysis. Not financial advice.</i>"
    messages, current = [], header
    for sec in sections:  # split between chains if the message gets too long
        if len(current) + len(sec) + 2 > MAX_LEN:
            messages.append(current)
            current = sec
        else:
            current += "\n\n" + sec
    current += "\n\n" + footer
    messages.append(current)
    return messages


def send(messages: list[str], dashboard: str | None, what: str = "report") -> bool:
    token, chat = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip(), (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    if not (token and chat):
        missing = [n for n, v in (("TELEGRAM_BOT_TOKEN", token), ("TELEGRAM_CHAT_ID", chat)) if not v]
        print(f"::warning::Telegram not sent: secret(s) missing or empty: {', '.join(missing)}")
        return False
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    ok = True
    for i, text in enumerate(messages):
        body = {"chat_id": chat, "text": text, "parse_mode": "HTML", "link_preview_options": {"is_disabled": True}}
        if dashboard and i == len(messages) - 1:
            body["reply_markup"] = {"inline_keyboard": [[{"text": "📈 Open dashboard", "url": dashboard}]]}
        try:
            r = requests.post(url, json=body, timeout=20)
            if not r.ok:  # e.g. a formatting problem: fall back to plain text so the report still arrives
                print(f"::warning::Telegram rejected the formatted message: {_tg_error(r)}; retrying as plain text")
                plain = re.sub(r"<[^>]+>", "", text)
                r = requests.post(url, json={"chat_id": chat, "text": html.unescape(plain),
                                             "link_preview_options": {"is_disabled": True}}, timeout=20)
            if not r.ok:
                print(f"::error::Telegram did not deliver the {what}: {_tg_error(r)}")
            ok &= r.ok
        except requests.RequestException as e:
            print(f"::error::Telegram could not be reached: {type(e).__name__}")
            ok = False
    if ok:
        print(f"::notice::Telegram {what} delivered ({len(messages)} message{'s' if len(messages) != 1 else ''})")
    return ok


def _tg_error(r) -> str:
    """Telegram's own error text (never includes the bot token)."""
    try:
        return f"HTTP {r.status_code} {r.json().get('description', '')}"
    except (ValueError, AttributeError):
        return f"HTTP {r.status_code}"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="UTC date, default: the day the nightly report covers")
    ap.add_argument("--dry-run", action="store_true", help="print the message instead of sending it")
    ap.add_argument("--config")
    args = ap.parse_args(argv)
    setup_logging()
    cfg = load_config(args.config)
    day = args.date or (utcnow() - timedelta(hours=6)).date().isoformat()
    reports = {k: read_json(data_dir(k) / "reports" / f"{day}.json", None) for k in CHAINS}
    if not any(r and r["stats"].get("runs") for r in reports.values()):
        print(f"::warning::No scans recorded on {day}; no Telegram report sent")
        return 0
    from .analyzer import ALERTS, alert_performance, pulse_summary
    profiles = {k: read_json(data_dir(k) / "wallet_profiles.json", {}) for k in CHAINS}
    pulses = {k: pulse_summary(read_json(data_dir(k) / "pulse.json", {}), day) for k in CHAINS}
    all_alerts = read_json(ALERTS, [])
    week = (date.fromisoformat(day) - timedelta(days=7)).isoformat()
    messages = build_messages(day, reports, cfg, profiles, pulses, all_alerts,
                              alert_performance(all_alerts, week, day + "T23:59:59"))
    if args.dry_run:
        print("\n\n----- next message -----\n\n".join(messages))
        return 0
    return 0 if send(messages, cfg["report"].get("dashboard_url")) else 1


if __name__ == "__main__":
    sys.exit(main())
