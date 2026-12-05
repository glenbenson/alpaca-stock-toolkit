"""Breakout scanner: an EARLY WARNING list and a BREAKOUT CONFIRMATION list.

Early warning (setups that may be about to break out) scores each stock 0-100 on:
  - Accumulation:   Chaikin Money Flow, up-day vs down-day volume, On-Balance Volume highs
  - Tightening:     shrinking daily range (ATR 10 vs 50), Bollinger Band width at a low,
                    narrowest range in 7 days (NR7), and (by default) volume drying up in the base
  Setups must have an accumulation score of at least 50 (--min-accum) and a tightening score
  of at least 60 (--min-tight), so stocks under selling pressure or with widening ranges are
  dropped. Every row also says whether the market (SPY) is above its 50-day average
  (market_ok); --skip-weak-market returns nothing when it isn't. --vol-mode rising rewards building volume instead.
  - Rel. strength:  performance rank vs all scanned stocks, and the stock/SPY line
  - Insider buying: bonus for recent unplanned open-market insider purchases (SEC Form 4)
  and keeps stocks in an uptrend that are within a few % of their resistance (pivot).

Breakout confirmation finds stocks that closed above resistance on heavy volume, and
reports the stock's early-warning score from the day BEFORE the breakout (grade A/B/C).

Each run is saved as bo_YYYY-MM-DD_HH-mm_scan.json (local date/time of the scan) in the
breakouts sub folder, e.g. bo_2026-11-29_10-56_scan.json, and json_viewer.html opens the newest one.

Usage (defaults: $5-$100, $10M+/day, resistance = top of the last 15-day range):
    python breakout_scan.py                          # both scanners, whole market, auto-named file
    python breakout_scan.py -o my_list               # save to my_list.json instead
    python breakout_scan.py --mode early             # early warning only
    python breakout_scan.py --mode breakout --min-rvol 2 --within 3
    python breakout_scan.py --symbols NVDA AMD SNDK  # only these stocks
    python breakout_scan.py --file tick_v.json       # tickers from a file
    python breakout_scan.py -h                       # every parameter

Needs APCA_API_KEY_ID / APCA_API_SECRET_KEY, and SEC_USER_AGENT ("Your Name you@example.com")
for the insider check (skipped with a warning if missing). Read-only: never places orders.
Output: one valid JSON array, one stock per line; each has "scanner": "early" or "breakout".
"""
import argparse
import json
import math
import os
import re
import statistics
import sys
import time
from datetime import date, datetime, timedelta, timezone

import volatility_screen as vs          # Alpaca client, universe, pre-filter, daily bars

HERE = os.path.dirname(os.path.abspath(__file__))
MIN_BARS = 260                          # ~1 year + room for the 12-month RS calculation


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def lin(x, lo, hi):
    """Map x linearly so lo -> 0 and hi -> 100 (works when hi < lo too), clamped."""
    if x is None or hi == lo:
        return 0.0
    return max(0.0, min(100.0, (x - lo) / (hi - lo) * 100))


def fmt_day(d):
    try:
        return datetime.strptime(d[:10], "%Y-%m-%d").strftime("%m-%d-%Y 00:00")
    except (ValueError, TypeError):
        return d


