"""
options_chain.py - every option contract for one or more tickers, with quotes, volume,
open interest, implied volatility and greeks, plus a summary per expiration date
(put/call ratios, expected move, max pain).

Uses your Alpaca keys (APCA_API_KEY_ID / APCA_API_SECRET_KEY). On the free plan option
quotes come from the "indicative" feed (about 15 minutes delayed); add --feed opra if
you subscribe to real-time options data.

Examples:
    python options_chain.py NVDA                         # calls and puts, next 8 months
    python options_chain.py NVDA AAPL --months 3         # next 3 months
    python options_chain.py NVDA --days 45               # next 45 days instead of months
    python options_chain.py NVDA --type call             # calls only (put / both)
    python options_chain.py NVDA --near 10               # only strikes within 10% of the price
    python options_chain.py NVDA --min-oi 100 --min-volume 10
    python options_chain.py NVDA --moneyness otm         # only out-of-the-money (itm / atm / otm)
    python options_chain.py --file tick_v.json --months 2
    python options_chain.py NVDA --show 100              # show the 100 most active on screen
    python options_chain.py NVDA --json                  # print the full JSON instead of tables
    python options_chain.py NVDA -o nvda_chain           # choose the file name
    python options_chain.py NVDA --no-quotes             # contracts + open interest only (faster)

Saves options/opt_YYYY-MM-DD_HH-mm_TICKERS.json (one contract per line) and
options/opt_..._summary.json (one row per ticker and expiration).
Read-only: it never places orders. Educational use; not financial advice.
"""
import argparse
import json
import math
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone

import requests

TRADING = "https://paper-api.alpaca.markets/v2"
DATA = "https://data.alpaca.markets"
HERE = os.path.dirname(os.path.abspath(__file__))
TICKER = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def f(x):
    try:
        v = float(x)
        return None if math.isnan(v) or math.isinf(v) else v
    except (TypeError, ValueError):
        return None


def rnd(x, d=2):
    return None if x is None else round(x, d)


def local_time(iso):
    if not iso:
        return None
    try:
        clean = re.sub(r"(\.\d{1,6})\d*", r"\1", iso).replace("Z", "+00:00")    # trim nanoseconds
        return datetime.fromisoformat(clean).astimezone().strftime("%m-%d-%Y %H:%M")
    except ValueError:
        return iso


def mdy(iso_day):
    try:
        return datetime.strptime(iso_day, "%Y-%m-%d").strftime("%m-%d-%Y")
    except (TypeError, ValueError):
        return iso_day


class Alpaca:
    def __init__(self):
        k, s = os.environ.get("APCA_API_KEY_ID"), os.environ.get("APCA_API_SECRET_KEY")
        if not (k and s):
            raise RuntimeError("APCA_API_KEY_ID and APCA_API_SECRET_KEY must be set.")
        self.s = requests.Session()
        self.s.headers.update({"APCA-API-KEY-ID": k, "APCA-API-SECRET-KEY": s})

    def get(self, url, params):
        for attempt in range(4):
            r = self.s.get(url, params=params, timeout=30)
            if r.status_code == 429:
                time.sleep(2 * (attempt + 1)); continue
            if r.status_code >= 400:
                try:
                    msg = r.json().get("message", r.text[:200])
                except ValueError:
                    msg = r.text[:200]
                raise RuntimeError(f"Alpaca returned {r.status_code}: {msg}")
            return r.json()
        raise RuntimeError("Alpaca rate limit: try again in a minute")

    def stock_price(self, sym):
        try:
            j = self.get(f"{DATA}/v2/stocks/trades/latest", {"symbols": sym, "feed": "iex"})
            t = (j.get("trades") or {}).get(sym) or {}
            if t.get("p"):
                return f(t["p"]), t.get("t")
        except RuntimeError:
            pass
        j = self.get(f"{DATA}/v2/stocks/{sym}/bars", {"timeframe": "1Day", "limit": 5, "feed": "iex",
                                                       "start": (date.today() - timedelta(days=10)).isoformat()})
        bars = j.get("bars") or []
        return (f(bars[-1]["c"]), bars[-1]["t"]) if bars else (None, None)

    def contracts(self, sym, start, end, kind):
        out, token = [], None
        while True:
            p = {"underlying_symbols": sym, "status": "active", "expiration_date_gte": start, "expiration_date_lte": end, "limit": 10000}
            if kind != "both":
                p["type"] = kind
            if token:
                p["page_token"] = token
            j = self.get(f"{TRADING}/options/contracts", p)
            out += j.get("option_contracts") or []
            token = j.get("next_page_token")
            if not token:
                return out

    def snapshots(self, sym, start, end, kind, feed, lo=None, hi=None):
        out, token = {}, None
        while True:
            p = {"feed": feed, "limit": 1000, "expiration_date_gte": start, "expiration_date_lte": end}
            if kind != "both":
                p["type"] = kind
            if lo is not None:
                p["strike_price_gte"] = lo
            if hi is not None:
                p["strike_price_lte"] = hi
            if token:
                p["page_token"] = token
            j = self.get(f"{DATA}/v1beta1/options/snapshots/{sym}", p)
            out.update(j.get("snapshots") or {})
            token = j.get("next_page_token")
            if not token:
                return out


