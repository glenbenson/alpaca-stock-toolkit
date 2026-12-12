"""Scan SEC EDGAR for recent insider trades (Form 4) and output them as JSON.

Reads EDGAR's daily indexes for the last N days, downloads each Form 4 / 4/A,
parses the ownership XML, and keeps trades whose transaction date falls in the
window. By default only open-market buys (P) and sells (S) are kept.

Usage:
    python insider_scan.py                              # last 7 days, P and S, to screen
    python insider_scan.py -o insiders                  # write insiders/insiders.json
    python insider_scan.py --days 3 --codes P           # only buys, last 3 days
    python insider_scan.py --min-value 100000           # trades worth $100k or more
    python insider_scan.py --no-plan                    # drop 10b5-1 planned trades

The SEC requires a User-Agent with your name and email. Set it once:
    setx SEC_USER_AGENT "Your Name you@example.com"     (then open a new window)
or pass --user-agent "Your Name you@example.com".

Output: one valid JSON array, one trade per line, sorted by dollar value.
Progress messages go to stderr, so redirected output stays valid JSON.
"""
import argparse
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta

import requests

SEC = "https://www.sec.gov/Archives"
MAX_RPS = 8                      # SEC limit is 10 requests/second; stay under it
CACHE_DIR = ".insider_cache"     # parsed filings, so daily reruns skip them
FORMS = {"4", "4/A"}

CODE_MEANING = {
    "P": "buy", "S": "sell", "A": "grant", "D": "disposition to issuer",
    "F": "tax withholding", "I": "discretionary", "M": "option exercise",
    "C": "conversion", "E": "expiration of short derivative",
    "H": "expiration of long derivative", "O": "exercise out-of-money derivative",
    "X": "exercise in-the-money derivative", "G": "gift", "L": "small acquisition",
    "W": "will or inheritance", "Z": "voting trust", "J": "other",
    "K": "equity swap", "U": "tender of shares in change of control",
}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# ----------------------------------------------------------------- network
class Sec:
    def __init__(self, user_agent):
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": user_agent,
                               "Accept-Encoding": "gzip, deflate"})
        self.last = 0.0
        self.requests = 0

    def get(self, url):
        """GET with rate limiting and retry. Returns text, or None on 403/404."""
        for attempt in range(5):
            wait = 1.0 / MAX_RPS - (time.time() - self.last)
            if wait > 0:
                time.sleep(wait)
            self.last = time.time()
            self.requests += 1
            try:
                r = self.s.get(url, timeout=30)
            except requests.RequestException as e:
                log(f"  network error ({e}); retrying")
                time.sleep(2 ** attempt)
                continue
            if r.status_code == 200:
                return r.text
            if r.status_code in (403, 404):
                return None
            if r.status_code in (429, 500, 502, 503):
                log(f"  SEC returned {r.status_code}; backing off")
                time.sleep(2 ** attempt * 2)
                continue
            log(f"  unexpected {r.status_code} for {url}")
            return None
        return None


# ----------------------------------------------------------------- index
def index_url(d):
    q = (d.month - 1) // 3 + 1
    return f"{SEC}/edgar/daily-index/{d.year}/QTR{q}/master.{d:%Y%m%d}.idx"


def parse_master_index(text, filed):
    """master.idx lines: CIK|Company Name|Form Type|Date Filed|Filename."""
    out = []
    for line in text.splitlines():
        parts = line.split("|")
        if len(parts) != 5 or parts[2].strip() not in FORMS:
            continue
        out.append({"form": parts[2].strip(), "filed": filed,
                    "path": parts[4].strip()})
    return out


