"""
newsscanner.py - latest news for one or more tickers, with a short summary, a link to the
full story, and a bullish/bearish score from 0 (very bearish) to 10 (very bullish).

News comes from Alpaca's free news feed (Benzinga), so it uses your APCA_API_KEY_ID /
APCA_API_SECRET_KEY. Scores come from a built-in finance word list (instant, free), or
from Claude if you add --ai and set ANTHROPIC_API_KEY (better summaries and judgment).

Examples:
    python newsscanner.py NVDA                       # last 3 days, up to 10 stories
    python newsscanner.py NVDA AAPL TSLA --days 7 --limit 20
    python newsscanner.py --file tick_v.json         # tickers from a file
    python newsscanner.py NVDA --only bullish        # only bullish stories (score 6+)
    python newsscanner.py NVDA --min-score 7         # only clearly bullish stories
    python newsscanner.py NVDA AAPL --summary        # one row per ticker (overall mood)
    python newsscanner.py NVDA -o nvda_news          # save news/nvda_news.json (+ _summary.json)
    python newsscanner.py NVDA AAPL --save           # save news/news_YYYY-MM-DD_HH-mm_NVDA-AAPL.json (+ _summary)
    python newsscanner.py NVDA AAPL --html news.html # also write a quick web page to view
    python newsscanner.py NVDA --ai                  # let Claude summarize and score

Output: a JSON array, one story per line, newest first. Progress goes to stderr.
Score guide: 0-2 very bearish, 3-4 bearish, 5 neutral, 6-7 bullish, 8-10 very bullish.
Word-list scores are a rough guide, not advice; always read the story.
"""
import argparse
import html
import json
import math
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

NEWS_URL = "https://data.alpaca.markets/v1beta1/news"
CLAUDE_URL = "https://api.anthropic.com/v1/messages"
CLAUDE_MODEL = os.environ.get("NEWS_AI_MODEL", "claude-haiku-5-5")
TICKER = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}(/[A-Z]{2,5})?$")


def log(msg):
    print(msg, file=sys.stderr, flush=True)


