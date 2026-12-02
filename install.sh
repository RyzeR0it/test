#!/usr/bin/env bash
# MiniDeck installer for Ubuntu, made for a mini PC with no screen. Run over SSH from the
# extracted folder: sudo bash install.sh
# Sets up a private network you run yourself (Headscale + your own relay + DuckDNS),
# a virtual monitor with RustDesk for the screen, and the MiniDeck control panel.
# Safe to re-run: existing settings, passwords and devices are kept.
set -euo pipefail

HEADSCALE_VERSION="${HEADSCALE_VERSION:-0.29.7}"   # versions this installer was tested against
LEGO_VERSION="${LEGO_VERSION:-4.35.2}"
NET_PORT=8443        # Xfinity users report inbound 80 and 443 being filtered, so avoid them
APPS_PORT=8444       # app addresses, private network only
STUN_PORT=3478
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR=/opt/minideck
CONF_DIR=/etc/minideck
CONF="$CONF_DIR/config.json"
NET_ENV="$CONF_DIR/network.env"
LEGO_DIR="$CONF_DIR/lego"
HS_CONF=/etc/headscale/config.yaml
HS_TLS=/etc/headscale/tls
HS_POLICY=/etc/headscale/policy.hujson
GDM_CONF=/etc/gdm3/custom.conf
PORT=8765
BASE_DOMAIN=home.arpa

step() { printf '\n== %s\n' "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
die()  { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

# --update: run by MiniDeck's Update button. Asks nothing; anything that needs an answer must already
# have been set up by an earlier interactive install.
UPDATE_MODE=0
[[ "${1:-}" == --update ]] && UPDATE_MODE=1

[[ $EUID -eq 0 ]] || die "Run with sudo: sudo bash install.sh"
TARGET_USER="${SUDO_USER:-${MINIDECK_USER:-}}"
[[ -n "$TARGET_USER" && "$TARGET_USER" != root ]] || die "Run with sudo from your normal user account, not as root directly."
grep -qi '^ID=ubuntu' /etc/os-release || warn "This was written for Ubuntu. Continuing anyway."

TARGET_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
HS_USER="$(echo "$TARGET_USER" | tr '[:upper:]' '[:lower:]')"
NODE_NAME="$(hostname | tr '[:upper:]' '[:lower:]' | tr -c 'a-z0-9-\n' '-')"
case "$(uname -m)" in
    x86_64) ARCH=amd64 ;;
    aarch64) ARCH=arm64 ;;
    *) die "Unsupported CPU: $(uname -m)" ;;
esac

