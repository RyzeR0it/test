#!/usr/bin/env python3
"""Daily backup of what's needed to rebuild your network and MiniDeck on a new machine.

Installed as /usr/local/sbin/minideck-backup and run by minideck-backup.timer. Keeps the newest 14.
"""

import argparse
import datetime
import grp
import os
import sqlite3
import sys
import tarfile
import tempfile

# Paths are relative to --root so the backup can be tested against a copy of a system.
FILES = [
    "var/lib/headscale/noise_private.key",      # without it, every device has to rejoin
    "var/lib/headscale/derp_server_private.key",
    "etc/headscale/config.yaml",
    "etc/headscale/policy.hujson",
    "etc/minideck/config.json",                 # MiniDeck password hash, 2FA key, settings
    "etc/minideck/network.env",                 # DuckDNS name and token
    "etc/minideck/firewall.nft",
]
FOLDERS = ["etc/minideck/lego"]                 # Let's Encrypt account and certificate
DATABASE = "var/lib/headscale/db.sqlite"        # devices and keys
KEEP = 14


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default="/")
    parser.add_argument("--dest", default="/var/backups/minideck")
    parser.add_argument("--group", help="group allowed to read the backups (so MiniDeck can offer them)")
    args = parser.parse_args()

    os.makedirs(args.dest, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y-%m-%d")
    target = os.path.join(args.dest, f"minideck-backup-{stamp}.tar.gz")
    partial = target + ".partial"

    with tempfile.TemporaryDirectory() as tmp, tarfile.open(partial, "w:gz") as tar:
        db = os.path.join(args.root, DATABASE)
        if os.path.exists(db):
            # The online backup API gives a consistent copy while Headscale keeps running.
            copy = os.path.join(tmp, "db.sqlite")
            with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as src, sqlite3.connect(copy) as dst:
                src.backup(dst)
            tar.add(copy, arcname=DATABASE)
        else:
            print(f"warning: {db} not found", file=sys.stderr)
        for rel in FILES + FOLDERS:
            path = os.path.join(args.root, rel)
            if os.path.exists(path):
                tar.add(path, arcname=rel)
            else:
                print(f"warning: {path} not found", file=sys.stderr)

    os.chmod(partial, 0o640)
    if args.group:
        os.chown(partial, 0, grp.getgrnam(args.group).gr_gid)
    os.replace(partial, target)

    backups = sorted(f for f in os.listdir(args.dest) if f.startswith("minideck-backup-") and f.endswith(".tar.gz"))
    for old in backups[:-KEEP]:
        os.remove(os.path.join(args.dest, old))
    print(target)


if __name__ == "__main__":
    main()
