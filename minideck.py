#!/usr/bin/env python3
"""MiniDeck: a small web control panel for a Linux box. Standard library only."""

import argparse
import base64
import codecs
import email.message
import getpass
import hashlib
import hmac
import ipaddress
import json
import os
import pwd
import re
import secrets
import shlex
import select
import shutil
import signal
import smtplib
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse
from urllib.request import urlopen

APP_DIR = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(APP_DIR, "web")


def read_version():
    try:
        with open(os.path.join(APP_DIR, "VERSION")) as f:
            return f.read().strip() or "unknown"
    except OSError:
        return "unknown"


VERSION = read_version()
SESSION_TTL = 30 * 24 * 3600
MAX_OUTPUT = 64 * 1024
PBKDF2_ITERATIONS = 200_000
UNIT_RE = re.compile(r"^[A-Za-z0-9@._:\-]+$")
CONTAINER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]*$")
AUTH_ID_RE = re.compile(r"hskey-authreq-[A-Za-z0-9_\-]+")
NODE_NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9\-]{0,61}[a-z0-9])?$")
STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/manifest+json",
    ".png": "image/png",
    ".svg": "image/svg+xml",
}

DEFAULT_CONFIG = {
    "bind": "0.0.0.0",
    "port": 8765,
    # Loopback plus the private network's address ranges. Requests from anywhere else,
    # including your home LAN, are refused before authentication.
    "allowed_networks": ["127.0.0.0/8", "100.64.0.0/10"],
    # {"command": ["headscale"], "user": "<headscale user name>", "server_url": "https://..."}
    "headscale": None,
    "password_hash": "",
    # Base32 key for 6-digit sign-in codes (2FA). Empty means 2FA is off.
    "totp_secret": "",
    "services": [],
    "file_roots": [],
    "actions": [],
    "allow_shell": True,
    # Stopping these would cut off remote access to MiniDeck itself, so only restart is allowed.
    "protected_services": ["headscale", "tailscaled"],
    # Every sign-in and action, one JSON object per line.
    "activity_log": "/var/lib/minideck/activity.log",
    "sessions_file": "/var/lib/minideck/sessions.json",
    # Where updates come from: {"repo": "owner/name", "branch": "..."}. Written by the installer.
    "update_source": None,
    "update_status_file": "/var/lib/minideck/update-status.json",
    "remote": {"rustdesk": False},
    # Email alerts through Gmail. "off" lists the alert kinds (see ALERT_KINDS) turned off.
    "alerts": {"email": "", "app_password": "", "disk_percent": 90, "off": []},
    "alerts_state_file": "/var/lib/minideck/alerts-state.json",
    # Your own projects, deployed from GitHub on the Apps page. See APP_FIELDS for each entry.
    "apps": [],
    # Deploy keys and deploy history.
    "apps_dir": "/var/lib/minideck/apps",
    # The HTTPS proxy that gives apps an address (Caddy, set up by the installer).
    "apps_proxy": {
        "domain_file": "/etc/caddy/minideck-apps-domain",
        "caddy_file": "/etc/caddy/minideck-apps.caddy",
        "cert": "/etc/caddy/certs/apps.crt",
        "key": "/etc/caddy/certs/apps.key",
        "port": 8444,
        "bind": None,                     # None: the mini PC's private network address
        "reload": ["sudo", "-n", "systemctl", "reload", "caddy"],
    },
}


def hash_password(password, salt=None, iterations=PBKDF2_ITERATIONS):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), iterations).hex()
    return f"pbkdf2_sha256${iterations}${salt}${digest}"


def verify_password(password, stored):
    try:
        algo, iterations, salt, digest = stored.split("$")
    except ValueError:
        return False
    if algo != "pbkdf2_sha256":
        return False
    candidate = hash_password(password, salt, int(iterations)).split("$")[3]
    return hmac.compare_digest(candidate, digest)


TOTP_STEP = 30


def totp(secret_b32, counter, digits=6):
    """RFC 6238 code (HMAC-SHA1) for one 30-second time step."""
    key = base64.b32decode(secret_b32.upper() + "=" * (-len(secret_b32) % 8))
    mac = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = mac[-1] & 0x0F
    value = (struct.unpack(">I", mac[offset:offset + 4])[0] & 0x7FFFFFFF) % 10 ** digits
    return str(value).zfill(digits)


def totp_match(secret_b32, code, now=None):
    """Return the time step the code belongs to, allowing 30 seconds of clock drift either way."""
    code = (code or "").replace(" ", "")
    if len(code) != 6 or not code.isdigit():
        return None
    current = int((time.time() if now is None else now) // TOTP_STEP)
    for counter in (current - 1, current, current + 1):
        if hmac.compare_digest(totp(secret_b32, counter), code):
            return counter
    return None


def update_config(path, **changes):
    with open(path) as f:
        raw = json.load(f)
    raw.update(changes)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(raw, f, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def load_config(path):
    with open(path) as f:
        cfg = {**DEFAULT_CONFIG, **json.load(f)}
    cfg["file_roots"] = [os.path.realpath(os.path.expanduser(r)) for r in cfg["file_roots"]]
    return cfg


def run(cmd, timeout=15, cwd=None, env=None):
    """Run argv, return (exit code, combined output truncated to MAX_OUTPUT)."""
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout, cwd=cwd,
                           env=None if env is None else {**os.environ, **env})
    except FileNotFoundError:
        return 127, f"{cmd[0]}: not found"
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout}s"
    out = (p.stdout + p.stderr).decode(errors="replace")
    if len(out) > MAX_OUTPUT:
        out = out[-MAX_OUTPUT:]
    return p.returncode, out


# ---------- system readings ----------

def read_cpu_times():
    with open("/proc/stat") as f:
        fields = [int(x) for x in f.readline().split()[1:]]
    idle = fields[3] + (fields[4] if len(fields) > 4 else 0)
    return idle, sum(fields)


def cpu_percent(interval=0.25):
    idle1, total1 = read_cpu_times()
    time.sleep(interval)
    idle2, total2 = read_cpu_times()
    dt = total2 - total1
    return round(100.0 * (1 - (idle2 - idle1) / dt), 1) if dt else 0.0


def memory():
    info = {}
    with open("/proc/meminfo") as f:
        for line in f:
            key, val = line.split(":", 1)
            info[key] = int(val.split()[0]) * 1024
    total, avail = info["MemTotal"], info.get("MemAvailable", info["MemFree"])
    return {"total": total, "used": total - avail}


def disks():
    seen, result = set(), []
    with open("/proc/mounts") as f:
        for line in f:
            dev, mount, _fstype, opts = line.split()[:4]
            if not dev.startswith("/dev/") or dev.startswith("/dev/loop") or dev in seen:
                continue
            if "ro" in opts.split(","):
                continue
            seen.add(dev)
            # /proc/mounts escapes spaces as \040
            mount = mount.replace("\\040", " ")
            try:
                st = os.statvfs(mount)
            except OSError:
                continue
            total = st.f_blocks * st.f_frsize
            # Skips /boot/efi and similar small partitions that are always near-full by design.
            if total < 2 * 1024 ** 3:
                continue
            result.append({"mount": mount, "total": total,
                           "used": total - st.f_bavail * st.f_frsize})
    return result


def temperatures():
    temps = []
    base = "/sys/class/thermal"
    if not os.path.isdir(base):
        return temps
    for zone in sorted(os.listdir(base)):
        if not zone.startswith("thermal_zone"):
            continue
        try:
            with open(f"{base}/{zone}/temp") as f:
                value = int(f.read().strip()) / 1000
            with open(f"{base}/{zone}/type") as f:
                label = f.read().strip()
        except (OSError, ValueError):
            continue
        temps.append({"label": label, "celsius": round(value, 1)})
    return temps


def os_name():
    try:
        with open("/etc/os-release") as f:
            for line in f:
                if line.startswith("PRETTY_NAME="):
                    return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return os.uname().sysname


_ts_cache = {"at": 0.0, "ip": ""}


def tailscale_ip():
    # The CLI call takes ~50ms; status is polled every few seconds, so cache it.
    if time.time() - _ts_cache["at"] > 60:
        code, out = run(["tailscale", "ip", "-4"], timeout=3)
        _ts_cache["ip"] = out.strip().splitlines()[0] if code == 0 and out.strip() else ""
        _ts_cache["at"] = time.time()
    return _ts_cache["ip"]


def status(cfg):
    with open("/proc/uptime") as f:
        uptime = float(f.read().split()[0])
    return {
        "hostname": socket.gethostname(),
        "os": os_name(),
        "kernel": os.uname().release,
        "uptime": int(uptime),
        "load": [round(x, 2) for x in os.getloadavg()],
        "cpu_count": os.cpu_count(),
        "cpu": cpu_percent(),
        "memory": memory(),
        "disks": disks(),
        "temps": temperatures(),
        "tailscale_ip": tailscale_ip(),
        "remote": cfg["remote"],
    }


def processes(limit=8):
    code, out = run(["ps", "-eo", "pid,user,pcpu,pmem,comm", "--sort=-pcpu", "--no-headers"])
    if code != 0:
        raise ApiError(500, out)
    rows = []
    for line in out.splitlines()[:limit]:
        pid, user, cpu, mem, comm = line.split(None, 4)
        rows.append({"pid": int(pid), "user": user, "cpu": float(cpu),
                     "mem": float(mem), "command": comm})
    return rows


def service_states(names, protected=()):
    result = []
    for name in names:
        code, out = run(["systemctl", "show", name,
                         "-p", "ActiveState", "-p", "SubState", "-p", "Description",
                         "-p", "LoadState"])
        props = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        result.append({
            "name": name,
            "description": props.get("Description", ""),
            "active": props.get("ActiveState", "unknown"),
            "sub": props.get("SubState", ""),
            "loaded": props.get("LoadState", "") == "loaded",
            "protected": name in protected,
        })
    return result


