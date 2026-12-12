"""
stock_hub.py - one local web app (tabs) for all the stock tools in this folder.

    python stock_hub.py              # opens http://127.0.0.1:8770
    python stock_hub.py --no-browser # for PM2 / Task Scheduler
    python stock_hub.py --port 9000
    python stock_hub.py --host 0.0.0.0  # also reachable from other computers on your home network

Tabs: Account, Breakout scanner (+ results, performance, history), Insider trades,
Stock check (MA / RSI), Ticker lookup, IPO calendar, Watchlists, Replay (Bot Trader back tester), JSON viewer.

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

# ---- buy / sell formulas for the Ticker Lookup chart: formulas/buy_<name>.fml, formulas/sell_<name>.fml ----
# Formulas now live in Bot Trader (bot_trader/formulas/trade); falls back to the old folder if it is missing.
FML_DIR = os.path.join(HERE, "bot_trader", "formulas", "trade")
if not os.path.isdir(FML_DIR):
    FML_DIR = os.path.join(HERE, "formulas")
FML_FILE = re.compile(r"^(buy|sell)_[a-z0-9_-]{1,60}\.fml$")

# ---- Market Replay (Bot Trader's back tester) for the Replay tab. Simulated broker + its own database: no orders ----
SCAN_DIR = os.path.join(HERE, "scanner", "results")
REPLAY_DIR = os.path.join(HERE, "bot_trader", "data", "replays")
SCAN_FILE = re.compile(r"^[\w\-. ()+]+_scan\.json$")
REPLAY_FILE = re.compile(r"^replay_[\w\-]+\.json$")


def replay_options():
    fmls = {"buy": [], "sell": []}
    if os.path.isdir(FML_DIR):
        for fn in sorted(os.listdir(FML_DIR)):
            if FML_FILE.match(fn):
                try:
                    with open(os.path.join(FML_DIR, fn), encoding="utf-8") as f:
                        name = json.load(f).get("name") or fn
                except Exception:
                    name = fn
                fmls[fn.split("_", 1)[0]].append({"file": fn, "name": name})
    def newest(folder, rx):
        if not os.path.isdir(folder):
            return []
        fs = [fn for fn in os.listdir(folder) if rx.match(fn)]
        fs.sort(key=lambda fn: os.path.getmtime(os.path.join(folder, fn)), reverse=True)
        return fs[:200]
    reports = []
    for fn in newest(REPLAY_DIR, REPLAY_FILE):
        try:
            with open(os.path.join(REPLAY_DIR, fn), encoding="utf-8") as f:
                r = json.load(f)
            info, accts = r.get("replay", {}), r.get("accounts") or [{}]
            reports.append({"file": fn, "start": info.get("start"), "end": info.get("end"), "buy": info.get("buy_formula"),
                            "sell": info.get("sell_formula"), "symbols": len(info.get("symbols") or []),
                            "return_pct": accts[0].get("return_pct"), "run_at": info.get("run_at")})
        except Exception:
            reports.append({"file": fn})
    scans = ["breakouts/" + f for f in newest(os.path.join(HERE, "breakouts"), re.compile(r"^bo_[\w\-]+_scan\.json$"))] + \
        ["scanner/" + f for f in newest(SCAN_DIR, SCAN_FILE)]
    return {"buy": fmls["buy"], "sell": fmls["sell"], "scans": scans, "reports": reports}


def replay_report(fn):
    if not REPLAY_FILE.match(fn or ""):
        raise Bad("Not a replay report file")
    with open(os.path.join(REPLAY_DIR, fn), encoding="utf-8") as f:
        return json.load(f)


# ---- Scanner v2 (studies of formulas, in Bot Trader). Settings live on the server in bot_trader/config. ----
BT_DIR = os.path.join(HERE, "bot_trader")
SCAN2_SCRIPT = os.path.join("bot_trader", "scripts", "scan_run.py")
BO_FILE = re.compile(r"^(?:breakouts/)?(bo_[\w\-]+_scan\.json)$")


def bt_scan():
    if BT_DIR not in sys.path:
        sys.path.insert(0, BT_DIR)
    import bottrader.scan as S
    return S


def scan2_state():
    S = bt_scan()
    try:
        with open(S.STATUS_FILE, encoding="utf-8") as f:
            status = json.load(f)
    except (OSError, ValueError):
        status = {}
    return {"profile": S.load_profile(), "studies": S.list_studies(), "formulas": S.list_formulas(), "status": status,
            "defaults": S.DEFAULT_PROFILE}


def bt_watchlist():
    """Bot Trader's watch list: each stock with the buy / sell formula the Watcher uses for it, and its fit."""
    bt_scan()
    from bottrader import db as bdb, settings as bset
    c = bdb.connect()                      # its own connection, closed after (this server runs a thread per request)
    try:
        with c.cursor() as cur:
            cur.execute("""SELECT w.symbol, w.source, w.grade, w.added_at, w.expires_at, w.fit_source,
                    bv.file AS buy_file, bv.name AS buy_name, sv.file AS sell_file, sv.name AS sell_name,
                    f.status AS fit_status, f.return_pct, f.trades, f.win_rate, f.vs_buy_hold_pct,
                    f.range_from, f.data_through, f.fitted_at, f.note AS fit_note
                FROM watchlist w
                LEFT JOIN formula_versions bv ON bv.id = w.buy_version_id
                LEFT JOIN formula_versions sv ON sv.id = w.sell_version_id
                LEFT JOIN formula_fits f ON f.id = w.fit_id
                WHERE w.status = 'active' ORDER BY w.grade DESC, w.added_at""")
            rows = cur.fetchall()
            cur.execute("SELECT side, file, name FROM formula_versions WHERE is_active=1")
            act = {r["side"]: r for r in cur.fetchall()}
    finally:
        c.close()
    for r in rows:
        for side in ("buy", "sell"):
            if not r[side + "_file"] and act.get(side):
                r[side + "_file"], r[side + "_name"], r[side + "_from_active"] = act[side]["file"], act[side]["name"], True
        for k in ("added_at", "expires_at", "fitted_at"):
            if r.get(k):
                r[k] = r[k].isoformat() + "Z"
        for k in ("grade", "return_pct", "win_rate", "vs_buy_hold_pct"):
            if r.get(k) is not None:
                r[k] = float(r[k])
    return {"rows": rows, "active": {s: (act.get(s) or {}).get("name") for s in ("buy", "sell")},
            "settings": {k: bset.get("fit." + k) for k in ("mode", "test_bars", "refit_days", "min_return")},
            "max": bset.get("watcher.max_list_size")}


