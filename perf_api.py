"""Price lookups for the Performance page (perf_check.html), used by ma_web.py.

performance(symbols, start) returns, for each symbol:
  price / price_time   latest trade (real-time IEX on the free plan)
  close_on_start       daily close on the scan date (full-market SIP)
  high_since/low_since highest high and lowest low on the trading days AFTER the scan date
plus the same for SPY, so picks can be compared with the market over the same period.
Read-only: never places orders.
"""
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

DATA = "https://data.alpaca.markets/v2/stocks"


class _Api:
    def __init__(self):
        key = os.environ.get("APCA_API_KEY_ID")
        secret = os.environ.get("APCA_API_SECRET_KEY")
        if not key or not secret:
            raise RuntimeError("APCA_API_KEY_ID / APCA_API_SECRET_KEY are not set in the window running ma_web.py")
        self.s = requests.Session()
        self.s.headers.update({"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret})

    def get(self, path, params):
        for attempt in range(4):
            r = self.s.get(f"{DATA}/{path}", params=params, timeout=30)
            if r.status_code == 200:
                return r.json()
            if r.status_code == 429:
                time.sleep(5 * (attempt + 1))
                continue
            raise RuntimeError(f"Alpaca {r.status_code}: {r.text[:200]}")
        raise RuntimeError("Alpaca rate limit; try again in a minute")


def _chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def performance(symbols, start):
    """symbols: list of tickers; start: 'YYYY-MM-DD' scan date."""
    api = _Api()
    syms = list(dict.fromkeys(symbols + ["SPY"]))
    out = {s: {} for s in syms}

    # latest trade prices (real-time IEX; the free plan doesn't allow the latest SIP data)
    for batch in _chunks(syms, 200):
        data = api.get("trades/latest", {"symbols": ",".join(batch), "feed": "iex"})
        for s, t in (data.get("trades") or {}).items():
            out[s]["price"] = t.get("p")
            out[s]["price_time"] = t.get("t")

    # daily bars from the scan date to 20 minutes ago (full-market SIP history is free)
    end = (datetime.now(timezone.utc) - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
    first = (datetime.strptime(start, "%Y-%m-%d") - timedelta(days=5)).strftime("%Y-%m-%d")
    bars = {}
    for batch in _chunks(syms, 50):
        params = {"symbols": ",".join(batch), "timeframe": "1Day", "start": first, "end": end,
                  "limit": 10000, "adjustment": "all", "feed": "sip"}
        while True:
            data = api.get("bars", params)
            for s, rows in (data.get("bars") or {}).items():
                bars.setdefault(s, []).extend(rows)
            tok = data.get("next_page_token")
            if not tok:
                break
            params["page_token"] = tok

    for s in syms:
        rows = sorted(bars.get(s, []), key=lambda x: x["t"])
        on_or_before = [r for r in rows if r["t"][:10] <= start]
        after = [r for r in rows if r["t"][:10] > start]
        if on_or_before:
            out[s]["close_on_start"] = on_or_before[-1]["c"]
            out[s]["start_bar_date"] = on_or_before[-1]["t"][:10]
        if after:
            out[s]["high_since"] = max(r["h"] for r in after)
            out[s]["low_since"] = min(r["l"] for r in after)
            out[s]["days_since"] = len(after)
        else:
            out[s]["days_since"] = 0
        if "price" not in out[s] and rows:                 # no IEX trade: fall back to last bar
            out[s]["price"] = rows[-1]["c"]
            out[s]["price_time"] = rows[-1]["t"]
    spy = out.pop("SPY", {})
    if "SPY" in symbols:
        out["SPY"] = spy
    return {"start": start, "symbols": out, "spy": spy,
            "as_of": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