def docker_containers():
    if not shutil.which("docker"):
        return None
    code, out = run(["sudo", "-n", "docker", "ps", "-a", "--format", "{{json .}}"])
    if code != 0:
        return {"error": out.strip()}
    containers = []
    for line in out.splitlines():
        c = json.loads(line)
        containers.append({"name": c["Names"], "image": c["Image"],
                           "state": c["State"], "status": c["Status"]})
    return containers


def headscale_config(cfg):
    if not cfg["headscale"]:
        raise ApiError(404, "the private network is not set up on this machine")
    return cfg["headscale"]


def headscale(cfg, *args):
    """Run a headscale CLI command and return its parsed JSON output."""
    code, out = run([*headscale_config(cfg)["command"], *args, "-o", "json"], timeout=30)
    if code != 0:
        raise ApiError(502, f"headscale: {out.strip()}")
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        raise ApiError(502, f"headscale returned unexpected output: {out.strip()[:300]}")


def headscale_user_id(cfg):
    name = headscale_config(cfg)["user"]
    for user in headscale(cfg, "users", "list"):
        if user["name"] == name:
            return user["id"]
    raise ApiError(502, f"headscale user {name!r} does not exist")


def network_nodes(cfg):
    nodes = []
    for n in headscale(cfg, "nodes", "list") or []:
        nodes.append({
            "id": n["id"],
            "name": n.get("given_name") or n["name"],
            "ips": n.get("ip_addresses", []),
            # headscale's JSON omits false booleans, so a missing "online" means offline.
            "online": bool(n.get("online", False)),
            "last_seen": n.get("last_seen", {}).get("seconds"),
        })
    nodes.sort(key=lambda x: (not x["online"], x["name"]))
    return nodes


ACTIVITY_MAX_BYTES = 5 * 1024 * 1024
RUSTDESK_LOG_RE = re.compile(r"minideck-rustdesk: .*?\bSRC=(\S+)")


class DeviceNames:
    """Maps private-network addresses to device names, refreshed from headscale at most every 30 seconds."""

    def __init__(self, cfg):
        self.cfg = cfg
        self._lock = threading.Lock()
        self._names = {}
        self._fetched = 0.0

    def name(self, ip):
        if ip.startswith("127."):
            return "this mini PC"
        with self._lock:
            if self.cfg["headscale"] and time.time() - self._fetched > 30:
                self._fetched = time.time()
                try:
                    self._names = {addr: n["name"] for n in network_nodes(self.cfg) for addr in n["ips"]}
                except ApiError:
                    pass
            return self._names.get(ip, ip)


class ActivityLog:
    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()

    def add(self, who, ip, event):
        line = json.dumps({"time": int(time.time()), "who": who, "ip": ip, "event": event}) + "\n"
        with self._lock:
            try:
                if os.path.exists(self.path) and os.path.getsize(self.path) > ACTIVITY_MAX_BYTES:
                    os.replace(self.path, self.path + ".1")
                with open(self.path, "a") as f:
                    f.write(line)
            except OSError as e:
                # Never lock you out over a logging problem; report it to the system journal instead.
                sys.stderr.write(f"activity log write failed ({e}): {line}")

    def recent(self, limit):
        try:
            with open(self.path) as f:
                lines = f.readlines()[-limit:]
        except FileNotFoundError:
            return []
        return [json.loads(line) for line in lines if line.strip()]


def rustdesk_connections(limit, names):
    """New RustDesk connections, from the firewall's kernel log lines (all boots, newest last)."""
    code, out = run(["sudo", "-n", "journalctl", "_TRANSPORT=kernel", "--grep", "minideck-rustdesk",
                     "-o", "json", "-n", str(limit), "--no-pager"], timeout=20)
    if code != 0:
        return []
    return parse_rustdesk_journal(out, names)


def parse_rustdesk_journal(text, names):
    entries = []
    for line in text.splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        match = RUSTDESK_LOG_RE.search(str(rec.get("MESSAGE", "")))
        if not match:
            continue
        ip = match.group(1)
        entries.append({"time": int(rec["__REALTIME_TIMESTAMP"]) // 1_000_000, "who": names.name(ip),
                        "ip": ip, "event": "Connected to the screen (RustDesk)"})
    return entries


# ---------- commands (jobs) ----------
#
# Each command runs on its own, independent of any web request, and its output is kept in memory.
# The page streams the output and can reconnect from where it left off, so locking a phone or
# switching apps doesn't stop or lose a long command.

JOB_MAX_TEXT = 1_000_000          # characters of output kept per command (the newest)
JOB_KEEP = 30                     # finished commands kept for the console
JOB_MAX_RUNNING = 4
JOB_TIMEOUT = 30 * 60
SUDO_WRONG_RE = re.compile(r"incorrect password attempt|Sorry, try again")
SUDO_NEEDS_RE = re.compile(r"sudo: (a terminal is required|a password is required)")

# $1: file to record the final working folder in, $2: the command. The EXIT trap also runs when the
# command calls `exit`. With a password, `sudo` gets it from an askpass helper instead of a terminal.
JOB_WRAPPER = r'''
__md_cwd_file="$1"
trap 'printf "%s" "$PWD" > "$__md_cwd_file"' EXIT
if [ -n "${SUDO_ASKPASS:-}" ]; then sudo() { command sudo -A "$@"; }; fi
eval "$2"
'''