def bt_set_ma(b):
    """Copies the chart's trend lines to Bot Trader's watcher.ma (the Watcher and the fitter read it within seconds)."""
    ma = b.get("ma")
    if not isinstance(ma, list) or not 1 <= len(ma) <= 2:
        raise Bad("ma must be a list of one or two lines")
    out = []
    for m in ma:
        t, n = str((m or {}).get("t", "")).upper(), (m or {}).get("n")
        if t not in ("SMA", "EMA") or not isinstance(n, (int, float)) or int(n) != n or not 2 <= n <= 500:
            raise Bad("each line needs t = SMA or EMA and n = 2 to 500")
        out.append({"t": t, "n": int(n)})
    bt_scan()
    from bottrader import db as bdb
    c = bdb.connect()
    try:
        with c.cursor() as cur:
            cur.execute("INSERT INTO settings (`key`, value, updated_by) VALUES ('watcher.ma', %s, NULL) "
                        "ON DUPLICATE KEY UPDATE value=VALUES(value), updated_by=NULL", (json.dumps(out),))
    finally:
        c.close()
    return {"watcher.ma": out}


def bt_accounts_admin():
    bt_scan()
    from bottrader import accounts_admin as A
    return A


def db_user(uid):
    bt_scan()
    from bottrader import db as _db
    return _db.one("SELECT * FROM users WHERE id=%s", (uid,))


def bt_accounts_post(b, local, admin=None):
    """Trader > Accounts page actions. Typed keys are only accepted from this PC (not over the home network)."""
    A = bt_accounts_admin()
    act, aid = str(b.get("action") or ""), b.get("id")
    typed = bool(b.get("key") or b.get("secret"))
    if typed and not local:
        raise Bad("For safety, Alpaca keys can only be typed in on the PC that runs Stock Hub (http://127.0.0.1:8770).")
    try:
        if act == "add":
            r = A.add(b)
        elif act == "test":
            r = A.test(aid)
        elif act in ("enable", "disable"):
            r = A.set_enabled(aid, act == "enable")
        elif act == "update":
            r = A.update(aid, {k: v for k, v in b.items() if k not in ("action", "id")})
        elif act == "keys":
            r = A.replace_keys(aid, b)
        elif act == "remove":
            r = A.remove(aid)
        elif act == "user_add":
            r = A.add_user(b)
        elif act == "user_update":
            r = A.update_user(aid, {k: v for k, v in b.items() if k not in ("action", "id")})
        elif act == "user_remove":
            r = A.remove_user(aid)
        elif act == "user_password":                 # a temporary password; the user picks their own at login
            auth, _ = bt_auth()
            try:
                auth.set_temp_password(int(aid), str(b.get("password") or ""), by=(admin or {}).get("username"))
            except auth.AuthError as e:
                raise Bad(str(e))
            r = {"id": aid}
        else:
            raise Bad("unknown action")
    except A.AdminError as e:
        raise Bad(str(e))
    return {"result": r, "state": A.state()}


def bt_signals_new(after):
    """The Watcher's live buy / sell signals newer than id `after` (only from the last 10 minutes, so a page
    opened later doesn't sound off for old ones). after=0 just returns the newest id to start from."""
    bt_scan()
    from bottrader import db as bdb
    c = bdb.connect()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT COALESCE(MAX(id), 0) AS n FROM signals")
            last = int(cur.fetchone()["n"])
            rows = []
            if after:
                cur.execute("""SELECT id, symbol, side, price, created_at FROM signals WHERE id > %s AND is_replay = 0
                    AND created_at >= UTC_TIMESTAMP() - INTERVAL 10 MINUTE ORDER BY id LIMIT 50""", (int(after),))
                rows = [{"id": r["id"], "symbol": r["symbol"], "side": r["side"], "price": float(r["price"] or 0),
                         "at": r["created_at"].isoformat() + "Z"} for r in cur.fetchall()]
    finally:
        c.close()
    return {"last_id": last, "signals": rows}


