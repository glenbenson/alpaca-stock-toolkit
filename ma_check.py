"""Check whether stocks are above their 50-day and 200-day moving averages.

Usage:
    python ma_check.py NVDA AAPL MSFT
    python ma_check.py NVDA AAPL -o ma_today          # save to ma_today.json
    python ma_check.py --file watchlist.txt           # one ticker per line
    python ma_check.py NVDA AAPL --only-above         # only those above BOTH

For each ticker it returns the current price, the 50- and 200-day simple moving
averages (SMA), whether the price is above each, how far above/below, the trend
of each average, the latest golden/death cross, 52-week range, volume, and a
plain-English summary.

Needs APCA_API_KEY_ID and APCA_API_SECRET_KEY. Read-only: never places orders.
Output: one valid JSON array, one stock per line. Progress goes to stderr.
"""
import argparse
import json
import os
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

DATA = "https://data.alpaca.markets/v2/stocks"
PAUSE = 0.35            # stays under the free plan's 200 requests/minute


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
        self.feed = "sip"   # full-market daily history (free plan: all but the last 15 min)

    def get(self, path, params):
        for attempt in range(5):
            time.sleep(PAUSE)
            try:
                r = self.s.get(f"{DATA}/{path}", params=params, timeout=30)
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
            if r.status_code == 403 and params.get("feed") == "sip":
                log("  SIP feed not allowed; using IEX")
                self.feed = params["feed"] = "iex"
                continue
            sys.exit(f"Error {r.status_code} from {path}: {r.text[:300]}")
        sys.exit(f"Gave up on {path}")


def chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def fetch_bars(api, symbols):
    end = datetime.now(timezone.utc) - timedelta(minutes=20)
    start = end - timedelta(days=420)            # ~290 trading days: room for 200-day SMA history
    bars = {}
    for batch in chunks(symbols, 50):
        params = {"symbols": ",".join(batch), "timeframe": "1Day",
                  "start": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                  "end": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                  "limit": 10000, "adjustment": "all", "feed": api.feed}
        while True:
            data = api.get("bars", params)
            for sym, rows in (data.get("bars") or {}).items():
                bars.setdefault(sym, []).extend(rows)
            tok = data.get("next_page_token")
            if not tok:
                break
            params["page_token"] = tok
    return {s: sorted(r, key=lambda x: x["t"]) for s, r in bars.items()}


def fetch_latest(api, symbols):
    """Latest trade price (real-time IEX on the free plan)."""
    out = {}
    for batch in chunks(symbols, 200):
        data = api.get("trades/latest", {"symbols": ",".join(batch), "feed": "iex"})
        for sym, t in (data.get("trades") or {}).items():
            out[sym] = (t["p"], t["t"])
    return out


def fmt_time(ts):
    """ISO timestamp (UTC) -> 'mm-dd-yyyy hh:mm' in this computer's local time."""
    try:
        ts = ts.replace("Z", "+00:00")
        if "." in ts:                                  # trim nanoseconds Python can't parse
            head, rest = ts.split(".", 1)
            tz = rest[rest.find("+"):] if "+" in rest else ""
            ts = head + tz
        return datetime.fromisoformat(ts).astimezone().strftime("%m-%d-%Y %H:%M")
    except (ValueError, AttributeError):
        return ts


def fmt_day(d):
    """Trading day 'yyyy-mm-dd' -> 'mm-dd-yyyy 00:00' (daily bars have no time of day)."""
    try:
        return datetime.strptime(d, "%Y-%m-%d").strftime("%m-%d-%Y 00:00")
    except (ValueError, TypeError):
        return d


def sma(values, n, end=None):
    """Simple moving average of the n values ending at index `end` (exclusive)."""
    end = len(values) if end is None else end
    if end < n:
        return None
    return sum(values[end - n:end]) / n


def pct(a, b):
    return round((a / b - 1) * 100, 2) if a and b else None


def last_cross(closes, dates):
    """Most recent golden cross (50 above 200) or death cross (50 below 200)."""
    prev = None
    found = None
    for i in range(200, len(closes) + 1):
        s50, s200 = sma(closes, 50, i), sma(closes, 200, i)
        state = s50 > s200
        if prev is not None and state != prev:
            found = {"type": "golden cross" if state else "death cross", "date": fmt_day(dates[i - 1])}
        prev = state
    return found


def streak_above(closes, n):
    """Consecutive most-recent trading days the close has been above its n-day SMA."""
    count = 0
    for i in range(len(closes), n - 1, -1):
        if closes[i - 1] > sma(closes, n, i):
            count += 1
        else:
            break
    return count