# ------------------------------------------------------------------ word-list scoring
# (phrase, weight). Longer phrases are matched first so "price target raised" isn't
# also counted as "raised".
BULLISH = [
    ("raises guidance", 3), ("raised guidance", 3), ("boosts guidance", 3), ("raises outlook", 3), ("raises forecast", 3),
    ("beats estimates", 3), ("beat estimates", 3), ("tops estimates", 3), ("beats expectations", 3), ("above estimates", 2.5),
    ("better-than-expected", 2.5), ("better than expected", 2.5), ("record revenue", 2.5), ("record quarter", 2.5),
    ("upgrade", 2.5), ("upgraded", 2.5), ("upgrades", 2.5), ("price target raised", 2.5), ("raises price target", 2.5),
    ("raised price target", 2.5), ("boosts price target", 2.5), ("lifts price target", 2.5), ("initiates buy", 2), ("initiated at buy", 2),
    ("outperform", 2), ("overweight", 2), ("strong buy", 2.5), ("buy rating", 2), ("top pick", 2),
    ("fda approval", 3), ("fda approves", 3), ("approved by fda", 3), ("wins approval", 2.5), ("receives approval", 2.5),
    ("wins contract", 2.5), ("awarded contract", 2.5), ("awarded a contract", 2.5), ("lands contract", 2.5), ("secures contract", 2.5),
    ("buyback", 2), ("share repurchase", 2), ("repurchase program", 2), ("raises dividend", 2), ("dividend increase", 2), ("special dividend", 2),
    ("all-time high", 2), ("record high", 2), ("new high", 1.5), ("52-week high", 1.5),
    ("soars", 2.5), ("surges", 2.5), ("skyrockets", 3), ("jumps", 2), ("rallies", 2), ("climbs", 1.5), ("gains", 1), ("rises", 1),
    ("soaring", 2.5), ("surging", 2.5), ("jumping", 2), ("rallying", 2), ("climbing", 1.5), ("gaining", 1), ("rising", 1),
    ("rebounds", 1.5), ("higher", 0.5), ("strong demand", 2), ("robust demand", 2), ("profit rises", 2), ("profit jumps", 2.5),
    ("revenue growth", 1.5), ("margin expansion", 2), ("expands", 1), ("partnership", 1.5), ("partners with", 1.5), ("collaboration", 1),
    ("breakthrough", 2), ("bullish", 2), ("insider buying", 2), ("insider buys", 2), ("acquires stake", 1), ("short squeeze", 1.5),
    ("contract worth", 2), ("billion contract", 2.5), ("million contract", 1.5), ("wins", 1), ("awarded", 1.5), ("raise guidance", 3), ("raise outlook", 3),
    ("accelerat", 1), ("beat", 1.5), ("beats", 2), ("exceeds", 2), ("tops", 1), ("optimistic", 1.5), ("positive", 1),
]
BEARISH = [
    ("cuts guidance", 3), ("lowers guidance", 3), ("lowered guidance", 3), ("slashes guidance", 3.5), ("cuts outlook", 3), ("lowers outlook", 3),
    ("cuts forecast", 3), ("withdraws guidance", 3), ("misses estimates", 3), ("missed estimates", 3), ("below estimates", 2.5),
    ("misses expectations", 3), ("worse-than-expected", 2.5), ("worse than expected", 2.5), ("falls short", 2.5),
    ("downgrade", 2.5), ("downgraded", 2.5), ("downgrades", 2.5), ("price target cut", 2.5), ("cuts price target", 2.5),
    ("lowers price target", 2.5), ("lowered price target", 2.5), ("slashes price target", 3), ("underperform", 2), ("underweight", 2),
    ("sell rating", 2), ("initiates sell", 2), ("plunges", 3), ("plummets", 3), ("tumbles", 2.5), ("sinks", 2.5), ("slumps", 2.5),
    ("plunging", 3), ("tumbling", 2.5), ("sinking", 2.5), ("sliding", 2), ("dropping", 2), ("falling", 1.5), ("declining", 1.5),
    ("crashes", 3), ("tanks", 2.5), ("slides", 2), ("drops", 2), ("falls", 1.5), ("declines", 1.5), ("lower", 0.5), ("loses", 1.5),
    ("52-week low", 2), ("new low", 2), ("lawsuit", 2), ("sued", 2), ("class action", 2), ("investigation", 2), ("probe", 2),
    ("subpoena", 2.5), ("sec charges", 3), ("fraud", 3), ("accounting", 1), ("restatement", 3), ("recall", 2), ("halted", 2),
    ("layoffs", 1.5), ("job cuts", 1.5), ("bankruptcy", 4), ("chapter 11", 4), ("default", 3), ("going concern", 4), ("delist", 3),
    ("public offering", 2), ("stock offering", 2), ("secondary offering", 2.5), ("dilution", 2), ("convertible notes", 1.5),
    ("ceo resigns", 2.5), ("ceo steps down", 2), ("cfo resigns", 2.5), ("short seller", 2.5), ("short report", 2.5),
    ("data breach", 2), ("hack", 1.5), ("fine", 1), ("fined", 2), ("penalty", 1.5), ("antitrust", 1.5), ("tariff", 1),
    ("weak demand", 2), ("soft demand", 2), ("loss widens", 2.5), ("wider loss", 2.5), ("margin pressure", 2), ("warns", 2),
    ("warning", 1.5), ("bearish", 2), ("insider selling", 1.5), ("concern", 1), ("miss", 1.5), ("misses", 2), ("missed", 2), ("cut", 1),
    ("delay", 1.5), ("delays", 1.5), ("suspends", 2), ("pessimistic", 1.5), ("negative", 1),
]
NEGATORS = {"not", "no", "never", "without", "fails to", "failed to", "didn't", "doesn't", "won't"}
EVENTS = [
    ("earnings", r"\b(earnings|eps|quarterly results|q[1-4] results|reports q[1-4]|revenue of)\b"),
    ("guidance", r"\b(guidance|outlook|forecast)\b"),
    ("analyst", r"\b(upgrade|downgrade|price target|initiates|reiterates|maintains|analyst|rating)\b"),
    ("m&a", r"\b(acquire|acquisition|merger|to buy|takeover|buyout|deal to)\b"),
    ("fda", r"\b(fda|clinical|trial|phase [1-3i]+|drug)\b"),
    ("legal", r"\b(lawsuit|sued|court|sec |investigation|probe|settle|antitrust|subpoena)\b"),
    ("offering", r"\b(offering|dilution|convertible|shelf registration)\b"),
    ("buyback/dividend", r"\b(buyback|repurchase|dividend)\b"),
    ("insider", r"\b(insider|form 4|ceo buys|director buys)\b"),
    ("contract", r"\b(contract|award|order from|partnership|partners with)\b"),
    ("management", r"\b(ceo|cfo|resigns|steps down|appoints|names .* chief)\b"),
    ("price move", r"\b(shares (are )?(trading )?(higher|lower|up|down)|stock (is )?(moving|rising|falling)|soars|plunges|jumps|tumbles)\b"),
]
_PHRASES = sorted([(p, w) for p, w in BULLISH] + [(p, -w) for p, w in BEARISH], key=lambda x: -len(x[0]))


