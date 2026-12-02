import base64
import email
import http.client
import http.server
import json
import os
import queue
import re
import shutil
import signal
import socket
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from unittest import mock

import minideck

PASSWORD = "correct horse battery"


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "root")
        self.outside = os.path.join(self.tmp.name, "outside")
        os.makedirs(self.root)
        os.makedirs(self.outside)
        with open(os.path.join(self.outside, "secret.txt"), "w") as f:
            f.write("nope")
        os.symlink(self.outside, os.path.join(self.root, "escape"))

        cfg = {
            **minideck.DEFAULT_CONFIG,
            "password_hash": minideck.hash_password(PASSWORD),
            "file_roots": [os.path.realpath(self.root)],
            "services": ["ssh"],
            "actions": [{"id": "echo", "label": "Echo", "cmd": "echo action-ran; exit 3"}],
            "activity_log": os.path.join(self.tmp.name, "activity.log"),
            "sessions_file": os.path.join(self.tmp.name, "sessions.json"),
            "alerts_state_file": os.path.join(self.tmp.name, "alerts-state.json"),
        }
        self.cfg = cfg
        self.config_path = os.path.join(self.tmp.name, "config.json")
        with open(self.config_path, "w") as f:
            json.dump(cfg, f)
        self.server = minideck.make_server(cfg, "127.0.0.1", 0, config_path=self.config_path)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.cookie = ""

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def request(self, method, path, body=None, raw=None, csrf=True, extra_headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        headers = dict(extra_headers or {})
        if self.cookie:
            headers["Cookie"] = self.cookie
        if csrf and method != "GET":
            headers["X-MiniDeck"] = "1"
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        payload = resp.read()
        set_cookie = resp.getheader("Set-Cookie")
        self.last_set_cookie = set_cookie
        if set_cookie and set_cookie.startswith("md_session=") and "Max-Age=0" not in set_cookie:
            self.cookie = set_cookie.split(";")[0]
        conn.close()
        ctype = resp.getheader("Content-Type") or ""
        return resp.status, (json.loads(payload) if ctype.startswith("application/json") else payload)

    def stream(self, job_id, offset=0, until_end=True, timeout=60):
        """Follow /api/shell/stream; returns (events, text). Stops at the end event, or after the first output."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        conn.request("GET", f"/api/shell/stream?id={job_id}&offset={offset}", headers={"Cookie": self.cookie})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        events, text = [], ""
        for line in resp:
            ev = json.loads(line)
            events.append(ev)
            if ev["type"] == "out":
                text += ev["data"]
                if not until_end:
                    break
            if ev["type"] == "end":
                break
        conn.close()
        return events, text

    def run_job(self, body, path="/api/shell"):
        code, r = self.request("POST", path, body)
        self.assertEqual(code, 200, r)
        events, text = self.stream(r["id"])
        return events[-1], text

    def login(self):
        code, _ = self.request("POST", "/api/login", {"password": PASSWORD})
        self.assertEqual(code, 200)

    # -- auth --

    def test_api_requires_login(self):
        for path in ("/api/status", "/api/files/list?path=" + self.root, "/api/services"):
            self.assertEqual(self.request("GET", path)[0], 401, path)

    def test_wrong_password_rejected_and_rate_limited(self):
        for _ in range(5):
            self.assertEqual(self.request("POST", "/api/login", {"password": "bad"})[0], 401)
        self.assertEqual(self.request("POST", "/api/login", {"password": PASSWORD})[0], 429)

    def test_login_then_logout_revokes_session(self):
        self.login()
        self.assertEqual(self.request("GET", "/api/status")[0], 200)
        old = self.cookie
        self.request("POST", "/api/logout")
        self.cookie = old
        self.assertEqual(self.request("GET", "/api/status")[0], 401)

    def test_two_factor_off_by_default(self):
        self.assertEqual(self.request("GET", "/api/session")[1]["two_factor"], False)
        self.login()

    def test_two_factor_required_when_enabled(self):
        secret = minideck.base64.b32encode(b"minideck-test-key-01").decode()
        self.cfg["totp_secret"] = secret
        self.assertEqual(self.request("GET", "/api/session")[1]["two_factor"], True)
        code, r = self.request("POST", "/api/login", {"password": PASSWORD})
        self.assertEqual((code, r["error"]), (401, "wrong password or code"))
        self.assertEqual(self.request("POST", "/api/login", {"password": PASSWORD, "code": "000000"})[0], 401)
        current = minideck.totp(secret, int(time.time() // 30))
        # The right code with the wrong password still fails, with the same message.
        code, r = self.request("POST", "/api/login", {"password": "wrong-pass", "code": current})
        self.assertEqual((code, r["error"]), (401, "wrong password or code"))
        self.assertEqual(self.cookie, "")
        spaced = current[:3] + " " + current[3:]
        self.assertEqual(self.request("POST", "/api/login", {"password": PASSWORD, "code": spaced})[0], 200)
        self.assertEqual(self.request("GET", "/api/status")[0], 200)

    def test_two_factor_code_works_only_once(self):
        secret = minideck.base64.b32encode(b"minideck-test-key-02").decode()
        self.cfg["totp_secret"] = secret
        current = minideck.totp(secret, int(time.time() // 30))
        self.assertEqual(self.request("POST", "/api/login", {"password": PASSWORD, "code": current})[0], 200)
        self.cookie = ""
        self.assertEqual(self.request("POST", "/api/login", {"password": PASSWORD, "code": current})[0], 401)
        self.assertEqual(self.cookie, "")

    def test_totp_accepts_one_step_of_clock_drift_only(self):
        secret = minideck.base64.b32encode(b"minideck-test-key-03").decode()
        now = 1_800_000_000
        step = now // 30
        for offset, expected in ((-1, step - 1), (0, step), (1, step + 1)):
            self.assertEqual(minideck.totp_match(secret, minideck.totp(secret, step + offset), now), expected)
        for offset in (-2, 2):
            self.assertIsNone(minideck.totp_match(secret, minideck.totp(secret, step + offset), now))
        self.assertIsNone(minideck.totp_match(secret, "12345", now))
        self.assertIsNone(minideck.totp_match(secret, "abcdef", now))

    def run_2fa_setup(self, answer_with):
        """Run the real `2fa-setup` command, read the key it prints, and answer with codes from answer_with(key)."""
        conf = os.path.join(self.tmp.name, "cli.json")
        with open(conf, "w") as f:
            json.dump({"password_hash": "x", "totp_secret": ""}, f)
        p = subprocess.Popen([sys.executable, minideck.__file__, "2fa-setup", "--config", conf],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        key = ""
        while not key:
            line = p.stdout.readline()
            if re.fullmatch(r"\s+([A-Z2-7]{4} ){7}[A-Z2-7]{4}\s*", line):
                key = line.replace(" ", "").strip()
        out, _ = p.communicate("".join(c + "\n" for c in answer_with(key)), timeout=20)
        with open(conf) as f:
            return p.returncode, key, json.load(f)["totp_secret"], out

    def test_2fa_setup_saves_key_only_after_a_correct_code(self):
        now_code = lambda key: minideck.totp(key, int(time.time() // 30))
        code, key, saved, _ = self.run_2fa_setup(lambda key: ["000000", now_code(key)])
        self.assertEqual((code, saved), (0, key))
        code, key, saved, out = self.run_2fa_setup(lambda key: ["000000", "111111", "222222"])
        self.assertNotEqual(code, 0)
        self.assertEqual(saved, "")
        self.assertIn("was not turned on", out)

    def test_activity_records_signins_and_actions(self):
        self.request("POST", "/api/login", {"password": "nope"})
        self.login()
        self.request("POST", "/api/shell", {"cmd": "echo audited"})
        self.request("POST", "/api/actions/run", {"id": "echo"})
        self.request("POST", "/api/files/mkdir", {"dir": self.root, "name": "logged"})
        self.request("POST", "/api/files/delete", {"path": f"{self.root}/logged"})
        code, entries = self.request("GET", "/api/activity")
        self.assertEqual(code, 200)
        events = [e["event"] for e in entries]
        self.assertEqual(events[:6], [  # newest first
            f"Deleted {self.root}/logged", f"Created folder {self.root}/logged",
            "Quick action: Echo", "Command: echo audited", "Signed in", "Sign-in failed"])
        self.assertTrue(all(e["who"] == "this mini PC" and e["ip"] == "127.0.0.1" for e in entries))
        self.request("POST", "/api/logout")
        self.assertEqual(self.request("GET", "/api/activity")[0], 401)

    def test_activity_log_rotates_and_never_blocks_sign_in(self):
        log = minideck.ActivityLog(os.path.join(self.tmp.name, "small.log"))
        old = minideck.ACTIVITY_MAX_BYTES
        minideck.ACTIVITY_MAX_BYTES = 200
        try:
            for i in range(10):
                log.add("x", "1.2.3.4", f"event {i}")
        finally:
            minideck.ACTIVITY_MAX_BYTES = old
        self.assertTrue(os.path.exists(log.path + ".1"))
        self.assertEqual(log.recent(1)[0]["event"], "event 9")
        self.cfg_log_unwritable()
        self.login()

    def cfg_log_unwritable(self):
        self.server.RequestHandlerClass.activity = minideck.ActivityLog("/nonexistent-dir/activity.log")

    def test_rustdesk_connections_parsed_from_kernel_log(self):
        class Names:
            def name(self, ip):
                return {"100.64.0.2": "iphone"}.get(ip, ip)
        lines = "\n".join([
            json.dumps({"__REALTIME_TIMESTAMP": "1764600000123456",
                        "MESSAGE": "minideck-rustdesk: IN=tailscale0 OUT= MAC= SRC=100.64.0.2 DST=100.64.0.1 "
                                   "LEN=60 TOS=0x00 PREC=0x00 TTL=64 ID=1 DF PROTO=TCP SPT=40000 DPT=21118 SYN URGP=0"}),
            json.dumps({"__REALTIME_TIMESTAMP": "1764600000999999", "MESSAGE": "usb 1-1: new device"}),
            "not json",
        ])
        self.assertEqual(minideck.parse_rustdesk_journal(lines, Names()), [
            {"time": 1764600000, "who": "iphone", "ip": "100.64.0.2", "event": "Connected to the screen (RustDesk)"}])

    def restart_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.server = minideck.make_server(self.cfg, "127.0.0.1", 0)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def test_sign_in_survives_restart_and_file_holds_no_usable_key(self):
        self.login()
        token = self.cookie.split("=", 1)[1]
        self.restart_server()
        self.assertEqual(self.request("GET", "/api/status")[0], 200)
        with open(self.cfg["sessions_file"]) as f:
            saved = f.read()
        self.assertNotIn(token, saved)
        self.assertEqual(oct(os.stat(self.cfg["sessions_file"]).st_mode & 0o777), "0o600")
        self.request("POST", "/api/logout")
        self.restart_server()
        self.cookie = "md_session=" + token
        self.assertEqual(self.request("GET", "/api/status")[0], 401)

    def test_used_2fa_code_stays_used_after_restart(self):
        secret = minideck.base64.b32encode(b"minideck-test-key-04").decode()
        self.cfg["totp_secret"] = secret
        current = minideck.totp(secret, int(time.time() // 30))
        self.assertEqual(self.request("POST", "/api/login", {"password": PASSWORD, "code": current})[0], 200)
        self.restart_server()
        self.cookie = ""
        self.assertEqual(self.request("POST", "/api/login", {"password": PASSWORD, "code": current})[0], 401)

    def test_post_without_csrf_header_rejected(self):
        code, body = self.request("POST", "/api/login", {"password": PASSWORD}, csrf=False)
        self.assertEqual(code, 403)
        self.assertEqual(self.cookie, "")

    def test_password_hash_roundtrip(self):
        h = minideck.hash_password("abc12345")
        self.assertTrue(minideck.verify_password("abc12345", h))
        self.assertFalse(minideck.verify_password("abc12346", h))
        self.assertFalse(minideck.verify_password("abc12345", "garbage"))

    # -- system --

    def test_status_reports_real_values(self):
        self.login()
        code, s = self.request("GET", "/api/status")
        self.assertEqual(code, 200)
        self.assertGreater(s["memory"]["total"], 0)
        self.assertLessEqual(s["memory"]["used"], s["memory"]["total"])
        self.assertGreaterEqual(s["cpu"], 0)
        self.assertLessEqual(s["cpu"], 100)
        self.assertGreater(s["uptime"], 0)
        self.assertEqual(len(s["load"]), 3)

    def test_processes_sorted_by_cpu(self):
        self.login()
        code, rows = self.request("GET", "/api/processes")
        self.assertEqual(code, 200)
        self.assertTrue(rows)
        cpus = [r["cpu"] for r in rows]
        self.assertEqual(cpus, sorted(cpus, reverse=True))

    def test_action_runs_configured_command(self):
        self.login()
        end, text = self.run_job({"id": "echo"}, "/api/actions/run")
        self.assertEqual((end["type"], end["code"], end["label"]), ("end", 3, "Echo"))
        self.assertIn("action-ran", text)
        self.assertEqual(self.request("POST", "/api/actions/run", {"id": "nope"})[0], 404)

    def test_service_outside_config_rejected(self):
        self.login()
        code, _ = self.request("POST", "/api/services/action", {"name": "cron", "action": "stop"})
        self.assertEqual(code, 403)
        code, _ = self.request("POST", "/api/services/action", {"name": "ssh", "action": "mask"})
        self.assertEqual(code, 400)

    def test_protected_services_cannot_be_stopped(self):
        # Made-up unit names, so running the tests never touches a real service.
        self.cfg["services"] = ["minideck-test-protected", "minideck-test-unit"]
        self.cfg["protected_services"] = ["minideck-test-protected"]
        self.login()
        code, r = self.request("POST", "/api/services/action", {"name": "minideck-test-protected", "action": "stop"})
        self.assertEqual(code, 403)
        self.assertIn("remote access", r["error"])
        # Restart is still allowed (it reaches systemctl, which fails for a made-up unit).
        self.assertEqual(self.request("POST", "/api/services/action",
                                      {"name": "minideck-test-protected", "action": "restart"})[0], 200)
        self.assertEqual(self.request("POST", "/api/services/action",
                                      {"name": "minideck-test-unit", "action": "stop"})[0], 200)
        listed = {s["name"]: s["protected"] for s in self.request("GET", "/api/services")[1]["services"]}
        self.assertEqual(listed, {"minideck-test-protected": True, "minideck-test-unit": False})

    def test_network_services_protected_by_default(self):
        self.assertEqual(minideck.DEFAULT_CONFIG["protected_services"], ["headscale", "tailscaled"])

    def test_shell_runs_and_can_be_disabled(self):
        self.login()
        end, text = self.run_job({"cmd": "echo $((6*7))"})
        self.assertEqual((end["code"], text.strip()), (0, "42"))
        self.cfg["allow_shell"] = False
        self.assertEqual(self.request("POST", "/api/shell", {"cmd": "true"})[0], 403)

    def test_command_output_arrives_live(self):
        self.login()
        r = self.request("POST", "/api/shell", {"cmd": "echo first; sleep 2; echo second"})[1]
        began = time.time()
        _, text = self.stream(r["id"], until_end=False)
        self.assertEqual(text.strip(), "first")
        self.assertLess(time.time() - began, 1.5)  # before the command finished
        events, rest = self.stream(r["id"], offset=len(text))
        self.assertEqual((rest.strip(), events[-1]["code"]), ("second", 0))

    def test_cd_sticks_and_exit_inside_command_is_recorded(self):
        self.login()
        end, _ = self.run_job({"cmd": f"mkdir -p {self.root}/proj && cd {self.root}/proj"})
        self.assertEqual(end["cwd_end"], f"{self.root}/proj")
        end, text = self.run_job({"cmd": "pwd", "cwd": end["cwd_end"]})
        self.assertEqual(text.strip(), f"{self.root}/proj")
        end, _ = self.run_job({"cmd": f"cd {self.root}; exit 7"})
        self.assertEqual((end["code"], end["cwd_end"]), (7, self.root))
        end, text = self.run_job({"cmd": "pwd", "cwd": "/no/such/folder"})
        self.assertEqual(text.strip(), os.path.expanduser("~"))

    def test_reconnect_resumes_from_offset(self):
        self.login()
        r = self.request("POST", "/api/shell", {"cmd": "printf 'hello world'"})[1]
        self.stream(r["id"])
        _, text = self.stream(r["id"], offset=6)
        self.assertEqual(text, "world")
        listed = {j["id"]: j for j in self.request("GET", "/api/shell/jobs")[1]["jobs"]}
        self.assertEqual((listed[r["id"]]["status"], listed[r["id"]]["size"]), ("done", 11))

    def test_stop_and_timeout(self):
        self.login()
        r = self.request("POST", "/api/shell", {"cmd": "sleep 30"})[1]
        began = time.time()
        self.assertEqual(self.request("POST", "/api/shell/stop", {"id": r["id"]})[0], 200)
        events, _ = self.stream(r["id"])
        self.assertEqual(events[-1]["status"], "stopped")
        self.assertLess(time.time() - began, 6)
        self.cfg["actions"].append({"id": "slow", "label": "Slow", "cmd": "sleep 30", "timeout": 1})
        end, _ = self.run_job({"id": "slow"}, "/api/actions/run")
        self.assertEqual(end["status"], "timed_out")

    def test_running_commands_are_limited(self):
        self.login()
        ids = [self.request("POST", "/api/shell", {"cmd": "sleep 20"})[1]["id"] for _ in range(4)]
        self.assertEqual(self.request("POST", "/api/shell", {"cmd": "true"})[0], 429)
        for job_id in ids:
            self.request("POST", "/api/shell/stop", {"id": job_id})
        self.assertEqual(self.request("GET", "/api/shell/stream?id=nope")[0], 404)

    def test_updates_need_a_source_and_a_password(self):
        self.login()
        code, r = self.request("GET", "/api/update")
        self.assertEqual((code, r["version"], r["source"]), (200, minideck.VERSION, None))
        self.assertEqual(self.request("GET", "/api/update/check")[0], 404)
        self.cfg["update_source"] = {"repo": "owner/repo; rm -rf /", "branch": "main"}
        self.assertEqual(self.request("GET", "/api/update/check")[0], 404)
        self.cfg["update_source"] = {"repo": "owner/repo\n", "branch": "main"}
        self.assertEqual(self.request("GET", "/api/update/check")[0], 404)
        self.cfg["update_source"] = {"repo": "owner/repo", "branch": "../x"}
        self.assertEqual(self.request("POST", "/api/update/start", {"sudo_password": "pw"})[0], 404)
        self.cfg["update_source"] = {"repo": "owner/repo", "branch": "minideck"}
        self.assertEqual(self.request("POST", "/api/update/start", {})[0], 400)

    def test_update_check_compares_versions_and_reads_notes(self):
        import http.server
        files = {"/o/r/b/VERSION": b"2999.01.01\n",
                 "/o/r/b/CHANGES.md": b"# Changes\n\n## 2999.01.01\n- New thing\n- Fixed thing\n\n## 2026.01.01\n- Old\n"}

        class Raw(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = files.get(self.path)
                self.send_response(200 if body else 404)
                self.end_headers()
                self.wfile.write(body or b"")

            def log_message(self, *a):
                pass
        raw = http.server.HTTPServer(("127.0.0.1", 0), Raw)
        threading.Thread(target=raw.serve_forever, daemon=True).start()
        old_base, minideck.RAW_BASE = minideck.RAW_BASE, f"http://127.0.0.1:{raw.server_address[1]}"
        minideck._latest_cache.update(at=0.0, key=None)
        try:
            self.cfg["update_source"] = {"repo": "o/r", "branch": "b"}
            self.login()
            code, r = self.request("GET", "/api/update/check")
            self.assertEqual(code, 200, r)
            self.assertEqual((r["latest"], r["newer"], r["notes"]), ("2999.01.01", True, "- New thing\n- Fixed thing"))
            files["/o/r/b/VERSION"] = b"2000.01.01\n"
            minideck._latest_cache.update(at=0.0)
            self.assertFalse(self.request("GET", "/api/update/check")[1]["newer"])
        finally:
            minideck.RAW_BASE = old_base
            minideck._latest_cache.update(at=0.0, key=None)
            raw.shutdown()

    APT_SIMULATION = """NOTE: This is only a simulation!
      apt-get needs root privileges for real execution.
Reading package lists...
The following packages will be upgraded:
  libexpat1 linux-firmware
Inst libexpat1 [2.6.1-2ubuntu0.6] (2.6.1-2ubuntu0.8 Ubuntu:24.04/noble-updates [amd64])
Inst linux-firmware [20240318.git3b128b60-0ubuntu2.11] (20240318.git3b128b60-0ubuntu2.14 Ubuntu:24.04/noble-updates [amd64]) []
Inst libnew2 (1.0-1 Ubuntu:24.04/noble-updates [amd64])
Conf libexpat1 (2.6.1-2ubuntu0.8 Ubuntu:24.04/noble-updates [amd64])
"""

    def test_os_updates_lists_what_apt_would_install(self):
        calls = []

        def fake_run(cmd, timeout=15, cwd=None):
            calls.append(cmd)
            if cmd[:3] == ["sudo", "-n", "apt-get"]:
                return 1, "sudo: a password is required"
            return 0, self.APT_SIMULATION
        reboot = os.path.join(self.tmp.name, "reboot-required")
        self.login()
        with mock.patch.object(minideck, "run", fake_run), \
                mock.patch.object(minideck, "REBOOT_REQUIRED_FILE", reboot):
            code, r = self.request("GET", "/api/os-updates")
            self.assertEqual(code, 200)
            self.assertEqual(r["packages"], [
                {"name": "libexpat1", "version": "2.6.1-2ubuntu0.8"},
                {"name": "linux-firmware", "version": "20240318.git3b128b60-0ubuntu2.14"},
                {"name": "libnew2", "version": "1.0-1"}])
            self.assertEqual((r["refreshed"], r["restart_needed"]), (False, False))
            self.assertEqual(calls, [["sudo", "-n", "apt-get", "update", "-qq"], ["apt-get", "-s", "upgrade"]])
            open(reboot, "w").close()
            self.assertTrue(self.request("GET", "/api/os-updates")[1]["restart_needed"])
        with mock.patch.object(minideck, "run", lambda cmd, timeout=15, cwd=None: (100, "E: dpkg was interrupted")):
            code, r = self.request("GET", "/api/os-updates")
            self.assertEqual(code, 502)
            self.assertIn("dpkg was interrupted", r["error"])

    def test_os_updates_install_runs_as_a_job(self):
        # A stand-in command, so this test never upgrades the machine running it.
        self.login()
        with mock.patch.object(minideck, "OS_UPGRADE_CMD", "echo upgrade-would-run"):
            end, text = self.run_job({}, "/api/os-updates/install")
        self.assertEqual((text.strip(), end["label"], end["code"]), ("upgrade-would-run", "Install Ubuntu updates", 0))
        self.assertIn("Started installing Ubuntu updates", [e["event"] for e in self.request("GET", "/api/activity")[1]])

    def test_update_start_runs_the_update_command_as_a_job(self):
        # A stand-in command, so this test never starts a real update on the machine running it.
        self.cfg["update_source"] = {"repo": "o/r", "branch": "b"}
        seen = {}

        def fake_command(src, user):
            seen.update(src=src, user=user)
            return "echo update-would-start"
        real, minideck.update_command = minideck.update_command, fake_command
        try:
            self.login()
            code, r = self.request("POST", "/api/update/start", {"sudo_password": "pw"})
            self.assertEqual(code, 200)
            events, text = self.stream(r["id"])
            self.assertEqual((text.strip(), events[-1]["label"], events[-1]["with_password"]),
                             ("update-would-start", "Update MiniDeck", True))
            self.assertEqual(seen["src"]["repo"], "o/r")
            self.assertIn("Started MiniDeck update from o/r (b)", [e["event"] for e in self.request("GET", "/api/activity")[1]])
        finally:
            minideck.update_command = real

    def test_update_command_and_versions(self):
        cmd = minideck.update_command({"repo": "RyzeR0it/test", "branch": "minideck"}, "giet-home")
        self.assertEqual(subprocess.run(["bash", "-n", "-c", cmd]).returncode, 0)
        for piece in ("sudo systemd-run --unit=minideck-update --collect", "--setenv=MINIDECK_USER=giet-home",
                      "--setenv=MINIDECK_REPO=RyzeR0it/test", "--setenv=MINIDECK_BRANCH=minideck", "bash -s -- --update"):
            self.assertIn(piece, cmd)
        self.assertLess(minideck.version_key("2026.12.02"), minideck.version_key("2026.12.10"))
        self.assertLess(minideck.version_key("2026.12.10"), minideck.version_key("2026.12.10.1"))
        self.assertEqual(minideck.version_key("unknown"), ())

    def test_update_progress_reports_status_file(self):
        self.cfg["update_status_file"] = os.path.join(self.tmp.name, "update-status.json")
        self.login()
        self.assertIsNone(self.request("GET", "/api/update/progress")[1]["status"])
        with open(self.cfg["update_status_file"], "w") as f:
            json.dump({"state": "ok", "started": 1, "finished": 2, "version": "2999.01.01"}, f)
        r = self.request("GET", "/api/update/progress")[1]
        self.assertEqual((r["status"]["state"], r["status"]["version"]), ("ok", "2999.01.01"))

    def test_logs_rejects_option_injection(self):
        self.login()
        code, _ = self.request("GET", "/api/logs?unit=--since%3D1970")
        self.assertEqual(code, 400)
        self.assertEqual(self.request("GET", "/api/logs?lines=abc")[0], 400)

    def test_docker_rejects_bad_container_name(self):
        self.login()
        code, _ = self.request("POST", "/api/docker/action", {"name": "-rf", "action": "stop"})
        self.assertEqual(code, 400)

    def test_power_rejects_unknown_action(self):
        self.login()
        self.assertEqual(self.request("POST", "/api/power", {"action": "halt-now"})[0], 400)

    # -- files --

    def test_upload_download_roundtrip(self):
        self.login()
        data = os.urandom(300_000)
        code, r = self.request("PUT", f"/api/files/upload?dir={self.root}&name=blob.bin", raw=data)
        self.assertEqual(code, 200, r)
        code, got = self.request("GET", f"/api/files/download?path={self.root}/blob.bin")
        self.assertEqual((code, got), (200, data))
        self.assertFalse(any(n.endswith(".minideck-part") for n in os.listdir(self.root)))
        code, _ = self.request("PUT", f"/api/files/upload?dir={self.root}&name=blob.bin", raw=b"x")
        self.assertEqual(code, 409)

    def test_upload_rejects_path_in_name(self):
        self.login()
        code, _ = self.request("PUT", f"/api/files/upload?dir={self.root}&name=../x", raw=b"x")
        self.assertEqual(code, 400)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "x")))

    def test_traversal_and_symlink_escape_blocked(self):
        self.login()
        for path in (f"{self.root}/../outside/secret.txt", f"{self.root}/escape/secret.txt", "/etc/passwd"):
            code, _ = self.request("GET", f"/api/files/download?path={path}")
            self.assertEqual(code, 403, path)
        self.assertEqual(self.request("GET", f"/api/files/list?path={self.root}/escape")[0], 403)

    def test_sibling_prefix_not_treated_as_inside_root(self):
        # /tmp/x/root vs /tmp/x/root2: a plain startswith() check would let root2 through.
        sibling = self.root + "2"
        os.makedirs(sibling)
        self.login()
        self.assertEqual(self.request("GET", f"/api/files/list?path={sibling}")[0], 403)

    def test_list_mkdir_delete(self):
        self.login()
        self.assertEqual(self.request("POST", "/api/files/mkdir", {"dir": self.root, "name": "sub"})[0], 200)
        code, listing = self.request("GET", f"/api/files/list?path={self.root}")
        names = {e["name"]: e["dir"] for e in listing["entries"]}
        self.assertTrue(names["sub"])
        self.assertEqual(self.request("POST", "/api/files/delete", {"path": f"{self.root}/sub"})[0], 200)
        self.assertFalse(os.path.exists(f"{self.root}/sub"))
        self.assertEqual(self.request("POST", "/api/files/delete", {"path": self.root})[0], 403)

    def test_delete_refuses_non_empty_folder(self):
        os.makedirs(f"{self.root}/full")
        open(f"{self.root}/full/keep.txt", "w").close()
        self.login()
        self.assertEqual(self.request("POST", "/api/files/delete", {"path": f"{self.root}/full"})[0], 409)
        self.assertTrue(os.path.exists(f"{self.root}/full/keep.txt"))

    # -- network access --

    def test_cookie_secure_only_behind_https_proxy(self):
        self.login()
        self.assertNotIn("Secure", self.last_set_cookie)
        self.request("POST", "/api/login", {"password": PASSWORD},
                     extra_headers={"X-Forwarded-Proto": "https"})
        self.assertIn("; Secure", self.last_set_cookie)

    def test_clients_outside_allowed_networks_refused(self):
        self.server.shutdown()
        self.server.server_close()
        self.cfg["allowed_networks"] = ["100.64.0.0/10"]
        self.server = minideck.make_server(self.cfg, "127.0.0.1", 0)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.assertEqual(self.request("GET", "/")[0], 403)
        self.assertEqual(self.request("POST", "/api/login", {"password": PASSWORD})[0], 403)
        self.assertEqual(self.cookie, "")

    def test_network_disabled_without_headscale(self):
        self.login()
        code, r = self.request("GET", "/api/network")
        self.assertEqual((code, r), (200, {"enabled": False}))
        self.assertEqual(self.request("POST", "/api/network/approve", {"code": "hskey-authreq-abc"})[0], 404)

    # -- static --

    def test_static_cannot_escape_web_dir(self):
        code, page = self.request("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn(b"<title>MiniDeck</title>", page)
        self.assertEqual(self.request("GET", "/app.js")[0], 200)
        code, _ = self.request("GET", "/../minideck.py")
        self.assertEqual(code, 404)
        self.assertEqual(self.request("GET", "/%2e%2e/minideck.py")[0], 404)


HS_BIN = os.environ.get("MINIDECK_TEST_HEADSCALE", "")
TS_DIR = os.environ.get("MINIDECK_TEST_TAILSCALE_DIR", "")


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@unittest.skipUnless(HS_BIN and TS_DIR,
                     "set MINIDECK_TEST_HEADSCALE and MINIDECK_TEST_TAILSCALE_DIR to run against real binaries")
class NetworkTest(unittest.TestCase):
    """Runs MiniDeck against a real headscale server and real userspace tailscale clients."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.procs = []
        port = free_port()
        cls.hs_url = f"http://127.0.0.1:{port}"
        conf = os.path.join(cls.tmp, "hs.yaml")
        with open(conf, "w") as f:
            f.write(f"""server_url: {cls.hs_url}
listen_addr: 127.0.0.1:{port}
metrics_listen_addr: 127.0.0.1:{free_port()}
grpc_listen_addr: 127.0.0.1:{free_port()}
noise: {{private_key_path: {cls.tmp}/noise.key}}
prefixes: {{v4: 100.64.0.0/10, v6: "fd7a:115c:a1e0::/48", allocation: sequential}}
derp:
  server: {{enabled: true, region_id: 999, region_code: home, region_name: Home,
           stun_listen_addr: "127.0.0.1:{free_port()}", private_key_path: {cls.tmp}/derp.key,
           automatically_add_embedded_derp_region: true}}
  urls: []
  auto_update_enabled: false
disable_check_updates: true
database: {{type: sqlite, sqlite: {{path: {cls.tmp}/db.sqlite}}}}
policy: {{mode: file, path: ""}}
dns: {{magic_dns: true, base_domain: home.arpa, override_local_dns: false, nameservers: {{global: []}}}}
unix_socket: {cls.tmp}/hs.sock
""")
        cls.hs_cmd = [HS_BIN, "-c", conf]
        cls.start([*cls.hs_cmd, "serve"])
        for _ in range(50):
            if subprocess.run([*cls.hs_cmd, "users", "list"], capture_output=True).returncode == 0:
                break
            time.sleep(0.2)
        subprocess.run([*cls.hs_cmd, "users", "create", "owner"], check=True, capture_output=True)

    @classmethod
    def start(cls, cmd):
        p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.procs.append(p)
        return p

    @classmethod
    def tearDownClass(cls):
        for p in reversed(cls.procs):
            p.terminate()
            p.wait(10)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def device(self, name):
        state = os.path.join(self.tmp, name)
        os.makedirs(state)
        sock = os.path.join(state, "sock")
        self.start([os.path.join(TS_DIR, "tailscaled"), "--tun=userspace-networking",
                    f"--statedir={state}", f"--socket={sock}", "--port=0"])
        for _ in range(50):
            if os.path.exists(sock):
                break
            time.sleep(0.1)
        return [os.path.join(TS_DIR, "tailscale"), f"--socket={sock}"]

    def setUp(self):
        cfg = {**minideck.DEFAULT_CONFIG, "password_hash": minideck.hash_password(PASSWORD),
               "activity_log": os.path.join(self.tmp, "activity.log"),
               "sessions_file": os.path.join(self.tmp, "sessions.json"),
               "headscale": {"command": self.hs_cmd, "user": "owner", "server_url": self.hs_url}}
        self.server = minideck.make_server(cfg, "127.0.0.1", 0)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.cookie = ""
        ServerTest.login(self)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    request = ServerTest.request

    def nodes(self):
        code, r = self.request("GET", "/api/network")
        self.assertEqual(code, 200, r)
        return {n["name"]: n for n in r["nodes"]}

    def test_join_key_rename_remove(self):
        code, r = self.request("POST", "/api/network/key", {})
        self.assertEqual(code, 200, r)
        self.assertTrue(r["key"].startswith("hskey-auth-"))
        ts = self.device("laptop")
        up = subprocess.run([*ts, "up", f"--login-server={self.hs_url}", f"--authkey={r['key']}",
                             "--hostname=laptop"], capture_output=True, text=True, timeout=30)
        self.assertEqual(up.returncode, 0, up.stderr)

        node = self.nodes()["laptop"]
        self.assertTrue(node["online"])
        self.assertTrue(node["ips"][0].startswith("100.64."))

        self.assertEqual(self.request("POST", "/api/network/rename", {"id": node["id"], "name": "Work-PC"})[0], 200)
        self.assertIn("work-pc", self.nodes())
        for bad in ("-bad", "has space", "x" * 64, ""):
            self.assertEqual(self.request("POST", "/api/network/rename", {"id": node["id"], "name": bad})[0], 400, bad)

        names = minideck.DeviceNames(self.server.RequestHandlerClass.cfg)
        self.assertEqual(names.name(node["ips"][0]), "work-pc")
        self.assertEqual(names.name("100.64.99.99"), "100.64.99.99")

        self.assertEqual(self.request("POST", "/api/network/remove", {"id": node["id"]})[0], 200)
        self.assertNotIn("work-pc", self.nodes())
        events = [e["event"] for e in self.request("GET", "/api/activity")[1]]
        self.assertIn("Removed device work-pc", events)
        self.assertIn("Renamed device %d to work-pc" % node["id"], events)

    def test_single_use_key_cannot_join_twice(self):
        key = self.request("POST", "/api/network/key", {})[1]["key"]
        first = self.device("one")
        subprocess.run([*first, "up", f"--login-server={self.hs_url}", f"--authkey={key}", "--hostname=one"],
                       check=True, capture_output=True, timeout=30)
        second = self.device("two")
        again = subprocess.run([*second, "up", f"--login-server={self.hs_url}", f"--authkey={key}",
                                "--hostname=two"], capture_output=True, text=True, timeout=30)
        self.assertNotEqual(again.returncode, 0)
        self.assertNotIn("two", self.nodes())

    def test_approve_device_from_pasted_link(self):
        ts = self.device("phone")
        up = subprocess.Popen([*ts, "up", f"--login-server={self.hs_url}", "--hostname=phone"],
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.procs.append(up)
        link = ""
        deadline = time.time() + 20
        while time.time() < deadline and not link:
            line = up.stdout.readline()
            m = re.search(r"http\S+/register/\S+", line)
            link = m.group(0) if m else ""
        self.assertTrue(link, "tailscale up did not print a registration link")

        self.assertEqual(self.request("POST", "/api/network/approve", {"code": "nonsense"})[0], 400)
        code, r = self.request("POST", "/api/network/approve", {"code": f"Visit this page: {link}\n"})
        self.assertEqual(code, 200, r)
        self.assertEqual(r["name"], "phone")
        self.assertEqual(up.wait(20), 0)
        up.stdout.close()
        self.assertIn("phone", self.nodes())

    def test_disconnected_device_shows_offline(self):
        key = self.request("POST", "/api/network/key", {})[1]["key"]
        ts = self.device("tablet")
        subprocess.run([*ts, "up", f"--login-server={self.hs_url}", f"--authkey={key}", "--hostname=tablet"],
                       check=True, capture_output=True, timeout=30)
        self.assertTrue(self.nodes()["tablet"]["online"])
        subprocess.run([*ts, "down"], check=True, capture_output=True, timeout=30)
        deadline = time.time() + 20
        while time.time() < deadline and self.nodes()["tablet"]["online"]:
            time.sleep(0.5)
        self.assertFalse(self.nodes()["tablet"]["online"])

    def test_rejects_non_integer_ids(self):
        for bad in ("1", True, -1, 0, None, 1.5):
            self.assertEqual(self.request("POST", "/api/network/remove", {"id": bad})[0], 400, repr(bad))


class BackupTest(unittest.TestCase):
    def test_backup_contents_database_copy_and_retention(self):
        import sqlite3
        import tarfile
        with tempfile.TemporaryDirectory() as tmp:
            root, dest = os.path.join(tmp, "root"), os.path.join(tmp, "backups")
            hs = os.path.join(root, "var/lib/headscale")
            os.makedirs(hs)
            os.makedirs(os.path.join(root, "etc/minideck/lego/certificates"))
            with sqlite3.connect(os.path.join(hs, "db.sqlite")) as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("CREATE TABLE nodes (name TEXT)")
                db.execute("INSERT INTO nodes VALUES ('iphone')")
            for rel in ("var/lib/headscale/noise_private.key", "etc/minideck/network.env",
                        "etc/minideck/lego/certificates/x.crt"):
                with open(os.path.join(root, rel), "w") as f:
                    f.write("secret")
            os.makedirs(dest)
            for day in range(1, 17):
                open(os.path.join(dest, f"minideck-backup-2020-01-{day:02d}.tar.gz"), "w").close()

            script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "backup.py")
            out = subprocess.run([sys.executable, script, "--root", root, "--dest", dest],
                                 capture_output=True, text=True, check=True)
            target = out.stdout.strip()
            self.assertEqual(oct(os.stat(target).st_mode & 0o777), "0o640")
            with tarfile.open(target) as tar:
                names = set(tar.getnames())
                self.assertTrue({"var/lib/headscale/db.sqlite", "var/lib/headscale/noise_private.key",
                                 "etc/minideck/network.env", "etc/minideck/lego/certificates/x.crt"} <= names)
                tar.extract("var/lib/headscale/db.sqlite", os.path.join(tmp, "restored"), filter="data")
            with sqlite3.connect(os.path.join(tmp, "restored/var/lib/headscale/db.sqlite")) as db:
                self.assertEqual(db.execute("SELECT name FROM nodes").fetchall(), [("iphone",)])
            kept = sorted(os.listdir(dest))
            self.assertEqual(len(kept), 14)
            self.assertEqual(kept[-1], os.path.basename(target))
            self.assertNotIn("minideck-backup-2020-01-01.tar.gz", kept)


SUDO_USER = os.environ.get("MINIDECK_TEST_SUDO_USER", "")
SUDO_PASSWORD = os.environ.get("MINIDECK_TEST_SUDO_PASSWORD", "")


@unittest.skipUnless(SUDO_USER and SUDO_PASSWORD and os.geteuid() == 0,
                     "set MINIDECK_TEST_SUDO_USER/_PASSWORD (a user whose sudo asks for a password) and run as root")
class SudoTest(unittest.TestCase):
    """MiniDeck running as a normal user, using real sudo with a real password."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.chmod(self.tmp, 0o755)
        app = os.path.join(self.tmp, "app")
        os.makedirs(app)
        shutil.copy(minideck.__file__, app)
        conf = os.path.join(self.tmp, "config.json")
        self.port = free_port()
        with open(conf, "w") as f:
            json.dump({"password_hash": minideck.hash_password(PASSWORD), "port": self.port, "bind": "127.0.0.1",
                       "activity_log": os.path.join(self.tmp, "activity.log"),
                       "sessions_file": os.path.join(self.tmp, "sessions.json")}, f)
        subprocess.run(["chown", "-R", SUDO_USER, self.tmp], check=True)
        # A clean environment, like systemd gives the real service (and so this test's own variables,
        # including the password, can't leak into what MiniDeck's commands see).
        self.proc = subprocess.Popen(["su", SUDO_USER, "-c", f"python3 {app}/minideck.py serve --config {conf}"],
                                     env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"},
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        for _ in range(50):
            try:
                http.client.HTTPConnection("127.0.0.1", self.port, timeout=1).request("GET", "/api/session")
                break
            except OSError:
                time.sleep(0.1)
        self.cookie = ""
        ServerTest.login(self)

    def tearDown(self):
        os.killpg(self.proc.pid, signal.SIGTERM)
        self.proc.wait(10)
        shutil.rmtree(self.tmp, ignore_errors=True)

    request = ServerTest.request
    stream = ServerTest.stream
    run_job = ServerTest.run_job

    def test_sudo_with_the_right_password(self):
        end, text = self.run_job({"cmd": "whoami; sudo id -u; sudo whoami", "sudo_password": SUDO_PASSWORD})
        self.assertEqual(text.split(), [SUDO_USER, "0", "root"])
        self.assertEqual((end["code"], end["with_password"], end["sudo_wrong_password"]), (0, True, False))

    def test_wrong_password_is_reported(self):
        end, _ = self.run_job({"cmd": "sudo id -u", "sudo_password": "not-it"})
        self.assertNotEqual(end["code"], 0)
        self.assertTrue(end["sudo_wrong_password"])

    def test_missing_password_is_reported(self):
        end, _ = self.run_job({"cmd": "sudo id -u"})
        self.assertNotEqual(end["code"], 0)
        self.assertTrue(end["sudo_needs_password"])

    def test_password_never_shown_logged_or_left_on_disk(self):
        end, text = self.run_job({"cmd": "sudo true; env; echo ASKPASS=$SUDO_ASKPASS",
                                  "sudo_password": SUDO_PASSWORD})
        self.assertNotIn(SUDO_PASSWORD, text)
        askpass = text.split("ASKPASS=")[-1].strip()
        self.assertTrue(askpass)
        self.assertFalse(os.path.exists(os.path.dirname(askpass)))  # removed when the command ended
        with open(os.path.join(self.tmp, "activity.log")) as f:
            log = f.read()
        self.assertNotIn(SUDO_PASSWORD, log)
        self.assertIn("(with sudo password)", log)

    def test_stop_reaches_commands_running_as_root(self):
        r = self.request("POST", "/api/shell", {"cmd": "sudo sleep 60", "sudo_password": SUDO_PASSWORD})[1]
        time.sleep(1.5)
        self.request("POST", "/api/shell/stop", {"id": r["id"]})
        events, _ = self.stream(r["id"], timeout=15)
        self.assertEqual(events[-1]["status"], "stopped")
        leftover = subprocess.run(["pgrep", "-u", "root", "-f", "^sleep 60$"], capture_output=True, text=True)
        self.assertEqual(leftover.stdout.strip(), "")


GMAIL_APP_PASSWORD = "abcdefghijklmnop"


class FakeGmailHandler(socketserver.StreamRequestHandler):
    """Just enough SMTP over TLS for smtplib: AUTH PLAIN, MAIL, RCPT, DATA."""

    def setup(self):
        self.request = self.server.tls.wrap_socket(self.request, server_side=True)
        super().setup()

    def finish(self):
        super().finish()
        self.request.close()

    def say(self, line):
        self.wfile.write(line.encode() + b"\r\n")

    def handle(self):
        self.say("220 fake gmail")
        authed = False
        while line := self.rfile.readline().decode().rstrip("\r\n"):
            cmd = line.split(" ", 1)[0].upper()
            if cmd == "EHLO":
                self.say("250-fake gmail")
                self.say("250 AUTH PLAIN")
            elif cmd == "AUTH":
                _, user, password = base64.b64decode(line.split()[2]).decode().split("\0")
                authed = password == self.server.password
                self.say("235 accepted" if authed else "535 5.7.8 Username and Password not accepted")
            elif cmd == "MAIL":
                self.say("250 ok" if authed else "530 authenticate first")
            elif cmd == "DATA":
                self.say("354 go ahead")
                data = []
                while (part := self.rfile.readline()) not in (b".\r\n", b""):
                    data.append(part)
                self.server.inbox.put(email.message_from_bytes(b"".join(data)))
                self.say("250 queued")
            elif cmd == "QUIT":
                self.say("221 bye")
                return
            else:
                self.say("250 ok")


class FakeGmail(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def __init__(self, cert, key):
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls.load_cert_chain(cert, key)
        self.password = GMAIL_APP_PASSWORD
        self.inbox = queue.Queue()
        super().__init__(("127.0.0.1", 0), FakeGmailHandler)


class AlertTest(ServerTest.__base__):
    """Email alerts, against a fake Gmail that checks the login and records each message."""

    @classmethod
    def setUpClass(cls):
        cls.certdir = tempfile.TemporaryDirectory()
        cls.cert = os.path.join(cls.certdir.name, "cert.pem")
        cls.key = os.path.join(cls.certdir.name, "key.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                        "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", cls.key, "-out", cls.cert], check=True, capture_output=True)

    @classmethod
    def tearDownClass(cls):
        cls.certdir.cleanup()

    setUp = ServerTest.setUp
    tearDown = ServerTest.tearDown
    request = ServerTest.request
    login = ServerTest.login

    def start_gmail(self):
        gmail = FakeGmail(self.cert, self.key)
        threading.Thread(target=gmail.serve_forever, daemon=True).start()
        self.addCleanup(gmail.server_close)
        self.addCleanup(gmail.shutdown)
        for patch in (mock.patch.object(minideck, "SMTP_HOST", "127.0.0.1"),
                      mock.patch.object(minideck, "SMTP_PORT", gmail.server_address[1]),
                      mock.patch.object(minideck, "smtp_context",
                                        lambda: ssl.create_default_context(cafile=self.cert))):
            patch.start()
            self.addCleanup(patch.stop)
        return gmail

    def subjects(self, gmail, expected):
        """Waits for `expected` emails, then makes sure no more arrive."""
        got = [gmail.inbox.get(timeout=10)["Subject"] for _ in range(expected)]
        time.sleep(0.5)
        extra = [m["Subject"] for m in list(gmail.inbox.queue)]
        self.assertEqual(extra, [], "unexpected extra email")
        return sorted(got)

    def save(self, **fields):
        return self.request("POST", "/api/alerts", fields)

    def test_settings_are_checked_and_the_app_password_never_sent_back(self):
        self.login()
        code, r = self.request("GET", "/api/alerts")
        self.assertEqual((code, r["email"], r["password_set"]), (200, "", False))
        self.assertEqual({k["id"] for k in r["kinds"]}, set(minideck.ALERT_KINDS))
        self.assertEqual(self.save(email="not-an-address")[0], 400)
        self.assertEqual(self.save(email="me@gmail.com", app_password="short")[0], 400)
        self.assertEqual(self.save(email="me@gmail.com")[0], 400)
        self.assertEqual(self.save(email="me@gmail.com", app_password="abcd efgh ijkl mnop", disk_percent=40)[0], 400)
        self.assertEqual(self.save(email="me@gmail.com", app_password="abcd efgh ijkl mnop", off=["nope"])[0], 400)

        code, r = self.save(email="me@gmail.com", app_password="abcd efgh ijkl mnop", off=["disk"])
        self.assertEqual((code, r["password_set"]), (200, True))
        self.assertNotIn(GMAIL_APP_PASSWORD, json.dumps(r))
        self.assertFalse(next(k for k in r["kinds"] if k["id"] == "disk")["on"])
        with open(self.config_path) as f:
            self.assertEqual(json.load(f)["alerts"]["app_password"], GMAIL_APP_PASSWORD)
        self.assertEqual(os.stat(self.config_path).st_mode & 0o777, 0o600)

        # Changing other settings keeps the saved app password; clearing the address removes both.
        code, r = self.save(email="me@gmail.com", disk_percent=80)
        self.assertEqual((code, r["password_set"], r["disk_percent"]), (200, True, 80))
        code, r = self.save(email="")
        self.assertEqual((code, r["password_set"]), (200, False))
        self.assertEqual(self.request("POST", "/api/alerts/test")[0], 400)

    def test_test_email_logs_in_to_gmail_and_reports_a_wrong_app_password(self):
        gmail = self.start_gmail()
        self.login()
        self.save(email="me@gmail.com", app_password=GMAIL_APP_PASSWORD)
        code, r = self.request("POST", "/api/alerts/test")
        self.assertEqual(code, 200, r)
        msg = gmail.inbox.get(timeout=10)
        self.assertEqual((msg["From"], msg["To"], msg["Subject"]), ("me@gmail.com", "me@gmail.com", "MiniDeck: test email"))
        self.assertIn("This is a test", msg.get_payload())

        gmail.password = "zzzzzzzzzzzzzzzz"
        code, r = self.request("POST", "/api/alerts/test")
        self.assertEqual((code, r["error"]), (502, "Gmail rejected the address or app password"))
        self.assertEqual(self.request("GET", "/api/alerts")[1]["last_error"], r["error"])
        self.assertEqual(self.save(email="")[1]["last_error"], "")

        gmail.shutdown()
        gmail.server_close()
        self.save(email="me@gmail.com", app_password=GMAIL_APP_PASSWORD)
        code, r = self.request("POST", "/api/alerts/test")
        self.assertEqual((code, r["error"]), (502, "couldn't reach Gmail (Connection refused)"))

    def test_checks_email_on_changes_only_and_remember_state_across_restarts(self):
        gmail = self.start_gmail()
        alerts = self.server.RequestHandlerClass.alerts
        self.cfg["alerts"] = {"email": "me@gmail.com", "app_password": GMAIL_APP_PASSWORD, "disk_percent": 90, "off": []}
        self.cfg["headscale"] = {"server_url": "https://example.invalid:8443"}
        boot = os.path.join(self.tmp.name, "boot_id")
        world = {"boot": "a", "used": 0.5, "ssh": "active", "nodes": [1], "cert_days": 60}

        def check():
            with open(boot, "w") as f:
                f.write(world["boot"])
            with mock.patch.object(minideck, "BOOT_ID_FILE", boot), \
                    mock.patch.object(minideck.shutil, "disk_usage",
                                      lambda _: shutil._ntuple_diskusage(1000, int(1000 * world["used"]),
                                                                         1000 - int(1000 * world["used"]))), \
                    mock.patch.object(minideck, "service_states", lambda names: [
                        {"name": "ssh", "active": world["ssh"], "loaded": True}]), \
                    mock.patch.object(minideck, "network_nodes", lambda cfg: [
                        {"id": i, "name": f"device{i}", "ips": [f"100.64.0.{i}"]} for i in world["nodes"]]), \
                    mock.patch.object(minideck, "cert_expiry", lambda url: world["cert_days"] * 86400):
                alerts._cert_checked = 0
                alerts.check()

        check()                                   # first look: remembers how things are, no email
        self.assertEqual(self.subjects(gmail, 0), [])

        world.update(boot="b", used=0.95, ssh="failed", nodes=[1, 2], cert_days=5)
        check()
        self.assertEqual(self.subjects(gmail, 5), sorted([
            "MiniDeck: the mini PC restarted", "MiniDeck: disk 95% full", "MiniDeck: ssh failed",
            "MiniDeck: device2 joined your network", "MiniDeck: HTTPS certificate expires in 5 days"]))
        world["cert_days"] = 4
        check()                                   # nothing new (the certificate was already reported)
        self.assertEqual(self.subjects(gmail, 0), [])

        world.update(ssh="activating")
        check()                                   # starting up isn't a change yet
        world.update(used=0.5, ssh="active")
        check()
        self.assertEqual(self.subjects(gmail, 2), [
            "MiniDeck: disk space is back to normal", "MiniDeck: ssh is running again"])

        alerts.expect_change("ssh")               # stopped from MiniDeck: no email
        world["ssh"] = "inactive"
        check()
        self.assertEqual(self.subjects(gmail, 0), [])

        self.cfg["alerts"]["off"] = ["disk"]
        world["used"] = 0.97
        check()
        self.assertEqual(self.subjects(gmail, 0), [])

        # A restarted MiniDeck reads the saved state and doesn't repeat anything.
        alerts = minideck.Alerts(self.cfg, self.server.RequestHandlerClass.activity)
        check()
        self.assertEqual(self.subjects(gmail, 0), [])
        world["nodes"] = [1, 2, 3]
        check()
        self.assertEqual(self.subjects(gmail, 1), ["MiniDeck: device3 joined your network"])
        with open(self.cfg["activity_log"]) as f:
            self.assertIn("Alert emailed: device3 joined your network", f.read())

    def test_gmail_connection_checks_the_certificate(self):
        ctx = minideck.smtp_context()
        self.assertEqual((ctx.verify_mode, ctx.check_hostname), (ssl.CERT_REQUIRED, True))

    def test_certificate_expiry_is_read_from_the_live_server(self):
        gmail = FakeGmail(self.cert, self.key)    # any TLS server will do; this one serves the test cert
        threading.Thread(target=gmail.serve_forever, daemon=True).start()
        self.addCleanup(gmail.server_close)
        self.addCleanup(gmail.shutdown)
        url = f"https://127.0.0.1:{gmail.server_address[1]}"
        with self.assertRaises(ssl.SSLCertVerificationError):
            minideck.cert_expiry(url)             # self-signed: not trusted by the system
        trusted = ssl.create_default_context(cafile=self.cert)
        with mock.patch.object(minideck.ssl, "create_default_context", lambda: trusted):
            left = minideck.cert_expiry(url)
        self.assertAlmostEqual(left / 86400, 2, delta=0.1)

    def test_five_wrong_sign_ins_send_one_alert(self):
        gmail = self.start_gmail()
        self.cfg["alerts"] = {"email": "me@gmail.com", "app_password": GMAIL_APP_PASSWORD, "disk_percent": 90, "off": []}
        for _ in range(7):
            self.request("POST", "/api/login", {"password": "wrong"})
        self.assertEqual(self.subjects(gmail, 1), ["MiniDeck: 5 wrong sign-ins"])



def git(*args, cwd=None):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "init.defaultBranch=main", *args],
                   cwd=cwd, check=True, capture_output=True)


class SourceRepo:
    """A local stand-in for a GitHub repo: a bare repo plus a working copy to push commits from."""

    def __init__(self, root):
        self.bare = os.path.join(root, "origin.git")
        self.work = os.path.join(root, "work")
        git("init", "--bare", self.bare)
        git("clone", self.bare, self.work)

    def commit(self, files, message):
        for name, text in files.items():
            with open(os.path.join(self.work, name), "w") as f:
                f.write(text)
        git("add", "-A", cwd=self.work)
        git("commit", "-m", message, cwd=self.work)
        git("push", "origin", "HEAD:main", cwd=self.work)
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.work, capture_output=True,
                              text=True, check=True).stdout.strip()


class AppsBase(ServerTest.__base__):
    """A signed-in MiniDeck with a local git repo standing in for GitHub."""

    real_systemd = False

    setUp_server = ServerTest.setUp
    tearDown = ServerTest.tearDown
    request = ServerTest.request
    login = ServerTest.login
    stream = ServerTest.stream

    def setUp(self):
        self.setUp_server()
        self.home = tempfile.mkdtemp(dir=os.path.expanduser("~"), prefix="minideck-apps-test-")
        self.addCleanup(shutil.rmtree, self.home, True)
        self.repo = SourceRepo(self.tmp.name)
        self.reload_log = os.path.join(self.tmp.name, "reloads")
        self.cfg["apps_dir"] = os.path.join(self.tmp.name, "apps-state")
        self.cfg["apps_proxy"] = {**minideck.DEFAULT_CONFIG["apps_proxy"],
                                  "domain_file": os.path.join(self.tmp.name, "domain"),
                                  "caddy_file": os.path.join(self.tmp.name, "apps.caddy"),
                                  "bind": "127.0.0.1",
                                  "reload": ["sh", "-c", f"echo reload >> {self.reload_log}"]}
        patches = [mock.patch.object(minideck, "repo_url", lambda app: self.repo.bare)]
        if not self.real_systemd:
            # Plain apps run under systemd --user on the mini PC; `true` stands in for it here.
            patches.append(mock.patch.object(minideck, "user_systemctl", lambda *args: ["true", *args]))
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.login()

    def save(self, **fields):
        return self.request("POST", "/api/apps", {"kind": "service", "start": "python3 -m http.server",
                                                  "repo": "owner/site", **fields})

    def deploy(self, name, commit=None):
        code, r = self.request("POST", "/api/apps/deploy", {"name": name, "commit": commit})
        self.assertEqual(code, 200, r)
        events, text = self.stream(r["id"])
        return events[-1], text

    def read(self, *parts):
        with open(os.path.join(*parts)) as f:
            return f.read()


class AppsTest(AppsBase):
    """Deploying from a git repo, rolling back, deploy keys and proxy addresses, with the app runtimes
    stubbed. DockerAppTest and CaddyTest use the real ones."""

    def test_app_settings_are_checked(self):
        folder = os.path.join(self.home, "site")
        bad = [dict(name="Bad Name", dir=folder), dict(name="site", dir="/etc/site"),
               dict(name="site", dir=folder, repo="not a repo"), dict(name="site", dir=folder, branch="a..b"),
               dict(name="site", dir=folder, start=""), dict(name="site", dir=folder, start="a\nb"),
               dict(name="site", dir=folder, port=80), dict(name="site", dir=folder, port=self.cfg["port"]),
               dict(name="site", dir=folder, kind="vm")]
        for fields in bad:
            self.assertEqual(self.save(**fields)[0], 400, fields)
        code, r = self.save(name="site", dir=folder, port=9001, repo="https://github.com/owner/site.git",
                            private=False)
        self.assertEqual(code, 200, r)
        self.assertEqual((r["app"]["repo"], r["app"]["branch"], r["app"]["state"]), ("owner/site", "main", "not deployed"))
        self.assertEqual(self.save(name="site", dir=folder)[0], 409)
        self.assertEqual(self.save(name="other", dir=os.path.join(self.home, "o"), port=9001)[0], 409)
        with open(self.config_path) as f:
            self.assertEqual([a["name"] for a in json.load(f)["apps"]], ["site"])

    def test_deploy_update_roll_back_and_refuse_to_overwrite_local_edits(self):
        first = self.repo.commit({"index.html": "one"}, "First page")
        folder = os.path.join(self.home, "site")
        self.save(name="site", dir=folder)

        end, text = self.deploy("site")
        self.assertEqual(end["code"], 0, text)
        self.assertIn("Downloading owner/site for the first time", text)
        self.assertEqual(self.read(folder, "index.html"), "one")

        second = self.repo.commit({"index.html": "two"}, "Second page")
        end, text = self.deploy("site")
        self.assertEqual((end["code"], end["label"]), (0, "Deploy site"), text)
        self.assertEqual(self.read(folder, "index.html"), "two")
        app = self.request("GET", "/api/apps")[1]["apps"][0]
        self.assertEqual((app["code"]["commit"], app["code"]["subject"]), (second, "Second page"))
        self.assertEqual([(h["commit"], h["ok"]) for h in app["history"]], [(second, True), (first, True)])

        end, text = self.deploy("site", commit=first)
        self.assertEqual((end["code"], end["label"]), (0, "Roll back site"), text)
        self.assertEqual(self.read(folder, "index.html"), "one")

        with open(os.path.join(folder, "index.html"), "w") as f:
            f.write("edited on the mini PC")
        with open(os.path.join(folder, "notes.txt"), "w") as f:
            f.write("untracked files are fine")
        end, text = self.deploy("site")
        self.assertNotEqual(end["code"], 0)
        self.assertIn("Commit and push the changes from the mini PC", text)
        self.assertIn("index.html", text)
        self.assertEqual(self.read(folder, "index.html"), "edited on the mini PC")
        self.assertFalse(self.request("GET", "/api/apps")[1]["apps"][0]["history"][0]["ok"])

        self.assertEqual(self.request("POST", "/api/apps/deploy", {"name": "site", "commit": "abc"})[0], 400)
        self.assertEqual(self.request("POST", "/api/apps/deploy", {"name": "nope"})[0], 404)

    def test_deploy_refuses_a_folder_that_isnt_a_copy_of_the_repo(self):
        self.repo.commit({"index.html": "one"}, "First page")
        folder = os.path.join(self.home, "existing")
        os.makedirs(folder)
        with open(os.path.join(folder, "keep.txt"), "w") as f:
            f.write("mine")
        self.save(name="existing", dir=folder)
        end, text = self.deploy("existing")
        self.assertNotEqual(end["code"], 0)
        self.assertIn("already has files", text)
        self.assertEqual(os.listdir(folder), ["keep.txt"])

    def test_private_repos_get_a_deploy_key_and_only_trust_githubs_published_host_key(self):
        code, r = self.save(name="secret", dir=os.path.join(self.home, "secret"), private=True)
        self.assertEqual(code, 200, r)
        key = r["app"]["deploy_key"]
        self.assertTrue(key.startswith("ssh-ed25519 ") and key.endswith(" minideck-secret"), key)
        key_file = minideck.app_key_path(self.cfg, "secret")
        self.assertEqual(os.stat(key_file).st_mode & 0o777, 0o600)
        app = self.cfg["apps"][0]
        script = minideck.deploy_script(self.cfg, app)
        self.assertIn("StrictHostKeyChecking=yes", script)
        self.assertIn(key_file, script)
        known_hosts = os.path.join(self.cfg["apps_dir"], "known_hosts")
        fingerprint = subprocess.run(["ssh-keygen", "-lf", known_hosts], capture_output=True, text=True, check=True).stdout
        self.assertIn("SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU github.com (ED25519)", fingerprint)

        self.assertEqual(self.request("POST", "/api/apps/remove", {"name": "secret"})[0], 200)
        self.assertFalse(os.path.exists(key_file))
        self.assertEqual(self.cfg["apps"], [])

    def test_addresses_are_written_for_apps_with_a_port_and_the_proxy_reloaded(self):
        self.save(name="site", dir=os.path.join(self.home, "site"), port=9001)
        self.assertFalse(os.path.exists(self.cfg["apps_proxy"]["caddy_file"]))   # no domain yet: nothing to do
        with open(self.cfg["apps_proxy"]["domain_file"], "w") as f:
            f.write("my-apps.duckdns.org\n")
        code, r = self.save(name="blog", dir=os.path.join(self.home, "blog"), port=9002)
        self.assertEqual((code, r["proxy_error"], r["app"]["address"]), (200, "", "https://blog.my-apps.duckdns.org:8444"))
        self.save(name="worker", dir=os.path.join(self.home, "worker"))      # no port: no address
        caddy = self.read(self.cfg["apps_proxy"]["caddy_file"])
        self.assertIn("https://site.my-apps.duckdns.org:8444 {\n\tbind 127.0.0.1\n", caddy)
        self.assertIn("reverse_proxy 127.0.0.1:9002", caddy)
        self.assertNotIn("worker", caddy)
        reloads = self.read(self.reload_log).count("reload")
        self.assertEqual(reloads, 1)                       # the worker changed nothing, so no reload

        self.cfg["apps_proxy"]["reload"] = ["sh", "-c", "echo 'Error: bad config' >&2; exit 1"]
        code, r = self.request("POST", "/api/apps/remove", {"name": "blog"})
        self.assertEqual(code, 200)
        self.assertIn("Error: bad config", r["proxy_error"])

    def test_address_setup_needs_a_password_and_runs_the_helper(self):
        self.assertEqual(self.request("POST", "/api/apps/domain", {"domain": "bad name", "sudo_password": "pw"})[0], 400)
        self.assertEqual(self.request("POST", "/api/apps/domain", {"domain": "my-apps"})[0], 400)
        with mock.patch.object(minideck, "apps_domain_command", lambda name: f"echo would-set-up {name}"):
            code, r = self.request("POST", "/api/apps/domain", {"domain": "My-Apps.duckdns.org", "sudo_password": "pw"})
            self.assertEqual(code, 200, r)
            events, text = self.stream(r["id"])
        self.assertEqual((text.strip(), events[-1]["with_password"]), ("would-set-up my-apps", True))



def http_get(url, timeout=5):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.read().decode()
    except OSError as e:
        return f"unreachable: {e}"


@unittest.skipUnless(os.environ.get("MINIDECK_TEST_DOCKER"), "set MINIDECK_TEST_DOCKER=1 to run against Docker")
class DockerAppTest(AppsBase):
    """Real Docker Compose: build, start, update, stop, logs, and a container that won't stay up."""

    def setUp(self):
        super().setUp()
        self.web_port = free_port()
        self.folder = os.path.join(self.home, "web")
        self.addCleanup(subprocess.run, [*minideck.DOCKER, "compose", "--project-directory", self.folder,
                                         "down", "--rmi", "local"], capture_output=True)

    def project(self, page, command='["sh", "-c", "echo serving pages; exec httpd -f -p 8080 -h /www"]'):
        return {
            "compose.yaml": f"services:\n  web:\n    build: .\n    command: {command}\n"
                            f"    ports: [\"127.0.0.1:{self.web_port}:8080\"]\n",
            "Dockerfile": "FROM busybox\nCOPY index.html /www/index.html\n",
            "index.html": page,
        }

    def test_compose_app_deploys_updates_and_stops(self):
        self.repo.commit(self.project("version one"), "One")
        self.save(name="web", dir=self.folder, kind="compose", port=self.web_port)
        end, text = self.deploy("web")
        self.assertEqual(end["code"], 0, text)
        self.assertEqual(http_get(f"http://127.0.0.1:{self.web_port}/"), "version one")
        self.assertEqual(self.request("GET", "/api/apps")[1]["apps"][0]["state"], "running")

        self.repo.commit({"index.html": "version two"}, "Two")
        end, text = self.deploy("web")
        self.assertEqual(end["code"], 0, text)
        self.assertEqual(http_get(f"http://127.0.0.1:{self.web_port}/"), "version two")

        self.assertEqual(self.request("POST", "/api/apps/action", {"name": "web", "action": "stop"})[1]["state"], "stopped")
        self.assertTrue(http_get(f"http://127.0.0.1:{self.web_port}/").startswith("unreachable"))
        self.assertEqual(self.request("POST", "/api/apps/action", {"name": "web", "action": "start"})[1]["state"], "running")
        code, r = self.request("GET", "/api/apps/logs?name=web&lines=50")
        self.assertEqual(code, 200)
        self.assertIn("serving pages", r["text"])

    def test_a_container_that_exits_fails_the_deploy_with_its_logs(self):
        self.repo.commit(self.project("x", command='["sh", "-c", "echo database missing; exit 3"]'), "Broken")
        self.save(name="web", dir=self.folder, kind="compose")
        end, text = self.deploy("web")
        self.assertNotEqual(end["code"], 0)
        self.assertIn("aren't staying up", text)
        self.assertIn("database missing", text)


@unittest.skipUnless(os.environ.get("MINIDECK_TEST_CADDY"), "set MINIDECK_TEST_CADDY to a caddy binary to run")
class CaddyTest(AppsBase):
    """The real Caddy, with the site list MiniDeck writes and a wildcard certificate."""

    def setUp(self):
        super().setUp()
        d = self.tmp.name
        self.cert, self.key = os.path.join(d, "apps.crt"), os.path.join(d, "apps.key")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                        "-subj", "/CN=apps.test", "-addext", "subjectAltName=DNS:*.apps.test",
                        "-keyout", self.key, "-out", self.cert], check=True, capture_output=True)
        admin, self.proxy_port = free_port(), free_port()
        apps_file = os.path.join(d, "apps.caddy")
        with open(apps_file, "w") as f:          # as the installer leaves it; Caddy 2.6 rejects an empty file
            f.write("# Written by MiniDeck from its Apps page. Changes here are overwritten.\n")
        main = os.path.join(d, "Caddyfile")
        with open(main, "w") as f:
            f.write(f"{{\n\tadmin localhost:{admin}\n\tauto_https off\n\tstorage file_system {d}/caddy-data\n}}\n"
                    f"import {apps_file}\n")
        caddy = os.environ["MINIDECK_TEST_CADDY"]
        env = {**os.environ, "XDG_CONFIG_HOME": d, "XDG_DATA_HOME": d}
        proc = subprocess.Popen([caddy, "run", "--config", main, "--adapter", "caddyfile"], env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.terminate)
        deadline = time.time() + 15
        while http_get(f"http://localhost:{admin}/config/").startswith("unreachable"):
            self.assertLess(time.time(), deadline, "caddy didn't start")
            time.sleep(0.2)
        with open(os.path.join(d, "domain"), "w") as f:
            f.write("apps.test")
        self.cfg["apps_proxy"].update(cert=self.cert, key=self.key, port=self.proxy_port, reload=[
            caddy, "reload", "--config", main, "--adapter", "caddyfile", "--address", f"localhost:{admin}"])

    def backend(self, text):
        port = free_port()
        handler = type("H", (http.server.BaseHTTPRequestHandler,), {
            "do_GET": lambda h: (h.send_response(200), h.end_headers(), h.wfile.write(text.encode())),
            "log_message": lambda *a: None})
        server = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return port

    def fetch(self, name):
        ctx = ssl.create_default_context(cafile=self.cert)
        conn = http.client.HTTPSConnection("127.0.0.1", self.proxy_port, context=ctx, timeout=5)
        conn.sock = ctx.wrap_socket(socket.create_connection(("127.0.0.1", self.proxy_port)),
                                    server_hostname=f"{name}.apps.test")
        conn.request("GET", "/", headers={"Host": f"{name}.apps.test:{self.proxy_port}"})
        try:
            resp = conn.getresponse()
            return resp.status, resp.read().decode()
        finally:
            conn.close()

    def test_each_app_with_a_port_gets_an_https_address(self):
        code, r = self.save(name="site", dir=os.path.join(self.home, "site"), port=self.backend("hello from site"))
        self.assertEqual((code, r["proxy_error"]), (200, ""))
        self.assertEqual(self.fetch("site"), (200, "hello from site"))
        # Bound to the one address it's given (the private network's on the mini PC), not to all of them.
        others = subprocess.run(["hostname", "-I"], capture_output=True, text=True).stdout.split()
        for ip in [a for a in others if ":" not in a and not a.startswith("127.")][:1]:
            with self.assertRaises(ConnectionRefusedError):
                socket.create_connection((ip, self.proxy_port), timeout=3).close()
        self.save(name="blog", dir=os.path.join(self.home, "blog"), port=self.backend("hello from blog"))
        self.assertEqual(self.fetch("blog"), (200, "hello from blog"))
        self.assertEqual(self.fetch("site"), (200, "hello from site"))

        self.assertEqual(self.request("POST", "/api/apps/remove", {"name": "site"})[1]["proxy_error"], "")
        self.assertNotIn("hello from site", self.fetch("site")[1])
        self.assertEqual(self.fetch("blog"), (200, "hello from blog"))
        # With no addresses left, the file still has to be one Caddy accepts.
        self.assertEqual(self.request("POST", "/api/apps/remove", {"name": "blog"})[1]["proxy_error"], "")