def bt_actual(sym):
    """What Bot Trader really did for one stock: the Watcher's signals, the Trader's orders and positions (read-only)."""
    bt_scan()
    from bottrader import db as bdb
    c = bdb.connect()
    try:
        with c.cursor() as cur:
            cur.execute("""SELECT s.id, s.side, s.price, s.bar_time, s.status, s.created_at, s.processed_at, s.position_id, v.name AS formula
                FROM signals s LEFT JOIN formula_versions v ON v.id = s.formula_version_id
                WHERE s.symbol = %s AND s.is_replay = 0 ORDER BY s.created_at""", (sym,))
            sig = cur.fetchall()
            cur.execute("""SELECT id, qty, entry_price, entry_time, exit_price, exit_time, exit_reason, realized_pl, status
                FROM positions WHERE symbol = %s ORDER BY entry_time""", (sym,))
            pos = cur.fetchall()
            cur.execute("""SELECT id, signal_id, position_id, side, purpose, order_type, qty, limit_price, status, filled_qty, filled_avg_price,
                    submitted_at, filled_at, canceled_at, created_at, error FROM orders WHERE symbol = %s ORDER BY id""", (sym,))
            orders = cur.fetchall()
            cur.execute("""SELECT at, level, message FROM event_log WHERE symbol = %s AND service = 'trader'
                AND at >= NOW() - INTERVAL 400 DAY ORDER BY at""", (sym,))
            events = cur.fetchall()
    finally:
        c.close()
    # why each signal did or didn't trade: the Trader's own log lines for this stock around the time it handled the signal
    from datetime import timedelta as _td
    by_sig = {}
    for o in orders:
        if o.get("signal_id"):
            by_sig.setdefault(o["signal_id"], []).append(o)
    for g in sig:
        t0 = g.get("created_at")
        t1 = g.get("processed_at") or t0
        why = [e["message"] for e in events if t0 and e["at"] and t0 - _td(seconds=5) <= e["at"] <= t1 + _td(seconds=90)]
        os_ = by_sig.get(g["id"]) or []
        if os_:
            o = os_[-1]
            q = float(o["filled_qty"] or 0)
            why.append(f"order {o['status']}" + (f": {q:g} filled @ ${float(o['filled_avg_price']):.4g}" if q and o.get("filled_avg_price") else "")
                       + (f" ({o['error']})" if o.get("error") else ""))
        elif not why and g["status"] == "done":
            why.append("no order: no trading account was enabled then")
        elif not why and g["status"] == "ignored":
            why.append("no reason recorded (too late in the day, kill switch, or nothing to sell)")
        g["why"] = "; ".join(dict.fromkeys(why))[:600]
    def fix(rows):
        for r in rows:
            for k, v in list(r.items()):
                if hasattr(v, "isoformat"):
                    r[k] = v.isoformat() + ("Z" if getattr(v, "tzinfo", None) is None else "")   # the database keeps UTC
                elif v is not None and type(v).__name__ == "Decimal":
                    r[k] = float(v)
        return rows
    return {"symbol": sym, "signals": fix(sig), "positions": fix(pos), "orders": fix(orders)}


def scan2_save_profile(b):
    S = bt_scan()
    p = b.get("profile")
    if not isinstance(p, dict):
        raise Bad("profile missing")
    u = p.get("universe") or {}
    p["universe"] = {"min_price": num(u, "min_price", 0, 100000) or 0, "max_price": num(u, "max_price", 0, 100000) or 0,
                     "min_dollar_volume": num(u, "min_dollar_volume", 0, 1e12) or 0, "include_etfs": bool(u.get("include_etfs")),
                     "symbols": tickers(u, "symbols", limit=2000)}
    known = {x["file"] for x in S.list_studies()}
    p["studies"] = [x for x in (p.get("studies") or []) if x in known]
    for k, lo, hi in (("max_results", 1, 1000), ("late_top", 0, 500)):
        v = num(p, k, lo, hi, True)
        if v is not None:
            p[k] = v
    p["sec_user_agent"] = str(p.get("sec_user_agent") or "")[:200]
    return S.save_profile(p)


def scan2_save_study(b):
    S = bt_scan()
    try:
        return S.save_study(str(b.get("file") or ""), b.get("study") or {})
    except (ValueError, OSError) as e:
        raise Bad(str(e))


def fml_slug(name):
    s = re.sub(r"[^a-z0-9_-]+", "_", str(name or "").strip().lower()).strip("_-")
    return s[:60]


def scan_time(fn):
    """bo_2026-12-04_16-37_scan.json -> '2026-12-04T16:37:00-07:00' (the file names use this PC's local time)."""
    m = re.search(r"bo_(\d{4})-(\d{2})-(\d{2})(?:_(\d{2})-(\d{2}))?", os.path.basename(fn))
    if not m:
        return None
    y, mo, d, hh, mm = m.groups()
    try:
        t = datetime(int(y), int(mo), int(d), int(hh or 0), int(mm or 0)).astimezone()     # attach the local UTC offset
    except ValueError:
        return None
    return t.isoformat(timespec="minutes") if hh else t.date().isoformat()


