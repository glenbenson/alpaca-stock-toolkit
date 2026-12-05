"""Write scan_today.js from scan_today.json so json_viewer.html can open it automatically
when you double-click the viewer (browsers let a local page load a .js file next to it,
but not read a .json file).

breakout_scan.py does this for you whenever it saves scan_today.json. Run this by hand if
you made or edited scan_today.json some other way:
    python make_autoload.py                      # newest bo_..._scan.json -> scan_today.js
    python make_autoload.py other_results.json   # make that file the viewer's start-up file
"""
import json
import os
import sys
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))


def write_autoload(json_path):
    with open(json_path, "rb") as f:
        raw = f.read()
    for enc in ("utf-8-sig", "utf-16"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = raw.decode("latin-1")
    json.loads(text)                                   # make sure it's valid before publishing it
    payload = {"name": os.path.basename(json_path),
               "saved": datetime.fromtimestamp(os.path.getmtime(json_path)).strftime("%m-%d-%Y %H:%M"),
               "bytes": len(raw), "text": text}
    out = os.path.join(HERE, "scan_today.js")
    with open(out, "w", encoding="utf-8") as f:
        f.write("// Written by make_autoload.py / breakout_scan.py for json_viewer.html. Safe to delete.\n")
        f.write("window.AUTOLOAD_DATA = " + json.dumps(payload) + ";\n")
    return out


if __name__ == "__main__":
    if len(sys.argv) > 1:
        src = sys.argv[1]
    else:                                              # newest bo_..._scan.json, else scan_today.json
        import glob
        scans = sorted(glob.glob(os.path.join(HERE, "breakouts", "bo_*_scan.json")) + glob.glob(os.path.join(HERE, "bo_*_scan.json")),
                       key=os.path.basename)
        src = scans[-1] if scans else os.path.join(HERE, "scan_today.json")
    if not os.path.exists(src):
        sys.exit(f"{src} not found")
    try:
        print("Wrote", write_autoload(src))
    except ValueError as e:
        sys.exit(f"{src} is not valid JSON: {e}")