_SIGNAL_WORDS = {p for p, _ in _PHRASES if " " not in p}


def negated(words):
    """True if one of the (up to 3) words before a phrase negates it, e.g. 'not expected to beat'.
    A negator followed by another signal word ('not falling despite tariff') only negates that word."""
    for i, w in enumerate(words):
        two = " ".join(words[i:i + 2])
        if w in NEGATORS or two in NEGATORS:
            after = words[i + 1:]
            return not any(x.strip(".,;:!?") in _SIGNAL_WORDS for x in after)
    return False


def word_score(headline, summary):
    """Score 0-10 from the word list. Headline counts double. Returns (score, confidence, reasons)."""
    raw, hits, reasons = 0.0, 0, []
    for text, mult in ((headline, 2.0), (summary, 1.0)):
        t = " " + re.sub(r"\s+", " ", (text or "").lower()) + " "
        used = [False] * len(t)
        for phrase, w in _PHRASES:
            for m in re.finditer(r"(?<![a-z])" + re.escape(phrase), t):
                a, b = m.start(), m.end()
                if any(used[a:b]):
                    continue
                for i in range(a, b):
                    used[i] = True
                neg = negated(t[:a].split()[-3:])
                v = (-w if neg else w) * mult
                raw += v
                hits += 1
                tag = ("not " if neg else "") + phrase
                if tag not in reasons:
                    reasons.append(tag)
    score = 5 + 5 * math.tanh(raw / 8)
    conf = min(1.0, hits / 4)
    return round(score, 1), round(conf, 2), reasons[:8]


def label(score):
    if score is None:
        return "unknown"
    return ("very bearish" if score <= 2 else "bearish" if score < 4.5 else "neutral" if score <= 5.5
            else "bullish" if score < 8 else "very bullish")


def events(text):
    t = (text or "").lower()
    return [name for name, rx in EVENTS if re.search(rx, t)]


# ------------------------------------------------------------------ text helpers
def clean(s):
    s = html.unescape(re.sub(r"<[^>]+>", " ", s or ""))
    return re.sub(r"\s+", " ", s).strip()


def shorten(s, n=260):
    s = clean(s)
    if len(s) <= n:
        return s
    cut = s[:n]
    dot = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    if dot > n * 0.5:
        return cut[:dot + 1]
    return cut[:cut.rfind(" ")].rstrip(",;:-") + "..."


def local_time(iso):
    try:
        d = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone()
        return d.strftime("%m-%d-%Y %H:%M")
    except (ValueError, AttributeError):
        return iso


# ------------------------------------------------------------------ data sources
def alpaca_headers():
    k, s = os.environ.get("APCA_API_KEY_ID"), os.environ.get("APCA_API_SECRET_KEY")
    if not (k and s):
        raise RuntimeError("APCA_API_KEY_ID and APCA_API_SECRET_KEY must be set (Alpaca's news feed needs them).")
    return {"APCA-API-KEY-ID": k, "APCA-API-SECRET-KEY": s}


def fetch_news(symbol, start, limit, h):
    out, token = [], None
    while len(out) < limit:
        p = {"symbols": symbol, "start": start, "limit": min(50, limit - len(out)), "sort": "desc",
             "include_content": "false", "exclude_contentless": "false"}
        if token:
            p["page_token"] = token
        for attempt in range(3):
            r = requests.get(NEWS_URL, headers=h, params=p, timeout=20)
            if r.status_code == 429:
                time.sleep(2 * (attempt + 1)); continue
            break
        if r.status_code in (401, 403):
            raise RuntimeError(f"Alpaca refused the news request ({r.status_code}). Check your API keys.")
        r.raise_for_status()
        j = r.json()
        out += j.get("news") or []
        token = j.get("next_page_token")
        if not token:
            break
    return out


