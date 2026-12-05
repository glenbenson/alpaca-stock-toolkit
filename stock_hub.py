"""
stock_hub.py - one local web app (tabs) for all the stock tools in this folder.

    python stock_hub.py              # opens http://127.0.0.1:8770
    python stock_hub.py --no-browser # for PM2 / Task Scheduler
    python stock_hub.py --port 9000
    python stock_hub.py --host 0.0.0.0  # also reachable from other computers on your home network

Tabs: Account, Breakout scanner (+ results, performance, history), Insider trades,
Stock check (MA / RSI), Ticker lookup, IPO calendar, Watchlists, JSON viewer.

Read-only: it never places, changes or cancels orders. Only reachable from this computer.
Needs APCA_API_KEY_ID / APCA_API_SECRET_KEY (and SEC_USER_AGENT for insider data) in the
environment, or set the SEC name/email in the app's Settings.
"""
import argparse
import ipaddress
import socket
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import ma_web      # noqa: E402  (ticker-file helpers)

PAGE = os.path.join(HERE, "hub.html")
PY = sys.executable
TICKER = ma_web.TICKER
JSON_NAME = re.compile(r"^(?:(breakouts|insiders|news|options)/)?([\w\-. ()+]+\.json)$")   # optional sub folder
SUBFOLDERS = ("breakouts", "insiders", "news", "options")


def json_path(name):
    """Full path for a file name from the page, e.g. 'breakouts/bo_x.json'; None if not allowed."""
    m = JSON_NAME.match(name or "")
    if not m or m.group(2).startswith("."):
        return None
    return os.path.join(HERE, m.group(1), m.group(2)) if m.group(1) else os.path.join(HERE, m.group(2))
TRADING = "https://paper-api.alpaca.markets/v2"
DATA = "https://data.alpaca.markets/v2/stocks"
SCRIPTS = {"breakout": "breakout_scan.py", "insider_scan": "insider_scan.py", "insider_lookup": "insider_lookup.py",
           "ma": "ma_check.py", "rsi": "rsi_check.py", "ipo": "ipolist.py", "tracker": "scan_tracker.py",
           "account": "account_overview.py", "news": "newsscanner.py",
           "options": "options_chain.py"}
OPTIONS_PAGE = os.path.join(HERE, "options.html")
NEWS_PAGE = os.path.join(HERE, "newsscanner.html")
JOBS = {}
JOBS_LOCK = threading.Lock()


def alpaca_headers():
    k, s = os.environ.get("APCA_API_KEY_ID"), os.environ.get("APCA_API_SECRET_KEY")
    return {"APCA-API-KEY-ID": k, "APCA-API-SECRET-KEY": s} if k and s else None


def clean(o):
    if isinstance(o, float) and (math.isnan(o) or math.isinf(o)):
        return None
    if isinstance(o, dict):
        return {k: clean(v) for k, v in o.items()}
    if isinstance(o, list):
        return [clean(v) for v in o]
    return o


# ------------------------------------------------------------------ parameter checking
class Bad(Exception):
    pass


def num(p, k, lo=None, hi=None, integer=False):
    v = p.get(k)
    if v in (None, ""):
        return None
    try:
        v = int(float(v)) if integer else float(v)
    except (TypeError, ValueError):
        raise Bad(f"{k} must be a number")
    if (lo is not None and v < lo) or (hi is not None and v > hi):
        raise Bad(f"{k} must be between {lo} and {hi}")
    return v


def choice(p, k, options):
    v = p.get(k)
    if v in (None, ""):
        return None
    if str(v) not in options:
        raise Bad(f"{k} must be one of {', '.join(options)}")
    return str(v)


def tickers(p, k="symbols", required=False, limit=500, allow_crypto=False):
    v = p.get(k) or []
    if isinstance(v, str):
        v = re.split(r"[\s,;]+", v)
    out = list(dict.fromkeys(str(t).strip().upper() for t in v if str(t).strip()))
    bad = [t for t in out if not TICKER.match(t) or ("/" in t and not allow_crypto)]
    if bad:
        raise Bad(f"Not a valid ticker: {', '.join(bad[:10])}")
    if required and not out:
        raise Bad("Enter at least one ticker.")
    if len(out) > limit:
        raise Bad(f"At most {limit} tickers at a time.")
    return out


