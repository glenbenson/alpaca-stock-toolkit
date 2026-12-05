"""Local web page for ma_check.py: run it from your browser and see the results
in a sortable, searchable table.

Usage:
    python ma_web.py              # opens http://127.0.0.1:8765 in your browser
    python ma_web.py --port 9000  # use another port
    Press Ctrl+C in this window to stop the server.

Only reachable from this computer (127.0.0.1). It runs ma_check.py from the same
folder with the tickers you type, so APCA_API_KEY_ID and APCA_API_SECRET_KEY must
be set in the PowerShell window you start it from. Read-only: never places orders.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "ma_check.py")
RSI_SCRIPT = os.path.join(HERE, "rsi_check.py")
BREAKOUT_SCRIPT = os.path.join(HERE, "breakout_scan.py")
TIMEFRAMES = {"1Min", "5Min", "15Min", "30Min", "1Hour", "4Hour", "1Day", "1Week"}
PAGE = os.path.join(HERE, "ma_check.html")
VIEWER = os.path.join(HERE, "json_viewer.html")
PERF_PAGE = os.path.join(HERE, "perf_check.html")
JSON_FILE = re.compile(r"^[\w\-. ]+\.json$")
TICKER = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}(/[A-Z]{2,5})?$")   # NVDA, BRK.B, BTC/USD
MAX_TICKERS = 200
TICK_FILE = re.compile(r"^tick_[\w\-. ]+\.json$", re.I)


def tick_files():
    return sorted(f for f in os.listdir(HERE) if TICK_FILE.match(f) and os.path.isfile(os.path.join(HERE, f)))


def tickers_from_json(data):
    """Pull ticker symbols out of the common shapes a ticker file can have:
    ["NVDA", "AAPL"]                      a plain list
    [{"symbol": "NVDA", ...}, ...]       output of the other scripts (symbol / ticker key)
    {"tickers": [...]} or {"symbols": [...]}   a list under a key
    {"NVDA": {...}, "AAPL": {...}}       keys are the tickers
    """
    if isinstance(data, dict):
        for k in ("tickers", "symbols", "watchlist", "rows", "data"):
            if k in data:
                return tickers_from_json(data[k])
        return [k for k in data if isinstance(k, str)]
    out = []
    if isinstance(data, list):
        for item in data:
            if isinstance(item, str):
                out.append(item)
            elif isinstance(item, dict):
                for k in ("symbol", "ticker", "Symbol", "Ticker"):
                    if isinstance(item.get(k), str):
                        out.append(item[k])
                        break
    cleaned = [t.strip().upper() for t in out if t and t.strip()]
    return list(dict.fromkeys(t for t in cleaned if TICKER.match(t)))


def run_check(symbols, only_above, mode="ma", period=14, timeframe="1Day", only=None, extra=None):
    timeout = 300
    if mode == "breakout":
        cmd = [sys.executable, BREAKOUT_SCRIPT, *extra, "--stdout"]   # saves bo_..._scan.json too
        if symbols:
            cmd += ["--symbols", *symbols]
        timeout = 1800                     # a whole-market scan can take several minutes
    elif mode == "rsi":
        cmd = [sys.executable, RSI_SCRIPT, *symbols, "--period", str(period), "--timeframe", timeframe]
        if only in ("overbought", "oversold", "extreme"):
            cmd += ["--only", only]
    else:
        cmd = [sys.executable, SCRIPT, *symbols]
        if only_above:
            cmd.append("--only-above")
    try:
        p = subprocess.run(cmd, cwd=HERE, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 504, {"error": f"the check took longer than {timeout // 60} minutes"}
    log = p.stderr.strip()
    if p.returncode != 0:
        return 500, {"error": log.splitlines()[-1] if log else "the check failed", "log": log}
    try:
        rows = json.loads(p.stdout)
    except ValueError:
        return 500, {"error": "the check did not return valid JSON", "log": log}
    return 200, {"rows": rows, "log": log}


def read_tick_file(path):
    """Tickers from a tick_*.json file: real JSON (see tickers_from_json) or a plain
    list like 'NVDA,AAPL,MSFT' / one per line. Handles UTF-8 and PowerShell's UTF-16."""
    with open(path, "rb") as f:
        raw = f.read()
    for enc in ("utf-8-sig", "utf-16"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = raw.decode("latin-1")
    try:
        return tickers_from_json(json.loads(text))
    except ValueError:
        parts = re.split(r"[\s,;\"'\[\]]+", text.upper())
        return list(dict.fromkeys(t for t in parts if t and TICKER.match(t)))


class Handler(BaseHTTPRequestHandler):
    def send(self, code, body, ctype):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        if urlparse(self.path).path == "/api/tos":
            self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path in ("/performance", "/perf_check.html"):
            if not os.path.exists(PERF_PAGE):
                return self.send(404, "perf_check.html is missing", "text/plain")
            with open(PERF_PAGE, "rb") as f:
                return self.send(200, f.read(), "text/html; charset=utf-8")
        if url.path == "/api/tos":                         # open the ticker in thinkorswim
            sym = parse_qs(url.query).get("symbol", [""])[0].strip().upper()
            if not TICKER.match(sym):
                return self.send(400, json.dumps({"error": "Not a valid ticker."}), "application/json")
            try:
                sys.path.insert(0, HERE)
                import tos_link
                title = tos_link.send_symbol(sym)
                return self.send(200, json.dumps({"ok": True, "symbol": sym, "window": title}), "application/json")
            except Exception as e:
                return self.send(502, json.dumps({"error": str(e)}), "application/json")
        if url.path == "/api/performance":
            q = parse_qs(url.query)
            syms = [x for x in re.split(r"[\s,;]+", " ".join(q.get("symbols", [""])).upper()) if x]
            syms = list(dict.fromkeys(syms))
            start = q.get("start", [""])[0]
            if not syms:
                return self.send(400, json.dumps({"error": "No tickers given."}), "application/json")
            if len(syms) > 500:
                return self.send(400, json.dumps({"error": "At most 500 tickers at a time."}), "application/json")
            bad = [x for x in syms if not TICKER.match(x) or "/" in x]
            if bad:
                return self.send(400, json.dumps({"error": f"Not a valid stock ticker: {', '.join(bad[:10])}"}), "application/json")
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", start):
                return self.send(400, json.dumps({"error": "start must be YYYY-MM-DD"}), "application/json")
            try:
                sys.path.insert(0, HERE)
                import perf_api
                return self.send(200, json.dumps(perf_api.performance(syms, start)), "application/json")
            except Exception as e:
                return self.send(502, json.dumps({"error": str(e)}), "application/json")
        if url.path in ("/viewer", "/json_viewer.html"):
            if not os.path.exists(VIEWER):
                return self.send(404, "json_viewer.html is missing", "text/plain")
            with open(VIEWER, "rb") as f:
                return self.send(200, f.read(), "text/html; charset=utf-8")
        name = url.path.lstrip("/")
        if name == "latest_bo_scan.json":                  # newest bo_YYYY-MM-DD_HH-mm_scan.json
            scans = []
            for sub in ("breakouts", ""):
                folder = os.path.join(HERE, sub)
                if os.path.isdir(folder):
                    scans += [os.path.join(folder, f) for f in os.listdir(folder) if re.match(r"^bo_.*_scan\.json$", f)]
            scans.sort(key=os.path.basename)
            if not scans:
                return self.send(404, json.dumps({"error": "no bo_ scans yet"}), "application/json")
            with open(scans[-1], "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-File-Name", os.path.basename(scans[-1]))
            self.end_headers()
            self.wfile.write(data)
            return
        if name == "scan_today.js":
            path = os.path.join(HERE, name)
            if not os.path.isfile(path):
                return self.send(404, "// no scan yet", "application/javascript")
            with open(path, "rb") as f:
                return self.send(200, f.read(), "application/javascript; charset=utf-8")
        if JSON_FILE.match(name) and "/" not in name:      # a .json file in this folder (never a path)
            path = os.path.join(HERE, name)
            if not os.path.isfile(path):
                return self.send(404, json.dumps({"error": f"{name} not found"}), "application/json")
            with open(path, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Last-Modified", self.date_time_string(os.path.getmtime(path)))
            self.end_headers()
            self.wfile.write(data)
            return
        if url.path in ("/", "/index.html"):
            with open(PAGE, "rb") as f:
                return self.send(200, f.read(), "text/html; charset=utf-8")
        if url.path == "/api/tickfiles":
            return self.send(200, json.dumps({"files": tick_files()}), "application/json")
        if url.path == "/api/tickfile":
            name = parse_qs(url.query).get("name", [""])[0]
            if name not in tick_files():                 # only files from the listing, never a path
                return self.send(404, json.dumps({"error": f"No such ticker file: {name}"}), "application/json")
            try:
                tickers = read_tick_file(os.path.join(HERE, name))
            except OSError as e:
                return self.send(400, json.dumps({"error": f"Could not read {name}: {e}"}), "application/json")
            if not tickers:
                return self.send(400, json.dumps({"error": f"No tickers found in {name}"}), "application/json")
            return self.send(200, json.dumps({"name": name, "tickers": tickers}), "application/json")
        if url.path == "/api/check":
            q = parse_qs(url.query)
            raw = " ".join(q.get("symbols", [""])).upper()
            symbols = list(dict.fromkeys(s for s in re.split(r"[\s,;]+", raw) if s))
            bad = [s for s in symbols if not TICKER.match(s)]
            mode = q.get("mode", ["ma"])[0]
            if not symbols and mode != "breakout":
                return self.send(400, json.dumps({"error": "Enter at least one ticker."}), "application/json")
            if bad:
                return self.send(400, json.dumps({"error": f"Not a valid ticker: {', '.join(bad)}"}), "application/json")
            if len(symbols) > MAX_TICKERS:
                return self.send(400, json.dumps({"error": f"At most {MAX_TICKERS} tickers at a time."}), "application/json")
            if mode not in ("ma", "rsi", "breakout"):
                return self.send(400, json.dumps({"error": "mode must be ma, rsi or breakout"}), "application/json")
            extra = []
            if mode == "breakout":
                scanner = q.get("scanner", ["both"])[0]
                if scanner not in ("both", "early", "breakout"):
                    return self.send(400, json.dumps({"error": "scanner must be both, early or breakout"}), "application/json")
                extra = ["--mode", scanner]
                for name, flag in (("max_price", "--max-price"), ("min_price", "--min-price"),
                                   ("min_rvol", "--min-rvol"), ("within", "--within"), ("min_score", "--min-score")):
                    val = q.get(name, [""])[0].strip()
                    if val:
                        try:
                            float(val)
                        except ValueError:
                            return self.send(400, json.dumps({"error": f"{name} must be a number"}), "application/json")
                        extra += [flag, str(int(float(val))) if name == "within" else val]
            try:
                period = int(q.get("period", ["14"])[0])
            except ValueError:
                period = 0
            timeframe = q.get("timeframe", ["1Day"])[0]
            if mode == "rsi" and not 2 <= period <= 100:
                return self.send(400, json.dumps({"error": "RSI period must be between 2 and 100"}), "application/json")
            if mode == "rsi" and timeframe not in TIMEFRAMES:
                return self.send(400, json.dumps({"error": f"Unknown timeframe: {timeframe}"}), "application/json")
            code, result = run_check(symbols, q.get("only_above", ["0"])[0] == "1", mode, period,
                                     timeframe, q.get("only", [""])[0], extra)
            return self.send(code, json.dumps(result), "application/json")
        self.send(404, "Not found", "text/plain")

    def log_message(self, fmt, *args):
        sys.stderr.write("  " + fmt % args + "\n")


def main():
    ap = argparse.ArgumentParser(description="Web page for ma_check.py")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true", help="don't open the browser automatically")
    a = ap.parse_args()
    for path in (SCRIPT, RSI_SCRIPT, BREAKOUT_SCRIPT, PAGE):
        if not os.path.exists(path):
            sys.exit(f"Missing {os.path.basename(path)} in {HERE}")
    if not os.environ.get("APCA_API_KEY_ID") or not os.environ.get("APCA_API_SECRET_KEY"):
        print("Warning: APCA_API_KEY_ID / APCA_API_SECRET_KEY are not set in this window; checks will fail.")
    server = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    url = f"http://127.0.0.1:{a.port}"
    print(f"Stock check page running at {url}  (Ctrl+C to stop)")
    print(f"JSON viewer at {url}/viewer")
    print(f"Performance check at {url}/performance")
    if not a.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