def build_rows(sym, price, contracts, snaps, today):
    rows = []
    for c in contracts:
        osym = c.get("symbol")
        kind = c.get("type")
        k = f(c.get("strike_price"))
        exp = c.get("expiration_date")
        s = snaps.get(osym) or {}
        q, t = s.get("latestQuote") or {}, s.get("latestTrade") or {}
        bar, prev = s.get("dailyBar") or {}, s.get("prevDailyBar") or {}
        g = s.get("greeks") or {}
        bid, ask = f(q.get("bp")), f(q.get("ap"))
        mid = (bid + ask) / 2 if bid is not None and ask and ask > 0 else None
        last = f(t.get("p"))
        mark = mid if mid else last if last else f(c.get("close_price"))
        dte = (date.fromisoformat(exp) - today).days if exp else None
        oi = f(c.get("open_interest"))
        vol = f(bar.get("v"))
        intrinsic = None
        if price and k is not None:
            intrinsic = max(0.0, price - k) if kind == "call" else max(0.0, k - price)
        if price and k:
            dist = (k / price - 1) * 100                       # + = strike above price
            otm_pct = dist if kind == "call" else -dist        # + = out of the money
            money = "ATM" if abs(dist) <= 1 else ("OTM" if otm_pct > 0 else "ITM")
        else:
            dist = otm_pct = None
            money = None
        breakeven = None
        if mark is not None and k is not None:
            breakeven = k + mark if kind == "call" else k - mark
        prev_close = f(prev.get("c")) or f(c.get("close_price"))
        rows.append({
            "underlying": sym,
            "symbol": osym,
            "type": kind,
            "strike": k,
            "expiration": mdy(exp),
            "days_to_exp": dte,
            "underlying_price": rnd(price),
            "moneyness": money,
            "pct_from_price": rnd(dist),
            "bid": bid, "ask": ask, "mid": rnd(mid, 3),
            "spread_pct": rnd((ask - bid) / mid * 100, 1) if mid and bid is not None and ask else None,
            "bid_size": q.get("bs"), "ask_size": q.get("as"),
            "last": last, "last_trade_time": local_time(t.get("t")),
            "quote_time": local_time(q.get("t")),
            "volume": int(vol) if vol is not None else 0,
            "open_interest": int(oi) if oi is not None else None,
            "oi_date": mdy(c.get("open_interest_date")),
            "vol_oi_ratio": rnd(vol / oi, 2) if vol and oi else None,
            "day_change_pct": rnd((mark / prev_close - 1) * 100, 1) if mark and prev_close else None,
            "prev_close": prev_close,
            "implied_volatility": rnd(f(s.get("impliedVolatility")) * 100, 1) if f(s.get("impliedVolatility")) is not None else None,
            "delta": rnd(f(g.get("delta")), 4), "gamma": rnd(f(g.get("gamma")), 4), "theta": rnd(f(g.get("theta")), 4),
            "vega": rnd(f(g.get("vega")), 4), "rho": rnd(f(g.get("rho")), 4),
            "intrinsic": rnd(intrinsic), "extrinsic": rnd(mark - intrinsic) if mark is not None and intrinsic is not None else None,
            "breakeven": rnd(breakeven),
            "breakeven_pct": rnd((breakeven / price - 1) * 100) if breakeven and price else None,
            "cost_per_contract": rnd(mark * (f(c.get("size")) or 100)) if mark else None,
            "contract_size": int(f(c.get("size")) or 100),
            "style": c.get("style"),
            "tradable": c.get("tradable"),
            "_exp_iso": exp,
        })
    return rows


