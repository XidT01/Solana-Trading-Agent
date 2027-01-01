"""Tests for the GMGN analyzer (no network: a fake GMGN client returns canned rows)."""
from datetime import datetime, timedelta, timezone

import pytest

import agent.analyzer as an
from agent.common import load_config, read_json, write_json

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
SUPPLY = 1_000_000_000


@pytest.fixture
def cfg():
    return load_config()


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setattr(an, "data_dir", lambda chain: tmp_path / chain)
    monkeypatch.setattr(an, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(an, "ALERTS", tmp_path / "alerts.json")
    return tmp_path


def coin_row(addr="MINT1pump", **kw):
    row = {"address": addr, "symbol": "WAR", "name": "War Dog", "launchpad_platform": "Pump.fun",
           "market_cap": 150_000, "history_highest_market_cap": 400_000, "liquidity": 30_000, "volume": 900_000,
           "holder_count": 1200, "price": 0.00015, "total_supply": str(SUPPLY),
           "open_timestamp": NOW.timestamp() - 5 * 3600, "rug_ratio": 0, "top_10_holder_rate": 0.18,
           "dev_team_hold_rate": 0, "bundler_rate": 0.05, "rat_trader_amount_rate": 0.02,
           "top70_sniper_hold_rate": 0.01, "is_wash_trading": False, "is_honeypot": 0, "renounced_mint": 1,
           "renounced_freeze_account": 1, "smart_degen_count": 6, "renowned_count": 1, "twitter_username": "wardog",
           "website": "", "telegram": "", "twitter_rename_count": 0}
    row.update(kw)
    return row


def trader(addr, entry_mcap=10_000, cost=100.0, sold=800.0, **kw):
    t = {"address": addr, "addr_type": 0, "tags": [], "maker_token_tags": [], "is_suspicious": False,
         "avg_cost": entry_mcap / SUPPLY, "history_bought_cost": cost, "history_sold_income": sold,
         "realized_profit": sold - cost, "usd_value": 0, "buy_amount_cur": 1e7, "amount_cur": 0,
         "history_transfer_in_amount": 0, "history_transfer_out_amount": 0, "buy_tx_count_cur": 2,
         "sell_tx_count_cur": 3, "start_holding_at": int(NOW.timestamp()) - 4 * 3600,
         "native_transfer": {"from_address": "FUND_" + addr, "name": None}}
    t.update(kw)
    return t


class FakeGmgn:
    calls = 0

    def __init__(self, rows=(), traders=(), candles=None, stats=None, activity=None):
        self.rows, self.tr, self.candles = list(rows), list(traders), candles
        self.stats, self.activity = stats or {}, activity or {}

    def trenches(self, chain):
        return {"completed": self.rows if chain == "sol" else [], "near_completion": [], "new_creation": []}

    def rank(self, chain, interval, limit):
        return []

    def kline(self, chain, token, res):
        return self.candles or []

    def top_traders(self, chain, token, limit, order_by=None):
        return self.tr

    def wallet_stats(self, chain, wallet, period):
        return self.stats.get(wallet, {})

    def wallet_activity(self, chain, wallet, limit):
        return self.activity.get(wallet, [])

    def token_security(self, chain, token):
        return {}


# ---------------------------------------------------------------------------------------------- unit tests
def test_scorecard_clean_coin_scores_high(cfg):
    card = an.scorecard(coin_row(), "solana", cfg)
    assert card["score"] >= 90 and card["grade"] == "A" and not card["reject"]


def test_scorecard_flags_controlled_chart(cfg):
    card = an.scorecard(coin_row(rat_trader_amount_rate=0.55, bundler_rate=0.2, top_10_holder_rate=0.6), "solana", cfg)
    assert any(r.startswith("insider_traded") for r in card["reject"])
    assert card["score"] < 50 and card["grade"] == "D"
    assert any("bundlers" in f for f in card["flags"])


def test_scorecard_hard_rejects(cfg):
    assert "honeypot" in an.scorecard(coin_row(is_honeypot=1), "bsc", cfg)["reject"]
    assert "can_freeze_wallets" in an.scorecard(coin_row(renounced_freeze_account=0), "solana", cfg)["reject"]
    assert "never_pumped" in an.scorecard(coin_row(liquidity=140_000), "base", cfg)["reject"]  # Zora-style
    assert "wash_trading" in an.scorecard(coin_row(is_wash_trading=True), "solana", cfg)["reject"]
    ugr = coin_row(market_cap=945_000_000, history_highest_market_cap=951_000_000, liquidity=1_970_000)
    assert "thin_liquidity" in an.scorecard(ugr, "solana", cfg)["reject"]


def test_launchpads(cfg):
    assert an.launchpad_ok(coin_row(), "solana", cfg)
    assert an.launchpad_ok({"launchpad_platform": "flap_stocks"}, "bsc", cfg)
    assert an.launchpad_ok({"launchpad_platform": "zora_creator"}, "base", cfg)
    assert an.launchpad_ok({"launchpad_platform": "pons_v2"}, "robinhood", cfg)
    assert not an.launchpad_ok({"launchpad_platform": "pool_uniswap"}, "base", cfg)
    assert not an.launchpad_ok({"launchpad_platform": ""}, "solana", cfg)


def test_qualify_rules(cfg):
    coin = an.coin_record(coin_row(), "solana", NOW)
    hit, why = an.qualify(trader("A", entry_mcap=12_000, cost=100, sold=1500), coin, cfg)
    assert why == "ok" and hit["multiple"] == 15.0 and hit["tier"] == "10x+" and hit["avg_entry_mcap"] == 12_000
    assert an.qualify(trader("B", entry_mcap=45_000), coin, cfg)[1] == "late_entry"
    assert an.qualify(trader("C", sold=300), coin, cfg)[1] == "below_multiple"
    assert an.qualify(trader("D", maker_token_tags=["bundler"]), coin, cfg)[1] == "flagged_bundler"
    assert an.qualify(trader("E", tags=["sandwich_bot"]), coin, cfg)[1] == "bot"
    assert an.qualify(trader("F", history_transfer_in_amount=5e6), coin, cfg)[1] == "received_tokens"
    assert an.qualify(trader("G", history_transfer_out_amount=5e6), coin, cfg)[1] == "transferred_out"
    assert an.qualify(trader("H", cost=5, sold=100), coin, cfg)[1] == "dust"
    assert an.qualify(trader("I", addr_type=2), coin, cfg)[1] == "not_a_wallet"
    # realised mode: unsold tokens at today's price don't count
    assert an.qualify(trader("J", sold=100, usd_value=5000), coin, cfg)[1] == "below_multiple"


def test_integrity_bundles_and_farms(cfg):
    t0 = int(NOW.timestamp())
    hits = [{"first_buy_time": t0 + i, "funder": f"F{i}"} for i in range(5)]
    assert "bundled_launch" in an.integrity(hits, cfg)
    spread = [{"first_buy_time": t0 + i * 600, "funder": "SAME" if i < 3 else f"F{i}"} for i in range(5)]
    assert an.integrity(spread, cfg) == ["shared_funder_3_wallets"]
    exchange = [{"first_buy_time": t0 + i * 600, "funder": "BINANCE", "funder_name": "Binance"} for i in range(5)]
    assert an.integrity(exchange, cfg) == []


def test_candles_peak_rules(cfg):
    created = NOW.timestamp() - 3 * 3600
    t = int(created * 1000)
    candle = lambda i, o, c, h: {"time": t + i * 900_000, "open": o / SUPPLY, "close": c / SUPPLY, "high": h / SUPPLY}
    real = [candle(0, 5e3, 20e3, 25e3), candle(1, 20e3, 120e3, 140e3), candle(2, 120e3, 60e3, 125e3)]
    assert an.check_candles(real, SUPPLY, created, cfg) == (120_000, [])
    spike = [candle(0, 5e3, 20e3, 25e3), candle(1, 20e3, 40e3, 150e3), candle(2, 40e3, 30e3, 45e3)]
    peak, why = an.check_candles(spike, SUPPLY, created, cfg)
    assert why and why[0].startswith("spike_peak_only")
    late = [candle(0, 80e3, 120e3, 130e3)]
    assert "launched_above_entry_cap" in an.check_candles(late, SUPPLY, created, cfg)[1]
    # candles that don't reach back to the launch can't judge the peak
    assert an.check_candles([candle(20, 5e3, 20e3, 25e3)], SUPPLY, created, cfg) == (None, [])


def test_profile_from_stats():
    stats = {"realized_profit": "1234.5", "buy": 120, "sell": 90,
             "pnl_stat": {"token_num": 40, "winrate": 0.45, "pnl_lt_nd5_num": 10, "pnl_nd5_0x_num": 12,
                          "pnl_0x_2x_num": 10, "pnl_2x_5x_num": 5, "pnl_gt_5x_num": 3}}
    p = an.profile_from_stats(stats, NOW)
    assert p["win_rate"] == 0.45 and p["coins_traded"] == 40 and p["wins"] == 18 and p["big_wins"] == 3
    assert not p["bot"]
    assert an.profile_from_stats({"buy": 5000, "sell": 4000, "pnl_stat": {"token_num": 2000}}, NOW)["bot"]


# ---------------------------------------------------------------------------------------------- full cycle
def test_cycle_tracks_wallets_and_alerts(cfg, data):
    for k in ("bsc", "base", "robinhood"):
        cfg["gmgn"]["chains"].remove(k)
    created = NOW.timestamp() - 5 * 3600
    candles = [{"time": int(created * 1000) + i * 900_000, "open": p / SUPPLY, "close": p / SUPPLY, "high": p / SUPPLY}
               for i, p in enumerate([5e3, 30e3, 150e3, 400e3, 200e3])]
    traders = [trader("WIN1", cost=100, sold=1200), trader("WIN2", entry_mcap=20_000, cost=200, sold=1100),
               trader("LATE", entry_mcap=80_000), trader("BUNDLE", maker_token_tags=["bundler"])]
    stats = {"WIN1": {"buy": 50, "sell": 40, "pnl_stat": {"token_num": 30, "winrate": 0.5}},
             "WIN2": {"buy": 80, "sell": 70, "pnl_stat": {"token_num": 45, "winrate": 0.4}}}
    gm = FakeGmgn([coin_row(), coin_row("RUGpump", rat_trader_amount_rate=0.6)], traders, candles, stats)
    summary = an.Analyzer(cfg, gm, NOW, dry_run=True).run_cycle(True)
    assert summary["solana"]["wallets_found"] == 2 and summary["solana"]["safety_rejected"] == 1

    tokens = read_json(data / "solana" / "tokens.json", {})
    assert tokens["MINT1pump"]["verdict"] == "analyzed" and tokens["MINT1pump"]["confirmed_peak_mcap"] == 400_000
    assert tokens["RUGpump"]["verdict"] == "rejected"
    wallets = read_json(data / "solana" / "wallets.json", {})
    assert set(wallets) == {"WIN1", "WIN2"} and wallets["WIN1"]["hits"][0]["multiple"] == 12.0
    assert read_json(data / "solana" / "wallet_profiles.json", {})["WIN1"]["win_rate"] == 0.5
    assert read_json(data / "solana" / "pulse.json", {})["2026-12-28"]["runners"]

    # next cycle: first look at the wallets' activity sets a baseline (no alerts for old trades)...
    buy = lambda w, ts: {"event_type": "buy", "timestamp": ts, "cost_usd": "450", "price_usd": "0.00004",
                         "token": {"address": "NEWpump", "symbol": "NEW", "total_supply": str(SUPPLY)}}
    gm.activity = {"WIN1": [buy("WIN1", NOW.timestamp() - 60)], "WIN2": [buy("WIN2", NOW.timestamp() - 30)]}
    later = NOW + timedelta(minutes=5)
    a = an.Analyzer(cfg, gm, later, dry_run=True)
    assert a.run_cycle(False)["alerts"] == 0
    # ...then both tracked wallets buy the same new coin: one cluster alert
    gm.activity = {w: [buy(w, later.timestamp() + 100)] for w in ("WIN1", "WIN2")}
    a = an.Analyzer(cfg, gm, later + timedelta(minutes=5), dry_run=True)
    assert a.run_cycle(False)["alerts"] == 2
    assert len(a.messages) == 1 and "2 tracked wallets" in a.messages[0] and "$40K mcap" in a.messages[0]
    alerts = read_json(data / "alerts.json", [])
    assert {x["wallet"] for x in alerts} == {"WIN1", "WIN2"} and all(x["cluster"] == 2 for x in alerts)
    # the same buys are never alerted twice
    a = an.Analyzer(cfg, gm, later + timedelta(minutes=10), dry_run=True)
    assert a.run_cycle(False)["alerts"] == 0


def test_rechecks_add_late_sellers(cfg, data):
    cfg["gmgn"]["chains"] = ["solana"]
    gm = FakeGmgn([coin_row()], [trader("EARLY", cost=100, sold=900)])
    an.Analyzer(cfg, gm, NOW, dry_run=True).run_cycle(True)
    gm.tr.append(trader("LATER", cost=100, sold=700))  # sold after the first look
    an.Analyzer(cfg, gm, NOW + timedelta(hours=1), dry_run=True).run_cycle(True)
    assert set(read_json(data / "solana" / "wallets.json", {})) == {"EARLY"}  # recheck not due yet
    an.Analyzer(cfg, gm, NOW + timedelta(hours=7), dry_run=True).run_cycle(True)
    assert set(read_json(data / "solana" / "wallets.json", {})) == {"EARLY", "LATER"}


def test_pulse_summary_mood():
    pulse = {f"2026-12-{d:02d}": {"samples": 5, "runners": {str(i): {"peak": 1e5} for i in range(10)}}
             for d in range(20, 27)}
    pulse["2026-12-27"] = {"samples": 5, "graduated": ["x"] * 30, "launchpads": {"Pump.fun": 20}, "words": {"dog": 4},
                           "hold_sum": 3.0, "hold_n": 6, "runners": {str(i): {"peak": 1e5 + i} for i in range(16)}}
    s = an.pulse_summary(pulse, "2026-12-27")
    assert s["mood"] == "Hot" and s["runners_100k"] == 16 and s["hold_rate"] == 0.5 and s["narratives"] == ["dog"]


def test_bots_are_dropped_and_never_alerted(cfg, data):
    """A sandwich bot (like 0x79c9...1425 on BSC: 56K swaps, 2,000 coins in 30 days) can land a lucky 34x."""
    cfg["gmgn"]["chains"] = ["solana"]
    stats = {"BOT": {"buy": 28130, "sell": 28101, "common": {"tags": ["sandwich_bot"]},
                     "pnl_stat": {"token_num": 2000, "winrate": 0.38}},
             "HUMAN": {"buy": 60, "sell": 50, "pnl_stat": {"token_num": 40, "winrate": 0.45}}}
    gm = FakeGmgn([coin_row()], [trader("BOT", cost=100, sold=3400), trader("HUMAN", cost=100, sold=900)], stats=stats)
    a = an.Analyzer(cfg, gm, NOW, dry_run=True)
    a.run_cycle(True)
    assert set(read_json(data / "solana" / "wallets.json", {})) == {"HUMAN"}
    tok = read_json(data / "solana" / "tokens.json", {})["MINT1pump"]
    assert [h["wallet"] for h in tok["wallets"]] == ["HUMAN"] and tok["wallets_removed"] == 1
    assert read_json(data / "solana" / "removed_wallets.json", {})["BOT"]["reasons"][0] == "bot"
    assert read_json(data / "solana" / "wallet_profiles.json", {})["BOT"]["bot_tagged"]
    assert a.watched("solana") == ["HUMAN"]
    # a recheck doesn't bring the bot back
    an.Analyzer(cfg, gm, NOW + timedelta(hours=7), dry_run=True).run_cycle(True)
    assert set(read_json(data / "solana" / "wallets.json", {})) == {"HUMAN"}


def test_unprofiled_wallets_are_not_watched(cfg, data):
    write_json(data / "solana" / "wallets.json", {"NEW": {"hits": [{"multiple": 9, "found_at": NOW.isoformat()}]}})
    assert an.Analyzer(cfg, FakeGmgn(), NOW).watched("solana") == []


def prof(**kw):
    p = {"source": "gmgn", "swaps": 300, "coins_traded": 80, "win_rate": 0.35, "realised_pnl_usd": 900, "bot": False}
    p.update(kw)
    return p


def test_quality_rules(cfg):
    hit = {"mint": "M1", "usd_in": 120, "first_buy_time": NOW.timestamp() - 40 * 86400}
    two = [hit, {**hit, "mint": "M2"}]
    why = lambda hits, p, tokens={}: an.quality_reasons(hits, p, tokens, cfg, NOW)
    assert why([hit], prof()) == []
    assert why([hit], prof(swaps=0, coins_traded=0)) == ["inactive_30d"]
    # GMGN stats can lag: a wallet that won with us this month isn't called inactive
    assert why([{**hit, "first_buy_time": NOW.timestamp() - 86400}], prof(swaps=0)) == []
    assert why([hit], prof(swaps=4000, coins_traded=900, win_rate=0.3)) == ["near_bot"]
    assert why([hit], prof(swaps=4000, coins_traded=900, win_rate=0.48, realised_pnl_usd=11000)) == []  # profitable
    assert why([hit], prof(coins_traded=155, win_rate=0.11, realised_pnl_usd=-1896)) == ["losing_sprayer"]
    assert why([{**hit, "usd_in": 18}], prof()) == ["lottery_ticket"]
    assert why([hit], prof(win_rate=0.28, realised_pnl_usd=-50), {"M1": {"reject": ["insider_traded_55%"]}}) == ["rug_only"]
    assert why([hit], prof(realised_pnl_usd=200), {"M1": {"reject": ["bundled"]}}) == []  # 35% WR and in profit
    assert why([hit], prof(realised_pnl_usd=-8490)) == ["big_30d_loser"]
    # repeat winners are only removed for inactivity or bot-like trading
    assert why(two, prof(coins_traded=155, win_rate=0.11, realised_pnl_usd=-9000)) == []
    assert why(two, prof(swaps=4000, win_rate=0.2)) == ["near_bot"]


def test_removed_wallet_comes_back_on_a_new_win(cfg, data):
    cfg["gmgn"]["chains"] = ["solana"]
    stats = {"LUCKY": {"buy": 300, "sell": 250, "realized_profit": -2000, "pnl_stat": {"token_num": 150, "winrate": 0.1}}}
    gm = FakeGmgn([coin_row()], [trader("LUCKY", cost=100, sold=900)], stats=stats)
    an.Analyzer(cfg, gm, NOW, dry_run=True).run_cycle(True)
    assert read_json(data / "solana" / "wallets.json", {}) == {}
    assert read_json(data / "solana" / "removed_wallets.json", {})["LUCKY"]["reasons"] == ["losing_sprayer"]
    # the 6h recheck of the same coin doesn't bring it back...
    an.Analyzer(cfg, gm, NOW + timedelta(hours=7), dry_run=True).run_cycle(True)
    assert read_json(data / "solana" / "wallets.json", {}) == {}
    # ...but a win on a new coin does, with the old hit: a repeat winner is exempt from the sprayer rule
    gm.rows = [coin_row("MINT2pump", symbol="TWO")]
    an.Analyzer(cfg, gm, NOW + timedelta(hours=8), dry_run=True).run_cycle(True)
    back = read_json(data / "solana" / "wallets.json", {})["LUCKY"]["hits"]
    assert {h["mint"] for h in back} == {"MINT1pump", "MINT2pump"}
    assert "LUCKY" not in read_json(data / "solana" / "removed_wallets.json", {})
