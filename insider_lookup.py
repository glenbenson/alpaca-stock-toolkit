"""
insider_lookup.py - insider trades (SEC Form 4) for specific tickers. Much faster than
insider_scan.py when you only care about a few companies, because it reads each
company's own filing list instead of every Form 4 filed by everyone.

Usage:
    python insider_lookup.py NVDA AAPL                 # last 90 days, buys and sells
    python insider_lookup.py NVDA --days 365 --codes ALL
    python insider_lookup.py --file tick_v.json --days 30 --codes P --no-plan
    python insider_lookup.py TSLA -o tsla_insiders     # also save tsla_insiders.json

Needs SEC_USER_AGENT ("Your Name you@example.com") or --user-agent, same as insider_scan.py.
Output: a JSON array, one trade per line, newest first. Uses the same cache as insider_scan.py.
"""
import argparse
import json
import os
import re
import sys
import time
from datetime import date, timedelta

import insider_scan as ins

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
TICKER_CACHE = os.path.join(ins.CACHE_DIR, "_company_tickers.json")
log = ins.log


def ticker_map(sec):
    """{'NVDA': 1045810, ...} - refreshed once a day."""
    try:
        if time.time() - os.path.getmtime(TICKER_CACHE) < 86400:
            with open(TICKER_CACHE, encoding="utf-8") as f:
                return json.load(f)
    except (OSError, ValueError):
        pass
    text = sec.get(TICKERS_URL)
    if not text:
        raise RuntimeError("Could not download the SEC ticker list.")
    data = json.loads(text)
    m = {v["ticker"].upper(): int(v["cik_str"]) for v in data.values()}
    os.makedirs(ins.CACHE_DIR, exist_ok=True)
    with open(TICKER_CACHE, "w", encoding="utf-8") as f:
        json.dump(m, f)
    return m


def company_form4s(sec, cik, since):
    text = sec.get(SUBMISSIONS.format(cik=cik))
    if not text:
        return []
    rec = json.loads(text).get("filings", {}).get("recent", {})
    out = []
    for acc, form, filed in zip(rec.get("accessionNumber", []), rec.get("form", []), rec.get("filingDate", [])):
        if form in ins.FORMS and filed >= since:
            out.append({"form": form, "filed": filed, "path": f"edgar/data/{cik}/{acc}.txt"})
    return out


def lookup(tickers, days=90, codes=("P", "S"), no_plan=False, min_value=0, user_agent=None):
    sec = ins.Sec(user_agent)
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    tmap = ticker_map(sec)
    trades, missing = [], []
    for t in tickers:
        key = t.upper().replace("/", ".")
        cik = tmap.get(key) or tmap.get(key.replace(".", "-"))
        if not cik:
            missing.append(t)
            continue
        filings = company_form4s(sec, cik, cutoff)
        log(f"  {t}: {len(filings)} Form 4 filings since {cutoff}")
        for f in filings:
            rows = ins.load_cached(f["path"])
            if rows is None:
                text = sec.get(f"{ins.SEC}/{f['path']}")
                xml = ins.extract_xml(text) if text else None
                if not xml:
                    continue
                try:
                    rows = ins.parse_form4(xml, f)
                except Exception:
                    continue
                ins.save_cached(f["path"], rows)
            trades.extend(rows)
    if missing:
        log(f"  not found in the SEC ticker list: {', '.join(missing)}")
    codes = None if not codes or [c.upper() for c in codes] == ["ALL"] else {c.upper() for c in codes}
    keep = []
    for r in trades:
        if not r["trade_date"] or r["trade_date"] < cutoff:
            continue
        if codes and r["code"] not in codes:
            continue
        if no_plan and r["plan_10b5_1"]:
            continue
        if min_value and (r["value"] or 0) < min_value:
            continue
        keep.append(r)
    n0 = len(keep)
    keep = ins.dedupe_trades(keep)           # amendments, refilings and joint reports of one trade -> one row
    if n0 != len(keep):
        log(f"  {n0 - len(keep)} duplicate filing(s) of the same trades left out")
    keep.sort(key=lambda r: (r["trade_date"], r["value"] or 0), reverse=True)
    log(f"Done: {len(keep)} trades for {len(tickers) - len(missing)} tickers ({sec.requests} SEC requests)")
    return keep


def in_folder(name, folder):
    """A bare file name goes into the <folder> sub folder next to this script; a path is used as given."""
    if os.path.dirname(name):
        return name
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)), folder)
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, name)


def main():
    ap = argparse.ArgumentParser(description="Insider trades for specific tickers.")
    ap.add_argument("tickers", nargs="*")
    ap.add_argument("--file", help="ticker file (JSON list, script output, or comma separated)")
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--codes", nargs="+", default=["P", "S"], help="P S, or ALL")
    ap.add_argument("--min-value", type=float, default=0)
    ap.add_argument("--no-plan", action="store_true")
    ap.add_argument("-o", "--output")
    ap.add_argument("--user-agent", default=os.environ.get("SEC_USER_AGENT"))
    a = ap.parse_args()
    if not a.user_agent or "@" not in a.user_agent:
        ap.error('set SEC_USER_AGENT or pass --user-agent "Your Name you@example.com"')
    tickers = [t.upper() for t in a.tickers]
    if a.file:
        with open(a.file, "rb") as f:
            raw = f.read()
        text = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8-sig")
        try:
            data = json.loads(text)
            items = data if isinstance(data, list) else []
            tickers += [(x if isinstance(x, str) else x.get("symbol") or x.get("ticker") or "").upper() for x in items]
        except ValueError:
            tickers += re.split(r"[\s,;]+", text.upper())
    tickers = list(dict.fromkeys(t for t in tickers if t))
    if not tickers:
        ap.error("give at least one ticker")
    rows = lookup(tickers, a.days, a.codes, a.no_plan, a.min_value, a.user_agent)
    text = "[\n" + ",\n".join(json.dumps(r) for r in rows) + "\n]\n"
    if a.output:
        fn = a.output if a.output.lower().endswith(".json") else a.output + ".json"
        fn = in_folder(fn, "insiders")                  # bare names go in insiders/
        with open(fn, "w", encoding="utf-8") as f:
            f.write(text)
        log(f"Wrote {fn}")
    sys.stdout.write(text)


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as e:
        sys.exit(f"Error: {e}")