def claude_rate(rows, key):
    """Ask Claude for a short summary + 0-10 score for each story (batches of 15)."""
    done = 0
    for i in range(0, len(rows), 15):
        batch = rows[i:i + 15]
        items = [{"n": j, "ticker": r["ticker"], "headline": r["headline"], "text": r["_text"][:1500]} for j, r in enumerate(batch)]
        prompt = ("You rate stock news for a personal research tool. For each item, from the point of view of a shareholder "
                  "of the given ticker, write a plain-English summary of at most 2 short sentences, and a score from 0 to 10 "
                  "(0 = very bearish, 5 = neutral or not really about this stock, 10 = very bullish), and a reason of at most "
                  "12 words. Reply with only a JSON array of objects: {\"n\":..., \"summary\":..., \"score\":..., \"reason\":...}.\n\n"
                  + json.dumps(items))
        try:
            r = requests.post(CLAUDE_URL, timeout=90, headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                              "content-type": "application/json"},
                              json={"model": CLAUDE_MODEL, "max_tokens": 4000, "messages": [{"role": "user", "content": prompt}]})
            r.raise_for_status()
            text = "".join(c.get("text", "") for c in r.json().get("content", []))
            m = re.search(r"\[.*\]", text, re.S)
            for a in json.loads(m.group(0)) if m else []:
                j = a.get("n")
                if isinstance(j, int) and 0 <= j < len(batch):
                    row = batch[j]
                    sc = float(a.get("score"))
                    row["word_score"] = row["score"]
                    row.update({"score": round(max(0, min(10, sc)), 1), "rating": label(sc), "summary": shorten(a.get("summary") or row["summary"]),
                                "reason": a.get("reason"), "scored_by": "claude"})
                    done += 1
        except Exception as e:
            log(f"  Claude scoring failed for a batch ({e.__class__.__name__}: {e}); keeping word-list scores")
    log(f"  Claude scored {done} of {len(rows)} stories")


# ------------------------------------------------------------------ main work
def scan(tickers, days=3, limit=10, ai=False):
    h = alpaca_headers()
    start = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    now = datetime.now(timezone.utc)
    rows, seen = [], set()
    for t in tickers:
        try:
            news = fetch_news(t, start, limit, h)
        except requests.RequestException as e:
            log(f"  {t}: news request failed ({e})"); continue
        log(f"  {t}: {len(news)} stories")
        for n in news:
            head = clean(n.get("headline"))
            key = (t, re.sub(r"[^a-z0-9]", "", head.lower())[:80])
            if key in seen:
                continue                        # same story from two sources
            seen.add(key)
            summary_src = n.get("summary") or ""
            text = head + ". " + clean(summary_src)
            score, conf, reasons = word_score(head, summary_src)
            syms = n.get("symbols") or []
            in_head = re.search(r"\b" + re.escape(t) + r"\b", n.get("headline") or "") is not None
            relevance = "high" if in_head or len(syms) <= 2 else "medium" if len(syms) <= 5 else "low"
            created = n.get("created_at") or ""
            try:
                age = round((now - datetime.fromisoformat(created.replace("Z", "+00:00"))).total_seconds() / 3600, 1)
            except ValueError:
                age = None
            imgs = n.get("images") or []
            thumb = next((i.get("url") for i in imgs if i.get("size") == "thumb"), imgs[0].get("url") if imgs else None)
            rows.append({
                "ticker": t,
                "published": local_time(created),
                "age_hours": age,
                "headline": head,
                "summary": shorten(summary_src) or head,
                "url": n.get("url"),
                "source": n.get("source"),
                "author": n.get("author"),
                "score": score,
                "rating": label(score),
                "confidence": conf,
                "reason": ", ".join(reasons) if reasons else "no strong words found",
                "events": events(text),
                "relevance": relevance,
                "other_tickers": [s for s in syms if s != t][:12],
                "image": thumb,
                "scored_by": "word list",
                "published_utc": created,
                "id": n.get("id"),
                "_text": text,
            })
    if ai and rows:
        key = os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            log("  --ai needs ANTHROPIC_API_KEY set; using word-list scores")
        else:
            log(f"Asking Claude to summarize and score {len(rows)} stories...")
            claude_rate(rows, key)
    for r in rows:
        r.pop("_text", None)
    rows.sort(key=lambda r: r["published_utc"] or "", reverse=True)
    return rows


