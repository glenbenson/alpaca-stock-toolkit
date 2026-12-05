"""
crypto_buy_test.py - buy or sell crypto on your Alpaca PAPER account (play money only).

Simplest use (the defaults): BUY $100.00 of BTC/USD with a MARKET order, good till canceled.
That's the order type most certain to fill.

    python crypto_buy_test.py                                 # buy $100 of BTC/USD at market
    python crypto_buy_test.py --ticker ETH                    # buy $100 of ETH/USD (ETH, ETH/USD, ETHUSD all work)
    python crypto_buy_test.py --amount 250                    # spend $250
    python crypto_buy_test.py --side sell                     # sell ALL your BTC/USD at market
    python crypto_buy_test.py --side sell --amount 50         # sell $50 worth
    python crypto_buy_test.py --side sell --qty 0.0005        # sell 0.0005 BTC

  Limit order (only at your price or better; may not fill):
    python crypto_buy_test.py --type limit --limit-price 94000
  Stop-limit order (a stop loss: when the price falls to the stop, sell no lower than the limit):
    python crypto_buy_test.py --side sell --type stop_limit --stop-price 90000 --limit-price 89500
  Percent shortcuts instead of prices (from the current price):
    python crypto_buy_test.py --type limit --limit-pct -1     # buy limit 1% below the current price
    python crypto_buy_test.py --side sell --type stop_limit --stop-pct -5 --limit-pct -5.5

  Look after orders:
    python crypto_buy_test.py --status                        # your position + open orders for the ticker
    python crypto_buy_test.py --cancel-open                   # cancel open orders for the ticker

Other options: --tif gtc|ioc (how long the order stays open; default gtc), --yes (don't ask to confirm).
It only ever talks to paper-api.alpaca.markets. Keys: APCA_API_KEY_ID / APCA_API_SECRET_KEY.
"""
import argparse
import math
import os
import sys
import time

import requests

PAPER = "https://paper-api.alpaca.markets/v2"          # paper trading only, on purpose
DATA = "https://data.alpaca.markets/v1beta3/crypto/us"


def f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def floor_to(x, step):
    """Round x down to the asset's step size (e.g. 0.000000001 BTC or $0.01)."""
    if not step:
        return x
    dec = max(0, -int(math.floor(math.log10(step)))) if step < 1 else 0
    return round(math.floor(x / step + 1e-9) * step, dec)


def fmt_num(x, step):
    dec = max(0, -int(math.floor(math.log10(step)))) if step and step < 1 else 2
    return f"{x:.{dec}f}"


def norm_symbol(t):
    t = t.strip().upper().replace("-", "/")
    if "/" in t:
        return t
    for q in ("USDT", "USDC", "USD", "BTC"):
        if t.endswith(q) and len(t) > len(q):
            return f"{t[:-len(q)]}/{q}"
    return t + "/USD"


class Paper:
    def __init__(self):
        k, s = os.environ.get("APCA_API_KEY_ID"), os.environ.get("APCA_API_SECRET_KEY")
        if not (k and s):
            sys.exit("APCA_API_KEY_ID and APCA_API_SECRET_KEY must be set (your paper keys).")
        self.h = {"APCA-API-KEY-ID": k, "APCA-API-SECRET-KEY": s}

    def call(self, method, path, ok404=False, **kw):
        r = requests.request(method, PAPER + path, headers=self.h, timeout=20, **kw)
        if r.status_code == 404 and ok404:
            return None
        if r.status_code >= 400:
            try:
                msg = r.json().get("message", r.text)
            except ValueError:
                msg = r.text
            sys.exit(f"Alpaca refused ({r.status_code}): {msg}")
        return r.json() if r.text.strip() else {}

    def quote(self, sym):
        try:
            j = requests.get(f"{DATA}/latest/quotes", headers=self.h, params={"symbols": sym}, timeout=15).json()
            q = (j.get("quotes") or {}).get(sym) or {}
            return f(q.get("bp")), f(q.get("ap"))
        except (requests.RequestException, ValueError):
            return None, None


