"""Tests for the early radar and alert outcome tracking (no network)."""
from datetime import datetime, timedelta, timezone

import pytest

import agent.analyzer as an
import agent.radar as rd
from agent.common import load_config, read_json, write_json

NOW = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
T = NOW.timestamp()


@pytest.fixture
def cfg():
    return load_config()


def young(mcap=20_000, holders=120, smart=4, buys=300, sells=150, age_min=25, **kw):
    row = {"address": "EARLYpump", "symbol": "EARLY", "launchpad_platform": "Pump.fun", "market_cap": mcap,
           "history_highest_market_cap": mcap, "liquidity": 6_000, "holder_count": holders, "smart_degen_count": smart,
           "renowned_count": 1, "buys": buys, "sells": sells, "open_timestamp": T - age_min * 60, "rug_ratio": 0,
           "top_10_holder_rate": 0.15, "dev_team_hold_rate": 0, "bundler_rate": 0.05, "rat_trader_amount_rate": 0,
           "top70_sniper_hold_rate": 0.02, "is_wash_trading": False, "renounced_mint": 1, "renounced_freeze_account": 1,
           "twitter_username": "early", "website": "", "telegram": ""}
    row.update(kw)
    return row


def hist_of(*rows, step=120):
    return [rd.snapshot(r, T - (len(rows) - 1 - i) * step) for i, r in enumerate(rows)]


def test_momentum():
    h = hist_of(young(holders=100, smart=2), young(holders=120, smart=3), young(holders=140, smart=5))
    m = rd.momentum(h, 600)
    assert m["holders_pct"] == pytest.approx(0.4) and m["smart_added"] == 3 and m["minutes"] == 4


def test_fires_on_building_momentum(cfg):
    h = hist_of(young(holders=90, smart=2), young(holders=120, smart=4))
    fire, d = rd.early_signal(young(holders=120, smart=4), h, "solana", cfg, T, 0)
    assert fire and d["card"]["score"] >= 80


@pytest.mark.parametrize("change, why", [
    (dict(mcap=90_000), "already ran: past the early window"),
    (dict(age_min=200), "too old"),
    (dict(rat_trader_amount_rate=0.5), "insiders: hard fail"),
    (dict(smart=1), "no smart money"),
    (dict(buys=100, sells=120), "sellers winning"),
    (dict(holders=20), "too few holders"),
    (dict(launchpad_platform="pool_uniswap"), "not a tracked launchpad"),
])
def test_does_not_fire(cfg, change, why):
    row = young(**change)
    h = hist_of(young(**{**change, "holders": max(10, change.get("holders", 120) - 40), "smart": change.get("smart", 4) - 1}), row)
    assert not rd.early_signal(row, h, "solana", cfg, T, 0)[0], why


def test_needs_momentum_or_tracked_buyer(cfg):
    flat = hist_of(young(), young())  # nothing changed between polls
    assert not rd.early_signal(young(), flat, "solana", cfg, T, 0)[0]
    assert not rd.early_signal(young(), flat[-1:], "solana", cfg, T, 0)[0]  # first sighting: no momentum yet
    assert rd.early_signal(young(), flat, "solana", cfg, T, tracked_buyers=1)[0]
    # a tracked wallet buying also stands in for GMGN smart-money count
    assert rd.early_signal(young(smart=0), flat, "solana", cfg, T, tracked_buyers=1)[0]


def test_outcomes_and_hit_rate():
    alerts = [{"type": "early", "chain": "bsc", "token": "A", "mcap": 20_000, "ath_at_alert": 22_000, "peak_after": 20_000,
               "at": NOW.isoformat()},
              {"type": "scorecard", "chain": "bsc", "token": "B", "mcap": 50_000, "at": NOW.isoformat()},  # older format
              {"type": "buy", "chain": "bsc", "token": "A", "at": NOW.isoformat()}]
    later = NOW + timedelta(minutes=30)
    an.update_outcomes(alerts, "bsc", {"A": {"market_cap": 60_000, "history_highest_market_cap": 130_000},
                                       "B": {"market_cap": 40_000, "history_highest_market_cap": 900_000}}, later)
    assert alerts[0]["peak_after"] == 130_000 and alerts[0]["mcap_now"] == 60_000  # new ATH after the alert counts
    assert alerts[1]["peak_after"] == 50_000  # unknown ATH at alert time: an old ATH can't be credited
    assert "peak_after" not in alerts[2]
    perf = an.alert_performance(alerts, (NOW - timedelta(days=1)).isoformat())
    assert perf["early"] == {"n": 1, "2x": 1, "5x": 1, "10x": 0, "median": 6.5}
    assert perf["scorecard"]["2x"] == 0


class FakeGmgn:
    calls = 0

    def __init__(self):
        self.polls = [young(holders=90, smart=2), young(holders=125, smart=4), young(holders=160, smart=6)]

    def trenches(self, chain):
        return {"near_completion": [self.polls.pop(0)] if chain == "sol" and self.polls else []}


def test_radar_poll_sends_once(cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(rd, "STATE", tmp_path / "radar.json")
    monkeypatch.setattr(rd, "ALERTS", tmp_path / "alerts.json")
    times = iter([T - 120, T, T + 60])
    monkeypatch.setattr(rd, "utcnow", lambda: datetime.fromtimestamp(next(times), timezone.utc))
    radar = rd.Radar(cfg, FakeGmgn(), dry_run=True)
    assert radar.poll() == 0          # first sighting
    assert radar.poll() == 1          # holders +39%, smart +2: fire
    assert radar.poll() == 0          # never twice for the same coin
    a = read_json(tmp_path / "alerts.json", [])
    assert [x["type"] for x in a] == ["early"] and a[0]["mcap"] == 20_000 and a[0]["peak_after"] == 20_000


def test_trench_rows_are_normalized():
    from agent.gmgn import normalize_trench_row
    r = normalize_trench_row({"open_timestamp": 0, "created_timestamp": 1700, "buys_24h": 9, "sells_24h": 4,
                              "bundler_trader_amount_rate": 0.2, "twitter_handle": "x"})
    assert (r["creation_timestamp"], r["buys"], r["sells"], r["bundler_rate"], r["twitter_username"]) == (1700, 9, 4, 0.2, "x")
