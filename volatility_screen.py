"""Find US stocks that have been CONSISTENTLY volatile over the past year.

Uses your Alpaca market data. Steps:
  1. List active, tradable US stocks on the main exchanges (ETFs/ETNs and
     leveraged products are skipped unless --include-etfs).
  2. Pre-filter by yesterday's price and dollar volume (one snapshot call per batch).
  3. Pull ~1 year of daily bars for the survivors.
  4. Split the year into 12 blocks of ~21 trading days and compute each block's
     annualized volatility. A stock that was wild in ONE month but calm the rest
     ranks low; one that was volatile month after month ranks high.

Ranking score = the 25th-percentile monthly volatility, i.e. a level the stock
reached or beat in at least 9 of the 12 months.

Usage:
    python volatility_screen.py                     # top 50, $5-$100, $20M+/day
    python volatility_screen.py -o volatile50       # save to volatile50.json
    python volatility_screen.py --top 100 --min-price 10 --min-dollar-volume 50000000

Needs APCA_API_KEY_ID and APCA_API_SECRET_KEY. Read-only: never places orders.
Output: one valid JSON array, one stock per line. Progress goes to stderr.
"""
import argparse
import json
import math
import os
import re
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

TRADING = "https://paper-api.alpaca.markets/v2"
DATA = "https://data.alpaca.markets/v2/stocks"
EXCHANGES = {"NYSE", "NASDAQ", "AMEX", "ARCA", "BATS"}
FUND_WORDS = re.compile(r"\b(ETF|ETN|ETP|FUND|2X|3X|-1X|ULTRA|ULTRAPRO|BULL|BEAR|"
                        r"LEVERAGED|INVERSE|DAILY|PROSHARES|DIREXION|ISHARES|SPDR)\b", re.I)
PAUSE = 0.35          # ~170 requests/minute, under the free plan's 200/min
BLOCK = 21            # trading days per "month" block
TRADING_DAYS = 252


def log(*a):
    print(*a, file=sys.stderr, flush=True)