def recent_filings(sec, days):
    """Form 4 filings from the daily indexes of the last `days` days."""
    seen, filings = set(), []
    today = date.today()
    for back in range(days, -1, -1):
        d = today - timedelta(days=back)
        if d.weekday() >= 5:
            continue                     # no index on weekends
        text = sec.get(index_url(d))
        if text is None:
            log(f"  {d}: no index (holiday or not published yet)")
            continue
        new = []
        for f in parse_master_index(text, d.isoformat()):
            if f["path"] not in seen:        # each filing is listed once per
                seen.add(f["path"])          # issuer AND once per insider
                new.append(f)
        filings.extend(new)
        log(f"  {d}: {len(new)} Form 4 filings")
    return filings


# ----------------------------------------------------------------- parsing
def val(node, path):
    """Text of <path>/<value>, or <path> itself, stripped; None if missing."""
    if node is None:
        return None
    el = node.find(path + "/value")
    if el is None:
        el = node.find(path)
    if el is None or el.text is None:
        return None
    t = el.text.strip()
    return t or None


def num(s):
    try:
        return float(s.replace(",", "")) if s else None
    except ValueError:
        return None


def truthy(s):
    return (s or "").strip().lower() in ("1", "true")


def extract_xml(submission_text):
    m = re.search(r"<ownershipDocument>.*?</ownershipDocument>", submission_text, re.S)
    return m.group(0) if m else None


def parse_form4(xml_text, meta):
    """Turn one ownershipDocument into a list of trade dicts."""
    root = ET.fromstring(xml_text)
    issuer = root.find("issuer")
    ticker = (val(issuer, "issuerTradingSymbol") or "").upper()
    company = val(issuer, "issuerName")
    issuer_cik = val(issuer, "issuerCik")

    owners, roles = [], []
    for ro in root.findall("reportingOwner"):
        owners.append(val(ro, "reportingOwnerId/rptOwnerName"))
        rel = ro.find("reportingOwnerRelationship")
        r = []
        if truthy(val(rel, "isDirector")):
            r.append("Director")
        if truthy(val(rel, "isOfficer")):
            r.append(val(rel, "officerTitle") or "Officer")
        if truthy(val(rel, "isTenPercentOwner")):
            r.append("10% Owner")
        if truthy(val(rel, "isOther")):
            r.append(val(rel, "otherText") or "Other")
        roles.extend(x for x in r if x not in roles)

    plan = truthy(val(root, "aff10b5One"))
    acc = meta["path"].rsplit("/", 1)[-1].replace(".txt", "")
    cik_dir = meta["path"].split("/")[2]
    url = f"{SEC}/edgar/data/{cik_dir}/{acc.replace('-', '')}/{acc}-index.htm"

    trades = []
    for table, deriv in (("nonDerivativeTable", False), ("derivativeTable", True)):
        t = root.find(table)
        if t is None:
            continue
        for tx in list(t):
            if not tx.tag.endswith("Transaction"):
                continue
            code = val(tx, "transactionCoding/transactionCode")
            shares = num(val(tx, "transactionAmounts/transactionShares"))
            price = num(val(tx, "transactionAmounts/transactionPricePerShare"))
            trades.append({
                "trade_date": (val(tx, "transactionDate") or "")[:10],
                "filed_date": meta["filed"],
                "ticker": ticker,
                "company": company,
                "insider": "; ".join(o for o in owners if o),
                "role": ", ".join(roles),
                "code": code,
                "action": CODE_MEANING.get(code, code),
                "shares": shares,
                "price": price,
                "value": round(shares * price, 2) if shares and price else None,
                "shares_after": num(val(tx, "postTransactionAmounts/sharesOwnedFollowingTransaction")),
                "ownership": {"D": "direct", "I": "indirect"}.get(
                    val(tx, "ownershipNature/directOrIndirectOwnership"), None),
                "security": val(tx, "securityTitle"),
                "derivative": deriv,
                "plan_10b5_1": plan,
                "form": meta["form"],
                "issuer_cik": issuer_cik,
                "accession": acc,
                "url": url,
            })
    return trades


# ----------------------------------------------------------------- duplicates
def _who(name):
    return " ".join(str(name or "").upper().replace(",", " ").replace(".", " ").split())


