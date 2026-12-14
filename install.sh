#!/bin/bash
# CouchKey installer — installs into your user account, no sudo needed.
#
#   bash install.sh              install (or update) and start CouchKey
#   bash install.sh --uninstall  stop it and remove the service + program
#                             (keeps your token in ~/.config/couchkey)
#   bash install.sh --uninstall --purge
#                             also delete the config/token
set -euo pipefail

SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
INSTALL_DIR="${COUCHKEY_INSTALL_DIR:-$HOME/.local/share/couchkey}"
CONFIG_DIR="$HOME/.config/couchkey"
UNIT_DIR="$HOME/.config/systemd/user"
PORT="${COUCHKEY_PORT:-8765}"

if [ "${1:-}" = "--uninstall" ]; then
    systemctl --user disable --now couchkey.service 2>/dev/null || true
    rm -f "$UNIT_DIR/couchkey.service"
    systemctl --user daemon-reload 2>/dev/null || true
    rm -rf "$INSTALL_DIR"
    if [ "${2:-}" = "--purge" ]; then
        rm -rf "$CONFIG_DIR"
        echo "CouchKey uninstalled, config deleted."
    else
        echo "CouchKey uninstalled. Your token is kept in $CONFIG_DIR"
        echo "(delete it with: bash $0 --uninstall --purge)"
    fi
    exit 0
fi

command -v python3 >/dev/null || { echo "python3 is required" >&2; exit 1; }
[ -f "$SRC_DIR/couchkey.py" ] || { echo "couchkey.py not found next to install.sh" >&2; exit 1; }

mkdir -p "$INSTALL_DIR" "$CONFIG_DIR" "$UNIT_DIR"
chmod 700 "$CONFIG_DIR"
cp "$SRC_DIR/couchkey.py" "$INSTALL_DIR/couchkey.py"
chmod +x "$INSTALL_DIR/couchkey.py"

# Fixed token so the phone home-screen shortcut keeps working.
# Generated once, kept across updates, never printed by this script
# except inside the pairing QR/URL at the end.
if [ ! -f "$CONFIG_DIR/env" ]; then
    printf 'COUCHKEY_TOKEN=%s\nCOUCHKEY_PORT=%s\n' \
        "$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')" \
        "$PORT" > "$CONFIG_DIR/env"
    chmod 600 "$CONFIG_DIR/env"
    echo "Generated a pairing token in $CONFIG_DIR/env"
else
    echo "Keeping your existing pairing token."
    PORT="$(grep -E '^COUCHKEY_PORT=' "$CONFIG_DIR/env" | cut -d= -f2 || echo "$PORT")"
fi

cat > "$UNIT_DIR/couchkey.service" <<UNIT
[Unit]
Description=CouchKey phone keyboard/trackpad
After=graphical-session.target

[Service]
EnvironmentFile=%h/.config/couchkey/env
ExecStart=/usr/bin/env python3 $INSTALL_DIR/couchkey.py
Restart=on-failure
RestartSec=2

[Install]
WantedBy=default.target
UNIT

# Input injection: /dev/uinput is the zero-dependency path.
if [ -w /dev/uinput ]; then
    echo "✓ /dev/uinput is writable — no extra input tool needed."
else
    echo "⚠ /dev/uinput is not writable by ${USER:-$(id -un)}."
    echo "  CouchKey will fall back to xdotool (X11) / ydotool (Wayland) if installed."
    echo "  To enable the built-in backend, either:"
    echo "    sudo usermod -aG input ${USER:-$(id -un)}   # then log out and back in"
    echo "  or install a udev rule granting your user access to /dev/uinput."
fi

# Firewall hint (never runs sudo for you).
python3 - "$PORT" <<'PYEOF' || true
import shutil, subprocess, sys
port = int(sys.argv[1])
def run(cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=5)
    except Exception:
        return None
if shutil.which("firewall-cmd"):
    r = run(["systemctl", "is-active", "firewalld"])
    if r and r.stdout.strip() == "active":
        r = run(["firewall-cmd", "--list-ports"])
        opened = False
        for tok in (r.stdout.split() if r else []):
            rng = tok.split("/")[0]
            if "-" in rng:
                lo, hi = rng.split("-", 1)
                opened |= lo.isdigit() and hi.isdigit() and int(lo) <= port <= int(hi)
            elif rng.isdigit():
                opened |= int(rng) == port
        print("✓ firewalld already allows port %d." % port if opened else
              "⚠ firewalld may block port %d. If your phone can't connect, run:\n"
              "    sudo firewall-cmd --permanent --add-port=%d/tcp && sudo firewall-cmd --reload"
              % (port, port))
elif shutil.which("ufw"):
    r = run(["ufw", "status"])
    if r and "Status: active" in r.stdout and f"{port}/tcp" not in r.stdout:
        print("⚠ ufw is active. If your phone can't connect, run:\n"
              f"    sudo ufw allow {port}/tcp")
PYEOF

if systemctl --user daemon-reload 2>/dev/null; then
    systemctl --user enable couchkey.service >/dev/null 2>&1 || true
    systemctl --user restart couchkey.service
    sleep 1
    if systemctl --user is-active --quiet couchkey.service; then
        echo "✓ CouchKey service is running and will start at login."
    else
        echo "⚠ Service did not start. Check: journalctl --user -u couchkey -n 20" >&2
    fi
else
    echo "⚠ No systemd user session found. Run CouchKey manually with:"
    echo "    python3 $INSTALL_DIR/couchkey.py"
fi

echo
echo "Pair your phone — scan this QR code (same Wi-Fi), or plug in a TV"
echo "and CouchKey will pop the QR up on screen by itself:"
python3 "$INSTALL_DIR/couchkey.py" --pair || true
