import os, sys, json, requests
from datetime import datetime, timedelta, timezone

H = {"APCA-API-KEY-ID": os.environ["APCA_API_KEY_ID"],
     "APCA-API-SECRET-KEY": os.environ["APCA_API_SECRET_KEY"]}
BASE = "https://data.alpaca.markets/v2/stocks"

symbols = [s.upper() for s in sys.argv[1:]] or ["NVDA"]
syms = ",".join(symbols)

trades = requests.get(f"{BASE}/trades/latest", headers=H,
                      params={"symbols": syms, "feed": "iex"}).json().get("trades", {})

start = (datetime.now(timezone.utc) - timedelta(days=10)).strftime("%Y-%m-%d")
bars = requests.get(f"{BASE}/bars", headers=H,
                    params={"symbols": syms, "timeframe": "1Day", "start": start,
                            "limit": 1000, "feed": "iex"}).json().get("bars", {})

out = [{"symbol": s,
        "latest_trade": trades.get(s),
        "bars": bars.get(s, [])[-5:]} for s in symbols]
print(json.dumps(out))          