def drop_unfinished_bar(rows):
    """Remove today's daily bar if the session hasn't finished. A daily bar's timestamp is
    midnight Eastern of its day, so the 4:00 pm close is 16 hours later; we wait until 16:15."""
    if not rows:
        return rows
    t = datetime.strptime(rows[-1]["t"][:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    if datetime.now(timezone.utc) < t + timedelta(hours=16, minutes=15):
        return rows[:-1]
    return rows


# ------------------------------------------------------------------ indicators
def metrics(rows, spy_by_date, e, base_days):
    """Indicators using bars rows[:e] only (so we can look 'as of' an earlier day)."""
    r = rows[:e]
    if len(r) < MIN_BARS:
        return None
    c = [x["c"] for x in r]; h = [x["h"] for x in r]; l = [x["l"] for x in r]; v = [x["v"] for x in r]
    n = len(c)

    def sma(k):
        return sum(c[-k:]) / k

    def atr(k):
        trs = [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])) for i in range(n - k, n)]
        return sum(trs) / k

    # Accumulation
    clv = [((c[i] - l[i]) - (h[i] - c[i])) / (h[i] - l[i]) if h[i] > l[i] else 0.0 for i in range(n)]
    v20 = sum(v[-20:])
    cmf20 = sum(clv[i] * v[i] for i in range(n - 20, n)) / v20 if v20 else 0.0
    upv = sum(v[i] for i in range(n - 50, n) if c[i] > c[i - 1])
    dnv = sum(v[i] for i in range(n - 50, n) if c[i] < c[i - 1])
    udvr = upv / dnv if dnv else 3.0
    obv = [0.0]
    for i in range(1, n):
        obv.append(obv[-1] + (v[i] if c[i] > c[i - 1] else -v[i] if c[i] < c[i - 1] else 0))
    obv_high = obv[-1] >= max(obv[-50:])

    # Tightening
    atr_ratio = atr(10) / atr(50) if atr(50) else 1.0
    bbw = []
    for i in range(n - 120, n):
        win = c[i - 19:i + 1]
        m = sum(win) / 20
        bbw.append(4 * statistics.pstdev(win) / m if m else 0)
    bbw_pct = sum(1 for x in bbw if x <= bbw[-1]) / len(bbw) * 100     # 0 = tightest in 6 months
    ranges = [h[i] - l[i] for i in range(n - 7, n)]
    nr7 = ranges[-1] <= min(ranges)
    range10 = (max(h[-10:]) - min(l[-10:])) / c[-1] * 100

    # Relative strength
    def perf(k):
        return c[-1] / c[-1 - k] - 1
    rs_raw = 0.4 * perf(63) + 0.2 * perf(126) + 0.2 * perf(189) + 0.2 * perf(252)
    spy = [spy_by_date.get(x["t"][:10]) for x in r]
    rs_line = [ci / si if si else None for ci, si in zip(c, spy)]
    rs_recent = [x for x in rs_line[-50:] if x]
    rs_new_high = bool(rs_recent) and rs_line[-1] is not None and rs_line[-1] >= max(rs_recent)
    rs_change = (rs_line[-1] / rs_line[-64] - 1) if rs_line[-1] and rs_line[-64] else None

    sma50, sma200 = sma(50), sma(200)
    pivot = max(h[-base_days - 1:-1])     # top of the range BEFORE today; above it = breakout

    # Stacked moving averages: price > 10 EMA > 21 EMA > 50 SMA > 200 SMA, with the 50 and 200 rising
    def ema(k):
        e_ = sum(c[:k]) / k
        a_ = 2 / (k + 1)
        for x in c[k:]:
            e_ = x * a_ + e_ * (1 - a_)
        return e_
    ema10, ema21 = ema(10), ema(21)
    sma50_prev = sum(c[-70:-20]) / 50
    sma200_prev = sum(c[-220:-20]) / 200 if n >= 220 else sma200
    stack_checks = [c[-1] > ema10, ema10 > ema21, ema21 > sma50, sma50 > sma200, sma50 > sma50_prev, sma200 > sma200_prev]

    # Pocket pivots: an up day whose volume beats every down day's volume in the 10 days before it
    pp_days = []
    for i in range(n - 10, n):
        downs = [v[j] for j in range(i - 10, i) if c[j] < c[j - 1]]
        if c[i] > c[i - 1] and downs and v[i] > max(downs):
            pp_days.append(r[i]["t"][:10])

    # Average daily range: typical high-to-low move as a % of price, last 20 days
    adr = sum((h[i] / l[i] - 1) * 100 for i in range(n - 20, n) if l[i]) / 20

    # Volatility contraction (VCP): pullbacks inside the base, each shallower than the one before
    win = 60
    pivots = [i for i in range(n - win, n - 3) if h[i] == max(h[max(0, i - 3):i + 4])]
    top = max(range(n - win, n), key=lambda i: h[i])
    pivots = [i for i in pivots if i >= top]
    depths = []
    for k_, i in enumerate(pivots):
        nxt = pivots[k_ + 1] if k_ + 1 < len(pivots) else n
        low_ = min(l[i + 1:nxt]) if nxt > i + 1 else l[i]
        d_ = (h[i] - low_) / h[i] * 100
        if d_ >= 1.5:                                   # ignore wiggles under 1.5%
            depths.append(round(d_, 1))
    shrinking = len(depths) >= 2 and all(depths[j] < depths[j - 1] * 0.9 for j in range(1, len(depths)))
    vcp = shrinking and depths[-1] <= 10

    return {
        "close": c[-1], "high": h[-1], "low": l[-1], "volume": v[-1], "date": r[-1]["t"][:10],
        "sma20": sma(20), "sma50": sma50, "sma200": sma200,
        "uptrend": c[-1] > sma200 and sma50 > sma200,
        "cmf20": cmf20, "udvr": udvr, "obv_high": obv_high,
        "atr_ratio": atr_ratio, "bbw_pct": bbw_pct, "nr7": nr7, "range10": range10,
        "rs_raw": rs_raw, "rs_new_high": rs_new_high, "rs_change": rs_change,
        "pivot": pivot, "pct_to_pivot": (pivot - c[-1]) / c[-1] * 100,
        "avg_vol50": sum(v[-50:]) / 50, "avg_dv20": sum(c[i] * v[i] for i in range(n - 20, n)) / 20,
        # volume trend: < 1 = drying up, > 1 = rising
        "vol_trend": (sum(v[-10:]) / 10) / (sum(v[-60:-10]) / 50) if sum(v[-60:-10]) else 1.0,
        "rvol_today": v[-1] / (sum(v[-51:-1]) / 50) if sum(v[-51:-1]) else 1.0,
        "ema10": ema10, "ema21": ema21, "ma_stack_score": sum(stack_checks), "ma_stacked": all(stack_checks),
        "pocket_pivots": len(pp_days), "last_pocket_pivot": pp_days[-1] if pp_days else None,
        "pocket_pivot_today": bool(pp_days) and pp_days[-1] == r[-1]["t"][:10],
        "adr_pct": adr, "vcp": vcp, "vcp_depths": depths, "vcp_count": len(depths),
    }