def analyze(sym, rows, latest):
    closes = [r["c"] for r in rows]
    dates = [r["t"][:10] for r in rows]
    if len(closes) < 200:
        return {"symbol": sym, "error": f"only {len(closes)} days of history; need 200"}

    price, price_time = latest if latest else (closes[-1], rows[-1]["t"])
    s50, s200 = sma(closes, 50), sma(closes, 200)
    s50_prev, s200_prev = sma(closes, 50, len(closes) - 10), sma(closes, 200, len(closes) - 10)
    above50, above200 = price > s50, price > s200
    year = rows[-252:]
    hi = max(r["h"] for r in year)
    lo = min(r["l"] for r in year)
    vol50 = statistics.mean(r["v"] for r in rows[-50:])
    vol_last = rows[-1]["v"]
    cross = last_cross(closes, dates)

    if above50 and above200:
        summary = "Above both averages"
    elif above200:
        summary = "Above the 200-day but below the 50-day (pullback within a longer uptrend)"
    elif above50:
        summary = "Above the 50-day but below the 200-day (short-term bounce, longer trend still down)"
    else:
        summary = "Below both averages"
    summary += "; 50-day is " + ("above" if s50 > s200 else "below") + " the 200-day"
    if cross:
        summary += f" (last {cross['type']} on {cross['date']})"

    return {
        "symbol": sym,
        "price": round(price, 2),
        "price_time": fmt_time(price_time),
        "above_50": above50,
        "above_200": above200,
        "above_both": above50 and above200,
        "sma50": round(s50, 2),
        "sma200": round(s200, 2),
        "pct_vs_sma50": pct(price, s50),
        "pct_vs_sma200": pct(price, s200),
        "sma50_vs_sma200_pct": pct(s50, s200),
        "sma50_trend": "rising" if s50 > s50_prev else "falling",
        "sma200_trend": "rising" if s200 > s200_prev else "falling",
        "days_above_sma50": streak_above(closes, 50),
        "days_above_sma200": streak_above(closes, 200),
        "last_cross": cross,
        "high_52w": round(hi, 2),
        "low_52w": round(lo, 2),
        "pct_from_52w_high": pct(price, hi),
        "pct_from_52w_low": pct(price, lo),
        "last_close": round(closes[-1], 2),
        "last_close_date": fmt_day(dates[-1]),
        "volume_last_day": vol_last,
        "avg_volume_50d": round(vol50),
        "volume_vs_avg_pct": pct(vol_last, vol50),
        "summary": summary,
    }


def parse_args():
    ap = argparse.ArgumentParser(description="Check stocks against their 50- and 200-day averages.")
    ap.add_argument("symbols", nargs="*", help="tickers, e.g. NVDA AAPL MSFT")
    ap.add_argument("--file", help="text file with one ticker per line")
    ap.add_argument("--only-above", action="store_true", help="only return stocks above BOTH averages")
    ap.add_argument("-o", "--output", help="output file name; .json is added if missing")
    a = ap.parse_args()
    syms = [s.upper() for s in a.symbols]
    if a.file:
        with open(a.file, encoding="utf-8") as f:
            syms += [l.strip().upper() for l in f if l.strip() and not l.startswith("#")]
    a.symbols = list(dict.fromkeys(syms))          # dedupe, keep order
    if not a.symbols:
        ap.error("give at least one ticker, or --file")
    return a


def main():
    a = parse_args()
    api = Alpaca()
    log(f"Checking {len(a.symbols)} ticker(s)...")
    bars = fetch_bars(api, a.symbols)
    latest = fetch_latest(api, a.symbols)

    results = []
    for sym in a.symbols:
        if sym not in bars:
            results.append({"symbol": sym, "error": "no data (check the ticker)"})
            continue
        results.append(analyze(sym, bars[sym], latest.get(sym)))
    if a.only_above:
        results = [r for r in results if r.get("above_both")]

    text = "[\n" + ",\n".join(json.dumps(r) for r in results) + "\n]\n"
    if a.output:
        fn = a.output if a.output.lower().endswith(".json") else a.output + ".json"
        with open(fn, "w", encoding="utf-8") as f:
            f.write(text)
        log(f"Wrote {len(results)} results to {os.path.abspath(fn)}")
    else:
        sys.stdout.write(text)
    both = sum(1 for r in results if r.get("above_both"))
    log(f"Done: {both} of {len(results)} above both the 50- and 200-day averages")


if __name__ == "__main__":
    main()
