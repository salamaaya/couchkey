#!/usr/bin/env python3
"""
CouchKey — use your phone as a keyboard + trackpad for a Linux laptop on a TV.

No dependencies beyond Python 3. Input injection uses, in order:
  - a built-in virtual keyboard/mouse via /dev/uinput, when writable
    (works on both X11 and Wayland; on Fedora the logged-in user usually
    has access automatically)
  - xdotool  on X11
  - ydotool  on Wayland (needs the ydotoold daemon running)

Run:  python3 couchkey.py
Then open the printed URL on your phone (same Wi-Fi). Add it to your
home screen for an app-like experience.

When an external display (HDMI / DisplayPort / USB-C) is plugged in,
CouchKey pops a pairing page with a QR code on the laptop screen, so a
phone can connect by scanning instead of typing an address. Disable with
COUCHKEY_PAIR_POPUP=0. Set COUCHKEY_REQUIRE_DISPLAY=1 to only accept
input while an external display is attached.
"""
import fcntl
import html
import json
import os
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs


def _load_env_file():
    """Pick up ~/.config/couchkey/env so manual runs share the service's
    token/port. Real environment variables win."""
    path = os.path.expanduser("~/.config/couchkey/env")
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, value = line.split("=", 1)
                    os.environ.setdefault(key.strip(), value.strip())
    except OSError:
        pass


__version__ = "0.1.1"

_load_env_file()
PORT = int(os.environ.get("COUCHKEY_PORT", "8765"))
TOKEN = os.environ.get("COUCHKEY_TOKEN") or secrets.token_urlsafe(9)
PAIR_POPUP = os.environ.get("COUCHKEY_PAIR_POPUP", "1") != "0"
POPUP_ON_START = os.environ.get("COUCHKEY_PAIR_POPUP_ON_START", "1") != "0"
try:
    STARTUP_POPUP_DELAY = float(
        os.environ.get("COUCHKEY_STARTUP_POPUP_DELAY", "8"))
except ValueError:
    STARTUP_POPUP_DELAY = 8.0
REQUIRE_DISPLAY = os.environ.get("COUCHKEY_REQUIRE_DISPLAY", "0") == "1"

# ---------------------------------------------------------------- input layer

def session_type():
    if os.environ.get("WAYLAND_DISPLAY"):
        return "wayland"
    if os.environ.get("DISPLAY"):
        return "x11"
    # A systemd user service can start before the graphical session's
    # environment is imported, so fall back to looking for the sockets.
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    try:
        if any(name.startswith("wayland-") and not name.endswith(".lock")
               for name in os.listdir(runtime)):
            return "wayland"
    except OSError:
        pass
    try:
        if os.listdir("/tmp/.X11-unix"):
            return "x11"
    except OSError:
        pass
    return os.environ.get("XDG_SESSION_TYPE", "unknown")

SESSION = session_type()
BACKEND = None  # chosen below, once the uinput backend is defined
UINPUT = None

# key name -> (xdotool name, linux input code for ydotool)
KEYS = {
    "esc": ("Escape", 1), "tab": ("Tab", 15), "enter": ("Return", 28),
    "backspace": ("BackSpace", 14), "space": ("space", 57),
    "up": ("Up", 103), "down": ("Down", 108),
    "left": ("Left", 105), "right": ("Right", 106),
    "home": ("Home", 102), "end": ("End", 107),
    "pgup": ("Prior", 104), "pgdn": ("Next", 109),
    "delete": ("Delete", 111), "super": ("Super_L", 125),
    "alt_tab": ("alt+Tab", None), "ctrl_c": ("ctrl+c", None),
    "ctrl_v": ("ctrl+v", None), "ctrl_a": ("ctrl+a", None),
    "ctrl_z": ("ctrl+z", None), "ctrl_l": ("ctrl+l", None),
    "fullscreen": ("f", 33),
    "playpause": ("XF86AudioPlay", 164),
    "volup": ("XF86AudioRaiseVolume", 115),
    "voldown": ("XF86AudioLowerVolume", 114),
    "mute": ("XF86AudioMute", 113),
    "browser_back": ("alt+Left", None),
    "browser_fwd": ("alt+Right", None),
}
# ydotool combos: (modifier code, key code)
YD_COMBOS = {
    "alt_tab": (56, 15), "ctrl_c": (29, 46), "ctrl_v": (29, 47),
    "ctrl_a": (29, 30), "ctrl_z": (29, 44), "ctrl_l": (29, 38),
    "browser_back": (56, 105), "browser_fwd": (56, 106),
}

# ------------------------------------------------------- uinput (built-in)
# A virtual keyboard+mouse created directly through /dev/uinput, so no
# xdotool/ydotool install is needed when the user can write to that device.

_EV_SYN, _EV_KEY, _EV_REL = 0, 1, 2
_REL_X, _REL_Y, _REL_WHEEL = 0, 1, 8
_BTN = {1: 0x110, 2: 0x112, 3: 0x111}  # left, middle, right
_KEY_SHIFT = 42