def dedupe_trades(rows):
    """One row per real trade. The same trade can arrive in several Form 4 filings:
      - an amendment (4/A) restating a trade already filed: the latest filing is kept (it corrects the earlier one)
      - the same person filing it twice (same trade and same holding afterwards): the latest is kept
      - related owners (a fund and its managers) each reporting one indirect trade (same trade, same indirect
        holding afterwards): kept once, with every reporting name joined ("A; B")
    Separate trades stay separate: two buys of the same size on one day show a different holding afterwards."""
    def trade_key(r):
        return (str(r.get("ticker") or "").upper(), r.get("trade_date"), r.get("code"), r.get("shares"), r.get("price"),
                bool(r.get("derivative")), str(r.get("security") or "").lower())
    uniq, seen = [], set()
    for r in rows:                                    # the very same line twice (in one filing, or the filing loaded twice)
        sig = json.dumps(r, sort_keys=True, default=str)
        if sig not in seen:
            seen.add(sig)
            uniq.append(r)
    order = sorted(uniq, key=lambda r: (str(r.get("filed_date") or ""), str(r.get("accession") or "")))   # oldest filing first
    kept, by_person, by_holding = [], {}, {}
    for r in order:
        k, who = trade_key(r), _who(r.get("insider"))
        amend = str(r.get("form") or "").upper().endswith("/A")
        pk = k + (who, r.get("shares_after"))
        i = by_person.get(pk)
        if i is None and amend:                       # an amendment of this person's trade, even if it corrected the holding
            i = next((j for j, x in enumerate(kept) if x is not None and trade_key(x) == k and _who(x.get("insider")) == who
                      and x.get("accession") != r.get("accession")), None)
        if i is not None and kept[i].get("accession") != r.get("accession"):
            kept[i] = dict(r, insider=kept[i]["insider"] if ";" in str(kept[i].get("insider")) else r.get("insider"))   # latest filing wins
            by_person[pk] = i
            continue
        hk = k + (r.get("ownership"), r.get("shares_after"))
        j = by_holding.get(hk)
        if r.get("ownership") == "indirect" and r.get("shares_after") is not None and j is not None \
                and kept[j].get("accession") != r.get("accession"):
            x = kept[j]
            names = [n for n in str(x.get("insider") or "").split("; ") if n]
            for n in str(r.get("insider") or "").split("; "):
                if n and _who(n) not in {_who(m) for m in names}:
                    names.append(n)
            roles = [q for q in str(x.get("role") or "").split(", ") if q]
            roles += [q for q in str(r.get("role") or "").split(", ") if q and q not in roles]
            kept[j] = dict(x, insider="; ".join(names), role=", ".join(roles), reported_by=len(names))
            by_person[pk] = j
            continue
        kept.append(dict(r))
        by_person[pk] = len(kept) - 1
        by_holding.setdefault(hk, len(kept) - 1)
    return [r for r in kept if r is not None]


# ----------------------------------------------------------------- cache
def cache_path(accpath):
    return os.path.join(CACHE_DIR, accpath.rsplit("/", 1)[-1].replace(".txt", ".json"))


def load_cached(accpath):
    p = cache_path(accpath)
    if os.path.exists(p):
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None
    return None


def save_cached(accpath, trades):
    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(cache_path(accpath), "w", encoding="utf-8") as f:
        json.dump(trades, f)


def prune_cache(days_keep=30):
    if not os.path.isdir(CACHE_DIR):
        return
    cutoff = time.time() - days_keep * 86400
    for name in os.listdir(CACHE_DIR):
        p = os.path.join(CACHE_DIR, name)
        try:
            if os.path.getmtime(p) < cutoff:
                os.remove(p)
        except OSError:
            pass


