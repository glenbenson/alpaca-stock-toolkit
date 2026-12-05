"""List real option symbols for the next N expiration dates of a stock.

Asks Alpaca which contracts actually exist (no guessing dates), then for each
of the next N expirations picks the strikes closest to the current stock price
and returns both the call and the put.

Usage:
    python option_symbols.py NVDA            # next 3 expirations, 3 strikes each
    python option_symbols.py NVDA 5 2        # next 5 expirations, 2 strikes each

Output: one valid JSON array, one contract per line.
Needs APCA_API_KEY_ID and APCA_API_SECRET_KEY set as environment variables.
"""
import os
import sys
import json
from datetime import date, timedelta

import requests

TRADING = "https://paper-api.alpaca.markets/v2"   # contract list lives here
DATA = "https://data.alpaca.markets/v2/stocks"    # stock price lives here
LOOKAHEAD_DAYS = 90                               # how far ahead to search


def headers():
    key = os.environ.get("APCA_API_KEY_ID")
    secret = os.environ.get("APCA_API_SECRET_KEY")
    if not key or not secret:
        sys.exit("Set APCA_API_KEY_ID and APCA_API_SECRET_KEY first.")
    return {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}


def get(url, h, params):
    r = requests.get(url, headers=h, params=params, timeout=20)
    if r.status_code != 200:
        sys.exit(f"Error {r.status_code} from {url}: {r.text}")
    return r.json()


def stock_price(h, ticker):
    data = get(f"{DATA}/{ticker}/trades/latest", h, {"feed": "iex"})
    return float(data["trade"]["p"])


def contracts(h, ticker):
    today = date.today()
    params = {
        "underlying_symbols": ticker,
        "status": "active",
        "expiration_date_gte": today.isoformat(),
        "expiration_date_lte": (today + timedelta(days=LOOKAHEAD_DAYS)).isoformat(),
        "limit": 10000,
    }
    out = []
    while True:
        data = get(f"{TRADING}/options/contracts", h, params)
        out.extend(data.get("option_contracts") or [])
        token = data.get("next_page_token")
        if not token:
            return out
        params["page_token"] = token


def main():
    ticker = (sys.argv[1] if len(sys.argv) > 1 else "NVDA").upper()
    n_exp = int(sys.argv[2]) if len(sys.argv) > 2 else 3
    n_strikes = int(sys.argv[3]) if len(sys.argv) > 3 else 3

    h = headers()
    price = stock_price(h, ticker)
    all_contracts = contracts(h, ticker)
    if not all_contracts:
        sys.exit(f"No active option contracts found for {ticker}.")

    expirations = sorted({c["expiration_date"] for c in all_contracts})[:n_exp]

    picked = []
    for exp in expirations:
        on_date = [c for c in all_contracts if c["expiration_date"] == exp]
        strikes = sorted({float(c["strike_price"]) for c in on_date},
                         key=lambda s: abs(s - price))[:n_strikes]
        for c in sorted(on_date, key=lambda c: (float(c["strike_price"]), c["type"])):
            if float(c["strike_price"]) in strikes:
                picked.append({
                    "symbol": c["symbol"],
                    "underlying": ticker,
                    "expiration": exp,
                    "type": c["type"],
                    "strike": float(c["strike_price"]),
                    "stock_price": price,
                })

    print("[\n" + ",\n".join(json.dumps(p) for p in picked) + "\n]")


if __name__ == "__main__":
    main()