def show_status(api, sym):
    coin = sym.split("/")[0]
    p = api.call("GET", "/positions/" + sym.replace("/", ""), ok404=True)
    if p:
        print(f"Position: {f(p['qty']):.8f} {coin}  worth ${f(p['market_value']):,.2f}  "
              f"avg cost ${f(p['avg_entry_price']):,.2f}  P/L ${f(p['unrealized_pl']):+,.2f} ({f(p['unrealized_plpc']) * 100:+.2f}%)")
    else:
        print(f"Position: you don't own any {coin}.")
    done = [o for o in api.call("GET", "/orders", params={"status": "closed", "limit": 50, "direction": "desc"})
            if o.get("symbol") in (sym, sym.replace("/", "")) and f(o.get("filled_qty"))][:5]
    for o in done:
        q, px = f(o["filled_qty"]), f(o.get("filled_avg_price")) or 0
        asked = f"${f(o['notional']):,.2f} ordered" if o.get("notional") else f"{o.get('qty')} {coin} ordered"
        print(f"Filled order: {o['side']} {asked} -> {q:.8f} {coin} at ${px:,.2f} = ${q * px:,.2f}"
              f"  ({o['type']}, filled {str(o.get('filled_at') or '')[:19].replace('T', ' ')} UTC)")
    try:
        acts = api.call("GET", "/account/activities", params={"activity_types": "FILL,CFEE,FEE", "page_size": 30})
        fees = [x for x in acts if x.get("activity_type") in ("CFEE", "FEE") and coin in str(x.get("symbol", "")) + str(x.get("description", ""))]
        for x in fees[:5]:
            print(f"Fee: {x.get('qty') or x.get('net_amount')} {x.get('symbol', '')} on {x.get('date') or x.get('transaction_time', '')[:10]}")
        if done and not fees:
            print("Fee: not posted yet (Alpaca posts crypto fees at the end of the day).")
    except SystemExit:
        pass
    opn = [o for o in api.call("GET", "/orders", params={"status": "open", "limit": 100}) if o.get("symbol") in (sym, sym.replace("/", ""))]
    if not opn:
        print("Open orders: none.")
    for o in opn:
        amt = f"${f(o['notional']):,.2f}" if o.get("notional") else f"{o.get('qty')} {coin}"
        px = " ".join(x for x in (f"stop ${f(o['stop_price']):,.2f}" if o.get("stop_price") else "",
                                  f"limit ${f(o['limit_price']):,.2f}" if o.get("limit_price") else "") if x)
        print(f"Open order: {o['side']} {amt} {o['type']} {px} {o['time_in_force']}  status {o['status']}  id {o['id']}")
    return opn