def setup_bonus(m, on=True):
    """Extra points for the classic setup signals (pocket pivot, stacked averages, VCP)."""
    if not on or not m:
        return 0
    return (5 if m["pocket_pivots"] else 0) + (5 if m["ma_stacked"] else 0) + (5 if m["vcp"] else 0)


def setup_fields(m):
    return {
        "pocket_pivot": bool(m["pocket_pivots"]), "pocket_pivots_10d": m["pocket_pivots"],
        "last_pocket_pivot": fmt_day(m["last_pocket_pivot"]) if m["last_pocket_pivot"] else None,
        "pocket_pivot_today": m["pocket_pivot_today"],
        "ma_stacked": m["ma_stacked"], "ma_stack_score": m["ma_stack_score"],
        "ema10": round(m["ema10"], 2), "ema21": round(m["ema21"], 2),
        "vcp": m["vcp"], "vcp_contractions": m["vcp_count"],
        "vcp_depths": "/".join(f"{d:g}" for d in m["vcp_depths"]) + "%" if m["vcp_depths"] else None,
        "adr_pct": round(m["adr_pct"], 2),
    }


def setup_reasons(m):
    out = []
    if m["pocket_pivot_today"]: out.append("pocket pivot today")
    elif m["pocket_pivots"]: out.append(f"{m['pocket_pivots']} pocket pivot(s) in 10 days")
    if m["ma_stacked"]: out.append("averages stacked")
    if m["vcp"]: out.append("VCP " + "/".join(f"{d:g}" for d in m["vcp_depths"]) + "%")
    return out


def setup_ok(m, a):
    """Optional filters from the command line."""
    return (m["adr_pct"] >= a.min_adr and (not a.require_stacked or m["ma_stacked"])
            and (not a.require_vcp or m["vcp"]) and (not a.require_pocket_pivot or m["pocket_pivots"]))


VOL_MODE = "dryup"      # set from --vol-mode in main()


def component_scores(m, rs_rank):
    acc_parts = [lin(m["cmf20"], -0.2, 0.2), lin(m["udvr"], 0.8, 1.6)]
    tight_parts = [lin(m["atr_ratio"], 1.1, 0.6), 100 - m["bbw_pct"]]
    if VOL_MODE == "dryup":       # classic base: volume shrinking while the range tightens
        tight_parts.append(lin(m["vol_trend"], 1.2, 0.6))
    elif VOL_MODE == "rising":    # volume already building
        acc_parts.append(lin(m["vol_trend"], 0.8, 1.4))
    acc = sum(acc_parts) / len(acc_parts) + (10 if m["obv_high"] else 0)
    tight = sum(tight_parts) / len(tight_parts) + (10 if m["nr7"] else 0)
    rs = 0.7 * rs_rank + 0.3 * lin(m["rs_change"], -0.10, 0.20) + (5 if m["rs_new_high"] else 0)
    return min(acc, 100.0), min(tight, 100.0), min(rs, 100.0)