class Job:
    def __init__(self, job_id, label, cmd, cwd, timeout, password=None, on_end=None):
        self.id = job_id
        self.on_end = on_end
        self.label = label
        self.cmd = cmd
        self.cwd = cwd
        self.cwd_end = cwd
        self.timeout = timeout
        self.with_password = bool(password)
        self.started = time.time()
        self.ended = None
        self.code = None
        self.status = "running"            # running, done, stopped, timed_out
        self.cond = threading.Condition()
        self.text = ""
        self.base = 0                      # absolute offset of self.text[0]
        self._stop_requested = None
        self.tmp = tempfile.mkdtemp(prefix="minideck-job-")
        env = {k: v for k, v in os.environ.items() if k != "SUDO_ASKPASS"}
        if password:
            pw_file = os.path.join(self.tmp, "pw")
            fd = os.open(pw_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(password + "\n")
            askpass = os.path.join(self.tmp, "askpass")
            with open(askpass, "w") as f:
                f.write('#!/bin/sh\ncat "$(dirname "$0")/pw"\n')
            os.chmod(askpass, 0o700)
            env["SUDO_ASKPASS"] = askpass
        self.cwd_file = os.path.join(self.tmp, "cwd")
        self.proc = subprocess.Popen(
            ["/bin/bash", "-c", JOB_WRAPPER, "minideck", self.cwd_file, cmd],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            cwd=cwd, env=env, start_new_session=True)
        threading.Thread(target=self._pump, daemon=True).start()

    def _append(self, s):
        with self.cond:
            self.text += s
            if len(self.text) > JOB_MAX_TEXT:
                cut = len(self.text) - JOB_MAX_TEXT
                self.text = self.text[cut:]
                self.base += cut
            self.cond.notify_all()

    def _pump(self):
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        fd = self.proc.stdout.fileno()
        deadline = self.started + self.timeout
        try:
            while True:
                ready, _, _ = select.select([fd], [], [], 1.0)
                if ready:
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        break
                    self._append(decoder.decode(chunk))
                elif time.time() > deadline and self._stop_requested is None:
                    self.stop("timed_out")
            self._append(decoder.decode(b"", final=True))
        except Exception as e:  # keep going: the command's result must still be recorded
            self._append(f"\n[MiniDeck stopped reading this command's output: {e}]\n")
            self.stop()
        finally:
            code = self.proc.wait()
            self.proc.stdout.close()
            try:
                with open(self.cwd_file) as f:
                    self.cwd_end = f.read() or self.cwd
            except OSError:
                pass
            shutil.rmtree(self.tmp, ignore_errors=True)
        status = self._stop_requested or "done"
        self.code = code
        self.ended = time.time()
        if self.on_end:
            # Before the end is announced, so whoever is following sees what it recorded.
            try:
                self.on_end(self, status)
            except Exception as e:  # the command itself is over; its result must still be shown
                self._append(f"\n[MiniDeck couldn't record this command's result: {e}]\n")
        with self.cond:
            self.status = status
            self.cond.notify_all()

    def stop(self, reason="stopped"):
        if self.status != "running" or self._stop_requested:
            return
        self._stop_requested = reason
        try:
            os.killpg(self.proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            return

        def force():
            time.sleep(3)
            if self.proc.poll() is None:
                try:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
        threading.Thread(target=force, daemon=True).start()

    def read_from(self, offset, wait):
        """Output from an absolute offset; waits up to `wait` seconds for more while running."""
        with self.cond:
            end = self.base + len(self.text)
            if offset >= end and self.status == "running":
                self.cond.wait(wait)
                end = self.base + len(self.text)
            start = max(offset, self.base)
            return start, self.text[start - self.base:], self.status != "running"

    def summary(self):
        with self.cond:
            text = self.text
            return {
                "id": self.id, "label": self.label, "cmd": self.cmd, "cwd": self.cwd, "cwd_end": self.cwd_end,
                "status": self.status, "code": self.code, "started": self.started, "ended": self.ended,
                "with_password": self.with_password, "size": self.base + len(text),
                # Only meaningful once finished: sudo rejected the password, or wanted one and had none.
                "sudo_wrong_password": self.status != "running" and self.with_password
                and bool(SUDO_WRONG_RE.search(text)),
                "sudo_needs_password": self.status != "running" and not self.with_password
                and bool(SUDO_NEEDS_RE.search(text)),
            }


class Jobs:
    def __init__(self):
        self._lock = threading.Lock()
        self._jobs = {}

    def start(self, label, cmd, cwd, timeout, password=None, on_end=None):
        with self._lock:
            running = sum(1 for j in self._jobs.values() if j.status == "running")
            if running >= JOB_MAX_RUNNING:
                raise ApiError(429, f"{running} commands are already running; stop one first")
            job = Job(secrets.token_hex(8), label, cmd, cwd, timeout, password, on_end)
            self._jobs[job.id] = job
            finished = sorted((j for j in self._jobs.values() if j.status != "running"), key=lambda j: j.started)
            for old in finished[:max(0, len(finished) - JOB_KEEP)]:
                del self._jobs[old.id]
            return job

    def get(self, job_id):
        job = self._jobs.get(job_id)
        if job is None:
            raise ApiError(404, "that command is no longer kept; run it again")
        return job

    def all(self):
        return sorted(self._jobs.values(), key=lambda j: j.started)


# ---------- updates ----------

REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
BRANCH_RE = re.compile(r"[A-Za-z0-9_./-]+")
RAW_BASE = "https://raw.githubusercontent.com"
_latest_cache = {"at": 0.0, "key": None, "value": None}


def update_source(cfg):
    src = cfg["update_source"]
    if not src or not REPO_RE.fullmatch(src.get("repo", "")) or not BRANCH_RE.fullmatch(src.get("branch", "")) \
            or ".." in src["branch"]:
        raise ApiError(404, "updates aren't set up; install MiniDeck with the one-line command once")
    return src


def version_key(v):
    """'2026.12.02' or '2026.12.02.1' -> comparable tuple; anything else sorts lowest."""
    try:
        return tuple(int(p) for p in v.split("."))
    except ValueError:
        return ()


def latest_release(cfg):
    """Newest version and its notes on the update branch (cached for 5 minutes)."""
    src = update_source(cfg)
    key = (src["repo"], src["branch"])
    if _latest_cache["key"] == key and time.time() - _latest_cache["at"] < 300:
        return _latest_cache["value"]
    base = f"{RAW_BASE}/{src['repo']}/{src['branch']}"
    try:
        with urlopen(f"{base}/VERSION", timeout=10) as r:
            latest = r.read(100).decode().strip()
        with urlopen(f"{base}/CHANGES.md", timeout=10) as r:
            changes = r.read(200_000).decode(errors="replace")
    except OSError as e:
        raise ApiError(502, f"couldn't reach GitHub to check for updates ({e})")
    # The notes for the newest version: the first "## " section of CHANGES.md.
    sections = re.split(r"(?m)^## ", changes)
    notes = sections[1].split("\n", 1)[1].strip() if len(sections) > 1 and "\n" in sections[1] else ""
    value = {"latest": latest, "notes": notes}
    _latest_cache.update(at=time.time(), key=key, value=value)
    return value


def update_command(src, user):
    """Runs get.sh --update as its own systemd unit, so it keeps going while it restarts MiniDeck."""
    inner = 'curl -fsSL "https://raw.githubusercontent.com/$MINIDECK_REPO/$MINIDECK_BRANCH/get.sh" | bash -s -- --update'
    return " ".join([
        "sudo", "systemd-run", "--unit=minideck-update", "--collect", "--quiet",
        shlex.quote(f"--setenv=MINIDECK_USER={user}"),
        shlex.quote(f"--setenv=MINIDECK_REPO={src['repo']}"),
        shlex.quote(f"--setenv=MINIDECK_BRANCH={src['branch']}"),
        "/bin/bash", "-c", shlex.quote(inner),
    ]) + " && echo 'Update started. MiniDeck will restart in a minute or two.'"


# Ubuntu's own updates. The install runs apt-get through the installer's sudo rule.
OS_UPGRADE_CMD = ("sudo -n apt-get update -qq && "
                  "sudo -n apt-get -y -o Dpkg::Options::=--force-confold upgrade")
APT_INST_RE = re.compile(r"^Inst (\S+) (?:\[[^\]]*\] )?\((\S+)", re.M)
REBOOT_REQUIRED_FILE = "/var/run/reboot-required"


def apt_upgrades():
    """What `apt-get upgrade` would install: [(package, new version)]. Simulated, so no root needed."""
    code, out = run(["apt-get", "-s", "upgrade"], timeout=120)
    if code != 0:
        raise ApiError(502, f"apt-get couldn't list updates: {out.strip()[-300:]}")
    return APT_INST_RE.findall(out)


def read_update_status(cfg):
    try:
        with open(cfg["update_status_file"]) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


# ---------- apps ----------
APP_NAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?")
COMMIT_RE = re.compile(r"[0-9a-f]{40}")
# GitHub's published Ed25519 host key (fingerprint SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU).
# Pinned so a private repo can only be pulled from the real GitHub.
GITHUB_KNOWN_HOSTS = "github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl\n"
DOCKER = ["sudo", "-n", "docker"]
APP_HISTORY_KEEP = 10
APP_KINDS = ("compose", "service")


def app_unit(app):
    return f"minideck-app-{app['name']}.service"


def user_systemctl(*args):
    return ["systemctl", "--user", *args]


USER_ENV = {"XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}"}


def repo_url(app):
    if app["private"]:
        return f"git@github.com:{app['repo']}.git"
    return f"https://github.com/{app['repo']}.git"


def app_key_path(cfg, name):
    return os.path.join(cfg["apps_dir"], name, "deploy_key")


def git_ssh_command(cfg, name):
    known_hosts = os.path.join(cfg["apps_dir"], "known_hosts")
    os.makedirs(cfg["apps_dir"], mode=0o700, exist_ok=True)
    with open(known_hosts, "w") as f:
        f.write(GITHUB_KNOWN_HOSTS)
    return shlex.join(["ssh", "-i", app_key_path(cfg, name), "-o", "IdentitiesOnly=yes",
                       "-o", f"UserKnownHostsFile={known_hosts}", "-o", "StrictHostKeyChecking=yes",
                       "-o", "BatchMode=yes"])


def make_deploy_key(cfg, name):
    path = app_key_path(cfg, name)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    if not os.path.exists(path):
        code, out = run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"minideck-{name}", "-f", path])
        if code != 0:
            raise ApiError(500, f"couldn't create a deploy key: {out.strip()}")
    with open(path + ".pub") as f:
        return f.read().strip()