def summarize(rows, tickers):
    """One row per ticker: overall news mood, recent stories weigh more."""
    out = []
    for t in tickers:
        rs = [r for r in rows if r["ticker"] == t]
        if not rs:
            out.append({"ticker": t, "stories": 0, "news_score": None, "mood": "no news", "bullish": 0, "bearish": 0, "neutral": 0})
            continue
        wsum = ssum = 0.0
        for r in rs:
            w = (1.0 if r["relevance"] == "high" else 0.6 if r["relevance"] == "medium" else 0.3) * (0.5 ** ((r["age_hours"] or 0) / 48))
            w *= 0.5 + r["confidence"]
            wsum += w; ssum += w * r["score"]
        sc = round(ssum / wsum, 1) if wsum else 5.0
        bull = [r for r in rs if r["score"] > 5.5]; bear = [r for r in rs if r["score"] < 4.5]
        top = max(rs, key=lambda r: r["score"]); low = min(rs, key=lambda r: r["score"])
        out.append({"ticker": t, "stories": len(rs), "news_score": sc, "mood": label(sc),
                    "bullish": len(bull), "bearish": len(bear), "neutral": len(rs) - len(bull) - len(bear),
                    "latest": rs[0]["published"], "latest_headline": rs[0]["headline"], "latest_url": rs[0]["url"],
                    "most_bullish": top["headline"] if top["score"] > 5.5 else None, "most_bullish_url": top["url"] if top["score"] > 5.5 else None,
                    "most_bearish": low["headline"] if low["score"] < 4.5 else None, "most_bearish_url": low["url"] if low["score"] < 4.5 else None,
                    "events": sorted({e for r in rs for e in r["events"]})})
    return out


def write_html(path, rows, summary):
    def color(s):
        if s is None: return "#eef0f3"
        return "#d8f3e0" if s >= 6 else "#fde2e0" if s <= 4 else "#f3f4f6"
    e = html.escape
    def link(u, t):
        return f"<a href='{e(u)}' target=_blank>{e(t or '')}</a>" if u else ""
    sum_rows = "".join(f"<tr><td><b>{e(s['ticker'])}</b></td><td style='background:{color(s['news_score'])}'>{'' if s['news_score'] is None else s['news_score']}</td>"
                       f"<td>{e(s['mood'])}</td><td>{s['stories']}</td><td>{s['bullish']}</td><td>{s['bearish']}</td>"
                       f"<td>{link(s.get('latest_url'), s.get('latest_headline'))}</td></tr>" for s in summary)
    art = "".join(f"<tr><td>{e(r['published'])}</td><td><b>{e(r['ticker'])}</b></td><td style='background:{color(r['score'])};text-align:center'><b>{r['score']}</b><br><small>{e(r['rating'])}</small></td>"
                  f"<td><a href='{e(r['url'] or '#')}' target=_blank><b>{e(r['headline'])}</b></a>{'' if r['summary'] == r['headline'] else '<br><span>' + e(r['summary']) + '</span>'}<br>"
                  f"<small style='color:#5b6675'>{e(r['source'] or '')} · {e(', '.join(r['events']))} · why: {e(r['reason'] or '')}</small></td></tr>" for r in rows)
    page = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>News scan</title><style>