def early_score(acc, tight, rs, insider_bonus, w):
    base = w[0] * acc + w[1] * tight + w[2] * rs
    return min(100.0, base + insider_bonus)


def rank_pct(values):
    """dict sym -> percentile rank 1..99 of value (higher value = higher rank)."""
    items = sorted((v, s) for s, v in values.items() if v is not None)
    if not items:
        return {}
    k = len(items)
    return {s: (1 + round(98 * i / (k - 1)) if k > 1 else 99) for i, (_, s) in enumerate(items)}


def resistance(rows, b, kind, base_days):
    """Resistance level from the bars BEFORE bar index b."""
    prior = rows[:b]
    days = {"range": base_days, "auto": base_days, "20": 20, "50": 50, "252": 252}[kind]
    seg = prior[-days:]
    return max(x["h"] for x in seg) if seg else None


# ------------------------------------------------------------------ insider buying (SEC)
def insider_buys(symbols, days, user_agent):
    """sym -> list of unplanned open-market purchases (code P) in the last `days` days."""
    import insider_scan as ins
    sec = ins.Sec(user_agent)
    os.makedirs(ins.CACHE_DIR, exist_ok=True)
    map_path = os.path.join(ins.CACHE_DIR, "company_tickers.json")
    fresh = os.path.exists(map_path) and time.time() - os.path.getmtime(map_path) < 86400
    if not fresh:
        text = sec.get("https://www.sec.gov/files/company_tickers.json")
        if text:
            with open(map_path, "w", encoding="utf-8") as f:
                f.write(text)
    try:
        with open(map_path, encoding="utf-8") as f:
            tick_map = json.load(f)
    except (OSError, ValueError):
        log("  could not load the SEC ticker list; skipping insider check")
        return {}
    cik_to_sym = {}
    wanted = set(symbols)
    for row in tick_map.values():
        t = str(row.get("ticker", "")).upper().replace("-", ".")
        if t in wanted:
            cik_to_sym[str(int(row["cik_str"]))] = t

    cutoff = (date.today() - timedelta(days=days)).isoformat()
    paths, seen = [], set()
    for back in range(days, -1, -1):
        d = date.today() - timedelta(days=back)
        if d.weekday() >= 5:
            continue
        text = sec.get(ins.index_url(d))
        if not text:
            continue
        for line in text.splitlines():
            parts = line.split("|")
            if len(parts) == 5 and parts[2].strip() in ("4", "4/A") and parts[0].strip() in cik_to_sym:
                p = parts[4].strip()
                if p not in seen:
                    seen.add(p)
                    paths.append({"path": p, "filed": d.isoformat(), "form": parts[2].strip()})
    log(f"  {len(paths)} Form 4 filings for the candidate companies")
    out = {}
    for meta in paths:
        trades = ins.load_cached(meta["path"])
        if trades is None:
            text = sec.get(f"{ins.SEC}/{meta['path']}")
            xml = ins.extract_xml(text) if text else None
            if not xml:
                continue
            try:
                trades = ins.parse_form4(xml, meta)
            except Exception:
                continue
            ins.save_cached(meta["path"], trades)
        for t in trades:
            if t["code"] == "P" and not t["plan_10b5_1"] and t["trade_date"] >= cutoff \
                    and t["ticker"].replace("-", ".") in wanted:
                out.setdefault(t["ticker"].replace("-", "."), []).append(t)
    return out


def insider_bonus(buys):
    if not buys:
        return 0, 0, 0.0, None, []
    people = sorted({b["insider"] for b in buys})
    value = sum(b["value"] or 0 for b in buys)
    latest = max(b["trade_date"] for b in buys)
    bonus = 10 + (5 if len(people) >= 2 or value >= 250_000 else 0)
    return bonus, len(buys), value, latest, people


