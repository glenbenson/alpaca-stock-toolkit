"""
tos_link.py - send a ticker to the thinkorswim desktop app (Windows only).

thinkorswim has no official API for changing a chart's symbol, so this does what you
would do by hand: bring the thinkorswim window to the front, click the chart's symbol
box, type the symbol and press Enter.

ONE-TIME SETUP - tell it where the symbol box is:
    python tos_link.py --calibrate
    (you get 5 seconds to rest the mouse pointer on the chart's symbol box; the spot is
     saved in tos_link.json as an offset from the window's top-left corner, so it still
     works if you move the window. Re-run it if you change your thinkorswim layout.)

Test:
    python tos_link.py NVDA
"""
import ctypes
import ctypes.wintypes as wt
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "tos_link.json")
TITLE_WORDS = ("thinkorswim",)            # window title must contain one of these
CHART_HINTS = ("chart",)                  # prefer windows whose title also has one of these

VK = {".": 0xBE, "/": 0xBF, "-": 0xBD}
VK_RETURN, VK_MENU, VK_CONTROL, VK_A = 0x0D, 0x12, 0x11, 0x41
KEYUP = 0x0002
MOUSE_DOWN, MOUSE_UP = 0x0002, 0x0004
SW_RESTORE = 9


def _user32():
    u = ctypes.windll.user32
    try:
        u.SetProcessDPIAware()                # same pixel coordinates when calibrating and clicking
    except Exception:
        pass
    return u


def _windows():
    user32 = _user32()
    found = []
    proto = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def cb(hwnd, _):
        if user32.IsWindowVisible(hwnd):
            n = user32.GetWindowTextLengthW(hwnd)
            if n:
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                found.append((hwnd, buf.value))
        return True

    user32.EnumWindows(proto(cb), 0)
    return found


def load_config():
    try:
        with open(CONFIG, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def find_window(cfg=None):
    wins = [(h, t) for h, t in _windows() if any(w in t.lower() for w in TITLE_WORDS)]
    if not wins:
        return None, None
    if cfg and cfg.get("title"):              # the window that was calibrated, if still open
        same = [(h, t) for h, t in wins if t == cfg["title"]]
        if same:
            return same[0]
        hint = cfg.get("title_hint", "")
        like = [(h, t) for h, t in wins if hint and hint in t.lower()]
        if like:
            return like[0]
    charts = [(h, t) for h, t in wins if any(c in t.lower() for c in CHART_HINTS)]
    return (charts or wins)[0]


def _rect(hwnd):
    r = wt.RECT()
    _user32().GetWindowRect(hwnd, ctypes.byref(r))
    return r


def _key(vk, up=False):
    ctypes.windll.user32.keybd_event(vk, 0, KEYUP if up else 0, 0)


def _tap(vk):
    _key(vk); time.sleep(0.02); _key(vk, True); time.sleep(0.03)


def _click(x, y):
    user32 = _user32()
    old = wt.POINT()
    user32.GetCursorPos(ctypes.byref(old))
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.05)
    user32.mouse_event(MOUSE_DOWN, 0, 0, 0, 0); time.sleep(0.03)
    user32.mouse_event(MOUSE_UP, 0, 0, 0, 0)
    time.sleep(0.2)
    return old


def calibrate(seconds=5):
    if sys.platform != "win32":
        raise RuntimeError("Only works on Windows.")
    user32 = _user32()
    print("Bring thinkorswim forward and rest the mouse pointer on the chart's symbol box.")
    for i in range(seconds, 0, -1):
        print(f"  saving the position in {i}...", flush=True)
        time.sleep(1)
    pt = wt.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    hwnd = user32.WindowFromPoint(pt)
    top = user32.GetAncestor(hwnd, 2)         # GA_ROOT: the whole window, not a child
    n = user32.GetWindowTextLengthW(top)
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(top, buf, n + 1)
    title = buf.value
    if not any(w in title.lower() for w in TITLE_WORDS):
        raise RuntimeError(f"The pointer is over \"{title or 'an unnamed window'}\", not a thinkorswim window. Try again.")
    r = _rect(top)
    cfg = {"title": title,
           "title_hint": next((c for c in CHART_HINTS if c in title.lower()), ""),
           "offset_x": pt.x - r.left, "offset_y": pt.y - r.top}
    with open(CONFIG, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    print(f"Saved: window \"{title}\", symbol box at {cfg['offset_x']},{cfg['offset_y']} from its top-left corner.")
    return cfg


def send_symbol(symbol):
    """Bring thinkorswim forward, click the symbol box, type the symbol. Returns the window title."""
    if sys.platform != "win32":
        raise RuntimeError("Opening thinkorswim charts only works on Windows.")
    symbol = symbol.strip().upper()
    cfg = load_config()
    hwnd, title = find_window(cfg)
    if not hwnd:
        raise RuntimeError("thinkorswim window not found. Is thinkorswim open and logged in?")
    user32 = _user32()
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    # Windows only lets the foreground app hand over focus; a tap of Alt unlocks it.
    _key(VK_MENU); _key(VK_MENU, True)
    user32.SetForegroundWindow(hwnd)
    user32.BringWindowToTop(hwnd)
    time.sleep(0.35)
    if user32.GetForegroundWindow() != hwnd:
        raise RuntimeError("Windows would not bring thinkorswim to the front. Click thinkorswim once and try again.")
    old = None
    if "offset_x" in cfg:
        r = _rect(hwnd)
        old = _click(r.left + cfg["offset_x"], r.top + cfg["offset_y"])
        _key(VK_CONTROL); _tap(VK_A); _key(VK_CONTROL, True)      # select what's in the box
        time.sleep(0.05)
    for ch in symbol:
        if ch.isalnum():
            _tap(ord(ch))
        elif ch in VK:
            _tap(VK[ch])
    time.sleep(0.35)                        # give the symbol box time to show its matches
    _tap(VK_RETURN)
    if old is not None:
        user32.SetCursorPos(old.x, old.y)   # put the mouse back where it was
    if "offset_x" not in cfg:
        return title + " (not calibrated: run python tos_link.py --calibrate)"
    return title


if __name__ == "__main__":
    try:
        if len(sys.argv) == 2 and sys.argv[1] == "--calibrate":
            calibrate()
        elif len(sys.argv) == 2:
            print("Sent to:", send_symbol(sys.argv[1]))
        else:
            sys.exit("usage: python tos_link.py SYMBOL   |   python tos_link.py --calibrate")
    except Exception as e:
        sys.exit(f"Error: {e}")