class Alpaca:
    def __init__(self):
        key = os.environ.get("APCA_API_KEY_ID")
        secret = os.environ.get("APCA_API_SECRET_KEY")
        if not key or not secret:
            sys.exit("Set APCA_API_KEY_ID and APCA_API_SECRET_KEY first.")
        self.s = requests.Session()
        self.s.headers.update({"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret})
        self.feed = "sip"   # full-market history; free plan allows it except the last 15 min

    def get(self, url, params=None):
        for attempt in range(5):
            time.sleep(PAUSE)
            try:
                r = self.s.get(url, params=params, timeout=30)
            except requests.RequestException as e:
                log(f"  network error ({e}); retrying")
                time.sleep(2 ** attempt)
                continue
            if r.status_code == 200:
                return r.json()
            if r.status_code == 429:
                log("  rate limited; waiting")
                time.sleep(10)
                continue
            if r.status_code == 403 and params and params.get("feed") == "sip":
                # Only happens if full-market history is refused too (it shouldn't be on the
                # free plan for data older than 15 minutes).
                log("  Full-market (SIP) history refused; using IEX for the rest of this run "
                    "(volumes will be much smaller)")
                self.feed = "iex"
                params["feed"] = "iex"
                continue
            sys.exit(f"Error {r.status_code} from {url}: {r.text[:300]}")
        sys.exit(f"Gave up on {url}")


def chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def universe(api, include_etfs):
    assets = api.get(f"{TRADING}/assets", {"status": "active", "asset_class": "us_equity"})
    out = []
    for a in assets:
        if not a.get("tradable") or a.get("exchange") not in EXCHANGES:
            continue
        sym = a["symbol"]
        if not re.fullmatch(r"[A-Z]{1,5}", sym):      # skips warrants, units, preferreds
            continue
        if not include_etfs and FUND_WORDS.search(a.get("name") or ""):
            continue
        out.append({"symbol": sym, "name": a.get("name"), "exchange": a.get("exchange")})
    return out


def prefilter(api, assets, min_price, max_price, min_dv):
    """Keep symbols whose previous day's close and dollar volume pass loose limits.

    Snapshots are the very latest data, which the free plan only serves from the IEX
    exchange (~2-3% of US volume). So this step uses IEX for a rough price check and a
    very loose volume check; the real dollar-volume filter runs later on full-market
    (SIP) daily bars, which the free plan does allow."""
    names = {a["symbol"]: a for a in assets}
    keep = []
    for batch in chunks(list(names), 200):
        snap = api.get(f"{DATA}/snapshots", {"symbols": ",".join(batch), "feed": "iex"})
        for sym, s in (snap or {}).items():
            bar = (s or {}).get("prevDailyBar") or (s or {}).get("dailyBar")
            if not bar:
                continue
            close, vol = bar.get("c") or 0, bar.get("v") or 0
            # loose: 20% price slack; IEX volume is a small slice of the market, so only
            # drop names with almost no trading (the exact filter uses SIP bars later)
            if min_price * 0.8 <= close <= max_price * 1.2 and close * vol >= min_dv / 400:
                keep.append(names[sym])
    return keep


def daily_bars(api, symbols, start, end):
    bars = {}
    for batch in chunks(symbols, 50):
        params = {"symbols": ",".join(batch), "timeframe": "1Day", "start": start,
                  "end": end, "limit": 10000, "adjustment": "all", "feed": api.feed}
        while True:
            data = api.get(f"{DATA}/bars", params)
            for sym, rows in (data.get("bars") or {}).items():
                bars.setdefault(sym, []).extend(rows)
            tok = data.get("next_page_token")
            if not tok:
                break
            params["page_token"] = tok
    return bars


def drop_unfinished_bar(rows):
    """Remove today's daily bar if the session hasn't finished. A daily bar's timestamp is
    midnight Eastern of its day, so the 4:00 pm close is 16 hours later; we wait until 16:15."""
    if not rows:
        return rows
    t = datetime.strptime(rows[-1]["t"][:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    if datetime.now(timezone.utc) < t + timedelta(hours=16, minutes=15):
        return rows[:-1]
    return rows


def annualized_vol(closes):
    rets = [math.log(b / a) for a, b in zip(closes, closes[1:]) if a > 0 and b > 0]
    return statistics.stdev(rets) * math.sqrt(TRADING_DAYS) if len(rets) > 2 else None


def beta(stock_closes, spy_closes):
    n = min(len(stock_closes), len(spy_closes))
    s = [math.log(b / a) for a, b in zip(stock_closes[-n:], stock_closes[-n + 1:])]
    m = [math.log(b / a) for a, b in zip(spy_closes[-n:], spy_closes[-n + 1:])]
    if len(s) < 30:
        return None
    ms, mm = statistics.mean(s), statistics.mean(m)
    cov = sum((x - ms) * (y - mm) for x, y in zip(s, m)) / (len(s) - 1)
    var = statistics.variance(m)
    return cov / var if var else None


def analyze(sym, rows, spy_by_date):
    rows = sorted(rows, key=lambda r: r["t"])
    if len(rows) < BLOCK * 12 - 10:
        return None                                   # needs about a full year of history
    rows = rows[-BLOCK * 12:]
    closes = [r["c"] for r in rows]
    blocks = [closes[i:i + BLOCK + 1] for i in range(0, len(closes) - 1, BLOCK)]
    monthly = [v for v in (annualized_vol(b) for b in blocks) if v is not None]
    if len(monthly) < 10:
        return None
    monthly_sorted = sorted(monthly)
    p25 = monthly_sorted[len(monthly_sorted) // 4]
    med = statistics.median(monthly)

    trs = []                                          # 14-day average true range
    for prev, cur in zip(rows[-15:], rows[-14:]):
        trs.append(max(cur["h"] - cur["l"], abs(cur["h"] - prev["c"]), abs(cur["l"] - prev["c"])))
    last = rows[-1]
    dollar_vol = statistics.mean(r["c"] * r["v"] for r in rows[-20:])

    spy_aligned = [spy_by_date.get(r["t"][:10]) for r in rows]
    pairs = [(c, s) for c, s in zip(closes, spy_aligned) if s]
    b = beta([p[0] for p in pairs], [p[1] for p in pairs]) if pairs else None

    return {
        "symbol": sym,
        "price": round(last["c"], 2),
        "consistency_vol_pct": round(p25 * 100, 1),     # beaten in >= 9 of 12 months
        "median_monthly_vol_pct": round(med * 100, 1),
        "min_monthly_vol_pct": round(monthly_sorted[0] * 100, 1),
        "max_monthly_vol_pct": round(monthly_sorted[-1] * 100, 1),
        "year_vol_pct": round(annualized_vol(closes) * 100, 1),
        "atr14_pct": round(statistics.mean(trs) / last["c"] * 100, 2),
        "beta_vs_spy": round(b, 2) if b is not None else None,
        "avg_dollar_volume_20d": round(dollar_vol),
        "year_change_pct": round((closes[-1] / closes[0] - 1) * 100, 1),
        "last_date": last["t"][:10],
    }


def parse_args():
    ap = argparse.ArgumentParser(description="Rank US stocks by consistent volatility (read-only).")
    ap.add_argument("--top", type=int, default=50, help="how many to return (default 50)")
    ap.add_argument("--min-price", type=float, default=5, help="minimum price (default 5)")
    ap.add_argument("--max-price", type=float, default=100, help="maximum price (default 100)")
    ap.add_argument("--min-dollar-volume", type=float, default=20_000_000,
                    help="minimum average daily dollar volume (default 20,000,000)")
    ap.add_argument("--include-etfs", action="store_true", help="keep ETFs and leveraged products")
    ap.add_argument("-o", "--output", help="output file name; .json is added if missing")
    return ap.parse_args()


def main():
    a = parse_args()
    api = Alpaca()
    end_dt = datetime.now(timezone.utc) - timedelta(minutes=20)   # newest data the free plan allows (SIP: not the last 15 min)
    start = (end_dt - timedelta(days=400)).strftime("%Y-%m-%d")
    end = end_dt.strftime("%Y-%m-%dT%H:%M:%SZ")                   # exact time, so today's completed bar is included

    log("Loading tradable US stocks...")
    assets = universe(api, a.include_etfs)
    log(f"  {len(assets)} stocks on major exchanges")
    survivors = prefilter(api, assets, a.min_price, a.max_price, a.min_dollar_volume)
    log(f"  {len(survivors)} pass the price/volume pre-filter")
    if not survivors:
        sys.exit("Nothing passed the pre-filter; try lowering --min-dollar-volume.")

    log("Downloading ~1 year of daily bars (a few minutes)...")
    bars = daily_bars(api, [s["symbol"] for s in survivors] + ["SPY"], start, end)
    spy_by_date = {r["t"][:10]: r["c"] for r in drop_unfinished_bar(sorted(bars.get("SPY", []), key=lambda x: x["t"]))}

    names = {s["symbol"]: s for s in survivors}
    results = []
    for sym, rows in bars.items():
        if sym == "SPY":
            continue
        r = analyze(sym, drop_unfinished_bar(sorted(rows, key=lambda x: x["t"])), spy_by_date)
        if not r:
            continue
        if not (a.min_price <= r["price"] <= a.max_price):
            continue
        if r["avg_dollar_volume_20d"] < a.min_dollar_volume:
            continue
        r["name"] = names[sym]["name"]
        r["exchange"] = names[sym]["exchange"]
        results.append(r)

    results.sort(key=lambda r: r["consistency_vol_pct"], reverse=True)
    top = results[:a.top]
    for i, r in enumerate(top, 1):
        r["rank"] = i
    text = "[\n" + ",\n".join(json.dumps(r) for r in top) + "\n]\n"
    if a.output:
        fn = a.output if a.output.lower().endswith(".json") else a.output + ".json"
        with open(fn, "w", encoding="utf-8") as f:
            f.write(text)
        log(f"Wrote {len(top)} stocks to {os.path.abspath(fn)}")
    else:
        sys.stdout.write(text)
    log(f"Done: {len(results)} stocks qualified; data feed: {api.feed.upper()}")


if __name__ == "__main__":
    main()
