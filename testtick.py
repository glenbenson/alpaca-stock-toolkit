"""Print Alpaca market data as one valid JSON array, one line per symbol.

Usage:
    python testtick.py NVDA AAPL MSFT                # print to screen
    python testtick.py -o mydata NVDA AAPL MSFT      # write to mydata.json

Needs APCA_API_KEY_ID and APCA_API_SECRET_KEY set as environment variables.
Key	Meaning	In your example
o	Open: first trade price of the day	224.67
h	High: highest price of the day	232.86
l	Low: lowest price of the day	223.40
c	Close: last price when the market closed	224.50
v	Volume: total shares traded	226,362
n	Number of trades: how many separate trades happened	4,043
vw	Volume-weighted average price (VWAP): the average price paid per share that day, weighted by how many shares traded at each price	227.55
t	Timestamp: the day the bar covers, in UTC	Nov 20, 2026

So you get:

Accurate prices for listed US stocks and ETFs, since IEX prices track the overall market closely.
Volume and trade counts that only cover IEX's small share of trading.
Some trades outside regular hours, but thin, since IEX handles little volume outside normal market hours.

It won't get:

Crypto (BTC/USD, ETH/USD and so on). Alpaca has a separate crypto data endpoint, which is free and covers all of Alpaca's crypto data.
Options. These have their own endpoint, and the free plan only gives an indicative (estimated) feed.
Non-US stocks (London, Tokyo and so on). Alpaca doesn't carry them. Companies that list ADRs in the US, like TSM or BABA, do work.
OTC / pink-sheet stocks. These generally won't return data on the IEX feed.
Forex, futures, or indexes like the S&P 500 index itself. For the index, use an ETF that tracks it, like SPY.

Switching FEED = "iex" to "sip" would get you volume from all US exchanges, but that requires the paid Algo Trader Plus plan. I can add crypto support to the script if you want, since it's free on your account.
"""
import os
import sys
import json
import argparse
from datetime import datetime, timedelta, timezone

import requests

BASE = "https://data.alpaca.markets/v2/stocks"
FEED = "iex"          # free plan feed
DAYS_BACK = 10        # calendar days to fetch, covers weekends/holidays
NUM_BARS = 5          # daily bars to keep per symbol


def get_headers():
    key = os.environ.get("APCA_API_KEY_ID")
    secret = os.environ.get("APCA_API_SECRET_KEY")
    if not key or not secret:
        sys.exit("Set APCA_API_KEY_ID and APCA_API_SECRET_KEY first.")
    return {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}


def get(path, headers, params):
    r = requests.get(f"{BASE}/{path}", headers=headers, params=params, timeout=15)
    if r.status_code != 200:
        sys.exit(f"Error {r.status_code} from {path}: {r.text}")
    return r.json()


def fetch_latest_trades(headers, syms):
    data = get("trades/latest", headers, {"symbols": syms, "feed": FEED})
    return data.get("trades", {})


def fetch_bars(headers, syms):
    start = (datetime.now(timezone.utc) - timedelta(days=DAYS_BACK)).strftime("%Y-%m-%d")
    params = {"symbols": syms, "timeframe": "1Day", "start": start,
              "limit": 10000, "feed": FEED}
    bars = {}
    while True:  # follow pagination so no symbol is cut off
        data = get("bars", headers, params)
        for sym, rows in (data.get("bars") or {}).items():
            bars.setdefault(sym, []).extend(rows)
        token = data.get("next_page_token")
        if not token:
            break
        params["page_token"] = token
    return bars


def parse_args():
    ap = argparse.ArgumentParser(description="Fetch Alpaca stock data as JSON.")
    ap.add_argument("-o", "--output",
                    help="output file name; .json is added if missing")
    ap.add_argument("symbols", nargs="*", default=["NVDA"],
                    help="ticker symbols, e.g. NVDA AAPL MSFT")
    return ap.parse_args()


def main():
    args = parse_args()
    symbols = [s.upper() for s in args.symbols]
    syms = ",".join(symbols)
    headers = get_headers()

    trades = fetch_latest_trades(headers, syms)
    bars = fetch_bars(headers, syms)

    records = [
        {
            "symbol": s,
            "latest_trade": trades.get(s),
            "bars": bars.get(s, [])[-NUM_BARS:],
        }
        for s in symbols
    ]

    # One valid JSON array, with each symbol's object on its own line
    text = "[\n" + ",\n".join(json.dumps(r) for r in records) + "\n]\n"

    if args.output:
        filename = args.output
        if not filename.lower().endswith(".json"):
            filename += ".json"
        with open(filename, "w", encoding="utf-8") as f:
            f.write(text)
        print(f"Wrote {len(records)} symbols to {os.path.abspath(filename)}")
    else:
        print(text, end="")


if __name__ == "__main__":
    main()
