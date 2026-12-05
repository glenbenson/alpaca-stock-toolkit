"""Buy or sell a stock on your Alpaca PAPER account from the command line.

Buying and selling take exactly the same options; only the first word changes.

Examples:
    python buy_nvda.py buy  NVDA --qty 10 --type limit --limit-price 148.00 --tif day
    python buy_nvda.py sell NVDA --qty 10 --type limit --limit-price 155.00 --tif day
    python buy_nvda.py buy  AAPL --qty 5                          # market buy, day
    python buy_nvda.py sell AAPL --qty all                        # sell whole position
    python buy_nvda.py sell NVDA --qty 10 --type stop --stop-price 140
    python buy_nvda.py buy  NVDA --qty 10 --type stop_limit --stop-price 150 --limit-price 151
    python buy_nvda.py sell NVDA --qty 10 --type limit --limit-price 155 --yes   # skip prompt

Needs APCA_API_KEY_ID and APCA_API_SECRET_KEY set as environment variables.
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request

BASE = "https://paper-api.alpaca.markets/v2"

SIDES = ["buy", "sell"]
TYPES = ["market", "limit", "stop", "stop_limit"]
TIFS = ["day", "gtc", "opg", "cls", "ioc", "fok"]


def parse_args():
    ap = argparse.ArgumentParser(description="Buy or sell on Alpaca paper trading.")
    ap.add_argument("side", choices=SIDES, help="buy or sell")
    ap.add_argument("symbol", help="ticker symbol, e.g. NVDA")
    ap.add_argument("--qty", required=True,
                    help="number of shares, e.g. 10 (sell also accepts 'all')")
    ap.add_argument("--type", choices=TYPES, default="market", dest="order_type")
    ap.add_argument("--limit-price", help="required for limit and stop_limit")
    ap.add_argument("--stop-price", help="required for stop and stop_limit")
    ap.add_argument("--tif", "--time-in-force", choices=TIFS, default="day",
                    dest="tif", help="time in force (default: day)")
    ap.add_argument("--yes", action="store_true",
                    help="submit without asking for confirmation")
    a = ap.parse_args()

    # Check that the right prices are present for the order type
    if a.order_type in ("limit", "stop_limit") and not a.limit_price:
        ap.error(f"--limit-price is required for --type {a.order_type}")
    if a.order_type in ("stop", "stop_limit") and not a.stop_price:
        ap.error(f"--stop-price is required for --type {a.order_type}")
    if a.order_type == "market" and (a.limit_price or a.stop_price):
        ap.error("market orders don't take --limit-price or --stop-price")
    if a.order_type == "limit" and a.stop_price:
        ap.error("limit orders don't take --stop-price (use stop_limit)")
    if a.order_type == "stop" and a.limit_price:
        ap.error("stop orders don't take --limit-price (use stop_limit)")
    if a.qty.lower() == "all":
        if a.side != "sell":
            ap.error("--qty all only works with sell")
        a.qty = "all"
    for name in ("qty", "limit_price", "stop_price"):
        if name == "qty" and a.qty == "all":
            continue
        v = getattr(a, name)
        if v is not None:
            try:
                if float(v) <= 0:
                    raise ValueError
            except ValueError:
                ap.error(f"--{name.replace('_', '-')} must be a positive number, got {v!r}")
    return a


def call(method, path, headers, body=None, allow_404=False):
    data = json.dumps(body).encode() if body else None
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read() or "null")
    except urllib.error.HTTPError as e:
        if allow_404 and e.code == 404:
            return None
        sys.exit(f"{e.code} {e.reason}: {e.read().decode()}")


def shares_held(headers, symbol):
    """Shares currently held (negative if short, 0 if no position)."""
    pos = call("GET", f"/positions/{symbol}", headers, allow_404=True)
    return float(pos["qty"]) if pos else 0.0


def main():
    a = parse_args()

    key = os.environ.get("APCA_API_KEY_ID")
    secret = os.environ.get("APCA_API_SECRET_KEY")
    if not key or not secret:
        sys.exit("Set APCA_API_KEY_ID and APCA_API_SECRET_KEY first.")
    headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret,
               "Content-Type": "application/json"}

    symbol = a.symbol.upper()

    acct = call("GET", "/account", headers)
    print(f"Account {acct['account_number']}  status={acct['status']}  "
          f"buying_power=${acct['buying_power']}")

    held = shares_held(headers, symbol)
    print(f"Currently holding {held:g} shares of {symbol}")

    if a.side == "sell":
        if held <= 0:
            sys.exit(f"You don't own any {symbol}, so there is nothing to sell. "
                     "(Selling without owning would open a short position.)")
        if a.qty == "all":
            a.qty = f"{held:g}"
        elif float(a.qty) > held:
            sys.exit(f"You only hold {held:g} shares of {symbol}; can't sell {a.qty}. "
                     f"Use --qty {held:g} or --qty all.")

    order = {"symbol": symbol, "qty": a.qty, "side": a.side,
             "type": a.order_type, "time_in_force": a.tif}
    if a.limit_price:
        order["limit_price"] = a.limit_price
    if a.stop_price:
        order["stop_price"] = a.stop_price

    print("Order to submit:", json.dumps(order))

    if not a.yes:
        if input("Submit this order? [y/N] ").strip().lower() not in ("y", "yes"):
            sys.exit("Cancelled, nothing was submitted.")

    result = call("POST", "/orders", headers, order)
    print(f"Order submitted: id={result['id']}  status={result['status']}")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