_CHAR_KEYS = {}
for _row, _codes in [
    ("`1234567890-=", [41, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13]),
    ("qwertyuiop[]\\", [16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27, 43]),
    ("asdfghjkl;'", [30, 31, 32, 33, 34, 35, 36, 37, 38, 39, 40]),
    ("zxcvbnm,./", [44, 45, 46, 47, 48, 49, 50, 51, 52, 53]),
]:
    for _ch, _code in zip(_row, _codes):
        _CHAR_KEYS[_ch] = (_code, False)
for _shifted, _base in zip('~!@#$%^&*()_+{}|:"<>?', "`1234567890-=[]\\;',./"):
    _CHAR_KEYS[_shifted] = (_CHAR_KEYS[_base][0], True)
for _ch in "abcdefghijklmnopqrstuvwxyz":
    _CHAR_KEYS[_ch.upper()] = (_CHAR_KEYS[_ch][0], True)
_CHAR_KEYS.update({" ": (57, False), "\n": (28, False), "\t": (15, False)})


class UInput:
    def __init__(self):
        self.fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        self.lock = threading.Lock()
        # UI_SET_EVBIT / UI_SET_KEYBIT / UI_SET_RELBIT
        for ev in (_EV_KEY, _EV_REL):
            fcntl.ioctl(self.fd, 0x40045564, ev)
        for code in list(range(1, 128)) + [164, 272, 273, 274]:
            fcntl.ioctl(self.fd, 0x40045565, code)
        for rel in (_REL_X, _REL_Y, _REL_WHEEL):
            fcntl.ioctl(self.fd, 0x40045566, rel)
        # struct uinput_user_dev: name[80], input_id, ff_effects_max, abs*[64]x4
        dev = struct.pack("80sHHHHI", b"CouchKey virtual keyboard/mouse",
                          0x03, 0x1234, 0x5678, 1, 0) + b"\x00" * (256 * 4)
        os.write(self.fd, dev)
        fcntl.ioctl(self.fd, 0x5501)  # UI_DEV_CREATE
        time.sleep(0.5)  # let the compositor pick the device up

    def _emit(self, ev_type, code, value):
        os.write(self.fd, struct.pack("llHHi", 0, 0, ev_type, code, value))

    def _syn(self):
        self._emit(_EV_SYN, 0, 0)

    def key(self, code, combo_mod=None):
        with self.lock:
            if combo_mod:
                self._emit(_EV_KEY, combo_mod, 1)
            self._emit(_EV_KEY, code, 1)
            self._syn()
            self._emit(_EV_KEY, code, 0)
            if combo_mod:
                self._emit(_EV_KEY, combo_mod, 0)
            self._syn()
        return True

    def type_text(self, text):
        with self.lock:
            for ch in text:
                if ch not in _CHAR_KEYS:
                    continue  # unsupported character (non-US layout etc.)
                code, shift = _CHAR_KEYS[ch]
                if shift:
                    self._emit(_EV_KEY, _KEY_SHIFT, 1)
                self._emit(_EV_KEY, code, 1)
                self._syn()
                self._emit(_EV_KEY, code, 0)
                if shift:
                    self._emit(_EV_KEY, _KEY_SHIFT, 0)
                self._syn()
                time.sleep(0.002)
        return True

    def move(self, dx, dy):
        with self.lock:
            if dx:
                self._emit(_EV_REL, _REL_X, dx)
            if dy:
                self._emit(_EV_REL, _REL_Y, dy)
            self._syn()
        return True

    def click(self, button):
        return self.key(_BTN[button])

    def scroll(self, amount):
        with self.lock:
            self._emit(_EV_REL, _REL_WHEEL, -amount)  # wheel + is up
            self._syn()
        return True


def _choose_backend():
    global BACKEND, UINPUT, SESSION
    SESSION = session_type()
    if os.access("/dev/uinput", os.W_OK):
        try:
            UINPUT = UInput()
            BACKEND = "uinput"
            return
        except OSError:
            UINPUT = None
    if SESSION == "wayland" and shutil.which("ydotool"):
        BACKEND = "ydotool"
    elif shutil.which("xdotool"):
        BACKEND = "xdotool"
    elif shutil.which("ydotool"):
        BACKEND = "ydotool"


_choose_backend()

_backend_retry_at = 0.0


def ensure_backend():
    """Retry backend setup if it failed at startup.

    At login the service can start a few seconds before logind applies
    the seat ACL that makes /dev/uinput writable, so a one-shot check
    would leave CouchKey with no input backend until restarted.
    """
    global _backend_retry_at
    if BACKEND == "uinput":
        return
    now = time.time()
    if now < _backend_retry_at:
        return
    _backend_retry_at = now + 5
    before = BACKEND
    _choose_backend()
    if BACKEND != before:
        print(f"Input backend now available: {BACKEND}", flush=True)


def run(cmd):
    try:
        subprocess.run(cmd, timeout=5, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=False)
        return True
    except Exception:
        return False

def type_text(text):
    if not text:
        return True
    if BACKEND == "uinput":
        return UINPUT.type_text(text)
    if BACKEND == "xdotool":
        return run(["xdotool", "type", "--clearmodifiers", "--delay", "0", "--", text])
    if BACKEND == "ydotool":
        return run(["ydotool", "type", "--", text])
    return False