body{{font:14px/1.45 "Segoe UI",sans-serif;margin:20px;color:#1b2430;background:#f6f8fb}} table{{border-collapse:collapse;background:#fff;width:100%;margin-bottom:22px}}
th,td{{border-bottom:1px solid #dde3ea;padding:6px 9px;text-align:left;vertical-align:top}} th{{background:#eef2f7;font-size:12px}} a{{color:#1f3a5f}}
h1{{font-size:20px}} h2{{font-size:15px;color:#1f3a5f}}</style></head><body><h1>News scan · {datetime.now().strftime('%m-%d-%Y %H:%M')}</h1>
<h2>By ticker</h2><table><tr><th>Ticker</th><th>News score</th><th>Mood</th><th>Stories</th><th>Bullish</th><th>Bearish</th><th>Latest</th></tr>{sum_rows}</table>
<h2>Stories</h2><table><tr><th>Published</th><th>Ticker</th><th>Score</th><th>Story</th></tr>{art}</table>
<p style="font-size:12px;color:#5b6675">Scores: 0 very bearish, 5 neutral, 10 very bullish. Automated ratings are a rough guide; read the story. Not financial advice.</p></body></html>"""
    with open(path, "w", encoding="utf-8") as f:
        f.write(page)


def read_tickers(path):
    with open(path, "rb") as f:
        raw = f.read()
    text = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8-sig")
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            data = next((v for v in data.values() if isinstance(v, list)), list(data))
        return [(x if isinstance(x, str) else x.get("symbol") or x.get("ticker") or "") for x in data]
    except ValueError:
        return re.split(r"[\s,;]+", text)


def in_folder(name, folder):
    """A bare file name goes into the <folder> sub folder next to this script; a path is used as given."""
    if os.path.dirname(name):
        return name
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)), folder)
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, name)


def main():
    ap = argparse.ArgumentParser(description="Latest news with bullish/bearish scores.", formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog=__doc__.split("Examples:")[1])
    ap.add_argument("tickers", nargs="*", help="e.g. NVDA AAPL")
    ap.add_argument("--file", help="ticker file (JSON list, script output like bo_ scans, or comma separated)")
    ap.add_argument("--days", type=float, default=3, help="look back this many days (default 3)")
    ap.add_argument("--limit", type=int, default=10, help="max stories per ticker (default 10)")
    ap.add_argument("--min-score", type=float, help="only stories scoring at least this")
    ap.add_argument("--max-score", type=float, help="only stories scoring at most this")
    ap.add_argument("--only", choices=["bullish", "bearish", "neutral"], help="only this kind of story")
    ap.add_argument("--relevant", action="store_true", help="skip stories where the ticker is one of many mentioned")
    ap.add_argument("--summary", action="store_true", help="print one row per ticker instead of every story")
    ap.add_argument("--ai", action="store_true", help="summarize and score with Claude (needs ANTHROPIC_API_KEY)")
    ap.add_argument("--html", help="also write a simple web page with the results")
    ap.add_argument("-o", "--output", help="save stories to this .json (and a _summary.json beside it)")
    ap.add_argument("--save", action="store_true", help="save with a dated name: news_YYYY-MM-DD_HH-mm_TICKERS.json")
    a = ap.parse_args()

    tickers = [t.strip().upper() for t in a.tickers]
    if a.file:
        tickers += [str(t).strip().upper() for t in read_tickers(a.file)]
    tickers = list(dict.fromkeys(t for t in tickers if t))
    bad = [t for t in tickers if not TICKER.match(t)]
    if bad:
        ap.error(f"not a valid ticker: {', '.join(bad)}")
    if not tickers:
        ap.error("give at least one ticker (or --file)")
    if len(tickers) > 200:
        ap.error("at most 200 tickers at a time")
    if a.limit < 1 or a.limit > 200:
        ap.error("--limit must be 1-200")

    log(f"Getting news for {len(tickers)} ticker(s), last {a.days:g} days...")
    rows = scan(tickers, a.days, a.limit, a.ai)
    if a.relevant:
        rows = [r for r in rows if r["relevance"] != "low"]
    if a.min_score is not None:
        rows = [r for r in rows if r["score"] >= a.min_score]
    if a.max_score is not None:
        rows = [r for r in rows if r["score"] <= a.max_score]
    if a.only:
        rows = [r for r in rows if (r["score"] > 5.5) == (a.only == "bullish") and (r["score"] < 4.5) == (a.only == "bearish")]
    summary = summarize(rows, tickers)

    if a.save and not a.output:
        tag = "-".join(t.replace("/", "-") for t in tickers[:4]) + (f"+{len(tickers) - 4}" if len(tickers) > 4 else "")
        a.output = f"news_{datetime.now().strftime('%Y-%m-%d_%H-%M')}_{tag}"
    dump = lambda data: "[\n" + ",\n".join(json.dumps(r, ensure_ascii=False) for r in data) + "\n]\n"
    if a.output:
        base = in_folder(a.output[:-5] if a.output.lower().endswith(".json") else a.output, "news")
        with open(base + ".json", "w", encoding="utf-8") as f:
            f.write(dump(rows))
        with open(base + "_summary.json", "w", encoding="utf-8") as f:
            f.write(dump(summary))
        shown = os.path.relpath(base, os.path.dirname(os.path.abspath(__file__))).replace("\\", "/")
        log(f"Saved {len(rows)} stories to {shown}.json and the per-ticker summary to {shown}_summary.json")
    if a.html:
        write_html(a.html, rows, summary)
        log(f"Wrote {a.html}")
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stdout.write(dump(summary if a.summary else rows))
    bull = sum(1 for r in rows if r["score"] > 5.5); bear = sum(1 for r in rows if r["score"] < 4.5)
    log(f"Done: {len(rows)} stories ({bull} bullish, {bear} bearish, {len(rows) - bull - bear} neutral)")


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as e:
        sys.exit(f"Error: {e}")