def list_formulas():
    items, errors = [], []
    os.makedirs(FML_DIR, exist_ok=True)
    for fn in sorted(os.listdir(FML_DIR)):
        if not FML_FILE.match(fn):
            continue
        path = os.path.join(FML_DIR, fn)
        try:
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
            code = d.get("code") or ""
            items.append({"file": fn, "side": fn.split("_", 1)[0], "name": str(d.get("name") or fn[:-4]),
                          "description": str(d.get("description") or ""), "params": d.get("params") or [],
                          "values": d.get("values") or {}, "code": code if isinstance(code, list) else str(code).split("\n"),
                          "modified": datetime.fromtimestamp(os.path.getmtime(path)).strftime("%Y-%m-%d %H:%M")})
        except Exception as e:
            errors.append({"file": fn, "error": f"{e.__class__.__name__}: {e}"})
    return {"folder": FML_DIR, "items": items, "errors": errors}


def save_formula(b):
    side = b.get("side")
    if side not in ("buy", "sell"):
        raise Bad("side must be buy or sell")
    name = str(b.get("name") or "").strip()
    slug = fml_slug(name)
    if not slug:
        raise Bad("Give the formula a name (letters, numbers, spaces, - or _).")
    code = b.get("code")
    if isinstance(code, str):
        code = code.split("\n")
    if not isinstance(code, list) or not all(isinstance(x, str) for x in code) or not "".join(code).strip():
        raise Bad("the formula has no code")
    params = b.get("params") or []
    values = b.get("values") or {}
    if not isinstance(params, list) or not isinstance(values, dict):
        raise Bad("bad settings")
    doc = {"name": name[:80], "side": side, "description": str(b.get("description") or "")[:2000],
           "params": params, "values": values, "code": code}
    text = json.dumps(doc, indent=2)
    if len(text) > 200_000:
        raise Bad("formula is too large")
    fn = f"{side}_{slug}.fml"
    path = os.path.join(FML_DIR, fn)
    os.makedirs(FML_DIR, exist_ok=True)
    if os.path.exists(path) and not b.get("overwrite"):
        raise Bad(f"{fn} already exists: pick another name")
    with open(path, "w", encoding="utf-8") as f:
        f.write(text + "\n")
    return {"saved": fn}


def delete_formula(b):
    fn = str(b.get("file") or "")
    if not FML_FILE.match(fn):
        raise Bad("not a formula file")
    path = os.path.join(FML_DIR, fn)
    if not os.path.exists(path):
        raise Bad(f"{fn} is not there any more")
    dest = os.path.join(FML_DIR, "deleted")
    os.makedirs(dest, exist_ok=True)
    os.replace(path, os.path.join(dest, f"{fn[:-4]}_{datetime.now():%Y%m%d_%H%M%S}.fml"))    # kept, not erased
    return {"deleted": fn}


