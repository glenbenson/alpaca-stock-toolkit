"""How did past breakout_scan.py picks actually do?

Reads every saved bo_YYYY-MM-DD_HH-mm_scan.json in this folder, takes each pick's closing
price on the scan's data date, and measures its return 1, 5, 10 and 20 trading days later,
next to SPY over the same days. Then it summarizes by scanner, grade, score, insider buying,
volume pattern and market condition, so you can see which settings (if any) have an edge.

Usage:
    python scan_tracker.py                       # all bo_ scans, summary on screen
    python scan_tracker.py --horizons 1 3 5 10   # different holding periods (trading days)
    python scan_tracker.py --all-appearances     # count a stock every day it was listed
    python scan_tracker.py --files bo_2026-11-29_14-50_scan.json

By default a stock counts once per scanner: on the FIRST scan that listed it (a stock that
sits on the list for 10 days would otherwise be counted 10 times).

Writes tracker_results.json (one row per pick) and tracker_summary.json (one row per group);
open either in json_viewer.html. Needs APCA_API_KEY_ID / APCA_API_SECRET_KEY. Read-only.
Results need time: a 20-day return only exists 20 trading days after a scan.
"""
import argparse
import glob
import json
import os
import statistics
import sys
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import volatility_screen as vs          # Alpaca client and daily bars


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def iso(day):
    """'mm-dd-yyyy 00:00' or 'yyyy-mm-dd' -> 'yyyy-mm-dd' (None if unreadable)."""
    if not day:
        return None
    for fmt in ("%m-%d-%Y %H:%M", "%m-%d-%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(day.strip()[:16], fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def load_picks(files, all_appearances):
    picks, seen = [], set()
    for fn in sorted(files):
        try:
            with open(fn, encoding="utf-8-sig") as f:
                rows = json.load(f)
        except (OSError, ValueError) as e:
            log(f"  skipping {os.path.basename(fn)}: {e}")
            continue
        scan_date = max((iso(r.get("as_of")) for r in rows if r.get("as_of")), default=None)
        for r in rows:
            if r.get("scanner") not in ("early", "breakout") or not r.get("symbol"):
                continue
            key = (r["scanner"], r["symbol"])
            if not all_appearances and key in seen:
                continue
            seen.add(key)
            if r["scanner"] == "early":
                entry_day, offset = iso(r.get("as_of")), 0
            else:   # breakout: the scan's latest bar = breakout day + days_ago trading days
                entry_day, offset = iso(r.get("breakout_date")), int(r.get("days_ago") or 0)
            picks.append({
                "scan_file": os.path.basename(fn), "scanner": r["scanner"], "symbol": r["symbol"],
                "score": r.get("score"), "grade": r.get("grade"),
                "insider": bool(r.get("insiders")), "vol_trend": r.get("vol_trend_10_50"),
                "market_ok": r.get("market_ok"), "pocket_pivot": r.get("pocket_pivot"), "ma_stacked": r.get("ma_stacked"),
                "vcp": r.get("vcp"), "adr_pct": r.get("adr_pct"), "_day": entry_day or scan_date, "_offset": offset,
            })
    return picks


def pct(x):
    return round(x * 100, 2) if x is not None else None


def summarize(rows, horizons):
    def bucket_score(s):
        if s is None: return "unknown"
        return "80+" if s >= 80 else "70-79" if s >= 70 else "60-69" if s >= 60 else "under 60"

    def bucket_vol(v):
        if v is None: return "unknown"
        return "drying up (<=0.8)" if v <= 0.8 else "rising (>=1.2)" if v >= 1.2 else "steady"

    groups = [("All picks", lambda r: "all")]
    groups += [("Scanner", lambda r: r["scanner"]),
               ("Breakout grade", lambda r: r["grade"] if r["scanner"] == "breakout" else None),
               ("Early-warning score", lambda r: bucket_score(r["score"]) if r["scanner"] == "early" else None),
               ("Insider buying", lambda r: "yes" if r["insider"] else "no"),
               ("Volume before signal", lambda r: bucket_vol(r["vol_trend"])),
               ("Market at signal", lambda r: {True: "healthy", False: "weak", None: "not recorded"}[r["market_ok"]]),
               ("Pocket pivot", lambda r: None if r.get("pocket_pivot") is None else ("yes" if r["pocket_pivot"] else "no")),
               ("Stacked averages", lambda r: None if r.get("ma_stacked") is None else ("yes" if r["ma_stacked"] else "no")),
               ("VCP", lambda r: None if r.get("vcp") is None else ("yes" if r["vcp"] else "no")),
               ("Daily range", lambda r: None if r.get("adr_pct") is None else "under 2%" if r["adr_pct"] < 2 else "2-4%" if r["adr_pct"] < 4 else "4%+")]
    out = []
    for gname, fn in groups:
        buckets = {}
        for r in rows:
            k = fn(r)
            if k is not None:
                buckets.setdefault(k, []).append(r)
        for k in sorted(buckets, key=str):
            b = buckets[k]
            row = {"group": gname, "value": k, "picks": len(b)}
            for h in horizons:
                done = [r for r in b if r.get(f"ret_{h}d") is not None]
                row[f"n_{h}d"] = len(done)
                if done:
                    rets = [r[f"ret_{h}d"] for r in done]
                    exc = [r[f"excess_{h}d"] for r in done]
                    row[f"avg_ret_{h}d"] = round(statistics.mean(rets), 2)
                    row[f"avg_vs_spy_{h}d"] = round(statistics.mean(exc), 2)
                    row[f"win_rate_{h}d"] = round(100 * sum(1 for x in rets if x > 0) / len(rets), 1)
                    row[f"beat_spy_{h}d"] = round(100 * sum(1 for x in exc if x > 0) / len(exc), 1)
                else:
                    for f in ("avg_ret", "avg_vs_spy", "win_rate", "beat_spy"):
                        row[f"{f}_{h}d"] = None
            out.append(row)
    return out


def main():
    ap = argparse.ArgumentParser(description="Measure how past breakout_scan.py picks performed (read-only).")
    ap.add_argument("--files", nargs="+", help="scan files to use (default: every bo_*_scan.json in breakouts/)")
    ap.add_argument("--horizons", nargs="+", type=int, default=[1, 5, 10, 20],
                    help="holding periods in trading days (default 1 5 10 20)")
    ap.add_argument("--all-appearances", action="store_true",
                    help="count a stock on every scan that listed it, not just the first")
    ap.add_argument("-o", "--output", default="tracker_results",
                    help="results file name (default tracker_results.json; summary goes to *_summary.json)")
    a = ap.parse_args()
    a.horizons = sorted(set(h for h in a.horizons if h > 0))

    files = a.files or (glob.glob(os.path.join(HERE, "breakouts", "bo_*_scan.json")) + glob.glob(os.path.join(HERE, "bo_*_scan.json")))
    files = [f if os.path.exists(f) else os.path.join(HERE, "breakouts", f) for f in files]
    if not files:
        sys.exit("No bo_*_scan.json files found. Run breakout_scan.py first.")
    picks = load_picks(files, a.all_appearances)
    picks = [p for p in picks if p["_day"]]
    if not picks:
        sys.exit("No picks with a readable date in those files.")
    log(f"{len(picks)} picks from {len(files)} scan file(s)")

    api = vs.Alpaca()
    first = min(p["_day"] for p in picks)
    start = (datetime.strptime(first, "%Y-%m-%d") - timedelta(days=7)).strftime("%Y-%m-%d")
    end = (datetime.now(timezone.utc) - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
    symbols = sorted({p["symbol"] for p in picks} | {"SPY"})
    log(f"Downloading daily bars for {len(symbols)} symbols since {start}...")
    bars = vs.daily_bars(api, symbols, start, end)
    bars = {s: vs.drop_unfinished_bar(sorted(r, key=lambda x: x["t"])) for s, r in bars.items()}
    spy = bars.get("SPY", [])
    spy_idx = {b["t"][:10]: i for i, b in enumerate(spy)}

    results = []
    for p in picks:
        rows = bars.get(p["symbol"], [])
        idx = {b["t"][:10]: i for i, b in enumerate(rows)}
        out = {k: v for k, v in p.items() if not k.startswith("_")}
        if p["_day"] not in idx or p["_day"] not in spy_idx:
            out["note"] = "no price data for the scan date"
            results.append(out)
            continue
        i = idx[p["_day"]] + p["_offset"]
        j = spy_idx[p["_day"]] + p["_offset"]
        if i >= len(rows) or j >= len(spy):
            out["note"] = "scan date is the latest bar; no results yet"
            results.append(out)
            continue
        entry, spy_entry = rows[i]["c"], spy[j]["c"]
        out["entry_date"] = datetime.strptime(rows[i]["t"][:10], "%Y-%m-%d").strftime("%m-%d-%Y 00:00")
        out["entry_price"] = round(entry, 2)
        waiting = []
        for h in a.horizons:
            if i + h < len(rows) and j + h < len(spy):
                r = rows[i + h]["c"] / entry - 1
                s = spy[j + h]["c"] / spy_entry - 1
                out[f"ret_{h}d"], out[f"spy_{h}d"], out[f"excess_{h}d"] = pct(r), pct(s), pct(r - s)
            else:
                out[f"ret_{h}d"] = out[f"spy_{h}d"] = out[f"excess_{h}d"] = None
                waiting.append(h)
        last = rows[-1]["c"]
        out["ret_to_date"] = pct(last / entry - 1)
        out["days_held"] = len(rows) - 1 - i
        if waiting:
            out["note"] = f"waiting for {', '.join(str(h) + 'd' for h in waiting)} results"
        results.append(out)

    summary = summarize(results, a.horizons)

    base = a.output[:-5] if a.output.lower().endswith(".json") else a.output
    for fn, data in ((base + ".json", results), (base + "_summary.json", summary)):
        with open(os.path.join(HERE, fn) if not os.path.isabs(fn) else fn, "w", encoding="utf-8") as f:
            f.write("[\n" + ",\n".join(json.dumps(r) for r in data) + "\n]\n")
    log(f"Wrote {base}.json ({len(results)} picks) and {base}_summary.json ({len(summary)} groups)")

    # console summary
    h0 = a.horizons
    head = f"{'Group':<22}{'Value':<20}{'Picks':>6}" + "".join(f"{f'{h}d avg':>9}{f'{h}d vsSPY':>10}{f'{h}d win%':>9}" for h in h0)
    print(head)
    print("-" * len(head))
    for r in summary:
        line = f"{r['group']:<22}{str(r['value']):<20}{r['picks']:>6}"
        for h in h0:
            if r[f"n_{h}d"]:
                line += f"{r[f'avg_ret_{h}d']:>8.2f}%{r[f'avg_vs_spy_{h}d']:>9.2f}%{r[f'win_rate_{h}d']:>8.1f}%"
            else:
                line += f"{'-':>9}{'-':>10}{'-':>9}"
        print(line)
    pending = sum(1 for r in results if r.get("note"))
    if pending:
        print(f"\n{pending} pick(s) don't have every result yet (see 'note' in {base}.json).")
    print("Small samples are noise: wait for dozens of picks per group before drawing conclusions.")


if __name__ == "__main__":
    main()
