"""
ipolist.py - IPOs that should start trading in the next N days (US: NYSE, Nasdaq, NYSE American).

Data: Nasdaq's public IPO calendar (free, no key). Alpaca is used (if your keys are set)
for the real trading calendar (holidays), whether Alpaca already lists the symbol, and the
current price of recent IPOs.

How IPO timing works: a deal "prices" on the evening of its expected price date and the
shares usually start trading the NEXT trading morning. Dates on the calendar often slip
or get postponed, so treat them as estimates.

Examples:
    python ipolist.py                       # IPOs expected in the next 14 days
    python ipolist.py 30                    # next 30 days
    python ipolist.py 7 --recent 30         # also show IPOs that started trading in the last 30 days
    python ipolist.py 30 --min-size 100     # only deals raising $100M or more
    python ipolist.py 30 --filed            # also list companies that only filed paperwork (no date yet)
    python ipolist.py 14 --details          # add underwriters, employees, description... (slower)
    python ipolist.py 14 --json             # raw JSON, one IPO per line
    python ipolist.py 14 -o ipos            # also save to ipos.json
"""
import argparse
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta

import requests

NASDAQ = "https://api.nasdaq.com/api/ipo"
TRADING = "https://paper-api.alpaca.markets/v2"
DATA = "https://data.alpaca.markets/v2/stocks"
HEADERS = {   # Nasdaq refuses requests that don't look like a browser
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": "https://www.nasdaq.com",
    "Referer": "https://www.nasdaq.com/",
}
LOCKUP_DAYS = 180


def log(msg):
    print(msg, file=sys.stderr, flush=True)


# ---------- small parsers (Nasdaq returns everything as text) ----------
def money(s):
    """'$80,000,000' -> 80000000.0"""
    if s in (None, "", "N/A", "--"):
        return None
    try:
        return float(re.sub(r"[^\d.]", "", str(s)) or "x")
    except ValueError:
        return None


def price_range(s):
    """'14.00-16.00' -> (14.0, 16.0); '10.00' -> (10.0, 10.0)"""
    nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", str(s or ""))]
    if not nums:
        return None, None
    return min(nums), max(nums)


def parse_day(s):
    """'12/04/2026' or '2026-12-04' -> date"""
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m-%d-%Y"):
        try:
            return datetime.strptime(str(s).strip()[:10], fmt).date()
        except (ValueError, TypeError):
            pass
    return None


def mdy(d):
    return d.strftime("%m-%d-%Y") if d else None


def pick(row, *keys):
    for k in keys:
        if row.get(k) not in (None, ""):
            return row[k]
    return None


# ---------- Nasdaq ----------
class Nasdaq:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update(HEADERS)

    def get(self, url, params=None):
        for attempt in range(3):
            try:
                r = self.s.get(url, params=params, timeout=20)
                if r.status_code == 200:
                    return r.json().get("data") or {}
                log(f"  Nasdaq returned {r.status_code}, retrying...")
            except (requests.RequestException, ValueError) as e:
                log(f"  Nasdaq request failed ({e.__class__.__name__}), retrying...")
            time.sleep(1.5 * (attempt + 1))
        raise RuntimeError(f"Could not get data from Nasdaq ({url}). Try again in a minute.")

    def month(self, ym):
        d = self.get(f"{NASDAQ}/calendar", {"date": ym})
        def rows(node, *path):
            for p in path:
                node = (node or {}).get(p) if isinstance(node, dict) else None
            return node if isinstance(node, list) else []
        return {
            "upcoming": rows(d, "upcoming", "upcomingTable", "rows"),
            "priced": rows(d, "priced", "rows"),
            "filed": rows(d, "filed", "rows"),
            "withdrawn": rows(d, "withdrawn", "rows"),
        }

    def details(self, deal_id):
        """Flatten the deal overview page into {label: value}."""
        d = self.get(f"{NASDAQ}/overview/", {"dealId": deal_id})
        out = {}
        def walk(node):
            if isinstance(node, dict):
                if "label" in node and "value" in node and isinstance(node["label"], str):
                    v = node["value"]
                    if v not in (None, "", "N/A"):
                        out[node["label"].strip().rstrip(":")] = v.strip() if isinstance(v, str) else v
                else:
                    for v in node.values():
                        walk(v)
            elif isinstance(node, list):
                for v in node:
                    walk(v)
        walk(d)
        return out


