"""RSI (Relative Strength Index) for stocks and crypto, from Alpaca data.

Usage:
    python rsi_check.py NVDA AAPL MSFT                 # 14-period RSI on daily bars
    python rsi_check.py NVDA --period 7                # 7-period RSI
    python rsi_check.py NVDA AAPL --timeframe 1Hour    # hourly bars (also 15Min, 4Hour, 1Week, ...)
    python rsi_check.py BTC/USD ETH/USD                # crypto: any symbol with a slash
    python rsi_check.py --file tick_v.json -o rsi_today
    python rsi_check.py --file tick_v.json --only oversold

RSI uses Wilder's smoothing (the standard method used by most charting sites).
Above 70 is usually read as overbought, below 30 as oversold (adjustable).

Needs APCA_API_KEY_ID and APCA_API_SECRET_KEY. Read-only: never places orders.
Output: one valid JSON array, one symbol per line. Progress goes to stderr.
"""
import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

STOCKS = "https://data.alpaca.markets/v2/stocks"
CRYPTO = "https://data.alpaca.markets/v1beta3/crypto/us"
PAUSE = 0.35
TIMEFRAMES = ["1Min", "5Min", "15Min", "30Min", "1Hour", "4Hour", "1Day", "1Week"]
LOOKBACK_DAYS = {"1Min": 4, "5Min": 12, "15Min": 30, "30Min": 50, "1Hour": 100,
                 "4Hour": 300, "1Day": 550, "1Week": 2500}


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
        self.feed = "sip"

    def get(self, url, params):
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
            if r.status_code == 403 and params.get("feed") == "sip":
                log("  SIP feed not allowed; using IEX")
                self.feed = params["feed"] = "iex"
                continue
            sys.exit(f"Error {r.status_code} from {url}: {r.text[:300]}")
        sys.exit(f"Gave up on {url}")


def chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def fetch_bars(api, symbols, timeframe, crypto):
    now = datetime.now(timezone.utc)
    end = now if crypto else now - timedelta(minutes=20)   # free plan: no SIP for the last 15 min
    start = end - timedelta(days=LOOKBACK_DAYS[timeframe])
    bars = {}
    for batch in chunks(symbols, 25 if timeframe.endswith("Min") else 50):
        params = {"symbols": ",".join(batch), "timeframe": timeframe,
                  "start": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                  "end": end.strftime("%Y-%m-%dT%H:%M:%SZ"), "limit": 10000}
        if not crypto:
            params.update({"adjustment": "all", "feed": api.feed})
        url = f"{CRYPTO if crypto else STOCKS}/bars"
        while True:
            data = api.get(url, params)
            for sym, rows in (data.get("bars") or {}).items():
                bars.setdefault(sym, []).extend(rows)
            tok = data.get("next_page_token")
            if not tok:
                break
            params["page_token"] = tok
    return {s: sorted(r, key=lambda x: x["t"]) for s, r in bars.items()}


def rsi_series(closes, n):
    """Wilder's RSI for every bar from index n onward (list aligned to closes; None before)."""
    out = [None] * len(closes)
    if len(closes) <= n:
        return out
    gains = losses = 0.0
    for i in range(1, n + 1):
        ch = closes[i] - closes[i - 1]
        gains += max(ch, 0)
        losses += max(-ch, 0)
    ag, al = gains / n, losses / n

    def value(ag, al):
        if al == 0:
            return 100.0 if ag > 0 else 50.0
        return 100 - 100 / (1 + ag / al)

    out[n] = value(ag, al)
    for i in range(n + 1, len(closes)):
        ch = closes[i] - closes[i - 1]
        ag = (ag * (n - 1) + max(ch, 0)) / n
        al = (al * (n - 1) + max(-ch, 0)) / n
        out[i] = value(ag, al)
    return out


def fmt_time(ts):
    """Bar timestamp (UTC) -> 'mm-dd-yyyy hh:mm' local time; daily/weekly bars show the date at 00:00."""
    try:
        head = ts.replace("Z", "")[:19]
        return datetime.strptime(head, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc) \
            .astimezone().strftime("%m-%d-%Y %H:%M")
    except (ValueError, AttributeError):
        return ts


def fmt_day(ts):
    try:
        return datetime.strptime(ts[:10], "%Y-%m-%d").strftime("%m-%d-%Y 00:00")
    except (ValueError, TypeError):
        return ts