# ------------------------------------------------------------------ main
def parse_args():
    ap = argparse.ArgumentParser(description="Early-warning and breakout-confirmation scanner (read-only).")
    g = ap.add_argument_group("what to scan")
    g.add_argument("--mode", choices=["early", "breakout", "both"], default="both")
    g.add_argument("--symbols", nargs="+", help="scan only these tickers instead of the whole market")
    g.add_argument("--file", help="scan tickers from a file (JSON list, script output, or comma separated)")
    g.add_argument("--min-price", type=float, default=5)
    g.add_argument("--max-price", type=float, default=100)
    g.add_argument("--min-dollar-volume", type=float, default=10_000_000,
                   help="minimum 20-day average daily dollar volume (default 10,000,000)")
    g.add_argument("--include-etfs", action="store_true")
    g.add_argument("--top", type=int, default=50, help="max results per scanner (default 50)")

    g = ap.add_argument_group("early warning")
    g.add_argument("--min-score", type=float, default=60, help="minimum early-warning score (default 60)")
    g.add_argument("--pivot-pct", type=float, default=10,
                   help="max %% below the pivot (top of the recent range) (default 10)")
    g.add_argument("--base-days", type=int, default=15, help="days in the recent range / base (default 15)")
    g.add_argument("--weights", default="30,30,40",
                   help="accumulation,tightening,relative-strength weights (default 30,30,40)")
    g.add_argument("--min-tight", type=float, default=60,
                   help="minimum tightening score; drops stocks whose ranges aren't actually shrinking (default 60, 0 = off)")
    g.add_argument("--min-accum", type=float, default=50,
                   help="minimum accumulation score; drops stocks under selling pressure (default 50, 0 = off)")
    g.add_argument("--vol-mode", choices=["dryup", "rising", "ignore"], default="dryup",
                   help="dryup: reward shrinking volume in the base (default); rising: reward growing volume; "
                        "ignore: volume trend not scored")
    g.add_argument("--min-vol-trend", type=float, default=None,
                   help="only keep setups whose 10-day/50-day volume ratio is at least this (e.g. 1.2 = rising)")
    g.add_argument("--max-vol-trend", type=float, default=None,
                   help="only keep setups whose 10-day/50-day volume ratio is at most this (e.g. 0.8 = drying up)")
    g.add_argument("--no-trend-filter", action="store_true",
                   help="don't require price > 200-day and 50-day > 200-day")

    g = ap.add_argument_group("setup signals (pocket pivots, stacked averages, VCP, daily range)")
    g.add_argument("--min-adr", type=float, default=0,
                   help="minimum average daily range %% (e.g. 3 = stocks that move at least 3%% a day; default 0 = off)")
    g.add_argument("--require-stacked", action="store_true", help="only stocks with price > 10 EMA > 21 EMA > 50 > 200, averages rising")
    g.add_argument("--require-vcp", action="store_true", help="only stocks with a volatility contraction pattern")
    g.add_argument("--require-pocket-pivot", action="store_true", help="only stocks with a pocket pivot in the last 10 days")
    g.add_argument("--no-setup-bonus", action="store_true",
                   help="don't add +5 points each for a pocket pivot, stacked averages and a VCP")

    g = ap.add_argument_group("market filter")
    g.add_argument("--market-ma", type=int, choices=[20, 50, 200], default=50,
                   help="the market is 'healthy' when SPY closes above this moving average (default 50)")
    g.add_argument("--skip-weak-market", action="store_true",
                   help="return no setups or breakouts when the market isn't healthy (default: just flag it)")

    g = ap.add_argument_group("breakout confirmation")
    g.add_argument("--resistance", choices=["auto", "range", "20", "50", "252"], default="auto",
                   help="auto/range = top of the last --base-days range; 20/50/252 = that many days' high")
    g.add_argument("--min-rvol", type=float, default=1.5, help="volume vs 50-day average (default 1.5)")
    g.add_argument("--min-break-pct", type=float, default=0.0, help="close at least this %% above resistance")
    g.add_argument("--min-close-pos", type=float, default=0.5,
                   help="close position in the day's range, 0=low 1=high (default 0.5)")
    g.add_argument("--within", type=int, default=1, help="breakout happened in the last N days (default 1)")

    g = ap.add_argument_group("insider buying")
    g.add_argument("--insider-days", type=int, default=30, help="look back this many days (default 30)")
    g.add_argument("--insider-top", type=int, default=150,
                   help="check insiders for this many top candidates (default 150)")
    g.add_argument("--no-insider", action="store_true", help="skip the SEC insider check")
    g.add_argument("--user-agent", default=os.environ.get("SEC_USER_AGENT"))

    ap.add_argument("-o", "--output",
                    help="custom output file name (.json added); default bo_YYYY-MM-DD_HH-mm_scan.json")
    ap.add_argument("--no-save", action="store_true", help="don't save a file (use with --stdout)")
    ap.add_argument("--stdout", action="store_true", help="also print the JSON to the screen")
    a = ap.parse_args()
    try:
        a.w = [float(x) / 100 for x in a.weights.split(",")]
        assert len(a.w) == 3
    except (ValueError, AssertionError):
        ap.error("--weights needs three numbers, e.g. 30,30,40")
    if a.within < 1 or a.base_days < 5:
        ap.error("--within must be >= 1 and --base-days >= 5")
    return a