# ---------- Alpaca (optional) ----------
class Alpaca:
    def __init__(self):
        k, s = os.environ.get("APCA_API_KEY_ID"), os.environ.get("APCA_API_SECRET_KEY")
        self.ok = bool(k and s)
        self.h = {"APCA-API-KEY-ID": k or "", "APCA-API-SECRET-KEY": s or ""}

    def trading_days(self, start, end):
        if not self.ok:
            return None
        try:
            r = requests.get(f"{TRADING}/calendar", headers=self.h, timeout=15,
                             params={"start": start.isoformat(), "end": end.isoformat()})
            r.raise_for_status()
            return sorted(parse_day(x["date"]) for x in r.json())
        except Exception as e:
            log(f"  (Alpaca calendar unavailable: {e}; skipping weekends only)")
            return None

    def asset(self, sym):
        if not self.ok:
            return None
        try:
            r = requests.get(f"{TRADING}/assets/{sym}", headers=self.h, timeout=15)
            if r.status_code == 404:
                return {"listed": False}
            r.raise_for_status()
            a = r.json()
            return {"listed": True, "tradable": a.get("tradable"), "status": a.get("status"),
                    "exchange": a.get("exchange"), "shortable": a.get("shortable"),
                    "fractionable": a.get("fractionable")}
        except Exception:
            return None

    def prices(self, syms):
        """Latest trade (IEX, free plan) for each symbol."""
        if not self.ok or not syms:
            return {}
        try:
            r = requests.get(f"{DATA}/trades/latest", headers=self.h, timeout=20,
                             params={"symbols": ",".join(syms), "feed": "iex"})
            r.raise_for_status()
            return {s: t.get("p") for s, t in (r.json().get("trades") or {}).items()}
        except Exception as e:
            log(f"  (Alpaca prices unavailable: {e})")
            return {}

    def first_bar(self, sym, since):
        """First daily bar on/after `since`: the real first trading day, open and close."""
        if not self.ok:
            return None
        try:
            end = (datetime.utcnow() - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
            r = requests.get(f"{DATA}/{sym}/bars", headers=self.h, timeout=20,
                             params={"timeframe": "1Day", "start": since.isoformat(), "end": end,
                                     "limit": 1, "feed": "sip", "adjustment": "split"})
            r.raise_for_status()
            bars = r.json().get("bars") or []
            return bars[0] if bars else None
        except Exception:
            return None


def next_trading_day(d, days):
    """The first trading day after d (falls back to skipping weekends)."""
    if days:
        for t in days:
            if t > d:
                return t
    t = d + timedelta(days=1)
    while t.weekday() >= 5:
        t += timedelta(days=1)
    return t


def months_between(a, b):
    out, y, m = [], a.year, a.month
    while (y, m) <= (b.year, b.month):
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


# ---------- build rows ----------
def base_row(r, status):
    lo, hi = price_range(pick(r, "proposedSharePrice", "sharePrice"))
    shares = money(pick(r, "sharesOffered"))
    size = money(pick(r, "dollarValueOfSharesOffered"))
    if size is None and shares and hi:
        size = shares * (lo + hi) / 2
    deal = pick(r, "dealID", "dealId")
    return {
        "symbol": (pick(r, "proposedTickerSymbol", "symbol") or "").strip().upper() or None,
        "company": (pick(r, "companyName") or "").strip(),
        "exchange": pick(r, "proposedExchange", "exchange"),
        "status": status,
        "price_low": lo, "price_high": hi,
        "price_mid": round((lo + hi) / 2, 2) if lo is not None else None,
        "shares_offered": int(shares) if shares else None,
        "deal_size_usd": round(size) if size else None,
        "deal_size_m": round(size / 1e6, 1) if size else None,
        "deal_id": deal,
        "nasdaq_url": f"https://www.nasdaq.com/market-activity/ipos/overview?dealId={deal}" if deal else None,
    }


def size_note(m):
    if m is None:
        return "deal size unknown"
    if m >= 500:
        return "large deal (well known, usually more liquid)"
    if m >= 100:
        return "mid-size deal"
    if m >= 25:
        return "small deal (can be very volatile)"
    return "micro deal (thin trading, very volatile, often OTC-like behavior)"


def main():
    ap = argparse.ArgumentParser(description="List IPOs expected to start trading in the next N days.",
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__.split("Examples:")[1])
    ap.add_argument("days", nargs="?", type=int, default=14, help="look ahead this many days (default 14)")
    ap.add_argument("--recent", type=int, default=0, metavar="N",
                    help="also list IPOs that started trading in the last N days, with performance since the IPO")
    ap.add_argument("--filed", action="store_true", help="also list companies that filed to go public but have no date yet")
    ap.add_argument("--min-size", type=float, default=0, metavar="$M", help="skip deals smaller than this many $ millions")
    ap.add_argument("--exchange", help="only this exchange, e.g. NASDAQ or NYSE")
    ap.add_argument("--details", action="store_true", help="add underwriters, employees, description etc. (one extra request per IPO)")
    ap.add_argument("--json", action="store_true", help="print raw JSON (one IPO per line) instead of a table")
    ap.add_argument("-o", "--output", help="also save the results to this .json file")
    a = ap.parse_args()
    if a.days < 0 or a.days > 120:
        sys.exit("days must be between 0 and 120")

    today = date.today()
    horizon = today + timedelta(days=a.days)
    back = today - timedelta(days=a.recent) if a.recent else today
    nas, alp = Nasdaq(), Alpaca()
    if not alp.ok:
        log("Note: APCA_API_KEY_ID / APCA_API_SECRET_KEY not set; skipping Alpaca checks and recent-IPO prices.")

    tdays = alp.trading_days(back - timedelta(days=7), horizon + timedelta(days=10))
    log(f"Reading the Nasdaq IPO calendar for {', '.join(months_between(back, horizon))}...")
    cal = {"upcoming": [], "priced": [], "filed": [], "withdrawn": []}
    for ym in months_between(back, horizon):
        for k, v in nas.month(ym).items():
            cal[k].extend(v)

    out, seen = [], set()

    # upcoming deals: expected to price soon
    for r in cal["upcoming"]:
        row = base_row(r, "upcoming")
        pd = parse_day(pick(r, "expectedPriceDate"))
        if not pd:
            continue
        ft = next_trading_day(pd, tdays)
        if not (today <= ft <= horizon) and not (today <= pd <= horizon):
            continue
        row.update({"expected_price_date": mdy(pd), "expected_first_trade": mdy(ft),
                    "days_until_trading": (ft - today).days})
        out.append(row)

    # priced deals: already priced; trading tomorrow (upcoming window) or already trading (recent window)
    recent = []
    for r in cal["priced"]:
        row = base_row(r, "priced")
        pd = parse_day(pick(r, "pricedDate", "expectedPriceDate"))
        if not pd:
            continue
        ft = next_trading_day(pd, tdays)
        row.update({"ipo_price": row["price_high"] if row["price_low"] == row["price_high"] else row["price_mid"],
                    "priced_date": mdy(pd), "expected_first_trade": mdy(ft),
                    "days_until_trading": (ft - today).days,
                    "deal_status": pick(r, "dealStatus")})
        if ft >= today and ft <= horizon:
            row["status"] = "priced - trading soon"
            out.append(row)
        elif a.recent and back <= ft < today:
            row["status"] = "recently listed"
            row["_first_trade"] = ft
            recent.append(row)

    # filed only (no date yet)
    filed = []
    if a.filed:
        for r in cal["filed"]:
            row = base_row(r, "filed")
            row["filed_date"] = mdy(parse_day(pick(r, "filedDate")))
            filed.append(row)

    rows = out + recent + filed
    # filters + de-dup
    keep = []
    for row in rows:
        key = (row["symbol"] or row["company"], row["status"])
        if key in seen:
            continue
        seen.add(key)
        if a.min_size and (row["deal_size_m"] or 0) < a.min_size:
            continue
        if a.exchange and a.exchange.upper() not in str(row["exchange"] or "").upper():
            continue
        keep.append(row)
    rows = keep

    # Alpaca: is it listed yet, and how are recent ones doing?
    if alp.ok:
        log(f"Checking {len(rows)} symbols on Alpaca...")
        for row in rows:
            if row["symbol"]:
                info = alp.asset(row["symbol"])
                if info is not None:
                    row["alpaca_listed"] = info["listed"]
                    row["alpaca_tradable"] = bool(info.get("tradable"))
                    if info.get("listed"):
                        row["alpaca_shortable"] = info.get("shortable")
        rec = [r for r in rows if r["status"] == "recently listed" and r["symbol"]]
        px = alp.prices([r["symbol"] for r in rec])
        for row in rec:
            ipo = row.get("ipo_price")
            bar = alp.first_bar(row["symbol"], row["_first_trade"] - timedelta(days=1))
            if bar:
                row["first_day_open"] = bar.get("o")
                row["first_day_close"] = bar.get("c")
                if ipo:
                    row["first_day_pop_pct"] = round((bar["c"] / ipo - 1) * 100, 2)
                    row["open_vs_ipo_pct"] = round((bar["o"] / ipo - 1) * 100, 2)
            cur = px.get(row["symbol"])
            if cur:
                row["current_price"] = cur
                if ipo:
                    row["return_since_ipo_pct"] = round((cur / ipo - 1) * 100, 2)
                if bar:
                    row["return_since_first_close_pct"] = round((cur / bar["c"] - 1) * 100, 2)

    for row in rows:
        ft = row.pop("_first_trade", None) or parse_day((row.get("expected_first_trade") or "").replace("-", "/"))
        if ft and row["status"] != "filed":
            row["lockup_expires_est"] = mdy(ft + timedelta(days=LOCKUP_DAYS))
        row["size_note"] = size_note(row["deal_size_m"])

    if a.details:
        log(f"Getting deal details for {len(rows)} IPOs...")
        for row in rows:
            if row.get("deal_id"):
                try:
                    row["details"] = nas.details(row["deal_id"])
                except RuntimeError as e:
                    row["details_error"] = str(e)
                time.sleep(0.3)

    order = {"priced - trading soon": 0, "upcoming": 1, "recently listed": 2, "filed": 3}
    rows.sort(key=lambda r: (order.get(r["status"], 9), r.get("days_until_trading") if r.get("days_until_trading") is not None else 999,
                             -(r["deal_size_m"] or 0)))

    if a.output:
        path = a.output if a.output.lower().endswith(".json") else a.output + ".json"
        with open(path, "w", encoding="utf-8") as f:
            f.write("[\n" + ",\n".join(json.dumps(r) for r in rows) + "\n]\n")
        log(f"Saved {len(rows)} IPOs to {path}")

    if a.json:
        print("[\n" + ",\n".join(json.dumps(r) for r in rows) + "\n]")
        return

    # ---------- readable table ----------
    def show(title, items, cols):
        print(f"\n{title} ({len(items)})")
        if not items:
            print("  none")
            return
        widths = [max(len(h), *(len(str(f(r))) for r in items)) for h, f in cols]
        print("  " + "  ".join(h.ljust(w) for (h, _), w in zip(cols, widths)))
        print("  " + "  ".join("-" * w for w in widths))
        for r in items:
            print("  " + "  ".join(str(f(r)).ljust(w) for (_, f), w in zip(cols, widths)))

    rng = lambda r: "" if r["price_low"] is None else (f"${r['price_low']:.2f}" if r["price_low"] == r["price_high"] else f"${r['price_low']:.2f}-{r['price_high']:.2f}")
    size = lambda r: "" if r["deal_size_m"] is None else f"${r['deal_size_m']:,.0f}M"
    alpaca = lambda r: "" if "alpaca_listed" not in r else ("tradable" if r.get("alpaca_tradable") else "listed" if r["alpaca_listed"] else "not yet")
    pct = lambda v: "" if v is None else f"{v:+.1f}%"
    name = lambda r: (r["company"][:34] + "..") if len(r["company"]) > 36 else r["company"]

    soon = [r for r in rows if r["status"] in ("priced - trading soon", "upcoming")]
    print(f"IPOs expected to start trading {mdy(today)} to {mdy(horizon)}  (dates are estimates and often slip)")
    show("Coming up", soon, [
        ("First trade", lambda r: r.get("expected_first_trade") or ""),
        ("In", lambda r: f"{r['days_until_trading']}d"),
        ("Symbol", lambda r: r["symbol"] or "?"),
        ("Company", name),
        ("Exch", lambda r: r["exchange"] or ""),
        ("Price", lambda r: f"${r['ipo_price']:.2f} (priced)" if r.get("ipo_price") else rng(r)),
        ("Shares", lambda r: f"{r['shares_offered']:,}" if r["shares_offered"] else ""),
        ("Raising", size),
        ("Alpaca", alpaca),
    ])
    if a.recent:
        show(f"Started trading in the last {a.recent} days", [r for r in rows if r["status"] == "recently listed"], [
            ("First trade", lambda r: r.get("expected_first_trade") or ""),
            ("Symbol", lambda r: r["symbol"] or "?"),
            ("Company", name),
            ("IPO $", lambda r: f"${r['ipo_price']:.2f}" if r.get("ipo_price") else ""),
            ("Day-1 close", lambda r: f"${r['first_day_close']:.2f}" if r.get("first_day_close") else ""),
            ("Day-1 pop", lambda r: pct(r.get("first_day_pop_pct"))),
            ("Now", lambda r: f"${r['current_price']:.2f}" if r.get("current_price") else ""),
            ("Since IPO", lambda r: pct(r.get("return_since_ipo_pct"))),
            ("Since day-1", lambda r: pct(r.get("return_since_first_close_pct"))),
            ("Raised", size),
        ])
    if a.filed:
        show("Filed, no date yet", [r for r in rows if r["status"] == "filed"], [
            ("Filed", lambda r: r.get("filed_date") or ""),
            ("Symbol", lambda r: r["symbol"] or "?"),
            ("Company", name),
            ("Raising", size),
        ])
    if a.details:
        for r in rows:
            d = r.get("details") or {}
            if d:
                print(f"\n{r['symbol'] or r['company']} details:")
                for k, v in list(d.items())[:20]:
                    print(f"  {k}: {str(v)[:160]}")
    print("\nTips: IPOs usually open well above or below the offer price and can swing wildly for days."
          "\nInsiders can usually start selling when the ~180-day lockup ends (lockup_expires_est in the JSON)."
          "\nUse --json or -o for every field.  Educational only, not financial advice.")


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as e:
        sys.exit(f"Error: {e}")