TRADING = "https://paper-api.alpaca.markets/v2"
DATA = "https://data.alpaca.markets/v2/stocks"
SCRIPTS = {"breakout": "breakout_scan.py", "insider_scan": "insider_scan.py", "insider_lookup": "insider_lookup.py",
           "ma": "ma_check.py", "rsi": "rsi_check.py", "ipo": "ipolist.py", "tracker": "scan_tracker.py",
           "account": "account_overview.py", "news": "newsscanner.py",
           "options": "options_chain.py", "replay": os.path.join("bot_trader", "scripts", "replay_json.py"),
           "scan2": SCAN2_SCRIPT, "scan2_manual": SCAN2_SCRIPT, "scan2_sendfile": SCAN2_SCRIPT, "post_test": SCAN2_SCRIPT,
           "fit": os.path.join("bot_trader", "scripts", "fit_run.py"),
           "fit_watch": os.path.join("bot_trader", "scripts", "fit_run.py"),
           "signal_cal": os.path.join("bot_trader", "scripts", "signal_calendar.py")}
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
    elif tool == "fit":
        syms = tickers(p, "symbol", required=True, limit=1)
        cmd += [syms[0], "--hub"] + (["--refit"] if p.get("refit") else [])
        try:
            tb = int(p.get("test_bars") or 0)
        except (TypeError, ValueError):
            tb = 0
        if tb in (63, 126, 252, 504):
            cmd += ["--test-bars", str(tb)]
        if p.get("mode") in ("test_buys", "deep"):
            cmd += ["--mode", p["mode"]]
        timeout = 1800
    elif tool == "signal_cal":
        try:
            wk = max(1, min(104, int(p.get("weeks") or 8)))
        except (TypeError, ValueError):
            wk = 8
        cmd += ["--weeks", str(wk), "--hub"]
        timeout = 1800
    elif tool == "fit_watch":
        cmd += ["--watchlist", "--hub"] + (["--refit"] if p.get("refit") else [])
        timeout = 3 * 3600
    elif tool == "scan2":
        cmd += ["--hub"] + (["--send"] if p.get("send") else ["--no-send"])
        timeout = 3 * 3600
    elif tool == "scan2_manual":
        syms = tickers(p, required=True, limit=50)
        cmd += ["--hub", "--manual", *syms]
        note = str(p.get("note") or "").strip()[:300]
        if note: cmd += ["--note", note]
        if p.get("only_if_pass"): cmd.append("--only-if-pass")
        timeout = 900
    elif tool == "post_test":                    # dry run of the post-scan checks on a saved scan: sends nothing
        m = BO_FILE.match(str(p.get("file") or ""))
        if not m or not os.path.isfile(os.path.join(HERE, "breakouts", m.group(1))):
            raise Bad("Pick a scan file first.")
        cmd += ["--hub", "--post-test", m.group(1)] + (["--post-all"] if p.get("all") else [])
        timeout = 1800
    elif tool == "scan2_sendfile":
        m = BO_FILE.match(str(p.get("file") or ""))
        if not m or not os.path.isfile(os.path.join(HERE, "breakouts", m.group(1))):
            raise Bad("Pick a scan file first.")
        cmd += ["--hub", "--send-file", m.group(1)]
        timeout = 300
    elif tool == "replay":
        days = []
        for k in ("start", "end"):
            v = str(p.get(k) or "")
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
                raise Bad(f"Pick a {k} date.")
            days.append(v)
        if days[0] > days[1]:
            raise Bad("The start date is after the end date.")
        cmd += ["--start", days[0], "--end", days[1]]
        scan = p.get("scan") or ""
        if scan:
            folder, _, fn = scan.partition("/")
            if not fn:
                folder, fn = "scanner", scan                     # older pages sent just the file name
            base = {"breakouts": os.path.join(HERE, "breakouts"), "scanner": SCAN_DIR}.get(folder)
            if not base or not SCAN_FILE.match(fn) or not os.path.isfile(os.path.join(base, fn)):
                raise Bad("That scan file wasn't found.")
            cmd += ["--scan", os.path.join(base, fn), "--top", str(num(p, "top", 1, 200, True) or 20)]
        else:
            syms = tickers(p, limit=100)
            if syms: cmd += ["--symbols", ",".join(syms)]
        for side in ("buy", "sell"):
            f = p.get(side) or ""
            if f:
                if not FML_FILE.match(f) or not f.startswith(side + "_") or not os.path.isfile(os.path.join(FML_DIR, f)):
                    raise Bad(f"Unknown {side} formula: {f}")
                cmd += ["--" + side, f]
        for k, lo, hi in (("cash", 1, 10**7), ("slippage", 0, 20)):
            v = num(p, k, lo, hi)
            if v is not None: cmd += ["--" + k, str(v)]
        if p.get("fitted"): cmd.append("--fitted")
        timeout = 3600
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
        if tool == "replay" and any(j.tool == "replay" and j.status == "running" for j in JOBS.values()):
            raise Bad("A replay is already running. Wait for it to finish (they share one database).")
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
    # today's daily bar stops 20 minutes ago (SIP limit): bring its close up to the latest trade
    try:
        lp = out.get("price")
        if lp and bars and out.get("price_time") and bars[-1]["t"][:10] == str(out["price_time"])[:10]:
            bars[-1] = dict(bars[-1], c=lp, h=max(bars[-1]["h"], lp), l=min(bars[-1]["l"], lp))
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
                        hits.append({"file": fn, "scan_time": scan_time(fn), "scanner": row.get("scanner"), "grade": row.get("grade"),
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


_VPROF = {}          # (symbol, ET date) -> {past day: [(minutes after the open when a 5-minute bar ends, volume)]}


def vol_same(sym):
    """While the market is open: each of the last 30 days' volume up to the same time of day as now, and today's
    volume so far, all from the real-time IEX feed - exactly what Bot Trader's Watcher compares (d.volAt), so the
    chart can decide today's bar the way the Watcher does. Market closed: {"open": false}."""
    h = alpaca_headers()
    if not h:
        raise Bad("Alpaca keys are not set")
    if not requests.get(f"{TRADING}/clock", headers=h, timeout=10).json().get("is_open"):
        return {"open": False}
    now = datetime.now(timezone.utc)
    et_now = now + timedelta(hours=et_offset(now.date()))
    today = et_now.date().isoformat()
    mins = max(0, min(390, et_now.hour * 60 + et_now.minute - 570))
    key = (sym, today)
    if key not in _VPROF:
        for k in [k for k in _VPROF if k[1] != today]:
            _VPROF.pop(k, None)
        start = now - timedelta(days=52)
        end = datetime.strptime(today, "%Y-%m-%d").replace(tzinfo=timezone.utc) - timedelta(hours=et_offset(et_now.date()))  # today 00:00 ET
        bars, token = [], None
        while True:
            p = {"timeframe": "5Min", "start": start.strftime("%Y-%m-%dT%H:%M:%SZ"), "end": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                 "limit": 10000, "feed": "iex", "adjustment": "split"}
            if token:
                p["page_token"] = token
            r = requests.get(f"{DATA}/{sym}/bars", headers=h, params=p, timeout=20)
            r.raise_for_status()
            j = r.json(); bars += j.get("bars") or []; token = j.get("next_page_token")
            if not token:
                break
        prof = {}
        for b in bars:
            t = datetime.fromisoformat(b["t"].replace("Z", "+00:00"))
            te = t + timedelta(hours=et_offset(t.date()))
            m = te.hour * 60 + te.minute - 570 + 5
            if 0 < m <= 390:
                prof.setdefault(te.date().isoformat(), []).append((m, float(b.get("v") or 0)))
        _VPROF[key] = dict(sorted(prof.items())[-30:])
    vs = {d: sum(v for m, v in rows if m <= mins) for d, rows in _VPROF[key].items()}
    try:                                                 # today so far: the IEX daily bar, as the Watcher's forming bar
        snap = requests.get(f"{DATA}/{sym}/snapshot", headers=h, params={"feed": "iex"}, timeout=10).json()
        db = (snap or {}).get("dailyBar") or {}
        if db.get("t"):
            t = datetime.fromisoformat(db["t"].replace("Z", "+00:00"))
            if (t + timedelta(hours=et_offset(t.date()))).date().isoformat() == today:
                vs[today] = float(db.get("v") or 0)
    except Exception:
        pass
    return {"open": True, "today": today, "live_minutes": mins, "vol_same": vs}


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
                       params={"start": (today - timedelta(days=10 + int((ndays + extra) * 1.6))).isoformat(),   # enough calendar days
                               "end": today.isoformat()}).json()                                        # for every session + warm-up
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
    # The free plan blocks the full-market (SIP) feed for the last 15 minutes, so the bars above stop
    # 16 minutes ago. Fill that gap from the real-time IEX feed (one exchange: its volume is smaller).
    iex_tail = 0
    if feed == "sip" and end < min(sessions[-1][2], now):
        try:
            p = {"timeframe": tf, "start": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                 "end": min(sessions[-1][2], now).strftime("%Y-%m-%dT%H:%M:%SZ"), "limit": 10000, "feed": "iex",
                 "adjustment": "all"}
            r = requests.get(f"{DATA}/{sym}/bars", headers=h, params=p, timeout=20)
            if r.ok:
                last_t = bars[-1]["t"] if bars else ""
                tail = [x for x in (r.json().get("bars") or []) if x["t"] > last_t]
                bars += tail
                iex_tail = len(tail)
        except Exception:
            pass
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
                  "window_start": start_i, "iex_tail": iex_tail, "fetched_at": now.isoformat(),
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


# ---------------------------------------------------------------- logins (home-network version)
# Everyone logs in, except this PC itself: a request from 127.0.0.1 with no session is the admin, so the PC
# keeps working as before (and while MySQL is down). A user (role 'user') only reaches My Account.
SESSION_COOKIE = "sh_session"
LOGIN_PAGE = os.path.join(HERE, "login.html")
USER_GET = {"/", "/index.html", "/hub.html", "/api/whoami", "/api/status", "/api/me", "/api/me/overview", "/api/me/trades.csv"}
USER_POST = {"/api/logout", "/api/me/settings", "/api/me/keys", "/api/me/sell", "/api/me/cancel", "/api/me/password"}
MUST_CHANGE_OK = {"/", "/index.html", "/hub.html", "/api/whoami", "/api/status", "/api/me", "/api/me/password", "/api/logout"}


def bt_auth():
    bt_scan()
    from bottrader import auth, portal
    return auth, portal


def spy_change_since(day):
    """SPY's % change from the close before `day` to the latest price (for My Account's comparison).
    Uses Stock Hub's own data keys, as the Graph does (full-market feed, falling back to IEX on the free plan)."""
    h = alpaca_headers()
    if not h:
        return None
    start = (datetime.fromisoformat(day) - timedelta(days=10)).strftime("%Y-%m-%d")
    end = (datetime.now(timezone.utc) - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
    prm = {"timeframe": "1Day", "start": start, "end": end, "limit": 1000, "feed": "sip", "adjustment": "all"}
    r = requests.get(f"{DATA}/SPY/bars", headers=h, params=prm, timeout=20)
    if r.status_code == 403:
        prm["feed"] = "iex"
        r = requests.get(f"{DATA}/SPY/bars", headers=h, params=prm, timeout=20)
    r.raise_for_status()
    bars = r.json().get("bars") or []
    before = [b for b in bars if b["t"][:10] < day]
    if not bars or not before:
        return None
    last = bars[-1]["c"]
    try:                                            # the latest trade, if it is newer than the last bar
        t = requests.get(f"{DATA}/trades/latest", headers=h, params={"symbols": "SPY", "feed": "iex"}, timeout=10).json()
        last = ((t.get("trades") or {}).get("SPY") or {}).get("p") or last
    except Exception:
        pass
    return round((last / before[-1]["c"] - 1) * 100, 2)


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

    def token(self):
        from http.cookies import SimpleCookie
        try:
            c = SimpleCookie(self.headers.get("Cookie") or "")
            return c[SESSION_COOKIE].value if SESSION_COOKIE in c else None
        except Exception:
            return None

    def who(self):
        """(user row, auto): the logged-in user; on this PC with no session, the first admin (auto=True)."""
        if hasattr(self, "_who"):
            return self._who
        u, auto = None, False
        tok = self.token()
        try:
            auth, _ = bt_auth()
            u = auth.session_user(tok) if tok else None
        except Exception:
            u = None
        if not u and client_kind(self.client_address[0]) == "local":
            auto = True
            try:
                from bottrader import db as _db
                u = _db.one("SELECT * FROM users WHERE role='admin' AND is_active=1 ORDER BY id LIMIT 1")
            except Exception:
                u = None
            u = u or {"id": 0, "role": "admin", "username": "local", "display_name": "This PC", "must_change_password": 0}
        self._who = (u, auto)
        return self._who

    def allowed(self, method, path):
        """None if this request may go ahead, else (status, message)."""
        if (method == "GET" and path in ("/login", "/login.html")) or (method == "POST" and path == "/api/login"):
            return None
        u, auto = self.who()
        if not u:
            return 401, "Please log in."
        if u.get("must_change_password") and not auto and path not in MUST_CHANGE_OK:
            return 403, "Choose a new password first (My Account)."
        if u.get("role") == "admin":
            return None
        if path in (USER_GET if method == "GET" else USER_POST):
            return None
        return 403, "That page is for the admin only."

    def me_uid(self, q_or_body):
        """Whose My Account this is: yourself; the admin may name another user (?user=ID)."""
        u, _ = self.who()
        want = (q_or_body or {}).get("user")
        if want and u.get("role") == "admin":
            return int(want)
        return u["id"]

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
        no = self.allowed("POST", url.path)
        if no:
            return self.send(no[0], {"error": no[1], "login": no[0] == 401})

        def go():
            if url.path == "/api/login":
                auth, _ = bt_auth()
                b = self.body()
                try:
                    u, tok = auth.login(b.get("username"), b.get("password"))
                except auth.AuthError as e:
                    raise Bad(str(e))
                cookie = f"{SESSION_COOKIE}={tok}; HttpOnly; SameSite=Strict; Path=/; Max-Age={auth.SESSION_HOURS * 3600}"
                return self.send(200, {"ok": True, "role": u["role"], "must_change_password": bool(u["must_change_password"])},
                                 extra={"Set-Cookie": cookie})
            if url.path == "/api/logout":
                auth, _ = bt_auth()
                auth.logout(self.token())
                return self.send(200, {"ok": True}, extra={"Set-Cookie": f"{SESSION_COOKIE}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"})
            if url.path.startswith("/api/me/"):
                auth, portal = bt_auth()
                b = self.body()
                uid = self.me_uid(b)
                u, _ = self.who()
                try:
                    if url.path == "/api/me/settings":
                        return self.send(200, portal.save_settings(uid, b))
                    if url.path == "/api/me/keys":
                        name = (db_user(uid) or {}).get("display_name") or "My"
                        return self.send(200, portal.connect_keys(uid, b, name))
                    if url.path == "/api/me/sell":
                        return self.send(200, portal.request_sell(uid, b))
                    if url.path == "/api/me/cancel":
                        return self.send(200, portal.cancel_request(uid, b))
                    if url.path == "/api/me/password":
                        auth.change_password(u["id"], b.get("old"), b.get("new"))
                        return self.send(200, {"ok": True})
                except (portal.PortalError, auth.AuthError) as e:
                    raise Bad(str(e))
                except Exception as e:
                    if e.__class__.__name__ == "AdminError":
                        raise Bad(str(e))
                    raise
                raise Bad("unknown request")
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
            if url.path == "/api/post/config":           # post-scan checks: on/off, order, stage, settings
                bt_scan(); from bottrader.scan import postcheck
                b = self.body()
                return self.send(200, {"checks": postcheck.save_config(b.get("checks") or [])})
            if url.path == "/api/post/save":             # a check file from the editor
                bt_scan(); from bottrader.scan import postcheck
                b = self.body(); f = b.get("check") or {}
                fn = b.get("file") or None
                if not str(f.get("name") or "").strip():
                    raise Bad("Give the check a name.")
                if not fn:
                    import re as _re
                    fn = "post_" + _re.sub(r"[^a-z0-9]+", "_", str(f["name"]).lower()).strip("_")[:40] + ".fml"
                    if fn in postcheck.files():
                        raise Bad(f"There is already a check saved as {fn}: pick another name.")
                try:
                    return self.send(200, {"file": postcheck.save_file(f, fn)})
                except ValueError as e:
                    raise Bad(str(e))
            if url.path == "/api/scan2/profile":
                return self.send(200, scan2_save_profile(self.body()))
            if url.path == "/api/scan2/study":
                return self.send(200, scan2_save_study(self.body()))
            if url.path == "/api/formulas/save":
                return self.send(200, save_formula(self.body()))
            if url.path == "/api/bt/accounts":
                try:
                    return self.send(200, bt_accounts_post(self.body(), True, self.who()[0]))
                except Bad:
                    raise
                except Exception as e:
                    raise Bad(f"Bot Trader accounts: {e} (is MySQL running?)")
            if url.path == "/api/bt/set_ma":
                try:
                    return self.send(200, bt_set_ma(self.body()))
                except Bad:
                    raise
                except Exception as e:
                    raise Bad(f"Could not save to Bot Trader (is MySQL running?): {e}")
            if url.path == "/api/formulas/delete":
                return self.send(200, delete_formula(self.body()))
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
        no = self.allowed("GET", url.path)
        if no:
            if not url.path.startswith("/api/"):
                if no[0] == 401:
                    return self.send(302, b"", "text/plain", extra={"Location": "/login"})
                return self.send(no[0], f"<p style='font-family:sans-serif'>{no[1]} <a href='/'>My Account</a></p>".encode(),
                                 "text/html; charset=utf-8")
            return self.send(no[0], {"error": no[1], "login": no[0] == 401})

        def go():
            if url.path in ("/login", "/login.html"):
                with open(LOGIN_PAGE, "rb") as f:
                    return self.send(200, f.read(), "text/html; charset=utf-8")
            if url.path == "/api/whoami":
                u, auto = self.who()
                return self.send(200, {"id": u["id"], "username": u["username"], "name": u.get("display_name") or u["username"],
                                       "role": u["role"], "must_change_password": bool(u.get("must_change_password")) and not auto,
                                       "auto": auto, "local": client_kind(self.client_address[0]) == "local"})
            if url.path in ("/api/me", "/api/me/overview", "/api/me/trades.csv"):
                auth, portal = bt_auth()
                uid = self.me_uid(q)
                try:
                    if url.path == "/api/me":
                        return self.send(200, portal.me(uid))
                    if url.path == "/api/me/overview":
                        return self.send(200, clean(portal.overview(uid, q.get("account"), spy=spy_change_since)))
                    data = portal.trades_csv(uid, q.get("account")).encode("utf-8")
                    return self.send(200, data, "text/csv; charset=utf-8",
                                     extra={"Content-Disposition": 'attachment; filename="bot_trades.csv"'})
                except portal.PortalError as e:
                    raise Bad(str(e))
            if url.path in ("/", "/index.html", "/hub.html"):
                with open(PAGE, "rb") as f:
                    return self.send(200, f.read(), "text/html; charset=utf-8")
            if url.path in ("/options", "/options.html"):
                with open(OPTIONS_PAGE, "rb") as f:
                    return self.send(200, f.read(), "text/html; charset=utf-8")
            if url.path in ("/news", "/newsscanner.html"):
                with open(NEWS_PAGE, "rb") as f:
                    return self.send(200, f.read(), "text/html; charset=utf-8")
            if url.path == "/api/post/state":
                bt_scan(); from bottrader.scan import postcheck
                return self.send(200, {"checks": postcheck.state()})
            if url.path == "/api/volsame":
                sym = (q.get("symbol") or "").strip().upper()
                if not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,9}", sym):
                    raise Bad("bad symbol")
                return self.send(200, vol_same(sym))
            if url.path == "/api/bt/accounts":
                try:
                    st = bt_accounts_admin().state()
                except Exception as e:
                    raise Bad(f"Could not read Bot Trader's accounts (is MySQL running?): {e}")
                st["local"] = True                        # everyone here is logged in (or on this PC), so keys may be typed
                return self.send(200, st)
            if url.path == "/api/bt/formula_rank":
                def when(k):                       # an ISO time from the page (its own midnight, in UTC)
                    v = (q.get(k) or "").strip()
                    if not v:
                        return None
                    try:
                        d = datetime.fromisoformat(v.replace("Z", "+00:00"))
                    except ValueError:
                        raise Bad(f"bad {k} date")
                    return (d.astimezone(timezone.utc) if d.tzinfo else d).replace(tzinfo=None)
                start, end = when("from"), when("to")
                bt_scan()
                from bottrader import formula_rank
                try:
                    return self.send(200, formula_rank.rank(start, end))
                except Exception as e:
                    if "formula_picks" in str(e):
                        raise Bad("Formula Ranking's table isn't there yet: run  pm2 restart bt-watcher bt-trader  once to add it.")
                    raise Bad(f"Could not read Bot Trader's records (is MySQL running?): {e}")
            if url.path == "/api/bt/signals_new":
                try:
                    return self.send(200, bt_signals_new(int(q.get("after") or 0)))
                except ValueError:
                    raise Bad("bad id")
                except Exception as e:
                    raise Bad(f"Could not read Bot Trader's signals (is MySQL running?): {e}")
            if url.path == "/api/bt/actual":
                sym = (q.get("symbol") or "").strip().upper()
                if not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,9}", sym):
                    raise Bad("bad symbol")
                try:
                    return self.send(200, bt_actual(sym))
                except Exception as e:
                    raise Bad(f"Could not read Bot Trader's records (is MySQL running?): {e}")
            if url.path == "/api/bt/pair":
                sym = (q.get("symbol") or "").strip().upper()
                if not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,9}", sym):
                    raise Bad("bad symbol")
                try:
                    row = next((r for r in bt_watchlist()["rows"] if r["symbol"] == sym), None)
                except Exception as e:
                    raise Bad(f"Bot Trader not reachable: {e}")
                return self.send(200, dict(row, on_list=True) if row else {"on_list": False})
            if url.path == "/api/bt/watchlist":
                try:
                    return self.send(200, bt_watchlist())
                except Exception as e:
                    raise Bad(f"Could not read Bot Trader's watch list (is MySQL running?): {e}")
            if url.path == "/api/scan2/state":
                return self.send(200, scan2_state())
            if url.path == "/api/scan2/study":
                try:
                    return self.send(200, bt_scan().load_study(q.get("file") or ""))
                except (ValueError, OSError) as e:
                    raise Bad(str(e))
            if url.path == "/api/replay/options":
                return self.send(200, replay_options())
            if url.path == "/api/replay/report":
                return self.send(200, replay_report(q.get("file")))
            if url.path == "/api/status":
                return self.send(200, market_status())
            if url.path == "/api/formulas":
                return self.send(200, list_formulas())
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
