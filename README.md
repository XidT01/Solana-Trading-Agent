# Memecoin Analyzer

A 24/7 memecoin analyzer for **Solana, BSC, Base and Robinhood Chain**, built on the [GMGN API](https://github.com/GMGNAI/gmgn-skills).
It scores new coins, tracks the wallets that got in early on runners, sends live Telegram alerts when those
wallets buy, and publishes a dashboard and a daily report.

## What it does

All four chains run in one GitHub Actions job (`Analyzer`), around the clock with no end date:

| Every | What |
|---|---|
| 5 min | **Live buy alerts.** Polls the activity of the best tracked wallets (25 per chain). When one buys a small-cap coin, Telegram gets an alert with the wallet's track record and the coin's score. When 2+ tracked wallets buy the same coin within an hour, it is sent as a 🚨 **cluster** alert. |
| 15 min | **Discovery and scorecards.** Reads GMGN's trenches (new, about to graduate, graduated) and trending lists. Every coin that passes $40K gets a **score from 0 to 100**. Brand-new coins that score 80+ with 5+ smart-money wallets holding get a ⭐ alert (max 5 a day per chain). |
| 15 min | **Wallet tracker.** Coins that **peaked at $100K+** from an allowed launchpad are checked: GMGN's top traders by realised profit are kept if they entered **below $30K** market cap and **realised 5x+** (10x+ highlighted). Coins are re-checked 6h, 24h and 72h later, so wallets that sell afterwards are added. |
| 15 min | **Win rates.** Each tracked wallet's 30-day win rate, from GMGN wallet stats (refreshed daily). Wallets trading thousands of coins a month are marked as bots and never alerted on. |
| 15 min | **Market pulse.** Coins hitting $100K today versus the 7-day average (🔥 Hot / 🌤 Warm / 🧊 Cold), graduations, whether graduates hold their peak, top launchpads and narratives. |
| 23:50 UTC | **Daily report** on Telegram and the dashboard: pulse, alerts, new wallets, repeat winners. |

Launchpads tracked (GMGN names, `gmgn.launchpads` in `config.yaml`):

| Chain | Launchpads |
|---|---|
| Solana | Pump.fun (incl. Mayhem), Meteora DBC, Raydium LaunchLab, stonk.fun |
| BSC | four.meme, Flap |
| Base | Clanker, Zora, Bankr, o1 |
| Robinhood | Pons, Pools.trade, Long.xyz, o1, Flap, Clanker, Bankr |

## The score and the anti-manipulation rules

The score starts at 100 and loses points for GMGN's risk signals: rug-pull risk, top-10 holders, dev-team holdings,
bundlers, insider ("rat trader") volume, sniper holdings, wash trading, sell tax, mint/freeze authority (Solana),
no socials, and X accounts reused by several coins or used to launch many. Smart-money and KOL holders add a few
points. A coin with any hard fail below is always grade D (40 or less) and its wallets are never tracked:

| Hard fail | Catches | Setting |
|---|---|---|
| Honeypot, sell tax 15%+, mint or freeze authority (Solana) | coins you can't sell | `gmgn.scorecard.reject_sell_tax` |
| Rug-pull risk 50%+ (GMGN) | rugs | `reject_rug_ratio` |
| Insider volume 40%+, bundlers 40%+, dev team holding 30%+ | controlled charts | `reject_insider_rate`, `reject_bundler_rate`, `reject_dev_team_hold` |
| Wash trading | fake volume | (always) |
| Liquidity above 60% of mcap | coins that never pumped (Zora-style launch price) | `safety.max_liquidity_to_mcap` |
| Liquidity under 1% of mcap (at $100K+) | a price nobody can sell into (e.g. "$900M" on $2M) | `min_liquidity_to_mcap` |
| 5+ winners buying within 20 seconds | bundled launches | `integrity.bundle_*` |
| 3+ winners funded by the same (non-exchange) wallet | insider wallet farms | `integrity.shared_funder_min_wallets` |
| Peak only from one candle wick | dust-trade spikes, not real $100K | (15-min candles: a close at $100K, or two highs) |

Wallets are also skipped if GMGN tags them as bundler, sniper, insider, dev or creator for that coin, or as a
sandwich/snipe/wash-trading bot; if they received tokens by transfer (unknown cost basis) or passed tokens on to
other wallets; or if they bought less than $15. Only **sold** profits count toward 5x.

**A high score is not a safe coin.** It is an automated read of risk data, and most new coins still go to zero.

## Setup

1. **GMGN API key.** Apply at [gmgn.ai/ai](https://gmgn.ai/ai); the free plan is enough.
2. **Add repository secrets** under Settings → Secrets and variables → Actions:
   | Secret | Required | Purpose |
   |---|---|---|
   | `GMGN_API_KEY` | yes | all market, coin and wallet data |
   | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | for alerts | live alerts and the daily report |
   | `ANTHROPIC_API_KEY` | optional | AI-written summary in the daily report |
3. **Website:** Settings → Pages → Source: **GitHub Actions**.
4. **Start it:** Actions → "Analyzer" → Run workflow. It then keeps itself running (each run lasts ~5 hours and
   starts the next; a backup schedule restarts it every 2 hours if it ever stops).

To stop it, set `campaign.end_date` in `config.yaml`, or disable the Analyzer workflow in the Actions tab.
On a paid GMGN plan, set `gmgn.plan` (`plus` / `pro`) so requests go out faster.

## Putting it on your personal website

The dashboard is published at `https://<you>.github.io/<repo>/`. You can link to it, point a subdomain at it
(Settings → Pages → Custom domain), or embed it:
```html
<iframe src="https://<you>.github.io/<repo>/" style="width:100%;height:1400px;border:0"></iframe>
```

## Run locally

```bash
pip install -r requirements.txt
python -m pytest tests                                  # offline tests
GMGN_API_KEY=... python -m agent.analyzer --discover --dry-run   # one cycle, alerts printed instead of sent
python -m agent.report --chain bsc && python -m agent.digest --dry-run
```

## Files

| Path | What |
|---|---|
| `config.yaml` | every filter, threshold and schedule (section `gmgn`) |
| `agent/gmgn.py` | GMGN API client with rate-limit pacing |
| `agent/analyzer.py` | the 24/7 cycle: alerts, discovery, scorecards, wallet tracker, win rates, pulse |
| `agent/report.py`, `agent/digest.py` | daily reports and the Telegram digest |
| `site/index.html` | the dashboard (Wallets, Live coins, Alerts, Daily reports, Coins) |
| `data/` | results, written back by GitHub Actions (`data/chains/<chain>/` for EVM chains) |
| `agent/scan.py`, `agent/evm_scan.py`, … | the original on-chain scanners (Helius / public RPCs), no longer scheduled |

## Limits to know

- **GMGN free plan rate limits** (a bucket of 5 units per second; one call costs 2–5 units) cap how much each
  cycle can do. The defaults fit the free plan; raise `alerts.max_wallets_per_chain` or `max_coins_per_cycle` on a paid plan.
- **GitHub Actions timing.** Alerts usually arrive within ~5 minutes of the buy. Between runs (every ~5 hours)
  there is a gap of a minute or two, and GitHub occasionally starts runs late.
- **Old data.** Wallets found from Nov 11 to Dec 10 by the on-chain scanner stay on the dashboard. Their Solana
  PnL was measured in SOL and is shown in USD at that period's median SOL price.
- **Not financial advice.** Past wallet performance doesn't predict future results.