def analyze(sym, rows, a, crypto):
    closes = [r["c"] for r in rows]
    need = a.period * 3 + 1          # enough bars for Wilder's smoothing to settle
    if len(closes) < need:
        return {"symbol": sym, "error": f"only {len(closes)} bars; need at least {need}"}
    rsis = rsi_series(closes, a.period)
    rsi, prev = rsis[-1], rsis[-2]
    recent = [x for x in rsis[-20:] if x is not None]

    if rsi >= a.overbought:
        zone = "overbought"
    elif rsi <= a.oversold:
        zone = "oversold"
    else:
        zone = "neutral"
    signal = None
    if prev is not None:
        if prev < a.overbought <= rsi:
            signal = f"crossed above {a.overbought:g}"
        elif prev > a.overbought >= rsi:
            signal = f"crossed back below {a.overbought:g}"
        elif prev > a.oversold >= rsi:
            signal = f"crossed below {a.oversold:g}"
        elif prev < a.oversold <= rsi:
            signal = f"crossed back above {a.oversold:g}"

    bars_in_zone = 0
    for x in reversed(rsis):
        if x is None or (zone == "overbought" and x < a.overbought) or \
           (zone == "oversold" and x > a.oversold) or \
           (zone == "neutral" and not (a.oversold < x < a.overbought)):
            break
        bars_in_zone += 1

    daily = a.timeframe in ("1Day", "1Week")
    last = rows[-1]
    summary = f"RSI {rsi:.1f}: {zone}"
    if signal:
        summary += f"; just {signal}"
    if round(rsi, 1) == round(prev, 1):
        summary += "; unchanged from the previous bar"
    else:
        summary += f"; {'rising' if rsi > prev else 'falling'} from {prev:.1f} the previous bar"

    return {
        "symbol": sym,
        "asset": "crypto" if crypto else "stock",
        "rsi": round(rsi, 2),
        "zone": zone,
        "signal": signal,
        "rsi_prev": round(prev, 2),
        "rsi_change": round(rsi - prev, 2),
        "rsi_direction": "rising" if rsi > prev else "falling" if rsi < prev else "flat",
        "bars_in_zone": bars_in_zone,
        "rsi_min_20": round(min(recent), 2),
        "rsi_max_20": round(max(recent), 2),
        "price": round(last["c"], 6 if crypto and last["c"] < 1 else 2),
        "price_change_pct": round((closes[-1] / closes[-2] - 1) * 100, 2),
        "bar_time": fmt_day(last["t"]) if daily else fmt_time(last["t"]),
        "period": a.period,
        "timeframe": a.timeframe,
        "overbought": a.overbought,
        "oversold": a.oversold,
        "bars_used": len(closes),
        "summary": summary,
    }


def read_symbols(path):
    with open(path, "rb") as f:
        raw = f.read()
    for enc in ("utf-8-sig", "utf-16"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = raw.decode("latin-1")
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            data = next((data[k] for k in ("tickers", "symbols", "watchlist") if k in data), list(data))
        out = []
        for item in data if isinstance(data, list) else []:
            if isinstance(item, str):
                out.append(item)
            elif isinstance(item, dict):
                v = item.get("symbol") or item.get("ticker")
                if isinstance(v, str):
                    out.append(v)
        return out
    except ValueError:
        return [t for t in re.split(r"[\s,;\"'\[\]]+", text) if t]


def parse_args():
    ap = argparse.ArgumentParser(description="RSI for stocks and crypto from Alpaca (read-only).")
    ap.add_argument("symbols", nargs="*", help="e.g. NVDA AAPL BTC/USD")
    ap.add_argument("--file", help="ticker file: JSON list, script output, or comma/line separated")
    ap.add_argument("--period", type=int, default=14, help="RSI period (default 14)")
    ap.add_argument("--timeframe", default="1Day", choices=TIMEFRAMES, help="bar size (default 1Day)")
    ap.add_argument("--overbought", type=float, default=70, help="overbought level (default 70)")
    ap.add_argument("--oversold", type=float, default=30, help="oversold level (default 30)")
    ap.add_argument("--only", choices=["overbought", "oversold", "extreme"],
                    help="only return overbought, oversold, or either (extreme)")
    ap.add_argument("-o", "--output", help="output file name; .json is added if missing")
    a = ap.parse_args()
    syms = list(a.symbols)
    if a.file:
        syms += read_symbols(a.file)
    a.symbols = list(dict.fromkeys(s.strip().upper() for s in syms if s.strip()))
    if not a.symbols:
        ap.error("give at least one symbol, or --file")
    if not 2 <= a.period <= 100:
        ap.error("--period must be between 2 and 100")
    if not 0 < a.oversold < a.overbought < 100:
        ap.error("need 0 < --oversold < --overbought < 100")
    return a


def main():
    a = parse_args()
    api = Alpaca()
    stocks = [s for s in a.symbols if "/" not in s]
    cryptos = [s for s in a.symbols if "/" in s]
    log(f"RSI({a.period}) on {a.timeframe} bars for {len(a.symbols)} symbol(s)...")
    bars = {}
    if stocks:
        bars.update(fetch_bars(api, stocks, a.timeframe, crypto=False))
    if cryptos:
        bars.update(fetch_bars(api, cryptos, a.timeframe, crypto=True))

    results = []
    for sym in a.symbols:
        rows = bars.get(sym)
        if not rows:
            results.append({"symbol": sym, "error": "no data (check the symbol)"})
            continue
        results.append(analyze(sym, rows, a, "/" in sym))
    if a.only == "overbought":
        results = [r for r in results if r.get("zone") == "overbought"]
    elif a.only == "oversold":
        results = [r for r in results if r.get("zone") == "oversold"]
    elif a.only == "extreme":
        results = [r for r in results if r.get("zone") in ("overbought", "oversold")]

    text = "[\n" + ",\n".join(json.dumps(r) for r in results) + "\n]\n"
    if a.output:
        fn = a.output if a.output.lower().endswith(".json") else a.output + ".json"
        with open(fn, "w", encoding="utf-8") as f:
            f.write(text)
        log(f"Wrote {len(results)} results to {os.path.abspath(fn)}")
    else:
        sys.stdout.write(text)
    ob = sum(1 for r in results if r.get("zone") == "overbought")
    os_ = sum(1 for r in results if r.get("zone") == "oversold")
    log(f"Done: {ob} overbought, {os_} oversold, {len(results) - ob - os_} other")


if __name__ == "__main__":
    main()