def read_history(cfg, name):
    try:
        with open(os.path.join(cfg["apps_dir"], name, "history.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def add_history(cfg, name, entry):
    folder = os.path.join(cfg["apps_dir"], name)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    history = ([entry] + read_history(cfg, name))[:APP_HISTORY_KEEP]
    tmp = os.path.join(folder, "history.json.tmp")
    with open(tmp, "w") as f:
        json.dump(history, f)
    os.replace(tmp, os.path.join(folder, "history.json"))


def git_head(directory):
    code, out = run(["git", "-C", directory, "log", "-1", "--format=%H%x00%s%x00%ct"])
    if code != 0:
        return None
    sha, subject, when = out.strip().split("\0")
    return {"commit": sha, "subject": subject, "time": int(when)}


def deploy_script(cfg, app, commit=None):
    """The bash that pulls the app's code from GitHub and (re)starts it."""
    q = shlex.quote
    d, branch = app["dir"], app["branch"]
    lines = ["set -euo pipefail", "export GIT_TERMINAL_PROMPT=0"]
    if app["private"]:
        lines.append(f"export GIT_SSH_COMMAND={q(git_ssh_command(cfg, app['name']))}")
    url = repo_url(app)
    lines += [
        f"if [ ! -e {q(d)}/.git ]; then",
        f"  if [ -n \"$(ls -A {q(d)} 2>/dev/null)\" ]; then",
        f"    echo {q(d + ' already has files but is not a copy of ' + app['repo'] + '. Pick an empty or new folder.')} >&2",
        "    exit 1",
        "  fi",
        f"  echo {q('Downloading ' + app['repo'] + ' for the first time...')}",
        f"  git clone --quiet --branch {q(branch)} {q(url)} {q(d)}",
        "fi",
        f"cd {q(d)}",
        "if [ -n \"$(git status --porcelain --untracked-files=no)\" ]; then",
        "  echo 'These files were changed on the mini PC and would be overwritten:' >&2",
        "  git status --short --untracked-files=no >&2",
        "  echo 'Commit and push the changes from the mini PC, or undo them with git checkout -- FILE.' >&2",
        "  exit 1",
        "fi",
        f"git remote set-url origin {q(url)}",
        f"git fetch --quiet origin {q(branch)}",
        f"git checkout --quiet --detach {q(commit) if commit else 'FETCH_HEAD'}",
        "echo \"Code: $(git log -1 --format='%h %s')\"",
    ]
    if app["kind"] == "compose":
        compose = shlex.join([*DOCKER, "compose", "--project-directory", d])
        lines += [
            "echo 'Building and starting the containers...'",
            f"{compose} up -d --build --remove-orphans",
            "sleep 5",
            f"broken=$({compose} ps -a --format '{{{{.Name}}}} {{{{.State}}}} {{{{.ExitCode}}}}' "
            "| awk '$2 == \"restarting\" || ($2 == \"exited\" && $3 != 0) {print $1}')",
            "if [ -n \"$broken\" ]; then",
            "  echo \"These containers aren't staying up: $broken\" >&2",
            f"  {compose} logs --no-color --tail 40 >&2",
            "  exit 1",
            "fi",
        ]
    else:
        if app["build"]:
            lines += ["echo 'Building...'", app["build"]]
        unit = q(app_unit(app))
        ctl = shlex.join(user_systemctl())
        lines += [
            f"export XDG_RUNTIME_DIR={q(USER_ENV['XDG_RUNTIME_DIR'])}",
            f"{ctl} daemon-reload",
            f"{ctl} enable --quiet {unit}",
            f"{ctl} restart {unit}",
            "sleep 3",
            f"if ! {ctl} is-active --quiet {unit}; then",
            "  echo 'The app stopped right after starting. Its last lines:' >&2",
            f"  journalctl --user -u {unit} -n 40 --no-pager >&2",
            "  exit 1",
            "fi",
        ]
    lines.append("echo 'Deployed.'")
    return "\n".join(lines)


def write_service_unit(app):
    """A systemd user service that runs the app's start command in its folder."""
    unit_dir = os.path.expanduser("~/.config/systemd/user")
    os.makedirs(unit_dir, exist_ok=True)
    launcher = os.path.join(unit_dir, f"minideck-app-{app['name']}.sh")
    with open(launcher, "w") as f:
        f.write(f"#!/bin/bash\n# Written by MiniDeck for the app {app['name']}.\n"
                f"cd {shlex.quote(app['dir'])} || exit 1\nexec {app['start']}\n")
    os.chmod(launcher, 0o700)
    with open(os.path.join(unit_dir, app_unit(app)), "w") as f:
        f.write(f"""# Written by MiniDeck for the app {app['name']}.
[Unit]
Description={app['name']} (MiniDeck app)

[Service]
ExecStart=/bin/bash {launcher}
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
""")


def remove_service_unit(app):
    run(user_systemctl("disable", "--now", app_unit(app)), timeout=60, env=USER_ENV)
    unit_dir = os.path.expanduser("~/.config/systemd/user")
    for name in (app_unit(app), f"minideck-app-{app['name']}.sh"):
        try:
            os.remove(os.path.join(unit_dir, name))
        except FileNotFoundError:
            pass
    run(user_systemctl("daemon-reload"), env=USER_ENV)


def app_state(app):
    """running, stopped, partly running, failed, or not deployed."""
    if not os.path.isdir(app["dir"]):
        return "not deployed"
    if app["kind"] == "service":
        _, out = run(user_systemctl("is-active", app_unit(app)), env=USER_ENV)
        return {"active": "running", "failed": "failed", "activating": "starting"}.get(out.strip(), "stopped")
    code, out = run([*DOCKER, "compose", "--project-directory", app["dir"], "ps", "-a", "--format", "json"],
                    timeout=30)
    if code != 0:
        return "unknown"
    out = out.strip()
    # Older Compose prints one JSON array, newer prints one object per line.
    items = json.loads(out) if out.startswith("[") else [json.loads(line) for line in out.splitlines() if line]
    states = [c.get("State") for c in items]
    if not states:
        return "stopped"
    running = states.count("running")
    if running == len(states):
        return "running"
    if "restarting" in states:
        return "failed"
    return "partly running" if running else "stopped"


def proxy_domain(cfg):
    try:
        with open(cfg["apps_proxy"]["domain_file"]) as f:
            return f.read().strip() or None
    except OSError:
        return None


def app_address(cfg, app, domain):
    if not (domain and app.get("port")):
        return None
    return f"https://{app['name']}.{domain}:{cfg['apps_proxy']['port']}"


def proxy_config(cfg, domain):
    p = cfg["apps_proxy"]
    bind = p["bind"] or tailscale_ip()
    parts = ["# Written by MiniDeck from its Apps page. Changes here are overwritten.\n"]
    for app in cfg["apps"]:
        if app.get("port"):
            parts.append(f"{app_address(cfg, app, domain)} {{\n\tbind {bind}\n\ttls {p['cert']} {p['key']}\n"
                         f"\treverse_proxy 127.0.0.1:{app['port']}\n}}\n")
    return "\n".join(parts)


def apply_proxy(cfg):
    """Rewrites the proxy's site list and reloads it; returns an error message or ""."""
    domain = proxy_domain(cfg)
    if not domain:
        return ""
    text = proxy_config(cfg, domain)
    path = cfg["apps_proxy"]["caddy_file"]
    try:
        with open(path) as f:
            if f.read() == text:
                return ""
    except FileNotFoundError:
        pass
    try:
        with open(path, "w") as f:
            f.write(text)
    except OSError as e:
        return f"couldn't write {path} ({e.strerror}); run the one-line install command again"
    code, out = run(cfg["apps_proxy"]["reload"], timeout=60)
    return "" if code == 0 else f"the proxy didn't accept the new addresses: {out.strip()[-500:]}"


def apps_domain_command(name):
    return f"sudo /usr/local/sbin/minideck-apps-domain {shlex.quote(name)}"


def clean_app(body, cfg, existing=None):
    """Validates an app from the Apps page form; returns the entry to save."""
    name = existing["name"] if existing else str(body.get("name", "")).strip().lower()
    if not APP_NAME_RE.fullmatch(name):
        raise ApiError(400, "name: lowercase letters, numbers and dashes, up to 32 (it becomes part of the address)")
    if not existing and any(a["name"] == name for a in cfg["apps"]):
        raise ApiError(409, f"there's already an app called {name}")
    home = os.path.realpath(os.path.expanduser("~"))
    folder = os.path.realpath(os.path.expanduser(str(body.get("dir", "")).strip() or f"~/apps/{name}"))
    if not folder.startswith(home + os.sep):
        raise ApiError(400, f"the folder must be inside your home folder ({home})")
    repo = str(body.get("repo", "")).strip().removeprefix("https://github.com/").removesuffix(".git").strip("/")
    if repo and not REPO_RE.fullmatch(repo):
        raise ApiError(400, "GitHub repo: owner/name, like RyzeR0it/mailvault")
    branch = str(body.get("branch", "")).strip() or "main"
    if not BRANCH_RE.fullmatch(branch) or ".." in branch:
        raise ApiError(400, "that branch name isn't valid")
    kind = body.get("kind", "compose")
    if kind not in APP_KINDS:
        raise ApiError(400, "kind must be compose or service")
    start = str(body.get("start", "")).strip()
    build = str(body.get("build", "")).strip()
    if "\n" in start or "\n" in build:
        raise ApiError(400, "start and build commands go on one line (join steps with &&)")
    if kind == "service" and not start:
        raise ApiError(400, "a plain app needs a start command, like python3 app.py")
    port = body.get("port") or None
    if port is not None:
        try:
            port = int(port)
        except (TypeError, ValueError):
            raise ApiError(400, "port must be a number")
        if not 1024 <= port <= 65535 or port in (cfg["port"], cfg["apps_proxy"]["port"]):
            raise ApiError(400, "port must be between 1024 and 65535, and not MiniDeck's own")
        if any(a["port"] == port and a["name"] != name for a in cfg["apps"]):
            raise ApiError(409, "another app already uses that port")
    return {"name": name, "dir": folder, "repo": repo, "branch": branch, "private": bool(body.get("private")) and bool(repo),
            "kind": kind, "start": start if kind == "service" else "", "build": build if kind == "service" else "",
            "port": port}


class ApiError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def resolve_in_roots(path, roots):
    real = os.path.realpath(path)
    for root in roots:
        if real == root or real.startswith(root + os.sep):
            return real
    raise ApiError(403, "path is outside the allowed folders")


def safe_filename(name):
    if not name or name in (".", "..") or "/" in name or "\0" in name:
        raise ApiError(400, "invalid file name")
    return name


# ---------- HTTP ----------

class Sessions:
    """Signed-in sessions, saved to disk so restarts (updates, reboots) don't sign you out.

    Only a SHA-256 hash of each session key is stored, so the file can't be used to sign in.
    """

    def __init__(self, path=None):
        self.path = path
        self._lock = threading.Lock()
        self._tokens = {}          # sha256(token) -> expiry
        self._failures = []
        self._last_code_step = -1
        if path:
            try:
                with open(path) as f:
                    saved = json.load(f)
                now = time.time()
                self._tokens = {h: exp for h, exp in saved.get("sessions", {}).items() if exp > now}
                self._last_code_step = saved.get("last_code_step", -1)
            except (OSError, ValueError):
                pass

    @staticmethod
    def _key(token):
        return hashlib.sha256(token.encode()).hexdigest()

    def _save(self):
        """Called with the lock held."""
        if not self.path:
            return
        try:
            tmp = self.path + ".tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump({"sessions": self._tokens, "last_code_step": self._last_code_step}, f)
            os.replace(tmp, self.path)
        except OSError as e:
            sys.stderr.write(f"could not save sessions ({e}); sign-ins last until MiniDeck restarts\n")

    def create(self):
        token = secrets.token_urlsafe(32)
        with self._lock:
            now = time.time()
            self._tokens = {h: exp for h, exp in self._tokens.items() if exp > now}
            self._tokens[self._key(token)] = now + SESSION_TTL
            self._save()
        return token

    def valid(self, token):
        if not token:
            return False
        key = self._key(token)
        with self._lock:
            expiry = self._tokens.get(key)
            if expiry and expiry > time.time():
                return True
            if self._tokens.pop(key, None) is not None:
                self._save()
            return False

    def revoke(self, token):
        with self._lock:
            if self._tokens.pop(self._key(token), None) is not None:
                self._save()

    def login_blocked(self):
        cutoff = time.time() - 300
        with self._lock:
            self._failures = [t for t in self._failures if t > cutoff]
            return len(self._failures) >= 5

    def record_failure(self):
        with self._lock:
            self._failures.append(time.time())

    def claim_code_step(self, step):
        """Each sign-in code works once: refuse a code from the same or an earlier time step."""
        with self._lock:
            if step <= self._last_code_step:
                return False
            self._last_code_step = step
            self._save()
            return True


# ---------- email alerts ----------
SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 465
ALERT_KINDS = {
    "disk": "The disk is almost full",
    "services": "A service stops, or starts again",
    "devices": "A new device joins your network",
    "sign_in": "5 wrong sign-ins to MiniDeck within 5 minutes",
    "restart": "The mini PC restarts",
    "certificate": "The HTTPS certificate is near expiry",
}
BOOT_ID_FILE = "/proc/sys/kernel/random/boot_id"
CERT_WARN_DAYS = 14
CERT_CHECK_EVERY = 12 * 3600
EXPECTED_CHANGE_SECONDS = 120
EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


def smtp_context():
    return ssl.create_default_context()


def send_email(address, app_password, subject, body):
    msg = email.message.EmailMessage()
    msg["From"] = msg["To"] = address
    msg["Subject"] = subject
    msg.set_content(body)
    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=smtp_context(), timeout=20) as smtp:
        smtp.login(address, app_password)
        smtp.send_message(msg)


def describe_email_error(e):
    if isinstance(e, smtplib.SMTPAuthenticationError):
        return "Gmail rejected the address or app password"
    if isinstance(e, smtplib.SMTPException):
        return f"Gmail refused the email: {e}"
    return f"couldn't reach Gmail ({getattr(e, 'strerror', None) or e})"


def cert_expiry(server_url):
    """Seconds until the certificate served at server_url expires (raises ssl/OSError)."""
    u = urlparse(server_url)
    with socket.create_connection((u.hostname, u.port or 443), timeout=10) as sock:
        with ssl.create_default_context().wrap_socket(sock, server_hostname=u.hostname) as tls:
            not_after = tls.getpeercert()["notAfter"]
    return ssl.cert_time_to_seconds(not_after) - time.time()


class Alerts:
    """Watches the mini PC once a minute and emails when something changes.

    Alerts fire on changes only (a service going down, then coming back), and the last
    known state is saved so a restart of MiniDeck doesn't repeat or miss them.
    """

    def __init__(self, cfg, activity):
        self.cfg = cfg
        self.activity = activity
        self.state_path = cfg["alerts_state_file"]
        self.state = {}
        try:
            with open(self.state_path) as f:
                self.state = json.load(f)
        except (OSError, ValueError):
            pass
        self.last_error = ""
        self.last_sent = None
        self._expected = {}        # service name -> time a change was asked for in MiniDeck
        self._cert_checked = 0.0
        self._lock = threading.Lock()

    def settings(self):
        return {**DEFAULT_CONFIG["alerts"], **(self.cfg.get("alerts") or {})}

    def configured(self):
        s = self.settings()
        return bool(s["email"] and s["app_password"])

    def enabled(self, kind):
        return self.configured() and kind not in self.settings()["off"]

    def send(self, subject, body):
        """Send now; returns an error message, or "" on success."""
        s = self.settings()
        port = self.cfg["port"]
        footer = f"\n\nMiniDeck: http://{tailscale_ip() or 'the mini PC'}:{port}\n"
        try:
            send_email(s["email"], s["app_password"], f"MiniDeck: {subject}", body + footer)
        except (smtplib.SMTPException, OSError) as e:
            self.last_error = describe_email_error(e)
            sys.stderr.write(f"alert not sent ({subject}): {self.last_error}\n")
            return self.last_error
        self.last_error = ""
        self.last_sent = time.time()
        self.activity.add("MiniDeck", "", f"Alert emailed: {subject}")
        return ""

    def notify(self, kind, subject, body):
        if self.enabled(kind):
            threading.Thread(target=self.send, args=(subject, body), daemon=True).start()

    def expect_change(self, service):
        self._expected[service] = time.time()

    def _save(self):
        try:
            tmp = self.state_path + ".tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(self.state, f)
            os.replace(tmp, self.state_path)
        except OSError as e:
            sys.stderr.write(f"could not save alert state: {e}\n")

    def check(self):
        with self._lock:
            self._check_restart()
            self._check_disk()
            self._check_services()
            self._check_devices()
            self._check_certificate()
            self._save()

    def _check_restart(self):
        try:
            with open(BOOT_ID_FILE) as f:
                boot = f.read().strip()
        except OSError:
            return
        if self.state.get("boot_id") not in (None, boot):
            self.notify("restart", "the mini PC restarted",
                        f"The mini PC started up at {time.strftime('%Y-%m-%d %H:%M', time.localtime())}, "
                        "after a restart or a power cut.")
        self.state["boot_id"] = boot

    def _check_disk(self):
        usage = shutil.disk_usage("/")
        percent = 100 * (usage.total - usage.free) / usage.total
        high = percent >= self.settings()["disk_percent"]
        was_high = self.state.get("disk_high")
        if high and not was_high:
            self.notify("disk", f"disk {percent:.0f}% full",
                        f"The mini PC's disk is {percent:.0f}% full; {usage.free / 1024 ** 3:.1f} GB left.")
        elif was_high and not high:
            self.notify("disk", "disk space is back to normal",
                        f"The disk is {percent:.0f}% full now; {usage.free / 1024 ** 3:.1f} GB left.")
        self.state["disk_high"] = high

    def _check_services(self):
        before = self.state.get("services", {})
        now = {}
        for svc in service_states(self.cfg["services"]):
            if not svc["loaded"]:
                continue
            name, active = svc["name"], svc["active"]
            if active not in ("active", "inactive", "failed"):
                # Starting or stopping: keep the last settled state until it settles.
                now[name] = before.get(name, active)
                continue
            now[name] = active
            was = before.get(name)
            asked = time.time() - self._expected.get(name, 0) < EXPECTED_CHANGE_SECONDS
            if was == "active" and active != "active" and not asked:
                how = "failed" if active == "failed" else "stopped"
                self.notify("services", f"{name} {how}",
                            f"The {name} service {how}. Its log is in MiniDeck under Logs.")
            elif was in ("inactive", "failed") and active == "active" and not asked:
                self.notify("services", f"{name} is running again", f"The {name} service is running again.")
        self.state["services"] = now

    def _check_devices(self):
        if not self.cfg["headscale"]:
            return
        try:
            nodes = network_nodes(self.cfg)
        except ApiError:
            return
        known = self.state.get("nodes")
        if known is not None:
            for n in nodes:
                if str(n["id"]) not in known:
                    ips = ", ".join(n["ips"])
                    self.notify("devices", f"{n['name']} joined your network",
                                f"A new device, {n['name']} ({ips}), joined your network. "
                                "If that wasn't you, remove it in MiniDeck under Network.")
        self.state["nodes"] = [str(n["id"]) for n in nodes]

    def _check_certificate(self):
        hs = self.cfg["headscale"]
        if not hs or time.time() - self._cert_checked < CERT_CHECK_EVERY:
            return
        self._cert_checked = time.time()
        try:
            left = cert_expiry(hs["server_url"])
            problem, detail = ("expiring", f"expires in {left / 86400:.0f} days") \
                if left < CERT_WARN_DAYS * 86400 else ("", "")
        except ssl.SSLCertVerificationError as e:
            problem, detail = "invalid", f"isn't valid ({e.verify_message})"
        except OSError:
            return
        if problem and problem != self.state.get("cert_problem"):
            self.notify("certificate", f"HTTPS certificate {detail}",
                        f"The certificate for {hs['server_url']} {detail}. It normally renews by itself. "
                        "To renew it now, run sudo systemctl start minideck-cert-renew in MiniDeck's "
                        "Command page. Devices can't connect once it expires.")
        self.state["cert_problem"] = problem


class Handler(BaseHTTPRequestHandler):
    server_version = "MiniDeck"
    cfg = None
    sessions = None
    activity = None
    devices = None
    jobs = None
    alerts = None
    config_path = None

    def audit(self, event):
        ip = self.client_address[0]
        self.activity.add(self.devices.name(ip), ip, event)

    def log_message(self, fmt, *args):
        pass

    def log_error(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    # -- helpers --

    def send_json(self, data, code=200, headers=None):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > 1024 * 1024:
            raise ApiError(413, "request too large")
        try:
            return json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            raise ApiError(400, "invalid JSON")

    def session_token(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "md_session":
                return v
        return ""

    def authed(self):
        return self.sessions.valid(self.session_token())

    def query(self):
        return {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}

    # -- dispatch --

    def do_GET(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")

    def do_PUT(self):
        self.dispatch("PUT")

    def client_allowed(self):
        try:
            addr = ipaddress.ip_address(self.client_address[0])
        except ValueError:
            return False
        return any(addr in net for net in self.cfg["allowed_networks"])

    def dispatch(self, method):
        path = urlparse(self.path).path
        try:
            if not self.client_allowed():
                raise ApiError(403, "connect through your private network to use MiniDeck")
            if not path.startswith("/api/"):
                if method != "GET":
                    raise ApiError(405, "method not allowed")
                return self.serve_static(path)
            if method != "GET" and self.headers.get("X-MiniDeck") != "1":
                # Custom header forces a CORS preflight, which blocks cross-site form posts.
                raise ApiError(403, "missing X-MiniDeck header")
            route = ROUTES.get((method, path))
            if route is None:
                raise ApiError(404, "not found")
            fn, needs_auth = route
            if needs_auth and not self.authed():
                raise ApiError(401, "login required")
            fn(self)
        except ApiError as e:
            self.send_json({"error": e.message}, e.code)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # keep the server up; report the failure to the client
            self.log_error("error on %s %s: %r", method, path, e)
            self.send_json({"error": f"internal error: {e}"}, 500)

    def serve_static(self, path):
        rel = "index.html" if path in ("/", "") else path.lstrip("/")
        full = os.path.realpath(os.path.join(WEB_DIR, rel))
        if not full.startswith(WEB_DIR + os.sep) or not os.path.isfile(full):
            raise ApiError(404, "not found")
        ctype = STATIC_TYPES.get(os.path.splitext(full)[1], "application/octet-stream")
        with open(full, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    # -- auth --

    def api_session(self):
        self.send_json({"authenticated": self.authed(), "two_factor": bool(self.cfg["totp_secret"])})

    def api_login(self):
        if self.sessions.login_blocked():
            raise ApiError(429, "too many failed attempts, wait a few minutes")
        body = self.read_json()
        ok = bool(self.cfg["password_hash"]) and verify_password(body.get("password", ""), self.cfg["password_hash"])
        if self.cfg["totp_secret"]:
            step = totp_match(self.cfg["totp_secret"], body.get("code", ""))
            ok = ok and step is not None and self.sessions.claim_code_step(step)
        if not ok:
            self.sessions.record_failure()
            self.audit("Sign-in failed")
            if self.sessions.login_blocked():
                ip = self.client_address[0]
                self.alerts.notify("sign_in", "5 wrong sign-ins",
                                   f"5 wrong sign-ins to MiniDeck came from {self.devices.name(ip)} ({ip}). "
                                   "Sign-in is paused for 5 minutes. If that wasn't you, change your MiniDeck "
                                   "password and turn on 2FA if it's off.")
            raise ApiError(401, "wrong password or code" if self.cfg["totp_secret"] else "wrong password")
        token = self.sessions.create()
        cookie = f"md_session={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={SESSION_TTL}"
        # MiniDeck is served over plain HTTP inside the WireGuard tunnel, which already encrypts
        # it; browsers drop Secure cookies on HTTP, so add the flag only behind an HTTPS proxy.
        if self.headers.get("X-Forwarded-Proto") == "https":
            cookie += "; Secure"
        self.audit("Signed in")
        self.send_json({"ok": True}, headers={"Set-Cookie": cookie})

    def api_logout(self):
        if self.authed():
            self.audit("Signed out")
        self.sessions.revoke(self.session_token())
        self.send_json({"ok": True}, headers={"Set-Cookie": "md_session=; Path=/; Max-Age=0"})

    # -- system --

    def api_status(self):
        self.send_json(status(self.cfg))

    def api_processes(self):
        self.send_json(processes())

    def api_services(self):
        self.send_json({"services": service_states(self.cfg["services"], self.cfg["protected_services"]),
                        "docker": docker_containers()})

    def api_service_action(self):
        body = self.read_json()
        name, action = body.get("name"), body.get("action")
        if name not in self.cfg["services"]:
            raise ApiError(403, "service is not in the config's services list")
        if action not in ("start", "stop", "restart"):
            raise ApiError(400, "action must be start, stop or restart")
        if action == "stop" and name in self.cfg["protected_services"]:
            raise ApiError(403, f"stopping {name} would cut off remote access, including this page; restart it instead")
        self.alerts.expect_change(name)
        code, out = run(["sudo", "-n", "systemctl", action, name], timeout=60)
        self.audit(f"Service {name}: {action}" + ("" if code == 0 else f" (failed, exit {code})"))
        self.send_json({"code": code, "output": out})

    def api_docker_action(self):
        body = self.read_json()
        name, action = body.get("name", ""), body.get("action")
        if not CONTAINER_RE.match(name):
            raise ApiError(400, "invalid container name")
        if action not in ("start", "stop", "restart"):
            raise ApiError(400, "action must be start, stop or restart")
        code, out = run(["sudo", "-n", "docker", action, name], timeout=60)
        self.audit(f"Container {name}: {action}" + ("" if code == 0 else f" (failed, exit {code})"))
        self.send_json({"code": code, "output": out})

    def api_logs(self):
        q = self.query()
        unit = q.get("unit", "")
        try:
            lines = min(max(int(q.get("lines", "200")), 1), 2000)
        except ValueError:
            raise ApiError(400, "lines must be a number")
        cmd = ["sudo", "-n", "journalctl", "--no-pager", "-o", "short-iso", "-n", str(lines)]
        if unit:
            if not UNIT_RE.match(unit) or unit.startswith("-"):
                raise ApiError(400, "invalid unit name")
            cmd += ["-u", unit]
        code, out = run(cmd, timeout=20)
        self.send_json({"code": code, "output": out})

    def api_actions(self):
        self.send_json([{"id": a["id"], "label": a["label"], "confirm": a.get("confirm", False)}
                        for a in self.cfg["actions"]])

    def api_run_action(self):
        action_id = self.read_json().get("id")
        action = next((a for a in self.cfg["actions"] if a["id"] == action_id), None)
        if action is None:
            raise ApiError(404, "unknown action")
        job = self.jobs.start(action["label"], action["cmd"], os.path.expanduser("~"), action.get("timeout", 120))
        self.audit(f"Quick action: {action['label']}")
        self.send_json({"id": job.id})

    def api_shell(self):
        if not self.cfg["allow_shell"]:
            raise ApiError(403, "the command box is disabled in the config")
        body = self.read_json()
        cmd = body.get("cmd", "")
        if not cmd.strip():
            raise ApiError(400, "empty command")
        cwd = body.get("cwd") or os.path.expanduser("~")
        if not os.path.isdir(cwd):
            cwd = os.path.expanduser("~")
        password = body.get("sudo_password") or None
        job = self.jobs.start("", cmd, cwd, JOB_TIMEOUT, password)
        self.audit(f"Command: {cmd}" + (" (with sudo password)" if password else ""))
        self.send_json({"id": job.id})

    def api_shell_jobs(self):
        self.send_json({"home": os.path.expanduser("~"), "jobs": [j.summary() for j in self.jobs.all()]})

    def api_shell_stop(self):
        job = self.jobs.get(self.read_json().get("id", ""))
        job.stop()
        self.audit(f"Stopped command: {job.label or job.cmd}")
        self.send_json({"ok": True})

    def api_shell_stream(self):
        """Newline-delimited JSON: output chunks from ?offset=, pings while waiting, then a summary."""
        q = self.query()
        job = self.jobs.get(q.get("id", ""))
        try:
            offset = max(0, int(q.get("offset", "0")))
        except ValueError:
            raise ApiError(400, "offset must be a number")
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        while True:
            start, data, done = job.read_from(offset, wait=15)
            if data:
                self.wfile.write((json.dumps({"type": "out", "offset": start, "data": data}) + "\n").encode())
                offset = start + len(data)
            elif done:
                self.wfile.write((json.dumps({"type": "end", **job.summary()}) + "\n").encode())
                self.wfile.flush()
                return
            else:
                self.wfile.write(b'{"type": "ping"}\n')
            self.wfile.flush()

    def api_power(self):
        action = self.read_json().get("action")
        if action not in ("reboot", "poweroff"):
            raise ApiError(400, "action must be reboot or poweroff")
        self.audit("Restart requested" if action == "reboot" else "Shut down requested")
        # Delay so this response reaches the client before the network goes down.
        subprocess.Popen(["/bin/sh", "-c", f"sleep 2; sudo -n systemctl {action}"],
                         start_new_session=True)
        self.send_json({"ok": True})

    # -- private network (headscale) --

    def api_network(self):
        hs = self.cfg["headscale"]
        if not hs:
            self.send_json({"enabled": False})
            return
        self.send_json({"enabled": True, "server_url": hs["server_url"],
                        "nodes": network_nodes(self.cfg)})

    def api_network_approve(self):
        hs = headscale_config(self.cfg)
        match = AUTH_ID_RE.search(self.read_json().get("code", ""))
        if not match:
            raise ApiError(400, "paste the code that starts with hskey-authreq, or the whole link")
        node = headscale(self.cfg, "auth", "register", "--user", hs["user"], "--auth-id", match.group(0))
        name = node.get("given_name") or node.get("name", "")
        self.audit(f"Approved device {name}")
        self.send_json({"name": name, "ips": node.get("ip_addresses", [])})

    def api_network_key(self):
        # Single-use and short-lived only: a leaked key can't be used again, and stops working in an hour.
        key = headscale(self.cfg, "preauthkeys", "create", "--user", str(headscale_user_id(self.cfg)),
                        "--expiration", "1h")["key"]
        self.audit("Created a join key")
        self.send_json({"key": key, "server_url": headscale_config(self.cfg)["server_url"], "expires_in": "1 hour"})

    def node_id(self, body):
        node_id = body.get("id")
        if not isinstance(node_id, int) or isinstance(node_id, bool) or node_id < 1:
            raise ApiError(400, "invalid device id")
        return str(node_id)

    def api_network_rename(self):
        body = self.read_json()
        name = str(body.get("name", "")).strip().lower()
        if not NODE_NAME_RE.match(name):
            raise ApiError(400, "use 1 to 63 lowercase letters, digits and dashes, not starting or ending with a dash")
        node_id = self.node_id(body)
        headscale(self.cfg, "nodes", "rename", "-i", node_id, name)
        self.audit(f"Renamed device {node_id} to {name}")
        self.send_json({"ok": True})

    def api_network_remove(self):
        node_id = self.node_id(self.read_json())
        name = next((n["name"] for n in network_nodes(self.cfg) if str(n["id"]) == node_id), node_id)
        headscale(self.cfg, "nodes", "delete", "-i", node_id, "--force")
        self.audit(f"Removed device {name}")
        self.send_json({"ok": True})

    # -- files --

    def api_roots(self):
        self.send_json(self.cfg["file_roots"])

    def api_list(self):
        path = resolve_in_roots(self.query().get("path", ""), self.cfg["file_roots"])
        if not os.path.isdir(path):
            raise ApiError(400, "not a folder")
        entries = []
        with os.scandir(path) as it:
            for e in it:
                try:
                    st = e.stat()
                    is_dir = e.is_dir()
                except OSError:
                    continue
                entries.append({"name": e.name, "dir": is_dir,
                                "size": 0 if is_dir else st.st_size, "mtime": int(st.st_mtime)})
        entries.sort(key=lambda x: (not x["dir"], x["name"].lower()))
        self.send_json({"path": path, "entries": entries})

    def api_download(self):
        path = resolve_in_roots(self.query().get("path", ""), self.cfg["file_roots"])
        if not os.path.isfile(path):
            raise ApiError(404, "file not found")
        size = os.path.getsize(path)
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition",
                         f"attachment; filename*=UTF-8''{quote(os.path.basename(path))}")
        self.end_headers()
        with open(path, "rb") as f:
            shutil.copyfileobj(f, self.wfile, 256 * 1024)

    def api_upload(self):
        q = self.query()
        folder = resolve_in_roots(q.get("dir", ""), self.cfg["file_roots"])
        if not os.path.isdir(folder):
            raise ApiError(400, "not a folder")
        target = os.path.join(folder, safe_filename(q.get("name", "")))
        if os.path.exists(target):
            raise ApiError(409, "a file with that name already exists")
        length = self.headers.get("Content-Length")
        if length is None:
            raise ApiError(411, "Content-Length required")
        remaining = int(length)
        tmp = target + ".minideck-part"
        try:
            with open(tmp, "wb") as f:
                while remaining > 0:
                    chunk = self.rfile.read(min(remaining, 256 * 1024))
                    if not chunk:
                        raise ApiError(400, "upload ended early")
                    f.write(chunk)
                    remaining -= len(chunk)
            os.rename(tmp, target)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
        self.audit(f"Uploaded {target}")
        self.send_json({"ok": True, "path": target})

    def api_mkdir(self):
        body = self.read_json()
        parent = resolve_in_roots(body.get("dir", ""), self.cfg["file_roots"])
        target = os.path.join(parent, safe_filename(body.get("name", "")))
        try:
            os.mkdir(target)
        except FileExistsError:
            raise ApiError(409, "already exists")
        self.audit(f"Created folder {target}")
        self.send_json({"ok": True, "path": target})

    def api_delete(self):
        path = resolve_in_roots(self.read_json().get("path", ""), self.cfg["file_roots"])
        if path in self.cfg["file_roots"]:
            raise ApiError(403, "cannot delete a root folder")
        try:
            if os.path.isdir(path) and not os.path.islink(path):
                os.rmdir(path)
            else:
                os.remove(path)
        except FileNotFoundError:
            raise ApiError(404, "not found")
        except OSError as e:
            raise ApiError(409, e.strerror or str(e))
        self.audit(f"Deleted {path}")
        self.send_json({"ok": True})

    # -- updates --

    def api_update(self):
        self.send_json({"version": VERSION, "source": self.cfg["update_source"],
                        "status": read_update_status(self.cfg)})

    def api_update_check(self):
        info = latest_release(self.cfg)
        self.send_json({"version": VERSION, **info,
                        "newer": version_key(info["latest"]) > version_key(VERSION)})

    def api_update_start(self):
        src = update_source(self.cfg)
        password = self.read_json().get("sudo_password") or None
        if not password:
            raise ApiError(400, "enter your Ubuntu password to update")
        user = pwd.getpwuid(os.getuid()).pw_name
        job = self.jobs.start("Update MiniDeck", update_command(src, user), os.path.expanduser("~"), 60, password)
        self.audit(f"Started MiniDeck update from {src['repo']} ({src['branch']})")
        self.send_json({"id": job.id})

    def api_update_progress(self):
        status = read_update_status(self.cfg)
        log = ""
        if status and status.get("started"):
            code, out = run(["sudo", "-n", "journalctl", "-u", "minideck-update", "-o", "cat", "--no-pager",
                             "--since", f"@{int(status['started'])}"], timeout=15)
            log = out if code == 0 else ""
        self.send_json({"version": VERSION, "status": status, "log": log[-20000:]})

    def api_os_updates(self):
        code, out = run(["sudo", "-n", "apt-get", "update", "-qq"], timeout=300)
        packages = apt_upgrades()
        self.send_json({
            "packages": [{"name": n, "version": v} for n, v in packages],
            "refreshed": code == 0,
            "restart_needed": os.path.exists(REBOOT_REQUIRED_FILE),
        })

    def api_os_updates_install(self):
        job = self.jobs.start("Install Ubuntu updates", OS_UPGRADE_CMD, os.path.expanduser("~"), 1800)
        self.audit("Started installing Ubuntu updates")
        self.send_json({"id": job.id})

    # -- apps --

    def find_app(self, name):
        app = next((a for a in self.cfg["apps"] if a["name"] == name), None)
        if app is None:
            raise ApiError(404, "no app by that name")
        return app

    def save_apps(self, apps):
        if not self.config_path:
            raise ApiError(500, "MiniDeck was started without a config file, so apps can't be saved")
        update_config(self.config_path, apps=apps)
        self.cfg["apps"] = apps

    def app_info(self, app, domain):
        info = {**app, "address": app_address(self.cfg, app, domain), "state": app_state(app),
                "code": git_head(app["dir"]) if os.path.isdir(os.path.join(app["dir"], ".git")) else None,
                "history": read_history(self.cfg, app["name"]), "deploy_key": None}
        if app["private"]:
            try:
                with open(app_key_path(self.cfg, app["name"]) + ".pub") as f:
                    info["deploy_key"] = f.read().strip()
            except OSError:
                pass
        return info

    def api_apps(self):
        domain = proxy_domain(self.cfg)
        self.send_json({"apps": [self.app_info(a, domain) for a in self.cfg["apps"]],
                        "domain": domain, "home": os.path.realpath(os.path.expanduser("~"))})

    def api_apps_save(self):
        body = self.read_json()
        existing = next((a for a in self.cfg["apps"] if a["name"] == body.get("original")), None)
        if body.get("original") and existing is None:
            raise ApiError(404, "no app by that name")
        app = clean_app(body, self.cfg, existing)
        if app["private"]:
            make_deploy_key(self.cfg, app["name"])
        if existing and existing["kind"] == "service" and app["kind"] != "service":
            remove_service_unit(existing)
        if app["kind"] == "service":
            write_service_unit(app)
        apps = [app if a is existing else a for a in self.cfg["apps"]] if existing else [*self.cfg["apps"], app]
        self.save_apps(apps)
        self.audit(f"App {app['name']}: {'settings changed' if existing else 'added'}")
        error = apply_proxy(self.cfg)
        self.send_json({"app": self.app_info(app, proxy_domain(self.cfg)), "proxy_error": error})

    def api_apps_remove(self):
        app = self.find_app(self.read_json().get("name"))
        if app["kind"] == "service":
            remove_service_unit(app)
        shutil.rmtree(os.path.join(self.cfg["apps_dir"], app["name"]), ignore_errors=True)
        self.save_apps([a for a in self.cfg["apps"] if a is not app])
        self.audit(f"App {app['name']}: removed from MiniDeck (its folder was kept)")
        self.send_json({"proxy_error": apply_proxy(self.cfg)})

    def api_apps_deploy(self):
        body = self.read_json()
        app = self.find_app(body.get("name"))
        if not app["repo"]:
            raise ApiError(400, "this app has no GitHub repo to deploy from")
        commit = body.get("commit") or None
        if commit and not COMMIT_RE.fullmatch(commit):
            raise ApiError(400, "commit must be a full 40-character id")
        if app["private"] and not os.path.exists(app_key_path(self.cfg, app["name"])):
            make_deploy_key(self.cfg, app["name"])
        cfg, name, folder = self.cfg, app["name"], app["dir"]

        def record(job, status):
            head = git_head(folder)
            add_history(cfg, name, {"commit": head["commit"] if head else None,
                                    "subject": head["subject"] if head else "",
                                    "time": int(job.ended), "ok": status == "done" and job.code == 0})
        label = f"Roll back {name}" if commit else f"Deploy {name}"
        job = self.jobs.start(label, deploy_script(self.cfg, app, commit), os.path.expanduser("~"), 1800,
                              on_end=record)
        self.audit(f"App {name}: " + (f"rolling back to {commit[:7]}" if commit else "deploying from GitHub"))
        self.send_json({"id": job.id})

    def api_apps_action(self):
        body = self.read_json()
        app, action = self.find_app(body.get("name")), body.get("action")
        if action not in ("start", "stop", "restart"):
            raise ApiError(400, "action must be start, stop or restart")
        if not os.path.isdir(app["dir"]):
            raise ApiError(409, "deploy it first")
        if app["kind"] == "service":
            code, out = run(user_systemctl(action, app_unit(app)), timeout=120, env=USER_ENV)
        else:
            verb = {"start": ["up", "-d"], "stop": ["stop"], "restart": ["restart"]}[action]
            code, out = run([*DOCKER, "compose", "--project-directory", app["dir"], *verb], timeout=300,
                            cwd=app["dir"])
        self.audit(f"App {app['name']}: {action}" + ("" if code == 0 else f" (failed, exit {code})"))
        if code != 0:
            raise ApiError(502, out.strip()[-2000:] or f"{action} failed")
        self.send_json({"state": app_state(app)})

    def api_apps_logs(self):
        q = parse_qs(urlparse(self.path).query)
        app = self.find_app(q.get("name", [""])[0])
        try:
            lines = str(min(max(int(q.get("lines", ["200"])[0]), 10), 2000))
        except ValueError:
            raise ApiError(400, "lines must be a number")
        if app["kind"] == "service":
            code, out = run(["journalctl", "--user", "-u", app_unit(app), "-n", lines, "--no-pager", "-o", "short-iso"],
                            env=USER_ENV)
        else:
            code, out = run([*DOCKER, "compose", "--project-directory", app["dir"], "logs", "--no-color",
                             "--tail", lines], timeout=30, cwd=app["dir"])
        self.send_json({"text": out})

    def api_apps_domain(self):
        body = self.read_json()
        name = str(body.get("domain", "")).strip().lower().removesuffix(".duckdns.org")
        if not re.fullmatch(r"[a-z0-9-]{1,63}", name):
            raise ApiError(400, "enter just the DuckDNS name, like giet-apps")
        password = body.get("sudo_password") or None
        if not password:
            raise ApiError(400, "enter your Ubuntu password; setting up addresses needs it")
        cfg = self.cfg

        def publish(job, status):
            error = apply_proxy(cfg) if job.code == 0 else ""
            if error:
                job._append(f"\nThe addresses are set up, but {error}\n")
        job = self.jobs.start("Set up app addresses", apps_domain_command(name), os.path.expanduser("~"), 600,
                              password, on_end=publish)
        self.audit(f"Setting up app addresses under {name}.duckdns.org")
        self.send_json({"id": job.id})

    # -- activity --

    def alert_settings(self):
        s = self.alerts.settings()
        return {
            "email": s["email"],
            "password_set": bool(s["app_password"]),
            "disk_percent": s["disk_percent"],
            "kinds": [{"id": k, "label": label, "on": k not in s["off"]} for k, label in ALERT_KINDS.items()],
            "last_error": self.alerts.last_error,
            "last_sent": self.alerts.last_sent,
        }

    def api_alerts(self):
        self.send_json(self.alert_settings())

    def api_alerts_save(self):
        body = self.read_json()
        s = self.alerts.settings()
        address = str(body.get("email", "")).strip()
        if address and not EMAIL_RE.fullmatch(address):
            raise ApiError(400, "that doesn't look like an email address")
        app_password = "".join(str(body.get("app_password") or "").split()) or s["app_password"]
        if not address:
            app_password = ""
        elif not re.fullmatch(r"[A-Za-z]{16}", app_password or ""):
            raise ApiError(400, "a Gmail app password is 16 letters; create one at myaccount.google.com/apppasswords")
        try:
            percent = int(body.get("disk_percent", s["disk_percent"]))
        except (TypeError, ValueError):
            raise ApiError(400, "disk warning level must be a number")
        if not 50 <= percent <= 99:
            raise ApiError(400, "disk warning level must be between 50 and 99 percent")
        off = body.get("off", s["off"])
        if not isinstance(off, list) or not set(off) <= set(ALERT_KINDS):
            raise ApiError(400, "unknown alert kind")
        alerts = {"email": address, "app_password": app_password, "disk_percent": percent, "off": off}
        if not self.config_path:
            raise ApiError(500, "MiniDeck was started without a config file, so settings can't be saved")
        update_config(self.config_path, alerts=alerts)
        self.cfg["alerts"] = alerts
        self.alerts.last_error = ""
        self.audit("Alert settings changed" if address else "Alerts turned off")
        self.send_json(self.alert_settings())

    def api_alerts_test(self):
        if not self.alerts.configured():
            raise ApiError(400, "save your Gmail address and app password first")
        error = self.alerts.send("test email", "This is a test. Alerts from MiniDeck will arrive like this.")
        if error:
            raise ApiError(502, error)
        self.audit("Test alert sent")
        self.send_json(self.alert_settings())

    def api_activity(self):
        entries = self.activity.recent(300) + rustdesk_connections(300, self.devices)
        # Sort oldest first (stable, so same-second entries keep the order they happened in), then flip.
        entries.sort(key=lambda e: e["time"])
        entries.reverse()
        self.send_json(entries[:300])


ROUTES = {
    ("GET", "/api/session"): (Handler.api_session, False),
    ("POST", "/api/login"): (Handler.api_login, False),
    ("POST", "/api/logout"): (Handler.api_logout, False),
    ("GET", "/api/status"): (Handler.api_status, True),
    ("GET", "/api/processes"): (Handler.api_processes, True),
    ("GET", "/api/services"): (Handler.api_services, True),
    ("POST", "/api/services/action"): (Handler.api_service_action, True),
    ("POST", "/api/docker/action"): (Handler.api_docker_action, True),
    ("GET", "/api/logs"): (Handler.api_logs, True),
    ("GET", "/api/actions"): (Handler.api_actions, True),
    ("POST", "/api/actions/run"): (Handler.api_run_action, True),
    ("POST", "/api/shell"): (Handler.api_shell, True),
    ("GET", "/api/shell/jobs"): (Handler.api_shell_jobs, True),
    ("GET", "/api/shell/stream"): (Handler.api_shell_stream, True),
    ("POST", "/api/shell/stop"): (Handler.api_shell_stop, True),
    ("POST", "/api/power"): (Handler.api_power, True),
    ("GET", "/api/files/roots"): (Handler.api_roots, True),
    ("GET", "/api/files/list"): (Handler.api_list, True),
    ("GET", "/api/files/download"): (Handler.api_download, True),
    ("PUT", "/api/files/upload"): (Handler.api_upload, True),
    ("POST", "/api/files/mkdir"): (Handler.api_mkdir, True),
    ("POST", "/api/files/delete"): (Handler.api_delete, True),
    ("GET", "/api/activity"): (Handler.api_activity, True),
    ("GET", "/api/update"): (Handler.api_update, True),
    ("GET", "/api/update/check"): (Handler.api_update_check, True),
    ("POST", "/api/update/start"): (Handler.api_update_start, True),
    ("GET", "/api/update/progress"): (Handler.api_update_progress, True),
    ("GET", "/api/os-updates"): (Handler.api_os_updates, True),
    ("POST", "/api/os-updates/install"): (Handler.api_os_updates_install, True),
    ("GET", "/api/alerts"): (Handler.api_alerts, True),
    ("POST", "/api/alerts"): (Handler.api_alerts_save, True),
    ("POST", "/api/alerts/test"): (Handler.api_alerts_test, True),
    ("GET", "/api/apps"): (Handler.api_apps, True),
    ("POST", "/api/apps"): (Handler.api_apps_save, True),
    ("POST", "/api/apps/remove"): (Handler.api_apps_remove, True),
    ("POST", "/api/apps/deploy"): (Handler.api_apps_deploy, True),
    ("POST", "/api/apps/action"): (Handler.api_apps_action, True),
    ("GET", "/api/apps/logs"): (Handler.api_apps_logs, True),
    ("POST", "/api/apps/domain"): (Handler.api_apps_domain, True),
    ("GET", "/api/network"): (Handler.api_network, True),
    ("POST", "/api/network/approve"): (Handler.api_network_approve, True),
    ("POST", "/api/network/key"): (Handler.api_network_key, True),
    ("POST", "/api/network/rename"): (Handler.api_network_rename, True),
    ("POST", "/api/network/remove"): (Handler.api_network_remove, True),
}


def make_server(cfg, bind=None, port=None, config_path=None):
    cfg["allowed_networks"] = [ipaddress.ip_network(str(n)) for n in cfg["allowed_networks"]]
    activity = ActivityLog(cfg["activity_log"])
    handler = type("BoundHandler", (Handler,), {"cfg": cfg, "sessions": Sessions(cfg["sessions_file"]),
                                                "activity": activity, "devices": DeviceNames(cfg),
                                                "jobs": Jobs(), "alerts": Alerts(cfg, activity),
                                                "config_path": config_path})
    return ThreadingHTTPServer((bind or cfg["bind"], port if port is not None else cfg["port"]), handler)


def watch(alerts, interval=60):
    while True:
        try:
            alerts.check()
        except Exception as e:  # keep watching; one bad reading shouldn't end alerts for good
            sys.stderr.write(f"alert check failed: {e!r}\n")
        time.sleep(interval)


def cmd_serve(args):
    cfg = load_config(args.config)
    if not cfg["password_hash"]:
        sys.exit(f"No password set. Run: {sys.argv[0]} set-password --config {args.config}")
    server = make_server(cfg, config_path=args.config)
    threading.Thread(target=watch, args=(server.RequestHandlerClass.alerts,), daemon=True).start()
    host, port = server.server_address[:2]
    print(f"MiniDeck listening on http://{host}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


def cmd_set_password(args):
    password = getpass.getpass("New MiniDeck password: ")
    if len(password) < 8:
        sys.exit("Use at least 8 characters.")
    if password != getpass.getpass("Repeat it: "):
        sys.exit("Passwords did not match.")
    update_config(args.config, password_hash=hash_password(password))
    print("Password updated. Restart the service: sudo systemctl restart minideck")


def cmd_2fa_setup(args):
    secret = base64.b32encode(secrets.token_bytes(20)).decode()
    grouped = " ".join(secret[i:i + 4] for i in range(0, len(secret), 4))
    print("In your authenticator app, add a code with this setup key")
    print("(iPhone: Settings > Passwords > choose or add an entry > Set Up Verification Code > Enter Setup Key):")
    print()
    print(f"    {grouped}")
    print()
    print(f"Account name: MiniDeck ({socket.gethostname()}), type: time-based")
    for _ in range(3):
        if totp_match(secret, input("Enter the 6-digit code the app shows now: ")) is not None:
            update_config(args.config, totp_secret=secret)
            print("2FA is on. Restart the service: sudo systemctl restart minideck")
            return
        print("That code didn't match.")
    sys.exit("2FA was not turned on. Check the key was typed exactly, then run this again.")


def cmd_2fa_off(args):
    update_config(args.config, totp_secret="")
    print("2FA is off. Restart the service: sudo systemctl restart minideck")


def main():
    parser = argparse.ArgumentParser(description="MiniDeck control panel")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, fn in (("serve", cmd_serve), ("set-password", cmd_set_password),
                     ("2fa-setup", cmd_2fa_setup), ("2fa-off", cmd_2fa_off)):
        p = sub.add_parser(name)
        p.add_argument("--config", default="/etc/minideck/config.json")
        p.set_defaults(fn=fn)
    args = parser.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
