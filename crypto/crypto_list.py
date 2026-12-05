"""
crypto_list.py (in alpaca\\crypto) - every crypto pair you can trade on Alpaca, with the
current price, your trading fee, and everything else Alpaca provides about each pair.

    python crypto_list.py                  # every tradable pair: table on screen + dated JSON file
    python crypto_list.py --usd            # only pairs priced in US dollars (BTC/USD, ETH/USD ...)
    python crypto_list.py --json           # print the full JSON instead of the table
    python crypto_list.py -o my_list       # choose the file name (saved in this folder)
    python crypto_list.py --no-save        # don't write a file
    python crypto_list.py --tier 2         # show fees for another fee tier

Saves crypto_list_YYYY-MM-DD_HH-mm.json in this folder: one pair per line, ready for a table.

Fees: Alpaca charges the same fee on every coin, based on your crypto trading volume over
the last 30 days (Alpaca fee schedule):
    Tier 1   $0 - 100,000           maker 0.15%   taker 0.25%
    Tier 2   $100,000 - 500,000     maker 0.12%   taker 0.22%
    Tier 3   $500,000 - 1,000,000   maker 0.10%   taker 0.20%
"Taker" = an order that fills right away (market orders); "maker" = a limit order that waits
on the order book. This script works out your tier from your own fills in the last 30 days.

Uses APCA_API_KEY_ID / APCA_API_SECRET_KEY (paper keys are fine). Read-only: never places orders.
"""
import argparse
import json
import math
import os
import re
import statistics
import sys
from datetime import datetime, timedelta, timezone

import requests

TRADING = "https://paper-api.alpaca.markets/v2"
DATA = "https://data.alpaca.markets/v1beta3/crypto/us"
HERE = os.path.dirname(os.path.abspath(__file__))
FEE_TIERS = [   # (tier, 30-day volume from, to, maker %, taker %) - Alpaca crypto fee schedule
    (1, 0, 100_000, 0.15, 0.25),
    (2, 100_000, 500_000, 0.12, 0.22),
    (3, 500_000, 1_000_000, 0.10, 0.20),
]


def log(m):
    print(m, file=sys.stderr, flush=True)


def f(x):
    try:
        v = float(x)
        return None if math.isnan(v) else v
    except (TypeError, ValueError):
        return None


def rnd(x, d=2):
    return None if x is None else round(x, d)


def local_time(iso):
    if not iso:
        return None
    try:
        return datetime.fromisoformat(re.sub(r"(\.\d{1,6})\d*", r"\1", iso).replace("Z", "+00:00")).astimezone().strftime("%m-%d-%Y %H:%M")
    except ValueError:
        return iso


class Api:
    def __init__(self):
        k, s = os.environ.get("APCA_API_KEY_ID"), os.environ.get("APCA_API_SECRET_KEY")
        if not (k and s):
            sys.exit("APCA_API_KEY_ID and APCA_API_SECRET_KEY must be set.")
        self.s = requests.Session()
        self.s.headers.update({"APCA-API-KEY-ID": k, "APCA-API-SECRET-KEY": s})

    def get(self, url, params=None):
        r = self.s.get(url, params=params, timeout=30)
        if r.status_code >= 400:
            raise RuntimeError(f"Alpaca returned {r.status_code} for {url.split('/')[-1]}: {r.text[:200]}")
        return r.json()


def crypto_volume_30d(api, crypto_syms):
    """Dollar value of your crypto fills in the last 30 days (sets your fee tier)."""
    after = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    total, token, plain = 0.0, None, {s.replace("/", "") for s in crypto_syms} | set(crypto_syms)
    while True:
        p = {"after": after, "page_size": 100, "direction": "desc"}
        if token:
            p["page_token"] = token
        acts = api.get(f"{TRADING}/account/activities/FILL", p)
        if not acts:
            break
        for a in acts:
            if a.get("symbol") in plain:
                total += (f(a.get("qty")) or 0) * (f(a.get("price")) or 0)
        if len(acts) < 100:
            break
        token = acts[-1].get("id")
    return total