def press_key(name):
    if name not in KEYS:
        return False
    xname, code = KEYS[name]
    if BACKEND == "uinput":
        if name in YD_COMBOS:
            mod, key = YD_COMBOS[name]
            return UINPUT.key(key, combo_mod=mod)
        return UINPUT.key(code)
    if BACKEND == "xdotool":
        return run(["xdotool", "key", "--clearmodifiers", xname])
    if BACKEND == "ydotool":
        if name in YD_COMBOS:
            mod, key = YD_COMBOS[name]
            return run(["ydotool", "key", f"{mod}:1", f"{key}:1",
                        f"{key}:0", f"{mod}:0"])
        return run(["ydotool", "key", f"{code}:1", f"{code}:0"])
    return False

def move_mouse(dx, dy):
    dx, dy = int(dx), int(dy)
    if not dx and not dy:
        return True
    if BACKEND == "uinput":
        return UINPUT.move(dx, dy)
    if BACKEND == "xdotool":
        return run(["xdotool", "mousemove_relative", "--", str(dx), str(dy)])
    if BACKEND == "ydotool":
        return run(["ydotool", "mousemove", "-x", str(dx), "-y", str(dy)])
    return False

def click(button):  # 1 left, 2 middle, 3 right
    if BACKEND == "uinput":
        return UINPUT.click(button)
    if BACKEND == "xdotool":
        return run(["xdotool", "click", str(button)])
    if BACKEND == "ydotool":
        code = {1: "0xC0", 2: "0xC2", 3: "0xC1"}[button]
        return run(["ydotool", "click", code])
    return False

def scroll(amount):  # positive = down
    if BACKEND == "uinput":
        return UINPUT.scroll(max(-10, min(10, amount)))
    if BACKEND == "xdotool":
        btn = "5" if amount > 0 else "4"
        ok = True
        for _ in range(min(abs(amount), 10)):
            ok = run(["xdotool", "click", btn]) and ok
        return ok
    if BACKEND == "ydotool":
        return run(["ydotool", "mousemove", "--wheel", "-x", "0",
                    "-y", str(-amount)])
    return False

def handle_action(a):
    ensure_backend()
    kind = a.get("type")
    if kind == "text":
        return type_text(str(a.get("text", ""))[:2000])
    if kind == "backspaces":
        n = max(0, min(int(a.get("count", 0)), 200))
        return all(press_key("backspace") for _ in range(n)) if n else True
    if kind == "key":
        return press_key(str(a.get("key", "")))
    if kind == "move":
        return move_mouse(a.get("dx", 0), a.get("dy", 0))
    if kind == "click":
        return click(int(a.get("button", 1)))
    if kind == "scroll":
        return scroll(int(a.get("amount", 0)))
    return False

# ------------------------------------------------------------- QR code
# Minimal QR encoder (byte mode, error-correction level M, versions 1-10)
# so the pairing page needs no dependencies. Matrices verified against
# the python-qrcode library during development.

_QR_M = {  # version: (ec codewords per block, [(blocks, data cw each)])
    1: (10, [(1, 16)]), 2: (16, [(1, 28)]), 3: (26, [(1, 44)]),
    4: (18, [(2, 32)]), 5: (24, [(2, 43)]), 6: (16, [(4, 27)]),
    7: (18, [(4, 31)]), 8: (22, [(2, 38), (2, 39)]),
    9: (22, [(3, 36), (2, 37)]), 10: (26, [(4, 43), (1, 44)]),
}
_QR_ALIGN = {1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30],
             6: [6, 34], 7: [6, 22, 38], 8: [6, 24, 42],
             9: [6, 26, 46], 10: [6, 28, 50]}
_QR_REMAINDER = {1: 0, 2: 7, 3: 7, 4: 7, 5: 7, 6: 7, 7: 0, 8: 0, 9: 0, 10: 0}

_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a, b):
    return 0 if a == 0 or b == 0 else _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_divisor(deg):
    result = [0] * (deg - 1) + [1]
    root = 1
    for _ in range(deg):
        for j in range(len(result)):
            result[j] = _gf_mul(result[j], root)
            if j + 1 < len(result):
                result[j] ^= result[j + 1]
        root = _gf_mul(root, 0x02)
    return result


def _rs_remainder(data, divisor):
    result = [0] * len(divisor)
    for b in data:
        factor = b ^ result.pop(0)
        result.append(0)
        for i, coef in enumerate(divisor):
            result[i] ^= _gf_mul(coef, factor)
    return result


def _qr_final_bits(data, version):
    ec_len, groups = _QR_M[version]
    total_data = sum(n * c for n, c in groups)
    bits = []

    def put(val, length):
        for i in range(length - 1, -1, -1):
            bits.append((val >> i) & 1)

    put(0b0100, 4)  # byte mode
    put(len(data), 8 if version < 10 else 16)
    for b in data:
        put(b, 8)
    capacity = total_data * 8
    put(0, min(4, capacity - len(bits)))
    while len(bits) % 8:
        bits.append(0)
    pad = 0
    while len(bits) < capacity:
        put((0xEC, 0x11)[pad % 2], 8)
        pad += 1
    datacw = []
    for i in range(0, capacity, 8):
        byte = 0
        for bit in bits[i:i + 8]:
            byte = (byte << 1) | bit
        datacw.append(byte)

    divisor = _rs_divisor(ec_len)
    blocks, k = [], 0
    for count, per in groups:
        for _ in range(count):
            block = datacw[k:k + per]
            k += per
            blocks.append((block, _rs_remainder(block, divisor)))
    result = []
    for i in range(max(len(b[0]) for b in blocks)):
        for block, _ in blocks:
            if i < len(block):
                result.append(block[i])
    for i in range(ec_len):
        for _, ec in blocks:
            result.append(ec[i])
    out = []
    for b in result:
        for i in range(7, -1, -1):
            out.append((b >> i) & 1)
    return out + [0] * _QR_REMAINDER[version]


