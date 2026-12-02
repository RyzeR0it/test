# MiniDeck

Control your always-on Ubuntu mini PC, which has no screen attached, from your Windows PC or iPhone, over a private network you run yourself. Setup happens entirely over SSH.

| Part | What it does |
|---|---|
| **Your private network** | [Headscale](https://github.com/juanfont/headscale) on the mini PC, with its own built-in relay. Your devices use the normal Tailscale apps, pointed at your server instead of Tailscale's. No Tailscale account, and traffic never goes through Tailscale's servers. Most things you build that expect Tailscale keep working; see [Using it from your own projects](#using-it-from-your-own-projects) for the exceptions. |
| **DuckDNS** | A free name such as `yourname.duckdns.org` that follows your home IP when it changes. It also proves to Let's Encrypt that the name is yours, so the HTTPS certificate needs no open ports. |
| **Virtual monitor + RustDesk** | The mini PC is told a 1920×1080 monitor is plugged into an empty video port, so it draws a real desktop with nothing attached. [RustDesk](https://rustdesk.com) shows and controls that desktop from your PC or iPhone, like TeamViewer, connecting directly over your private network. |
| **MiniDeck app** | A control panel you install like an app: CPU, memory, disk and temperature; start, stop and restart services and Docker containers; files; logs; one-off commands; quick actions; restart and shut down; and a **Network** page to approve, rename and remove devices. |

MiniDeck itself is one Python file plus a web page. It uses no extra packages and about 25 MB of RAM.

## Before you start

- **Ubuntu 24.04 or newer** on the mini PC, with the desktop installed.
- **The Xfinity app** on your phone, signed in with the account that manages your internet. That's where you open the two ports.
- **A DuckDNS subdomain and token.** On any device, sign in at duckdns.org with an account that has two-factor login (GitHub or Google), add a subdomain, and copy the token.

## 1. Install on the mini PC

In a terminal on the mini PC (over SSH, or the Terminal app through RustDesk), run:

```
curl -fsSL https://raw.githubusercontent.com/RyzeR0it/test/minideck/get.sh | sudo bash
```

It downloads MiniDeck from the `minideck` branch of github.com/RyzeR0it/test and runs the installer. You only do this once; after that, MiniDeck updates itself (see [Updating MiniDeck](#updating-minideck)). Running it again is safe: finished steps are skipped and your settings are kept.

The installer walks you through it:

1. **DuckDNS:** paste your subdomain and token. It then gets the HTTPS certificate on its own.
2. **Ports, in the Xfinity app on your phone:** **WiFi > View WiFi equipment > Advanced settings > Port forwarding > Add Port Forward.** Pick the mini PC from the device list and add **8443 (TCP)** and **3478 (UDP)**.
3. **Phone test:** turn Wi-Fi off on your phone and open the link it shows, which looks like `https://yourname.duckdns.org:8443/health`. You should see `{"status":"pass"}`. If not, answer `n` and it lists what to try. The most common fix is turning off Xfinity's **Advanced Security**, which Xfinity users report blocks forwarded ports.
4. **A RustDesk password**, for connecting to the screen.
5. **A MiniDeck password**, for the app.
6. **2FA (recommended):** it shows a setup key to add to your authenticator app (on iPhone: Settings > Passwords > choose or add an entry > Set Up Verification Code > Enter Setup Key), then asks for the code it shows.

At the end it prints your MiniDeck address and a **join command for your Windows PC**. Copy both. The first time, it also asks you to reboot once (`sudo reboot`) so the virtual monitor and the login change take effect.

### What it changes for the screen

- **A virtual monitor** on the first empty video port (usually HDMI). It's a 1920×1080 monitor description in `/lib/firmware/edid/` plus a boot option in `/etc/default/grub.d/minideck-screen.cfg`. A real monitor plugged into another port still works.
- **The login screen uses X11 instead of Wayland, and logs you in automatically,** because RustDesk needs a logged-in X11 desktop to show. Your original `/etc/gdm3/custom.conf` is saved as `custom.conf.minideck-backup`. When the desktop locks after being idle, RustDesk shows the lock screen and you unlock it with your Ubuntu password.
- **Ubuntu's Remote Login is turned off** if an earlier version of this installer turned it on.

Why port 8443 instead of the usual 443: Xfinity users report that 443 and 80 get filtered on Xfinity's side even when forwarded, while other ports work. Avoiding them sidesteps that.

## 2. Add your Windows PC (first device)

1. Install **Tailscale** from tailscale.com/download. Don't sign in through its window.
2. In PowerShell, paste the join command the installer printed. It looks like this:
   ```
   & "C:\Program Files\Tailscale\tailscale.exe" up --reset --force-reauth --login-server=https://yourname.duckdns.org:8443 --authkey=hskey-auth-...
   ```
   `--reset --force-reauth` switches the app over if it was ever signed in to Tailscale's own service. The key works once and expires after an hour. For a new one, on the mini PC run `sudo headscale users list` to see your user's ID, then `sudo headscale preauthkeys create --user ID`.
3. **MiniDeck:** open the address the installer printed (`http://100.64.x.x:8765`) and sign in. To give it its own window on your second monitor: in Edge, **⋯ > Apps > Install this site as an app**; in Chrome, **⋮ > Cast, save, and share > Install page as app**.
4. **The screen:** install **RustDesk** from rustdesk.com. Type the mini PC's private address (`100.64.x.x`, shown in MiniDeck under Remote screen) into the box at the top, press Enter, and type your RustDesk password. Maximize the window or move it to your second monitor.

## 3. Add your iPhone

1. Install **Tailscale** from the App Store.
2. Open it and tap the profile icon at the top right. Tap **Log in**, then the **⋯** menu at the top right, and choose **Use an alternate server**. Enter `https://yourname.duckdns.org:8443`.
3. It opens a page with a code starting `hskey-authreq-`, sometimes shown inside a `headscale auth register ... --user USERNAME` command. Copy the code or the whole command; you don't need to run it.
4. On your Windows PC, open MiniDeck > **Network**, paste it under **Approve a phone or tablet**, and tap **Approve**. MiniDeck fills in your user name. The phone connects.
5. On the phone, open the MiniDeck address in Safari, sign in, then **Share > Add to Home Screen**.
6. For the screen, install **RustDesk Remote Desktop** from the App Store and connect to the same `100.64.x.x` address with your RustDesk password.

Android works the same way with the Tailscale and RustDesk apps from Google Play.

## Updating MiniDeck

On the **Overview** page, under **Updates**, tap **Check for updates**. It checks MiniDeck and Ubuntu together.

**MiniDeck:** if there's a newer version, it shows what changed. Tap **Update MiniDeck** and enter your Ubuntu password. The update downloads from GitHub and installs in the background; MiniDeck restarts partway through (you stay signed in) and the page reloads when it's done. You can lock your phone meanwhile: open MiniDeck again and the progress picks up where it was.

The update runs the same installer as the first install, in a mode that asks no questions. Your passwords, 2FA, devices and settings are kept.

**Ubuntu:** it lists the packages with updates waiting. Tap **Install Ubuntu updates** to install them; the progress shows in the card, and it keeps going if you lock your phone. If Ubuntu needs a restart to finish, the card says so; use **Restart** under Power.

If an update fails, the log shows where. MiniDeck itself usually keeps running; if it doesn't, run the one-line install command above again from a terminal.

Updates only come from that GitHub branch, and only when you tap Update and enter your password, so treat push access to the repository like a key to the mini PC.

## Alerts

MiniDeck can email you when something needs attention, so you hear about it while you're away. On the **Overview** page, under **Alerts**, tap **Set up email alerts**:

1. Enter your Gmail address.
2. Create an app password at **myaccount.google.com/apppasswords** (your Google account needs 2-Step Verification for that page to appear), name it MiniDeck, and paste the 16 letters.
3. Choose what to be told about, tap **Save**, then **Send a test email**.

The emails come from your own address to your own address, so they land in Gmail like any other mail and notify you on your phone the same way.

What it watches, once a minute:

| Alert | When |
|---|---|
| Disk almost full | The main disk crosses the level you set (90% unless you change it), and again when it's back under |
| A service stops, or starts again | A service on the Services page stops or fails, or comes back. Starting, stopping or restarting it yourself in MiniDeck doesn't send one |
| A new device joins your network | Any device appears in Headscale that wasn't there before |
| 5 wrong sign-ins | 5 wrong passwords or codes for MiniDeck within 5 minutes, with the device they came from |
| The mini PC restarts | After a restart or a power cut |
| HTTPS certificate near expiry | Under 14 days left, or the certificate isn't valid (checked twice a day) |

Each alert is sent once when something changes, not every minute while it stays that way. If an email can't be sent, the Alerts card says why.

## Apps: deploy your projects from your phone

The **Apps** page (Menu > Apps) runs your own projects from GitHub. Push to GitHub from wherever you work, then tap **Deploy** in MiniDeck and the new version is live.

**Add an app:** Apps > **Add an app**.
- **Name:** lowercase, like `mailvault`. It becomes part of the app's address.
- **Folder:** where the code lives. Leave it empty for `~/apps/NAME`. For an app that's already on the mini PC, point at its folder.
- **GitHub repo:** `owner/name`. Leave it empty for an app you only want to start, stop and read logs for (no Deploy).
- **Private repo:** MiniDeck makes a read-only key just for that repo and shows it. On github.com, open the repo's **Settings > Deploy keys > Add deploy key**, paste it, leave **Allow write access** off, and save. The key can read that one repo and nothing else.
- **How it runs:**
  - **Docker Compose** if the repo has a compose file. Deploy runs `docker compose up -d --build`.
  - **Plain app** for anything else. Give the command that starts it (like `python3 app.py`) and optionally a build command (like `npm ci`). It runs as a background service under your account, starts at boot, and restarts if it crashes.
- **Port:** the port the app listens on at `127.0.0.1`, if it has a web page. That gives it an address (below).

**Deploy** pulls the branch from GitHub, then builds and restarts the app, with the output shown live in the app's card. If the app stops right after starting, Deploy says so and shows its last log lines. Deploy refuses to overwrite files you edited on the mini PC itself (it lists them); files that aren't in the repo, like `.env`, are left alone.

**Roll back:** each app's **Settings** lists earlier versions that deployed fine. Tap one to go back to it; **Deploy latest** brings it forward again.

**Remove from MiniDeck** stops managing the app. Its folder is kept; a plain app's background service is stopped, while Docker containers keep running.

### App addresses

Apps with a port can get an address like `https://site.giet-apps.duckdns.org:8444` that only your own devices can open, with a real HTTPS certificate. One-time setup:

1. Sign in at **duckdns.org** with the account you used for your home address, and add a second domain, like `giet-apps`. Its IP doesn't matter; MiniDeck sets it.
2. In MiniDeck, Apps > **Addresses**, enter that name and your Ubuntu password.

MiniDeck points the name at the mini PC's private network address and gets a wildcard certificate for it. The certificate renews itself. From then on, every app with a port gets its address as soon as you save it. MailVault's own setup is left as it is.

## Using it from your own projects

Your devices run the real Tailscale client, so `tailscale ip`, `tailscale status`, `tailscale ping`, auth keys, tailnet IPs (`100.64.x.x`) and MagicDNS names (`device.home.arpa`) behave as they do on Tailscale's service. To join a server or script non-interactively, create a key in MiniDeck (**Network > Add a computer**) and run `tailscale up --reset --force-reauth --login-server=https://yourname.duckdns.org:8443 --authkey=KEY`.

Not available: features that depend on Tailscale's own infrastructure, such as Funnel and the automatic `*.ts.net` HTTPS certificates.

## Configure

Settings live in `/etc/minideck/config.json`. After editing it, run `sudo systemctl restart minideck`.

| Key | Meaning |
|---|---|
| `services` | systemd units shown on the Services page. Only these can be started, stopped or restarted. |
| `file_roots` | Folders the Files page can open. Anything outside them is refused, including through symlinks. |
| `actions` | Buttons under Quick actions on the Overview page. Each one is `{"id", "label", "cmd"}`, plus optional `"confirm": true` and `"timeout"` in seconds (default 120). `cmd` runs with bash as your user. |
| `allow_shell` | `false` blocks the Command page. Commands typed there are refused with an error. Quick actions still run. |
| `port` | Default `8765`. |

The installer manages `bind`, `allowed_networks`, `headscale` and `remote`, and resets them on each run. `totp_secret` holds the 2FA key; use the `2fa-setup` and `2fa-off` commands rather than editing it. `protected_services` lists services that can be restarted but not stopped from MiniDeck (default: `headscale` and `tailscaled`, which carry your connection).

Example action:

```json
{"id": "restart-plex", "label": "Restart Plex", "cmd": "sudo -n systemctl restart plexmediaserver", "confirm": true}
```

Change the MiniDeck password:

```
python3 /opt/minideck/minideck.py set-password --config /etc/minideck/config.json
sudo systemctl restart minideck
```

## Security

**What can be reached, and from where**
- **From the internet:** only Headscale (TCP 8443) and its relay helper (UDP 3478), the two ports you forwarded. Keep the Xfinity app's port-forward list to just those two.
- **MiniDeck, RustDesk and app addresses answer only over your private network.** A firewall rule on the mini PC (`/etc/minideck/firewall.nft`, applied at boot by `minideck-firewall`) blocks them from everywhere else, including your home Wi-Fi. MiniDeck also checks the address of every request.
- **Access rules on your network** (`/etc/headscale/policy.hujson`): your devices can reach the mini PC only on SSH (22), MiniDeck, RustDesk (21118), app addresses (8444), Jellyfin (8096) if it's installed, and any port that one of your own apps listens on at the mini PC's private address (`100.64.x.x`) when the installer runs. For example, an app whose HTTPS proxy listens on `100.64.0.1:443` is allowed automatically. Binding to the private address like that is the way to make your own apps reachable from your devices and nowhere else. Devices can't reach each other, so a lost phone can't wander around. New devices you approve are covered automatically. To allow another port, add `"tcp:PORT"` to the `"ip"` list, delete the file's first line (so the installer keeps your version), and run `sudo systemctl reload headscale`.

**Signing in**
- **2FA:** MiniDeck can require a 6-digit code from an authenticator app at sign-in. The installer offers to turn it on. Approving new devices happens inside MiniDeck, so this also protects joining your network. To turn it on later or move it to a new phone: `python3 /opt/minideck/minideck.py 2fa-setup --config /etc/minideck/config.json`, then `sudo systemctl restart minideck`. If you lose your authenticator, SSH in and run the same command with `2fa-off`.
- **RustDesk** has its own 2FA for incoming connections. Connect once, open RustDesk's settings on the mini PC's desktop (Settings > Security), turn on 2FA, scan the QR code with your authenticator app, and enter the code to confirm. After that, connecting needs both the RustDesk password and a code.
- **Lockout:** after 5 wrong passwords or codes in 5 minutes, MiniDeck refuses sign-ins for a few minutes.

**Keeping track**
- **Activity log:** MiniDeck > Logs > **Activity** lists every sign-in (including failed ones), every action (services, commands, files, devices, power), and every RustDesk connection, each with the device name and time. RustDesk connections show when they started; RustDesk doesn't report how long they lasted.
- **Join keys** for new computers work once and expire after an hour.
- **Devices don't expire.** They stay connected until you remove them. If a phone is lost, remove it in MiniDeck > Network right away, from any other device.

**Other**
- **Automatic login:** anyone who plugs a keyboard and monitor into the mini PC gets your desktop until it locks. That's the trade-off for seeing the desktop remotely with no screen attached.
- **MiniDeck uses plain HTTP inside the private network.** The WireGuard tunnel already encrypts all traffic between your devices, but browsers can't see that, so they label the page "Not secure".
- **Certificates renew themselves.** A daily check renews the HTTPS certificate when it's due and restarts Headscale with it (a few seconds' blip).
- **Keep Headscale and the Tailscale apps updated.** Headscale is the one piece facing the internet. **Install Ubuntu updates** (Overview > Updates) also updates the Tailscale client on the mini PC. For a new Headscale release, change `HEADSCALE_VERSION` at the top of `install.sh` and run it again; check the release notes first, because the config format sometimes changes. Keep the Tailscale app current on every device too.
- **Don't turn on Tailscale SSH, Serve or Funnel.** Most 2026 Tailscale security problems were in those features. Nothing here uses them.
- **DuckDNS controls your name.** If someone took over your DuckDNS account, they could point the name elsewhere and break your access (they still couldn't get into your network). Use two-factor login on the account you sign in with, and don't share the token.
- **Sudo rule:** the installer lets your user run `systemctl`, `journalctl`, `apt-get` and `docker` as root without a password, so MiniDeck can restart services and install updates. That makes your account effectively root without a password. Delete `/etc/sudoers.d/minideck` if you don't want that. Service control, logs, the activity log's RustDesk entries, Docker, updates, and Restart/Shut down will stop working; status, files, the Command page and the Network page keep working.
- **Alerts:** the Gmail app password is saved in `/etc/minideck/config.json`, which only your account can read, and it's in the nightly backups. An app password can do more than send mail, so if the mini PC or a backup is ever lost, delete it at myaccount.google.com/apppasswords.
- **Apps** run as your user (plain apps) or through Docker (compose apps). Anyone who can push to an app's repo can change what runs on the mini PC the next time you tap Deploy, so keep push access to those repos to yourself. Deploy keys are read-only and work for one repo each; they're kept in `/var/lib/minideck/apps`.
- The Command page runs anything you type, as your user. Set `"allow_shell": false` if you don't need it.
- **sudo in the Command page:** your Ubuntu password is kept only in the open page, for 5 minutes. For each command it's handed to sudo through a temporary file only your account can read, deleted when the command ends. It's never written to the activity log, and the log notes which commands used it.

## Backups

Every day, `/var/backups/minideck` gets a backup of your network's database and private keys, its config and access rules, MiniDeck's settings (including the 2FA key), the DuckDNS details and the certificate account. The newest 14 are kept. Without the network's private key, every device would have to rejoin.

A backup on the mini PC doesn't help if the mini PC dies, so **download one now and then**: MiniDeck > Files, choose `/var/backups/minideck`, and tap the newest file. Keep it somewhere private, because it contains keys and your DuckDNS token.

To restore onto a new or reinstalled mini PC: copy the backup over, run `sudo tar -xzf minideck-backup-DATE.tar.gz -C /` to put the files back, then run the installer. Your devices reconnect on their own, with no rejoining.

## Staying reachable while you're away

Everything runs on the mini PC and your home internet, so if either goes down, you lose access to everything at once. Two free fixes:

- **Power on after a power cut:** in the mini PC's BIOS, set the option usually called "Restore on AC Power Loss" or "State After G3" to **Power On**. You need a screen and keyboard for this once: a TV with HDMI works. Press the BIOS key while it starts (often Delete, F2 or F7).
- **An outside alert:** a monitor running on the mini PC can't tell you the mini PC is down. Sign up for a free uptime service such as UptimeRobot and add a **Keyword** monitor for `https://yourname.duckdns.org:8443/health` with the keyword `pass`. The free plan checks every 5 minutes and emails you when the check fails, so you hear about it when the mini PC, your internet, or the port forwards stop working.

## Troubleshooting

| Problem | Fix |
|---|---|
| The phone test doesn't show `{"status":"pass"}` | Answer `n` in the installer for the checklist: Wi-Fi off and `:8443` typed, both forwards listed for the mini PC, Advanced Security off, then restart the gateway. |
| It worked, then stopped after a few days | Check the forwards are still in the Xfinity app. Xfinity users report forwards disappearing while Advanced Security is on. |
| Phone connects on cellular but not on home Wi-Fi | The Xfinity gateway may not loop traffic from inside your home back to your own public address. Use cellular for the first sign-in; after that, devices usually talk to each other directly at home. If it keeps happening, the fix is a local DNS entry pointing `yourname.duckdns.org` at the mini PC's home address. The Xfinity gateway can't do that, so it takes a small DNS server on your network, such as Pi-hole. |
| RustDesk says "No displays" or shows black | Check the virtual monitor came up after the reboot: `cat /sys/class/drm/card*-HDMI-A-1/status` should say `connected`. If it says `disconnected`, a $5–10 HDMI dummy plug in that port does the same job. Also check `loginctl list-sessions` shows your user on `seat0`, and `systemctl status rustdesk`. |
| MiniDeck says "connect through your private network" | That device isn't connected. Open the Tailscale app and turn it on. |
| Services show "Not installed on this machine" | The unit name in `services` is wrong. List real names with `systemctl list-units --type=service`. |
| Network page shows an error | Check `systemctl status headscale` and `journalctl -u headscale -n 50`. |
| Certificate problems | `sudo systemctl start minideck-cert-renew` runs the renewal now; `journalctl -u minideck-cert-renew` shows what happened. |

## Uninstall

```
sudo bash uninstall.sh                # removes the MiniDeck app; your network keeps working
sudo bash uninstall.sh --everything   # also removes the network server; every device disconnects (backups are kept)
```

## Files

| File | Purpose |
|---|---|
| `minideck.py` | The server |
| `web/` | The app (HTML, CSS, JS, icons) |
| `get.sh` | Downloads MiniDeck from GitHub and runs the installer (the one-line install, and updates) |
| `install.sh`, `uninstall.sh` | Setup and removal |
| `VERSION`, `CHANGES.md` | The version number, and what changed in each version (shown before you update) |
| `backup.py` | The daily backup (installed as `/usr/local/sbin/minideck-backup`) |
| `test_minideck.py` | Tests: `python3 -m unittest test_minideck`. Some need real programs and run only when told where they are: `MINIDECK_TEST_HEADSCALE` and `MINIDECK_TEST_TAILSCALE_DIR` (network), `MINIDECK_TEST_SUDO_USER` and `MINIDECK_TEST_SUDO_PASSWORD` (sudo), `MINIDECK_TEST_DOCKER=1` (compose apps), `MINIDECK_TEST_CADDY` (a caddy binary, for app addresses) and `MINIDECK_TEST_SYSTEMD_USER=1` (plain apps, where `systemctl --user` works). |