@unittest.skipUnless(os.environ.get("MINIDECK_TEST_SYSTEMD_USER"),
                     "set MINIDECK_TEST_SYSTEMD_USER=1 where systemctl --user works (a lingering user)")
class SystemdAppTest(AppsBase):
    """Plain apps under the real systemd user manager, as on the mini PC."""

    real_systemd = True

    def app_source(self, text, crash=False):
        return {"app.py": (
            "import http.server, sys\n"
            + ("sys.exit('config file missing')\n" if crash else "")
            + "class H(http.server.BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        self.send_response(200); self.end_headers(); self.wfile.write(open('page.txt', 'rb').read())\n"
            "print('listening', flush=True)\n"
            "http.server.HTTPServer(('127.0.0.1', int(sys.argv[1])), H).serve_forever()\n"),
            "page.txt": text}

    def test_plain_app_runs_as_a_user_service(self):
        port = free_port()
        self.repo.commit(self.app_source("version one"), "One")
        self.save(name="plain", dir=os.path.join(self.home, "plain"), start=f"python3 app.py {port}",
                  build="echo building now", port=port)
        self.addCleanup(minideck.remove_service_unit, {"name": "plain"})
        end, text = self.deploy("plain")
        self.assertEqual(end["code"], 0, text)
        self.assertIn("building now", text)
        self.assertEqual(http_get(f"http://127.0.0.1:{port}/"), "version one")
        self.assertEqual(self.request("GET", "/api/apps")[1]["apps"][0]["state"], "running")
        self.assertIn("listening", self.request("GET", "/api/apps/logs?name=plain")[1]["text"])

        self.repo.commit({"page.txt": "version two"}, "Two")
        end, text = self.deploy("plain")
        self.assertEqual(end["code"], 0, text)
        self.assertEqual(http_get(f"http://127.0.0.1:{port}/"), "version two")

        self.assertEqual(self.request("POST", "/api/apps/action", {"name": "plain", "action": "stop"})[1]["state"], "stopped")
        self.assertEqual(self.request("POST", "/api/apps/action", {"name": "plain", "action": "start"})[1]["state"], "running")

        self.repo.commit(self.app_source("x", crash=True), "Crash")
        end, text = self.deploy("plain")
        self.assertNotEqual(end["code"], 0)
        self.assertIn("stopped right after starting", text)
        self.assertIn("config file missing", text)

        unit = os.path.expanduser("~/.config/systemd/user/minideck-app-plain.service")
        self.assertTrue(os.path.exists(unit))
        self.assertEqual(self.request("POST", "/api/apps/remove", {"name": "plain"})[0], 200)
        self.assertFalse(os.path.exists(unit))
        code, _ = minideck.run(["systemctl", "--user", "is-active", "minideck-app-plain"], env=minideck.USER_ENV)
        self.assertNotEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
