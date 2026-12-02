#!/usr/bin/env bash
# Installs or updates MiniDeck from GitHub.
#
#   First install (over SSH, or a terminal on the mini PC):
#     curl -fsSL https://raw.githubusercontent.com/RyzeR0it/test/minideck/get.sh | sudo bash
#
#   Updates: MiniDeck's Update button runs this with --update, which asks no questions.
#   Run without a terminal on an installed mini PC, it updates the same way.
set -euo pipefail

REPO="${MINIDECK_REPO:-RyzeR0it/test}"
BRANCH="${MINIDECK_BRANCH:-minideck}"
STATUS=/var/lib/minideck/update-status.json
UPDATE=0
[[ "${1:-}" == --update ]] && UPDATE=1
# Without a terminal (MiniDeck's Command page) there's no one to answer the installer's
# questions, so an existing install is updated with its saved settings instead.
if [[ $UPDATE == 0 ]] && ! { : < /dev/tty; } 2>/dev/null; then
    if [[ ! -f /etc/minideck/config.json ]]; then
        echo "The first install asks questions, so run it in a terminal (SSH, or Terminal on the mini PC)." >&2
        exit 1
    fi
    UPDATE=1
fi

if [[ $EUID -ne 0 ]]; then
    echo "Run it with sudo: curl -fsSL https://raw.githubusercontent.com/$REPO/$BRANCH/get.sh | sudo bash" >&2
    exit 1
fi

STARTED="$(date +%s)"
NEW_VERSION=""
write_status() {
    [[ $UPDATE == 1 ]] || return 0
    mkdir -p "$(dirname "$STATUS")"
    printf '{"state": "%s", "started": %s, "finished": %s, "version": "%s"}\n' \
        "$1" "$STARTED" "${2:-null}" "$NEW_VERSION" > "$STATUS.tmp"
    chmod 644 "$STATUS.tmp"
    mv "$STATUS.tmp" "$STATUS"
}

WORK="$(mktemp -d)"
finish() {
    local rc=$?
    rm -rf "$WORK"
    if [[ $rc -eq 0 ]]; then write_status ok "$(date +%s)"; else write_status failed "$(date +%s)"; fi
}
trap finish EXIT
write_status running

echo "Downloading MiniDeck from github.com/$REPO ($BRANCH)..."
curl -fsSL "https://codeload.github.com/$REPO/tar.gz/refs/heads/$BRANCH" | tar -xz -C "$WORK" --strip-components=1
[[ -f "$WORK/install.sh" && -f "$WORK/VERSION" ]] || { echo "The download doesn't look like MiniDeck." >&2; exit 1; }
NEW_VERSION="$(tr -d '[:space:]' < "$WORK/VERSION")"
write_status running
echo "Version $NEW_VERSION"

export MINIDECK_REPO="$REPO" MINIDECK_BRANCH="$BRANCH"
if [[ $UPDATE == 1 ]]; then
    bash "$WORK/install.sh" --update < /dev/null
else
    # This script arrives through a pipe, so the installer's questions are answered from the terminal.
    bash "$WORK/install.sh" < /dev/tty
fi