ask_password() {
    local prompt="$1" a b
    while true; do
        read -rsp "$prompt: " a; echo
        read -rsp "Repeat it: " b; echo
        if [[ "$a" != "$b" ]]; then echo "They did not match. Try again."
        elif (( ${#a} < 8 )); then echo "Use at least 8 characters."
        else REPLY="$a"; return; fi
    done
}

step "Installing base packages"
apt-get update -qq
apt-get install -y -qq curl python3 openssl iproute2 git openssh-client >/dev/null
install -d -m 700 -o "$TARGET_USER" -g "$TARGET_USER" "$CONF_DIR"

# ---------- DuckDNS ----------
step "DuckDNS (free address for your home connection)"
if [[ -f "$NET_ENV" ]]; then
    # shellcheck source=/dev/null
    source "$NET_ENV"
    echo "Using saved name: $DUCKDNS_NAME.duckdns.org"
else
    [[ $UPDATE_MODE == 0 ]] || die "No DuckDNS details saved. Run the installer interactively once first."
    echo "On any device, sign in at https://www.duckdns.org (use an account with two-factor login),"
    echo "add a subdomain, and copy the token shown at the top of the page."
    while true; do
        read -rp "Subdomain (the part before .duckdns.org): " DUCKDNS_NAME
        DUCKDNS_NAME="${DUCKDNS_NAME%.duckdns.org}"
        read -rsp "Token (typing is hidden): " DUCKDNS_TOKEN; echo
        RESULT="$(curl -fsS "https://www.duckdns.org/update?domains=${DUCKDNS_NAME}&token=${DUCKDNS_TOKEN}&ip=" || true)"
        [[ "$RESULT" == OK ]] && break
        echo "DuckDNS rejected that subdomain and token (it answered: ${RESULT:-no response}). Try again."
    done
    umask 077
    printf 'DUCKDNS_NAME=%q\nDUCKDNS_TOKEN=%q\n' "$DUCKDNS_NAME" "$DUCKDNS_TOKEN" > "$NET_ENV"
    umask 022
    chown root:root "$NET_ENV"
fi
FQDN="$DUCKDNS_NAME.duckdns.org"
SERVER_URL="https://$FQDN:$NET_PORT"

cat > /usr/local/sbin/minideck-duckdns <<'EOF'
#!/bin/sh
# Keeps the DuckDNS name pointing at this home connection's current public IP.
. /etc/minideck/network.env
curl -fsS --max-time 20 "https://www.duckdns.org/update?domains=${DUCKDNS_NAME}&token=${DUCKDNS_TOKEN}&ip=" | grep -qx OK
EOF
chmod 700 /usr/local/sbin/minideck-duckdns
cat > /etc/systemd/system/minideck-duckdns.service <<'EOF'
[Unit]
Description=Update DuckDNS address
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/minideck-duckdns
EOF
cat > /etc/systemd/system/minideck-duckdns.timer <<'EOF'
[Unit]
Description=Update DuckDNS address every 5 minutes

[Timer]
OnBootSec=1min
OnUnitActiveSec=5min

[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload
systemctl enable --now minideck-duckdns.timer >/dev/null 2>&1
systemctl start minideck-duckdns.service || warn "DuckDNS update failed. Check: journalctl -u minideck-duckdns"

# ---------- Headscale ----------
step "Headscale $HEADSCALE_VERSION (your network's control server)"
INSTALLED_HS="$(dpkg-query -W -f='${Version}' headscale 2>/dev/null || true)"
if [[ "$INSTALLED_HS" != "$HEADSCALE_VERSION" ]]; then
    TMP_DEB="$(mktemp --suffix=.deb)"
    curl -fL --progress-bar -o "$TMP_DEB" \
        "https://github.com/juanfont/headscale/releases/download/v${HEADSCALE_VERSION}/headscale_${HEADSCALE_VERSION}_linux_${ARCH}.deb"
    chmod 644 "$TMP_DEB"
    apt-get install -y -qq "$TMP_DEB" >/dev/null
    rm -f "$TMP_DEB"
fi

# ---------- HTTPS certificate ----------
step "HTTPS certificate (Let's Encrypt, proven through DuckDNS, so no open ports are needed for it)"
if [[ "$(/usr/local/bin/lego --version 2>/dev/null | awk '{print $3}')" != "v$LEGO_VERSION"* ]]; then
    TMP_DIR="$(mktemp -d)"
    curl -fL --progress-bar -o "$TMP_DIR/lego.tar.gz" \
        "https://github.com/go-acme/lego/releases/download/v${LEGO_VERSION}/lego_v${LEGO_VERSION}_linux_${ARCH}.tar.gz"
    tar -xzf "$TMP_DIR/lego.tar.gz" -C "$TMP_DIR" lego
    install -m 755 "$TMP_DIR/lego" /usr/local/bin/lego
    rm -rf "$TMP_DIR"
fi

cat > /usr/local/sbin/minideck-cert-installed <<EOF
#!/bin/sh
# Runs after lego gets or renews the certificate: hand it to Headscale and restart it.
set -e
install -d -m 750 -o headscale -g headscale $HS_TLS
install -m 640 -o headscale -g headscale $LEGO_DIR/certificates/$FQDN.crt $HS_TLS/cert.pem
install -m 640 -o headscale -g headscale $LEGO_DIR/certificates/$FQDN.key $HS_TLS/key.pem
if systemctl is-active --quiet headscale; then systemctl restart headscale; fi
EOF
chmod 700 /usr/local/sbin/minideck-cert-installed

LEGO_ARGS=(--accept-tos --dns duckdns -d "$FQDN" --path "$LEGO_DIR")
install -d -m 700 "$LEGO_DIR"
if [[ ! -s "$LEGO_DIR/certificates/$FQDN.crt" ]]; then
    echo "Requesting the certificate. This takes about a minute."
    DUCKDNS_TOKEN="$DUCKDNS_TOKEN" lego "${LEGO_ARGS[@]}" run --run-hook /usr/local/sbin/minideck-cert-installed \
        || die "Let's Encrypt did not issue the certificate. Check that the DuckDNS token is right, then run this installer again."
else
    /usr/local/sbin/minideck-cert-installed
fi

cat > /etc/systemd/system/minideck-cert-renew.service <<EOF
[Unit]
Description=Renew the HTTPS certificate for $FQDN
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
EnvironmentFile=$NET_ENV
ExecStart=/usr/local/bin/lego ${LEGO_ARGS[*]} renew --dynamic --renew-hook /usr/local/sbin/minideck-cert-installed
TimeoutStartSec=30min
EOF
cat > /etc/systemd/system/minideck-cert-renew.timer <<'EOF'
[Unit]
Description=Check the HTTPS certificate daily and renew it when due

[Timer]
OnCalendar=daily
RandomizedDelaySec=1h
Persistent=true

[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload
systemctl enable --now minideck-cert-renew.timer >/dev/null 2>&1

# ---------- Headscale config ----------
if [[ ! -f "$HS_POLICY" ]]; then
    printf '// Written by MiniDeck. Temporary until the installer writes the real rules.\n{}\n' > "$HS_POLICY"
    chown root:headscale "$HS_POLICY"
    chmod 640 "$HS_POLICY"
fi
if [[ -f "$HS_CONF" ]] && ! grep -q '^# Written by MiniDeck' "$HS_CONF"; then
    cp "$HS_CONF" "$HS_CONF.minideck-backup"
fi
cat > "$HS_CONF" <<EOF
# Written by MiniDeck. Re-running the installer overwrites this file.
server_url: $SERVER_URL
listen_addr: 0.0.0.0:$NET_PORT
metrics_listen_addr: 127.0.0.1:9090
grpc_listen_addr: 127.0.0.1:50443
noise:
  private_key_path: /var/lib/headscale/noise_private.key
prefixes:
  v4: 100.64.0.0/10
  v6: fd7a:115c:a1e0::/48
  allocation: sequential
derp:
  # Your own relay, built into Headscale. Tailscale's public relays are not used.
  server:
    enabled: true
    region_id: 999
    region_code: home
    region_name: Home
    verify_clients: true
    stun_listen_addr: 0.0.0.0:$STUN_PORT
    private_key_path: /var/lib/headscale/derp_server_private.key
    automatically_add_embedded_derp_region: true
  urls: []
  paths: []
  auto_update_enabled: false
disable_check_updates: false
database:
  type: sqlite
  sqlite:
    path: /var/lib/headscale/db.sqlite
    write_ahead_log: true
tls_cert_path: $HS_TLS/cert.pem
tls_key_path: $HS_TLS/key.pem
policy:
  # Who may reach what on your network. MiniDeck writes it near the end of the installer.
  mode: file
  path: $HS_POLICY
dns:
  magic_dns: true
  base_domain: $BASE_DOMAIN
  override_local_dns: false
  nameservers:
    global: []
unix_socket: /var/run/headscale/headscale.sock
unix_socket_permission: "0770"
log:
  level: info
EOF
systemctl enable headscale >/dev/null 2>&1
systemctl restart headscale
for _ in $(seq 1 30); do headscale users list >/dev/null 2>&1 && break; sleep 1; done
headscale users list >/dev/null 2>&1 || die "Headscale did not start. See: journalctl -u headscale -n 50"

# This machine reaches its own server locally; the Xfinity gateway may not loop traffic back in.
if ! grep -q "minideck-self" /etc/hosts; then
    printf '127.0.0.1 %s  # minideck-self\n' "$FQDN" >> /etc/hosts
fi
curl -fsS --max-time 10 "$SERVER_URL/health" >/dev/null || die "Headscale is running but not answering at $SERVER_URL. See: journalctl -u headscale -n 50"

# ---------- Router ----------
# Already done in an earlier install; updates skip it.
if [[ $UPDATE_MODE == 0 ]]; then
step "Router setup (Xfinity app, on your phone)"
LAN_IP="$(ip -4 route get 1.1.1.1 | sed -n 's/.* src \([0-9.]*\).*/\1/p')"
cat <<EOF
This mini PC is $(hostname) at $LAN_IP. In the Xfinity app:

  WiFi > View WiFi equipment > Advanced settings > Port forwarding > Add Port Forward

Pick this mini PC from the device list and add two forwards:
  1. Port $NET_PORT, protocol TCP
  2. Port $STUN_PORT, protocol UDP

Then test it from your phone with Wi-Fi turned OFF (so it uses cellular). Open:

  $SERVER_URL/health

It should show:  {"status":"pass"}
EOF
while true; do
    read -rp "Did it show that? [y = yes / n = no, help me / s = skip for now] " answer
    case "$answer" in
        y|Y) break ;;
        s|S) warn "Skipped. Devices outside your home won't connect until this test passes."; break ;;
        *) cat <<EOF

Try these in order, re-testing after each:
  1. Make sure Wi-Fi is off on the phone, and that you typed :$NET_PORT in the address.
  2. In the Xfinity app, check both forwards are listed for this mini PC ($LAN_IP).
  3. Turn off Xfinity "Advanced Security" (in the Xfinity app). Xfinity users report it blocks
     forwarded ports.
  4. Restart the Xfinity gateway from the app, then re-check the forwards are still there.
EOF
           ;;
    esac
done
fi

# ---------- Join this machine ----------
step "Joining this mini PC to your network"
headscale users list -o json | python3 -c "import json,sys; sys.exit(0 if any(u['name']=='$HS_USER' for u in json.load(sys.stdin) or []) else 1)" \
    || headscale users create "$HS_USER" >/dev/null
HS_USER_ID="$(headscale users list -o json | python3 -c "import json,sys; print(next(u['id'] for u in json.load(sys.stdin) if u['name']=='$HS_USER'))")"

if ! command -v tailscale >/dev/null; then
    # The Tailscale client is open source and talks to whichever server it's pointed at.
    curl -fsSL https://tailscale.com/install.sh | sh
fi
CURRENT_SERVER="$(tailscale debug prefs 2>/dev/null | python3 -c "import json,sys; print(json.load(sys.stdin).get('ControlURL',''))" 2>/dev/null || true)"
if [[ "$CURRENT_SERVER" != "$SERVER_URL" ]] || ! tailscale status >/dev/null 2>&1; then
    tailscale serve reset >/dev/null 2>&1 || true
    JOIN_KEY="$(headscale preauthkeys create --user "$HS_USER_ID" --expiration 10m -o json | python3 -c "import json,sys; print(json.load(sys.stdin)['key'])")"
    tailscale up --reset --force-reauth --login-server="$SERVER_URL" --authkey="$JOIN_KEY" --hostname="$NODE_NAME"
fi
NET_IP="$(tailscale ip -4 | head -n1)"
echo "This mini PC's private address: $NET_IP ($NODE_NAME.$BASE_DOMAIN)"

# ---------- Screen: virtual monitor + RustDesk ----------
step "Screen (a virtual monitor, so you can see the desktop with nothing plugged in)"
EDID_NAME=minideck-1080p.bin
GRUB_DROPIN=/etc/default/grub.d/minideck-screen.cfg
SCREEN_PORT=""
if [[ -f "$GRUB_DROPIN" ]]; then
    SCREEN_PORT="$(sed -n 's/.*video=\([A-Za-z0-9-]*\):.*/\1/p' "$GRUB_DROPIN")"
else
    # Prefer HDMI, then any other video port, as long as nothing is plugged into it.
    for status in /sys/class/drm/card*-HDMI-A-*/status /sys/class/drm/card*-DP-*/status; do
        [[ -f "$status" && "$(cat "$status")" == disconnected ]] || continue
        SCREEN_PORT="$(basename "$(dirname "$status")")"; SCREEN_PORT="${SCREEN_PORT#card*-}"
        break
    done
fi

if [[ -z "$SCREEN_PORT" ]]; then
    echo "A monitor (or dummy plug) is already connected, so no virtual monitor is needed."
elif ! grep -qx 'CONFIG_DRM_LOAD_EDID_FIRMWARE=y' "/boot/config-$(uname -r)"; then
    warn "This kernel can't load a virtual monitor. Plug an HDMI dummy plug into the mini PC instead; the rest of the screen setup below still applies."
else
    # A description of a 1920x1080 60 Hz monitor (EDID). The kernel presents it on an empty port,
    # so the graphics chip draws a real desktop there, exactly as if a screen were attached.
    install -d /lib/firmware/edid
    python3 - "/lib/firmware/edid/$EDID_NAME" <<'PY'
import sys
b = bytearray(128)
b[0:8] = bytes([0x00, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0x00])
b[8:10] = (((ord("M") - 64) << 10) | ((ord("D") - 64) << 5) | (ord("K") - 64)).to_bytes(2, "big")
b[10:12] = (1).to_bytes(2, "little")
b[16], b[17] = 1, 2026 - 1990
b[18], b[19] = 1, 3
b[20:25] = bytes([0x80, 52, 29, 120, 0x0E])
b[25:35] = bytes([0xEE, 0x91, 0xA3, 0x54, 0x4C, 0x99, 0x26, 0x0F, 0x50, 0x54])
b[38:54] = bytes([0x01, 0x01] * 8)
hact, hblank, hfp, hsync, vact, vblank, vfp, vsync, himm, vimm = 1920, 280, 88, 44, 1080, 45, 4, 5, 527, 296
b[54:72] = bytes([
    14850 & 0xFF, 14850 >> 8,
    hact & 0xFF, hblank & 0xFF, ((hact >> 8) << 4) | (hblank >> 8),
    vact & 0xFF, vblank & 0xFF, ((vact >> 8) << 4) | (vblank >> 8),
    hfp & 0xFF, hsync & 0xFF, ((vfp & 0xF) << 4) | (vsync & 0xF),
    ((hfp >> 8) << 6) | ((hsync >> 8) << 4) | ((vfp >> 4) << 2) | (vsync >> 4),
    himm & 0xFF, vimm & 0xFF, ((himm >> 8) << 4) | (vimm >> 8),
    0, 0, 0x1E,
])
b[72:90] = bytes([0, 0, 0, 0xFC, 0]) + b"MiniDeck\n".ljust(13, b" ")
b[90:108] = bytes([0, 0, 0, 0xFD, 0, 50, 75, 30, 83, 15, 0, 0x0A]) + b" " * 6
b[108:126] = bytes([0, 0, 0, 0x10, 0]) + bytes(13)
b[127] = (-sum(b[:127])) & 0xFF
open(sys.argv[1], "wb").write(bytes(b))
PY
    # The graphics driver may start before the main disk is mounted, so the file also goes into the boot image.
    cat > /etc/initramfs-tools/hooks/minideck-edid <<'EOF'
#!/bin/sh
case "$1" in prereqs) exit 0 ;; esac
mkdir -p "${DESTDIR}/lib/firmware/edid"
cp /lib/firmware/edid/minideck-1080p.bin "${DESTDIR}/lib/firmware/edid/"
EOF
    chmod 755 /etc/initramfs-tools/hooks/minideck-edid
    install -d /etc/default/grub.d
    cat > "$GRUB_DROPIN" <<EOF
# Written by MiniDeck: a virtual 1920x1080 monitor on $SCREEN_PORT. Delete this file and run update-grub to undo.
GRUB_CMDLINE_LINUX_DEFAULT="\$GRUB_CMDLINE_LINUX_DEFAULT drm.edid_firmware=$SCREEN_PORT:edid/$EDID_NAME video=$SCREEN_PORT:1920x1080@60e"
EOF
    update-initramfs -u >/dev/null
    update-grub >/dev/null 2>&1
    if ! grep -q "drm.edid_firmware=$SCREEN_PORT" /proc/cmdline; then
        NEEDS_REBOOT=1
    fi
    echo "Virtual monitor set up on $SCREEN_PORT (takes effect after a reboot)."
fi

# RustDesk needs the classic X11 desktop rather than Wayland, and a logged-in desktop to show.
set_gdm() {
    local key="$1" value="$2"
    if grep -Eq "^\s*#?\s*$key\s*=" "$GDM_CONF"; then
        sed -i -E "s/^\s*#?\s*$key\s*=.*/$key=$value/" "$GDM_CONF"
    else
        sed -i "/^\[daemon\]/a $key=$value" "$GDM_CONF"
    fi
}
if [[ -f "$GDM_CONF" ]]; then
    if ! grep -Eq '^\s*WaylandEnable\s*=\s*false' "$GDM_CONF" || ! grep -Eq "^\s*AutomaticLogin\s*=\s*$TARGET_USER\s*$" "$GDM_CONF"; then
        [[ -f "$GDM_CONF.minideck-backup" ]] || cp "$GDM_CONF" "$GDM_CONF.minideck-backup"
        set_gdm WaylandEnable false
        set_gdm AutomaticLoginEnable true
        set_gdm AutomaticLogin "$TARGET_USER"
        NEEDS_REBOOT=1
        echo "Login screen set to the X11 desktop, logging in $TARGET_USER automatically."
    fi
else
    warn "$GDM_CONF not found, so the desktop type and automatic login were not changed."
fi

# Earlier versions of this installer turned on Ubuntu's Remote Login, which conflicts with the above.
if [[ -f "$CONF_DIR/.rdp-password-set" ]]; then
    grdctl --system rdp disable >/dev/null 2>&1 || true
    systemctl disable --now gnome-remote-desktop.service >/dev/null 2>&1 || true
    rm -f "$CONF_DIR/.rdp-password-set"
    echo "Turned off Ubuntu's Remote Login (replaced by RustDesk)."
fi

if ! command -v rustdesk >/dev/null; then
    DEB_URL="${RUSTDESK_DEB_URL:-}"
    if [[ -z "$DEB_URL" ]]; then
        RD_ARCH="$(uname -m)"
        DEB_URL="$(curl -fsSL https://api.github.com/repos/rustdesk/rustdesk/releases/latest | python3 -c "
import json, re, sys
for a in json.load(sys.stdin)['assets']:
    if re.fullmatch(r'rustdesk-[0-9.]+-$RD_ARCH\.deb', a['name']):
        print(a['browser_download_url']); break
")"
    fi
    [[ -n "$DEB_URL" ]] || die "Could not find a RustDesk .deb on GitHub. Set RUSTDESK_DEB_URL and re-run."
    TMP_DEB="$(mktemp --suffix=.deb)"
    curl -fL --progress-bar -o "$TMP_DEB" "$DEB_URL"
    chmod 644 "$TMP_DEB"
    apt-get install -y -qq "$TMP_DEB" >/dev/null
    rm -f "$TMP_DEB"
fi
systemctl enable --now rustdesk >/dev/null 2>&1 || true
if [[ ! -f "$CONF_DIR/.rustdesk-password-set" && $UPDATE_MODE == 1 ]]; then
    warn "No RustDesk password is set. Run the installer interactively once to choose one."
elif [[ ! -f "$CONF_DIR/.rustdesk-password-set" ]]; then
    echo "Choose a RustDesk password. You type it when connecting to the screen from your PC or phone."
    ask_password "RustDesk password"
    rustdesk --password "$REPLY" >/dev/null
    touch "$CONF_DIR/.rustdesk-password-set"
fi
# Direct IP: your devices connect straight to this machine over your private network,
# instead of through RustDesk's public servers.
rustdesk --option direct-server Y >/dev/null || warn "Could not turn on direct IP access in RustDesk."
echo "RustDesk is set up. Connect to $NET_IP."

# ---------- MiniDeck ----------
step "MiniDeck control panel"
install -d -m 755 "$APP_DIR" "$APP_DIR/web" "$APP_DIR/web/icons"
install -m 644 "$SRC_DIR/minideck.py" "$SRC_DIR/VERSION" "$APP_DIR/"
install -m 644 "$SRC_DIR"/web/*.html "$SRC_DIR"/web/*.css "$SRC_DIR"/web/*.js "$SRC_DIR"/web/*.json "$APP_DIR/web/"
install -m 644 "$SRC_DIR"/web/icons/*.png "$APP_DIR/web/icons/"
# Activity log (sign-ins, actions, screen connections).
install -d -m 750 -o "$TARGET_USER" -g "$TARGET_USER" /var/lib/minideck

# Lets you run `headscale` in a terminal without sudo (after logging in again). MiniDeck itself
# gets the same access from SupplementaryGroups in its service file below.
usermod -aG headscale "$TARGET_USER"

SERVICES=()
for unit in ssh docker headscale tailscaled rustdesk; do
    if [[ -n "$(systemctl list-unit-files "$unit.service" --no-legend 2>/dev/null)" ]]; then
        SERVICES+=("$unit")
    fi
done

MD_HASH=""
if [[ ! -f "$CONF" ]]; then
    [[ $UPDATE_MODE == 0 ]] || die "MiniDeck isn't set up yet. Run the installer interactively once first."
    echo "Choose a password for the MiniDeck app."
    ask_password "MiniDeck password"
    MD_HASH="$(MD_PW="$REPLY" python3 -c "import os,sys; sys.path.insert(0,'$APP_DIR'); import minideck; print(minideck.hash_password(os.environ['MD_PW']))")"
fi
MD_HASH="$MD_HASH" HOME_DIR="$TARGET_HOME" PORT="$PORT" \
HS_USER="$HS_USER" SERVER_URL="$SERVER_URL" \
python3 - "$CONF" "${SERVICES[@]}" <<'PY'
import json, os, sys
path, services = sys.argv[1], sys.argv[2:]
if os.path.exists(path):
    with open(path) as f:
        cfg = json.load(f)
else:
    cfg = {
        "password_hash": os.environ["MD_HASH"],
        "services": services,
        "file_roots": [os.environ["HOME_DIR"]],
        "actions": [
            {"id": "disk-usage", "label": "Disk usage",
             "cmd": "df -h -x tmpfs -x squashfs -x devtmpfs -x efivarfs", "timeout": 30},
        ],
        "allow_shell": True,
        "port": int(os.environ["PORT"]),
    }
# Settings this installer owns are refreshed on every run; your own edits to the rest are kept.
if os.environ.get("MINIDECK_REPO") and os.environ.get("MINIDECK_BRANCH"):
    cfg["update_source"] = {"repo": os.environ["MINIDECK_REPO"], "branch": os.environ["MINIDECK_BRANCH"]}
# Ubuntu updates moved to the Updates card on the Overview page.
cfg["actions"] = [a for a in cfg.get("actions", []) if a.get("id") not in ("check-updates", "install-updates")]
if "/var/backups/minideck" not in cfg.setdefault("file_roots", []):
    cfg["file_roots"].append("/var/backups/minideck")
svc = cfg.setdefault("services", [])
if "gnome-remote-desktop" in svc:  # replaced by RustDesk
    svc.remove("gnome-remote-desktop")
if "rustdesk" in services and "rustdesk" not in svc:
    svc.append("rustdesk")
cfg["bind"] = "0.0.0.0"
cfg["allowed_networks"] = ["127.0.0.0/8", "100.64.0.0/10"]
cfg["headscale"] = {"command": ["headscale"], "user": os.environ["HS_USER"],
                    "server_url": os.environ["SERVER_URL"]}
cfg["remote"] = {"rustdesk": True}
with open(path, "w") as f:
    json.dump(cfg, f, indent=2)
PY
chown "$TARGET_USER:$TARGET_USER" "$CONF"
chmod 600 "$CONF"
PORT="$(python3 -c "import json; print(json.load(open('$CONF'))['port'])")"

# Another program may already use MiniDeck's port; if so, move MiniDeck to a free one.
systemctl stop minideck 2>/dev/null || true
port_busy() { [[ -n "$(ss -tlnH "sport = :$1")" ]]; }
if port_busy "$PORT"; then
    OTHER="$(ss -tlnpH "sport = :$PORT" | grep -o 'users:(([^)]*' | head -n1 | sed 's/users:((//')"
    NEW_PORT=""
    for candidate in $(seq 8766 8799); do
        if ! port_busy "$candidate"; then NEW_PORT="$candidate"; break; fi
    done
    [[ -n "$NEW_PORT" ]] || die "Port $PORT is in use and no free port was found between 8766 and 8799."
    warn "Port $PORT is already used by another program (${OTHER:-unknown}). MiniDeck will use port $NEW_PORT."
    python3 - "$CONF" "$NEW_PORT" <<'PY'
import json, sys
path, port = sys.argv[1], int(sys.argv[2])
with open(path) as f:
    cfg = json.load(f)
cfg["port"] = port
with open(path, "w") as f:
    json.dump(cfg, f, indent=2)
PY
    PORT="$NEW_PORT"
fi

if [[ $UPDATE_MODE == 0 ]] && ! python3 -c "import json,sys; sys.exit(0 if json.load(open('$CONF')).get('totp_secret') else 1)"; then
    echo
    echo "2FA: signing in to MiniDeck can also require a 6-digit code from an authenticator app"
    echo "(the iPhone's built-in Passwords app works). Approving new devices happens in MiniDeck,"
    echo "so this also protects joining your network."
    read -rp "Turn on 2FA now? [Y/n] " answer
    if [[ ! "$answer" =~ ^[Nn] ]]; then
        sudo -u "$TARGET_USER" python3 "$APP_DIR/minideck.py" 2fa-setup --config "$CONF" \
            || warn "2FA was not turned on. To try again later: python3 $APP_DIR/minideck.py 2fa-setup --config $CONF"
    else
        echo "Skipped. To turn it on later: python3 $APP_DIR/minideck.py 2fa-setup --config $CONF"
    fi
fi

# The panel runs as your user; these are the only commands it may run as root.
SUDO_CMDS="/usr/bin/systemctl, /usr/bin/journalctl, /usr/bin/apt-get"
DOCKER_BIN="$(command -v docker || true)"
[[ -n "$DOCKER_BIN" ]] && SUDO_CMDS="$SUDO_CMDS, $DOCKER_BIN"
SUDOERS_TMP="$(mktemp)"
echo "$TARGET_USER ALL=(root) NOPASSWD: $SUDO_CMDS" > "$SUDOERS_TMP"
visudo -cf "$SUDOERS_TMP" >/dev/null || die "Generated sudoers rule failed validation; nothing was changed."
install -m 440 "$SUDOERS_TMP" /etc/sudoers.d/minideck
rm -f "$SUDOERS_TMP"

cat > /etc/systemd/system/minideck.service <<EOF
[Unit]
Description=MiniDeck control panel
After=network-online.target headscale.service tailscaled.service
Wants=network-online.target

[Service]
User=$TARGET_USER
SupplementaryGroups=headscale
WorkingDirectory=$TARGET_HOME
ExecStart=/usr/bin/python3 $APP_DIR/minideck.py serve --config $CONF
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable minideck >/dev/null 2>&1
systemctl restart minideck
sleep 1
systemctl is-active --quiet minideck || die "MiniDeck did not start. See: journalctl -u minideck -n 50"

step "Firewall (MiniDeck and RustDesk answer only over your private network)"
apt-get install -y -qq nftables >/dev/null
# Its own table, so Ubuntu's firewall, Docker and other rules are left untouched.
cat > "$CONF_DIR/firewall.nft" <<EOF
# Written by MiniDeck. Re-running the installer overwrites this file.
table inet minideck
delete table inet minideck
table inet minideck {
    chain input {
        type filter hook input priority filter - 1; policy accept;
        iifname "lo" accept
        iifname "tailscale0" tcp dport 21118 ct state new log prefix "minideck-rustdesk: " level info
        iifname "tailscale0" accept
        tcp dport { $PORT, 21118, $APPS_PORT } drop
    }
}
EOF
nft -c -f "$CONF_DIR/firewall.nft" || die "The firewall rules failed validation; nothing was changed."
cat > /etc/systemd/system/minideck-firewall.service <<EOF
[Unit]
Description=MiniDeck firewall: MiniDeck and RustDesk only over the private network
Before=network-pre.target
Wants=network-pre.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/nft -f $CONF_DIR/firewall.nft
ExecStop=/usr/sbin/nft delete table inet minideck

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable minideck-firewall >/dev/null 2>&1
systemctl restart minideck-firewall
echo "From your home network or the internet, MiniDeck (port $PORT), RustDesk (port 21118) and app addresses (port $APPS_PORT) are now blocked."

step "Access rules for your network"
# Your devices may reach this mini PC only on these ports, and can't reach each other.
ALLOWED_PORTS=(22 "$PORT" 21118 "$APPS_PORT")
if [[ -n "$(systemctl list-unit-files jellyfin.service --no-legend 2>/dev/null)" ]]; then
    ALLOWED_PORTS+=(8096)
fi
# Anything you've bound to this machine's private address (like mailvault's Caddy on $NET_IP:443)
# is meant for your devices, so allow it too. Start those apps before running the installer.
while read -r bound_port; do
    ALLOWED_PORTS+=("$bound_port")
done < <(ss -tlnH | awk -v ip="$NET_IP" '{ n = split($4, a, ":"); if (substr($4, 1, length(ip) + 1) == ip ":") print a[n] }')
mapfile -t ALLOWED_PORTS < <(printf '%s\n' "${ALLOWED_PORTS[@]}" | sort -nu)
if [[ ! -f "$HS_POLICY" ]] || grep -q '^// Written by MiniDeck' "$HS_POLICY"; then
    PORT_LIST="$(printf '"tcp:%s", ' "${ALLOWED_PORTS[@]}")"
    cat > "$HS_POLICY" <<EOF
// Written by MiniDeck. Re-running the installer rewrites this file. To keep your own version,
// delete this first line, then apply changes with: sudo systemctl reload headscale
{
  "hosts": {
    "minipc": "$NET_IP/32",
  },
  "grants": [
    {
      // All of your devices may reach this mini PC on these ports only: SSH, MiniDeck, RustDesk,
      // app addresses, Jellyfin if installed, and anything listening on $NET_IP when the installer ran.
      // Nothing else is allowed, including device to device.
      "src": ["autogroup:member"],
      "dst": ["minipc"],
      "ip": [${PORT_LIST%, }],
    },
  ],
}
EOF
    chown root:headscale "$HS_POLICY"
    chmod 640 "$HS_POLICY"
    headscale policy check --file "$HS_POLICY" >/dev/null || die "The access rules failed Headscale's check; see $HS_POLICY."
    systemctl reload headscale
    echo "Your devices can reach this mini PC on ports ${ALLOWED_PORTS[*]} only, and not each other."
else
    echo "Keeping your own access rules in $HS_POLICY."
fi

step "App addresses (HTTPS for your own apps, private network only)"
# Caddy serves https://APP.NAME.duckdns.org:$APPS_PORT for apps on MiniDeck's Apps page, bound to
# $NET_IP only. MiniDeck writes the site list; the name and certificate are set up from the
# Apps page, which runs minideck-apps-domain.
APPS_CADDY=/etc/caddy/minideck-apps.caddy
APPS_LEGO_DIR="$CONF_DIR/lego-apps"
if [[ -f /etc/caddy/Caddyfile ]] && ! grep -q '^# Written by MiniDeck' /etc/caddy/Caddyfile; then
    warn "/etc/caddy/Caddyfile is your own, so it was left alone and app addresses are off. To use them, add: import $APPS_CADDY"
else
    install -d -m 755 /etc/caddy
    cat > /etc/caddy/Caddyfile <<EOF
# Written by MiniDeck. Re-running the installer overwrites this file.
{
	admin localhost:2019
	auto_https off
}
import $APPS_CADDY
EOF
    chmod 644 /etc/caddy/Caddyfile
    # Caddy refuses to import an empty file, so it always starts with this line.
    [[ -s "$APPS_CADDY" ]] || echo "# Written by MiniDeck from its Apps page. Changes here are overwritten." > "$APPS_CADDY"
    chown "$TARGET_USER:$TARGET_USER" "$APPS_CADDY"
    chmod 644 "$APPS_CADDY"
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq -o Dpkg::Options::=--force-confold caddy >/dev/null
    systemctl enable caddy >/dev/null 2>&1
    systemctl restart caddy

    cat > /usr/local/sbin/minideck-apps-cert-installed <<'EOF'
#!/bin/sh
# Runs after lego gets or renews the apps certificate (lego passes its paths): hand it to Caddy.
set -e
install -d -m 750 -o root -g caddy /etc/caddy/certs
install -m 640 -o root -g caddy "$LEGO_CERT_PATH" /etc/caddy/certs/apps.crt
install -m 640 -o root -g caddy "$LEGO_CERT_KEY_PATH" /etc/caddy/certs/apps.key
systemctl reload caddy
EOF
    cat > /usr/local/sbin/minideck-apps-domain <<EOF
#!/bin/bash
# Gives MiniDeck's apps HTTPS addresses, https://APP.NAME.duckdns.org:$APPS_PORT, on the private
# network only. MiniDeck's Apps page runs this with sudo: minideck-apps-domain NAME
set -euo pipefail
NAME="\${1:-}"
[[ "\$NAME" =~ ^[a-z0-9-]{1,63}\$ ]] || { echo "Give just the DuckDNS name, like giet-apps." >&2; exit 1; }
. $NET_ENV
if [[ "\$NAME" == "\$DUCKDNS_NAME" ]]; then
    echo "\$NAME.duckdns.org is your home connection's address. Add a second name at duckdns.org for apps." >&2
    exit 1
fi
NET_IP="\$(tailscale ip -4 | head -n1)"
echo "Pointing \$NAME.duckdns.org at \$NET_IP, your private network address..."
RESULT="\$(curl -fsS --max-time 20 "https://www.duckdns.org/update?domains=\$NAME&token=\$DUCKDNS_TOKEN&ip=\$NET_IP" || true)"
if [[ "\$RESULT" != OK ]]; then
    echo "DuckDNS didn't accept it (it answered: \${RESULT:-nothing}). Add \$NAME at duckdns.org, signed in to the same account, then try again." >&2
    exit 1
fi
echo "Getting an HTTPS certificate for *.\$NAME.duckdns.org. This takes a minute or two..."
install -d -m 700 $APPS_LEGO_DIR
DUCKDNS_TOKEN="\$DUCKDNS_TOKEN" lego --accept-tos --dns duckdns -d "*.\$NAME.duckdns.org" --path $APPS_LEGO_DIR \\
    run --run-hook /usr/local/sbin/minideck-apps-cert-installed
echo "\$NAME.duckdns.org" > /etc/caddy/minideck-apps-domain
chmod 644 /etc/caddy/minideck-apps-domain
systemctl enable --now minideck-apps-cert-renew.timer >/dev/null 2>&1
echo "Done. Apps with a port are at https://APP.\$NAME.duckdns.org:$APPS_PORT"
EOF
    cat > /usr/local/sbin/minideck-apps-cert-renew <<EOF
#!/bin/sh
# Renews the apps certificate when it's due (daily timer).
set -e
[ -s /etc/caddy/minideck-apps-domain ] || exit 0
. $NET_ENV
export DUCKDNS_TOKEN
exec lego --accept-tos --dns duckdns -d "*.\$(cat /etc/caddy/minideck-apps-domain)" --path $APPS_LEGO_DIR \\
    renew --dynamic --renew-hook /usr/local/sbin/minideck-apps-cert-installed
EOF
    chmod 700 /usr/local/sbin/minideck-apps-cert-installed /usr/local/sbin/minideck-apps-domain \
        /usr/local/sbin/minideck-apps-cert-renew
    cat > /etc/systemd/system/minideck-apps-cert-renew.service <<'EOF'
[Unit]
Description=Renew the HTTPS certificate for MiniDeck app addresses
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/minideck-apps-cert-renew
TimeoutStartSec=30min
EOF
    cat > /etc/systemd/system/minideck-apps-cert-renew.timer <<'EOF'
[Unit]
Description=Check the app addresses' HTTPS certificate daily and renew it when due

[Timer]
OnCalendar=daily
RandomizedDelaySec=1h
Persistent=true

[Install]
WantedBy=timers.target
EOF
    systemctl daemon-reload
    if [[ -s /etc/caddy/minideck-apps-domain ]]; then
        systemctl enable --now minideck-apps-cert-renew.timer >/dev/null 2>&1
        echo "App addresses: https://APP.$(cat /etc/caddy/minideck-apps-domain):$APPS_PORT"
    else
        echo "Ready. Turn app addresses on from MiniDeck's Apps page."
    fi
fi

step "Daily backups"
install -m 755 "$SRC_DIR/backup.py" /usr/local/sbin/minideck-backup
# Readable by your user so MiniDeck's Files page can offer them for download; they contain keys, so not by others.
install -d -m 750 -o root -g "$TARGET_USER" /var/backups/minideck
cat > /etc/systemd/system/minideck-backup.service <<EOF
[Unit]
Description=Back up your network and MiniDeck settings

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/minideck-backup --group $TARGET_USER
EOF
cat > /etc/systemd/system/minideck-backup.timer <<'EOF'
[Unit]
Description=Daily backup of your network and MiniDeck settings

[Timer]
OnCalendar=daily
RandomizedDelaySec=1h
Persistent=true

[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload
systemctl enable --now minideck-backup.timer >/dev/null 2>&1
systemctl start minideck-backup.service || warn "The first backup failed. See: journalctl -u minideck-backup"
echo "Backed up to /var/backups/minideck (daily, newest 14 kept). Download one from MiniDeck's Files page now and then."

if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
    ufw allow "$NET_PORT/tcp" >/dev/null
    ufw allow "$STUN_PORT/udp" >/dev/null
    ufw allow in on tailscale0 to any port "$PORT" proto tcp >/dev/null
    ufw allow in on tailscale0 to any port 21118 proto tcp >/dev/null
    echo "Opened $NET_PORT/tcp and $STUN_PORT/udp, plus MiniDeck and RustDesk on the private network only."
fi

# ---------- First device ----------
WIN_KEY="$(headscale preauthkeys create --user "$HS_USER_ID" --expiration 1h -o json | python3 -c "import json,sys; print(json.load(sys.stdin)['key'])")"

step "Done"
cat <<EOF
Your network:   $SERVER_URL
MiniDeck:       http://$NET_IP:$PORT   (also http://$NODE_NAME.$BASE_DOMAIN:$PORT)
EOF
echo "Screen:         open RustDesk and type $NET_IP into the box at the top"
cat <<EOF

Add your Windows PC first. Install Tailscale from tailscale.com/download, then in PowerShell run:

  & "C:\\Program Files\\Tailscale\\tailscale.exe" up --reset --force-reauth --login-server=$SERVER_URL --authkey=$WIN_KEY

That key works once and expires in 1 hour. After that, open MiniDeck on the PC and use its
Network page to approve your iPhone and anything else. README.md has the steps.
EOF
if [[ "${NEEDS_REBOOT:-0}" == 1 ]]; then
    echo
    echo "Reboot once so the virtual monitor and login changes take effect: sudo reboot"
    echo "Give it about a minute, then connect with RustDesk."
fi
