# Key	Meaning	In your example
# o	Open: first trade price of the day	$59.32
# h	High: highest price of the day	$60.63
# l	Low: lowest price of the day	$54.10
# c	Close: last trade price of the day	$54.13
# v	Volume: number of contracts traded	12
# n	Number of trades	12
# vw	Volume-weighted average price	$57.64
# t	Timestamp: the trading day, in UTC (05:00 UTC = midnight Eastern)	Nov 2, 2026

# Two differences from stocks:

# Prices are per share, and one contract covers 100 shares. A close of $54.13 means one contract cost about $5,413.
# Volume is contracts, not shares. 12 contracts changed hands that day. Here v and n are both 12, meaning each trade was a single contract.



import os, requests

H = {"APCA-API-KEY-ID": os.environ["APCA_API_KEY_ID"],
     "APCA-API-SECRET-KEY": os.environ["APCA_API_SECRET_KEY"]}
BASE = "https://data.alpaca.markets/v1beta1/options"

# Daily bars for one contract
r = requests.get(f"{BASE}/bars", headers=H,
                 params={"symbols": "NVDA261218C00150000", "timeframe": "1Day",
                         "start": "2026-11-01"})
print(r.text)

# Snapshots for the whole NVDA option chain
# r = requests.get(f"{BASE}/snapshots/NVDA", headers=H, params={"limit": 1000})
# print(r.text)