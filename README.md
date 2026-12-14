# 🛋️ CouchKey — your phone is the keyboard for your TV laptop

Plug your Linux laptop into the TV, and a QR code pops up on screen.
Scan it with your phone, and your phone becomes the keyboard + trackpad —
live typing (swipe typing and paste included), trackpad gestures, media
keys, the lot. Nothing to install on the phone, no account, no cloud:
the laptop serves a small web page over your own Wi-Fi.

CouchKey is **one Python file with zero dependencies**. Input injection
uses a built-in virtual keyboard/mouse through `/dev/uinput`, so it works
on both Wayland and X11 without xdotool/ydotool or portal permission
prompts on most systems.

## Quick start

```bash
git clone https://github.com/salamaaya/couchkey.git
cd couchkey
bash install.sh
```

The installer (no sudo) copies CouchKey into `~/.local/share/couchkey`,
generates a fixed pairing token in `~/.config/couchkey/env`, installs a
systemd user service so it starts at login, checks `/dev/uinput` access
and your firewall, then prints a pairing QR code in the terminal.

Scan it with your phone (same Wi-Fi), then **Share → Add to Home Screen**
so it launches like an app. The token is fixed, so the shortcut keeps
working — and if your laptop's IP address changes, just plug in the TV
and scan the fresh QR.

Prefer not to install? `python3 couchkey.py` runs it directly and prints
a URL (with a fresh token each run).

## How pairing works

CouchKey watches `/sys/class/drm` for an external display — HDMI,
DisplayPort, and USB-C alt-mode all count; the built-in panel doesn't.
When you plug one in, a pairing page with a QR code pops up in the
laptop's browser. The QR encodes the laptop's current LAN address plus
the pairing token, and it hides itself once a phone connects, so the
token doesn't stay on screen. If the TV is already plugged in when
CouchKey starts — say you rebooted with it attached — the QR pops up a
few seconds after login instead. It won't pop up while a phone was
recently driving, so it shouldn't interrupt a movie.

- Show the QR on demand: `python3 couchkey.py --pair`
  (also prints it in the terminal)
- Disable the popup: `COUCHKEY_PAIR_POPUP=0`
  (or just the at-startup one: `COUCHKEY_PAIR_POPUP_ON_START=0`)
- Only accept input while a TV/external display is attached — so the
  keyboard isn't exposed on other networks:
  `COUCHKEY_REQUIRE_DISPLAY=1`
- The pairing page also shows a `hostname.local` address as a fallback
  (works in Safari; Android support varies).

## What you get

- **Live typing** — keystrokes go straight to whatever is focused on the
  TV, diff-based so autocorrect, swipe typing, and paste all work.
  Toggle it off to compose a whole message first and send with Enter.
- **Trackpad** — drag to move, tap to click, two-finger tap for
  right-click, two-finger drag to scroll.
- **Keys** — Esc, Tab, Alt+Tab, Super, arrows, Home/End/PgUp/PgDn,
  Ctrl+A/C/V/Z/L (Ctrl+L is handy for browser address bars).
- **TV/media** — Space (play/pause in most players), F for fullscreen,
  play/pause, volume, mute, browser back/forward.
- The phone page shows the connected TV's name (read from its EDID) in
  the status pill.

## Requirements

- Linux with Python 3.8+ on the laptop; any modern phone browser.
- `/dev/uinput` writable by your user (true by default on Fedora; the
  installer checks and tells you the fix if not). Fallbacks: `xdotool`
  on X11, `ydotool` + daemon on Wayland.
- Phone and laptop on the same Wi-Fi. Port 8765 by default
  (`COUCHKEY_PORT` to change); the installer warns if your firewall
  looks like it will block it.

## Configuration

Settings live in `~/.config/couchkey/env` (mode 600) or the environment:

| Variable | Default | Meaning |
|---|---|---|
| `COUCHKEY_TOKEN` | generated | Pairing token in the URL |
| `COUCHKEY_PORT` | `8765` | Port to listen on |
| `COUCHKEY_PAIR_POPUP` | `1` | Pop the QR page when a display is plugged in |
| `COUCHKEY_PAIR_POPUP_ON_START` | `1` | Also pop it at startup if a display is already attached |
| `COUCHKEY_STARTUP_POPUP_DELAY` | `8` | Seconds to wait before the startup popup |
| `COUCHKEY_REQUIRE_DISPLAY` | `0` | Only accept input while an external display is attached |

## Security notes

- The token in the URL is the only thing stopping anyone on your Wi-Fi
  from typing on your laptop. Treat pairing links/QR codes like a
  password; the installer generates a long random token.
- CouchKey listens on your local network only in practice — **never
  port-forward it to the internet**.
- `COUCHKEY_REQUIRE_DISPLAY=1` is a good idea on a laptop that travels.
- Uninstall any time: `bash install.sh --uninstall` (add `--purge` to also
  delete the token).

## Troubleshooting

- **Page loads but nothing types:** the status pill says if no input
  backend was found. Check `/dev/uinput` access (see installer output)
  or install xdotool/ydotool for your session.
- **Phone can't reach the page:** same Wi-Fi (not a guest network), and
  allow the port through your firewall, e.g. `sudo ufw allow 8765/tcp`
  or `sudo firewall-cmd --permanent --add-port=8765/tcp`.
- **Wrong characters for some symbols:** the laptop's keyboard layout
  decides what gets typed (the built-in backend assumes US layout).
- **QR didn't pop up:** check `journalctl --user -u couchkey` — it logs
  display connections and whether opening the pairing page worked. You
  can always run `python3 couchkey.py --pair`.

## Development

```bash
python3 -m unittest discover -s tests
```

The QR encoder is built in (byte mode, EC level M, versions 1–10) and
its matrices were verified against the `python-qrcode` library.

## License

MIT — see [LICENSE](LICENSE).