def max_pain(rows):
    strikes = sorted({r["strike"] for r in rows if r["strike"] is not None})
    if not strikes:
        return None
    best, best_pay = None, None
    for s in strikes:
        pay = 0.0
        for r in rows:
            oi = r["open_interest"] or 0
            if r["type"] == "call":
                pay += max(0.0, s - r["strike"]) * oi
            else:
                pay += max(0.0, r["strike"] - s) * oi
        if best_pay is None or pay < best_pay:
            best, best_pay = s, pay
    return best


def summarize(sym, price, rows):
    out = []
    by_exp = {}
    for r in rows:
        by_exp.setdefault(r["_exp_iso"], []).append(r)
    for exp in sorted(by_exp):
        rs = by_exp[exp]
        calls = [r for r in rs if r["type"] == "call"]; puts = [r for r in rs if r["type"] == "put"]
        cv, pv = sum(r["volume"] or 0 for r in calls), sum(r["volume"] or 0 for r in puts)
        coi, poi = sum(r["open_interest"] or 0 for r in calls), sum(r["open_interest"] or 0 for r in puts)
        atm_c = min(calls, key=lambda r: abs(r["strike"] - price), default=None) if price else None
        atm_p = min(puts, key=lambda r: abs(r["strike"] - price), default=None) if price else None
        ivs = [r["implied_volatility"] for r in (atm_c, atm_p) if r and r["implied_volatility"] is not None]
        straddle = (atm_c["mid"] or 0) + (atm_p["mid"] or 0) if atm_c and atm_p and atm_c["mid"] and atm_p["mid"] else None
        mp = max_pain(rs) if (coi + poi) else None
        out.append({
            "underlying": sym, "expiration": mdy(exp), "days_to_exp": rs[0]["days_to_exp"], "underlying_price": rnd(price),
            "calls": len(calls), "puts": len(puts),
            "call_volume": cv, "put_volume": pv, "put_call_volume_ratio": rnd(pv / cv, 2) if cv else None,
            "call_open_interest": coi, "put_open_interest": poi, "put_call_oi_ratio": rnd(poi / coi, 2) if coi else None,
            "atm_strike": atm_c["strike"] if atm_c else (atm_p["strike"] if atm_p else None),
            "atm_iv": rnd(sum(ivs) / len(ivs), 1) if ivs else None,
            "expected_move": rnd(straddle), "expected_move_pct": rnd(straddle / price * 100, 1) if straddle and price else None,
            "max_pain": mp, "max_pain_pct": rnd((mp / price - 1) * 100, 1) if mp and price else None,
            "most_active": max(rs, key=lambda r: r["volume"] or 0)["symbol"] if (cv + pv) else None,
        })
    return out


def table(rows, cols):
    if not rows:
        print("  (none)")
        return
    def cell(v):
        if v is None: return ""
        if isinstance(v, float): return f"{v:,.2f}"
        if isinstance(v, int): return f"{v:,}"
        return str(v)
    data = [[cell(r.get(k)) for k, _ in cols] for r in rows]
    w = [max(len(h), *(len(d[i]) for d in data)) for i, (_, h) in enumerate(cols)]
    print("  " + "  ".join(h.ljust(w[i]) for i, (_, h) in enumerate(cols)))
    print("  " + "  ".join("-" * x for x in w))
    for d in data:
        print("  " + "  ".join(v.rjust(w[i]) if v[:1].isdigit() or v[:1] in "-$" else v.ljust(w[i]) for i, v in enumerate(d)))


