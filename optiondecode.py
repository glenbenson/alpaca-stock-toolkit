import re

def decode_occ(sym):
    m = re.fullmatch(r"([A-Z.]+)(\d{2})(\d{2})(\d{2})([CP])(\d{8})", sym)
    if not m:
        raise ValueError(f"Not an OCC symbol: {sym}")
    root, yy, mm, dd, cp, strike = m.groups()
    return {"underlying": root,
            "expiration": f"20{yy}-{mm}-{dd}",
            "type": "call" if cp == "C" else "put",
            "strike": int(strike) / 1000}

print(decode_occ("NVDA261218C00150000"))
# {'underlying': 'NVDA', 'expiration': '2026-12-18', 'type': 'call', 'strike': 150.0}