import os, requests

H = {"APCA-API-KEY-ID": os.environ["APCA_API_KEY_ID"],          # optional for crypto,
     "APCA-API-SECRET-KEY": os.environ["APCA_API_SECRET_KEY"]}  # but raises your rate limit
BASE = "https://data.alpaca.markets/v1beta3/crypto/us"
syms = "BTC/USD,ETH/USD,SOL/USD"

# Latest trade for each
print(requests.get(f"{BASE}/latest/trades", headers=H, params={"symbols": syms}).text)

# Last 5 daily bars for each
print(requests.get(f"{BASE}/bars", headers=H,
                   params={"symbols": syms, "timeframe": "1Day", "limit": 15}).text)