def _qr_mask_bit(mask, x, y):
    r, c = y, x
    if mask == 0:
        return (r + c) % 2 == 0
    if mask == 1:
        return r % 2 == 0
    if mask == 2:
        return c % 3 == 0
    if mask == 3:
        return (r + c) % 3 == 0
    if mask == 4:
        return (r // 2 + c // 3) % 2 == 0
    if mask == 5:
        return (r * c) % 2 + (r * c) % 3 == 0
    if mask == 6:
        return ((r * c) % 2 + (r * c) % 3) % 2 == 0
    return ((r + c) % 2 + (r * c) % 3) % 2 == 0


def _qr_format(m, fn, size, mask):
    # EC level M has format bits 00, so the 5 data bits are just the mask.
    rem = mask
    for _ in range(10):
        rem = (rem << 1) ^ ((rem >> 9) * 0x537)
    bits = ((mask << 10) | rem) ^ 0x5412

    def setf(x, y, val):
        m[y][x] = bool(val)
        fn[y][x] = True

    for i in range(6):
        setf(8, i, (bits >> i) & 1)
    setf(8, 7, (bits >> 6) & 1)
    setf(8, 8, (bits >> 7) & 1)
    setf(7, 8, (bits >> 8) & 1)
    for i in range(9, 15):
        setf(14 - i, 8, (bits >> i) & 1)
    for i in range(8):
        setf(size - 1 - i, 8, (bits >> i) & 1)
    for i in range(8, 15):
        setf(8, size - 15 + i, (bits >> i) & 1)
    setf(8, size - 8, 1)  # dark module


def _qr_draw(version, bits, mask):
    size = version * 4 + 17
    m = [[False] * size for _ in range(size)]
    fn = [[False] * size for _ in range(size)]

    def setf(x, y, val):
        if 0 <= x < size and 0 <= y < size:
            m[y][x] = bool(val)
            fn[y][x] = True

    for i in range(size):  # timing patterns
        setf(6, i, i % 2 == 0)
        setf(i, 6, i % 2 == 0)
    for cx, cy in [(3, 3), (size - 4, 3), (3, size - 4)]:  # finders
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                dist = max(abs(dx), abs(dy))
                setf(cx + dx, cy + dy, dist != 2 and dist != 4)
    centers = _QR_ALIGN[version]
    for i, cy in enumerate(centers):
        for j, cx in enumerate(centers):
            if (i == 0 and j == 0) or (i == 0 and j == len(centers) - 1) \
                    or (i == len(centers) - 1 and j == 0):
                continue  # overlaps a finder
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    setf(cx + dx, cy + dy, max(abs(dx), abs(dy)) != 1)
    _qr_format(m, fn, size, 0)  # reserve format modules
    if version >= 7:
        rem = version
        for _ in range(12):
            rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
        vbits = (version << 12) | rem
        for i in range(18):
            bit = (vbits >> i) & 1
            setf(size - 11 + i % 3, i // 3, bit)
            setf(i // 3, size - 11 + i % 3, bit)
    i = 0
    right = size - 1
    while right >= 1:
        if right == 6:
            right = 5
        for vert in range(size):
            for j in range(2):
                x = right - j
                upward = (right & 2) == 0
                if x < 6:  # direction flips left of the timing column
                    upward = not upward
                y = size - 1 - vert if upward else vert
                if not fn[y][x]:
                    bit = bits[i] if i < len(bits) else 0
                    if _qr_mask_bit(mask, x, y):
                        bit ^= 1
                    m[y][x] = bool(bit)
                    i += 1
        right -= 2
    _qr_format(m, fn, size, mask)
    return m


def _qr_penalty(m):
    size = len(m)
    score = 0
    lines = list(m) + [[m[y][x] for y in range(size)] for x in range(size)]
    for line in lines:  # long runs of one color
        run, color = 1, line[0]
        for v in line[1:] + [not color]:
            if v == color:
                run += 1
            else:
                if run >= 5:
                    score += 3 + run - 5
                run, color = 1, v
    for y in range(size - 1):  # 2x2 blocks
        for x in range(size - 1):
            if m[y][x] == m[y][x + 1] == m[y + 1][x] == m[y + 1][x + 1]:
                score += 3
    pattern = [True, False, True, True, True, False, True,
               False, False, False, False]
    for line in lines:  # finder-like pattern with quiet zone
        for i in range(size - 10):
            if line[i:i + 11] == pattern or line[i:i + 11] == pattern[::-1]:
                score += 40
    dark = sum(sum(row) for row in m)  # balance
    total = size * size
    k = (abs(dark * 20 - total * 10) + total - 1) // total - 1
    return score + max(k, 0) * 10


def qr_matrix(text, mask=None):
    """QR module matrix (list of rows of bool) for text, EC level M."""
    data = text.encode()
    for version in range(1, 11):
        _, groups = _QR_M[version]
        total = sum(n * c for n, c in groups)
        if 4 + (8 if version < 10 else 16) + 8 * len(data) <= total * 8:
            break
    else:
        raise ValueError("text too long for QR code")
    bits = _qr_final_bits(data, version)
    if mask is not None:
        return _qr_draw(version, bits, mask)
    return min((_qr_draw(version, bits, mk) for mk in range(8)),
               key=_qr_penalty)


def qr_svg(text):
    m = qr_matrix(text)
    size, border = len(m), 4
    dim = size + 2 * border
    path = "".join(f"M{x + border} {y + border}h1v1h-1z"
                   for y, row in enumerate(m)
                   for x, v in enumerate(row) if v)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {dim} {dim}" '
            f'role="img" aria-label="CouchKey pairing QR code">'
            f'<rect width="{dim}" height="{dim}" fill="#fff"/>'
            f'<path d="{path}" fill="#000"/></svg>')


def qr_terminal(text):
    m = qr_matrix(text)
    size, border = len(m), 2
    dim = size + 2 * border

    def cell(x, y):
        return border <= x < border + size and border <= y < border + size \
            and m[y - border][x - border]

    lines = []
    for y in range(0, dim, 2):
        line = ""
        for x in range(dim):
            top, bottom = cell(x, y), cell(x, y + 1)
            line += "█" if top and bottom else "▀" if top else \
                "▄" if bottom else " "
        lines.append(line)
    return "\n".join(lines)


# ------------------------------------------- external display detection
# Linux lists display connectors under /sys/class/drm (card1-DP-1,
# card1-HDMI-A-1, card1-eDP-1, ...). Anything connected that isn't the
# built-in panel counts as a TV/external display, whatever the cable:
# native HDMI, DisplayPort, or USB-C alt-mode all show up here.

DRM_DIR = os.environ.get("COUCHKEY_DRM_DIR", "/sys/class/drm")
STATE = {"displays": [], "last_phone": 0.0}


def _edid_name(path):
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return None
    for off in (54, 72, 90, 108):  # descriptor blocks; tag 0xFC = name
        block = data[off:off + 18]
        if len(block) == 18 and block[:3] == b"\x00\x00\x00" \
                and block[3] == 0xFC:
            name = block[5:].decode("ascii", "ignore").strip(" \n\x00")
            if name:
                return name
    return None


def external_displays():
    out = []
    try:
        entries = sorted(os.listdir(DRM_DIR))
    except OSError:
        return out
    for entry in entries:
        card, sep, connector = entry.partition("-")
        if not sep or not card.startswith("card"):
            continue
        if connector.startswith(("eDP", "LVDS", "DSI", "Virtual",
                                 "Writeback")):
            continue  # built-in panel or not a real display
        base = os.path.join(DRM_DIR, entry)
        try:
            with open(os.path.join(base, "status")) as f:
                if f.read().strip() != "connected":
                    continue
        except OSError:
            continue
        mode = None
        try:
            with open(os.path.join(base, "modes")) as f:
                mode = f.readline().strip() or None
        except OSError:
            pass
        out.append({"connector": connector,
                    "name": _edid_name(os.path.join(base, "edid")) or connector,
                    "mode": mode})
    return out


def lan_ip():
    for target in ("8.8.8.8", "192.168.1.1", "10.0.0.1"):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect((target, 80))
            ip = s.getsockname()[0]
            s.close()
            if not ip.startswith("127."):
                return ip
        except Exception:
            continue
    return "127.0.0.1"


def phone_url():
    return f"http://{lan_ip()}:{PORT}/?t={TOKEN}"


def open_pair_page():
    """Open the pairing page in the laptop's browser (for the TV)."""
    env = dict(os.environ)
    runtime = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    env.setdefault("XDG_RUNTIME_DIR", runtime)
    if "WAYLAND_DISPLAY" not in env:
        try:
            for name in sorted(os.listdir(runtime)):
                if name.startswith("wayland-") \
                        and not name.endswith(".lock"):
                    env["WAYLAND_DISPLAY"] = name
                    break
        except OSError:
            pass
    env.setdefault("DISPLAY", ":0")
    bus = os.path.join(runtime, "bus")
    if "DBUS_SESSION_BUS_ADDRESS" not in env and os.path.exists(bus):
        env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus}"
    try:
        result = subprocess.run(
            ["xdg-open", f"http://127.0.0.1:{PORT}/pair?t={TOKEN}"],
            env=env, timeout=15, capture_output=True, text=True)
        if result.returncode != 0:
            print(f"Could not open QR pairing page: xdg-open exited "
                  f"{result.returncode} {result.stderr.strip()}",
                  flush=True)
            return False
        print("Opened QR pairing page in the browser.", flush=True)
        return True
    except Exception as exc:
        print(f"Could not open QR pairing page: {exc}", flush=True)
        return False


def watch_displays():
    prev = None
    popup_at = None  # debounced: displays can flap while negotiating
    while True:
        ensure_backend()
        cur = external_displays()
        STATE["displays"] = cur
        names = {d["connector"] for d in cur}
        now = time.time()
        if prev is None:
            # TV already plugged in when CouchKey starts (e.g. after a
            # reboot): still offer the QR, once the desktop settles.
            if names and PAIR_POPUP and POPUP_ON_START:
                popup_at = now + STARTUP_POPUP_DELAY
        elif names - prev:
            for d in cur:
                if d["connector"] in names - prev:
                    print(f"External display connected: {d['name']} "
                          f"({d['connector']}"
                          f"{', ' + d['mode'] if d['mode'] else ''})",
                          flush=True)
            if PAIR_POPUP:
                popup_at = now + 3
        if not names:
            popup_at = None
        if popup_at is not None and now >= popup_at:
            popup_at = None
            # Don't interrupt if a phone is already driving.
            if PAIR_POPUP and now - STATE["last_phone"] > 120:
                open_pair_page()
        prev = names
        time.sleep(2)


def pair_page():
    url = phone_url()
    displays = STATE["displays"] or external_displays()
    tv = displays[0]["name"] if displays else socket.gethostname()
    alt = f"http://{socket.gethostname()}.local:{PORT}/?t={TOKEN}"
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>CouchKey pairing</title>
<style>
body{{margin:0;min-height:100vh;background:#111318;color:#f2f3f5;
 font-family:system-ui,sans-serif;display:flex;flex-direction:column;
 align-items:center;justify-content:center;gap:18px;text-align:center;
 padding:24px}}
h1{{font-size:34px;margin:0}} p{{color:#9aa1ad;font-size:19px;margin:0}}
#qr svg{{width:min(62vh,80vw);height:auto;border-radius:18px}}
code{{font-size:19px;color:#6ea8fe;word-break:break-all}}
#done{{display:none;font-size:30px;color:#7bd88f}}
</style></head><body>
<div id="qr">{qr_svg(url)}</div>
<h1>🛋️ Scan to use your phone as the keyboard</h1>
<p>for {html.escape(tv)} · same Wi-Fi as this laptop</p>
<code>{html.escape(url)}</code>
<p>or open <code>{html.escape(alt)}</code></p>
<div id="done">✓ Phone connected — you can close this tab</div>
<script>
const t = new URLSearchParams(location.search).get('t') || '';
const opened = Date.now() / 1000;
setInterval(async () => {{
  try {{
    const s = await (await fetch('/pair-state?t=' +
      encodeURIComponent(t))).json();
    if (s.last_phone && s.last_phone > opened - 1) {{
      document.getElementById('qr').style.display = 'none';
      document.getElementById('done').style.display = 'block';
    }}
  }} catch (e) {{}}
}}, 2000);
</script></body></html>"""

# ------------------------------------------------------------------- web UI

PAGE = r"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover, user-scalable=no">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="theme-color" content="#111318">
<title>CouchKey</title>
<style>
:root{--bg:#111318;--card:#1c1f26;--line:#2c303a;--text:#f2f3f5;--muted:#9aa1ad;--accent:#6ea8fe}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
body{margin:0;background:var(--bg);color:var(--text);font-family:-apple-system,system-ui,sans-serif;
 padding:calc(env(safe-area-inset-top) + 10px) 12px calc(env(safe-area-inset-bottom) + 12px)}
header{display:flex;align-items:center;gap:8px;margin-bottom:10px}
h1{font-size:19px;margin:0;flex:1}
#status{font-size:13px;color:var(--muted)}
#status.ok{color:#7bd88f}#status.bad{color:#ff8a80}
textarea{width:100%;min-height:64px;resize:none;border:1px solid var(--line);border-radius:14px;
 background:var(--card);color:var(--text);font-size:18px;padding:12px;outline:none}
textarea:focus{border-color:var(--accent)}
.row{display:flex;gap:8px;margin-top:8px;flex-wrap:wrap}
button{flex:1;min-width:52px;padding:13px 6px;border:1px solid var(--line);border-radius:12px;
 background:var(--card);color:var(--text);font-size:15px;touch-action:manipulation}
button:active{background:#2a2f3a}
button.primary{background:var(--accent);color:#0b1220;border-color:var(--accent);font-weight:600}
button.on{border-color:var(--accent);color:var(--accent)}
.label{font-size:12px;color:var(--muted);margin:14px 2px 0;text-transform:uppercase;letter-spacing:.06em}
#pad{margin-top:8px;height:34vh;min-height:190px;border:1px solid var(--line);border-radius:16px;
 background:radial-gradient(circle at 50% 45%,#22262f,#171a20);display:flex;align-items:center;
 justify-content:center;color:var(--muted);font-size:14px;text-align:center;touch-action:none;user-select:none;-webkit-user-select:none}
.arrows{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;max-width:240px;margin:8px auto 0}
.arrows button{padding:15px 0;font-size:18px}
.blank{visibility:hidden}
</style></head><body>
<header><h1>🛋️ CouchKey</h1><span id="status">connecting…</span></header>

<textarea id="box" placeholder="Tap here and type — it goes to the TV" autocomplete="off"
 autocorrect="off" autocapitalize="none" spellcheck="false" enterkeyhint="send"></textarea>
<div class="row">
  <button id="mode" class="on">Live typing: on</button>
  <button id="clear">Clear</button>
  <button id="send" class="primary">Send ⏎</button>
</div>

<div class="label">Trackpad — drag to move, tap to click, two fingers to scroll / right-click</div>
<div id="pad">trackpad</div>
<div class="row">
  <button data-click="1">Left click</button>
  <button data-click="3">Right click</button>
  <button data-scroll="-3">Scroll ↑</button>
  <button data-scroll="3">Scroll ↓</button>
</div>

<div class="label">Keys</div>
<div class="row">
  <button data-key="esc">Esc</button><button data-key="tab">Tab</button>
  <button data-key="alt_tab">Alt+Tab</button><button data-key="super">Super</button>
  <button data-key="backspace">⌫</button><button data-key="delete">Del</button>
</div>
<div class="row">
  <button data-key="ctrl_a">Ctrl+A</button><button data-key="ctrl_c">Ctrl+C</button>
  <button data-key="ctrl_v">Ctrl+V</button><button data-key="ctrl_z">Ctrl+Z</button>
  <button data-key="ctrl_l">Ctrl+L</button>
</div>
<div class="arrows">
  <span class="blank"></span><button data-key="up">↑</button><span class="blank"></span>
  <button data-key="left">←</button><button data-key="down">↓</button><button data-key="right">→</button>
</div>
<div class="row">
  <button data-key="home">Home</button><button data-key="end">End</button>
  <button data-key="pgup">PgUp</button><button data-key="pgdn">PgDn</button>
  <button data-key="enter" class="primary">Enter ⏎</button>
</div>

<div class="label">TV / media</div>
<div class="row">
  <button data-key="space">⏯ Space</button><button data-key="fullscreen">⛶ Fullscreen</button>
  <button data-key="playpause">▶/⏸</button>
</div>
<div class="row">
  <button data-key="voldown">Vol −</button><button data-key="mute">Mute</button>
  <button data-key="volup">Vol +</button>
  <button data-key="browser_back">← Back</button><button data-key="browser_fwd">Fwd →</button>
</div>

<script>
const token = new URLSearchParams(location.search).get('t') || '';
const statusEl = document.getElementById('status');
let queue = Promise.resolve();
function send(action){
  queue = queue.then(() => fetch('/api?t=' + encodeURIComponent(token), {
    method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify(action)
  }).then(r => { if(!r.ok) throw 0; setStatus(true); })
    .catch(() => setStatus(false)));
  return queue;
}
let tvName = '';
function setStatus(ok){
  statusEl.textContent = ok ? '● connected' + (tvName ? ' · ' + tvName : '')
                            : '● not reaching laptop';
  statusEl.className = ok ? 'ok' : 'bad';
}
fetch('/status?t=' + encodeURIComponent(token)).then(r => r.json()).then(s => {
  if (s.displays && s.displays.length) tvName = s.displays[0].name;
  setStatus(!!s.backend);
  if(!s.backend) statusEl.textContent = '● laptop needs xdotool/ydotool';
}).catch(() => setStatus(false));
if ('wakeLock' in navigator) navigator.wakeLock.request('screen').catch(()=>{});

// --- typing: diff-based so autocorrect, swipe typing and paste all work ---
const box = document.getElementById('box');
let live = true, last = '';
document.getElementById('mode').onclick = e => {
  live = !live; last = box.value;
  e.target.textContent = 'Live typing: ' + (live ? 'on' : 'off');
  e.target.classList.toggle('on', live);
  box.placeholder = live ? 'Tap here and type — it goes to the TV'
                         : 'Type here, then tap Send';
};
box.addEventListener('input', () => {
  if (!live) return;
  const cur = box.value;
  let i = 0;
  while (i < last.length && i < cur.length && last[i] === cur[i]) i++;
  const removed = last.length - i, added = cur.slice(i);
  last = cur;
  if (removed) send({type:'backspaces', count:removed});
  if (added) send({type:'text', text:added});
});
box.addEventListener('keydown', e => {
  if (e.key === 'Enter'){
    e.preventDefault();
    if (!live && box.value) send({type:'text', text:box.value});
    send({type:'key', key:'enter'});
    box.value = ''; last = '';
  }
});
document.getElementById('send').onclick = () => {
  if (!live && box.value) send({type:'text', text:box.value});
  send({type:'key', key:'enter'});
  box.value = ''; last = ''; box.focus();
};
document.getElementById('clear').onclick = () => { box.value=''; last=''; box.focus(); };

// --- buttons ---
document.querySelectorAll('[data-key]').forEach(b =>
  b.onclick = () => send({type:'key', key:b.dataset.key}));
document.querySelectorAll('[data-click]').forEach(b =>
  b.onclick = () => send({type:'click', button:+b.dataset.click}));
document.querySelectorAll('[data-scroll]').forEach(b =>
  b.onclick = () => send({type:'scroll', amount:+b.dataset.scroll}));

// --- trackpad ---
const pad = document.getElementById('pad');
const pointers = new Map();
let moved = 0, startT = 0, accX = 0, accY = 0, scrollAcc = 0, flushTimer = null;
function flush(){
  flushTimer = null;
  if (accX || accY){ send({type:'move', dx:Math.round(accX), dy:Math.round(accY)}); accX = accY = 0; }
  if (Math.abs(scrollAcc) >= 24){ send({type:'scroll', amount:Math.trunc(scrollAcc/24)}); scrollAcc = 0; }
}
function schedule(){ if (!flushTimer) flushTimer = setTimeout(flush, 40); }
pad.addEventListener('pointerdown', e => {
  pad.setPointerCapture(e.pointerId);
  pointers.set(e.pointerId, {x:e.clientX, y:e.clientY});
  if (pointers.size === 1){ moved = 0; startT = Date.now(); }
});
pad.addEventListener('pointermove', e => {
  const p = pointers.get(e.pointerId); if (!p) return;
  const dx = e.clientX - p.x, dy = e.clientY - p.y;
  p.x = e.clientX; p.y = e.clientY;
  moved += Math.abs(dx) + Math.abs(dy);
  if (pointers.size === 2){ scrollAcc += dy; schedule(); }
  else { const s = 1.9; accX += dx*s; accY += dy*s; schedule(); }
});
function endPointer(e){
  const wasTwo = pointers.size === 2;
  pointers.delete(e.pointerId);
  if (pointers.size) return;
  flush();
  if (moved < 8 && Date.now() - startT < 350)
    send({type:'click', button: wasTwo ? 3 : 1});
}
pad.addEventListener('pointerup', endPointer);
pad.addEventListener('pointercancel', endPointer);
</script></body></html>
"""

# -------------------------------------------------------------------- server

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def authed(self, qs):
        return secrets.compare_digest(qs.get("t", [""])[0], TOKEN)

    def note_phone(self):
        if self.client_address[0] not in ("127.0.0.1", "::1"):
            STATE["last_phone"] = time.time()

    def reply(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        if u.path == "/":
            if not self.authed(qs):
                return self.reply(403, "Open the full URL printed on the laptop "
                                       "(it contains your pairing token).", "text/plain")
            self.note_phone()
            if REQUIRE_DISPLAY and not STATE["displays"]:
                return self.reply(200, "CouchKey is waiting for a TV/external "
                                       "display to be plugged in.", "text/plain")
            return self.reply(200, PAGE, "text/html; charset=utf-8")
        if u.path == "/status":
            if not self.authed(qs):
                return self.reply(403, "{}")
            ensure_backend()
            self.note_phone()
            return self.reply(200, json.dumps(
                {"backend": BACKEND, "session": SESSION,
                 "hostname": socket.gethostname(),
                 "displays": STATE["displays"]}))
        if u.path == "/pair":
            if not self.authed(qs):
                return self.reply(403, "{}", "application/json")
            return self.reply(200, pair_page(), "text/html; charset=utf-8")
        if u.path == "/pair-state":
            if not self.authed(qs):
                return self.reply(403, "{}")
            return self.reply(200, json.dumps(
                {"last_phone": STATE["last_phone"],
                 "displays": STATE["displays"]}))
        return self.reply(404, "{}")

    def do_POST(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        if u.path != "/api" or not self.authed(qs):
            return self.reply(403, "{}")
        self.note_phone()
        if REQUIRE_DISPLAY and not STATE["displays"]:
            return self.reply(503, json.dumps({"ok": False,
                                               "error": "no external display"}))
        try:
            length = min(int(self.headers.get("Content-Length", 0)), 65536)
            action = json.loads(self.rfile.read(length) or b"{}")
            ok = handle_action(action)
        except Exception:
            ok = False
        return self.reply(200 if ok else 502, json.dumps({"ok": ok}))

def main():
    sys.stdout.reconfigure(line_buffering=True)
    if "--version" in sys.argv:
        print(f"CouchKey {__version__}")
        return
    if "--pair" in sys.argv:
        # Show the pairing QR here and in the browser; the server itself
        # is expected to already be running (e.g. as the user service).
        print(f"\nScan with your phone camera:\n\n{qr_terminal(phone_url())}\n")
        print(f"   {phone_url()}\n")
        open_pair_page()
        return
    url = phone_url()
    print("\n🛋️  CouchKey is running.")
    print(f"   Session: {SESSION}   Input backend: {BACKEND or 'NONE FOUND'}")
    if not BACKEND:
        print("\n   ⚠️  Install the input tool for your session first:")
        print("      X11:     sudo apt install xdotool      (dnf/pacman: xdotool)")
        print("      Wayland: sudo apt install ydotool && sudo systemctl enable --now ydotool")
        print("               (your user may also need to be in the 'input' group)")
    STATE["displays"] = external_displays()
    for d in STATE["displays"]:
        print(f"   External display: {d['name']} ({d['connector']}"
              f"{', ' + d['mode'] if d['mode'] else ''})")
    print(f"\n   On your phone (same Wi-Fi), open:\n\n      {url}\n")
    print("   Or plug in a TV/external display and scan the QR code that")
    print("   pops up. Tip: Share → Add to Home Screen for an app-like icon.")
    print("   Keep this terminal open. Ctrl+C to stop.\n")
    threading.Thread(target=watch_displays, daemon=True).start()
    try:
        ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    except OSError as e:
        print(f"Could not start on port {PORT}: {e}", file=sys.stderr)
        print("Try another port:  COUCHKEY_PORT=9000 python3 couchkey.py",
              file=sys.stderr)
        sys.exit(1)

if __name__ == "__main__":
    main()