def codes(p):
    v = p.get("codes") or ["P", "S"]
    if isinstance(v, str):
        v = v.split()
    v = [c.upper() for c in v]
    if v == ["ALL"]:
        return v
    if any(not re.fullmatch(r"[A-Z]", c) for c in v):
        raise Bad("codes must be single letters like P S, or ALL")
    return v


def ua_args(p):
    ua = (p.get("user_agent") or "").strip()
    if ua:
        if "@" not in ua or len(ua) > 200:
            raise Bad("The SEC name/email in Settings must look like: Your Name you@example.com")
        return ["--user-agent", ua]
    if not os.environ.get("SEC_USER_AGENT"):
        raise Bad("The SEC needs your name and email for insider data: open Settings (gear, top right) and enter it.")
    return []


def build_command(tool, p):
    """Turn a tool name + parameters from the page into a safe command line."""
    if tool not in SCRIPTS:
        raise Bad("Unknown tool")
    cmd = [PY, os.path.join(HERE, SCRIPTS[tool])]
    timeout = 600
    if tool == "breakout":
        cmd += ["--stdout"]
        m = choice(p, "mode", ["early", "breakout", "both"])
        if m: cmd += ["--mode", m]
        for k, flag, lo, hi, i in (("min_price", "--min-price", 0, 100000, False), ("max_price", "--max-price", 0, 100000, False),
                                   ("min_dollar_volume", "--min-dollar-volume", 0, 1e12, False), ("top", "--top", 1, 500, True),
                                   ("min_score", "--min-score", 0, 100, False), ("pivot_pct", "--pivot-pct", 0, 100, False),
                                   ("min_tight", "--min-tight", 0, 100, False), ("min_accum", "--min-accum", 0, 100, False),
                                   ("min_rvol", "--min-rvol", 0, 100, False), ("within", "--within", 1, 30, True),
                                   ("insider_days", "--insider-days", 1, 365, True), ("min_adr", "--min-adr", 0, 50, False)):
            v = num(p, k, lo, hi, i)
            if v is not None: cmd += [flag, str(v)]
        for k, flag, opts in (("vol_mode", "--vol-mode", ["dryup", "rising", "ignore"]),
                              ("market_ma", "--market-ma", ["20", "50", "200"]),
                              ("resistance", "--resistance", ["auto", "range", "20", "50", "252"])):
            v = choice(p, k, opts)
            if v: cmd += [flag, v]
        for k, flag in (("skip_weak_market", "--skip-weak-market"), ("no_insider", "--no-insider"),
                        ("include_etfs", "--include-etfs"), ("no_trend_filter", "--no-trend-filter"),
                        ("require_stacked", "--require-stacked"), ("require_vcp", "--require-vcp"),
                        ("require_pocket_pivot", "--require-pocket-pivot"), ("no_setup_bonus", "--no-setup-bonus")):
            if p.get(k): cmd.append(flag)
        syms = tickers(p)
        if syms: cmd += ["--symbols", *syms]
        if not p.get("no_insider"):
            ua = (p.get("user_agent") or "").strip()
            if ua and "@" in ua: cmd += ["--user-agent", ua]
        timeout = 2400
    elif tool == "insider_scan":
        cmd += ["--days", str(num(p, "days", 1, 90, True) or 7), "--codes", *codes(p)]
        v = num(p, "min_value", 0, 1e12)
        if v: cmd += ["--min-value", str(v)]
        if p.get("no_plan"): cmd.append("--no-plan")
        syms = tickers(p)
        if syms: cmd += ["--ticker", *syms]
        cmd += ua_args(p)
        timeout = 3600
    elif tool == "insider_lookup":
        cmd += tickers(p, required=True, limit=100)
        cmd += ["--days", str(num(p, "days", 1, 1825, True) or 90), "--codes", *codes(p)]
        v = num(p, "min_value", 0, 1e12)
        if v: cmd += ["--min-value", str(v)]
        if p.get("no_plan"): cmd.append("--no-plan")
        cmd += ua_args(p)
        timeout = 1800
    elif tool == "ma":
        cmd += tickers(p, required=True, limit=300)
        if p.get("only_above"): cmd.append("--only-above")
    elif tool == "rsi":
        cmd += tickers(p, required=True, limit=300, allow_crypto=True)
        cmd += ["--period", str(num(p, "period", 2, 200, True) or 14)]
        cmd += ["--timeframe", choice(p, "timeframe", sorted(ma_web.TIMEFRAMES)) or "1Day"]
        for k, flag in (("overbought", "--overbought"), ("oversold", "--oversold")):
            v = num(p, k, 1, 99)
            if v is not None: cmd += [flag, str(v)]
        o = choice(p, "only", ["overbought", "oversold", "extreme"])
        if o: cmd += ["--only", o]
    elif tool == "ipo":
        cmd += [str(num(p, "days", 0, 120, True) or 14), "--json"]
        v = num(p, "recent", 0, 365, True)
        if v: cmd += ["--recent", str(v)]
        v = num(p, "min_size", 0, 1e6)
        if v: cmd += ["--min-size", str(v)]
        if p.get("filed"): cmd.append("--filed")
        ex = (p.get("exchange") or "").strip()
        if ex:
            if not re.fullmatch(r"[A-Za-z ]{2,20}", ex): raise Bad("exchange looks wrong")
            cmd += ["--exchange", ex]
    elif tool == "tracker":
        h = p.get("horizons") or [1, 5, 10, 20]
        try:
            h = [int(x) for x in (h.split() if isinstance(h, str) else h)][:8]
        except ValueError:
            raise Bad("horizons must be whole numbers")
        if any(x < 1 or x > 250 for x in h): raise Bad("horizons must be 1-250 days")
        cmd += ["--horizons", *map(str, h), "-o", "tracker_results"]
        if p.get("all_appearances"): cmd.append("--all-appearances")
    elif tool == "news":
        cmd += tickers(p, required=True, limit=200)
        cmd += ["--days", str(num(p, "days", 0.1, 60) or 3), "--limit", str(num(p, "limit", 1, 100, True) or 10), "--save"]
        if p.get("relevant"): cmd.append("--relevant")
        if p.get("ai"): cmd.append("--ai")
        timeout = 900
    elif tool == "options":
        cmd += tickers(p, required=True, limit=100)
        dd = num(p, "days", 1, 1100, True)
        cmd += ["--days", str(dd)] if dd else ["--months", str(num(p, "months", 0.1, 36) or 8)]
        cmd += ["--type", choice(p, "type", ["call", "put", "both"]) or "both", "--show", "0"]
        cmd += ["--moneyness", choice(p, "moneyness", ["all", "itm", "atm", "otm"]) or "all"]
        for k, flag, lo, hi, i in (("near", "--near", 0.5, 500, False), ("min_oi", "--min-oi", 0, 10**7, True),
                                   ("min_volume", "--min-volume", 0, 10**7, True), ("min_days", "--min-days", 0, 1100, True)):
            v = num(p, k, lo, hi, i)
            if v: cmd += [flag, str(v)]
        if p.get("no_quotes"): cmd.append("--no-quotes")
        f = choice(p, "feed", ["indicative", "opra"])
        if f: cmd += ["--feed", f]
        timeout = 1800
    elif tool == "account":
        cmd += ["--json", "--days", str(num(p, "days", 1, 3650, True) or 30)]
        timeout = 120
    return cmd, timeout