def main():
    ap = argparse.ArgumentParser(description="Crypto pairs you can trade on Alpaca, with prices and fees.",
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__.split("Saves")[0].split("\n\n", 1)[1])
    ap.add_argument("--usd", action="store_true", help="only pairs priced in US dollars")
    ap.add_argument("--json", action="store_true", help="print the full JSON instead of the table")
    ap.add_argument("-o", "--output", help="file name (saved in this folder unless you give a path)")
    ap.add_argument("--no-save", action="store_true", help="don't save a file")
    ap.add_argument("--tier", type=int, choices=[1, 2, 3], help="use this fee tier instead of working it out")
    a = ap.parse_args()

    api = Api()
    try:
        assets = [x for x in api.get(f"{TRADING}/assets", {"asset_class": "crypto", "status": "active"}) if x.get("tradable")]
    except RuntimeError as e:
        sys.exit(f"Error: {e}")
    all_syms = [x["symbol"] for x in assets]
    if a.usd:
        assets = [x for x in assets if x["symbol"].endswith("/USD")]
    syms = [x["symbol"] for x in assets]
    log(f"{len(syms)} tradable crypto pairs; getting prices...")

    # ---- fee tier from your own 30-day crypto volume
    vol30 = None
    if a.tier:
        tier = next(t for t in FEE_TIERS if t[0] == a.tier)
    else:
        try:
            vol30 = crypto_volume_30d(api, all_syms)
        except RuntimeError as e:
            log(f"  (could not read your fills: {e}; assuming tier 1)")
        tier = next((t for t in FEE_TIERS if t[1] <= (vol30 or 0) < t[2]), FEE_TIERS[-1])
    _, _, _, maker, taker = tier

    # ---- live data: snapshots (quote, trade, today's and yesterday's bar) and 35 days of daily bars
    snaps, bars = {}, {}
    start = (datetime.now(timezone.utc) - timedelta(days=36)).strftime("%Y-%m-%d")
    for i in range(0, len(syms), 50):
        chunk = ",".join(syms[i:i + 50])
        try:
            snaps.update(api.get(f"{DATA}/snapshots", {"symbols": chunk}).get("snapshots") or {})
        except RuntimeError as e:
            log(f"  (snapshots failed: {e})")
        token = None
        while True:
            p = {"symbols": chunk, "timeframe": "1Day", "start": start, "limit": 10000}
            if token:
                p["page_token"] = token
            try:
                j = api.get(f"{DATA}/bars", p)
            except RuntimeError as e:
                log(f"  (daily bars failed: {e})"); break
            for s, b in (j.get("bars") or {}).items():
                bars.setdefault(s, []).extend(b)
            token = j.get("next_page_token")
            if not token:
                break

    now = datetime.now().strftime("%m-%d-%Y %H:%M")
    rows = []
    for x in assets:
        sym = x["symbol"]
        base, quote = (sym.split("/") + [""])[:2]
        sn = snaps.get(sym) or {}
        t, q = sn.get("latestTrade") or {}, sn.get("latestQuote") or {}
        day, prev = sn.get("dailyBar") or {}, sn.get("prevDailyBar") or {}
        price = f(t.get("p")) or f(day.get("c"))
        bid, ask = f(q.get("bp")), f(q.get("ap"))
        mid = (bid + ask) / 2 if bid and ask else None
        spread_pct = (ask - bid) / mid * 100 if mid else None
        prev_close = f(prev.get("c"))
        closes = [f(b.get("c")) for b in sorted(bars.get(sym, []), key=lambda b: b["t"]) if f(b.get("c"))]
        def chg(n):
            return rnd((price / closes[-n - 1] - 1) * 100) if price and len(closes) > n else None
        rets = [math.log(closes[i] / closes[i - 1]) for i in range(max(1, len(closes) - 30), len(closes)) if closes[i - 1]]
        vol = statistics.pstdev(rets) * math.sqrt(365) * 100 if len(rets) >= 10 else None
        last30 = sorted(bars.get(sym, []), key=lambda b: b["t"])[-30:]
        min_qty = f(x.get("min_order_size"))
        dvol = (f(day.get("v")) or 0) * (f(day.get("vw")) or price or 0)
        rows.append({
            "symbol": sym,
            "name": x.get("name"),
            "coin": base,
            "priced_in": quote,
            "price": price,
            "price_time": local_time(t.get("t")),
            "bid": bid, "ask": ask, "mid": rnd(mid, 8),
            "bid_size": f(q.get("bs")), "ask_size": f(q.get("as")),
            "spread": rnd(ask - bid, 8) if bid and ask else None,
            "spread_pct": rnd(spread_pct, 3),
            "change_24h_pct": rnd((price / prev_close - 1) * 100) if price and prev_close else None,
            "change_7d_pct": chg(7),
            "change_30d_pct": chg(30),
            "day_open": f(day.get("o")), "day_high": f(day.get("h")), "day_low": f(day.get("l")),
            "day_vwap": f(day.get("vw")), "prev_close": prev_close,
            "high_30d": rnd(max((f(b.get("h")) for b in last30), default=None), 8),
            "low_30d": rnd(min((f(b.get("l")) for b in last30), default=None), 8),
            "volatility_30d_pct": rnd(vol, 1),
            "volume_today": f(day.get("v")),
            "dollar_volume_today": rnd(dvol) if quote == "USD" else None,
            "trades_today": day.get("n"),
            "min_order_size": min_qty,
            "min_order_value": rnd(min_qty * price, 4) if min_qty and price else None,
            "min_trade_increment": f(x.get("min_trade_increment")),
            "price_increment": f(x.get("price_increment")),
            "fee_tier": tier[0],
            "maker_fee_pct": maker,
            "taker_fee_pct": taker,
            "fee_on_100_taker": rnd(100 * taker / 100, 2) if quote == "USD" else None,
            "round_trip_cost_pct": rnd(2 * taker + (spread_pct or 0), 3),
            "fee_paid_in": f"{base} when buying, {quote} when selling",
            "fractionable": x.get("fractionable"),
            "marginable": x.get("marginable"),
            "shortable": x.get("shortable"),
            "tradable": x.get("tradable"),
            "status": x.get("status"),
            "exchange": x.get("exchange"),
            "asset_id": x.get("id"),
            "as_of": now,
        })
    rows.sort(key=lambda r: (r["priced_in"] != "USD", -(r["dollar_volume_today"] or 0), r["coin"]))

    text = "[\n" + ",\n".join(json.dumps(r) for r in rows) + "\n]\n"
    if not a.no_save:
        name = a.output or f"crypto_list_{datetime.now():%Y-%m-%d_%H-%M}"
        if not name.lower().endswith(".json"):
            name += ".json"
        path = name if os.path.dirname(name) else os.path.join(HERE, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        log(f"Saved {len(rows)} pairs to {path}")
    if a.json:
        sys.stdout.write(text)
        return

    def num(v):
        if v is None: return ""
        return f"{v:,.2f}" if v >= 1 else f"{v:.6f}".rstrip("0")
    vtxt = f"${vol30:,.0f} traded in the last 30 days" if vol30 is not None else "tier chosen with --tier" if a.tier else "30-day volume unknown"
    print(f"{len(rows)} crypto pairs you can trade on Alpaca (24/7, cash only, no shorting)")
    print(f"Your fee: tier {tier[0]} ({vtxt}) -> maker {maker:.2f}%, taker {taker:.2f}% of each trade's value\n")
    print(f"  {'Pair':<11} {'Name':<26} {'Price':>13} {'24h %':>8} {'7d %':>8} {'Spread %':>9} {'Today $vol':>13} {'Min order':>14} {'Taker fee':>9}")
    print("  " + " ".join("-" * w for w in (11, 26, 13, 8, 8, 9, 13, 14, 9)))
    for r in rows:
        pc = lambda v: "" if v is None else f"{v:+.2f}%"
        print(f"  {r['symbol']:<11} {(r['name'] or '')[:26]:<26} {num(r['price']):>13} {pc(r['change_24h_pct']):>8} {pc(r['change_7d_pct']):>8} "
              f"{'' if r['spread_pct'] is None else format(r['spread_pct'], '.3f'):>9} "
              f"{'' if r['dollar_volume_today'] is None else format(r['dollar_volume_today'], ',.0f'):>13} "
              f"{'' if r['min_order_size'] is None else format(r['min_order_size'], 'g') + ' ' + r['coin']:>14} {taker:>8.2f}%")
    print("\nNon-USD pairs are priced in the second coin (ETH/BTC is priced in BTC).")
    print("Round-trip cost (in the JSON) = taker fee on the buy + taker fee on the sell + the bid/ask spread.")


if __name__ == "__main__":
    main()