def read_tickers(path):
    with open(path, "rb") as fh:
        raw = fh.read()
    text = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8-sig")
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            data = next((v for v in data.values() if isinstance(v, list)), list(data))
        return [(x if isinstance(x, str) else x.get("symbol") or x.get("ticker") or "") for x in data]
    except ValueError:
        return re.split(r"[\s,;]+", text)


def main():
    ap = argparse.ArgumentParser(description="Option chains with quotes, greeks and a per-expiration summary.",
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__.split("Examples:")[1])
    ap.add_argument("tickers", nargs="*", help="e.g. NVDA AAPL")
    ap.add_argument("--file", help="ticker file (JSON list, scan output, or comma separated)")
    ap.add_argument("--months", type=float, default=8, help="expirations up to this many months out (default 8)")
    ap.add_argument("--days", type=int, help="expirations up to this many days out (overrides --months)")
    ap.add_argument("--min-days", type=int, default=0, help="skip expirations sooner than this many days")
    ap.add_argument("--type", choices=["call", "put", "both"], default="both", help="calls, puts or both (default both)")
    ap.add_argument("--near", type=float, help="only strikes within this %% of the stock price, e.g. 15")
    ap.add_argument("--moneyness", choices=["itm", "atm", "otm", "all"], default="all")
    ap.add_argument("--min-oi", type=int, default=0, help="minimum open interest")
    ap.add_argument("--min-volume", type=int, default=0, help="minimum volume today")
    ap.add_argument("--feed", choices=["indicative", "opra"], default="indicative", help="quote feed (opra needs a paid plan)")
    ap.add_argument("--no-quotes", action="store_true", help="skip quotes/greeks (contracts and open interest only)")
    ap.add_argument("--show", type=int, default=25, help="contracts to list on screen, most active first (default 25; 0 = none)")
    ap.add_argument("--json", action="store_true", help="print the full JSON on screen instead of tables")
    ap.add_argument("-o", "--output", help="file name (saved in options/); default opt_YYYY-MM-DD_HH-mm_TICKERS.json")
    a = ap.parse_args()

    tickers = [t.upper() for t in a.tickers]
    if a.file:
        tickers += [str(t).strip().upper() for t in read_tickers(a.file)]
    tickers = list(dict.fromkeys(t for t in tickers if t))
    bad = [t for t in tickers if not TICKER.match(t)]
    if bad:
        ap.error(f"not a valid stock ticker: {', '.join(bad)}")
    if not tickers:
        ap.error("give at least one ticker (or --file)")
    if len(tickers) > 100:
        ap.error("at most 100 tickers at a time")

    today = date.today()
    horizon = today + timedelta(days=a.days if a.days else round(a.months * 30.44))
    start = (today + timedelta(days=a.min_days)).isoformat()
    end = horizon.isoformat()
    alp = Alpaca()
    log(f"Option chains for {', '.join(tickers)}: {a.type}, expiring {mdy(start)} to {mdy(end)}")

    all_rows, all_sum, missing = [], [], []
    for sym in tickers:
        price, ptime = alp.stock_price(sym)
        if price is None:
            log(f"  {sym}: no stock price found")
        contracts = alp.contracts(sym, start, end, a.type)
        if not contracts:
            log(f"  {sym}: no option contracts in that date range"); missing.append(sym); continue
        lo = hi = None
        if a.near and price:
            lo, hi = round(price * (1 - a.near / 100), 2), round(price * (1 + a.near / 100), 2)
            contracts = [c for c in contracts if lo <= (f(c.get("strike_price")) or 0) <= hi]
        snaps = {}
        if not a.no_quotes:
            try:
                snaps = alp.snapshots(sym, start, end, a.type, a.feed, lo, hi)
            except RuntimeError as e:
                if a.feed == "opra":
                    log(f"  {sym}: OPRA feed refused ({e}); using the indicative feed")
                    snaps = alp.snapshots(sym, start, end, a.type, "indicative", lo, hi)
                else:
                    log(f"  {sym}: no quotes ({e})")
        rows = build_rows(sym, price, contracts, snaps, today)
        summary = summarize(sym, price, rows)       # summary uses the whole chain, before filters
        if a.moneyness != "all":
            rows = [r for r in rows if r["moneyness"] == a.moneyness.upper()]
        if a.min_oi:
            rows = [r for r in rows if (r["open_interest"] or 0) >= a.min_oi]
        if a.min_volume:
            rows = [r for r in rows if (r["volume"] or 0) >= a.min_volume]
        rows.sort(key=lambda r: (r["_exp_iso"], r["type"], r["strike"] or 0))
        exps = len({r["_exp_iso"] for r in rows})
        log(f"  {sym}: price {price}, {len(contracts)} contracts, {len(snaps)} quotes, {len(rows)} kept, {exps} expirations")
        all_rows += rows; all_sum += summary

    for r in all_rows:
        r.pop("_exp_iso", None)

    # ---- save
    if a.output:
        base = a.output[:-5] if a.output.lower().endswith(".json") else a.output
    else:
        tag = "-".join(tickers[:4]) + (f"+{len(tickers) - 4}" if len(tickers) > 4 else "")
        base = f"opt_{datetime.now():%Y-%m-%d_%H-%M}_{tag}"
    if not os.path.dirname(base):
        os.makedirs(os.path.join(HERE, "options"), exist_ok=True)
        base = os.path.join(HERE, "options", base)
    dump = lambda data: "[\n" + ",\n".join(json.dumps(r) for r in data) + "\n]\n"
    with open(base + ".json", "w", encoding="utf-8") as fh:
        fh.write(dump(all_rows))
    with open(base + "_summary.json", "w", encoding="utf-8") as fh:
        fh.write(dump(all_sum))
    shown = os.path.relpath(base, HERE).replace("\\", "/")
    log(f"Saved {len(all_rows)} contracts to {shown}.json and {len(all_sum)} expiration summaries to {shown}_summary.json")

    # ---- screen
    if a.json:
        sys.stdout.write(dump(all_rows))
        return
    for sym in tickers:
        srows = [s for s in all_sum if s["underlying"] == sym]
        if not srows:
            continue
        print(f"\n{sym}  price ${srows[0]['underlying_price']}  —  by expiration")
        table(srows, [("expiration", "Expires"), ("days_to_exp", "Days"), ("calls", "Calls"), ("puts", "Puts"),
                      ("call_volume", "Call vol"), ("put_volume", "Put vol"), ("put_call_volume_ratio", "P/C vol"),
                      ("call_open_interest", "Call OI"), ("put_open_interest", "Put OI"), ("put_call_oi_ratio", "P/C OI"),
                      ("atm_iv", "ATM IV%"), ("expected_move", "Exp move $"), ("expected_move_pct", "Exp move %"), ("max_pain", "Max pain")])
        crow = [r for r in all_rows if r["underlying"] == sym]
        if a.show and crow:
            top = sorted(crow, key=lambda r: (r["volume"] or 0, r["open_interest"] or 0), reverse=True)[:a.show]
            print(f"\n{sym}  most active {len(top)} of {len(crow)} contracts (all of them are in the file)")
            table(top, [("expiration", "Expires"), ("type", "Type"), ("strike", "Strike"), ("moneyness", "Money"), ("bid", "Bid"),
                        ("ask", "Ask"), ("last", "Last"), ("volume", "Volume"), ("open_interest", "OI"), ("implied_volatility", "IV%"),
                        ("delta", "Delta"), ("theta", "Theta"), ("breakeven", "Breakeven"), ("symbol", "Contract")])
    if missing:
        print(f"\nNo options found for: {', '.join(missing)}")
    print(f"\nSaved to {shown}.json (every contract) and {shown}_summary.json")
    print("P/C = put/call ratio (above 1 = more puts). Expected move = at-the-money straddle price. "
          "Max pain = strike where option holders lose the most at expiration. Not financial advice.")


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        main()
    except RuntimeError as e:
        sys.exit(f"Error: {e}")
