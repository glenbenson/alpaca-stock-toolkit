# Alpaca stock toolkit

Scanners, research tools and a web dashboard for an Alpaca **paper** trading account.

## Stock Hub (main app)

`stock_hub.py` serves `hub.html` on port 8770 (plus `/options` and `/news`). Tabs: Account, Breakout Scanner (run, results, performance, history), Insider Trades, Stock Check, Ticker Lookup (chart with trend lines, crossover arrows, RSI, price lines, slider and an arrow back-test), IPOs, Watchlists and a JSON viewer.

```
python stock_hub.py              # opens the browser
python stock_hub.py --no-browser --host 0.0.0.0   # LAN access, as run by PM2
pm2 start ecosystem.config.js    # run it in the background (see pm2_info.txt)
```

## Scripts

| Script | What it does |
|---|---|
| `breakout_scan.py` | Breakout scanner with setup signals (pocket pivots, stacked averages, VCP, ADR); saves to `breakouts/` |
| `scan_tracker.py`, `perf_api.py` | How past scan picks performed |
| `insider_scan.py`, `insider_lookup.py` | SEC Form 4 insider buys and sells |
| `newsscanner.py` | Alpaca news with bullish / bearish scoring; saves to `news/` |
| `options_chain.py` | Option chains with prices and greeks; saves to `options/` |
| `ipolist.py` | IPO calendar and how recent IPOs have done |
| `ma_check.py`, `rsi_check.py`, `volatility_screen.py` | Moving average, RSI and volatility checks |
| `account_overview.py` | Account, positions and orders |
| `tos_link.py` | Opens a ticker in thinkorswim |
| `crypto/` | Crypto list and a paper-only test order script |

## Setup

Python 3.13 with `requests`. API keys come from environment variables, never from files:

```
setx APCA_API_KEY_ID "..."
setx APCA_API_SECRET_KEY "..."
setx SEC_USER_AGENT "Your Name your@email.com"
```

Generated data (JSON scan results, caches, backups) is left out of the repo by `.gitignore`.