def main():
    ap = argparse.ArgumentParser(description="Buy or sell crypto on the Alpaca paper account.",
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__.split("\n\n", 2)[2])
    ap.add_argument("--side", choices=["buy", "sell"], default="buy", help="buy (default) or sell")
    ap.add_argument("--ticker", "--symbol", dest="ticker", default="BTC/USD", help="crypto ticker, e.g. BTC, ETH/USD, SOLUSD (default BTC/USD)")
    ap.add_argument("--amount", type=float, help="dollars to buy or sell (buy default: 100.00)")
    ap.add_argument("--qty", type=float, help="number of coins instead of dollars")
    ap.add_argument("--type", choices=["market", "limit", "stop_limit"], default="market", help="order type (default market)")
    ap.add_argument("--limit-price", type=float, help="limit price for limit / stop_limit orders")
    ap.add_argument("--stop-price", type=float, help="stop (trigger) price for stop_limit orders")
    ap.add_argument("--limit-pct", type=float, help="limit price as %% from the current price, e.g. -1")
    ap.add_argument("--stop-pct", type=float, help="stop price as %% from the current price, e.g. -5")
    ap.add_argument("--tif", choices=["gtc", "ioc"], default="gtc", help="gtc = stays open until filled/canceled (default); ioc = fill now or cancel")
    ap.add_argument("--status", action="store_true", help="just show your position and open orders")
    ap.add_argument("--cancel-open", action="store_true", help="cancel your open orders for this ticker")
    ap.add_argument("--yes", action="store_true", help="don't ask for confirmation")
    a = ap.parse_args()

    sym = norm_symbol(a.ticker)
    coin, quote_ccy = sym.split("/")
    api = Paper()

    if a.status:
        show_status(api, sym)
        return
    if a.cancel_open:
        opn = show_status(api, sym)
        if opn and (a.yes or input(f"Cancel these {len(opn)} order(s)? (y/n) ").strip().lower() in ("y", "yes")):
            for o in opn:
                api.call("DELETE", f"/orders/{o['id']}")
            print(f"Canceled {len(opn)} order(s).")
        return

    if quote_ccy != "USD":
        sys.exit(f"{sym} isn't priced in dollars. This test app uses dollar pairs, like {coin}/USD.")
    if a.amount is not None and a.qty is not None:
        sys.exit("Use --amount (dollars) or --qty (coins), not both.")
    acct = api.call("GET", "/account")
    if acct.get("crypto_status") != "ACTIVE":
        sys.exit(f"Crypto isn't enabled on this account (crypto_status = {acct.get('crypto_status')}).")
    asset = api.call("GET", "/assets/" + sym.replace("/", ""), ok404=True)
    if not asset or not asset.get("tradable"):
        sys.exit(f"{sym} isn't a crypto pair you can trade on Alpaca. Try crypto_list.py --usd for the list.")
    qstep = f(asset.get("min_trade_increment")) or 1e-9
    pstep = f(asset.get("price_increment")) or 0.01
    min_qty = f(asset.get("min_order_size")) or 0
    cash = f(acct.get("non_marginable_buying_power")) or f(acct.get("cash")) or 0
    bid, ask = api.quote(sym)
    last = ask if a.side == "buy" else bid
    print(f"Account {acct.get('account_number')} (PAPER)  ·  cash available for crypto: ${cash:,.2f}")
    print(f"{sym}: bid ${bid:,.2f}  ask ${ask:,.2f}" if bid and ask else f"{sym}: no live quote right now")

    # ---- prices
    limit, stop = a.limit_price, a.stop_price
    if a.limit_pct is not None:
        if not last: sys.exit("No current price, so --limit-pct can't be used; give --limit-price.")
        limit = last * (1 + a.limit_pct / 100)
    if a.stop_pct is not None:
        if not last: sys.exit("No current price, so --stop-pct can't be used; give --stop-price.")
        stop = last * (1 + a.stop_pct / 100)
    if a.type in ("limit", "stop_limit") and not limit:
        sys.exit(f"A {a.type} order needs --limit-price (or --limit-pct).")
    if a.type == "stop_limit" and not stop:
        sys.exit("A stop_limit order needs --stop-price (or --stop-pct).")
    if a.type == "market" and (limit or stop):
        sys.exit("Prices only apply to limit / stop_limit orders: add --type limit or --type stop_limit.")
    limit = floor_to(limit, pstep) if limit else None
    stop = floor_to(stop, pstep) if stop else None

    # ---- size
    pos = api.call("GET", "/positions/" + sym.replace("/", ""), ok404=True)
    held = f(pos["qty"]) if pos else 0.0
    ref = limit or last
    order = {"symbol": sym, "side": a.side, "type": a.type, "time_in_force": a.tif}
    if a.side == "sell" and a.amount is None and a.qty is None:
        if not held:
            sys.exit(f"You don't own any {coin} to sell.")
        order["qty"] = fmt_num(held, qstep)                 # default sell: everything you hold
        size_txt = f"ALL {held:.8f} {coin}"
    elif a.qty is not None:
        qty = floor_to(a.qty, qstep)
        order["qty"] = fmt_num(qty, qstep)
        size_txt = f"{qty} {coin}" + (f" (about ${qty * ref:,.2f})" if ref else "")
    else:
        amount = 100.00 if a.amount is None else a.amount
        if not (1 <= amount <= 10000):
            sys.exit("For a test, keep --amount between $1 and $10,000.")
        if a.type == "market":
            order["notional"] = f"{amount:.2f}"            # dollar amount: Alpaca works out the coins
            size_txt = f"${amount:,.2f} of {coin}" + (f" (about {amount / ref:.8f} {coin})" if ref else "")
        else:
            qty = floor_to(amount / limit, qstep)          # limit orders are sized in coins
            order["qty"] = fmt_num(qty, qstep)
            size_txt = f"{qty} {coin} (${amount:,.2f} at ${limit:,.2f})"
    if "qty" in order and min_qty and float(order["qty"]) < min_qty:
        sys.exit(f"That's below Alpaca's minimum order of {min_qty:g} {coin}.")
    if a.side == "sell" and "qty" in order and float(order["qty"]) > held + 1e-12:
        sys.exit(f"You only hold {held:.8f} {coin}.")
    if a.side == "buy":
        cost = float(order.get("notional") or 0) or float(order["qty"]) * (limit or ask or 0)
        if cost > cash:
            sys.exit(f"Not enough cash: about ${cost:,.2f} needed, ${cash:,.2f} available.")
    if limit: order["limit_price"] = fmt_num(limit, pstep)
    if stop: order["stop_price"] = fmt_num(stop, pstep)

    # ---- sanity warnings in plain English
    warn = []
    if a.type == "limit" and a.side == "buy" and ask and limit < ask:
        warn.append(f"Your limit ${limit:,.2f} is below the ask ${ask:,.2f}: it waits until the price drops that far (maker fee if it does).")
    if a.type == "limit" and a.side == "sell" and bid and limit > bid:
        warn.append(f"Your limit ${limit:,.2f} is above the bid ${bid:,.2f}: it waits until the price rises that far.")
    if a.type == "stop_limit" and a.side == "sell" and bid and stop >= bid:
        warn.append(f"Your stop ${stop:,.2f} is at or above the current bid ${bid:,.2f}: it may trigger right away.")
    if a.type == "stop_limit" and limit and stop and ((a.side == "sell" and limit > stop) or (a.side == "buy" and limit < stop)):
        warn.append("For a stop loss, the limit should be a little worse than the stop (below it when selling) so it can fill.")
    if a.type == "market":
        warn.append("Market order: fills right away at the best available price; taker fee up to 0.25%.")
    if a.tif == "ioc":
        warn.append("IOC: whatever can't fill immediately is canceled.")

    desc = {"market": "at MARKET", "limit": f"LIMIT ${limit:,.2f}" if limit else "",
            "stop_limit": f"STOP ${stop:,.2f} then LIMIT ${limit:,.2f}" if stop and limit else ""}[a.type]
    print(f"\nAbout to {a.side.upper()} {size_txt} of {sym} {desc}  ({a.tif.upper()})")
    for w in warn:
        print("  - " + w)
    if not a.yes and input("Place this PAPER order? (y/n) ").strip().lower() not in ("y", "yes"):
        sys.exit("Cancelled; nothing was ordered.")

    o = api.call("POST", "/orders", json=order)
    print(f"Order sent (id {o['id']}).")
    wait = 30 if a.type == "market" or a.tif == "ioc" else 8
    for _ in range(wait):
        o = api.call("GET", f"/orders/{o['id']}")
        if o["status"] in ("filled", "canceled", "expired", "rejected"):
            break
        time.sleep(1)
    st = o["status"]
    if st == "filled":
        qty, px = f(o.get("filled_qty")), f(o.get("filled_avg_price"))
        print(f"FILLED: {'bought' if a.side == 'buy' else 'sold'} {qty:.8f} {coin} at ${px:,.2f} = ${qty * px:,.2f}")
        print("(Alpaca posts crypto fees at the end of the day, so the fee may not show yet.)")
    elif st in ("new", "accepted", "pending_new", "partially_filled"):
        print(f"Order is OPEN and waiting ({st}). It stays open until it fills or you cancel it:")
        print(f"   python crypto_buy_test.py --ticker {sym} --status")
        print(f"   python crypto_buy_test.py --ticker {sym} --cancel-open")
    else:
        print(f"Order status: {st}.")
    show_status(api, sym)


if __name__ == "__main__":
    main()
