"""Read-only overview of your Alpaca PAPER account.

Shows: market clock, account balances & P/L, risk/margin, restrictions,
positions, open (queued) orders, recent closed orders, recent activity
(fills, dividends, etc.), portfolio history, account settings, watchlists.

Usage:
    python account_overview.py                 # print summary
    python account_overview.py -o overview     # also save ALL raw data to overview.json
    python account_overview.py --days 90       # portfolio history period (default 30)
    python account_overview.py --json          # print raw JSON only (no summary)
    python account_overview.py --json -o data  # raw JSON to screen and to data.json

This script only READS data. It never places or cancels orders.
Needs APCA_API_KEY_ID and APCA_API_SECRET_KEY set as environment variables.
"""
import argparse
import json
import os
import sys
from datetime import datetime

import requests

BASE = "https://paper-api.alpaca.markets/v2"


# ---------------------------------------------------------------- helpers
def headers():
    key = os.environ.get("APCA_API_KEY_ID")
    secret = os.environ.get("APCA_API_SECRET_KEY")
    if not key or not secret:
        sys.exit("Set APCA_API_KEY_ID and APCA_API_SECRET_KEY first.")
    return {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}


def fetch(h, path, params=None):
    """GET an endpoint. Returns (data, error) so one failure doesn't stop the rest."""
    try:
        r = requests.get(BASE + path, headers=h, params=params, timeout=20)
    except requests.RequestException as e:
        return None, str(e)
    if r.status_code != 200:
        return None, f"{r.status_code}: {r.text[:200]}"
    return r.json(), None


def clean(o):
    """Replace NaN/Infinity (not valid JSON) with null, recursively."""
    import math
    if isinstance(o, float) and (math.isnan(o) or math.isinf(o)):
        return None
    if isinstance(o, dict):
        return {k: clean(v) for k, v in o.items()}
    if isinstance(o, list):
        return [clean(v) for v in o]
    return o


def f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def money(x):
    v = f(x)
    return f"-${abs(v):,.2f}" if v < 0 else f"${v:,.2f}"


def signed(x):
    v = f(x)
    return f"+${v:,.2f}" if v >= 0 else f"-${abs(v):,.2f}"


def pct(x):  # Alpaca gives fractions, e.g. 0.0123 = 1.23%
    return f"{f(x) * 100:+.2f}%"


def when(ts):
    if not ts:
        return ""
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone() \
            .strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return ts[:16]


def section(title):
    print(f"\n{'=' * 72}\n {title}\n{'=' * 72}")


def table(rows, cols):
    """rows: list of dicts; cols: list of (header, key_or_func, width)."""
    if not rows:
        print("  (none)")
        return
    print("  " + " ".join(f"{h:<{w}}" for h, _, w in cols))
    print("  " + " ".join("-" * w for _, _, w in cols))
    for r in rows:
        vals = []
        for _, k, w in cols:
            v = k(r) if callable(k) else r.get(k, "")
            vals.append(f"{str(v if v is not None else ''):<{w}}"[:w])
        print("  " + " ".join(vals))