def load_symbol_list(a):
    syms = list(a.symbols or [])
    if a.file:
        sys.path.insert(0, HERE)
        from rsi_check import read_symbols
        syms += read_symbols(a.file)
    return list(dict.fromkeys(s.strip().upper() for s in syms if s.strip() and "/" not in s))


def main():
    global SCAN_STARTED
    SCAN_STARTED = datetime.now()             # local time; used in the saved file name
    a = parse_args()
    global VOL_MODE
    VOL_MODE = a.vol_mode
    api = vs.Alpaca()
    end_dt = datetime.now(timezone.utc) - timedelta(minutes=20)   # newest data the free plan allows (SIP: not the last 15 min)
    start = (end_dt - timedelta(days=440)).strftime("%Y-%m-%d")
    end = end_dt.strftime("%Y-%m-%dT%H:%M:%SZ")                   # exact time, so today's completed bar is included

    custom = load_symbol_list(a)
    if custom:
        names = {s: {"symbol": s, "name": None} for s in custom}
        log(f"Scanning {len(custom)} chosen symbols (relative-strength rank is within this list)")
    else:
        log("Loading tradable US stocks...")
        assets = vs.universe(api, a.include_etfs)
        survivors = vs.prefilter(api, assets, a.min_price, a.max_price, a.min_dollar_volume)
        names = {s["symbol"]: s for s in survivors}
        log(f"  {len(assets)} stocks, {len(survivors)} pass the price/volume pre-filter")
    if not names:
        sys.exit("Nothing to scan.")

    log("Downloading ~14 months of daily bars...")
    bars = vs.daily_bars(api, list(names) + ["SPY"], start, end)
    bars = {s: drop_unfinished_bar(sorted(r, key=lambda x: x["t"])) for s, r in bars.items()}
    spy_by_date = {x["t"][:10]: x["c"] for x in bars.get("SPY", [])}

    # ---- market filter: is SPY above its moving average?
    spy_closes = [x["c"] for x in bars.get("SPY", [])]
    if len(spy_closes) >= a.market_ma:
        spy_ma = sum(spy_closes[-a.market_ma:]) / a.market_ma
        market_ok = spy_closes[-1] > spy_ma
        market_note = (f"SPY {spy_closes[-1]:.2f} is {'above' if market_ok else 'BELOW'} its {a.market_ma}-day "
                       f"average {spy_ma:.2f} ({(spy_closes[-1] / spy_ma - 1) * 100:+.1f}%)")
    else:
        market_ok, market_note = True, "SPY history too short to judge the market"
    log(("Market OK: " if market_ok else "WARNING, weak market: ") + market_note)
    if not market_ok:
        log("  Breakouts fail more often when the market is below its average; treat results with extra caution.")

    # metrics now, and as of each of the last `within` days (for breakout pre-scores)
    offsets = range(0, a.within + 1)
    M = {k: {} for k in offsets}
    for sym, rows in bars.items():
        if sym == "SPY" or sym not in names:
            continue
        for k in offsets:
            m = metrics(rows, spy_by_date, len(rows) - k, a.base_days)
            if m:
                M[k][sym] = m
    ranks = {k: rank_pct({s: m["rs_raw"] for s, m in M[k].items()}) for k in offsets}
    now = M[0]

    def passes_basic(m):
        return a.min_price <= m["close"] <= a.max_price and m["avg_dv20"] >= a.min_dollar_volume

    # ---- early warning candidates (before insider bonus)
    early = []
    if a.mode in ("early", "both"):
        for sym, m in now.items():
            if not passes_basic(m):
                continue
            if not a.no_trend_filter and not m["uptrend"]:
                continue
            if m["pct_to_pivot"] > a.pivot_pct or m["pct_to_pivot"] < 0:
                continue
            if a.min_vol_trend is not None and m["vol_trend"] < a.min_vol_trend:
                continue
            if a.max_vol_trend is not None and m["vol_trend"] > a.max_vol_trend:
                continue
            if not setup_ok(m, a):
                continue
            acc, tight, rs = component_scores(m, ranks[0].get(sym, 1))
            if acc < a.min_accum or tight < a.min_tight:
                continue
            early.append([sym, m, acc, tight, rs, early_score(acc, tight, rs, setup_bonus(m, not a.no_setup_bonus), a.w)])
        early.sort(key=lambda x: x[5], reverse=True)

    # ---- breakouts
    breakouts = []
    if a.mode in ("breakout", "both"):
        for sym, rows in bars.items():
            if sym == "SPY" or sym not in now or not passes_basic(now[sym]) or not setup_ok(now[sym], a):
                continue
            for k in range(1, a.within + 1):          # most recent breakout first
                b = len(rows) - k
                res = resistance(rows, b, a.resistance, a.base_days)
                bar = rows[b]
                if not res or len(rows) < MIN_BARS + 1:
                    continue
                avgv = sum(x["v"] for x in rows[b - 50:b]) / 50
                rvol = bar["v"] / avgv if avgv else 0
                pos = (bar["c"] - bar["l"]) / (bar["h"] - bar["l"]) if bar["h"] > bar["l"] else 1.0
                if bar["c"] > res * (1 + a.min_break_pct / 100) and rvol >= a.min_rvol \
                        and pos >= a.min_close_pos and rows[-1]["c"] > res:
                    pre = M[k].get(sym)
                    pre_scores = component_scores(pre, ranks[k].get(sym, 1)) if pre else (0, 0, 0)
                    breakouts.append({"sym": sym, "bar": bar, "res": res, "rvol": rvol, "pos": pos,
                                      "pre": pre, "pre_scores": pre_scores, "days_ago": k - 1})
                    break

    # ---- insider buying bonus
    buys = {}
    if not a.no_insider and (early or breakouts):
        if not a.user_agent or "@" not in a.user_agent:
            log("Insider check skipped: set SEC_USER_AGENT (\"Your Name you@example.com\") or use --no-insider")
        else:
            cands = [x[0] for x in early[:a.insider_top]] + [b["sym"] for b in breakouts]
            cands = list(dict.fromkeys(cands))
            log(f"Checking SEC insider buying for {len(cands)} candidates (last {a.insider_days} days)...")
            buys = insider_buys(cands, a.insider_days, a.user_agent)

    results = []
    for sym, m, acc, tight, rs, _ in early:
        bonus, nbuys, value, latest, people = insider_bonus(buys.get(sym))
        sbonus = setup_bonus(m, not a.no_setup_bonus)
        score = early_score(acc, tight, rs, bonus + sbonus, a.w)
        if score < a.min_score:
            continue
        reasons = []
        if acc >= 65: reasons.append("accumulation")
        if tight >= 65: reasons.append("tight range")
        if rs >= 70: reasons.append(f"strong RS (rank {ranks[0].get(sym, 1)})")
        if nbuys: reasons.append(f"{nbuys} insider buy(s)")
        reasons += setup_reasons(m)
        vt = m["vol_trend"]
        reasons.append("volume drying up" if vt <= 0.8 else "volume rising" if vt >= 1.2 else "volume steady")
        results.append({
            "scanner": "early", "symbol": sym, "name": names[sym].get("name"),
            "score": round(score, 1), "price": round(m["close"], 2),
            "pivot": round(m["pivot"], 2), "pct_to_pivot": round(m["pct_to_pivot"], 2),
            "accumulation_score": round(acc, 1), "tightening_score": round(tight, 1), "rs_score": round(rs, 1),
            "rs_rank": ranks[0].get(sym), "insider_bonus": bonus, "insider_buys": nbuys,
            "insider_buy_value": round(value), "insider_latest": fmt_day(latest) if latest else None,
            "insiders": people, "cmf20": round(m["cmf20"], 3), "up_down_vol_ratio": round(m["udvr"], 2),
            "vol_trend_10_50": round(m["vol_trend"], 2), "rvol_today": round(m["rvol_today"], 2),
            "obv_new_high": m["obv_high"], "atr_ratio_10_50": round(m["atr_ratio"], 2),
            "bb_width_pctile": round(m["bbw_pct"], 1), "range10_pct": round(m["range10"], 2), "nr7": m["nr7"],
            "rs_line_new_high": m["rs_new_high"],
            "rs_change_63d_pct": round(m["rs_change"] * 100, 2) if m["rs_change"] is not None else None,
            "sma50": round(m["sma50"], 2), "sma200": round(m["sma200"], 2),
            "avg_dollar_volume": round(m["avg_dv20"]), "as_of": fmt_day(m["date"]),
            "setup_bonus": sbonus, **setup_fields(m),
            "summary": (", ".join(reasons) or "balanced setup") + f"; {m['pct_to_pivot']:.1f}% below pivot {m['pivot']:.2f}",
        })
    results = sorted(results, key=lambda x: x["score"], reverse=True)[:a.top]

    bo_rows = []
    for bo in breakouts:
        sym, bar, pre = bo["sym"], bo["bar"], bo["pre"]
        acc, tight, rs = bo["pre_scores"]
        bonus, nbuys, value, latest, people = insider_bonus(buys.get(sym))
        sbonus = setup_bonus(pre, not a.no_setup_bonus)
        pre_score = early_score(acc, tight, rs, bonus + sbonus, a.w) if pre else 0
        grade = "A" if pre_score >= 70 else "B" if pre_score >= a.min_score else "C"
        pct_above = (bar["c"] / bo["res"] - 1) * 100
        bo_rows.append({
            "scanner": "breakout", "symbol": sym, "name": names[sym].get("name"),
            "grade": grade, "score": round(pre_score, 1), "price": round(now[sym]["close"], 2),
            "breakout_date": fmt_day(bar["t"]), "days_ago": bo["days_ago"],
            "breakout_close": round(bar["c"], 2), "resistance": round(bo["res"], 2),
            "resistance_type": {"auto": f"{a.base_days}-day range top", "range": f"{a.base_days}-day range top",
                                "20": "20-day high", "50": "50-day high", "252": "52-week high"}[a.resistance],
            "pct_above_resistance": round(pct_above, 2), "rel_volume": round(bo["rvol"], 2),
            "vol_trend_10_50": round(pre["vol_trend"], 2) if pre else None,
            "close_position": round(bo["pos"], 2), "volume": bar["v"],
            "avg_volume_50": round(sum(x["v"] for x in bars[sym][-51 - bo["days_ago"]:-1 - bo["days_ago"]]) / 50),
            "was_early_warning": pre_score >= a.min_score,
            "accumulation_score": round(acc, 1), "tightening_score": round(tight, 1), "rs_score": round(rs, 1),
            "rs_rank": ranks[0].get(sym), "insider_buys": nbuys, "insider_buy_value": round(value),
            "insider_latest": fmt_day(latest) if latest else None, "insiders": people,
            "setup_bonus": sbonus, **setup_fields(now[sym]),
            "summary": f"Closed {pct_above:.1f}% above {bo['res']:.2f} on {bo['rvol']:.1f}x volume; "
                       f"grade {grade} (pre-breakout score {pre_score:.0f})"
                       + ("" if bo["days_ago"] == 0 else f"; broke out {bo['days_ago']} day(s) before the latest bar")
                       + "".join("; " + x for x in setup_reasons(now[sym])),
        })
    bo_rows = sorted(bo_rows, key=lambda x: (x["score"], x["rel_volume"]), reverse=True)[:a.top]

    if a.skip_weak_market and not market_ok:
        log(f"--skip-weak-market: dropping {len(bo_rows)} breakouts and {len(results)} setups because the market is weak")
        bo_rows, results = [], []
    for r in bo_rows + results:
        r["market_ok"] = market_ok
        r["market_note"] = market_note
    out = bo_rows + results
    text = "[\n" + ",\n".join(json.dumps(r) for r in out) + "\n]\n"
    if not a.no_save:
        if a.output:
            fn = a.output if a.output.lower().endswith(".json") else a.output + ".json"
            if not os.path.dirname(fn):
                fn = os.path.join(HERE, "breakouts", fn)        # bare names go in breakouts/
        else:
            fn = os.path.join(HERE, "breakouts", f"bo_{SCAN_STARTED:%Y-%m-%d_%H-%M}_scan.json")
        os.makedirs(os.path.dirname(os.path.abspath(fn)), exist_ok=True)
        with open(fn, "w", encoding="utf-8") as f:
            f.write(text)
        log(f"Wrote {len(out)} results to {os.path.abspath(fn)}")
        if os.path.basename(fn).startswith("bo_"):    # json_viewer.html opens the newest bo_ scan
            try:
                sys.path.insert(0, HERE)
                from make_autoload import write_autoload
                write_autoload(os.path.abspath(fn))
            except Exception as e:
                log(f"  (could not update scan_today.js for the viewer: {e})")
    if a.stdout or a.no_save:
        sys.stdout.write(text)
    log(f"Done: {len(bo_rows)} breakouts, {len(results)} early-warning setups; market {'OK' if market_ok else 'WEAK'} "
        f"({len(now)} stocks analyzed; data as of {fmt_day(max((m['date'] for m in now.values()), default=''))})")


if __name__ == "__main__":
    main()