# ----------------------------------------------------------------- main
def parse_args():
    ap = argparse.ArgumentParser(description="Scan SEC Form 4 filings for recent insider trades.")
    ap.add_argument("--days", type=int, default=7, help="trade-date window in days (default 7)")
    ap.add_argument("--codes", nargs="+", default=["P", "S"],
                    help="transaction codes to keep (default: P S). Use ALL for every code.")
    ap.add_argument("--min-value", type=float, default=0,
                    help="minimum trade value in dollars (default 0)")
    ap.add_argument("--no-plan", action="store_true", help="drop 10b5-1 planned trades")
    ap.add_argument("--ticker", nargs="+", help="only these tickers, e.g. --ticker NVDA AAPL")
    ap.add_argument("-o", "--output", help="output file name; .json is added if missing")
    ap.add_argument("--user-agent", default=os.environ.get("SEC_USER_AGENT"),
                    help="'Your Name you@example.com' (or set SEC_USER_AGENT)")
    a = ap.parse_args()
    if not a.user_agent or "@" not in a.user_agent:
        ap.error('the SEC requires a User-Agent with your name and email: '
                 'set SEC_USER_AGENT or pass --user-agent "Your Name you@example.com"')
    if a.days < 1:
        ap.error("--days must be at least 1")
    a.codes = None if [c.upper() for c in a.codes] == ["ALL"] else {c.upper() for c in a.codes}
    a.ticker = {t.upper() for t in a.ticker} if a.ticker else None
    return a


def in_folder(name, folder):
    """A bare file name goes into the <folder> sub folder next to this script; a path is used as given."""
    if os.path.dirname(name):
        return name
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)), folder)
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, name)


def main():
    a = parse_args()
    sec = Sec(a.user_agent)
    cutoff = (date.today() - timedelta(days=a.days)).isoformat()

    log(f"Reading EDGAR daily indexes for the last {a.days} days...")
    filings = recent_filings(sec, a.days)
    log(f"{len(filings)} Form 4 filings to check")

    trades, cached, failed = [], 0, 0
    for i, f in enumerate(filings, 1):
        rows = load_cached(f["path"])
        if rows is not None:
            cached += 1
        else:
            text = sec.get(f"{SEC}/{f['path']}")
            xml = extract_xml(text) if text else None
            if not xml:
                failed += 1
                continue
            try:
                rows = parse_form4(xml, f)
            except ET.ParseError:
                failed += 1
                continue
            save_cached(f["path"], rows)
        trades.extend(rows)
        if i % 250 == 0:
            log(f"  {i}/{len(filings)} filings checked")

    keep = []
    for t in trades:
        if not t["trade_date"] or t["trade_date"] < cutoff:
            continue
        if a.codes and t["code"] not in a.codes:
            continue
        if a.ticker and t["ticker"] not in a.ticker:
            continue
        if a.no_plan and t["plan_10b5_1"]:
            continue
        if a.min_value and (t["value"] or 0) < a.min_value:
            continue
        keep.append(t)
    n0 = len(keep)
    keep = dedupe_trades(keep)
    if n0 != len(keep):
        log(f"  {n0 - len(keep)} duplicate filing(s) of the same trades left out")
    keep.sort(key=lambda t: t["value"] or 0, reverse=True)

    text = "[\n" + ",\n".join(json.dumps(t) for t in keep) + "\n]\n"
    if a.output:
        fn = a.output if a.output.lower().endswith(".json") else a.output + ".json"
        fn = in_folder(fn, "insiders")                  # bare names go in insiders/
        with open(fn, "w", encoding="utf-8") as fh:
            fh.write(text)
        log(f"Wrote {len(keep)} trades to {os.path.abspath(fn)}")
    else:
        sys.stdout.write(text)

    buys = sum(1 for t in keep if t["code"] == "P")
    sells = sum(1 for t in keep if t["code"] == "S")
    log(f"Done: {len(keep)} trades ({buys} buys, {sells} sells) | "
        f"{sec.requests} requests, {cached} from cache, {failed} unreadable")
    prune_cache()


if __name__ == "__main__":
    main()
