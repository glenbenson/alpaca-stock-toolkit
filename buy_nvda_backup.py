"""Place an order on your Alpaca PAPER account from the command line.

Examples:
    python buy_nvda.py NVDA --qty 10 --side buy --type limit --limit-price 148.00 --tif day
    python buy_nvda.py AAPL --qty 5                                   # market buy, day
    python buy_nvda.py NVDA --qty 10 --side sell --type stop --stop-price 140
    python buy_nvda.py NVDA --qty 10 --type stop_limit --stop-price 150 --limit-price 151
    python buy_nvda.py NVDA --qty 10 --type limit --limit-price 148 --yes   # skip prompt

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
    ap = argparse.ArgumentParser(description="Place an Alpaca paper-trading order.")
    ap.add_argument("symbol", help="ticker symbol, e.g. NVDA")
    ap.add_argument("--qty", required=True, help="number of shares, e.g. 10")
    ap.add_argument("--side", choices=SIDES, default="buy")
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
    for name in ("qty", "limit_price", "stop_price"):
        v = getattr(a, name)
        if v is not None:
            try:
                if float(v) <= 0:
                    raise ValueError
            except ValueError:
                ap.error(f"--{name.replace('_', '-')} must be a positive number, got {v!r}")
    return a


def call(method, path, headers, body=None):
    data = json.dumps(body).encode() if body else None
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read() or "null")
    except urllib.error.HTTPError as e:
        sys.exit(f"{e.code} {e.reason}: {e.read().decode()}")


def main():
    a = parse_args()

    key = os.environ.get("APCA_API_KEY_ID")
    secret = os.environ.get("APCA_API_SECRET_KEY")
    if not key or not secret:
        sys.exit("Set APCA_API_KEY_ID and APCA_API_SECRET_KEY first.")
    headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret,
               "Content-Type": "application/json"}

    order = {"symbol": a.symbol.upper(), "qty": a.qty, "side": a.side,
             "type": a.order_type, "time_in_force": a.tif}
    if a.limit_price:
        order["limit_price"] = a.limit_price
    if a.stop_price:
        order["stop_price"] = a.stop_price

    acct = call("GET", "/account", headers)
    print(f"Account {acct['account_number']}  status={acct['status']}  "
          f"buying_power=${acct['buying_power']}")
    print("Order to submit:", json.dumps(order))

    if not a.yes:
        if input("Submit this order? [y/N] ").strip().lower() not in ("y", "yes"):
            sys.exit("Cancelled, nothing was submitted.")

    result = call("POST", "/orders", headers, order)
    print(f"Order submitted: id={result['id']}  status={result['status']}")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
