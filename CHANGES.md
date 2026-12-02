# MiniDeck changes

The newest version is at the top. MiniDeck shows its notes before you update.

## 2026.12.02.3
- Apps page (Menu > Apps): add your own projects from GitHub, public or private, and deploy them from your phone. Docker Compose projects and plain apps (run as a background service) both work.
- Each deploy shows its output live, refuses to overwrite files edited on the mini PC, and tells you if the app stops right after starting. Earlier versions can be rolled back to in one tap.
- Start, stop, restart and logs for each app.
- App addresses: apps with a port get https://NAME.yourname.duckdns.org:8444, reachable only from your own devices, with a certificate that renews itself. Set up once from the Apps page.

## 2026.12.02.2
- New navigation: the section name is at the top with a Menu button, replacing the cramped bottom bar.
- One Updates card checks MiniDeck and Ubuntu together, lists waiting Ubuntu packages, installs them with the progress shown in the card, and says when a restart is needed.
- The separate "Check for updates" and "Install updates" quick actions are gone; the Updates card replaces them.
- On the Command page, Clear sits next to your recent commands.

## 2026.12.02.1
- Email alerts through your Gmail: disk almost full, a service stopping or coming back, a new device on your network, repeated wrong sign-ins, the mini PC restarting, and the HTTPS certificate nearing expiry. Set them up on the Overview tab under Alerts.

## 2026.12.02
- Updates from your phone: Overview > MiniDeck > Check for updates.
- The Command tab is rebuilt: output appears live, a Stop button, `cd` that sticks between commands, one-tap recent commands, and up to 30 minutes per command.
- sudo works in the Command tab: it asks for your Ubuntu password and remembers it in the open page for 5 minutes, never saved.
- Quick actions show their output live in the Command tab.
- You stay signed in when MiniDeck restarts after an update or a reboot.
- If your phone locks or you switch apps while a command runs, it keeps going and the output is still there when you come back.
