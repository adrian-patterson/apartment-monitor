#!/usr/bin/env bash
# Install apartment-monitor as an always-on service on a systemd Linux machine
# (Debian/Ubuntu family). Safe to run again after `git pull`.
#
# Run as the user the monitor should run as (not root); sudo is used for the
# system-wide parts. Pass --skip-system to only (re)install the user service.
set -euo pipefail

REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
DEPLOY=$REPO/deploy
SKIP_SYSTEM=0
[[ ${1:-} == --skip-system ]] && SKIP_SYSTEM=1

say() { printf '\n==> %s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

[[ $EUID -ne 0 ]] || die "run as the user that will own the service, not root"
command -v systemctl >/dev/null || die "systemd is required"
command -v uv >/dev/null || die "uv is not on PATH; install it first: https://docs.astral.sh/uv/getting-started/installation/"
[[ -f $REPO/config.toml ]] || die "create $REPO/config.toml first (cp config.example.toml config.toml)"

if (( ! SKIP_SYSTEM )); then
    say "System packages (ffmpeg, PortAudio)"
    if command -v apt-get >/dev/null; then
        sudo apt-get update -qq
        sudo apt-get install -y -qq ffmpeg libportaudio2 iputils-ping
    else
        echo "not a Debian-family system: install ffmpeg and PortAudio with your package manager"
    fi

    say "Camera and microphone access for $USER (video, audio groups)"
    sudo usermod -aG video,audio "$USER"

    say "Never sleep, suspend or hibernate; ignore the lid switch"
    sudo systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target \
        suspend-then-hibernate.target
    sudo install -D -m 644 "$DEPLOY/system/logind-lid.conf" \
        /etc/systemd/logind.conf.d/apartment-monitor.conf
    # HUP reloads logind's config without ending the desktop session (a restart can).
    sudo systemctl kill -s HUP systemd-logind

    say "Persistent, size-limited journal"
    sudo install -D -m 644 "$DEPLOY/system/journald-size.conf" \
        /etc/systemd/journald.conf.d/apartment-monitor.conf
    sudo systemctl restart systemd-journald

    say "Network watchdog (restarts the network, then reboots, after long outages)"
    sudo install -m 755 "$DEPLOY/network-watchdog.sh" /usr/local/sbin/network-watchdog
    sudo install -m 644 "$DEPLOY/network-watchdog.service" "$DEPLOY/network-watchdog.timer" \
        /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now network-watchdog.timer

    say "Keep user services running without a login (linger)"
    sudo loginctl enable-linger "$USER"
fi

say "Python environment"
(cd "$REPO" && uv sync --frozen --no-dev)

say "Secrets file (optional TELEGRAM_BOT_TOKEN=...)"
ENV_DIR=$HOME/.config/apartment-monitor
mkdir -p "$ENV_DIR"
if [[ ! -f $ENV_DIR/env ]]; then
    install -m 600 /dev/null "$ENV_DIR/env"
    echo "created $ENV_DIR/env (empty)"
fi

say "Hardware check"
"$REPO/.venv/bin/apartment-monitor" -c "$REPO/config.toml" check \
    || echo "check reported problems (see above); the service retries on its own, but fix them"

say "User service"
UNIT_DIR=$HOME/.config/systemd/user
mkdir -p "$UNIT_DIR"
sed "s|@REPO@|$REPO|g" "$DEPLOY/apartment-monitor.service" > "$UNIT_DIR/apartment-monitor.service"
systemctl --user daemon-reload
systemctl --user enable apartment-monitor.service
systemctl --user restart apartment-monitor.service

say "Done"
cat <<EOF
Status:  systemctl --user status apartment-monitor
Logs:    journalctl --user -u apartment-monitor -f
Now work through the manual checklist in docs/DEPLOY.md (BIOS power-on after
AC loss, auto-login, updates, screen blanking).
EOF
if ! id -nG | grep -qw video; then
    echo "Note: log out and back in (or reboot) for the new group membership to apply."
fi
