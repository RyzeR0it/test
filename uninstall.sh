#!/usr/bin/env bash
# sudo bash uninstall.sh               Removes the MiniDeck app. Your network keeps working.
# sudo bash uninstall.sh --everything  Also removes your network server, its certificate
#                                      renewal, DuckDNS updater, firewall rule and backup timer.
#                                      Every device disconnects. Existing backups are kept.
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run with sudo: sudo bash uninstall.sh" >&2; exit 1; }
EVERYTHING=0
[[ "${1:-}" == --everything ]] && EVERYTHING=1

systemctl disable --now minideck 2>/dev/null || true
rm -f /etc/systemd/system/minideck.service /etc/sudoers.d/minideck
rm -rf /opt/minideck
rm -f /etc/minideck/config.json /etc/minideck/.rdp-password-set /etc/minideck/.rustdesk-password-set
rm -rf /var/lib/minideck

# App addresses: MiniDeck's Caddy setup. Your apps themselves, their folders and services are left running.
systemctl disable --now minideck-apps-cert-renew.timer 2>/dev/null || true
rm -f /etc/systemd/system/minideck-apps-cert-renew.{service,timer} /usr/local/sbin/minideck-apps-domain \
      /usr/local/sbin/minideck-apps-cert-installed /usr/local/sbin/minideck-apps-cert-renew
rm -rf /etc/minideck/lego-apps
if grep -qs '^# Written by MiniDeck' /etc/caddy/Caddyfile; then
    systemctl disable --now caddy 2>/dev/null || true
    apt-get purge -y -qq caddy >/dev/null 2>&1 || true
    rm -rf /etc/caddy
fi

if [[ -f /etc/gdm3/custom.conf.minideck-backup ]]; then
    mv /etc/gdm3/custom.conf.minideck-backup /etc/gdm3/custom.conf
    echo "Restored the original login screen settings (takes effect after a reboot)."
fi
if [[ -f /etc/default/grub.d/minideck-screen.cfg ]]; then
    rm -f /etc/default/grub.d/minideck-screen.cfg /etc/initramfs-tools/hooks/minideck-edid /lib/firmware/edid/minideck-1080p.bin
    update-grub >/dev/null 2>&1
    update-initramfs -u >/dev/null
    echo "Removed the virtual monitor (takes effect after a reboot)."
fi

if (( EVERYTHING )); then
    systemctl disable --now minideck-duckdns.timer minideck-cert-renew.timer minideck-backup.timer \
        minideck-firewall headscale 2>/dev/null || true
    rm -f /etc/systemd/system/minideck-duckdns.{service,timer} /etc/systemd/system/minideck-cert-renew.{service,timer} \
          /etc/systemd/system/minideck-backup.{service,timer} /etc/systemd/system/minideck-firewall.service \
          /usr/local/sbin/minideck-duckdns /usr/local/sbin/minideck-cert-installed /usr/local/sbin/minideck-backup \
          /usr/local/bin/lego
    rm -rf /etc/minideck
    sed -i '/# minideck-self$/d' /etc/hosts
    apt-get remove -y -qq headscale >/dev/null 2>&1 || true
    rm -rf /var/lib/headscale /etc/headscale
fi
systemctl daemon-reload

if (( EVERYTHING )); then
    cat <<'EOF'
MiniDeck and your network server are removed. Every device is disconnected.
Your backups are still in /var/backups/minideck; delete that folder yourself if you don't need them.
Also remove the two port forwards (8443 TCP, 3478 UDP) in the Xfinity app.
To remove the rest:
  Tailscale client:   sudo tailscale down && sudo apt remove tailscale
  RustDesk:           sudo apt remove rustdesk
EOF
else
    cat <<'EOF'
MiniDeck app removed. Apps you deployed keep running, but no longer have their https addresses.
Your network, its certificate renewal, the DuckDNS updater, daily backups
and the firewall rule protecting RustDesk are still running, so your devices stay connected. To remove those too: sudo bash uninstall.sh --everything
EOF
fi