# ------------------------------------------------------------------ background jobs
class Job:
    def __init__(self, tool, cmd, timeout):
        self.id = uuid.uuid4().hex[:10]
        self.tool, self.cmd, self.timeout = tool, cmd, timeout
        self.status, self.log, self.result, self.error = "running", [], None, None
        self.started, self.finished = time.time(), None
        self.proc = None

    def run(self):
        try:
            self.proc = subprocess.Popen(self.cmd, cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                         text=True, encoding="utf-8", errors="replace",
                                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            out = []
            t = threading.Thread(target=lambda: out.append(self.proc.stdout.read()), daemon=True)
            t.start()
            for line in self.proc.stderr:
                line = line.rstrip()
                if line:
                    self.log.append(line)
                    del self.log[:-300]
                if time.time() - self.started > self.timeout:
                    self.proc.kill()
                    raise TimeoutError
            self.proc.wait(timeout=max(5, self.timeout - (time.time() - self.started)))
            t.join(10)
            if self.status == "cancelled":
                return
            if self.proc.returncode != 0:
                self.status = "error"
                self.error = self.log[-1] if self.log else f"{self.tool} failed (exit {self.proc.returncode})"
                return
            self.result = self.parse("".join(out))
            self.status = "done"
        except TimeoutError:
            self.status, self.error = "error", f"Stopped after {self.timeout // 60} minutes."
        except Exception as e:
            self.status, self.error = "error", f"{e.__class__.__name__}: {e}"
        finally:
            self.finished = time.time()

    def parse(self, stdout):
        if self.tool == "tracker":
            out = {}
            for k, fn in (("picks", "tracker_results.json"), ("summary", "tracker_results_summary.json")):
                with open(os.path.join(HERE, fn), encoding="utf-8") as f:
                    out[k] = json.load(f)
            return out
        if self.tool == "options":
            name = next((m.group(1) for l in self.log for m in [re.search(r"contracts to ((?:options/)?opt_[\w\-.+]+?\.json) and", l)] if m), None)
            if not name:
                raise ValueError("the options scan did not save a file")
            with open(json_path(name), encoding="utf-8") as f:
                rows = json.load(f)
            with open(json_path(name[:-5] + "_summary.json"), encoding="utf-8") as f:
                summary = json.load(f)
            return {"file": name, "rows": rows, "summary": summary}
        if self.tool == "news":
            name = next((m.group(1) for l in self.log for m in [re.search(r"stories to ((?:news/)?news_[\w\-.+]+?\.json) and", l)] if m), None)
            if not name:
                raise ValueError("the news scan did not save a file")
            with open(json_path(name), encoding="utf-8") as f:
                rows = json.load(f)
            with open(json_path(name[:-5] + "_summary.json"), encoding="utf-8") as f:
                summary = json.load(f)
            return {"file": name, "rows": rows, "summary": summary}
        text = stdout.strip()
        if not text:
            return []
        try:
            return json.loads(text)
        except ValueError:
            m = re.search(r"(\[.*\]|\{.*\})\s*$", text, re.S)      # JSON after other printed text
            if m:
                return json.loads(m.group(1))
            raise ValueError("the script did not return JSON")

    def view(self, full=False):
        d = {"id": self.id, "tool": self.tool, "status": self.status, "error": self.error,
             "elapsed": round((self.finished or time.time()) - self.started, 1),
             "log": self.log[-40:] if not full else self.log}
        if self.status == "done":
            d["result"] = self.result
        return d


def start_job(tool, params):
    cmd, timeout = build_command(tool, params)
    job = Job(tool, cmd, timeout)
    with JOBS_LOCK:
        for k in [k for k, j in JOBS.items() if j.finished and time.time() - j.finished > 3600]:
            del JOBS[k]
        JOBS[job.id] = job
    threading.Thread(target=job.run, daemon=True).start()
    return job


# ------------------------------------------------------------------ direct lookups
def market_status():
    h = alpaca_headers()
    out = {"alpaca_keys": bool(h), "sec_user_agent": bool(os.environ.get("SEC_USER_AGENT")),
           "folder": HERE, "server_time": datetime.now().isoformat(timespec="seconds")}
    if h:
        try:
            r = requests.get(f"{TRADING}/clock", headers=h, timeout=10)
            r.raise_for_status()
            out["clock"] = r.json()
        except Exception as e:
            out["clock_error"] = str(e)
    return out


def sma(v, n):
    return sum(v[-n:]) / n if len(v) >= n else None


def rsi(closes, n=14):
    if len(closes) <= n:
        return None
    gains = [max(closes[i] - closes[i - 1], 0) for i in range(1, len(closes))]
    losses = [max(closes[i - 1] - closes[i], 0) for i in range(1, len(closes))]
    ag, al = sum(gains[:n]) / n, sum(losses[:n]) / n
    for g, l in zip(gains[n:], losses[n:]):
        ag, al = (ag * (n - 1) + g) / n, (al * (n - 1) + l) / n
    return 100.0 if al == 0 else 100 - 100 / (1 + ag / al)


def lookup(sym):
    h = alpaca_headers()
    if not h:
        raise Bad("APCA_API_KEY_ID / APCA_API_SECRET_KEY are not set in the window that started stock_hub.py")
    out = {"symbol": sym}
    r = requests.get(f"{TRADING}/assets/{sym}", headers=h, timeout=15)
    if r.status_code == 404:
        raise Bad(f"{sym} is not a symbol Alpaca knows")
    a = r.json()
    out.update({"name": a.get("name"), "exchange": a.get("exchange"), "tradable": a.get("tradable"),
                "shortable": a.get("shortable"), "easy_to_borrow": a.get("easy_to_borrow"),
                "fractionable": a.get("fractionable"), "status": a.get("status")})
    end = (datetime.now(timezone.utc) - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
    start = (datetime.now(timezone.utc) - timedelta(days=1620)).strftime("%Y-%m-%d")
    bars, token = [], None
    while True:
        prm = {"timeframe": "1Day", "start": start, "end": end, "limit": 10000, "feed": "sip", "adjustment": "all"}
        if token: prm["page_token"] = token
        r = requests.get(f"{DATA}/{sym}/bars", headers=h, params=prm, timeout=20)
        if r.status_code == 403:
            prm["feed"] = "iex"; r = requests.get(f"{DATA}/{sym}/bars", headers=h, params=prm, timeout=20)
        r.raise_for_status()
        j = r.json()
        bars += j.get("bars") or []
        token = j.get("next_page_token")
        if not token:
            break
    try:
        t = requests.get(f"{DATA}/trades/latest", headers=h, params={"symbols": sym, "feed": "iex"}, timeout=15).json()
        tr = (t.get("trades") or {}).get(sym) or {}
        out["price"], out["price_time"] = tr.get("p"), tr.get("t")
    except Exception:
        pass
    closes = [b["c"] for b in bars]
    if closes:
        out["price"] = out.get("price") or closes[-1]
        p = out["price"]
        yr = bars[-252:]
        vols = [b["v"] for b in bars]
        trs = [max(b["h"] - b["l"], abs(b["h"] - pb["c"]), abs(b["l"] - pb["c"])) for pb, b in zip(bars[-15:-1], bars[-14:])]
        def chg(n):
            return round((p / closes[-n - 1] - 1) * 100, 2) if len(closes) > n else None
        out.update({
            "last_close": closes[-1], "last_close_date": bars[-1]["t"][:10],
            "sma20": sma(closes, 20), "sma50": sma(closes, 50), "sma200": sma(closes, 200),
            "rsi14": rsi(closes[-300:]), "high_52w": max(b["h"] for b in yr), "low_52w": min(b["l"] for b in yr),
            "avg_volume_50": sma(vols, 50), "volume_last": vols[-1],
            "avg_dollar_volume_50": (sma(vols, 50) or 0) * (sma(closes, 50) or 0),
            "atr14_pct": round(sum(trs) / len(trs) / closes[-1] * 100, 2) if trs else None,
            "chg_1d": chg(1), "chg_5d": chg(5), "chg_1m": chg(21), "chg_3m": chg(63), "chg_6m": chg(126), "chg_1y": chg(252),
        })
        out["pct_from_high"] = round((p / out["high_52w"] - 1) * 100, 2)
        out["pct_from_low"] = round((p / out["low_52w"] - 1) * 100, 2)
        for k in ("sma20", "sma50", "sma200"):
            if out[k]: out[f"pct_vs_{k}"] = round((p / out[k] - 1) * 100, 2)
    out["bars"] = [{"t": b["t"][:10], "o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"], "v": b["v"]} for b in bars[-1110:]]
    # appearances in saved breakout scans
    hits = []
    for fn in [x["name"] for x in list_files() if re.search(r"(^|/)bo_.*_scan\.json$", x["name"])][:150]:
        try:
            with open(json_path(fn), encoding="utf-8") as f:
                for row in json.load(f):
                    if isinstance(row, dict) and str(row.get("symbol", "")).upper() == sym:
                        hits.append({"file": fn, "scanner": row.get("scanner"), "grade": row.get("grade"),
                                     "score": row.get("score"), "price": row.get("price"), "as_of": row.get("as_of"),
                                     "summary": row.get("summary")})
        except (OSError, ValueError):
            continue
    out["scan_hits"] = hits
    return clean(out)


def et_offset(day):
    """US Eastern UTC offset (hours) on a date: -4 in daylight saving time, else -5."""
    y = day.year
    mar = datetime(y, 3, 8); dst_start = mar + timedelta(days=(6 - mar.weekday()) % 7)     # 2nd Sunday of March
    nov = datetime(y, 11, 1); dst_end = nov + timedelta(days=(6 - nov.weekday()) % 7)      # 1st Sunday of November
    return -4 if dst_start.date() <= day < dst_end.date() else -5


def intraday(sym, rng, warmup=0):
    """Regular-hours intraday bars for the last 1 or 5 trading days, with VWAP per day.
    warmup = extra earlier bars to include so long trend lines can start at the first bar."""
    h = alpaca_headers()
    if not h:
        raise Bad("Alpaca keys are not set")
    ndays, tf = {"1d": (1, "5Min"), "5d": (5, "15Min"), "2w": (10, "30Min"), "1m": (21, "30Min")}[rng]
    per_session = {"5Min": 78, "15Min": 26, "30Min": 13}[tf]
    extra = min(25, -(-int(warmup) // per_session)) if warmup else 0        # earlier sessions needed for warm-up
    today = datetime.now(timezone.utc).date()
    cal = requests.get(f"{TRADING}/calendar", headers=h, timeout=15,
                       params={"start": (today - timedelta(days=14 + int(extra * 1.6))).isoformat(), "end": today.isoformat()}).json()
    now = datetime.now(timezone.utc)
    sessions = []
    for c in cal:
        day = datetime.strptime(c["date"], "%Y-%m-%d").date()
        off = timedelta(hours=et_offset(day))
        o = datetime.strptime(c["date"] + c["open"], "%Y-%m-%d%H:%M").replace(tzinfo=timezone.utc) - off
        cl = datetime.strptime(c["date"] + c["close"], "%Y-%m-%d%H:%M").replace(tzinfo=timezone.utc) - off
        if o < now:                                  # skip a session that hasn't opened yet
            sessions.append((c["date"], o, cl))
    sessions = sessions[-(ndays + extra):]
    if not sessions:
        raise Bad("No recent trading sessions found")
    window = sessions[-ndays:]
    start = sessions[0][1]
    end = min(sessions[-1][2], now - timedelta(minutes=16))
    bars, token, feed = [], None, "sip"
    while True:
        p = {"timeframe": tf, "start": start.strftime("%Y-%m-%dT%H:%M:%SZ"), "end": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
             "limit": 10000, "feed": feed, "adjustment": "all"}
        if token:
            p["page_token"] = token
        r = requests.get(f"{DATA}/{sym}/bars", headers=h, params=p, timeout=20)
        if r.status_code == 403 and feed == "sip":
            feed, token, bars = "iex", None, []
            continue
        r.raise_for_status()
        j = r.json()
        bars += j.get("bars") or []
        token = j.get("next_page_token")
        if not token:
            break
    out, day_of = [], {}
    for b in bars:
        t = datetime.fromisoformat(b["t"].replace("Z", "+00:00"))
        for dname, o, cl in sessions:
            if o <= t < cl:
                day_of[b["t"]] = dname
                break
    pv = vv = 0.0
    cur = None
    for b in bars:
        dname = day_of.get(b["t"])
        if not dname:
            continue                                 # pre- or after-market bar
        if dname != cur:
            cur, pv, vv = dname, 0.0, 0.0
        typical = (b["h"] + b["l"] + b["c"]) / 3
        pv += typical * b["v"]; vv += b["v"]
        out.append({"t": b["t"], "day": dname, "o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"], "v": b["v"],
                    "vwap": round(pv / vv, 4) if vv else b["c"]})
    prev_close = None
    try:
        d = requests.get(f"{DATA}/{sym}/bars", headers=h, timeout=15, params={
            "timeframe": "1Day", "feed": "sip", "adjustment": "all", "limit": 10,
            "start": (datetime.strptime(window[0][0], "%Y-%m-%d") - timedelta(days=10)).strftime("%Y-%m-%d"),
            "end": window[0][0]}).json().get("bars") or []
        before = [x for x in d if x["t"][:10] < window[0][0]]
        prev_close = before[-1]["c"] if before else None
    except Exception:
        pass
    names = {w[0] for w in window}
    start_i = next((k for k, b in enumerate(out) if b["day"] in names), len(out))
    return clean({"symbol": sym, "range": rng, "timeframe": tf, "feed": feed, "sessions": [w[0] for w in window],
                  "window_start": start_i,
                  "prev_close": prev_close, "bars": out,
                  "note": None if start_i < len(out) else "No intraday bars yet for this session"})


def alpaca_watchlists():
    h = alpaca_headers()
    if not h:
        raise Bad("Alpaca keys are not set")
    r = requests.get(f"{TRADING}/watchlists", headers=h, timeout=15)
    r.raise_for_status()
    out = []
    for w in r.json():
        d = requests.get(f"{TRADING}/watchlists/{w['id']}", headers=h, timeout=15).json()
        out.append({"name": w.get("name"), "tickers": [a.get("symbol") for a in d.get("assets") or []]})
    return out


def list_files():
    out = []
    for sub in ("",) + SUBFOLDERS:
        folder = os.path.join(HERE, sub)
        if not os.path.isdir(folder):
            continue
        for f in os.listdir(folder):
            name = f"{sub}/{f}" if sub else f
            p = os.path.join(folder, f)
            if json_path(name) and os.path.isfile(p):
                out.append({"name": name, "bytes": os.path.getsize(p), "mtime": os.path.getmtime(p)})
    out.sort(key=lambda x: -x["mtime"])
    return out


# ------------------------------------------------------------------ web server
def client_kind(ip):
    """'local' (this PC), 'lan' (home network) or 'outside'."""
    try:
        a = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return "outside"
    if getattr(a, "ipv4_mapped", None):
        a = a.ipv4_mapped
    if a.is_loopback:
        return "local"
    return "lan" if (a.is_private or a.is_link_local) else "outside"


def lan_address():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))          # no traffic is sent; just picks the LAN interface
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def gate(self):
        """Only this PC and computers on the home network may use the app."""
        if client_kind(self.client_address[0]) == "outside":
            self.send(403, {"error": "Stock Hub only answers computers on your home network."})
            return False
        return True

    def send(self, code, body, ctype="application/json", extra=None):
        data = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body)).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 20_000_000:
            raise Bad("request too large")
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            raise Bad("bad JSON in request")

    def guard(self, fn):
        try:
            fn()
        except Bad as e:
            self.send(400, {"error": str(e)})
        except requests.RequestException as e:
            self.send(502, {"error": f"Alpaca/SEC request failed: {e}"})
        except Exception as e:
            self.send(500, {"error": f"{e.__class__.__name__}: {e}"})

    def do_POST(self):
        url = urlparse(self.path)
        if not self.gate():
            return
        origin = self.headers.get("Origin")
        if origin is not None and origin != f"http://{self.headers.get('Host', '')}":   # blocks other web sites
            return self.send(403, {"error": "forbidden"})

        def go():
            if url.path == "/api/job":
                b = self.body()
                job = start_job(b.get("tool"), b.get("params") or {})
                return self.send(200, job.view())
            m = re.fullmatch(r"/api/job/(\w+)/cancel", url.path)
            if m:
                job = JOBS.get(m.group(1))
                if not job:
                    raise Bad("no such job")
                if job.status == "running" and job.proc:
                    job.status = "cancelled"
                    job.proc.kill()
                return self.send(200, job.view())
            if url.path == "/api/save":
                b = self.body()
                name = str(b.get("name") or "").strip()
                if not name.lower().endswith(".json"):
                    name += ".json"
                path = json_path(name)
                if not path:
                    raise Bad("File names may only use letters, numbers, spaces, - _ . ( ) + (optionally in breakouts/, insiders/, news/ or options/)")
                rows = b.get("rows")
                if not isinstance(rows, list):
                    raise Bad("nothing to save")
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w", encoding="utf-8") as f:
                    f.write("[\n" + ",\n".join(json.dumps(r) for r in rows) + "\n]\n")
                return self.send(200, {"saved": name, "rows": len(rows)})
            self.send(404, {"error": "not found"})
        self.guard(go)

    def do_GET(self):
        url = urlparse(self.path)
        if not self.gate():
            return
        q = {k: v[0] for k, v in parse_qs(url.query).items()}

        def go():
            if url.path in ("/", "/index.html", "/hub.html"):
                with open(PAGE, "rb") as f:
                    return self.send(200, f.read(), "text/html; charset=utf-8")
            if url.path in ("/options", "/options.html"):
                with open(OPTIONS_PAGE, "rb") as f:
                    return self.send(200, f.read(), "text/html; charset=utf-8")
            if url.path in ("/news", "/newsscanner.html"):
                with open(NEWS_PAGE, "rb") as f:
                    return self.send(200, f.read(), "text/html; charset=utf-8")
            if url.path == "/api/status":
                return self.send(200, market_status())
            m = re.fullmatch(r"/api/job/(\w+)", url.path)
            if m:
                job = JOBS.get(m.group(1))
                return self.send(200, job.view()) if job else self.send(404, {"error": "That job is gone (server restarted?)"})
            if url.path == "/api/performance":
                syms = tickers(q, required=True)
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", q.get("start", "")):
                    raise Bad("start must be YYYY-MM-DD")
                import perf_api
                return self.send(200, clean(perf_api.performance(syms, q["start"])))
            if url.path == "/api/intraday":
                sym = q.get("symbol", "").strip().upper()
                if not TICKER.match(sym) or "/" in sym:
                    raise Bad("Enter a stock ticker")
                if q.get("range") not in ("1d", "5d", "2w", "1m"):
                    raise Bad("range must be 1d, 5d, 2w or 1m")
                try:
                    warm = max(0, min(500, int(q.get("warmup", "0") or 0)))
                except ValueError:
                    warm = 0
                return self.send(200, intraday(sym, q["range"], warm))
            if url.path == "/api/lookup":
                sym = q.get("symbol", "").strip().upper()
                if not TICKER.match(sym) or "/" in sym:
                    raise Bad("Enter a stock ticker")
                return self.send(200, lookup(sym))
            if url.path == "/api/files":
                return self.send(200, {"files": list_files()})
            if url.path == "/api/file":
                name = q.get("name", "")
                if name == "@newest_bo":
                    bo = sorted((f["name"] for f in list_files() if re.search(r"(^|/)bo_.*_scan\.json$", f["name"])), key=lambda n: n.split("/")[-1], reverse=True)
                    if not bo:
                        return self.send(404, {"error": "No bo_ scan files yet"})
                    name = bo[0]
                path = json_path(name)
                if not path or not os.path.isfile(path):
                    return self.send(404, {"error": f"No such file: {name}"})
                with open(path, "rb") as f:
                    return self.send(200, f.read(), "application/json", {"X-File-Name": name})
            if url.path == "/api/tickfiles":
                return self.send(200, {"files": ma_web.tick_files()})
            if url.path == "/api/tickfile":
                name = q.get("name", "")
                if name not in ma_web.tick_files():
                    raise Bad(f"No such ticker file: {name}")
                return self.send(200, {"name": name, "tickers": ma_web.read_tick_file(os.path.join(HERE, name))})
            if url.path == "/api/alpaca_watchlists":
                return self.send(200, {"watchlists": alpaca_watchlists()})
            if url.path == "/api/tos":
                if client_kind(self.client_address[0]) != "local":
                    return self.send(403, {"error": "thinkorswim links only work on the PC running Stock Hub (use the magnifier for Ticker Lookup)."})
                sym = q.get("symbol", "").strip().upper()
                if not TICKER.match(sym):
                    raise Bad("Not a valid ticker.")
                import tos_link
                try:
                    return self.send(200, {"ok": True, "window": tos_link.send_symbol(sym)})
                except RuntimeError as e:
                    return self.send(502, {"error": str(e)})
            self.send(404, {"error": "not found"})
        self.guard(go)


def main():
    ap = argparse.ArgumentParser(description="Stock tools web app")
    ap.add_argument("--port", type=int, default=8770)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--host", default="127.0.0.1",
                    help="127.0.0.1 = this PC only (default); 0.0.0.0 = also other computers on your home network")
    a = ap.parse_args()
    if not os.path.exists(PAGE):
        sys.exit(f"Missing hub.html in {HERE}")
    if not alpaca_headers():
        print("Warning: APCA_API_KEY_ID / APCA_API_SECRET_KEY are not set; Alpaca data will not load.")
    server = ThreadingHTTPServer((a.host, a.port), Handler)
    url = f"http://127.0.0.1:{a.port}"
    print(f"Stock Hub running at {url}  (Ctrl+C to stop)")
    if a.host != "127.0.0.1":
        ip = lan_address()
        print(f"Other computers on your network: http://{ip or 'THIS-PC-IP'}:{a.port}")
    if not a.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