def err(e):
    if e:
        print(f"  (could not load: {e})")
    return bool(e)


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description="Alpaca paper account overview (read-only).")
    ap.add_argument("-o", "--output", help="save all raw data to this file (.json added)")
    ap.add_argument("--days", type=int, default=30, help="portfolio history days (default 30)")
    ap.add_argument("--json", action="store_true",
                    help="print the raw JSON from Alpaca instead of the summary")
    args = ap.parse_args()
    h = headers()

    raw = {}
    raw["clock"], e_clock = fetch(h, "/clock")
    raw["account"], e_acct = fetch(h, "/account")
    raw["positions"], e_pos = fetch(h, "/positions")
    raw["open_orders"], e_open = fetch(h, "/orders", {"status": "open", "limit": 500,
                                                      "direction": "asc"})
    raw["closed_orders"], e_closed = fetch(h, "/orders", {"status": "closed", "limit": 15,
                                                          "direction": "desc"})
    raw["activities"], e_act = fetch(h, "/account/activities", {"page_size": 20,
                                                                "direction": "desc"})
    raw["portfolio_history"], e_hist = fetch(h, "/account/portfolio/history",
                                             {"period": f"{args.days}D", "timeframe": "1D"})
    raw["configurations"], e_cfg = fetch(h, "/account/configurations")
    raw["watchlists"], e_wl = fetch(h, "/watchlists")
    if e_acct:
        sys.exit(f"Could not load account: {e_acct}")

    # Fill in each watchlist's symbols (the list endpoint doesn't include them)
    for w in raw["watchlists"] or []:
        wd, _ = fetch(h, f"/watchlists/{w['id']}")
        w["assets"] = (wd or {}).get("assets", [])

    # Record any section that failed, so it's visible in the JSON too
    errors = {k: v for k, v in {
        "clock": e_clock, "positions": e_pos, "open_orders": e_open,
        "closed_orders": e_closed, "activities": e_act,
        "portfolio_history": e_hist, "configurations": e_cfg, "watchlists": e_wl,
    }.items() if v}
    if errors:
        raw["errors"] = errors

    if args.json:
        print(json.dumps(clean(raw), indent=2, allow_nan=False))
        if args.output:
            save(raw, args.output)
        return

    a = raw["account"]
    print(f"\nALPACA PAPER ACCOUNT OVERVIEW   (generated {datetime.now():%Y-%m-%d %H:%M})")

    # ---- market clock
    section("MARKET")
    if not err(e_clock):
        c = raw["clock"]
        print(f"  Market is {'OPEN' if c.get('is_open') else 'CLOSED'}")
        print(f"  Next open : {when(c.get('next_open'))}")
        print(f"  Next close: {when(c.get('next_close'))}")

    # ---- account summary
    section("ACCOUNT")
    equity, last_equity = f(a.get("equity")), f(a.get("last_equity"))
    day_pl = equity - last_equity
    day_pct = (day_pl / last_equity) if last_equity else 0
    rows = [
        ("Account number", a.get("account_number")),
        ("Status", a.get("status")),
        ("Opened", when(a.get("created_at"))),
        ("Currency", a.get("currency")),
        ("", ""),
        ("Equity (total value)", money(equity)),
        ("Cash", money(a.get("cash"))),
        ("Long market value", money(a.get("long_market_value"))),
        ("Short market value", money(a.get("short_market_value"))),
        ("Today's P/L", f"{signed(day_pl)}  ({day_pct * 100:+.2f}%)  vs yesterday's close {money(last_equity)}"),
        ("", ""),
        ("Buying power", money(a.get("buying_power"))),
        ("Reg T buying power", money(a.get("regt_buying_power"))),
        ("Day-trading buying power", money(a.get("daytrading_buying_power"))),
        ("Non-marginable buying power", money(a.get("non_marginable_buying_power"))),
        ("Options buying power", money(a.get("options_buying_power"))),
    ]
    for k, v in rows:
        print(f"  {k:<30}{v}" if k else "")

    # ---- risk & restrictions
    section("MARGIN, RISK & RESTRICTIONS")
    for k, v in [
        ("Margin multiplier", f"{a.get('multiplier')}x"),
        ("Initial margin", money(a.get("initial_margin"))),
        ("Maintenance margin", money(a.get("maintenance_margin"))),
        ("SMA", money(a.get("sma"))),
        ("Pattern day trader", a.get("pattern_day_trader")),
        ("Day trades (last 5 days)", a.get("daytrade_count")),
        ("Shorting enabled", a.get("shorting_enabled")),
        ("Options approved level", a.get("options_approved_level")),
        ("Options trading level", a.get("options_trading_level")),
        ("Crypto status", a.get("crypto_status")),
        ("Trading blocked", a.get("trading_blocked")),
        ("Transfers blocked", a.get("transfers_blocked")),
        ("Account blocked", a.get("account_blocked")),
        ("Trade suspended by user", a.get("trade_suspended_by_user")),
    ]:
        print(f"  {k:<30}{v}")

    # ---- positions
    pos = raw["positions"] or []
    section(f"POSITIONS ({len(pos)})")
    if not err(e_pos):
        table(pos, [
            ("Symbol", "symbol", 8),
            ("Side", "side", 5),
            ("Qty", "qty", 8),
            ("Avg cost", lambda p: money(p.get("avg_entry_price")), 11),
            ("Price", lambda p: money(p.get("current_price")), 11),
            ("Mkt value", lambda p: money(p.get("market_value")), 13),
            ("Unreal P/L", lambda p: signed(p.get("unrealized_pl")), 12),
            ("P/L %", lambda p: pct(p.get("unrealized_plpc")), 8),
            ("Today", lambda p: pct(p.get("change_today")), 8),
        ])
        if pos:
            tot_pl = sum(f(p.get("unrealized_pl")) for p in pos)
            tot_mv = sum(f(p.get("market_value")) for p in pos)
            print(f"\n  Total market value {money(tot_mv)}   Total unrealized P/L {signed(tot_pl)}")

    # ---- open orders
    oo = raw["open_orders"] or []
    section(f"OPEN / QUEUED ORDERS ({len(oo)})")
    if not err(e_open):
        table(oo, [
            ("Submitted", lambda o: when(o.get("submitted_at")), 16),
            ("Symbol", "symbol", 8),
            ("Side", "side", 5),
            ("Qty", "qty", 6),
            ("Filled", "filled_qty", 6),
            ("Type", "type", 10),
            ("Limit", lambda o: money(o["limit_price"]) if o.get("limit_price") else "", 10),
            ("Stop", lambda o: money(o["stop_price"]) if o.get("stop_price") else "", 10),
            ("TIF", "time_in_force", 4),
            ("Status", "status", 10),
        ])

    # ---- closed orders
    co = raw["closed_orders"] or []
    section(f"RECENT CLOSED ORDERS (last {len(co)})")
    if not err(e_closed):
        table(co, [
            ("Updated", lambda o: when(o.get("filled_at") or o.get("updated_at")), 16),
            ("Symbol", "symbol", 8),
            ("Side", "side", 5),
            ("Qty", "qty", 6),
            ("Filled", "filled_qty", 6),
            ("Type", "type", 10),
            ("Fill price", lambda o: money(o["filled_avg_price"]) if o.get("filled_avg_price") else "", 11),
            ("Status", "status", 10),
        ])

    # ---- activities
    acts = raw["activities"] or []
    section(f"RECENT ACCOUNT ACTIVITY (last {len(acts)})")
    if not err(e_act):
        table(acts, [
            ("Time", lambda x: when(x.get("transaction_time")) or x.get("date", ""), 16),
            ("Type", "activity_type", 6),
            ("Symbol", "symbol", 8),
            ("Side", "side", 5),
            ("Qty", "qty", 6),
            ("Price", lambda x: money(x["price"]) if x.get("price") else "", 11),
            ("Amount", lambda x: signed(x["net_amount"]) if x.get("net_amount") else "", 12),
        ])
        print("  (FILL = trade fill, DIV = dividend, CSD/CSW = cash deposit/withdrawal, FEE = fee)")

    # ---- portfolio history
    section(f"PORTFOLIO HISTORY (last {args.days} days, daily)")
    if not err(e_hist):
        ph = raw["portfolio_history"] or {}
        eq = [x for x in (ph.get("equity") or []) if x is not None]
        ts = ph.get("timestamp") or []
        if len(eq) >= 2:
            start, end = eq[0], eq[-1]
            chg = end - start
            print(f"  Start equity {money(start)}  ->  Now {money(end)}   "
                  f"Change {signed(chg)} ({(chg / start * 100) if start else 0:+.2f}%)")
            print(f"  High {money(max(eq))}   Low {money(min(eq))}   Base value {money(ph.get('base_value'))}")
            print("  Recent days:")
            pairs = [(t, v) for t, v in zip(ts, ph.get("equity") or []) if v is not None][-7:]
            for t, v in pairs:
                print(f"    {datetime.fromtimestamp(t):%Y-%m-%d}  {money(v)}")
        else:
            print("  (not enough history yet)")

    # ---- configurations
    section("ACCOUNT SETTINGS")
    if not err(e_cfg):
        for k, v in (raw["configurations"] or {}).items():
            print(f"  {k:<30}{v}")

    # ---- watchlists
    wl = raw["watchlists"] or []
    section(f"WATCHLISTS ({len(wl)})")
    if not err(e_wl):
        if not wl:
            print("  (none)")
        for w in wl:
            syms = [x.get("symbol") for x in w.get("assets", [])]
            print(f"  {w.get('name')}: {', '.join(syms) or '(empty)'}")

    print()
    if args.output:
        save(raw, args.output)


def save(raw, name):
    fn = name if name.lower().endswith(".json") else name + ".json"
    with open(fn, "w", encoding="utf-8") as fh:
        json.dump(clean(raw), fh, indent=2, allow_nan=False)
    print(f"Saved all raw data to {os.path.abspath(fn)}", file=sys.stderr)


if __name__ == "__main__":
    main()
